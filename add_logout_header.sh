#!/usr/bin/env bash
set -euo pipefail

APP_FILE="app.py"
COMMIT_MSG="${1:-Show logged-in username and logout button in header}"

py - <<'PY'
import ast
import re
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

# 1. Helper to render the red-boxed user badge + Logout button
if "def render_auth_controls(" not in src:
    helper = '''
def render_auth_controls(user):
    u = user or {}
    uname = (u.get("username") or "").strip()
    if not uname:
        return ""
    import html as _html
    safe_u = _html.escape(uname)
    role = _html.escape(str(u.get("role") or ""))
    role_tag = f' <span style="opacity:.8;font-size:12px;">({role})</span>' if role else ""
    return (
        f'<div class="auth-box" style="display:inline-flex;align-items:center;gap:8px;margin-left:auto;margin-right:12px;color:#fff;font-size:13px;white-space:nowrap;">'
        f'<span>Signed in: <strong>{safe_u}</strong>{role_tag}</span>'
        f'<form method="POST" action="/logout" style="display:inline;margin:0;">'
        f'<button type="submit" style="background:rgba(255,255,255,.16);color:#fff;border:1px solid rgba(255,255,255,.35);border-radius:6px;padding:5px 10px;cursor:pointer;font-size:12px;">Logout</button>'
        f'</form>'
        f'</div>'
    )
'''
    anchor = "def page("
    idx = src.find(anchor)
    if idx == -1:
        raise SystemExit("def page( not found in app.py")
    src = src[:idx] + helper + "\n" + src[idx:]

# 2. Allow /logout BEFORE the read-only POST blocker so branch_viewer users can log out
if 'if path == "/logout":' not in src:
    logout_post_block = '''        if path == "/logout":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            self.end_headers()
            return
'''
    guard_marker = 'if is_readonly_user(u):'
    g_idx = src.find(guard_marker)
    if g_idx != -1:
        line_start = src.rfind("\n", 0, g_idx) + 1
        src = src[:line_start] + logout_post_block + src[line_start:]

# 3. Also support GET /logout as a fallback (clears cookie and redirects to /login)
if 'def do_GET(self):' in src and 'path == "/logout"' not in src.split('def do_GET(self):', 1)[1][:1500]:
    src = re.sub(
        r"(def do_GET\(self\):.*?\n)([ \t]*)",
        r'\1\2if self.path.split("?", 1)[0] == "/logout":\n'
        r'\2    self.send_response(302)\n'
        r'\2    self.send_header("Location", "/login")\n'
        r'\2    self.send_header("Set-Cookie", "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")\n'
        r'\2    self.end_headers()\n'
        r'\2    return\n\2',
        src,
        count=1,
        flags=re.S,
    )

# 4. Inject render_auth_controls(user) right before the Branch selector in the sub-header
if "render_auth_controls(user)" not in src:
    branch_patterns = [
        r'(<label[^>]*>\s*Branch\s*</label>)',
        r'(>\s*Branch\s*</(?:label|span)>)',
        r'(id=["\']branch["\']|name=["\']branch["\'])',
    ]
    replaced = False
    for pat in branch_patterns:
        m = re.search(pat, src)
        if m:
            pos = m.start()
            src = src[:pos] + "{render_auth_controls(user)}" + src[pos:]
            replaced = True
            break
    if not replaced:
        print("Warning: could not auto-locate Branch control; inject {render_auth_controls(user)} inside page().")

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Added header username + Logout handler; AST valid.")
PY

py -m py_compile "$APP_FILE"
git add "$APP_FILE"
git commit -m "$COMMIT_MSG"
git push
