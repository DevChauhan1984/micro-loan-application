from urllib.parse import parse_qsl, urlencode, urlsplit
import os, json, sqlite3, csv, io, shutil, webbrowser, zipfile, urllib.request, hashlib, hmac, secrets, time, xml.etree.ElementTree as ET
TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "").strip()
from pathlib import Path
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import cookies
from urllib.parse import urlparse, parse_qs
from datetime import date, datetime, timedelta
from html import escape

BASE = os.path.dirname(os.path.abspath(__file__))

# Use Vercel's writable temporary directory
DATA_DIR = os.environ.get(
    'DATA_DIR',
    '/tmp/data' if os.environ.get('VERCEL') else os.path.join(BASE, 'data')
)

os.makedirs(DATA_DIR, exist_ok=True)

DB = os.environ.get(
    'DATABASE_PATH',
    os.path.join(DATA_DIR, 'microloan.db')
)
# Production configuration
CONFIG_PATH=os.path.join(BASE,'config.json')
DEFAULT_CONFIG={'host':'0.0.0.0','port':5050,'auto_open_browser':False,'backup_on_start':True,'backup_retention_days':30}

def load_config():
    cfg=dict(DEFAULT_CONFIG)
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH,'r',encoding='utf-8') as f:
                user=json.load(f)
            if isinstance(user,dict): cfg.update(user)
    except Exception:
        pass
    try: cfg['port']=int(cfg.get('port',5050))
    except Exception: cfg['port']=5050
    cfg['host']=str(cfg.get('host','0.0.0.0'))
    return cfg

CONFIG=load_config()
HOST='0.0.0.0'
PORT=int(os.environ.get('PORT',CONFIG['port']))
LOG_DIR=os.path.join(DATA_DIR,'logs')
BACKUP_DIR=os.path.join(DATA_DIR,'backups')
DB_SYNC_PULL_URL = os.environ.get('DB_SYNC_PULL_URL', '').strip()
DB_SYNC_PUSH_URL = os.environ.get('DB_SYNC_PUSH_URL', '').strip()
DB_SYNC_TOKEN = os.environ.get('DB_SYNC_TOKEN', '').strip()
_DB_PULLED_ONCE = False

TEMPLATE_FILENAME = os.environ.get(
    'LEGACY_TEMPLATE_FILE',
    'MicroLoanManager_Legacy_Load_Template.xlsx'
)


def resolve_legacy_template_path():
    custom_path = os.environ.get('LEGACY_TEMPLATE_PATH', '').strip()
    candidates = []
    if custom_path:
        candidates.append(
            custom_path if os.path.isabs(custom_path) else os.path.join(BASE, custom_path)
        )
    if os.path.isabs(TEMPLATE_FILENAME):
        candidates.append(TEMPLATE_FILENAME)
    else:
        candidates.append(os.path.join(BASE, TEMPLATE_FILENAME))
        candidates.append(os.path.join(DATA_DIR, TEMPLATE_FILENAME))

    for path in candidates:
        if os.path.isfile(path):
            return path
    return None

def log(message):
    os.makedirs(LOG_DIR,exist_ok=True)
    stamp=datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with open(os.path.join(LOG_DIR,'application.log'),'a',encoding='utf-8') as f:
        f.write(f'[{stamp}] {message}\n')

def startup_backup():
    if not CONFIG.get('backup_on_start',True) or not os.path.exists(DB):
        return
    os.makedirs(BACKUP_DIR,exist_ok=True)
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S')
    target=os.path.join(BACKUP_DIR,f'microloan_startup_{stamp}.db')
    try:
        shutil.copy2(DB,target)
        retention=int(CONFIG.get('backup_retention_days',30))
        cutoff=datetime.now()-timedelta(days=retention)
        for p in Path(BACKUP_DIR).glob('microloan_*.db'):
            try:
                if datetime.fromtimestamp(p.stat().st_mtime)<cutoff:
                    p.unlink()
            except Exception:
                pass
        log(f'Startup backup created: {target}')
    except Exception as e:
        log(f'Startup backup failed: {e}')

def _sync_headers(extra=None):
    headers = {}
    if DB_SYNC_TOKEN:
        headers['Authorization'] = f'Bearer {DB_SYNC_TOKEN}'
    if extra:
        headers.update(extra)
    return headers


def sync_pull_db():
    global _DB_PULLED_ONCE
    if _DB_PULLED_ONCE or not DB_SYNC_PULL_URL:
        return
    _DB_PULLED_ONCE = True
    try:
        req = urllib.request.Request(DB_SYNC_PULL_URL, headers=_sync_headers(), method='GET')
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read()
        if data and data[:15] == b'SQLite format 3':
            os.makedirs(os.path.dirname(DB), exist_ok=True)
            with open(DB, 'wb') as f:
                f.write(data)
    except Exception:
        pass

def sync_push_db():
    if not DB_SYNC_PUSH_URL or not os.path.exists(DB):
        return
    try:
        with open(DB, 'rb') as f:
            data = f.read()
        req = urllib.request.Request(
            DB_SYNC_PUSH_URL,
            data=data,
            headers=_sync_headers({'Content-Type': 'application/octet-stream'}),
            method='PUT',
        )
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception:
        pass

class TursoCursor:
    def __init__(self, cols, rows, lastrowid=None, rowcount=-1):
        self._cols = cols
        self._rows = [
            sqlite3.Row
            for _ in ()
        ] if False else [dict(zip(cols, r)) for r in rows]
        self.lastrowid = lastrowid
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


try:
    import urllib3 as _urllib3
    _TURSO_POOL = _urllib3.PoolManager(maxsize=8, retries=False, timeout=_urllib3.Timeout(connect=5.0, read=15.0))
except Exception:
    _TURSO_POOL = None

class _TursoCursor:
    def __init__(self, rows, lastrowid=None, rowcount=-1):
        self._rows = rows
        self.lastrowid = lastrowid
        self.rowcount = rowcount
    def fetchone(self):
        return self._rows[0] if self._rows else None
    def fetchall(self):
        return list(self._rows)

class TursoConn:
    def __init__(self, url, token):
        base = url.rstrip('/')
        if base.startswith('libsql://'):
            base = 'https://' + base[len('libsql://'):]
        self.pipeline_url = f'{base}/v2/pipeline'
        self.token = token

    def _arg(self, v):
        if v is None:
            return {'type': 'null'}
        if isinstance(v, bool):
            return {'type': 'integer', 'value': str(int(v))}
        if isinstance(v, int):
            return {'type': 'integer', 'value': str(v)}
        if isinstance(v, float):
            return {'type': 'float', 'value': v}
        return {'type': 'text', 'value': str(v)}


    def _post_pipeline(self, requests):
        import time
        payload = json.dumps({'requests': requests}).encode('utf-8')
        last_err = None
        for attempt in range(3):
            headers = {
                'Authorization': f'Bearer {self.token}',
                'Content-Type': 'application/json',
                'Connection': 'close' if attempt > 0 else 'keep-alive',
            }
            try:
                if _TURSO_POOL is not None and attempt == 0:
                    resp = _TURSO_POOL.urlopen('POST', self.pipeline_url, body=payload, headers=headers)
                    if resp.status >= 400:
                        raise RuntimeError(f'Turso HTTP {resp.status}: {resp.data.decode("utf-8", "replace")}')
                    data = json.loads(resp.data.decode('utf-8'))
                else:
                    req = urllib.request.Request(self.pipeline_url, data=payload, headers=headers, method='POST')
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        data = json.loads(resp.read().decode('utf-8'))
                return data.get('results', [])
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                transient = (
                    'RemoteDisconnected' in msg
                    or 'Connection aborted' in msg
                    or 'Connection reset' in msg
                    or 'Broken pipe' in msg
                    or 'ProtocolError' in msg
                    or 'timed out' in msg.lower()
                )
                if not transient or attempt == 2:
                    raise
                if _TURSO_POOL is not None and hasattr(_TURSO_POOL, 'clear'):
                    try:
                        _TURSO_POOL.clear()
                    except Exception:
                        pass
                time.sleep(0.25 * (attempt + 1))
        raise last_err

    @staticmethod
    def _decode_result(res):
        if res.get('type') == 'error':
            raise RuntimeError(res['error'].get('message', 'Turso SQL error'))
        exec_res = res['response']['result']
        cols = [c['name'] for c in exec_res.get('cols', [])]
        rows = [
            {
                cols[i]: (
                    None if cell.get('type') == 'null'
                    else (int(cell['value']) if cell.get('type') == 'integer'
                    else (float(cell['value']) if cell.get('type') == 'float' else cell['value']))
                )
                for i, cell in enumerate(r)
            }
            for r in exec_res.get('rows', [])
        ]
        return rows

    def execute(self, sql, params=()):
        results = self._post_pipeline([
            {'type': 'execute', 'stmt': {'sql': sql, 'args': [self._arg(p) for p in params]}},
            {'type': 'close'},
        ])
        res0 = results[0]
        rows = self._decode_result(res0)
        exec_res = (res0.get('response') or {}).get('result') or {}
        raw_rowid = exec_res.get('last_insert_rowid')
        try:
            lastrowid = int(raw_rowid) if raw_rowid is not None else None
        except (TypeError, ValueError):
            lastrowid = None
        raw_rowcount = exec_res.get('affected_row_count')
        try:
            rowcount = int(raw_rowcount) if raw_rowcount is not None else len(rows)
        except (TypeError, ValueError):
            rowcount = len(rows)
        return _TursoCursor(rows, lastrowid=lastrowid, rowcount=rowcount)


    def executemany(self, sql, seq_of_params, chunk_size=50):
        rows = list(seq_of_params)
        if not rows:
            return self
        for i in range(0, len(rows), chunk_size):
            batch = rows[i:i + chunk_size]
            reqs = [
                {
                    'type': 'execute',
                    'stmt': {
                        'sql': sql,
                        'args': [self._arg(v) for v in params],
                    },
                }
                for params in batch
            ]
            reqs.append({'type': 'close'})
            try:
                results = self._post_pipeline(reqs)
                for res in results[:-1]:
                    if res.get('type') == 'error':
                        raise RuntimeError(res['error'].get('message', 'Turso SQL error'))
            except Exception:
                for params in batch:
                    self.execute(sql, params)
        return self
    def executescript(self, script):
        for stmt in script.split(';'):
            s = stmt.strip()
            if s:
                self.execute(s)
        return self

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None

    def execute_batch(self, statements):
        if not statements:
            return []
        reqs = [{'type': 'execute', 'stmt': {'sql': 'BEGIN'}}]
        for sql, params in statements:
            reqs.append({
                'type': 'execute',
                'stmt': {'sql': sql, 'args': [self._arg(p) for p in params]},
            })
        reqs.append({'type': 'execute', 'stmt': {'sql': 'COMMIT'}})
        reqs.append({'type': 'close'})

        body = json.dumps({'requests': reqs}).encode('utf-8')
        req = urllib.request.Request(
            self.pipeline_url,
            data=body,
            method='POST',
            headers={
                'Authorization': f'Bearer {self.token}',
                'Content-Type': 'application/json',
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode('utf-8'))

        results = payload.get('results', [])
        for r in results:
            if r.get('type') == 'error':
                try:
                    rb = json.dumps({
                        'requests': [
                            {'type': 'execute', 'stmt': {'sql': 'ROLLBACK'}},
                            {'type': 'close'},
                        ]
                    }).encode('utf-8')
                    r_req = urllib.request.Request(
                        self.pipeline_url, data=rb, method='POST',
                        headers={'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json'},
                    )
                    with urllib.request.urlopen(r_req, timeout=10):
                        pass
                except Exception:
                    pass
                raise RuntimeError(r['error'].get('message', 'Turso batch SQL error'))
        return results


    def execute_many(self, statements):
        if not statements:
            return []
        reqs = [
            {'type': 'execute', 'stmt': {'sql': sql, 'args': [self._arg(v) for v in params]}}
            for sql, params in statements
        ]
        reqs.append({'type': 'close'})
        payload = json.dumps({'requests': reqs}).encode('utf-8')
        headers = {
            'Authorization': f'Bearer {self.token}',
            'Content-Type': 'application/json',
            'Connection': 'keep-alive',
        }
        if _TURSO_POOL is not None:
            resp = _TURSO_POOL.urlopen('POST', self.pipeline_url, body=payload, headers=headers)
            if resp.status >= 400:
                raise RuntimeError(f'Turso HTTP {resp.status}: {resp.data.decode("utf-8", "replace")}')
            data = json.loads(resp.data.decode('utf-8'))
        else:
            req = urllib.request.Request(self.pipeline_url, data=payload, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        return data.get('results', [])

def conn():
    url = (TURSO_DATABASE_URL or os.getenv("TURSO_DATABASE_URL", "")).strip()
    token = (TURSO_AUTH_TOKEN or os.getenv("TURSO_AUTH_TOKEN", "")).strip()
    if url and token:
        return TursoConn(url, token)
    if os.environ.get('VERCEL'):
        raise RuntimeError("Missing TURSO_DATABASE_URL or TURSO_AUTH_TOKEN in Vercel environment.")
    sync_pull_db()
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

_BRANCH_CACHE = {'ts': 0.0, 'rows': None}
BRANCH_CACHE_TTL = 15.0

def invalidate_branch_cache():
    _BRANCH_CACHE['ts'] = 0.0
    _BRANCH_CACHE['rows'] = None

def get_active_branches():
    now = time.monotonic()
    if _BRANCH_CACHE['rows'] is not None and (now - _BRANCH_CACHE['ts']) < BRANCH_CACHE_TTL:
        return _BRANCH_CACHE['rows']
    c = conn()
    try:
        rows = [
            (dict(r) if isinstance(r, dict) or hasattr(r, 'keys') else {'id': r[0], 'code': r[1], 'name': r[2]})
            for r in c.execute('SELECT id,code,name FROM branches WHERE active=1 ORDER BY id ASC').fetchall()
        ]
    finally:
        c.close()
    _BRANCH_CACHE['ts'] = now
    _BRANCH_CACHE['rows'] = rows
    return rows

def money(v): return round(float(v or 0),2)

def seed_default_users(c):
    existing = c.execute("SELECT COUNT(*) x FROM users").fetchone()["x"]
    if existing:
        return
    admin_user = (os.getenv("APP_ADMIN_USER") or "admin").strip()
    admin_pass = os.getenv("APP_ADMIN_PASS") or "ChangeMe@123"
    staff_user = (os.getenv("APP_STAFF_USER") or "staff").strip()
    staff_pass = os.getenv("APP_STAFF_PASS") or "Staff@123"
    row_main = c.execute("SELECT id FROM branches WHERE code='B01' ORDER BY id LIMIT 1").fetchone() or c.execute("SELECT id FROM branches ORDER BY id LIMIT 1").fetchone()
    main_id = row_main["id"] if row_main else None
    c.execute(
        "INSERT OR IGNORE INTO users(username,password_hash,role,branch_id,active) VALUES(?,?,?,?,1)",
        (admin_user, hash_password(admin_pass), "admin", None),
    )
    c.execute(
        "INSERT OR IGNORE INTO users(username,password_hash,role,branch_id,active) VALUES(?,?,?,?,1)",
        (staff_user, hash_password(staff_pass), "staff", main_id),
    )

_INIT_DONE = False

def ensure_db_once():
    global _INIT_DONE
    if _INIT_DONE:
        return
    try:
        init_db()
        _INIT_DONE = True
    except Exception as e:
        print(f'init_db warning: {e}', flush=True)

def init_db():
    c=conn(); c.executescript('''
    CREATE TABLE IF NOT EXISTS branches(id INTEGER PRIMARY KEY AUTOINCREMENT,code TEXT NOT NULL UNIQUE,name TEXT NOT NULL,address TEXT,manager TEXT,active INTEGER DEFAULT 1,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,mobile TEXT,whatsapp TEXT,address TEXT,notes TEXT,branch_id INTEGER,legacy_code TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(branch_id) REFERENCES branches(id));
    CREATE TABLE IF NOT EXISTS loans(id INTEGER PRIMARY KEY AUTOINCREMENT,customer_id INTEGER NOT NULL,branch_id INTEGER,amount REAL NOT NULL,interest_type TEXT NOT NULL,interest_rate REAL DEFAULT 0,total_payable REAL NOT NULL,daily_due REAL NOT NULL,start_date TEXT NOT NULL,end_date TEXT NOT NULL,duration_days INTEGER NOT NULL,frequency TEXT DEFAULT 'Daily',status TEXT DEFAULT 'ACTIVE',loan_type TEXT DEFAULT 'ORIGINAL',parent_loan_id INTEGER,opening_balance REAL DEFAULT 0,new_cash_amount REAL DEFAULT 0,cycle_base REAL DEFAULT 0,legacy_ref TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(customer_id) REFERENCES customers(id),FOREIGN KEY(branch_id) REFERENCES branches(id));
    CREATE TABLE IF NOT EXISTS schedules(id INTEGER PRIMARY KEY AUTOINCREMENT,loan_id INTEGER NOT NULL,due_date TEXT NOT NULL,expected REAL NOT NULL,paid REAL DEFAULT 0,FOREIGN KEY(loan_id) REFERENCES loans(id));
    CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT,loan_id INTEGER NOT NULL,customer_id INTEGER NOT NULL,branch_id INTEGER,payment_date TEXT NOT NULL,amount REAL NOT NULL,mode TEXT DEFAULT 'Cash',reference TEXT,notes TEXT,legacy_ref TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(loan_id) REFERENCES loans(id),FOREIGN KEY(customer_id) REFERENCES customers(id),FOREIGN KEY(branch_id) REFERENCES branches(id));
    CREATE TABLE IF NOT EXISTS expenses(id INTEGER PRIMARY KEY AUTOINCREMENT,branch_id INTEGER,expense_date TEXT NOT NULL,category TEXT NOT NULL,amount REAL NOT NULL,mode TEXT DEFAULT 'Cash',description TEXT,employee TEXT,frequency TEXT DEFAULT 'One-time',legacy_ref TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,FOREIGN KEY(branch_id) REFERENCES branches(id));
       CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT,action TEXT NOT NULL,entity TEXT NOT NULL,entity_id INTEGER,details TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'staff',
        branch_id INTEGER,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(branch_id) REFERENCES branches(id)
    );
    CREATE TABLE IF NOT EXISTS sessions(
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(user_id) REFERENCES users(id)
    );
    ''')
    def addcol(table,name,typ):
        cols={r['name'] for r in c.execute(f'PRAGMA table_info({table})').fetchall()}
        if name not in cols: c.execute(f'ALTER TABLE {table} ADD COLUMN {name} {typ}')
    addcol('customers','branch_id','INTEGER'); addcol('customers','active','INTEGER DEFAULT 1'); addcol('loans','branch_id','INTEGER');
    c.execute('UPDATE customers SET active=1 WHERE active IS NULL')
    addcol('payments','branch_id','INTEGER'); addcol('expenses','branch_id','INTEGER')
    row_main = c.execute("SELECT id FROM branches WHERE code='B01' ORDER BY id LIMIT 1").fetchone() or c.execute("SELECT id FROM branches ORDER BY id LIMIT 1").fetchone()
    if row_main:
        main = row_main['id']
        c.execute('UPDATE customers SET branch_id=? WHERE branch_id IS NULL', (main,))
        c.execute('UPDATE expenses SET branch_id=? WHERE branch_id IS NULL', (main,))
    c.execute('UPDATE loans SET branch_id=(SELECT branch_id FROM customers WHERE customers.id=loans.customer_id) WHERE branch_id IS NULL')
    c.execute('UPDATE payments SET branch_id=(SELECT branch_id FROM loans WHERE loans.id=payments.loan_id) WHERE branch_id IS NULL')


def audit(c,action,entity,eid,details): c.execute('INSERT INTO audit_log(action,entity,entity_id,details) VALUES(?,?,?,?)',(action,entity,eid,details))

def seed():
    # Production edition intentionally starts with an empty database.
    return

SESSION_COOKIE = "ml_session"
SESSION_TTL_HOURS = 12

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1)
    return f"scrypt${salt}${dk.hex()}"

def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1)
        return hmac.compare_digest(dk.hex(), digest_hex)
    except Exception:
        return False

