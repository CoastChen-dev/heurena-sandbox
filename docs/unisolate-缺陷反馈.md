# unisolate 缺陷反馈

> **状态：全部已修复并复验**（2026-11-17）。
> 修复在后继提交里（`3a3e7ef` / `1ae8043`），每一条都补了回归测试。
> 本文保留为**背景材料**：它记录了这些形状为什么是现在这样，
> 写 Sandbox 时时不时会用到。不是待办清单。
>
> 来源：heurena-sandbox 开工前的接口复核（2026-11-17）
> 环境：Ubuntu-24.04 on WSL2，内核 `6.18.33.2-microsoft-standard-WSL2`，
> 以 root 运行，Python 3.12.3，unisolate 安装于
> `/usr/local/lib/python3.12/dist-packages/unisolate`
> 复现脚本在 `Projects/Heurena` 之外，未改动 unisolate 任何文件。

两个**已实测复现**的缺陷，一个**文档缺口**。
每条都给了复现步骤、实测输出、影响和建议的修法。

优先级建议：**缺陷 1 会让调用方误以为 `wait()` 能等到 child 结束**，
后果最隐蔽；**缺陷 2 让「宿主死了 child 也死」这条保证在多父节点用法下失效**，
后果最严重。

---

## 复验结果（2026-11-17）

| # | 修法 | 独立复验 |
|---|---|---|
| 1 | `finish(timeout=None)` + `wait()` 保留 `finished` 检查 | 7.02 秒的 child 正常返回；`wallMs=1200` 在 1.21 秒返回 `wall_exceeded`；读线程并发不死锁 |
| 2 | 每个 subtree 一个 `Watchdog` | 3 个 parent，SIGKILL 宿主 → **3/3 在 0.01 秒内死**（旧版 1/3） |
| 文档缺口 | `cgroup.set_budget(group, mem_mb)` | 96 MiB 预算下 300 MiB 分配器 **0.10 秒被 OOM kill**（`rc=-9`） |

**修复引入的新问题也发现并修掉了**（`1ae8043`）：

- watchdog 变成每 parent 一个之后**不再回收**——每评测泄漏 9.4 MB，
  24/7 运行会无限增长。现在 watchdog 会在自己的子树消失后退出
  （实测：10 次评测后 1.0 秒内归零）
- `Watchdog._start()` 覆盖 `_write_fd` 不关旧的——外部杀掉后重启会泄漏 fd
  （实测 5 次重启 +5 fd，已改为 +0）
- `wait()` 改成无限等之后，若监督线程在 `_done.set()` 前异常退出会**永久挂死**。
  `_run` 的 finally 已加保护，`wait()` 保留一道 `finished` 检查

官方套件当前状态：**211 单测 / 38 e2e / 61 验收 / 12 回归，全绿**。

---

## 缺陷 1：`Handle.wait()` 等 5 秒就抛异常，而不是等到 child 结束

### 现象

```python
h = unisolate.spawn(
    files={"m.py": "import time\nprint('up',flush=True)\ntime.sleep(30)\n"},
    command=["python3", "-u", "-I", "m.py"],
    limits={"wallMs": 20000, "memMb": 64},
)
h.wait()      # 子进程要跑 20 秒
```

```
RuntimeError: supervisor for pid 380 did not finish in time
（正好 5.0 秒后抛出，child 仍在正常运行）
h.poll() -> None
```

### 根因

`../../unisolate/src/unisolate/api.py:204-215`：

```python
def wait(self) -> Facts:
    self._supervisor.finish()            # 默认 timeout = REAP_TIMEOUT_S = 5.0
    if not self._supervisor.finished:
        raise RuntimeError(...)
    return self._facts()
```

`supervisor.py:73` 的 `finish(timeout: float = REAP_TIMEOUT_S)` 只是
`self._done.wait(timeout)`，即**有界等待**。所以 `wait()` 的语义实际是
"最多等 5 秒，没结束就报错"。

