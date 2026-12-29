"""AI dashboard: view and drive the tmux sessions (Claude sessions and batch runs) of this
host and of other machines, served under BASE_PATH behind a password.

Pure stdlib. This host's sessions come from host.py, which talks to the host tmux server
through its socket (mounted into the container) and reads the host process table through
/proc (pid: host). Other machines run agent/aidash_agent.py, which runs the same host.py
there and connects out to this dashboard: see remote.py. Besides reading, the page can type
into a session, hide or end one, and start a new Claude session in a project — all behind
the login, and every write needs the X-AIDash header so another site can't trigger it (CSRF).
Screenshots that sessions share or the user uploads: see shots.py.
What the user types into Claude is logged per project: see inputs.py.
"""

import base64
import gzip
import hashlib
import html
import json
import os
import re
import secrets
import shlex
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import auth
import cron
import host
import inputs
import remote
import shots
import speak

PORT = int(os.environ.get("PORT", "8000"))
BASE = os.environ.get("BASE_PATH", "/ai").rstrip("/")
COOKIE = "aidash"
DEVICE_COOKIE = "aidash_dev"
INSECURE_COOKIES = os.environ.get("INSECURE_COOKIES") == "1"  # tests over plain http only
WEB = Path(__file__).parent / "web"
STATE_FILE = Path(os.environ.get("STATE_DIR", "/data")) / "state.json"
LIMITS_FILE = Path(os.environ.get("LIMITS_FILE", "/root/.claude/usage/limits.json"))
HEX_COLOR = re.compile(r"^#[0-9a-f]{6}$")


def read_limits():
    """Usage limits as last saved by the Claude Code status line (~/.claude/statusline.py)."""
    try:
        return json.loads(LIMITS_FILE.read_text())
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- state & actions

STATE_LOCK = threading.Lock()


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {"hidden": []}


def save_state(st):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE_FILE)


def mark_key(h):
    return h.get("m", ""), h["name"], h["created"]


def marked_keys(sessions, mark):
    """Hidden / starred = (machine, name, created), so a new session that reuses a name starts unmarked.
    Marks of a machine that is offline (or couldn't read its tmux) are kept: its sessions may well still be there."""
    with STATE_LOCK:
        st = load_state()
        live = {(s["machine"], s["name"], s["created"]) for s in sessions}
        old = st.get(mark, [])
        keep = [h for h in old if mark_key(h) in live
                or (h.get("m") and h["m"] in remote.MACHINES and not remote.reliable(h["m"]))]
        if keep != old:
            st[mark] = keep
            save_state(st)
        return {mark_key(h) for h in keep}


def set_marked(mark, machine, name, created, on):
    with STATE_LOCK:
        st = load_state()
        st[mark] = [h for h in st.get(mark, []) if mark_key(h) != (machine, name, created)]
        if on:
            st[mark].append({"name": name, "created": created, **({"m": machine} if machine else {})})
        save_state(st)


def all_sessions():
    """This host's sessions and those of every machine that is online, marked hidden / starred."""
    try:
        local, error = host.collect(), None
    except Exception as e:  # tmux server gone, socket missing, ...
        local, error = [], str(e)
    for s in local:
        s["id"], s["machine"] = s["name"], ""
        s.pop("claude", None)
    out = local + remote.sessions()
    hidden, starred = marked_keys(out, "hidden"), marked_keys(out, "starred")
    for x in out:
        k = (x["machine"], x["name"], x["created"])
        x["hidden"], x["starred"] = k in hidden, k in starred
    order = {"attention": 0, "working": 1, "waiting": 2, "limit": 3, "idle": 4, "done": 5}
    out.sort(key=lambda x: (x["family"], order.get(x["state"], 9), x["name"], x["machine"]))
    return out, error


def get_color():
    with STATE_LOCK:
        return load_state().get("color", "")


def set_color(color):
    """Server color for the header dot and favicon, so tabs from different servers tell apart."""
    color = color.strip().lower()
    if color and not HEX_COLOR.match(color):
        raise ValueError("color must be #rrggbb")
    with STATE_LOCK:
        st = load_state()
        st["color"] = color
        save_state(st)


