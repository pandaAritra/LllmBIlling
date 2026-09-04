import os
from typing import Any, Dict, Optional
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Response, status
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from burst import (
    check_and_consume_burst,
    set_tenant_rate_config,
    get_tenant_rate_config,
    get_redis_client,
)
from budget import check_period_budget

load_dotenv()

PROMPT_SERVICE_URL = os.environ.get("PROMPT_SERVICE_URL", "http://localhost:8001")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Establish and verify persistent Redis connection on startup
    try:
        client = get_redis_client()
        client.ping()
        print("[Rate Limiter] Successfully connected to Managed Redis.")
    except Exception as e:
        print(f"[Rate Limiter] WARNING: Failed to connect to Redis: {e}")
    yield


app = FastAPI(
    title="PromptForge Rate Limiter & Gateway",
    description=(
        "Enforces per-tenant Redis refill token buckets (burst control) "
        "and Cost Service periodic token budgets before routing to Prompt Service."
    ),
    lifespan=lifespan,
)


class ChatRequest(BaseModel):
    tenant_id: str = Field(..., description="Tenant ID making the request")
    prompt_name: str = Field(..., description="Prompt name to serve")
    variables: Dict[str, Any] = Field(
        default_factory=dict, description="Variables for template interpolation"
    )
    estimated_tokens: Optional[int] = Field(
        None, gt=0, description="Optional explicit token estimate. If omitted, estimated automatically."
    )


class RateConfigRequest(BaseModel):
    capacity: int = Field(
        ..., gt=0,
        description="Max burst token bucket capacity (ceiling) for this tenant",
    )
    refill_rate: int = Field(
        2000, gt=0,
        description="Tokens added per minute when bucket is below capacity (default 2000)",
    )


def estimate_request_tokens(prompt_name: str, variables: Dict[str, Any]) -> int:
    """Rough estimation of prompt + output tokens before calling Prompt Service."""
    var_chars = sum(len(str(v)) for v in variables.values())
    # Baseline estimate: 50 base prompt tokens + variable tokens + 100 estimated completion tokens
    return max(50, (var_chars // 4) + 150)


@app.post(
    "/tenants/{id}/rate-config",
    summary="Configure burst token bucket capacity and refill rate for a tenant",
)
def configure_tenant_rate(id: str, payload: RateConfigRequest):
    try:
        config = set_tenant_rate_config(
            tenant_id=id,
            capacity=payload.capacity,
            refill_rate=payload.refill_rate,
        )
        return {"status": "success", "config": config}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update rate configuration in Redis: {e}",
        )


@app.get(
    "/tenants/{id}/rate-config",
    summary="Get current burst token bucket configuration for a tenant",
)
def get_rate_config(id: str):
    try:
        config = get_tenant_rate_config(tenant_id=id)
        return {"tenant_id": id, "config": config}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch rate configuration from Redis: {e}",
        )


@app.post(
    "/v1/chat",
    summary="Public entry point: checks burst bucket, checks budget, then forwards to Prompt Service",
)
async def chat_entrypoint(payload: ChatRequest, response: Response):
    # 1. Estimate token usage
    estimated_tokens = payload.estimated_tokens or estimate_request_tokens(
        payload.prompt_name, payload.variables
    )

    # 2. Check and consume from Redis refill token bucket
    try:
        burst_result = check_and_consume_burst(
            tenant_id=payload.tenant_id,
            tokens=estimated_tokens,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Rate limiter internal error: {e}",
        )

    if not burst_result["allowed"]:
        retry_after = burst_result.get("retry_after_seconds", 60)
        response.headers["Retry-After"] = str(retry_after)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "error": "BURST_LIMIT_EXCEEDED",
                "message": burst_result["message"],
                "remaining_burst_tokens": burst_result.get("remaining_burst_tokens", 0),
                "refill_rate": burst_result.get("refill_rate", 0),
                "retry_after_seconds": retry_after,
            },
        )

    # 3. Check periodic budget in Cost Service
    budget_result = await check_period_budget(
        tenant_id=payload.tenant_id,
        estimated_tokens=estimated_tokens,
    )

    if not budget_result["allowed"]:
        http_code = budget_result.get("status_code", 429)
        raise HTTPException(
            status_code=http_code,
            detail={
                "error": budget_result["reason"],
                "message": budget_result["message"],
                "remaining_budget": budget_result.get("remaining_budget", 0),
            },
        )

    # 4. Forward to Prompt Service /generate
    async with httpx.AsyncClient(timeout=40.0) as client:
        try:
            forward_res = await client.post(
                f"{PROMPT_SERVICE_URL}/generate",
                json={
                    "tenant_id": payload.tenant_id,
                    "prompt_name": payload.prompt_name,
                    "variables": payload.variables,
                },
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Failed to forward request to Prompt Service: {exc}",
            )

    if forward_res.status_code != 200:
        # Safely parse error body from Prompt Service
        content_type = forward_res.headers.get("content-type", "")
        if "application/json" in content_type:
            detail = forward_res.json()
        else:
            detail = forward_res.text
        raise HTTPException(status_code=forward_res.status_code, detail=detail)

    prompt_data = forward_res.json()

    # If past soft limit, attach warning headers
    if budget_result.get("is_past_soft_limit"):
        response.headers["X-Budget-Warning"] = "Soft limit threshold exceeded"

    response.headers["X-Remaining-Burst-Tokens"] = str(
        burst_result.get("remaining_burst_tokens", 0)
    )

    return {
        "status": "success",
        "tenant_id": payload.tenant_id,
        "is_past_soft_limit": budget_result.get("is_past_soft_limit", False),
        "data": prompt_data,
    }
