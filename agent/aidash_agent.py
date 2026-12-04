#!/usr/bin/env python3
"""AI dashboard agent: puts this machine's tmux sessions (Claude sessions, batch runs, shells)
on an AI dashboard running elsewhere, and lets the dashboard drive them like its own.

    python3 aidash_agent.py pair https://example.com/ai ABCD-EFGH-JKLM [--read-only] [--roots DIR:DIR]
    python3 aidash_agent.py run

It only connects out (HTTPS, nothing listens here) and runs host.py, the dashboard's own
session code, next to this file. Whatever the dashboard asks for, it checks and does itself:
show a session's terminal, list the folders new sessions can start in, and unless it was
paired with --read-only, type into a session, press one of a few keys, end a session, start a
Claude session in one of its folders, or store an image you attach for a session. Nothing else
runs: there is no shell command, file read or update from the dashboard.

The token from pairing is in ~/.config/aidash-agent/config.json (mode 600). Removing the machine
in the dashboard revokes it; the agent then stops (exit status 3) until it is paired again.
Needs Linux (or WSL) with tmux, and Python 3.8+. Stdlib only.
"""

import argparse
import base64
import gzip
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "aidash-agent" / "config.json"
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local" / "state") / "aidash-agent"
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
HERE = Path(__file__).resolve().parent
# Installed, host.py sits next to this file; in the dashboard's repo it is one folder up.
HOST_DIR = HERE if (HERE / "host.py").is_file() else HERE.parent
REVOKED = 3            # exit status when the dashboard no longer accepts the token
WRITE_OPS = {"send", "keys", "kill", "new", "upload", "file"}
MAX_UPLOAD = 20 * 1024 * 1024
UPLOAD_KEEP_DAYS = 14


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def version():
    """Hash of the code that runs; the dashboard compares it with what it serves."""
    h = hashlib.sha256()
    for f in (HERE / "aidash_agent.py", HOST_DIR / "host.py"):
        h.update(f.read_bytes())
    return h.hexdigest()[:12]


def load_config():
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return None


def save_config(cfg):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(CONFIG.parent, 0o700)
    tmp = CONFIG.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, CONFIG)


def check_url(url):
    u = urllib.parse.urlsplit(url)
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        raise SystemExit(f"refusing {url}: the dashboard must be https:// (plain http only for localhost)")
    return url.rstrip("/")


# ---------------------------------------------------------------- talking to the dashboard

