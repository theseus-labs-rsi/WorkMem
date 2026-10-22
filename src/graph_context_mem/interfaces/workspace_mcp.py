"""Read-only MCP adapter for a published multi-level Replay workspace.

Lexical startup is deliberately independent of legacy graph indexes and keys.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal
from uuid import uuid4

from mcp.server import MCPServer
from pydantic import Field, StrictBool, StrictInt
from graph_context_mem.common.paths import PROJECT_ROOT


Level = Literal['final', 'month', 'week', 'day', 'node']
Kind = Literal['window', 'summary', 'project', 'memory', 'node']
SearchMode = Literal['lexical', 'semantic', 'hybrid']
MemoryKind = Literal['fact', 'procedure', 'preference', 'experience']
WindowMatch = Literal['overlap', 'contained']
Direction = Literal['in', 'out', 'both']
Limit = Annotated[StrictInt, Field(ge=1, le=50)]
Budget = Annotated[StrictInt, Field(ge=1, le=50000)]
Offset = Annotated[StrictInt, Field(ge=0)]
LineageDepth = Annotated[StrictInt, Field(ge=1, le=5)]
NeighborHops = Annotated[StrictInt, Field(ge=1, le=3)]
TemporalCount = Annotated[StrictInt, Field(ge=0, le=50)]


class PrivateTraceWriter:
    """Opt-in full tool traces, atomically published with private permissions."""

    def __init__(self, directory: str | Path | None, turn_id: str | None = None):
        self.directory = Path(directory).expanduser().resolve() if directory is not None else None
        self.turn_id = turn_id
        self._sequence = 0
        self._lock = Lock()
        if self.directory is not None:
            source_root = PROJECT_ROOT
            if self.directory.is_relative_to(source_root):
                raise ValueError('trace_dir must be outside the source worktree')

    def call(self, tool: str, arguments: dict[str, Any], operation: Any) -> dict[str, Any]:
        started_at = datetime.now(UTC).isoformat()
        try:
            output = operation()
        except Exception as error:
            self._write(tool, arguments, None, 'failed', started_at, str(error))
            raise
        self._write(tool, arguments, output, 'completed', started_at, None)
        return output

    def _write(self, tool, arguments, output, state, started_at, error):
        if self.directory is None:
            return
        with self._lock:
            # mkdir(parents=True, mode=...) applies mode only to the leaf.
            missing = []
            parent = self.directory
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir(mode=0o700, exist_ok=True)
            self.directory.chmod(0o700)
            self._sequence += 1
            trace_id = str(uuid4())
            payload = dict(id=trace_id, turn_id=self.turn_id, sequence=self._sequence,
                tool=tool, input=arguments, output=output, state=state, error=error,
                started_at=started_at, finished_at=datetime.now(UTC).isoformat())
            destination = self.directory / f'{self._sequence:04d}-{tool}-{trace_id}.json'
            descriptor, temporary = tempfile.mkstemp(prefix='.trace-', suffix='.tmp', dir=self.directory)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                    json.dump(payload, stream, ensure_ascii=False, indent=2)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
            finally:
                Path(temporary).unlink(missing_ok=True)


def _call(service, trace_writer, method, arguments):
    # locals() includes these closed-over implementation objects; never log them.
    arguments = {key: value for key, value in arguments.items()
        if key not in {'service', 'trace_writer'}}
    cutoff=getattr(trace_writer,'as_of',None)
    if cutoff is not None and 'as_of' in arguments:
        requested=arguments.get('as_of')
        if requested is not None:
            from datetime import date
            if date.fromisoformat(requested).isoformat()!=requested:raise ValueError('as_of must be YYYY-MM-DD')
        arguments['as_of']=min(requested,cutoff) if requested else cutoff
    return trace_writer.call(method, arguments, lambda: getattr(service, method)(**arguments))


def create_legacy_server(service, trace_dir=None, turn_id=None, as_of=None) -> MCPServer:
    """Expose workspace navigation and persistent-vector tools with flat inputs."""
    server = MCPServer('Replay Workspace')
    trace_writer = PrivateTraceWriter(trace_dir, turn_id)
    if as_of is not None:
        from datetime import date
        if date.fromisoformat(as_of).isoformat()!=as_of:raise ValueError('as_of must be YYYY-MM-DD')
    trace_writer.as_of=as_of
    workspace_root = getattr(getattr(service, 'snapshot', None), 'root', None)
    if (trace_writer.directory is not None and isinstance(workspace_root, (str, Path)) and
            trace_writer.directory.is_relative_to(Path(workspace_root).expanduser().resolve())):
        raise ValueError('trace_dir must be outside the data workspace')

    @server.tool(description='Search the published final layer; absent finals remain not_built.', structured_output=True)
    def search_final(query: str = '', mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'search_final', locals())

    @server.tool(description='Search or browse published monthly Replay records.', structured_output=True)
    def search_months(query: str = '', mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'search_months', locals())

    @server.tool(description='Search or browse published weekly Replay records.', structured_output=True)
    def search_weeks(query: str = '', mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'search_weeks', locals())

    @server.tool(description='Search or browse published daily Replay records.', structured_output=True)
    def search_days(query: str = '', mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'search_days', locals())

    @server.tool(description='Search source nodes; raw content is opt-in and independently bounded.', structured_output=True)
    def search_nodes(query: str = '', mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap',
        node_types: list[str] | None = None, include_raw: StrictBool = False,
        raw_max_chars: Budget = 4000) -> dict[str, Any]:
        return _call(service, trace_writer, 'search_nodes', locals())

    @server.tool(description='Report snapshot, coverage, layer availability, counts and diagnostics.', structured_output=True)
    def get_index_overview() -> dict[str, Any]:
        return _call(service, trace_writer, 'get_index_overview', {})

    @server.tool(description='Read one exact record; ambiguous identifiers return candidates.', structured_output=True)
    def get_record(ref: str | None = None, level: Level | None = None, id: str | None = None,
        kind: Kind | None = None, view: Literal['summary', 'detail', 'full'] = 'summary',
        offset: Offset = 0, max_chars: Budget = 8000, as_of: str | None = None) -> dict[str, Any]:
        return _call(service, trace_writer, 'get_record', locals())

    @server.tool(description='Browse children, defaulting to the next layer, with shared filters.', structured_output=True)
    def list_children(parent_ref: str, target_level: Level | None = None,
        query: str = '', mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'list_children', locals())

    @server.tool(description='Follow record sources and upper-layer memberships.', structured_output=True)
    def get_lineage(ref: str, direction: Literal['parents', 'children', 'both'] = 'both', depth: LineageDepth = 1,
        project_ids: list[str] | None = None, start_date: str | None = None, end_date: str | None = None,
        within_ref: str | None = None, limit: Limit = 10, cursor: str | None = None,
        max_chars: Budget = 8000, as_of: str | None = None,
        window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'get_lineage', locals())

    @server.tool(description='Start with list_projects() to get ALL eligible projects at the highest available layer in one compact catalog (id, title, brief summary). Omit limit/max_chars/cursor for full catalog. Explicit pagination or detail view retains bounded pages.', structured_output=True)
    def list_projects(level: Level | None = None, view: Literal['compact','detail'] = 'compact', start_date: str | None = None, end_date: str | None = None,
        within_ref: str | None = None, limit: Limit | None = None, cursor: str | None = None,
        max_chars: Budget | None = None, as_of: str | None = None,
        window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'list_projects', locals())

    @server.tool(description='Discover project identifiers, names, aliases and historical context.', structured_output=True)
    def search_projects(query: str = '', level: Level | None = None, mode: SearchMode = 'lexical',
        project_ids: list[str] | None = None, start_date: str | None = None, end_date: str | None = None,
        within_ref: str | None = None, limit: Limit = 10, cursor: str | None = None,
        max_chars: Budget = 8000, as_of: str | None = None,
        window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'search_projects', locals())

    @server.tool(description='Read project source nodes; ambiguous names return project candidates.', structured_output=True)
    def list_project_nodes(project_id: str | None = None, project_name: str | None = None,
        level: Level | None = None, query: str = '', mode: SearchMode = 'lexical', view: Literal['compact','detail'] = 'compact',
        node_types: list[str] | None = None, include_raw: StrictBool = False, raw_max_chars: Budget = 4000,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'list_project_nodes', locals())

    @server.tool(description='Search memory with its actual status and applicability conditions.', structured_output=True)
    def search_memory(query: str = '', memory_kinds: list[MemoryKind] | None = None, level: Level | None = None,
        task_context: dict[str, Any] | None = None, statuses: list[str] | None = None,
        mode: SearchMode = 'lexical', project_ids: list[str] | None = None,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'search_memory', locals())

    @server.tool(description='List real source and derived relationships with provenance.', structured_output=True)
    def list_relations(ref: str | None = None, node_id: str | None = None, project_id: str | None = None,
        relation_types: list[str] | None = None, direction: Direction = 'both',
        project_ids: list[str] | None = None, start_date: str | None = None, end_date: str | None = None,
        within_ref: str | None = None, limit: Limit = 10, cursor: str | None = None,
        max_chars: Budget = 8000, as_of: str | None = None,
        window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'list_relations', locals())

    @server.tool(description='Retrieve graph or temporal neighbors within the requested scope.', structured_output=True)
    def get_neighbors(node_id: str, mode: Literal['graph', 'temporal', 'time'] = 'graph',
        hops: NeighborHops = 1, direction: Direction = 'both', relation_types: list[str] | None = None,
        project_ids: list[str] | None = None, node_types: list[str] | None = None,
        before: TemporalCount = 5, after: TemporalCount = 5, include_raw: StrictBool = False, raw_max_chars: Budget = 4000,
        start_date: str | None = None, end_date: str | None = None, within_ref: str | None = None,
        limit: Limit = 10, cursor: str | None = None, max_chars: Budget = 8000,
        as_of: str | None = None, window_match: WindowMatch = 'overlap') -> dict[str, Any]:
        return _call(service, trace_writer, 'get_neighbors', locals())

    @server.tool(description='Read the full original text/JSON by default. Set max_chars explicitly only for bounded pages. Oversized full sources return content_too_large, never a silent prefix.', structured_output=True)
    def read_node_content(node_id: str | None = None, ref: str | None = None, offset: Offset = 0, max_chars: Budget | None = None,
        format: Literal['text', 'json'] = 'text', section_id: str | None = None,
        as_of: str | None = None) -> dict[str, Any]:
        return _call(service, trace_writer, 'read_node_content', locals())

    @server.tool(description='Read multiple original nodes with bounded output. Follow next_cursor with unchanged node_ids, max_chars and as_of until null; items identify exact node/body offsets, not summaries.',structured_output=True)
    def read_node_contents(node_ids: Annotated[list[str],Field(min_length=1,max_length=20)],
        cursor: str | None = None,max_chars: Budget = 24000,as_of: str | None = None) -> dict[str,Any]:
        return _call(service,trace_writer,'read_node_contents',locals())

    @server.tool(description='Browse or search all original text sections of a node, including sections beyond the first twenty. Previews are not full evidence; follow returned read action.',structured_output=True)
    def list_node_sections(node_id: str | None = None,ref: str | None = None,query: str = '',
        limit: Limit = 50,cursor: str | None = None,max_chars: Budget = 8000,as_of: str | None = None) -> dict[str,Any]:
        return _call(service,trace_writer,'list_node_sections',locals())

    @server.tool(description='Search prebuilt persistent vectors across full source chunks and hierarchical summaries; returns exact evidence and navigation references. Does not embed documents at query time.',structured_output=True)
    def search_vectors(query: str, kinds: list[Literal['node_chunk','node_summary','node_top_summary','day_summary','week_summary','month_summary','project','memory']] | None = None,
        levels: list[Level] | None = None,project_ids: list[str] | None = None,memory_kinds: list[MemoryKind] | None = None,
        statuses: list[str] | None = None,start_date: str | None = None,end_date: str | None = None,as_of: str | None = None,
        limit: Limit = 10,cursor: str | None = None,max_chars: Budget = 8000) -> dict[str,Any]:
        return _call(service,trace_writer,'search_vectors',locals())

    @server.tool(description='Read an exact indexed passage or page through all hierarchical memberships. Text offsets are local to the passage; read_node_content action uses the source-section offset.',structured_output=True)
    def get_vector_record(document_id: str,view: Literal['text','links'] = 'text',offset: Offset = 0,
        limit: Limit = 50,max_chars: Budget = 8000,as_of: str | None = None) -> dict[str,Any]:
        return _call(service,trace_writer,'get_vector_record',locals())

    return server


def create_server(service, trace_dir=None, turn_id=None, as_of=None) -> MCPServer:
    """New answering Agents receive exactly browse/search/read/expand."""
    from graph_context_mem.interfaces.context_mcp import create_context_server
    return create_context_server(service, trace_dir=trace_dir, turn_id=turn_id, as_of=as_of)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Read-only Replay workspace MCP over stdio')
    parser.add_argument('--workspace', default=os.environ.get('GRAPH_CONTEXT_REPLAY_WORKSPACE'))
    parser.add_argument('--dataset', default=None)
    parser.add_argument('--enable-embedding', action='store_true', help='Explicitly enable embedding requests')
    parser.add_argument('--as-of',default=None,help='Task visibility cutoff; tools may narrow but cannot relax it')
    parser.add_argument('--trace-dir', type=Path, default=None)
    parser.add_argument('--vector-index',type=Path,default=None)
    parser.add_argument('--final-store',type=Path,default=os.environ.get('GRAPH_CONTEXT_FINAL_STORE'))
    args = parser.parse_args(argv)
    if not args.workspace:
        parser.error('--workspace or GRAPH_CONTEXT_REPLAY_WORKSPACE is required')
    provider = None
    if args.enable_embedding:
        from graph_context_mem.providers.embeddings import EmbeddingConfig, OpenAICompatibleEmbeddingProvider
        provider = OpenAICompatibleEmbeddingProvider(EmbeddingConfig.from_env())
    from graph_context_mem.retrieval.service import ReplayWorkspaceService
    service = ReplayWorkspaceService(Path(args.workspace), dataset=args.dataset, embedding_provider=provider,
        vector_path=args.vector_index,final_store=args.final_store)
    create_server(service, trace_dir=args.trace_dir,
        turn_id=os.environ.get('GRAPH_CONTEXT_TURN_ID'),as_of=args.as_of).run('stdio')




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_workspace_mcp')
del _preserve_public_identity

if __name__ == '__main__':
    main()
