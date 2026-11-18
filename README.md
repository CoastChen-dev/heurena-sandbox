# heurena-sandbox

Take an evaluation package, run it, hand back a result or a reason it failed.

It does not know what the code is for, whether anyone won, or what a good
score is. It knows code, limits, processes, pipes and resources.

A standalone subproject. It calls [`unisolate`](../unisolate/) for the cages
and adds the layer above: the protocol, the lifecycle, the budget, the
cleanup.

---

## Status

**Design complete; implementation not started.**

The design has been rehearsed against the real kernel -- evaluation cgroups
with a judge and two players, budget overflow, teardown in one write. Those
measurements are in [`docs/unisolate-缺陷反馈.md`](docs/unisolate-缺陷反馈.md).

| | |
|---|---|
| Design | [`docs/协议设计.md`](docs/协议设计.md), [`docs/架构设计.md`](docs/架构设计.md) |
| Handoff | [`docs/交接.md`](docs/交接.md) -- read this first |
| Decisions | [`../docs/决议台账.md`](../docs/决议台账.md) §三 (S1-S57) |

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
- **root** -- cgroups and `unisolate` both need it
- Python 3.10+
- [`unisolate`](../unisolate/) installed on a native filesystem

## Running

```bash
sudo ./install.sh                               # once, and again after editing src/
sudo heurena-sandbox --help
sudo heurena-sandbox --show-token               # paste into the server's whitelist
sudo heurena-sandbox --server-url https://...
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

Not written yet. The standard they will be held to is
[`unisolate`](../unisolate/)'s: run against the real kernel, do not mock what
the kernel is supposed to guarantee.

## Files

| | |
|---|---|
| `docs/交接.md` | start here |
| `docs/协议设计.md` | the protocol, and why it points this way |
| `docs/架构设计.md` | components, lifecycle, limits, failure classes |
| `docs/模块设计.md` | code layout: modules, threads, dependency direction |
| `docs/Judge怎么写.md` | writing a judge: structure, lifecycle, the four ways it can end |
| `docs/unisolate-缺陷反馈.md` | two measured defects in unisolate, and what they shaped |
| `CLAUDE.md` | the rules for working in this repo |

## Not doing

Listening on a port · remote kill · heartbeats · parsing what an outcome
means · knowing the game · managing WSL · owning player processes ·
capping total output.
