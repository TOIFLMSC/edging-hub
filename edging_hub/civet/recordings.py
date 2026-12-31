"""Versioned local session log and lossless replay input."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter_ns
from uuid import uuid4

log = logging.getLogger(__name__)
SCHEMA_VERSION = 1


@dataclass
class ActiveRecording:
    game_id: str
    last_valid_ns: int | None = None
    overflowing: bool = False
    incomplete: bool = False


def encode(row):
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def decode_recording(payload: str):
    with_metadata = iter(payload.removesuffix("\n").split("\n"))
    metadata = json.loads(next(with_metadata, "{}"))
    if metadata.get("schema_version") != SCHEMA_VERSION or metadata.get("pressure_unit") != "kPa":
        raise ValueError("Неподдерживаемая версия записи Civet")
    return metadata, [json.loads(line) for line in with_metadata]


class CivetRecordings:
    def __init__(self, path, *, capacity=4096):
        self.path = path
        self.capacity = capacity
        self.gaps = 0
        self.active = None
        self.error = None
        self._initialized = False
        self._lock = asyncio.Lock()
        self._pending = []
        self._event_count = 0
        self._inflight_count = 0

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=1)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self):
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS recording (
                    game_id TEXT PRIMARY KEY, recording_id TEXT UNIQUE NOT NULL,
                    mode TEXT NOT NULL, source TEXT NOT NULL, started_ns INTEGER NOT NULL,
                    ended_ns INTEGER, status TEXT NOT NULL, reason TEXT
                );
                CREATE TABLE IF NOT EXISTS event (
                    id INTEGER PRIMARY KEY, game_id TEXT NOT NULL REFERENCES recording(game_id) ON DELETE CASCADE,
                    data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS event_game ON event(game_id, id);
            """)
            db.execute("UPDATE recording SET status = 'incomplete', reason = 'interrupted' WHERE status = 'open'")

    async def open(self):
        await self.flush()

    def _push_event(self, game_id, row):
        if row["kind"] == "gap":
            self.gaps += 1
        self._pending.append(("INSERT INTO event(game_id, data) VALUES (?, ?)", (game_id, row)))

    def begin(self, game_id, mode, source, at):
        if self.active is not None:
            self.finish(self.active.game_id, at, "interrupted")
        self.active = ActiveRecording(game_id)
        self._pending.append((
            "INSERT INTO recording (game_id, recording_id, mode, source, started_ns, status) VALUES (?, ?, ?, ?, ?, 'open')",
            (game_id, str(uuid4()), mode, source, at),
        ))

    def append(self, row) -> bool:
        active = self.active
        if active is None:
            return False
        if self._event_count + self._inflight_count >= self.capacity:
            if not active.overflowing:
                active.overflowing = active.incomplete = True
                self._push_event(active.game_id, dict(kind="gap", received_ns=row["received_ns"],
                                                     last_valid_ns=active.last_valid_ns, reason="queue_overflow"))
            return False
        active.overflowing = False
        if row["kind"] == "pressure":
            active.last_valid_ns = row["received_ns"]
        self._event_count += 1
        self._push_event(active.game_id, row)
        return True

    def finish(self, game_id, at, reason):
        active = self.active
        if active is None or active.game_id != game_id:
            return
        interrupted = active.incomplete or active.last_valid_ns is None or reason == "interrupted"
        self._push_event(game_id, dict(kind="recording_end", received_ns=at, reason=reason))
        self._pending.append((
            "UPDATE recording SET ended_ns = ?, status = ?, reason = ? WHERE game_id = ?",
            (at, "incomplete" if interrupted else "complete", reason, game_id),
        ))
        self.active = None

    def _commit(self, batch):
        with closing(self._connect()) as db, db:
            for sql, args in batch:
                if isinstance(args[-1], dict):
                    args = (*args[:-1], encode(args[-1]))
                db.execute(sql, args)

    async def flush(self):
        # A cancelled API request must not discard an in-flight transaction.
        await asyncio.shield(self._flush())

    async def _flush(self):
        # Only an I/O worker writes SQLite. The game and BLE paths never wait for a write.
        async with self._lock:
            batch, self._pending = self._pending, []
            count, self._event_count = self._event_count, 0
            self._inflight_count = count
            try:
                if not self._initialized:
                    await asyncio.to_thread(self._initialize)
                    self._initialized = True
                if batch:
                    await asyncio.to_thread(self._commit, batch)
            except (OSError, sqlite3.Error):
                self._pending[:0] = batch
                self._event_count += count
                if self.error is None:
                    log.exception("Civet recording storage unavailable")
                    if self.active is not None:
                        self.active.incomplete = True
                        self._push_event(self.active.game_id, dict(
                            kind="gap", received_ns=perf_counter_ns(), reason="storage_unavailable",
                            last_valid_ns=self.active.last_valid_ns,
                        ))
                self.error = "Хранилище Civet временно недоступно"
            else:
                self.error = None
            finally:
                self._inflight_count = 0

    async def run(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.25)
            except TimeoutError:
                pass
            await self.flush()

    def _metadata(self, db, game_id):
        row = db.execute("SELECT * FROM recording WHERE game_id = ?", (game_id,)).fetchone()
        if row is not None:
            first = db.execute("SELECT data FROM event WHERE game_id=? ORDER BY id LIMIT 1", (game_id,)).fetchone()
            browser = first and json.loads(first[0]).get("clock") == "browser_monotonic_ns"
            return dict(kind="recording", schema_version=SCHEMA_VERSION, pressure_unit="kPa",
                        clock="browser_monotonic_ns" if browser else "server_monotonic_ns", **dict(row))
        return None

    async def metadata(self, game_id):
        await self.flush()
        if not self._initialized:
            return None

        def read():
            with closing(self._connect()) as db:
                return self._metadata(db, game_id)
        return await asyncio.to_thread(read)

    async def incomplete(self):
        await self.flush()
        if not self._initialized:
            return []

        def read():
            with closing(self._connect()) as db:
                return [dict(row) for row in db.execute(
                    "SELECT game_id, mode, reason FROM recording WHERE status = 'incomplete' ORDER BY rowid DESC"
                )]
        return await asyncio.to_thread(read)

    async def catalog(self):
        await self.flush()
        def read():
            with closing(self._connect()) as db:
                return [dict(row) for row in db.execute(
                    "SELECT game_id, mode, source, status, started_ns FROM recording "
                    "WHERE status != 'open' ORDER BY rowid DESC LIMIT 100"
                )]
        return await asyncio.to_thread(read)

    async def observe(self, game_id, after):
        await self.flush()
        def read():
            with closing(self._connect()) as db:
                header = self._metadata(db, game_id)
                if header is None:
                    return None
                rows = db.execute("SELECT id,data FROM event WHERE game_id=? AND id>? ORDER BY id LIMIT 250",
                                  (game_id,after)).fetchall()
                return {"status":header["status"],"game_id":game_id,
                        "after":rows[-1]["id"] if rows else after,
                        "events":[json.loads(row["data"]) for row in rows]}
        return await asyncio.to_thread(read)

    async def episodes(self, game_id):
        await self.flush()
        if not self._initialized:
            return []

        def read():
            with closing(self._connect()) as db:
                metadata = self._metadata(db, game_id)
                if metadata is None:
                    return []
                rows = db.execute("""
                    SELECT data FROM event WHERE game_id = ? AND (
                        json_extract(data, '$.episode_start') = 1
                        OR json_extract(data, '$.kind') = 'outcome_annotation'
                    )
                    ORDER BY id
                """, (game_id,))
                events, annotations = [], {}
                for row in rows:
                    entry = json.loads(row["data"])
                    episode = entry["episode_id"]
                    if entry["kind"] == "outcome_annotation":
                        annotations[episode] = {"outcome": entry["outcome"], "onset_seconds": entry["onset_seconds"]}
                    else:
                        events.append({"id": episode, "event": entry["event"]["event"],
                                       "time": (entry["received_ns"] - metadata["started_ns"]) / 1_000_000_000})
                return [episode | {"annotation": annotations.get(episode["id"])} for episode in events]
        return await asyncio.to_thread(read)

    async def annotate(self, game_id, episode, outcome, onset_seconds=None, invalidate=None):
        if self.active and self.active.game_id == game_id:
            raise ValueError("Завершите сессию перед разметкой")
        await self.flush()
        if self.error:
            raise OSError(self.error)

        def write():
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                target = db.execute("""
                    SELECT 1 FROM event WHERE game_id = ?
                    AND json_extract(data, '$.episode_start') = 1
                    AND json_extract(data, '$.episode_id') = ?
                """, (game_id, episode)).fetchone()
                if not target:
                    return False
                onset_ns = None
                if onset_seconds is not None:
                    if outcome == "none":
                        raise ValueError("У отметки без исхода нет времени начала")
                    metadata = self._metadata(db, game_id)
                    ended = metadata["ended_ns"]
                    if ended is None:
                        ended = db.execute("""
                            SELECT MAX(json_extract(data, '$.received_ns')) FROM event WHERE game_id = ?
                        """, (game_id,)).fetchone()[0]
                    if onset_seconds > (ended - metadata["started_ns"]) / 1_000_000_000:
                        raise ValueError("Время начала выходит за границы записи Civet")
                    onset_ns = metadata["started_ns"] + round(onset_seconds * 1_000_000_000)
                annotation = dict(kind="outcome_annotation", episode_id=episode, outcome=outcome,
                                  onset_seconds=onset_seconds, onset_received_ns=onset_ns,
                                  annotated_at=datetime.now(UTC).isoformat())
                db.execute("INSERT INTO event(game_id, data) VALUES (?, ?)", (game_id, encode(annotation)))
                if invalidate is not None:
                    invalidate(db,game_id)
                return True
        return await asyncio.to_thread(write)

    async def export(self, game_id):
        await self.flush()
        if not self._initialized:
            return None

        def read():
            with closing(self._connect()) as db:
                db.execute("BEGIN")
                metadata = self._metadata(db, game_id)
                if metadata is None:
                    return None
                rows = db.execute("SELECT data FROM event WHERE game_id = ? ORDER BY id", (game_id,))
                return "\n".join([encode(metadata), *(row["data"] for row in rows)]) + "\n"
        return await asyncio.to_thread(read)

    async def delete(self, game_id, invalidate=None):
        if self.active is not None and self.active.game_id == game_id:
            raise ValueError("Завершите сессию перед удалением записи")
        await self.flush()
        if self.error is not None:
            raise OSError(self.error)

        def remove():
            with closing(self._connect()) as db, db:
                found = db.execute("DELETE FROM recording WHERE game_id = ?", (game_id,)).rowcount > 0
                if found and invalidate is not None:
                    invalidate(db,game_id)
                return found
        return await asyncio.to_thread(remove)