def get_cookie(handler, name: str) -> str:
    raw = handler.headers.get("Cookie", "")
    if not raw:
        return ""
    jar = cookies.SimpleCookie()
    try:
        jar.load(raw)
    except cookies.CookieError:
        return ""
    morsel = jar.get(name)
    return morsel.value if morsel else ""

def set_session_cookie(handler, token: str, max_age: int):
    secure = "; Secure" if (os.environ.get("VERCEL") or handler.headers.get("X-Forwarded-Proto") == "https") else ""
    val = f"{SESSION_COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"
    handler.send_header("Set-Cookie", val)

def clear_session_cookie(handler):
    secure = "; Secure" if (os.environ.get("VERCEL") or handler.headers.get("X-Forwarded-Proto") == "https") else ""
    handler.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}")

def calc_total(amount,itype,rate,supplied):
    amount=money(amount); rate=money(rate)
    if itype=='Flat Interest': return money(amount+rate)
    if itype=='Percentage': return money(amount+amount*rate/100)
    return money(supplied)

_NA_TOKENS = {"na", "n/a", "none", "null", "-"}

def _is_na_token(val):
    if val is None:
        return True
    s = str(val).strip().lower()
    return s == "" or s in _NA_TOKENS

def _clean_cell(val, default="N/A"):
    if val is None:
        return default
    s = str(val).strip()
    if s == "" or s.lower() in {"na", "n/a"}:
        return "N/A"
    if s.lower() in {"none", "null", "-"}:
        return default
    return s

def _clean_num(val, default=0.0, as_int=False):
    if _is_na_token(val):
        return default
    s = str(val).strip().replace(",", "").replace("₹", "")
    try:
        num = float(s)
        return int(round(num)) if as_int else num
    except (TypeError, ValueError):
        return default

def _clean_date(val, default="N/A"):
    if isinstance(val, (datetime, date)):
        return val.date().isoformat() if isinstance(val, datetime) else val.isoformat()
    if val is None:
        return default
    s = str(val).strip()
    if s == "" or s.lower() in {"na", "n/a"}:
        return "N/A"
    if s.lower() in {"none", "null", "-"}:
        return default
    try:
        num = float(s)
        if 20000 <= num <= 80000:
            return (date(1899, 12, 30) + timedelta(days=int(num))).isoformat()
    except (TypeError, ValueError):
        pass
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return default

def parse_amount(d,k): return float(d.get(k) or 0)
def fmt(v): return f'₹{money(v):,.2f}'

def delete_form_html(entity, row_id, return_to, label='Delete', confirm_msg='Delete this record?'):
    safe_confirm = confirm_msg.replace("'", "\\'")
    force_box = (
        '<label style="margin-left:8px;font-size:12px;">'
        '<input type="checkbox" name="force" value="1"> Force (wipe imported data)'
        '</label>'
        if entity in ('branch', 'customer') else ''
    )
    return (
        f'<form method="post" action="/delete" style="display:inline" '
        f'onsubmit="return confirm(\'{safe_confirm}\');">'
        f'<input type="hidden" name="entity" value="{escape(entity)}">'
        f'<input type="hidden" name="id" value="{int(row_id)}">'
        f'<input type="hidden" name="return_to" value="{escape(return_to)}">'
        f'{force_box}'
        f'<button type="submit" class="btn-danger">{escape(label)}</button>'
        f'</form>'
    )

def purge_all_html(entity, return_to, label='Delete All'):
    entity_key = 'all_branches' if entity == 'branch' else 'all_customers'
    prompt = f'Type DELETE ALL to permanently wipe every {entity} record and linked history:'
    return (
        f'<form method="post" action="/delete" style="display:inline-flex;gap:6px;align-items:center;" '
        f'onsubmit="var v=prompt(\'{prompt}\'); if(v!==\'DELETE ALL\'){{alert(\'Cancelled.\');return false;}} this.confirm_all.value=v; return true;">'
        f'<input type="hidden" name="entity" value="{escape(entity_key)}">'
        f'<input type="hidden" name="id" value="0">'
        f'<input type="hidden" name="return_to" value="{escape(return_to)}">'
        f'<input type="hidden" name="confirm_all" value="">'
        f'<button type="submit" class="btn-danger">{escape(label)}</button>'
        f'</form>'
    )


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


def _ref_pill(prefix, obj_id, seq=None, href=None, variant=""):
    cls = f"ref-pill ref-pill--{variant}".strip()
    seq_html = f'<span class="ref-seq">{seq}.</span>' if seq is not None else ""
    label = f"{seq_html}{prefix}{obj_id}"
    if href:
        return f'<a class="{cls}" href="{href}" title="Record {prefix}{obj_id}">{label}</a>'
    return f'<span class="{cls}" title="Record {prefix}{obj_id}">{label}</span>'

def _parse_page(path, default_per_page=25, max_per_page=200):
    qs = dict(parse_qsl(urlsplit(path).query, keep_blank_values=False))
    try:
        page_num = max(1, int(qs.get("page", "1")))
    except (TypeError, ValueError):
        page_num = 1
    try:
        per_page = int(qs.get("per_page", str(default_per_page)))
    except (TypeError, ValueError):
        per_page = default_per_page
    per_page = max(10, min(per_page, max_per_page))
    return page_num, per_page

def _page_url(path, page_num, per_page):
    parts = urlsplit(path)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("page", "per_page")]
    params.append(("page", str(page_num)))
    params.append(("per_page", str(per_page)))
    query = urlencode(params)
    return f"{parts.path}?{query}" if query else parts.path

def _pager_html(path, page_num, per_page, total_rows):
    total_pages = max(1, (total_rows + per_page - 1) // per_page)
    page_num = min(page_num, total_pages)
    start = 0 if total_rows == 0 else (page_num - 1) * per_page + 1
    end = min(total_rows, page_num * per_page)

    prev_html = (
        f'<a class="pg-btn" href="{escape(_page_url(path, page_num - 1, per_page))}">Prev</a>'
        if page_num > 1 else '<span class="pg-btn is-disabled">Prev</span>'
    )
    next_html = (
        f'<a class="pg-btn" href="{escape(_page_url(path, page_num + 1, per_page))}">Next</a>'
        if page_num < total_pages else '<span class="pg-btn is-disabled">Next</span>'
    )

    pages = []
    for pg in range(max(1, page_num - 2), min(total_pages, page_num + 2) + 1):
        if pg == page_num:
            pages.append(f'<span class="pg-btn is-active">{pg}</span>')
        else:
            pages.append(f'<a class="pg-btn" href="{escape(_page_url(path, pg, per_page))}">{pg}</a>')

    return (
        '<div class="pg-bar">'
        f'<span class="pg-meta">Showing <b>{start}-{end}</b> of <b>{total_rows}</b></span>'
        f'<div class="pg-controls">{prev_html}{"".join(pages)}{next_html}</div>'
        '</div>'
    )

def _order_loans_parents_first(loan_rows, existing_refs=None):
    """Order loan rows so parent loans precede child top-ups before validation."""
    resolved = {str(r).strip() for r in (existing_refs or ()) if str(r).strip()}
    ordered = []
    remaining = list(loan_rows)

    while remaining:
        progressed = []
        deferred = []
        for row in remaining:
            if isinstance(row, dict):
                ref = str(row.get("loan_ref") or row.get("ref") or row.get("id") or "").strip()
                parent_ref = str(row.get("parent_loan_ref") or row.get("Parent_Loan_Ref") or "").strip()
            else:
                ref = str(getattr(row, "loan_ref", "") or "").strip()
                parent_ref = str(getattr(row, "parent_loan_ref", "") or "").strip()

            if not parent_ref or parent_ref in resolved:
                ordered.append(row)
                if ref:
                    resolved.add(ref)
                progressed.append(row)
            else:
                deferred.append(row)

        if not progressed:
            ordered.extend(deferred)
            break
        remaining = deferred

    return ordered

def render_lion_loader():
    return """
    <div id="lion-loader" class="lion-loader" role="status" aria-live="polite" aria-busy="false">
      <div class="lion-loader-card mlm-loader-card">
        <div class="mlm-loader-top">
          <span class="mlm-pulse-dot" aria-hidden="true"></span>
          <span class="lion-label">Syncing ledger...</span>
        </div>
        <div class="mlm-bar-track" aria-hidden="true">
          <div class="mlm-bar-fill"></div>
        </div>
        <div class="mlm-loader-sub">Please wait, do not close this tab</div>
      </div>
    
    <style>
      .lion-loader {
        position: fixed; inset: 0; z-index: 99999;
        display: flex; align-items: center; justify-content: center;
        background: rgba(10, 37, 64, 0.72); backdrop-filter: blur(4px);
        opacity: 0; visibility: hidden; pointer-events: none;
        transition: opacity 0.18s ease, visibility 0.18s ease;
      }
      .lion-loader.is-active { opacity: 1; visibility: visible; pointer-events: auto; }
      .mlm-loader-card {
        width: min(330px, calc(100vw - 32px));
        padding: 18px 20px;
        border-radius: 14px;
        background: #0b243b;
        border: 1px solid rgba(255, 255, 255, 0.14);
        box-shadow: 0 20px 48px rgba(0, 0, 0, 0.42);
        color: #f1f5f9;
      }
      .mlm-loader-top { display: flex; align-items: center; gap: 10px; }
      .lion-label { font-size: 14px; font-weight: 600; letter-spacing: 0.01em; color: #f8fafc; }
      .mlm-pulse-dot {
        width: 9px; height: 9px; border-radius: 999px; flex: 0 0 auto;
        background: #38bdf8;
        animation: mlmPulse 1.4s ease-out infinite;
      }
      .mlm-bar-track {
        position: relative; height: 4px; margin-top: 14px;
        border-radius: 999px; overflow: hidden;
        background: rgba(148, 163, 184, 0.22);
      }
      .mlm-bar-fill {
        position: absolute; inset: 0 auto 0 0; width: 40%;
        border-radius: 999px;
        background: linear-gradient(90deg, #38bdf8, #34d399);
        animation: mlmSlide 1.15s cubic-bezier(0.4, 0, 0.2, 1) infinite;
      }
      .mlm-loader-sub { margin-top: 10px; font-size: 12px; color: #94a3b8; }
      @keyframes mlmSlide {
        0% { transform: translateX(-115%); }
        100% { transform: translateX(310%); }
      }
      @keyframes mlmPulse {
        0% { box-shadow: 0 0 0 0 rgba(56, 189, 248, 0.65); }
        70% { box-shadow: 0 0 0 8px rgba(56, 189, 248, 0); }
        100% { box-shadow: 0 0 0 0 rgba(56, 189, 248, 0); }
      }
      @media (prefers-reduced-motion: reduce) {
        .mlm-pulse-dot, .mlm-bar-fill { animation: none; }
      }
    
      .ref-pill {
        display: inline-flex; align-items: center; gap: 5px;
        padding: 2px 9px; border-radius: 999px;
        font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums;
        background: #f1f5f9; color: #0f172a; border: 1px solid #cbd5e1;
        text-decoration: none; white-space: nowrap;
      }
      .ref-pill:hover { filter: brightness(0.97); }
      .ref-pill--loan { background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }
      .ref-pill--cust { background: #ecfdf5; color: #047857; border-color: #a7f3d0; }
      .ref-pill--pay  { background: #f0f9ff; color: #0369a1; border-color: #bae6fd; }
      .ref-pill--exp  { background: #fffbeb; color: #b45309; border-color: #fde68a; }
      .ref-pill--br   { background: #f5f3ff; color: #6d28d9; border-color: #ddd6fe; }
      .ref-seq { color: #64748b; font-weight: 500; font-size: 11px; }

      .pg-bar {
        display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
        gap: 10px; margin-top: 12px; padding-top: 10px; border-top: 1px solid #e2e8f0;
        font-variant-numeric: tabular-nums;
      }
      .pg-meta { font-size: 12.5px; color: #475569; }
      .pg-controls { display: flex; align-items: center; gap: 6px; }
      .pg-btn {
        display: inline-flex; align-items: center; justify-content: center;
        min-width: 34px; height: 30px; padding: 0 10px; border-radius: 8px;
        border: 1px solid #cbd5e1; background: #fff; color: #0f172a;
        font-size: 12.5px; font-weight: 600; text-decoration: none;
      }
      .pg-btn:hover { background: #f8fafc; }
      .pg-btn.is-active { background: #1d4ed8; border-color: #1d4ed8; color: #fff; }
      .pg-btn.is-disabled { opacity: 0.45; pointer-events: none; }
</style>
    <script>
      (function () {
        var el = document.getElementById("lion-loader");
        var hideTimer = null;
        function showLion() {
          if (!el) return;
          el.classList.add("is-active");
          clearTimeout(hideTimer);
          hideTimer = setTimeout(hideLion, 12000);
        }
        function hideLion() {
          if (!el) return;
          clearTimeout(hideTimer);
          el.classList.remove("is-active");
        }
        if (document.readyState === "complete") setTimeout(hideLion, 180);
        else window.addEventListener("load", function () { setTimeout(hideLion, 180); }, { once: true });
        window.addEventListener("pageshow", hideLion);
        window.addEventListener("beforeunload", showLion);
        document.addEventListener("click", function (ev) {
          var a = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
          if (!a || a.target === "_blank" || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
          var href = a.getAttribute("href") || "";
          if (!href || href.startsWith("#") || href.startsWith("javascript:") || href.startsWith("mailto:")) return;
          try {
            var url = new URL(href, window.location.origin);
            if (url.origin !== window.location.origin) return;
            if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
          } catch (_) { return; }
          showLion();
        }, true);
        document.addEventListener("submit", function (ev) {
          if (ev.target && ev.target.getAttribute("target") === "_blank") return;
          showLion();
        }, true);
      })();
    </script>
    """

def render_card_styles():
    return """<style>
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
</style>"""


_BRANCH_CACHE = {"ts": 0.0, "rows": None}
_BRANCH_TTL_SEC = 60.0

def _branch_row_to_dict(r):
    if isinstance(r, dict):
        return {
            "id": r.get("id"),
            "code": r.get("code"),
            "name": r.get("name"),
        }
    if hasattr(r, "keys") and callable(r.keys):
        keys = list(r.keys())
        # Guard against row wrappers where indexing by position vs key differs
        try:
            vals = [r[k] for k in ("id", "code", "name")]
            if tuple(vals) != ("id", "code", "name"):
                return {"id": vals[0], "code": vals[1], "name": vals[2]}
        except Exception:
            pass
        try:
            vals = [r[i] for i in range(min(3, len(keys)))]
            if len(vals) == 3 and tuple(vals) != ("id", "code", "name"):
                return {"id": vals[0], "code": vals[1], "name": vals[2]}
        except Exception:
            pass
    if isinstance(r, (list, tuple)) and len(r) >= 3:
        return {"id": r[0], "code": r[1], "name": r[2]}
    return {"id": r[0], "code": r[1], "name": r[2]}

def get_active_branches_cached(conn_fn=None):
    import time
    now = time.monotonic()
    if _BRANCH_CACHE.get("rows") is not None and (now - _BRANCH_CACHE.get("ts", 0.0)) < _BRANCH_TTL_SEC:
        rows = _BRANCH_CACHE["rows"]
    else:
        c = (conn_fn or conn)()
        try:
            raw = c.execute("SELECT id,code,name FROM branches WHERE active=1 ORDER BY id ASC").fetchall()
            rows = []
            for r in raw:
                d = _branch_row_to_dict(r)
                if (d["id"], d["code"], d["name"]) == ("id", "code", "name"):
                    continue
                rows.append(d)
        finally:
            c.close()
        _BRANCH_CACHE["rows"] = rows
        _BRANCH_CACHE["ts"] = now
    return rows

def page(title, body, branch='', user=None, show_nav=True):
    nav = ''
    if show_nav:
        all_brs = get_active_branches_cached(conn)
        if is_readonly_user(user) and user.get('branch_id') is not None:
            bid_target = user.get('branch_id')
            brs = [r for r in all_brs if (r['id'] if isinstance(r, dict) else r[0]) == bid_target]
        else:
            brs = all_brs
        opts = '<option value="">All Branches</option>' + ''.join(
            f'<option value="{r["id"] if isinstance(r, dict) else r[0]}" {"selected" if str(r["id"] if isinstance(r, dict) else r[0])==str(branch) else ""}>{escape(str(r["code"] if isinstance(r, dict) else r[1]))} — {escape(str(r["name"] if isinstance(r, dict) else r[2]))}</option>'
            for r in brs
        )
        role_badge = (f'<span class="nav-auth" style="display:inline-flex;align-items:center;gap:8px;margin-left:auto;color:#fff;font-size:13px;white-space:nowrap;"><span class="nav-user">{escape(user["username"])} ({escape(user["role"])})</span><a href="/logout" style="background:rgba(255,255,255,.18);color:#fff;border:1px solid rgba(255,255,255,.4);border-radius:6px;padding:4px 10px;text-decoration:none;font-size:12px;">Logout</a></span>' if user else '')
        nav = f'''
        <nav>
            <b class="nav-brand">MicroLoan Manager V1.5</b>

            <div class="nav-links">
                <a href="/">Dashboard</a>
                <a href="/branches">Branches</a>
                <a href="/customers">Customers</a>
                <a href="/loans">Loans</a>
                <a href="/topups">Top-Ups</a>
                <a href="/collections">Collections</a>
                <a href="/outstanding">Outstanding</a>
                <a href="/expenses">Expenses</a>
                <a href="/reports">Reports</a>
                <a href="/audit">Audit</a>
                <a href="/backup">Backup</a>
                <a href="/legacy-import">Legacy Load</a>
            </div>

            <form class="nav-search" action="/search" method="get">
                <input name="q" placeholder="Search customers / loans">
                <button type="submit">Search</button>
            </form>

            {role_badge}

            <form class="nav-branch" action="" method="get">
                <b>Branch</b>

            <select name="branch" onchange="this.form.submit()">
                {opts}
            </select>
        </form>

        <details class="nav-more">
            <summary title="More options">&#8942;</summary>

            <div class="nav-dropdown">
                <a href="/">Dashboard</a>
                <a href="/branches">Branches</a>
                <a href="/customers">Customers</a>
                <a href="/loans">Loans</a>
                <a href="/topups">Top-Ups</a>
                <a href="/collections">Collections</a>
                <a href="/outstanding">Outstanding</a>
                <a href="/expenses">Expenses</a>
                <a href="/reports">Reports</a>
                <a href="/audit">Audit</a>
                <a href="/backup">Backup</a>
                <a href="/legacy-import">Legacy Load</a>

                <form class="nav-mobile-branch" action="" method="get">
                    <b>Branch</b>
                    <select name="branch" onchange="this.form.submit()">
                        {opts}
                    </select>
                </form>
            </div>
        </details>
    </nav>
    '''    
    css = '''
* {
    box-sizing: border-box;
}

html, body {
    width: 100%;
    max-width: 100%;
    margin: 0;
    overflow-x: hidden;
}

body {
    font-family: Arial, sans-serif;
    background: #f4f6f8;
    color: #18212b;
    font-size: 15px;
}

/* Modern Navigation */
nav {
    background: linear-gradient(135deg, #102a43, #1769aa);
    color: white;
    padding: 14px 22px;
    display: flex;
    gap: 16px;
    align-items: center;
    flex-wrap: wrap;
    box-shadow: 0 3px 12px #102a4333;
}

nav a {
    color: #ffffff;
    text-decoration: none;
    font-weight: 600;
    padding: 9px 12px;
    border-radius: 7px;
    border: 1px solid transparent;
    transition: background 0.18s ease, transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
}

nav a:hover,
nav a:focus-visible {
    background: #ffffff38;
    border-color: #ffffff80;
    transform: translateY(-1px);
    box-shadow: 0 4px 10px #00000033;
    outline: none;
}

nav a.active {
    background: #ffffff;
    color: #102a43;
    box-shadow: 0 2px 8px #0000002b;
}

.nav-dropdown a:hover,
.nav-dropdown a:focus-visible {
    background: #d9ecfa;
    color: #0b2545;
    font-weight: 700;
    outline: none;
}
nav form {
    margin-left: auto;
}

nav input {
    max-width: 230px;
    border: 1px solid #d5e5f5;
    border-radius: 20px;
    padding: 9px 14px;
}

/* Main content */
main {
    width: 100%;
    max-width: 1600px;
    padding: 26px;
    margin: auto;
}

.panel {
    background: white;
    border-radius: 12px;
    padding: 22px;
    margin: 16px 0;
    box-shadow: 0 2px 10px #0001;
}

/* Dashboard layouts */
.grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 18px;
}

.card {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
    transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease;
    border: 1px solid transparent;
}

.card {
    min-width: 0;
    background: #ffffff;
    padding: 18px;
    border-radius: 10px;
    border: 1px solid #e2e8f0;
    box-shadow: 0 2px 10px #0001;
    transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease;
}

.card:hover {
    transform: translateY(-3px);
    border-color: #1976b8;
    box-shadow: 0 8px 20px #102a4324;
}

.chart-box {
    display: grid;
    grid-template-columns: 220px 1fr;
    gap: 20px;
    align-items: center;
}
.chart-kpi {
    background: #f0f7ff;
    border-left: 4px solid #1976b8;
    padding: 16px;
    border-radius: 8px;
}
.chart-kpi small {
    display: block;
    color: #486581;
    font-weight: 600;
}
.chart-kpi .num {
    font-size: 32px;
    font-weight: 800;
    color: #102a43;
    margin-top: 4px;
}
.bar-list {
    display: flex;
    flex-direction: column;
    gap: 14px;
}
.bar-row-head {
    display: flex;
    justify-content: space-between;
    font-size: 14px;
    font-weight: 600;
    margin-bottom: 5px;
    color: #18212b;
}
.bar-track {
    width: 100%;
    height: 14px;
    background: #e6ecf2;
    border-radius: 999px;
    overflow: hidden;
}
.bar-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 0.35s ease;
}
@media (max-width: 700px) {
    .chart-box {
        grid-template-columns: 1fr;
    }
}

.big {
    font-size: 26px;
    font-weight: bold;
    margin-top: 6px;
}

/* Forms */
label {
    display: block;
    margin: 10px 0 5px;
    font-weight: 600;
}

input, select, textarea, button {
    padding: 11px;
    font-size: 16px;
    max-width: 100%;
    border-radius: 5px;
}

input, select, textarea {
    width: 100%;
    min-width: 0;
    border: 1px solid #aaa;
}

textarea {
    min-height: 80px;
}

button {
    background: #1976b8;
    color: white;
    border: 0;
    border-radius: 6px;
    cursor: pointer;
    min-height: 42px;
}

button:hover,
button:focus-visible,
.linkbtn:hover,
.linkbtn:focus-visible {
    background: #12588a;
    transform: translateY(-1px);
    box-shadow: 0 4px 10px #102a4330;
    outline: none;
}

button.danger:hover,
button.danger:focus-visible {
    background: #9e1b1b;
}

tbody tr:hover {
    background: #f0f7ff;
}

.linkbtn {
    display: inline-block;
    padding: 10px 13px;
    background: #1976b8;
    color: white;
    border-radius: 6px;
    text-decoration: none;
}

.danger { background: #c62828; }
.warn { background: #fff4cc; }
.ok { background: #e3f7e9; }
.bad { background: #fde8e8; }

.calc {
    font-size: 22px;
    font-weight: bold;
    padding: 14px;
    background: #eef6ff;
    border-radius: 8px;
    margin-top: 14px;
}

/* Tables */
.tablewrap {
    width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
}

table {
    width: 100%;
    border-collapse: collapse;
}

th, td {
    padding: 10px;
    border-bottom: 1px solid #ddd;
    text-align: left;
    white-space: nowrap;
}

.muted, small { color: #667; }
.right { text-align: right; }

/* Tablet */
@media (max-width: 1000px) {
    main {
        padding: 18px;
    }

    .grid, .cards {
        grid-template-columns: repeat(2, minmax(0, 1fr));
    }
}

/* Mobile */
@media (max-width: 700px) {
    body {
        font-size: 14px;
    }

    main {
        padding: 12px;
    }

    nav {
        padding: 12px;
        gap: 12px;
    }

    nav form {
        margin-left: 0;
        width: 100%;
    }

    nav a {
        font-size: 14px;
    }

    .grid, .cards {
        grid-template-columns: minmax(0, 1fr);
        gap: 10px;
    }

    .panel {
        padding: 14px;
        margin: 10px 0;
    }

    .card {
        padding: 14px;
    }

    .big {
        font-size: 22px;
    }

    h1 { font-size: 23px; }
    h2 { font-size: 20px; }
    h3 { font-size: 17px; }

    button, .linkbtn {
        min-height: 44px;
    }

    .tablewrap table {
        min-width: 600px;
    }
}

/* Small phones */
@media (max-width: 380px) {
    main {
        padding: 8px;
    }

    .panel {
        padding: 11px;
    }

    nav {
        gap: 9px;
    }
}

/* Navigation layout */
.nav-brand {
    white-space: nowrap;
    font-size: 18px;
}

.nav-links {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 4px;
}

.nav-search {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-left: auto;
    min-width: 0;
}

.nav-search input {
    width: 190px;
    min-width: 0;
}

.nav-search button {
    white-space: nowrap;
}

.nav-branch {
    display: flex;
    align-items: center;
    gap: 6px;
}

.nav-branch select,
.nav-mobile-branch select {
    width: auto;
    max-width: 150px;
}

.nav-more {
    display: none;
    position: relative;
}

.nav-more summary {
    list-style: none;
    cursor: pointer;
    color: white;
    font-size: 30px;
    font-weight: bold;
    padding: 0 10px;
}

.nav-more summary::-webkit-details-marker {
    display: none;
}

.nav-dropdown {
    position: absolute;
    right: 0;
    top: 42px;
    z-index: 1000;
    width: 230px;
    max-height: 70vh;
    overflow-y: auto;
    background: white;
    border-radius: 10px;
    padding: 10px;
    box-shadow: 0 5px 20px #0003;
    display: flex;
    flex-direction: column;
    gap: 4px;
}

.nav-dropdown a {
    color: #17324d;
    padding: 11px;
    border-radius: 6px;
}

.nav-dropdown a:hover {
    background: #eaf3fb;
}

.nav-mobile-branch {
    display: none;
}

/* Mobile navigation */
@media (max-width: 700px) {
    nav {
        padding: 10px;
        gap: 8px;
        flex-wrap: nowrap;
    }

    .nav-brand {
        font-size: 14px;
        max-width: 125px;
        white-space: normal;
    }

    .nav-links {
        display: none;
    }

    .nav-branch {
        display: none;
    }

    .nav-search {
        flex: 1;
        width: auto;
        margin-left: auto;
    }

    .nav-search input {
        width: 100%;
        max-width: none;
        font-size: 13px;
        padding: 9px;
    }

    .nav-search button {
        font-size: 13px;
        padding: 9px;
    }

    .nav-more {
        display: block;
        flex-shrink: 0;
    }

    .nav-mobile-branch {
        display: block;
        padding: 10px;
        border-top: 1px solid #ddd;
    }

    .nav-mobile-branch select {
        width: 100%;
        max-width: 100%;
        margin-top: 8px;
    }
}
'''

    return f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title><style>{css}</style></head><body>{nav}<main>{body}</main>{render_lion_loader()}</body></html>'

def send_html(h,html,status=200):
    data=html.encode(); h.send_response(status); h.send_header('Content-Type','text/html; charset=utf-8'); h.send_header('Content-Length',str(len(data))); h.end_headers(); h.wfile.write(data)
def redirect(h,path): h.send_response(303); h.send_header('Location',path); h.end_headers()
def form_data(h):
    n=int(h.headers.get('Content-Length','0')); raw=h.rfile.read(n).decode(); return {k:v[0] for k,v in parse_qs(raw,keep_blank_values=True).items()}

def active_balance(c,lid):
    r=c.execute('SELECT l.total_payable-COALESCE((SELECT SUM(amount) FROM payments p WHERE p.loan_id=l.id),0) bal FROM loans l WHERE l.id=?',(lid,)).fetchone(); return money(r['bal'] if r else 0)

def arrears_info(c,loan,today=None):
    today=date.fromisoformat(today) if isinstance(today,str) else (today or date.today())
    sched=c.execute('SELECT due_date,expected FROM schedules WHERE loan_id=? AND due_date<=? ORDER BY due_date',(loan['id'],today.isoformat())).fetchall()
    pays=c.execute('SELECT payment_date,amount FROM payments WHERE loan_id=? AND payment_date<=? ORDER BY payment_date,id',(loan['id'],today.isoformat())).fetchall()
    cum = 0.0; paid_cum = 0.0; pi = 0
    streak = 0; maxstreak = 0; missed_month = 0; month = today.strftime('%Y-%m')
    for s in sched:
        cum += float(s['expected'])
        due = s['due_date']
        while pi < len(pays) and pays[pi]['payment_date'] <= due:
            paid_cum += float(pays[pi]['amount'])
            pi += 1
        behind = (cum - paid_cum) > 0.005
        if behind:
            streak += 1
        else:
            streak = 0
        if streak > maxstreak:
            maxstreak = streak
        if due.startswith(month) and behind:
            missed_month += 1
    return maxstreak, missed_month

XLSX_NS='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
REL_NS='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'

def xlsx_colnum(ref):
    letters=''.join(ch for ch in ref if ch.isalpha()).upper(); n=0
    for ch in letters: n=n*26+(ord(ch)-64)
    return n

def excel_date(v):
    if v is None or str(v).strip()=='': return ''
    x=str(v).strip()
    try:
        if x.replace('.','',1).isdigit() and float(x)>20000:
            return (date(1899,12,30)+timedelta(days=float(x))).isoformat()
    except Exception: pass
    return x[:10] if len(x)>=10 and x[4]=='-' and x[7]=='-' else x

def read_xlsx(data):
    z=zipfile.ZipFile(io.BytesIO(data)); shared=[]
    if 'xl/sharedStrings.xml' in z.namelist():
        root=ET.fromstring(z.read('xl/sharedStrings.xml'))
        for si in root.findall(XLSX_NS+'si'): shared.append(''.join(t.text or '' for t in si.iter(XLSX_NS+'t')))
    wb=ET.fromstring(z.read('xl/workbook.xml')); rels=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
    relmap={r.attrib['Id']:r.attrib['Target'] for r in rels}; out={}
    for sh in wb.find(XLSX_NS+'sheets'):
        rid=sh.attrib.get(REL_NS+'id'); target=relmap[rid]
        target=target.lstrip('/')
        if not target.startswith('xl/'): target='xl/'+target
        root=ET.fromstring(z.read(target)); rows=[]
        for row in root.findall('.//'+XLSX_NS+'row'):
            vals={}
            for cell in row.findall(XLSX_NS+'c'):
                col=xlsx_colnum(cell.attrib.get('r','')); typ=cell.attrib.get('t'); v=cell.find(XLSX_NS+'v'); val=''
                if typ=='inlineStr': val=''.join(t.text or '' for t in cell.iter(XLSX_NS+'t'))
                elif v is not None:
                    raw=v.text or ''
                    if typ=='s':
                        try: val=shared[int(raw)]
                        except Exception: val=raw
                    elif typ=='b': val='TRUE' if raw=='1' else 'FALSE'
                    else: val=raw
                vals[col]=val
            if vals:
                maxc=max(vals); rows.append([vals.get(i,'') for i in range(1,maxc+1)])
        out[sh.attrib['name']]=rows
    return out

def xlsx_col_letter(idx):
    s = ''
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        s = chr(65 + rem) + s
    return s


def build_xlsx_bytes(sheets):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        ct_sheets = ''.join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr('[Content_Types].xml', (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f'{ct_sheets}</Types>'
        ))
        zf.writestr('_rels/.rels', (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>'
        ))
        wb_sheets = ''.join(
            f'<sheet name="{escape(name[:31], quote=True)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _, _) in enumerate(sheets, 1)
        )
        zf.writestr('xl/workbook.xml', (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{wb_sheets}</sheets></workbook>'
        ))
        wb_rels = ''.join(
            f'<Relationship Id="rId{i}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr('xl/_rels/workbook.xml.rels', (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{wb_rels}</Relationships>'
        ))

        for i, (_, headers, rows) in enumerate(sheets, 1):
            all_rows = [headers] + list(rows)
            xml_rows = []
            for r_idx, row in enumerate(all_rows, 1):
                cells = []
                for c_idx, val in enumerate(row, 1):
                    ref = f'{xlsx_col_letter(c_idx)}{r_idx}'
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                    else:
                        txt = '' if val is None else str(val)
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(txt)}</t></is></c>')
                xml_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            zf.writestr(f'xl/worksheets/sheet{i}.xml', (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
            ))
    return buf.getvalue()

