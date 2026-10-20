"""Stable whole-node text coordinates shared by slicing and source readback."""
from __future__ import annotations

NODE_TEXT_SECTION = 'urn:gcm:node-text:v1'
NODE_TEXT_LAYOUT = 'fixed-node-text-v1'
SEPARATOR = '\n\n'


def node_text_view(node):
    """Join actual body fields in source order, retaining every occurrence."""
    from graph_context_mem.retrieval.service import _body_sections

    parts, spans, position = [], [], 0
    for section in _body_sections(node, deduplicate=False):
        if parts:
            parts.append(SEPARATOR)
            position += len(SEPARATOR)
        content = section['text']
        spans.append(dict(section_id=section['id'], start_offset=position,
                          end_offset=position + len(content)))
        parts.append(content)
        position += len(content)
    return ''.join(parts), spans


def intersect_source_spans(spans, start, end):
    """Map a node-text slice back to section-local and node-global offsets."""
    result = []
    for span in spans:
        left, right = max(start, span['start_offset']), min(end, span['end_offset'])
        if left < right:
            result.append(dict(section_id=span['section_id'],
                start_offset=left-span['start_offset'], end_offset=right-span['start_offset'],
                node_start_offset=left, node_end_offset=right))
    return result


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.node_text')
del _preserve_public_identity
