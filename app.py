"""AI dashboard: view and drive the host's tmux sessions (Claude sessions and
batch runs), served under BASE_PATH behind a password.

Pure stdlib. Talks to the host tmux server through its socket (mounted into the
container) and reads the host process table through /proc (pid: host). Besides
reading (list-panes, capture-pane) it can type into a session, hide or end one,
and start a new Claude session in a project — all behind the login, and every
write needs the X-AIDash header so another site can't trigger it (CSRF).
Screenshots that sessions share or the user uploads: see shots.py.
"""

import hashlib
import html
import json
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import auth
import cron
import shots

PORT = int(os.environ.get("PORT", "8000"))
BASE = os.environ.get("BASE_PATH", "/ai").rstrip("/")
TMUX_SOCKET = os.environ.get("TMUX_SOCKET", "/tmp/tmux-0/default")
PROJECTS_ROOT = os.environ.get("PROJECTS_ROOT", "/root/projects")
# Every folder new sessions can start in (or in one of its subfolders): PROJECTS_ROOT, then EXTRA_ROOTS (":"-separated).
ROOTS = [r.rstrip("/") for r in [PROJECTS_ROOT, *os.environ.get("EXTRA_ROOTS", "").split(":")] if r.strip("/")]
COOKIE = "aidash"
WEB = Path(__file__).parent / "web"
STATE_FILE = Path(os.environ.get("STATE_DIR", "/data")) / "state.json"
LIMITS_FILE = Path(os.environ.get("LIMITS_FILE", "/root/.claude/usage/limits.json"))
HEX_COLOR = re.compile(r"^#[0-9a-f]{6}$")
SESSION_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CLAUDE_RE = re.compile(r"(^|/)claude(\s|$)")
# Each running claude writes <pid>.json here: its session id, cwd and status (busy/idle/waiting).
CLAUDE_SESSIONS = Path(os.environ.get("CLAUDE_SESSIONS", "/claude/sessions"))
# Put Claude sessions to sleep after this many idle minutes, to free their memory (0 = never).
SLEEP_AFTER = int(os.environ.get("IDLE_SLEEP_MIN", "1")) * 60
# Claude's transcripts, <project>/<session id>.jsonl: only a session with one can be resumed.
CLAUDE_PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS", "/claude/projects"))
SLEEP_DIR = STATE_FILE.parent / "asleep"
PAGE = os.sysconf("SC_PAGE_SIZE")
KEYS = {"Enter", "Escape", "C-c", "Up", "Down", "Left", "Right", "Tab", "BTab", "BSpace", "Space",
        "y", "n", *"0123456789"}

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
TS_LINE = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (.*)")
SPINNER = re.compile(r"^\s*[✻✽✶✳✢·*●]\s+(\S.*?…)\s*(\((.*)\))?\s*$")


# ---------------------------------------------------------------- data

def tmux(*args, stdin=None):
    out = subprocess.run(["tmux", "-u", "-S", TMUX_SOCKET, *args], input=stdin,
                         capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "tmux failed")
    return out.stdout


def proc_table():
    """pid -> (ppid, starttime_ticks, cmdline) for every host process."""
    procs = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            stat = open(f"/proc/{d}/stat").read()
            rest = stat[stat.rindex(")") + 2:].split()
            cmd = open(f"/proc/{d}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace").strip()
            procs[int(d)] = (int(rest[1]), int(rest[19]), cmd)
        except (OSError, ValueError, IndexError):
            continue
    return procs


def descendants(pid, procs):
    kids = {}
    for p, (pp, _, _) in procs.items():
        kids.setdefault(pp, []).append(p)
    out, stack = [], list(kids.get(pid, []))
    while stack:
        p = stack.pop()
        out.append(p)
        stack.extend(kids.get(p, []))
    return out


def rss(pids):
    total = 0
    for p in pids:
        try:
            total += int(open(f"/proc/{p}/statm").read().split()[1]) * PAGE
        except (OSError, ValueError, IndexError):
            pass
    return total


