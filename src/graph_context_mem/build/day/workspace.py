"""Replay a verified enriched calendar workspace, without re-summarizing nodes."""
from __future__ import annotations

from graph_context_mem.build.workspace import atomic_json, load_workspace, read_object, workspace_lock
from graph_context_mem.build.day.schema import validate_daily_result


def create_generator(construction_language='zh'):
    from graph_context_mem.build.day.agent import ClaudeCodeDailyReplayAgent
    from graph_context_mem.providers.generation import GenerationConfig
    return ClaudeCodeDailyReplayAgent(GenerationConfig.from_env('daily_replay'), construction_language=construction_language)


class _EmptyGenerator:
    cache_signature = {'provider': 'calendar-empty-days-v1'}

    def generate_json(self, **kwargs):
        raise AssertionError('empty calendar days must not generate')


def replay_workspace(workspace, *, generator=None, config=None):
    """Hold the calendar writer lock through validation, checkpoints and publish.

    Top-level status remains the node stage's status. A day qualifies only after
    this invocation's runner outcome and exact input/output validation succeed.
    Private runner artifacts survive publication failures for zero-call resume.
    """
    from graph_context_mem.build.day.runner import DailyReplayConfig, DailyReplayRunner, _validate

    config = config or DailyReplayConfig(workers=24)
    with workspace_lock(workspace) as root:
        manifest, daily, _ = load_workspace(root, require_summaries=True)
        from graph_context_mem.build.language import check_workspace_language, check_agent_language
        check_workspace_language(manifest, config.construction_language)
        if generator is not None:
            check_agent_language(generator, config.construction_language)
        if config.timezone != manifest['timezone']:
            raise ValueError('Daily Replay timezone must match workspace timezone')
        calendar = {day['date']: day['path'] for day in manifest['days']}
        from graph_context_mem.observability.progress import current_stage,model_name
        progress=current_stage()
        if progress:progress.configure(total=len(calendar),workers=config.workers,unit='天')
        nodes = [row for rows in daily.values() for row in rows]
        output = root / '.pipeline/daily-replay'
        stage = {'status': 'running', 'workers': config.workers, 'total': len(calendar),
                 'completed': 0, 'reused': 0, 'failed': 0, 'days': {}}
        manifest['daily_replay'] = stage

        def save():
            atomic_json(root / 'manifest.json', manifest)

        def publish(day, outcome):
            public = root / calendar[day] / 'replay.json'
            if outcome['status'] in {'completed', 'reused'}:
                try:
                    result = read_object(output / (day + '.json'))
                    expected = daily[calendar[day]]
                    validate_daily_result(result, day, expected, allow_legacy=False)
                    atomic_json(public, result)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    outcome.clear()
                    outcome.update(status='failed', error_code='publication_failed',
                                   error_type=type(error).__name__)
            stage['days'][day] = dict(outcome)
            stage['failed'] += outcome['status'] == 'failed'
            stage['completed'] += outcome['status'] in {'completed', 'reused'}
            stage['reused'] += outcome['status'] == 'reused'
            save()

            if progress:
                log_status='empty' if outcome['status'] in {'completed','reused'} and not daily[calendar[day]] else outcome['status']
                progress.item(day,log_status)

        save()
        try:
            # Old public files cannot qualify for this stage, even if a changed
            # model/input fails before replacing its durable private artifact.
            for relative in calendar.values():
                public = root / relative / 'replay.json'
                if public.exists():
                    public.unlink()
            if generator is None:
                generator = (create_generator() if config.construction_language == 'zh' else
                             create_generator(config.construction_language)) if nodes else _EmptyGenerator()
            if progress:progress.configure(model=model_name(generator))
            runner = DailyReplayRunner(generator, config, progress_callback=publish)
            runner.run(nodes, min(calendar), max(calendar), output)
            stage['status'] = 'failed' if stage['failed'] else 'complete'
            save()
            return stage
        except Exception as error:
            stage.update(status='failed', failure={'error_type': type(error).__name__})
            save()
            raise


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.workspace_daily_replay')
del _preserve_public_identity
