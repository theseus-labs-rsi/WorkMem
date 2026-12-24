<h1 align="center"><img src="assets/figures/workmem-icon.svg" alt="" width="38" height="38" align="absmiddle"> WorkMem</h1>

<p align="center"><strong>Evolving Workspace Memory for Long-Horizon Agents</strong></p>

<p align="center">
  <a href="https://arxiv.org/abs/2612.20547"><img src="assets/badges/arxiv.svg" height="24" alt="arXiv 2612.20547" /></a>&nbsp;
  <a href="https://arxiv.org/pdf/2612.20547"><img src="assets/badges/pdf.svg" height="24" alt="PDF" /></a>
</p>

<p align="center"><strong>简体中文</strong> · <a href="README.en.md">English</a></p>

**WorkMem 帮助 Agent 在跨会话的任务中判断哪些历史要求仍然有效。** 它将工作记录组织为可追溯的上下文，并根据新证据更新记忆。

## 同一句指令，为什么会有不同的交付要求？

![同一指令在研究和企业场景下的不同要求，以及 WorkMem 如何将审核反馈带入下一次任务](assets/figures/vision-example.png)

“为我们的检索系统写一篇论文，介绍设计和评估。”在企业团队，这可能意味着用部署数据说明延迟和成本收益，同时遵守披露限制。在研究团队，同一句话可能要求解释长文档检索为什么失败，并用公开基准和消融实验验证新方法。两边都交付论文，但工作历史决定了各自的目标、实验和验收标准。

例如，评审要求在相同负载下比较上线前后的 p95 延迟。Agent 需要把这条新要求写进评估方案，同时保留此前“只披露获批汇总数据”的约束。

## WorkMem 如何使用历史记录

框架区分 **Context** 和 **Memory**。Context 组织文档、消息、会议和 Agent 执行轨迹，保留原文、时间及记录之间的联系。Memory 将这些证据整理成可修订的理解，例如项目目前的目标、仍适用的决策与约束，以及后续工作可以复用的方法和经验。Agent 可以沿着 Memory 的引用回到原始证据，核实依据和适用范围。

![WorkMem 框架总览](assets/figures/framework-overview.png)

1. **收集与组织 Context。** 接入的记录保留来源、时间和关系。节点摘要为原文提供检索入口。日级 Replay 还原一天内的工作进展，周级串联连续七天的活动，月级聚合连续四周。相邻月窗共享的证据帮助对齐同一项目，合并阶段将新进展纳入已有项目历史。
2. **构建与校准 Memory。** 各级 Replay 从证据中提出事实、流程、偏好和经验候选，并记录它们的来源和适用范围。系统核对证据引用和时间范围，再与已有 Memory 对照。新证据可以补充、强化或修订已有条目，仍有冲突或待确认的内容保留其状态。
3. **按任务逐步取证。** Agent 根据当前步骤缺少的信息选择检索范围和粒度。MCP 提供目录浏览、搜索、关系展开和原文读取。关键词检索与预建向量索引可共同定位候选。Agent 可以从项目或时间窗口的摘要出发，沿引用核实具体决策，也可以直接检索所需层级。
4. **持续更新。** 新的工作记录、Agent 交付物和用户反馈可以进入下一轮构建。后续 Replay 继续组织新增证据，合并阶段在既有状态上更新项目历史和 Memory，使后续任务能够继承新的工作结果。

![按日、周、月组织 Context 的 Replay 流程](assets/figures/temporal-replay.png)

论文的月窗长 28 天，步长 21 天，相邻窗口重叠 7 天。要使用这个步长，在 `build` 中加上 `--monthly-step-days 21`。仓库默认步长为 14 天。默认合并模式 `incremental_single` 先合并两个窗口，再逐个加入新窗口。

## 1. 安装与配置

```bash
git clone https://github.com/RaymondTang2003/GraphMem.git WorkMem
cd WorkMem
python3.11 -m venv .venv                 # Python 3.11 或更高
.venv/bin/python -m pip install -e . 'mcp==2.2.0'
bash workmem.sh --help
```

使用 Python 3.11 及以上版本。输入校验和 MCP 检索示例已在 Python 3.13 和 `mcp==2.2.0` 下验证。MCP 服务使用 2.x 的 `MCPServer` 接口。`workmem.sh` 默认使用仓库内的 `.venv/bin/python`，可用 `GRAPHMEM_PYTHON` 指定其他解释器。只想验证数据格式时，直接运行下方的 `prepare`，无需模型凭据。

