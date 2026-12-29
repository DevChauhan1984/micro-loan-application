#!/usr/bin/env bash
set -euo pipefail

DEFAULT_PASS="${1:-ChangeMe@123}"

py - <<'PY'
import ast
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

if "CREATE TABLE IF NOT EXISTS users" in src and "branch_id" not in src.split("CREATE TABLE IF NOT EXISTS users", 1)[1].split(")", 1)[0]:
    print("Warning: users table definition does not list branch_id; add branch_id INTEGER column if needed.")

if "'branch_id'" not in src and '"branch_id"' not in src:
    print("Warning: check your /login handler so self.user includes 'role' and 'branch_id'.")

ast.parse(src)
print("app.py AST OK.")
PY

py - "$DEFAULT_PASS" <<'PY'
import hashlib, os, secrets, sqlite3, sys
from pathlib import Path

password = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("VIEWER_PASS", "ChangeMe@123")

users_spec = [
    ("vijay",  "Delhi Road Branch"),
    ("aditya", "Dehradun Branch"),
    ("harsh",  "Hakikat Nagar Branch"),
    ("vasu",   "Rampur Branch"),
    ("deepak", "Sharda Nagar Branch"),
]

def make_pw_hash(pw: str) -> str:
    salt = secrets.token_hex(8)
    digest = hashlib.sha256(f"{salt}:{pw}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"

db_candidates = [Path("app.db"), Path("data.db"), Path("microloan.db"), Path("/tmp/app.db")]
db_path = next((d for d in db_candidates if d.exists()), None)

if db_path is None:
    print("No local .db file found; run the SQL below against Turso:")
    for uname, bname in users_spec:
        h = make_pw_hash(password)
        print(
            f"INSERT INTO users(username, password_hash, role, branch_id, active) "
            f"SELECT '{uname}', '{h}', 'branch_viewer', id, 1 FROM branches WHERE LOWER(name)=LOWER('{bname}') LIMIT 1;"
        )
    sys.exit(0)

c = sqlite3.connect(str(db_path))
c.row_factory = sqlite3.Row

cols = [r["name"] for r in c.execute("PRAGMA table_info(users)").fetchall()]
if "branch_id" not in cols:
    c.execute("ALTER TABLE users ADD COLUMN branch_id INTEGER")
if "active" not in cols:
    c.execute("ALTER TABLE users ADD COLUMN active INTEGER DEFAULT 1")

branches = {r["name"].strip().lower(): r["id"] for r in c.execute("SELECT id, name FROM branches").fetchall()}

for uname, bname in users_spec:
    bid = branches.get(bname.strip().lower())
    if bid is None:
        print(f"SKIP {uname}: branch '{bname}' not found in branches table.")
        continue
    existing = c.execute("SELECT id FROM users WHERE LOWER(username)=LOWER(?)", (uname,)).fetchone()
    pw_hash = make_pw_hash(password)
    if existing:
        c.execute(
            "UPDATE users SET role='branch_viewer', branch_id=?, active=1 WHERE id=?",
            (bid, existing["id"]),
        )
        print(f"UPDATED {uname} -> {bname} (branch_id={bid}, role=branch_viewer)")
    else:
        c.execute(
            "INSERT INTO users(username, password_hash, role, branch_id, active) VALUES(?,?,?,?,1)",
            (uname, pw_hash, "branch_viewer", bid),
        )
        print(f"CREATED {uname} -> {bname} (branch_id={bid}, role=branch_viewer)")

c.commit()
c.close()
PY
