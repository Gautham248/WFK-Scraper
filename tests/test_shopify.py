"""Offline test of scrape_stores.py against a fake Shopify store (redirect -> affiliate page -> catalog)."""
import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CATALOG = {"products": [
    {"title": "BioMimic Baby Shampoo", "handle": "biomimic-baby-shampoo", "vendor": "R for Rabbit",
     "product_type": "Shampoo", "tags": ["baby", "tear-free"],
     "body_html": "<p>Sulphate-free, <b>tear-free</b> shampoo.</p><ul><li>Ceramides</li><li>pH balanced</li></ul>",
     "variants": [{"title": "200ml", "price": "335.00", "compare_at_price": "396.00", "available": True, "sku": "BM-200"},
                  {"title": "400ml", "price": "580.00", "compare_at_price": "693.00", "available": False, "sku": "BM-400"}],
     "images": [{"src": "https://cdn.shopify.com/x.jpg"}]},
    {"title": "Diaper Rash Cream", "handle": "rash-cream", "vendor": "R for Rabbit", "product_type": "", "tags": "",
     "body_html": "Zinc oxide &amp; ceramide.", "variants": [{"title": "Default Title", "price": "380.00",
     "compare_at_price": None, "available": True}], "images": []},
]}

PRODUCT_JS = {"title": "Street Smart Stroller", "handle": "stroller", "vendor": "R for Rabbit", "type": "Stroller",
              "tags": ["stroller"], "description": "<p>Auto fold.</p><ul><li>EN 1888 certified</li></ul>",
              "variants": [{"title": "Pure Black", "price": 949800, "compare_at_price": 1299600, "available": True, "sku": "SS-PB"},
                           {"title": "Ash Grey", "price": 999800, "compare_at_price": 1299600, "available": False, "sku": "SS-AG"}],
              "images": ["//cdn.shopify.com/s.jpg"]}
PRODUCT_JSON = {"product": {"title": "Washcloths", "handle": "washcloths", "body_html": "Organic.", "vendor": "Masilo",
                "product_type": "", "tags": "muslin, bath", "variants": [{"title": "Default Title", "price": "1600.00"}],
                "images": []}}
NON_SHOPIFY = """<html><head><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Product",
"name":"Wooden Garage","description":"Holds <b>70</b> cars","brand":{"name":"Zizi"},"image":["https://x/g.jpg"],
"offers":{"@type":"AggregateOffer","offers":[{"@type":"Offer","name":"Standard","price":"20000","priceCurrency":"INR",
"availability":"https://schema.org/OutOfStock"},{"@type":"Offer","name":"Mini","price":"12000","priceCurrency":"INR",
"availability":"https://schema.org/OutOfStock"}]}}]}</script></head><body><h1>Wooden Garage</h1></body></html>"""

AFFILIATE = """<html><head><meta name="shopify-digital-wallet" content="/1/digital_wallets">
<script>window.Shopify={currency:{active:'INR'}};</script></head>
<body><h1>Affiliate program</h1><p>Earn 10% commission.</p></body></html>"""


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/share/abc":
            self.send_response(302)
            self.send_header("Location", "/pages/affiliate-program")
            self.end_headers()
            return
        body, ctype = {"/pages/affiliate-program": (AFFILIATE, "text/html"),
                       "/products.json": (json.dumps(CATALOG), "application/json"),
                       "/collections/new/products/stroller": (AFFILIATE, "text/html"),
                       "/products/stroller.js": (json.dumps(PRODUCT_JS), "application/json"),
                       "/products/washcloths": (AFFILIATE, "text/html"),  # .js disabled -> .json fallback
                       "/products/washcloths.json": (json.dumps(PRODUCT_JSON), "application/json"),
                       "/garage/products/toy-garage": (NON_SHOPIFY, "text/html")}.get(p, (None, None))
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}/share/abc"
r = subprocess.run([sys.executable, "scrape_stores.py", url, "--out", "/tmp/wfk_out"], cwd=ROOT,
                   capture_output=True, text=True, timeout=180)
print(r.stdout[-1500:], r.stderr[-1500:])
data = json.load(open("/tmp/wfk_out.json"))
assert len(data) == 2, data
s = data[0]
assert s["name"] == "BioMimic Baby Shampoo" and s["price"] == 335.0 and s["compare_at_price"] == 396.0
assert s["currency"] == "INR" and s["in_stock"] is True and len(s["variants"]) == 2
assert "• Ceramides" in s["description"] and "tear-free" in s["description"]
assert data[1]["description"] == "Zinc oxide & ceramide." and data[1]["compare_at_price"] is None
print(open("/tmp/wfk_out.csv").read())

# Product URLs: one product each, not the whole catalog
b = f"http://127.0.0.1:{srv.server_port}"
r = subprocess.run([sys.executable, "scrape_stores.py", f"{b}/collections/new/products/stroller", f"{b}/products/washcloths",
                    f"{b}/garage/products/toy-garage", "--out", "/tmp/wfk_prod"], cwd=ROOT, capture_output=True, text=True, timeout=180)
print(r.stdout[-1500:], r.stderr[-1500:])
d = {x["name"]: x for x in json.load(open("/tmp/wfk_prod.json"))}
assert set(d) == {"Street Smart Stroller", "Washcloths", "Wooden Garage"}, d.keys()
st = d["Street Smart Stroller"]
assert st["price"] == 9498.0 and st["compare_at_price"] == 12996.0 and st["in_stock"] is True
assert [v["price"] for v in st["variants"]] == [9498.0, 9998.0] and st["variants"][1]["available"] is False
assert st["url"].endswith("/products/stroller") and st["images"] == ["https://cdn.shopify.com/s.jpg"]
assert "• EN 1888 certified" in st["description"] and st["currency"] == "INR"
assert d["Washcloths"]["price"] == 1600.0 and d["Washcloths"]["tags"] == ["muslin", "bath"]
g = d["Wooden Garage"]
assert g["price"] == 12000.0 and g["in_stock"] is False and g["vendor"] == "Zizi" and g["description"] == "Holds 70 cars"
print(open("/tmp/wfk_prod.csv").read())
print("ALL OK")
