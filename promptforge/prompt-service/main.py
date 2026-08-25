import json
import os
import re
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional
import httpx
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from versions import (
    init_db,
    create_version,
    activate_version,
    get_active_version,
    get_version,
    list_versions,
)

load_dotenv()

COST_SERVICE_URL = os.environ.get("COST_SERVICE_URL", "http://localhost:8000")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="PromptForge Prompt Service",
    description="Stores prompt versions, calls Gemini LLM, evaluates prompt templates via LLM Judge, and reports token usage to Cost Service.",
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


class EvaluateRequest(BaseModel):
    candidate_version: Optional[str] = Field(
        None, description="The new version being evaluated (defaults to the newest version)"
    )
    baseline_version: Optional[str] = Field(
        None, description="The baseline version to compare against (defaults to active or previous version)"
    )
    test_inputs: Optional[List[Dict[str, Any]]] = Field(
        None, description="Optional list of up to 5 test input variable dicts. Defaults to 5 benchmark documents."
    )
    auto_rollback: Optional[bool] = Field(
        False, description="If true and evaluation recommends rollback, automatically activate the baseline version"
    )


# 5 Default benchmark documents for comparison
DEFAULT_BENCHMARK_INPUTS = [
    {
        "ticket_text": "Production payment gateway is throwing HTTP 500 error on checkout for all EU customers. Critical revenue impact.",
        "text": "Production payment gateway is throwing HTTP 500 error on checkout for all EU customers. Critical revenue impact.",
        "question": "Production payment gateway is throwing HTTP 500 error on checkout for all EU customers. Critical revenue impact.",
    },
    {
        "ticket_text": "I was billed $149 twice for invoice #INV-88301. Please refund the duplicate charge to my credit card.",
        "text": "I was billed $149 twice for invoice #INV-88301. Please refund the duplicate charge to my credit card.",
        "question": "I was billed $149 twice for invoice #INV-88301. Please refund the duplicate charge to my credit card.",
    },
    {
        "ticket_text": "How do I configure SSO SAML with Okta in the admin settings dashboard for our enterprise team workspace?",
        "text": "How do I configure SSO SAML with Okta in the admin settings dashboard for our enterprise team workspace?",
        "question": "How do I configure SSO SAML with Okta in the admin settings dashboard for our enterprise team workspace?",
    },
    {
        "ticket_text": "The CSV export feature works for small files, but hangs and times out when exporting more than 50,000 rows.",
        "text": "The CSV export feature works for small files, but hangs and times out when exporting more than 50,000 rows.",
        "question": "The CSV export feature works for small files, but hangs and times out when exporting more than 50,000 rows.",
    },
    {
        "ticket_text": "App is slow today.",
        "text": "App is slow today.",
        "question": "App is slow today.",
    },
]


def render_template(template: str, variables: Dict[str, Any]) -> str:
    """Renders template with variables."""
    def replacer(match):
        key = match.group(1)
        if key not in variables:
            # Fallback to empty or key representation if missing
            return str(variables.get(key, f"<{key}>"))
        return str(variables[key])
    return re.sub(r"\{([a-zA-Z0-9_]+)\}", replacer, template)


async def call_gemini_api(prompt_text: str) -> Dict[str, Any]:
    """
    Calls Google Gemini generateContent API and returns response text and token counts.
    """
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GEMINI_API_KEY is not configured in .env",
        )

    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt_text}
                ]
            }
        ]
    }

    async with httpx.AsyncClient(timeout=35.0) as client:
        try:
            res = await client.post(url, json=payload)
        except httpx.RequestError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to connect to Gemini API: {e}",
            )

        if res.status_code != 200:
            raise HTTPException(
                status_code=res.status_code,
                detail=f"Gemini API Error ({res.status_code}): {res.text}",
            )
        data = res.json()

    candidates = data.get("candidates", [])
    if not candidates:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini API returned empty candidate response.",
        )

    output_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
    usage = data.get("usageMetadata", {})

    tokens_in = usage.get("promptTokenCount", 0)
    tokens_out = usage.get("candidatesTokenCount", 0)
    total_tokens = usage.get("totalTokenCount", tokens_in + tokens_out)

    return {
        "output": output_text,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "total_tokens": total_tokens,
    }


