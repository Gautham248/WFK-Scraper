"""Same demo as the video: top HN stories -> open top story's comments -> top comment.
Run:  ANTHROPIC_API_KEY=... python examples/hacker_news.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pydantic import BaseModel  # noqa: E402

from wfk import Scraper, Session  # noqa: E402


class Story(BaseModel):
    rank: int
    title: str
    points: int | None
    url: str | None


class Stories(BaseModel):
    stories: list[Story]


class Comment(BaseModel):
    author: str
    text: str


async def main():
    async with Session("hn", headless=True) as s:
        sc = Scraper(s)
        await sc.goto("https://news.ycombinator.com")

        top = await sc.extract("the top 5 stories on the front page", Stories)
        for st in top.stories:
            print(st.rank, st.title, st.points)

        await sc.act("click the comments link of the #1 story")   # cached after first run
        c = await sc.extract("the first (top) comment on this page", Comment)
        print("\nTop comment by", c.author, ":", c.text[:300])


asyncio.run(main())
