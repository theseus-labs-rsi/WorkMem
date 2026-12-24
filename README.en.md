<h1 align="center"><img src="docs/figures/hippocampus-wordmark.svg" alt="Hippocampus" width="265" height="48"></h1>

<p align="center"><strong>Evolving Agents Require Long-Horizon Memory</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/Official%20Website-link%20pending-lightgrey" alt="Official Website link pending">
  <img src="https://img.shields.io/badge/Hugging%20Face-link%20pending-lightgrey?logo=huggingface" alt="Hugging Face link pending">
  <img src="https://img.shields.io/badge/Hierarchical%20Replay-5865F2" alt="Hierarchical Replay">
  <img src="https://img.shields.io/badge/Evidence%20Retrieval-16867A" alt="Evidence Retrieval">
  <img src="https://img.shields.io/badge/MCP-30363D" alt="MCP">
</p>

<p align="center"><a href="README.md">简体中文</a> · <strong>English</strong></p>

## Vision: Help agents understand what the work requires next

![How work history changes the task and how WorkMem carries review feedback into the next task](docs/figures/vision-example.png)

“Write a paper on our retrieval system, including its design and evaluation.” For an enterprise team, that may mean demonstrating latency and cost improvements from deployment while respecting disclosure constraints. For a research team, the same request may call for explaining failures on long documents and validating a new method with public benchmarks and ablations. Both teams need a paper. Their work histories determine its objectives, evaluation, and acceptance criteria.

**An agent can retrieve the relevant records and still misunderstand the task.** Search may return both an earlier plan and a later approved change. Their relationship and scope determine which requirements apply today. Without that judgment, users have to restate prior decisions and explain what they imply each time they delegate work.

We want agents to recover unstated requirements from evidence and revise their understanding as new decisions, work outcomes, and feedback arrive, so the next task can build on what has already happened.

## What is Hippocampus?

**Hippocampus is an agent memory framework for long-running work.** The paper calls this system **WorkMem** and describes how it implements Evolving Workspace Memory. A request such as “update the project plan” depends on earlier decisions, later changes to scope, and work that has already been completed. Hippocampus helps agents recover these unstated requirements from the work history and determine which ones still apply.

The framework distinguishes **Context** from **Memory**. Context organizes documents, messages, meetings, and agent traces while preserving their original content, timestamps, and relationships. Memory distills that evidence into a revisable understanding of the current goals, decisions, and constraints, as well as methods and experience that may carry forward. Agents can trace memory back to the original records to verify its basis and scope.

## How it works

![Hippocampus framework overview](docs/figures/framework-overview.png)

1. **Collect and organize Context.** Imported records retain their source, time, and relationships. Node summaries provide entry points to the originals. Daily Replay reconstructs a day of work, weekly Replay connects seven consecutive days, and monthly Replay aggregates four consecutive weeks. Shared evidence helps align projects across adjacent monthly windows before new developments are consolidated into the project history.
2. **Construct and reconcile Memory.** Each Replay level proposes facts, procedures, preferences, and experiences with evidence references and a scope of applicability. The system checks the references and their time range, then compares candidates with existing Memory. New evidence can add, reinforce, or revise an item. Unresolved conflicts and candidates awaiting confirmation retain their status.
3. **Retrieve evidence as the task unfolds.** The agent chooses the scope and level that fit its current information need. MCP provides tools to browse, search, expand relationships, and read originals. Keyword and prebuilt vector indexes can help locate candidates. The agent can start from a project view or time window and follow references to verify a decision, or search the relevant level directly.
4. **Update Memory over time.** New workspace records, agent deliverables, and user feedback can enter subsequent construction rounds. Replay organizes the new evidence, and consolidation updates the existing project history and Memory so future tasks can build on the latest outcomes.

![Hierarchical Replay across daily, weekly, and monthly windows](docs/figures/temporal-replay.png)

The paper figure shows 28-day windows with a 21-day stride and overlapping consolidation batches. The current CLI defaults to a 14-day stride and the `incremental_single` consolidation mode.

## 1. Installation and configuration

```bash
git clone git@github.com:RaymondTang2003/GraphMem.git Hippocampus
cd Hippocampus
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
npm ci
bash graphmem.sh --help
```

Use Python 3.11 or newer and Node.js 22. Each checkout should have its own virtual environment. Set `GRAPHMEM_PYTHON` to override the launcher interpreter. When running Python modules from a shared environment, set `PYTHONPATH="$PWD/src"` to load this checkout.

| Resource | Configuration |
| --- | --- |
| Generation model | Set `ARK_API_KEY`, `ARK_OPENAI_BASE_URL`, and `ARK_GENERATION_MODEL`. Node summaries use the OpenAI-compatible endpoint. |
| Agent model | Set `ARK_ANTHROPIC_BASE_URL` and the generation model for Replay, consolidation, and built-in query. |
| ClaudeCode.js | Full builds depend on the external runner and its Claude Agent SDK. Several stages currently default to `/example/baseline/ClaudeCode.js`. Daily Replay accepts `GRAPH_CONTEXT_DAILY_AGENT_PATH`; query accepts `--agent-path`. Other build stages need their runner paths adapted when moving to a different host. |
| Embedding model | Optional. Set `ARK_EMBEDDING_MODEL`, the OpenAI-compatible endpoint, and its credentials. Use `--enable-vectors` at build time and `--enable-embedding` at query time. |
| Storage | Use separate writable directories outside the source tree for build and query artifacts. Allow space for source snapshots, Replay outputs, checkpoints, and diagnostics. |

