"""
Shared LLM helper for the agents: one JSON-mode OpenAI call with input truncation.

Agents only use the LLM to classify, extract and draft text. Every decision that changes a case
is made by rules on top of the returned JSON.
"""
import json
from typing import Any, Dict, List, Optional

from app.config import settings

_client = None


class LLMUnavailable(RuntimeError):
    pass


def _get_client():
    global _client
    if _client is not None:
        return _client
    if not settings.OPENAI_API_KEY:
        raise LLMUnavailable("OPENAI_API_KEY not set")
    import httpx
    import openai

    _client = openai.OpenAI(api_key=settings.OPENAI_API_KEY, http_client=httpx.Client(timeout=120))
    return _client


def truncate(text: Optional[str], max_chars: int) -> str:
    text = text or ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n...[truncated]"


def complete_vision_json(
    system: str, user: str, images_png: List[bytes], temperature: float = 0.0, model: Optional[str] = None
) -> Dict[str, Any]:
    """Like complete_json but the model also sees images (scans / photos of documents)."""
    import base64

    client = _get_client()
    content: List[Dict[str, Any]] = [{"type": "text", "text": user}]
    for blob in images_png[:4]:
        encoded = base64.b64encode(blob).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}", "detail": "high"}})
    response = client.chat.completions.create(
        model=model or settings.OPENAI_MODEL,
        temperature=temperature,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": content}],
    )
    raw = response.choices[0].message.content or "{}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("LLM returned JSON that is not an object")
    return data


def complete_json(system: str, user: str, temperature: float = 0.0, model: Optional[str] = None) -> Dict[str, Any]:
    """Return the model's JSON object. Raises LLMUnavailable / ValueError so callers can route to review."""
    client = _get_client()
    response = client.chat.completions.create(
        model=model or settings.OPENAI_MODEL,
        temperature=temperature,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    content = response.choices[0].message.content or "{}"
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("LLM returned JSON that is not an object")
    usage = getattr(response, "usage", None)
    if usage is not None:
        data["_usage"] = {"prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens}
    return data
