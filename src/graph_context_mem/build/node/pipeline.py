"""Bounded node tasks, validated checkpoints and atomic standalone publication."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
import json
import os
from pathlib import Path
import threading
import time
import uuid

from graph_context_mem.providers.generation import input_char_limit
from graph_context_mem.build.node.builder import NodeSummaryBuilder
from graph_context_mem.build.node.models import (NodeSummaryConfig, NodeSummaryError, atomic_json, atomic_text,
    canonical_json, digest, private_directory, safe_path, source_record, validate_node_summary)
from graph_context_mem.build.node.prompts import PROMPT_VERSION, system_prompt


# Stable on-disk schema identity; retain the original v1 manifest value. Prompt
# revisions invalidate checkpoint bindings, never the bound source selection.
OUTPUT_FORMAT_VERSION = "node-topic-summary-v1"


def _read_object(path, label):
    try:
        value = json.loads(safe_path(path).read_text(encoding="utf-8"))
        if type(value) is not dict:
            raise ValueError()
        return value
    except (OSError, ValueError):
        raise ValueError(f"invalid {label}") from None


def _model_identity(generator):
    config = getattr(generator, "config", None)
    signature = getattr(generator, "cache_signature", {})
    if not isinstance(signature, dict):
        raise ValueError("generator cache_signature must be a dictionary")
    # Hash the provider's established signature; never persist credentials or config repr.
    return {"provider_type": "declared-signature" if signature else type(generator).__module__ + "." + type(generator).__qualname__,
            "signature_hash": digest(signature), "max_input_chars": input_char_limit(generator),
            "model": getattr(config, "model", None), "base_url": getattr(config, "base_url", None),
            "max_output_tokens": getattr(config, "max_output_tokens", None)}


class _CountingGenerator:
    def __init__(self, generator):
        self.generator = generator
        self.config = getattr(generator, "config", None)
        self.lock = threading.Lock()
        self.calls = self.active = self.peak = 0

    def generate_json(self, *, system, prompt):
        with self.lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            return self.generator.generate_json(system=system, prompt=prompt)
        finally:
            with self.lock:
                self.active -= 1


def _stats(generator):
    method = getattr(generator, "request_stats", None)
    return method() if callable(method) else {}


def _stats_delta(before, after):
    result = {}
    for key in ("requests", "transport_failures", "request_seconds", "prompt_tokens", "completion_tokens", "total_tokens"):
        if key in after:
            result[key] = after[key] - before.get(key, 0)
    if "http_status_counts" in after:
        result["http_status_counts"] = {key: count - before.get("http_status_counts", {}).get(key, 0)
            for key, count in after["http_status_counts"].items()}
    return result


def build_node_index(nodes, *, generator, config: NodeSummaryConfig, output_dir: Path,
                     source_identity=None, report_context=None) -> dict:
    """succeeded includes reused; failure publishes report/checkpoints, never nodes.jsonl.

    source_identity optionally binds the caller's graph root, run and date selection.
    Without it, immutable node identities define the source set. Original body/config
    changes invalidate just their checkpoint; switching source sets is rejected.
    report_context optionally adds caller metadata to reports while the writer owns
    the output lock. Runner status/count/output fields always take precedence.
    """
    started = time.monotonic()
    nodes = list(nodes)
    if len({node.node_id for node in nodes}) != len(nodes):
        raise ValueError("duplicate node identity")
    identity = digest({"source": source_identity, "nodes": sorted([
        [node.node_id, node.node_type, node.graph_date, node.source_id, node.root_id]
        for node in nodes], key=lambda row: row[0])})
    output = safe_path(output_dir)
    manifest_path = output / "manifest.json"
    if output.exists() and any(output.iterdir()):
        if not manifest_path.exists():
            raise ValueError("unrecognized output directory identity")
        manifest = _read_object(manifest_path, "output identity")
        from graph_context_mem.build.language import check_workspace_language
        check_workspace_language(manifest, config.construction_language)
        if {k:v for k,v in manifest.items() if k != 'construction_language'} != {"format": OUTPUT_FORMAT_VERSION, "source_identity": identity}:
            raise ValueError("output source identity collision")
    for name in ("manifest.json", "report.json", "nodes.jsonl", "checkpoints", "diagnostics", "previous_outputs"):
        safe_path(output / name)
    for node in nodes:
        safe_path(output / "diagnostics" / digest(node.node_id))
    private_directory(output)
    lock_path = safe_path(output / ".writer.lock")
    try:
        lock = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError("output directory already has a writer; verify stale lock manually") from None
    try:
        os.close(lock)
        atomic_json(manifest_path, {"format": OUTPUT_FORMAT_VERSION, "source_identity": identity,
                                  'construction_language': config.construction_language})
        # Publish a new attempt before changing any previously complete artifacts.
        # If later storage fails, readers cannot mistake the old report for success.
        atomic_json(output / "report.json", {**(report_context or {}), "status": "running",
            "total": len(nodes), "nodes_path": None, "output_dir": str(output)})
        checkpoints = private_directory(output / "checkpoints")
        diagnostics = private_directory(output / "diagnostics")
        model = _model_identity(generator)
        from graph_context_mem.observability.progress import current_stage,model_name
        progress=current_stage()
        if progress:progress.configure(total=len(nodes),workers=config.workers,model=model_name(generator),unit='节点')
        semantic_config = {key: value for key, value in asdict(config).items() if key != "workers"}
        common = {"model": model, "config": semantic_config, "prompt_version": PROMPT_VERSION,
                  "system_hash": digest(system_prompt(config)), "source_identity": identity}
        paths, bindings, cached = {}, {}, {}
        # Validate every checkpoint before generating anything or moving a prior output.
        for node in nodes:
            key = digest(node.node_id)
            path = safe_path(checkpoints / (key + ".json"))
            paths[key] = path
            bindings[key] = digest({**common, "source_record": source_record(node),
                "node_metadata": [node.node_id, node.node_type, node.graph_date, node.source_id, node.root_id]})
            if path.exists():
                checkpoint = _read_object(path, "checkpoint")
                if (set(checkpoint) != {"binding", "node_key", "result", "checksum"}
                        or checkpoint["node_key"] != key
                        or checkpoint["checksum"] != digest({k: v for k, v in checkpoint.items() if k != "checksum"})):
                    raise ValueError("tampered checkpoint")
                # Validate against saved constraints through its digest; when binding
                # changed it is a stale valid checkpoint and must be regenerated.
                if checkpoint["binding"] == bindings[key]:
                    try:
                        cached[key] = validate_node_summary(checkpoint["result"], config)
                    except ValueError:
                        raise ValueError("invalid checkpoint result") from None
        final_path = safe_path(output / "nodes.jsonl")
        if final_path.exists():
            archive = private_directory(output / "previous_outputs") / (uuid.uuid4().hex + ".jsonl")
            os.replace(final_path, archive)
        counted = _CountingGenerator(generator)
        builder = NodeSummaryBuilder(counted, config)
        before = _stats(generator)
        counter_lock = threading.Lock()
        active = peak = 0
        results = dict(cached)
        if progress:
            for key in cached:progress.item(key,'reused')
        failures = []
        invocation = uuid.uuid4().hex

        def task(node):
            nonlocal active, peak
            if progress:progress.phase('生成节点 Summary',item_id=node.node_id)
            key = digest(node.node_id)
            with counter_lock:
                active += 1
                peak = max(peak, active)
            private = None
            try:
                private = private_directory(diagnostics / key / invocation)
                atomic_json(private / "source.json", node.raw)
                result = builder.summarize(node, diagnostics_dir=private)
                checkpoint = {"node_key": key, "binding": bindings[key], "result": result.as_dict()}
                atomic_json(paths[key], {**checkpoint, "checksum": digest(checkpoint)})
                return key, result, None
            except Exception as error:
                record = {"error_type": type(error).__name__, "error": str(error)}
                persisted = False
                if private is not None:
                    try:
                        atomic_json(private / "failure.json", record)
                        persisted = True
                    except Exception as diagnostic_error:
                        record.update(diagnostic_error_type=type(diagnostic_error).__name__,
                                      diagnostic_error=str(diagnostic_error))
                if not persisted:
                    try:
                        fallback = private_directory(diagnostics / ("run-" + invocation))
                        atomic_json(fallback / (key + ".json"), {**record, "source": node.raw})
                        persisted = True
                    except Exception:
                        # A storage failure must not replace the original node error
                        # or prevent other successful checkpoints from being retained.
                        pass
                code = str(error) if isinstance(error, NodeSummaryError) else "node_failure"
                return key, None, {"node_key": key, "code": code, "diagnostics_persisted": persisted}
            finally:
                with counter_lock:
                    active -= 1

        with ThreadPoolExecutor(max_workers=config.workers) as pool:
            futures = [pool.submit(task, node) for node in nodes if digest(node.node_id) not in cached]
            for future in as_completed(futures):
                key, result, error = future.result()
                if error:
                    failures.append(error)
                else:
                    results[key] = result
                if progress:
                    progress.item(key,'failed' if error else 'empty' if result.summary_status else 'completed',
                        **({'reason':error['code']} if error else {'summary_status':result.summary_status} if result.summary_status else {}))
        report = {**(report_context or {}), "total": len(nodes), "succeeded": len(results), "reused": len(cached),
            "failed": len(failures), "status": "failed" if failures else "complete",
            "contentless": sum(r.summary_status is not None for r in results.values()),
            "contentless_nodes": [{"node_id": node.node_id, "summary_status": results[digest(node.node_id)].summary_status}
                for node in nodes if digest(node.node_id) in results and results[digest(node.node_id)].summary_status],
            "workers": config.workers, "peak_concurrency": peak,
            "peak_generation_concurrency": counted.peak, "generation_calls": counted.calls,
            "request_stats": _stats_delta(before, _stats(generator)),
            "elapsed_seconds": time.monotonic() - started,
            "output_dir": str(output), "nodes_path": str(final_path) if not failures else None,
            "checkpoints_dir": str(checkpoints), "diagnostics_dir": str(diagnostics),
            "errors": sorted(failures, key=lambda row: row["node_key"])}
        if not failures:
            atomic_text(final_path, "".join(canonical_json({**source_record(node), **results[digest(node.node_id)].as_dict()}) + "\n"
                                           for node in nodes))
        atomic_json(output / "report.json", report)
        return report
    finally:
        lock_path.unlink()


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.node_summary_pipeline')
del _preserve_public_identity