`REAP_TIMEOUT_S` 在 `supervisor.py:37` 的注释里写得很清楚，它是
**teardown 阶段等被杀的 child 消失**的时间：

```
#: How long teardown waits for a killed child to actually disappear before
#: giving up.
```

`wait()` 复用了这个常量，但它不是 teardown 路径。

### 与文档冲突

`README.md:107`：

```
| `wait()` | Block until the child ends, return `Facts`. |
```

`README.md:119-126` 又强调 `read` 没有超时、终止是限额的职责。`wait()` 存在
一个隐含的 5 秒超时，与该节的设计口径不一致：**调用方最自然的写法
`h.wait()` 在 child 活得比 5 秒长时必然失败。**

### 影响

任何 child 的 `wallMs > 5000` 且确实运行超过 5 秒，调用方都会收到
`RuntimeError`。heurena 的 Player 一手棋想 6 秒完全正常，五子棋 Judge
如果用 `wait()` 会大面积异常。

### 建议修法（二者择一，不要都改）

**A. 改实现，让 `wait()` 真的无限等**（更符合 README，也更符合 `read` 的
"无超时"口径）：

```python
def wait(self) -> Facts:
    self._done.wait()          # 无 timeout：终止由限额保证
    ...
```

理由：`wallMs` 和 `memMb` 必填，child **一定会结束**；监督线程本身也一定
会在 child 结束后 set `_done`。无限等待不会挂死。若担心监督线程卡住，
应该修监督线程，而不是让 `wait()` 替它兜底。

**B. 改文档，把 5 秒写进 README**，并提供一个真正的 `wait(forever=True)`
或 `wait_for(timeout_ms)`。

我倾向 A。B 等于承认"读的结果和等到结束是两件事"，而 `Handle` 的接口里
没有第三个方法表达"等到结束"。

### 回归测试建议

```python
def test_wait_blocks_longer_than_reap_timeout(self):
    h = spawn(files={"m.py": "import time; time.sleep(7)"},
              command=["python3", "-u", "-I", "m.py"],
              limits={"wallMs": 15000, "memMb": 64})
    facts = h.wait()              # 不得抛异常
    assert facts.status is Status.OK
    assert 6.5 < facts.wall_ms / 1000 < 9.0
```

（现有测试很可能全部用了短命的 child，所以 5 秒这条线从来没被越过。
建议 grep `tests/` 里的 `time.sleep`，确认没有超过 5 秒的用例。）

---

## 缺陷 2：watchdog 只守第一个 `cgroup_parent`，其余父节点的 child 无人兜底

### 现象

一个进程在 **3 个不同的评测 cgroup** 下各 spawn 一个 child（这是
heurena-sandbox 的正常用法：每个评测一个父 cgroup），然后 `kill -9` 宿主：

```
host pid=410, 每个 Player 的 wallMs=3000，子进程 sleep 120 秒

death times (t=0 是 SIGKILL 时刻):
   评测 #0     0.01s        ← 被杀
   评测 #1     STILL ALIVE after 20s
   评测 #2     STILL ALIVE after 20s

verdict:
   unguarded evals still alive at t=20s, though wallMs was 3000 ms: 2/2
```

**关键证据**：这两个 child 的 `wallMs` 是 **3 秒**，宿主在第 0 秒就死了，
它们在第 20 秒仍然活着。说明它们**已经不受任何限额约束**——执行
`wallMs` 的监督线程在死掉的宿主进程里。

另一次复现（3 个评测，child `sleep(300)`），观察 31 秒，同样只有 #0 死：

```
t= 0.0s  survivors=3   {eval0: [371], eval1: [374], eval2: [377]}
t= 5.1s  survivors=2   {eval0: [],    eval1: [374], eval2: [377]}
t=31.3s  survivors=2                     ↑ 一直活着
```

### 根因

`../../unisolate/src/unisolate/_watchdog_host.py`：

