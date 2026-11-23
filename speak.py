"""Spoken summaries: turns a Claude session's last answer into one or two sentences that make
sense when read aloud. The browser reads them out (speechSynthesis); this only writes the text,
with Claude Haiku through the Messages API (ANTHROPIC_API_KEY)."""
import html
import json
import os
import re
import urllib.error
import urllib.request

API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
MODEL = os.environ.get("SPEAK_MODEL", "claude-haiku-5-5")
MAX_INPUT = 6000
STATES = ("start", "idle", "attention")

PROMPT = """You are the voice of a coding assistant, talking to the developer who works with it. Your lines are read aloud by a text-to-speech voice, so they should sound like a short spoken conversation between two colleagues.

Rules:
- One or two short spoken sentences, 25 words at most in total. Casual and direct, no markdown.
- Brevity never wins over safety. Always say, before anything that went well: what failed or is still broken, anything irreversible or risky (deleted data, no way back, production, money, security), and anything that waits for the developer's decision or check.
- Use only what the output itself says. Never add warnings, risks, advice, offers or questions of your own: if the output does not mention a problem, there is none to report.
- Plain everyday language, as if telling a colleague across the desk. No identifiers or jargon: no file or function names, commands, version numbers, ticket or package labels (like "WP2"), tool names, shot or line numbers, hashes, URLs. Say what they are in ordinary words ("the first task", "the video checker", "the new version"), or leave them out.
- Give only the one or two points that matter most. Skip lists of tasks, numbers and internal details.
- Speak as the assistant ("I", "I've"), never about "the assistant" or "the session".
- Answer in the language the output is mostly written in.
- Output only what to speak.

Example of the style. Output text: "WP2 merged to ai/recreate-gate as engine 0.106.0; ruff not run; gate threshold 60; v1 gaps file lost, rerun lt recreate; 157/171 chunks rendered". Good line: "The second task is finished but not merged yet, and the code check never ran on it. One old file got lost and needs regenerating." Bad line: anything with "WP2", "0.106.0", "ruff", "lt recreate", "157 of 171", because those sound like noise when spoken."""

KINDS = {
    "start": "The developer just sent the request below and the assistant starts on it now. Acknowledge it in at most 8 words, "
             "like 'On it, fixing the login bug.' Do not answer or solve it.",
    "idle": "The assistant finished its turn and waits for the developer. Tell the developer what matters: problems and "
            "risks first, then the result, then the decision that waits for them, if there is one.",
    "attention": "The assistant is blocked on a permission prompt or a question. Say what it wants to do or ask, and why it matters if the output says so.",
}


def plain(lines):
    return [html.unescape(re.sub(r"<[^>]*>", "", l)) for l in lines]


# What Claude Code draws around an answer: the input box (a draft or queued message starts with ❯),
# its borders, the status line, the spinner / "Cogitated for 28s" line.
CHROME = re.compile(r"^\s*$|^[\s─━│]+$|^\s*❯|⏵⏵|shift\+tab|esc to interrupt|ctrl\+o to expand|← for agents|↓ to manage"
                    r"|^\s*(Opus|Sonnet|Haiku|Fable)\b.*\b\d+h\b|^\s*[✻✶✽✢·*]\s+\S+.*(…|\bfor \d+)|^\s*◐"
                    r"|^\s{2}[◯●]\s+\S+.*\d+[smh]\b.*tokens|^\s{2}● main\s*$|ctrl\+b ctrl\+b|^\s*⎿?\s*Tip:|\(\d+s · timeout")
TOOL_CALL = re.compile(r"^●\s+[A-Za-z_][\w.:-]*\(")
USER_PROMPT = re.compile(r"^❯\s+\S")


def trim_tail(lines):
    """Index where the content ends: below it are the spinner, the input box (one ❯ line: empty, a draft or a
    queued message) and the status line. A second ❯ line is the prompt the user sent, so it stays."""
    end, boxed = len(lines), False
    while end and CHROME.search(lines[end - 1]):
        if lines[end - 1].lstrip().startswith("❯"):
            if boxed:
                break
            boxed = True
        end -= 1
    return end


def last_answer(lines, state):
    """The text a spoken summary should cover: a finished turn is everything after the last prompt the
    user sent (without the input box and status lines below it); a blocked session shows its question
    right at the bottom."""
    lines = [l.rstrip() for l in lines]
    if state == "attention":
        tail = [l for l in lines if l.strip()][-40:]
    elif state == "start":  # the request that was just sent: the last prompt line above the spinner and input box
        end = trim_tail(lines)
        tail = [l.strip()[1:].strip() for l in lines[:end] if USER_PROMPT.match(l.strip())][-1:]
    else:
        hist = lines[:trim_tail(lines)]
        start = max((i for i, l in enumerate(hist) if USER_PROMPT.match(l.strip())), default=-1)
        turn = hist[start + 1:]
        # the last message: after the last tool call and its result block, so tool output and
        # "I'll do X next" narration don't bury what the developer needs to hear
        calls = [i for i, l in enumerate(turn) if TOOL_CALL.match(l)]
        if calls:
            final = next((i for i in range(calls[-1] + 1, len(turn)) if re.match(r"^●\s", turn[i])), None)
            if final is not None:
                turn = turn[final:]
        tail = [l for l in turn if l.strip() and not CHROME.search(l)]
    return "\n".join(tail)[-MAX_INPUT:]


def summarize(lines, state):
    if state not in STATES:
        raise ValueError("unknown state")
    if not API_KEY:
        raise RuntimeError("spoken summaries need ANTHROPIC_API_KEY in .env")
    body = last_answer(plain(lines), state)
    if not body.strip():
        return ""
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({
            "model": MODEL, "max_tokens": 150, "thinking": {"type": "disabled"}, "system": PROMPT,
            "messages": [{"role": "user", "content": f"{KINDS[state]}\n\n<terminal>\n{body}\n</terminal>"}],
        }).encode(),
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Anthropic API error {e.code}") from None
    return "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text").strip()[:300]
