"""SQLite storage for per-user Groq keys. API keys are encrypted at rest."""

import os
import sqlite3
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

DB_PATH = os.getenv("DATABASE_PATH", "data/bot.sqlite3")


def _fernet() -> Fernet:
    key = os.getenv("MASTER_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "MASTER_ENCRYPTION_KEY is missing. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("MASTER_ENCRYPTION_KEY is not a valid Fernet key.") from exc


def _connect() -> sqlite3.Connection:
    path = Path(DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_keys (
                user_id INTEGER PRIMARY KEY,
                encrypted_key BLOB NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)


def save_api_key(user_id: int, api_key: str) -> None:
    encrypted = _fernet().encrypt(api_key.encode("utf-8"))
    with _connect() as conn:
        conn.execute(
            """INSERT INTO user_keys(user_id, encrypted_key, updated_at)
               VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(user_id) DO UPDATE SET
               encrypted_key=excluded.encrypted_key,
               updated_at=CURRENT_TIMESTAMP""",
            (user_id, encrypted),
        )


def get_api_key(user_id: int) -> str | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT encrypted_key FROM user_keys WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    try:
        return _fernet().decrypt(row[0]).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError(
            "Cannot decrypt this user's API key. Check that MASTER_ENCRYPTION_KEY "
            "is the same key used when it was saved."
        ) from exc


def delete_api_key(user_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM user_keys WHERE user_id = ?", (user_id,))