Inject credentials through the deployment environment. Use a model endpoint authorized to process the source data and restrict access to the workspaces, logs, and answers.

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

```bash
NODES_FILE=/srv/hippocampus/sources/team-v1/nodes.jsonl
EDGES_FILE=/srv/hippocampus/sources/team-v1/edges.jsonl
REPLAY_WORKSPACE=/srv/hippocampus/replays/team-v1

# Optional validation and source snapshot without model calls
PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline prepare \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" --construction-language en

bash graphmem.sh build \
  --nodes-file "$NODES_FILE" --edges-file "$EDGES_FILE" \
  --workspace "$REPLAY_WORKSPACE" \
  --construction-language en --progress plain
```

Use the same language and date range for preparation and build. The build generates node summaries, daily, weekly, and monthly Replay, then consolidates the monthly results. Four complete weeks support the first monthly window. The default consolidation mode requires two eligible monthly windows to establish its first state. Check the reported status and coverage for each stage. Use the same source snapshot, dates, and build settings to resume after an interruption.

```text
REPLAY_WORKSPACE/
  manifest.json                    Calendar range, source, and node-summary status
  YYYY-MM-DD_YYYY-MM-DD/           Weekly directory and daily records
  replay-YYYY-MM-DD_YYYY-MM-DD.json Monthly Replay
  replay-final.json                Published consolidated projects and memory
  .pipeline/                       Snapshots, checkpoints, diagnostics, optional vectors
```

Run `bash graphmem.sh build --help` for options. Use the pipeline module's `--help` for individual stages. To backfill vectors for an English workspace:

```bash
PYTHONPATH="$PWD/src" .venv/bin/python -m graph_context_mem.build.pipeline index-vectors \
  --workspace "$REPLAY_WORKSPACE" --construction-language en --vector-stage final
```

See [Calendar workspace](docs/calendar-workspace.md) and [Hierarchical vector indexes](docs/hierarchical-vector-index-2026-10-20.md).

## 3. Query a built workspace

```bash
bash graphmem.sh query --workspace "$REPLAY_WORKSPACE" \
  --agent-path /absolute/path/to/ClaudeCode.js \
  --query 'Summarize the current progress, key decisions, and remaining tasks.'
```

Use `--query-file` for longer tasks and `--enable-embedding` for a workspace with a vector index and configured embeddings. The CLI returns a status and `run_dir`. Successful runs include `answer.md` and `result.json`. Use `bash graphmem.sh run` to build and query in one command.

Other Agents can launch the read-only MCP server over stdio. Change the example paths to your installation.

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

Use `browse` to navigate projects and time windows, `search` to find candidates, `expand` to follow relationships, and `read` to open evidence. Follow the returned references and pagination cursor. Add `--as-of` for a historical cutoff. Vector search requires `--enable-embedding` and embedding settings in the server process. See [MCP retrieval tools](docs/four-tool-retrieval.md).

## 4. Add new context

Publish new source snapshots into separate workspaces. When a record is updated, reuse its ID and include only its latest row in the new input snapshot. Include the history you want the next workspace to serve. Agent deliverables and traces can enter the next snapshot under the same node format, with timestamps and source references.

1. Export the updated input and run `build` in a new workspace.
2. Check stage coverage and read back both a new record and an older record. Check vector availability if enabled.
3. Point new CLI queries or MCP connections at the new workspace. Retain the previous workspace for existing queries and rollback.

Source hashes bind every workspace to its original input. Checkpoints support resuming the same build. When a workspace already contains additional valid monthly results, `merge-months` can continue consolidation if the committed windows are still an identical prefix. See [Incremental monthly consolidation](docs/incremental-pair-merge.md).

## Development

Build logic lives in `src/graph_context_mem/build/`, retrieval in `src/graph_context_mem/retrieval/`, and the Agent and MCP entry points in `src/graph_context_mem/agent/` and `src/graph_context_mem/interfaces/`. Run `PYTHONPATH="$PWD/src" .venv/bin/python -m pytest` for Python tests. See [Source layout](docs/architecture/source-layout.md).

## Acknowledgments

We thank everyone who contributed to Hippocampus through development, testing, and documentation, as well as the maintainers of the open-source tools it relies on.

## Citation

Use the following BibTeX entry to cite the Hippocampus software repository.

```bibtex
@misc{hippocampus,
  title = {Hippocampus: Evolving Agents Require Long-Horizon Memory},
  howpublished = {Software repository},
  url = {https://github.com/RaymondTang2003/GraphMem}
}
```
