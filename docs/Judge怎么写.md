# Judge 怎么写

> 给写题目 Judge 的人。Sandbox 的协议以 `协议设计.md` 为准，本文只讲**一个 Judge
> 程序从头到尾长什么样**。
>
> 写 Judge 的是人，不是沙箱。沙箱对 Judge 的唯一要求是：`finish` 一次，然后退出。

---

## 一、Judge 面对的世界

Judge 是一个**被 exec 的程序**，工作目录是 `/tmp/heurena/<key>/`：

```
/tmp/heurena/<key>/
  judge.py            ← 你的代码（entry，已被 chmod 0755）
  player_a.py         ← 评测包里的其他文件
  player_b.py
  rpc_client.py       ← Sandbox 提供的客户端，直接 import
  rpc.sock            ← 你要连的东西
```

环境变量只有一个有用的：

```
HEURENA_SOCKET=/tmp/heurena/<key>/rpc.sock
```

其余是 `PATH` / `LANG` / `HOME` / `TMPDIR` 的白名单，**不继承任何东西**。

**entry 必须可执行且有 shebang**（Sandbox 只管 chmod，不管内容）：

```python
#!/usr/bin/env python3
```

---

## 二、最小可用的 Judge

```python
#!/usr/bin/env python3
import sys
sys.path.insert(0, ".")
from rpc_client import Sandbox, Violation

box = Sandbox()                       # 连 HEURENA_SOCKET

try:
    a = box.spawn(name="a",
                  files={"main.py": open("player_a.py").read()},
                  command=["python3", "-u", "-I", "main.py"],
                  limits={"wallMs": 20000, "cpuMs": 10000,
                          "memMb": 256, "procLimit": 8})
    b = box.spawn(name="b", files={"main.py": open("player_b.py").read()},
                  command=["python3", "-u", "-I", "main.py"],
                  limits={...})

    a.write("8 8\n")                  # 先手
    while True:
        line = a.read_line(max_bytes=65536)
        if line is None:              # EOF：a 退出了
            box.finish({"result": "b_win", "reason": "a_eof"})
            break
        if over(line):                # 你的规则
            box.finish({"result": "a_win", "reason": "five_in_a_row"})
            break
        b.write(line + "\n")
        line = b.read_line(max_bytes=65536)
        ...                          # 两个方向同理

except Violation as v:
    # 某个 Player 违反了行协议——超长、非法 UTF-8、EOF 时行不完整
    box.finish({"result": f"{v.player}_violation", "reason": v.kind})
```

**`finish` 之后就不用管了。** Sandbox 会回 `{"ok":true}`，然后杀掉所有还活着的
Player 并清理。**你的进程随后怎么退出都行**——正常 `exit(0)`、抛出异常、被信号杀，
结果都已经交出去了。

---

## 三、Judge 的生命周期（Sandbox 视角）

```
Sandbox                          Judge
   │  exec entry ─────────────────► 启动
   │                               │
   │◄──── 连 socket ───────────────│  box = Sandbox()
   │◄──── spawn a ─────────────────│
   │───── {"ok":true,"player":"a"}─►
   │◄──── write / read_line ... ───│  循环，可能几千次
   │───── 响应 ────────────────────►
   │◄──── finish {outcome} ────────│  ← 唯一的成功信号
   │───── {"ok":true} ─────────────►
   │  cgroup.kill(EV)              │  Sandbox 杀掉残留 Player
   │  删目录                        │
   │                               │  Judge 退出（怎么退都行）
   │  POST /result                 │
```

### 谁在等谁

| Judge 在做什么 | Sandbox 在做什么 |
|---|---|
| `read_line` 阻塞 | 阻塞在同一个 Player 的 stdout 上（它在等的就是你等的东西） |
| 计算 | 阻塞在 `select` 等你的下一个请求 |
| 崩溃 | 发现 socket EOF → `judge_crashed` |
| 空转 | 墙钟到 → `cgroup.kill` → `wall_killed` |

**Sandbox 永远不催 Judge。** 它只在自己那边的墙钟到点时动手，而那个墙钟是
`killLimits.wallMs`——**Server 给整个评测的时间**。

---

## 四、四种结束方式

