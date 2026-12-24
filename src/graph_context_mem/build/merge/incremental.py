"""Atomic incremental reconciliation with selectable pair or single scheduling."""
import os
import hashlib
from pathlib import Path
import time
import traceback
from types import SimpleNamespace

from graph_context_mem.build.month.runner import _read_json, _write, _redact
from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent, prompt_content_limit
from graph_context_mem.build.merge.runner import _barrier, _receipt, _snapshot as _native_snapshot, _workspace
from graph_context_mem.build.merge.contract import prepare_contract, resolve_delta, apply_patch
from graph_context_mem.build.merge.validation import validate_delta, failure_report
from graph_context_mem.build.merge.relations import inherit_monthly_relations
from graph_context_mem.build.merge.delta import compile_delta
from graph_context_mem.build.merge.delta_prompt import build_prompt, DELTA_SYSTEM_PROMPT
from graph_context_mem.build.merge.state import source_index, build_catalogs
from graph_context_mem.build.merge.memory_dedup import validate_and_deduplicate
from graph_context_mem.storage.revisions import writer_lock, load_current_state, current_revision, digest, commit


class ClaudeCodeIncrementalProjectEvolutionAgent(ClaudeCodeMonthlyAgent):
    generation_stage = 'monthly_merge'
    description = 'Incremental monthly project evolution'
    task_name = 'Incremental Project Evolution'
    result_filename = 'project-evolution-delta.json'
    system_prompt = DELTA_SYSTEM_PROMPT

    def regenerate(self, workspace, prompt, generation, remaining_timeout):
        return self._execute(workspace, prompt, f'regeneration-{generation}', remaining_timeout)

    def correct(self, workspace, error, correction_index, max_corrections,
                remaining_timeout, *, session=None):
        import re
        session = session.get('claudeSessionId') if isinstance(session, dict) else session
        if not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', session):
            raise ValueError('A valid original ClaudeCode session is required')
        prompt = (f'Correction {correction_index}/{max_corrections}. Continue the original delta task. '
                  'Read the complete validation report and fix all listed errors together. '
                  'Prefer project-evolution-patch.json with base_sha256 of the exact prior delta bytes '
                  'and add/replace/remove JSON Pointer operations. Keep the base delta unchanged when '
                  'emitting a patch. Otherwise write a complete project-evolution-delta.json. '
                  'Do not re-emit unchanged memory statements; use mapping-only rows. '
                  'Run contract/preflight.py (with --patch for a patch) and read back your output. '
                  'Do not modify protected inputs.\n' + str(error))
        return self._execute(workspace, prompt,
            f'generation-{getattr(self, "_generation", 0)}-correction-{correction_index}', remaining_timeout, session=session)


class DeltaPreparationBudget:
    """Same request contract and configured cap, without credentials or provider setup."""
    def __init__(self, construction_language='zh'):
        from graph_context_mem.build.language import validate_language, select_prompt, output_instruction
        self.construction_language = validate_language(construction_language)
        self.system_prompt = select_prompt('merge_delta', construction_language, DELTA_SYSTEM_PROMPT)
        if construction_language == 'en':
            self.system_prompt += output_instruction(construction_language)
        from graph_context_mem.providers.generation import DEFAULT_MAX_INPUT_CHARS
        self.generation_config = SimpleNamespace(max_input_chars=int(os.environ.get(
            'WORKMEM_GENERATION_MAX_INPUT_CHARS', str(DEFAULT_MAX_INPUT_CHARS))))

    def prompt_input_limit(self, workspace):
        return prompt_content_limit(workspace, 'project-evolution-delta.json',
            self.generation_config.max_input_chars, system_prompt=self.system_prompt)


def _snapshot(workspace):
    """Extend only this runtime's protected inputs; shared snapshot stays intact."""
    snapshot = _native_snapshot(workspace)
    directory = workspace / 'contract'
    if directory.exists():
        snapshot['contract'] = 'directory'
        for path in directory.rglob('*'):
            if path.is_symlink(): raise ValueError('Input snapshot symlink in contract')
            snapshot[str(path.relative_to(workspace))] = (
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else 'directory')
    return snapshot


def _replace_generated(path, value):
    """Update only controller-owned generated outputs, never protected inputs."""
    if path.is_symlink(): raise ValueError('Generated output symlink is forbidden')
    if path.exists(): path.unlink()
    _write(path, value)


