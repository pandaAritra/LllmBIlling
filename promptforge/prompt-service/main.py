import os
import re
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional
import httpx
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

from versions import (
    init_db,
    create_version,
    activate_version,
    get_active_version,
    list_versions,
)
from judge import evaluate_response, rollback_if_below_threshold

COST_SERVICE_URL = os.environ.get("COST_SERVICE_URL", "http://localhost:8000")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="PromptForge Prompt & Version Service",
    description="Manages prompt templates, active versions, LLM serving, and cost tracking integration.",
    lifespan=lifespan,
)


class VersionCreateRequest(BaseModel):
    version_id: str = Field(..., description="Unique version identifier (e.g. 'v1', 'v1.0.0')")
    template: str = Field(..., description="Prompt template containing placeholders like {variable}")
    activate: bool = Field(False, description="Set this version as currently active immediately")


class VersionResponse(BaseModel):
    id: Optional[int] = None
    prompt_name: str
    version_id: str
    template: str
    status: str
    created_at: str


class ActivateRequest(BaseModel):
    version_id: str = Field(..., description="The version_id to activate")


class GenerateRequest(BaseModel):
    tenant_id: str = Field(..., description="Tenant identifier requesting LLM generation")
    prompt_name: str = Field(..., description="Name of the prompt to serve")
    variables: Dict[str, Any] = Field(default_factory=dict, description="Variables to render template")
    mock_response: Optional[str] = Field(
        None, description="Optional mocked response text for testing without external LLM API"
    )


class GenerateResponse(BaseModel):
    output: str
    prompt_name: str
    version_id: str
    rendered_prompt: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    cost_service_synced: bool
    usage_record_id: Optional[int] = None


class JudgeEvaluateRequest(BaseModel):
    prompt_name: str
    current_version: str
    target_rollback_version: str
    response_text: str
    expected_output: Optional[str] = None
    must_contain: Optional[List[str]] = None
    must_not_contain: Optional[List[str]] = None
    min_length: Optional[int] = None
    max_length: Optional[int] = None
    threshold: float = 0.7


def render_template(template: str, variables: Dict[str, Any]) -> str:
    """
    Safely substitutes {variables} in template without throwing KeyError for missing ones.
    """
    def replacer(match):
        key = match.group(1)
        return str(variables.get(key, f"{{{key}}}"))

    return re.sub(r"\{([a-zA-Z0-9_]+)\}", replacer, template)


def estimate_tokens(text: str) -> int:
    """
    Standard rough token estimation (1 token ~= 4 characters).
    """
    return max(1, len(text) // 4)


def calculate_cost(tokens_in: int, tokens_out: int) -> float:
    # Standard pricing model: $1.50 / 1M in, $2.00 / 1M out
    return round((tokens_in * 0.0000015) + (tokens_out * 0.000002), 6)


@app.post(
    "/prompts/{name}/versions",
    response_model=VersionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new prompt template version",
)
def add_version(name: str, payload: VersionCreateRequest):
    try:
        version = create_version(
            prompt_name=name,
            version_id=payload.version_id,
            template=payload.template,
            activate=payload.activate,
        )
        return version
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to register prompt version: {e}",
        )


@app.post(
    "/prompts/{name}/activate",
    response_model=VersionResponse,
    summary="Atomically switch which prompt version is live (used for rollback)",
)
def switch_active_version(name: str, payload: ActivateRequest):
    version = activate_version(prompt_name=name, version_id=payload.version_id)
    if not version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Version '{payload.version_id}' for prompt '{name}' not found",
        )
    return version


@app.get(
    "/prompts/{name}/active",
    response_model=VersionResponse,
    summary="Inspect the currently active prompt version",
)
def get_active(name: str):
    version = get_active_version(prompt_name=name)
    if not version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active version found for prompt '{name}'",
        )
    return version


@app.get(
    "/prompts/{name}/versions",
    response_model=List[VersionResponse],
    summary="List all registered versions for a prompt",
)
def get_all_versions(name: str):
    return list_versions(prompt_name=name)


@app.post(
    "/generate",
    response_model=GenerateResponse,
    summary="Serving path: Renders active prompt, generates response, and reports usage to Cost Service",
)
async def generate(payload: GenerateRequest):
    # 1. Fetch active prompt version
    active_version = get_active_version(payload.prompt_name)
    if not active_version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Active prompt '{payload.prompt_name}' not found",
        )

    # 2. Render prompt template
    rendered_prompt = render_template(active_version["template"], payload.variables)

    # 3. Simulate or execute LLM call
    if payload.mock_response is not None:
        llm_output = payload.mock_response
    else:
        # Default smart simulated completion based on rendered prompt
        llm_output = f"Generated response for '{payload.prompt_name}' [{active_version['version_id']}]:\nProcessed input prompt successfully."

    tokens_in = estimate_tokens(rendered_prompt)
    tokens_out = estimate_tokens(llm_output)
    cost_usd = calculate_cost(tokens_in, tokens_out)

    # 4. Report usage to Cost Service
    cost_service_synced = False
    usage_record_id = None

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            cost_res = await client.post(
                f"{COST_SERVICE_URL}/usage",
                json={
                    "tenant_id": payload.tenant_id,
                    "prompt_name": payload.prompt_name,
                    "version_id": active_version["version_id"],
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost_usd": cost_usd,
                },
            )
            if cost_res.status_code == 201:
                cost_service_synced = True
                usage_record_id = cost_res.json().get("id")
    except Exception:
        # If cost service is unreachable, flag cost_service_synced as False
        cost_service_synced = False

    return GenerateResponse(
        output=llm_output,
        prompt_name=payload.prompt_name,
        version_id=active_version["version_id"],
        rendered_prompt=rendered_prompt,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
        cost_service_synced=cost_service_synced,
        usage_record_id=usage_record_id,
    )


@app.post(
    "/judge/evaluate",
    summary="Evaluate a prompt output and trigger atomic rollback if below threshold",
)
def judge_and_evaluate(payload: JudgeEvaluateRequest):
    eval_result = evaluate_response(
        response_text=payload.response_text,
        expected_output=payload.expected_output,
        must_contain=payload.must_contain,
        must_not_contain=payload.must_not_contain,
        min_length=payload.min_length,
        max_length=payload.max_length,
    )

    rollback_result = rollback_if_below_threshold(
        prompt_name=payload.prompt_name,
        current_version=payload.current_version,
        target_rollback_version=payload.target_rollback_version,
        evaluation_score=eval_result["score"],
        threshold=payload.threshold,
    )

    return {
        "evaluation": eval_result,
        "rollback": rollback_result,
    }
