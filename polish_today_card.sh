#!/usr/bin/env bash
set -euo pipefail

py - <<'PY'
import ast, re
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

# 1. Inject clean CSS for horizontal stat cards & pill breakdowns once
style_block = '''
<style>
  .card-split {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
  }
  .card-meta {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .card-pills {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .stat-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 6px 12px;
    border-radius: 999px;
    background: #f1f5f9;
    color: #0f2942;
    font-size: 13px;
    font-weight: 600;
    text-decoration: none;
    border: 1px solid #dbe4ee;
    transition: background 0.15s ease, border-color 0.15s ease, transform 0.15s ease;
  }
  .stat-pill:hover {
    background: #e2ecf7;
    border-color: #93b4d8;
    transform: translateY(-1px);
  }
  .stat-pill--open {
    background: #eef4ff;
    color: #1d4ed8;
    border-color: #bfdbfe;
  }
  .stat-pill--open:hover {
    background: #dbeafe;
  }
</style>
'''

if ".card-split" not in src:
    anchor = "def page("
    idx = src.find(anchor)
    if idx != -1:
        helper = f'def render_card_styles():\n    return """{style_block.strip()}"""\n\n'
        src = src[:idx] + helper + src[idx:]

# 2. Replace the Today New Customers card line inside dashboard()
old_pat = re.compile(
    r"'\s*<div class=\"card\">.*?Today New Customers.*?</div></div>'",
    re.S,
)

new_card = (
    "render_card_styles() + "
    "'<div class=\"card card-split\">"
    "<div class=\"card-meta\">"
    "<small style=\"color:#64748b;font-weight:600;\">Today New Customers</small>"
    "<div class=\"big\" style=\"margin:0;line-height:1.1;\">' + str(today_m['total']) + '</div>"
    "</div>"
    "<div class=\"card-pills\">"
    "<a class=\"stat-pill\" href=\"/customers?added=today&amp;type=fresh\">Fresh: ' + str(today_m['fresh']) + '</a>"
    "<a class=\"stat-pill\" href=\"/topups?added=today\">New Top-Up: ' + str(today_m['topup']) + '</a>"
    "<a class=\"stat-pill stat-pill--open\" href=\"/customers?added=today\">Open</a>"
    "</div>"
    "</div>'"
)

src, n = old_pat.subn(new_card, src, count=1)
if n == 0:
    raise SystemExit("Could not locate existing Today New Customers card in app.py")

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Upgraded Today New Customers card to match Today Expenses layout; AST OK.")
PY

py -m py_compile app.py
git diff -- app.py | grep -E "^\+|^\-|@@" | head -n 50
