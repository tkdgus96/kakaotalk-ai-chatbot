"""Grounded web answer via the OpenAI Responses API `web_search` tool.

OpenAI runs the search server-side and returns an answer with inline source
citations — Google-grade recency + citations, far more accurate than scraping
SEO'd preview articles. Used as the primary implementation behind web_search.
"""

from __future__ import annotations

from openai import AsyncOpenAI

from app.config import settings
from app.dependencies import logger
from app.llm_factory import _REASONING_MODEL

# Reasoning models spend part of max_output_tokens on reasoning, so they get a
# larger budget than the 700 tokens a plain model needs for the answer.
PLAIN_MAX_OUTPUT = 700
REASONING_MAX_OUTPUT = 1600


def _request_options(model: str) -> dict:
    if _REASONING_MODEL.match(model) and settings.web_search_reasoning_effort:
        return {"reasoning": {"effort": settings.web_search_reasoning_effort},
                "max_output_tokens": REASONING_MAX_OUTPUT}
    return {"max_output_tokens": PLAIN_MAX_OUTPUT}


def _record(resp, model: str) -> None:
    """Tokens (search results are input tokens) plus the per-call search fee."""
    from app.services.usage_service import WEB_SEARCH_CALL_COST, record_usage

    usage = getattr(resp, "usage", None)
    details = getattr(usage, "input_tokens_details", None)
    calls = sum(1 for o in (getattr(resp, "output", None) or [])
                if getattr(o, "type", "") == "web_search_call")
    record_usage(
        "web_search", model,
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
        cached_tokens=int(getattr(details, "cached_tokens", 0) or 0),
        extra_usd=calls * WEB_SEARCH_CALL_COST,
    )


async def grounded_web_answer(query: str) -> str | None:
    """Return a cited answer string, or None if unavailable/failed."""
    if not (settings.enable_grounded_search and settings.openai_api_key):
        return None
    try:
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        model = settings.web_search_model
        resp = await client.responses.create(
            model=model,
            tools=[{"type": "web_search"}],
            input=(
                "다음 질문에 웹 검색으로 사실을 확인해 정확히 답해. 기사 작성 시점과 현재 시각을 "
                "대조해 옛 정보를 최신처럼 말하지 말고, 핵심을 간결히. 출처 링크를 본문에 포함해.\n\n"
                f"질문: {query}"
            ),
            **_request_options(model),
        )
        try:
            _record(resp, model)  # billed even when the answer comes back empty
        except Exception:
            pass
        text = (getattr(resp, "output_text", None) or "").strip()
        return text or None
    except Exception as e:
        logger.warning("grounded web search failed: %s", e)
        return None
