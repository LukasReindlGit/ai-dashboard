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
- At most two short sentences, plain words, no markdown.
- Never read out code, file paths, commands, hashes, URLs or tables. Describe them ("a few files", "the test suite").
- Say what was done, and put anything that failed, is unfinished or needs a decision first.
- If the session is waiting for a permission or an answer, say that first and what it asks, as a question.
- Answer in the language the session output is mostly written in.
- Output only the sentences to speak."""

KINDS = {
    "idle": "The assistant finished its turn and waits for the developer. Summarise what it did or answered.",
    "attention": "The assistant is blocked on a permission prompt or a question. Say what it wants to do or ask.",
}


def plain(lines):
    return [html.unescape(re.sub(r"<[^>]*>", "", l)) for l in lines]


def last_answer(lines, state):
    """The text a spoken summary should cover: a finished turn is everything after the last prompt
    (above the input box); a blocked session shows its question right at the bottom."""
    lines = [l.rstrip() for l in lines]
    if state == "attention":
        tail = [l for l in lines if l.strip()][-40:]
    else:
        borders = [i for i, l in enumerate(lines) if re.match(r"^─{20,}", l.strip())]
        hist = lines[: borders[-2]] if len(borders) >= 2 else lines
        start = max((i for i, l in enumerate(hist) if re.match(r"^❯\s+\S", l.strip())), default=-1)
        tail = [l for l in hist[start + 1:] if l.strip()]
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
