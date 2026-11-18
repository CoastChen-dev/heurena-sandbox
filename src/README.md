# 包布局

文件清单与职责见 `../CLAUDE.md` 的「项目地图」一节。实现已按交接文档的九步
完成，18 个模块。

## 为什么是 `src/` 布局

与 `unisolate/` 一致：`src/heurena_sandbox/` 而不是根目录下的
`heurena_sandbox/`。好处是**不会误 import 到源码树**：仓库根目录不在
`sys.path` 上，所以只有在显式设了 `PYTHONPATH=src` 或跑过 `install.sh` 之后，
`import heurena_sandbox` 才有东西可导入。没有这一层的话，`cd` 到项目根目录就
会悄悄 import 到未安装的那份代码。

**注意两种启动方式导入的不是同一份代码：**

| 形式 | 导入的 |
|---|---|
| `PYTHONPATH=src python3 -m heurena_sandbox` | 本目录 |
| `heurena-sandbox` | `install.sh` 装到 site-packages 的那份 |

改完这里要重跑 `../install.sh`，否则命令形式跑的还是旧的。

## 唯一一个会被拷来拷去的文件

`rpc_client.py` 是给 **Judge** 用的客户端。起 Judge 时 Sandbox 把它拷进该次
评测的临时目录，和 `judge.py` 并列，Judge 直接 `import rpc_client`。

**题目包不带这个文件**（N8）。它是 Sandbox 的源码，只是被复制了一份。
所以它不能依赖包内其他模块——必须是自包含的单文件。