def multipart_data(h):
    n=int(h.headers.get('Content-Length','0')); raw=h.rfile.read(n); ctype=h.headers.get('Content-Type','')
    if 'multipart/form-data' not in ctype: return {},None,None
    msg=BytesParser(policy=policy.default).parsebytes(b'Content-Type: '+ctype.encode()+b'\r\nMIME-Version: 1.0\r\n\r\n'+raw)
    fields={}; file_name=None; file_data=None
    for part in msg.iter_parts():
        name=part.get_param('name', header='content-disposition')
        fn=part.get_filename()
        if fn:
            file_name=fn; file_data=part.get_payload(decode=True)
        elif name:
            payload=part.get_payload(decode=True) or b''; fields[name]=payload.decode('utf-8','ignore')
    return fields,file_name,file_data

def row_dict(headers,row):
    vals=list(row)+['']*max(0,len(headers)-len(row)); return {h:str(vals[i]).strip() for i,h in enumerate(headers)}

def required_sheet(data,name,headers):
    rows=data.get(name)
    if rows is None: return [], [f'Missing sheet: {name}']
    if not rows: return [], [f'Sheet {name} is empty.']
    got=[str(x).strip() for x in rows[0]]
    if got!=headers: return [], [f'{name}: headers do not match template. Expected: {", ".join(headers)}']
    return [row_dict(headers,r) for r in rows[1:] if any(str(x).strip() for x in r)], []

def validate_legacy(data,c):
    specs={'Branches':['Branch_Code','Branch_Name','Address','Manager'],'Customers':['Customer_Code','Customer_Name','Branch_Code','Mobile','WhatsApp','Address','Notes'],'Loans':['Loan_Ref','Customer_Code','Loan_Amount','Interest_Type','Interest_Rate','Total_Payable','Start_Date','Duration_Days','Frequency','Status','Loan_Type','Parent_Loan_Ref','Opening_Balance','New_Cash_Amount'],'Collections':['Payment_Ref','Loan_Ref','Payment_Date','Amount','Mode','Reference','Notes'],'Expenses':['Expense_Ref','Expense_Date','Branch_Code','Category','Amount','Mode','Description','Employee','Frequency']}
    result={}; errors=[]
    for name,headers in specs.items(): result[name],errs=required_sheet(data,name,headers); errors+=errs
    if errors: return result,errors
    cust_codes=set(); loan_refs=set(); pay_refs=set(); exp_refs=set()
    existing_cust={x['legacy_code'] for x in c.execute('SELECT legacy_code FROM customers WHERE legacy_code IS NOT NULL').fetchall()}
    existing_loan={x['legacy_ref'] for x in c.execute('SELECT legacy_ref FROM loans WHERE legacy_ref IS NOT NULL').fetchall()}
    for i,r in enumerate(result['Customers'],2):
        code=r['Customer_Code']; name=r['Customer_Name']
        if not code or not name: errors.append(f'Customers row {i}: Customer_Code and Customer_Name are required.')
        if code in cust_codes: errors.append(f'Customers row {i}: duplicate Customer_Code {code}.')
        cust_codes.add(code)
    for i,r in enumerate(result['Loans'],2):
        ref=r['Loan_Ref']; cc=r['Customer_Code']
        if not ref or not cc: errors.append(f'Loans row {i}: Loan_Ref and Customer_Code are required.')
        if ref in loan_refs: errors.append(f'Loans row {i}: duplicate Loan_Ref {ref}.')
        loan_refs.add(ref)
        if cc not in cust_codes and cc not in existing_cust: errors.append(f'Loans row {i}: Customer_Code {cc} not found in Customers sheet or existing database.')
        try:
            if float(r['Loan_Amount'])<=0 or float(r['Total_Payable'])<=0 or int(float(r['Duration_Days']))<=0: raise ValueError
        except: errors.append(f'Loans row {i}: Loan_Amount, Total_Payable and Duration_Days must be positive numbers.')
        try:
            if str(r['Start_Date']).strip().lower() not in {'na','n/a'}: date.fromisoformat(excel_date(r['Start_Date']))
        except: errors.append(f'Loans row {i}: invalid Start_Date {r["Start_Date"]}.')
        if r['Interest_Type'] not in ('Flat Interest','Percentage','Flat Total','Reducing Balance'): errors.append(f'Loans row {i}: invalid Interest_Type.')
        if r['Frequency'] not in ('Daily','Weekly','Monthly'): errors.append(f'Loans row {i}: invalid Frequency.')
        if r['Status'] not in ('ACTIVE','CLOSED','ROLLED_OVER'): errors.append(f'Loans row {i}: invalid Status.')
        if r['Loan_Type'] not in ('ORIGINAL','TOPUP'): errors.append(f'Loans row {i}: Loan_Type must be ORIGINAL or TOPUP.')
    for i,r in enumerate(result['Collections'],2):
        ref=r['Payment_Ref']; lr=r['Loan_Ref']
        if not ref or not lr: errors.append(f'Collections row {i}: Payment_Ref and Loan_Ref are required.')
        if ref in pay_refs: errors.append(f'Collections row {i}: duplicate Payment_Ref {ref}.')
        pay_refs.add(ref)
        if lr not in loan_refs and lr not in existing_loan: errors.append(f'Collections row {i}: Loan_Ref {lr} not found in Loans sheet or existing database.')
        try:
            None if str(r['Payment_Date']).strip().lower() in {'na','n/a'} else date.fromisoformat(excel_date(r['Payment_Date']))
            if float(r['Amount'])<=0: raise ValueError
        except: errors.append(f'Collections row {i}: Payment_Date and Amount are invalid.')
        if r['Mode'] not in ('Cash','UPI','Bank','Other'): errors.append(f'Collections row {i}: invalid Mode.')
    for i,r in enumerate(result['Expenses'],2):
        if not r['Expense_Ref'] or not r['Expense_Date'] or not r['Category']: errors.append(f'Expenses row {i}: Expense_Ref, Expense_Date and Category are required.')
        if r['Expense_Ref'] in exp_refs: errors.append(f'Expenses row {i}: duplicate Expense_Ref {r["Expense_Ref"]}.')
        exp_refs.add(r['Expense_Ref'])
        try:
            None if str(r['Expense_Date']).strip().lower() in {'na','n/a'} else date.fromisoformat(excel_date(r['Expense_Date']))
            if float(r['Amount'])<=0: raise ValueError
        except: errors.append(f'Expenses row {i}: Expense_Date and Amount are invalid.')
        if r['Mode'] not in ('Cash','UPI','Bank','Other'): errors.append(f'Expenses row {i}: invalid Mode.')
        if r['Frequency'] not in ('One-time','Daily','Monthly'): errors.append(f'Expenses row {i}: invalid Frequency.')
    return result,errors

