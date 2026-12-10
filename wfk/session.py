"""Browser sessions: persistent profiles, per-domain pacing, block detection.

Design choice: we look like a normal, consistent browser (real Chrome, persistent
profile, stable locale/timezone, human-ish pacing) and we *back off* when a site
pushes back, rather than trying to defeat its defenses. That is what keeps a
scraper unblocked in the long run.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

from playwright.async_api import Page, Response, async_playwright


class BlockedError(RuntimeError):
    """The site kept refusing us after all retries."""


class RobotsDisallowed(RuntimeError):
    pass


CHALLENGE_MARKERS = (
    "cf-chl", "challenge-platform", "just a moment...", "attention required",
    "g-recaptcha", "hcaptcha.com", "challenges.cloudflare.com/turnstile",
    "are you a robot", "unusual traffic", "access denied", "px-captcha",
)


@dataclass
class DomainPacer:
    """Keeps a polite, jittered gap between hits to the same domain,
    and a longer cooldown after a domain blocks us."""
    min_delay: float = 2.0
    jitter: float = 1.5
    _last: dict[str, float] = field(default_factory=dict)
    _cooldown_until: dict[str, float] = field(default_factory=dict)
    _domain_delay: dict[str, float] = field(default_factory=dict)  # e.g. robots.txt Crawl-delay

    def set_delay(self, domain: str, seconds: float) -> None:
        self._domain_delay[domain] = max(seconds, self.min_delay)

    async def wait(self, domain: str) -> None:
        now = time.monotonic()
        gap = self._domain_delay.get(domain, self.min_delay)
        ready = max(
            self._last.get(domain, 0) + gap + random.uniform(0, self.jitter),
            self._cooldown_until.get(domain, 0),
        )
        if ready > now:
            await asyncio.sleep(ready - now)
        self._last[domain] = time.monotonic()

    def cool_down(self, domain: str, seconds: float) -> None:
        self._cooldown_until[domain] = time.monotonic() + seconds


def retry_after_seconds(value: str | None, cap: float = 3600) -> float | None:
    """Parse a Retry-After header (seconds, or an HTTP date). None if absent/unparseable."""
    if not value:
        return None
    value = value.strip()
    try:
        secs = float(value)
    except ValueError:
        try:
            secs = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    return min(max(secs, 0.0), cap)


async def detect_block(page: Page, resp: Response | None) -> str | None:
    """Return a reason string if the page looks like a block/challenge."""
    if resp is not None and resp.status in (403, 429, 503):
        reason = f"http {resp.status}"
    else:
        reason = None
    try:
        title = (await page.title()).lower()
        html = (await page.content())[:200_000].lower()
    except Exception:
        return reason
    for m in CHALLENGE_MARKERS:
        if m in title or m in html:
            # a 200 page that merely *mentions* recaptcha is common; require a
            # small page or a challenge title to call it a block
            if m in title or len(html) < 60_000 or reason:
                return reason or f"challenge marker: {m}"
    return reason


class Session:
    """One browser session bound to a named, persistent profile.

    Cookies, localStorage and logins survive between runs, so you log in once
    (by hand, headful) and reuse it. Use one profile per identity/account.

        async with Session("hn", headless=False) as s:
            page = await s.goto("https://news.ycombinator.com")
    """

    def __init__(
        self,
        profile: str = "default",
        *,
        profiles_dir: str | Path = ".wfk/profiles",
        headless: bool = True,
        proxy: dict | None = None,          # {"server": "http://host:port", "username":..., "password":...}
        cdp_url: str | None = None,         # connect to a remote browser (your pool, Browserbase, etc.)
        chrome_path: str | None = "/usr/bin/google-chrome",
        locale: str = "en-IN",                # match where you browse from (India)
        timezone_id: str = "Asia/Kolkata",
        min_delay: float = 2.0,
        respect_robots: bool = True,
        human_in_loop: bool = False,        # on a challenge, wait for a human to clear it (headful)
        retries: int = 3,
        max_retry_after: float = 900,      # if a site asks us to wait longer than this, give up on it
        user_agent_suffix: str | None = None,  # e.g. "WFKBot/0.1 (+mailto:you@example.com)" to identify yourself
    ):
        self.profile_dir = Path(profiles_dir) / profile
        self.headless = headless
        self.proxy = proxy
        self.cdp_url = cdp_url
        self.chrome_path = chrome_path if chrome_path and Path(chrome_path).exists() else None
        self.locale, self.timezone_id = locale, timezone_id
        self.pacer = DomainPacer(min_delay=min_delay)
        self.respect_robots = respect_robots
        self.human_in_loop = human_in_loop
        self.retries = retries
        self.max_retry_after = max_retry_after
        self.user_agent_suffix = user_agent_suffix
        self._robots: dict[str, RobotFileParser | None] = {}
        self.page: Page | None = None

    async def __aenter__(self) -> "Session":
        self._pw = await async_playwright().start()
        if self.cdp_url:
            self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url)
            self.context = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
        else:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.context = await self._pw.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=self.headless,
                executable_path=self.chrome_path,
                proxy=self.proxy,
                locale=self.locale,
                timezone_id=self.timezone_id,
                viewport={"width": 1366, "height": 850},
                args=["--disable-dev-shm-usage"],
            )
        if self.user_agent_suffix:
            ua = await self._default_ua()
            await self.context.set_extra_http_headers({"User-Agent": f"{ua} {self.user_agent_suffix}"})
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await self.context.close()
        finally:
            await self._pw.stop()

    async def _default_ua(self) -> str:
        p = await self.context.new_page()
        ua = await p.evaluate("navigator.userAgent")
        await p.close()
        return ua

    async def _allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        u = urlparse(url)
        if u.scheme not in ("http", "https"):
            return True
        base = f"{u.scheme}://{u.netloc}"
        if base not in self._robots:
            rp = None
            try:
                r = await self.context.request.get(base + "/robots.txt", timeout=10_000)
                if r.ok:
                    rp = RobotFileParser()
                    rp.parse((await r.text()).splitlines())
                    delay = rp.crawl_delay("*")
                    if delay:
                        self.pacer.set_delay(u.netloc, float(delay))
            except Exception:
                pass
            self._robots[base] = rp
        rp = self._robots[base]
        return rp is None or rp.can_fetch("*", url)

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded") -> Page:
        assert self.page is not None, "use `async with Session(...)`"
        if not await self._allowed(url):
            raise RobotsDisallowed(url)
        domain = urlparse(url).netloc or "local"
        last_reason = None
        for attempt in range(self.retries):
            await self.pacer.wait(domain)
            resp = await self.page.goto(url, wait_until=wait_until, timeout=45_000)
            await self.settle()
            reason = await detect_block(self.page, resp)
            if not reason:
                return self.page
            last_reason = reason
            if self.human_in_loop and not self.headless:
                print(f"[wfk] blocked on {domain} ({reason}). Clear it in the browser window; waiting up to 5 min...")
                if await self._wait_until_clear(300):
                    return self.page
            backoff = 10 * (2 ** attempt) + random.uniform(0, 5)
            asked = retry_after_seconds(resp.headers.get("retry-after") if resp else None)
            if asked is not None:
                if asked > self.max_retry_after:
                    self.pacer.cool_down(domain, asked)
                    raise BlockedError(f"{url}: {reason}; site asked us to wait {asked:.0f}s")
                backoff = max(backoff, asked)  # never come back sooner than the site asked
            print(f"[wfk] {domain}: {reason}; backing off {backoff:.0f}s (attempt {attempt + 1}/{self.retries})")
            self.pacer.cool_down(domain, backoff)
        self.pacer.cool_down(domain, 600)
        raise BlockedError(f"{url}: {last_reason}")

    async def fetch_json(self, url: str, *, timeout_ms: int = 30_000) -> tuple[int, dict | None, str | None]:
        """GET a JSON URL from inside the open page, so it goes through the same Chrome,
        cookies, headers and Referer as a normal visit. Falls back to Playwright's
        request client for cross-origin URLs. Returns (status, json or None, retry_after)."""
        domain = urlparse(url).netloc
        await self.pacer.wait(domain)
        same_origin = urlparse(self.page.url).netloc == domain
        if same_origin:
            try:
                res = await self.page.evaluate(
                    """async ([url, ms]) => {
                        const ctl = new AbortController(); const t = setTimeout(() => ctl.abort(), ms);
                        try {
                          const r = await fetch(url, {credentials: 'same-origin', signal: ctl.signal,
                                                      headers: {Accept: 'application/json'}});
                          return {status: r.status, retryAfter: r.headers.get('retry-after'),
                                  body: r.ok ? await r.text() : null};
                        } finally { clearTimeout(t); }
                    }""",
                    [url, timeout_ms],
                )
                data = json.loads(res["body"]) if res["body"] else None
                return res["status"], data, res["retryAfter"]
            except Exception:
                pass  # page navigated away, CSP, bad JSON... use the request client
        r = await self.context.request.get(url, timeout=timeout_ms, headers={"Referer": self.page.url})
        data = None
        if r.ok:
            try:
                data = await r.json()
            except Exception:
                data = None
        return r.status, data, r.headers.get("retry-after")

    async def _wait_until_clear(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            await asyncio.sleep(3)
            if not await detect_block(self.page, None):
                return True
        return False

    async def settle(self, ms: int = 1500) -> None:
        """Wait for the page to go quiet (SPAs keep loading after DOMContentLoaded)."""
        try:
            await self.page.wait_for_load_state("networkidle", timeout=ms * 3)
        except Exception:
            pass
        await self.page.wait_for_timeout(random.randint(ms // 3, ms))
