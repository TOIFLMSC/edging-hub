"""A private disk cache. Files are readable only after the download is complete."""

import asyncio
from errno import ENOSPC
from hashlib import sha256
from pathlib import Path
import re
from shutil import disk_usage


MIB = 1024 * 1024
PARALLEL_DOWNLOADS = 2
DISK_RESERVE = 8 * MIB


class NoDiskSpace(Exception):
    pass


class MediaCache:
    def __init__(self, directory: Path, budget, *, free_space=None):
        self.directory, self.budget = directory, budget
        self.free_space = free_space or (lambda: max(0, disk_usage(directory).free - DISK_RESERVE))
        self.tasks = {}
        self.reserved = {}
        self.files = {}
        self.pins = {}
        self.removed = set()
        self.partials = {}
        self.large = None
        directory.mkdir(parents=True, exist_ok=True)
        for path in sorted(directory.iterdir(), key=lambda p: p.stat().st_mtime_ns):
            if re.fullmatch(r'[a-f0-9]{64}\.part', path.name):
                self.clear_partial(path)
            elif re.fullmatch(r'[a-f0-9]{64}\.media', path.name):
                self.files[path.stem] = path.stat().st_size

    @staticmethod
    def key(account, peer, item):
        attachment = (item.id, item.group, item.kind, item.duration, item.mime, item.size, item.topic, item.identity)
        return sha256(repr((account, peer, attachment)).encode()).hexdigest()

    def ready(self, key, item):
        if key in self.removed or key not in self.files:
            return None
        path = self.directory / f'{key}.media'
        if path.is_file():
            actual = path.stat().st_size
            if actual and (not item.size or actual == item.size):
                return path
        self.discard(key)
        return None

    def pin(self, key):
        self.pins[key] = self.pins.get(key, 0) + 1
        if self.files[key] > self.budget():
            self.large = key

    def release(self, key):
        if self.pins[key] > 1:
            self.pins[key] -= 1
        else:
            del self.pins[key]
            if key in self.removed or self.files.get(key, 0) > self.budget():
                self.discard(key)

    def discard(self, key):
        if key not in self.files:
            return
        self.removed.add(key)
        if key in self.pins:
            return
        try:
            (self.directory / f'{key}.media').unlink(missing_ok=True)
        except OSError:
            return  # Keep counting a file still held open by the OS.
        self.removed.remove(key)
        del self.files[key]
        if self.large == key:
            self.large = None

    def cancel_unleased(self, key):
        if key in self.pins:
            return
        task = self.tasks.get(key)
        if task is not None and not task.done():
            task.cancel()
        else:
            self.discard(key)

    def _needed(self):
        # Free disk already excludes any bytes written to a partial file.
        pending = 0
        for key, size in self.reserved.items():
            part = self.directory / f'{key}.part'
            pending += max(0, size - (part.stat().st_size if part.exists() else 0))
        return pending

    def retry_deletions(self):
        for key in self.removed.copy():
            self.discard(key)
        for key in list(self.partials):
            self.clear_partial(self.directory / f'{key}.part')

    def clear_partial(self, path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            self.partials[path.stem] = path.stat().st_size if path.exists() else 0
        else:
            self.partials.pop(path.stem, None)

    def trim(self):
        self.retry_deletions()
        budget = self.budget()
        for key, size in list(self.files.items()):
            if key not in self.pins and (size > budget or sum(self.files.values()) > budget):
                self.discard(key)

    def start(self, key, item, download, *, preserve=(), allow_large=False, validate=None):
        budget = self.budget()
        if key in self.tasks or key in self.partials or self.ready(key, item) or len(self.tasks) >= PARALLEL_DOWNLOADS:
            return False
        if self.large or any(size > budget for size in self.reserved.values()) or any(
            self.files.get(k, 0) > budget for k in self.pins
        ):
            return False
        size = item.size or min(MIB, budget)
        large = size > budget
        if large and (not allow_large or self.tasks):
            return False

        def has_budget():
            occupied = sum(self.reserved.values()) + sum(self.files.values()) + sum(self.partials.values())
            return large or size + occupied <= budget

        evictable = [old for old in self.files if old not in preserve and old not in self.pins]
        needed = size + self._needed()
        available = self.free_space()
        if available + sum(self.files[old] for old in evictable) < needed:
            raise NoDiskSpace
        for old in evictable:
            if has_budget() and needed <= self.free_space():
                break
            self.discard(old)
        if needed > self.free_space():
            raise NoDiskSpace
        if not has_budget():
            return False
        self.reserved[key] = size
        if large:
            self.large = key
        task = asyncio.create_task(self._write(key, item, size, download, validate))
        self.tasks[key] = task

        def forget(_):
            self.reserved.pop(key, None)
            self.tasks.pop(key, None)
            if key == self.large and key not in self.files:
                self.large = None

        task.add_done_callback(forget)
        return True

    async def _write(self, key, item, size, download, validate):
        part = self.directory / f'{key}.part'
        final = self.directory / f'{key}.media'
        try:
            with part.open('wb', buffering=0) as stream:
                await download(LimitedDownload(stream, size))
                actual = stream.tell()
                if not actual or (item.size and actual != item.size):
                    raise ValueError('Размер загруженного вложения изменился')
            if validate:
                await validate(part)
            part.replace(final)
            self.files[key] = actual
        except OSError as exc:
            if exc.errno == ENOSPC:
                raise NoDiskSpace from exc
            raise
        finally:
            self.clear_partial(part)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class LimitedDownload:
    def __init__(self, stream, size):
        self.stream, self.size = stream, size

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, data):
        if self.stream.tell() + len(data) > self.size:
            raise ValueError('Размер вложения превышает зарезервированный объём')
        try:
            length = self.stream.write(data)
            if length < len(data):
                raise NoDiskSpace
            return length
        except OSError as exc:
            if exc.errno == ENOSPC:
                raise NoDiskSpace from exc
            raise
