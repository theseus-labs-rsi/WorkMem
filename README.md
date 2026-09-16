# GraphContextMem

GraphContextMem 将 Graph2.0 的 G1 图和 G2 Channel 通过混合检索与 MCP Server 提供给 Agent。

默认图数据根目录为 `/example/benchmark/SECONDARY`。真实图保持原位且只读，项目仅保存代码和本地索引。

## 开发环境

```bash
python -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
```

API Key 只通过 `ARK_API_KEY` 环境变量注入，不得写入项目文件。
