"""Durable weekly-only job; wait for daily owner, never launch upstream stages."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def save(path, value):
    fd, temporary = tempfile.mkstemp(prefix='.weekly-job-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def protected_hashes(workspace):
    paths = [workspace / 'undated-nodes.jsonl']
    paths += list((workspace / '.pipeline/sources').iterdir())
    for name in ('nodes.jsonl', 'edges.jsonl', 'replay.json'):
        paths += list(workspace.glob('*/*/' + name))
    return {str(p.relative_to(workspace)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in paths if p.is_file()}


def daily_ready(workspace, manifest):
    return (manifest.get('daily_replay', {}).get('status') in {'complete', 'failed'}
            and not (workspace / '.pipeline/workspace.lock').exists())


def task_key(workspace, core, credential_job=None):
    key = os.environ.get('WORKMEM_API_KEY', '')
    if key or credential_job is None:
        return key
    # Explicitly scoped to the already-authorized daily job for THIS workspace.
    # Read only its WORKMEM_API_KEY; never copy or print other process environment data.
    receipt = read(credential_job)
    if Path(receipt['workspace']).resolve() != workspace:
        raise ValueError('Credential job belongs to a different workspace')
    process = Path('/proc') / str(int(receipt['pid']))
    if (process / 'cwd').resolve(strict=True) != core:
        raise ValueError('Credential job does not run in the expected project')
    for item in (process / 'environ').read_bytes().split(b'\0'):
        if item.startswith(b'WORKMEM_API_KEY='):
            return item.split(b'=', 1)[1].decode('utf-8')
    return ''


def run_job(workspace, core, root, workers, lock_fd):
    # Keep the inherited, exclusive flock alive across SSH disconnects.
    os.fstat(lock_fd)
    start = time.monotonic()
    receipt = {'workspace': str(workspace), 'core': str(core), 'pid': os.getpid(),
               'status': 'waiting_daily', 'workers': workers, 'started_epoch': time.time()}
    save(root / 'job.json', receipt)
    try:
        while True:
            manifest = read(workspace / 'manifest.json')
            progress = manifest.get('daily_replay', {})
            receipt['daily_progress'] = {k: progress.get(k) for k in
                ('status', 'total', 'completed', 'reused', 'failed')}
            receipt['updated_epoch'] = time.time()
            save(root / 'job.json', receipt)
            if daily_ready(workspace, manifest):
                break
            time.sleep(30)
        before = protected_hashes(workspace)
        save(root / 'protected-before.json', before)
        receipt.update(status='running', weeks=len(manifest['weeks']),
                       node_summary_report_before=manifest.get('summary_report'),
                       daily_stage_digest=hashlib.sha256(json.dumps(progress, sort_keys=True,
                           ensure_ascii=False).encode()).hexdigest())
        save(root / 'job.json', receipt)
        command = [sys.executable, '-m', 'graph_context_mem.cli', 'workspace', 'replay-weeks',
                   '--workspace', str(workspace), '--weekly-workers', str(workers)]
        with (root / 'pipeline-private.log').open('xb') as stream:
            result = subprocess.run(command, cwd=core, env=os.environ, stdout=stream,
                                    stderr=subprocess.STDOUT)
        after = read(workspace / 'manifest.json')
        current = protected_hashes(workspace)
        changed = [name for name, value in before.items() if current.get(name) != value]
        daily_unchanged = after.get('daily_replay') == progress
        summary_unchanged = after.get('summary_report') == manifest.get('summary_report')
        receipt.update(exit_code=result.returncode, changed_paths=changed,
            source_and_day_outputs_unchanged=not changed,
            daily_stage_unchanged=daily_unchanged, node_summary_report_unchanged=summary_unchanged,
            weekly_replay=after.get('weekly_replay'),
            status=('complete' if result.returncode == 0 and not changed and daily_unchanged
                    and summary_unchanged else 'failed'))
    except BaseException as error:
        # Full exception belongs in the task-private driver log; no credential serialization.
        receipt.update(status='driver_failed', error_type=type(error).__name__)
        raise
    finally:
        receipt.update(elapsed_seconds=round(time.monotonic() - start, 3), updated_epoch=time.time())
        save(root / 'job.json', receipt)
        os.close(lock_fd)


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--core', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--credential-job', type=Path)
    parser.add_argument('--run-dir', type=Path)
    parser.add_argument('--lock-fd', type=int)
    args = parser.parse_args(argv)
    workspace, core = args.workspace.resolve(strict=True), args.core.resolve(strict=True)
    if args.workers < 1:
        parser.error('workers must be positive')
    if args.run_dir is not None:
        run_job(workspace, core, args.run_dir, args.workers, args.lock_fd)
        return 0
    key = task_key(workspace, core, args.credential_job)
    if not key:
        raise SystemExit('Configure WORKMEM_API_KEY before launching weekly generation')
    fd = os.open(workspace.parent / '.weekly-calendar-job.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root = Path(tempfile.mkdtemp(prefix='weekly-full-job-', dir=workspace.parent))
        environment = {**os.environ, 'WORKMEM_API_KEY': key, 'PYTHONPATH': str(core / 'src'),
                       'PYTHONDONTWRITEBYTECODE': '1'}
        with (root / 'driver-private.log').open('xb') as stream:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                '--workspace', str(workspace), '--core', str(core), '--workers', str(args.workers),
                '--run-dir', str(root), '--lock-fd', str(fd)], cwd=core, env=environment,
                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=True, pass_fds=(fd,))
        print(json.dumps({'job_dir': str(root), 'pid': process.pid, 'workspace': str(workspace)}))
    finally:
        os.close(fd)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
