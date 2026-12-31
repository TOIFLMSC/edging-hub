import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .presets import Preset, Settings, SettingsInput


PROFILE_SCHEMA = {
    2: ("presets", "settings", "games", "game_events", "game_commands"),
    3: ("shown_media", "pending_reads"),
    5: ("media_plans",),
    6: ("shown_origins",),
}


class Store:
    @staticmethod
    def verify_profile(path: Path, *, recover=False):
        mode = "rw" if recover and path.with_name(path.name + "-journal").is_file() else "ro"
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}", uri=True)) as db:
                version, = db.execute("PRAGMA user_version").fetchone()
                tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                valid = db.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        except sqlite3.Error:
            raise ValueError("База профиля Edging Hub недоступна. Восстановите резервную копию") from None
        required = {table for since, names in PROFILE_SCHEMA.items() if version >= since for table in names}
        if not valid or not min(PROFILE_SCHEMA) <= version <= max(PROFILE_SCHEMA) or not required.issubset(tables):
            raise ValueError("База профиля Edging Hub повреждена. Восстановите резервную копию")

    def __init__(self, path: Path, *, create=True):
        self.path = path
        self.database = path if create else path.resolve().as_uri() + '?mode=rw'
        self.use_uri = not create
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 6:
                raise RuntimeError("Эта база создана более новой версией приложения")
            db.execute("CREATE TABLE IF NOT EXISTS presets (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS games (
                id TEXT PRIMARY KEY, plan TEXT NOT NULL, state TEXT NOT NULL, reason TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS game_events (
                game TEXT NOT NULL, seq INTEGER PRIMARY KEY, data TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS events_by_game ON game_events(game,seq)")
            db.execute("""CREATE TABLE IF NOT EXISTS game_commands (
                game TEXT NOT NULL, command TEXT NOT NULL, PRIMARY KEY(game, command))""")
            db.execute("""CREATE TABLE IF NOT EXISTS shown_media (
                account TEXT, peer TEXT, message INTEGER, album INTEGER,
                PRIMARY KEY(account,peer,message))""")
            db.execute("""CREATE TABLE IF NOT EXISTS shown_origins (
                account TEXT, peer TEXT, message INTEGER, PRIMARY KEY(account,peer,message))""")
            if version == 3:
                db.execute("BEGIN")
                db.execute("ALTER TABLE pending_reads RENAME TO old_reads")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_reads (
                account TEXT, peer TEXT, topic INTEGER NOT NULL, message INTEGER NOT NULL,
                PRIMARY KEY(account,peer,topic))""")
            if version == 3:
                db.execute("INSERT INTO pending_reads SELECT account,peer,0,message FROM old_reads")
                db.execute("DROP TABLE old_reads")
            db.execute("CREATE TABLE IF NOT EXISTS media_plans (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS civet_preferences (
                id INTEGER PRIMARY KEY CHECK(id=1), recording INTEGER NOT NULL CHECK(recording IN (0,1)))""")
            # An optional profile extension. Never persist the browser's Bluetooth identifier here.
            db.execute("""CREATE TABLE IF NOT EXISTS civet_device (
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))""")
            # Move the legacy preference without changing the settings JSON read by older builds.
            db.execute("""INSERT OR IGNORE INTO civet_preferences SELECT 1, json_extract(data, '$.civet_recording')
                FROM settings WHERE json_type(data, '$.civet_recording') IN ('true','false')""")
            db.execute("""UPDATE settings SET data=json_remove(data, '$.civet_recording')
                WHERE json_type(data, '$.civet_recording') IS NOT NULL""")
            db.execute("PRAGMA user_version=6")

    def civet_device(self, *, enabled=None, remove=False):
        with closing(self.connect()) as db, db:
            if remove:
                db.execute("DELETE FROM civet_device WHERE id=1")
            elif enabled is not None:
                db.execute("""INSERT INTO civet_device VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled""", (enabled,))
            row = db.execute("SELECT enabled FROM civet_device WHERE id=1").fetchone()
            return {"saved": row is not None, "enabled": bool(row and row[0])}

    def media_plan(self, key, value=None):
        with closing(self.connect()) as db, db:
            if value is not None:
                self._save_media_plan(db, key, value)
                return value
            row = db.execute("SELECT data FROM media_plans WHERE id=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _save_media_plan(db, key, value):
        db.execute("INSERT INTO media_plans VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                   (key, json.dumps(value)))

    def planned_unseen_media(self):
        with closing(self.connect()) as db:
            rows = db.execute("""WITH planned AS (
                SELECT json_extract(plan.data, '$.account') AS account,
                       json_extract(entry.value, '$[0]') AS peer,
                       json_extract(entry.value, '$[1]') AS item
                FROM media_plans AS plan JOIN json_each(plan.data, '$.batch') AS entry
            ) SELECT account,peer,item FROM planned
                WHERE NOT EXISTS (SELECT 1 FROM shown_media AS shown
                    WHERE shown.account=planned.account AND shown.peer=planned.peer
                      AND shown.message=json_extract(planned.item, '$.id'))""")
            return [(account, peer, json.loads(item)) for account, peer, item in rows]

    def already_shown(self, account, peer, message, *, origin=None):
        original_peer, original_message = origin or (peer, message)
        with closing(self.connect()) as db:
            return db.execute("""SELECT 1 FROM shown_media WHERE account=? AND (peer,message) IN ((?,?),(?,?))
                UNION ALL SELECT 1 FROM shown_origins WHERE account=? AND peer=? AND message=? LIMIT 1""",
                              (account, peer, message, original_peer, original_message,
                               account, original_peer, original_message)).fetchone() is not None

    def last_shown(self, account):
        with closing(self.connect()) as db:
            return db.execute("SELECT peer,album,message FROM shown_media WHERE account=? ORDER BY rowid DESC LIMIT 1",
                              (account,)).fetchone()

    def confirm_shown(self, account, peer, item, game, elapsed, *, plan=None):
        """Commit the first frame, the transcript and the cumulative read obligation together."""
        with closing(self.connect()) as db, db:
            if db.execute("INSERT OR IGNORE INTO shown_media VALUES (?,?,?,?)",
                          (account, peer, item.id, item.group)).rowcount:
                if item.origin:
                    db.execute("INSERT OR IGNORE INTO shown_origins VALUES (?,?,?)", (account, *item.origin))
                db.execute("""INSERT INTO pending_reads VALUES (?,?,?,?) ON CONFLICT(account,peer,topic)
                    DO UPDATE SET message=max(pending_reads.message,excluded.message)""",
                           (account, peer, item.topic or 0, item.id))
                event = dict(kind="media_shown", source="telegram", media=item.kind, time=elapsed)
                db.execute("INSERT INTO game_events(game,data) VALUES (?,?)", (game, json.dumps(event)))
            if plan:
                self._save_media_plan(db, *plan)

    def pending_reads(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT account,peer,topic,message FROM pending_reads ORDER BY rowid").fetchall()

    def delivered(self, account, peer, topic, message):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM pending_reads WHERE account=? AND peer=? AND topic=? AND message<=?",
                       (account, peer, topic, message))

    def connect(self):
        return sqlite3.connect(self.database, timeout=5, uri=self.use_uri)

    def play_config(self, key):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT revision, presets.data,
                (SELECT data FROM settings WHERE id=1) FROM presets WHERE id=?""", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            revision, data, settings = row
            global_settings = Settings.model_validate_json(settings) if settings else Settings()
            return Preset.model_validate_json(data), revision, global_settings.max_bpm

    def has_command(self, key, command):
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM game_commands WHERE game=? AND command=?",
                              (key, command)).fetchone() is not None

    def record_game(self, key, state, events, *, plan=None, command=None):
        """Publish a transition, its receipts and journal together."""
        with closing(self.connect()) as db, db:
            if plan is not None:
                db.execute("INSERT INTO games(id,plan,state) VALUES (?,?,?)",
                           (key, json.dumps(plan), "{}"))
            if command is not None:
                inserted = db.execute("INSERT OR IGNORE INTO game_commands VALUES (?,?)",
                                      (key, command)).rowcount
                if not inserted:
                    return False
            db.execute("UPDATE games SET state=?,reason=? WHERE id=?",
                       (json.dumps(state), state.get("reason"), key))
            db.executemany("INSERT INTO game_events(game,data) VALUES (?,?)",
                           ((key, json.dumps(event)) for event in events))
        return True

    def result(self, key):
        with closing(self.connect()) as db:
            row = db.execute("SELECT plan,state FROM games WHERE id=? AND reason IS NOT NULL",
                             (key,)).fetchone()
            if not row:
                return None
            plan, state = map(json.loads, row)
            events = [json.loads(data) for (data,) in db.execute(
                "SELECT data FROM game_events WHERE game=? ORDER BY seq", (key,))]
            result = state | {"targets": plan["targets"], "nominal": plan["nominal"], "journal": events}
            if plan.get("civet_mode") == "service":
                result["civet_mode"] = "service"
            return result

    def history(self):
        with closing(self.connect()) as db:
            return [
                {"id": key, "preset": name, "reason": reason, "elapsed": elapsed}
                | ({"civet_mode": mode} if mode == "service" else {})
                for key, name, reason, elapsed, mode in db.execute("""
                    SELECT id, json_extract(plan, '$.preset.name'), reason,
                           json_extract(state, '$.elapsed'), coalesce(json_extract(plan, '$.civet_mode'), 'battle')
                    FROM games WHERE reason IS NOT NULL ORDER BY rowid DESC
                """)
            ]

    def list(self):
        with closing(self.connect()) as db:
            return [dict(Preset.model_validate_json(data).model_dump(mode="json"), id=key, revision=revision)
                    for key, revision, data in db.execute("SELECT id, revision, data FROM presets ORDER BY rowid")]

    def save(self, preset: Preset, key=None, revision=None):
        data = preset.model_dump_json()
        with closing(self.connect()) as db, db:
            if key is None:
                key, revision = str(uuid4()), 1
                db.execute("INSERT INTO presets VALUES (?, ?, ?)", (key, revision, data))
            else:
                changed = db.execute("UPDATE presets SET revision=revision+1, data=? WHERE id=? AND revision=?",
                                     (data, key, revision)).rowcount
                if not changed:
                    if db.execute("SELECT 1 FROM presets WHERE id=?", (key,)).fetchone():
                        raise ValueError("Генератор изменён в другой вкладке")
                    raise KeyError(key)
                revision += 1
        return dict(preset.model_dump(mode="json"), id=key, revision=revision)

    def settings(self, value: SettingsInput | None = None):
        with closing(self.connect()) as db, db:
            if value is not None:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM settings WHERE id=1").fetchone()
            current = Settings.model_validate_json(row[0]) if row else Settings()
            preference = db.execute("SELECT recording FROM civet_preferences WHERE id=1").fetchone()
            if preference is not None:
                current = current.model_copy(update={"civet_recording":bool(preference[0])})
            if value is not None:
                current = current.model_copy(update={field: getattr(value, field) for field in value.model_fields_set})
                if "civet_recording" in value.model_fields_set:
                    db.execute("""INSERT INTO civet_preferences VALUES (1, ?)
                        ON CONFLICT(id) DO UPDATE SET recording=excluded.recording""", (current.civet_recording,))
                db.execute("INSERT INTO settings VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                           (current.model_dump_json(exclude={"civet_recording"}),))
            return current
