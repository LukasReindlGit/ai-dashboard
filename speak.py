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

PROMPT = """You turn the terminal output of a coding assistant session into a short spoken notification.
The text will be read aloud by a text-to-speech voice to the developer who started the session.

Rules:
- At most two or three short sentences, plain words, no markdown.
- Never read out code, file paths, commands, hashes, URLs or tables. Describe them ("a few files", "the test suite").
- Say what was done, and put anything that failed, is unfinished or needs a decision first.
- If the answer ends by asking the developer to choose or confirm something, always say what the decision is.
- If the session is waiting for a permission or an answer, say that first and what it asks, as a question.
- Answer in the language the session output is mostly written in.
- Output only the sentences to speak."""

KINDS = {
    "idle": "The assistant finished its turn and waits for the developer. Summarise what it did or answered.",
    "attention": "The assistant is blocked on a permission prompt or a question. Say what it wants to do or ask.",
}


def plain(lines):
    return [html.unescape(re.sub(r"<[^>]*>", "", l)) for l in lines]


# What Claude Code draws around an answer: the input box (a draft or queued message starts with ❯),
# its borders, the status line, the spinner / "Cogitated for 28s" line.
CHROME = re.compile(r"^\s*$|^[\s─━│]+$|^\s*❯|⏵⏵|shift\+tab|esc to interrupt|ctrl\+o to expand|← for agents|↓ to manage"
                    r"|^\s*(Opus|Sonnet|Haiku|Fable)\b.*\b\d+h\b|^\s*[✻✶✽✢·*]\s+\S+.*(…|\bfor \d+)|^\s*◐")
USER_PROMPT = re.compile(r"^❯\s+\S")


def last_answer(lines, state):
    """The text a spoken summary should cover: a finished turn is everything after the last prompt the
    user sent (without the input box and status lines below it); a blocked session shows its question
    right at the bottom."""
    lines = [l.rstrip() for l in lines]
    if state == "attention":
        tail = [l for l in lines if l.strip()][-40:]
    else:
        end = len(lines)
        while end and CHROME.search(lines[end - 1]):
            end -= 1
        hist = lines[:end]
        start = max((i for i, l in enumerate(hist) if USER_PROMPT.match(l.strip())), default=-1)
        tail = [l for l in hist[start + 1:] if l.strip() and not CHROME.search(l)]
    return "\n".join(tail)[-MAX_INPUT:]


def summarize(lines, state):
    if not API_KEY:
        raise RuntimeError("spoken summaries need ANTHROPIC_API_KEY in .env")
    body = last_answer(plain(lines), state)
    if not body.strip():
        return ""
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({
            "model": MODEL, "max_tokens": 160, "system": PROMPT,
            "messages": [{"role": "user", "content": f"{KINDS.get(state, KINDS['idle'])}\n\n<terminal>\n{body}\n</terminal>"}],
        }).encode(),
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Anthropic API error {e.code}") from None
    return "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text").strip()[:600]
