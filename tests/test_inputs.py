import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import inputs  # noqa: E402


def user(uid, text, **extra):
    return {"type": "user", "uuid": uid, "timestamp": f"2026-01-01T00:00:{uid[-2:]}Z", "cwd": "/root/projects/demo/sub",
            "sessionId": "s", "entrypoint": "cli", "origin": {"kind": "human"}, "message": {"content": text}, **extra}


class InputLog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.addCleanup(setattr, inputs, "DIR", inputs.DIR)
        self.addCleanup(setattr, inputs, "MAX_BYTES", inputs.MAX_BYTES)
        self.addCleanup(setattr, inputs.host, "CLAUDE_PROJECTS", inputs.host.CLAUDE_PROJECTS)
        self.addCleanup(setattr, inputs.speak, "API_KEY", inputs.speak.API_KEY)
        inputs.DIR, inputs.host.CLAUDE_PROJECTS, inputs.speak.API_KEY = root / "inputs", root / "claude", ""
        (root / "claude" / "p").mkdir(parents=True)
        self.transcript = root / "claude" / "p" / "a.jsonl"

    def add(self, *records, tail=""):
        with open(self.transcript, "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in records) + tail)

    def logged(self):
        return [json.loads(l) for l in (inputs.DIR / "demo.jsonl").read_text().splitlines()]

    def test_only_human_input_is_logged_once(self):
        self.add({"type": "assistant", "message": {"content": [{"type": "text", "text": "Shall I deploy?"}]}},
                 user("u01", "yes token=abc123"),
                 user("u02", "skill body", isMeta=True),
                 user("u03", "subagent task", isSidechain=True),
                 user("u04", "cron prompt", entrypoint="sdk-cli"),
                 user("u05", [{"type": "tool_result", "content": "x"}], origin=None),
                 user("u06", "<command-name>/clear</command-name><command-args></command-args>", origin=None),
                 tail='{"type": "user"')  # half written
        seen = set()
        self.assertEqual(inputs.scan(seen), 2)
        first, second = self.logged()
        self.assertEqual((first["text"], first["after"]), ("yes [secret]", "Shall I deploy?"))
        self.assertEqual(second["text"], "/clear")
        self.assertEqual(inputs.scan(seen), 0)
        (self.transcript.parent / "fork.jsonl").write_text(json.dumps(user("u01", "yes")) + "\n")
        self.assertEqual(inputs.scan(inputs.logged_ids()), 0)
        self.assertEqual((inputs.DIR / "demo.jsonl").stat().st_mode & 0o777, 0o600)

    def test_big_log_is_summarized_and_stays_under_the_limit(self):
        inputs.MAX_BYTES = 4000
        self.add(*[user(f"u{i:02}", "continue") for i in range(60)])
        inputs.scan(set())
        log, summary = inputs.DIR / "demo.jsonl", inputs.DIR / "demo.summary.json"
        self.assertLessEqual(log.stat().st_size + summary.stat().st_size, inputs.MAX_BYTES)
        data = json.loads(summary.read_text())
        self.assertEqual(data["entries"] + len(self.logged()), 60)
        self.assertEqual(data["frequent"], [["continue", data["entries"]]])
        self.assertEqual(self.logged()[-1]["id"], "u59")


if __name__ == "__main__":
    unittest.main()
