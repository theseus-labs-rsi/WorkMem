"""Lazy, identity-preserving imports for the pre-layered public module paths.

The loader returns the canonical module, rather than executing its source a
second time. get_code additionally supports old ``python -m`` commands.
"""
import importlib
import importlib.abc
import importlib.util
import sys
from types import FunctionType


def preserve_public_identity(namespace, old_name):
    """Keep persisted callable/type names stable without mutating dependencies."""
    canonical_name = namespace['__name__']
    if canonical_name == ALIASES.get(old_name):
        # Public __module__ names must resolve immediately for typing/inspect,
        # including when callers import only the canonical path. Bind existing
        # parents too (a legacy package can still be initializing its children).
        parts = old_name.split('.')
        for length in range(2, len(parts) + 1):
            alias = '.'.join(parts[:length])
            module = sys.modules.get(ALIASES.get(alias, alias))
            if module is None:
                continue
            sys.modules[alias] = module
            parent_name, _, child_name = alias.rpartition('.')
            parent = sys.modules.get(parent_name)
            if parent is not None:
                setattr(parent, child_name, module)
    missing = object()
    for value in tuple(namespace.values()):
        if isinstance(value, (type, FunctionType)) and value.__module__ == canonical_name:
            # Python 3.13+ removes this own class metadata on __module__ writes.
            # Preserve only an own value; inherited line metadata is not ours.
            first_line = vars(value).get('__firstlineno__', missing) if isinstance(value, type) else missing
            value.__module__ = old_name
            if first_line is not missing:
                value.__firstlineno__ = first_line


def callable_source_identity(function):
    """Undo only relocation import spans in source-bound legacy checkpoints.

    All non-import bytes remain significant, including prompt text and logic.
    This is intentionally separate from the code used to execute the callable.
    """
    import ast
    import inspect
    import textwrap

    source = inspect.getsource(function)
    if function.__module__ not in ALIASES:
        return source
    original_package = function.__module__.rpartition('.')[0]
    previous_names = {canonical: old for old, canonical in ALIASES.items()}
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    parsed_source = textwrap.dedent(source)
    parsed_lines = parsed_source.splitlines(keepends=True)
    indentation = [len(line) - len(parsed) for line, parsed in zip(lines, parsed_lines)]
    edits = []
    for node in ast.walk(ast.parse(parsed_source)):
        if not isinstance(node, ast.ImportFrom) or node.level or node.module not in previous_names:
            continue
        previous = previous_names[node.module]
        if not previous.startswith(original_package + '.'):
            continue
        previous = '.' + previous[len(original_package) + 1:]
        start = offsets[node.lineno - 1] + indentation[node.lineno - 1] + node.col_offset
        end = offsets[node.end_lineno - 1] + indentation[node.end_lineno - 1] + node.end_col_offset
        segment = source[start:end]
        edits.append((start, end, 'from ' + previous + ' ' + segment[segment.index('import'):]))
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    return source


class _AliasLoader(importlib.abc.Loader):
    def __init__(self, alias, canonical):
        self.alias = alias
        self.canonical = canonical
        self._canonical_spec = None

    def create_module(self, spec):
        module = importlib.import_module(self.canonical)
        self._canonical_spec = module.__spec__
        return module

    def exec_module(self, module):
        # importlib sets __spec__ to the alias spec even on an existing module.
        # Retain the canonical loader so reload/pickle/introspection stay stable.
        module.__spec__ = self._canonical_spec

    def get_code(self, fullname):
        spec = importlib.util.find_spec(self.canonical)
        return spec.loader.get_code(self.canonical)

    def get_filename(self, fullname):
        return importlib.util.find_spec(self.canonical).origin

    def is_package(self, fullname):
        return importlib.util.find_spec(self.canonical).submodule_search_locations is not None


class _AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        canonical = ALIASES.get(fullname)
        if canonical is None:
            return None
        loader = _AliasLoader(fullname, canonical)
        return importlib.util.spec_from_loader(fullname, loader, is_package=loader.is_package(fullname))


