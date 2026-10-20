"""Public retrieval exports, lazy so workspace readers avoid legacy indexes."""

__all__ = [
    "ExpansionPath",
    "HybridRetriever",
    "RetrievalMatch",
    "RetrievalResult",
    "SearchRequest",
]


def __getattr__(name):
    if name not in __all__:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    from importlib import import_module
    target = 'best_first' if name == 'HybridRetriever' else 'types'
    value = getattr(import_module(f'{__name__}.{target}'), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
