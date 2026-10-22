"""Four stable Agent operations over a published read-only workspace."""
from .common import Common
from .navigation import Navigation
from .reading import Reading
from .search import Search


class ContextTools(Navigation, Reading, Search, Common):
    """browse/search/read/expand share exact refs, scope and snapshot visibility."""
