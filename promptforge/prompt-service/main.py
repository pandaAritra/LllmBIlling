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

COST_SERVICE_URL = os.environ.get("COST_SERVICE_URL", "http://localhost:8000")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="PromptForge Prompt Service",
    description="Stores prompt versions, serves the active template, and tracks token usage.",
    lifespan=lifespan,
)


class VersionCreateRequest(BaseModel):
    version_id: str = Field(..., description="Prompt version identifier (e.g. 'v1', 'v2')")
    template: str = Field(..., description="Template text with {variable} placeholders")
    activate: bool = Field(False, description="Set as currently active version immediately")


class ActivateRequest(BaseModel):
    version_id: str = Field(..., description="The version_id to activate")


class GenerateRequest(BaseModel):
    tenant_id: str = Field(..., description="Tenant identifier")
    prompt_name: str = Field(..., description="Prompt name")
    variables: Dict[str, Any] = Field(default_factory=dict, description="Variables to render template")


def render_template(template: str, variables: Dict[str, Any]) -> str:
    """Safely renders template variables."""
    def replacer(match):
        key = match.group(1)
        return str(variables.get(key, f"{{{key}}}"))
    return re.sub(r"\{([a-zA-Z0-9_]+)\}", replacer, template)


def estimate_tokens(text: str) -> int:
    """Simple token count estimate (roughly 1 token per 4 chars)."""
    return max(1, len(text) // 4)


@app.post(
    "/prompts/{name}/versions",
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
    summary="Atomically switch which version is live (used for rollback)",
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
    summary="Inspect the currently active version",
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
    summary="List all versions for a prompt",
)
def get_all_versions(name: str):
    return list_versions(prompt_name=name)


@app.post(
    "/generate",
    summary="Serving path: Render active version, simulate completion, and report token usage to Cost Service",
)
async def generate(payload: GenerateRequest):
    # 1. Look up the active prompt template
    active_version = get_active_version(payload.prompt_name)
    if not active_version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Active prompt '{payload.prompt_name}' not found",
        )

    # 2. Render the template
    rendered_prompt = render_template(active_version["template"], payload.variables)

    # 3. Simple completion (no external LLM call needed)
    output = f"Response for '{payload.prompt_name}' ({active_version['version_id']}):\n{rendered_prompt}"

    tokens_in = estimate_tokens(rendered_prompt)
    tokens_out = estimate_tokens(output)
    cost_usd = 0.0  # Budget is purely token-based

    # 4. Report usage to Cost Service
    cost_service_synced = False
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            res = await client.post(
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
            if res.status_code == 201:
                cost_service_synced = True
    except Exception:
        cost_service_synced = False

    return {
        "output": output,
        "prompt_name": payload.prompt_name,
        "version_id": active_version["version_id"],
        "rendered_prompt": rendered_prompt,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "total_tokens": tokens_in + tokens_out,
        "cost_service_synced": cost_service_synced,
    }