def safe_next(url):
    """Where to go after the login: a terminal URL of this dashboard, else its start page (no open redirect)."""
    path = urllib.parse.urlsplit(url).path
    if path.startswith(f"{BASE}/t/") and re.fullmatch(r"[\w%.~-]+", path[len(BASE) + 3:]):
        return path
    return f"{BASE}/"


def shot_list():
    out = []
    for s in shots.listing():
        project = host.project_of(s["cwd"]) if s["cwd"] else ""
        out.append({**s, "project": project, "family": host.family(project) if project else ""})
    return out


def upload_shot(handler):
    """Raw image body; ?s=<session> ties it to a session (its folder becomes the project).
    An image for another machine's session is stored on that machine, where its Claude can read it."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    sid, caption = (q.get("s") or [""])[0], (q.get("caption") or [""])[0]
    mid, name = remote.split(sid)
    if mid:
        data = handler.body(shots.MAX_UPLOAD)
        res = remote.call(mid, "upload", {"name": name, "data": base64.b64encode(data).decode()}, timeout=60) or {}
        if not isinstance(res.get("path"), str):
            raise RuntimeError("the machine did not store the image")
        return res["path"][:400]
    created, cwd = 0, ""
    if name:
        if name not in host.session_names():
            raise ValueError("no such session")
        created, _, cwd = host.tmux("display-message", "-p", "-t", f"={name}:",
                               "#{session_created}\t#{pane_current_path}").strip().partition("\t")
    return shots.save_upload(handler.body(shots.MAX_UPLOAD), name, int(created or 0), cwd, caption)


def upload_file(handler):
    """One piece of any file, attached in the terminal view: ?up=<id>&off=<bytes so far>&name=<file name>
    &s=<session>, and &final=1 on the last. Returns the stored path after the last piece, else None.
    A file for another machine's session is stored on that machine."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    g = lambda k: (q.get(k) or [""])[0]
    part = shots.append_chunk(g("up"), int(g("off") or 0), handler.body(shots.CHUNK))
    if g("final") != "1":
        return None
    mid, name = remote.split(g("s"))
    if mid:
        try:
            data = part.read_bytes()
        finally:
            part.unlink(missing_ok=True)
        if len(data) > 20 * 1024 * 1024:
            raise ValueError("files for another machine can be at most 20 MB")
        res = remote.call(mid, "file", {"name": shots.safe_name(g("name")),
                                         "data": base64.b64encode(data).decode()}, timeout=120) or {}
        if not isinstance(res.get("path"), str):
            raise RuntimeError("the machine did not store the file")
        return res["path"][:400]
    created, cwd = 0, ""
    if name:
        if name not in host.session_names():
            part.unlink(missing_ok=True)
            raise ValueError("no such session")
        created, _, cwd = host.tmux("display-message", "-p", "-t", f"={name}:",
                               "#{session_created}\t#{pane_current_path}").strip().partition("\t")
    return shots.finish_file(part, g("name"), name, int(created or 0), cwd)


def run_cron_job(body):
    """Start a crontab job now, in a tmux session, with cron's environment.
    Output that the job redirects to a log is followed live in the pane."""
    listing = cron.listing()
    jobs = listing["jobs"]
    try:
        job = jobs[int(body.get("id"))]
    except (TypeError, ValueError, IndexError):
        raise ValueError("no such job")
    if body.get("raw") != job["raw"]:
        raise cron.Conflict("that job changed since you loaded it; reload and try again")
    base = "cron-" + re.sub(r"[^A-Za-z0-9_-]+", "-", job["project"] or "job")[:30]
    taken, name, i = set(host.session_names()), base, 2
    while name in taken:
        name, i = f"{base}-{i}", i + 1
    run = cron.run_command(job, listing["env"])
    log = job["log"]
    if log:  # the job writes to a log: show its new lines while it runs
        run = (f"tail -n 0 -F {shlex.quote(log)} 2>/dev/null & T=$!; {run}; rc=$?; sleep 1; kill $T; "
               f"echo; echo \"[exit $rc] full log: {log}\"")
    else:
        run += '; echo; echo "[exit $?]"'
    host.tmux("new-session", "-d", "-s", name, "-x", "200", "-y", "50", f"{run}; exec bash")
    return name


# ---------------------------------------------------------------- http

