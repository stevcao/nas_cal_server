"""Bounded cache for source files and reusable analysis stages."""

import os
import shutil
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class CacheFull(RuntimeError):
    pass


def disk_usage(path):
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


class Cache:
    def __init__(self, root, limit):
        self.root = Path(root)
        self.limit = limit

    @contextmanager
    def exclusive(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".worker.lock").open("a+b") as lock:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def allocate(self, digest, source_size, workspace_reserve):
        active = self.root / digest
        active.mkdir(exist_ok=True)
        source = active / "source"
        partial = active / "source.part"
        if source.is_file() and partial.exists():
            partial.unlink()
        input_bytes = max(disk_usage(source), disk_usage(partial))
        active_bytes = disk_usage(active)
        needed = max(0, source_size - input_bytes) + max(0, workspace_reserve - (active_bytes - input_bytes))
        others = sorted(
            (path for path in self.root.iterdir() if path.is_dir() and path != active),
            key=lambda path: path.stat().st_mtime
        )
        total = active_bytes + sum(disk_usage(path) for path in others)
        if active_bytes + needed > self.limit:
            raise CacheFull("Input and analysis workspace exceed the configured cache budget")
        for old in others:
            if total + needed <= self.limit and shutil.disk_usage(self.root).free >= needed:
                break
            total -= disk_usage(old)
            shutil.rmtree(old)
        if shutil.disk_usage(self.root).free < needed:
            raise CacheFull("Insufficient free disk space for analysis")
        os.utime(active)
        return active
