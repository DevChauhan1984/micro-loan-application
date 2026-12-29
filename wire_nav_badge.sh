#!/usr/bin/env bash
set -euo pipefail

py - <<'PY'
import ast
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

old_badge = (
    'role_badge = f\'<span class="nav-user">{escape(user["username"])} ({escape(user["role"])})</span>'
    '<form method="post" action="/logout" style="display:inline;"><button type="submit">Logout</button></form>\' if user else \'\''
)
new_badge = (
    'role_badge = ('
    'f\'<span class="nav-auth" style="display:inline-flex;align-items:center;gap:8px;margin-left:auto;color:#fff;font-size:13px;white-space:nowrap;">'
    '<span class="nav-user">{escape(user["username"])} ({escape(user["role"])})</span>'
    '<a href="/logout" style="background:rgba(255,255,255,.18);color:#fff;border:1px solid rgba(255,255,255,.4);border-radius:6px;padding:4px 10px;text-decoration:none;font-size:12px;">Logout</a>'
    '</span>\' if user else \'\')'
)

if old_badge in src:
    src = src.replace(old_badge, new_badge, 1)

anchor = '</form>\n\n            <form class="nav-branch" action="" method="get">'
replacement = '</form>\n\n            {role_badge}\n\n            <form class="nav-branch" action="" method="get">'
if anchor not in src:
    raise SystemExit("Could not find nav-search / nav-branch boundary in app.py")

if "{role_badge}" not in src.split("nav = f'''", 1)[1].split("'''", 1)[0]:
    src = src.replace(anchor, replacement, 1)

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Wired {role_badge} into <nav> between Search and Branch.")
PY

py -m py_compile app.py
git diff -- app.py | grep -E "^\+|^\-|@@"
git add app.py
git commit -m "Render logged-in user badge and logout link in nav bar"
git push
