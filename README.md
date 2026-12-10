# wfk-scraper

A Stagehand-style scraper in Python. You describe *what* you want in plain language;
an LLM reads the page's meaning, so nothing breaks when class names, ids or layout change.

```python
async with Session("hn") as s:                 # persistent profile: cookies/logins survive runs
    sc = Scraper(s)                            # uses Claude (ANTHROPIC_API_KEY)
    await sc.goto("https://news.ycombinator.com")
    stories = await sc.extract("top 5 stories", Stories)      # -> pydantic model
    await sc.act("click the comments link of the #1 story")   # one action
    links   = await sc.observe("all pagination links")        # find candidates
    await sc.execute("search for X and open the results")     # multi-step agent
```

## Setup
```bash
pip install -r requirements.txt
playwright install chromium        # or use installed Chrome (default path /usr/bin/google-chrome)
export ANTHROPIC_API_KEY=...       # only for AI features (see below); WFK_MODEL=claude-haiku-5-5 is cheaper
python tests/test_offline.py       # no network/API needed
python examples/hacker_news.py
```

## Do I need an API key?
Not for Shopify stores or sites with schema.org product data: `scrape_stores.py` reads those directly.
You need `ANTHROPIC_API_KEY` for the AI parts: `extract` / `observe` / `act` / `execute`, the examples, and
`scrape_stores.py` on sites that publish no structured data (it tells you when).

## Scrape whole store catalogs
```bash
python scrape_stores.py https://rforrabbit.com/pages/affiliate-program https://zoey.in/pages/collab \
  https://masilo.in/pages/masilo-brand-ambassador https://share.google/fQVGSwxja6xvZAvlr https://share.google/9T1CyzGcayRmYo45x
```
Any page on a store works. Redirects (share.google) are followed. A **product URL**
(`/products/<handle>`, also under `/collections/...`) returns just that product, with every variant's price and
stock even when the page only shows one; add `--catalog` to pull the whole store instead. Any other page pulls the full catalog. For **Shopify** stores the full catalog
comes from `/products.json`: name, full description, every variant's price / compare-at price / stock / SKU,
images, tags, with no LLM and no DOM. Other sites use embedded schema.org product data (JSON-LD) when present, else LLM extraction. Output: `products.csv` + `products.json`.

## How it avoids depending on the DOM
| Step | What happens |
|---|---|
| `extract` | Page becomes readable text with links inlined; the LLM fills your pydantic schema. No selectors. |
| `act` / `observe` | Visible interactive elements are listed by meaning (role, label, text). The LLM picks one by number. |
| Cache | The chosen element is saved as **role + accessible name** (e.g. `button "Search"`), not a CSS path. Reruns skip the LLM. |
| Self-healing | If the cached element can't be found, the LLM re-resolves it and the cache updates. |

`tests/test_offline.py` rewrites a page's whole DOM (new tags, classes, nesting) and the cached
actions still work with zero LLM calls.

## Sessions and staying unblocked
- **Persistent profiles** (`Session("name")`): real Chrome, stable locale/timezone/viewport. Log in once
  with `headless=False` and the session is reused. Use one profile per account.
- **Per-domain pacing** with jitter, plus a cooldown when a domain pushes back.
- **Block detection** (403/429/503, Cloudflare/CAPTCHA pages). It backs off exponentially, or with
  `human_in_loop=True, headless=False` it pauses so you can clear the challenge yourself.
- **Retry-After** is honoured: after a 429/503 it never retries sooner than the site asked, and gives up on a
  site that asks for more than `max_retry_after` (15 min by default).
- **Crawl-delay** in robots.txt sets that site's minimum gap between requests.
- **Consistent browser**: defaults to `en-IN` / `Asia/Kolkata` to match where you browse from (change via
  `Session(locale=..., timezone_id=...)`). Store JSON is fetched from inside the open page, so it carries the same
  cookies, headers and Referer as the page visit.
- **Honeypots skipped**: links pushed off-page, transparent, or `aria-hidden` are never listed, read or clicked.
- **robots.txt** is respected by default (`respect_robots=False` to override for sites you're allowed to crawl).
- **Proxies**: `Session(proxy={"server": ...})`, sticky per profile.
- **Remote browsers**: `Session(cdp_url="wss://...")` connects to any CDP endpoint (your own fleet or Browserbase).
- **Identify yourself**: `user_agent_suffix="MyBot/1.0 (+mailto:you@x.com)"`. Sites are far more likely to allow known bots.

It deliberately doesn't solve CAPTCHAs or spoof fingerprints to get past a site that has chosen to block it.

## Roadmap
1. HTTP API + Docker browser pool (session create → CDP WebSocket URL), warm pool, live view via `Page.startScreencast`.
2. Session replay (rrweb) and network/console logs per session.
3. Cloudflare **Web Bot Auth** (signed agent requests) for verified-bot access on Cloudflare sites.
4. Chunked extraction for very long pages; cheaper model for `act`, stronger one for `execute`.