| Judge 做了什么 | Server 看到 |
|---|---|
| `finish` 了 | `ok:true` + 你的 outcome |
| `finish` 之前崩溃 / 非零退出 | `judge_crashed` |
| `finish` 之前正常 `exit(0)` | `no_outcome` |
| 一直不结束 | `wall_killed`（墙钟） |

**`exit(0)` 不等于成功。** 「评测成功」的唯一信号是 `finish`。一个判完但忘了发
`finish` 的 Judge，和一个判完策略性不发 `finish` 的 Judge，Server 该一视同仁。

---

## 五、Judge 要自己处理的三件事

### 5.1 Player 的 `status`

`wait()` 返回 unisolate 的 `Facts`，`status` 有八种，**Sandbox 不加工**：

| status | 含义 | 通常怎么判 |
|---|---|---|
| `ok` | 自己退出（0） | 可能正常结束，也可能中途跑了 |
| `nonzero_exit` | 非零退出 | 崩了 |
| `wall_exceeded` | 用完墙钟 | 超时 |
| `cpu_exceeded` | 用完 CPU | 超时 |
| `mem_exceeded` | 超自己的 `memMb` | 超限 |
| `killed` | 你 `kill()` 的 | 你干的 |
| `signaled` | 被信号杀 | 崩了 |
| `internal_error` | unisolate 自己出错 | 查日志 |

**`cpu_exceeded` 是不是「输」，由你决定。** 五子棋里通常算超时判负；别的题可能不是。

### 5.2 `Violation`

`read_line` 在四种情况下抛它：

| `kind` | 触发 |
|---|---|
| `line_too_long` | 超过你给的 `max_bytes` |
| `bad_utf8` | Player 输出了非法字节 |
| `truncated_line` | EOF 时最后一行没有 `\n` |
| `child_gone` | Player 已经死了（`write` 时也会） |

**`Violation` 不终止评测**——你自己决定是判违规、还是换个 Player 继续。
但注意 `L22`：判违规意味着那个人被撤出候选池 + rating 冻结，**别拿它当普通失败用**。

### 5.3 时间预算

```
Judge 自身开销 + Σ(串行等待的 Player 时间) < killLimits.wallMs
```

装不下的后果：你还没来得及判就被墙钟杀掉，结果是 `wall_killed`——而它本该是一个
干净的「某人输了」。**这个算术是你的责任**，Sandbox 不知道你开了几个 Player。

---

## 六、六条容易踩的

1. **必须 `flush`。** `print()` 在管道里是块缓冲，不 flush 对方永远收不到。
2. **多线程写 stdout 不能用 `print()`。** 它分两步写（内容、换行），线程之间会
   交错成 `b'OK-6-35OK-4-4'`。用 `os.write(1, ...)` 或 `sys.stdout.buffer.write()`。
3. **每一行包括最后一行都要以 `\n` 结尾。** 否则 Player 正常退出时最后一行会被判
   `truncated_line`。
4. **`max_bytes` 必填。** 不给连编译都过不了——这是故意的，「不限」不存在。
5. **`finish` 之后不要依赖任何返回值。** Sandbox 会立刻开始清理。
6. **`procLimit` 要算上解释器自己。** CPython 起一两个线程是常事，`procLimit: 1`
   会让它连自己都起不来。

---

## 七、本地怎么试

**起第 2 步的假 Server，走完整条链路。**

没有开发模式的旁路：Judge 只在真实的评测生命周期里才算验过——真 cgroup、真
unisolate、真墙钟、真清理。一条跳过 Server 的快捷路径会让人以为「跑通了」，
而它验的正好不是最容易错的那一段。

假 Server 只要做两件事：派一个任务、把收到的 `POST /result` 打印出来。
（它也是第 2 步自己的验收工具，所以本来就要写。）

## 八、Sandbox 不替 Judge 做的事

| 不做 | 为什么 |
|---|---|
| 判定胜负 | 黑箱（S2） |
| 解析 outcome | 只验它是合法 JSON 且 ≤ 1 MB |
| 决定 Player 超时算不算输 | 那是题目规则 |
| 重试 Judge | Judge 崩了就是 `judge_crashed`，Server 决定重排 |
| 告诉 Judge 还剩多少时间 | Judge 自己算；墙钟到了就是 `wall_killed` |
