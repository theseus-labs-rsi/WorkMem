#!/usr/bin/env bash
set -euo pipefail
umask 077

graphmem_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
graphmem_python="${GRAPHMEM_PYTHON:-${graphmem_root}/.venv/bin/python}"
if [[ ! -x "$graphmem_python" ]]; then
  printf 'Python runtime not found: %s (set GRAPHMEM_PYTHON)\n' "$graphmem_python" >&2
  exit 2
fi
export PYTHONPATH="${graphmem_root}/src${PYTHONPATH:+:${PYTHONPATH}}"
exec "$graphmem_python" -m graph_context_mem.graphmem_entry "$@"