def _proposal(state, selected, catalog, workspace, agent, prompt, config, relation_windows=None):
    """Default runtime recovers validation failures; injected run-only agents fail directly."""
    before = _snapshot(workspace)
    from graph_context_mem.observability.progress import phase
    deadline = time.monotonic() + config.timeout_seconds
    runtime = isinstance(agent, ClaudeCodeIncrementalProjectEvolutionAgent)
    aliases = _read_json(workspace / 'contract/aliases.json')
    regenerations = config.max_regenerations if runtime else 0
    attempts = []
    for generation in range(regenerations + 1):
        if runtime: agent._generation = generation
        session = None
        error = None
        for correction in range((config.max_corrections if runtime else 0) + 1):
            label = f'generation-{generation}-correction-{correction}'
            validation_path = workspace / f'validation-{label}.json'
            validation = None
            native_started = False
            output = workspace / 'project-evolution-delta.json'
            patch_path = workspace / 'project-evolution-patch.json'
            try:
                if time.monotonic() >= deadline: raise TimeoutError('Incremental generation deadline exhausted')
                if patch_path.exists():
                    if patch_path.is_symlink(): raise ValueError('Patch symlink is forbidden')
                    patch_path.unlink()  # Previous attempt was archived before recovery.
                base_bytes = output.read_bytes() if correction and output.is_file() else None
                if correction == 0:
                    phase('重新生成' if generation else '等待 Agent 返回',generation=generation,max_regenerations=config.max_regenerations)
                    if output.exists():
                        # Remove only a prior generated result after it has been archived.
                        if output.is_symlink(): raise ValueError('Result symlink is forbidden')
                        output.unlink()
                    if runtime:
                        session = (agent.start(workspace, prompt, remaining_timeout=deadline-time.monotonic())
                            if generation == 0 else agent.regenerate(workspace, prompt, generation, deadline-time.monotonic()))
                    else: agent.run(workspace, prompt)
                else:
                    phase('纠正',correction=correction,max_corrections=config.max_corrections)
                    agent.correct(workspace, error, correction, config.max_corrections,
                                  deadline-time.monotonic(), session=session)
                if _snapshot(workspace) != before: raise ValueError('Immutable source snapshot changed during Agent execution')
                if patch_path.exists():
                    _write(workspace / f'patch-{label}.txt', patch_path.read_text(encoding='utf-8'), text=True)
                    patch = _read_json(patch_path)
                    _write(workspace / f'patch-{label}.json', patch)
                    if base_bytes is None: raise ValueError('Patch requires an exact prior correction candidate')
                    if not output.is_file() or output.read_bytes() != base_bytes:
                        raise ValueError('Ambiguous patch and modified full candidate; keep base delta unchanged')
                    delta = apply_patch(base_bytes, patch)
                    _write(workspace / f'expanded-candidate-{label}.json', delta)
                    _replace_generated(output, delta)
                else: delta = _read_json(output)
                _write(workspace / f'raw-delta-{label}.json', delta)
                phase('校验合并结果',generation=generation,correction=correction)
                validation = validate_delta(state, delta, catalog, selected, aliases=aliases)
                _replace_generated(validation_path, validation)
                if not validation['valid']:
                    raise ValueError(f'delta preflight found {len(validation["errors"])} independent errors')
                native_started = True
                resolved = resolve_delta(delta, aliases)
                compiled = compile_delta(state, resolved, catalog, selected)
                compiled, lineage = inherit_monthly_relations(compiled,
                    relation_windows if relation_windows is not None else selected, catalog, resolved['relation_updates'])
                _write(workspace / f'monthly-relation-lineage-{label}.json', lineage)
                _write(workspace / f'compiled-{label}.json', compiled)
                updated, normalized, report = validate_and_deduplicate(state, compiled, catalog)
                validation['checks'].update(native='passed', dependent='passed: strict native compiler/transition and dedup')
                _replace_generated(validation_path, validation)
                _write(workspace / 'project-evolution-compiled.json', compiled)
                _write(workspace / 'monthly-relation-lineage.json', lineage)
                attempts.append(dict(attempt=label, status='passed', validation_path=str(validation_path)))
                _write(workspace / 'batch-report.json', dict(status='passed', attempts=attempts))
                return updated, normalized, report
            except Exception as failure:
                phase('校验/执行失败',reason=str(failure),generation=generation,correction=correction)
                if output.is_file() and not output.is_symlink():
                    _write(workspace / f'candidate-{label}.txt', _redact(output.read_text(encoding='utf-8', errors='replace'), agent), text=True)
                if validation is None:
                    validation = failure_report('', 'candidate_error', _redact(str(failure), agent))
                elif native_started:
                    validation['valid'] = False
                    validation['checks']['native'] = 'failed'
                    validation['native_error'] = dict(exception_type=type(failure).__name__,
                        message=_redact(str(failure), agent), traceback=_redact(traceback.format_exc(), agent))
                _replace_generated(validation_path, validation)
                receipt = _receipt(failure, agent, workspace)
                attempts.append(dict(attempt=label, status='failed', error_path=receipt, validation_path=str(validation_path)))
                _write(workspace / f'batch-report-{label}.json', dict(status='failed', attempts=list(attempts)))
                if _snapshot(workspace) != before: raise ValueError('Immutable source snapshot changed during Agent execution') from failure
                if not runtime: raise
                checksum = hashlib.sha256(output.read_bytes()).hexdigest() if output.is_file() else 'unavailable'
                error = (f'delta validation failed: {failure}\nRead full error report {validation_path}; '
                    f'fix all listed errors together. Native exception receipt: {receipt}; '
                    f'retained candidate candidate-{label}.txt; exact prior delta base_sha256={checksum}')
                if time.monotonic() >= deadline: raise TimeoutError('Incremental generation deadline exhausted') from failure
                if correction == config.max_corrections: break
                if not isinstance(session, dict) or not session.get('claudeSessionId'): break
            finally:
                for path in workspace.rglob('*'):
                    if not path.is_symlink(): path.chmod(0o700 if path.is_dir() else 0o600)
        if generation == regenerations:
            _write(workspace / 'batch-report.json', dict(status='failed', attempts=attempts))
            raise ValueError('Incremental generation recovery exhausted; see batch-report.json')


