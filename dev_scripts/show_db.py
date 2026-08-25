#!/usr/bin/env python3
"""
Inspect the top 10 rows from SQLite database tables:
- cost_service.db: tenants, usage_records
- prompt_service.db: prompt_versions
"""
import os
import sqlite3
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

def find_cost_db() -> Path:
    env_path = os.environ.get("SQLITE_DB_PATH")
    if env_path and Path(env_path).exists():
        return Path(env_path)
    paths = [
        REPO_ROOT / "promptforge" / "cost-service" / "cost_service.db",
        REPO_ROOT / "cost_service.db",
    ]
    for p in paths:
        if p.exists():
            return p
    return paths[0]


def find_prompt_db() -> Path:
    env_path = os.environ.get("PROMPT_SERVICE_DB_PATH")
    if env_path and Path(env_path).exists():
        return Path(env_path)
    paths = [
        REPO_ROOT / "promptforge" / "prompt-service" / "prompt_service.db",
        REPO_ROOT / "prompt_service.db",
    ]
    for p in paths:
        if p.exists():
            return p
    return paths[0]


def print_table(title: str, headers: list, rows: list):
    print(f"\n=== {title} (Top {len(rows)}) ===")
    if not rows:
        print("  (No records found)")
        return

    # Calculate column widths
    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, val in enumerate(row):
            col_widths[i] = max(col_widths[i], len(str(val if val is not None else "")))

    header_line = " | ".join(h.ljust(col_widths[i]) for i, h in enumerate(headers))
    separator_line = "-+-".join("-" * col_widths[i] for i in range(len(headers)))

    print(header_line)
    print(separator_line)
    for row in rows:
        print(" | ".join(str(val if val is not None else "").ljust(col_widths[i]) for i, val in enumerate(row)))


def inspect_cost_db():
    db_path = find_cost_db()
    print(f"\n[Cost Service Database: {db_path}]")
    if not db_path.exists():
        print(f"  [!] Database file does not exist yet at {db_path}")
        return

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    # 1. Tenants
    try:
        cursor.execute("SELECT tenant_id, token_budget, soft_limit_pct FROM tenants LIMIT 10")
        tenant_rows = cursor.fetchall()
        print_table("TABLE: tenants", ["Tenant ID", "Token Budget", "Soft Limit %"], tenant_rows)
    except sqlite3.OperationalError as e:
        print(f"  [!] Query failed: {e}")

    # 2. Usage Records
    try:
        cursor.execute(
            """
            SELECT id, tenant_id, prompt_name, version_id, tokens_in, tokens_out, cost_usd, timestamp
            FROM usage_records
            ORDER BY id DESC
            LIMIT 10
            """
        )
        usage_rows = cursor.fetchall()
        print_table(
            "TABLE: usage_records",
            ["ID", "Tenant ID", "Prompt Name", "Version", "Tokens In", "Tokens Out", "Cost ($)", "Timestamp"],
            usage_rows,
        )
    except sqlite3.OperationalError as e:
        print(f"  [!] Query failed: {e}")

    conn.close()


def inspect_prompt_db():
    db_path = find_prompt_db()
    print(f"\n[Prompt Service Database: {db_path}]")
    if not db_path.exists():
        print(f"  [!] Database file does not exist yet at {db_path}")
        return

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        cursor.execute(
            """
            SELECT id, prompt_name, version_id, template, status, created_at
            FROM prompt_versions
            ORDER BY id DESC
            LIMIT 10
            """
        )
        version_rows = cursor.fetchall()
        print_table(
            "TABLE: prompt_versions",
            ["ID", "Prompt Name", "Version", "Template", "Status", "Created At"],
            version_rows,
        )
    except sqlite3.OperationalError as e:
        print(f"  [!] Query failed: {e}")

    conn.close()


def main():
    print("=" * 60)
    print(" SQLite Databases Overview")
    print("=" * 60)
    inspect_cost_db()
    inspect_prompt_db()


if __name__ == "__main__":
    main()
