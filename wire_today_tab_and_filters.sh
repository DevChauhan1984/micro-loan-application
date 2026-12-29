#!/usr/bin/env bash
set -euo pipefail

py - <<'PY'
import ast, re
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

# 1. Fix any unformatted / broken card injection from earlier
broken_pat = re.compile(
    r"""(?:[^\n]*today_m[^\n]*\n)?[^\n]*<div class="cards">[^\n]*Today New Customers[^\n]*</div>[^\n]*"""
)
if "Today New Customers" in src and 'f\'<div class="cards">{html}<div class="card">' not in src:
    replacement = (
        '        today_m = today_customer_metrics(c, bid) if "c" in locals() and "bid" in locals() else {"fresh": 0, "topup": 0, "total": 0}\n'
        '        cards_html = f\'<div class="cards">{html}'
        '<div class="card">'
        '<a href="/customers?added=today" style="text-decoration:none;color:inherit;display:block;">'
        '<small>Today New Customers</small>'
        '<div class="big">{today_m["total"]}</div>'
        '</a>'
        '<div class="muted" style="font-size:12px;margin-top:4px;">'
        '<a href="/customers?added=today&amp;type=fresh">Fresh: {today_m["fresh"]}</a>'
        ' &middot; '
        '<a href="/topups?added=today">New Top-Up: {today_m["topup"]}</a>'
        '</div></div></div>\'\n'
    )
    src, n = broken_pat.subn(replacement, src, count=1)
    if n:
        src = re.sub(
            r"'\s*<div class=\"cards\">'\s*\+\s*html\s*\+\s*'</div>'",
            "cards_html",
            src,
            count=1,
        )

# 2. Pass parsed query dict onto self.req_q in do_GET so handlers can read ?added=today&type=fresh
if "self.req_q = q" not in src:
    src = src.replace("q=parse_qs(p.query)", "q=parse_qs(p.query)\n        self.req_q = q", 1)

# 3. Add a small helper for reading query params safely inside handlers
if "def _qparam(" not in src:
    helper = '''
def _qparam(handler, key, default=""):
    q = getattr(handler, "req_q", None) or {}
    vals = q.get(key)
    return (vals[0] if vals else default).strip()
'''
    anchor = "def today_customer_metrics("
    idx = src.find(anchor)
    if idx != -1:
        src = src[:idx] + helper + "\n" + src[idx:]

# 4. Wire ?added=today and ?type=fresh into customers() if present
m_cust = re.search(r"(def customers\(self\):.*?)(\n    def |\nclass |\Z)", src, flags=re.S)
if m_cust and "_qparam(self, \"added\"" not in m_cust.group(1):
    block = m_cust.group(1)
    hook = (
        '\n        added_filter = _qparam(self, "added")\n'
        '        type_filter = _qparam(self, "type").lower()\n'
        '        today_str = date.today().isoformat()\n'
    )
    lines = block.splitlines(True)
    lines.insert(1, hook)
    new_block = "".join(lines)
    # Filter rows in memory if rows/trs is built right after query
    if "rows =" in new_block and "added_filter == \"today\"" not in new_block:
        new_block = re.sub(
            r"(rows\s*=\s*[^\n]+\n)",
            r'\1        if added_filter == "today":\n'
            r'            rows = [r for r in rows if str(dict(r).get("created_at") or "").startswith(today_str)]\n'
            r'        if type_filter == "fresh":\n'
            r'            rows = [r for r in rows if "top" not in str(dict(r).get("loan_type") or "").lower()]\n',
            new_block,
            count=1,
        )
    src = src[:m_cust.start(1)] + new_block + src[m_cust.end(1):]

# 5. Wire ?added=today into topups() if present
m_top = re.search(r"(def topups\(self.*?\):.*?)(\n    def |\nclass |\Z)", src, flags=re.S)
if m_top and "_qparam(self, \"added\"" not in m_top.group(1):
    block = m_top.group(1)
    hook = (
        '\n        added_filter = _qparam(self, "added")\n'
        '        today_str = date.today().isoformat()\n'
    )
    lines = block.splitlines(True)
    lines.insert(1, hook)
    new_block = "".join(lines)
    if "rows =" in new_block and "added_filter == \"today\"" not in new_block:
        new_block = re.sub(
            r"(rows\s*=\s*[^\n]+\n)",
            r'\1        if added_filter == "today":\n'
            r'            rows = [r for r in rows if str(dict(r).get("created_at") or "").startswith(today_str)]\n',
            new_block,
            count=1,
        )
    src = src[:m_top.start(1)] + new_block + src[m_top.end(1):]

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Wired dashboard card + /customers & /topups filters; AST OK.")
PY

py -m py_compile app.py
git diff -- app.py | grep -E "^\+|^\-|@@" | head -n 80