def _schedule(state, config):
    """Require an exact schedule, allowing only pair S1 as a single-mode seed."""
    pair = dict(monthly_step_days=config.monthly_step_days, batch_size=2, stride=2,
                merge_mode='incremental_pairs')
    marked_pair = dict(pair, relation_transport=1)
    single = dict(monthly_step_days=config.monthly_step_days, bootstrap_size=2,
                  batch_size=1, stride=1, merge_mode='incremental_single', relation_transport=1)
    if config.construction_language != 'zh':
        from graph_context_mem.build.language import select_prompt
        for expected in (pair, marked_pair, single):
            expected['construction_language'] = config.construction_language
            expected['construction_prompt_sha256'] = hashlib.sha256(select_prompt(
                'merge_delta', config.construction_language, '').encode()).hexdigest()
    old = state['config']

    def matches(expected):
        # bool, float and string values must not alias the integer version/schema.
        return (isinstance(old, dict) and old.keys() == expected.keys() and
                all(type(old[key]) is type(value) and old[key] == value
                    for key, value in expected.items()))

    if config.merge_mode == 'incremental_single':
        pair_seed = (any(matches(expected) for expected in (pair, marked_pair)) and
                     len(state['batches']) == 1 and len(state['processed_window_ids']) == 2 and
                     state['batches'][0]['window_ids'] == state['processed_window_ids'])
        compatible = old is None or matches(single) or pair_seed
        schedule = single
    else:
        compatible = old is None or any(matches(expected) for expected in (pair, marked_pair))
        schedule = marked_pair
    if not compatible:
        raise ValueError('Committed schedule configuration conflict; use an isolated store')
    return schedule, old is None or 'relation_transport' not in old


