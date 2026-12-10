"""Offline test: local pages + a stub LLM. Checks snapshotting, act/caching,
self-healing across a DOM rewrite, extraction, and block detection."""
import asyncio
import http.server
import re
import shutil
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pydantic import BaseModel  # noqa: E402

from wfk import BlockedError, Scraper, Session  # noqa: E402

V1 = """<html><body><h1>Shop</h1>
<div class="nav"><input id="q" placeholder="Search products"><button class="btn-x91">Search</button></div>
<ul><li>Red Mug - $12</li><li>Blue Mug - $14</li></ul></body></html>"""

# Same meaning, totally different DOM: new classes, nesting, tags, ids.
V2 = """<html><body><main><section><div><div class="zz_k3"><label>Search products <input name="term"></label>
<span role="button" tabindex="0" class="q7f">Search</span></div></div></section>
<table><tr><td>Red Mug</td><td>$12</td></tr><tr><td>Blue Mug</td><td>$14</td></tr></table></main></body></html>"""

CHALLENGE = "<html><head><title>Just a moment...</title></head><body>checking your browser</body></html>"


class StubLLM:
    """Pretends to be the model: picks elements by matching words in their name."""
    calls = 0

    def call(self, system, prompt, tool, schema):
        StubLLM.calls += 1
        if tool == "action":
            want = re.search(r"Perform this instruction: (.*)", prompt).group(1).lower()
            lines = prompt.split("INTERACTIVE ELEMENTS:\n")[1].split("\n\n")[0].splitlines()
            target = "search products" if "type" in want else "search"
            for ln in lines:
                eid, kind, name = re.match(r"#(\d+) (\S+) '([^']*)'", ln).groups()
                is_input = "input" in kind or "textbox" in kind
                if "type" in want and is_input and target in name.lower():
                    return {"element_id": eid, "method": "fill", "value": "mug", "description": name}
                if "type" not in want and not is_input and name.lower() == "search":
                    return {"element_id": eid, "method": "click", "description": name}
            raise AssertionError("stub could not find element:\n" + "\n".join(lines))
        if tool == "extraction":
            items = re.findall(r"(Red|Blue) Mug\W+\$(\d+)", prompt)
            return {"items": [{"name": f"{c} Mug", "price": float(p)} for c, p in items]}
        raise AssertionError(tool)


class Item(BaseModel):
    name: str
    price: float


class Items(BaseModel):
    items: list[Item]


def serve(root: Path):
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(root), **k)  # noqa: E731
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


async def main():
    root = Path("/tmp/wfk_site")
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir()
    (root / "shop.html").write_text(V1)
    (root / "challenge.html").write_text(CHALLENGE)
    shutil.rmtree(".wfk", ignore_errors=True)
    srv = serve(root)
    base = f"http://127.0.0.1:{srv.server_port}"

    async with Session("test", min_delay=0.1, retries=1) as s:
        sc = Scraper(s, llm=StubLLM())
        await sc.goto(f"{base}/shop.html")
        await sc.act("type mug into the search box")
        await sc.act("click the search button")
        assert StubLLM.calls == 2
        data = await sc.extract("list products with prices", Items)
        assert [i.name for i in data.items] == ["Red Mug", "Blue Mug"], data
        print("v1 extract:", data)

        # Run again on v1: cache should handle both actions with zero LLM calls.
        await sc.goto(f"{base}/shop.html")
        before = StubLLM.calls
        await sc.act("type mug into the search box")
        await sc.act("click the search button")
        assert StubLLM.calls == before, "expected cached actions"
        print("v1 rerun: 0 LLM calls (cache hit)")

        # DOM rewritten. Semantic cache (role+name) should still resolve it.
        (root / "shop.html").write_text(V2)
        await sc.goto(f"{base}/shop.html")
        before = StubLLM.calls
        await sc.act("type mug into the search box")
        await sc.act("click the search button")
        print(f"v2 (new DOM): {StubLLM.calls - before} LLM calls needed")
        val = await s.page.locator("input[name=term]").input_value()
        assert val == "mug", val
        data = await sc.extract("list products with prices", Items)
        assert len(data.items) == 2, data
        print("v2 extract:", data)

        try:
            await s.goto(f"{base}/challenge.html")
            raise AssertionError("challenge not detected")
        except BlockedError as e:
            print("block detected:", e)

    srv.shutdown()
    print("ALL OK")


asyncio.run(main())
