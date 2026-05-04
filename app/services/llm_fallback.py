"""
Shared helpers for LLM JSON calls with provider fallback (e.g. OpenAI -> Gemini).
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def parse_fallback_providers(raw: Optional[str]) -> List[str]:
    if not raw or not str(raw).strip():
        return ["gemini"]
    return [p.strip().lower() for p in str(raw).split(",") if p.strip()]


def provider_chain(primary: str, settings: Any) -> List[str]:
    """Ordered providers: primary first, then configured fallbacks that have API keys."""
    primary_l = (primary or "openai").lower()
    chain: List[str] = [primary_l]
    if not getattr(settings, "LLM_AUTO_FALLBACK", True):
        return chain
    for p in parse_fallback_providers(getattr(settings, "LLM_FALLBACK_PROVIDERS", "gemini")):
        if p in chain:
            continue
        if p == "gemini" and getattr(settings, "GEMINI_API_KEY", None):
            chain.append(p)
        elif p == "openai" and getattr(settings, "OPENAI_API_KEY", None):
            chain.append(p)
        elif p == "anthropic" and getattr(settings, "ANTHROPIC_API_KEY", None):
            chain.append(p)
    return chain


def _gemini_model():
    import google.generativeai as genai
    from app.config import settings

    api_key = getattr(settings, "GEMINI_API_KEY", None)
    if not api_key:
        raise ValueError("GEMINI_API_KEY not set")
    genai.configure(api_key=api_key)
    model_name = getattr(settings, "GEMINI_MODEL", "gemini-2.0-flash")
    return genai.GenerativeModel(model_name)


def gemini_generate_json(
    *,
    user_prompt: str,
    system_instruction: str = "",
    temperature: float = 0.1,
    max_output_tokens: int = 2048,
    response_schema: Optional[Dict[str, Any]] = None,
    response_mime_json: bool = False,
) -> Dict[str, Any]:
    """
    Call Gemini with JSON output. Uses structured output when schema is provided.
    If response_mime_json is True (and no schema), requests application/json only.
    """
    model = _gemini_model()
    generation_config: Dict[str, Any] = {
        "temperature": temperature,
        "max_output_tokens": max_output_tokens,
    }
    if response_schema:
        generation_config["response_mime_type"] = "application/json"
        generation_config["response_schema"] = response_schema
    elif response_mime_json:
        generation_config["response_mime_type"] = "application/json"

    parts = user_prompt
    if system_instruction:
        parts = f"{system_instruction.strip()}\n\n{user_prompt}"

    try:
        response = model.generate_content(parts, generation_config=generation_config)
    except Exception as e:
        if (response_schema or response_mime_json) and "response_mime_type" in generation_config:
            logger.warning("Gemini JSON mime/schema failed (%s), retrying as plain text", e)
            generation_config.pop("response_mime_type", None)
            generation_config.pop("response_schema", None)
            response = model.generate_content(parts, generation_config=generation_config)
        else:
            raise

    text = response.text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        json_match = re.search(r"\{.*\}", text, re.DOTALL)
        if json_match:
            return json.loads(json_match.group())
        raise


def gemini_variation_comparison_json(prompt: str) -> Dict[str, Any]:
    """Gemini call for plan variation comparison (same schema as VariationLLMComparisonService)."""
    json_schema: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "variation_index": {"type": "integer"},
                        "meets_requirement": {"type": "boolean"},
                        "reasoning": {"type": "string"},
                        "is_best_match": {"type": "boolean"},
                    },
                    "required": ["variation_index", "meets_requirement", "reasoning"],
                },
            },
            "best_match_index": {"type": "integer"},
            "overall_reasoning": {"type": "string"},
        },
        "required": ["matches", "best_match_index", "overall_reasoning"],
    }
    return gemini_generate_json(
        user_prompt=prompt,
        system_instruction=(
            "You are an expert health insurance analyst. "
            "Analyze variations carefully and return only valid JSON matching the schema."
        ),
        temperature=0.2,
        max_output_tokens=2000,
        response_schema=json_schema,
    )


def run_json_llm_chain(
    chain: List[str],
    executors: Dict[str, Callable[[], Dict[str, Any]]],
) -> Dict[str, Any]:
    """
    Try providers in order; first successful JSON dict wins.
    Raises the last exception if all fail.
    """
    last_exc: Optional[Exception] = None
    for prov in chain:
        fn = executors.get(prov)
        if not fn:
            continue
        try:
            return fn()
        except Exception as e:
            last_exc = e
            logger.warning("LLM provider %s failed: %s", prov, e)
            continue
    if last_exc:
        raise last_exc
    raise RuntimeError("No LLM providers in chain or none succeeded")
