"""Controller-owned source-gap annotation; existence is not business evidence."""
from collections.abc import Mapping

CONTENTLESS_STATUSES = frozenset({'missing_body', 'no_content'})
DERIVED_SUMMARY_FIELDS = frozenset({'summary', 'top_summary', 'summary_status'})
CONTENT_STATUS_INSTRUCTIONS = '''
数据缺口规则：summary_status=missing_body 表示缺少正文；no_content 表示已检查但无可提取内容。
这些节点必须保留在节点目录和覆盖清单中，不能由标题或元信息补造业务事实，不能引用为任何
Memory、项目进展或决策的 evidence_node_ids。可以说明数据缺失；没有实质内容时记忆为空。
未标记的摘要缺失不是上述状态，仍需检查原文，不能自行把未读节点当作无内容。
'''


def contentless_ids(nodes):
    rows = nodes.values() if isinstance(nodes, Mapping) else nodes
    result = set()
    for node in rows:
        if 'summary_status' not in node:
            continue
        if (node['summary_status'] not in CONTENTLESS_STATUSES
                or node.get('summary') != [] or node.get('top_summary') != ''):
            raise ValueError('Invalid contentless node annotation: ' + str(node.get('node_id')))
        result.add(node['node_id'])
    return result


def reject_contentless_evidence(value, nodes):
    """Check reference-bearing outputs only, never source payloads or attributes."""
    blocked = contentless_ids(nodes)
    if not blocked:
        return

    def visit(item, path):
        if isinstance(item, dict):
            refs = item.get('evidence_node_ids')
            if isinstance(refs, list):
                invalid = [ref for ref in refs if isinstance(ref, str) and ref in blocked]
                if invalid:
                    raise ValueError(f'{path}.evidence_node_ids: contentless nodes cannot support business evidence: {invalid!r}')
            for key, child in item.items():
                if key not in {'attributes', 'nodes', 'history', 'catalogs'}:
                    visit(child, path + '.' + key)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, f'{path}[{index}]')
    visit(value, '$')


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.content_status')
del _preserve_public_identity