**完整构建和问答** 使用仓库内的 [Agent 运行器](agent/run.mjs)。在仓库根目录用 Node.js 22 运行 `npm ci`。周、月回放和合并会运行辅助脚本，需要 Claude Agent SDK 的命令沙箱。Linux 请先安装 `bubblewrap` 和 `socat`，并确认系统允许沙箱运行。请在隔离的开发环境中处理可信工作区。

**一个模型完成构建和问答**。如果服务在同一基础地址支持 OpenAI Chat Completions 和 Anthropic Messages 两种协议，只需导出以下三个变量。

```bash
export WORKMEM_API_KEY="<your-api-key>"
export WORKMEM_BASE_URL="https://provider.example"
export WORKMEM_MODEL="<your-model-id>"
```

`WORKMEM_MODEL` 默认用于节点摘要、各级回放、月度合并和问答。若两种协议的地址不同，请将 `WORKMEM_BASE_URL` 换成 `WORKMEM_OPENAI_BASE_URL` 和 `WORKMEM_ANTHROPIC_BASE_URL`。节点摘要使用前者，Agent 使用后者。若同时配置，协议专用地址优先。

只给月度合并换模型时，额外设置 `export WORKMEM_MONTHLY_MERGE_MODEL="<merge-model-id>"` 即可。其他阶段继续使用默认模型。

| 可选覆盖 | 变量 |
| --- | --- |
| 节点摘要 | `WORKMEM_NODE_SUMMARY_MODEL` |
| 日、周回放 | `WORKMEM_DAILY_REPLAY_MODEL`、`WORKMEM_WEEKLY_REPLAY_MODEL` |
| 月回放、月度合并 | `WORKMEM_MONTHLY_REPLAY_MODEL`、`WORKMEM_MONTHLY_MERGE_MODEL` |
| 问答 | `WORKMEM_QUERY_MODEL` |

仅在构建向量索引或启用向量检索时设置 `WORKMEM_EMBEDDING_MODEL`。适配器通过 OpenAI 兼容地址调用 `embeddings/multimodal`，读取 `data.embedding`。

LongMemEval 使用 `WORKMEM_BENCHMARK_ROOT` 或 `--benchmark-root` 指定数据目录。裁判默认继承通用模型和 OpenAI 兼容配置。可用 `LONGMEMEVAL_JUDGE_MODEL` 指定裁判模型。指定单独的裁判地址后，需另设 `LONGMEMEVAL_JUDGE_API_KEY`。

完整变量见[配置模板](.env.example)。请在仓库外导出变量，程序不会自动加载 `.env`。可用 `GRAPH_CONTEXT_AGENT_PATH` 替换内置运行器，日回放还支持 `GRAPH_CONTEXT_DAILY_AGENT_PATH`。

**独立调用**　复制[任务模板](agent/graph-context-task.example.json) 到仓库外，填写工作目录和 MCP 路径。创建独立的任务目录后运行 `node agent/run.mjs "$TASK_FILE" -o "$REPORT_FILE"`。运行器默认沿用问答配置，每次处理一个任务。

仅向获准处理源数据的端点发送内容。通过私有环境注入凭据，将输入、工作区和问答输出放在仓库外的独立目录。原始快照、运行日志、向量索引和交付物都可能含有敏感信息。

## 2. 准备数据与构建

### 输入文件

WorkMem 接收两个 UTF-8 JSONL 文件。每个非空行是一个独立 JSON 对象，整个文件不包在数组中。上游负责把文档、消息或操作记录整理成节点，并按需提供它们之间的关系。

| 文件 | 字段 | 含义 |
| --- | --- | --- |
| `nodes.jsonl` | `node_id` | 必填。非空字符串，文件内唯一。同一来源记录在后续快照里沿用同一个 ID。 |
| `nodes.jsonl` | `graph_date` | 用于日历分组。参与 Replay 的记录应填写日期或带时区的时间。 |
| `nodes.jsonl` | `body` | 建议填写原始正文字符串。Agent 可以定位节点后直接读取这一字段。 |
| `nodes.jsonl` | `node_type`、`title` | 建议提供来源类型和标题，便于检索和辨认。 |
| `edges.jsonl` | `edge_id` | 必填。非空字符串，文件内唯一。 |
| `edges.jsonl` | `from_node_id`、`to_node_id` | 必填。填写关系两端的节点 ID，方向由上游定义。 |

可在节点上保留来源标识和其他业务元数据。没有关系时，仍需提供一个空的 `edges.jsonl`。摘要会在构建阶段生成，接入时提供原始正文即可。

