"""Validation, exact handles and bounded pages shared by four read-only tools."""
from __future__ import annotations

import base64
import os
from copy import deepcopy
from hashlib import sha256

from graph_context_mem.retrieval.service import LEVELS, KINDS, _date, _int, _json, _strings

RECORD_KINDS = {'window', 'summary', 'project', 'memory', 'node', 'section', 'passage'}
SCOPE_FIELDS = {'within', 'kinds', 'levels', 'memory_kinds', 'node_types', 'start_date',
                'end_date', 'as_of', 'statuses', 'task_context'}
TASK_FIELDS = {'entities', 'project_ids', 'task_types', 'stage', 'deliverable_type', 'audience'}


class Common:
    def __init__(self, service, *, as_of=None, transport_max_bytes=None):
        _date(as_of, 'as_of')
        self.service = service
        self.as_of = as_of
        if transport_max_bytes is None:
            try:
                transport_max_bytes = int(os.environ.get('GRAPH_CONTEXT_TOOL_MAX_BYTES', '24000'))
            except ValueError:
                raise ValueError('GRAPH_CONTEXT_TOOL_MAX_BYTES must be an integer') from None
        if type(transport_max_bytes) is not int or not 1024 <= transport_max_bytes <= 40000:
            raise ValueError('transport_max_bytes must be an integer in [1024, 40000]')
        self.transport_max_bytes = transport_max_bytes
        self._search_cache = {}

    def _scope(self, scope):
        if scope is not None and not isinstance(scope, dict):
            raise ValueError('scope must be an object')
        scope = deepcopy(scope or {})
        if set(scope) - SCOPE_FIELDS:
            raise ValueError('Unknown scope field')
        for field, allowed in [('kinds', RECORD_KINDS), ('levels', set(LEVELS)), ('memory_kinds', set(KINDS))]:
            _strings(scope.get(field), field)
            if scope.get(field) is not None and set(scope[field]) - allowed:
                if field == 'kinds' and set(scope[field]).intersection({'final', 'month', 'week', 'day'}):
                    raise ValueError('Time granularities belong in scope.levels, not scope.kinds; input was not changed')
                raise ValueError('Unknown ' + field)
        for field in ('statuses', 'node_types'):
            _strings(scope.get(field), field)
        for field in ('start_date', 'end_date', 'as_of'):
            _date(scope.get(field), field)
        if scope.get('start_date') and scope.get('end_date') and scope['start_date'] > scope['end_date']:
            raise ValueError('start_date must not follow end_date')
        if self.as_of:
            scope['as_of'] = min(self.as_of, scope.get('as_of') or self.as_of)
        context = scope.get('task_context')
        if context is not None:
            if not isinstance(context, dict) or set(context) - TASK_FIELDS:
                raise ValueError('Unknown task_context dimension')
            for value in context.values():
                if value is not None and not isinstance(value, (str, list)):
                    raise ValueError('Invalid task_context value')
                if isinstance(value, list):
                    _strings(value, 'task_context')
        if scope.get('within') is not None:
            resolved = self._resolve(scope['within'])
            if resolved['kind'] == 'catalog':
                raise ValueError('within must identify a concrete record')
            scope['within'] = resolved['record']['ref']
        return scope

    def _eligible(self, record, scope, *, types=True):
        filters = {k: scope[k] for k in ('start_date', 'end_date', 'as_of', 'node_types') if k in scope}
        if scope.get('within'):
            filters['within_ref'] = scope['within']
            anchor = self.service._record(scope['within'])
            if not self.service._eligible(anchor, {'as_of': scope.get('as_of')}):
                return False
            if anchor['kind'] == 'project':
                filters['project_ids'] = [anchor['id']]
        if not self.service._eligible(record, filters):
            return False
        if types:
            for key, actual in [('kinds', record['kind']), ('levels', record['level'])]:
                if scope.get(key) is not None and actual not in scope[key]:
                    return False
            if scope.get('memory_kinds') is not None and (
                    record['kind'] != 'memory' or record.get('memory_kind') not in scope['memory_kinds']):
                return False
        statuses = scope.get('statuses')
        status = record.get('status', 'active' if record['kind'] == 'memory' else 'published')
        if statuses is not None and status not in statuses:
            return False
        if statuses is None and status in {'superseded', 'retired', 'rejected', 'merged', 'retracted'}:
            return False
        if record['kind'] == 'memory':
            applicability = record.get('scope') or {}
            if not isinstance(applicability, dict):
                return not bool(scope.get('task_context'))
            for key, value in (scope.get('task_context') or {}).items():
                allowed = applicability.get(key)
                if allowed and value is not None:
                    values = value if isinstance(value, list) else [value]
                    allowed = allowed if isinstance(allowed, list) else [allowed]
                    if not set(values).intersection(allowed):
                        return False
        return True

    def _handle(self, kind, **values):
        payload = {'snapshot': self.service.snapshot.snapshot_id, 'kind': kind, **values}
        return 'context:' + base64.urlsafe_b64encode(_json(payload).encode()).decode().rstrip('=')

    def _anchor_visible(self, record, scope):
        boundary = {k: v for k, v in scope.items() if k not in {
            'kinds', 'levels', 'memory_kinds', 'statuses', 'node_types', 'task_context'}}
        boundary['statuses'] = [record.get('status', 'active' if record['kind'] == 'memory' else 'published')]
        return self._eligible(record, boundary, types=False)

    def _resolve(self, ref):
        if not isinstance(ref, str) or not ref:
            raise ValueError('Copy an exact returned ref')
        if ref in self.service.snapshot.records:
            record = self.service._record(ref)
            return {'kind': record['kind'], 'record': record, 'ref': ref}
        if not ref.startswith('context:') or len(ref) > 12000:
            raise ValueError('Unknown ref or different workspace snapshot')
        try:
            encoded = ref.split(':', 1)[1]
            value = __import__('json').loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
            if value['snapshot'] != self.service.snapshot.snapshot_id:
                raise ValueError('Ref belongs to another snapshot')
            kind = value['kind']
            if kind == 'catalog' and value.get('name') in {'projects', 'time', 'memory', 'nodes'}:
                return {**value, 'ref': ref}
            if kind == 'section':
                from graph_context_mem.retrieval.service import _body_sections
                record = self.service._record(value['node_ref'])
                if record['kind'] != 'node':
                    raise ValueError('Section does not belong to a node')
                section = next(s for s in _body_sections(self.service.snapshot.nodes[record['id']])
                               if s['id'] == value['section_id'])
                return {**value, 'ref': ref, 'record': record, 'section': section}
            if kind == 'passage':
                doc = self.service._persistent_vectors().get(value['document_id'],
                    expected_snapshot=self.service.snapshot.snapshot_id, as_of=self.as_of)
                record = self.service._record(doc['source_ref'])
                return {**value, 'ref': ref, 'record': record, 'document': doc}
        except (KeyError, TypeError, StopIteration, UnicodeError, ValueError) as error:
            raise ValueError('Invalid ref or different workspace snapshot') from error
        raise ValueError('Unknown ref kind')

    def _refs(self, refs):
        if not isinstance(refs, list) or not 1 <= len(refs) <= 20:
            raise ValueError('refs must contain one to twenty exact references')
        _strings(refs, 'refs')
        if len(set(refs)) != len(refs):
            raise ValueError('Duplicate refs')
        return [self._resolve(ref) for ref in refs]

    def _card(self, record, scope):
        from .cards import record_card
        return record_card(self, record, scope)

    def _source_refs(self, record, scope):
        from .cards import source_refs
        return source_refs(self, record, scope)

    def _base(self):
        out = self.service._envelope()
        out['as_of'] = self.as_of
        return out

    def _binding(self, operation):
        return sha256(_json([operation, self.transport_max_bytes]).encode()).hexdigest()

    def _position(self, cursor, binding, count):
        try:
            return self.service._position(cursor, binding, count)
        except ValueError as error:
            raise ValueError('CURSOR_RESTART_REQUIRED: invalid cursor or changed snapshot/query/scope/budget; '
                'repeat the intended call without cursor, preserving explicit scope and cutoff') from error

    def _fits(self, value, max_chars):
        text = _json(value)
        return len(text) <= max_chars and len(text.encode('utf8')) <= self.transport_max_bytes

    def _budget_error(self, value, next_cursor=None):
        text = _json(value)
        # Oversized diagnostics/overview must not themselves defeat the delivery
        # safeguard. Explicit errors carry counts and a restartable position.
        out = dict(dataset=self.service.snapshot.dataset, snapshot_id=self.service.snapshot.snapshot_id,
            status='budget_too_small', items=[], truncated=True, next_cursor=next_cursor,
            required_min_chars=len(text), required_min_bytes=len(text.encode('utf8')),
            transport_max_bytes=self.transport_max_bytes)
        if 'keyword_matches' in value:
            out.update(keyword_matches=[], vector_supplements=[])
        return out

    def _page(self, cards, operation, *, limit, cursor, max_chars, extras=None):
        _int(limit, 'limit', maximum=50)
        _int(max_chars, 'max_chars')
        binding = self._binding(operation)
        pos = self._position(cursor, binding, len(cards))
        out = {**self._base(), 'total_matches': len(cards), **(extras or {})}
        while pos < len(cards) and len(out['items']) < limit:
            following = self.service._cursor(binding, pos + 1) if pos + 1 < len(cards) else None
            trial = {**out, 'items': out['items'] + [cards[pos]], 'next_cursor': following,
                     'truncated': following is not None}
            if not self._fits(trial, max_chars):
                if not out['items']:
                    return self._budget_error(trial, self.service._cursor(binding, pos))
                break
            out = trial
            pos += 1
        out.update(next_cursor=self.service._cursor(binding, pos) if pos < len(cards) else None,
                   truncated=pos < len(cards))
        if not self._fits(out, max_chars):
            return self._budget_error(out, self.service._cursor(binding, pos) if pos < len(cards) else None)
        return out
