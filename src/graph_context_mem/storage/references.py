"""Pure selection and strict provenance for untrusted lower Replay context."""
from dataclasses import asdict
import json

from graph_context_mem.legacy.derived_models import Granularity, ReplayEntry
from graph_context_mem.legacy.windowing import _date

LOWER_REPLAY_POLICY='contained-current-replay-raw-anchored-context-v1'


def _bounds(row):
    for field in ('start_date','end_date','available_from'):
        value=getattr(row,field)
        if not isinstance(value,str) or not value.strip():
            raise ValueError('Invalid lower Replay date')
        _date(value)
    if _date(row.start_date)>_date(row.end_date) or _date(row.available_from)<_date(row.end_date):
        raise ValueError('Invalid lower Replay time bounds')
    if row.granularity not in tuple(Granularity):
        raise ValueError('Invalid lower Replay granularity')


def _ordered(rows):
    unique={}
    for row in rows:
        key=(row.entry_id,row.version)
        if key in unique and unique[key]!=row:
            raise ValueError('Conflicting immutable lower Replay identity')
        unique[key]=row
    return tuple(sorted(unique.values(),key=lambda e:(e.end_date,str(e.granularity),e.window_id,e.entry_id,e.version)))


def select_lower_replay(window, active_entries):
    """Select only from the caller's authoritative immutable current-run snapshot."""
    _bounds(window)
    if window.granularity==Granularity.FINE: return ()
    candidates=[]
    for row in active_entries:
        if not isinstance(row,ReplayEntry): raise ValueError('Invalid lower Replay entry type')
        _bounds(row)
        if (_date(window.start_date)<=_date(row.start_date) and _date(row.end_date)<=_date(window.end_date)
                and _date(row.available_from)<=_date(window.end_date)):
            candidates.append(row)
    grain={Granularity.BASE:Granularity.FINE,Granularity.MONTH:Granularity.BASE,
        Granularity.QUARTER:Granularity.MONTH}[window.granularity]
    selected=[e for e in candidates if e.granularity==grain]
    if window.granularity==Granularity.MONTH:
        intervals=[(_date(e.start_date),_date(e.end_date)) for e in selected]
        selected.extend(e for e in candidates if e.granularity==Granularity.FINE
            and not any(a<=_date(e.start_date) and _date(e.end_date)<=b for a,b in intervals))
    return _ordered(selected)


def normalize_lower_replay(graph_slice, entries):
    """Refuse malformed, future, wrong-layer or out-of-slice direct references."""
    rows=tuple(entries)
    for row in rows:
        if not isinstance(row,ReplayEntry): raise ValueError('Invalid lower Replay entry type')
        _bounds(row)
        for field in ('entry_id','window_id','title','narrative'):
            value=getattr(row,field)
            if not isinstance(value,str) or not value.strip(): raise ValueError('Invalid lower Replay '+field)
        for field in ('project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids'):
            value=getattr(row,field)
            if not isinstance(value,(list,tuple)) or any(not isinstance(v,str) or not v.strip() for v in value):
                raise ValueError('Invalid lower Replay '+field)
        if type(row.version) is not int or row.version<1: raise ValueError('Invalid lower Replay version')
        if not row.evidence_node_ids or not set(row.evidence_node_ids)<=set(graph_slice.node_ids):
            raise ValueError('Lower Replay evidence outside the parent slice')
        if row.window_id==graph_slice.window.window_id: raise ValueError('Lower Replay cannot reference its parent')
    selected=select_lower_replay(graph_slice.window,rows)
    ordered=_ordered(rows)
    if selected!=ordered: raise ValueError('Lower Replay outside the parent layer/time policy')
    return ordered


def reference_provenance(graph_slice, entries):
    return {'policy':LOWER_REPLAY_POLICY,'entries':json.loads(json.dumps(
        [asdict(e) for e in normalize_lower_replay(graph_slice,entries)],ensure_ascii=False))}


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_references')
del _preserve_public_identity
