import os
from typing import Any, Dict, Optional
import redis
from dotenv import load_dotenv

load_dotenv()

REDIS_URL = os.environ.get("REDIS_URL")

DEFAULT_BURST_CAPACITY = int(os.environ.get("DEFAULT_BURST_CAPACITY", 5000))
DEFAULT_BURST_WINDOW_SECONDS = int(os.environ.get("DEFAULT_BURST_WINDOW_SECONDS", 60))

# Global persistent ConnectionPool singleton
_redis_pool: Optional[redis.ConnectionPool] = None
_redis_client: Optional[redis.Redis] = None


def get_redis_pool() -> redis.ConnectionPool:
    global _redis_pool
    if _redis_pool is None:
        if not REDIS_URL:
            raise ValueError(
                "REDIS_URL environment variable is required. Please provide your managed Redis URL in .env (e.g., redis://default:<password>@<host>:<port>)."
            )
        _redis_pool = redis.ConnectionPool.from_url(
            REDIS_URL,
            decode_responses=True,
            socket_keepalive=True,
            health_check_interval=15,
            max_connections=20,
        )
    return _redis_pool


def get_redis_client() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        pool = get_redis_pool()
        _redis_client = redis.Redis(connection_pool=pool)
    return _redis_client


# Lua script for atomic burst rate check and consume
BURST_CONSUME_LUA = """
local key = KEYS[1]
local tokens = tonumber(ARGV[1])
local capacity = tonumber(ARGV[2])
local ttl_seconds = tonumber(ARGV[3])

local exists = redis.call('exists', key)
if exists == 0 then
    if tokens > capacity then
        return {-1, capacity, 0}
    end
    local remaining = capacity - tokens
    redis.call('set', key, remaining, 'EX', ttl_seconds)
    return {1, remaining, ttl_seconds}
else
    local current = tonumber(redis.call('get', key))
    local current_ttl = redis.call('ttl', key)
    if current < tokens then
        return {0, current, current_ttl}
    end
    local remaining = redis.call('decrby', key, tokens)
    return {1, remaining, current_ttl}
end
"""


def set_tenant_rate_config(
    tenant_id: str,
    capacity: int,
    window_seconds: int = DEFAULT_BURST_WINDOW_SECONDS,
    r: Optional[redis.Redis] = None,
) -> Dict[str, Any]:
    client = r or get_redis_client()
    config_key = f"rate:config:{tenant_id}"
    client.hset(
        config_key,
        mapping={
            "capacity": str(capacity),
            "window_seconds": str(window_seconds),
        },
    )
    return {
        "tenant_id": tenant_id,
        "capacity": capacity,
        "window_seconds": window_seconds,
    }


def get_tenant_rate_config(
    tenant_id: str, r: Optional[redis.Redis] = None
) -> Dict[str, int]:
    client = r or get_redis_client()
    config_key = f"rate:config:{tenant_id}"
    data = client.hgetall(config_key)
    if data:
        return {
            "capacity": int(data.get("capacity", DEFAULT_BURST_CAPACITY)),
            "window_seconds": int(data.get("window_seconds", DEFAULT_BURST_WINDOW_SECONDS)),
        }
    return {
        "capacity": DEFAULT_BURST_CAPACITY,
        "window_seconds": DEFAULT_BURST_WINDOW_SECONDS,
    }


def check_and_consume_burst(
    tenant_id: str,
    tokens: int,
    r: Optional[redis.Redis] = None,
) -> Dict[str, Any]:
    client = r or get_redis_client()
    config = get_tenant_rate_config(tenant_id, r=client)
    capacity = config["capacity"]
    window_seconds = config["window_seconds"]

    burst_key = f"rate:burst:{tenant_id}"

    try:
        res = client.eval(
            BURST_CONSUME_LUA,
            1,
            burst_key,
            tokens,
            capacity,
            window_seconds,
        )
        status_code, remaining_tokens, ttl = res[0], res[1], res[2]

        if status_code == 1:
            return {
                "allowed": True,
                "remaining_burst_tokens": remaining_tokens,
                "capacity": capacity,
                "reset_in_seconds": ttl,
            }
        elif status_code == 0:
            return {
                "allowed": False,
                "reason": "BURST_LIMIT_EXCEEDED",
                "message": f"Burst token limit exceeded for tenant '{tenant_id}'. Available: {remaining_tokens} tokens, Requested: {tokens} tokens.",
                "remaining_burst_tokens": remaining_tokens,
                "capacity": capacity,
                "reset_in_seconds": ttl,
            }
        else:
            return {
                "allowed": False,
                "reason": "BURST_LIMIT_EXCEEDED",
                "message": f"Requested tokens ({tokens}) exceeds total burst capacity ceiling ({capacity}) for tenant '{tenant_id}'.",
                "remaining_burst_tokens": remaining_tokens,
                "capacity": capacity,
                "reset_in_seconds": 0,
            }
    except Exception as e:
        raise RuntimeError(f"Redis rate limiting error: {e}")