以下是两份 JSONL 的示例。字段 `body` 会被原文读取工具识别。

`nodes.jsonl`

```jsonl
{"node_id":"doc:001","node_type":"doc","graph_date":"2026-08-03","title":"项目计划","body":"第一阶段先验证数据导出。"}
{"node_id":"doc:002","node_type":"doc","graph_date":"2026-08-04T10:20:00+08:00","title":"验证记录","body":"数据导出已验证，下一步检查缺失字段。"}
```

`edges.jsonl`

```jsonl
{"edge_id":"edge:001","from_node_id":"doc:002","to_node_id":"doc:001"}
```

`graph_date` 接受 `YYYY-MM-DD` 或带时区的 ISO 时间戳。日期按 Asia/Shanghai 分组，周以周一开始。空日期记录单独保留，未进入日级 Replay。`--start-date` 和 `--end-date` 要成对提供，首尾均包含，省略时按有日期节点的完整区间处理。

将上面的两段示例分别保存到 `$HOME/workmem-data/source/` 下对应的文件中。两天的数据适合验证输入，无法生成完整月窗。

```bash
DATA_DIR="$HOME/workmem-data"
NODES_FILE="$DATA_DIR/source/nodes.jsonl"
EDGES_FILE="$DATA_DIR/source/edges.jsonl"
REPLAY_WORKSPACE="$DATA_DIR/workspace"

# 不调模型。先验证和快照输入，也可让后续 build 直接完成这一步。
PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline prepare \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" --construction-language zh
```

**无需密钥即可试用。** 完成 `prepare` 后，可直接按下方的 MCP 配置连接 `$REPLAY_WORKSPACE`。先用 `search` 搜索“验证记录”，将返回的 `ref` 放入 `read` 的 `refs` 数组读取正文。再用 `expand` 和 `relations: ["graph"]` 找到关联的项目计划。此时还没有生成摘要和记忆。

### 完整构建

配置好模型后，将 `NODES_FILE` 和 `EDGES_FILE` 指向覆盖足够日期的快照，将 `REPLAY_WORKSPACE` 指向新目录。

```bash
bash workmem.sh build \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" \
  --construction-language zh --progress plain
```

保持 `prepare` 和 `build` 的语言与日期范围一致。按完整周计算，首个月窗需要 4 周，默认步长下两个窗口需要 6 周，论文步长下需要 7 周。检查构建报告的 `project_evolution.published_current` 与 `uncovered_date_ranges`。即使命令退出码为 0，`waiting` 也可能表示尚未发布最终结果。

### 构建产物、恢复和检查

```text
REPLAY_WORKSPACE/
  manifest.json                    日历范围、输入和节点摘要状态
  YYYY-MM-DD_YYYY-MM-DD/           周目录，下挂日期与每天的节点、关系和 Replay
  replay-YYYY-MM-DD_YYYY-MM-DD.json 月级 Replay
  replay-final.json                最终合并的摘要、项目及 Memory（成功发布后）
  .pipeline/                       原始快照、阶段检查点、诊断和可选向量索引
```

1. 构建顺序为节点摘要 → 日级 → 周级 → 月级 → 最终合并。摘要语言由 `--construction-language zh|en` 控制，源文本保持原语言。
2. 检查构建报告中的各阶段状态和覆盖范围。根 `manifest.json` 显示节点摘要完成时，仍需检查 Replay 和最终产物。试跑、等待和部分阶段完成应按实际覆盖对外提供。
3. 中断后用相同的源快照、日期范围和构建参数重跑。有效检查点可以复用。阶段命令见 `graph_context_mem.build.pipeline --help`，可单独运行 `replay-days`、`replay-weeks`、`replay-months` 或 `merge-months`。构建时加 `--enable-vectors` 可同步建立索引。仅补向量时，配置 embedding 环境并传入构建时的语言，下例为中文工作区。

   ```bash
   PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline index-vectors \
     --workspace "$REPLAY_WORKSPACE" --construction-language zh --vector-stage final
   ```

运行 `bash workmem.sh build --help` 可查看构建参数。用 `--chunk-chars` 和 `--overlap-chars` 控制向量索引切片，默认每片 3000 个字符且不重叠。

## 3. 入库后使用

### 在命令行提问

```bash
bash workmem.sh query --workspace "$REPLAY_WORKSPACE" \
  --prompt-language zh --query '请结合历史记录整理当前进度、关键决策和待办。'
```

