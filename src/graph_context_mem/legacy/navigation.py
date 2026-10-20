"""Directory discovery and explicit relation traversal without model calls."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
import hashlib
import hmac
import json
from secrets import token_bytes, token_urlsafe
from threading import RLock

from graph_context_mem.legacy.derived_index import DerivedCatalog, LANES, DRILLDOWN_LANES
from graph_context_mem.legacy.derived_models import Granularity
from graph_context_mem.legacy.memory.models import MemoryKind
from graph_context_mem.legacy.query_models import freeze_task_context
from graph_context_mem.legacy.query_router import QueryRouter
from graph_context_mem.legacy.unified_retrieval import scope_match


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _date_input(value):
    if value is not None and (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value):
        raise ValueError('Navigation dates must use YYYY-MM-DD')


class Navigation:
    """Handles/cursors are opaque server tokens bound to this captured snapshot.

    Tokens confer no permissions. Every expansion rechecks temporal/source/scope
    eligibility. Keeping the actual version key prevents later canonical lookup
    from silently replacing an object selected on an earlier page.
    """
    def __init__(self, service, snapshot, diagnostics=()):
        self.service, self.snapshot = service, snapshot
        self.catalog = DerivedCatalog(deepcopy(snapshot.catalog.items),
            active_candidate_ids=snapshot.catalog.active_candidate_ids) if snapshot else DerivedCatalog({})
        self.windows = {w.window_id: w for w in snapshot.windows} if snapshot else {}
        self.relations = snapshot.window_relations if snapshot else ()
        self.semantic = snapshot.semantic_relations if snapshot else ()
        self.diagnostics = tuple(diagnostics) + (snapshot.diagnostics if snapshot else ())
        self.handles, self.targets = {}, {}
        self._cursor_key = token_bytes(32)
        self.lock = RLock()

    def _handle(self, category, key):
        target = (category, key)
        with self.lock:
            if target not in self.handles:
                token = 'nav:' + token_urlsafe(24)
                self.handles[target] = token
                self.targets[token] = target
            return self.handles[target]

    def _state(self, cutoff, context, start=None, end=None, kinds=None, retained_key=None):
        graph = self.service._graph_at(cutoff, topology_only=True)
        # Delegate source provenance grounding using the captured catalog rather
        # than any subsequently substituted catalog.
        from graph_context_mem.legacy.windowing import source_available_date
        dates = {key: source_available_date(node) for key, node in self.service.graph.nodes.items()}
        catalog = self.service._grounded_catalog(self.catalog)
        profile, _ = QueryRouter(catalog=catalog).plan('', reference_time=cutoff,
            start_date=start, end_date=end, memory_kinds=kinds or (), task_context=context)
        eligible = catalog.eligible_ids(as_of=cutoff, lanes=LANES | DRILLDOWN_LANES)
        # Project/Decision/Replay version handles retain their selected version.
        # Memory guidance continues to honor the latest lifecycle, so a retired
        # canonical memory cannot be revived with an older active handle.
        if retained_key in catalog.items:
            retained = catalog.get(retained_key)
            if not retained['lane'].startswith(('memory:', 'candidate:')) and retained['available_from'] <= cutoff:
                eligible.add(retained_key)
        represented = {cid for key in eligible if catalog.get(key)['lane'].startswith('memory:')
            for field in ('support_candidate_ids', 'contradiction_candidate_ids')
            for cid in catalog.get(key).get(field, ())}
        visible = {}
        for key in eligible:
            item = catalog.get(key)
            lane = item['lane']
            if item.get('valid_from') and item['valid_from'] > cutoff:
                continue
            if item.get('valid_to') and item['valid_to'] < cutoff:
                continue
            if lane.startswith(('memory:', 'candidate:')):
                factor, uncertain = scope_match(item.get('scope', {}), profile)
                if factor == 0:
                    continue
                if lane.startswith('candidate:') and (item['object_id'] in represented or
                    not any(item.get('scope', {}).values()) or uncertain or
                    item.get('use_scope') == 'audit_only'):
                    continue
                if kinds and lane.split(':')[1] not in kinds:
                    continue
            if lane.startswith('replay:'):
                a, b = item.get('start_date', item['available_from']), item.get('end_date', item['available_from'])
            else:
                a, b = item.get('valid_from'), item.get('valid_to')
            if end and a and a > end or start and b and b < start:
                continue
            visible[key] = item
        windows = {key: w for key, w in self.windows.items() if w.available_from <= cutoff
            and all(dates.get(n) is not None and dates[n].isoformat() <= w.available_from for n in w.node_ids)
            and (not end or w.start_date <= end) and (not start or w.end_date >= start)}
        return graph, visible, windows, profile

    def _envelope(self, cutoff):
        from graph_context_mem.legacy.memory.quarantine import memory_construction_summary
        return dict(source=self.snapshot.source_fingerprint if self.snapshot else self.service.index.fingerprint,
            run_id=self.service.graph.run_id, build_id=self.snapshot.build_id if self.snapshot else None,
            reference_time=cutoff, availability=dict(derived='ready' if self.snapshot else
                ('navigation_unavailable' if self.service.derived_index is not None else 'not_built'),
                channels='available'), diagnostics=list(self.diagnostics), items=[], next_cursor=None,
            memory_construction=memory_construction_summary(
                self.snapshot.memory_extraction_coverage if self.snapshot else None,cutoff=cutoff))

    @staticmethod
    def _validate(limit, max_chars, start=None, end=None, granularity=None, kinds=None):
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError('limit must be an integer between 1 and 50')
        if type(max_chars) is not int or not 1 <= max_chars <= 50000:
            raise ValueError('max_chars must be an integer between 1 and 50000')
        for value in (start, end):
            _date_input(value)
        if start and end and start > end:
            raise ValueError('Inverted date range')
        if granularity is not None:
            Granularity(granularity)
        if kinds is not None:
            if not isinstance(kinds, list):
                raise ValueError('memory_kinds must be a list')
            for kind in kinds:
                MemoryKind(kind)

    def _cursor(self, binding, position):
        payload = f'page:{position}:{binding}'
        signature = hmac.new(self._cursor_key, payload.encode(), hashlib.sha256).hexdigest()
        return payload + ':' + signature

    def _cursor_position(self, cursor, binding, count):
        # Only canonical, authenticated tokens issued by this captured service
        # state can resume a page. No per-request cursor records are retained.
        if isinstance(cursor, str) and len(cursor) <= 160 and cursor.isascii():
            parts = cursor.split(':')
            if len(parts) == 4 and parts[0] == 'page' and parts[1].isascii() and parts[1].isdigit():
                position = int(parts[1])
                expected = self._cursor(binding, position)
                if 0 < position < count and hmac.compare_digest(cursor, expected):
                    return position
        raise ValueError('Invalid cursor or changed source/build/cutoff/filter/ordering')

    def _page(self, cards, envelope, filters, limit, max_chars, cursor):
        binding = hashlib.sha256(_json([envelope['source'], envelope['run_id'], envelope['build_id'],
            envelope['reference_time'], filters, limit, max_chars, 'directory-order-v1',
            [card['handle'] for card in cards]]).encode()).hexdigest()
        position = 0
        if cursor is not None:
            position = self._cursor_position(cursor, binding, len(cards))
        if len(_json(envelope)) > max_chars:
            raise ValueError('max_chars below minimum navigation envelope budget')
        # Reserve the actual token length before accepting each card. Never
        # advance over an omitted item: it becomes the first item on next page.
        for card in cards[position:position + limit]:
            more = position + len(envelope['items']) + 1 < len(cards)
            tentative = {**envelope, 'items': envelope['items'] + [card],
                'next_cursor': self._cursor(binding, position + len(envelope['items']) + 1) if more else None}
            if len(_json(tentative)) > max_chars:
                if not envelope['items']:
                    raise ValueError('max_chars below minimum budget for next directory card')
                break
            envelope['items'].append(card)
        next_position = position + len(envelope['items'])
        if next_position < len(cards):
            envelope['next_cursor'] = self._cursor(binding, next_position)
        return envelope

    def _card(self, category, key, state, cutoff):
        graph, visible, windows, profile = state
        relations = []
        fields = {}
        if category == 'derived':
            item = visible[key]
            lane = item['lane']
            title = item.get('name') or item.get('title') or item.get('question') or item.get('statement') or item['object_id']
            summary = next((item[f] for f in ('current_state','narrative','statement','discussion','goal') if item.get(f)), '')
            fields = dict(version_id=key, available_from=item['available_from'],
                detail={'tool': 'get_replay_entry' if lane.startswith('replay:') else 'get_evolution_object',
                    'entry_id' if lane.startswith('replay:') else 'object_id': key, 'reference_time': cutoff})
            if lane == 'project':
                relations = ['windows','decisions','evidence']
            elif lane.startswith(('memory:', 'candidate:')):
                from graph_context_mem.legacy.context_package import memory_card_metadata
                fields.update(memory_card_metadata(item))
                fields['scope_uncertain'] = scope_match(item.get('scope', {}), profile)[1]
                if lane.startswith('candidate:'):
                    fields.update(globally_promoted=False, candidate_current=True, promotion_state='task_local')
                relations = ['windows','evidence']
            else:
                relations = ['evidence']
            timing = {f:item[f] for f in ('start_date','end_date','valid_from','valid_to') if f in item}
            type_name = lane
        elif category == 'window':
            w = windows[key]
            title, summary, type_name = key + ' ' + w.granularity.value, '', 'window'
            timing = dict(start_date=w.start_date, end_date=w.end_date, granularity=w.granularity.value)
            fields = dict(window_id=key, available_from=w.available_from)
            relations = ['replay','children','contains','previous','next','semantic','evidence']
        elif category == 'channel':
            c = graph.channels[key]
            title, summary, type_name, timing = c.label or key, c.summary or '', 'channel', {}
            fields = dict(channel_id=key, member_count=len(c.member_node_ids))
            relations = ['members']
        else:
            n = graph.nodes[key]
            title, summary, type_name, timing = key, '', 'evidence', {'graph_date':n.graph_date}
            fields = dict(node_id=key, detail=dict(tool='read_evidence',node_id=key,reference_time=cutoff))
        return dict(handle=self._handle(category,key), title=str(title)[:160], type=type_name,
            time=timing, summary=str(summary)[:240], summary_truncated=len(str(summary))>240,
            expandable_relations=relations, **fields)

    def browse(self, *, kind, reference_time=None, start_date=None, end_date=None,
               granularity=None, memory_kinds=None, task_context=None, limit=20, max_chars=8000, cursor=None):
        if kind not in {'projects','windows','memory','channels'}:
            raise ValueError('Unknown directory kind')
        self._validate(limit,max_chars,start_date,end_date,granularity,memory_kinds)
        _date_input(reference_time)
        _date_input(self.service.reference_time)
        cutoff = self.service._cutoff(reference_time) or date.today().isoformat()
        context = freeze_task_context(task_context)
        state = self._state(cutoff, context, start_date, end_date, memory_kinds)
        graph, visible, windows, _ = state
        if kind == 'channels':
            targets = [('channel',key) for key,c in sorted(graph.channels.items())
                if any((not start_date or graph.nodes[n].graph_date >= start_date) and
                    (not end_date or graph.nodes[n].graph_date <= end_date)
                    for n in c.member_node_ids)]
        elif kind == 'windows':
            targets = [('window',key) for key,w in sorted(windows.items(),
                key=lambda pair:(pair[1].start_date,pair[1].end_date,pair[1].granularity.value,pair[0]))
                if not granularity or w.granularity.value == granularity]
        else:
            rows = [(key,item) for key,item in visible.items() if
                item['lane'] == 'project'] if kind == 'projects' else [
                (key,item) for key,item in visible.items() if item['lane'].startswith(('memory:','candidate:'))]
            rows.sort(key=lambda pair:(pair[1].get('name',''),pair[1]['object_id'],pair[0]) if kind == 'projects'
                else (pair[1]['lane'],pair[1]['object_id'],pair[0]))
            targets = [('derived',key) for key,_ in rows]
        cards = [self._card(category,key,state,cutoff) for category,key in targets]
        filters = dict(kind=kind,start_date=start_date,end_date=end_date,granularity=granularity,
            memory_kinds=memory_kinds,task_context=dict(context) if context is not None else None)
        return self._page(cards,self._envelope(cutoff),filters,limit,max_chars,cursor)

    def expand(self, *, handle, relation, reference_time=None, task_context=None,
               limit=20, max_chars=8000, cursor=None):
        self._validate(limit,max_chars)
        _date_input(reference_time)
        _date_input(self.service.reference_time)
        cutoff = self.service._cutoff(reference_time) or date.today().isoformat()
        context = freeze_task_context(task_context)
        with self.lock:
            target = self.targets.get(handle) if isinstance(handle,str) else None
        if target is None:
            raise ValueError('Unknown or stale navigation handle')
        category,key = target
        state = self._state(cutoff,context,retained_key=key if category=='derived' else None)
        graph,visible,windows,_ = state
        inventory = {'derived':visible,'window':windows,'channel':graph.channels,'evidence':graph.nodes}
        if key not in inventory[category]:
            raise ValueError('Navigation handle unavailable at reference_time or task scope')
        if relation not in self._card(category,key,state,cutoff)['expandable_relations']:
            raise ValueError('Unsupported relation for navigation handle')
        links, diagnostics = [], []
        def add(cat, identifier, kind, origin, evidence=()):
            if not isinstance(identifier,str) or not identifier:
                diagnostics.append('malformed_relation_reference')
                return
            if identifier not in inventory[cat]:
                all_inventory = {'derived':self.catalog.items,'window':self.windows,
                    'channel':self.service.graph.channels,'evidence':self.service.graph.nodes}[cat]
                diagnostics.append('unavailable_relation_target' if identifier in all_inventory else 'unresolved_relation_target')
                return
            if any(n not in graph.nodes for n in evidence):
                diagnostics.append('unavailable_relation_evidence')
                return
            links.append((cat,identifier,kind,origin,tuple(evidence)))
        def derived_ref(identifier, kind, origin):
            if not isinstance(identifier,str) or not identifier:
                diagnostics.append('malformed_relation_reference')
                return
            if identifier in self.catalog.items:
                add('derived',identifier,kind,origin)
                return
            candidates = [k for k,i in visible.items() if i['object_id']==identifier]
            if len(candidates)==1:
                add('derived',candidates[0],kind,origin)
            else:
                diagnostics.append('unavailable_relation_target' if any(i['object_id']==identifier
                    for i in self.catalog.items.values()) else 'unresolved_relation_target')
        if category == 'derived':
            item = visible[key]
            if relation == 'evidence':
                for n in item.get('evidence_node_ids',()): add('evidence',n,'evidence','catalog')
            elif relation == 'windows':
                for w in item.get('window_ids',item.get('source_window_ids',())): add('window',w,'supports','catalog')
            elif relation == 'decisions':
                for d in item.get('decision_thread_ids',()): derived_ref(d,'decision','catalog')
        elif category == 'channel':
            for n in graph.channels[key].member_node_ids: add('evidence',n,'member','channel')
        elif relation == 'replay':
            for k,i in sorted(visible.items()):
                if i['lane'].startswith('replay:') and i.get('window_id')==key:
                    add('derived',k,'replay','catalog',i.get('evidence_node_ids',()))
        elif relation == 'evidence':
            for n in windows[key].node_ids: add('evidence',n,'evidence','window')
        else:
            records = self.semantic if relation == 'semantic' else self.relations
            selected = []
            for r in records:
                identifier = None
                if relation in {'children','contains'} and r.relation_type=='contains' and r.from_id==key:
                    identifier = r.to_id
                elif relation == 'previous' and r.relation_type=='follows' and r.from_id==key:
                    identifier = r.to_id
                elif relation == 'next' and r.relation_type=='follows' and r.to_id==key:
                    identifier = r.from_id
                elif relation == 'semantic' and key in (r.from_id,r.to_id):
                    identifier = r.to_id if r.from_id==key else r.from_id
                if identifier is not None:
                    selected.append((r,identifier))
            if relation == 'children':
                contained = {identifier for r,identifier in selected if identifier in windows
                    and all(n in graph.nodes for n in r.evidence_node_ids)}
                # Remove a target only if a visible intermediate on an explicit
                # containment branch also contains it. No date-derived tree.
                deeper = {r.to_id for r in self.relations if r.relation_type=='contains'
                    and r.from_id in contained and r.to_id in contained
                    and all(n in graph.nodes for n in r.evidence_node_ids)}
                selected = [(r,i) for r,i in selected if i not in deeper]
            for r,i in selected: add('window',i,r.relation_type,r.producer,r.evidence_node_ids)
        cards=[]
        seen=set()
        for cat,identifier,kind,origin,evidence in sorted(links,key=lambda x:(x[0],x[1],x[2],x[3])):
            identity=(cat,identifier,kind,origin,evidence)
            if identity in seen: continue
            seen.add(identity)
            cards.append({**self._card(cat,identifier,state,cutoff), 'relation_type':kind,
                'relation_origin':origin, 'evidence':[dict(tool='read_evidence',node_id=n,reference_time=cutoff)
                    for n in evidence[:4]], 'evidence_omitted_count':max(0,len(evidence)-4)})
        envelope = self._envelope(cutoff)
        envelope.update(handle=handle,relation=relation)
        envelope['diagnostics'].extend(sorted(set(diagnostics)))
        return self._page(cards,envelope,dict(handle=handle,relation=relation,
            task_context=dict(context) if context is not None else None),limit,max_chars,cursor)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.navigation')
del _preserve_public_identity