def rebuild_schedule_paid(c, loan_id):
    pays = c.execute(
        'SELECT payment_date, amount, id FROM payments WHERE loan_id=? ORDER BY payment_date, id',
        (loan_id,)
    ).fetchall()
    sched = c.execute(
        'SELECT id, expected FROM schedules WHERE loan_id=? ORDER BY due_date, id',
        (loan_id,)
    ).fetchall()

    paid_by_id = {s['id']: 0.0 for s in sched}
    for p in pays:
        rem = float(p['amount'])
        for s in sched:
            need = max(0.0, float(s['expected']) - paid_by_id[s['id']])
            add = min(rem, need)
            if add > 0:
                paid_by_id[s['id']] = money(paid_by_id[s['id']] + add)
                rem -= add
            if rem <= 0.005:
                break

    if isinstance(c, TursoConn):
        stmts = [('UPDATE schedules SET paid=0 WHERE loan_id=?', (loan_id,))]
        for sid, val in paid_by_id.items():
            stmts.append(('UPDATE schedules SET paid=? WHERE id=?', (val, sid)))
        for i in range(0, len(stmts), 200):
            c.execute_batch(stmts[i:i + 200])
    else:
        c.execute('UPDATE schedules SET paid=0 WHERE loan_id=?', (loan_id,))
        for sid, val in paid_by_id.items():
            c.execute('UPDATE schedules SET paid=? WHERE id=?', (val, sid))

def delete_entity(c, entity, row_id, d=None):
    d = d or {}
    row_id = int(row_id)
    if entity == 'payment':
        pay = c.execute('SELECT id, loan_id, amount FROM payments WHERE id=?', (row_id,)).fetchone()
        if not pay:
            return False, 'Payment not found.'
        loan_id = pay['loan_id']
        if isinstance(c, TursoConn):
            c.execute_batch([('DELETE FROM payments WHERE id=?', (row_id,))])
        else:
            c.execute('DELETE FROM payments WHERE id=?', (row_id,))
        rebuild_schedule_paid(c, loan_id)
        audit(c, 'DELETE', 'PAYMENT', row_id, f'loan_id={loan_id};amount={pay["amount"]}')
        return True, 'Payment deleted and schedule recalculated.'

    if entity == 'loan':
        loan = c.execute('SELECT id, legacy_ref FROM loans WHERE id=?', (row_id,)).fetchone()
        if not loan:
            return False, 'Loan not found.'
        stmts = [
            ('DELETE FROM schedules WHERE loan_id=?', (row_id,)),
            ('DELETE FROM payments WHERE loan_id=?', (row_id,)),
            ('DELETE FROM loans WHERE id=?', (row_id,)),
        ]
        if isinstance(c, TursoConn):
            c.execute_batch(stmts)
        else:
            for sql, params in stmts:
                c.execute(sql, params)
        audit(c, 'DELETE', 'LOAN', row_id, f'legacy_ref={loan["legacy_ref"]}')
        return True, 'Loan and its schedule/payments deleted.'

    if entity == 'customer':
        force = str(d.get('force') or d.get('cascade') or '').strip().lower() in ('1', 'true', 'yes', 'on')
        has_loans = c.execute('SELECT 1 FROM loans WHERE customer_id=? LIMIT 1', (row_id,)).fetchone()
        if has_loans and not force:
            return False, 'Cannot delete customer with existing loans. Check Force to wipe customer and imported loans.'
        loan_ids = [r['id'] for r in c.execute('SELECT id FROM loans WHERE customer_id=?', (row_id,)).fetchall()]
        stmts = [('DELETE FROM payments WHERE customer_id=?', (row_id,))]
        if loan_ids:
            placeholders = ','.join('?' for _ in loan_ids)
            stmts.append((f'DELETE FROM schedules WHERE loan_id IN ({placeholders})', tuple(loan_ids)))
            stmts.append((f'DELETE FROM payments WHERE loan_id IN ({placeholders})', tuple(loan_ids)))
        stmts.extend([
            ('DELETE FROM loans WHERE customer_id=?', (row_id,)),
            ('DELETE FROM customers WHERE id=?', (row_id,)),
        ])
        if isinstance(c, TursoConn):
            c.execute_batch(stmts)
        else:
            for sql, params in stmts:
                c.execute(sql, params)
        audit(c, 'CASCADE_DELETE' if force else 'DELETE', 'CUSTOMER', row_id, f'loans={len(loan_ids)}')
        return True, 'Customer and associated loans/payments deleted.' if force else 'Customer deleted.'

    if entity == 'branch':
        d = d or {}
        force = str(d.get('force') or d.get('cascade') or '').strip().lower() in ('1', 'true', 'yes', 'on')
        if not force:
            blocked = (
                c.execute('SELECT 1 FROM customers WHERE branch_id=? LIMIT 1', (row_id,)).fetchone()
                or c.execute('SELECT 1 FROM loans WHERE branch_id=? LIMIT 1', (row_id,)).fetchone()
                or c.execute('SELECT 1 FROM payments WHERE branch_id=? LIMIT 1', (row_id,)).fetchone()
                or c.execute('SELECT 1 FROM expenses WHERE branch_id=? LIMIT 1', (row_id,)).fetchone()
                or c.execute('SELECT 1 FROM users WHERE branch_id=? LIMIT 1', (row_id,)).fetchone()
            )
            if blocked:
                return False, 'Cannot delete branch while users, customers, loans, payments, or expenses reference it. Check Force to wipe imported data.'
            c.execute('DELETE FROM branches WHERE id=?', (row_id,))
            audit(c, 'DELETE', 'BRANCH', row_id, '')
            return True, 'Branch deleted.'

        cust_ids = [r['id'] for r in c.execute('SELECT id FROM customers WHERE branch_id=?', (row_id,)).fetchall()]
        loan_id_set = {r['id'] for r in c.execute('SELECT id FROM loans WHERE branch_id=?', (row_id,)).fetchall()}
        if cust_ids:
            cph = ','.join('?' for _ in cust_ids)
            loan_id_set.update(r['id'] for r in c.execute(f'SELECT id FROM loans WHERE customer_id IN ({cph})', tuple(cust_ids)).fetchall())
        loan_ids = sorted(loan_id_set)

        stmts = []
        if loan_ids:
            lph = ','.join('?' for _ in loan_ids)
            stmts.append((f'DELETE FROM schedules WHERE loan_id IN ({lph})', tuple(loan_ids)))
            stmts.append((f'DELETE FROM payments WHERE loan_id IN ({lph})', tuple(loan_ids)))
        if cust_ids:
            cph = ','.join('?' for _ in cust_ids)
            stmts.append((f'DELETE FROM payments WHERE customer_id IN ({cph})', tuple(cust_ids)))
            stmts.append((f'DELETE FROM loans WHERE customer_id IN ({cph})', tuple(cust_ids)))
        stmts.extend([
            ('DELETE FROM payments WHERE branch_id=?', (row_id,)),
            ('DELETE FROM loans WHERE branch_id=?', (row_id,)),
            ('DELETE FROM customers WHERE branch_id=?', (row_id,)),
            ('DELETE FROM expenses WHERE branch_id=?', (row_id,)),
            ('UPDATE users SET branch_id=NULL WHERE branch_id=?', (row_id,)),
            ('DELETE FROM branches WHERE id=?', (row_id,)),
        ])
        if isinstance(c, TursoConn):
            c.execute_batch(stmts)
        else:
            for sql, params in stmts:
                c.execute(sql, params)
        audit(c, 'CASCADE_DELETE', 'BRANCH', row_id, f'customers={len(cust_ids)},loans={len(loan_ids)}')
        return True, 'Branch and its imported records deleted.'

    if entity == 'all_branches':
        d = d or {}
        if (d.get('confirm_all') or '').strip() != 'DELETE ALL':
            return False, 'Confirmation mismatch. Type DELETE ALL to purge all branches.'
        counts = {
            'branches': c.execute('SELECT COUNT(*) AS n FROM branches').fetchone()['n'],
            'customers': c.execute('SELECT COUNT(*) AS n FROM customers').fetchone()['n'],
            'loans': c.execute('SELECT COUNT(*) AS n FROM loans').fetchone()['n'],
        }
        stmts = [
            ('DELETE FROM schedules', ()),
            ('DELETE FROM payments', ()),
            ('DELETE FROM loans', ()),
            ('DELETE FROM customers', ()),
            ('DELETE FROM expenses', ()),
            ('UPDATE users SET branch_id=NULL', ()),
            ('DELETE FROM branches', ()),
        ]
        if isinstance(c, TursoConn):
            c.execute_batch(stmts)
        else:
            for sql, params in stmts:
                c.execute(sql, params)
        audit(c, 'PURGE_ALL', 'BRANCH', 0, f"branches={counts['branches']},customers={counts['customers']},loans={counts['loans']}")
        return True, 'All branches and linked records deleted.'

    if entity == 'all_customers':
        d = d or {}
        if (d.get('confirm_all') or '').strip() != 'DELETE ALL':
            return False, 'Confirmation mismatch. Type DELETE ALL to purge all customers.'
        counts = {
            'customers': c.execute('SELECT COUNT(*) AS n FROM customers').fetchone()['n'],
            'loans': c.execute('SELECT COUNT(*) AS n FROM loans').fetchone()['n'],
        }
        stmts = [
            ('DELETE FROM schedules', ()),
            ('DELETE FROM payments', ()),
            ('DELETE FROM loans', ()),
            ('DELETE FROM customers', ()),
        ]
        if isinstance(c, TursoConn):
            c.execute_batch(stmts)
        else:
            for sql, params in stmts:
                c.execute(sql, params)
        audit(c, 'PURGE_ALL', 'CUSTOMER', 0, f"customers={counts['customers']},loans={counts['loans']}")
        return True, 'All customers and linked loans/payments deleted.'

    return False, 'Unknown delete target.'

def _import_date(val, fallback_today=False):
    parsed = _clean_date(val, default='N/A')
    if parsed == 'N/A':
        return 'N/A'
    if parsed is None:
        return date.today().isoformat() if fallback_today else 'N/A'
    return parsed

def import_legacy(data_bytes):
    data=read_xlsx(data_bytes); c=conn(); rows,errors=validate_legacy(data,c)
    if errors: c.close(); return False,errors,{k:len(v) for k,v in rows.items()}
    counts={'customers_added':0,'customers_existing':0,'loans_added':0,'loans_existing':0,'payments_added':0,'payments_existing':0,'expenses_added':0,'expenses_existing':0}
    try:
        brmap={r['code']:r['id'] for r in c.execute('SELECT code,id FROM branches').fetchall()}
        for r in rows['Branches']:
            code=_clean_cell(r['Branch_Code'], 'N/A').upper()
            if code not in brmap:
                cur=c.execute('INSERT INTO branches(code,name,address,manager) VALUES(?,?,?,?)',(code,_clean_cell(r['Branch_Name'], 'N/A'),_clean_cell(r['Address'], 'N/A'),_clean_cell(r['Manager'], 'N/A')))
                brmap[code]=cur.lastrowid; audit(c,'IMPORT','BRANCH',cur.lastrowid,f'code={code}')
        custmap={r['legacy_code']:r['id'] for r in c.execute('SELECT legacy_code,id FROM customers WHERE legacy_code IS NOT NULL').fetchall()}
        for r in rows['Customers']:
            if r['Customer_Code'] in custmap: counts['customers_existing']+=1; continue
            cur=c.execute('INSERT INTO customers(name,mobile,whatsapp,address,notes,branch_id,legacy_code) VALUES(?,?,?,?,?,?,?)',(_clean_cell(r['Customer_Name'], 'N/A'),_clean_cell(r['Mobile'], 'N/A'),_clean_cell(r['WhatsApp'], 'N/A'),_clean_cell(r['Address'], 'N/A'),_clean_cell(r['Notes'], 'N/A'),brmap[_clean_cell(r['Branch_Code'], 'N/A').upper()],r['Customer_Code']))
            custmap[r['Customer_Code']]=cur.lastrowid; counts['customers_added']+=1; audit(c,'IMPORT','CUSTOMER',cur.lastrowid,f'legacy_code={r["Customer_Code"]}')
        loanmap={r['legacy_ref']:r['id'] for r in c.execute('SELECT legacy_ref,id FROM loans WHERE legacy_ref IS NOT NULL').fetchall()}
        deferred_loans = []
        for r in rows['Loans']:
            if r['Loan_Ref'] in loanmap: counts['loans_existing']+=1; continue
            cc=custmap[r['Customer_Code']]; cust=c.execute('SELECT branch_id FROM customers WHERE id=?',(cc,)).fetchone(); bid=cust['branch_id']
            amount=_clean_num(r['Loan_Amount'], 0.0); total=_clean_num(r['Total_Payable'], 0.0); days=max(1, _clean_num(r['Duration_Days'], 1, as_int=True))
            raw_start=_import_date(r['Start_Date'], fallback_today=True)
            start=date.fromisoformat(raw_start) if raw_start != 'N/A' else date.today()
            daily=money(total/days); end=(start+timedelta(days=days-1)).isoformat()
            lt=_clean_cell(r['Loan_Type'], 'ORIGINAL'); opening=_clean_num(r['Opening_Balance'], 0.0); newcash=_clean_num(r['New_Cash_Amount'], 0.0)
            cycle=money(opening+newcash) if lt=='TOPUP' else money(amount); parent=None
            parent_ref = _clean_cell(r['Parent_Loan_Ref'], 'N/A') if r['Parent_Loan_Ref'] else 'N/A'
            if parent_ref != 'N/A':
                parent = loanmap.get(parent_ref)
                if not parent:
                    deferred_loans.append(r)
                    continue
            sql='INSERT INTO loans(customer_id,branch_id,amount,interest_type,interest_rate,total_payable,daily_due,start_date,end_date,duration_days,frequency,status,loan_type,parent_loan_id,opening_balance,new_cash_amount,cycle_base,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
            cur=c.execute(sql,(cc,bid,amount,_clean_cell(r['Interest_Type'], 'N/A'),_clean_num(r['Interest_Rate'], 0.0),total,daily,start.isoformat(),end,days,_clean_cell(r['Frequency'], 'N/A'),_clean_cell(r['Status'], 'ACTIVE'),lt,parent,opening,newcash,cycle,r['Loan_Ref']))
            lid=cur.lastrowid; loanmap[r['Loan_Ref']]=lid; counts['loans_added']+=1
            sched_rows = [
                (lid, (start + timedelta(days=i)).isoformat(), daily if i < days - 1 else money(total - daily * (days - 1)))
                for i in range(days)
            ]
            c.executemany('INSERT INTO schedules(loan_id,due_date,expected,paid) VALUES(?,?,?,0)', sched_rows)
            audit(c,'IMPORT','LOAN',lid,f'legacy_ref={r["Loan_Ref"]};amount={amount};total={total}')

        _pending = deferred_loans
        while _pending:
            _next_pending = []
            _progressed = False
            for r in _pending:
                parent_ref = _clean_cell(r['Parent_Loan_Ref'], 'N/A')
                parent = loanmap.get(parent_ref)
                if not parent:
                    _next_pending.append(r)
                    continue
                raw_start = _import_date(r['Start_Date'], fallback_today=True)
                start = date.fromisoformat(raw_start) if raw_start != 'N/A' else date.today()
                days = max(1, _clean_num(r['Duration_Days'], 1, as_int=True))
                amount = _clean_num(r['Loan_Amount'], 0.0)
                total = _clean_num(r['Total_Payable'], 0.0)
                daily = money(total / days); end = (start + timedelta(days=days - 1)).isoformat()
                lt = _clean_cell(r['Loan_Type'], 'ORIGINAL'); opening = _clean_num(r['Opening_Balance'], 0.0); newcash = _clean_num(r['New_Cash_Amount'], 0.0)
                cycle = money(opening + newcash) if lt == 'TOPUP' else money(amount)
                cc = custmap[r['Customer_Code']]; cust = c.execute('SELECT branch_id FROM customers WHERE id=?', (cc,)).fetchone(); bid = cust['branch_id']
                sql='INSERT INTO loans(customer_id,branch_id,amount,interest_type,interest_rate,total_payable,daily_due,start_date,end_date,duration_days,frequency,status,loan_type,parent_loan_id,opening_balance,new_cash_amount,cycle_base,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
                cur=c.execute(sql,(cc,bid,amount,_clean_cell(r['Interest_Type'], 'N/A'),_clean_num(r['Interest_Rate'], 0.0),total,daily,start.isoformat(),end,days,_clean_cell(r['Frequency'], 'N/A'),_clean_cell(r['Status'], 'ACTIVE'),lt,parent,opening,newcash,cycle,r['Loan_Ref']))
                lid=cur.lastrowid; loanmap[r['Loan_Ref']]=lid; counts['loans_added']+=1
                sched_rows = [
                    (lid, (start + timedelta(days=i)).isoformat(), daily if i < days - 1 else money(total - daily * (days - 1)))
                    for i in range(days)
                ]
                c.executemany('INSERT INTO schedules(loan_id,due_date,expected,paid) VALUES(?,?,?,0)', sched_rows)
                audit(c, 'IMPORT', 'LOAN', lid, f'legacy_ref={r["Loan_Ref"]};amount={amount};total={total}')
                _progressed = True
            if not _progressed:
                bad = _next_pending[0]
                raise ValueError(f'Parent_Loan_Ref {bad["Parent_Loan_Ref"]} must be loaded before child top-up {bad["Loan_Ref"]}.')
            _pending = _next_pending
        paymap={r['legacy_ref']:r['id'] for r in c.execute('SELECT legacy_ref,id FROM payments WHERE legacy_ref IS NOT NULL').fetchall()}
        for r in rows['Collections']:
            if r['Payment_Ref'] in paymap: counts['payments_existing']+=1; continue
            lid=loanmap[r['Loan_Ref']]; loan=c.execute('SELECT customer_id,branch_id FROM loans WHERE id=?',(lid,)).fetchone()
            amt=_clean_num(r['Amount'], 0.0); pd=_import_date(r['Payment_Date'], fallback_today=False)
            cur=c.execute('INSERT INTO payments(loan_id,customer_id,branch_id,payment_date,amount,mode,reference,notes,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?)',(lid,loan['customer_id'],loan['branch_id'],pd,amt,_clean_cell(r['Mode'], 'N/A'),_clean_cell(r['Reference'], 'N/A'),_clean_cell(r['Notes'], 'N/A'),r['Payment_Ref']))
            counts['payments_added']+=1; audit(c,'IMPORT','PAYMENT',cur.lastrowid,f'legacy_ref={r["Payment_Ref"]};loan={r["Loan_Ref"]};amount={amt}')
        touched_loan_ids = {loanmap[r['Loan_Ref']] for r in rows['Collections'] if r['Loan_Ref'] in loanmap}
        for lid in touched_loan_ids: rebuild_schedule_paid(c, lid)
        expmap={r['legacy_ref']:r['id'] for r in c.execute('SELECT legacy_ref,id FROM expenses WHERE legacy_ref IS NOT NULL').fetchall()}
        for r in rows['Expenses']:
            if r['Expense_Ref'] in expmap: counts['expenses_existing']+=1; continue
            ed=_import_date(r['Expense_Date'], fallback_today=False)
            cur=c.execute('INSERT INTO expenses(branch_id,expense_date,category,amount,mode,description,employee,frequency,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?)',(brmap[_clean_cell(r['Branch_Code'], 'N/A').upper()],ed,_clean_cell(r['Category'], 'N/A'),_clean_num(r['Amount'], 0.0),_clean_cell(r['Mode'], 'N/A'),_clean_cell(r['Description'], 'N/A'),_clean_cell(r['Employee'], 'N/A'),_clean_cell(r['Frequency'], 'N/A'),r['Expense_Ref']))
            counts['expenses_added']+=1; audit(c,'IMPORT','EXPENSE',cur.lastrowid,f'legacy_ref={r["Expense_Ref"]};amount={r["Amount"]}')
        c.commit(); c.close(); return True,[],counts
    except Exception as e:
        c.rollback(); c.close(); return False,[str(e)],counts

def branch_from_request(path):
    v=parse_qs(urlparse(path).query).get('branch',[''])[0]
    return int(v) if v.isdigit() else None

def branch_name(c,bid):
    if not bid: return 'All Branches'
    r=c.execute('SELECT code,name FROM branches WHERE id=?',(bid,)).fetchone()
    return f'{r["code"]} — {r["name"]}' if r else 'All Branches'

def branch_clause(alias,bid):
    return f' AND {alias}.branch_id={int(bid)}' if bid else ''

ADMIN_ONLY_GET = {"/audit", "/backup", "/backup/download.db", "/backup/download.xlsx", "/branches"}
ADMIN_ONLY_POST = {"/branches", "/delete", "/legacy-import"}
ADMIN_ONLY_EXPORT = {"/export/payments.csv", "/export/expenses.csv", "/backup/download.xlsx"}


