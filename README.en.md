<h1 align="center"><img src="docs/figures/workmem-icon.svg" alt="" width="38" height="38" align="absmiddle"> WorkMem</h1>

<p align="center"><strong>Evolving Workspace Memory for Long-Horizon Agents</strong></p>

<p align="center">
  <a href="https://arxiv.org/abs/2612.20547">arXiv:2612.20547</a> ·
  <a href="https://arxiv.org/pdf/2612.20547">PDF</a>
</p>

<p align="center"><a href="README.md">简体中文</a> · <strong>English</strong></p>

**WorkMem helps agents decide which requirements still apply across sessions.** It links working memory to source records and revises it as new evidence arrives.

## How does work history change a task?

![How work history changes the task and how WorkMem carries review feedback into the next task](docs/figures/vision-example.png)

“Write a paper on our retrieval system, including its design and evaluation.” For an enterprise team, that may mean demonstrating latency and cost improvements from deployment while respecting disclosure constraints. For a research team, the same request may call for explaining failures on long documents and validating a new method with public benchmarks and ablations. Both teams need a paper. Their work histories determine its objectives, evaluation, and acceptance criteria.

For example, a reviewer asks for a before-and-after comparison of p95 latency under the same load. The agent must add that comparison to the evaluation plan while keeping the earlier restriction on publishing only approved aggregates.

## How WorkMem uses work history

The framework distinguishes **Context** from **Memory**. Context organizes documents, messages, meetings, and agent traces while preserving their original content, timestamps, and relationships. Memory distills that evidence into a revisable understanding of the current goals, decisions, and constraints, as well as methods and experience that may carry forward. Agents can trace memory back to the original records to verify its basis and scope.

![WorkMem framework overview](docs/figures/framework-overview.png)

1. **Collect and organize Context.** Imported records retain their source, time, and relationships. Node summaries provide entry points to the originals. Daily Replay reconstructs a day of work, weekly Replay connects seven consecutive days, and monthly Replay aggregates four consecutive weeks. Shared evidence helps align projects across adjacent monthly windows before new developments are consolidated into the project history.
2. **Construct and reconcile Memory.** Each Replay level proposes facts, procedures, preferences, and experiences with evidence references and a scope of applicability. The system checks the references and their time range, then compares candidates with existing Memory. New evidence can add, reinforce, or revise an item. Unresolved conflicts and candidates awaiting confirmation retain their status.
3. **Retrieve evidence as the task unfolds.** The agent chooses the scope and level that fit its current information need. MCP provides tools to browse, search, expand relationships, and read originals. Keyword and prebuilt vector indexes can help locate candidates. The agent can start from a project view or time window and follow references to verify a decision, or search the relevant level directly.
4. **Update Memory over time.** New workspace records, agent deliverables, and user feedback can enter subsequent construction rounds. Replay organizes the new evidence, and consolidation updates the existing project history and Memory so future tasks can build on the latest outcomes.

![Hierarchical Replay across daily, weekly, and monthly windows](docs/figures/temporal-replay.png)

The paper uses 28-day windows with a 21-day stride and 7 days of overlap. Pass `--monthly-step-days 21` to `build` for this stride. The CLI defaults to 14 days. The default `incremental_single` mode first merges two windows, then adds one window at a time.

## 1. Installation and configuration

```bash
git clone https://github.com/RaymondTang2003/GraphMem.git WorkMem
cd WorkMem
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]' 'mcp==2.2.0'
bash graphmem.sh --help
```

Use Python 3.11+. We verified input preparation and MCP retrieval with Python 3.13 and `mcp==2.2.0`. The server uses the 2.x `MCPServer` interface. The launcher uses `.venv/bin/python` unless you set `GRAPHMEM_PYTHON`. To check the data format without credentials, start with `prepare` below.

**Full builds and built-in queries require an external runner.** This repository does not ship `ClaudeCode.js`. We recommend Node.js 22. Run `npm ci` at the repository root to install the Claude Agent SDK and verify that the runner can resolve it.

