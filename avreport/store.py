"""SQLite 持久化：原始事件只追加（append-only），能力/生命周期登记，窗口快照修订。

设计要点：
- 原始观测以 ``event_id`` 为主键，重复回放/重复投递不会产生重复行（幂等补报）；
- 报表永远从原始事件重算，``window_snapshots`` 只记录每次重算后的内容哈希与修订号，
  内容变化才递增 revision，用于展示历史补报导致的报表修订；
- 本地服务多线程共享一个连接，所有读写走同一把可重入锁。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from . import model


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def derive_event_id(record: dict[str, Any]) -> str:
    """没有 event_id 时，按记录内容派生稳定 ID（保证同一条记录重复摄入幂等）。"""
    payload = {k: v for k, v in record.items() if k != "event_id"}
    digest = hashlib.sha1(canonical_json(payload).encode("utf-8")).hexdigest()[:16]
    kind = record.get("kind", "event")
    return f"auto-{kind}-{digest}"


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._lock = threading.RLock()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self.conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS capabilities (
                    version      TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    registered_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lifecycle (
                    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts         TEXT NOT NULL,
                    probe_id   TEXT NOT NULL,
                    action     TEXT NOT NULL,
                    from_version TEXT,
                    to_version   TEXT,
                    payload    TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS raw_events (
                    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id       TEXT NOT NULL UNIQUE,
                    kind           TEXT NOT NULL,
                    ts             TEXT,
                    ingest_ts      TEXT,
                    probe_id       TEXT,
                    probe_version  TEXT,
                    check_name     TEXT,
                    payload        TEXT NOT NULL,
                    ingested_at    TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_raw_ts ON raw_events(ts);
                CREATE INDEX IF NOT EXISTS idx_raw_version ON raw_events(probe_version);
                CREATE INDEX IF NOT EXISTS idx_lifecycle_ts ON lifecycle(ts);
                CREATE TABLE IF NOT EXISTS window_snapshots (
                    window_start   TEXT NOT NULL,
                    window_seconds INTEGER NOT NULL,
                    revision       INTEGER NOT NULL,
                    content_hash   TEXT NOT NULL,
                    payload        TEXT NOT NULL,
                    updated_at     TEXT NOT NULL,
                    PRIMARY KEY (window_start, window_seconds)
                );
                """
            )
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ---------------- 能力登记 ----------------
    def upsert_capability(self, profile: dict[str, Any], registered_at: str | None = None) -> None:
        version = str(profile["version"])
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO capabilities(version, profile_json, registered_at)
                VALUES (?, ?, ?)
                ON CONFLICT(version) DO UPDATE SET
                    profile_json=excluded.profile_json,
                    registered_at=excluded.registered_at
                """,
                (version, canonical_json(profile), registered_at or model.to_iso(model.utc_now())),
            )
            self.conn.commit()

    def list_capabilities(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT profile_json FROM capabilities ORDER BY version"
            ).fetchall()
        return [json.loads(r["profile_json"]) for r in rows]

    # ---------------- 生命周期 ----------------
    def add_lifecycle(self, rec: dict[str, Any]) -> int:
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO lifecycle(ts, probe_id, action, from_version, to_version, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(rec.get("ts", "")),
                    str(rec.get("probe_id", "")),
                    str(rec.get("action", "")),
                    rec.get("from_version"),
                    rec.get("to_version"),
                    canonical_json(rec),
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def list_lifecycle(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT payload FROM lifecycle ORDER BY ts, seq"
            ).fetchall()
        return [json.loads(r["payload"]) for r in rows]

    # ---------------- 原始事件 ----------------
    def add_raw_event(self, record: dict[str, Any], ingested_at: str | None = None) -> bool:
        """写入一条原始记录。返回 True 表示新插入，False 表示 event_id 重复被忽略。"""
        event_id = str(record.get("event_id") or derive_event_id(record))
        record = dict(record)
        record.setdefault("event_id", event_id)
        with self._lock:
            try:
                self.conn.execute(
                    """
                    INSERT INTO raw_events(event_id, kind, ts, ingest_ts, probe_id,
                                           probe_version, check_name, payload, ingested_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        str(record.get("kind", "observation")),
                        record.get("ts"),
                        record.get("ingest_ts"),
                        record.get("probe_id"),
                        record.get("probe_version"),
                        record.get("check") or record.get("check_id"),
                        canonical_json(record),
                        ingested_at or model.to_iso(model.utc_now()),
                    ),
                )
                self.conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def add_raw_events(self, records: Iterable[dict[str, Any]]) -> tuple[int, int]:
        inserted = duplicated = 0
        for rec in records:
            if self.add_raw_event(rec):
                inserted += 1
            else:
                duplicated += 1
        return inserted, duplicated

    def count_raw(self, kind: str | None = None) -> int:
        with self._lock:
            if kind:
                row = self.conn.execute(
                    "SELECT COUNT(*) c FROM raw_events WHERE kind=?", (kind,)
                ).fetchone()
            else:
                row = self.conn.execute("SELECT COUNT(*) c FROM raw_events").fetchone()
        return int(row["c"])

    def iter_observation_records(self) -> list[dict[str, Any]]:
        """按摄入顺序返回全部观测类原始记录（kind=observation 或未标注 kind 的数据行）。"""
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT payload FROM raw_events
                WHERE kind IN ('observation', 'probe_result', 'sample') OR kind IS NULL
                ORDER BY seq
                """
            ).fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def iter_all_records(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT payload FROM raw_events ORDER BY seq").fetchall()
        return [json.loads(r["payload"]) for r in rows]

    # ---------------- 窗口快照 / 修订 ----------------
    def save_window_snapshot(
        self, window_start: str, window_seconds: int, payload: dict[str, Any]
    ) -> int:
        """写入窗口报表快照；内容哈希不变则修订号不变，变化则 revision+1。"""
        content_hash = hashlib.sha1(canonical_json(payload).encode("utf-8")).hexdigest()
        now = model.to_iso(model.utc_now())
        with self._lock:
            row = self.conn.execute(
                "SELECT revision, content_hash FROM window_snapshots "
                "WHERE window_start=? AND window_seconds=?",
                (window_start, window_seconds),
            ).fetchone()
            if row is None:
                revision = 1
                self.conn.execute(
                    """
                    INSERT INTO window_snapshots(window_start, window_seconds, revision,
                                                 content_hash, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (window_start, window_seconds, revision, content_hash,
                     canonical_json(payload), now),
                )
            elif row["content_hash"] == content_hash:
                revision = int(row["revision"])
            else:
                revision = int(row["revision"]) + 1
                self.conn.execute(
                    """
                    UPDATE window_snapshots SET revision=?, content_hash=?, payload=?, updated_at=?
                    WHERE window_start=? AND window_seconds=?
                    """,
                    (revision, content_hash, canonical_json(payload), now,
                     window_start, window_seconds),
                )
            self.conn.commit()
            return revision

    def list_window_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT window_start, window_seconds, revision, payload, updated_at "
                "FROM window_snapshots ORDER BY window_start"
            ).fetchall()
        out = []
        for r in rows:
            item = json.loads(r["payload"])
            item["_revision"] = int(r["revision"])
            item["_updated_at"] = r["updated_at"]
            out.append(item)
        return out
