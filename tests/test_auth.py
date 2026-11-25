"""Run: python3 -m unittest discover tests"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ["STATE_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).parent.parent))
import auth  # noqa: E402

KEY = b"0123456789abcdefghij"
auth.CREDS["totp"] = KEY


def code(now, off=0):
    return auth.totp(KEY, int(now) // 30 + off)


class LoginTests(unittest.TestCase):
    def setUp(self):
        auth.RL_FILE.unlink(missing_ok=True)
        self.t = 1_800_000_000

    def test_success_and_single_use(self):
        self.assertTrue(auth.login_attempt(code(self.t), None, self.t)[0])
        self.assertFalse(auth.login_attempt(code(self.t), None, self.t)[0])  # reuse
        self.assertFalse(auth.login_attempt(code(self.t, -1), None, self.t)[0])  # older step
        self.assertTrue(auth.login_attempt(code(self.t, 1), None, self.t)[0])  # next step ok

    def test_window(self):
        self.assertFalse(auth.login_attempt(code(self.t, 2), None, self.t)[0])
        self.assertFalse(auth.login_attempt(code(self.t, -2), None, self.t)[0])
        self.assertTrue(auth.login_attempt(code(self.t, -1), None, self.t)[0])

    def test_unknown_escalation_and_reset(self):
        for _ in range(3):
            self.assertEqual(auth.login_attempt("000000", None, self.t)[1] > 0, _ == 2)
        ok, retry, _ = auth.login_attempt(code(self.t), None, self.t)  # locked: valid code refused
        self.assertFalse(ok)
        self.assertGreater(retry, 0)
        t = self.t + 61
        for _ in range(3):
            r = auth.login_attempt("000000", None, t)[1]
        self.assertTrue(540 < r <= 601)
        t += 601
        for _ in range(3):
            r = auth.login_attempt("000000", None, t)[1]
        self.assertTrue(3500 < r <= 3601)
        t += 3601
        for _ in range(3):
            r = auth.login_attempt("000000", None, t)[1]
        self.assertTrue(r > 80000)
        auth.reset_lockouts()
        self.assertTrue(auth.login_attempt(code(t), None, t)[0])

    def test_persisted(self):
        for _ in range(3):
            auth.login_attempt("000000", None, self.t)
        self.assertGreater(auth.rl_load()["unknown"]["locked_until"], self.t)

    def test_buckets_separate(self):
        dev = auth.device_cookie()
        for _ in range(3):
            auth.login_attempt("000000", None, time.time())
        self.assertTrue(auth.login_attempt("000000", None, time.time())[1] > 0)  # unknown locked
        now = time.time()
        ok, retry, known = auth.login_attempt(code(now), dev, now)  # known unaffected
        self.assertTrue(ok and known)
        for _ in range(9):
            self.assertEqual(auth.login_attempt("000000", dev, now)[1], 0)
        self.assertGreater(auth.login_attempt("000000", dev, now)[1], 0)
        self.assertLessEqual(auth.login_attempt("000000", dev, now)[1], 600)
        # known failures don't touch unknown counter
        self.assertEqual(auth.rl_load()["unknown"]["fails"], 3)

    def test_forged_device_cookie_is_unknown(self):
        dev = auth.device_cookie()
        bad = dev[:-1] + ("0" if dev[-1] != "0" else "1")
        self.assertFalse(auth.login_attempt("000000", bad, self.t)[2])
        self.assertTrue(auth.login_attempt("000000", dev, self.t)[2] is True)


if __name__ == "__main__":
    unittest.main()