def install():
    if not any(isinstance(finder, _AliasFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _AliasFinder())


ALIASES = {
    'graph_context_mem.artifact_store': 'graph_context_mem.legacy.artifact_store',
    'graph_context_mem.best_first': 'graph_context_mem.retrieval.best_first',
    'graph_context_mem.build_progress': 'graph_context_mem.observability.progress',
    'graph_context_mem.cli': 'graph_context_mem.interfaces.cli',
    'graph_context_mem.compat_index': 'graph_context_mem.legacy.compat_index',
    'graph_context_mem.config': 'graph_context_mem.common.config',
    'graph_context_mem.construction': 'graph_context_mem.legacy.construction',
    'graph_context_mem.content_status': 'graph_context_mem.common.content_status',
    'graph_context_mem.context_package': 'graph_context_mem.legacy.context_package',
    'graph_context_mem.daily_replay': 'graph_context_mem.build.day.runner',
    'graph_context_mem.daily_replay_agent': 'graph_context_mem.build.day.agent',
    'graph_context_mem.daily_replay_migration': 'graph_context_mem.maintenance.daily_replay_migration',
    'graph_context_mem.daily_replay_prompt': 'graph_context_mem.build.day.prompt',
    'graph_context_mem.daily_replay_schema': 'graph_context_mem.build.day.schema',
    'graph_context_mem.derived_index': 'graph_context_mem.legacy.derived_index',
    'graph_context_mem.derived_models': 'graph_context_mem.legacy.derived_models',
    'graph_context_mem.embeddings': 'graph_context_mem.providers.embeddings',
    'graph_context_mem.evolution_builder': 'graph_context_mem.legacy.evolution_builder',
    'graph_context_mem.evolution_recovery': 'graph_context_mem.legacy.evolution_recovery',
    'graph_context_mem.feedback': 'graph_context_mem.legacy.feedback',
    'graph_context_mem.filtered_index': 'graph_context_mem.legacy.filtered_index',
    'graph_context_mem.generation': 'graph_context_mem.providers.generation',
    'graph_context_mem.graph_workspace': 'graph_context_mem.build.workspace',
    'graph_context_mem.graphmem_entry': 'graph_context_mem.interfaces.graphmem_entry',
    'graph_context_mem.hierarchical_documents': 'graph_context_mem.retrieval.vector.documents',
    'graph_context_mem.hierarchical_vectors': 'graph_context_mem.retrieval.vector.hierarchical',
    'graph_context_mem.index': 'graph_context_mem.legacy.index',
    'graph_context_mem.index_core': 'graph_context_mem.legacy.index_core',
    'graph_context_mem.loader': 'graph_context_mem.common.loader',
    'graph_context_mem.mcp_server': 'graph_context_mem.interfaces.mcp_server',
    'graph_context_mem.memory': 'graph_context_mem.legacy.memory',
    'graph_context_mem.memory.base': 'graph_context_mem.legacy.memory.base',
    'graph_context_mem.memory.experience_builder': 'graph_context_mem.legacy.memory.experience_builder',
    'graph_context_mem.memory.fact_builder': 'graph_context_mem.legacy.memory.fact_builder',
    'graph_context_mem.memory.models': 'graph_context_mem.legacy.memory.models',
    'graph_context_mem.memory.preference_builder': 'graph_context_mem.legacy.memory.preference_builder',
    'graph_context_mem.memory.procedure_builder': 'graph_context_mem.legacy.memory.procedure_builder',
    'graph_context_mem.memory.quarantine': 'graph_context_mem.legacy.memory.quarantine',
    'graph_context_mem.memory.reconciler': 'graph_context_mem.legacy.memory.reconciler',
    'graph_context_mem.memory.store': 'graph_context_mem.legacy.memory.store',
    'graph_context_mem.memory_dedup': 'graph_context_mem.build.merge.memory_dedup',
    'graph_context_mem.memory_references': 'graph_context_mem.legacy.memory_references',
    'graph_context_mem.models': 'graph_context_mem.common.models',
    'graph_context_mem.monthly_replay': 'graph_context_mem.build.month.runner',
    'graph_context_mem.monthly_replay_agent': 'graph_context_mem.build.month.agent',
    'graph_context_mem.monthly_replay_prompt': 'graph_context_mem.build.month.prompt',
    'graph_context_mem.monthly_replay_recovery': 'graph_context_mem.build.month.recovery',
    'graph_context_mem.monthly_replay_repair': 'graph_context_mem.build.month.repair',
    'graph_context_mem.native_agent_trace': 'graph_context_mem.agent.native_trace',
    'graph_context_mem.navigation': 'graph_context_mem.legacy.navigation',
    'graph_context_mem.navigation_snapshot': 'graph_context_mem.legacy.navigation_snapshot',
    'graph_context_mem.node_summary': 'graph_context_mem.build.node.cli',
    'graph_context_mem.node_summary_builder': 'graph_context_mem.build.node.builder',
    'graph_context_mem.node_summary_models': 'graph_context_mem.build.node.models',
    'graph_context_mem.node_summary_pipeline': 'graph_context_mem.build.node.pipeline',
    'graph_context_mem.node_summary_prompts': 'graph_context_mem.build.node.prompts',
    'graph_context_mem.node_text': 'graph_context_mem.common.node_text',
    'graph_context_mem.project_evolution': 'graph_context_mem.build.merge.runner',
    'graph_context_mem.project_evolution_contract': 'graph_context_mem.build.merge.contract',
    'graph_context_mem.project_evolution_delta': 'graph_context_mem.build.merge.delta',
    'graph_context_mem.project_evolution_delta_prompt': 'graph_context_mem.build.merge.delta_prompt',
    'graph_context_mem.project_evolution_incremental': 'graph_context_mem.build.merge.incremental',
    'graph_context_mem.project_evolution_prompt': 'graph_context_mem.build.merge.prompt',
    'graph_context_mem.project_evolution_relations': 'graph_context_mem.build.merge.relations',
    'graph_context_mem.project_evolution_state': 'graph_context_mem.build.merge.state',
    'graph_context_mem.project_evolution_store': 'graph_context_mem.storage.revisions',
    'graph_context_mem.project_evolution_validation': 'graph_context_mem.build.merge.validation',
    'graph_context_mem.project_summaries': 'graph_context_mem.storage.summaries',
    'graph_context_mem.prompts': 'graph_context_mem.legacy.prompts',
    'graph_context_mem.query_models': 'graph_context_mem.legacy.query_models',
    'graph_context_mem.query_router': 'graph_context_mem.legacy.query_router',
    'graph_context_mem.replay_builder': 'graph_context_mem.legacy.replay_builder',
    'graph_context_mem.replay_node_references': 'graph_context_mem.storage.node_references',
    'graph_context_mem.replay_references': 'graph_context_mem.storage.references',
    'graph_context_mem.replay_summary': 'graph_context_mem.storage.replay_summary',
    'graph_context_mem.replay_workspace_catalog': 'graph_context_mem.retrieval.catalog',
    'graph_context_mem.replay_workspace_mcp': 'graph_context_mem.interfaces.workspace_mcp',
    'graph_context_mem.replay_workspace_service': 'graph_context_mem.retrieval.service',
    'graph_context_mem.retrieval_engine': 'graph_context_mem.legacy.retrieval_engine',
    'graph_context_mem.retrieval_types': 'graph_context_mem.retrieval.types',
    'graph_context_mem.unified_retrieval': 'graph_context_mem.legacy.unified_retrieval',
    'graph_context_mem.vector_service': 'graph_context_mem.retrieval.vector.service',
    'graph_context_mem.vector_sources': 'graph_context_mem.retrieval.vector.sources',
    'graph_context_mem.weekly_replay': 'graph_context_mem.build.week.runner',
    'graph_context_mem.weekly_replay_prompt': 'graph_context_mem.build.week.prompt',
    'graph_context_mem.weekly_replay_recovery': 'graph_context_mem.build.week.recovery',
    'graph_context_mem.windowing': 'graph_context_mem.legacy.windowing',
    'graph_context_mem.workspace_agent': 'graph_context_mem.agent.runner',
    'graph_context_mem.workspace_agent_prompt': 'graph_context_mem.agent.prompt',
    'graph_context_mem.workspace_agent_prompt_zh': 'graph_context_mem.agent.prompt_zh',
    'graph_context_mem.workspace_daily_replay': 'graph_context_mem.build.day.workspace',
    'graph_context_mem.workspace_monthly_replay': 'graph_context_mem.build.month.workspace',
    'graph_context_mem.workspace_pipeline': 'graph_context_mem.build.pipeline',
    'graph_context_mem.workspace_project_evolution': 'graph_context_mem.build.merge.workspace',
    'graph_context_mem.workspace_vectors': 'graph_context_mem.retrieval.vector.store',
    'graph_context_mem.workspace_weekly_replay': 'graph_context_mem.build.week.workspace',
}