`--prompt-language zh` 选择中文系统提示词，默认语言为英文。长任务用 `--query-file` 读取 UTF-8 文件。已建向量且设置 embedding 后，追加 `--enable-embedding`。输出 JSON 包含状态和 `run_dir`，成功时可在该目录查看 `answer.md` 与 `result.json`。每题使用独立的任务目录。只想使用已有索引时执行 `query`。需要串联构建和查询时使用 `bash workmem.sh run`。

### 把记忆接给其他 Agent

已有 Replay 工作区时，可直接使用只读 stdio MCP 服务。浏览、关键词检索和读取原文无需外部运行器或模型。将[配置模板](.mcp.example.json) 中的路径替换为本机绝对路径（包括展开后的工作区路径），再交给客户端。仓库忽略本地 `.mcp.json`。

```json
{
  "mcpServers": {
    "workmem": {
      "command": "/absolute/path/to/WorkMem/.venv/bin/python",
      "args": [
        "-m",
        "graph_context_mem.interfaces.workspace_mcp",
        "--workspace",
        "/absolute/path/to/workspace"
      ],
      "env": {
        "PYTHONPATH": "/absolute/path/to/WorkMem/src"
      }
    }
  }
}
```

用 `browse` 浏览目录，`search` 检索候选，`expand` 沿关系扩展，`read` 读取证据。复制返回的引用，按 `content_type` 区分原文与摘要。若有 `next_cursor`，保持其他参数不变并将它作为 `cursor` 继续读取。MCP 服务启动时可用 `--as-of YYYY-MM-DD` 限制可见时间，用 `--enable-embedding` 启用已建向量索引。

## 4. 持续接入新的 Context

**当前分层路径支持按快照持续更新。** 已发布工作区绑定原始文件哈希和查询窗口。原始快照变更后直接覆盖文件并在原工作区重跑，会触发身份校验。仓库当前未提供面向 Replay 的在线 append API、自动监听器或全阶段跨快照增量刷新。

| 场景 | 当前操作 |
| --- | --- |
| 同一快照构建中断 | 按原参数重试，复用与输入及配置匹配的检查点。 |
| 工作区已有更多有效月级结果 | 用 `merge-months` 继续。默认 `incremental_single` 先用两个窗口建立初始状态，之后逐个合并新窗口。已提交窗口必须仍是顺序与内容一致的前缀。同一历史检查点继续使用原合并模式。 |
| 源系统新增、更新或删除记录 | 由上游生成新快照，使用独立工作区构建并验证，再将查询进程切过去。新工作区可能需要重算，不能假定会自动复用旧目录检查点。 |
| 要把 Agent 的任务结果纳入未来记忆 | 将获准留存的交付物或可验证轨迹按同一节点契约导出，附上时间、来源和原始证据，然后并入下一批源快照。CLI 查询不自动写回。 |

推荐的线上发布方式：

1. **采集与冻结。** 定时导出新增或变更记录，按稳定 ID 合并到下一版源快照。保留内容、时间、来源及关系。若新记录要与旧历史一起检索，输入须包含这次发布期望可见的完整历史。
2. **构建与验收。** 在独立目录执行 `build`，确认范围、阶段状态及最新记录的证据可读。抽查一条旧记录和一条新增记录，确认能从目录定位并读回原文。向量模式也检查对应索引可用。
3. **切换与回滚。** 给新查询传入新工作区路径，或重启 MCP 连接并切换 `--workspace`。进行中的任务继续使用原快照。保留上一版目录，需要回滚时将新查询指回原路径。调度、健康检查和切换由部署侧负责。

## 开发入口

- 构建：`src/graph_context_mem/build/`
- 检索与证据：`src/graph_context_mem/retrieval/`
- Agent 与 MCP：`src/graph_context_mem/agent/`、`src/graph_context_mem/interfaces/`

## 致谢

感谢参与 WorkMem 开发、测试和文档改进的贡献者，以及项目所依赖的开源工具的维护者。

## 引用

如果 WorkMem 对你的研究有帮助，请引用[论文](https://arxiv.org/abs/2612.20547)。

```bibtex
@misc{tang2026workmem,
  title         = {{WorkMem}: Evolving Workspace Memory for Long-Horizon Agents},
  author        = {Zirui Tang and Le Zhou and Qinya Li and Xuanhe Zhou and Fan Wu},
  year          = {2026},
  eprint        = {2612.20547},
  archivePrefix = {arXiv},
  primaryClass  = {cs.AI},
  url           = {https://arxiv.org/abs/2612.20547}
}
```

## 许可

WorkMem 代码采用 [MIT 许可](LICENSE)。第三方依赖遵循各自的许可。
