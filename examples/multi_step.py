"""Multi-step goal with `execute` (like the Google Flights demo), then extract.
Run headful so you can watch:  python examples/multi_step.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pydantic import BaseModel  # noqa: E402

from wfk import Scraper, Session  # noqa: E402


class Result(BaseModel):
    title: str
    url: str


class Results(BaseModel):
    results: list[Result]


async def main():
    async with Session("wiki", headless=False, human_in_loop=True) as s:
        sc = Scraper(s)
        await sc.goto("https://en.wikipedia.org")
        summary = await sc.execute(
            "Search Wikipedia for 'headless browser' and open the search results list "
            "(not an article). Stop when the results are visible.",
            max_steps=15,
        )
        print("agent:", summary)
        out = await sc.extract("the first 5 search results", Results)
        for r in out.results:
            print("-", r.title, r.url)


asyncio.run(main())