async def call_gemini_json_judge(judge_prompt: str) -> Dict[str, Any]:
    """
    Calls Google Gemini with JSON enforcement to evaluate both templates across test documents.
    """
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GEMINI_API_KEY is not configured in .env",
        )

    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": judge_prompt}
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.2,
        },
    }

    async with httpx.AsyncClient(timeout=45.0) as client:
        try:
            res = await client.post(url, json=payload)
        except httpx.RequestError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to connect to Gemini Judge API: {e}",
            )

        if res.status_code != 200:
            raise HTTPException(
                status_code=res.status_code,
                detail=f"Gemini Judge API Error ({res.status_code}): {res.text}",
            )
        data = res.json()

    candidates = data.get("candidates", [])
    if not candidates:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini Judge API returned empty response.",
        )

    raw_json_str = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
    usage = data.get("usageMetadata", {})

    try:
        parsed_result = json.loads(raw_json_str)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to parse LLM Judge JSON output: {e}\nRaw output: {raw_json_str}",
        )

    parsed_result["judge_tokens_used"] = usage.get("totalTokenCount", 0)
    return parsed_result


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
    summary="Serving path: Render active version, call Gemini API, and report token usage to Cost Service",
)
async def generate(payload: GenerateRequest):
    active_version = get_active_version(payload.prompt_name)
    if not active_version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Active prompt '{payload.prompt_name}' not found",
        )

    rendered_prompt = render_template(active_version["template"], payload.variables)
    llm_result = await call_gemini_api(rendered_prompt)

    output = llm_result["output"]
    tokens_in = llm_result["tokens_in"]
    tokens_out = llm_result["tokens_out"]
    total_tokens = llm_result["total_tokens"]

    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            res = await client.post(
                f"{COST_SERVICE_URL}/usage",
                json={
                    "tenant_id": payload.tenant_id,
                    "prompt_name": payload.prompt_name,
                    "version_id": active_version["version_id"],
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost_usd": 0.0,
                },
            )
            if res.status_code != 201:
                raise HTTPException(
                    status_code=res.status_code,
                    detail=f"Cost Service failed to record usage: {res.text}",
                )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Failed to reach Cost Service to record usage: {exc}",
            )

    return {
        "output": output,
        "prompt_name": payload.prompt_name,
        "version_id": active_version["version_id"],
        "rendered_prompt": rendered_prompt,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "total_tokens": total_tokens,
    }


