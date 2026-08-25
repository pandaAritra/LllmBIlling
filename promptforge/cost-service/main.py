from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

from ledger import (
    init_db,
    register_tenant,
    get_tenant,
    check_budget,
    record_usage,
    get_tenant_usage_ledger,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="PromptForge Cost & Budget Service",
    description="Manages tenant token budgets and tracks actual LLM token usage and costs.",
    lifespan=lifespan,
)


class TenantCreateRequest(BaseModel):
    tenant_id: str = Field(..., description="Unique identifier for the tenant")
    token_budget: int = Field(..., gt=0, description="Token budget allocated to the tenant")
    soft_limit_pct: float = Field(
        0.8, gt=0.0, le=1.0, description="Soft limit percentage (default 0.8 / 80%)"
    )


class TenantResponse(BaseModel):
    tenant_id: str
    token_budget: int
    soft_limit_pct: float


class BudgetCheckRequest(BaseModel):
    tenant_id: str = Field(..., description="Tenant identifier")
    estimated_tokens: int = Field(..., ge=0, description="Estimated token count for upcoming request")


class BudgetCheckResponse(BaseModel):
    tenant_id: str
    allowed: bool
    remaining_budget: int
    is_past_soft_limit: bool
    token_budget: int
    total_tokens_used: int
    estimated_tokens: int


class UsageRecordRequest(BaseModel):
    tenant_id: str = Field(..., description="Tenant identifier")
    prompt_name: str = Field(..., description="Name of the prompt template used")
    version_id: str = Field(..., description="Prompt version identifier")
    tokens_in: int = Field(..., ge=0, description="Input/prompt tokens consumed")
    tokens_out: int = Field(..., ge=0, description="Output/completion tokens consumed")
    cost_usd: float = Field(0.0, ge=0.0, description="Optional USD cost (default 0.0)")
    timestamp: Optional[str] = Field(None, description="ISO timestamp of LLM call (optional)")


@app.post(
    "/tenants",
    response_model=TenantResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a tenant with a token budget",
)
def create_or_update_tenant(payload: TenantCreateRequest):
    tenant = register_tenant(
        tenant_id=payload.tenant_id,
        token_budget=payload.token_budget,
        soft_limit_pct=payload.soft_limit_pct,
    )
    return tenant


@app.post(
    "/budget/check",
    response_model=BudgetCheckResponse,
    summary="Check if a tenant has sufficient token budget",
)
def check_tenant_budget(payload: BudgetCheckRequest):
    result = check_budget(
        tenant_id=payload.tenant_id,
        estimated_tokens=payload.estimated_tokens,
    )
    if not result.get("found"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "Tenant not found"),
        )
    return result


@app.post(
    "/usage",
    status_code=status.HTTP_201_CREATED,
    summary="Record actual token and cost usage after a completed LLM call",
)
def add_usage_record(payload: UsageRecordRequest):
    tenant = get_tenant(payload.tenant_id)
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant '{payload.tenant_id}' not found",
        )

    record = record_usage(
        tenant_id=payload.tenant_id,
        prompt_name=payload.prompt_name,
        version_id=payload.version_id,
        tokens_in=payload.tokens_in,
        tokens_out=payload.tokens_out,
        cost_usd=payload.cost_usd,
        timestamp=payload.timestamp,
    )
    return record


@app.get(
    "/tenants/{id}/usage",
    summary="Get full usage ledger for a tenant broken down by prompt and version",
)
def get_tenant_usage(id: str):
    ledger = get_tenant_usage_ledger(tenant_id=id)
    if not ledger:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant '{id}' not found",
        )
    return ledger
