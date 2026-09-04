import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DB_FILE = str(Path(__file__).resolve().parent / "prompt_service.db")


def get_db_path() -> str:
    return os.environ.get("PROMPT_SERVICE_DB_PATH", DEFAULT_DB_FILE)


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS prompt_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt_name TEXT NOT NULL,
                version_id TEXT NOT NULL,
                template TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active', 'archived', 'inactive')),
                created_at TEXT NOT NULL,
                UNIQUE(prompt_name, version_id)
            )
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_prompt_active 
            ON prompt_versions(prompt_name, status)
            """
        )
        conn.commit()


def create_version(
    prompt_name: str,
    version_id: str,
    template: str,
    activate: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        cursor = conn.cursor()

        # Check if any version is currently active
        cursor.execute(
            "SELECT COUNT(*) as count FROM prompt_versions WHERE prompt_name = ? AND status = 'active'",
            (prompt_name,),
        )
        active_count = cursor.fetchone()["count"]

        # Make active if requested or if it's the very first version
        should_activate = activate or (active_count == 0)

        if should_activate:
            # Set other versions to archived
            cursor.execute(
                "UPDATE prompt_versions SET status = 'archived' WHERE prompt_name = ?",
                (prompt_name,),
            )
            status = "active"
        else:
            status = "archived"

        cursor.execute(
            """
            INSERT INTO prompt_versions (prompt_name, version_id, template, status, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(prompt_name, version_id) DO UPDATE SET
                template = excluded.template,
                status = excluded.status
            """,
            (prompt_name, version_id, template, status, now),
        )
        version_db_id = cursor.lastrowid
        conn.commit()

    return {
        "id": version_db_id,
        "prompt_name": prompt_name,
        "version_id": version_id,
        "template": template,
        "status": status,
        "created_at": now,
    }


def activate_version(
    prompt_name: str, version_id: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()

        # Check if the requested version exists
        cursor.execute(
            "SELECT * FROM prompt_versions WHERE prompt_name = ? AND version_id = ?",
            (prompt_name, version_id),
        )
        row = cursor.fetchone()
        if not row:
            return None

        # Atomically archive all versions and activate the target version
        cursor.execute(
            "UPDATE prompt_versions SET status = 'archived' WHERE prompt_name = ?",
            (prompt_name,),
        )
        cursor.execute(
            "UPDATE prompt_versions SET status = 'active' WHERE prompt_name = ? AND version_id = ?",
            (prompt_name, version_id),
        )
        conn.commit()

        cursor.execute(
            "SELECT * FROM prompt_versions WHERE prompt_name = ? AND version_id = ?",
            (prompt_name, version_id),
        )
        updated_row = cursor.fetchone()
        return dict(updated_row) if updated_row else None


def get_active_version(
    prompt_name: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM prompt_versions WHERE prompt_name = ? AND status = 'active'",
            (prompt_name,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None


def get_version(
    prompt_name: str, version_id: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM prompt_versions WHERE prompt_name = ? AND version_id = ?",
            (prompt_name, version_id),
        )
        row = cursor.fetchone()
        return dict(row) if row else None


def list_versions(
    prompt_name: str, db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM prompt_versions WHERE prompt_name = ? ORDER BY id DESC",
            (prompt_name,),
        )
        return [dict(row) for row in cursor.fetchall()]

