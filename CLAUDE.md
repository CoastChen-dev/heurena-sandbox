# CLAUDE.md — heurena-sandbox

**收到一个评测包，跑完，交一个结果，或者交一个失败原因。**

它**不认识**题目、规则、胜负、积分。它认识的是：代码、限额、进程、管道、资源。

独立子项目，与 `unisolate/` 平级。unisolate 管一个 child 的笼子；
 heurena-sandbox 管一次评测的全过程。它**只调 unisolate，不复制它**。

当前状态：**实现完成，143 个测试全绿，攻击套件 19/19**。

---

## 铁律

全部来自实测（`docs/unisolate-缺陷反馈.md` 与开工前复核）。**违反任何一条
都会让设计失效**——不是风格问题。

| # | 铁律 | 为什么 |
|---|---|---|
| 1 | **不监听任何端口** | Sandbox 在 WSL 里，没有对外地址。协议方向反了，整个设计不成立 |
| 2 | **Judge 放 `EV/judge/`，不能放 `EV/`** | `EV` 开了控制器，`subtree_control` 非空的 cgroup 拒收进程（`EBUSY`） |
| 3 | **预算用 `cgroup.set_budget()`** | 只写 `memory.max`，child 靠换页逃逸，永不触发 OOM（实测 96 MB 里摸到 300 MB） |
| 4 | **评测组写 `memory.oom.group=1`** | 否则内核挑一个牺牲者，可能杀错人 → rating 被内存事故污染 |
| 5 | **判定顺序：墙钟 → `oom_group_kill` → finish → Judge 死因** | 整组 OOM 时幸存 Player 也被报 `mem_exceeded`，顺序反了会误归因 |
| 6 | **Sandbox 自己起 watchdog 守沙箱根** | unisolate 的按 parent 保护，粒度对不上；崩了之后 Judge 无人管 |
| 7 | **启动时 `remove_tree(<沙箱根>)`** | unisolate 的 `sweep_orphans` 只管 `child-*` / `host-*`，不管 `<key>` |
| 8 | **入口校验 `key` 和文件名** | 不可信输入直接进路径；`evaluationId` 只做标签，但也要校验 |
| 9 | **`killLimits.memMb` 原样写，不乘余量** | 与 Server 的语义一致 |
| 10 | **不做分配审计** | 越权。Judge 的分配是 Judge 的事 |
| 11 | **`outcome` ≤ 1 MB，只校验 JSON 合法性，不解析语义** | 越权；黑箱（S2） |
| 12 | **`UNISOLATE_POOL_SIZE` 在 `import unisolate` 之前设** | `unisolate.config` 在 import 时读它，之后改无效 |
| 13 | **`spawn.limits` 四个字段全部必填，不许「不限」** | unisolate 把 `cpuMs`/`procLimit` 设为可选，但「不限」的后果实测不成立：无 PID 命名空间，fork 直接占宿主 PID 表 |

依据见 §指针。

---

## 项目地图

### 文档（顺序不能变）

| 文件 | 性质 |
|---|---|
| `docs/协议设计.md` | **唯一协议权威**。先读术语表，再读全文 |
| `docs/架构设计.md` | 概念层：组件、生命周期、限额、失败分类 |
| `docs/模块设计.md` | **代码层：模块切分、线程模型、依赖方向** |
| `docs/Judge怎么写.md` | 给写题目 Judge 的人：程序结构、生命周期、四种结束、六条坑 |
| `docs/交接.md` | 历史记录：这个项目是怎么一步步建起来的，不是待办 |
| `docs/测试报告.md` | **跑出来的结果**：假 Server 八场景 + 攻击套件十九用例，含发现的两个 bug 与实测证据 |
| `docs/unisolate-缺陷反馈.md` | unisolate 两个实测缺陷（已修）。**为什么这些形状是这样**，不是待办 |
| `../docs/决议台账.md` §一 | S1–S81。执行层的决策，标注了哪些是「外部契约」 |

依赖的外部文档：

| 文件 | 为什么 |
|---|---|
| `../unisolate/README.md` | `spawn` / `Handle` / `Facts` / `set_budget` 的确切签名 |
| `../unisolate/CLAUDE.md` | 铁律你不必遵守，但必须知道它怎么工作 |

