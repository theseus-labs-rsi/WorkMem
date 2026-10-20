"""Graph2.0 retrieval and MCP integration."""

__version__ = "0.1.0"

# Only register names here. Importing the package must not load providers,
# indexes, MCP servers, or any of their optional runtime dependencies.
from ._compat import install as _install_compatibility

_install_compatibility()
del _install_compatibility
