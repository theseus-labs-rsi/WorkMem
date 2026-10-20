"""Public index API."""

from graph_context_mem.legacy.index_core import *
from graph_context_mem.legacy.filtered_index import GraphIndex


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.index')
del _preserve_public_identity
