# CLI uses a positional peer and the body is also the attachment caption.
import hashlib
import io
import json
import os
import unittest
from unittest import mock

import test_telegram_session_owner_cli as fx

KEY = "TOOLKIT_TELEGRAM_REQUIRE_PROOFREAD"
BASE = ["1001", "--json"]
TEXT = "Статус: готово\nвторая строка"


def digest(text, mode="text"):
    return hashlib.sha256((mode + "\n" + text).encode("utf-8")).hexdigest()


class OutboundProofread(fx.CliCase):
    def go(self, text, *args, env="1", send=True):
        with mock.patch.dict(os.environ):
            os.environ.pop(KEY, None)
            if env is not None:
                os.environ[KEY] = env
            with mock.patch("sys.stdin", io.StringIO(text)):
                argv = BASE + list(args) + (["--send"] if send else [])
                return fx.run_cli("send-one", self.ctx, argv=argv)

    def setup(self):
        return fx.DryRun.setup_owner(self)

    def assert_refused(self, r, reason, owner, root, before):
        self.assertEqual(r[0], 2, r)
        self.assertIn("PROOFREAD_REQUIRED", r[1])
        self.assertEqual(json.loads(r[1])["result"]["reason"], reason)
        self.assertNotIn(TEXT.split("\n")[0], r[1])
        self.assertEqual(owner.seen, [])
        self.assertEqual(fx.tree(root), before)

    def test_nonpilot_control_reaches_owner(self):
        _, owner = self.setup()
        for env in (None, "", "0"):
            with self.subTest(env=env):
                n = len(owner.seen)
                r = self.go(TEXT, env=env)
                self.assertEqual(r[0], 0, r)
                self.assertEqual(len(owner.seen), n + 1)

    def test_missing_marker_refused_before_publication(self):
        root, owner = self.setup()
        before = fx.tree(root)
        r = self.go(TEXT)
        self.assert_refused(r, "missing", owner, root, before)

    def test_env_typo_invalid_config(self):
        root, owner = self.setup()
        for mode in (True, False):
            r = self.go(TEXT, env="true", send=mode)
            self.assertEqual(r[0], 2, r)
            self.assertIn("INVALID_CONFIG", r[1])
        self.assertEqual(owner.seen, [])

    def test_malformed_and_mismatch(self):
        root, owner = self.setup()
        before = fx.tree(root)
        good = digest(TEXT)
        cases = [("short", good[:63], "malformed"),
                 ("upper", good.upper(), "malformed"),
                 ("nonhex", "g" * 64, "malformed"),
                 ("wrong", "0" * 64, "mismatch")]
        for name, value, reason in cases:
            with self.subTest(name):
                r = self.go(TEXT, "--proofread-sha256", value)
                self.assert_refused(r, reason, owner, root, before)

    def test_dry_run_digest_only_in_pilot(self):
        self.setup()
        r = self.go(TEXT, send=False)
        self.assertEqual(r[0], 0, r)
        self.assertEqual(json.loads(r[1])["result"].get("proofread_sha256"), digest(TEXT))
        r = self.go(TEXT, send=False, env=None)
        self.assertEqual(r[0], 0, r)
        self.assertNotIn("proofread_sha256", r[1])

    def test_matching_digest_reaches_owner(self):
        root, owner = self.setup()
        dry = self.go(TEXT, send=False)
        value = json.loads(dry[1])["result"]["proofread_sha256"]
        self.assertEqual(owner.seen, [])
        r = self.go(TEXT, "--proofread-sha256", value)
        self.assertEqual(r[0], 0, r)
        self.assertEqual(len(owner.seen), 1)

    def test_freshness_text_and_html(self):
        root, owner = self.setup()
        before = fx.tree(root)
        edited = TEXT + " (правка)"
        r = self.go(edited, "--proofread-sha256", digest(TEXT))
        self.assert_refused(r, "mismatch", owner, root, before)
        r = self.go(TEXT, "--html", "--proofread-sha256", digest(TEXT))
        self.assert_refused(r, "mismatch", owner, root, before)
        html = "<b>Статус</b>\nготово"
        r = self.go(html, "--proofread-sha256", digest(html, "html"))
        self.assert_refused(r, "mismatch", owner, root, before)
        dry = self.go(html, "--html", send=False)
        self.assertEqual(json.loads(dry[1])["result"]["proofread_sha256"], digest(html, "html"))
        r = self.go(html, "--html", "--proofread-sha256", digest(html, "html"))
        self.assertEqual(r[0], 0, r)
        self.assertEqual(len(owner.seen), 1)

    def test_caption_checked_before_attachment_bytes(self):
        root, owner = self.setup()
        before = fx.tree(root)
        path = self.ctx.tmp / "missing-attachment.bin"
        r = self.go(TEXT, "--file", str(path))
        self.assert_refused(r, "missing", owner, root, before)
        r = self.go(TEXT, "--file", str(path),
                    "--proofread-sha256", digest(TEXT))
        self.assertNotIn("PROOFREAD_REQUIRED", r[1])

    def test_file_without_caption_keeps_old_behavior(self):
        root, owner = self.setup()
        path = self.ctx.tmp / "synthetic.bin"
        path.write_bytes(b"synthetic")
        os.chmod(path, 0o600)
        r = self.go("", "--file", str(path))
        self.assertNotIn("PROOFREAD_REQUIRED", r[1])


if __name__ == "__main__":
    unittest.main()
