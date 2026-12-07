"""Provider-agnostic chat model construction.

Model specs are `"<model>"` (uses `LLM_PROVIDER`, default openai) or
`"<provider>:<model>"` (e.g. `anthropic:claude-sonnet-4-5`,
`google_genai:gemini-2.5-flash`). OpenAI models are built with `ChatOpenAI`
directly so behaviour is unchanged; other providers go through LangChain's
`init_chat_model`, which needs the matching integration package installed
(`langchain-anthropic`, `langchain-google-genai`, ...).

`compat:<model>` talks to any OpenAI-compatible server at `OPENAI_COMPAT_BASE_URL`
(OpenRouter, LM Studio, Ollama, vLLM), e.g. `compat:qwen/qwen3.6-35b-a3b`. It is
how open-weight models are compared with the golden set and how a local server
would be used.

Nothing here enables a paid non-OpenAI provider by itself: the defaults stay
on OpenAI and a second provider is only used if `CHAT_MODEL` /
`LLM_FALLBACK_MODEL` explicitly name one.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from langchain_core.language_models import BaseChatModel

from app.config import settings

_OPENAI_ALIASES = {"openai", "oai"}
_COMPAT_ALIASES = {"compat", "openai_compat", "local"}
# OpenAI reasoning models. In /v1/chat/completions GPT-6 refuses function tools
# together with reasoning, so these get settings.llm_reasoning_effort ("none").
_REASONING_MODEL = re.compile(r"^(gpt-5|gpt-6|o\d)")


def parse_model_spec(spec: str, default_provider: str | None = None) -> tuple[str, str]:
    """`"anthropic:claude-x"` -> ("anthropic", "claude-x"); `"gpt-4o"` -> (provider, "gpt-4o")."""
    spec = (spec or "").strip()
    provider = (default_provider or settings.llm_provider or "openai").strip().lower()
    if ":" in spec:
        head, tail = spec.split(":", 1)
        if head and tail and " " not in head and "/" not in head:
            return head.strip().lower(), tail.strip()
    return provider, spec


def model_name(spec: str) -> str:
    """Bare model name (no provider prefix) for pricing tables and logs."""
    return parse_model_spec(spec)[1]


# --- What a model supports. Keep every model-family rule here, not at call sites.

# Explicit prompt-cache breakpoints exist only on OpenAI GPT-5.6 and later; gpt-4o
# and gpt-4o-mini answer 400 "prompt_cache_breakpoint is not supported on this model".
# The same models bill prompt tokens written to the cache at 1.25x.
_CACHE_GEN_MODEL = re.compile(r"^(gpt-5\.([6-9]|\d\d)|gpt-([6-9]|\d\d))")
_LOCAL_HOST = re.compile(r"^https?://(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|[^/:]+\.local\b|100\.)")


def supports_cache_breakpoint(spec: str) -> bool:
    provider, model = parse_model_spec(spec)
    return provider in _OPENAI_ALIASES and bool(_CACHE_GEN_MODEL.match(model))


def bills_cache_writes(model: str) -> bool:
    """`model` as recorded in llm_usage (bare OpenAI name, or compat:/local: prefixed)."""
    return bool(_CACHE_GEN_MODEL.match(model or ""))


def compat_prefix() -> str:
    """Usage-record prefix for compat models: `local:` (no charge) on a LAN/localhost
    server, `compat:` for hosted ones such as OpenRouter."""
    return "local:" if _LOCAL_HOST.match(settings.openai_compat_base_url or "") else "compat:"


@lru_cache(maxsize=1)
def _encoder():
    try:
        import tiktoken

        return tiktoken.get_encoding("o200k_base")
    except Exception:
        return None


def count_tokens(text: str) -> int:
    """Token count with the GPT-4o/GPT-6 tokenizer. Without tiktoken (or its BPE file),
    roughly one token per Korean character, a little less for mixed text."""
    if not text:
        return 0
    enc = _encoder()
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    return int(len(text) * 0.8)


def text_of(message_or_content: Any) -> str:
    """Reply text of a model message. OpenAI returns a string; Anthropic, Gemini and
    the Responses API may return a list of content blocks, and `str()` on that list
    would send "[{'type': 'text', ...}]" to the chat room."""
    content = getattr(message_or_content, "content", message_or_content)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in ("text", "output_text"):
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return "" if content is None else str(content)


def make_chat_model(spec: str, role: str = "chat", **kwargs: Any) -> BaseChatModel:
    """`role` labels usage records (chat/light/fact) when the call sets no usage_kind."""
    from app.llm_usage import LLMUsageCallback

    provider, model = parse_model_spec(spec)
    kwargs.setdefault("metadata", {})["usage_role"] = role
    if provider in _OPENAI_ALIASES | _COMPAT_ALIASES:
        # A stuck server must not hold a chat turn forever (default: no timeout).
        kwargs.setdefault("timeout", settings.llm_timeout_seconds)
        kwargs.setdefault("max_retries", 2)
    if provider in _OPENAI_ALIASES:
        from langchain_openai import ChatOpenAI

        if _REASONING_MODEL.match(model) and settings.llm_reasoning_effort:
            kwargs.setdefault("reasoning_effort", settings.llm_reasoning_effort)
            if kwargs["reasoning_effort"] != "none":
                kwargs.pop("temperature", None)  # only accepted with reasoning off
        kwargs.setdefault("callbacks", [LLMUsageCallback(model)])
        return ChatOpenAI(model=model, api_key=settings.openai_api_key, **kwargs)
    if provider in _COMPAT_ALIASES:
        from langchain_openai import ChatOpenAI

        if not settings.openai_compat_base_url:
            raise RuntimeError(f"'{spec}' needs OPENAI_COMPAT_BASE_URL (e.g. http://localhost:1234/v1)")
        prefix = compat_prefix()
        kwargs.setdefault("callbacks", [LLMUsageCallback(prefix + model, prefix=prefix)])
        # Local servers accept any key; ChatOpenAI just needs a non-empty one.
        return ChatOpenAI(model=model, base_url=settings.openai_compat_base_url,
                          api_key=settings.openai_compat_api_key or "local", **kwargs)
    kwargs.setdefault("callbacks", [LLMUsageCallback(model)])
    try:
        from langchain.chat_models import init_chat_model
    except ImportError as e:  # pragma: no cover - langchain is a hard dependency
        raise RuntimeError("langchain is required for non-OpenAI providers") from e
    try:
        return init_chat_model(model, model_provider=provider, **kwargs)
    except ImportError as e:
        raise RuntimeError(
            f"LLM provider '{provider}' needs its LangChain integration package installed "
            f"(e.g. pip install langchain-{provider.replace('_', '-')}): {e}"
        ) from e


def with_fallback(primary, fallback):
    """`primary` with `fallback` tried on error; passthrough when no fallback."""
    if fallback is None:
        return primary
    return primary.with_fallbacks([fallback])
