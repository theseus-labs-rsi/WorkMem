"""Private four-tool policy adapter; never modifies a shared/frozen Agent file."""
from pathlib import Path
import re

POLICY = '''function replayToolPolicy(value) {
  if (value === undefined) return null;
  if (!['replay_mcp_only', 'replay_workspace'].includes(value)) throw new Error('Unknown toolPolicy');
  const names = ['browse', 'search', 'read', 'expand'].map(name => `mcp__replay-workspace__${name}`);
  const tools = value === 'replay_workspace' ? ['Read', 'Write', 'Edit'] : [];
  return { tools, names: [...names, ...tools] };
}
'''


def prepare_runtime(source, directory):
    source = Path(source).resolve(strict=True)
    code = source.read_text(encoding='utf8')
    begin, end = '// BEGIN REPLAY TOOL POLICY\n', '// END REPLAY TOOL POLICY'
    if begin not in code or end not in code:
        # Other compatible runtimes may not use this repository's policy helper.
        return source
    prefix, remainder = code.split(begin, 1)
    _, suffix = remainder.split(end, 1)
    code = prefix + begin + POLICY + end + suffix
    # The SDK stays at the supplied runtime's original location after copying.
    code = re.sub(r"(\bfrom\s+)(['\"])(\.[^'\"]+)\2",
        lambda m: m[1] + m[2] + (source.parent / m[3]).resolve().as_uri() + m[2], code)
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / 'ClaudeCode-four-tools.mjs'
    target.touch(mode=0o600, exist_ok=False)
    target.write_text(code, encoding='utf8')
    return target
