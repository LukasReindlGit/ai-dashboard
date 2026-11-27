"""Other machines on the dashboard: each one runs agent/aidash_agent.py, which connects out to
this dashboard over HTTPS (so the machine needs no open port and can sit behind NAT) and runs
host.py there, the same session code this host uses.

Pairing: "Add machine" in the page makes a one-time code (10 minutes). The agent trades it at
POST /agent/pair for the machine's token: 256 random bits, of which only the sha256 is kept
(data/machines.json). Removing the machine, or pairing it again, revokes the token.

Then the agent, with "Authorization: Bearer <token>":
  POST /agent/state   its sessions, RAM, CPU (every few seconds while someone is watching)
  POST /agent/poll    long poll: waits up to POLL_WAIT s for commands for it
  POST /agent/result  the answer to one command
Commands are the few things the page can do to a session (pane, send, keys, kill, new,
projects, upload); the agent checks and runs them itself, and refuses all but pane and
projects if it was started read-only.

Everything an agent sends is untrusted: a compromised machine must not get at the dashboard
or the other machines. clean_*() rebuild each session field by field, with types, lengths and
enums, and terminal HTML must match TERM_LINE (the exact spans host.ansi_lines() writes) or is
reduced to escaped plain text. An agent can only answer its own commands.
"""

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

import auth

STATE_DIR = Path(os.environ.get("STATE_DIR", "/data"))
MACHINES_FILE = STATE_DIR / "machines.json"
AGENT_DIR = Path(__file__).parent / "agent"
MACHINE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
PAIR_TTL = 600
POLL_WAIT = 25
ONLINE = 45        # online while it polled within this many seconds
WATCH = 30         # someone is watching while the page asked for sessions within this many seconds
PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I

LOCK = threading.Lock()
MACHINES = {}      # id -> {"name", "token": sha256 hex | None, "created", "paired"}
PAIRING = {}       # sha256(code) -> (machine id, expires)
PAIR_FAILS = []
LIVE = {}          # id -> Live
WATCHED = {"t": 0}


def agent_version():
    """What the agent files served from here hash to; an agent that reports another is outdated."""
    h = hashlib.sha256()
    for f in ("aidash_agent.py", "../host.py"):
        h.update((AGENT_DIR / f).read_bytes())
    return h.hexdigest()[:12]


VERSION = agent_version()


class Live:
    """A machine's connection: its last state and the commands on their way to it."""

    def __init__(self):
        self.cond = threading.Condition(LOCK)
        self.queue = []      # commands not picked up yet
        self.calls = {}      # command id -> {"done": Event, "ok", "data", "error"}
        self.poll_gen = 0    # a newer poll ends the older one (the agent restarted)
        self.seen = 0
        self.state = None
        self.state_at = 0


def live(mid):
    return LIVE.setdefault(mid, Live())


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


# ---------------------------------------------------------------- machines

def load():
    try:
        MACHINES.update(json.loads(MACHINES_FILE.read_text()).get("machines", {}))
    except (OSError, ValueError):
        pass


def save():
    auth.write_private(MACHINES_FILE, json.dumps({"machines": MACHINES}, indent=1))


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24].strip("-")
    return s or "machine"


def add(name):
    name = " ".join(str(name).split())[:40]
    if not name:
        raise ValueError("give the machine a name")
    with LOCK:
        base, mid, i = slug(name), slug(name), 2
        while mid in MACHINES:
            mid = f"{base[:21]}-{i}"
            i += 1
        MACHINES[mid] = {"name": name, "token": None, "created": int(time.time()), "paired": None}
        save()
    return pair_code(mid)


def pair_code(mid):
    """A new one-time code for the machine (replaces its unused one)."""
    with LOCK:
        if mid not in MACHINES:
            raise ValueError("no such machine")
        now = time.time()
        for k, (m, exp) in list(PAIRING.items()):
            if m == mid or exp < now:
                del PAIRING[k]
        raw = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(12))  # 60 bits
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        PAIRING[sha(raw)] = (mid, now + PAIR_TTL)
    return {"id": mid, "name": MACHINES[mid]["name"], "code": code, "expires": int(now + PAIR_TTL)}


def remove(mid):
    with LOCK:
        if MACHINES.pop(mid, None) is None:
            raise ValueError("no such machine")
        save()
        for k, (m, _) in list(PAIRING.items()):
            if m == mid:
                del PAIRING[k]
        lv = LIVE.pop(mid, None)
        if lv:
            for c in lv.calls.values():
                c.update(ok=False, error="the machine was removed")
                c["done"].set()
            lv.cond.notify_all()


