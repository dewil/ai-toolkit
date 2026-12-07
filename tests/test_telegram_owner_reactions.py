import json
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

from test_telegram_session_owner_fakes import (
    Base, FakeClock, FakeTelegram, NOW, read_status, run, send_request, write_package,
)

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "telegram-react.py"
CHAT = {"account": "a", "kind": "Chat", "id": 1001, "username": None}


class ReactTG(FakeTelegram):
    def __init__(self, *a, hook=None, exc=None, **k):
        super().__init__(*a, **k)
        self.react_calls = []
        self.hook = hook
        self.exc = exc

    async def react(self, peer, message_id):
        self.react_calls.append((peer, message_id))
        if self.hook:
            self.hook()
        if self.exc:
            raise self.exc


def _req(rid=None, mid=7, account="a", did="d1", **over):
    r = {
        "schema_version": 1,
        "request_id": rid or str(uuid.uuid4()),
        "created_at": NOW,          # assumed same type as other requests
        "expires_at": NOW + 300,
        "operation": "react",
        "account": account,
        "destination_id": did,
        "message_id": mid,
    }
    r.update(over)
    return r


class ReactOwnerTests(Base):
    def _owner(self, tg, clock=None, kind="Chat"):
        tg.peer_map[1001] = dict(CHAT, kind=kind)
        dest = self.env.destination(peer=1001)
        clock = clock or FakeClock()
        owner = self.env.make_owner("a", tg=tg, clock=clock, destinations=[dest])
        return owner, clock

    def _drain(self, owner):
        for _ in range(6):
            if not run(owner.step()):
                break

    def _blob(self, st):
        return json.dumps(st, sort_keys=True, default=str)

    def test_valid_start_then_react_sent_and_replay_idempotent(self):
        tg = ReactTG("a")
        owner, _ = self._owner(tg)
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            root = self.env.root("a")
            earlier = send_request("a", peer=1001)
            write_package(root, earlier)
            self._drain(owner)
            self.assertEqual(read_status(root, earlier["request_id"])["code"], "SENT")
            pace_before = (root / "pace.json").read_bytes()
            req = _req(mid=42)
            write_package(root, req)
            self._drain(owner)
            st = read_status(root, req["request_id"])
            self.assertEqual(tg.react_calls, [(CHAT, 42)])
            self.assertEqual(st["state"], "sent")
            self.assertEqual((st["code"], st["exit_code"]), ("REACTED", 0))
            self.assertEqual(st["result"]["message_id"], 42)
            write_package(root, req, nonce="again")
            self._drain(owner)
            self.assertEqual(len(tg.react_calls), 1)
            self.assertEqual(read_status(root, req["request_id"])["state"], "sent")
            self.assertEqual(len(tg.sends()), 1)
            self.assertEqual((root / "pace.json").read_bytes(), pace_before)
        finally:
            run(owner.close())

    def test_sending_marker_durable_inside_react(self):
        root = self.env.root("a")
        req = _req(mid=9)
        seen = []
        tg = ReactTG("a", hook=lambda: seen.append(read_status(root, req["request_id"])))
        owner, _ = self._owner(tg)
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            write_package(root, req)
            self._drain(owner)
        finally:
            run(owner.close())
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0])
        self.assertEqual(seen[0]["state"], "sending")
        self.assertEqual(read_status(root, req["request_id"])["state"], "sent")

    def test_rpc_error_uncertain_and_no_automatic_retry(self):
        tg = ReactTG("a", exc=RuntimeError("boom"))
        owner, _ = self._owner(tg)
        root = self.env.root("a")
        req = _req(mid=11)
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            write_package(root, req)
            self._drain(owner)
            st = read_status(root, req["request_id"])
            self.assertIn("SEND_UNCERTAIN", self._blob(st))
            self.assertNotEqual(st["state"], "sent")
            write_package(root, req, nonce="retry")
            self._drain(owner)
            self.assertEqual(len(tg.react_calls), 1)
            self.assertIn("SEND_UNCERTAIN", self._blob(read_status(root, req["request_id"])))
        finally:
            run(owner.close())

    def test_restart_recovers_sending_marker_without_new_rpc(self):
        root = self.env.root("a")
        req = _req(mid=13)

        class Crash(BaseException):
            pass

        tg1 = ReactTG("a", exc=Crash())
        owner1, clock = self._owner(tg1)
        self.assertEqual(run(owner1.start())["code"], "READY")
        write_package(root, req)
        try:
            self._drain(owner1)
        except Crash:
            pass
        else:
            self.fail("Injected stop did not occur")
        finally:
            run(owner1.close())
        self.assertEqual(len(tg1.react_calls), 1)

        tg2 = ReactTG("a")
        owner2, _ = self._owner(tg2, clock=clock)
        try:
            self.assertEqual(run(owner2.start())["code"], "READY")
            self._drain(owner2)
            self.assertIn("SEND_UNCERTAIN", self._blob(read_status(root, req["request_id"])))
            write_package(root, req, nonce="after-restart")
            self._drain(owner2)
            self.assertEqual(tg2.react_calls, [])
            self.assertIn("SEND_UNCERTAIN", self._blob(read_status(root, req["request_id"])))
        finally:
            run(owner2.close())

    def test_bad_route_or_account_rejected_before_rpc(self):
        tg = ReactTG("a")
        owner, _ = self._owner(tg, kind="User")
        root = self.env.root("a")
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            cases = (
                (_req(mid=5), "DESTINATION_NOT_REGISTERED"),
                (_req(mid=5, account="b"), "ACCOUNT_NOT_MANAGED"),
                (_req(mid=5, did="absent"), "DESTINATION_NOT_REGISTERED"),
            )
            for req, code in cases:
                with self.subTest(code=code):
                    write_package(root, req)
                    self._drain(owner)
                    st = read_status(root, req["request_id"])
                    self.assertEqual((st["state"], st["code"]), ("rejected", code))
                    self.assertEqual(tg.react_calls, [])
                    self.assertEqual(tg.sends(), [])
        finally:
            run(owner.close())

    def test_invalid_contract_and_expiry_never_reach_react(self):
        bad = [
            _req(mid=0),
            _req(mid=-1),
            _req(mid=2147483648),
            _req(mid="7"),
            _req(mid=True),
            _req(mid=7, emoji="\U0001F44D"),
            _req(mid=7, extra="x"),
            _req(mid=7, schema_version=2),
            _req(mid=7, operation="send"),
            _req(rid="not-a-uuid", mid=7),
        ]
        tg = ReactTG("a")
        owner, clock = self._owner(tg)
        root = self.env.root("a")
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            for r in bad:
                write_package(root, r)
                self._drain(owner)
            self.assertEqual(tg.react_calls, [])
            exp = _req(mid=8)
            write_package(root, exp)
            clock.sleep_sync(301)
            self._drain(owner)
            self.assertEqual(tg.react_calls, [])
            st = read_status(root, exp["request_id"])
            self.assertEqual(st["code"], "REQUEST_EXPIRED")
        finally:
            run(owner.close())


class ReactCommandTests(Base):
    def _cli(self, *args):
        self.assertTrue(SCRIPT.exists(), "scripts/telegram-react.py missing (structural)")
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ.get("PATH", ""), "HOME": str(self.base)},
        )

    def test_cli_requires_send_and_validates_message_id_before_publish(self):
        root = self.env.root("a")
        p = self._cli("d1", "7", "--account", "a", "--owner-root", str(root), "--json")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stdout)["code"], "SEND_CONFIRMATION_REQUIRED")
        for bad in ("0", "-3", "2147483648", "abc"):
            q = self._cli("d1", bad, "--account", "a", "--owner-root", str(root),
                          "--send", "--json")
            self.assertNotEqual(q.returncode, 0, bad)
            self.assertNotIn("REACTED", q.stdout)
        published = [f for f in Path(root).rglob("*") if f.is_file()
                     and "outbox" in f.parts]
        self.assertEqual(published, [])


if __name__ == "__main__":
    unittest.main()
