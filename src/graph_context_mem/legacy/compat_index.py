"""Index API with cutoff-safe loading for legacy indexes."""

import gzip
import json

from graph_context_mem.legacy.index_core import *
from graph_context_mem.legacy.index_core import GraphIndex as Base


class GraphIndex(Base):
    @classmethod
    def load(cls, path):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("version") == INDEX_VERSION:
            records = {
                row["record_id"]: IndexRecord(
                    row["record_id"], row["item_id"], row["kind"], row["node_type"],
                    row.get("graph_date"), int(row.get("match_offset", 0)),
                    row["text"], tuple(map(float, row["vector"])),
                ) for row in payload["records"]
            }
        elif payload.get("version") == 1:
            records = {
                row["item_id"]: IndexRecord(
                    row["item_id"], row["item_id"], "g1", row["node_type"],
                    row.get("graph_date"), 0, row["text"],
                    tuple(map(float, row["vector"])),
                ) for row in payload["records"] if row["kind"] == "g1"
            }
        else:
            raise ValueError(f"Unsupported index version: {payload.get('version')}")
        return cls(payload["run_id"], payload["fingerprint"], records)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.compat_index')
del _preserve_public_identity