def claude_meta(pid):
    try:
        return json.loads((CLAUDE_SESSIONS / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return None


def boot_time():
    for line in open("/proc/stat"):
        if line.startswith("btime"):
            return int(line.split()[1])
    return 0


def capture(target, lines=60):
    """[(plain, html)] per line; html keeps the terminal colours as inline-styled spans.
    lines=None takes the pane's whole scrollback (tmux history-limit)."""
    raw = tmux("capture-pane", "-p", "-e", "-J", "-t", target, "-S", "-" if lines is None else f"-{lines}")
    return ansi_lines(raw)


# Colours tuned for the dashboard's navy terminal background.
PALETTE = ["#4d5a6e", "#ff6b7d", "#45c65a", "#ffc56b", "#5aa9ff", "#d38cff", "#3fd0d8", "#d8edff",
           "#7c8aa0", "#ff9aa6", "#7fd69a", "#ffe08a", "#8ec5ff", "#e5b3ff", "#7ee7ec", "#ffffff"]
SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def xterm256(n):
    if n < 16:
        return PALETTE[n]
    if n < 232:
        n -= 16
        lv = [0, 95, 135, 175, 215, 255]
        return "#%02x%02x%02x" % (lv[n // 36], lv[n // 6 % 6], lv[n % 6])
    g = 8 + (n - 232) * 10
    return "#%02x%02x%02x" % (g, g, g)


def sgr_apply(st, params):
    ps = [int(x) if x.isdigit() else 0 for x in params.replace(":", ";").split(";")] if params else [0]
    i = 0
    while i < len(ps):
        c = ps[i]
        if c == 0:
            st.clear()
        elif c in (1, 2, 3, 4, 7, 9):
            st[c] = True
        elif c == 22:
            st.pop(1, None); st.pop(2, None)
        elif c in (23, 24, 27, 29):
            st.pop(c - 20, None)
        elif 30 <= c <= 37 or 90 <= c <= 97:
            st["fg"] = PALETTE[c - 30 if c < 90 else c - 82]
        elif 40 <= c <= 47 or 100 <= c <= 107:
            st["bg"] = PALETTE[c - 40 if c < 100 else c - 92]
        elif c in (39, 49):
            st.pop("fg" if c == 39 else "bg", None)
        elif c in (38, 48) and i + 1 < len(ps):
            key = "fg" if c == 38 else "bg"
            if ps[i + 1] == 5 and i + 2 < len(ps):
                st[key] = xterm256(ps[i + 2]); i += 2
            elif ps[i + 1] == 2 and i + 4 < len(ps):
                st[key] = "#%02x%02x%02x" % tuple(min(v, 255) for v in ps[i + 2:i + 5]); i += 4
        i += 1


def sgr_css(st):
    fg, bg = st.get("fg"), st.get("bg")
    if st.get(7):
        fg, bg = bg or "var(--term)", fg or "var(--term-text)"
    css = []
    if fg: css.append(f"color:{fg}")
    if bg: css.append(f"background:{bg}")
    if st.get(1): css.append("font-weight:700")
    if st.get(2): css.append("opacity:.6")
    if st.get(3): css.append("font-style:italic")
    deco = " ".join(d for k, d in ((4, "underline"), (9, "line-through")) if st.get(k))
    if deco: css.append(f"text-decoration:{deco}")
    return ";".join(css)


def ansi_lines(raw):
    st, out = {}, []
    for line in raw.splitlines():
        line = re.sub(r"\x1b\][^\x07\x1b]*(\x07|\x1b\\)", "", line)  # OSC (hyperlinks, titles)
        plain, parts, pos = [], [], 0
        for m in list(SGR.finditer(line)) + [None]:
            end = m.start() if m else len(line)
            text = ANSI.sub("", line[pos:end])
            if text:
                plain.append(text)
                css = sgr_css(st)
                t = html.escape(text, quote=False)
                parts.append(f'<span style="{css}">{t}</span>' if css else t)
            if m:
                sgr_apply(st, m.group(1))
                pos = m.end()
        p = "".join(plain).rstrip()
        if len(p) >= 20 and not p.strip("─━ "):  # full-width separator: draw a rule that fits any width
            out.append((p, '<span class="rule"></span>'))
            continue
        out.append((p, "".join(parts) if p else ""))
    return out


# Dim or grey text: placeholders and suggestions in Claude's input box, not something typed.
SPAN = re.compile(r'<span style="([^"]*)">(.*?)</span>')


def faint(css):
    if "opacity:.6" in css or "color:#7c8aa0" in css or "color:#4d5a6e" in css:
        return True
    m = re.search(r"color:#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})", css)
    return bool(m) and m[1] == m[2] == m[3] and 0x40 <= int(m[1], 16) <= 0xc0  # mid grey


def typed(html_line):
    text = SPAN.sub(lambda m: "" if faint(m[1]) else m[2], html_line)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


CHROME = re.compile(r"^[\s─━│┃╭╮╰╯]*$|⏵⏵|shift\+tab|/clear to save|^\s*❯\s*$|← for agents|↓ to manage")


def meaningful(cap, n):
    keep = [h for p, h in cap if p.strip() and not CHROME.search(p)]
    return keep[-n:]


def family(project):
    name = project.lower()
    for suffix in ("-dev", "_dev", "-demo", "_demo"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return re.split(r"[_]", name)[0] or project


def project_of(path):
    for root in ROOTS:
        if path.startswith(root + "/"):
            return path[len(root) + 1:].split("/")[0]
    return path.rstrip("/").split("/")[-1] or "/"


def parse_batch(lines):
    """Progress from the batch.py log format ([HH:MM:SS] #N title / #N -> merged ...)."""
    info = {"planned": None, "merged": [], "failed": [], "current": None,
            "events": [], "limit": None, "sleeping": None, "done": False}
    started = False
    for l in lines:
        m = re.search(r"== Batch: (\d+) issue", l)
        if m:
            info.update(planned=int(m.group(1)), merged=[], failed=[], current=None,
                        events=[], limit=None, sleeping=None, done=False)
            started = True
            continue
        m = TS_LINE.match(l)
        if not m:
            continue
        ts, msg = m.groups()
        if msg.startswith(("PICK ", "skip ")) and not started:
            continue
        r = re.match(r"#(\d+) -> (\w+)(?: in ([\d]+ min))?:?\s*(.*)", msg)
        if r:
            num, outcome, dur, rest = r.groups()
            ev = {"t": ts, "issue": int(num), "outcome": outcome, "dur": dur, "text": rest[:220]}
            info["events"].append(ev)
            if outcome == "merged":
                info["merged"].append(int(num))
                info["current"] = None
            elif outcome == "limit":
                info["limit"] = rest[:160]
            else:
                info["failed"].append(int(num))
                info["current"] = None
            continue
        r = re.match(r"#(\d+) (.+?)\s+\[(.*?)(?:\]|$)", msg)
        if r:
            info["current"] = {"issue": int(r.group(1)), "title": r.group(2), "how": r.group(3), "t": ts}
            info["limit"] = info["sleeping"] = None
            continue
        r = re.search(r"sleeping (\d+) min", msg)
        if r:
            info["sleeping"] = {"min": int(r.group(1)), "t": ts}
            continue
        if msg.startswith("Done:") or "stopping" in msg:
            info["done"] = True
            info["events"].append({"t": ts, "issue": None, "outcome": "info", "dur": None, "text": msg[:220]})
    info["events"] = info["events"][-8:]
    return info


def classify(kind, lines, batch_alive, batch):
    tail = "\n".join([l for l in lines if l.strip()][-25:])
    if kind == "claude":
        if re.search(r"Do you want to|❯ 1\.|Would you like to proceed|Enter to confirm", tail):
            return "attention", "Needs your input"
        if "esc to interrupt" in tail or any(SPINNER.match(l) and "·" in l for l in lines[-8:]):
            return "working", "Working"
        return "idle", "Waiting for you"
    if kind == "batch":
        if batch_alive:
            if batch and batch.get("sleeping"):
                return "waiting", f"Sleeping {batch['sleeping']['min']} min (usage limit)"
            return "working", "Batch running"
        if batch and batch.get("limit"):
            return "limit", "Stopped: usage limit"
        if batch and (batch.get("done") or batch.get("events")):
            return "done", "Finished"
        if re.search(r"Batch finished|^done$", tail, re.M):
            return "done", "Finished"
        return "idle", "Idle shell"
    return ("working", "Running") if batch_alive else ("idle", "Idle shell")


def collect():
    fmt = "\t".join("#{%s}" % f for f in (
        "session_name", "session_created", "session_attached", "window_index", "pane_index",
        "pane_active", "window_active", "pane_pid", "pane_current_command",
        "pane_current_path", "pane_dead", "window_activity", "session_windows"))
    rows = [l.split("\t") for l in tmux("list-panes", "-a", "-F", fmt).splitlines() if l]
    procs = proc_table()
    hz = os.sysconf("SC_CLK_TCK")
    btime = boot_time()
    sessions = {}
    for r in rows:
        (name, created, attached, widx, pidx, pactive, wactive, ppid, cmd, path, dead,
         activity, nwin) = r
        s = sessions.setdefault(name, {"name": name, "created": int(created),
                                       "attached": attached != "0", "windows": int(nwin), "panes": []})
        s["panes"].append({"target": f"{name}:{widx}.{pidx}", "pid": int(ppid), "cmd": cmd,
                           "path": path, "dead": dead == "1", "activity": int(activity),
                           "active": pactive == "1" and wactive == "1"})
    out = []
    for s in sessions.values():
        pane = next((p for p in s["panes"] if p["active"]), s["panes"][0])
        desc = descendants(pane["pid"], procs)
        cmds = [(p, procs[p][2]) for p in desc if p in procs]
        batch_proc = next(((p, c) for p, c in cmds if "batch.py" in c and "--dry-run" not in c), None)
        claude_pids = [p for p, c in cmds if CLAUDE_RE.search(c)]
        has_claude = pane["cmd"] == "claude" or bool(claude_pids)
        if s["name"].startswith("batch") or batch_proc:
            kind = "batch"
        elif has_claude:
            kind = "claude"
        else:
            kind = "shell"

        claude = None
        meta = next((m for m in map(claude_meta, claude_pids) if m), None) if kind == "claude" else None
        if meta:
            tree = [meta["pid"], *descendants(meta["pid"], procs)]
            claude = {"pid": meta["pid"], "sid": meta.get("sessionId"), "cwd": meta.get("cwd"),
                      "status": meta.get("status"), "since": int(meta.get("statusUpdatedAt", 0) / 1000),
                      "mem": rss(tree),
                      # a Bash tool command (or background shell) still running under it
                      "tools": any("shell-snapshots" in procs[p][2] for p in tree[1:] if p in procs)}
        snap = load_snapshot(s["name"], s["created"])
        if snap and kind == "claude":
            drop_snapshot(s["name"])  # it is running again (woken by hand in the terminal)
            snap = None
        if snap:
            kind = "claude"  # asleep: show it as it looked when it went to sleep

        cap = snap["cap"] if snap else capture(pane["target"], 3000 if kind == "batch" else 400)
        lines = [p for p, _ in cap]
        batch = parse_batch(lines) if kind == "batch" else None
        if kind == "batch" and batch and batch["planned"] is None and not batch["events"] and not batch["current"]:
            batch = None
        if batch and batch["planned"] is None and batch_proc:
            m = re.search(r"--max-issues[ =](\d+)", batch_proc[1])
            batch["planned"] = int(m.group(1)) if m else None
        state, label = classify(kind, lines, bool(batch_proc), batch)

        path = pane["path"]
        if batch_proc:
            try:
                path = os.readlink(f"/proc/{batch_proc[0]}/cwd")
            except OSError:
                pass
        project = project_of(path)

        running_for = None
        if batch_proc:
            running_for = int(time.time() - (btime + procs[batch_proc[0]][1] / hz))

        task = None
        if kind == "claude":
            for l in reversed(lines):
                m = SPINNER.match(l)
                if m and state == "working":
                    task = m.group(1) + (f" ({m.group(3)})" if m.group(3) else "")
                    break
            # Skip the input box at the bottom (text there is a draft, not a sent prompt).
            borders = [i for i, l in enumerate(lines) if re.match(r"^─{20,}", l.strip())]
            history = lines[: borders[-2]] if len(borders) >= 2 else lines
            box = [typed(h) for _, h in cap[borders[-2] + 1: borders[-1]]] if len(borders) >= 2 else []
            draft = re.sub(r"^❯\s?", "", "\n".join(l.strip() for l in box)).strip()
            prompts = [m.group(1).strip() for m in (re.match(r"^❯\s+(.+)", l.strip()) for l in history)
                       if m and not re.match(r"\d\.", m.group(1))]
            task = {"spinner": task, "prompt": prompts[-1][:240] if prompts else None, "draft": bool(draft)}

        out.append({
            "name": s["name"], "kind": kind, "state": state, "label": label,
            "project": project, "family": family(project), "path": path,
            "created": s["created"], "attached": s["attached"], "windows": s["windows"],
            "activity": snap.get("activity", pane["activity"]) if snap else pane["activity"],
            "command": "claude" if snap else pane["cmd"],
            "batch_cmd": batch_proc[1][:300] if batch_proc else None,
            "running_for": running_for, "batch": batch, "task": task,
            "preview": meaningful(cap, 14),
            "issues_url": issues_url(path),
            "skills": skills_for(path) if kind == "claude" else None,
            "target": pane["target"], "claude": claude, "asleep": bool(snap),
            "mem": claude["mem"] if claude else None,
        })
    prune_snapshots(out)
    hidden, starred = marked_keys(out, "hidden"), marked_keys(out, "starred")
    for x in out:
        x["hidden"] = (x["name"], x["created"]) in hidden
        x["starred"] = (x["name"], x["created"]) in starred
    order = {"attention": 0, "working": 1, "waiting": 2, "limit": 3, "idle": 4, "done": 5}
    out.sort(key=lambda x: (x["family"], order.get(x["state"], 9), x["name"]))
    return out


def read_ram():
    """Host memory in bytes (a container's /proc/meminfo shows the host's)."""
    info = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":", 1)
        info[k] = int(v.split()[0]) * 1024
    return {"total": info["MemTotal"], "available": info["MemAvailable"],
            "swap_total": info.get("SwapTotal", 0), "swap_free": info.get("SwapFree", 0)}


_cpu_prev = {"t": None, "pct": None}
_cpu_lock = threading.Lock()


def read_cpu():
    """Host CPU busy % since the previous reading (/proc/stat isn't namespaced, so it's the host's).
    Readings closer than 2 s apart reuse the last value, so several open tabs don't shrink the window."""
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    idle, total = v[3] + v[4], sum(v[:8])  # idle + iowait; guest time is already counted in user
    now = time.monotonic()
    with _cpu_lock:
        prev = _cpu_prev["t"]
        if prev is None or now - prev[0] >= 2:
            if prev and total > prev[2]:
                _cpu_prev["pct"] = 100 * (1 - (idle - prev[1]) / (total - prev[2]))
            _cpu_prev["t"] = (now, idle, total)
        pct = _cpu_prev["pct"]
    load = [float(x) for x in open("/proc/loadavg").read().split()[:3]]
    return {"pct": pct, "load": load, "cores": os.cpu_count() or 1}


def read_limits():
    """Usage limits as last saved by the Claude Code status line (~/.claude/statusline.py)."""
    try:
        return json.loads(LIMITS_FILE.read_text())
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- skills & git

USER_SKILLS = os.environ.get("USER_SKILLS", "/root/.claude/skills")


def up_dirs(path):
    """path and its parents up to the root it is in, root included (that's where Claude looks for .claude/)."""
    p = Path(path)
    root = next((r for r in ROOTS if str(p) == r or str(p).startswith(r + "/")), None)
    out = []
    while root and str(p).startswith(root):
        out.append(p)
        p = p.parent
    return out


def frontmatter(text):
    meta, body = {}, text
    if text.startswith("---"):
        head, _, body = text[3:].partition("\n---")
        for line in head.splitlines():
            k, sep, v = line.partition(":")
            if sep and not line.startswith((" ", "\t")):
                meta[k.strip()] = v.strip().strip('"\'')
    first = next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")), "")
    return meta, first


def read_skills(root):
    """Skills (<root>/<name>/SKILL.md) and plain commands (<root>/<name>.md)."""
    found = []
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return found
    for e in entries:
        f = Path(root, e, "SKILL.md") if Path(root, e).is_dir() else Path(root, e)
        if not f.is_file() or f.suffix != ".md":
            continue
        try:
            meta, first = frontmatter(f.read_text(errors="replace")[:4000])
        except OSError:
            continue
        name = meta.get("name") or (e if f.name == "SKILL.md" else e[:-3])
        if not re.match(r"^[\w:.-]+$", name):
            continue
        found.append({"name": name, "desc": (meta.get("description") or first)[:200],
                      "hint": meta.get("argument-hint", "")[:80]})
    return found


SKILL_CACHE = {}  # path -> (time, skills)


def skills_for(path):
    hit = SKILL_CACHE.get(path)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    seen, project = set(), []
    for d in up_dirs(path):
        for kind in ("skills", "commands"):
            for sk in read_skills(d / ".claude" / kind):
                if sk["name"] not in seen:
                    seen.add(sk["name"])
                    project.append(sk)
    user = [sk for sk in read_skills(USER_SKILLS) if sk["name"] not in seen]
    res = {"project": project, "user": user}
    SKILL_CACHE[path] = (time.time(), res)
    return res


def git_config(d):
    g = d / ".git"
    if g.is_file():  # worktree / submodule: "gitdir: <path>", config lives in the common dir
        gd = Path(g.read_text().split("gitdir:", 1)[-1].strip())
        gd = gd if gd.is_absolute() else (d / gd).resolve()
        common = gd / "commondir"
        if common.is_file():
            gd = (gd / common.read_text().strip()).resolve()
        return gd / "config"
    return g / "config"


def issues_url(path):
    for d in up_dirs(path):
        if not (d / ".git").exists():
            continue
        try:
            cfg = git_config(d).read_text()
        except OSError:
            return None
        m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', cfg)
        if not m:
            return None
        url = m.group(1)
        m = (re.match(r"^(?:ssh://)?[^@/]+@([^:/]+)[:/](?:\d+/)?(.+?)(?:\.git)?/?$", url)
             or re.match(r"^https?://(?:[^@/]+@)?([^/]+)/(.+?)(?:\.git)?/?$", url))
        if not m:
            return None
        host, repo = m.groups()
        # SSH aliases like "github-the-drift" / "github.com-deskdonkey-app" are github.com.
        host = "github.com" if "github" in host else host
        return f"https://{host}/{repo}/issues"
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


def marked_keys(sessions, mark):
    """Hidden / starred = (name, created), so a new session that reuses a name starts unmarked."""
    with STATE_LOCK:
        st = load_state()
        live = {(s["name"], s["created"]) for s in sessions}
        old = st.get(mark, [])
        keep = [h for h in old if (h["name"], h["created"]) in live]
        if keep != old:
            st[mark] = keep
            save_state(st)
        return {(h["name"], h["created"]) for h in keep}


def set_marked(mark, name, created, on):
    with STATE_LOCK:
        st = load_state()
        st[mark] = [h for h in st.get(mark, []) if (h["name"], h["created"]) != (name, created)]
        if on:
            st[mark].append({"name": name, "created": created})
        save_state(st)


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


# ---------------------------------------------------------------- sleeping sessions
# An idle claude still holds hundreds of MB. After SLEEP_AFTER idle seconds the pane's
# claude is replaced (respawn-pane: the host tmux server does the killing, which the
# container's AppArmor profile would not allow) by a placeholder shell. The dashboard keeps
# showing a snapshot of the screen, and the next message or key restarts it in place with
# `claude --resume <session id>` before it is delivered.

SLEEP_LOCK = threading.Lock()


def load_snapshot(name, created):
    try:
        snap = json.loads((SLEEP_DIR / f"{name}.json").read_text())
    except (OSError, ValueError):
        return None
    return snap if snap.get("created") == created else None


def drop_snapshot(name):
    try:
        (SLEEP_DIR / f"{name}.json").unlink()
    except OSError:
        pass


def prune_snapshots(sessions):
    live = {s["name"] for s in sessions}
    for f in SLEEP_DIR.glob("*.json"):
        if f.stem not in live:
            drop_snapshot(f.stem)


# Claude's fullscreen renderer draws on the alternate screen, which has no tmux scrollback, so the
# dashboard's terminal view could only show the visible rows; the classic one keeps history.
CLAUDE_ENV = 'PATH="$HOME/.local/bin:$PATH" CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1'


def claude_cmd(sid):
    return f'{CLAUDE_ENV} claude --resume {shlex.quote(sid)}; exec bash'


def sleep_session(s):
    c = s["claude"]
    with SLEEP_LOCK:
        SLEEP_DIR.mkdir(exist_ok=True)
        snap = {"created": s["created"], "sid": c["sid"], "cwd": c["cwd"], "at": int(time.time()),
                "activity": s["activity"],
                "mem": c["mem"], "cap": capture(s["target"], None)}
        tmp = SLEEP_DIR / f"{s['name']}.tmp"
        tmp.write_text(json.dumps(snap))
        tmp.replace(SLEEP_DIR / f"{s['name']}.json")
        # Someone attached with tmux sees this, and Enter there resumes it too.
        note = ("Claude is asleep to free memory; the dashboard wakes it on your next message. "
                "Press Enter to resume it here.")
        tmux("respawn-pane", "-k", "-t", s["target"], "-c", c["cwd"],
             f"printf '\\n%s\\n' {shlex.quote(note)}; read -r _; {claude_cmd(c['sid'])}")
    print(f"asleep: {s['name']} ({c['mem'] >> 20} MB, session {c['sid']})", flush=True)


def wake(name, wait=30):
    """Resume a sleeping session; return once claude is ready for input. No-op if awake."""
    with SLEEP_LOCK:
        created = int(tmux("display-message", "-p", "-t", f"={name}:", "#{session_created}").strip())
        snap = load_snapshot(name, created)
        if not snap:
            return
        pane, cmd = tmux("display-message", "-p", "-t", f"={name}:", "#{pane_id}\t#{pane_current_command}").strip().split("\t")
        if cmd != "bash":  # not the placeholder any more (resumed by hand, or another command)
            drop_snapshot(name)
            return
        tmux("respawn-pane", "-k", "-t", pane, "-c", snap["cwd"], claude_cmd(snap["sid"]))
        drop_snapshot(name)
        print(f"awake: {name}", flush=True)
        pid = int(tmux("display-message", "-p", "-t", pane, "#{pane_pid}").strip())
        end = time.time() + wait
        while time.time() < end:
            time.sleep(0.4)
            procs = proc_table()
            metas = [claude_meta(p) for p in descendants(pid, procs) if CLAUDE_RE.search(procs[p][2])]
            if any(m and m.get("status") == "idle" for m in metas):
                time.sleep(0.6)  # let the input box finish drawing
                return
        raise RuntimeError(f"{name} was resumed but is not ready yet; send again in a moment")


def sleeper():
    """Every 15 s, put Claude sessions to sleep that have been idle for SLEEP_AFTER."""
    while True:
        time.sleep(15)
        try:
            now = time.time()
            for s in collect():
                c = s["claude"]
                # Not with an unsent draft in its input box (it would be lost), and only with a
                # transcript to resume (a claude that was never sent a prompt has none).
                if (c and c["sid"] and c["cwd"] and c["status"] == "idle" and not c["tools"]
                        and not s["task"]["draft"] and any(CLAUDE_PROJECTS.glob(f"*/{c['sid']}.jsonl"))
                        and s["state"] == "idle" and not s["attached"]
                        and now - max(c["since"], s["activity"]) > SLEEP_AFTER):
                    sleep_session(s)
        except Exception as e:
            print(f"sleeper: {e}", flush=True)


def safe_next(url):
    """Where to go after the login: a terminal URL of this dashboard, else its start page (no open redirect)."""
    path = urllib.parse.urlsplit(url).path
    if path.startswith(f"{BASE}/t/") and re.fullmatch(r"[\w%.~-]+", path[len(BASE) + 3:]):
        return path
    return f"{BASE}/"


def session_names():
    return tmux("list-sessions", "-F", "#{session_name}").split()


def send_text(name, text, enter=True):
    target = f"={name}:"
    if "\n" in text:
        # Bracketed paste, so Claude takes a multi-line message as one prompt.
        tmux("load-buffer", "-b", "aidash", "-", stdin=text)
        tmux("paste-buffer", "-b", "aidash", "-d", "-p", "-t", target)
    elif text:
        tmux("send-keys", "-t", target, "-l", "--", text)
    if enter:
        time.sleep(0.15)  # let the TUI take the text before Enter submits it
        tmux("send-keys", "-t", target, "Enter")
        if text.strip() in CLEAR_COMMANDS:
            threading.Thread(target=clear_scrollback, args=(target,), daemon=True).start()


# Claude's /clear wipes the screen but the old conversation stays in the tmux history,
# so the terminal view would still show it; drop the history once Claude has redrawn.
CLEAR_COMMANDS = {"/clear", "/reset", "/new"}


def clear_scrollback(target):
    for delay in (1, 2):
        time.sleep(delay)
        try:
            tmux("clear-history", "-t", target)
        except RuntimeError:
            return


def projects():
    """Each root itself, then its subfolders."""
    out = []
    for root in ROOTS:
        r = Path(root)
        if not r.is_dir():
            continue
        out.append({"name": r.name, "path": root, "root": root, "git": (r / ".git").exists()})
        for d in sorted(r.iterdir(), key=lambda p: p.name.lower()):
            if d.is_dir() and not d.name.startswith("."):
                out.append({"name": d.name, "path": str(d), "root": root, "git": (d / ".git").exists()})
    return out


def new_session(path, name, resume, prompt):
    if not any(p["path"] == path for p in projects()):
        raise ValueError("unknown project")
    if not SESSION_NAME.match(name):
        raise ValueError("name: letters, digits, - and _ only (max 40)")
    if name in session_names():
        raise ValueError(f"a session named {name} already exists")
    # "--" so a prompt that starts with "-" can't pass as a flag (--dangerously-skip-permissions).
    cmd = "claude" + (" --continue" if resume else "") + (" -- " + shlex.quote(prompt) if prompt else "")
    # Drop to a shell when Claude exits, so the session (and its scrollback) stays around.
    tmux("new-session", "-d", "-s", name, "-x", "200", "-y", "50", "-c", path,
         f"{CLAUDE_ENV} {cmd}; exec bash")


def shot_list():
    out = []
    for s in shots.listing():
        project = project_of(s["cwd"]) if s["cwd"] else ""
        out.append({**s, "project": project, "family": family(project) if project else ""})
    return out


def upload_shot(handler):
    """Raw image body; ?s=<session> ties it to a session (its folder becomes the project)."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    name, caption = (q.get("s") or [""])[0], (q.get("caption") or [""])[0]
    created, cwd = 0, ""
    if name:
        if name not in session_names():
            raise ValueError("no such session")
        created, _, cwd = tmux("display-message", "-p", "-t", f"={name}:",
                               "#{session_created}\t#{pane_current_path}").strip().partition("\t")
    return shots.save_upload(handler.body(shots.MAX_UPLOAD), name, int(created or 0), cwd, caption)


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
    taken, name, i = set(session_names()), base, 2
    while name in taken:
        name, i = f"{base}-{i}", i + 1
    run = cron.run_command(job, listing["env"])
    log = job["log"]
    if log:  # the job writes to a log: show its new lines while it runs
        run = (f"tail -n 0 -F {shlex.quote(log)} 2>/dev/null & T=$!; {run}; rc=$?; sleep 1; kill $T; "
               f"echo; echo \"[exit $rc] full log: {log}\"")
    else:
        run += '; echo; echo "[exit $?]"'
    tmux("new-session", "-d", "-s", name, "-x", "200", "-y", "50", f"{run}; exec bash")
    return name


# ---------------------------------------------------------------- http

LOGIN_HTML = (WEB / "login.html").read_text()
DASH_HTML = (WEB / "index.html").read_text()
SETUP_HTML = (WEB / "setup.html").read_text()
# Changes with every deploy. Open pages compare it with the one they were served and reload, so a tab
# left open across a deploy doesn't keep running the old script.
BUILD = hashlib.sha1(b"".join(p.read_bytes() for p in sorted(Path(__file__).parent.glob("*.py")))
                     + DASH_HTML.encode()).hexdigest()[:12]


CSP = ("default-src 'none'; script-src {script}; style-src 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "aidash"
    timeout = 30  # a client that stalls (slowloris, bogus Content-Length) loses its thread

    def log_message(self, fmt, *args):
        pass

    def ip(self):
        peer = self.client_address[0]
        if peer in auth.proxy_ips():
            return self.headers.get("X-Real-IP") or peer
        return peer

    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and v:
                return v
        return None

    def authed(self):
        return auth.valid_token(self.cookie_token())

    def body(self, limit):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        return self.rfile.read(max(0, min(n, limit))) if n > 0 else b""

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=(), nonce=None, cache="no-store"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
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

    def login_page(self, error="", next_url=""):
        msg = f'<div class="err">{html.escape(error)}</div>' if error else ""
        page = LOGIN_HTML.replace("{{BASE}}", BASE).replace("{{ERROR}}", msg)
        self.send(200 if not error else 401, page.replace("{{NEXT}}", html.escape(safe_next(next_url or self.path))))

    def session_cookie(self, ip):
        return ("Set-Cookie", f"{COOKIE}={auth.make_token(ip)}; Path={BASE}/; Max-Age={auth.SESSION_TTL}; "
                              "HttpOnly; Secure; SameSite=Strict")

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
        if r == "/api/sessions":
            try:
                data = {"ok": True, "now": int(time.time()), "sessions": collect(), "limits": read_limits()}
            except Exception as e:  # tmux server gone, socket missing, ...
                data = {"ok": False, "now": int(time.time()), "error": str(e), "sessions": [], "limits": read_limits()}
            data["ram"] = read_ram()
            data["cpu"] = read_cpu()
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
        if r == "/api/projects":
            return self.send(200, json.dumps({"projects": projects()}), "application/json")
        if r == "/api/skills":  # the skills a Claude session in that folder sees (cron "Claude skill" jobs)
            path = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("path") or [""])[0]
            if not any(p["path"] == path for p in projects()):
                return self.send(404, '{"error":"unknown project"}', "application/json")
            return self.send(200, json.dumps(skills_for(path)), "application/json")
        if r == "/api/pane":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (q.get("s") or [""])[0]
            try:
                if name not in session_names():
                    return self.send(404, '{"error":"no such session"}', "application/json")
                created = int(tmux("display-message", "-p", "-t", f"={name}:", "#{session_created}").strip())
                snap = load_snapshot(name, created)
                cap = snap["cap"] if snap else capture(f"={name}:", None)
                while cap and not cap[-1][0].strip():
                    cap.pop()
                # Claude pins its input box to the bottom of a tall pane, so a near-empty
                # session is mostly blank rows; keep at most one blank line in a row.
                cap = [c for i, c in enumerate(cap)
                       if c[0].strip() or i == 0 or cap[i - 1][0].strip()]
                return self.send(200, json.dumps({"html": [h for _, h in cap]}), "application/json")
            except Exception as e:
                return self.send(500, json.dumps({"error": str(e)}), "application/json")
        return self.send(404, "not found", "text/plain")

    def do_POST(self):
        r = self.route()
        if r and r.startswith("/api/"):
            return self.api_post(r)
        if r == "/setup":
            return self.setup_post()
        if r != "/login":
            return self.send(404, "not found", "text/plain")
        if auth.needs_setup():
            return self.redirect(f"{BASE}/")
        ip = self.ip()
        if auth.throttled(ip):
            return self.login_page("Too many attempts. Try again in a few minutes.")
        form = urllib.parse.parse_qs(self.body(4096).decode(errors="replace"))
        pw = (form.get("password") or [""])[0]
        code = (form.get("code") or [""])[0]
        next_url = safe_next((form.get("next") or [""])[0])
        if auth.password_ok(pw) and auth.totp_ok(code):
            auth.clear_fails(ip)
            return self.redirect(next_url, [self.session_cookie(ip)])
        auth.record_fail(ip)
        time.sleep(1)
        return self.login_page("Wrong password or code.", next_url)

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
            body = json.loads(self.body(65536) or b"{}")
            if r == "/api/shots/delete":
                shots.delete(str(body.get("src") or ""), str(body.get("id") or ""))
                return reply(200, {"ok": True})
            if r == "/api/new":
                name = str(body.get("name") or "").strip()
                new_session(str(body.get("path") or ""), name,
                            bool(body.get("resume")), str(body.get("prompt") or "").strip()[:4000])
                return reply(200, {"ok": True, "name": name})
            if r == "/api/color":
                set_color(str(body.get("color") or ""))
                return reply(200, {"ok": True})
            if r.startswith("/api/cron/"):
                if not cron.available():
                    return reply(400, {"error": "the crontab is not mounted or not writable"})
                op = r[len("/api/cron/"):]
                if op == "run":
                    return reply(200, {"ok": True, "name": run_cron_job(body)})
                if op == "raw":
                    return reply(200, {"ok": True, "rev": cron.write(str(body.get("text") or ""), str(body.get("rev") or "x"))})
                return reply(200, {"ok": True, "rev": cron.mutate(op, body)})
            name = str(body.get("s") or "")
            if name not in session_names():
                return reply(404, {"error": "no such session"})
            if r in ("/api/send", "/api/keys"):
                wake(name)
            if r == "/api/send":
                send_text(name, str(body.get("text") or "")[:20000], bool(body.get("enter", True)))
            elif r == "/api/keys":
                keys = body.get("keys") or []
                if not keys or any(k not in KEYS for k in keys):
                    return reply(400, {"error": "key not allowed"})
                tmux("send-keys", "-t", f"={name}:", *keys)
            elif r == "/api/hide":
                set_marked("hidden", name, int(body.get("created") or 0), bool(body.get("hidden", True)))
            elif r == "/api/star":
                set_marked("starred", name, int(body.get("created") or 0), bool(body.get("starred", True)))
            elif r == "/api/kill":
                tmux("kill-session", "-t", f"={name}")
                drop_snapshot(name)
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
    print(shots.install_skill(os.environ.get("DASHBOARD_URL") or f"https://{os.environ.get('VIRTUAL_HOST', 'localhost')}{BASE}/"),
          flush=True)
    if SLEEP_AFTER:
        threading.Thread(target=sleeper, daemon=True).start()
    print(f"aidash on :{PORT}{BASE}/", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