def _qparam(handler, key, default=""):
    q = getattr(handler, "req_q", None) or {}
    vals = q.get(key)
    return (vals[0] if vals else default).strip()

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

def effective_branch(user, requested_bid):
    if not user:
        return None
    if is_readonly_user(user):
        bid = user.get("branch_id")
        return int(bid) if bid is not None else -1
    if user.get("role") == "admin":
        return requested_bid
    return user.get("branch_id")

def is_readonly_user(user) -> bool:
    if not user:
        return False
    role = user["role"] if isinstance(user, dict) else getattr(user, "role", None)
    return str(role or "").strip().lower() == "branch_viewer"


_SESSION_CACHE = {}
_SESSION_TTL_SEC = 15.0

def _session_cache_invalidate(token):
    if token:
        _SESSION_CACHE.pop(token, None)

def current_user(handler):
    token = get_cookie(handler, SESSION_COOKIE)
    if not token:
        return None
    import time
    now_m = time.monotonic()
    cached = _SESSION_CACHE.get(token)
    if cached and cached[0] > now_m:
        return dict(cached[1])
    now_iso = datetime.utcnow().isoformat(timespec="seconds")
    c = conn()
    try:
        row = c.execute(
            """
            SELECT u.id, u.username, u.role, u.branch_id, u.active
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ? AND s.expires_at > ? AND u.active = 1
            """,
            (token, now_iso),
        ).fetchone()
        user_dict = dict(row) if row else None
        if user_dict:
            _SESSION_CACHE[token] = (now_m + _SESSION_TTL_SEC, user_dict)
        else:
            _SESSION_CACHE.pop(token, None)
        return dict(user_dict) if user_dict else None
    finally:
        c.close()

def show_login(handler, error=""):
    err_html = f'<div class="panel bad">{escape(error)}</div>' if error else ""
    body = f"""
    <style>
      .auth-wrap {{
        min-height: 100vh;
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        padding: 24px;
        background: radial-gradient(circle at top, #eef4ff 0%, #f4f6f9 55%, #edf1f6 100%);
      }}
      .auth-card {{
        width: 100%;
        max-width: 400px;
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 16px;
        padding: 32px 28px;
        box-shadow: 0 18px 40px -18px rgba(15, 23, 42, 0.22);
      }}
      .auth-badge {{
        display: inline-flex;
        align-items: center;
        gap: 6px;
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 0.06em;
        text-transform: uppercase;
        color: #1d4ed8;
        background: #eff6ff;
        border: 1px solid #dbeafe;
        padding: 4px 10px;
        border-radius: 999px;
        margin-bottom: 12px;
      }}
      .auth-title {{
        margin: 0;
        font-size: 24px;
        line-height: 1.2;
        font-weight: 700;
        color: #0f172a;
        letter-spacing: -0.02em;
      }}
      .auth-subtitle {{
        margin: 6px 0 22px;
        font-size: 13.5px;
        color: #64748b;
      }}
      .auth-field {{
        margin-bottom: 14px;
      }}
      .auth-field label {{
        display: block;
        font-size: 12.5px;
        font-weight: 600;
        color: #334155;
        margin-bottom: 6px;
      }}
      .auth-field input {{
        width: 100%;
        box-sizing: border-box;
        padding: 11px 13px;
        font-size: 14px;
        color: #0f172a;
        background: #f8fafc;
        border: 1px solid #cbd5e1;
        border-radius: 10px;
        outline: none;
        transition: border-color 0.15s, box-shadow 0.15s, background 0.15s;
      }}
      .auth-field input:focus {{
        background: #ffffff;
        border-color: #2563eb;
        box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.15);
      }}
      .auth-btn {{
        width: 100%;
        margin-top: 6px;
        padding: 11.5px 16px;
        font-size: 14.5px;
        font-weight: 600;
        color: #ffffff;
        background: linear-gradient(180deg, #2563eb 0%, #1d4ed8 100%);
        border: none;
        border-radius: 10px;
        cursor: pointer;
        box-shadow: 0 8px 18px -8px rgba(29, 78, 216, 0.65);
        transition: transform 0.1s, filter 0.15s;
      }}
      .auth-btn:hover {{
        filter: brightness(1.05);
      }}
      .auth-btn:active {{
        transform: translateY(1px);
      }}
      .auth-footer {{
        margin-top: 16px;
        text-align: center;
        font-size: 12px;
        color: #64748b;
        line-height: 1.55;
      }}
      .auth-footer a {{
        color: #334155;
        text-decoration: none;
        border-bottom: 1px solid #cbd5e1;
      }}
      .auth-footer a:hover {{
        color: #1d4ed8;
        border-color: #1d4ed8;
      }}
    </style>
    <div class="auth-wrap">
      <div class="auth-card">
        <div class="auth-badge">MicroLoan Manager</div>
        <h1 class="auth-title">Welcome to Loan Manager</h1>
        <p class="auth-subtitle">Sign in to manage branches, customers, and collections.</p>
        {err_html}
        <form method="post" action="/login">
          <div class="auth-field">
            <label for="username">Username</label>
            <input id="username" name="username" required autocomplete="username" placeholder="Enter your username">
          </div>
          <div class="auth-field">
            <label for="password">Password</label>
            <div style="display:flex;align-items:center;gap:8px;">
              <input id="password" type="password" name="password" required autocomplete="current-password" placeholder="Enter your password">
              <button type="button" id="toggle-pw" aria-label="Show password" style="padding:8px 12px;cursor:pointer;white-space:nowrap;">Show</button>
            </div>
            <script>(function(){{
              var b=document.getElementById("toggle-pw"),i=document.getElementById("password");
              if(!b||!i)return;
              b.addEventListener("click",function(){{
                var show=i.type==="password";
                i.type=show?"text":"password";
                b.textContent=show?"Hide":"Show";
                b.setAttribute("aria-label",show?"Hide password":"Show password");
              }});
            }})();</script>
          </div>
          <button type="submit" class="auth-btn">Sign In</button>
        </form>
      </div>
      <div class="auth-footer">
        Designed by <strong>Jayash Chauhan & Brother's</strong><br>
        For any help, contact: <a href="mailto:dev.chauhan.4284@gmail.com">dev.chauhan.4284@gmail.com</a>
      </div>
    </div>
    """
    send_html(handler, page("Login", body, show_nav=False))

def handle_login(handler, d):
    username = (d.get("username") or "").strip()
    password = d.get("password") or ""
    c = conn()
    try:
        user = c.execute(
            "SELECT id, username, password_hash, role, branch_id, active FROM users WHERE username=?",
            (username,),
        ).fetchone()
        if not user or not user["active"] or not verify_password(password, user["password_hash"]):
            show_login(handler, "Invalid username or password.")
            return
        token = secrets.token_urlsafe(32)
        expires = (datetime.utcnow() + timedelta(hours=SESSION_TTL_HOURS)).isoformat(timespec="seconds")
        c.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)", (token, user["id"], expires))
        # audit(c, "LOGIN", "user", user["id"], f"role={user['role']}")
        c.commit()
    finally:
        c.close()
    handler.send_response(303)
    set_session_cookie(handler, token, SESSION_TTL_HOURS * 3600)
    handler.send_header("Location", "/")
    handler.end_headers()

