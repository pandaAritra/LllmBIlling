#!/usr/bin/env python3
"""
Inspect:
1. SQLite: cost_service.db (tenants, usage_records)
2. SQLite: prompt_service.db (prompt_versions)
3. Managed Redis: Live keys (rate:config:*, rate:burst:*)
"""
import os
import sqlite3
from pathlib import Path
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")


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


def inspect_managed_redis():
    redis_url = os.environ.get("REDIS_URL")
    print(f"\n[Managed Redis Database]")
    if not redis_url:
        print("  [!] REDIS_URL not configured in .env")
        return

    try:
        import redis
        client = redis.from_url(redis_url, decode_responses=True)
        ping_ok = client.ping()
        print(f"  Connection: Active (ping={ping_ok})")

        keys = client.keys("rate:*")
        rows = []
        for k in keys:
            k_type = client.type(k)
            ttl = client.ttl(k)
            if k_type == "hash":
                val = str(client.hgetall(k))
            elif k_type == "string":
                val = str(client.get(k))
            else:
                val = str(k_type)
            rows.append([k, k_type, val, f"{ttl}s" if ttl > 0 else ("Persist" if ttl == -1 else "None")])

        print_table(
            "LIVE REDIS KEYS",
            ["Key", "Type", "Value / Payload", "TTL Remaining"],
            rows,
        )
    except Exception as e:
        print(f"  [!] Redis connection error: {e}")


def main():
    print("=" * 70)
    print(" PromptForge Database & Storage State Overview")
    print("=" * 70)
    inspect_cost_db()
    inspect_prompt_db()
    inspect_managed_redis()


if __name__ == "__main__":
    main()
