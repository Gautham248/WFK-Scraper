"""Browser sessions: persistent profiles, per-domain pacing, block detection.

Design choice: we look like a normal, consistent browser (real Chrome, persistent
profile, stable locale/timezone, human-ish pacing) and we *back off* when a site
pushes back, rather than trying to defeat its defenses. That is what keeps a
scraper unblocked in the long run.
"""
from __future__ import annotations

import asyncio
import random
import time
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

    async def wait(self, domain: str) -> None:
        now = time.monotonic()
        ready = max(
            self._last.get(domain, 0) + self.min_delay + random.uniform(0, self.jitter),
            self._cooldown_until.get(domain, 0),
        )
        if ready > now:
            await asyncio.sleep(ready - now)
        self._last[domain] = time.monotonic()

    def cool_down(self, domain: str, seconds: float) -> None:
        self._cooldown_until[domain] = time.monotonic() + seconds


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
        locale: str = "en-US",
        timezone_id: str = "America/New_York",
        min_delay: float = 2.0,
        respect_robots: bool = True,
        human_in_loop: bool = False,        # on a challenge, wait for a human to clear it (headful)
        retries: int = 3,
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
            print(f"[wfk] {domain}: {reason}; backing off {backoff:.0f}s (attempt {attempt + 1}/{self.retries})")
            self.pacer.cool_down(domain, backoff)
        self.pacer.cool_down(domain, 600)
        raise BlockedError(f"{url}: {last_reason}")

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