```python
def ensure_subtree(parent: str) -> str:
    ...
    path = cgroup.host_dir(parent, _watchdog.token)   # 每个 parent 都建子树
    _subtrees[parent] = path
    return path

def ensure(subtree: str) -> Watchdog:
    ...
    _watchdog.ensure(subtree)        # 只有第一次真正启动

class Watchdog:
    def ensure(self, subtree: str) -> None:
        if self._alive():
            return                        # ← 已经活着，直接返回
        self._start(subtree)
```

`Watchdog.ensure` 在 watchdog 已经运行时**直接返回，忽略新的 `subtree`**。
`self.subtree = subtree` 在 `_start` 里赋值一次，之后不再改变。

`api.py:381-382` 的调用顺序：

```python
host = _watchdog_host.ensure_subtree(cgroup_parent)   # 建子树（每个 parent 都建）
_watchdog_host.ensure(host)                            # 只有第一次生效
```

所以第一个 parent 的 `host-<token>` 被守护，后面的 `host-<token>` 只是
被创建了出来，没有任何东西看着它们。

**代码注释已经预感到了这件事，但结论反了**（`_watchdog_host.py:141-143`）：

```
One per (process, parent) pair. A caller that switches parents gets a
second subtree -- which is correct: the watchdog kills what it was told
to guard, and it was told about one subtree.
```

"建第二个子树"是发生了，"守第二个子树"没有发生。注释把前者当成了后者。

### 影响

| 场景 | 后果 |
|---|---|
| 单 parent、多层 child | 正常（现有测试覆盖的就是这个形态） |
| 多 parent（每评测一个父 cgroup） | **只有第一个父节点下的 child 被兜底** |
| 宿主崩溃后 | 其余 child 活着，且**限额全部失效**（监督线程已死），CPU/墙钟都不再生效 |
| 重启后 | `sweep_orphans` 只清 `child-*` / `host-*`，被杀宿主的 `host-*` 子树还在，会被清掉；但重启前那段窗口不受控 |
| uid 池 | 泄漏 child 占着 uid，而 uid 池是**进程内**的，重启后的进程会把同一个 uid 发给新 child → **两个活进程共用一个 uid**，可以互相发信号 |

uni 的 `README.md:210-213` 承诺：

```
Measured: 200 ms from `kill -9` to the child and its cgroup being gone,
with a sibling process's children untouched.
```

这句对"一个父节点"成立，对"一次 spawn 只用一个父节点"的调用方成立。
**它没有说、也不成立的是：同一个进程用多个父节点。**

### 建议修法（三条路，各有代价）

**A. 每个 parent 一个 watchdog 进程**
`_watchdog_host` 内部维护 `dict[subtree -> Watchdog]`，按 parent 懒启动。
最直白，与现有 `Watchdog` 类契合。代价：N 个 parent 就是 N 个额外 Python
进程（空闲常驻约 10 MB 量级）。

**B. 一个 watchdog，守所有 parent 的公共祖先**
要求调用方给的 parent 有公共父节点。unisolate 不知道这层结构，`spawn`
只收一个 `cgroup_parent`，所以要么加参数（`watchdog_root=`），要么要求
调用方自己保证。灵活但把责任推给调用方。

**C. 一个守护进程 + 动态登记**
watchdog 进程维护一个可写的子树列表（例如经继承的 fd 或一个
`pdeathsig` 之外的信号管道），宿主每次 spawn 新 parent 时登记。一个进程，
无上限。代价：多一套进程间小协议，`watchdog.py` 从"单一目录"变成
"目录集合"，测试要跟着改。

我倾向 **A**：改动最小、语义最直白、与现有一进程一守护的心智模型一致，
而且 heurena 的并发数是个位数（评测数按内存预算算，不会上百）。
若未来有几十个 parent 的需求再升级到 C。

**无论选哪条，`README.md:210` 和 `CLAUDE.md` 的措辞都要改成**
"when your process dies, every child dies" 并注明前提（单 parent）或
修好后去掉前提。现在这句是无条件的。

### 回归测试建议