⚠️ **不要读** `../unisolate/src/` 的实现细节，除非你遇到接口问题。
它是一个已完成、已测试（211 单测 + 38 e2e + 61 验收）的黑箱。

### 代码

**模块边界、线程模型、依赖方向** → `docs/模块设计.md`。这里只是一张速查表。

| 文件 | 职责 |
|---|---|
| `install.sh` | 装到 site-packages + `/usr/local/bin`。**改完 `src/` 要重跑** |
| `bin/heurena-sandbox` | 命令入口，十几行；真正的逻辑在 `__main__.py` |
| `src/heurena_sandbox/__main__.py` | 入口：参数 → 单实例锁 → 清扫 → 主循环 |
| `src/heurena_sandbox/config.py` | 所有常量和默认值，一处改全处生效 |
| `src/heurena_sandbox/paths.py` | 路径的唯一来源（目录 / cgroup / socket / 锁） |
| `src/heurena_sandbox/validate.py` | 入口校验（S56），**纯函数** |
| `src/heurena_sandbox/server.py` | HTTP 客户端：长轮询、交结果、退避 |
| `src/heurena_sandbox/budget.py` | 两本账：内存 + uid 槽。**全项目唯一需要锁的地方** |
| `src/heurena_sandbox/supervisor.py` | 主循环：轮询 → 校验 → 准入 → 开评测线程 |
| `src/heurena_sandbox/evaluation.py` | 生命周期骨架：`run` / `_prepare` / `_teardown` / `_report` |
| `src/heurena_sandbox/judge_process.py` | Judge 子进程：起 / 杀 / 等 / 退出码 / 日志尾 |
| `src/heurena_sandbox/verdict.py` | 五步判定。**纯函数，唯一能脱离内核单测的判定逻辑** |
| `src/heurena_sandbox/handlers.py` | **七个 op 的实现**：spawn / write / read_line / wait / kill / close_stdin / finish |
| `src/heurena_sandbox/rpc.py` | RPC 服务端原语：socket、分行、UTF-8，不认识 Player |
| `src/heurena_sandbox/rpc_client.py` | **Judge 用的客户端，也是协议常量的定义者**。自包含 |
| `src/heurena_sandbox/watchdog.py` | 守整棵树，独立进程入口（约 40 行） |

**`rpc.py` 从 `rpc_client.py` import 协议常量**，方向看着别扭但只有一份常量。
那个文件实际是协议的定义者，客户端只是它第一个使用者。

**`rpc_client.py` 还会被拷进每一次评测的目录**（`evaluation._copy_rpc_client`），
这样 Judge 在裸临时目录里也能 `import rpc_client`。所以 `install.sh` 必须拷
**全部** `.py`——漏掉它会装得很干净，然后在第一次 spawn 时失败。

---

## 工作流程

### 九步（已完成）

| # | 做什么 | 状态 |
|---|---|---|
| 1 | 包骨架 + 配置 + 启动入口 | ✅ |
| 2 | 长轮询客户端（假 Server 可验收） | ✅ |
| 3 | 评测生命周期：目录 / cgroup / `judge/` / 起 Judge | ✅ |
| 4 | RPC 层：Unix socket + JSON 行 + `read_line` | ✅ |
| 5 | unisolate 接入：把 RPC 的每个 op 翻成 unisolate 的调用 | ✅ |
| 6 | 评测墙钟 + `cgroup.kill` + `wall_killed` | ✅ |
| 7 | 清理：`remove_tree` + 删目录 + 启动时清扫 | ✅ |
| 8 | 预算与并发 | ✅ |
| 9 | 端到端：五子棋 Judge + 两个假 Player | ✅ |

**143 个测试全绿**（130 个不需要 root，13 个端到端需要）。

另有 `tools/` 下两个不属单测的验收工具，都要 root：

| 工具 | 跑什么 | 现在 |
|---|---|---|
| `run_scenarios.sh` + `fake_server.py` | 真 HTTP 端点 + 八个场景 | 八个都符合预期 |
| `attack_suite.py` | 19 个攻击者形状的用例（Player 越权 / Judge 失误） | 19/19 |
| `limit_probe.py` | 横扫 `procLimit` 五个值，验证 `pids.max` 数线程/进程 | 10/10 行三个读数一致 |
| `stress_probe.py` | 并发重叠 / 准入拒绝 / 409 不重试 / 48 次无泄漏 | 4/4 |

