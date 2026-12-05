#!/usr/bin/env python3
"""InfluxDB 2.x MCP server — Streamable HTTP transport + web settings page.

No third-party dependencies. Settings are stored in CONFIG_PATH (default /data/config.json)
and edited on the web page at http://<host>:<port>/ (HTTP basic auth, user "admin").

Environment variables:
  PORT              HTTP port (default 8787)
  CONFIG_PATH       settings file (default /data/config.json)
  ADMIN_PASSWORD    password for the settings page; if set it always overrides the stored one.
                    If neither exists, one is generated and printed to the log on first start.
                    Only a PBKDF2-SHA256 hash of the password is stored.
  MCP_API_KEY       bearer key for /mcp; if set it always overrides the stored one (else generated).
  INFLUX_TOKEN_FILE path to a file holding the InfluxDB token (e.g. a Docker secret). The token is
                    read from that file on every request and never written to the settings file.
  ADMIN_PASSWORD_FILE, MCP_API_KEY_FILE
                    like ADMIN_PASSWORD / MCP_API_KEY, but read from a file (Docker secrets).
  INFLUX_URL, INFLUX_ORG, INFLUX_TOKEN, INFLUX_BUCKET, INFLUX_ALLOW_WRITE, INFLUX_MAX_ROWS
                    only used to seed the settings file on first start.

Run `python server.py --stdio` to use it as a local stdio MCP server instead.
"""
import base64
import csv
import hashlib
import hmac
import html
import io
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.1.0"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
CONFIG_PATH = os.environ.get("CONFIG_PATH", "/data/config.json")
PORT = int(os.environ.get("PORT", "8787"))

DEFAULTS = {
    "influx_url": "http://localhost:8086",
    "influx_org": "",
    "influx_token": "",
    "default_bucket": "",
    "allow_write": False,
    "max_rows": 500,
    "mcp_api_key": "",
    "admin_password_hash": "",
}
SEED_ENV = {
    "influx_url": "INFLUX_URL", "influx_org": "INFLUX_ORG", "influx_token": "INFLUX_TOKEN",
    "default_bucket": "INFLUX_BUCKET", "allow_write": "INFLUX_ALLOW_WRITE", "max_rows": "INFLUX_MAX_ROWS",
}

# ---------------------------------------------------------------- settings

_lock = threading.Lock()


def load_cfg():
    with _lock:
        try:
            with open(CONFIG_PATH) as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
    return {**DEFAULTS, **data}


def save_cfg(cfg):
    with _lock:
        d = os.path.dirname(CONFIG_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_PATH)


def _coerce(key, value):
    if key == "allow_write":
        return str(value).lower() in ("1", "true", "yes", "on")
    if key == "max_rows":
        return max(1, min(100000, int(value)))
    return str(value).strip()


def env_secret(name):
    """Value of $NAME, or the contents of the file named by $NAME_FILE (Docker secrets)."""
    if os.environ.get(name):
        return os.environ[name]
    path = os.environ.get(name + "_FILE")
    if path:
        with open(path) as f:
            return f.read().strip()
    return ""


def token_file():
    path = os.environ.get("INFLUX_TOKEN_FILE", "")
    return os.path.expanduser(path) if path else ""


def effective_token(cfg):
    """The InfluxDB token: from INFLUX_TOKEN_FILE (read on every call) or the settings file."""
    path = token_file()
    if path:
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError as e:
            raise RuntimeError(f"Cannot read INFLUX_TOKEN_FILE {path}: {e.strerror}")
    return cfg["influx_token"]


# Passwords are stored as PBKDF2-SHA256 hashes. Basic auth re-sends the password on every
# request, so after one successful (slow) check a fast keyed digest is cached in memory.
PBKDF2_ITERATIONS = 600_000
_verified = {}


def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(password, stored):
    try:
        algo, iterations, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt, dk, iterations = base64.b64decode(salt), base64.b64decode(dk), int(iterations)
    except (ValueError, TypeError):
        return False
    fast = hashlib.sha256(stored.encode() + b"\0" + password.encode()).digest()
    cached = _verified.get(stored)
    if cached is not None and hmac.compare_digest(cached, fast):
        return True
    ok = hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations), dk)
    if ok:
        _verified.clear()
        _verified[stored] = fast
    return ok


