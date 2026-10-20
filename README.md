# GraphContextMem

源码目录与兼容入口见 [Source layout](docs/architecture/source-layout.md)；完整的旧模块到新模块映射见 [source-layout-map.json](docs/architecture/source-layout-map.json)。

GraphContextMem 将 Graph2.0 的 G1 图和 G2 Channel 通过混合检索与 MCP Server 提供给 Agent。


## 开发环境

```bash
python -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
```

API Key 只通过 `ARK_API_KEY` 环境变量注入，不得写入项目文件。

## 分层 Replay 与 Memory

`query_workspace` 是统一检索入口，`search_memory` 检索有类型与作用域的
Memory，`get_evolution_object` 按不可变句柄分页读取 Replay、Decision、Project
和 Memory。原有五个证据工具继续可用。派生对象通过原始 G1 ID 回溯证据，
截止时间在检索排序之前生效；空日期作为未知日期处理。

构建、恢复、反馈摄入、截止时间与回滚见
[分层记忆运维说明](docs/layered-memory-operations.md)。生成索引、反馈、工作区和
真实数据校准产物是远程部署数据，不得提交。代码和离线测试通过不等于真实全量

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

目录入口需要已注册全部 11 个工具的 core；example adapter 的 `PYTHONPATH`
应指向该 core 的 `src`，沿用既有配置，不会自动切换运行中的服务。通常调用
`browse_index(kind="projects", reference_time="2026-03-10")`，再把响应的 `handle`
传给 `expand_index(handle=..., relation="windows", reference_time="2026-03-10")`；
后续使用返回的版本详情参数读取完整对象和原始证据。`task_context` 只传实际任务
提供的范围；候选仍是未晋升的任务局部建议。已知证据或版本详情可直接读取，
`query_workspace`／`search_memory` 用于定位及补漏。目录不可用时按返回的可用性
说明使用 Channel／检索。这里是调用示意，不代表真实 SECONDARY 发布或导航已通过。

跨轮或明确 stale 错误后须重新 browse 获取新 handle；稳定版本详情 ID 可复用，
仍受当前时间与 scope 校验。
