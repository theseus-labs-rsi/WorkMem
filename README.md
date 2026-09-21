# GraphContextMem

GraphContextMem 将 Graph2.0 的 G1 图和 G2 Channel 通过混合检索与 MCP Server 提供给 Agent。


## 开发环境

```bash
python -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
```

API Key 只通过 `ARK_API_KEY` 环境变量注入，不得写入项目文件。

## 构建索引与检索

```bash
export GRAPH_CONTEXT_ROOT=/example/benchmark/SECONDARY
export GRAPH_CONTEXT_RUN_ID=example-run
export GRAPH_CONTEXT_INDEX=/example/baseline/GraphContextMem/indexes/context-index.json.gz
export ARK_API_KEY='通过安全方式注入'

.venv/bin/graph-context doctor
.venv/bin/graph-context index
.venv/bin/graph-context search '集合地图' --expand-hops 1 --max-neighbors 8
```

## ClaudeCode.js Agent

指定的 Agent 位于 `/example/baseline/ClaudeCode.js`。原文件已备份为 `ClaudeCode.js.backup-20260916`，当前版本从本项目加载 Claude Agent SDK，并支持任务级 `mcpServers` 和 `apiKeyEnv`。

```bash
node /example/baseline/ClaudeCode.js \
  agent/graph-context-task.example.json \
  -o reports/graph-context-agent.json \
  -v
```

示例任务文件不包含密钥；Agent 和 MCP Server 都从 `ARK_API_KEY` 读取运行时凭据。

## MCP 工具

- `list_channels()`：按 `channel_id` 返回全部 Channel。每项保留源
  `channel-nodes.jsonl` 的完整字段，并增加 `channel_id` 和 `member_count`。
- `get_channel_nodes(channel_id, include_raw=false)`：按 Channel 中的原始顺序返回
  全部 G1 成员节点，不截断。默认返回节点元数据和检索摘要；仅在
  `include_raw=true` 时附带完整 `raw` 节点。
- `search_context(...)`：混合检索 Channel 和 G1 节点。
- `expand_channel(...)`：兼容旧调用的限量成员展开工具。
- `read_evidence(...)`：按字符区间读取单个 G1 节点的完整原始内容。

example 基准测试中的同名工具会额外强制执行任务截止时间过滤，并移除
可能汇总截止时间之后信息的 Channel summary。
