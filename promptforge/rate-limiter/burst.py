import os
from typing import Any, Dict, Optional
import redis
from dotenv import load_dotenv

load_dotenv()

REDIS_URL = os.environ.get("REDIS_URL")

# Defaults: 5000 token burst ceiling, refills at 2000 tokens/min
DEFAULT_BURST_CAPACITY = int(os.environ.get("DEFAULT_BURST_CAPACITY", 5000))
DEFAULT_REFILL_RATE = int(os.environ.get("DEFAULT_REFILL_RATE", 2000))

# Global persistent ConnectionPool singleton
_redis_pool: Optional[redis.ConnectionPool] = None
_redis_client: Optional[redis.Redis] = None


def get_redis_pool() -> redis.ConnectionPool:
    global _redis_pool
    if _redis_pool is None:
        if not REDIS_URL:
            raise ValueError(
                "REDIS_URL environment variable is required. "
                "Provide your managed Redis URL in .env "
                "(e.g., redis://default:<password>@<host>:<port>)."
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


# ---------------------------------------------------------------------------
# Refill Token Bucket — Lua script (atomic, runs entirely inside Redis)
#
# State stored per tenant as a Redis hash:
#   rate:bucket:<tenant_id> => { tokens: <float>, last_refill: <timestamp> }
#
# Algorithm:
#   1. Read current bucket state (or initialize to full capacity).
#   2. Calculate elapsed time since last refill.
#   3. Add (elapsed_seconds / 60) * refill_rate tokens, capped at capacity.
#   4. Attempt to consume requested tokens.
#   5. Return result atomically.
# ---------------------------------------------------------------------------
TOKEN_BUCKET_LUA = """
local bucket_key = KEYS[1]
local requested   = tonumber(ARGV[1])
local capacity     = tonumber(ARGV[2])
local refill_rate  = tonumber(ARGV[3])  -- tokens per minute
local now          = tonumber(ARGV[4])  -- current time as float seconds

-- Read existing bucket state
local tokens_str     = redis.call('hget', bucket_key, 'tokens')
local last_refill_str = redis.call('hget', bucket_key, 'last_refill')

local tokens
local last_refill

if tokens_str == false then
    -- First request: initialize bucket to full capacity
    tokens = capacity
    last_refill = now
else
    tokens = tonumber(tokens_str)
    last_refill = tonumber(last_refill_str)
end

-- Refill: add tokens proportional to elapsed time
local elapsed = now - last_refill
if elapsed > 0 then
    local refill = (elapsed / 60.0) * refill_rate
    tokens = math.min(capacity, tokens + refill)
    last_refill = now
end

-- Attempt to consume
if tokens < requested then
    -- Not enough tokens — persist refilled state but reject
    redis.call('hset', bucket_key, 'tokens', tostring(tokens))
    redis.call('hset', bucket_key, 'last_refill', tostring(last_refill))
    -- Calculate seconds until enough tokens are available
    local deficit = requested - tokens
    local wait_seconds = math.ceil((deficit / refill_rate) * 60)
    return {0, tostring(tokens), tostring(wait_seconds)}
end

-- Consume
tokens = tokens - requested
redis.call('hset', bucket_key, 'tokens', tostring(tokens))
redis.call('hset', bucket_key, 'last_refill', tostring(last_refill))

return {1, tostring(tokens), "0"}
"""


def set_tenant_rate_config(
    tenant_id: str,
    capacity: int,
    refill_rate: int = DEFAULT_REFILL_RATE,
    r: Optional[redis.Redis] = None,
) -> Dict[str, Any]:
    """Store tenant's burst bucket configuration in Redis."""
    client = r or get_redis_client()
    config_key = f"rate:config:{tenant_id}"
    client.hset(
        config_key,
        mapping={
            "capacity": str(capacity),
            "refill_rate": str(refill_rate),
        },
    )
    return {
        "tenant_id": tenant_id,
        "capacity": capacity,
        "refill_rate": refill_rate,
    }


def get_tenant_rate_config(
    tenant_id: str, r: Optional[redis.Redis] = None
) -> Dict[str, int]:
    """Fetch tenant's burst bucket configuration from Redis, or return defaults."""
    client = r or get_redis_client()
    config_key = f"rate:config:{tenant_id}"
    data = client.hgetall(config_key)
    if data:
        return {
            "capacity": int(data.get("capacity", DEFAULT_BURST_CAPACITY)),
            "refill_rate": int(data.get("refill_rate", DEFAULT_REFILL_RATE)),
        }
    return {
        "capacity": DEFAULT_BURST_CAPACITY,
        "refill_rate": DEFAULT_REFILL_RATE,
    }


def check_and_consume_burst(
    tenant_id: str,
    tokens: int,
    r: Optional[redis.Redis] = None,
) -> Dict[str, Any]:
    """
    Atomically check and consume tokens from the tenant's refill token bucket.

    The bucket starts full at `capacity` tokens and continuously refills at
    `refill_rate` tokens per minute (default 2000 tok/min), never exceeding
    capacity (default 5000).
    """
    import time

    client = r or get_redis_client()
    config = get_tenant_rate_config(tenant_id, r=client)
    capacity = config["capacity"]
    refill_rate = config["refill_rate"]

    bucket_key = f"rate:bucket:{tenant_id}"
    now = time.time()

    try:
        res = client.eval(
            TOKEN_BUCKET_LUA,
            1,
            bucket_key,
            tokens,
            capacity,
            refill_rate,
            now,
        )
        status_code = int(res[0])
        remaining_tokens = float(res[1])
        retry_after = int(float(res[2]))

        if status_code == 1:
            return {
                "allowed": True,
                "remaining_burst_tokens": int(remaining_tokens),
                "capacity": capacity,
                "refill_rate": refill_rate,
                "retry_after_seconds": 0,
            }
        else:
            return {
                "allowed": False,
                "reason": "BURST_LIMIT_EXCEEDED",
                "message": (
                    f"Burst token bucket exhausted for tenant '{tenant_id}'. "
                    f"Available: {int(remaining_tokens)} tokens, "
                    f"Requested: {tokens} tokens. "
                    f"Bucket refills at {refill_rate} tokens/min."
                ),
                "remaining_burst_tokens": int(remaining_tokens),
                "capacity": capacity,
                "refill_rate": refill_rate,
                "retry_after_seconds": retry_after,
            }
    except Exception as e:
        raise RuntimeError(f"Redis rate limiting error: {e}")