def run_incremental_project_evolution(monthly_results, *, monthly_run, output_dir, agent=None,
                                      config, prepare_only=False, node_catalog=None):
    from graph_context_mem.build.language import check_agent_language
    check_agent_language(agent, config.construction_language)
    result = dict(status='failed', blocked_reasons=[], committed_batches=0, reused_batches=0,
        committed_batch_ids=[], reused_batch_ids=[], current_revision=None, processed_window_ids=[],
        pending_window_ids=[], next_batch_window_ids=[], workspace_paths=[], error_paths=[])
    root = Path(output_dir).absolute()
    try:
        with writer_lock(root):
            windows = source_index(monthly_results, config.monthly_step_days, node_catalog,
                                   tail_window_id=monthly_run.get('tail_window_id'))
            reasons = _barrier(windows, monthly_run)
            state = load_current_state(root)
            result.update(current_revision=current_revision(root), processed_window_ids=state['processed_window_ids'])
            if reasons:
                result.update(status='blocked', blocked_reasons=reasons,
                    pending_window_ids=[w['id'] for w in windows if w['id'] not in state['processed_window_ids']])
                return result
            schedule, backfill_relations = _schedule(state, config)
            prefix = state['processed_window_ids']
            if prefix != [w['id'] for w in windows[:len(prefix)]]:
                raise ValueError('Committed source prefix missing or reordered')
            hashes = {w['id']: digest(w) for w in windows}
            for ident, checksum in state['source_fingerprints'].items():
                if hashes.get(ident) != checksum: raise ValueError(f'Committed monthly source changed: {ident}')
            result.update(reused_batches=len(state['batches']), reused_batch_ids=[b['id'] for b in state['batches']])
            from graph_context_mem.observability.progress import current_stage,merge_schedule,model_name
            progress=current_stage()
            if progress:
                progress.configure(total=merge_schedule(windows,state,config.merge_mode),workers=1,unit='批',
                    **({'model':model_name(agent)} if agent else {}))
                for batch in state['batches']:progress.item(batch['id'],'reused')
            cursor = len(prefix)
            if config.merge_mode == 'incremental_single' and cursor == 0 and len(windows) < 2:
                result.update(status='waiting', pending_window_ids=[w['id'] for w in windows])
                return result
            while cursor < len(windows):
                size = 1 if config.merge_mode == 'incremental_single' and cursor else 2
                selected = windows[cursor:cursor+size]
                # Replay old sources once when upgrading a no-marker store. Once
                # committed, only new source windows may introduce relationships,
                # so a later batch cannot resurrect an earlier explicit removal.
                relation_windows = windows[:cursor+len(selected)] if backfill_relations else selected
                batch_ids = [w['id'] for w in selected]
                result['next_batch_window_ids'] = batch_ids
                catalog = build_catalogs(state, selected)
                needs_model = any(w['nodes'] for w in selected)
                if agent is None and needs_model and not prepare_only:
                    agent = ClaudeCodeIncrementalProjectEvolutionAgent(timeout_seconds=config.timeout_seconds,
                        construction_language=config.construction_language)
                if progress:
                    if agent:progress.configure(model=model_name(agent))
                    progress.phase('等待 Agent 合并' if needs_model else '合并空窗口',item_id=' + '.join(batch_ids))
                workspace, prompt = _workspace(root, state, selected, catalog,
                    agent if agent is not None else DeltaPreparationBudget(config.construction_language), prompt_builder=build_prompt,
                    construction_language=config.construction_language)
                prepare_contract(workspace, state, selected, catalog, getattr(agent, 'project_summaries', None))
                result['workspace_paths'].append(str(workspace))
                if prepare_only:
                    result.update(status='prepared', pending_window_ids=[w['id'] for w in windows[cursor:]])
                    return result
                if needs_model:
                    updated, normalized, report = _proposal(state, selected, catalog, workspace, agent, prompt, config,
                        relation_windows=relation_windows)
                else:
                    delta = dict(summary=state['summary'], project_updates=[], project_merges=[],
                        memory_updates={kind: [] for kind in state['memory']}, relation_updates=[])
                    _write(workspace / 'project-evolution-delta.json', delta)
                    compiled = compile_delta(state, delta, catalog, selected)
                    compiled, lineage = inherit_monthly_relations(compiled, relation_windows, catalog)
                    _write(workspace / 'monthly-relation-lineage.json', lineage)
                    _write(workspace / 'project-evolution-compiled.json', compiled)
                    updated, normalized, report = validate_and_deduplicate(state, compiled, catalog)
                    _write(workspace / 'batch-report.json', dict(status='passed', reason='empty real windows; no model'))
                _write(workspace / 'project-evolution-deduplicated.json', normalized)
                _write(workspace / 'memory-dedup-report.json', report)
                updated['config'] = schedule
                updated['processed_window_ids'] = [w['id'] for w in windows[:cursor+len(selected)]]
                updated['source_fingerprints'] = {ident: hashes[ident] for ident in updated['processed_window_ids']}
                ident = 'batch:' + digest(batch_ids)
                updated['batches'].append(dict(id=ident, window_ids=batch_ids))
                if progress:progress.phase('保存不可变修订')
                revision = commit(root, updated)
                if progress:progress.item(ident,'committed',revision=revision,window_ids=batch_ids)
                state = updated
                backfill_relations = False
                result['committed_batches'] += 1
                result['committed_batch_ids'].append(ident)
                result.update(current_revision=revision, processed_window_ids=state['processed_window_ids'])
                cursor += len(selected)
            result.update(status='complete' if windows else 'waiting', pending_window_ids=[], next_batch_window_ids=[])
    except Exception as error:
        from graph_context_mem.observability.progress import phase
        phase('合并失败',reason=str(error))
        from graph_context_mem.observability.progress import current_stage
        if current_stage():current_stage().status='failed'
        result.update(status='failed', error_paths=[_receipt(error, agent, root)])
    return result


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_incremental')
del _preserve_public_identity
