#!/usr/bin/env bash
set -euo pipefail

py - <<'PY'
import ast, re
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

# 1. Store parsed query params on self.req_q in do_GET
if "self.req_q = q" not in src and "q=parse_qs(p.query)" in src:
    src = src.replace("q=parse_qs(p.query)", "q=parse_qs(p.query)\n        self.req_q = q", 1)

# 2. Ensure _qparam helper exists
if "def _qparam(" not in src and "def today_customer_metrics(" in src:
    helper = '''def _qparam(handler, key, default=""):
    q = getattr(handler, "req_q", None) or {}
    vals = q.get(key)
    return (vals[0] if vals else default).strip()

'''
    src = src.replace("def today_customer_metrics(", helper + "def today_customer_metrics(", 1)

# 3. Replace the unformatted Today New Customers card line in dashboard()
old_line_pat = re.compile(
    r"^\s*'<div class=\"cards\">'\s*\+\s*html\s*\+\s*'<a class=\"card\" href=\"/customers\?added=today\"[^>]*>.*?</div>'\s*$",
    re.M,
)
m = old_line_pat.search(src)
if not m:
    raise SystemExit("Could not find the Today New Customers card line in app.py")

new_card_line = (
    "            '<div class=\"cards\">' + html + "
    "'<div class=\"card\">"
    "<a href=\"/customers?added=today\" style=\"text-decoration:none;color:inherit;display:block;\">"
    "<small>Today New Customers</small>"
    "<div class=\"big\">' + str(today_m['total']) + '</div>"
    "</a>"
    "<div class=\"muted\" style=\"font-size:12px;margin-top:4px;\">"
    "<a href=\"/customers?added=today&amp;type=fresh\">Fresh: ' + str(today_m['fresh']) + '</a>"
    " &middot; "
    "<a href=\"/topups?added=today\">New Top-Up: ' + str(today_m['topup']) + '</a>"
    "</div></div></div>'"
)

# Compute today_m right before body = ( in dashboard()
body_assign_pat = re.compile(r"^([ \t]*)body\s*=\s*\(\s*\n\s*'<h1>Dashboard", re.M)
bm = body_assign_pat.search(src)
if not bm:
    raise SystemExit("Could not find body = ( for Dashboard")

indent = bm.group(1)
window_before_body = src[max(0, bm.start() - 500):bm.start()]
if "today_m =" not in window_before_body:
    compute = (
        f"{indent}today_m = today_customer_metrics(c, bid) "
        f"if 'c' in locals() and 'bid' in locals() else {{'fresh': 0, 'topup': 0, 'total': 0}}\n"
    )
    src = src[:bm.start()] + compute + src[bm.start():]
    # Re-locate old card line after insertion
    m = old_line_pat.search(src)

src = src[:m.start()] + new_card_line + src[m.end():]

# 4. Add added=today / type=fresh filtering hooks to customers() and topups()
for fn_name, include_type in (("customers", True), ("topups", False)):
    fm = re.search(rf"(def {fn_name}\(self.*?\):.*?)(\n    def |\nclass |\Z)", src, re.S)
    if fm and "added_filter =" not in fm.group(1):
        block = fm.group(1)
        lines = block.splitlines(True)
        hook = (
            '        added_filter = _qparam(self, "added")\n'
            + ('        type_filter = _qparam(self, "type").lower()\n' if include_type else '')
            + '        today_str = date.today().isoformat()\n'
        )
        lines.insert(1, hook)
        new_block = "".join(lines)
        if "rows =" in new_block:
            filt = (
                '        if added_filter == "today":\n'
                '            rows = [r for r in rows if str(dict(r).get("created_at") or "").startswith(today_str)]\n'
            )
            if include_type:
                filt += (
                    '        if type_filter == "fresh":\n'
                    '            rows = [r for r in rows if "top" not in str(dict(r).get("loan_type") or "").lower()]\n'
                )
            new_block = re.sub(r"(rows\s*=\s*[^\n]+\n)", r"\1" + filt, new_block, count=1)
        src = src[:fm.start(1)] + new_block + src[fm.end(1):]

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Patched dashboard card + /customers & /topups filters; AST OK.")
PY

py -m py_compile app.py
git diff -- app.py | grep -E "^\+|^\-|@@" | head -n 60
