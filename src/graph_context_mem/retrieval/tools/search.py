"""Channel-preserving lexical and persistent-vector recall, never implicit writes."""
from copy import deepcopy
from itertools import zip_longest
import os
import re

from graph_context_mem.retrieval.service import _int, _json

STOPWORDS = set('a an the and or of to in on at by with from for as is are was were be been '
                'i me my you your we our it its this that these those do does did have has had '
                'can could would should will may what which how any some please suggest tell '
                'about thinking based answer question current date now'.split())


class Search:
    def search(self, query, scope=None, limit=10, cursor=None, max_chars=24000):
        if not isinstance(query, str) or not query.strip():
            raise ValueError('query must be nonempty; use browse for catalogs')
        _int(limit, 'limit', maximum=50)
        _int(max_chars, 'max_chars')
        scope = self._scope(scope)
        operation = ['search', query, scope, limit, max_chars]
        binding = self._binding(operation)
        if cursor is not None and binding not in self._search_cache:
            raise ValueError('Search cursor expired; repeat search without cursor')
        if binding not in self._search_cache:
            self._search_cache[binding] = self._recall(query, scope)
        stream, diagnostics, degraded = self._search_cache[binding]
        pos = self.service._position(cursor, binding, len(stream))
        out = self._base()
        out.pop('items')
        out.update(keyword_matches=[], vector_supplements=[], total_matches=len(stream),
                   diagnostics=out['diagnostics'] + diagnostics, status='degraded' if degraded else 'ready')
        out['diagnostics_count'] = len(out['diagnostics'])
        pending_channels = {channel for channel, _ in stream[pos:]}
        if len(pending_channels) == 2:
            # Reserve a usable first result from each channel before filling pages.
            # Keep order/cursor identity stable; compact previews, never evidence.
            second = next(i for i in range(pos + 1, len(stream)) if stream[i][0] != stream[pos][0])

            def reserved_size(values):
                trial = {**out, 'keyword_matches': [], 'vector_supplements': [],
                         'next_cursor': self.service._cursor(binding, second + 1) if second + 1 < len(values) else None,
                         'truncated': second + 1 < len(values)}
                for channel, card in values[pos:second + 1]:
                    trial['keyword_matches' if channel == 'keyword' else 'vector_supplements'].append(card)
                return len(_json(trial))

            if reserved_size(stream) > max_chars:
                stream = deepcopy(stream)
                for _, card in stream:
                    for field, cap in [('summary', 160), ('title', 160)]:
                        value = card.get(field)
                        if isinstance(value, str) and len(value) > cap:
                            card[field] = value[:cap]
                            card[field + '_truncated'] = True
                    if card.get('matches'):
                        card['matches'] = card['matches'][:1]
                        card['matches_truncated'] = card.get('match_count', 0) > 1
                required = reserved_size(stream)
                if required > max_chars:
                    return {**out, 'status': 'budget_too_small', 'required_min_chars': required,
                            'next_cursor': self.service._cursor(binding, pos), 'truncated': True}
        while pos < len(stream):
            channel, card = stream[pos]
            key = 'keyword_matches' if channel == 'keyword' else 'vector_supplements'
            if len(out[key]) >= limit:
                break
            nxt = self.service._cursor(binding, pos + 1) if pos + 1 < len(stream) else None
            trial = {**out, key: out[key] + [card], 'next_cursor': nxt, 'truncated': nxt is not None}
            if len(_json(trial)) > max_chars:
                if not out['keyword_matches'] and not out['vector_supplements']:
                    return {**out, 'status': 'budget_too_small', 'required_min_chars': len(_json(trial)),
                            'next_cursor': self.service._cursor(binding, pos), 'truncated': True}
                break
            out = trial
            pos += 1
        out.update(next_cursor=self.service._cursor(binding, pos) if pos < len(stream) else None,
                   truncated=pos < len(stream))
        if len(_json(out)) > max_chars:
            return {**out, 'keyword_matches': [], 'vector_supplements': [], 'status': 'budget_too_small',
                    'truncated': True, 'required_min_chars': len(_json(out))}
        return out

    def _recall(self, query, scope):
        rows = [r for r in self.service.snapshot.records.values() if self._eligible(r, scope)]
        filtered = re.sub(r'[A-Za-z0-9_]+',
                          lambda m: '' if m.group().casefold() in STOPWORDS else m.group(), query)
        lexical = self.service._lexical(rows, filtered) if filtered.strip() else []
        candidates = {r['ref']: r for r in rows}
        diagnostics, degraded = [], False
        semantic = {}
        if rows and self.service.embedding_provider is not None and self.service.vector_path.is_file():
            try:
                store = self.service._persistent_vectors()
                hits = store.search(query, provider=self.service.embedding_provider,
                    model=self.service._embedding_model_identity(), as_of=scope.get('as_of'),
                    statuses=scope.get('statuses'),
                    expected_snapshot=self.service.snapshot.snapshot_id, limit=None)
                for hit in hits:
                    ref = hit['source_ref']
                    if ref not in candidates:
                        continue
                    semantic.setdefault(ref, {'score': hit['score'], 'matches': []})
                    semantic[ref]['matches'].append(dict(
                        ref=self._handle('passage', document_id=hit['document_id']),
                        score=hit['score'], kind=hit['kind'], section_id=hit['section_id'],
                        start_offset=hit['start_offset'], end_offset=hit['end_offset'],
                        excerpt=hit['text'][:180], excerpt_truncated=len(hit['text']) > 180))
                missing = len(set(candidates) - set(semantic))
                if missing:
                    degraded = True
                    diagnostics.append(dict(code='partial_vector_coverage', missing_records=missing,
                        message='These records remain searchable lexically; explicitly rebuild the sidecar to cover all levels.'))
            except Exception as error:
                degraded = True
                reason = str(error)
                for key in (os.environ.get('ARK_API_KEY', ''),
                            getattr(getattr(self.service.embedding_provider, 'config', None), 'api_key', '')):
                    if key:
                        reason = reason.replace(key, '[REDACTED]')
                diagnostics.append(dict(code='vector_search_failed', error_type=type(error).__name__, reason=reason[:1000]))
                semantic = {}
        elif rows:
            degraded = True
            diagnostics.append(dict(code='vector_unavailable',
                message='Embedding provider or persistent vector index unavailable; no index was built or changed.'))
        keyword_rank = {r['ref']: (rank, reason) for rank, (r, reason) in enumerate(lexical, 1)}
        vector_refs = sorted(semantic, key=lambda ref: (-semantic[ref]['score'], ref))
        vector_rank = {ref: rank for rank, ref in enumerate(vector_refs, 1)}
        stream, seen = [], set()
        for pair in zip_longest([r['ref'] for r, _ in lexical], vector_refs):
            for channel, ref in zip(('keyword', 'vector'), pair):
                if ref is None or ref in seen:
                    continue
                seen.add(ref)
                card = self._card(candidates[ref], scope)
                card['matched_by'] = [name for name, ranking in [('keyword', keyword_rank), ('vector', vector_rank)] if ref in ranking]
                if ref in keyword_rank:
                    rank, reason = keyword_rank[ref]
                    card.update(keyword_rank=rank, keyword_score=reason['score'], matched_terms=reason.get('terms', []))
                if ref in vector_rank:
                    matches = semantic[ref]['matches']
                    card.update(vector_rank=vector_rank[ref], vector_score=semantic[ref]['score'],
                                matches=deepcopy(matches[:3]), match_count=len(matches), matches_truncated=len(matches) > 3)
                    card['actions']['read_match'] = {'tool': 'read', 'arguments': {'refs': [matches[0]['ref']]}}
                stream.append((channel, card))
        # Deduplication can leave long keyword-only runs. Re-interleave the two
        # independent queues so a per-channel page can always advance fairly.
        keyword = [item for item in stream if item[0] == 'keyword']
        vector = [item for item in stream if item[0] == 'vector']
        stream = [item for pair in zip_longest(keyword, vector) for item in pair if item is not None]
        return stream, diagnostics, degraded