def init_cfg():
    first = not os.path.exists(CONFIG_PATH)
    cfg = load_cfg()
    if first:
        for key, env in SEED_ENV.items():
            if os.environ.get(env):
                cfg[key] = _coerce(key, os.environ[env])
    # Migrate a plain-text admin password from v1.0.x to a hash.
    legacy = cfg.pop("admin_password", "")
    if legacy and not cfg["admin_password_hash"]:
        cfg["admin_password_hash"] = hash_password(legacy)
        print("Migrated the stored admin password to a PBKDF2 hash.", flush=True)
    env_pw = env_secret("ADMIN_PASSWORD")
    if env_pw and not verify_password(env_pw, cfg["admin_password_hash"]):
        cfg["admin_password_hash"] = hash_password(env_pw)
    if not cfg["admin_password_hash"]:
        generated = secrets.token_urlsafe(12)
        cfg["admin_password_hash"] = hash_password(generated)
        print("=" * 60, flush=True)
        print(f"Generated admin password for the settings page: {generated}", flush=True)
        print("Log in as user 'admin'. Change it on the settings page.", flush=True)
        print("=" * 60, flush=True)
    env_key = env_secret("MCP_API_KEY")
    if env_key:
        cfg["mcp_api_key"] = env_key
    if not cfg["mcp_api_key"]:
        cfg["mcp_api_key"] = secrets.token_urlsafe(32)
    if token_file():
        if cfg["influx_token"]:
            print("INFLUX_TOKEN_FILE is set: removed the token stored in the settings file.", flush=True)
        cfg["influx_token"] = ""
        try:
            effective_token(cfg)
        except RuntimeError as e:
            print(f"Warning: {e}", flush=True)
    save_cfg(cfg)
    return cfg


# ---------------------------------------------------------------- InfluxDB client

