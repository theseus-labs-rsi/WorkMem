"""Optional Memory recall through the same four-tool API as the Agent."""
import json
import re

from graph_context_mem.retrieval.service import _date
from graph_context_mem.retrieval.tools import ContextTools


def task_question(query):
    match = re.search(r'(?i)\bNow Answer the Question\s*:\s*', query)
    if match:
        return re.split(r'(?im)^\s*Answer\s*:\s*$', query[match.end():], maxsplit=1)[0].strip()
    match = re.fullmatch(r'\s*请完成以下任务[：:]\s*\n(.*?)\n\s*任务元数据[：:]\s*\n.*', query, re.S)
    return match.group(1).strip() if match else query.strip()


def prepare_context(service, query, *, max_chars, as_of=None, task_context=None, transport_max_bytes=None):
    _date(as_of, 'as_of')
    result = dict(evidence_status='candidate_guidance_not_verified_facts', snapshot_id=service.snapshot.snapshot_id,
                  as_of=as_of, memory=[], diagnostics=[], omitted_candidates=0)
    encode = lambda v: json.dumps(v, ensure_ascii=False)
    if max_chars < 256:
        return {**result, 'diagnostics': ['No room for optional task context']}
    overview = service.get_index_overview()
    result['index'] = {k: overview[k] for k in ('levels', 'node_count', 'embedding_available', 'persistent_vectors') if k in overview}
    if not isinstance(getattr(service.snapshot, 'records', None), dict):
        result['diagnostics'].append('Memory search unavailable')
        return result if len(encode(result)) <= max_chars else {k: v for k, v in result.items() if k != 'index'}
    question = task_question(query)
    result['memory_query'] = question
    scope = dict(kinds=['memory'], task_context=task_context)
    norm = lambda text: re.sub(r'[\W_]+', '', str(text).casefold())
    normalized = norm(question)
    topics = re.findall(r'[A-Za-z][A-Za-z0-9]*(?:[\s_-]+[A-Za-z][A-Za-z0-9]*)+', question)
    topics = [' '.join(re.findall(r'[A-Za-z][A-Za-z0-9]*', text)[:2]) for text in topics]
    matches = []
    for project in getattr(service, '_projects', []):
        if not service._eligible(project, dict(as_of=as_of)):
            continue
        names = [project.get('title', ''), *project.get('aliases', [])]
        strength = max([len(norm(n)) for n in names if len(norm(n)) >= 4 and norm(n) in normalized] +
                       [len(norm(t)) for t in topics if len(norm(t)) >= 4 and any(norm(t) in norm(n) for n in names)] + [0])
        if strength:
            matches.append((strength, project))
    if matches:
        best = max(n for n, _ in matches)
        candidates = [p for n, p in matches if n == best]
        order = ('final', 'month', 'week', 'day', 'node')
        level = min((p['level'] for p in candidates), key=order.index)
        candidates = [p for p in candidates if p['level'] == level]
        if len(candidates) == 1:
            scope['within'] = candidates[0]['ref']
    try:
        page = ContextTools(service, as_of=as_of, transport_max_bytes=transport_max_bytes).search(question, scope=scope, limit=4,
                                                       max_chars=min(50000, max(2000, max_chars)))
        result['diagnostics'] += page.get('diagnostics', [])
        result['more_memory_available'] = page.get('next_cursor') is not None
        seen = set()
        for card in page.get('keyword_matches', []) + page.get('vector_supplements', []):
            identity = card.get('ref')
            if identity in seen:
                result['omitted_candidates'] += 1
                continue
            seen.add(identity)
            item = {k: card[k] for k in ('id', 'ref', 'summary', 'summary_truncated', 'memory_kind',
                    'scope', 'status', 'source_refs', 'source_count', 'sources_truncated',
                    'group_count', 'variants', 'variants_truncated') if k in card}
            item.setdefault('scope', {})
            item.setdefault('status', 'active')
            item['applicability'] = 'candidate_check_scope_and_sources'
            trial = {**result, 'memory': result['memory'] + [item]}
            if len(encode(trial)) + 64 <= max_chars:
                result = trial
            else:
                result['omitted_candidates'] += 1
    except (ValueError, RuntimeError) as error:
        result['diagnostics'].append('Optional Memory lookup failed: ' + type(error).__name__)
    if len(encode(result)) > max_chars:
        result.pop('index', None)
        result['diagnostics'] = []
    while result['memory'] and len(encode(result)) > max_chars:
        result['memory'].pop()
        result['omitted_candidates'] += 1
    if len(encode(result)) > max_chars:
        result.pop('memory_query', None)
    return result
