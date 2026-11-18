"""Construction language selection; source language and answer language are separate."""

LANGUAGES = ('zh', 'en')
ZH_OUTPUT = ('\n输出语言要求：生成的 summary 概要与详细内容、Memory 陈述、项目名称及项目摘要'
             '均使用简体中文；专名和技术术语可保留原文。原始证据、引用 ID、路径、'
             'JSON 字段名和枚举值不得翻译或改写。\n')


def validate_language(value):
    if not isinstance(value, str) or value not in LANGUAGES:
        raise ValueError('construction_language must be zh or en')
    return value


def select_prompt(stage, language, chinese):
    validate_language(language)
    if language == 'zh':
        return chinese
    from graph_context_mem.build.english_prompts import ENGLISH_PROMPTS
    return ENGLISH_PROMPTS[stage]


def output_instruction(language):
    validate_language(language)
    return ZH_OUTPUT if language == 'zh' else (
        '\nOutput language: write all generated narrative, summary keys and values, Memory statements, '
        'project names and project summaries in English. Preserve proper nouns where appropriate. '
        'Do not translate or rewrite original evidence, IDs, paths, JSON keys or enum values.\n')


def check_workspace_language(manifest, language):
    """Historical unlabelled workspaces are Chinese; never relabel their outputs."""
    validate_language(language)
    existing = validate_language(manifest.get('construction_language', 'zh'))
    if existing != language:
        raise ValueError('construction language conflicts with workspace; use a new workspace/index version')


def check_agent_language(agent, language):
    validate_language(language)
    declared = getattr(agent, 'construction_language', None)
    if declared is not None and declared != language:
        raise ValueError('Agent construction_language differs from stage configuration')


def bind_output_language(directory, language):
    """Caller owns its normal stage writer boundary; reject legacy cross-language reuse."""
    from graph_context_mem.build.workspace import checked_path, read_object, atomic_json
    validate_language(language)
    root = checked_path(directory)
    marker = checked_path(root / '.construction-language')
    if marker.exists():
        check_workspace_language(read_object(marker), language)
    elif root.exists() and any(root.iterdir()):
        check_workspace_language({}, language)
    if not marker.exists():
        atomic_json(marker, {'construction_language': language})
