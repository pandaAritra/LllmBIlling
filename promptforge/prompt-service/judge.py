"""
Judge-based evaluation module for PromptForge.
Evaluates prompt performance and handles rollback decisions.
"""
from typing import Any, Dict, List, Optional
import re
from versions import activate_version


def evaluate_response(
    response_text: str,
    expected_output: Optional[str] = None,
    must_contain: Optional[List[str]] = None,
    must_not_contain: Optional[List[str]] = None,
    min_length: Optional[int] = None,
    max_length: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Evaluates an LLM response against rule-based or golden set criteria.
    Returns a score between 0.0 and 1.0 and reasons for deductions.
    """
    reasons = []
    score = 1.0

    if min_length is not None and len(response_text) < min_length:
        score -= 0.3
        reasons.append(f"Response too short ({len(response_text)} < {min_length})")

    if max_length is not None and len(response_text) > max_length:
        score -= 0.3
        reasons.append(f"Response too long ({len(response_text)} > {max_length})")

    if must_contain:
        for kw in must_contain:
            if kw.lower() not in response_text.lower():
                score -= (0.4 / len(must_contain))
                reasons.append(f"Missing required keyword: '{kw}'")

    if must_not_contain:
        for kw in must_not_contain:
            if kw.lower() in response_text.lower():
                score -= (0.4 / len(must_not_contain))
                reasons.append(f"Contains forbidden keyword: '{kw}'")

    if expected_output:
        # Simple token-overlap similarity score
        expected_words = set(re.findall(r"\w+", expected_output.lower()))
        response_words = set(re.findall(r"\w+", response_text.lower()))
        if expected_words:
            overlap = len(expected_words.intersection(response_words)) / len(expected_words)
            if overlap < 0.5:
                score -= 0.3
                reasons.append(f"Low overlap with golden expected answer ({overlap:.2f} < 0.5)")

    final_score = max(0.0, min(1.0, round(score, 2)))
    passed = final_score >= 0.7

    return {
        "score": final_score,
        "passed": passed,
        "reasons": reasons,
    }


def rollback_if_below_threshold(
    prompt_name: str,
    current_version: str,
    target_rollback_version: str,
    evaluation_score: float,
    threshold: float = 0.7,
) -> Dict[str, Any]:
    """
    Executes a rollback to target_rollback_version if evaluation_score is below threshold.
    """
    if evaluation_score < threshold:
        updated = activate_version(prompt_name=prompt_name, version_id=target_rollback_version)
        return {
            "rolled_back": True,
            "prompt_name": prompt_name,
            "previous_version": current_version,
            "active_version": target_rollback_version,
            "reason": f"Evaluation score {evaluation_score} below threshold {threshold}",
            "details": updated,
        }
    return {
        "rolled_back": False,
        "prompt_name": prompt_name,
        "active_version": current_version,
        "reason": f"Evaluation score {evaluation_score} passed threshold {threshold}",
    }
