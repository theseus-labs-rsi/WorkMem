<h1 align="center"><img src="docs/figures/hippocampus-wordmark.svg" alt="Hippocampus" width="265" height="48"></h1>

<p align="center"><strong>Evolving Agents Require Long-Horizon Memory</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/Official%20Website-link%20pending-lightgrey" alt="Official Website link pending">
  <img src="https://img.shields.io/badge/Hugging%20Face-link%20pending-lightgrey?logo=huggingface" alt="Hugging Face link pending">
  <img src="https://img.shields.io/badge/Hierarchical%20Replay-5865F2" alt="Hierarchical Replay">
  <img src="https://img.shields.io/badge/Evidence%20Retrieval-16867A" alt="Evidence Retrieval">
  <img src="https://img.shields.io/badge/MCP-30363D" alt="MCP">
</p>

<p align="center"><strong>简体中文</strong> · <a href="README.en.md">English</a></p>

## Vision：让 Agent 理解工作如何继续

![同一指令在研究和企业场景下的不同要求，以及 WorkMem 如何将审核反馈带入下一次任务](docs/figures/vision-example.png)

“为我们的检索系统写一篇论文，介绍设计和评估。”在企业团队，这可能意味着用部署数据说明延迟和成本收益，同时遵守披露限制。在研究团队，同一句话可能要求解释长文档检索为什么失败，并用公开基准和消融实验验证新方法。两边都交付论文，但工作历史决定了各自的目标、实验和验收标准。

**记忆系统即使找齐了相关记录，Agent 仍可能理解错任务。** 旧计划和后来获批的变更都可能被召回，只有结合它们的先后关系和适用范围，才能判断当前该遵循哪项要求。否则，用户每次委派都得重新交代过去的决定以及它们对当下工作的含义。

我们希望 Agent 能自行从证据中恢复当前指令省略的要求，并随着新决策、工作结果和反馈更新理解，让下一次委派能够接续已有工作。

## 什么是 Hippocampus

**Hippocampus 是面向长期工作任务的 Agent 记忆框架。** 论文中称该系统为 **WorkMem**，用于实现 Evolving Workspace Memory（演化式工作空间记忆）。 当用户说“更新项目计划”时，真正的任务还取决于之前定下的方向、后来收紧的范围，以及哪些工作已经完成。Hippocampus 帮助 Agent 从历史记录中恢复这些未写在当前指令里的要求，并判断它们对当前任务是否仍然适用。

框架区分 **Context** 和 **Memory**。Context 组织文档、消息、会议和 Agent 执行轨迹，保留原文、时间及记录之间的联系。Memory 将这些证据整理成可修订的理解，例如项目目前的目标、仍适用的决策与约束，以及后续工作可以复用的方法和经验。Agent 可以沿着 Memory 的引用回到原始证据，核实依据和适用范围。

## 技术原理

![Hippocampus 框架总览](docs/figures/framework-overview.png)

1. **收集与组织 Context。** 接入的记录保留来源、时间和关系。节点摘要为原文提供检索入口。日级 Replay 还原一天内的工作进展，周级串联连续七天的活动，月级聚合连续四周。相邻月窗共享的证据帮助对齐同一项目，合并阶段将新进展纳入已有项目历史。
2. **构建与校准 Memory。** 各级 Replay 从证据中提出事实、流程、偏好和经验候选，并记录它们的来源和适用范围。系统核对证据引用和时间范围，再与已有 Memory 对照。新证据可以补充、强化或修订已有条目，仍有冲突或待确认的内容保留其状态。
3. **按任务逐步取证。** Agent 根据当前步骤缺少的信息选择检索范围和粒度。MCP 提供目录浏览、搜索、关系展开和原文读取。关键词检索与预建向量索引可共同定位候选。Agent 可以从项目或时间窗口的摘要出发，沿引用核实具体决策，也可以直接检索所需层级。
4. **持续更新。** 新的工作记录、Agent 交付物和用户反馈可以进入下一轮构建。后续 Replay 继续组织新增证据，合并阶段在既有状态上更新项目历史和 Memory，使后续任务能够继承新的工作结果。

![按日、周、月组织 Context 的 Replay 流程](docs/figures/temporal-replay.png)

Replay 图采用论文中的 28 天窗口、21 天步长和重叠批次合并。仓库当前默认使用 14 天步长，最终合并模式为 `incremental_single`。

## 1. 安装与配置

```bash
git clone git@github.com:RaymondTang2003/GraphMem.git Hippocampus
cd Hippocampus
python3.11 -m venv .venv                 # Python 3.11 或更高
.venv/bin/python -m pip install -e '.[dev]'
npm ci                                   # 建议使用 Node.js 22
bash graphmem.sh --help
```

每个 checkout 使用自己的虚拟环境。若共用远端已有的环境，用 `bash graphmem.sh`（可用 `GRAPHMEM_PYTHON` 覆盖解释器），或在直接执行 Python 模块时设置 `PYTHONPATH="$PWD/src"`，确保加载当前 checkout 的代码。

| 运行资源 | 用途与配置 |
| --- | --- |
| 生成模型 | 由进程环境注入 `ARK_API_KEY`，配置 `ARK_OPENAI_BASE_URL` 和 `ARK_GENERATION_MODEL`。节点摘要走 OpenAI 兼容端点。 |
| Agent 模型 | 日／周／月 Replay、最终合并和内置问答使用 ClaudeCode 运行器。给运行环境配置 `ARK_ANTHROPIC_BASE_URL` 和生成模型。 |
| ClaudeCode.js | 仓库外依赖。完整构建的若干阶段仍默认依赖 `/example/baseline/ClaudeCode.js`，运行器及其 Claude Agent SDK 依赖须部署并可读。日级可用 `GRAPH_CONTEXT_DAILY_AGENT_PATH` 覆盖，查询可用 `--agent-path` 覆盖。迁到其他机器前须适配其他构建阶段的运行器路径，当前一体化 build 没有统一的路径覆盖参数。 |
| Embedding 模型 | 可选。配置 `ARK_EMBEDDING_MODEL`、OpenAI 兼容端点和对应凭据。建库用 `--enable-vectors`，问答用 `--enable-embedding`。 |
| 磁盘 | 源数据只读。给构建工作区和问答输出分别准备可写位置，放在源目录之外。预计空间时要包含原始快照、各级结果、检查点和模型诊断。 |