class Revoked(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would send the Authorization header to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, url, token=None, ca_file=None):
        self.url, self.token = check_url(url), token
        ctx = ssl.create_default_context(cafile=ca_file)  # verifies the certificate and the host name
        self.opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ctx))
        self.ua = f"aidash-agent/{version()}"

    def post(self, path, body, timeout=30):
        data = gzip.compress(json.dumps(body, separators=(",", ":")).encode(), 6)
        req = urllib.request.Request(self.url + path, data=data, method="POST", headers={
            "Content-Type": "application/json", "Content-Encoding": "gzip", "User-Agent": self.ua,
            **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return json.loads(r.read(64 * 1024 * 1024) or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 401 and self.token:
                raise Revoked() from None
            try:
                msg = json.loads(e.read(4096)).get("error")
            except ValueError:
                msg = None
            raise RuntimeError(f"{path}: HTTP {e.code}{': ' + msg if msg else ''}") from None


# ---------------------------------------------------------------- pairing

def pair(args):
    url = check_url(args.url)
    try:
        r = Client(url, ca_file=args.ca_file).post("/agent/pair", {"code": args.code, "hostname": socket.gethostname()})
    except RuntimeError as e:
        raise SystemExit(f"pairing failed: {e}")
    except (urllib.error.URLError, OSError) as e:
        raise SystemExit(f"can't reach {url}: {getattr(e, 'reason', e)}")
    old = load_config() or {}
    cfg = {"url": url, "token": r["token"], "machine": r["machine"], "name": r["name"],
           "read_only": args.read_only, "roots": args.roots.split(":") if args.roots else old.get("roots"),
           "idle_sleep_min": args.idle_sleep_min if args.idle_sleep_min is not None else old.get("idle_sleep_min", 0),
           "tmux_socket": args.tmux_socket or old.get("tmux_socket"), "ca_file": args.ca_file}
    save_config(cfg)
    print(f"Paired as \"{r['name']}\" ({r['machine']}){' read-only' if args.read_only else ''}. Config: {CONFIG}")


# ---------------------------------------------------------------- running

def setup_host(cfg):
    """Point host.py at this user's tmux, ~/.claude and project folders, then import it."""
    roots = [str(Path(r).expanduser()) for r in (cfg.get("roots") or []) if r]
    if not roots:
        roots = [str(HOME / "projects")] if (HOME / "projects").is_dir() else [str(HOME)]
    tmpdir = os.environ.get("TMUX_TMPDIR") or "/tmp"
    os.environ.update({
        "TMUX_SOCKET": cfg.get("tmux_socket") or f"{tmpdir}/tmux-{os.getuid()}/default",
        "PROJECTS_ROOT": roots[0], "EXTRA_ROOTS": ":".join(roots[1:]),
        "CLAUDE_SESSIONS": str(CLAUDE_DIR / "sessions"), "CLAUDE_PROJECTS": str(CLAUDE_DIR / "projects"),
        "USER_SKILLS": str(CLAUDE_DIR / "skills"), "SLEEP_DIR": str(STATE / "asleep"),
        "IDLE_SLEEP_MIN": str(int(cfg.get("idle_sleep_min") or 0)),
    })
    sys.path.insert(0, str(HOST_DIR))
    import host
    return host


class Agent:
    def __init__(self, cfg):
        self.cfg, self.host = cfg, setup_host(cfg)
        self.client = Client(cfg["url"], cfg["token"], cfg.get("ca_file"))
        self.read_only = bool(cfg.get("read_only"))
        self.push_now = threading.Event()
        self.revoked = threading.Event()
        self.slots = threading.BoundedSemaphore(8)
        self.info = {"hostname": socket.gethostname(), "os": f"{platform.system()} {platform.release()}"[:80],
                     "user": os.environ.get("USER") or str(os.getuid()), "version": version(), "read_only": self.read_only}

    def state(self):
        h = self.host
        body = {"info": self.info}
        try:
            body["sessions"] = [{k: v for k, v in s.items() if k not in ("claude", "target")} for s in h.collect()]
        except Exception as e:  # no tmux server yet, ...
            body.update(sessions=[], error=str(e))
        body["ram"], body["cpu"] = h.read_ram(), h.read_cpu()
        return body

    def state_loop(self):
        fails = 0
        while not self.revoked.is_set():
            watch = False
            try:
                watch = self.client.post("/agent/state", self.state()).get("watch", False)
                if fails:
                    log("connected again")
                fails = 0
            except Revoked:
                return self.revoke()
            except Exception as e:
                fails += 1
                if fails in (1, 10) or fails % 100 == 0:
                    log(f"can't send state: {e}")
            # every 3 s while someone looks at the dashboard, else every 15 s; at once after an action
            self.push_now.wait(min(60, 3 * 2 ** min(fails, 4)) if fails else 3 if watch else 15)
            self.push_now.clear()

    def poll_loop(self):
        fails = 0
        while not self.revoked.is_set():
            try:
                cmds = self.client.post("/agent/poll", {}, timeout=60).get("cmds") or []
                fails = 0
            except Revoked:
                return self.revoke()
            except Exception as e:
                fails += 1
                if fails == 1:
                    log(f"can't poll: {e}")
                time.sleep(min(60, 2 ** min(fails, 6)))
                continue
            for c in cmds:
                if isinstance(c, dict):
                    self.slots.acquire()
                    threading.Thread(target=self.run_cmd, args=(c,), daemon=True).start()

    def revoke(self):
        if not self.revoked.is_set():
            log("the dashboard no longer accepts this machine's token (removed or paired again); stopping. "
                "Pair it again with: aidash_agent.py pair <url> <code>")
            self.revoked.set()

    def run_cmd(self, c):
        op, args = c.get("op"), c.get("args") if isinstance(c.get("args"), dict) else {}
        try:
            if self.read_only and op in WRITE_OPS:
                raise PermissionError("this machine is read-only (paired with --read-only)")
            res = {"id": c.get("id"), "ok": True, "data": self.do(op, args)}
        except Exception as e:
            res = {"id": c.get("id"), "ok": False, "error": str(e) or type(e).__name__}
        finally:
            self.slots.release()
        if op in WRITE_OPS and res["ok"]:
            log(f"{op} {args.get('name', '')}".rstrip())
            self.push_now.set()
        try:
            self.client.post("/agent/result", res, timeout=60)
        except Revoked:
            self.revoke()
        except Exception as e:
            log(f"can't send the result of {op}: {e}")

    def session(self, args):
        name = str(args.get("name") or "")
        if name not in self.host.session_names():
            raise ValueError("no such session")
        return name

    def do(self, op, args):
        h = self.host
        if op == "pane":
            return {"html": h.pane_html(self.session(args), 5000)}
        if op == "projects":
            return {"projects": h.projects()}
        if op == "send":
            name = self.session(args)
            h.wake(name)
            h.send_text(name, str(args.get("text") or "")[:20000], bool(args.get("enter", True)))
        elif op == "keys":
            name = self.session(args)
            keys = args.get("keys") if isinstance(args.get("keys"), list) else []
            h.wake(name)
            h.press_keys(name, [str(k) for k in keys[:20]])
        elif op == "kill":
            h.kill_session(self.session(args))
        elif op == "new":
            h.new_session(str(args.get("path") or ""), str(args.get("name") or ""),
                          bool(args.get("resume")), str(args.get("prompt") or "")[:4000])
        elif op == "upload":
            return {"path": save_upload(str(args.get("data") or ""))}
        elif op == "file":
            return {"path": save_file(str(args.get("name") or ""), str(args.get("data") or ""))}
        else:
            raise ValueError(f"unknown command {op!r}")
        return None

    def run(self):
        h = self.host
        log(f"aidash agent {self.info['version']}: {self.cfg['name']} ({self.cfg['machine']}) -> {self.cfg['url']}"
            f"{' (read-only)' if self.read_only else ''}; tmux {h.TMUX_SOCKET}; folders {', '.join(h.ROOTS)}")
        if h.SLEEP_AFTER:
            threading.Thread(target=h.sleeper, daemon=True).start()
        threading.Thread(target=self.poll_loop, daemon=True).start()
        self.state_loop()
        sys.exit(REVOKED)


SIGNATURES = [(b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif")]


def save_upload(b64):
    """An image attached in the dashboard, for a session here: saved privately, its path goes in the message."""
    data = base64.b64decode(b64, validate=True)
    if len(data) > MAX_UPLOAD:
        raise ValueError("image too large")
    ext = next((e for sig, e in SIGNATURES if data.startswith(sig)), None)
    if not ext and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = "webp"
    if not ext:
        raise ValueError("not a PNG, JPEG, GIF or WebP image")
    d = STATE / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    cutoff = time.time() - UPLOAD_KEEP_DAYS * 86400
    for old in d.iterdir():
        try:
            if old.stat().st_mtime < cutoff:
                shutil.rmtree(old) if old.is_dir() else old.unlink()
        except OSError:
            pass
    p = d / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.{ext}"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return str(p)


def save_file(name, b64):
    """Any other file attached in the dashboard: saved privately under its own name, in a folder of its own."""
    data = base64.b64decode(b64, validate=True)
    if len(data) > MAX_UPLOAD:
        raise ValueError("file too large")
    name = re.sub(r"[^\w.+@-]+", "_", os.path.basename(name.replace("\\", "/"))).strip("._")[-120:] or "file"
    d = STATE / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    sub = d / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    sub.mkdir(mode=0o700)
    p = sub / name
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return str(p)


def main():
    ap = argparse.ArgumentParser(description="Put this machine's tmux sessions on an AI dashboard.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("pair", help="pair with a dashboard, using the code from its Machines dialog")
    p.add_argument("url", help="the dashboard's address, e.g. https://example.com/ai")
    p.add_argument("code", help="the one-time pairing code")
    p.add_argument("--read-only", action="store_true", help="the dashboard can only watch, not type, end or start sessions")
    p.add_argument("--roots", help="folders new sessions can start in, ':'-separated (default ~/projects, else ~)")
    p.add_argument("--idle-sleep-min", type=int, help="put idle Claude sessions to sleep after N minutes (default 0 = never)")
    p.add_argument("--tmux-socket", help="tmux socket, if not the default one (tmux -L / -S)")
    p.add_argument("--ca-file", help="CA certificate to trust, for a dashboard with its own certificate")
    sub.add_parser("run", help="run (the default)")
    args = ap.parse_args()
    if args.cmd == "pair":
        return pair(args)
    cfg = load_config()
    if not cfg or not cfg.get("token"):
        raise SystemExit(f"not paired yet: run  {sys.argv[0]} pair <dashboard url> <code>")
    STATE.mkdir(parents=True, exist_ok=True)
    try:
        Agent(cfg).run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
