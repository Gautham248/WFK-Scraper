"""Turn a live page into something an LLM can reason about without selectors.

Two views:
  - elements(): visible interactive elements, tagged with a temporary id
  - text():     readable page text with links inlined as [text](href)
"""
from __future__ import annotations

from playwright.async_api import Page

_ELEMENTS_JS = r"""
(maxEls) => {
  const trap = (el, r, st) => {
    const sx = window.scrollX, sy = window.scrollY, W = document.documentElement.scrollWidth;
    if (r.right + sx <= 0 || r.bottom + sy <= 0 || r.left + sx >= W) return true;   // pushed off the page
    if (Number(st.opacity) === 0 || el.closest('[aria-hidden="true"]')) return true;
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement)
      if (Number(getComputedStyle(a).opacity) === 0) return true;
    return false;
  };
  document.querySelectorAll('[data-wfk-id]').forEach(e => e.removeAttribute('data-wfk-id'));
  const sel = 'a[href],button,input:not([type=hidden]),select,textarea,summary,' +
    '[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=radio],' +
    '[role=option],[role=combobox],[role=textbox],[role=switch],[onclick],[contenteditable=true]';
  const clean = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 120);
  const labelFor = el => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText; }
    const p = el.closest('label'); return p ? p.innerText : '';
  };
  const out = []; let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || st.visibility === 'hidden' || st.display === 'none' || el.disabled) continue;
    if (trap(el, r, st)) continue;  // honeypot: a link no human could see
    const id = String(i++);
    el.setAttribute('data-wfk-id', id);
    out.push({
      id,
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || '',
      type: el.getAttribute('type') || '',
      name: clean(el.getAttribute('aria-label') || labelFor(el) || el.innerText || el.getAttribute('placeholder') ||
                  el.getAttribute('title') || el.getAttribute('alt') || el.getAttribute('name') || el.value),
      value: el.value !== undefined && el.tagName !== 'BUTTON' ? clean(String(el.value)) : '',
      href: (el.getAttribute('href') || '').slice(0, 150),
      inView: r.top < innerHeight && r.bottom > 0,
    });
    if (out.length >= maxEls) break;
  }
  return out;
}
"""

_TEXT_JS = r"""
() => {
  const trap = (el, r, st) => {
    const sx = window.scrollX, sy = window.scrollY, W = document.documentElement.scrollWidth;
    if (r.right + sx <= 0 || r.bottom + sy <= 0 || r.left + sx >= W) return true;   // pushed off the page
    if (Number(st.opacity) === 0 || el.closest('[aria-hidden="true"]')) return true;
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement)
      if (Number(getComputedStyle(a).opacity) === 0) return true;
    return false;
  };
  const skip = new Set(['SCRIPT','STYLE','NOSCRIPT','SVG','TEMPLATE','IFRAME']);
  const block = /^(P|DIV|LI|TR|H[1-6]|SECTION|ARTICLE|HEADER|FOOTER|UL|OL|TABLE|BR|DT|DD|PRE|BLOCKQUOTE)$/;
  let out = [];
  const walk = n => {
    if (n.nodeType === 3) { const t = n.textContent.replace(/\s+/g, ' '); if (t.trim()) out.push(t); return; }
    if (n.nodeType !== 1 || skip.has(n.tagName)) return;
    const st = getComputedStyle(n); if (st.display === 'none' || st.visibility === 'hidden') return;
    if (n.tagName === 'A' && n.getAttribute('href')) {
      if (trap(n, n.getBoundingClientRect(), st)) return;  // honeypot link
      const t = n.innerText.replace(/\s+/g, ' ').trim();
      if (t) { out.push(`[${t}](${n.href})`); return; }
    }
    if (n.tagName === 'IMG' && n.alt) { out.push(`![${n.alt}]`); return; }
    if (block.test(n.tagName)) out.push('\n');
    if (n.tagName === 'TD' || n.tagName === 'TH') out.push(' | ');
    for (const c of n.childNodes) walk(c);
    if (block.test(n.tagName)) out.push('\n');
  };
  walk(document.body);
  return out.join('').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}
"""


async def elements(page: Page, max_elements: int = 400) -> list[dict]:
    return await page.evaluate(_ELEMENTS_JS, max_elements)


async def text(page: Page, max_chars: int = 80_000) -> str:
    t = await page.evaluate(_TEXT_JS)
    return t[:max_chars]


def format_elements(els: list[dict]) -> str:
    lines = []
    for e in els:
        kind = e["role"] or (f"{e['tag']}[{e['type']}]" if e["type"] else e["tag"])
        bits = [f"#{e['id']}", kind, repr(e["name"])]
        if e["value"]:
            bits.append(f"value={e['value']!r}")
        if e["href"] and not e["href"].startswith("javascript"):
            bits.append(f"href={e['href']}")
        if not e["inView"]:
            bits.append("(offscreen)")
        lines.append(" ".join(bits))
    return "\n".join(lines)


def semantic_role(e: dict) -> str | None:
    """Map an element to an ARIA role so we can re-find it later by meaning."""
    if e["role"]:
        return e["role"]
    t, ty = e["tag"], e["type"]
    if t == "a":
        return "link"
    if t == "button" or (t == "input" and ty in ("button", "submit", "reset")):
        return "button"
    if t == "textarea" or (t == "input" and ty in ("", "text", "email", "search", "url", "tel", "password", "number")):
        return "searchbox" if ty == "search" else "textbox"
    if t == "input" and ty == "checkbox":
        return "checkbox"
    if t == "input" and ty == "radio":
        return "radio"
    if t == "select":
        return "combobox"
    return None
