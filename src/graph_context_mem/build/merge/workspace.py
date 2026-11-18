"""Calendar publication adapter around native serial Project Evolution storage."""
from __future__ import annotations

from pathlib import Path
import tempfile

from graph_context_mem.build.workspace import atomic_json, load_workspace, private_directory, read_object, workspace_lock
from graph_context_mem.build.merge.runner import ProjectEvolutionConfig, run_project_evolution
from graph_context_mem.storage.revisions import digest, load_current_state
from graph_context_mem.build.month.workspace import _current_months, _error
from graph_context_mem.storage.node_references import compact_state
from graph_context_mem.observability.progress import phase


def merge_workspace_months(workspace, *, agent=None, timeout_seconds=1800,
                           merge_mode='incremental_single', timeout_retries=3, construction_language='zh'):
    """Resume committed state after timeouts, at most three additional attempts."""
    from graph_context_mem.build.language import check_workspace_language, check_agent_language
    with workspace_lock(workspace) as root:
        check_workspace_language(read_object(root / 'manifest.json'), construction_language)
        check_agent_language(agent, construction_language)
    from graph_context_mem.build.merge.timeout_retry import run_merge_with_timeout_retries
    return run_merge_with_timeout_retries(workspace,
        lambda: _merge_workspace_months_once(workspace, agent=agent,
            timeout_seconds=timeout_seconds, merge_mode=merge_mode, construction_language=construction_language),
        timeout_retries=timeout_retries, agent=agent)


def _merge_workspace_months_once(workspace, *, agent=None, timeout_seconds=1800, merge_mode='incremental_single',
                                 construction_language='zh'):
    """Publish only the native committed prefix, preserving revisions on failure."""
    from graph_context_mem.build.language import check_workspace_language, check_agent_language
    ProjectEvolutionConfig(timeout_seconds=timeout_seconds, merge_mode=merge_mode, construction_language=construction_language)
    with workspace_lock(workspace) as root:
        manifest = read_object(root / 'manifest.json')
        check_workspace_language(manifest, construction_language)
        check_agent_language(agent, construction_language)
        private = private_directory(root / '.pipeline/project-evolution')
        runs = private_directory(private / 'runs')
        run = Path(tempfile.mkdtemp(prefix='run-', dir=runs))
        stage = {'status': 'running', 'published_current': False, 'processed_window_ids': [],
            'pending_window_ids': [], 'current_revision': None, 'run_report_path': str(run / 'report.json')}
        manifest['project_evolution'] = stage

        def save():
            atomic_json(run / 'report.json', stage)
            atomic_json(root / 'manifest.json', manifest)

        save()
        try:
            phase('验证月度 Replay 来源')
            manifest, daily_nodes, daily_edges = load_workspace(root)
            values, metadata, monthly_config, uncovered = _current_months(root, manifest, daily_nodes, daily_edges)
        except Exception as error:
            stage.update(status='blocked', error_log_path=_error(private, error, agent))
            manifest['project_evolution'] = stage
            save()
            return stage
        try:
            phase('读取历史合并状态')
            prior = load_current_state(private)
            observed = {w['id']: digest(w) for w in values}
            prefix = prior['processed_window_ids']
            conflict = (prefix != [w['id'] for w in values[:len(prefix)]]
                or any(observed.get(k) != v for k, v in prior['source_fingerprints'].items())
                or prior['config'] is not None and (prior['config']['monthly_step_days'] != monthly_config.step_days
                    or prior['config'].get('merge_mode', 'legacy') != merge_mode))
            if conflict:
                raise ValueError('Committed monthly source or schedule conflict; preserve prior revision')
        except Exception as error:
            stage.update(status='conflict', error_log_path=_error(private, error, agent))
            manifest['project_evolution'] = stage
            save()
            return stage
        result = run_project_evolution(values, monthly_run=metadata, output_dir=private, agent=agent,
            config=ProjectEvolutionConfig(monthly_step_days=monthly_config.step_days,
                timeout_seconds=timeout_seconds, merge_mode=merge_mode, construction_language=construction_language))
        stage.update(result, uncovered_date_ranges=uncovered)
        # Uncovered calendar dates remain waiting even when every full window is processed.
        if uncovered and stage['status'] == 'complete':
            stage['status'] = 'waiting'
        try:
            if stage['status'] in {'complete', 'waiting'} and stage['current_revision']:
                current = load_current_state(private)
                view = compact_state({key: current[key] for key in ('summary', 'memory', 'projects', 'project_relations', 'nodes')})
                view.update(status=stage['status'], revision=stage['current_revision'],
                    processed_window_ids=stage['processed_window_ids'], pending_window_ids=stage['pending_window_ids'],
                    uncovered_date_ranges=uncovered)
                atomic_json(root / 'replay-final.json', view)
                stage['published_current'] = True
                stage['result_path'] = str(root / 'replay-final.json')
        except Exception as error:
            stage.update(status='failed', published_current=False, error_log_path=_error(private, error, agent))
        manifest['project_evolution'] = stage
        save()
        return stage


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.workspace_project_evolution')
del _preserve_public_identity
