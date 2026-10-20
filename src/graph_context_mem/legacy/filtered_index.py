"""Query-filtered index ranking so future records cannot affect candidate rank."""

from collections import Counter
import math

from graph_context_mem.legacy.compat_index import GraphIndex as Base
from graph_context_mem.legacy.index_core import SearchHit, _cosine, _exact_raw_position, tokenize


class GraphIndex(Base):
    def _eligible_records(self, kinds, allowed_item_ids):
        return {
            record_id: record
            for record_id, record in self._records.items()
            if (not kinds or record.kind in kinds)
            and (allowed_item_ids is None or record.item_id in allowed_item_ids)
        }

    def _lexical_hits(self, query, top_k, kinds, allowed_item_ids=None):
        query_tokens = tokenize(query)
        records = self._eligible_records(kinds, allowed_item_ids)
        if not query_tokens or not records:
            return ()
        frequencies = {key: self._term_frequencies[key] for key in records}
        document_frequencies = Counter()
        for key in records:
            document_frequencies.update(set(self._tokens[key]))
        average_length = sum(len(self._tokens[key]) for key in records) / len(records) or 1.0
        scored = []
        for record_id, record in records.items():
            score = 0.0
            for token in query_tokens:
                frequency = frequencies[record_id].get(token, 0)
                if not frequency:
                    continue
                df = document_frequencies[token]
                idf = math.log(1.0 + (len(records) - df + 0.5) / (df + 0.5))
                length = len(self._tokens[record_id])
                denominator = frequency + 1.2 * (0.25 + 0.75 * length / average_length)
                score += idf * (frequency * 2.2 / denominator)
            content = record.text.split("\n__NODE_METADATA__\n", 1)[0]
            query_text = query.casefold().strip()
            local = _exact_raw_position(content, query)
            if local >= 0:
                score += 1.0 + len(query_text) / max(1, len(content))
            if score > 0.0:
                scored.append(SearchHit(
                    record.item_id, record.kind, record.node_type, record.graph_date,
                    record.text, record.match_offset + max(0, local), score, 0.0,
                ))
        return self._deduplicate_hits(scored, top_k=top_k, score_name="lexical_score")

    def _semantic_hits(self, vector, top_k, kinds, allowed_item_ids=None):
        scored = [
            SearchHit(
                record.item_id, record.kind, record.node_type, record.graph_date,
                record.text, record.match_offset, 0.0, _cosine(vector, record.vector),
            )
            for record in self._eligible_records(kinds, allowed_item_ids).values()
        ]
        return self._deduplicate_hits(scored, top_k=top_k, score_name="semantic_score")

    def search(self, query, query_vector, top_k=10, kinds=None, allowed_item_ids=None):
        if top_k < 1:
            raise ValueError("top_k must be positive")
        from graph_context_mem.legacy.index_core import IndexSearchResult
        return IndexSearchResult(
            self._lexical_hits(query, top_k, kinds, allowed_item_ids),
            self._semantic_hits(query_vector, top_k, kinds, allowed_item_ids),
        )


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.filtered_index')
del _preserve_public_identity
