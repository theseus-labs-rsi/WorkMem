"""Merge monthly windows singly after a two-window bootstrap by default."""
from dataclasses import dataclass
import argparse
import copy
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import traceback
import uuid
from types import SimpleNamespace

from graph_context_mem.build.month.runner import _json, _read_json, _write, _public_results, _redact
from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
from graph_context_mem.build.merge.prompt import build_prompt, PROJECT_REUSE_SYSTEM_PROMPT
from graph_context_mem.build.merge.state import source_index, build_catalogs, transition
from graph_context_mem.build.merge.memory_dedup import validate_and_deduplicate
from graph_context_mem.storage.node_references import compact_replay, compact_state, node_digest, node_catalog as index_nodes
from graph_context_mem.storage.revisions import (commit, current_revision, digest, load_current_state,
    load_project_views, private_dir, safe_path, writer_lock)


@dataclass(frozen=True)
class ProjectEvolutionConfig:
    monthly_step_days: int = 14
    timeout_seconds: int = 1800
    finalize_tail: bool = False
    merge_mode: str = 'incremental_single'
    max_corrections: int = 5
    max_regenerations: int = 3
    construction_language: str = 'zh'

    def __post_init__(self):
        from graph_context_mem.build.language import validate_language
        validate_language(self.construction_language)
        if self.merge_mode not in ('legacy', 'incremental_pairs', 'incremental_single'):
            raise ValueError('merge_mode must be legacy, incremental_pairs or incremental_single')
        for field in ('max_corrections', 'max_regenerations'):
            if type(getattr(self, field)) is not int or getattr(self, field) < 0:
                raise ValueError(f'{field} must be nonnegative integer')
        if type(self.finalize_tail) is not bool:
            raise ValueError('finalize_tail must be bool')
        for name in ('monthly_step_days', 'timeout_seconds'):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f'{name} must be positive integer')
        if self.monthly_step_days % 7:
            raise ValueError('monthly_step_days must be multiple of 7')


class ClaudeCodeProjectEvolutionAgent(ClaudeCodeMonthlyAgent):
    generation_stage = 'monthly_merge'
    description = 'Serial project evolution'
    task_name = 'Project Evolution'
    result_filename = 'project-evolution-result.json'
    system_prompt = PROJECT_REUSE_SYSTEM_PROMPT


def _barrier(windows, monthly_run):
    if not isinstance(monthly_run, dict) or not isinstance(monthly_run.get('windows'), list):
        raise ValueError('monthly_run.windows completion metadata required')
    expected, actual = {}, {w['id']: w for w in windows}
    reasons = []
    for row in monthly_run['windows']:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or row['id'] in expected:
            raise ValueError('Invalid/duplicate monthly_run window metadata')
        ident = row['id']; expected[ident] = row
        if row.get('status') not in ('passed', 'empty'):
            reasons.append(dict(window_id=ident, reason='monthly window not passed/empty'))
        if ident not in actual:
            reasons.append(dict(window_id=ident, reason='monthly result missing'))
            continue
        window = actual[ident]
        for key in ('start_date', 'end_date', 'week_ids'):
            if row.get(key) != window[key]:
                reasons.append(dict(window_id=ident, reason=f'monthly metadata {key} mismatch'))
        if row.get('status') == 'empty' and window['nodes']:
            reasons.append(dict(window_id=ident, reason='empty status has nodes'))
    for ident in actual.keys() - expected.keys():
        reasons.append(dict(window_id=ident, reason='monthly completion metadata missing'))
    return reasons


