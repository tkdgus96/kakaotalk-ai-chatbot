"""Token usage of every chat-model call, recorded by one callback.

`llm_factory.make_chat_model` attaches `LLMUsageCallback` to each model it
builds, so a call is recorded no matter where it happens (tools, summaries,
persona refresh...). Before this, 9 modules called models without recording
anything and the rest recorded the configured model name, not the model that
actually answered (wrong after a fallback).

What gets recorded:
- model: the name the API answered with (`response_metadata["model_name"]`),
  prefixed with `compat:`/`local:` for OpenAI-compatible servers so pricing
  can tell them apart.
- kind: `usage_kind` from the call's config metadata, else the model's role
  (`chat`, `light`, `fact`). Set it where the report should show a separate
  line: `llm.ainvoke(msgs, config={"metadata": {"usage_kind": "summary"}})`.
- room/sender: `usage_room`/`usage_sender` metadata, else the current
  requester (`usage_service.set_requester`, set per chat turn).

No app imports at module level: llm_factory imports this, and usage_service
imports app.dependencies, which imports llm_factory.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler


class LLMUsageCallback(AsyncCallbackHandler):
    # Run on the caller's task so the requester ContextVar is visible.
    run_inline = True

    def __init__(self, model_label: str, prefix: str = ""):
        super().__init__()
        self.model_label = model_label
        self.prefix = prefix
        self._meta: dict[UUID, dict] = {}

    async def on_chat_model_start(self, serialized: dict, messages: list, *, run_id: UUID,
                                  metadata: dict | None = None, **kwargs: Any) -> None:
        self._meta[run_id] = dict(metadata or {})

    async def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._meta.pop(run_id, None)

    async def on_llm_end(self, response, *, run_id: UUID, **kwargs: Any) -> None:
        meta = self._meta.pop(run_id, {})
        for generations in response.generations:
            for gen in generations:
                msg = getattr(gen, "message", None)
                if msg is not None:
                    await self._record(msg, meta)

    async def _record(self, msg, meta: dict) -> None:
        try:
            from app.services.usage_service import current_requester, record_message_usage

            answered = (getattr(msg, "response_metadata", None) or {}).get("model_name")
            model = self.prefix + answered if answered else self.model_label
            kind = meta.get("usage_kind") or meta.get("usage_role") or "llm"
            room, sender = meta.get("usage_room"), meta.get("usage_sender")
            if room is None and sender is None:
                room, sender = current_requester()
            await asyncio.to_thread(record_message_usage, msg, kind, model, room, sender)
        except Exception:
            pass  # usage tracking must never break a reply
