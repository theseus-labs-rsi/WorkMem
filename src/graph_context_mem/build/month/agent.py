"""WorkMem single-task runner for monthly replay and consolidation."""
from graph_context_mem.common.runtime import required, resolve_agent_path, runner_environment
import os
import math
import re
from pathlib import Path
import subprocess

from graph_context_mem.build.month.runner import _json, _read_json, _write


def workspace_path_contract(workspace, result_filename):
    workspace = Path(workspace).absolute()
    contract = _json(dict(workspace=str(workspace), result_file=str(workspace / result_filename)))
    return ('WORKSPACE_PATH_CONTRACT\n' + contract + '\nEND_WORKSPACE_PATH_CONTRACT\n'
        'These exact absolute paths are supplied by the controller for THIS request. '
        'Verify pwd before using tools. Do not infer, shorten, or reuse paths from earlier sessions. '
        'Write task outputs only within this workspace. Actually write result_file and read back '
        'the JSON from that exact path before finishing; printing JSON or claiming completion is not delivery.\n\n')


def prompt_content_limit(workspace, result_filename, max_input_chars, *, system_prompt=''):
    if type(max_input_chars) is not int or max_input_chars < 1:
        raise ValueError('Invalid model input character limit')
    if not isinstance(system_prompt, str):
        raise ValueError('Custom system prompt must be a string')
    available = max_input_chars - len(workspace_path_contract(workspace, result_filename)) - len(system_prompt)
    if available < 1:
        raise ValueError('Workspace path contract and custom system prompt exceed configured input character limit')
    return available


