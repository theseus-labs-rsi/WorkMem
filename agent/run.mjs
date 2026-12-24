#!/usr/bin/env node
// WorkMem single-task adapter for the Claude Agent SDK.
import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';

const replayTools = ['browse', 'search', 'read', 'expand'].map(n => 'mcp__replay-workspace__' + n);
const runtimeKeys = ['PATH', 'LANG', 'LC_ALL', 'TZ', 'TMPDIR', 'TEMP', 'TMP',
  'SSL_CERT_FILE', 'NODE_EXTRA_CA_CERTS', 'MAX_MCP_OUTPUT_TOKENS', 'CLAUDE_CODE_MAX_OUTPUT_TOKENS'];

function required(value, name) {
  if (typeof value !== 'string' || !value.trim()) throw new Error('Missing ' + name);
  return value.trim();
}

function resolveServers(servers, env) {
  const result = {};
  for (const [name, config] of Object.entries(servers)) {
    if (name !== 'replay-workspace' || !config.command) throw new Error('Expected Replay stdio MCP');
    const variables = {};
    for (const [key, value] of Object.entries(config.env || {})) {
      const ref = /^\$\{([A-Z0-9_]+)\}$/.exec(value);
      variables[key] = ref ? required(env[ref[1]], ref[1]) : value;
    }
    result[name] = { command: config.command, args: config.args || [], env: variables };
  }
  return result;
}

function inside(root, file) {
  if (typeof file !== 'string' || !file.trim()) return false;
  const relative = path.relative(root, path.resolve(root, file));
  if (path.isAbsolute(relative) || relative === '..' || relative.startsWith('..' + path.sep)) return false;
  let target = root;
  for (const part of relative.split(path.sep)) {
    if (['.claude', '.agent', '.git', '.ssh', '.aws'].includes(part) || part.startsWith('.env')) return false;
    target = path.join(target, part);
    try {
      if (fs.lstatSync(target).isSymbolicLink()) return false;
    } catch (err) {
      if (err.code !== 'ENOENT') return false;
    }
  }
  return true;
}

export function taskOptions(task, environment, abortController) {
  const cwd = fs.realpathSync(required(task.cwd, 'task directory'));
  const provider = task.customProvider ?? {};
  const key = required(environment[provider.apiKeyEnv || 'WORKMEM_API_KEY'], 'provider credential');
  const model = required(provider.modelName ?? environment.WORKMEM_QUERY_MODEL ?? environment.WORKMEM_MODEL, 'model');
  const base = new URL(required(provider.baseUrl || environment.WORKMEM_ANTHROPIC_BASE_URL || environment.WORKMEM_BASE_URL, 'provider URL'));
  if (base.username || base.password || base.search || base.hash ||
      !(base.protocol === 'https:' || (base.protocol === 'http:' &&
        ['localhost', '127.0.0.1', '[::1]'].includes(base.hostname)))) throw new Error('Invalid provider URL');
  const env = Object.fromEntries(runtimeKeys.filter(k => environment[k]).map(k => [k, environment[k]]));
  env.HOME = task.runtimeEnvironment?.HOME ?? cwd;
  env.CLAUDE_CONFIG_DIR = task.runtimeEnvironment?.CLAUDE_CONFIG_DIR ?? path.join(env.HOME, '.claude');
  if (![env.HOME, env.CLAUDE_CONFIG_DIR].every(p => path.isAbsolute(p))) throw new Error('Expected absolute runtime paths');
  env.ANTHROPIC_AUTH_TOKEN = key;
  env.ANTHROPIC_MODEL = model;
  env.ANTHROPIC_BASE_URL = base.href.replace(/\/$/, '');
  env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1';
  for (const alias of ['HAIKU', 'SONNET', 'OPUS']) env['ANTHROPIC_DEFAULT_' + alias + '_MODEL'] = model;

  const servers = resolveServers(task.mcpServers || {}, environment);
  const replay = Object.hasOwn(servers, 'replay-workspace');
  const policy = task.toolPolicy ?? (replay ? 'replay_workspace' : 'build');
  if (replay ? !['replay_workspace', 'replay_mcp_only'].includes(policy) : policy !== 'build') {
    throw new Error('MCP and tool policy do not match');
  }
  const tools = policy === 'replay_mcp_only' ? [] : ['Read', 'Write', 'Edit'];
  const shell = !replay && task.name !== 'Daily Replay';
  if (!replay) tools.push('Glob', 'Grep');
  if (shell) tools.push('Bash');
  const permitted = (tool, input) => {
    if (replay && replayTools.includes(tool)) return true;
    if (!tools.includes(tool)) return false;
    if (tool === 'Bash') return shell && !input.dangerouslyDisableSandbox;
    if (tool === 'Glob' || tool === 'Grep') {
      const glob = tool === 'Glob' ? input.pattern : input.glob;
      return inside(cwd, input.path ?? '.') && (!glob ||
        (!path.isAbsolute(glob) && !glob.split('/').includes('..')));
    }
    return inside(cwd, input.file_path);
  };
  const reason = 'Outside the WorkMem task scope';
  return {
    cwd, env, model, abortController, tools, mcpServers: servers, strictMcpConfig: true,
    settingSources: [], plugins: [], permissionMode: 'default',
    ...(task.systemPrompt ? { systemPrompt: task.systemPrompt } : {}),
    ...(task.resume ? { resume: task.resume } : {}),
    ...(shell ? { sandbox: { enabled: true, failIfUnavailable: true, allowUnsandboxedCommands: false,
      autoAllowBashIfSandboxed: true, network: { allowedDomains: [] } } } : {}),
    hooks: { PreToolUse: [{ hooks: [async event => permitted(event.tool_name, event.tool_input) ? {} :
      { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: reason } }] }] },
    canUseTool: async (name, input) => permitted(name, input)
      ? { behavior: 'allow', updatedInput: input } : { behavior: 'deny', message: reason },
  };
}

