import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DB_FILE = str(Path(__file__).resolve().parent / "cost_service.db")


def get_db_path() -> str:
    return os.environ.get("SQLITE_DB_PATH", DEFAULT_DB_FILE)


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
            CREATE TABLE IF NOT EXISTS tenants (
                tenant_id TEXT PRIMARY KEY,
                token_budget INTEGER NOT NULL,
                soft_limit_pct REAL NOT NULL DEFAULT 0.8
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL,
                prompt_name TEXT NOT NULL,
                version_id TEXT NOT NULL,
                tokens_in INTEGER NOT NULL,
                tokens_out INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                timestamp TEXT NOT NULL,
                FOREIGN KEY(tenant_id) REFERENCES tenants(tenant_id)
            )
            """
        )
        conn.commit()


def register_tenant(
    tenant_id: str,
    token_budget: int,
    soft_limit_pct: float = 0.8,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO tenants (tenant_id, token_budget, soft_limit_pct)
            VALUES (?, ?, ?)
            ON CONFLICT(tenant_id) DO UPDATE SET
                token_budget = excluded.token_budget,
                soft_limit_pct = excluded.soft_limit_pct
            """,
            (tenant_id, token_budget, soft_limit_pct),
        )
        conn.commit()
    return {
        "tenant_id": tenant_id,
        "token_budget": token_budget,
        "soft_limit_pct": soft_limit_pct,
    }


def get_tenant(
    tenant_id: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT tenant_id, token_budget, soft_limit_pct FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        )
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None


def get_total_tokens_used(tenant_id: str, db_path: Optional[str] = None) -> int:
    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS total_tokens
            FROM usage_records
            WHERE tenant_id = ?
            """,
            (tenant_id,),
        )
        row = cursor.fetchone()
        return int(row["total_tokens"]) if row else 0


def check_budget(
    tenant_id: str, estimated_tokens: int, db_path: Optional[str] = None
) -> Dict[str, Any]:
    tenant = get_tenant(tenant_id, db_path=db_path)
    if not tenant:
        return {
            "found": False,
            "allowed": False,
            "error": f"Tenant '{tenant_id}' not found",
            "remaining_budget": 0,
            "is_past_soft_limit": False,
        }

    token_budget = tenant["token_budget"]
    soft_limit_pct = tenant["soft_limit_pct"]
    total_tokens_used = get_total_tokens_used(tenant_id, db_path=db_path)
    remaining_budget = max(0, token_budget - total_tokens_used)

    projected_usage = total_tokens_used + estimated_tokens
    soft_limit_tokens = token_budget * soft_limit_pct

    allowed = projected_usage <= token_budget
    is_past_soft_limit = projected_usage >= soft_limit_tokens

    return {
        "found": True,
        "tenant_id": tenant_id,
        "token_budget": token_budget,
        "total_tokens_used": total_tokens_used,
        "estimated_tokens": estimated_tokens,
        "remaining_budget": remaining_budget,
        "allowed": allowed,
        "is_past_soft_limit": is_past_soft_limit,
    }


def record_usage(
    tenant_id: str,
    prompt_name: str,
    version_id: str,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float,
    timestamp: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).isoformat()

    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO usage_records (
                tenant_id, prompt_name, version_id, tokens_in, tokens_out, cost_usd, timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tenant_id,
                prompt_name,
                version_id,
                tokens_in,
                tokens_out,
                cost_usd,
                timestamp,
            ),
        )
        record_id = cursor.lastrowid
        conn.commit()

    return {
        "id": record_id,
        "tenant_id": tenant_id,
        "prompt_name": prompt_name,
        "version_id": version_id,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "total_tokens": tokens_in + tokens_out,
        "cost_usd": cost_usd,
        "timestamp": timestamp,
    }


def get_tenant_usage_ledger(
    tenant_id: str, db_path: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    tenant = get_tenant(tenant_id, db_path=db_path)
    if not tenant:
        return None

    with get_connection(db_path) as conn:
        cursor = conn.cursor()

        # Breakdown by prompt_name and version_id
        cursor.execute(
            """
            SELECT 
                prompt_name,
                version_id,
                COUNT(*) as call_count,
                SUM(tokens_in) as total_tokens_in,
                SUM(tokens_out) as total_tokens_out,
                SUM(tokens_in + tokens_out) as total_tokens,
                SUM(cost_usd) as total_cost_usd
            FROM usage_records
            WHERE tenant_id = ?
            GROUP BY prompt_name, version_id
            ORDER BY prompt_name ASC, version_id ASC
            """,
            (tenant_id,),
        )
        breakdown_rows = cursor.fetchall()

        breakdown = [
            {
                "prompt_name": row["prompt_name"],
                "version_id": row["version_id"],
                "call_count": row["call_count"],
                "tokens_in": row["total_tokens_in"],
                "tokens_out": row["total_tokens_out"],
                "total_tokens": row["total_tokens"],
                "total_cost_usd": round(row["total_cost_usd"], 6),
            }
            for row in breakdown_rows
        ]

        # Overall summary
        cursor.execute(
            """
            SELECT 
                COUNT(*) as total_calls,
                COALESCE(SUM(tokens_in), 0) as total_tokens_in,
                COALESCE(SUM(tokens_out), 0) as total_tokens_out,
                COALESCE(SUM(tokens_in + tokens_out), 0) as total_tokens,
                COALESCE(SUM(cost_usd), 0.0) as total_cost_usd
            FROM usage_records
            WHERE tenant_id = ?
            """,
            (tenant_id,),
        )
        summary_row = cursor.fetchone()

        total_tokens = summary_row["total_tokens"]
        remaining_budget = max(0, tenant["token_budget"] - total_tokens)

        # Detailed individual records
        cursor.execute(
            """
            SELECT id, prompt_name, version_id, tokens_in, tokens_out, cost_usd, timestamp
            FROM usage_records
            WHERE tenant_id = ?
            ORDER BY id ASC
            """,
            (tenant_id,),
        )
        records = [
            {
                "id": r["id"],
                "prompt_name": r["prompt_name"],
                "version_id": r["version_id"],
                "tokens_in": r["tokens_in"],
                "tokens_out": r["tokens_out"],
                "total_tokens": r["tokens_in"] + r["tokens_out"],
                "cost_usd": r["cost_usd"],
                "timestamp": r["timestamp"],
            }
            for r in cursor.fetchall()
        ]

        return {
            "tenant_id": tenant["tenant_id"],
            "token_budget": tenant["token_budget"],
            "soft_limit_pct": tenant["soft_limit_pct"],
            "total_tokens_used": total_tokens,
            "remaining_budget": remaining_budget,
            "total_cost_usd": round(summary_row["total_cost_usd"], 6),
            "total_calls": summary_row["total_calls"],
            "breakdown_by_prompt": breakdown,
            "records": records,
        }
