"""Evidence bytes plus the committed logical contents of the vector database."""
from contextlib import closing
import hashlib
from pathlib import Path
try:
    import sqlite3
except ModuleNotFoundError:
    import pysqlite3 as sqlite3

from graph_context_mem.benchmarks.longmemeval_s_star.artifacts import encode, file_sha, safe, sha


def sqlite_signature(path):
    # mode=ro still updates WAL read marks in -shm. Hash logical contents,
    # including committed WAL transactions, not connection coordination bytes.
    checksum = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=30)) as db:
        db.execute('BEGIN')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Vector database integrity check failed')
        schema=db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
        checksum.update(encode(schema))
        # The remote pysqlite3 build has no iterdump(). Hash typed row contents
        # independently of page layout or row insertion order, using only SQL.
        for kind,name,_,_ in schema:
            if kind!='table':
                continue
            identifier='"'+name.replace('"','""')+'"'
            rows=[]
            for row in db.execute('SELECT * FROM '+identifier):
                values=[['blob',v.hex()] if isinstance(v,bytes) else [type(v).__name__,v] for v in row]
                rows.append(hashlib.sha256(encode(values)).digest())
            checksum.update(encode(name))
            checksum.update(encode(len(rows)))
            for value in sorted(rows):
                checksum.update(value)
    return 'sqlite-logical-v2:'+checksum.hexdigest()


def snapshot_entries(workspace):
    root = safe(workspace)
    vector = root/'.pipeline/vectors/index.sqlite3'
    companions = {vector.with_name(vector.name+suffix) for suffix in ('-shm','-wal')}
    entries = []
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('workspace snapshot contains a symlink')
        if not path.is_file() or path.name.endswith('.lock') or path.name=='.benchmark-build.json':
            continue
        if path in companions and vector.is_file():
            continue
        value = sqlite_signature(path) if path==vector else file_sha(path)
        entries.append((str(path.relative_to(root)),value))
    if not entries:
        raise ValueError('workspace snapshot is empty')
    return entries


def snapshot_signature(workspace):
    return sha(encode(snapshot_entries(workspace)))