| Stage | Configuration |
| --- | --- |
| Node summaries | Set `ARK_API_KEY`, `ARK_OPENAI_BASE_URL`, and `ARK_GENERATION_MODEL`. Override the model with `ARK_NODE_SUMMARY_MODEL`. |
| Daily and weekly Replay | `ARK_DAILY_REPLAY_MODEL` and `ARK_WEEKLY_REPLAY_MODEL` override the general generation model. Daily Replay accepts `GRAPH_CONTEXT_DAILY_AGENT_PATH`. |
| Monthly Replay and consolidation | Set `ARK_MONTHLY_REPLAY_MODEL` and `ARK_MONTHLY_MERGE_MODEL` explicitly. These stages have independent defaults that take precedence over the general model. |
| Built-in query | Set `ARK_API_KEY`, `ARK_ANTHROPIC_BASE_URL`, and `ARK_GENERATION_MODEL`. Supply the runner with `--agent-path`. |
| Optional vector search | Set `ARK_API_KEY`, `ARK_OPENAI_BASE_URL`, and `ARK_EMBEDDING_MODEL`. The adapter sends text to `embeddings/multimodal` and expects `data.embedding`. |

**Deployment limits.** The build pipeline has no global override for the agent runner or its endpoint. In `query` and `run`, `--agent-path` applies only to the query. Build agents use fixed service URLs independently of `ARK_ANTHROPIC_BASE_URL`. Before using real records, review and adapt the paths and endpoints for each Replay and consolidation stage in `src/graph_context_mem/build/`.

Use only endpoints authorized to process your data. Inject credentials privately. Keep inputs, workspaces, and query outputs in separate directories outside the checkout. Snapshots, logs, indexes, and answers can contain sensitive information.

## 2. Prepare data and build

Provide two UTF-8 JSONL files, with one JSON object per nonempty line.

| File | Fields |
| --- | --- |
| `nodes.jsonl` | Required: a unique, nonempty string `node_id`. Keep it stable across snapshots. Include `graph_date` for Replay, `body` for original text, and preferably `node_type` and `title`. |
| `edges.jsonl` | Required for each edge: a unique, nonempty string `edge_id` and its endpoints `from_node_id` and `to_node_id`. Supply an empty file if you have no edges. |

`nodes.jsonl`

```jsonl
{"node_id":"doc:001","node_type":"doc","graph_date":"2026-08-03","title":"Project plan","body":"The first phase validates the data export."}
{"node_id":"doc:002","node_type":"doc","graph_date":"2026-08-04T10:20:00+08:00","title":"Validation notes","body":"The export passed validation. Next, check for missing fields."}
```

`edges.jsonl`

```jsonl
{"edge_id":"edge:001","from_node_id":"doc:002","to_node_id":"doc:001"}
```

Dates accept `YYYY-MM-DD` or an ISO timestamp with a time zone. The calendar uses Asia/Shanghai and weeks start on Monday. Undated records are retained separately. To limit the build range, provide both `--start-date` and `--end-date`; both endpoints are inclusive. By default, the build covers the span of dated records.

Save the two examples under `$HOME/workmem-data/source/` using the filenames above. Two days of data can validate the input format but cannot form a full monthly window.

```bash
DATA_DIR="$HOME/workmem-data"
NODES_FILE="$DATA_DIR/source/nodes.jsonl"
EDGES_FILE="$DATA_DIR/source/edges.jsonl"
REPLAY_WORKSPACE="$DATA_DIR/workspace"

# Optional validation and source snapshot without model calls
PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline prepare \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" --construction-language en
```

**Try retrieval without a key.** After `prepare`, point the MCP configuration below at the absolute path of `$REPLAY_WORKSPACE`. Use `search` for “Validation notes”, pass the returned `ref` in the `refs` array to `read`, then use `expand` with `relations: ["graph"]` to find the project plan. Summaries and memory are not yet available at this stage.

### Full build

Configure the external runner and models, point `NODES_FILE` and `EDGES_FILE` at a snapshot with enough history, and set `REPLAY_WORKSPACE` to a fresh directory.