export async function runTask(task, query, environment = process.env) {
  const started = Date.now();
  const timeout = task.timeout ?? 1800;
  if (!Number.isFinite(timeout) || (timeout !== -1 && timeout <= 0)) throw new Error('Invalid timeout');
  const controller = new AbortController();
  const options = taskOptions(task, environment, controller);
  const report = { id: task.id, status: 'failed', claudeSessionId: null,
    textOutputs: [], toolCalls: [], stdout: '' };
  const calls = new Map();
  const timer = timeout === -1 ? null : setTimeout(() => controller.abort(), timeout * 1000);
  try {
    for await (const event of query({ prompt: task.prompt, options })) {
      if (event.session_id) report.claudeSessionId = event.session_id;
      const now = Date.now();
      if (['assistant', 'user'].includes(event.type)) {
        for (const part of event.message?.content || []) {
          if (part.type === 'tool_use') {
            const entry = { id: part.id, tool: part.name, input: part.input, state: 'started', startedAt: now };
            calls.set(part.id, entry);
            report.toolCalls.push(entry);
          } else if (part.type === 'tool_result' && calls.has(part.tool_use_id)) {
            const entry = calls.get(part.tool_use_id);
            entry.durationMs = now - entry.startedAt;
            entry.state = part.is_error ? 'failed' : 'completed';
          } else if (part.type === 'text' && event.type === 'assistant') report.textOutputs.push(part.text);
        }
      }
      if (event.type === 'result') {
        report.status = event.subtype === 'success' && !event.is_error ? 'passed' : 'failed';
        if (event.result && report.textOutputs.at(-1) !== event.result) report.textOutputs.push(event.result);
        report.stdout = JSON.stringify({ type: 'result', timestamp: now, subtype: event.subtype,
          result: event.result, isError: event.is_error, usage: event.usage, durationMs: event.duration_ms,
          part: event });
      }
    }
  } catch (err) {
    report.status = 'failed';
    report.errorMessage = String(err.message || 'SDK request failed');
  } finally {
    clearTimeout(timer);
    if (controller.signal.aborted) report.status = 'timeout';
    report.durationMs = Date.now() - started;
  }
  const secret = options.env.ANTHROPIC_AUTH_TOKEN;
  const redacted = JSON.stringify(report, (_, v) => typeof v === 'string' ? v.replaceAll(secret, '[REDACTED]') : v);
  return JSON.parse(redacted);
}

async function main() {
  process.umask(0o077);
  const [file, flag, output] = process.argv.slice(2);
  if (file === '--help') return console.log('WorkMem: node agent/run.mjs TASK.json -o REPORT.json');
  if (!file || flag !== '-o' || !output) throw new Error('Invalid arguments');
  const { tasks } = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!Array.isArray(tasks) || tasks.length !== 1) throw new Error('Expected exactly one task');
  const { query } = await import('@anthropic-ai/claude-agent-sdk');
  const row = await runTask(tasks[0], query);
  const staging = output + '.' + randomUUID();
  fs.writeFileSync(staging, JSON.stringify({ tasks: [row] }), { mode: 0o600, flag: 'wx' });
  fs.renameSync(staging, output);
  if (row.status !== 'passed') process.exitCode = 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href) {
  main().catch(error => {
    console.error(error.code === 'ERR_MODULE_NOT_FOUND' ? 'WorkMem: run npm ci in the repository root.'
      : 'WorkMem: check task configuration, runtime dependencies and credentials.');
    process.exitCode = 1;
  });
}