@app.post(
    "/prompts/{name}/evaluate",
    summary="Rollback detection tool: Evaluates candidate vs baseline version across 5 documents in a single LLM Judge call",
)
async def evaluate_versions(name: str, payload: EvaluateRequest):
    all_versions = list_versions(name)
    if not all_versions:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No versions found for prompt '{name}'",
        )

    # 1. Resolve Candidate Version
    if payload.candidate_version:
        candidate_ver = get_version(name, payload.candidate_version)
        if not candidate_ver:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Candidate version '{payload.candidate_version}' not found for prompt '{name}'",
            )
    else:
        # Default to the most recently registered version
        candidate_ver = all_versions[0]

    # 2. Resolve Baseline Version
    if payload.baseline_version:
        baseline_ver = get_version(name, payload.baseline_version)
        if not baseline_ver:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Baseline version '{payload.baseline_version}' not found for prompt '{name}'",
            )
    else:
        # Default to active version if different from candidate, otherwise previous version
        active_ver = get_active_version(name)
        if active_ver and active_ver["version_id"] != candidate_ver["version_id"]:
            baseline_ver = active_ver
        elif len(all_versions) > 1:
            baseline_ver = [v for v in all_versions if v["version_id"] != candidate_ver["version_id"]][0]
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Only 1 version exists for '{name}'. Register a second version to run comparison evaluation.",
            )

    if candidate_ver["version_id"] == baseline_ver["version_id"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Candidate and baseline versions must be distinct.",
        )

    # 3. Prepare 5 Test Documents / Inputs
    inputs_to_use = payload.test_inputs or DEFAULT_BENCHMARK_INPUTS
    test_docs = inputs_to_use[:5]

    # 4. Build the Single Combined LLM Judge Prompt
    docs_formatted = []
    for i, doc in enumerate(test_docs, 1):
        doc_str = json.dumps(doc, indent=2)
        baseline_rendered = render_template(baseline_ver["template"], doc)
        candidate_rendered = render_template(candidate_ver["template"], doc)
        docs_formatted.append(
            f"--- TEST DOCUMENT {i} ---\n"
            f"Input Variables:\n{doc_str}\n\n"
            f"[Rendered with Baseline ({baseline_ver['version_id']})]:\n{baseline_rendered}\n\n"
            f"[Rendered with Candidate ({candidate_ver['version_id']})]:\n{candidate_rendered}\n"
        )

    all_docs_text = "\n\n".join(docs_formatted)

    judge_prompt = f"""You are an impartial, expert AI Judge and prompt engineer evaluator.
Your mission is to rigorously judge, evaluate, and compare two prompt templates across 5 test documents in a single evaluation run.

### BASELINE TEMPLATE (Version: {baseline_ver['version_id']})
\"\"\"{baseline_ver['template']}\"\"\"

### CANDIDATE TEMPLATE (Version: {candidate_ver['version_id']})
\"\"\"{candidate_ver['template']}\"\"\"

### 5 TEST DOCUMENTS:
{all_docs_text}

### EVALUATION CRITERIA:
1. Instruction & Template Adherence: Did the candidate template improve structure, tone, or actionable output?
2. Clarity & Quality: Is the candidate response superior, more concise, or more insightful?
3. Robustness: Does it handle edge cases and diverse inputs gracefully?

Score both the baseline and candidate on a scale of 0.0 to 10.0 for EACH document.
Declare a winner for each document: "candidate", "baseline", or "tie".
Compute overall summary statistics:
- candidate_wins, baseline_wins, ties
- candidate_win_rate, baseline_win_rate
- candidate_avg_score, baseline_avg_score
- avg_score_delta (candidate_avg_score - baseline_avg_score)
- rollback_recommended (true if candidate_avg_score < baseline_avg_score or candidate_win_rate < 0.5, else false)
- summary_reasoning (clear explanation of strengths/weaknesses and whether the candidate should be kept live or rolled back)

### STRICT OUTPUT FORMAT:
Output MUST be valid JSON matching this exact structure:
{{
  "prompt_name": "{name}",
  "baseline_version": "{baseline_ver['version_id']}",
  "candidate_version": "{candidate_ver['version_id']}",
  "per_document_evaluations": [
    {{
      "document_index": 1,
      "baseline_score": 8.0,
      "candidate_score": 9.0,
      "winner": "candidate",
      "critique": "Candidate provided clearer bulleted structure and actionable resolution."
    }}
  ],
  "summary": {{
    "candidate_wins": 4,
    "baseline_wins": 1,
    "ties": 0,
    "candidate_win_rate": 0.8,
    "baseline_win_rate": 0.2,
    "candidate_avg_score": 8.8,
    "baseline_avg_score": 7.4,
    "avg_score_delta": 1.4,
    "rollback_recommended": false,
    "verdict": "Candidate version significantly improves response quality. Safe to keep live."
  }}
}}
"""

    # 5. Execute in ONE LLM call
    judge_result = await call_gemini_json_judge(judge_prompt)

    # 6. Optional Auto-Rollback
    rolled_back = False
    if payload.auto_rollback and judge_result.get("summary", {}).get("rollback_recommended"):
        activate_version(name, baseline_ver["version_id"])
        rolled_back = True

    return {
        "status": "success",
        "prompt_name": name,
        "baseline_version": baseline_ver["version_id"],
        "candidate_version": candidate_ver["version_id"],
        "evaluation": judge_result,
        "auto_rollback_applied": rolled_back,
    }