class Influx:
    def __init__(self, cfg):
        self.url = cfg["influx_url"].rstrip("/")
        self.org = cfg["influx_org"]
        self.token = effective_token(cfg)
        self.bucket = cfg["default_bucket"]
        self.max_rows = int(cfg["max_rows"])

    def request(self, method, path, params=None, body=None, content_type=None, accept="application/json"):
        if not self.token:
            raise RuntimeError("No InfluxDB token configured — set it on the settings page")
        url = self.url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": "Token " + self.token, "Accept": accept}
        if content_type:
            headers["Content-Type"] = content_type
        data = body.encode() if isinstance(body, str) else body
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                detail = json.loads(detail).get("message", detail)
            except Exception:
                pass
            raise RuntimeError(f"InfluxDB HTTP {e.code}: {detail}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"Cannot reach InfluxDB at {self.url}: {e.reason}")

    def health(self):
        try:
            with urllib.request.urlopen(self.url + "/health", timeout=10) as r:
                return r.read().decode()
        except Exception as e:
            return f"Unhealthy / unreachable: {e}"

    def flux(self, query, max_rows=None):
        max_rows = int(max_rows or self.max_rows)
        body = json.dumps({"query": query, "type": "flux",
                           "dialect": {"header": True, "annotations": [], "delimiter": ","}})
        raw = self.request("POST", "/api/v2/query", {"org": self.org}, body, "application/json", "application/csv")
        out_rows, header, total = [], None, 0
        drop = {"", "result", "table"}
        for block in raw.replace("\r\n", "\n").split("\n\n"):
            block = block.strip("\n")
            if not block:
                continue
            reader = csv.reader(io.StringIO(block))
            cols = next(reader, None)
            if not cols:
                continue
            keep = [i for i, c in enumerate(cols) if c not in drop]
            block_header = [cols[i] for i in keep]
            if block_header != header:
                if out_rows:
                    out_rows.append([])
                out_rows.append(block_header)
                header = block_header
            for row in reader:
                total += 1
                if total <= max_rows:
                    out_rows.append([row[i] if i < len(row) else "" for i in keep])
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        for r in out_rows:
            w.writerow(r)
        text = buf.getvalue().strip() or "(no results)"
        if total > max_rows:
            text += f"\n\n[truncated: showing {max_rows} of {total} rows — aggregate or narrow the range]"
        return text

    def buckets(self):
        params = {"limit": 100}
        if self.org:
            params["org"] = self.org
        return json.loads(self.request("GET", "/api/v2/buckets", params)).get("buckets", [])


def flux_str(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def flux_time(t):
    t = str(t).strip()
    if t.startswith("-") or t == "now()" or (t[:1].isdigit() and "T" in t):
        return t
    raise ValueError(f"Invalid time '{t}': use e.g. -24h, -7d, now() or 2026-12-01T00:00:00Z")


def bucket_arg(ix, args):
    b = args.get("bucket") or ix.bucket
    if not b:
        raise ValueError("No bucket given and no default bucket configured")
    return b


# ---------------------------------------------------------------- tools

def t_health(ix, a):
    return ix.health()


def t_list_buckets(ix, a):
    lines = []
    for b in ix.buckets():
        rules = b.get("retentionRules") or []
        ret = rules[0].get("everySeconds", 0) if rules else 0
        ret_s = "infinite" if not ret else f"{ret // 86400}d" if ret % 86400 == 0 else f"{ret}s"
        lines.append(f"{b['name']}  (type={b.get('type')}, retention={ret_s})")
    return "\n".join(lines) or "(no buckets)"


def t_list_measurements(ix, a):
    return ix.flux(f'import "influxdata/influxdb/schema"\n'
                   f'schema.measurements(bucket: {flux_str(bucket_arg(ix, a))}, start: {flux_time(a.get("start", "-30d"))})', 2000)


def t_list_fields(ix, a):
    return ix.flux(f'import "influxdata/influxdb/schema"\n'
                   f'schema.measurementFieldKeys(bucket: {flux_str(bucket_arg(ix, a))}, '
                   f'measurement: {flux_str(a["measurement"])}, start: {flux_time(a.get("start", "-30d"))})', 2000)


def t_list_tag_keys(ix, a):
    b, start = flux_str(bucket_arg(ix, a)), flux_time(a.get("start", "-30d"))
    if a.get("measurement"):
        q = f'schema.measurementTagKeys(bucket: {b}, measurement: {flux_str(a["measurement"])}, start: {start})'
    else:
        q = f'schema.tagKeys(bucket: {b}, start: {start})'
    return ix.flux('import "influxdata/influxdb/schema"\n' + q, 2000)


def t_list_tag_values(ix, a):
    b, start, tag = flux_str(bucket_arg(ix, a)), flux_time(a.get("start", "-30d")), flux_str(a["tag"])
    if a.get("measurement"):
        q = f'schema.measurementTagValues(bucket: {b}, measurement: {flux_str(a["measurement"])}, tag: {tag}, start: {start})'
    else:
        q = f'schema.tagValues(bucket: {b}, tag: {tag}, start: {start})'
    out = ix.flux('import "influxdata/influxdb/schema"\n' + q, 5000)
    if a.get("contains"):
        needle = a["contains"].lower()
        lines = out.splitlines()
        out = "\n".join(lines[:1] + [l for l in lines[1:] if needle in l.lower()])
    return out


def t_query_flux(ix, a):
    return ix.flux(a["query"], a.get("max_rows"))


def t_field_history(ix, a):
    filt = [f'r._measurement == {flux_str(a["measurement"])}', f'r._field == {flux_str(a["field"])}']
    for k, v in (a.get("tags") or {}).items():
        filt.append(f'r[{flux_str(k)}] == {flux_str(v)}')
    q = (f'from(bucket: {flux_str(bucket_arg(ix, a))})\n'
         f'  |> range(start: {flux_time(a.get("start", "-24h"))}, stop: {flux_time(a.get("stop", "now()"))})\n'
         f'  |> filter(fn: (r) => {" and ".join(filt)})\n')
    if a.get("every"):
        fn = a.get("fn", "mean")
        if fn not in {"mean", "max", "min", "sum", "last", "first", "median", "count", "spread"}:
            raise ValueError(f"Unsupported fn '{fn}'")
        q += f'  |> aggregateWindow(every: {a["every"]}, fn: {fn}, createEmpty: false)\n'
    q += '  |> drop(columns: ["_start", "_stop"])'
    return ix.flux(q, a.get("max_rows"))


def t_write_line_protocol(ix, a):
    ix.request("POST", "/api/v2/write",
               {"org": ix.org, "bucket": bucket_arg(ix, a), "precision": a.get("precision", "s")},
               a["lines"], "text/plain; charset=utf-8")
    return f"Written {len(a['lines'].strip().splitlines())} line(s) to {bucket_arg(ix, a)}"


BUCKET = {"bucket": {"type": "string", "description": "Bucket name (defaults to the configured default bucket)"}}
START = {"start": {"type": "string", "description": "Range start: relative (-30d) or RFC3339. Default -30d"}}

TOOLS = [
    ("health", t_health, "Check whether the InfluxDB server is reachable and healthy.", {}, []),
    ("list_buckets", t_list_buckets, "List all buckets with their retention.", {}, []),
    ("list_measurements", t_list_measurements, "List measurements in a bucket.", {**BUCKET, **START}, []),
    ("list_fields", t_list_fields, "List field keys of a measurement.",
     {**BUCKET, "measurement": {"type": "string"}, **START}, ["measurement"]),
    ("list_tag_keys", t_list_tag_keys, "List tag keys, optionally for one measurement.",
     {**BUCKET, "measurement": {"type": "string"}, **START}, []),
    ("list_tag_values", t_list_tag_values, "List values of a tag, with an optional substring filter.",
     {**BUCKET, "tag": {"type": "string"}, "measurement": {"type": "string"},
      "contains": {"type": "string", "description": "Case-insensitive substring filter"}, **START}, ["tag"]),
    ("query_flux", t_query_flux,
     "Run an arbitrary Flux query and return the result as CSV. Prefer aggregateWindow for long ranges.",
     {"query": {"type": "string", "description": "Flux query"},
      "max_rows": {"type": "integer", "description": "Row limit (default from settings)"}}, ["query"]),
    ("field_history", t_field_history,
     "Get the history of one field of a measurement, optionally filtered by tags and aggregated per window.",
     {**BUCKET, "measurement": {"type": "string"}, "field": {"type": "string"},
      "tags": {"type": "object", "description": "Tag filters, e.g. {\"sensor\": \"sensor.gas_meter\"}",
               "additionalProperties": {"type": "string"}},
      "start": {"type": "string", "description": "Default -24h"},
      "stop": {"type": "string", "description": "Default now()"},
      "every": {"type": "string", "description": "Aggregation window, e.g. 10s, 1h, 1d"},
      "fn": {"type": "string", "description": "mean|max|min|sum|last|first|median|count|spread (default mean)"},
      "max_rows": {"type": "integer"}}, ["measurement", "field"]),
]
WRITE_TOOL = ("write_line_protocol", t_write_line_protocol, "Write points in line protocol to a bucket.",
              {**BUCKET, "lines": {"type": "string"},
               "precision": {"type": "string", "enum": ["ns", "us", "ms", "s"]}}, ["lines"])


def active_tools(cfg):
    return TOOLS + ([WRITE_TOOL] if cfg["allow_write"] else [])


def handle_rpc(msg, cfg):
    """Handle one JSON-RPC message; returns a response dict, or None for notifications."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    err = lambda code, m: {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": m}}
    if method == "initialize":
        req = (msg.get("params") or {}).get("protocolVersion")
        result = {"protocolVersion": req if req in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "influxdb2", "version": VERSION}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d,
                             "inputSchema": {"type": "object", "properties": p, "required": r},
                             "annotations": {"readOnlyHint": n != "write_line_protocol"}}
                            for n, _f, d, p, r in active_tools(cfg)]}
    elif method == "tools/call":
        p = msg.get("params") or {}
        fn = {n: f for n, f, *_ in active_tools(cfg)}.get(p.get("name"))
        if not fn:
            return err(-32602, f"Unknown tool {p.get('name')}")
        try:
            text, is_err = fn(Influx(cfg), p.get("arguments") or {}), False
        except Exception as e:
            text, is_err = f"Error: {e}", True
        result = {"content": [{"type": "text", "text": text}], "isError": is_err}
    else:
        return err(-32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": mid, "result": result}


# ---------------------------------------------------------------- web settings page

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>InfluxDB2 MCP server</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--mute:#667085;--line:#e3e6eb;--acc:#2a6fdb;--ok:#1b8a4b;--bad:#c0392b}}
@media (prefers-color-scheme:dark){{:root{{--bg:#14161a;--card:#1d2026;--fg:#e8eaee;--mute:#98a1b0;--line:#2e333b;--acc:#5b93ef}}}}
*{{box-sizing:border-box}} body{{margin:0;font:15px/1.45 -apple-system,system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--fg)}}
main{{max-width:760px;margin:32px auto;padding:0 16px}} h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:16px;margin:0 0 12px}}
.sub{{color:var(--mute);margin:0 0 20px}} .card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px;margin-bottom:16px}}
label{{display:block;font-weight:600;margin:12px 0 4px}} .hint{{font-weight:400;color:var(--mute);font-size:13px}}
input[type=text],input[type=password],input[type=number],input[type=url]{{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}}
.row{{display:grid;grid-template-columns:1fr 1fr;gap:0 16px}} .check{{display:flex;gap:8px;align-items:center;margin-top:14px;font-weight:600}}
button{{background:var(--acc);color:#fff;border:0;border-radius:6px;padding:9px 16px;font:inherit;font-weight:600;cursor:pointer;margin-top:16px}}
button.sec{{background:transparent;color:var(--acc);border:1px solid var(--acc)}} form.inline{{display:inline}}
.msg{{padding:10px 14px;border-radius:8px;margin-bottom:16px;border:1px solid var(--line)}} .msg.ok{{border-color:var(--ok);color:var(--ok)}} .msg.bad{{border-color:var(--bad);color:var(--bad)}}
pre{{background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:10px;overflow:auto;font-size:13px;white-space:pre-wrap;word-break:break-all}}
code{{font-size:13px}} .status{{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:var(--mute)}}
</style></head><body><main>
<h1>InfluxDB2 MCP server</h1><p class="sub">v{version} · MCP endpoint <code>{endpoint}</code></p>
{message}
<form class="card" method="post" action="settings">
<h2>InfluxDB connection</h2>
<label>InfluxDB URL <span class="hint">e.g. http://influxdb:8086 or http://192.168.1.10:8086</span></label>
<input type="url" name="influx_url" value="{influx_url}" required>
<div class="row"><div><label>Organization</label><input type="text" name="influx_org" value="{influx_org}"></div>
<div><label>Default bucket <span class="hint">optional</span></label><input type="text" name="default_bucket" value="{default_bucket}"></div></div>
<label>API token <span class="hint">{token_hint}</span></label>
<input type="password" name="influx_token" placeholder="{token_placeholder}" autocomplete="new-password" {token_disabled}>
<div class="row"><div><label>Max rows per query</label><input type="number" name="max_rows" min="1" max="100000" value="{max_rows}"></div><div></div></div>
<label class="check"><input type="checkbox" name="allow_write" {allow_write}> Enable the write tool (write_line_protocol)</label>
<h2 style="margin-top:22px">Settings page</h2>
<label>New admin password <span class="hint">leave empty to keep it{admin_env}</span></label>
<input type="password" name="admin_password" autocomplete="new-password">
<button type="submit">Save</button>
</form>
<div class="card"><h2>Test connection</h2>
<form method="post" action="test" class="inline"><button type="submit" class="sec" style="margin-top:0">Test with the saved settings</button></form>
{test_result}</div>
<div class="card"><h2>Connect a client</h2>
<p>Claude Code:</p>
<pre>claude mcp add --transport http influxdb2 {endpoint} --header "Authorization: Bearer {api_key}"</pre>
<p>JSON config (Claude Desktop via <code>mcp-remote</code>, Cursor, …):</p>
<pre>{json_cfg}</pre>
<form method="post" action="rotate-key" class="inline" onsubmit="return confirm('Generate a new API key? Existing clients will stop working until updated.')">
<button type="submit" class="sec">Generate new API key</button></form>
</div>
</main></body></html>"""


def render_page(cfg, endpoint, message="", test_result=""):
    e = html.escape
    if token_file():
        token_hint = f"read from secret file {token_file()}"
        token_placeholder, token_disabled = "managed by INFLUX_TOKEN_FILE", "disabled"
    else:
        tok = cfg["influx_token"]
        token_hint = f"set (…{tok[-4:]})" if tok else "not set"
        token_placeholder, token_disabled = "leave empty to keep the current token", ""
    admin_env = ""
    if os.environ.get("ADMIN_PASSWORD") or os.environ.get("ADMIN_PASSWORD_FILE"):
        admin_env = " — note: ADMIN_PASSWORD(_FILE) in the environment overrides this on restart"
    json_cfg = json.dumps({"mcpServers": {"influxdb2": {
        "type": "http", "url": endpoint, "headers": {"Authorization": "Bearer " + cfg["mcp_api_key"]}}}}, indent=2)
    return PAGE.format(
        version=VERSION, endpoint=e(endpoint), message=message, test_result=test_result,
        influx_url=e(cfg["influx_url"]), influx_org=e(cfg["influx_org"]), default_bucket=e(cfg["default_bucket"]),
        token_hint=e(token_hint), token_placeholder=e(token_placeholder), token_disabled=token_disabled,
        max_rows=int(cfg["max_rows"]), allow_write="checked" if cfg["allow_write"] else "",
        admin_env=e(admin_env),
        api_key=e(cfg["mcp_api_key"]), json_cfg=e(json_cfg))


def run_test(cfg):
    ok, lines = False, []
    try:
        ix = Influx(cfg)
        lines.append(f"Health: {ix.health()}")
        names = [b["name"] for b in ix.buckets()]
        lines.append(f"Token OK — {len(names)} bucket(s) visible: {', '.join(names) or '(none)'}")
        ok = True
        if cfg["default_bucket"] and cfg["default_bucket"] not in names:
            lines.append(f"Warning: default bucket '{cfg['default_bucket']}' is not visible with this token")
            ok = False
    except Exception as ex:
        lines.append(f"Error: {ex}")
    cls = "ok" if ok else "bad"
    return f'<div class="msg {cls}" style="margin:14px 0 0"><pre style="border:0;margin:0;padding:0;background:none">{html.escape(chr(10).join(lines))}</pre></div>'


MESSAGES = {"saved": ("ok", "Settings saved."), "rotated": ("ok", "New API key generated — update your clients."),
            "badurl": ("bad", "Invalid InfluxDB URL: use http:// or https://"),
            "shortpw": ("bad", "Not saved: the admin password must be at least 8 characters."),
            "pwchanged": ("ok", "Settings saved and admin password changed.")}


class Handler(BaseHTTPRequestHandler):
    server_version = "influxdb2-mcp/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers
    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4 * 1024 * 1024:
            raise ValueError("Request too large")
        return self.rfile.read(n)

    def base_url(self):
        proto = self.headers.get("X-Forwarded-Proto", "http")
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"localhost:{PORT}"
        return f"{proto}://{host}"

    def path_only(self):
        return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

    def is_admin(self, cfg):
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            _user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
        except Exception:
            return False
        return verify_password(pw, cfg["admin_password_hash"])

    def require_admin(self, cfg):
        if self.is_admin(cfg):
            return True
        self.send(401, "Authentication required (user: admin)",
                  headers={"WWW-Authenticate": 'Basic realm="InfluxDB2 MCP settings", charset="UTF-8"'})
        return False

    def same_origin(self):
        src = self.headers.get("Origin") or self.headers.get("Referer")
        if not src:
            return True
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host")
        return urllib.parse.urlparse(src).netloc == host

    def redirect(self, where):
        self.send(303, "", headers={"Location": where})

    # -- routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        p = self.path_only()
        if p == "/healthz":
            return self.send(200, "ok")
        if p == "/mcp":
            return self.send(405, "Use POST", headers={"Allow": "POST"})
        if p == "/":
            cfg = load_cfg()
            if not self.require_admin(cfg):
                return
            m = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("m", [""])[0]
            msg = ""
            if m in MESSAGES:
                cls, text = MESSAGES[m]
                msg = f'<div class="msg {cls}">{html.escape(text)}</div>'
            return self.send(200, render_page(cfg, self.base_url() + "/mcp", msg), "text/html; charset=utf-8")
        self.send(404, "Not found")

    def do_DELETE(self):
        if self.path_only() == "/mcp":
            return self.send(405, "Sessions are not used", headers={"Allow": "POST"})
        self.send(404, "Not found")

    def do_POST(self):
        p = self.path_only()
        if p == "/mcp":
            return self.mcp()
        if p not in ("/settings", "/test", "/rotate-key"):
            return self.send(404, "Not found")
        cfg = load_cfg()
        if not self.require_admin(cfg):
            return
        if not self.same_origin():
            return self.send(403, "Cross-origin request refused")
        try:
            form = urllib.parse.parse_qs(self.body().decode(), keep_blank_values=True)
        except Exception:
            return self.send(400, "Bad request")
        f = lambda k: form.get(k, [""])[0]
        if p == "/settings":
            url = f("influx_url").strip()
            if urllib.parse.urlparse(url).scheme not in ("http", "https"):
                return self.redirect("./?m=badurl")
            cfg["influx_url"] = url
            cfg["influx_org"] = f("influx_org").strip()
            cfg["default_bucket"] = f("default_bucket").strip()
            if f("influx_token").strip() and not token_file():
                cfg["influx_token"] = f("influx_token").strip()
            try:
                cfg["max_rows"] = _coerce("max_rows", f("max_rows") or 500)
            except ValueError:
                pass
            cfg["allow_write"] = "allow_write" in form
            new_pw = f("admin_password")
            if new_pw:
                if len(new_pw) < 8:
                    return self.redirect("./?m=shortpw")
                cfg["admin_password_hash"] = hash_password(new_pw)
            save_cfg(cfg)
            return self.redirect("./?m=pwchanged" if new_pw else "./?m=saved")
        if p == "/rotate-key":
            cfg["mcp_api_key"] = secrets.token_urlsafe(32)
            save_cfg(cfg)
            return self.redirect("./?m=rotated")
        # /test
        return self.send(200, render_page(cfg, self.base_url() + "/mcp", test_result=run_test(cfg)),
                         "text/html; charset=utf-8")

    def mcp(self):
        cfg = load_cfg()
        auth = self.headers.get("Authorization", "")
        if not (auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip().encode(), cfg["mcp_api_key"].encode())):
            return self.send(401, json.dumps({"error": "unauthorized"}), "application/json",
                             {"WWW-Authenticate": "Bearer"})
        try:
            msg = json.loads(self.body())
        except Exception:
            return self.send(400, json.dumps({"jsonrpc": "2.0", "id": None,
                                              "error": {"code": -32700, "message": "Parse error"}}), "application/json")
        batch = isinstance(msg, list)
        responses = [r for r in (handle_rpc(m, cfg) for m in (msg if batch else [msg])) if r is not None]
        if not responses:
            return self.send(202)
        self.send(200, json.dumps(responses if batch else responses[0], ensure_ascii=False), "application/json")


# ---------------------------------------------------------------- entry points

def run_stdio():
    cfg = load_cfg()
    for key, env in SEED_ENV.items():
        if os.environ.get(env):
            cfg[key] = _coerce(key, os.environ[env])
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}), flush=True)
            continue
        for m in (msg if isinstance(msg, list) else [msg]):
            r = handle_rpc(m, cfg)
            if r is not None:
                print(json.dumps(r, ensure_ascii=False), flush=True)


def main():
    if "--stdio" in sys.argv:
        return run_stdio()
    init_cfg()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"InfluxDB2 MCP server v{VERSION} listening on :{PORT} — settings at /, MCP at /mcp", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
