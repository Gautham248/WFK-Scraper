"""Scrape products from a list of store URLs.

    python scrape_stores.py URL [URL ...] [--out products] [--headful] [--catalog]

For each URL:
  1. open it in a real browser session (follows redirects like share.google)
  2. Shopify product page (/products/<handle>) -> that product from /products/<handle>.js,
     including every variant's price and stock (even ones the page doesn't show)
  3. any other Shopify page (affiliate page, homepage...) -> the full catalog from /products.json
     (--catalog does this for product URLs too)
  4. not Shopify -> schema.org Product data embedded in the page (JSON-LD), else LLM extraction
Writes <out>.json (full detail, all variants) and <out>.csv (one row per product).
"""
import argparse
import asyncio
import csv
import json
import os
from urllib.parse import urlparse

from pydantic import BaseModel

from wfk import Scraper, Session
from wfk.shopify import Product, Variant, fetch_catalog, fetch_product, html_to_text, is_shopify, product_handle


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


_JSONLD_JS = r"""
() => {
  const out = [];
  const visit = n => {
    if (!n || typeof n !== 'object') return;
    if (Array.isArray(n)) return n.forEach(visit);
    const t = [].concat(n['@type'] || []);
    if (t.includes('Product') || t.includes('ProductGroup')) out.push(n);
    (n['@graph'] || []).forEach(visit);
  };
  document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
    try { visit(JSON.parse(s.textContent)); } catch (e) {}
  });
  return out;
}
"""


def _f(x):
    try:
        return float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None


def jsonld_products(items: list[dict], host: str, page_url: str) -> list[Product]:
    out = []
    for it in items:
        offers = it.get("offers") or []
        offers = offers if isinstance(offers, list) else [offers]
        flat = []
        for o in offers:  # AggregateOffer nests offers
            flat.extend(o.get("offers") if isinstance(o.get("offers"), list) else [o])
        variants = [Variant(title=o.get("name") or o.get("sku") or "", price=_f(o.get("price") or o.get("lowPrice")),
                            available=("InStock" in str(o.get("availability"))) if o.get("availability") else None,
                            sku=o.get("sku")) for o in flat]
        priced = [v for v in variants if v.price is not None]
        img = it.get("image") or []
        img = [img] if isinstance(img, str) else [i if isinstance(i, str) else i.get("url", "") for i in img]
        avail = [v.available for v in variants if v.available is not None]
        out.append(Product(
            store=host, name=it.get("name", ""), url=it.get("url") or page_url,
            description=html_to_text(it.get("description")),
            vendor=(it.get("brand") or {}).get("name") if isinstance(it.get("brand"), dict) else it.get("brand"),
            price=min(v.price for v in priced) if priced else None,
            currency=(flat[0].get("priceCurrency") if flat else None),
            in_stock=any(avail) if avail else None, variants=variants, images=[i for i in img if i]))
    return out


async def scrape_one(s: Session, url: str, catalog: bool = False) -> list[Product]:
    await s.goto(url)
    final = s.page.url
    host = urlparse(final).netloc
    base = f"{urlparse(final).scheme}://{host}"
    handle = product_handle(final)

    if await is_shopify(s):
        try:
            if handle and not catalog:
                print(f"[{host}] Shopify product '{handle}' -> /products/{handle}.js")
                return [await fetch_product(s, final)]
            print(f"[{host}] Shopify store -> /products.json")
            prods = await fetch_catalog(s, final)
            if prods:
                return prods
        except Exception as e:
            print(f"[{host}] Shopify JSON unavailable ({e}); falling back")
        await s.goto(final)

    found = jsonld_products(await s.page.evaluate(_JSONLD_JS), host, final)
    if found and (handle or len(found) > 1):
        print(f"[{host}] schema.org product data (JSON-LD)")
        return found

    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("no structured product data on this site; set ANTHROPIC_API_KEY to use AI extraction")
    print(f"[{host}] using LLM extraction")
    sc = Scraper(s)
    if not handle:  # a non-product page: go look for a listing
        for path in ("/collections/all", "/shop", "/products", ""):
            try:
                await s.goto(base + path)
                break
            except Exception:
                continue
    what = "this product" if handle else "every product listed"
    data = await sc.extract(f"{what}: name, current price, original price if discounted, currency, "
                            "description (full, with key features/specs), product URL, whether in stock", LLMProducts)
    return [Product(store=host, name=p.name, url=p.url or s.page.url, description=p.description or "",
                    price=p.price, compare_at_price=p.original_price, currency=p.currency, in_stock=p.in_stock)
            for p in data.products]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--out", default="products")
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--catalog", action="store_true", help="for product URLs, scrape the whole store")
    a = ap.parse_args()

    all_products: list[Product] = []
    async with Session("stores", headless=not a.headful, human_in_loop=a.headful, min_delay=2.5) as s:
        for url in a.urls:
            try:
                prods = await scrape_one(s, url, a.catalog)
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