从部署环境或私有配置注入密钥。使用远端模型时，构建和问答可能向配置的端点发送用于生成或检索的源内容。先确认数据允许进入该端点，并按同等权限保护工作区、日志和答案。

## 2. 准备数据与构建

### 输入文件

Hippocampus 接收两个 UTF-8 JSONL 文件。每个非空行是一个独立 JSON 对象，整个文件不包在数组中。上游负责把文档、消息或操作记录整理成节点，并按需提供它们之间的关系。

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

`graph_date` 接受 `YYYY-MM-DD` 或带时区的 ISO 时间戳。日期按 Asia/Shanghai 分组，周以周一开始。空日期记录单独保留，未进入日级 Replay。构建日期参数要成对提供，首尾均包含，省略时按有日期节点的完整区间处理。

```bash
NODES_FILE=/srv/hippocampus/sources/team-v1/nodes.jsonl
EDGES_FILE=/srv/hippocampus/sources/team-v1/edges.jsonl
REPLAY_WORKSPACE=/srv/hippocampus/replays/team-v1

# 不调模型。先验证和快照输入，也可让后续 build 直接完成这一步。
PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline prepare \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" --construction-language en

bash graphmem.sh build \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" \
  --construction-language en --progress plain
```

每批新的输入快照使用独立的输出目录。若想先试一小段，给 `prepare` 和 `build` 使用相同的语言和日期参数并选独立工作区。建议覆盖至少四个完整周以验证月级产出，最终合并默认需要前两个合格月窗建立首个版本。较短数据的上层可能显示 `waiting` 或尚未构建。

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
3. 中断后用相同的源快照、日期范围和构建参数重跑。有效检查点可以复用。阶段命令见 `graph_context_mem.build.pipeline --help`，可单独运行 `replay-days`、`replay-weeks`、`replay-months` 或 `merge-months`。仅补向量时，配置 embedding 环境并传入构建时的语言，下例为英文工作区。

   ```bash
   PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline index-vectors \
     --workspace "$REPLAY_WORKSPACE" --construction-language en --vector-stage final
   ```

详细的输入校验、锁和检查点行为见 [Calendar workspace](docs/calendar-workspace.md)，向量参数见 [分层向量索引](docs/hierarchical-vector-index-2026-10-20.md)。

## 3. 入库后使用

### 在命令行提问

```bash
bash graphmem.sh query --workspace "$REPLAY_WORKSPACE" \
  --agent-path /absolute/path/to/ClaudeCode.js \
  --query '请结合历史记录整理当前进度、关键决策和待办。'
```

长任务用 `--query-file` 读取 UTF-8 文件。已建向量且设置 embedding 后，追加 `--enable-embedding`。输出 JSON 包含状态和 `run_dir`，成功时可在该目录查看 `answer.md` 与 `result.json`。每题使用独立的任务目录。只想使用已有索引时执行 `query`。需要串联构建和查询时使用 `bash graphmem.sh run`。

### 把记忆接给其他 Agent

Replay MCP 为只读 stdio 服务，由客户端启动。以下是通用配置示例，将两个绝对路径替换成实际位置。直接用 MCP 浏览和关键词检索时，客户端自行负责问答，不需要仓库外的 ClaudeCode.js。

```json
{
  "mcpServers": {
    "hippocampus": {
      "command": "/absolute/path/to/Hippocampus/.venv/bin/python",
      "args": [
        "-m", "graph_context_mem.interfaces.workspace_mcp",
        "--workspace", "/srv/hippocampus/replays/team-v1"
      ],
      "env": {
        "PYTHONPATH": "/absolute/path/to/Hippocampus/src"
      }
    }
  }
}
```

先用 `browse` 查看项目和时间目录，再用 `search` 查找候选，用 `expand` 找来源和关系，用 `read` 打开原文。沿工具返回的 `ref`、`source_refs` 和 `next_cursor` 继续读取。历史任务可在服务启动时传 `--as-of` 限制可见时间。向量模式需额外传 `--enable-embedding` 并为服务进程注入相应模型配置。完整协议见 [四工具检索](docs/four-tool-retrieval.md)。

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

最终合并的版本约束见 [月级增量合并](docs/incremental-pair-merge.md)。

## 开发入口

- 构建：`src/graph_context_mem/build/`
- 检索与证据：`src/graph_context_mem/retrieval/`
- Agent 与 MCP：`src/graph_context_mem/agent/`、`src/graph_context_mem/interfaces/`
- 测试：`PYTHONPATH="$PWD/src" .venv/bin/python -m pytest`

完整的源码结构见 [Source layout](docs/architecture/source-layout.md)。

## 致谢

感谢参与 Hippocampus 开发、测试和文档改进的贡献者，以及项目所依赖的开源工具的维护者。

## 引用

可使用以下 BibTeX 引用 Hippocampus 软件仓库。

```bibtex
@misc{hippocampus,
  title = {Hippocampus: Evolving Agents Require Long-Horizon Memory},
  howpublished = {Software repository},
  url = {https://github.com/RaymondTang2003/GraphMem}
}
```