```bash
bash graphmem.sh build \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" \
  --construction-language en --progress plain
```

Keep the language and date range consistent between `prepare` and `build`. The first window needs four full weeks. Two windows need six full weeks at the default stride or seven at the paper stride. Check `project_evolution.published_current` and `uncovered_date_ranges` in the build report. A zero exit code can still mean `waiting`, with no final result published.

```text
REPLAY_WORKSPACE/
  manifest.json                    Calendar range, source, and node-summary status
  YYYY-MM-DD_YYYY-MM-DD/           Weekly directory and daily records
  replay-YYYY-MM-DD_YYYY-MM-DD.json Monthly Replay
  replay-final.json                Published consolidated projects and memory
  .pipeline/                       Snapshots, checkpoints, diagnostics, optional vectors
```

Run `bash graphmem.sh build --help` for options. Use the pipeline module's `--help` for individual stages. Pass `--enable-vectors` to `build` to index during construction. To backfill an English workspace, run the following command.

```bash
PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline index-vectors \
  --workspace "$REPLAY_WORKSPACE" --construction-language en --vector-stage final
```

See [Calendar workspace](docs/calendar-workspace.md) and [Hierarchical vector indexes](docs/hierarchical-vector-index-2026-10-20.md).

## 3. Query a workspace

### Built-in agent

```bash
bash graphmem.sh query --workspace "$REPLAY_WORKSPACE" \
  --agent-path /absolute/path/to/ClaudeCode.js \
  --query 'Summarize the current progress, key decisions, and remaining tasks.'
```

The agent prompt defaults to English. Use `--prompt-language zh` for Chinese instructions. Use `--query-file` for longer tasks and `--enable-embedding` for a workspace with a vector index and configured embeddings. The CLI returns a status and `run_dir`. Successful runs include `answer.md` and `result.json`. Use `bash graphmem.sh run` to build and query in one command.

### Connect an MCP client

For an existing Replay workspace, clients can use the read-only stdio MCP server directly. Browsing, keyword search, and original reads require neither a model nor an external runner. Replace the paths in the [configuration template](.mcp.example.json) with absolute paths on your machine. Git ignores the local `.mcp.json`.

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

Use `browse` for catalogs, `search` for candidates, `expand` for related evidence, and `read` for content. Copy returned references and check `content_type` to distinguish originals from summaries. Pass `next_cursor` back as `cursor` without changing other arguments. The server accepts `--as-of YYYY-MM-DD` to limit visibility and `--enable-embedding` for prebuilt vectors. See the [four-tool protocol](docs/four-tool-retrieval.md).

## 4. Add new context

The CLI does not write query results back automatically. Publish new source snapshots into separate workspaces. When a record is updated, reuse its ID and include only its latest row in the new input snapshot. Include the history you want the next workspace to serve. Agent deliverables and traces can enter the next snapshot under the same node format, with timestamps and source references.

1. Export the updated input and run `build` in a new workspace.
2. Check stage coverage and read back both a new record and an older record. Check vector availability if enabled.
3. Point new CLI queries or MCP connections at the new workspace. Retain the previous workspace for existing queries and rollback.

Source hashes bind every workspace to its original input. Checkpoints support resuming the same build. When a workspace already contains additional valid monthly results, `merge-months` can continue consolidation if the committed windows are still an identical prefix. See [Incremental monthly consolidation](docs/incremental-pair-merge.md).

## Development

Build logic lives in `src/graph_context_mem/build/`, retrieval in `src/graph_context_mem/retrieval/`, and the Agent and MCP entry points in `src/graph_context_mem/agent/` and `src/graph_context_mem/interfaces/`. Run `PYTHONPATH="$PWD/src" .venv/bin/python -m pytest` for Python tests. See [Source layout](docs/architecture/source-layout.md).

## Acknowledgments

We thank everyone who contributed to WorkMem through development, testing, and documentation, as well as the maintainers of the open-source tools it relies on.

## Citation

If you use WorkMem in your research, please cite the [paper](https://arxiv.org/abs/2612.20547).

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
