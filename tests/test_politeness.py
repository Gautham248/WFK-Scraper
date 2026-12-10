"""Offline test of the politeness/consistency features: Retry-After, Crawl-delay,
Indian locale defaults, in-page JSON fetch (same browser, cookies, Referer),
honeypot filtering, and the missing-API-key message."""
import asyncio
import http.server
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wfk import BlockedError, Session  # noqa: E402
from wfk import snapshot  # noqa: E402
from wfk.session import retry_after_seconds  # noqa: E402
from wfk.shopify import fetch_product  # noqa: E402

PAGE = """<html><head><script>window.Shopify={currency:{active:'INR'}};</script></head><body>
<h1>Butterfly Diaper Bag</h1>
<a href="/real">Shop bags</a>
<a href="/trap1" style="position:absolute;left:-9999px">Secret deals</a>
<a href="/trap2" style="opacity:0">Free stuff</a>
<div aria-hidden="true"><a href="/trap3">Hidden offer</a></div>
<div style="opacity:0"><button>Ghost button</button></div>
<button>Add to cart</button></body></html>"""

PRODUCT_JS = ('{"title":"Butterfly Diaper Bag","handle":"bag","description":"Cotton.","vendor":"Zoey","type":"Bag",'
              '"tags":[],"variants":[{"title":"Default Title","price":195000,"compare_at_price":355000,'
              '"available":true}],"images":[]}')

seen = {}          # path -> list of request headers
hits = {}          # path -> count


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body="", ctype="text/html", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        p = self.path.split("?")[0]
        hits[p] = hits.get(p, 0) + 1
        seen.setdefault(p, []).append(dict(self.headers))
        if p == "/robots.txt":
            return self.send(200, "User-agent: *\nCrawl-delay: 3\n", "text/plain")
        if p == "/products/bag":
            return self.send(200, PAGE, headers=[("Set-Cookie", "visitor=abc123; Path=/")])
        if p == "/products/bag.js":
            if hits[p] == 1:  # first call rate-limited, asks for a 1s wait
                return self.send(429, "slow down", "text/plain", [("Retry-After", "1")])
            return self.send(200, PRODUCT_JS, "application/json")
        if p == "/busy":
            return self.send(429, "<html><title>Too many requests</title></html>", headers=[("Retry-After", "60")])
        self.send(404)


def main():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    host = f"127.0.0.1:{srv.server_port}"

    # Retry-After parsing
    assert retry_after_seconds("120") == 120
    assert retry_after_seconds(None) is None and retry_after_seconds("soon") is None
    future = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 30))
    assert 25 <= retry_after_seconds(future) <= 31
    print("Retry-After parsing: ok")

    async def run():
        async with Session("polite", profiles_dir="/tmp/wfk_polite_profiles", min_delay=0.1,
                           retries=2, max_retry_after=5) as s:
            await s.goto(f"{base}/products/bag")

            # Crawl-delay from robots.txt raises this domain's gap to 3s
            assert s.pacer._domain_delay.get(host) == 3.0, s.pacer._domain_delay
            print("Crawl-delay honoured: ok (3s gap for this site)")

            # Browser environment matches India
            lang, tz = await s.page.evaluate("[navigator.language, Intl.DateTimeFormat().resolvedOptions().timeZone]")
            assert lang == "en-IN" and tz in ("Asia/Kolkata", "Asia/Calcutta"), (lang, tz)
            print(f"Locale/timezone: {lang}, {tz}: ok")

            # Honeypots are invisible to the scraper
            names = [e["name"] for e in await snapshot.elements(s.page)]
            assert names == ["Shop bags", "Add to cart"], names
            txt = await snapshot.text(s.page)
            assert "Shop bags" in txt and not any(w in txt for w in ("Secret deals", "Free stuff", "Hidden offer"))
            print("Honeypot links skipped:", names)

            # Product JSON fetched from inside the page, 429 + Retry-After waited out
            t0 = time.monotonic()
            prod = await fetch_product(s, f"{base}/products/bag")
            waited = time.monotonic() - t0
            assert prod.price == 1950.0 and prod.compare_at_price == 3550.0 and prod.currency == "INR"
            assert hits["/products/bag.js"] == 2 and waited >= 1.0, (hits, waited)
            h = seen["/products/bag.js"][-1]
            assert h.get("Referer") == f"{base}/products/bag", h
            assert "visitor=abc123" in h.get("Cookie", ""), h
            print(f"In-page fetch: same cookies + Referer; waited {waited:.1f}s for Retry-After: ok")

            # A site asking for a longer wait than we accept -> give up on it right away
            t0 = time.monotonic()
            try:
                await s.goto(f"{base}/busy")
                raise AssertionError("expected BlockedError")
            except BlockedError as e:
                assert "asked us to wait 60s" in str(e) and time.monotonic() - t0 < 15, e
                print("Long Retry-After -> stop:", e)

    asyncio.run(run())

    # Missing API key gives a clear message
    os.environ.pop("ANTHROPIC_API_KEY", None)
    from wfk.llm import ClaudeLLM
    try:
        ClaudeLLM()
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "ANTHROPIC_API_KEY" in str(e)
        print("No API key message: ok")

    srv.shutdown()
    print("ALL OK")


main()