def handle_logout(handler):
    token = get_cookie(handler, SESSION_COOKIE)
    if token:
        c = conn()
        try:
            c.execute("DELETE FROM sessions WHERE token=?", (token,))
            c.commit()
        finally:
            c.close()
    handler.send_response(303)
    clear_session_cookie(handler)
    handler.send_header("Location", "/login")
    handler.end_headers()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        if self.path.split("?", 1)[0] == "/logout":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            self.end_headers()
            return
        p=urlparse(self.path)
        path = p.path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return
        if path == "/login":
            show_login(self)
            return
        user = current_user(self)
        if not user:
            redirect(self, "/login")
            return
        self.user = user
        if (path in ADMIN_ONLY_GET or path in ADMIN_ONLY_EXPORT) and user["role"] != "admin":
            send_html(self, page("Forbidden", '<div class="panel bad">Forbidden</div>', user=user), 403)
            return

        q=parse_qs(p.query)
        self.req_q = q

        try:
            routes={'/':self.dashboard,'/customers':self.customers,'/loans':self.loans,'/topups':lambda:self.topups(q.get('loan_id',[''])[0]),'/collections':self.collections,'/outstanding':self.outstanding,'/expenses':self.expenses,'/reports':self.reports,'/audit':self.audit,'/backup':self.backup,'/search':lambda:self.search(q.get('q',[''])[0]),'/flags/3day':lambda:self.flags('3'),'/flags/10day':lambda:self.flags('10'),'/legacy-import':self.legacy_import_page,'/legacy_template.xlsx':self.legacy_template,'/branches':self.branches}
            if path == "/branches" and is_readonly_user(user):
                return send_html(self, page("Forbidden", '<div class="panel bad">Branch directory is not available for read-only branch accounts.</div>', user=user), 403)
            if path in routes: return routes[path]()
            if path.startswith('/customer/') and path.endswith('/edit'):
                return self.edit_customer_page(int(path.split('/')[-2]))
            if path.startswith('/loan/'): return self.loan_detail(int(path.split('/')[-1]))
            if path=='/backup/download.db': return self.download_db_backup()
            if path=='/backup/download.xlsx': return self.download_excel_backup(q)
            if path=='/export/payments.csv': return self.export_csv('payments')
            if path=='/export/expenses.csv': return self.export_csv('expenses')
            send_html(self,page('404','<div class="panel bad"><h1>404</h1>Page not found.</div>', user=getattr(self, 'user', None)),404)
        except Exception as e: send_html(self,page('Error',f'<div class="panel bad"><h1>Application error</h1><pre>{escape(str(e))}</pre></div>', user=getattr(self, 'user', None)),500)
    def do_POST(self):
        path=urlparse(self.path).path
        try:
            if path=='/login':
                d=form_data(self)
                return handle_login(self, d)
            user = current_user(self)
            if not user:
                redirect(self, "/login")
                return
            self.user = user
            if is_readonly_user(user) and path != "/logout":
                return send_html(self, page("Forbidden", '<div class="panel bad">Read-only account: write actions are not permitted.</div>', user=user), 403)
            if path in ADMIN_ONLY_POST and user["role"] != "admin":
                return send_html(self, page("Forbidden", '<div class="panel bad">Admin access required.</div>', user=user), 403)
            if path=='/legacy-import': return self.handle_legacy_import()
            d=form_data(self)
            if path=='/logout': return handle_logout(self)
            if path=='/branches': return self.add_branch(d)
            if path=='/customers': return self.add_customer(d)
            if path=='/customers/edit': return self.update_customer(d)
            if path=='/customers/status': return self.set_customer_status(d)
            if path=='/loans': return self.add_loan(d)
            if path=='/collections': return self.add_payment(d)
            if path=='/topups': return self.add_topup(d)
            if path=='/expenses': return self.add_expense(d)
            if path == '/delete': return self.delete_record(d)
            redirect(self,'/')
        except Exception as e: send_html(self,page('Error',f'<div class="panel bad"><h1>Application error</h1><pre>{escape(str(e))}</pre></div>', user=getattr(self, 'user', None)),500)

    def dashboard(self):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); today=date.today().isoformat(); month=today[:7]; bname=branch_name(c,bid); where=branch_clause('l',bid)
        expected=c.execute(f"SELECT COALESCE(SUM(s.expected),0)x FROM schedules s JOIN loans l ON l.id=s.loan_id WHERE l.status='ACTIVE' AND s.due_date=?{where}",(today,)).fetchone()['x']
        collected=c.execute(f"SELECT COALESCE(SUM(p.amount),0)x FROM payments p JOIN loans l ON l.id=p.loan_id WHERE p.payment_date=?{where}",(today,)).fetchone()['x']
        outstanding=c.execute(f"SELECT COALESCE(SUM(l.total_payable-COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.loan_id=l.id),0)),0)x FROM loans l WHERE l.status='ACTIVE'{where}").fetchone()['x']
        disb=c.execute(f"SELECT COALESCE(SUM(CASE WHEN l.loan_type='TOPUP' THEN l.new_cash_amount ELSE l.amount END),0)x FROM loans l WHERE 1=1{where}").fetchone()['x']
        allcol=c.execute(f"SELECT COALESCE(SUM(p.amount),0)x FROM payments p JOIN loans l ON l.id=p.loan_id WHERE 1=1{where}",( )).fetchone()['x']
        exp_today=c.execute(f"SELECT COALESCE(SUM(e.amount),0)x FROM expenses e WHERE e.expense_date=?{branch_clause('e',bid)}",(today,)).fetchone()['x']
        exp_month=c.execute(f"SELECT COALESCE(SUM(e.amount),0)x FROM expenses e WHERE substr(e.expense_date,1,7)=?{branch_clause('e',bid)}",(month,)).fetchone()['x']
        active=c.execute(f"SELECT COUNT(*)x FROM loans l WHERE l.status='ACTIVE'{where}").fetchone()['x']
        flags3=sum(1 for l in c.execute(f"SELECT l.* FROM loans l WHERE l.status='ACTIVE' AND l.frequency='Daily'{where}").fetchall() if arrears_info(c,l)[0]>=3)
        flags10=sum(1 for l in c.execute(f"SELECT l.* FROM loans l WHERE l.status='ACTIVE' AND l.frequency='Daily'{where}").fetchall() if arrears_info(c,l)[1]>=10)
        rows=c.execute(f"SELECT s.*,l.id loan_id,cu.name FROM schedules s JOIN loans l ON l.id=s.loan_id JOIN customers cu ON cu.id=l.customer_id WHERE l.status='ACTIVE' AND s.due_date=?{where} ORDER BY s.id ASC, l.id ASC",(today,)).fetchall(); c.close()
        shortfall=max(0,money(expected-collected)); pct=(money(collected)/money(expected)*100 if expected else 0); qs=f'?branch={bid}' if bid else ''
        cards=[('Total Amount to Collect',fmt(outstanding),f'/outstanding{qs}'),('Today Expected',fmt(expected),f'/collections{qs}'),('Today Collected',fmt(collected),f'/collections{qs}'),('Today Shortfall',fmt(shortfall),f'/collections{qs}'),('Collection %',f'{pct:.1f}%',f'/collections{qs}'),('3-Day Red Flags',str(flags3),f'/flags/3day{qs}'),('10-Day Monthly Flags',str(flags10),f'/flags/10day{qs}'),('Today Expenses',fmt(exp_today),f'/expenses{qs}')]
        cards_html=''.join(f'<a class="card" href="{href}"><small>{escape(lbl)}</small><div class="big">{escape(val)}</div></a>' for lbl,val,href in cards)
        try:
            _tc = conn()
            try:
                today_m = today_customer_metrics(_tc, bid, today)
            finally:
                _tc.close()
        except Exception:
            today_m = {'fresh': 0, 'topup': 0, 'total': 0}
        today_card=(
            render_card_styles()
            + '<div class="card card-split">'
            + '<div class="card-meta"><small style="color:#64748b;font-weight:600;">Today New Customers</small>'
            + '<div class="big" style="margin:0;line-height:1.1;">' + str(today_m['total']) + '</div></div>'
            + '<div class="card-pills">'
            + '<a class="stat-pill" href="/customers?added=today&amp;type=fresh">Fresh: ' + str(today_m['fresh']) + '</a>'
            + '<a class="stat-pill" href="/topups?added=today">New Top-Up: ' + str(today_m['topup']) + '</a>'
            + '<a class="stat-pill stat-pill--open" href="/customers?added=today">Open</a>'
            + '</div></div>'
        )
        trs = ''.join(
            f'<tr><td><a href="/loans/{r["loan_id"]}">#{r["loan_id"]}</a></td>'
            f'<td>{escape(r["name"] or "")}</td>'
            f'<td>{escape(r["due_date"] or "")}</td>'
            f'<td>{fmt(r["expected_amount"] if "expected_amount" in r.keys() else 0)}</td>'
            f'<td>{fmt(r["paid_amount"] if "paid_amount" in r.keys() else 0)}</td>'
            f'<td><a class="linkbtn" href="/loans/{r["loan_id"]}">Open</a></td></tr>'
            for r in (locals().get('rows') or [])
        )
        bars_html = locals().get('bars_html') or (
            f'<div class="bar-row"><span>Collected</span><strong>{escape(fmt(collected))}</strong></div>'
            f'<div class="bar-row"><span>Outstanding</span><strong>{escape(fmt(outstanding))}</strong></div>'
            f'<div class="bar-row"><span>Expenses (Month)</span><strong>{escape(fmt(exp_month))}</strong></div>'
        )
        overview_panel = (
            '<div class="panel">'
            '<h2>Portfolio &amp; Cashflow Overview</h2>'
            '<div class="chart-box">'
            '<div class="chart-kpi"><small>Active Loans</small>'
            f'<div class="num">{active}</div>'
            '<span class="muted">Currently running accounts</span></div>'
            f'<div class="bar-list">{bars_html}</div>'
            '</div></div>'
        )
        body=(
            '<h1>Dashboard — ' + escape(bname) + '</h1>'
            + '<div class="cards">' + cards_html + '</div>'
            + today_card
            + overview_panel +
            '<div class="panel"><h2>Today&#39;s Expected Collection vs Actual</h2><div class="tablewrap"><table><tr><th>Loan</th><th>Customer</th><th>Due Date</th><th>Expected</th><th>Allocated Paid</th><th></th></tr>' + trs + '</table></div></div>'
            '<div class="panel"><h2>Legacy Data Migration</h2><p>Load existing customers, loans, historical collections and expenses from Excel.</p><a class="linkbtn" href="/legacy-import">Open Legacy Load</a> &nbsp; <a href="/legacy_template.xlsx">Download Excel Template</a></div>'
        )
        send_html(self,page('Dashboard',body,bid, user=getattr(self, 'user', None)))

    def branches(self):
        c=conn(); rows=c.execute('SELECT * FROM branches ORDER BY id ASC').fetchall(); c.close()
        trs=''.join(f'<tr><td>{escape(r["code"])}</td><td>{escape(r["name"])}</td><td>{escape(r["address"] or "")}</td><td>{escape(r["manager"] or "")}</td><td>{"Active" if r["active"] else "Inactive"}</td><td>{delete_form_html("branch", r["id"], "/branches", label="Delete", confirm_msg="Delete this branch? Blocked if customers or loans reference it.")}</td></tr>' for r in rows)
        body=f'<h1>Branch Master</h1><div class="panel"><p>Create and maintain branch master data.</p><form method="post" action="/branches" class="grid"><div><label>Branch Code*</label><input name="code" required></div><div><label>Branch Name*</label><input name="name" required></div><div><label>Address</label><input name="address"><label>Manager</label><input name="manager"><label>&nbsp;</label><button>Add Branch</button></div></form></div><div class="panel"><table><tr><th>Code</th><th>Name</th><th>Address</th><th>Manager</th><th>Status</th><th>Actions</th></tr>{trs}</table></div>'
        if (getattr(self, 'user', None) or {}).get('role') == 'admin':
            body += '<div class="panel" style="margin-top:12px">' + purge_all_html('branch', '/branches', 'Delete All Branches') + '</div>'
        send_html(self,page('Branches',body, user=getattr(self, 'user', None)))

    def add_branch(self,d):
        code=d.get('code','').strip().upper(); name=d.get('name','').strip()
        if not code or not name: return redirect(self,'/branches')
        c=conn(); cur=c.execute('INSERT INTO branches(code,name,address,manager) VALUES(?,?,?,?)',(code,name,d.get('address'),d.get('manager'))); audit(c,'CREATE','BRANCH',cur.lastrowid,f'code={code};name={name}'); c.commit(); c.close(); redirect(self,'/branches')

    def customers(self):
        added_filter = _qparam(self, "added")
        type_filter = _qparam(self, "type").lower()
        today_str = date.today().isoformat()
        query=parse_qs(urlparse(self.path).query)
        bid=branch_from_request(self.path)
        status_filter=query.get('status',['all'])[0]
        if status_filter not in ('all','active','inactive'): status_filter='all'
        c=conn(); bname=branch_name(c,bid); where=branch_clause('c',bid)
        status_where=" AND c.active=1" if status_filter=='active' else (" AND c.active=0" if status_filter=='inactive' else "")
        per_page = 25
        try:
            page_num = max(1, int((query.get('page', ['1'])[0] or '1')))
        except ValueError:
            page_num = 1
        u_cur = getattr(self, 'user', None)
        if is_readonly_user(u_cur) and u_cur.get('branch_id') is not None:
            brs=c.execute('SELECT id,code,name FROM branches WHERE id=?', (u_cur.get('branch_id'),)).fetchall()
        else:
            brs=c.execute('SELECT id,code,name FROM branches WHERE active=1 ORDER BY id ASC').fetchall()
        total_customers = c.execute(
            f'''SELECT COUNT(*) AS cnt FROM customers c WHERE 1=1{where}{status_where}'''
        ).fetchone()['cnt']
        total_pages = max(1, (total_customers + per_page - 1) // per_page)
        if page_num > total_pages:
            page_num = total_pages
        offset = (page_num - 1) * per_page
        rows=c.execute(f'''SELECT c.*,b.code branch_code FROM customers c
            LEFT JOIN branches b ON b.id=c.branch_id
            WHERE 1=1{where}{status_where} ORDER BY c.id ASC LIMIT ? OFFSET ?''', (per_page, offset)).fetchall()
        c.close()
        opts='<option value="" disabled selected>Select branch</option>'+''.join(f'<option value="{r["id"]}">{escape(r["code"])} — {escape(r["name"])}</option>' for r in brs)
        trs=[]
        for r in rows:
            status='Active' if r['active'] else 'Inactive'
            action=(f'<form method="post" action="/customers/status" style="display:inline">'
                    f'<input type="hidden" name="customer_id" value="{r["id"]}">'
                    f'<input type="hidden" name="active" value="{0 if r["active"] else 1}">'
                    f'<button class="{"danger" if r["active"] else ""}" type="submit">{"Deactivate" if r["active"] else "Reactivate"}</button></form>')
            trs.append(f'<tr><td>{escape(r["name"])}</td><td>{escape(r["branch_code"] or "")}</td>'
                       f'<td>{escape(r["mobile"] or "")}</td><td>{escape(r["whatsapp"] or "")}</td>'
                       f'<td>{escape(r["address"] or "")}</td><td>{escape(r["notes"] or "")}</td>'
                       f'<td><b class="{"ok" if r["active"] else "bad"}">{status}</b></td>'
                       f'<td><a class="linkbtn" href="/customer/{r["id"]}/edit">Edit</a> {action} {delete_form_html("customer", r["id"], "/customers", confirm_msg="Delete this customer?")}</td></tr>')
        trs=''.join(trs) or '<tr><td colspan="8">No customers match this filter.</td></tr>'
        filter_opts=''.join(f'<option value="{v}" {"selected" if status_filter==v else ""}>{label}</option>' for v,label in (('all','All customers'),('active','Active only'),('inactive','Inactive only')))
        filter_form=f'<form method="get" action="/customers" style="display:flex;gap:10px;align-items:center;max-width:360px"><label style="margin:0">Show status</label><select name="status" onchange="this.form.submit()">{filter_opts}</select><input type="hidden" name="page" value="1">'
        if bid: filter_form+=f'<input type="hidden" name="branch" value="{bid}">'
        filter_form+='</form>'
        def _cust_url(p_num):
            qs = [f'status={status_filter}', f'page={p_num}']
            if bid: qs.append(f'branch={bid}')
            return '/customers?' + '&'.join(qs)
        pager_links = []
        if page_num > 1:
            pager_links.append(f'<a class="linkbtn" href="{_cust_url(page_num - 1)}">Prev</a>')
        for p_num in range(max(1, page_num - 2), min(total_pages, page_num + 2) + 1):
            active_cls = ' class="linkbtn active"' if p_num == page_num else ' class="linkbtn"'
            pager_links.append(f'<a{active_cls} href="{_cust_url(p_num)}">{p_num}</a>')
        if page_num < total_pages:
            pager_links.append(f'<a class="linkbtn" href="{_cust_url(page_num + 1)}">Next</a>')
        pager_html = f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px"><span class="muted">Page {page_num} of {total_pages} ({total_customers} total)</span>{"".join(pager_links)}</div>'
        body=f'<h1>Customers — {escape(bname)}</h1><div class="panel"><form method="post" action="/customers" class="grid"><div><label>Name*</label><input name="name" required><label>Branch*</label><select name="branch_id" required>{opts}</select></div><div><label>Mobile</label><input name="mobile"><label>WhatsApp</label><input name="whatsapp"></div><div><label>Address</label><input name="address"><label>Notes</label><textarea name="notes"></textarea><label>&nbsp;</label><button>Add Customer</button></div></form><p class="muted">Branch is mandatory. Loans and collections inherit the customer branch.</p></div>{purge_all_html('customer', '/customers', 'Delete All Customers') if (getattr(self,'user',None) or {}).get('role')=='admin' else ''}<div class="panel"><h2>Customer Register</h2>{filter_form}<div class="tablewrap"><table><tr><th>Name</th><th>Branch</th><th>Mobile</th><th>WhatsApp</th><th>Address</th><th>Notes</th><th>Status</th><th>Actions</th></tr>{trs}</table></div>{pager_html}</div>'
        send_html(self,page('Customers',body,bid, user=getattr(self, 'user', None)))

    def edit_customer_page(self,cid):
        c=conn()
        customer=c.execute('SELECT * FROM customers WHERE id=?',(cid,)).fetchone()
        if not customer:
            c.close()
            return send_html(self,page('Customer Not Found','<div class="panel bad">Customer not found.</div>', user=getattr(self, 'user', None)),404)
            u = getattr(self, 'user', None)
            if u and u.get('role') != 'admin' and customer['branch_id'] != u.get('branch_id'):
                c.close()
                return send_html(self, page('Forbidden', '<div class="panel bad">Branch access denied.</div>', user=u), 403)
        u_cur = getattr(self, 'user', None)
        if is_readonly_user(u_cur) and u_cur.get('branch_id') is not None:
            branches=c.execute('SELECT id,code,name,active FROM branches WHERE id=?', (u_cur.get('branch_id'),)).fetchall()
        else:
            branches=c.execute('SELECT id,code,name,active FROM branches ORDER BY id ASC').fetchall()
        c.close()
        options=''.join(f'<option value="{b["id"]}" {"selected" if b["id"]==customer["branch_id"] else ""}>{escape(b["code"])} — {escape(b["name"])}{" (Inactive branch)" if not b["active"] else ""}</option>' for b in branches)
        body=f'''<h1>Edit Customer #{cid}</h1><div class="panel">
        <p>Customer status: <b>{"Active" if customer["active"] else "Inactive"}</b></p>
        <form method="post" action="/customers/edit" class="grid">
        <input type="hidden" name="customer_id" value="{cid}">
        <div><label>Name*</label><input name="name" value="{escape(customer["name"] or "",quote=True)}" required>
        <label>Branch*</label><select name="branch_id" required>{options}</select></div>
        <div><label>Mobile</label><input name="mobile" value="{escape(customer["mobile"] or "",quote=True)}">
        <label>WhatsApp</label><input name="whatsapp" value="{escape(customer["whatsapp"] or "",quote=True)}"></div>
        <div><label>Address</label><textarea name="address">{escape(customer["address"] or "")}</textarea>
        <label>Notes</label><textarea name="notes">{escape(customer["notes"] or "")}</textarea>
        <label>&nbsp;</label><button type="submit">Save Customer Changes</button></div>
        </form><div style="margin-top:12px">{delete_form_html("customer", cid, "/customers", label="Delete Customer", confirm_msg="Delete this customer? Blocked if they have existing loans.")}</div><p><a href="/customers">Back to Customers</a></p></div>'''
        send_html(self,page('Edit Customer',body, user=getattr(self, 'user', None)))

    def update_customer(self,d):
        cid=int(d.get('customer_id','0') or 0)
        name=d.get('name','').strip()
        try: bid=int(d.get('branch_id','0') or 0)
        except ValueError: bid=0
        if not cid or not name or not bid:
            return send_html(self,page('Invalid Customer','<div class="panel bad">Customer name and branch are required.</div>', user=getattr(self, 'user', None)),400)
        c=conn()
        old=c.execute('SELECT * FROM customers WHERE id=?',(cid,)).fetchone()
        branch=c.execute('SELECT id FROM branches WHERE id=?',(bid,)).fetchone()
        if not old or not branch:
            c.close()
            return send_html(self,page('Invalid Customer','<div class="panel bad">Customer or selected branch was not found.</div>', user=getattr(self, 'user', None)),404)
        new_values={'name':name,'branch_id':bid,'mobile':d.get('mobile','').strip(),
                    'whatsapp':d.get('whatsapp','').strip(),'address':d.get('address','').strip(),
                    'notes':d.get('notes','').strip()}
        old_values={key:old[key] for key in new_values}
        changed={key:{'from':old_values[key],'to':new_values[key]}
                 for key in new_values if old_values[key]!=new_values[key]}
        if changed:
            c.execute('''UPDATE customers SET name=?,branch_id=?,mobile=?,whatsapp=?,address=?,notes=?
                         WHERE id=?''',(new_values['name'],new_values['branch_id'],new_values['mobile'],
                         new_values['whatsapp'],new_values['address'],new_values['notes'],cid))
            audit(c,'EDIT','CUSTOMER',cid,json.dumps(changed,ensure_ascii=False,default=str))
        c.commit(); c.close()
        return redirect(self,'/customers')

    def set_customer_status(self,d):
        try:
            cid=int(d.get('customer_id','0') or 0)
            new_status=int(d.get('active','-1'))
        except ValueError:
            return send_html(self,page('Invalid Customer Status','<div class="panel bad">Invalid customer status request.</div>', user=getattr(self, 'user', None)),400)
        if not cid or new_status not in (0,1):
            return send_html(self,page('Invalid Customer Status','<div class="panel bad">Invalid customer status request.</div>', user=getattr(self, 'user', None)),400)
        c=conn(); customer=c.execute('SELECT id,name,active FROM customers WHERE id=?',(cid,)).fetchone()
        if not customer:
            c.close()
            return send_html(self,page('Customer Not Found','<div class="panel bad">Customer not found.</div>', user=getattr(self, 'user', None)),404)
        if int(customer['active'] or 0)!=new_status:
            c.execute('UPDATE customers SET active=? WHERE id=?',(new_status,cid))
            action='REACTIVATE' if new_status else 'DEACTIVATE'
            audit(c,action,'CUSTOMER',cid,f'name={customer["name"]};active={new_status}')
        c.commit(); c.close()
        return redirect(self,'/customers')

    def loans(self):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); bname=branch_name(c,bid); where=branch_clause('c',bid)
        customers=c.execute(f'SELECT c.*,b.code branch_code FROM customers c LEFT JOIN branches b ON b.id=c.branch_id WHERE c.active=1{where} ORDER BY c.id ASC').fetchall()
        page_num, per_page = _parse_page(self.path, default_per_page=25)
        loan_total = c.execute(f'''SELECT COUNT(*) x FROM loans l JOIN customers c ON c.id=l.customer_id WHERE 1=1{where}''').fetchone()['x']
        loan_pages = max(1, (loan_total + per_page - 1) // per_page); page_num = min(page_num, loan_pages); loan_offset = (page_num - 1) * per_page
        rows=c.execute(f'''SELECT l.*,c.name,b.code branch_code,COALESCE((SELECT SUM(amount) FROM payments p WHERE p.loan_id=l.id),0) paid FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id WHERE 1=1{where} ORDER BY l.id ASC LIMIT ? OFFSET ?''', (per_page, loan_offset)).fetchall(); c.close()
        opts=''.join(f'<option value="{r["id"]}">{escape(r["name"])} — {escape(r["branch_code"] or "")} — {escape(r["mobile"] or "")}</option>' for r in customers)
        is_admin = (getattr(self, "user", None) or {}).get("role") == "admin"
        def _loan_row(r):
            act = (
                f"<td>{delete_form_html('loan', r['id'], '/loans', label='Delete', confirm_msg='Delete loan #' + str(r['id']) + ' and its schedules/payments?')}</td>"
                if is_admin else ""
            )
            return (
                f"<tr><td><a href='/loan/{r["id"]}'>#{r["id"]}</a></td>"
                f"<td>{escape(r["name"])}</td><td>{escape(r["branch_code"] or "")}</td>"
                f"<td>{r["loan_type"]}</td>"
                f"<td>{fmt(r["amount"] if r["loan_type"]=="ORIGINAL" else r["new_cash_amount"])}</td>"
                f"<td>{fmt(r["total_payable"])}</td><td>{fmt(r["total_payable"]-r["paid"])}</td>"
                f"<td>{r["status"]}</td>{act}</tr>"
            )
        trs = "".join(_loan_row(r) for r in rows)
        js='''<script>function calc(){let a=parseFloat(document.getElementById('amount').value||0),t=document.getElementById('interest_type').value,r=parseFloat(document.getElementById('interest_rate').value||0),x=document.getElementById('total_payable');if(t==='Flat Interest')x.value=(a+r).toFixed(2);else if(t==='Percentage')x.value=(a+a*r/100).toFixed(2);}</script>'''
        action_th = '<th>Actions</th>' if is_admin else ''
        body=f'''<h1>Loans — {escape(bname)}</h1><div class="panel"><form method="post" action="/loans" class="grid"><div><label>Customer*</label><select name="customer_id" required>{opts}</select><label>Loan Amount*</label><input id="amount" name="amount" type="number" step="0.01" required oninput="calc()"><label>Interest Type*</label><select id="interest_type" name="interest_type" onchange="calc()"><option>Flat Interest</option><option>Percentage</option><option>Flat Total</option><option>Reducing Balance</option></select></div><div><label>Interest / Rate</label><input id="interest_rate" name="interest_rate" type="number" step="0.01" value="0" oninput="calc()"><label>Total Payable*</label><input id="total_payable" name="total_payable" type="number" step="0.01" required><label>Duration (days)*</label><input name="duration_days" type="number" min="1" required></div><div><label>Start Date*</label><input name="start_date" type="date" value="{date.today().isoformat()}" required><label>Frequency</label><select name="frequency"><option>Daily</option><option>Weekly</option><option>Monthly</option></select><label>&nbsp;</label><button>Create Loan</button><p class="muted">The loan branch is inherited from the selected customer.</p></div></form>{js}</div><div class="panel"><h2>Loan Register</h2><div class="tablewrap"><table><tr><th>Loan</th><th>Customer</th><th>Branch</th><th>Type</th><th>Cash</th><th>Total Payable</th><th>Balance</th><th>Status</th>{action_th}</tr>{trs}</table></div>{_pager_html(self.path, page_num, per_page, loan_total)}</div>'''
        send_html(self,page('Loans',body,bid, user=getattr(self, 'user', None)))

    def add_customer(self,d):
        if not d.get('name','').strip() or not d.get('branch_id'): return redirect(self,'/customers')
        bid=int(d['branch_id']); c=conn(); cur=c.execute('INSERT INTO customers(name,mobile,whatsapp,address,notes,branch_id) VALUES(?,?,?,?,?,?)',(d['name'].strip(),d.get('mobile'),d.get('whatsapp'),d.get('address'),d.get('notes'),bid)); audit(c,'CREATE','CUSTOMER',cur.lastrowid,f'{d["name"]};branch_id={bid}'); c.commit(); c.close(); redirect(self,'/customers')

    def add_loan(self,d):
        cid=int(d['customer_id']); amount=parse_amount(d,'amount'); it=d.get('interest_type','Flat Interest'); rate=parse_amount(d,'interest_rate'); supplied=parse_amount(d,'total_payable'); days=int(d['duration_days']); start=date.fromisoformat(d['start_date']); total=calc_total(amount,it,rate,supplied)
        if amount<=0 or days<=0 or total<=0: return redirect(self,'/loans')
        daily=money(total/days); end=start+timedelta(days=days-1); c=conn()
        cb=c.execute('SELECT branch_id,active FROM customers WHERE id=?',(cid,)).fetchone()
        if not cb or not cb['active']:
            c.close() 
            return send_html(self,page('Inactive Customer','<div class="panel bad">This customer is inactive. Reactivate the customer before creating a new loan.</div>', user=getattr(self, 'user', None)),409)
        bid=cb['branch_id']
        lid=c.execute('''INSERT INTO loans(customer_id,branch_id,amount,interest_type,interest_rate,total_payable,daily_due,start_date,end_date,duration_days,frequency,loan_type,new_cash_amount,cycle_base) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(cid,bid,amount,it,rate,total,daily,start.isoformat(),end.isoformat(),days,d.get('frequency','Daily'),'ORIGINAL',amount,amount)).lastrowid
        for i in range(days):
            exp=daily if i<days-1 else money(total-daily*(days-1)); c.execute('INSERT INTO schedules(loan_id,due_date,expected,paid) VALUES(?,?,?,0)',(lid,(start+timedelta(days=i)).isoformat(),exp))
        audit(c,'CREATE','LOAN',lid,f'amount={amount};type={it};rate={rate};total={total};days={days}'); c.commit(); c.close(); redirect(self,'/loans')

    def topups(self,loan_id=''):
        added_filter = _qparam(self, "added")
        today_str = date.today().isoformat()
        c=conn(); active=c.execute("SELECT l.*,c.name FROM loans l JOIN customers c ON c.id=l.customer_id WHERE l.status='ACTIVE' AND c.active=1 ORDER BY l.id ASC").fetchall(); selected=None
        if loan_id: selected=c.execute("SELECT l.*,c.name FROM loans l JOIN customers c ON c.id=l.customer_id WHERE l.id=? AND l.status='ACTIVE' AND c.active=1",(int(loan_id),)).fetchone()
        history=c.execute("SELECT t.*,c.name,p.id parent_id FROM loans t JOIN customers c ON c.id=t.customer_id LEFT JOIN loans p ON p.id=t.parent_loan_id WHERE t.loan_type='TOPUP' ORDER BY t.id ASC").fetchall(); c.close()
        if selected:
            bal=active_balance(conn(),selected['id'])
            form=f'''<div class="panel"><h2>New Top-Up for #{selected["id"]} — {escape(selected["name"])}</h2><p>Opening outstanding from previous cycle: <span class="calc">{fmt(bal)}</span></p><form method="post" action="/topups" class="grid"><input type="hidden" name="parent_loan_id" value="{selected["id"]}"><div><label>Opening Balance (carried forward)</label><input value="{bal:.2f}" disabled><label>New Top-Up Cash Requested*</label><input name="new_cash_amount" type="number" step="0.01" min="0.01" required></div><div><label>New Total Payable*</label><input name="total_payable" type="number" step="0.01" required><label>Duration (days)*</label><input name="duration_days" type="number" min="1" required></div><div><label>Start Date*</label><input name="start_date" type="date" value="{date.today().isoformat()}" required><label>Interest / note</label><input name="note" placeholder="Optional"><label>&nbsp;</label><button>Create Top-Up Cycle</button></div></form><p class="muted">Cycle base = carried-forward balance + new cash. Daily due = new Total Payable ÷ Duration. Previous loan becomes ROLLED_OVER to avoid double-counting.</p></div>'''
        else:
            form='<div class="panel"><h2>Select an active loan to top-up</h2><div class="tablewrap"><table><tr><th>Loan</th><th>Customer</th><th>Outstanding</th><th>Daily Due</th><th></th></tr>'+''.join(f'<tr><td>{_ref_pill("#", r["id"], variant="loan", href=f"/loan/{r['id']}")}</td><td>{escape(r["name"])}</td><td>{fmt(active_balance(conn(),r["id"]))}</td><td>{fmt(r["daily_due"])}</td><td><a class="linkbtn" href="/topups?loan_id={r["id"]}">Start Top-Up</a></td></tr>' for r in active)+'</table></div></div>'
        trs=''.join(f'<tr><td>{_ref_pill("#", r["id"], variant="loan", href=f"/loan/{r['id']}")}</td><td>{escape(r["name"])}</td><td>{_ref_pill("#", r["parent_id"], variant="loan", href=f"/loan/{r['parent_id']}")}</td><td>{fmt(r["opening_balance"])}</td><td>{fmt(r["new_cash_amount"])}</td><td>{fmt(r["cycle_base"])}</td><td>{fmt(r["total_payable"])}</td><td>{fmt(r["daily_due"])}</td><td>{r["status"]}</td></tr>' for r in history) or '<tr><td colspan="9">No top-ups yet.</td></tr>'
        body=f'<h1>Top-Ups</h1>{form}<div class="panel"><h2>Top-Up History</h2><div class="tablewrap"><table><tr><th>Top-Up</th><th>Customer</th><th>From Loan</th><th>Opening Balance</th><th>New Cash</th><th>Cycle Base</th><th>New Total Payable</th><th>Daily Due</th><th>Status</th></tr>{trs}</table></div></div>'
        send_html(self,page('Top-Ups',body, user=getattr(self, 'user', None)))

    def add_topup(self,d):
        parent=int(d['parent_loan_id']); newcash=parse_amount(d,'new_cash_amount'); total=parse_amount(d,'total_payable'); days=int(d['duration_days']); start=date.fromisoformat(d['start_date']); c=conn()
        old=c.execute('''SELECT l.* FROM loans l JOIN customers cu ON cu.id=l.customer_id WHERE l.id=? AND l.status='ACTIVE' AND cu.active=1''',(parent,)).fetchone()
        if not old or newcash<=0 or total<=0 or days<=0: c.close(); return redirect(self,'/topups')
        u=getattr(self,'user',None)
        if u and u.get('role')!='admin' and old['branch_id']!=u.get('branch_id'):
            c.close()
            return send_html(self,page('Forbidden','<div class="panel bad">Branch access denied.</div>',user=u),403)
        opening=active_balance(c,parent); base=money(opening+newcash); daily=money(total/days); end=start+timedelta(days=days-1)
        lid=c.execute('''INSERT INTO loans(customer_id,branch_id,amount,interest_type,interest_rate,total_payable,daily_due,start_date,end_date,duration_days,frequency,status,loan_type,parent_loan_id,opening_balance,new_cash_amount,cycle_base) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(old['customer_id'],old['branch_id'],newcash,'Top-Up Cycle',money(total-base),total,daily,start.isoformat(),end.isoformat(),days,'Daily','ACTIVE','TOPUP',parent,opening,newcash,base)).lastrowid
        for i in range(days):
            exp=daily if i<days-1 else money(total-daily*(days-1)); c.execute('INSERT INTO schedules(loan_id,due_date,expected,paid) VALUES(?,?,?,0)',(lid,(start+timedelta(days=i)).isoformat(),exp))
        c.execute("UPDATE loans SET status='ROLLED_OVER' WHERE id=?",(parent,)); audit(c,'CREATE','TOPUP',lid,f'parent={parent};opening={opening};new_cash={newcash};base={base};total={total};days={days};note={d.get("note","")}'); audit(c,'STATUS','LOAN',parent,f'ROLLED_OVER into top-up #{lid}'); c.commit(); c.close(); redirect(self,f'/loan/{lid}')

    def collections(self):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); bname=branch_name(c,bid); where=branch_clause('l',bid); page_num, per_page = _parse_page(self.path, default_per_page=25)
        all_active=c.execute(f'''SELECT l.id loan_id,c.name,l.daily_due,b.code branch_code FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id WHERE l.status='ACTIVE'{where} GROUP BY l.id ORDER BY l.id ASC''').fetchall()
        col_total = len(all_active)
        col_pages = max(1, (col_total + per_page - 1) // per_page); page_num = min(page_num, col_pages); col_offset = (page_num - 1) * per_page
        rows=c.execute(f'''SELECT l.id loan_id,c.name,l.total_payable,l.daily_due,COALESCE(SUM(p.amount),0) paid,b.code branch_code FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id LEFT JOIN payments p ON p.loan_id=l.id WHERE l.status='ACTIVE'{where} GROUP BY l.id ORDER BY l.id ASC LIMIT ? OFFSET ?''', (per_page, col_offset)).fetchall(); today=date.today().isoformat(); expected=c.execute(f"SELECT COALESCE(SUM(s.expected),0)x FROM schedules s JOIN loans l ON l.id=s.loan_id WHERE l.status='ACTIVE' AND s.due_date=?{where}",(today,)).fetchone()['x']; collected=c.execute(f"SELECT COALESCE(SUM(p.amount),0)x FROM payments p JOIN loans l ON l.id=p.loan_id WHERE p.payment_date=?{where}",(today,)).fetchone()['x']; c.close()
        opts=''.join(f'<option value="{r["loan_id"]}">#{r["loan_id"]} — {escape(r["name"])} — {escape(r["branch_code"] or "")} — Daily {fmt(r["daily_due"])}</option>' for r in all_active); trs=''.join(f'<tr><td>{_ref_pill("#", r["loan_id"], variant="pay", href=f"/loan/{r['loan_id']}")}</td><td>{escape(r["name"])}</td><td>{escape(r["branch_code"] or "")}</td><td>{fmt(r["total_payable"])}</td><td>{fmt(r["paid"])}</td><td>{fmt(r["total_payable"]-r["paid"])}</td></tr>' for r in rows)
        body=f'<h1>Collections — {escape(bname)}</h1><div class="cards"><div class="card"><small>Today Expected</small><div class="big">{fmt(expected)}</div></div><div class="card"><small>Today Collected</small><div class="big">{fmt(collected)}</div></div><div class="card"><small>Today Shortfall</small><div class="big">{fmt(max(0,expected-collected))}</div></div><div class="card"><small>Collection %</small><div class="big">{(collected/expected*100 if expected else 0):.1f}%</div></div></div><div class="panel"><form method="post" action="/collections" class="grid"><div><label>Loan*</label><select name="loan_id" required>{opts}</select><label>Amount*</label><input name="amount" type="number" step="0.01" min="0.01" required></div><div><label>Payment Date*</label><input name="payment_date" type="date" value="{today}" required><label>Mode</label><select name="mode"><option>Cash</option><option>UPI</option><option>Bank</option><option>Other</option></select></div><div><label>Reference</label><input name="reference"><label>Notes</label><input name="notes"><label>&nbsp;</label><button>Post Payment</button></div></form><p class="muted">Branch is inherited from the loan.</p></div><div class="panel"><h2>Active Loans & Balances</h2><table><tr><th>Loan</th><th>Customer</th><th>Branch</th><th>Total</th><th>Paid</th><th>Balance</th></tr>{trs}</table>{_pager_html(self.path, page_num, per_page, col_total)}</div>'
        send_html(self,page('Collections',body,bid, user=getattr(self, 'user', None)))

    def add_payment(self,d):
        lid=int(d['loan_id']); amount=parse_amount(d,'amount'); pdate=d.get('payment_date') or date.today().isoformat(); c=conn(); loan=c.execute('SELECT * FROM loans WHERE id=? AND status=\'ACTIVE\'',(lid,)).fetchone()
        if not loan or amount<=0: c.close(); return redirect(self,'/collections')
        u=getattr(self,'user',None)
        if u and u.get('role')!='admin' and loan['branch_id']!=u.get('branch_id'):
            c.close()
            return send_html(self,page('Forbidden','<div class="panel bad">Branch access denied.</div>',user=u),403)
        cur=c.execute('INSERT INTO payments(loan_id,customer_id,branch_id,payment_date,amount,mode,reference,notes) VALUES(?,?,?,?,?,?,?,?)',(lid,loan['customer_id'],loan['branch_id'],pdate,amount,d.get('mode','Cash'),d.get('reference'),d.get('notes'))); audit(c,'CREATE','PAYMENT',cur.lastrowid,f'loan={lid};amount={amount};mode={d.get("mode","Cash")}')
        remaining=amount
        sched=c.execute('SELECT * FROM schedules WHERE loan_id=? AND paid<expected ORDER BY due_date,id',(lid,)).fetchall()
        for s in sched:
            add=min(remaining,money(s['expected']-s['paid']))
            if add>0: c.execute('UPDATE schedules SET paid=paid+? WHERE id=?',(add,s['id'])); remaining=money(remaining-add)
            if remaining<=0: break
        totalpaid=c.execute('SELECT COALESCE(SUM(amount),0)x FROM payments WHERE loan_id=?',(lid,)).fetchone()['x']
        if totalpaid>=loan['total_payable']-0.005: c.execute("UPDATE loans SET status='CLOSED' WHERE id=?",(lid,)); audit(c,'STATUS','LOAN',lid,'CLOSED')
        c.commit(); c.close(); redirect(self,'/collections')

    def outstanding(self):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); bname=branch_name(c,bid); where=branch_clause('l',bid); rows=c.execute(f'''SELECT l.*,c.name,b.code branch_code,COALESCE((SELECT SUM(amount) FROM payments p WHERE p.loan_id=l.id),0) paid FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id WHERE l.status='ACTIVE'{where} ORDER BY l.id ASC''').fetchall(); total=sum(money(r['total_payable']-r['paid']) for r in rows); c.close(); trs=''.join(f'<tr><td>{_ref_pill("#", r["id"], variant="loan", href=f"/loan/{r['id']}")}</td><td>{escape(r["name"])}</td><td>{escape(r["branch_code"] or "")}</td><td>{r["loan_type"]}</td><td>{fmt(r["total_payable"])}</td><td>{fmt(r["paid"])}</td><td><b>{fmt(r["total_payable"]-r["paid"])}</b></td><td><a class="linkbtn" href="/loan/{r["id"]}">View</a></td></tr>' for r in rows); body=f'<h1>Total Amount to be Collected — {escape(bname)}</h1><div class="cards"><div class="card"><small>Portfolio Outstanding</small><div class="big">{fmt(total)}</div></div><div class="card"><small>Active Loans</small><div class="big">{len(rows)}</div></div></div><div class="panel"><table><tr><th>Loan</th><th>Customer</th><th>Branch</th><th>Type</th><th>Total Payable</th><th>Paid</th><th>Outstanding</th><th></th></tr>{trs}</table></div>'; send_html(self,page('Outstanding',body,bid, user=getattr(self, 'user', None)))

    def expenses(self):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); bname=branch_name(c,bid); where=branch_clause('e',bid); u_cur=getattr(self,'user',None); brs=c.execute('SELECT id,code,name FROM branches WHERE id=?',(u_cur.get('branch_id'),)).fetchall() if (is_readonly_user(u_cur) and u_cur.get('branch_id') is not None) else c.execute('SELECT id,code,name FROM branches WHERE active=1 ORDER BY id ASC').fetchall(); page_num, per_page = _parse_page(self.path, default_per_page=50)
        exp_total = c.execute(f'SELECT COUNT(*) x FROM expenses e WHERE 1=1{where}').fetchone()['x']
        exp_pages = max(1, (exp_total + per_page - 1) // per_page); page_num = min(page_num, exp_pages); exp_offset = (page_num - 1) * per_page
        rows=c.execute(f'SELECT e.*,b.code branch_code FROM expenses e LEFT JOIN branches b ON b.id=e.branch_id WHERE 1=1{where} ORDER BY id ASC LIMIT ? OFFSET ?', (per_page, exp_offset)).fetchall(); today=date.today().isoformat(); month=today[:7]; td=c.execute(f'SELECT COALESCE(SUM(amount),0)x FROM expenses e WHERE expense_date=?{where}',(today,)).fetchone()['x']; tm=c.execute(f"SELECT COALESCE(SUM(amount),0)x FROM expenses e WHERE substr(expense_date,1,7)=?{where}",(month,)).fetchone()['x']; c.close(); opts='<option value="" disabled selected>Select branch</option>'+''.join(f'<option value="{r["id"]}">{escape(r["code"])} — {escape(r["name"])}</option>' for r in brs); trs=''.join(f'<tr><td>{r["expense_date"]}</td><td>{escape(r["branch_code"] or "")}</td><td>{escape(r["category"])}</td><td>{fmt(r["amount"])}</td><td>{escape(r["mode"] or "")}</td><td>{escape(r["frequency"] or "")}</td><td>{escape(r["employee"] or "")}</td><td>{escape(r["description"] or "")}</td></tr>' for r in rows); body=f'<h1>Expenses — {escape(bname)}</h1><div class="cards"><div class="card"><small>Today Expenses</small><div class="big">{fmt(td)}</div></div><div class="card"><small>This Month Expenses</small><div class="big">{fmt(tm)}</div></div></div><div class="panel"><form method="post" action="/expenses" class="grid"><div><label>Branch*</label><select name="branch_id" required>{opts}</select><label>Date*</label><input name="expense_date" type="date" value="{today}" required><label>Category*</label><input name="category" required></div><div><label>Amount*</label><input name="amount" type="number" step="0.01" min="0.01" required><label>Payment Mode</label><select name="mode"><option>Cash</option><option>UPI</option><option>Bank</option><option>Other</option></select><label>Frequency</label><select name="frequency"><option>One-time</option><option>Daily</option><option>Monthly</option></select></div><div><label>Employee / Collector</label><input name="employee"><label>Description</label><input name="description"><label>&nbsp;</label><button>Add Expense</button></div></form></div><div class="panel"><table><tr><th>Date</th><th>Branch</th><th>Category</th><th>Amount</th><th>Mode</th><th>Frequency</th><th>Employee</th><th>Description</th></tr>{trs}</table>{_pager_html(self.path, page_num, per_page, exp_total)}</div>'; send_html(self,page('Expenses',body,bid, user=getattr(self, 'user', None)))

    def add_expense(self,d):
        amount=parse_amount(d,'amount'); bid=int(d['branch_id']) if d.get('branch_id','').isdigit() else None
        if not bid or amount<=0 or not d.get('category','').strip(): return redirect(self,'/expenses')
        c=conn(); cur=c.execute('INSERT INTO expenses(branch_id,expense_date,category,amount,mode,description,employee,frequency) VALUES(?,?,?,?,?,?,?,?)',(bid,d.get('expense_date') or date.today().isoformat(),d.get('category','').strip(),amount,d.get('mode','Cash'),d.get('description'),d.get('employee'),d.get('frequency','One-time'))); audit(c,'CREATE','EXPENSE',cur.lastrowid,f'amount={amount};branch_id={bid}'); c.commit(); c.close(); redirect(self,f'/expenses?branch={bid}')

    def flags(self,kind):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); bname=branch_name(c,bid); where=branch_clause('l',bid); rows=[]
        for l in c.execute(f"SELECT l.*,c.name,b.code branch_code FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id WHERE l.status='ACTIVE' AND l.frequency='Daily'{where} ORDER BY l.id ASC").fetchall():
            st,m=arrears_info(c,l)
            if (kind=='3' and st>=3) or (kind=='10' and m>=10): rows.append((l,st,m))
        c.close(); title='3-Day Red Flags' if kind=='3' else '10-Day Monthly Red Flags'; desc='Active daily loans with 3 or more consecutive scheduled days behind at end-of-day.' if kind=='3' else f'Active daily loans with 10 or more overdue/missed collection days in calendar month {date.today():%B %Y}. Days do not need to be consecutive.'; trs=''.join(f'<tr><td>{_ref_pill("#", l["id"], variant="loan", href=f"/loan/{l['id']}")}</td><td>{escape(l["name"])}</td><td>{escape(l["branch_code"] or "")}</td><td>{fmt(l["daily_due"])}</td><td>{st}</td><td>{m}</td><td><a class="linkbtn danger" href="/loan/{l["id"]}">Open Loan</a></td></tr>' for l,st,m in rows) or '<tr><td colspan="7" class="ok">No current flags.</td></tr>'; body=f'<h1>{title} — {escape(bname)}</h1><div class="panel warn">{desc}</div><div class="panel"><table><tr><th>Loan</th><th>Customer</th><th>Branch</th><th>Daily Due</th><th>Current 3-Day Streak</th><th>Overdue Days This Month</th><th></th></tr>{trs}</table></div>'; send_html(self,page(title,body,bid, user=getattr(self, 'user', None)))

    def loan_detail(self,lid):
        c=conn(); loan=c.execute('SELECT l.*,c.name,c.mobile,c.whatsapp,c.address,b.code branch_code,b.name branch_name FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id WHERE l.id=?',(lid,)).fetchone(); sched=c.execute('SELECT * FROM schedules WHERE loan_id=? ORDER BY due_date',(lid,)).fetchall(); pays=c.execute('SELECT * FROM payments WHERE loan_id=? ORDER BY payment_date ASC,id ASC',(lid,)).fetchall(); parent=c.execute('SELECT id FROM loans WHERE id=?',(loan['parent_loan_id'],)).fetchone() if loan and loan['parent_loan_id'] else None; children=c.execute('SELECT id,status FROM loans WHERE parent_loan_id=? ORDER BY id',(lid,)).fetchall() if loan else []; c.close()
        if not loan: return send_html(self,page('Not Found','<div class="panel bad">Loan not found.</div>', user=getattr(self, 'user', None)),404)
        u = getattr(self, 'user', None)
        if u and u.get('role') != 'admin' and loan['branch_id'] != u.get('branch_id'):
            return send_html(self, page('Forbidden', '<div class="panel bad">Branch access denied.</div>', user=u), 403)
        paid=sum(x['amount'] for x in pays); bal=money(loan['total_payable']-paid); trs=''.join(f'<tr><td>{s["due_date"]}</td><td>{fmt(s["expected"])}</td><td>{fmt(s["paid"])}</td><td>{"PAID" if s["paid"]>=s["expected"]-0.005 else "PENDING"}</td></tr>' for s in sched); ptrs=''.join(f'<tr><td>{p["payment_date"]}</td><td>{fmt(p["amount"])}</td><td>{escape(p["mode"] or "")}</td><td>{escape(p["reference"] or "")}</td></tr>' for p in pays)
        topup=f'<p><b>Top-Up:</b> opening balance {fmt(loan["opening_balance"])} + new cash {fmt(loan["new_cash_amount"])} = cycle base {fmt(loan["cycle_base"])}. '+(f'Parent loan: <a href="/loan/{parent["id"]}">#{parent["id"]}</a>.' if parent else '')+'</p>' if loan['loan_type']=='TOPUP' else ''
        childtxt=''.join(f'<a href="/loan/{r["id"]}">#{r["id"]}</a> ({r["status"]}) ' for r in children)
        body=f'<h1>Loan #{lid}</h1><div class="panel"><h2>{escape(loan["name"])} <span class="muted">({escape(loan["branch_code"] or "")} — {escape(loan["branch_name"] or "")})</span></h2><p>Type: <b>{loan["loan_type"]}</b> | Status: <b>{loan["status"]}</b> | Cash amount: <b>{fmt(loan["amount"])}</b> | Total Payable: <b>{fmt(loan["total_payable"])}</b> | Paid: <b>{fmt(paid)}</b> | Balance: <b>{fmt(bal)}</b></p><p>Daily Due: {fmt(loan["daily_due"])} | {loan["start_date"]} → {loan["end_date"]} | Duration {loan["duration_days"]} days</p>{topup}<p>Child top-up cycles: {childtxt or "None"}</p></div><div class="panel"><h2>Schedule</h2><table><tr><th>Date</th><th>Expected</th><th>Paid</th><th>Status</th></tr>{trs}</table></div><div class="panel"><h2>Payments</h2><table><tr><th>Date</th><th>Amount</th><th>Mode</th><th>Reference</th></tr>{ptrs or "<tr><td colspan=\"4\">No payments.</td></tr>"}</table></div>'
        send_html(self,page(f'Loan #{lid}',body, user=getattr(self, 'user', None)))

    def reports(self):
        c=conn(); bid=effective_branch(getattr(self,'user',None),branch_from_request(self.path)); bname=branch_name(c,bid); where=branch_clause('l',bid); today=date.today().isoformat(); month=today[:7]; rows=c.execute(f'''SELECT l.id,c.name,b.code branch_code,l.loan_type,l.amount,l.total_payable,COALESCE(SUM(p.amount),0) paid,l.status FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN branches b ON b.id=c.branch_id LEFT JOIN payments p ON p.loan_id=l.id WHERE 1=1{where} GROUP BY l.id ORDER BY l.id ASC''').fetchall(); daily=c.execute(f"SELECT COALESCE(SUM(s.expected),0)x FROM schedules s JOIN loans l ON l.id=s.loan_id WHERE l.status='ACTIVE' AND s.due_date=?{where}",(today,)).fetchone()['x']; monthlycol=c.execute(f"SELECT COALESCE(SUM(p.amount),0)x FROM payments p JOIN loans l ON l.id=p.loan_id WHERE substr(p.payment_date,1,7)=?{where}",(month,)).fetchone()['x']; monthlyexp=c.execute(f"SELECT COALESCE(SUM(e.amount),0)x FROM expenses e WHERE substr(e.expense_date,1,7)=?{branch_clause('e',bid)}",(month,)).fetchone()['x']; c.close(); trs=''.join(f'<tr><td>{_ref_pill("#", r["id"], variant="loan", href=f"/loan/{r['id']}")}</td><td>{escape(r["name"])}</td><td>{escape(r["branch_code"] or "")}</td><td>{r["loan_type"]}</td><td>{fmt(r["amount"])}</td><td>{fmt(r["total_payable"])}</td><td>{fmt(r["paid"])}</td><td>{fmt(r["total_payable"]-r["paid"])}</td><td>{r["status"]}</td></tr>' for r in rows); body=f'<h1>Reports — {escape(bname)}</h1><div class="cards"><div class="card"><small>Today Expected</small><div class="big">{fmt(daily)}</div></div><div class="card"><small>Month Collections</small><div class="big">{fmt(monthlycol)}</div></div><div class="card"><small>Month Expenses</small><div class="big">{fmt(monthlyexp)}</div></div><div class="card"><small>Month Net Cash</small><div class="big">{fmt(monthlycol-monthlyexp)}</div></div></div><div class="panel"><table><tr><th>Loan</th><th>Customer</th><th>Branch</th><th>Type</th><th>Cash</th><th>Total</th><th>Paid</th><th>Balance</th><th>Status</th></tr>{trs}</table></div>'; send_html(self,page('Reports',body,bid, user=getattr(self, 'user', None)))

    def audit(self):
        c=conn(); rows=c.execute('SELECT * FROM audit_log ORDER BY id DESC LIMIT 300').fetchall(); c.close(); trs=''.join(f'<tr><td>{r["created_at"]}</td><td>{r["action"]}</td><td>{r["entity"]}</td><td>{r["entity_id"] or ""}</td><td>{escape(r["details"] or "")}</td></tr>' for r in rows); send_html(self,page('Audit',f'<h1>Audit Log</h1><div class="panel"><table><tr><th>Time</th><th>Action</th><th>Entity</th><th>ID</th><th>Details</th></tr>{trs}</table></div>', user=getattr(self, 'user', None)))

    def legacy_template(self):
        fp = resolve_legacy_template_path()
        if not fp:
            msg = (
                f'Template file not found. Place <b>{escape(os.path.basename(TEMPLATE_FILENAME))}</b> '
                f'in <code>{escape(BASE)}</code> or set <code>LEGACY_TEMPLATE_PATH</code>.'
            )
            return send_html(self, page('Template Missing', f'<div class="panel bad">{msg}</div>', user=getattr(self, 'user', None)), 404)

        with open(fp, 'rb') as f:
            data = f.read()

        download_name = os.path.basename(fp).replace('"', '')
        self.send_response(200)
        self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.send_header('Content-Disposition', f'attachment; filename="{download_name}"')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def legacy_import_page(self, result=None):
        msg=''
        if result:
            ok,errors,counts=result
            if ok:
                added=sum(v for k,v in counts.items() if k.endswith('_added')); existing=sum(v for k,v in counts.items() if k.endswith('_existing'))
                rows_html=''.join(f'<tr><td>{k.title()}</td><td>{counts.get(k+"_added",0)}</td><td>{counts.get(k+"_existing",0)}</td></tr>' for k in ('customers','loans','payments','expenses'))
                msg=f'<div class="panel ok"><h2>Legacy load completed successfully</h2><p>New records loaded: <b>{added}</b>. Existing records skipped: <b>{existing}</b>.</p><table><tr><th>Area</th><th>Added</th><th>Already Present</th></tr>{rows_html}</table></div>'
            else: msg='<div class="panel bad"><h2>Load not imported</h2><p>The workbook was not changed because validation failed.</p><ul>'+''.join(f'<li>{escape(e)}</li>' for e in errors[:100])+'</ul></div>'
        body=f'''<h1>Legacy Data Load</h1>{msg}<div class="panel"><h2>1. Download the template</h2><p>Fill the five sheets: <b>Branches</b>, <b>Customers</b>, <b>Loans</b>, <b>Collections</b> and <b>Expenses</b>. Keep the sheet names and column headers unchanged.</p><a class="linkbtn" href="/legacy_template.xlsx">Download Excel Template</a></div><div class="panel"><h2>2. Upload completed workbook</h2><form method="post" action="/legacy-import" enctype="multipart/form-data"><label>Select Excel file (.xlsx)</label><input type="file" name="legacy_file" accept=".xlsx" required><br><br><button>Validate &amp; Import Legacy Data</button></form><p class="muted"><b>Safety:</b> the application validates the whole workbook first. If validation fails, no records are imported. Re-loading the same legacy references skips existing records instead of creating duplicates.</p></div><div class="panel"><h2>Field rules</h2><ul><li><b>Customer_Code</b> and <b>Loan_Ref</b> are your old-system identifiers.</li><li><b>Payment_Ref</b> and <b>Expense_Ref</b> are used for duplicate protection.</li><li>Dates should be YYYY-MM-DD or real Excel dates.</li><li>For TOPUP loans, use Loan_Type=TOPUP and provide Parent_Loan_Ref where available.</li><li>Historical payments are loaded and allocated against the generated loan schedule by payment date.</li></ul></div>'''
        send_html(self,page('Legacy Data Load',body, user=getattr(self, 'user', None)))

    def handle_legacy_import(self):
        fields,fn,filedata=multipart_data(self)
        if not filedata or not fn.lower().endswith('.xlsx'):
            return self.legacy_import_page((False,['Please select a valid .xlsx Excel workbook.'],{}))
        try: result=import_legacy(filedata)
        except Exception as e: result=(False,[f'Workbook could not be read: {e}'],{})
        return self.legacy_import_page(result)

    def backup(self):
        today = date.today().isoformat()
        body = f'''
        <h1>Backup &amp; Data Download</h1>
        <div class="grid">
            <div class="panel">
                <h2>1. Full SQLite Database Backup (.db)</h2>
                <p>Download a complete binary snapshot of the database (all branches, customers, loans, schedules, payments, expenses, and audit logs).</p>
                <a class="linkbtn" href="/backup/download.db">Download Full .db Backup</a>
                <p class="muted" style="margin-top:10px;">Best for full system recovery.</p>
            </div>

            <div class="panel">
                <h2>2. Quick Period Excel Backups (.xlsx)</h2>
                <p>Download Excel backups formatted for easy viewing and re-importing via <b>Legacy Load</b>:</p>
                <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;">
                    <a class="linkbtn" href="/backup/download.xlsx?period=all">All Data (.xlsx)</a>
                    <a class="linkbtn" href="/backup/download.xlsx?period=day">Today (.xlsx)</a>
                    <a class="linkbtn" href="/backup/download.xlsx?period=week">This Week (.xlsx)</a>
                    <a class="linkbtn" href="/backup/download.xlsx?period=month">This Month (.xlsx)</a>
                    <a class="linkbtn" href="/backup/download.xlsx?period=year">This Year (.xlsx)</a>
                </div>
                <p class="muted" style="margin-top:10px;">Includes Branches, Customers, Loans, Collections, and Expenses sheets.</p>
            </div>

            <div class="panel">
                <h2>3. Custom Date Range Excel Backup</h2>
                <form method="get" action="/backup/download.xlsx">
                    <input type="hidden" name="period" value="custom">
                    <label>From Date*</label>
                    <input type="date" name="from" value="{today}" required>
                    <label>To Date*</label>
                    <input type="date" name="to" value="{today}" required>
                    <label>&nbsp;</label>
                    <button type="submit">Download Custom .xlsx</button>
                </form>
            </div>
        </div>
        '''
        send_html(self, page('Backup', body, user=getattr(self, 'user', None)))

    def download_db_backup(self):
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        target = os.path.join(BACKUP_DIR, f'microloan_backup_{stamp}.db')
        src = conn()
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(target, 'rb') as f:
            data = f.read()
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Disposition', f'attachment; filename="{os.path.basename(target)}"')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def download_excel_backup(self, q):
        period = (q.get('period', ['all'])[0] or 'all').lower()
        today_dt = date.today()
        start_d = None
        end_d = None
        label = 'all'

        if period == 'day':
            start_d = end_d = today_dt.isoformat()
            label = f'day_{start_d}'
        elif period == 'week':
            start_d = (today_dt - timedelta(days=today_dt.weekday())).isoformat()
            end_d = today_dt.isoformat()
            label = f'week_{start_d}_to_{end_d}'
        elif period == 'month':
            start_d = today_dt.replace(day=1).isoformat()
            end_d = today_dt.isoformat()
            label = f'month_{today_dt.strftime("%Y_%m")}'
        elif period == 'year':
            start_d = today_dt.replace(month=1, day=1).isoformat()
            end_d = today_dt.isoformat()
            label = f'year_{today_dt.year}'
        elif period == 'custom':
            f_str = (q.get('from', [''])[0] or '').strip()
            t_str = (q.get('to', [''])[0] or '').strip()
            try:
                date.fromisoformat(f_str)
                date.fromisoformat(t_str)
                start_d, end_d = min(f_str, t_str), max(f_str, t_str)
                label = f'{start_d}_to_{end_d}'
            except ValueError:
                return send_html(self, page('Invalid Dates', '<div class="panel bad">Please provide valid From and To dates.</div>', user=getattr(self, 'user', None)), 400)

        c = conn()
        try:
            branches = c.execute('SELECT * FROM branches ORDER BY id').fetchall()
            bcode_by_id = {b['id']: b['code'] for b in branches}

            if start_d and end_d:
                pays = c.execute(
                    'SELECT * FROM payments WHERE payment_date BETWEEN ? AND ? ORDER BY payment_date, id',
                    (start_d, end_d)
                ).fetchall()
                exps = c.execute(
                    'SELECT * FROM expenses WHERE expense_date BETWEEN ? AND ? ORDER BY expense_date, id',
                    (start_d, end_d)
                ).fetchall()
                period_loans = c.execute(
                    'SELECT * FROM loans WHERE start_date BETWEEN ? AND ? ORDER BY id',
                    (start_d, end_d)
                ).fetchall()

                loan_ids = {l['id'] for l in period_loans} | {p['loan_id'] for p in pays}
                all_loans = {l['id']: l for l in c.execute('SELECT * FROM loans ORDER BY id').fetchall()}
                # Include parent loans for top-ups so parent references remain valid
                queue = list(loan_ids)
                while queue:
                    curr = queue.pop()
                    ln = all_loans.get(curr)
                    if ln and ln['parent_loan_id'] and ln['parent_loan_id'] not in loan_ids:
                        loan_ids.add(ln['parent_loan_id'])
                        queue.append(ln['parent_loan_id'])

                loans = [all_loans[lid] for lid in sorted(loan_ids) if lid in all_loans]
                cust_ids = {l['customer_id'] for l in loans}
                period_custs = c.execute(
                    'SELECT id FROM customers WHERE substr(created_at,1,10) BETWEEN ? AND ?',
                    (start_d, end_d)
                ).fetchall()
                cust_ids |= {r['id'] for r in period_custs}
                if cust_ids:
                    placeholders = ','.join('?' for _ in cust_ids)
                    customers = c.execute(
                        f'SELECT * FROM customers WHERE id IN ({placeholders}) ORDER BY id',
                        tuple(cust_ids)
                    ).fetchall()
                else:
                    customers = []
            else:
                customers = c.execute('SELECT * FROM customers ORDER BY id').fetchall()
                loans = c.execute('SELECT * FROM loans ORDER BY id').fetchall()
                pays = c.execute('SELECT * FROM payments ORDER BY payment_date, id').fetchall()
                exps = c.execute('SELECT * FROM expenses ORDER BY expense_date, id').fetchall()
        finally:
            c.close()

        cust_code = {cu['id']: (cu['legacy_code'] or f'CUST-{cu["id"]:05d}') for cu in customers}
        loan_ref = {ln['id']: (ln['legacy_ref'] or f'LN-{ln["id"]:05d}') for ln in loans}

        sheets = [
            ('Branches', ['Branch_Code', 'Branch_Name', 'Address', 'Manager'], [
                [b['code'], b['name'], b['address'] or '', b['manager'] or '']
                for b in branches
            ]),
            ('Customers', ['Customer_Code', 'Customer_Name', 'Branch_Code', 'Mobile', 'WhatsApp', 'Address', 'Notes'], [
                [
                    cust_code[cu['id']],
                    cu['name'],
                    bcode_by_id.get(cu['branch_id'], 'B01'),
                    cu['mobile'] or '',
                    cu['whatsapp'] or '',
                    cu['address'] or '',
                    cu['notes'] or ''
                ]
                for cu in customers
            ]),
            ('Loans', [
                'Loan_Ref', 'Customer_Code', 'Loan_Amount', 'Interest_Type', 'Interest_Rate',
                'Total_Payable', 'Start_Date', 'Duration_Days', 'Frequency', 'Status',
                'Loan_Type', 'Parent_Loan_Ref', 'Opening_Balance', 'New_Cash_Amount'
            ], [
                [
                    loan_ref[ln['id']],
                    cust_code.get(ln['customer_id'], f'CUST-{ln["customer_id"]:05d}'),
                    ln['amount'],
                    ln['interest_type'],
                    ln['interest_rate'],
                    ln['total_payable'],
                    ln['start_date'],
                    ln['duration_days'],
                    ln['frequency'] or 'Daily',
                    ln['status'] or 'ACTIVE',
                    ln['loan_type'] or 'ORIGINAL',
                    loan_ref.get(ln['parent_loan_id'], '') if ln['parent_loan_id'] else '',
                    ln['opening_balance'] or 0,
                    ln['new_cash_amount'] or 0
                ]
                for ln in loans
            ]),
            ('Collections', ['Payment_Ref', 'Loan_Ref', 'Payment_Date', 'Amount', 'Mode', 'Reference', 'Notes'], [
                [
                    p['legacy_ref'] or f'PAY-{p["id"]:05d}',
                    loan_ref.get(p['loan_id'], f'LN-{p["loan_id"]:05d}'),
                    p['payment_date'],
                    p['amount'],
                    p['mode'] or 'Cash',
                    p['reference'] or '',
                    p['notes'] or ''
                ]
                for p in pays
            ]),
            ('Expenses', ['Expense_Ref', 'Expense_Date', 'Branch_Code', 'Category', 'Amount', 'Mode', 'Description', 'Employee', 'Frequency'], [
                [
                    e['legacy_ref'] or f'EXP-{e["id"]:05d}',
                    e['expense_date'],
                    bcode_by_id.get(e['branch_id'], 'B01'),
                    e['category'],
                    e['amount'],
                    e['mode'] or 'Cash',
                    e['description'] or '',
                    e['employee'] or '',
                    e['frequency'] or 'One-time'
                ]
                for e in exps
            ]),
        ]

        xlsx_bytes = build_xlsx_bytes(sheets)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f'microloan_backup_{label}_{stamp}.xlsx'
        self.send_response(200)
        self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.send_header('Content-Length', str(len(xlsx_bytes)))
        self.end_headers()
        self.wfile.write(xlsx_bytes)

    def search(self,q):
        c=conn(); rows=c.execute('''SELECT l.id loan_id,c.name,c.mobile,l.loan_type,l.amount,l.total_payable,COALESCE(SUM(p.amount),0) paid FROM loans l JOIN customers c ON c.id=l.customer_id LEFT JOIN payments p ON p.loan_id=l.id WHERE c.name LIKE ? OR c.mobile LIKE ? OR CAST(l.id AS TEXT)=? GROUP BY l.id ORDER BY l.id ASC''',(f'%{q}%',f'%{q}%',q)).fetchall(); c.close(); trs=''.join(f'<tr><td>{_ref_pill("#", r["loan_id"], variant="loan", href=f"/loan/{r['loan_id']}")}</td><td>{escape(r["name"])}</td><td>{escape(r["mobile"] or "")}</td><td>{r["loan_type"]}</td><td>{fmt(r["amount"])}</td><td>{fmt(r["total_payable"])}</td><td>{fmt(r["total_payable"]-r["paid"])}</td></tr>' for r in rows); send_html(self,page('Search',f'<h1>Search: {escape(q)}</h1><div class="panel"><table><tr><th>Loan</th><th>Customer</th><th>Mobile</th><th>Type</th><th>Amount</th><th>Total</th><th>Balance</th></tr>{trs or "<tr><td colspan=\"7\">No results.</td></tr>"}</table></div>', user=getattr(self, 'user', None)))

    def export_csv(self,kind):
        c=conn(); out=io.StringIO(); w=csv.writer(out)
        if kind=='payments': rows=c.execute('SELECT p.id,p.payment_date,c.name,p.loan_id,p.amount,p.mode,p.reference,p.notes FROM payments p JOIN customers c ON c.id=p.customer_id ORDER BY p.payment_date,p.id').fetchall(); w.writerow(['id','payment_date','name','loan_id','amount','mode','reference','notes']); [w.writerow(tuple(r)) for r in rows]; name='payments.csv'
        else: rows=c.execute('SELECT id,expense_date,category,amount,mode,description,employee,frequency FROM expenses ORDER BY expense_date,id').fetchall(); w.writerow(['id','expense_date','category','amount','mode','description','employee','frequency']); [w.writerow(tuple(r)) for r in rows]; name='expenses.csv'
        c.close(); data=out.getvalue().encode(); self.send_response(200); self.send_header('Content-Type','text/csv'); self.send_header('Content-Disposition',f'attachment; filename="{name}"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
   
    def delete_record(self, d=None):
        d = d or {}
        entity = (d.get('entity') or '').strip()
        raw_id = (d.get('id') or '').strip()
        return_to = (d.get('return_to') or '/').strip()
        allowed_returns = {'/branches', '/customers', '/loans', '/collections', '/'}
        if return_to not in allowed_returns:
            return_to = '/'

        try:
            row_id = int(raw_id)
        except ValueError:
            return redirect(self, return_to)

        c = conn()
        try:
            ok, _msg = delete_entity(c, entity, row_id, d=d)
            if ok:
                c.commit()
        finally:
            c.close()
        return redirect(self, return_to)

# Initialize database when the application is imported by Vercel
if os.environ.get('VERCEL'):
    ensure_db_once()

if __name__=='__main__':
    os.makedirs(LOG_DIR,exist_ok=True)
    os.makedirs(BACKUP_DIR,exist_ok=True)
    init_db()
    seed()
    startup_backup()
    display_host='127.0.0.1' if HOST in ('0.0.0.0','') else HOST
    print('============================================================')
    print(' MicroLoan Manager V1.5 - Production Edition')
    print('============================================================')
    print(f' Server listening on: {HOST}:{PORT}')
    print(f' Open from this computer: http://127.0.0.1:{PORT}/')
    print(f' Other branch PCs: http://<SERVER-IP>:{PORT}/')
    print(' Keep this window open while the application is in use.')
    print(' Stop the server with Ctrl+C.')
    print('============================================================')
    log(f'Server started on {HOST}:{PORT}')
    if CONFIG.get('auto_open_browser',False):
        try: webbrowser.open(f'http://{display_host}:{PORT}/')
        except Exception: pass
    try:
        ThreadingHTTPServer((HOST,PORT),Handler).serve_forever()
    except KeyboardInterrupt:
        log('Server stopped by user')
        print('\nServer stopped.')
    except Exception as e:
        log(f'Server stopped with error: {e}')
        raise
