# 测试

标准照抄 `unisolate/`：

- **真跑，不 mock 内核** — 值得测的东西（`EBUSY`、OOM、递归 kill）是内核属性，
  mock 只能断言我们相信自己的假设
- 在 WSL 里以 root 跑
- 用户会逐行审查关键模块

```bash
wsl -d Ubuntu-24.04 --user root -- bash -c \
  'cd /mnt/d/Fatalis/Projects/heurena-execution/heurena-sandbox && python3 -m unittest discover -s tests -v'
```

要覆盖的场景清单在 `../docs/交接.md` §七。