class ClaudeCodeMonthlyAgent:
    generation_stage = 'monthly_replay'
    requires_project_summaries = True
    description = 'Monthly workspace reconciliation'
    task_name = 'Monthly Agent Replay'
    result_filename = 'monthly-result.json'
    system_prompt = ''

    def __init__(self, agent_path=None,
                 node_executable='node', timeout_seconds=1800, generation_config=None, *, construction_language='zh'):
        from graph_context_mem.build.language import validate_language, select_prompt, output_instruction
        self.construction_language = validate_language(construction_language)
        if self.result_filename == 'project-evolution-delta.json':
            self.system_prompt = select_prompt('merge_delta', construction_language, self.system_prompt)
        elif self.result_filename == 'project-evolution-result.json':
            self.system_prompt = select_prompt('merge_system', construction_language, self.system_prompt)
        # Chinese output is explicit in the Chinese task template. Preserve the
        # original empty/default system and its exact historical budget.
        if construction_language == 'en':
            self.system_prompt += output_instruction(construction_language)
        if type(timeout_seconds) is not int or timeout_seconds < 1:
            raise ValueError('timeout_seconds must be a positive integer')
        if generation_config is None:
            from graph_context_mem.providers.generation import GenerationConfig
            generation_config = GenerationConfig.from_env(self.generation_stage)
        self.generation_config = generation_config
        self.agent_path = str(resolve_agent_path(agent_path))
        self.node_executable = str(node_executable)
        self.timeout_seconds = timeout_seconds
        self.env = dict(os.environ)
        for alias in ('OPUS', 'SONNET', 'HAIKU'):
            self.env[f'ANTHROPIC_DEFAULT_{alias}_MODEL'] = generation_config.model

    def run(self, workspace, prompt):
        self.start(workspace, prompt)
        return _read_json(Path(workspace) / self.result_filename)

    def start(self, workspace, prompt, *, remaining_timeout=None):
        return self._execute(workspace, prompt, 'initial', remaining_timeout)

    def prompt_input_limit(self, workspace):
        return prompt_content_limit(workspace, self.result_filename, self.generation_config.max_input_chars,
                                    system_prompt=self.system_prompt)

    def correct(self, workspace, error, correction_index, max_corrections,
                remaining_timeout, *, session=None):
        session = session.get('claudeSessionId') if isinstance(session, dict) else session
        if not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', session):
            raise ValueError('A valid original ClaudeCode session is required')
        if (type(correction_index) is not int or type(max_corrections) is not int
                or not 1 <= correction_index <= max_corrections):
            raise ValueError('Invalid correction index or limit')
        prompt = (f'这是月级Replay第{correction_index}/{max_corrections}次更正。'
            '继续原任务，阅读完整校验报告和保留的失败输出。\n' + str(error) + '\n'
            '核对manifest及Memory/项目目录和原始证据，修改monthly-result.json；'
            '逐字复制合法ID，不猜测ID，不修改原始或派生输入，不丢弃有证据的内容。'
            '月级允许重新划分周级项目节点。修改后将重新运行全部校验。')
        return self._execute(workspace, prompt, f'correction-{correction_index}',
                             remaining_timeout, session=session)

    def _execute(self, workspace, prompt, attempt, remaining_timeout, *, session=None):
        workspace = Path(workspace).absolute()
        if not isinstance(self.system_prompt, str):
            raise ValueError('Custom system prompt must be a string')
        # Repeat on resumed calls: an earlier session may contain a guessed path.
        prompt = workspace_path_contract(workspace, self.result_filename) + prompt
        limit = self.generation_config.max_input_chars
        if type(limit) is not int or limit < 1 or len(prompt) + len(self.system_prompt) > limit:
            raise ValueError('Monthly prompt exceeds configured input character limit')
        timeout = self.timeout_seconds if remaining_timeout is None else min(self.timeout_seconds, remaining_timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError('Monthly generation deadline exhausted')
        key = self.env.get('WORKMEM_API_KEY', '').strip()
        if not key:
            raise RuntimeError('WORKMEM_API_KEY is required')
        private = workspace / '.agent'
        private.mkdir(mode=0o700, exist_ok=True)
        if private.is_symlink():
            raise ValueError('Agent directory must not be a symlink')
        private.chmod(0o700)
        suffix = '' if attempt == 'initial' else '-' + attempt
        config_path, report_path = private / f'task{suffix}.json', private / f'report{suffix}.json'
        config = dict(description=self.description, tasks=[dict(
            id=workspace.name, name=self.task_name, prompt=prompt, cwd=str(workspace),
            timeout=timeout, strictMcpConfig=True, settingSources=[], mcpServers={},
            customProvider=dict(apiKeyEnv='WORKMEM_API_KEY',
                baseUrl=getattr(self.generation_config, 'base_url', None) or required('WORKMEM_ANTHROPIC_BASE_URL', self.env),
                modelName=self.generation_config.model))])
        if self.system_prompt:
            config['tasks'][0]['systemPrompt'] = dict(type='preset', preset='claude_code', append=self.system_prompt)
        if session is not None:
            config['tasks'][0]['resume'] = session
        _write(config_path, config)
        try:
            # O_EXCL and 0600 even when the caller's umask is permissive.
            _write(private / f'stdout{suffix}.log', '', text=True)
            _write(private / f'stderr{suffix}.log', '', text=True)
            with (private / f'stdout{suffix}.log').open('a', encoding='utf-8') as stdout, \
                    (private / f'stderr{suffix}.log').open('a', encoding='utf-8') as stderr:
                process = subprocess.run([self.node_executable, self.agent_path, str(config_path),
                    '-o', str(report_path)], cwd=str(workspace), env=runner_environment(self.env), stdout=stdout,
                    stderr=stderr, text=True, timeout=timeout if remaining_timeout is not None else timeout + 60, check=False)
        finally:
            secrets = [key, getattr(self.generation_config, 'api_key', '')]
            for path in private.rglob('*'):
                if path.is_file() and not path.is_symlink():
                    content = path.read_text(encoding='utf-8', errors='replace')
                    for secret in secrets:
                        if secret:
                            content = content.replace(secret, '[REDACTED]')
                    path.write_text(content, encoding='utf-8')
                    path.chmod(0o600)
        if process.returncode != 0:
            raise RuntimeError('ClaudeCode process failed; see private logs')
        report = _read_json(report_path)
        tasks = report.get('tasks') if isinstance(report, dict) else None
        if (not isinstance(tasks, list) or len(tasks) != 1 or not isinstance(tasks[0], dict)
                or tasks[0].get('status') != 'passed'):
            raise RuntimeError('ClaudeCode report.tasks must contain exactly one passed task')
        return dict(tasks[0])


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.monthly_replay_agent')
del _preserve_public_identity
