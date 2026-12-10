"""DOM-independent scraping: extract / observe / act / execute.

Nothing here hard-codes a CSS selector. The LLM reads the page's meaning, picks
elements by what they *are* ("the search box", "the comments link"), and we
cache what it chose as a semantic locator (ARIA role + accessible name). Next run
uses the cache (fast, no LLM call). If the page changed and the cached locator no
longer resolves, we ask the LLM again and update the cache: self-healing.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Literal, TypeVar
from urllib.parse import urlparse

from pydantic import BaseModel

from . import snapshot
from .llm import LLM, ClaudeLLM
from .session import Session

T = TypeVar("T", bound=BaseModel)

SYSTEM = (
    "You operate a web browser for a data-extraction program. You see the page as text "
    "and as a numbered list of interactive elements. Be literal and precise; never invent data "
    "that is not on the page. If something is missing, use null/empty values."
)

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "element_id": {"type": "string", "description": "id from the element list, without '#'"},
        "method": {"type": "string", "enum": ["click", "fill", "select", "press", "check"]},
        "value": {"type": "string", "description": "text to type, option to select, or key to press (e.g. Enter)"},
        "description": {"type": "string", "description": "short description of the element"},
    },
    "required": ["element_id", "method", "description"],
}

OBSERVE_SCHEMA = {
    "type": "object",
    "properties": {"actions": {"type": "array", "items": ACTION_SCHEMA}},
    "required": ["actions"],
}

STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string", "description": "one sentence: what you see and what to do next"},
        "action": {"type": "string", "enum": ["click", "fill", "select", "press", "check", "scroll", "goto", "wait", "done"]},
        "element_id": {"type": "string"},
        "value": {"type": "string", "description": "text, key, URL (goto), or 'up'/'down' (scroll)"},
        "result": {"type": "string", "description": "when action=done: a short summary of the outcome"},
    },
    "required": ["thought", "action"],
}


class Action(BaseModel):
    element_id: str
    method: Literal["click", "fill", "select", "press", "check"]
    value: str | None = None
    description: str = ""


class Scraper:
    def __init__(self, session: Session, llm: LLM | None = None, cache_path: str | Path = ".wfk/action_cache.json"):
        self.s = session
        self.llm = llm or ClaudeLLM()
        self.cache_path = Path(cache_path)
        self.cache: dict = json.loads(self.cache_path.read_text()) if self.cache_path.exists() else {}
        self.log: list[str] = []

    @property
    def page(self):
        return self.s.page

    async def goto(self, url: str):
        return await self.s.goto(url)

    async def _ask(self, prompt: str, tool: str, schema: dict) -> dict:
        return await asyncio.to_thread(self.llm.call, SYSTEM, prompt, tool, schema)

    # ---------- extract ----------
    async def extract(self, instruction: str, schema: type[T], *, max_chars: int = 80_000) -> T:
        """Pull structured data out of the current page. No selectors involved."""
        body = await snapshot.text(self.page, max_chars)
        prompt = f"URL: {self.page.url}\n\nPAGE TEXT:\n{body}\n\nTASK: {instruction}"
        data = await self._ask(prompt, "extraction", schema.model_json_schema())
        return schema.model_validate(data)

    # ---------- observe ----------
    async def observe(self, instruction: str) -> list[Action]:
        """List the elements/actions on the page that match an instruction."""
        els = await snapshot.elements(self.page)
        prompt = (f"URL: {self.page.url}\n\nINTERACTIVE ELEMENTS:\n{snapshot.format_elements(els)}\n\n"
                  f"Find the elements matching: {instruction}\nReturn best match first.")
        out = await self._ask(prompt, "observation", OBSERVE_SCHEMA)
        return [Action.model_validate(a) for a in out.get("actions", [])]

    # ---------- act ----------
    async def act(self, instruction: str | Action, *, use_cache: bool = True) -> str:
        """Do one thing on the page, described in plain language."""
        if isinstance(instruction, Action):
            els = await snapshot.elements(self.page)
            return await self._perform_by_id(instruction, els, cache_key=None)

        key = self._cache_key(instruction)
        if use_cache and key in self.cache:
            entry = self.cache[key]
            if await self._perform_semantic(entry):
                self._note(f"act (cached) {instruction!r}")
                return "cached"
            self._note(f"cache miss, re-resolving {instruction!r} (page changed?)")

        els = await snapshot.elements(self.page)
        prompt = (f"URL: {self.page.url}\n\nINTERACTIVE ELEMENTS:\n{snapshot.format_elements(els)}\n\n"
                  f"Perform this instruction: {instruction}")
        action = Action.model_validate(await self._ask(prompt, "action", ACTION_SCHEMA))
        return await self._perform_by_id(action, els, cache_key=key)

    # ---------- execute (multi-step agent) ----------
    async def execute(self, task: str, *, max_steps: int = 30) -> str:
        """Let the model drive for several steps toward a high-level goal."""
        history: list[str] = []
        for step in range(max_steps):
            els = await snapshot.elements(self.page, 250)
            body = await snapshot.text(self.page, 12_000)
            prompt = (
                f"GOAL: {task}\n\nURL: {self.page.url}\n\nSTEPS SO FAR:\n" + ("\n".join(history[-15:]) or "(none)") +
                f"\n\nPAGE TEXT (truncated):\n{body}\n\nINTERACTIVE ELEMENTS:\n{snapshot.format_elements(els)}\n\n"
                "Choose the single next action. Use action=done when the goal is reached."
            )
            step_out = await self._ask(prompt, "next_step", STEP_SCHEMA)
            a = step_out["action"]
            history.append(f"{step + 1}. {step_out.get('thought', '')} -> {a} {step_out.get('element_id', '')} {step_out.get('value', '')}".strip())
            self._note(history[-1])
            if a == "done":
                return step_out.get("result", "done")
            try:
                if a == "scroll":
                    await self.page.mouse.wheel(0, -700 if step_out.get("value") == "up" else 700)
                elif a == "goto":
                    await self.s.goto(step_out["value"])
                elif a == "wait":
                    await self.page.wait_for_timeout(2000)
                else:
                    act = Action(element_id=step_out.get("element_id", ""), method=a, value=step_out.get("value"))
                    await self._perform_by_id(act, els, cache_key=None)
            except Exception as e:  # feed errors back so the model can recover
                history.append(f"   ! error: {str(e)[:200]}")
            await self.s.settle(800)
        return "max steps reached"

    # ---------- internals ----------
    async def _perform_by_id(self, action: Action, els: list[dict], cache_key: str | None) -> str:
        el = next((e for e in els if e["id"] == action.element_id), None)
        if el is None:
            raise ValueError(f"model chose unknown element #{action.element_id}")
        loc = self.page.locator(f'[data-wfk-id="{action.element_id}"]').first
        await self._do(loc, action.method, action.value)
        role = snapshot.semantic_role(el)
        if cache_key and role and el["name"]:
            self.cache[cache_key] = {"role": role, "name": el["name"], "method": action.method, "value": action.value}
            self._save_cache()
        self._note(f"act #{el['id']} {action.method} {el['name']!r}")
        await self.s.settle(800)
        return el["name"]

    async def _perform_semantic(self, entry: dict) -> bool:
        loc = self.page.get_by_role(entry["role"], name=entry["name"], exact=True)
        try:
            if await loc.count() != 1:
                loc = self.page.get_by_role(entry["role"], name=entry["name"])
                if await loc.count() != 1:
                    return False
            await self._do(loc, entry["method"], entry.get("value"), timeout=4000)
            await self.s.settle(800)
            return True
        except Exception:
            return False

    async def _do(self, loc, method: str, value: str | None, timeout: int = 10_000):
        await loc.scroll_into_view_if_needed(timeout=timeout)
        if method == "click":
            await loc.click(timeout=timeout)
        elif method == "fill":
            await loc.fill("", timeout=timeout)
            await loc.press_sequentially(value or "", delay=40)
        elif method == "select":
            await loc.select_option(label=value, timeout=timeout)
        elif method == "press":
            await loc.press(value or "Enter", timeout=timeout)
        elif method == "check":
            await loc.check(timeout=timeout)

    def _cache_key(self, instruction: str) -> str:
        u = urlparse(self.page.url)
        path = re.sub(r"\d+", "{n}", u.path)  # /item/123 and /item/456 share a template
        raw = f"{u.netloc}{path}|{instruction.strip().lower()}"
        return hashlib.sha1(raw.encode()).hexdigest()[:16]

    def _save_cache(self):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, indent=2))

    def _note(self, msg: str):
        self.log.append(msg)
        print(f"[wfk] {msg}")
