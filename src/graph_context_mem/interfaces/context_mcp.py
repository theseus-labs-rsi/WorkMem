"""Four workspace tools for new answering Agents."""
from __future__ import annotations
from pathlib import Path
from typing import Annotated, Any, Literal
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator
from graph_context_mem.retrieval.tools import ContextTools

Level = Literal['final', 'month', 'week', 'day', 'node']
Kind = Literal['window', 'summary', 'project', 'memory', 'node', 'section', 'passage']
MemoryKind = Literal['fact', 'procedure', 'preference', 'experience']
Limit = Annotated[StrictInt, Field(ge=1, le=50)]
Budget = Annotated[StrictInt, Field(ge=1, le=50000)]
Depth = Annotated[StrictInt, Field(ge=1, le=3)]
Refs = Annotated[list[StrictStr], Field(min_length=1, max_length=20)]
Relation = Literal['sources', 'derived', 'graph', 'temporal']
# Only our static, data-free validation text is safe to expose. Other exceptions
# keep MCP's default masking and their private trace; never unmask arbitrary
# provider/index/filesystem ValueErrors just to help the model retry.
SAFE_REQUEST_ERRORS = {
    'Copy an exact returned ref',
    'Unknown ref or different workspace snapshot',
    'Invalid ref or different workspace snapshot',
    'Unknown ref kind',
    'Read ref is not content or is outside visibility',
    'within must identify a concrete record',
    'Time granularities belong in scope.levels, not scope.kinds; input was not changed',
    'Duplicate refs',
}


class TaskContext(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    entities: StrictStr | list[StrictStr] | None = None
    project_ids: StrictStr | list[StrictStr] | None = None
    task_types: StrictStr | list[StrictStr] | None = None
    stage: StrictStr | list[StrictStr] | None = None
    deliverable_type: StrictStr | list[StrictStr] | None = None
    audience: StrictStr | list[StrictStr] | None = None


class Scope(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    within: StrictStr | None = None
    kinds: list[Kind] | None = Field(default=None, description='Record types, not time granularities. Use levels for final/month/week/day/node.')
    levels: list[Level] | None = Field(default=None, description='Time/index layer. For original nodes include node or omit levels.')
    memory_kinds: list[MemoryKind] | None = None
    node_types: list[StrictStr] | None = None
    start_date: StrictStr | None = None
    end_date: StrictStr | None = None
    as_of: StrictStr | None = None
    statuses: list[StrictStr] | None = None
    task_context: TaskContext | None = None

    @field_validator('kinds', mode='before')
    @classmethod
    def no_temporal_kinds(cls, value):
        if isinstance(value, list) and any(isinstance(v, str) and v in {'final', 'month', 'week', 'day'} for v in value):
            raise ValueError('Time granularities belong in scope.levels, not scope.kinds; input was not changed')
        return value


def create_context_server(service, trace_dir=None, turn_id=None, as_of=None):
    from graph_context_mem.interfaces.workspace_mcp import PrivateTraceWriter
    api = ContextTools(service, as_of=as_of)
    writer = PrivateTraceWriter(trace_dir, turn_id)
    root = getattr(getattr(service, 'snapshot', None), 'root', None)
    if writer.directory is not None and isinstance(root, (str, Path)) and writer.directory.is_relative_to(Path(root).resolve()):
        raise ValueError('trace_dir must be outside the data workspace')
    server = MCPServer('Workspace Context')

    def invoke(name, args):
        if isinstance(args.get('scope'), Scope):
            args['scope'] = args['scope'].model_dump(exclude_none=True)
        try:
            return writer.call(name, args, lambda: getattr(api, name)(**args))
        except ValueError as error:
            message = str(error)
            if message.startswith('CURSOR_RESTART_REQUIRED:') or message in SAFE_REQUEST_ERRORS:
                raise ToolError(message) from error
            raise

    @server.tool(description='Browse root catalogs, project members, time-window children or original sections. Copy returned refs. Summaries are navigation, not original evidence.', structured_output=True)
    def browse(ref: StrictStr | None = None, scope: Scope | None = None, limit: Limit = 20,
               cursor: StrictStr | None = None, max_chars: Budget = 16000) -> dict[str, Any]:
        return invoke('browse', dict(ref=ref, scope=scope, limit=limit, cursor=cursor, max_chars=max_chars))

    @server.tool(description='Search keyword and prebuilt vector channels together. Returns keyword_matches and deduplicated vector_supplements. limit is per channel; scope is shared. Reports degraded or incomplete coverage. Never builds indexes.', structured_output=True)
    def search(query: StrictStr, scope: Scope | None = None, limit: Limit = 10,
               cursor: StrictStr | None = None, max_chars: Budget = 24000) -> dict[str, Any]:
        return invoke('search', dict(query=query, scope=scope, limit=limit, cursor=cursor, max_chars=max_chars))

    @server.tool(description='Read exact refs: originals, derived records or passages. Omit max_chars for the model character ceiling; responses are also byte-bounded. Follow next_cursor with unchanged refs/format/max_chars until null to obtain all content. content_type distinguishes originals, derived records and excerpts. source_refs point directly to originals.', structured_output=True)
    def read(refs: Refs, cursor: StrictStr | None = None, max_chars: Budget | None = None,
             format: Literal['text', 'json'] = 'text') -> dict[str, Any]:
        return invoke('read', dict(refs=refs, cursor=cursor, max_chars=max_chars, format=format))

    @server.tool(description='Expand sources, derived memberships, graph or temporal neighbors. Returns records and relationship evidence; proximity and membership are not causation. Read originals separately.', structured_output=True)
    def expand(refs: Refs, relations: list[Relation] | None = None, depth: Depth = 1,
               scope: Scope | None = None, limit: Limit = 20, cursor: StrictStr | None = None,
               max_chars: Budget = 16000) -> dict[str, Any]:
        return invoke('expand', dict(refs=refs, relations=relations, depth=depth, scope=scope,
                                    limit=limit, cursor=cursor, max_chars=max_chars))
    # MCP's generated argument models otherwise silently ignore unknown fields.
    # Tighten only this server's four local models, not the framework's base class.
    for tool in server._tool_manager.list_tools():
        tool.fn_metadata.arg_model.model_config['extra'] = 'forbid'
        tool.fn_metadata.arg_model.model_rebuild(force=True)
        tool.parameters = tool.fn_metadata.arg_model.model_json_schema(by_alias=True)
    return server
