# 包布局

文件清单与职责见 `../CLAUDE.md` 的「项目地图」一节。**现在这里还是空的**——
实现按交接文档的九步走，一步一个审查单元。

## 为什么是 `src/` 布局

与 `unisolate/` 一致：`src/heurena_sandbox/` 而不是根目录下的
`heurena_sandbox/`。好处是测试跑的是**安装后的包**而不是当前目录的偶然产物，
而且 `python -m heurena_sandbox` 和 `import heurena_sandbox` 指的是同一份代码。

## 唯一一个会被拷来拷去的文件

`rpc_client.py` 是给 **Judge** 用的客户端。起 Judge 时 Sandbox 把它拷进该次
评测的临时目录，和 `judge.py` 并列，Judge 直接 `import rpc_client`。

**题目包不带这个文件**（N8）。它是 Sandbox 的源码，只是被复制了一份。
所以它不能依赖包内其他模块——必须是自包含的单文件。