LOGIN_HTML = (WEB / "login.html").read_text()
DASH_HTML = (WEB / "index.html").read_text()
SETUP_HTML = (WEB / "setup.html").read_text()
# Changes with every deploy. Open pages compare it with the one they were served and reload, so a tab
# left open across a deploy doesn't keep running the old script.
BUILD = hashlib.sha1(b"".join(p.read_bytes() for p in sorted(Path(__file__).parent.glob("*.py")))
                     + DASH_HTML.encode()).hexdigest()[:12]


AGENT_FILES = {"install.sh": remote.AGENT_DIR / "install.sh", "aidash_agent.py": remote.AGENT_DIR / "aidash_agent.py",
               "host.py": Path(__file__).parent / "host.py"}
AGENT_MAX = 16 * 1024 * 1024  # what an agent may post (uncompressed): a terminal's whole scrollback fits

CSP = ("default-src 'none'; script-src {script}; style-src 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; worker-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "aidash"
    timeout = 30  # a client that stalls (slowloris, bogus Content-Length) loses its thread

    def log_message(self, fmt, *args):
        pass

    def ip(self):
        peer = self.client_address[0]
        if peer in auth.proxy_ips():
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            return self.headers.get("X-Real-IP") or xff or peer
        return peer

    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name and v:
                return v
        return None

    def cookie_token(self):
        return self.cookie(COOKIE)

    def authed(self):
        return auth.valid_token(self.cookie_token())

    def body(self, limit):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        return self.rfile.read(max(0, min(n, limit))) if n > 0 else b""

    def agent_body(self, limit=AGENT_MAX):
        """An agent's JSON body, gzipped or not, at most `limit` bytes once unpacked (no gzip bombs)."""
        if int(self.headers.get("Content-Length") or 0) > limit:
            self.close_connection = True
            raise OverflowError("body too large")
        data = self.body(limit)
        if self.headers.get("Content-Encoding") == "gzip":
            z = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = z.decompress(data, limit)
            if z.unconsumed_tail:
                raise OverflowError("body too large")
        body = json.loads(data or b"{}")
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        return body

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=(), nonce=None, cache="no-store"):
        data = body.encode() if isinstance(body, str) else body
        # Text over 1 KB goes gzipped when the browser takes it: the open terminal's scrollback
        # (re-fetched every 2 s) is ~1 MB of JSON that shrinks ~6x, and the page 157 KB -> 46 KB.
        gz = (len(data) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "")
              and ctype.split(";")[0] in ("text/html", "application/json", "text/javascript"))
        if gz:
            data = gzip.compress(data, 3)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP.format(script=f"'nonce-{nonce}'" if nonce else "'none'"))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to, headers=()):
        self.send(303, "", headers=[("Location", to), *headers])

    def route(self):
        path = urllib.parse.urlsplit(self.path).path
        if not path.startswith(BASE):
            return None
        return path[len(BASE):] or "/"

    def login_page(self, error="", next_url="", code=None, retry=0):
        msg = f'<div class="err">{html.escape(error)}</div>' if error else ""
        page = LOGIN_HTML.replace("{{BASE}}", BASE).replace("{{ERROR}}", msg)
        self.send(code or (200 if not error else 401), page.replace("{{NEXT}}", html.escape(safe_next(next_url or self.path))),
                  headers=[("Retry-After", str(retry))] if retry else ())

    def session_cookie(self, ip):
        return ("Set-Cookie", f"{COOKIE}={auth.make_token(ip)}; Path={BASE}/; Max-Age={auth.SESSION_TTL}; "
                              f"HttpOnly;{'' if INSECURE_COOKIES else ' Secure;'} SameSite=Strict")

    def device_cookie(self):
        return ("Set-Cookie", f"{DEVICE_COOKIE}={auth.device_cookie()}; Path={BASE}/; Max-Age={auth.DEVICE_TTL}; "
                              f"HttpOnly;{'' if INSECURE_COOKIES else ' Secure;'} SameSite=Strict")

    def setup_page(self, error="", pending=None, code=200):
        """Step 1: new password (or the existing one, if only the TOTP is missing). Step 2: scan the QR, enter a code."""
        msg = f'<div class="err">{html.escape(error)}</div>' if error else ""
        if pending:
            pid, secret = pending
            qr = auth.qr_svg(auth.otpauth_uri(secret))
            grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
            body = f"""<p class="step">Step 2 of 2 · Two-factor login</p>
      <p class="hint">Scan this with an authenticator app (Google Authenticator, 1Password, Aegis, …),
        then enter the 6-digit code it shows.</p>
      {f'<div class="qr">{qr}</div>' if qr else ""}
      <p class="hint">{"Or type" if qr else "Type"} this key into the app:</p>
      <code class="secret">{grouped}</code>
      <input type="hidden" name="step" value="confirm">
      <input type="hidden" name="pending" value="{html.escape(pid)}">
      <label for="code">Code from the app</label>
      <input id="code" name="code" inputmode="numeric" pattern="[0-9 ]{{6,7}}" autocomplete="one-time-code" autofocus required>
      <button type="submit">Finish setup</button>"""
        else:
            if auth.CREDS["password"]:  # only the TOTP is missing: prove you know the password
                fields = """
      <p class="hint">A password is set, but no two-factor login yet. Enter the password to add it.</p>
      <label for="pw">Password</label>
      <input id="pw" name="password" type="password" autocomplete="current-password" autofocus required>"""
            else:
                fields = f"""
      <p class="hint">This dashboard has no login yet. Choose a password; next you add an authenticator app.</p>
      <label for="pw">New password <small>(at least {auth.MIN_PASSWORD} characters)</small></label>
      <input id="pw" name="password" type="password" minlength="{auth.MIN_PASSWORD}" autocomplete="new-password" autofocus required>
      <label for="pw2">Repeat the password</label>
      <input id="pw2" name="password2" type="password" minlength="{auth.MIN_PASSWORD}" autocomplete="new-password" required>"""
            steps = 2 if not auth.CREDS["totp"] else 1
            body = f"""<p class="step">Step 1 of {steps} · {"Password" if not auth.CREDS["password"] else "Confirm"}</p>{fields}
      <input type="hidden" name="step" value="start">
      <button type="submit">Continue</button>"""
        page = SETUP_HTML.replace("{{BASE}}", BASE).replace("{{ERROR}}", msg).replace("{{BODY}}", body)
        self.send(code, page)

    def do_GET(self):
        r = self.route()
        if r is None:
            return self.send(404, "not found", "text/plain")
        if r == "/health":
            return self.send(200, "ok", "text/plain")
        if r.startswith("/agent/"):  # the agent's files, for agent/install.sh: public, like the code in the repo
            f = AGENT_FILES.get(r[len("/agent/"):])
            if not f:
                return self.send(404, "not found", "text/plain")
            return self.send(200, f.read_bytes(), "text/plain; charset=utf-8")
        if r == "/logout":
            tok = self.cookie_token()
            if tok:
                auth.drop_token(tok)
            return self.redirect(f"{BASE}/", [("Set-Cookie", f"{COOKIE}=; Path={BASE}/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")])
        if auth.needs_setup():
            if r.startswith("/api/"):
                return self.send(401, '{"error":"setup"}', "application/json")
            return self.setup_page()
        if not self.authed():
            if r.startswith("/api/"):
                return self.send(401, '{"error":"login"}', "application/json")
            return self.login_page()
        if r == "/" or r.startswith("/t/"):  # /t/<session>: the dashboard with that session's terminal open
            nonce = secrets.token_urlsafe(16)
            page = DASH_HTML.replace("{{BASE}}", BASE).replace("{{BUILD}}", BUILD).replace("{{COLOR}}", get_color()).replace("<script>", f'<script nonce="{nonce}">', 1)
            return self.send(200, page, nonce=nonce)
        if r == "/tick.js":  # a worker's timer: not throttled in a background tab like the page's own timers
            return self.send(200, "setInterval(() => postMessage(0), 5000);", "text/javascript")
        if r == "/api/sessions":
            sessions, error = all_sessions()
            data = {"ok": not error, "now": int(time.time()), "sessions": sessions, "limits": read_limits()}
            if error:
                data["error"] = error
            data["machines"] = remote.listing()
            data["agent_version"] = remote.VERSION
            data["ram"] = host.read_ram()
            data["cpu"] = host.read_cpu()
            data["shots_rev"] = shots.rev()
            data["build"] = BUILD
            return self.send(200, json.dumps(data), "application/json")
        if r.startswith("/api/cron"):
            return self.cron_get(r)
        if r == "/api/shots":
            return self.send(200, json.dumps({"shots": shot_list(), **shots.info()}), "application/json")
        if r.startswith("/shots/"):  # /shots/<shared|uploads>/<id>.<ext>
            _, src, name = (r[1:].split("/") + ["", ""])[:3]
            hit = shots.file_for(src, name)
            if not hit:
                return self.send(404, "not found", "text/plain")
            # ids are never reused, so the browser may keep the image (but no shared cache may)
            return self.send(200, hit[0].read_bytes(), hit[1], cache="private, max-age=604800, immutable")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if r == "/api/projects":  # ?m=<machine>: the folders new sessions can start in there
            mid = (q.get("m") or [""])[0]
            try:
                return self.send(200, json.dumps({"projects": remote.projects(mid) if mid else host.projects()}), "application/json")
            except Exception as e:
                return self.send(502, json.dumps({"error": str(e)}), "application/json")
        if r == "/api/skills":  # the skills a Claude session in that folder sees (cron "Claude skill" jobs)
            path = (q.get("path") or [""])[0]
            if not any(p["path"] == path for p in host.projects()):
                return self.send(404, '{"error":"unknown project"}', "application/json")
            return self.send(200, json.dumps(host.skills_for(path)), "application/json")
        if r == "/api/pane":
            # ?n=<last lines> (absent: the whole scrollback), ?h=<hash of the last answer>: unchanged -> {"same": true}
            try:
                mid, name = remote.split((q.get("s") or [""])[0])
                try:
                    n = max(20, min(int((q.get("n") or [""])[0]), 20000))
                except ValueError:
                    n = None
                if mid:
                    lines = remote.pane(mid, name)
                elif name not in host.session_names():
                    return self.send(404, '{"error":"no such session"}', "application/json")
                else:
                    lines = host.pane_html(name, n)
                if n:
                    lines = lines[-n:]
                h = hashlib.md5("\n".join(lines).encode()).hexdigest()[:16]
                if (q.get("h") or [""])[0] == h:
                    return self.send(200, json.dumps({"same": True, "h": h}), "application/json")
                return self.send(200, json.dumps({"html": lines, "h": h}), "application/json")
            except Exception as e:
                return self.send(500, json.dumps({"error": str(e)}), "application/json")
        return self.send(404, "not found", "text/plain")

    def do_POST(self):
        r = self.route()
        if r and r.startswith("/api/"):
            return self.api_post(r)
        if r and r.startswith("/agent/"):
            return self.agent_post(r)
        if r == "/setup":
            return self.setup_post()
        if r != "/login":
            return self.send(404, "not found", "text/plain")
        if auth.needs_setup():
            return self.redirect(f"{BASE}/")
        ip = self.ip()
        form = urllib.parse.parse_qs(self.body(4096).decode(errors="replace"))
        code = (form.get("code") or [""])[0]
        next_url = safe_next((form.get("next") or [""])[0])
        ok, retry, _ = auth.login_attempt(code, self.cookie(DEVICE_COOKIE))
        if ok:
            remember = (form.get("remember") or [""])[0] == "1"
            return self.redirect(next_url, [self.session_cookie(ip)] + ([self.device_cookie()] if remember else []))
        if retry:
            mins = -(-retry // 60)
            wait = f"{mins} minute{'s' * (mins != 1)}" if retry >= 60 else f"{retry} seconds"
            return self.login_page(f"{auth.FAIL_MSG} Locked: try again in {wait}.", next_url, 429, retry)
        time.sleep(1)
        return self.login_page(auth.FAIL_MSG, next_url)

    def setup_post(self):
        if not auth.needs_setup():
            return self.redirect(f"{BASE}/")
        ip = self.ip()
        if auth.throttled(ip):
            return self.setup_page("Too many attempts. Try again in a few minutes.", code=429)
        form = urllib.parse.parse_qs(self.body(4096).decode(errors="replace"))
        arg = lambda k: (form.get(k) or [""])[0]
        if arg("step") == "confirm":
            pid = arg("pending")
            pending = auth.setup_pending(pid)
            try:
                auth.setup_confirm(pid, arg("code"))
            except ValueError as e:
                auth.record_fail(ip)
                return self.setup_page(str(e), (pid, pending["totp"]) if pending else None, 400)
            return self.redirect(f"{BASE}/", [self.session_cookie(ip)])
        try:
            pending = auth.setup_start(arg("password"), arg("password2"))
        except PermissionError as e:
            auth.record_fail(ip)
            time.sleep(1)
            return self.setup_page(str(e), code=401)
        except ValueError as e:
            return self.setup_page(str(e), code=400)
        if pending:
            return self.setup_page(pending=pending)
        return self.redirect(f"{BASE}/", [self.session_cookie(ip)])

    def cron_get(self, r):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        arg = lambda k: (q.get(k) or [""])[0]
        try:
            if not cron.available():
                return self.send(200, json.dumps({"available": False, "path": str(cron.crontab_path())}), "application/json")
            if r == "/api/cron":
                data = {"available": True, "now": int(time.time()), **cron.listing()}
            elif r == "/api/cron/raw":
                text = cron.read_text()
                data = {"text": text, "rev": cron.rev(text)}
            elif r == "/api/cron/preview":
                sched = " ".join(arg("s").split())
                if sched.lower() == "@reboot":
                    data = {"human": "at boot", "next": []}
                else:
                    data = {"human": cron.describe(sched), "next": cron.next_runs(sched, 5)}
            elif r == "/api/cron/log":
                job = cron.listing()["jobs"][int(arg("id"))]
                if not job["log"]:
                    raise ValueError("this job doesn't write to a log file (>> /var/log/... 2>&1)")
                data = {"path": job["log"], **cron.tail_log(job["log"])}
            else:
                return self.send(404, "not found", "text/plain")
            return self.send(200, json.dumps(data), "application/json")
        except (ValueError, IndexError) as e:
            return self.send(400, json.dumps({"error": str(e) or "bad request"}), "application/json")
        except Exception as e:
            return self.send(500, json.dumps({"error": str(e)}), "application/json")

    def agent_post(self, r):
        """Another machine's agent (remote.py): a pairing code, or else its token. Never the login cookie."""
        def reply(code, obj):
            return self.send(code, json.dumps(obj), "application/json")
        try:
            if r == "/agent/pair":
                if remote.pair_throttled():
                    return reply(429, {"error": "too many wrong pairing codes; try again in an hour"})
                try:
                    return reply(200, remote.pair(self.agent_body(4096).get("code") or ""))
                except PermissionError as e:
                    time.sleep(1)
                    return reply(403, {"error": str(e)})
            mid = remote.authenticate(self.headers.get("Authorization"))
            if not mid:
                return reply(401, {"error": "unknown token: pair this machine again"})
            if r == "/agent/state":
                return reply(200, remote.push_state(mid, self.agent_body()))
            if r == "/agent/poll":
                return reply(200, {"cmds": remote.poll(mid)})
            if r == "/agent/result":
                remote.result(mid, self.agent_body())
                return reply(200, {"ok": True})
            return reply(404, {"error": "not found"})
        except OverflowError as e:
            return reply(413, {"error": str(e)})
        except (ValueError, zlib.error) as e:
            return reply(400, {"error": str(e) or "bad request"})

    def api_post(self, r):
        def reply(code, obj):
            return self.send(code, json.dumps(obj), "application/json")
        if not self.authed():
            return reply(401, {"error": "login"})
        if self.headers.get("X-AIDash") != "1":
            return reply(403, {"error": "missing X-AIDash header"})
        try:
            if r == "/api/shots/upload":
                if int(self.headers.get("Content-Length") or 0) > shots.MAX_UPLOAD:
                    self.close_connection = True
                    return reply(413, {"error": f"image too large (max {shots.MAX_UPLOAD // 1024 // 1024} MB)"})
                return reply(200, {"ok": True, "path": upload_shot(self)})
            if r == "/api/files/upload":
                if int(self.headers.get("Content-Length") or 0) > shots.CHUNK:
                    self.close_connection = True
                    return reply(413, {"error": "piece too large"})
                return reply(200, {"ok": True, "path": upload_file(self)})
            body = json.loads(self.body(65536) or b"{}")
            if r == "/api/shots/delete":
                shots.delete(str(body.get("src") or ""), str(body.get("id") or ""))
                return reply(200, {"ok": True})
            if r == "/api/new":
                name, mid = str(body.get("name") or "").strip(), str(body.get("machine") or "")
                args = (str(body.get("path") or ""), name, bool(body.get("resume")), str(body.get("prompt") or "").strip()[:4000])
                if mid:
                    remote.split(f"{mid}:{name}")
                    remote.call(mid, "new", dict(zip(("path", "name", "resume", "prompt"), args)))
                else:
                    host.new_session(*args)
                return reply(200, {"ok": True, "name": name, "id": f"{mid}:{name}" if mid else name})
            if r.startswith("/api/machines/"):
                op, mid = r[len("/api/machines/"):], str(body.get("id") or "")
                if op == "add":
                    return reply(200, {"ok": True, **remote.add(body.get("name") or "")})
                if op == "code":
                    return reply(200, {"ok": True, **remote.pair_code(mid)})
                if op == "remove":
                    remote.remove(mid)
                    return reply(200, {"ok": True})
                return reply(404, {"error": "not found"})
            if r == "/api/color":
                set_color(str(body.get("color") or ""))
                return reply(200, {"ok": True})
            if r == "/api/speak":  # {s, state}: a sentence or two to read aloud about that session
                mid, name = remote.split(str(body.get("s") or ""))
                if mid:
                    lines = remote.pane(mid, name)[-400:]
                elif name in host.session_names():
                    lines = host.pane_html(name, 400)
                else:
                    return reply(404, {"error": "no such session"})
                state = body.get("state") if body.get("state") in speak.STATES else "idle"
                return reply(200, {"ok": True, "text": speak.summarize(lines, state, str(body.get("s") or ""))})
            if r.startswith("/api/cron/"):
                if not cron.available():
                    return reply(400, {"error": "the crontab is not mounted or not writable"})
                op = r[len("/api/cron/"):]
                if op == "run":
                    return reply(200, {"ok": True, "name": run_cron_job(body)})
                if op == "raw":
                    return reply(200, {"ok": True, "rev": cron.write(str(body.get("text") or ""), str(body.get("rev") or "x"))})
                return reply(200, {"ok": True, "rev": cron.mutate(op, body)})
            mid, name = remote.split(str(body.get("s") or ""))
            if r in ("/api/hide", "/api/star"):
                mark = {"/api/hide": "hidden", "/api/star": "starred"}[r]
                set_marked(mark, mid, name, int(body.get("created") or 0), bool(body.get(mark, True)))
                return reply(200, {"ok": True})
            if mid:  # another machine's session: its agent checks and does it (waking Claude can take a while)
                if r == "/api/send":
                    remote.call(mid, "send", {"name": name, "text": str(body.get("text") or "")[:20000],
                                              "enter": bool(body.get("enter", True))}, timeout=45)
                elif r == "/api/keys":
                    remote.call(mid, "keys", {"name": name, "keys": body.get("keys") or []}, timeout=45)
                elif r == "/api/kill":
                    remote.call(mid, "kill", {"name": name})
                else:
                    return reply(404, {"error": "not found"})
                return reply(200, {"ok": True})
            if name not in host.session_names():
                return reply(404, {"error": "no such session"})
            if r in ("/api/send", "/api/keys"):
                host.wake(name)
            if r == "/api/send":
                host.send_text(name, str(body.get("text") or "")[:20000], bool(body.get("enter", True)))
            elif r == "/api/keys":
                host.press_keys(name, body.get("keys") or [])
            elif r == "/api/kill":
                host.kill_session(name)
            else:
                return reply(404, {"error": "not found"})
            return reply(200, {"ok": True})
        except cron.Conflict as e:
            return reply(409, {"error": str(e)})
        except ValueError as e:
            return reply(400, {"error": str(e)})
        except Exception as e:
            return reply(500, {"error": str(e)})


if __name__ == "__main__":
    auth.startup()
    remote.load()
    print(shots.install_skill(os.environ.get("DASHBOARD_URL") or f"https://{os.environ.get('VIRTUAL_HOST', 'localhost')}{BASE}/"),
          flush=True)
    if host.SLEEP_AFTER:
        threading.Thread(target=host.sleeper, daemon=True).start()
    inputs.start()
    print(f"aidash on :{PORT}{BASE}/", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

