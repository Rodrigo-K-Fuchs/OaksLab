"""Bounded, durable local control jobs. No browser, Qt, shell or arbitrary code."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time

from core.fileio import write_text_atomic

IDENTIFIER = re.compile(r"[a-f0-9]{32}\Z")
ACCOUNT_ACTIONS = frozenset(("pause", "resume", "start", "stop", "restart"))
ACTIVE = ("queued", "running", "restarting", "resuming")


class ControlError(ValueError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code, self.status = code, status


class ControlStore:
    def __init__(self, data_dir: Path, clock=time.time):
        self.folder = data_dir / "control"
        self.clock = clock

    @contextmanager
    def db(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.folder / "commands.sqlite", timeout=2)
        db.row_factory = sqlite3.Row
        try:
            db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, session TEXT, "
                       "action TEXT, instance_id TEXT, status TEXT, created REAL, updated REAL, "
                       "expires REAL, result TEXT)")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def decode(row):
        if row is None:
            raise KeyError("unknown_command")
        value = dict(row)
        value["command_id"] = value.pop("id")
        value["app_session"] = value.pop("session")
        value["result"] = json.loads(value["result"] or "{}")
        return value

    def publish(self, session: str, **state):
        write_text_atomic(self.folder / "runtime.json", json.dumps({
            "app_session": session, "updated_at": self.clock(), **state}))

    def runtime(self):
        try:
            state = json.loads((self.folder / "runtime.json").read_text(encoding="utf-8"))
            age = self.clock() - state["updated_at"]
            return {**state, "available": -1 <= age <= 5 and state.get("status") != "stopped",
                    "age_seconds": round(max(0, age), 1)}
        except (OSError, ValueError, KeyError, TypeError):
            return {"available": False, "status": "unavailable", "age_seconds": None}

    def submit(self, payload: dict, instance_id: str | None = None):
        if (not isinstance(payload, dict) or set(payload) != {"request_id", "app_session", "action"}
                or any(not isinstance(v, str) for v in payload.values())
                or not IDENTIFIER.fullmatch(payload["request_id"])
                or not IDENTIFIER.fullmatch(payload["app_session"])):
            raise ControlError("invalid_command", 400)
        action, session, command_id = payload["action"], payload["app_session"], payload["request_id"]
        if action not in (ACCOUNT_ACTIONS if instance_id else {"restart"}):
            raise ControlError("unsupported_action", 400)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if row:
                if (row["session"], row["action"], row["instance_id"]) != (session, action, instance_id):
                    raise ControlError("request_id_conflict")
                return self.decode(row)  # repeat delivery cannot repeat execution
            runtime = self.runtime()
            if not runtime["available"] or runtime.get("status") != "ready":
                raise ControlError("runtime_unavailable")
            if runtime.get("app_session") != session:
                raise ControlError("runtime_changed")
            if instance_id and instance_id not in runtime.get("instance_ids", []):
                raise ControlError("unknown_instance", 404)
            now = self.clock()
            db.execute("UPDATE commands SET status='expired', updated=? WHERE status='queued' AND expires<?", (now, now))
            count = db.execute("SELECT count(*) FROM commands WHERE status IN ('queued','running','restarting','resuming')").fetchone()[0]
            if count >= 16:
                raise ControlError("control_queue_full", 429)
            # Keep command identities: pruning them would let a delayed duplicate
            # execute again. Compact old result details, not idempotency records.
            db.execute("UPDATE commands SET result='{}' WHERE status NOT IN ('queued','running','restarting','resuming') "
                       "AND id NOT IN (SELECT id FROM commands ORDER BY created DESC LIMIT 100)")
            db.execute("INSERT INTO commands VALUES (?,?,?,?,?,?,?,?,?)",
                       (command_id, session, action, instance_id, "queued", now, now, now + 30, "{}"))
            return self.decode(db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone())

    def get(self, command_id: str):
        if not IDENTIFIER.fullmatch(command_id):
            raise KeyError("unknown_command")
        with self.db() as db:
            row = self.decode(db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone())
            age = max(0, self.clock() - row["updated"])
            return {**row, "age_seconds": round(age, 1), "overdue": row["status"] in ACTIVE and age > 60}

    def claim(self, session: str):
        now = self.clock()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE commands SET status='expired', updated=? WHERE status='queued' "
                       "AND (expires<? OR session!=?)", (now, now, session))
            row = db.execute("SELECT * FROM commands WHERE status='queued' AND session=? ORDER BY created LIMIT 1", (session,)).fetchone()
            if not row:
                return None
            db.execute("UPDATE commands SET status='running', updated=? WHERE id=?", (now, row["id"]))
            return self.decode(db.execute("SELECT * FROM commands WHERE id=?", (row["id"],)).fetchone())

    def finish(self, command_id: str, status: str, result: dict):
        with self.db() as db:
            db.execute("UPDATE commands SET status=?, result=?, updated=? WHERE id=?",
                       (status, json.dumps(result), self.clock(), command_id))

    def abandon_previous(self, session: str, keep: str | None = None):
        with self.db() as db:
            db.execute("UPDATE commands SET status='interrupted', updated=? WHERE session!=? "
                       "AND status IN ('running','restarting','resuming') AND id!=?",
                       (self.clock(), session, keep or ""))

    def resume_restart(self, command_id: str):
        """The new process alone may claim the one-use restart receipt."""
        if not IDENTIFIER.fullmatch(command_id):
            raise ControlError("invalid_restart_receipt", 400)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if (not row or row["status"] != "restarting" or row["instance_id"] is not None
                    or self.clock() - row["updated"] > 120):
                raise ControlError("invalid_restart_receipt")
            db.execute("UPDATE commands SET status='resuming', updated=? WHERE id=?", (self.clock(), command_id))
            return self.decode(row)["result"]