def _snapshot(workspace):
    result = {}
    protected = {'previous', 'windows', 'evidence', 'manifest.json', 'catalogs.json', 'current-catalogs.json', 'overview.json', 'prompt.md'}
    for path in workspace.rglob('*'):
        relative = path.relative_to(workspace)
        if path.is_symlink(): raise ValueError(f'Input snapshot symlink: {relative}')
        if relative.parts[0] not in protected: continue
        result[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else 'directory'
    return result


def _workspace(root, prior, windows, catalog, agent, prompt_builder=None, *, construction_language='zh'):
    folder = private_dir(root / 'workspaces' / ('batch-' + uuid.uuid4().hex))
    for name in ('previous', 'windows', 'evidence'): private_dir(folder / name)
    _write(folder / 'previous/state.json', compact_state(prior))
    if prompt_builder is not None:
        _write(folder / 'previous/project-index.json', [{k: copy.deepcopy(p.get(k)) for k in
            ('id', 'name', 'status', 'summary', 'aliases')} for p in prior['projects'] if p['status'] != 'merged'])
        _write(folder / 'previous/memory-index.json', {kind: [{k: copy.deepcopy(m[k]) for k in
            ('id', 'status', 'statement', 'scope') if k in m} for m in rows] for kind, rows in prior['memory'].items()})
    entries = []
    for window in windows:
        directory = private_dir(folder / 'windows' / window['id'])
        for filename, value in [('replay.json', compact_replay(window)), ('summary.md', window['summary']),
            ('memory.json', window['memory']), ('projects.json', window['projects']),
            ('relations.json', window['project_relations'])]:
            _write(directory / filename, value, text=filename.endswith('.md'))
        entries.append(dict(id=window['id'], replay_file=f'windows/{window["id"]}/replay.json'))
    evidence = []
    for ident, node in catalog['nodes'].items():
        filename = hashlib.sha256(ident.encode('utf-8')).hexdigest() + '.json'
        _write(folder / 'evidence' / filename, node)
        evidence.append(dict(node_id=ident, file='evidence/' + filename))
    manifest = dict(schema_version=1, previous_state_file='previous/state.json', windows=entries,
        nodes=evidence, catalogs_file='catalogs.json', overview_file='overview.json')
    overview = dict(previous_summary=prior['summary'], previous_project_index=[{k: p[k] for k in
        ('id', 'name', 'status', 'summary')} for p in prior['projects']], windows=[{k: w[k] for k in
        ('id', 'start_date', 'end_date', 'summary', 'memory', 'projects')} for w in windows])
    light_catalog = {**catalog, 'nodes': {ident: dict(node_id=ident, sha256=node_digest(node),
        file='evidence/' + hashlib.sha256(ident.encode('utf-8')).hexdigest() + '.json')
        for ident, node in catalog['nodes'].items()}}
    _write(folder / 'manifest.json', manifest); _write(folder / 'catalogs.json', light_catalog)
    _write(folder / 'overview.json', overview)
    if prompt_builder is not None:
        selected_ids = {w['id'] for w in windows}
        _write(folder / 'current-catalogs.json', {key: copy.deepcopy(value) if key == 'windows' else
            [r for r in catalog[key] if r['window_id'] in selected_ids]
            for key, value in catalog.items() if key in ('projects', 'memory', 'windows')})
    generation = getattr(agent, 'generation_config', getattr(agent, 'config', None))
    input_limit = getattr(agent, 'prompt_input_limit', None)
    prompt = (prompt_builder or build_prompt)(overview, max_input_chars=input_limit(folder) if callable(input_limit)
                          else getattr(generation, 'max_input_chars', None), construction_language=construction_language)
    _write(folder / 'prompt.md', prompt, text=True)
    return folder, prompt


def _receipt(error, agent, root=None):
    # Fall back to a new private directory when the requested store is unsafe/unusable.
    try:
        directory = private_dir(safe_path(root) / 'failures') if root is not None else None
    except Exception:
        directory = None
    if directory is None:
        directory = Path(tempfile.mkdtemp(prefix='project-evolution-error-'))
    path = directory / (uuid.uuid4().hex + '.json')
    _write(path, {key: _redact(value, agent) for key, value in dict(
        exception_type=type(error).__name__, message=str(error), traceback=traceback.format_exc()).items()})
    return str(path)


def run_project_evolution(monthly_results, *, monthly_run, output_dir, agent=None,
                          config=ProjectEvolutionConfig(), prepare_only=False, node_catalog=None):
    """Return metadata only; failed attempts never replace the published pointer."""
    from graph_context_mem.build.language import check_agent_language
    check_agent_language(agent, config.construction_language)
    if config.merge_mode in ('incremental_pairs', 'incremental_single'):
        from graph_context_mem.build.merge.incremental import run_incremental_project_evolution
        return run_incremental_project_evolution(monthly_results, monthly_run=monthly_run,
            output_dir=output_dir, agent=agent, config=config, prepare_only=prepare_only, node_catalog=node_catalog)
    result = dict(status='failed', blocked_reasons=[], committed_batches=0, reused_batches=0,
        committed_batch_ids=[], reused_batch_ids=[], current_revision=None, processed_window_ids=[],
        pending_window_ids=[], next_batch_window_ids=[], workspace_paths=[], error_paths=[])
    root = Path(output_dir).absolute()
    try:
        with writer_lock(root):
            windows = source_index(monthly_results, config.monthly_step_days, node_catalog)
            reasons = _barrier(windows, monthly_run)
            state = load_current_state(root)
            result.update(current_revision=current_revision(root), processed_window_ids=state['processed_window_ids'])
            if reasons:
                result.update(status='blocked', blocked_reasons=reasons,
                    pending_window_ids=[w['id'] for w in windows if w['id'] not in state['processed_window_ids']])
                return result
            schedule = dict(monthly_step_days=config.monthly_step_days, batch_size=3, stride=2)
            if config.construction_language != 'zh':
                from graph_context_mem.build.language import select_prompt
                schedule['construction_language'] = config.construction_language
                schedule['construction_prompt_sha256'] = hashlib.sha256((select_prompt('merge_system',
                    config.construction_language, '') + select_prompt('merge', config.construction_language, '')).encode()).hexdigest()
            hashes = {w['id']: digest(w) for w in windows}
            if state['config'] is not None and state['config'] != schedule:
                raise ValueError('Committed schedule configuration conflict')
            prefix = state['processed_window_ids']
            if prefix != [w['id'] for w in windows[:len(prefix)]]:
                raise ValueError('Committed source prefix missing or reordered')
            for ident, checksum in state['source_fingerprints'].items():
                if hashes.get(ident) != checksum: raise ValueError(f'Committed monthly source changed: {ident}')
            result.update(reused_batches=len(state['batches']), reused_batch_ids=[b['id'] for b in state['batches']])
            from graph_context_mem.observability.progress import current_stage,merge_schedule,model_name
            progress=current_stage()
            if progress:
                progress.configure(total=merge_schedule(windows,state,'legacy',config.finalize_tail),workers=1,unit='批',
                    **({'model':model_name(agent)} if agent else {}))
                for batch in state['batches']:progress.item(batch['id'],'reused')
            cursor = len(prefix) - 1 if prefix else 0
            while cursor + 3 <= len(windows) or (
                config.finalize_tail and state['batches'] and len(windows) - cursor == 2
                and windows[cursor]['id'] in state['source_fingerprints']
                and windows[cursor + 1]['id'] not in state['source_fingerprints']
            ):
                selected = windows[cursor:cursor + 3]
                batch_ids = [w['id'] for w in selected]
                result['next_batch_window_ids'] = batch_ids
                catalog = build_catalogs(state, selected)
                incoming = [w for w in selected if w['id'] not in state['source_fingerprints']]
                needs_model = any(w['nodes'] for w in incoming)
                if needs_model and not prepare_only and agent is None:
                    agent = ClaudeCodeProjectEvolutionAgent(timeout_seconds=config.timeout_seconds,
                        construction_language=config.construction_language)
                if progress:
                    if agent:progress.configure(model=model_name(agent))
                    progress.phase('等待 Agent 合并' if needs_model else '合并空窗口',item_id=' + '.join(batch_ids))
                from graph_context_mem.build.language import check_agent_language
                check_agent_language(agent, config.construction_language)
                workspace, prompt = _workspace(root, state, selected, catalog, agent,
                    construction_language=config.construction_language)
                result['workspace_paths'].append(str(workspace))
                if prepare_only:
                    result.update(status='prepared', pending_window_ids=[w['id'] for w in windows if w['id'] not in prefix])
                    return result
                if needs_model:
                    before = _snapshot(workspace)
                    try:
                        agent.run(workspace, prompt)
                    finally:
                        for path in workspace.rglob('*'):
                            if not path.is_symlink(): path.chmod(0o700 if path.is_dir() else 0o600)
                    if _snapshot(workspace) != before: raise ValueError('Immutable source snapshot changed during Agent execution')
                    payload = _read_json(workspace / 'project-evolution-result.json')
                else:
                    # Reconstruct a native proposal, retaining controller-owned history in state.
                    payload = dict(summary=state['summary'], project_merges=[],
                        projects=[{k: copy.deepcopy(v) for k, v in project.items()
                            if k not in {'history', 'nodes', 'aliases'}}
                            for project in state['projects'] if project['status'] != 'merged'],
                        memory={kind: [{k: copy.deepcopy(v) for k, v in row.items() if k != 'history'}
                            for row in rows] for kind, rows in state['memory'].items()},
                        project_relations=copy.deepcopy(state['project_relations']))
                if progress:progress.phase('校验合并结果')
                updated, normalized, dedup_report = validate_and_deduplicate(state, payload, catalog)
                _write(workspace / 'project-evolution-deduplicated.json', normalized)
                _write(workspace / 'memory-dedup-report.json', dedup_report)
                updated['config'] = schedule
                updated['processed_window_ids'] = [w['id'] for w in windows[:cursor + len(selected)]]
                updated['source_fingerprints'] = {ident: hashes[ident] for ident in updated['processed_window_ids']}
                ident = 'batch:' + digest(batch_ids)
                updated['batches'].append(dict(id=ident, window_ids=batch_ids))
                if progress:progress.phase('保存不可变修订')
                revision = commit(root, updated)
                if progress:progress.item(ident,'committed',revision=revision,window_ids=batch_ids)
                state = updated
                result['committed_batches'] += 1; result['committed_batch_ids'].append(ident)
                result.update(current_revision=revision, processed_window_ids=state['processed_window_ids'])
                cursor += len(selected) - 1
            pending = [w['id'] for w in windows if w['id'] not in state['processed_window_ids']]
            result.update(status='waiting' if pending or len(windows) < 3 else 'complete', pending_window_ids=pending,
                next_batch_window_ids=[w['id'] for w in windows[cursor:cursor+3]] if pending else [])
    except Exception as error:
        result.update(status='failed', error_paths=[_receipt(error, agent, root)])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('monthly-dir', 'monthly-manifest', 'output-dir'): parser.add_argument('--' + name, required=True)
    parser.add_argument('--monthly-step-days', type=int, default=14)
    parser.add_argument('--timeout-seconds', type=int, default=1800)
    parser.add_argument('--construction-language', choices=('zh', 'en'), default='zh')
    parser.add_argument('--agent-path', default='/example/baseline/ClaudeCode.js')
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--merge-mode', choices=('incremental_pairs', 'incremental_single', 'legacy'), default='incremental_single')
    parser.add_argument('--finalize-tail', action='store_true',
                        help='Finalize a remaining bridge and new window after a committed batch')
    parser.add_argument('--nodes-file', help='Explicit raw node JSONL catalog for reference-only monthly inputs')
    args = parser.parse_args(argv)
    try:
        config = ProjectEvolutionConfig(args.monthly_step_days, args.timeout_seconds, args.finalize_tail,
                                        merge_mode=args.merge_mode, construction_language=args.construction_language)
        windows = _public_results(args.monthly_dir, weekly=True)
        metadata = _read_json(safe_path(args.monthly_manifest))
        nodes = None
        if args.nodes_file:
            path = safe_path(args.nodes_file)
            if not path.is_file(): raise ValueError('nodes-file must be a regular JSONL file')
            import json
            from graph_context_mem.build.month.runner import _unique, _nonfinite, _finite_float
            nodes = index_nodes(json.loads(line, object_pairs_hook=_unique, parse_constant=_nonfinite,
                parse_float=_finite_float) for line in path.read_text(encoding='utf-8').splitlines() if line.strip())
        class Agent:
            def run(self, workspace, prompt):
                return ClaudeCodeProjectEvolutionAgent(args.agent_path, timeout_seconds=args.timeout_seconds,
                    construction_language=args.construction_language).run(workspace, prompt)

            def prompt_input_limit(self, workspace):
                from graph_context_mem.build.month.agent import prompt_content_limit
                from graph_context_mem.build.language import select_prompt, output_instruction
                system = select_prompt('merge_system', args.construction_language, PROJECT_REUSE_SYSTEM_PROMPT)
                if args.construction_language == 'en':
                    system += output_instruction('en')
                return prompt_content_limit(workspace, 'project-evolution-result.json', self.generation_config.max_input_chars,
                                            system_prompt=system)

            @property
            def generation_config(self):
                from graph_context_mem.providers.generation import DEFAULT_MAX_INPUT_CHARS
                return SimpleNamespace(max_input_chars=int(os.environ.get(
                    'ARK_GENERATION_MAX_INPUT_CHARS', str(DEFAULT_MAX_INPUT_CHARS))))
        if args.merge_mode in ('incremental_pairs', 'incremental_single'):
            from graph_context_mem.build.merge.incremental import ClaudeCodeIncrementalProjectEvolutionAgent, DeltaPreparationBudget
            # Let the controller validate/wait before any provider setup when a
            # single-mode bootstrap cannot yet have two source windows.
            defer_single_bootstrap = args.merge_mode == 'incremental_single' and len(windows) < 2
            selected_agent = (DeltaPreparationBudget(args.construction_language) if args.prepare_only else
                ClaudeCodeIncrementalProjectEvolutionAgent(args.agent_path, timeout_seconds=args.timeout_seconds,
                    construction_language=args.construction_language)
                if not defer_single_bootstrap and any(w.get('nodes') or w.get('node_ids') for w in windows) else None)
        else:
            selected_agent = Agent()
        result = run_project_evolution(windows, monthly_run=metadata, output_dir=args.output_dir,
            config=config, agent=selected_agent, prepare_only=args.prepare_only, node_catalog=nodes)
        print(_json(result), end='')
        return 1 if result['status'] in ('blocked', 'failed') else 0
    except Exception as error:
        receipt = _receipt(error, None)
        print(_json(dict(status='failed', error_paths=[receipt])), end='')
        print(f'Project evolution preflight failed ({type(error).__name__}); see private receipt.', file=sys.stderr)
        return 2




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution')
del _preserve_public_identity

if __name__ == '__main__':
    raise SystemExit(main())
