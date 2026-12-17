from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import fields as dataclass_fields
from pathlib import Path

from ..core.models import ChatMessage, ChatParams, ChatSession, GenerationStats, Manifest, TorrentEntry
from ..core.multimodal import ChatAttachment


class StateStore:
    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._create()

    def _create(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS torrents (
                id TEXT PRIMARY KEY, manifest TEXT NOT NULL, path TEXT,
                status TEXT, priority INTEGER DEFAULT 5, added_at REAL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, title TEXT, release_id TEXT,
                params TEXT, created_at REAL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
                content TEXT, created_at REAL, stats TEXT, incomplete INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, topic TEXT, payload TEXT
            );
            """
        )
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(messages)")}
        if "attachments" not in columns:
            self.conn.execute("ALTER TABLE messages ADD COLUMN attachments TEXT")
        if "media" not in columns:
            self.conn.execute("ALTER TABLE messages ADD COLUMN media TEXT")
        self.conn.commit()

    def save_torrent(self, entry: TorrentEntry) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO torrents VALUES (?,?,?,?,?,?)",
            (entry.id, json.dumps(entry.manifest.to_dict(), ensure_ascii=False), entry.path, entry.status.value, entry.priority, entry.added_at),
        )
        self.conn.commit()

    def load_torrents(self) -> list[Manifest]:
        rows = self.conn.execute("SELECT manifest FROM torrents").fetchall()
        return [Manifest.from_dict(json.loads(row["manifest"])) for row in rows]

    def load_torrent_priorities(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT id, priority FROM torrents").fetchall()
        result: dict[str, int] = {}
        for row in rows:
            try:
                result[str(row["id"])] = max(0, min(9, int(row["priority"])))
            except (TypeError, ValueError):
                continue
        return result

    def set_torrent_priority(self, release_id: str, priority: int) -> None:
        self.conn.execute(
            "UPDATE torrents SET priority=? WHERE id=?",
            (max(0, min(9, int(priority))), release_id),
        )
        self.conn.commit()

    def delete_torrent(self, release_id: str) -> None:
        self.conn.execute("DELETE FROM torrents WHERE id=?", (release_id,))
        self.conn.commit()

    def delete_sessions_for_release(self, release_id: str) -> int:
        """MODEL-10: удалить историю чатов релиза; возвращает число сессий."""
        cursor = self.conn.execute("DELETE FROM sessions WHERE release_id=?", (release_id,))
        self.conn.commit()
        return int(cursor.rowcount or 0)

    def create_session(self, title: str, release_id: str = "", params: ChatParams | None = None) -> ChatSession:
        session = ChatSession(
            id=str(uuid.uuid4()),
            title=title,
            release_id=release_id,
            params=params or ChatParams(),
        )
        self.save_session(session)
        return session

    def save_session(self, session: ChatSession) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?)",
            (session.id, session.title, session.release_id, json.dumps(session.params.__dict__, ensure_ascii=False), session.created_at),
        )
        self.conn.commit()

    @staticmethod
    def _normalize_params(raw: dict) -> dict:
        """Backward compat: старые сессии без auto_* полей."""
        defaults = ChatParams()
        mapping = {
            "auto_temperature": ("temperature", defaults.temperature),
            "auto_top_p": ("top_p", defaults.top_p),
            "auto_max_tokens": ("max_tokens", defaults.max_tokens),
            "auto_context": ("context", defaults.context),
            "auto_seed": ("seed", defaults.seed),
        }
        for auto_key, (value_key, default) in mapping.items():
            if auto_key not in raw:
                value = raw.get(value_key, default)
                if value_key == "seed":
                    raw[auto_key] = int(value) < 0
                else:
                    try:
                        raw[auto_key] = abs(float(value) - float(default)) < 1e-6
                    except (TypeError, ValueError):
                        raw[auto_key] = True
        # ERR-09: ключи удалённых полей в старом JSON не должны ронять
        # ChatParams(**raw) — фильтруем до актуальных полей (как ERR-07).
        allowed = {field.name for field in dataclass_fields(ChatParams)}
        return {key: value for key, value in raw.items() if key in allowed}

    def list_sessions(self) -> list[ChatSession]:
        rows = self.conn.execute("SELECT * FROM sessions ORDER BY created_at DESC").fetchall()
        return [
            ChatSession(
                id=r["id"],
                title=r["title"],
                release_id=r["release_id"],
                params=ChatParams(**self._normalize_params(json.loads(r["params"]))),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def delete_session(self, session_id: str) -> None:
        self.conn.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
        self.conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        self.conn.commit()

    @staticmethod
    def _attachments(raw: str | None) -> list[ChatAttachment]:
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(items, list):
            return []
        return [ChatAttachment.from_dict(item) for item in items if isinstance(item, dict)]

    @staticmethod
    def _normalize_stats(raw: dict) -> dict:
        """ERR-14: старый JSON со статистикой может содержать поля удалённых
        версий (например, demo); фильтруем, чтобы GenerationStats(**raw) не падал."""
        allowed = {field.name for field in dataclass_fields(GenerationStats)}
        return {key: value for key, value in raw.items() if key in allowed}

    def load_messages(self, session_id: str) -> list[ChatMessage]:
        rows = self.conn.execute("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
        result = []
        for row in rows:
            stats = GenerationStats(**self._normalize_stats(json.loads(row["stats"]))) if row["stats"] else None
            if stats and "route" in stats.__dict__ and stats.route and isinstance(stats.route[0], dict):
                from ..core.models import RouteHop

                stats.route = [RouteHop(**hop) for hop in stats.route]
            result.append(
                ChatMessage(
                    row["role"],
                    row["content"],
                    row["created_at"],
                    stats,
                    bool(row["incomplete"]),
                    self._attachments(row["attachments"]),
                    self._attachments(row["media"]),
                )
            )
        return result

    def append_message(self, session_id: str, message: ChatMessage) -> None:
        stats = json.dumps(message.stats.to_dict(), ensure_ascii=False) if message.stats else None
        attachments = json.dumps([item.to_dict() for item in message.attachments], ensure_ascii=False) if message.attachments else None
        media = json.dumps([item.to_dict() for item in message.media], ensure_ascii=False) if message.media else None
        self.conn.execute(
            "INSERT INTO messages (session_id,role,content,created_at,stats,incomplete,attachments,media) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                message.role,
                message.content,
                message.created_at,
                stats,
                int(message.incomplete),
                attachments,
                media,
            ),
        )
        self.conn.commit()

    def log_event(self, topic: str, payload: str) -> None:
        self.conn.execute("INSERT INTO events (ts,topic,payload) VALUES (?,?,?)", (time.time(), topic, payload[:4000]))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
