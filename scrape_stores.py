"""Scrape product catalogs from a list of store URLs.

    python scrape_stores.py URL [URL ...] [--out products] [--headful]

Any page on the store works (affiliate page, homepage, share.google link). For each:
  1. open it in a real browser session (follows redirects like share.google)
  2. Shopify? -> pull the full catalog from /products.json (no LLM, no DOM)
  3. otherwise -> open the "all products" page and use LLM extraction
Writes <out>.json (full detail, all variants) and <out>.csv (one row per product).
"""
import argparse
import asyncio
import csv
import json
from urllib.parse import urlparse

from pydantic import BaseModel

from wfk import Scraper, Session
from wfk.shopify import Product, fetch_catalog, is_shopify


class LLMProduct(BaseModel):
    name: str
    price: float | None
    original_price: float | None = None
    currency: str | None = None
    description: str | None = None
    url: str | None = None
    in_stock: bool | None = None


class LLMProducts(BaseModel):
    products: list[LLMProduct]


async def scrape_one(s: Session, url: str) -> list[Product]:
    await s.goto(url)
    final = s.page.url
    host = urlparse(final).netloc
    base = f"{urlparse(final).scheme}://{host}"
    if await is_shopify(s):
        print(f"[{host}] Shopify store -> /products.json")
        try:
            prods = await fetch_catalog(s, final)
            if prods:
                return prods
        except Exception as e:
            print(f"[{host}] catalog JSON unavailable ({e}); falling back to LLM extraction")
    print(f"[{host}] using LLM extraction")
    sc = Scraper(s)
    for path in ("/collections/all", "/shop", "/products", ""):
        try:
            await s.goto(base + path)
            break
        except Exception:
            continue
    data = await sc.extract("every product listed: name, current price, original price if discounted, "
                            "currency, short description, product URL, whether in stock", LLMProducts)
    return [Product(store=host, name=p.name, url=p.url or s.page.url, description=p.description or "",
                    price=p.price, compare_at_price=p.original_price, currency=p.currency, in_stock=p.in_stock)
            for p in data.products]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--out", default="products")
    ap.add_argument("--headful", action="store_true")
    a = ap.parse_args()

    all_products: list[Product] = []
    async with Session("stores", headless=not a.headful, human_in_loop=a.headful, min_delay=2.5) as s:
        for url in a.urls:
            try:
                prods = await scrape_one(s, url)
                print(f"  -> {len(prods)} products")
                all_products.extend(prods)
            except Exception as e:
                print(f"[{url}] FAILED: {e}")

    seen, unique = set(), []
    for p in all_products:
        if p.url not in seen:
            seen.add(p.url)
            unique.append(p)

    with open(f"{a.out}.json", "w") as f:
        json.dump([p.model_dump() for p in unique], f, indent=2, ensure_ascii=False)
    cols = ["store", "name", "price", "compare_at_price", "currency", "in_stock", "product_type",
            "vendor", "variants", "url", "image", "description"]
    with open(f"{a.out}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for p in unique:
            w.writerow({
                "store": p.store, "name": p.name, "price": p.price, "compare_at_price": p.compare_at_price,
                "currency": p.currency, "in_stock": p.in_stock, "product_type": p.product_type, "vendor": p.vendor,
                "variants": "; ".join(f"{v.title} ({v.price})" for v in p.variants if v.title != "Default Title"),
                "url": p.url, "image": p.images[0] if p.images else "", "description": p.description,
            })
    print(f"\nSaved {len(unique)} products -> {a.out}.csv, {a.out}.json")


if __name__ == "__main__":
    asyncio.run(main())
