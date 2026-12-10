"""Shopify catalog fetcher.

Shopify stores publish their catalog at /products.json (name, full description,
variants with price/compare-at/stock/SKU, images, tags). That is structured,
complete, and has no DOM to break, so for Shopify sites we use it directly and
skip the LLM entirely.
"""
from __future__ import annotations

import html
import re
from urllib.parse import urlparse

from pydantic import BaseModel

from .session import Session


class Variant(BaseModel):
    title: str
    price: float | None
    compare_at_price: float | None = None
    available: bool | None = None
    sku: str | None = None


class Product(BaseModel):
    store: str
    name: str
    url: str
    description: str
    vendor: str | None = None
    product_type: str | None = None
    tags: list[str] = []
    price: float | None = None              # lowest variant price
    compare_at_price: float | None = None   # matching original price, if discounted
    currency: str | None = None
    in_stock: bool | None = None
    variants: list[Variant] = []
    images: list[str] = []


def _num(x) -> float | None:
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def html_to_text(s: str | None) -> str:
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", s or "")
    s = re.sub(r"(?i)<li[^>]*>", "• ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


async def is_shopify(session: Session) -> bool:
    return await session.page.evaluate(
        "() => !!window.Shopify || !!document.querySelector('meta[name=shopify-digital-wallet],link[href*=\"cdn.shopify.com\"],script[src*=\"/cdn/shop/\"]')"
    )


async def currency(session: Session) -> str | None:
    try:
        return await session.page.evaluate("() => (window.Shopify && Shopify.currency && Shopify.currency.active) || null")
    except Exception:
        return None


def normalize(raw: dict, base: str, store: str, cur: str | None) -> Product:
    variants = [
        Variant(
            title=v.get("title") or "",
            price=_num(v.get("price")),
            compare_at_price=_num(v.get("compare_at_price")),
            available=v.get("available"),
            sku=v.get("sku") or None,
        )
        for v in raw.get("variants", [])
    ]
    priced = [v for v in variants if v.price is not None]
    cheapest = min(priced, key=lambda v: v.price) if priced else None
    tags = raw.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    avail = [v.available for v in variants if v.available is not None]
    return Product(
        store=store,
        name=raw.get("title", ""),
        url=f"{base}/products/{raw.get('handle', '')}",
        description=html_to_text(raw.get("body_html")),
        vendor=raw.get("vendor") or None,
        product_type=raw.get("product_type") or None,
        tags=tags,
        price=cheapest.price if cheapest else None,
        compare_at_price=cheapest.compare_at_price if cheapest and (cheapest.compare_at_price or 0) > cheapest.price else None,
        currency=cur,
        in_stock=any(avail) if avail else None,
        variants=variants,
        images=[i.get("src") for i in raw.get("images", []) if i.get("src")],
    )


async def fetch_catalog(session: Session, store_url: str, *, max_pages: int = 40) -> list[Product]:
    """Fetch every product from a Shopify store, politely paginated."""
    u = urlparse(store_url)
    base = f"{u.scheme}://{u.netloc}"
    store = u.netloc.removeprefix("www.")
    cur = await currency(session)
    out: list[Product] = []
    for page in range(1, max_pages + 1):
        await session.pacer.wait(u.netloc)
        r = await session.context.request.get(f"{base}/products.json?limit=250&page={page}", timeout=30_000)
        if r.status in (403, 429, 503):
            raise RuntimeError(f"{store}: products.json returned {r.status}")
        if not r.ok:
            break
        items = (await r.json()).get("products", [])
        if not items:
            break
        out.extend(normalize(p, base, store, cur) for p in items)
        if len(items) < 250:
            break
    return out
