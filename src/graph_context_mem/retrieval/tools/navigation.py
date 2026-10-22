"""Catalog navigation and evidence relationships, without implicit original reads."""
from collections import defaultdict
from copy import deepcopy

from graph_context_mem.retrieval.service import LEVELS, _body_sections, _int, _strings


class Navigation:
    def browse(self, ref=None, scope=None, limit=20, cursor=None, max_chars=16000):
        scope = self._scope(scope)
        operation = ['browse', ref, scope, limit, max_chars]
        records = self.service.snapshot.records
        extras = {}
        if ref is None and not scope.get('kinds') and not scope.get('levels') and not scope.get('within') and not scope.get('memory_kinds'):
            cards = [dict(ref=self._handle('catalog', name=name), id=name, kind='catalog', title=name,
                          actions={'browse': {'tool': 'browse', 'arguments': {'ref': self._handle('catalog', name=name), 'scope': scope}}})
                     for name in ('projects', 'time', 'memory', 'nodes')]
            overview = self.service.get_index_overview()
            if scope:
                visible = {r['ref']: r for r in records.values() if self._eligible(r, scope)}
                overview['node_count'] = sum(r['kind'] == 'node' for r in visible.values())
                edges = [e for e in self.service.snapshot.edges if e.get('source_ref') in visible and e.get('target_ref') in visible]
                overview.update(relation_count=len(edges),
                    relation_types=sorted({str(e.get('relation_type') or 'unknown') for e in edges}))
                for level, info in overview['levels'].items():
                    rows = [r for r in visible.values() if r['level'] == level]
                    info.update(record_count=len(rows), window_count=sum(r['kind'] == 'window' for r in rows),
                        start_date=min((r['start_date'] for r in rows if r.get('start_date')), default=None),
                        end_date=max((r['end_date'] for r in rows if r.get('end_date')), default=None))
                overview['persistent_vectors'] = {'status': 'scope_filtered',
                    'message': 'Search reports scoped vector availability; global counts omitted.'}
            extras['overview'] = overview
        else:
            selected = None if ref is None else self._resolve(ref)
            if selected and selected['kind'] == 'catalog':
                name = selected['name']
                rows = [r for r in records.values() if r['kind'] == {
                    'projects': 'project', 'time': 'window', 'memory': 'memory', 'nodes': 'node'}[name]
                    and self._eligible(r, scope)]
                if name in {'projects', 'time'} and rows:
                    level = next(l for l in LEVELS if any(r['level'] == l for r in rows))
                    rows = [r for r in rows if r['level'] == level]
            elif selected and selected['kind'] == 'node':
                record = selected['record']
                if not self._anchor_visible(record, scope):
                    raise ValueError('Browse anchor is outside the visible scope')
                cards = []
                if scope.get('kinds') is not None and 'section' not in scope['kinds'] or scope.get('levels') is not None and 'node' not in scope['levels']:
                    return self._page(cards, operation, limit=limit, cursor=cursor, max_chars=max_chars)
                for section in _body_sections(self.service.snapshot.nodes[record['id']]):
                    section_ref = self._handle('section', node_ref=record['ref'], section_id=section['id'])
                    cards.append(dict(ref=section_ref, id=section['id'], kind='section', level='node',
                        title=section['id'], chars=len(section['text']), summary=section['text'][:160],
                        summary_truncated=len(section['text']) > 160,
                        actions={'read': {'tool': 'read', 'arguments': {'refs': [section_ref]}}}))
                return self._page(cards, operation, limit=limit, cursor=cursor, max_chars=max_chars)
            elif selected:
                parent = selected.get('record')
                if parent is None or not self._anchor_visible(parent, scope):
                    raise ValueError('Browse anchor is outside the visible scope')
                if parent['kind'] == 'project':
                    rows = [self.service._nodes[n] for n in parent.get('node_ids', []) if n in self.service._nodes]
                else:
                    child_refs = self.service.snapshot.children.get(parent['ref'], [])
                    if not child_refs and parent.get('origin_id'):
                        origins = [r['ref'] for r in records.values() if r['kind'] == 'window'
                                   and r['level'] == parent['level'] and r['id'] == parent['origin_id']]
                        child_refs = [ref for origin in origins for ref in self.service.snapshot.children.get(origin, [])]
                    rows = [records[r] for r in child_refs if r in records]
                    if not rows:
                        rows = [self.service._nodes[n] for n in parent.get('evidence_node_ids', []) if n in self.service._nodes]
            else:
                rows = list(records.values())
            rows = [r for r in rows if self._eligible(r, scope)]
            ranked = self.service._lexical(rows, '')
            cards = [self._card(r, scope) for r, _ in ranked]
        return self._page(cards, operation, limit=limit, cursor=cursor, max_chars=max_chars, extras=extras)

    def expand(self, refs, relations=None, depth=1, scope=None, limit=20, cursor=None, max_chars=16000):
        scope = self._scope(scope)
        _int(depth, 'depth', maximum=3)
        relations = ['sources', 'graph'] if relations is None else relations
        _strings(relations, 'relations')
        if not relations or set(relations) - {'sources', 'derived', 'graph', 'temporal'}:
            raise ValueError('Unknown or empty relation selection')
        anchors = self._refs(refs)
        for anchor in anchors:
            if 'record' not in anchor or not self._anchor_visible(anchor['record'], scope):
                raise ValueError('Expansion anchor is outside the visible scope')
        records = self.service.snapshot.records
        reverse = defaultdict(set)
        graph = defaultdict(list)
        for edge in self.service.snapshot.edges:
            source, target = edge.get('source_ref'), edge.get('target_ref')
            if source in records and target in records:
                graph[source].append((target, 'out', edge))
                graph[target].append((source, 'in', edge))
        for r in records.values():
            for ref in r.get('source_refs', []):
                reverse[ref].add(r['ref'])
        seeds = {a['record']['ref'] for a in anchors}
        frontier = sorted(seeds)
        visited = set(seeds)
        found = {}

        def add(target, origin, relation, distance, **details):
            if target not in records or target in seeds or not self._eligible(records[target], scope):
                return
            found.setdefault(target, []).append(dict(from_ref=origin, relation=relation, depth=distance, **details))

        for distance in range(1, depth + 1):
            following = set()
            for ref in frontier:
                record = records[ref]
                if 'sources' in relations:
                    targets = list(record.get('source_refs', [])) + self.service.snapshot.children.get(ref, [])
                    targets += [self.service._nodes[n]['ref'] for n in record.get('evidence_node_ids', []) if n in self.service._nodes]
                    for target in sorted(set(targets)):
                        add(target, ref, 'sources', distance)
                if 'derived' in relations:
                    for target in sorted(set(self.service.snapshot.parents.get(ref, [])) | reverse[ref]):
                        add(target, ref, 'derived', distance)
                nodes = [record['id']] if record['kind'] == 'node' else record.get('evidence_node_ids', [])
                if 'graph' in relations:
                    graph_seeds = {ref} | {self.service._nodes[n]['ref'] for n in nodes if n in self.service._nodes}
                    for graph_ref in sorted(graph_seeds):
                        if not self.service._eligible(records[graph_ref], {'as_of': scope.get('as_of')}):
                            continue
                        for target, direction, edge in graph.get(graph_ref, []):
                            add(target, ref, 'graph', distance, direction=direction, edge=deepcopy(edge))
                for node in nodes:
                    if node not in self.service._nodes:
                        continue
                    if 'temporal' in relations and distance == 1:
                        ordered = sorted((r for r in self.service._nodes.values() if self._eligible(r, scope)),
                                         key=lambda r: (self.service.snapshot.node_dates.get(r['id'], ''), r['id']))
                        position = next((i for i, r in enumerate(ordered) if r['id'] == node), None)
                        if position is not None:
                            for target in ordered[max(0, position - 5):position] + ordered[position + 1:position + 6]:
                                add(target['ref'], ref, 'temporal', distance)
                following.update(target for target in found if target not in visited)
            visited.update(following)
            frontier = sorted(following)
        cards = []
        for ref, connections in found.items():
            card = self._card(records[ref], scope)
            card['connections'] = connections
            cards.append(card)
        return self._page(cards, ['expand', refs, relations, depth, scope, limit, max_chars],
                          limit=limit, cursor=cursor, max_chars=max_chars)