def pair_throttled():
    now = time.time()
    with LOCK:
        PAIR_FAILS[:] = [t for t in PAIR_FAILS if now - t < 3600]
        return len(PAIR_FAILS) >= 20


def pair(code):
    """Trade a one-time code for the machine's token (only ever shown to the agent)."""
    raw = re.sub(r"[^A-Z0-9]", "", str(code).upper())
    with LOCK:
        hit = PAIRING.pop(sha(raw), None) if len(raw) == 12 else None
        if not hit or hit[1] < time.time() or hit[0] not in MACHINES:
            PAIR_FAILS.append(time.time())
            raise PermissionError("unknown or expired pairing code")
        mid = hit[0]
        token = "aidm_" + secrets.token_urlsafe(32)
        MACHINES[mid].update(token=sha(token), paired=int(time.time()))
        save()
        old = LIVE.pop(mid, None)  # an agent still running with the old token loses its connection
        if old:
            old.cond.notify_all()
    return {"machine": mid, "name": MACHINES[mid]["name"], "token": token}


def authenticate(header):
    """The machine id for an "Authorization: Bearer <token>" header, or None."""
    tok = (header or "").removeprefix("Bearer ").strip()
    if not tok.startswith("aidm_"):
        return None
    h = sha(tok)
    for mid, m in list(MACHINES.items()):
        if m.get("token") and hmac.compare_digest(m["token"], h):
            return mid
    return None


def online(mid):
    lv = LIVE.get(mid)
    return bool(lv and time.time() - lv.seen < ONLINE)


def reliable(mid):
    """Online, and its last report has its sessions (not an error such as "no tmux server")."""
    lv = LIVE.get(mid)
    return online(mid) and bool(lv.state) and not lv.state.get("error")


def listing():
    now = time.time()
    out = []
    with LOCK:
        codes = {m: exp for m, exp in PAIRING.values() if exp > now}
        for mid, m in sorted(MACHINES.items(), key=lambda kv: kv[1]["name"].lower()):
            lv = LIVE.get(mid)
            st = (lv.state if lv else None) or {}
            info = st.get("info", {})
            out.append({
                "id": mid, "name": m["name"], "created": m["created"], "paired": m["paired"],
                "online": online(mid), "seen": int(lv.seen) if lv and lv.seen else None,
                "pairing": int(codes[mid]) if mid in codes else None,
                "sessions": len(st.get("sessions", [])), "error": st.get("error"),
                "ram": st.get("ram"), "cpu": st.get("cpu"), **info,
                "outdated": bool(info.get("version")) and info.get("version") != VERSION,
            })
    return out


def name_of(mid):
    m = MACHINES.get(mid)
    return m["name"] if m else mid


# ---------------------------------------------------------------- what agents send

KINDS = {"claude", "batch", "shell"}
STATES = {"attention", "working", "waiting", "limit", "idle", "done"}
DECL = (r"(?:(?:color|background):(?:#[0-9a-f]{6}|var\(--term(?:-text)?\))|font-weight:700|opacity:\.6"
        r"|font-style:italic|text-decoration:(?:underline|line-through|underline line-through))")
# One terminal line as host.ansi_lines() writes it: escaped text, flat styled spans, a rule.
TERM_LINE = re.compile(rf'(?:[^<>]|<span style="{DECL}(?:;{DECL})*">[^<>]*</span>|<span class="rule"></span>)*')
ISSUES_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?/[\w.~/-]{1,200}/issues")
SKILL_NAME = re.compile(r"^[\w:.-]{1,80}$")


def text(v, n=200):
    return v[:n] if isinstance(v, str) else None


def num(v, lo=0, hi=2 ** 53):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return min(max(v, lo), hi)


def inum(v, lo=0, hi=2 ** 53):
    v = num(v, lo, hi)
    return int(v) if v is not None else None


def term_line(v):
    v = text(v, 8000) or ""
    if TERM_LINE.fullmatch(v):
        return v
    return html.escape(html.unescape(re.sub(r"<[^>]*>?", "", v)), quote=False)


def term_lines(v, n):
    return [term_line(x) for x in v[-n:]] if isinstance(v, list) else []


