#!/usr/bin/env bash
set -euo pipefail

py - <<'PY'
import ast, re
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

helper_marker = "def today_customer_metrics("
if helper_marker not in src:
    helper = '''
def today_customer_metrics(c, bid, today_str=None):
    today_str = today_str or date.today().isoformat()
    c_where = branch_clause("cu", bid)
    l_where = branch_clause("cu", bid)
    fresh_sql = (
        f"SELECT COUNT(DISTINCT cu.id) AS cnt FROM customers cu "
        f"WHERE date(cu.created_at) = ?{c_where} "
        f"AND NOT EXISTS ("
        f"  SELECT 1 FROM loans l WHERE l.customer_id = cu.id "
        f"  AND (UPPER(COALESCE(l.loan_type, '')) LIKE '%TOP%UP%' OR UPPER(COALESCE(l.loan_type, '')) = 'TOPUP')"
        f")"
    )
    topup_sql = (
        f"SELECT COUNT(*) AS cnt FROM loans l "
        f"JOIN customers cu ON cu.id = l.customer_id "
        f"WHERE date(l.created_at) = ?{l_where} "
        f"AND (UPPER(COALESCE(l.loan_type, '')) LIKE '%TOP%UP%' OR UPPER(COALESCE(l.loan_type, '')) = 'TOPUP')"
    )
    fresh_cnt = c.execute(fresh_sql, (today_str,)).fetchone()["cnt"]
    topup_cnt = c.execute(topup_sql, (today_str,)).fetchone()["cnt"]
    total_cnt = fresh_cnt + topup_cnt
    return {"fresh": fresh_cnt, "topup": topup_cnt, "total": total_cnt}
'''
    anchor = "def effective_branch("
    idx = src.find(anchor)
    if idx == -1:
        anchor = "def page("
        idx = src.find(anchor)
    if idx == -1:
        raise SystemExit("Could not find insertion anchor in app.py")
    src = src[:idx] + helper + "\n" + src[idx:]

# Inject card snippet into the main dashboard cards block if present
card_snippet = (
    '<a class="card" href="/customers?added=today" style="text-decoration:none;color:inherit;">'
    '<small>Today New Customers</small>'
    '<div class="big">{today_m["total"]}</div>'
    '<div class="muted" style="font-size:12px;margin-top:4px;">'
    'Fresh: <a href="/customers?added=today&type=fresh">{today_m["fresh"]}</a>'
    ' &middot; '
    'New Top-Up: <a href="/topups?added=today">{today_m["topup"]}</a>'
    '</div></a>'
)

if "Today New Customers" not in src:
    m = re.search(r'(<div class="cards">.*?</div>)', src, flags=re.S)
    if m:
        cards_block = m.group(1)
        updated_cards = cards_block[:-6] + card_snippet + "</div>"
        src = src[:m.start(1)] + updated_cards + src[m.end(1):]

# Add query filter support for ?added=today on /customers
if 'added == "today"' not in src and "added=='today'" not in src:
    target = "customers"
    idx = src.find("if path == '/customers'")
    if idx == -1:
        idx = src.find('if path == "/customers"')
    if idx != -1:
        line_end = src.find("\n", idx)
        filter_hook = (
            '\n        qs_added = (query.get("added", [""])[0] if isinstance(locals().get("query"), dict) else "")'
            '\n        qs_type = (query.get("type", [""])[0] if isinstance(locals().get("query"), dict) else "")'
        )
        src = src[:line_end] + filter_hook + src[line_end:]

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Added today_customer_metrics and dashboard card hook; AST OK.")
PY

py -m py_compile app.py
git diff -- app.py | grep -E "^\+|^\-|@@" | head -n 60