### 协作纪律

- 用户会**逐行审查**关键模块，代码要能被人读懂，不要为自动化牺牲可读性
- 交付时说清「为什么这样写」，不只给结果
- 遇到不确定的设计选择**停下来问**，不要自己发挥
- 没有明确说「开始」，**不写实现代码**

### 开发命令（WSL 内，root）

```bash
# 单元测试（跑源码树，不需要安装）
wsl -d Ubuntu-24.04 --user root -- bash -c \
  'cd /mnt/d/Fatalis/Projects/heurena-execution/heurena-sandbox && python3 -m unittest discover -s tests -v'

# 安装（改完 src/ 就要重跑）
wsl -d Ubuntu-24.04 --user root -- bash -c \
  'cd /mnt/d/Fatalis/Projects/heurena-execution/heurena-sandbox && ./install.sh'

# 跑起来（任意目录）
wsl -d Ubuntu-24.04 --user root -- heurena-sandbox --help
```

**两种启动方式跑的是不同的代码**，这是最容易搞错的一处：

| 形式 | 导入的是 | 谁在用 |
|---|---|---|
| `python3 -m heurena_sandbox`（带 `PYTHONPATH=src`） | 仓库里的 `src/` | 单测、`tools/` 下的脚本 |
| `heurena-sandbox` | `site-packages` 里安装的那份 | 运维 |

改完 `src/` **不重跑 `install.sh`，命令形式跑的还是旧的**。`tools/run_scenarios.sh
--installed` 就是用来验这一条的——它跑 `/usr/local/bin/heurena-sandbox`、
不设 `PYTHONPATH`。

⚠️ **仓库在 `/mnt` 上，代码可以直接在那里跑；但 unisolate 必须装在原生盘**
（它已经装好了）。Sandbox 自己不受这条约束——它不 spawn chatty 进程，
`install.sh` 因此**没有** 9p 检测（与 unisolate 的安装脚本不同）。

---

## 已知陷阱

写代码时一定会撞到，先知道先躲开：

1. **Judge 直接进 `EV/`** → `EBUSY`。必须多一层 `judge/`
2. **只写 `memory.max`** → 预算不生效（swap 逃逸），而且**不报错**
3. **`memory.oom.group` 不被子 cgroup 继承** → 这是好事（Player 限额独立），别试图"修"它
4. **整组 OOM 后幸存 Player 报 `mem_exceeded`** → 判定必须先查 `oom_group_kill`
5. **`UNISOLATE_POOL_SIZE` 在 import 后改** → 无效
6. **`cgroup.kill` 是异步的** → 写完 `cgroup.procs` 还是满的，要等空再 `rmdir`
7. **`read` / `write` 都没有超时** → 终止由 Player 的 `wallMs` 保证；Judge 卡死的兜底是评测墙钟
8. **Judge 的 stdout/stderr 走管道 + 环形缓冲** → 只留最新 256 KB。**不能**
   直接重定向到文件：一个 `while True: print()` 的 Judge 30 秒能写十几 GB，
   而目录要到评测结束才删
9. **`key` 和文件名进路径** → 必须校验（S56、S69）
10. **`finish` 到了就定案** → 否则「发完 finish 就崩」和「发完 finish 就睡」会分到两类

---

## 指针

**设计权威**——`docs/架构设计.md`、`docs/协议设计.md`

| 铁律 | 章节 |
|---|---|
| 协议方向 | 协议设计 §一 |
| Judge 在 `judge/` 层 | 架构设计 §3.1、台账 S42 |
| 预算三行 | 架构设计 §3.1、台账 S43d |
| `oom.group=1` | 架构设计 §三、台账 S53 |
| 判定顺序 | 协议设计 §六、架构设计 §九 |
| 自己的 watchdog | 协议设计 §五、台账 S52 |
| 启动清扫 | 协议设计 §九、台账 S46 |
| 入口校验 | 协议设计 §六·补、台账 S56 |

**实测数据** → `docs/unisolate-缺陷反馈.md` 附二（cgroup kill 耗时、
`oom.group` 不继承、watchdog 常驻内存、各种 OOM 行为）

**明确不做**：监听端口、远程 kill、心跳、解析 outcome 语义、
认识题目/规则/胜负、自己管理 WSL、自己管 Player 进程、输出总量上限。
