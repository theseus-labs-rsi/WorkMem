"""Compatibility entrypoint; implementation lives in interfaces.cli."""
if __name__ == '__main__':
    import runpy
    runpy.run_module('graph_context_mem.interfaces.cli', run_name='__main__')
else:
    import importlib
    import sys
    sys.modules[__name__] = importlib.import_module('graph_context_mem.interfaces.cli')
