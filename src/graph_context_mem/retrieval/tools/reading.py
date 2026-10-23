"""Batch full-original, derived and exact passage reads with one bound cursor."""
from hashlib import sha256

from graph_context_mem.retrieval.service import _body_sections, _int, _json


class Reading:
    def read(self, refs, cursor=None, max_chars=None, format='text'):
        if format not in {'text', 'json'}:
            raise ValueError('format must be text or json')
        if max_chars is not None:
            _int(max_chars, 'max_chars')
        budget = self.service.full_read_max_chars if max_chars is None else max_chars
        resolved = self._refs(refs)
        bodies = []
        for value in resolved:
            record = value.get('record')
            if record is None or not self.service._eligible(record, {'as_of': self.as_of}):
                raise ValueError('Read ref is not content or is outside visibility')
            kind = value['kind']
            if kind == 'section':
                if format != 'text':
                    raise ValueError('Sections require text format')
                text = value['section']['text']
            elif kind == 'passage':
                text = value['document']['text']
            elif kind == 'node':
                raw = self.service.snapshot.nodes[record['id']]
                text = _json(raw) if format == 'json' else '\n\n'.join(
                    '[' + s['id'] + ']\n' + s['text'] for s in _body_sections(raw))
            else:
                text = _json({k: record.get(k) for k in ('id', 'title', 'summary', 'kind', 'level',
                    'status', 'memory_kind', 'scope', 'source_refs', 'evidence_node_ids', 'payload')})
            content_type = 'passage' if kind == 'passage' else 'original' if kind in {'node', 'section'} else 'derived'
            meta = dict(ref=value['ref'], kind=kind, content_type=content_type, format=format,
                        total_chars=len(text), content_sha256=sha256(text.encode()).hexdigest())
            if content_type == 'original':
                meta['node_id'] = record['id']
            if kind == 'section':
                meta['section_id'] = value['section_id']
            if kind == 'passage':
                doc = value['document']
                meta.update(source_ref=record['ref'], section_id=doc.get('section_id'),
                            start_offset=doc['start_offset'], end_offset=doc['end_offset'])
            if content_type == 'derived':
                sources = self._source_refs(record, {'as_of': self.as_of})
                meta.update(source_refs=sources[:2], source_count=len(sources), sources_truncated=len(sources) > 2)
            bodies.append((meta, text))
        base = 1000000001
        binding = self._binding(['read', refs, max_chars, format, self.as_of,
                                 [m['content_sha256'] for m, _ in bodies]])
        position = self.service._position(cursor, binding, len(bodies) * base)
        index, offset = divmod(position, base)
        if offset > len(bodies[index][1]):
            raise ValueError('Read cursor offset exceeds content')
        out = self._base()
        while index < len(bodies):
            meta, text = bodies[index]

            def trial(count):
                end = offset + count
                next_index, next_offset = (index + 1, 0) if end == len(text) else (index, end)
                nxt = self.service._cursor(binding, next_index * base + next_offset) if next_index < len(bodies) else None
                item = dict(meta, content=text[offset:end], offset=offset,
                            next_offset=end if end < len(text) else None, full_content=offset == 0 and end == len(text))
                return {**out, 'items': out['items'] + [item], 'next_cursor': nxt, 'truncated': nxt is not None}

            remaining = len(text) - offset
            # Completion removes a signed cursor: size is not monotone there.
            complete = trial(remaining)
            if self._fits(complete, budget):
                out = complete
                index, offset = index + 1, 0
                continue
            minimum = trial(min(1, remaining))
            if not self._fits(minimum, budget):
                if not out['items']:
                    return self._budget_error(minimum, self.service._cursor(binding, index * base + offset))
                break
            low, high = 0, len(text) - offset
            while low < high:
                mid = (low + high + 1) // 2
                if self._fits(trial(mid), budget):
                    low = mid
                else:
                    high = mid - 1
            out = trial(low)
            offset += low
            if offset == len(text):
                index, offset = index + 1, 0
            else:
                break
        return out
