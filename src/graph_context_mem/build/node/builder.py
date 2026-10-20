"""Lossless, input-budgeted topic extraction and within-node reduction."""
from __future__ import annotations

from pathlib import Path
import uuid

from graph_context_mem.providers.generation import GenerationParseError, input_char_limit
from graph_context_mem.common.models import GraphNode
from graph_context_mem.build.node.models import (NodeSummary, NodeSummaryConfig, NodeSummaryError,
                                 atomic_json, canonical_json, source_record, validate_summary)
from graph_context_mem.build.node.prompts import system_prompt


class NodeSummaryBuilder:
    def __init__(self, generator, config: NodeSummaryConfig):
        self.generator = generator
        self.config = config
        self.max_input_chars = input_char_limit(generator)
        self.system = system_prompt(config)

    def _fits(self, payload):
        original = {"system": self.system, "prompt": canonical_json(payload)}
        # Budget the *serialized* complete correction envelope (including the nested
        # request's escaping), plus 1/8 of the existing cap for output/error/lengths.
        # This is headroom, not an output limit: extreme output can still fail.
        correction = self._correction_payload(original, None, "")
        return (len(self.system) + len(original["prompt"]) <= self.max_input_chars
                and len(self.system) + len(canonical_json(correction))
                + self.max_input_chars // 8 <= self.max_input_chars)

    def _correction_payload(self, original, value, error):
        lengths = {}
        if type(value) is dict:
            items, top = value.get("summary"), value.get("top_summary")
            if type(items) is list:
                lengths["summary"] = [len(s.strip()) if type(s) is str else None for s in items]
            if type(top) is str:
                lengths["top_summary"] = len(top.strip())
        return {"stage": "correct", "original_request": original, "original_output": value,
                "validation_error": error, "output_lengths": lengths,
                "required_limits": {"summary_max_chars": self.config.summary_max_chars,
                                    "top_summary_max_chars": self.config.top_summary_max_chars}}

    def _request(self, payload, diagnostics_dir, *, allow_empty=True):
        original = {"system": self.system, "prompt": canonical_json(payload)}
        request = original
        for attempt in range(2):
            if len(request["system"]) + len(request["prompt"]) > self.max_input_chars:
                raise NodeSummaryError("correction_budget" if attempt else "input_budget")
            record = {"request": request, "attempt": attempt, "stage": payload["stage"]}
            try:
                value = self.generator.generate_json(**request)
                record["output"] = value
                try:
                    result = validate_summary(value, self.config, allow_empty=allow_empty)
                except ValueError as error:
                    record["validation_error"] = str(error)
                else:
                    record["status"] = "success"
                    return result
            except GenerationParseError as error:
                record["private_diagnostic"] = error.private_diagnostic
                value = error.private_diagnostic.get("message_content")
                if value is None:
                    value = error.private_diagnostic.get("http_response_body")
                record["output"] = value
                record["validation_error"] = f"{error.code} at {error.field_path}"
            except Exception as error:
                record["error_type"] = type(error).__name__
                record["error"] = str(error)
                raise NodeSummaryError("generation_failure") from None
            finally:
                if diagnostics_dir is not None:
                    atomic_json(Path(diagnostics_dir) / (uuid.uuid4().hex + ".json"), record)
            if attempt == 1:
                raise NodeSummaryError("invalid_output_after_correction")
            request = {"system": self.system, "prompt": canonical_json(
                self._correction_payload(original, value, record["validation_error"]))}
        raise AssertionError("unreachable")

    def summarize(self, node: GraphNode, *, diagnostics_dir: Path | None = None) -> NodeSummary:
        source = canonical_json(source_record(node))
        metadata = {"node_id": node.node_id, "node_type": node.node_type,
                    "graph_date": node.graph_date, "source_id": node.source_id, "root_id": node.root_id}

        def fragment(offset, end):
            return {"stage": "map", "metadata": metadata,
                    "source_fragment": {"offset": offset, "total_chars": len(source), "text": source[offset:end]}}

        mapped = []
        offset = 0
        while offset < len(source):
            low, high = offset + 1, len(source)
            end = offset
            # The final serialized JSON (including escaping), not raw fragment size,
            # determines the cap. Every character belongs to exactly one fragment.
            while low <= high:
                middle = (low + high) // 2
                if self._fits(fragment(offset, middle)):
                    end, low = middle, middle + 1
                else:
                    high = middle - 1
            if end == offset:
                raise NodeSummaryError("input_budget")
            result = self._request(fragment(offset, end), diagnostics_dir)
            if result.summary:
                mapped.append(result.as_dict())
            offset = end
        if not mapped:
            from graph_context_mem.common.node_text import node_text_view
            body, _ = node_text_view(source_record(node))
            return NodeSummary((), '', 'no_content' if body.strip() else 'missing_body')
        if self._fits(fragment(0, len(source))):
            return validate_summary(mapped[0], self.config)
        return self._reduce(mapped, metadata, diagnostics_dir)

    def _reduce(self, entries, metadata, diagnostics_dir):
        def payload(group):
            return {"stage": "reduce", "metadata": metadata, "map_summaries": group}

        while not self._fits(payload(entries)):
            before = len(canonical_json(entries))
            groups, current = [], []
            for entry in entries:
                if not self._fits(payload([entry])):
                    raise NodeSummaryError("reduce_budget")
                if current and not self._fits(payload(current + [entry])):
                    groups.append(current)
                    current = []
                current.append(entry)
            if current:
                groups.append(current)
            reduced = [self._request(payload(group), diagnostics_dir).as_dict() for group in groups]
            if any(not entry["summary"] for entry in reduced):
                raise NodeSummaryError("reduce_lost_content")
            if len(canonical_json(reduced)) >= before:
                raise NodeSummaryError("reduce_nonconvergent")
            entries = reduced
        result = self._request(payload(entries), diagnostics_dir, allow_empty=False)
        return result


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.node_summary_builder')
del _preserve_public_identity
