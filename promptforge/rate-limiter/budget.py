import os
from typing import Any, Dict
import httpx
from dotenv import load_dotenv

load_dotenv()

COST_SERVICE_URL = os.environ.get("COST_SERVICE_URL", "http://localhost:8000")


async def check_period_budget(
    tenant_id: str,
    estimated_tokens: int,
    cost_service_url: str = COST_SERVICE_URL,
) -> Dict[str, Any]:
    """
    Calls the Cost Service to check whether the tenant has remaining periodic token budget.
    """
    async with httpx.AsyncClient(timeout=4.0) as client:
        try:
            response = await client.post(
                f"{cost_service_url}/budget/check",
                json={
                    "tenant_id": tenant_id,
                    "estimated_tokens": estimated_tokens,
                },
            )
            if response.status_code == 404:
                return {
                    "allowed": False,
                    "reason": "TENANT_NOT_FOUND",
                    "message": f"Tenant '{tenant_id}' is not registered in the Cost Service.",
                    "status_code": 404,
                }
            elif response.status_code != 200:
                return {
                    "allowed": False,
                    "reason": "COST_SERVICE_ERROR",
                    "message": f"Cost service error: {response.text}",
                    "status_code": response.status_code,
                }

            data = response.json()
            if not data.get("allowed", False):
                return {
                    "allowed": False,
                    "reason": "PERIOD_BUDGET_EXCEEDED",
                    "message": f"Period token budget exceeded for tenant '{tenant_id}'. Remaining budget: {data.get('remaining_budget')} tokens, Estimated request: {estimated_tokens} tokens.",
                    "remaining_budget": data.get("remaining_budget", 0),
                    "is_past_soft_limit": data.get("is_past_soft_limit", False),
                    "status_code": 429,
                }

            return {
                "allowed": True,
                "remaining_budget": data.get("remaining_budget", 0),
                "is_past_soft_limit": data.get("is_past_soft_limit", False),
                "status_code": 200,
            }
        except httpx.RequestError as exc:
            return {
                "allowed": False,
                "reason": "COST_SERVICE_UNREACHABLE",
                "message": f"Failed to reach Cost Service at {cost_service_url}: {exc}",
                "status_code": 503,
            }
