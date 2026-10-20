"""Lossless chat-session nodes; benchmark annotations remain outside Memory."""
import ast
from datetime import datetime
import json

from . import ADAPTER_VERSION, HF_REVISION, PROTOCOL, RAW_SHA256
from graph_context_mem.benchmarks.longmemeval_s_star.artifacts import encode, file_sha, lock, safe, sha, verify_prepared, write

QUESTION_TYPES = {'multi-session', 'knowledge-update', 'temporal-reasoning',
    'single-session-assistant', 'single-session-preference', 'single-session-user'}


def parse_context(context):
    if not isinstance(context, str): raise ValueError('context must be text')
    try:
        value = ast.literal_eval(context)
    except (ValueError, SyntaxError, RecursionError, MemoryError) as error:
        raise ValueError('invalid context literal') from error
    if not isinstance(value, list) or not value or len(value) % 2:
        raise ValueError('context must contain alternating timestamps and message lists')
    sessions = []; previous = None
    for i in range(0, len(value), 2):
        timestamp, messages = value[i:i+2]
        if not isinstance(timestamp, str) or not timestamp.startswith('Chat Time: '):
            raise ValueError(f'invalid timestamp at session {i//2}')
        try:
            instant = datetime.strptime(timestamp[len('Chat Time: '):], '%Y/%m/%d (%a) %H:%M')
        except ValueError as error:
            raise ValueError(f'invalid timestamp at session {i//2}') from error
        if previous is not None and instant < previous:
            raise ValueError('context sessions are not chronological')
        previous = instant
        if not isinstance(messages, list) or not messages:
            raise ValueError(f'empty or invalid messages at session {i//2}')
        for message in messages:
            if (not isinstance(message, dict) or set(message) != {'role', 'content'}
                    or message['role'] not in {'user', 'assistant'} or not isinstance(message['content'], str)):
                raise ValueError(f'invalid message at session {i//2}')
        sessions.append((timestamp, instant.date().isoformat(), messages))
    return sessions


def prepare_rows(source_rows, layout, *, source_sha256):
    publications = {}; groups = []; questions = []; evaluation = []; seen = set()
    total_messages = total_sessions = 0
    for row_index, row in enumerate(source_rows):
        metadata = row.get('metadata') or {}
        if metadata.get('source') != 'longmemeval_s*': continue
        group_id = f'group-{len(groups)+1:03d}'
        sessions = parse_context(row['context'])
        count = len(row['questions'])
        arrays = [row['answers']] + [metadata.get(k) for k in
            ('question_ids', 'question_types', 'question_dates', 'qa_pair_ids')]
        if count == 0 or any(not isinstance(a, list) or len(a) != count for a in arrays):
            raise ValueError(f'QA array length mismatch: {group_id}')
        for index, question in enumerate(row['questions']):
            qid = metadata['question_ids'][index]; kind = metadata['question_types'][index]
            if not isinstance(qid, str) or not qid or qid in seen:
                raise ValueError('empty or duplicate question ID')
            if kind not in QUESTION_TYPES or not isinstance(question, str) or not question.strip():
                raise ValueError('invalid question/type')
            answer = row['answers'][index]
            if not isinstance(answer, list) or not answer or any(not isinstance(x, str) for x in answer):
                raise ValueError('invalid reference answer')
            seen.add(qid)
            task = dict(group_id=group_id, question_id=qid, question_index=index, question=question)
            questions.append(task)
            evaluation.append({**task, 'answer': answer, 'question_type': kind,
                'question_date': metadata['question_dates'][index],
                'qa_pair_id': metadata['qa_pair_ids'][index], 'abstention': '_abs' in qid})
        nodes = []; mapping = []
        for index, (timestamp, day, messages) in enumerate(sessions):
            session_sha = sha(encode({'timestamp': timestamp, 'messages': messages}))
            node_id = f'mab_s_star_{layout.revision[:12]}_{group_id}_session-{index+1:04d}_{session_sha[:12]}'
            text = timestamp+'\n\n'+'\n\n'.join(m['role']+':\n'+m['content'] for m in messages)
            nodes.append(dict(node_id=node_id, node_type='chat_session', graph_date=day,
                source_id=node_id, root_id=group_id, title=f'Chat session {index+1}: {timestamp}',
                text=text, messages=messages, original_timestamp=timestamp,
                source_timezone='unspecified', session_index=index,
                source_sha256=session_sha, adapter=ADAPTER_VERSION))
            mapping.append(dict(node_id=node_id, session_index=index,
                context_timestamp_index=index*2, context_messages_index=index*2+1,
                message_count=len(messages), session_sha256=session_sha))
            total_messages += len(messages)
        group = layout.group(group_id)
        for name, data in {'nodes.jsonl': b''.join(map(encode, nodes)), 'edges.jsonl': b'',
                'context.txt': row['context'].encode('utf8'),
                'source-map.json': encode(dict(group_id=group_id, source_row_index=row_index,
                    context_sha256=sha(row['context'].encode('utf8')), sessions=mapping,
                    source_timezone='unspecified', date_policy='preserve_source_calendar_date'))}.items():
            publications[group/name] = data
        groups.append(dict(group_id=group_id, sessions=len(sessions), messages=sum(len(s[2]) for s in sessions),
            questions=count, start_date=sessions[0][1], end_date=sessions[-1][1],
            context_sha256=sha(row['context'].encode('utf8'))))
        total_sessions += len(sessions)
    if not groups: raise ValueError('no longmemeval_s* rows')
    publications[layout.questions] = b''.join(map(encode, questions))
    publications[layout.evaluation] = b''.join(map(encode, evaluation))
    counts = dict(groups=len(groups), sessions=total_sessions, messages=total_messages, questions=len(questions))
    manifest = dict(adapter=ADAPTER_VERSION, protocol=PROTOCOL, revision=layout.revision,
        source_sha256=source_sha256, groups=groups, counts=counts,
        artifacts=[dict(path=str(p.relative_to(layout.base)), sha256=sha(b)) for p,b in publications.items()])
    with lock(layout.processed):
        # Refuse conflicting/modified partial files before publishing any new ones.
        for path, data in publications.items():
            safe(path)
            if path.exists() and (path.is_symlink() or path.read_bytes() != data):
                raise ValueError(f'artifact collision: {path.name}')
        for path, data in publications.items(): write(path, data, immutable=True)
        write(layout.tasks/'manifest.json', manifest, immutable=True)
        write(layout.processed/'manifest.json', manifest, immutable=True)
    return verify_prepared(layout)


def prepare(layout):
    if layout.revision != HF_REVISION or file_sha(layout.raw) != RAW_SHA256:
        raise ValueError('raw snapshot revision/hash differs from pinned benchmark')
    import pyarrow.parquet as pq  # Optional benchmark-only dependency, never core import.
    def source():
        for batch in pq.ParquetFile(layout.raw).iter_batches(batch_size=1):
            yield from batch.to_pylist()
    result = prepare_rows(source(), layout, source_sha256=RAW_SHA256)
    expected = dict(groups=5, sessions=555, messages=6440, questions=300)
    if result['counts'] != expected: raise ValueError('real benchmark coverage mismatch')
    return result
