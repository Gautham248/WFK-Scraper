"""Thin LLM layer. Every call forces a tool call, so output is always structured."""
from __future__ import annotations

import os
from typing import Any, Protocol


class LLM(Protocol):
    def call(self, system: str, prompt: str, tool_name: str, schema: dict) -> dict: ...


class ClaudeLLM:
    def __init__(self, model: str | None = None, api_key: str | None = None, max_tokens: int = 4096):
        import anthropic
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set: needed for extract/observe/act/execute "
                               "(the Shopify and schema.org routes in scrape_stores.py don't need it)")
        self.client = anthropic.Anthropic(api_key=key)
        self.model = model or os.environ.get("WFK_MODEL", "claude-sonnet-5-5")
        self.max_tokens = max_tokens

    def call(self, system: str, prompt: str, tool_name: str, schema: dict) -> dict[str, Any]:
        msg = self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            tools=[{"name": tool_name, "description": f"Return the {tool_name} result.", "input_schema": schema}],
            tool_choice={"type": "tool", "name": tool_name},
            messages=[{"role": "user", "content": prompt}],
        )
        for block in msg.content:
            if block.type == "tool_use":
                return block.input
        raise RuntimeError("model returned no tool call")
