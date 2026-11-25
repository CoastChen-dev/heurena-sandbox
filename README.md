# heurena-sandbox

Take an evaluation package, run it, hand back a result or a reason it failed.

It does not know what the code is for, whether anyone won, or what a good
score is. It knows code, limits, processes, pipes and resources.

A standalone subproject. It calls IOI **isolate** for the cages and adds the
layer above: the protocol, the lifecycle, the budget, the cleanup. It creates
no cgroups itself and does not need root -- isolate is the only setuid
component.

---

## Status

**Implemented and tested.** 149 unit tests, 19 attacker-shaped cases, and a
scenario harness that drives a real HTTP server end to end. Every claim below
was measured against the real kernel -- evaluation cgroups with a judge and
two players, budget overflow, teardown in one write.

Not yet deployed: the judging hardware and the real server do not exist yet.
The server is being built in a separate repository (`Heurena`), which holds the
platform-side decisions; this repo holds the execution-layer ones.

| | |
|---|---|
| Design | [`docs/协议设计.md`](docs/协议设计.md), [`docs/架构设计.md`](docs/架构设计.md) |
| What was measured | [`docs/测试报告.md`](docs/测试报告.md) — scenarios, attacks, and what is *not* covered |
| Decisions | [`../docs/决议台账.md`](../docs/决议台账.md) §一 (S1–S81) |
| Working rules | [`CLAUDE.md`](CLAUDE.md) |

---

## What it does

```
                ┌──────────────── WSL ────────────────┐
Server          │  heurena-sandbox                    │
  ▲             │    ├── long-polls for work          │
  │  GET /work  │    ├── per evaluation:              │
  └─────────────┼────── cgroup + budget + judge/      │
                │    ├── Judge  ──unix socket──►      │
                │    └── watchdogs the whole tree     │
                └─────────────────────────────────────┘
```

- **It calls out, never in.** No listening port; the sandbox lives in WSL and
  has no reachable address.
- **It stops itself.** A wall clock and a memory budget on one cgroup cover
  the judge and every player at once.
- **It stays out of the way.** The judge decides everything about the game;
  the sandbox only starts it, feeds it, and cleans up.

## The evaluation shape

```python
EV = f"{sandbox_root}/{key}"

cgroup.create_group(EV)
cgroup.set_budget(EV, kill_limits["memMb"])    # memory.max + memory.swap.max=0
write(f"{EV}/memory.oom.group", "1")           # over budget -> the whole group dies
os.makedirs(f"{EV}/judge")                     # EV itself cannot hold a process
```

A player blowing its own limit dies alone; the evaluation blowing its total
budget dies whole. Both are kernel-enforced, and the difference is one file.

## Requirements

- Linux with cgroup v2 (WSL2 works)
- **No root.** The service account must be in the `isolate` group; isolate
  itself is setuid root and is the only privileged component.
- Python 3.10+
- IOI `isolate` >= 2.6 (2.7 is what this was measured on), with
  `isolate.service` active

## Running

```bash
sudo ./install.sh                               # once, and again after editing src/
heurena-sandbox --help
heurena-sandbox --show-token                    # paste into the server's whitelist
heurena-sandbox --server-url https://...
```

`install.sh` copies the package into the interpreter's site directory and the
command into `/usr/local/bin`. The command works from any directory; it is
what an operator types. `python3 -m heurena_sandbox` also works, but only with
`src/` on the path -- that is the form the tests and `tools/` use, and it
imports a different copy of the code, so it is not a substitute for running
the installed one before deploying.

The device token is generated on first start and stored at
`/etc/heurena/sandbox.token` (mode 0600). It is a real credential: treat a
leak as a leak.

## Tests

Three suites, in increasing order of how much they prove.

```bash
sudo python3 -m unittest discover -s tests     # 149 tests, 17 s
sudo bash tools/run_scenarios.sh --all         # 8 scenarios through real HTTP
sudo python3 tests/e2e/run_e2e.py              # 7 cases on the real gomoku pack
sudo python3 tools/attack_suite.py             # 19 attacker-shaped cases
sudo python3 tools/limit_probe.py              # what pids.max actually bounds
```

`tests/e2e/` runs the platform's real problem pack (judge, renju rules,
players, cgroups) and asserts the **verdict the judge produced**, not just
that a result arrived. One of its cases reproduces the 2026-11-23 outage: the
server is down, the sandbox backs off, and the game becomes claimable 4 s into
a hold — between the old 3 s retry window and the 5 s hold. On the pre-fix
code that case times out with no result; with the fix it finishes in about
20 s.

The standard is [`unisolate`](../unisolate/)'s: run against the real kernel,
do not mock what the kernel is supposed to guarantee.

[`docs/测试报告.md`](docs/测试报告.md) records what each case observed and --
more usefully -- what is still not covered.

`run_scenarios.sh --installed` runs `/usr/local/bin/heurena-sandbox` instead
of the source tree. It imports a different copy of the code, so it is the only
check that the installed command works.

## Files

| | |
|---|---|
| `install.sh` | copies the package into site-packages and the command into `/usr/local/bin` |
| `bin/heurena-sandbox` | the command; a few lines over `__main__.py` |
| `src/heurena_sandbox/` | the package — see [`CLAUDE.md`](CLAUDE.md) for the module map |
| `tests/` | unit and end-to-end tests |
| `tools/` | the scenario harness, the attack suite, the limit probe |
| `docs/协议设计.md` | the protocol, and why it points this way |
| `docs/架构设计.md` | components, lifecycle, limits, failure classes |
| `docs/模块设计.md` | code layout: modules, threads, dependency direction |
| `docs/Judge怎么写.md` | writing a judge: structure, lifecycle, the four ways it can end |
| `docs/测试报告.md` | measured results, the two bugs testing found, and the gaps |
| `docs/unisolate-缺陷反馈.md` | two measured defects in unisolate, and what they shaped |
| `docs/交接.md` | how this was built, step by step — historical, not a to-do |
| `CLAUDE.md` | the rules for working in this repo |

## Not doing

Listening on a port · remote kill · heartbeats · parsing what an outcome
means · knowing the game · managing WSL · owning player processes ·
capping total output.
