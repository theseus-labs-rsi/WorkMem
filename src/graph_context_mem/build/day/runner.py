"""Independent natural-day Replay: validate, group, generate and atomically save.

Only one invocation should own an output directory at a time. A shared generator
must support concurrent calls (the existing transport includes its own limiter).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from graph_context_mem.build.day.prompt import (DAILY_REPLAY_PROMPT_VERSION, DAILY_REPLAY_SYSTEM,
                                  DAILY_REPLAY_SEMANTIC_SYSTEM, DAILY_OUTPUT_INSTRUCTIONS,
                                  render_daily_replay_prompt)
from graph_context_mem.build.day.schema import project_daily_nodes, validate_daily_result
from graph_context_mem.providers.generation import TextGenerator, GenerationParseError, input_char_limit, check_input_chars

MEMORY_KINDS = ('fact', 'procedure', 'preference', 'experience')
CACHE_FORMAT = 'daily-replay-cache-v1'


@dataclass(frozen=True, slots=True)
class DailyReplayConfig:
    workers: int = 24
    timezone: str = 'Asia/Shanghai'
    construction_language: str = 'zh'

    def __post_init__(self):
        from graph_context_mem.build.language import validate_language
        validate_language(self.construction_language)
        if type(self.workers) is not int or self.workers < 1:
            raise ValueError('Daily Replay workers must be a positive integer')
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, TypeError, ValueError):
            raise ValueError('Invalid Daily Replay timezone') from None


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Daily Replay dates must use YYYY-MM-DD')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError('Invalid Daily Replay date') from None


def _node_day(node, zone, index):
    clocks = []
    for field in ('event_time_ms', 'timestamp_ms'):
        value = node.get(field)
        if value is None:
            continue
        try:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError
            clocks.append((value, datetime.fromtimestamp(value / 1000, zone).date()))
        except (ValueError, OverflowError, OSError):
            raise ValueError(f'Invalid node timestamp at row {index}: {field}') from None
    if len(clocks) == 2 and clocks[0][0] != clocks[1][0]:
        raise ValueError(f'Contradictory node timestamps at row {index}')
    graph_day = None
    if 'graph_date' in node and node['graph_date'] is not None:
        value = node['graph_date']
        try:
            if not isinstance(value, str) or not value.strip():
                raise ValueError
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                graph_day = date.fromisoformat(value)
            else:
                stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
                graph_day = stamp.replace(tzinfo=zone).date() if stamp.tzinfo is None else stamp.astimezone(zone).date()
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f'Invalid node graph_date at row {index}') from None
    if clocks:
        if graph_day is not None and graph_day != clocks[0][1]:
            raise ValueError(f'Contradictory node date/timestamp at row {index}')
        return clocks[0][1]
    if graph_day is None:
        raise ValueError(f'Missing node date at row {index}')
    return graph_day


def _group(nodes, zone):
    groups, seen = {}, set()
    for index, source in enumerate(nodes, 1):
        if not isinstance(source, dict):
            raise ValueError(f'Node must be an object at row {index}')
        ident = source.get('node_id')
        if not isinstance(ident, str) or not ident.strip():
            raise ValueError(f'Invalid node_id at row {index}')
        if ident in seen:
            raise ValueError(f'duplicate node_id at row {index}')
        seen.add(ident)
        # Missing lower-level results are unknown, not missing work. Normalize
        # a copy only; never populate or rewrite the original source file.
        source = dict(source)
        if source.get('summary') is None:
            source['summary'] = []
        if not any(key in source for key in ('topsummary', 'top_summary')):
            source['topsummary'] = ''
        for key in ('topsummary', 'top_summary'):
            if key in source and source[key] is None:
                source[key] = ''
        summary = source.get('summary')
        def summary_text(value):
            return isinstance(value, str) and bool(value.strip())
        valid_summary = isinstance(summary, str) or (
            isinstance(summary, list) and all(
                summary_text(topic) or (isinstance(topic, dict) and summary_text(topic.get('summary')))
                for topic in summary))
        if not valid_summary:
            raise ValueError(f'Missing or invalid node summary at row {index}')
        aliases = [source[key] for key in ('topsummary', 'top_summary') if key in source]
        if any(not isinstance(v, str) for v in aliases):
            raise ValueError(f'Missing or invalid node topsummary at row {index}')
        if len(aliases) == 2 and aliases[0] != aliases[1]:
            raise ValueError(f'Ambiguous node topsummary aliases at row {index}')
        day = _node_day(source, zone, index)
        try:
            # Snapshot entire original JSON data, never write into source objects.
            serialized = json.dumps(source, ensure_ascii=False, allow_nan=False)
            # JSON accepts escaped lone surrogates; UTF-8 publication does not.
            # Check the complete snapshot before any day is dispatched.
            serialized.encode('utf-8')
            snapshot = json.loads(serialized)
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f'Node is not valid JSON data at row {index}') from None
        if snapshot != source:
            raise ValueError(f'Node is not lossless JSON data at row {index}')
        groups.setdefault(day.isoformat(), []).append(snapshot)
    return groups


def read_daily_nodes(path):
    """Read self-contained JSONL, reporting line numbers without source bodies."""
    nodes = []
    try:
        with Path(path).open(encoding='utf-8') as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    node = json.loads(line)
                except ValueError:
                    raise ValueError(f'Invalid node JSONL at line {line_number}') from None
                if not isinstance(node, dict):
                    raise ValueError(f'Node JSONL must contain objects at line {line_number}')
                nodes.append(node)
    except UnicodeError:
        raise ValueError('Node JSONL must use UTF-8') from None
    except OSError:
        raise ValueError('Cannot read node JSONL file') from None
    return nodes


class _InvalidOutput(ValueError):
    def __init__(self, path):
        super().__init__('Invalid Daily Replay output at ' + path)
        self.field_path = path


def _validate(payload, allowed):
    if not isinstance(payload, dict) or set(payload) != {'summary', 'memory'}:
        raise _InvalidOutput('$')
    summary = payload['summary']
    if not isinstance(summary, dict) or (allowed and not summary) or (not allowed and summary):
        raise _InvalidOutput('summary')
    for index, (key, value) in enumerate(summary.items()):
        if not isinstance(key, str) or not key.strip():
            raise _InvalidOutput(f'summary.key[{index}]')
        if not isinstance(value, str) or not value.strip():
            raise _InvalidOutput(f'summary.value[{index}]')
    memory = payload['memory']
    if not isinstance(memory, dict) or set(memory) != set(MEMORY_KINDS):
        raise _InvalidOutput('memory')
    for kind in MEMORY_KINDS:
        if not isinstance(memory[kind], list):
            raise _InvalidOutput('memory.' + kind)
        for index, row in enumerate(memory[kind]):
            path = f'memory.{kind}[{index}]'
            if not isinstance(row, dict) or not isinstance(row.get('statement'), str) or not row['statement'].strip():
                raise _InvalidOutput(path + '.statement')
            evidence = row.get('evidence_node_ids')
            if not isinstance(evidence, list) or not evidence or any(not isinstance(v, str) or v not in allowed for v in evidence):
                raise _InvalidOutput(path + '.evidence_node_ids')
    try:
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError):
        raise _InvalidOutput('$') from None


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _atomic(path, payload, *, ensure_ascii=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.daily-replay-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=ensure_ascii, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _recover_projection(target, cache, journal, day):
    """A private before-image survives even a failed rollback or interruption."""
    if journal.is_symlink():
        raise ValueError('Projection journal must not be a symlink')
    receipt = json.loads(journal.read_text(encoding='utf-8'))
    if (not isinstance(receipt, dict) or set(receipt) != {'format', 'result', 'binding'}
            or receipt['format'] != 'daily-projection-upgrade-v1'):
        raise ValueError('Invalid projection journal')
    previous, binding = receipt['result'], receipt['binding']
    if not isinstance(previous, dict) or not isinstance(previous.get('nodes'), list):
        raise ValueError('Invalid projection before-image')
    validate_daily_result(previous, day, previous['nodes'])
    if (not isinstance(binding, dict) or binding.get('format') != CACHE_FORMAT
            or not isinstance(binding.get('fingerprint'), str)
            or not re.fullmatch(r'[a-f0-9]{64}', binding['fingerprint'])
            or binding.get('output_digest') != _digest(previous)):
        raise ValueError('Invalid projection before-image binding')
    projected = {**previous, 'nodes': project_daily_nodes(previous['nodes'])}
    after_binding = {**binding, 'output_digest': _digest(projected)}
    # Never overwrite an unknown concurrent edit or corrupted output as repair.
    actual = json.loads(target.read_text(encoding='utf-8'))
    actual_binding = json.loads(cache.read_text(encoding='utf-8'))
    if actual not in (previous, projected) or actual_binding not in (binding, after_binding):
        raise ValueError('Projection transaction files changed unexpectedly')
    _atomic(target, previous)
    _atomic(cache, binding)
    journal.unlink()


def _upgrade_projection(target, cache, journal, previous, binding, projected, day):
    _atomic(journal, {'format': 'daily-projection-upgrade-v1', 'result': previous, 'binding': binding})
    try:
        _atomic(target, projected)
        _atomic(cache, {**binding, 'output_digest': _digest(projected)})
        journal.unlink()
    except BaseException:
        # If storage is still unavailable, retain the journal. Next invocation
        # recovers it before reading the ordinary cache pair, with zero calls.
        _recover_projection(target, cache, journal, day)
        raise


class DailyReplayRunner:
    def __init__(self, generator: TextGenerator, config: DailyReplayConfig | None = None, *, progress_callback=None):
        self.generator = generator
        self.config = config or DailyReplayConfig()
        from graph_context_mem.build.day.prompt import daily_system_prompt
        from graph_context_mem.build.language import check_agent_language
        check_agent_language(generator, self.config.construction_language)
        self.system = daily_system_prompt(self.config.construction_language)
        self.semantic_system = daily_system_prompt(self.config.construction_language, semantic=True)
        self.progress_callback = progress_callback

    def run(self, nodes, start_date, end_date, output_dir):
        start, end = _date(start_date), _date(end_date)
        if start > end:
            raise ValueError('Daily Replay start_date must not exceed end_date')
        groups = _group(nodes, ZoneInfo(self.config.timezone))
        days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
        limit = input_char_limit(self.generator)
        signature = getattr(self.generator, 'cache_signature', None)
        signature = signature() if callable(signature) else signature
        # Generators without an explicit model signature may run, but cannot resume.
        signature = json.loads(json.dumps(signature, allow_nan=False))
        root = Path(output_dir)
        from graph_context_mem.build.language import bind_output_language
        bind_output_language(root, self.config.construction_language)
        root.mkdir(parents=True, exist_ok=True)
        private = root / '.daily-replay'
        private.mkdir(mode=0o700, exist_ok=True)
        os.chmod(private, 0o700)
        with ThreadPoolExecutor(max_workers=self.config.workers) as pool:
            futures = {pool.submit(self._day, day, groups.get(day, []), root, private, limit, signature): day
                       for day in days}
            results = {}
            for future in as_completed(futures):
                day = futures[future]
                outcome = future.result()
                if self.progress_callback is not None:
                    # Called serially on the owning thread. Callback/storage
                    # failures propagate; they are not model failures.
                    self.progress_callback(day, outcome)
                results[day] = outcome
            return {day: results[day] for day in days}

    def _day(self, day, nodes, root, private, limit, signature):
        target, cache = root / (day + '.json'), private / (day + '.cache.json')
        journal = private / (day + '.projection-upgrade.json')
        failure = private / (day + '.failure.json')
        # Only the new output-layout clarification is cache-neutral. Original
        # input bodies and every semantic instruction remain fingerprinted.
        semantic_signature = signature
        if (isinstance(signature, dict) and isinstance(signature.get('instructions'), str)
                and signature['instructions'].startswith(self.system)):
            semantic_signature = {**signature, 'instructions': self.semantic_system
                                  + signature['instructions'][len(self.system):]}
        fingerprint = _digest({'date': day, 'nodes': nodes, 'timezone': self.config.timezone,
            'prompt_version': DAILY_REPLAY_PROMPT_VERSION, 'system': self.semantic_system,
            'prompt': None if hasattr(self.generator, 'generate_day') else render_daily_replay_prompt(day, nodes),
            'model': semantic_signature, 'input_limit': limit})

        def fail(code, **metadata):
            if hasattr(self.generator, 'redact'):
                metadata = self.generator.redact(metadata)
            outcome = {'status': 'failed', 'error_code': code}
            outcome.update({k: v for k, v in metadata.items() if k in ('actual_chars', 'allowed_chars', 'field_path')})
            record = {'id': day, 'fingerprint': fingerprint, **outcome, **metadata}
            try:
                json.dumps(record, allow_nan=False)
            except (ValueError, TypeError):
                # Python's JSON parser accepts NaN/Infinity. Retain those invalid
                # values as private serialized text rather than breaking the batch.
                record = {'id': day, 'fingerprint': fingerprint, **outcome,
                    'diagnostic_serialized': json.dumps(metadata, ensure_ascii=True, allow_nan=True, default=repr)}
            try:
                # Preserve exact invalid strings as JSON escapes, including
                # surrogates in generated values, keys or parse diagnostics.
                _atomic(failure, record, ensure_ascii=True)
            except OSError:
                outcome['failure_metadata_saved'] = False
            return outcome

        try:
            if target.exists() or cache.exists() or journal.exists():
                try:
                    if journal.exists():
                        _recover_projection(target, cache, journal, day)
                    previous = json.loads(target.read_text(encoding='utf-8'))
                    binding = json.loads(cache.read_text(encoding='utf-8'))
                    if not isinstance(previous, dict) or previous.get('id') != day or not isinstance(binding, dict):
                        raise ValueError
                    if binding.get('format') != CACHE_FORMAT or not re.fullmatch(r'[a-f0-9]{64}', binding.get('fingerprint', '')):
                        raise ValueError
                    if binding.get('output_digest') != _digest(previous):
                        raise ValueError
                    if signature is not None and binding.get('fingerprint') == fingerprint:
                        validate_daily_result(previous, day, nodes)
                        projected = project_daily_nodes(nodes)
                        if previous['nodes'] != projected:
                            _upgrade_projection(target, cache, journal, previous, binding,
                                {**previous, 'nodes': projected}, day)
                        return {'status': 'reused'}
                except (OSError, ValueError, TypeError, KeyError):
                    return fail('cache_conflict')
            from graph_context_mem.common.content_status import contentless_ids, reject_contentless_evidence
            allowed_evidence = {n['node_id'] for n in nodes} - contentless_ids(nodes)
            if not allowed_evidence:
                payload = {'summary': {}, 'memory': {kind: [] for kind in MEMORY_KINDS}}
            else:
                agent_mode = hasattr(self.generator, 'generate_day')
                if not agent_mode:
                    prompt = render_daily_replay_prompt(day, nodes)
                    try:
                        check_input_chars(self.system, prompt, limit)
                    except ValueError:
                        return fail('input_too_large', actual_chars=len(self.system) + len(prompt), allowed_chars=limit)
                try:
                    if agent_mode:
                        payload = self.generator.generate_day(day, nodes, private)
                    else:
                        payload = self.generator.generate_json(system=self.system, prompt=prompt)
                except GenerationParseError as error:
                    return fail('invalid_output', field_path=error.field_path, parse_code=error.code,
                                generation_diagnostic=error.private_diagnostic)
                except Exception as error:
                    if agent_mode:
                        from graph_context_mem.build.day.agent import DailyReplayAgentError
                        diagnostic = error.diagnostic if isinstance(error, DailyReplayAgentError) else {
                            'code': 'invalid_agent_input_or_config' if isinstance(error, ValueError)
                            else 'agent_storage_failed' if isinstance(error, OSError) else 'unexpected_agent_failure'}
                        return fail('agent_failed', agent_diagnostic=diagnostic)
                    return fail('generation_failed')
            try:
                reject_contentless_evidence(payload, nodes)
                _validate(payload, allowed_evidence)
            except _InvalidOutput as error:
                return fail('invalid_output', field_path=error.field_path, reason=str(error), failed_output=payload)
            except ValueError as error:
                return fail('invalid_output', reason=str(error), failed_output=payload)
            result = {'id': day, 'nodes': project_daily_nodes(nodes), **payload}
            _atomic(target, result)
            _atomic(cache, {'format': CACHE_FORMAT, 'fingerprint': fingerprint, 'output_digest': _digest(result)})
            if failure.exists():
                failure.unlink()
            return {'status': 'completed'}
        except OSError:
            # Filesystem failures must not surface source bodies or provider text.
            return fail('storage_failed')


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.daily_replay')
del _preserve_public_identity