```python
def test_watchdog_covers_every_parent(self):
    evs = [cgroup.create_group(f"{ROOT}/wd-multi-{i}") for i in range(3)]
    handles = [spawn(..., cgroup_parent=ev) for ev in evs]
    pids = [pid_in(ev) for ev in evs]
    # 在子进程里 kill -9 自己，或用 Popen 启动一个宿主脚本再杀
    kill_host_with_sigkill()
    for pid in pids:
        assert gone_within(pid, 1.0), f"child {pid} outlived its host"
```

已有的 `test_watchdog.py` 应该是单 parent 的，这正是这条路径没被发现的原因。
建议先看一眼它用的 parent 是不是固定的一个。

---

## 文档缺口：`apply_limits` 写了 `memory.swap.max=0`，但只能在 leaf 上用

> 这是**文档缺口**，不是代码缺陷。

`cgroup.py:274-278` 在 `apply_limits` 里写了 `memory.swap.max = 0`，
注释说明了原因：

```
Without this, a child can exceed memory.max by swapping and never
trip the OOM killer -- the limit would look enforced and not be.
```

但调用方如果用 `create_group()` 自己建父 cgroup 并手写 `memory.max`
（`README.md:186-194` 的推荐用法），**这一行不会替他们写**。实测：

```
EV/memory.max = 96M，不写 swap.max
  → 进程摸到 300 MB 仍在运行，rc=0，memory.peak 精确停在 100663296
  → memory.events: oom_kill 0

EV/memory.max = 96M，同时 EV/memory.swap.max = 0
  → 进程在 90 MB 处被 OOM kill，rc=-9
  → memory.events: oom_kill 1
```

**建议**：README 的 "Running two children of the same game" 一节补一行
`memory.swap.max = 0`，或者提供一个 `cgroup.set_budget(path, mem_mb)`
之类的函数，把"父级预算"变成一个调用而不是两行裸写。

**已采纳**：新增 `cgroup.set_budget(group, mem_mb)`，`apply_limits` 也改用它，
叶子层和父级层因此不会再分叉。

---

## 附：环境与验证

| 项 | 值 |
|---|---|
| 内核 | `6.18.33.2-microsoft-standard-WSL2` |
| 发行版 | Ubuntu 24.04，root |
| 内存 | MemTotal 7.46 GiB，SwapTotal 2 GiB |
| cgroup | v2，控制器 `cpuset cpu io memory hugetlb pids rdma` |
| `memory.oom.group` | 存在，可写，实测**不被子 cgroup 继承**（新 leaf 读到 0） |
| unisolate | `/usr/local/lib/python3.12/dist-packages/unisolate`，安装副本与源码逐字节一致 |

两个缺陷都用**真跑**复现，没有 mock。复现脚本没有提交到 unisolate 仓库，
也没有修改任何文件——`git status` 在复现前后都是干净的。

---

## 附二：额外的实测数字（Sandbox 会用到）

同一次复核里量到的、不影响 unisolate 但 Sandbox 要拿来做决策的数字：

| 事实 | 测量值 |
|---|---|
| 评测组 `cgroup.kill` 清空整棵树（Judge + 2 Player） | **0.000 s** |
| 同上，Player 侧 `poll()` 翻成 `killed` | 同一次调用内 |
| 子 cgroup 继承 `memory.oom.group` | **不继承**（新 leaf 读到 0） |
| `memory.high` 在 64 MB 下让 200 MB 分配器跑完 | 只降速，不杀（`high` 计数 411，`oom_kill` 0） |
| Player 超自己的叶子限额 | 只杀它，兄弟与 Judge 存活，评测级 `oom_group_kill` 仍为 0 |
| 评测总量被击穿（`oom.group=1`） | 全组死，`oom_group_kill 1`，Judge `rc=-9` |
| 整组 OOM 后幸存 Player 的 `Facts.status` | **`mem_exceeded`**（尽管它没超自己的限额） |
| 每个 watchdog 常驻内存 | 约 9.4 MB |
