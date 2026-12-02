"""The machine's own side of the dashboard: its tmux sessions (Claude sessions, batch runs,
shells), read through the tmux socket and /proc, and the few things that can be done to them
(type into one, press keys, end it, start a new Claude session, put idle Claude to sleep).

Used by app.py for the dashboard's own host and by agent/aidash_agent.py on other machines,
so a session looks and behaves the same wherever it runs. Pure stdlib; configured from the
environment at import.
"""

import html
import json
import os
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

TMUX_SOCKET = os.environ.get("TMUX_SOCKET", "/tmp/tmux-0/default")
PROJECTS_ROOT = os.environ.get("PROJECTS_ROOT", "/root/projects")
# Every folder new sessions can start in (or in one of its subfolders): PROJECTS_ROOT, then EXTRA_ROOTS (":"-separated).
ROOTS = [r.rstrip("/") for r in [PROJECTS_ROOT, *os.environ.get("EXTRA_ROOTS", "").split(":")] if r.strip("/")]
SESSION_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CLAUDE_RE = re.compile(r"(^|/)claude(\s|$)")
# Each running claude writes <pid>.json here: its session id, cwd and status (busy/idle/waiting).
CLAUDE_SESSIONS = Path(os.environ.get("CLAUDE_SESSIONS", "/claude/sessions"))
# Put Claude sessions to sleep after this many idle minutes, to free their memory (0 = never).
SLEEP_AFTER = int(os.environ.get("IDLE_SLEEP_MIN", "1")) * 60
# Claude's transcripts, <project>/<session id>.jsonl: only a session with one can be resumed.
CLAUDE_PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS", "/claude/projects"))
SLEEP_DIR = Path(os.environ.get("SLEEP_DIR") or Path(os.environ.get("STATE_DIR", "/data")) / "asleep")
PAGE = os.sysconf("SC_PAGE_SIZE")
KEYS = {"Enter", "Escape", "C-c", "C-x", "C-s", "Up", "Down", "Left", "Right", "Tab", "BTab", "BSpace", "Space",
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
            "events": [], "jobs": [], "limit": None, "sleeping": None, "done": False}
    started = False
    for l in lines:
        m = re.search(r"== Batch: (\d+) issue", l)
        if m:
            info.update(planned=int(m.group(1)), merged=[], failed=[], current=None,
                        events=[], jobs=[], limit=None, sleeping=None, done=False)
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
            info["jobs"].append({**ev, "title": (info["current"] or {}).get("title", "") if (info["current"] or {}).get("issue") == int(num) else ""})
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
    info["jobs"] = info["jobs"][-200:]
    return info


def add_costs(batch, path):
    """Attach minutes/turns/model/cost from the batch's .batch/runs.tsv to each finished job."""
    rows = {}
    try:
        with open(os.path.join(path, ".batch", "runs.tsv"), encoding="utf-8", errors="replace") as f:
            head = f.readline().rstrip("\n").split("\t")
            for line in f.readlines()[-2000:]:
                r = dict(zip(head, line.rstrip("\n").split("\t")))
                if r.get("issue", "").isdigit():
                    rows.setdefault(int(r["issue"]), []).append(r)
    except OSError:
        pass
    for j in batch["jobs"]:
        cands = [r for r in rows.get(j["issue"], []) if r.get("time", "")[-5:] <= j["t"][:5]]
        r = cands[-1] if cands else None
        def num(k, conv):
            try:
                return conv(r[k]) if r and r.get(k) not in (None, "") else None
            except ValueError:
                return None
        j["minutes"] = num("minutes", float)
        j["cost"] = num("cost_usd", float)
        j["turns"] = num("turns", int)
        j["model"] = (r or {}).get("model") or None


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


CHOICE_RE = re.compile(r"^\s*(?:❯\s*)?(\d{1,2})\.\s+(\S.*?)\s*$")


def prompt_choices(lines):
    """The numbered options of the prompt a Claude session waits on (permission, plan, question), in order."""
    tail = [l for l in lines if l.strip()][-25:]
    start = max((i for i, l in enumerate(tail) if (m := CHOICE_RE.match(l)) and m.group(1) == "1"), default=None)
    if start is None:
        return []
    out = []
    for l in tail[start:]:
        m = CHOICE_RE.match(l)
        if m and int(m.group(1)) == len(out) + 1:
            out.append({"n": m.group(1), "label": m.group(2)[:90]})
    return out[:9]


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

        try:
            cap = snap["cap"] if snap else capture(pane["target"], 3000 if kind == "batch" else 400)
        except RuntimeError:  # ended since list-panes
            continue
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
        if batch:
            add_costs(batch, path)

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
            "choices": prompt_choices(lines) if state == "attention" else [],
        })
    prune_snapshots(out)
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




def pane_html(name, lines=None):
    """The session's terminal as HTML lines: the whole scrollback (or the last `lines`), a sleeping
    session as it looked when it went to sleep."""
    created = int(tmux("display-message", "-p", "-t", f"={name}:", "#{session_created}").strip())
    snap = load_snapshot(name, created)
    cap = snap["cap"] if snap else capture(f"={name}:", lines)
    if snap and lines:
        cap = cap[-lines:]
    while cap and not cap[-1][0].strip():
        cap.pop()
    # Claude pins its input box to the bottom of a tall pane, so a near-empty
    # session is mostly blank rows; keep at most one blank line in a row.
    cap = [c for i, c in enumerate(cap) if c[0].strip() or i == 0 or cap[i - 1][0].strip()]
    return [h for _, h in cap]


def press_keys(name, keys):
    if not keys or any(k not in KEYS for k in keys):
        raise ValueError("key not allowed")
    tmux("send-keys", "-t", f"={name}:", *keys)


def kill_session(name):
    tmux("kill-session", "-t", f"={name}")
    drop_snapshot(name)
