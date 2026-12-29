#!/usr/bin/env bash
set -euo pipefail

py -m py_compile app.py

py - <<'PY'
import ast, re
from pathlib import Path

src = Path("app.py").read_text(encoding="utf-8")
tree = ast.parse(src)

# 1. Collect module-level names & imports (including Assign/AnnAssign targets)
defined_globals = set()
for n in tree.body:
    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        defined_globals.add(n.name)
    elif isinstance(n, ast.Assign):
        for t in n.targets:
            if isinstance(t, ast.Name):
                defined_globals.add(t.id)
    elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
        defined_globals.add(n.target.id)
    elif isinstance(n, ast.Import):
        for alias in n.names:
            defined_globals.add(alias.asname or alias.name.split(".")[0])
    elif isinstance(n, ast.ImportFrom):
        for alias in n.names:
            defined_globals.add(alias.asname or alias.name)

# 2. Check for suspicious f-prefixed calls that aren't defined or standard methods
known_methods = {
    "fetchall", "fetchone", "fetchmany", "find", "findall", "finditer",
    "format", "format_map", "fromisoformat", "fromstring", "fromtimestamp",
    "from_bytes", "fromkeys", "flush", "fileno", "flags", "form_data",
}
glued = sorted({
    m.group(1)
    for m in re.finditer(r"\b(f[a-z][a-z0-9_]*)\(", src)
    if m.group(1) not in defined_globals and m.group(1) not in known_methods
})
if glued:
    print("WARN suspicious f-prefixed calls:", glued)

# 3. Check unbound names inside key Handler methods
targets = {"dashboard", "customers", "topups"}
builtins = set(dir(__builtins__)) if isinstance(__builtins__, dict) else set(dir(__builtins__))

issues = []
for node in ast.walk(tree):
    if isinstance(node, ast.ClassDef) and node.name == "Handler":
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name in targets:
                assigned = set()
                args = {a.arg for a in item.args.args}
                for sub in ast.walk(item):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        assigned.add(sub.id)
                    elif isinstance(sub, ast.ExceptHandler) and sub.name:
                        assigned.add(sub.name)
                used = sorted({
                    sub.id for sub in ast.walk(item)
                    if isinstance(sub, ast.Name)
                    and isinstance(sub.ctx, ast.Load)
                    and sub.id not in assigned
                    and sub.id not in args
                    and sub.id not in defined_globals
                    and sub.id not in builtins
                })
                if used:
                    issues.append((item.name, used))

if issues:
    print("POTENTIAL UNBOUND NAMES:")
    for fn, names in issues:
        print(f"  {fn}: {names}")
else:
    print("AST scope check: no obvious unbound names in dashboard/customers/topups.")

# 4. Smoke-check route & filter markers
missing = [
    needle for needle in (
        "self.req_q = q",
        "def _qparam(",
        "def today_customer_metrics(",
        "def render_card_styles(",
        "added_filter",
    )
    if needle not in src
]
if missing:
    print("MISSING MARKERS:", missing)
else:
    print("Markers OK.")
PY