def clean_skills(v):
    if not isinstance(v, dict):
        return None
    def side(lst):
        lst = lst if isinstance(lst, list) else []
        return [{"name": x["name"], "desc": text(x.get("desc")) or "", "hint": text(x.get("hint"), 80) or ""}
                for x in lst[:200] if isinstance(x, dict) and isinstance(x.get("name"), str) and SKILL_NAME.match(x["name"])]
    return {"project": side(v.get("project")), "user": side(v.get("user"))}


def clean_batch(b):
    if not isinstance(b, dict):
        return None
    ints = lambda v: [i for i in (inum(x) for x in (v if isinstance(v, list) else [])[:1000]) if i is not None]
    cur, sl = b.get("current"), b.get("sleeping")
    events = []
    for e in (b.get("events") if isinstance(b.get("events"), list) else [])[-8:]:
        if isinstance(e, dict):
            out = text(e.get("outcome"), 20) or ""
            events.append({"t": text(e.get("t"), 12) or "", "issue": inum(e.get("issue")),
                           "outcome": out if re.fullmatch(r"\w+", out) else "other",
                           "dur": text(e.get("dur"), 20), "text": text(e.get("text"), 220) or ""})
    jobs = []
    for e in (b.get("jobs") if isinstance(b.get("jobs"), list) else [])[-200:]:
        if isinstance(e, dict):
            out = text(e.get("outcome"), 20) or ""
            fl = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e9 else None
            jobs.append({"t": text(e.get("t"), 12) or "", "issue": inum(e.get("issue")),
                         "outcome": out if re.fullmatch(r"\w+", out) else "other",
                         "dur": text(e.get("dur"), 20), "text": text(e.get("text"), 220) or "",
                         "title": text(e.get("title"), 120) or "", "minutes": fl(e.get("minutes")),
                         "cost": fl(e.get("cost")), "turns": inum(e.get("turns")), "model": text(e.get("model"), 40)})
    return {
        "jobs": jobs, "planned": inum(b.get("planned")), "merged": ints(b.get("merged")), "failed": ints(b.get("failed")),
        "current": {"issue": inum(cur.get("issue")) or 0, "title": text(cur.get("title")) or "",
                    "how": text(cur.get("how")) or "", "t": text(cur.get("t"), 12) or ""} if isinstance(cur, dict) else None,
        "events": events, "limit": text(b.get("limit"), 160),
        "sleeping": {"min": inum(sl.get("min")) or 0, "t": text(sl.get("t"), 12) or ""} if isinstance(sl, dict) else None,
        "done": b.get("done") is True,
    }


def clean_session(d, mid):
    if not isinstance(d, dict) or not isinstance(d.get("name"), str) or not re.fullmatch(r"[^:\s]{1,80}", d["name"]):
        return None
    kind = d.get("kind") if d.get("kind") in KINDS else "shell"
    task = d.get("task") if isinstance(d.get("task"), dict) else None
    project = text(d.get("project"), 80) or "?"
    url = text(d.get("issues_url"), 300)
    return {
        "name": d["name"], "id": f"{mid}:{d['name']}", "machine": mid,
        "kind": kind, "state": d.get("state") if d.get("state") in STATES else "idle",
        "label": text(d.get("label"), 80) or "", "project": project, "family": text(d.get("family"), 80) or project,
        "path": text(d.get("path"), 400) or "", "created": inum(d.get("created")) or 0,
        "attached": d.get("attached") is True, "windows": inum(d.get("windows"), 1, 999) or 1,
        "activity": inum(d.get("activity")) or 0, "command": text(d.get("command"), 80) or "",
        "batch_cmd": text(d.get("batch_cmd"), 300), "running_for": inum(d.get("running_for")),
        "batch": clean_batch(d.get("batch")) if kind == "batch" else None,
        "task": {"spinner": text(task.get("spinner")), "prompt": text(task.get("prompt"), 240),
                 "draft": task.get("draft") is True} if task and kind == "claude" else None,
        "preview": term_lines(d.get("preview"), 14),
        "issues_url": url if url and ISSUES_URL.fullmatch(url) else None,
        "skills": clean_skills(d.get("skills")) if kind == "claude" else None,
        "asleep": d.get("asleep") is True, "mem": inum(d.get("mem")),
    }


def clean_state(body, mid):
    ram, cpu, info = body.get("ram"), body.get("cpu"), body.get("info")
    ram = {k: inum(ram.get(k)) or 0 for k in ("total", "available", "swap_total", "swap_free")} if isinstance(ram, dict) else None
    if isinstance(cpu, dict):
        load = cpu.get("load") if isinstance(cpu.get("load"), list) else []
        cpu = {"pct": num(cpu.get("pct"), 0, 100), "cores": inum(cpu.get("cores"), 1, 4096) or 1,
               "load": [num(x, 0, 1e6) or 0 for x in load[:3]] + [0] * (3 - len(load[:3]))}
    else:
        cpu = None
    info = info if isinstance(info, dict) else {}
    sessions = [s for s in (clean_session(d, mid) for d in (body.get("sessions") or [])[:300]) if s]
    return {
        "sessions": sessions, "ram": ram, "cpu": cpu, "error": text(body.get("error"), 300),
        "info": {"hostname": text(info.get("hostname"), 80), "os": text(info.get("os"), 80),
                 "user": text(info.get("user"), 40), "version": text(info.get("version"), 20),
                 "read_only": info.get("read_only") is True},
    }


# ---------------------------------------------------------------- the agent's side of the protocol

def push_state(mid, body):
    st = clean_state(body if isinstance(body, dict) else {}, mid)
    with LOCK:
        lv = live(mid)
        lv.state, lv.state_at, lv.seen = st, time.time(), time.time()
    return {"ok": True, "watch": time.time() - WATCHED["t"] < WATCH}


def poll(mid):
    """Commands for the machine, as soon as there are any, or [] after POLL_WAIT seconds."""
    with LOCK:
        lv = live(mid)
        lv.poll_gen += 1
        gen = lv.poll_gen
        lv.seen = time.time()
        end = time.time() + POLL_WAIT
        while not lv.queue and gen == lv.poll_gen and LIVE.get(mid) is lv and time.time() < end:
            lv.cond.wait(end - time.time())
        lv.seen = time.time()
        if gen != lv.poll_gen or LIVE.get(mid) is not lv:
            return []
        cmds, lv.queue = lv.queue, []
        return cmds


def result(mid, body):
    if not isinstance(body, dict):
        return
    with LOCK:
        lv = LIVE.get(mid)
        call = lv.calls.get(str(body.get("id"))) if lv else None  # only its own commands
        if not call or call["done"].is_set():
            return
        call.update(ok=body.get("ok") is True, data=body.get("data"), error=text(body.get("error"), 500))
        call["done"].set()


def call(mid, op, args, timeout=20):
    """Run a command on the machine and wait for its answer; raises if it fails or is offline."""
    if mid not in MACHINES:
        raise ValueError("no such machine")
    if not online(mid):
        raise RuntimeError(f"{name_of(mid)} is offline")
    cid = secrets.token_hex(8)
    c = {"done": threading.Event(), "ok": False, "data": None, "error": None}
    with LOCK:
        lv = live(mid)
        lv.calls[cid] = c
        lv.queue.append({"id": cid, "op": op, "args": args})
        lv.cond.notify_all()
    try:
        if not c["done"].wait(timeout):
            raise RuntimeError(f"{name_of(mid)} did not answer in time")
    finally:
        with LOCK:
            lv.calls.pop(cid, None)
            if any(q["id"] == cid for q in lv.queue):
                lv.queue = [q for q in lv.queue if q["id"] != cid]
    if not c["ok"]:
        raise RuntimeError(c["error"] or "failed")
    return c["data"]


# ---------------------------------------------------------------- for the page

def sessions():
    """The sessions of every machine that is online, as last reported."""
    WATCHED["t"] = time.time()
    with LOCK:
        return [dict(s) for mid, lv in LIVE.items() if mid in MACHINES and online(mid) and lv.state
                for s in lv.state["sessions"]]


def split(sid):
    """"<machine>:<session>" -> (machine, session); a plain name is this host's: ("", name).
    tmux doesn't allow ":" in session names, so the two can't be confused."""
    mid, sep, name = sid.partition(":")
    if not sep:
        return "", sid
    if mid not in MACHINES:
        raise ValueError("no such machine")
    return mid, name


def pane(mid, name):
    data = call(mid, "pane", {"name": name})
    return term_lines((data or {}).get("html"), 20000)


def projects(mid):
    data = call(mid, "projects", {}) or {}
    out = []
    for p in (data.get("projects") if isinstance(data.get("projects"), list) else [])[:2000]:
        if isinstance(p, dict) and all(isinstance(p.get(k), str) for k in ("name", "path", "root")):
            out.append({"name": p["name"][:120], "path": p["path"][:400], "root": p["root"][:400], "git": p.get("git") is True})
    return out
