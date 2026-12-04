"""RED-first tests: addressed download of one mirrored Telegram message via owner.

Assumptions (one place each, adjust if the fixture differs):
  _stamp()  - created_at/expires_at as epoch seconds on the fixture clock.
  _seed()   - tg.history_data is a list of message dicts (kind + topic_id).
  refresh   - request {"operation": "refresh", "destination_id": ...} is the existing shape.
NOTRUN (private seam needed, no new product function invented):
  * crash between publishing attachment/ and the receipt -> recovery without re-download.
  * message marked deleted in mirror (representation of the deleted flag is not declared).
"""
import hashlib
import unittest
import uuid

try:
    from test_telegram_session_owner_fakes import (
        Base, FakeTelegram, NOW, run, write_package, read_status)
except ImportError:  # run from repo root
    from tests.test_telegram_session_owner_fakes import (
        Base, FakeTelegram, NOW, run, write_package, read_status)

ACC = "a"
PEER = 1001
PAYLOADS = {  # id -> (name, mime, kind, bytes); synthetic only
    101: ("report.pdf", "application/pdf", "document",
          b"%PDF-1.4\n" + bytes(range(256)) * 3),
    102: ("pic.png", "image/png", "photo",
          b"\x89PNG\r\n\x1a\n" + b"\x00\xff" * 500),
}
ADAPTER_FACTORY = None  # NOTRUN: set to a callable building the real adapter over a fake client


class DLTelegram(FakeTelegram):
    """Public adapter contract download_attachment(...) with scripted behaviour."""
    mode = "ok"

    async def resolve_topic(self, peer, *, topic_id):
        return topic_id == 7

    async def history(self, peer, *, after_id, limit, topic_id=None):
        rows = await super().history(peer, after_id=after_id, limit=limit)
        return [r for r in rows if topic_id is None or r.get("topic_id") == topic_id]

    async def recent(self, peer, *, limit, topic_id=None):
        rows = await super().recent(peer, limit=limit)
        return [r for r in rows if topic_id is None or r.get("topic_id") == topic_id]

    async def download_attachment(self, peer, *, message_id, topic_id, file, max_bytes):
        self.dl_calls.append((peer, message_id, topic_id, max_bytes))
        name, _mime, _kind, data = PAYLOADS[message_id]
        if self.mode == "partial":
            file.write(data[: len(data) // 2])
            raise ConnectionError("synthetic cut")
        file.write(data)
        if self.mode == "liar":
            return {"name": name, "size": len(data) + 7}
        return {"name": name, "size": len(data)}


def _stamp(delta=0):
    return NOW + delta


def _sha(data):
    return hashlib.sha256(data).hexdigest()


class AttachmentDownloadTest(Base):

    # ---- helpers (public fixture API only) ----
    def _tg(self, mode="ok"):
        tg = DLTelegram(ACC)
        tg.dl_calls = []
        tg.peer_map[PEER] = {"kind": "Channel", "id": PEER}
        tg.mode = mode
        return tg

    def _seed(self, tg, ids=(101, 102), topic_id=None):
        rows = []
        for i, mid in enumerate(ids):
            name, mime, kind, data = PAYLOADS[mid]
            row = {"id": mid, "type": "message", "date_unixtime": 1700000000 + i,
                   "text": "synthetic", "file_name": name, "file_size": len(data),
                   "mime_type": mime, "kind": kind}
            if topic_id is not None:
                row["topic_id"] = topic_id
            rows.append(row)
        tg.history_data = rows

    def _owner(self, tg, config=None):
        dest = self.env.destination()
        dest["project_config"] = config if config is not None else {"media": False}
        owner = self.env.make_owner(ACC, tg=tg, destinations=[dest])
        started = run(owner.start())
        self.assertEqual(started["code"], "READY", started)
        self.addCleanup(lambda: run(owner.close()))
        return owner

    def _mirror_snapshot(self):
        """SHA of mirror/state/checkpoint files outside the owner spool."""
        spool = self.env.root(ACC)
        snap = {}
        for p in sorted(self.env.base.rglob("*")):
            if not p.is_file() or spool in p.parents:
                continue
            if p.name == "result.json" or any(
                    k in str(p) for k in ("state", "checkpoint", "cursor")):
                snap[str(p)] = _sha(p.read_bytes())
        return snap

    def _req(self, message_id, **extra):
        req = {"schema_version": 1, "operation": "download",
               "request_id": str(uuid.uuid4()), "account": ACC,
               "created_at": _stamp(), "expires_at": _stamp(600),
               "message_id": message_id, "destination_id": "d1"}
        req.update(extra)
        return req

    def _submit(self, owner, req, nonce=None):
        write_package(self.env.root(ACC), req, nonce=nonce)
        for _ in range(3):
            run(owner.step())
        return read_status(self.env.root(ACC), req["request_id"]) or {}

    def _assert_refused(self, st, code, tg):
        self.assertEqual(st.get("code"), code, st)
        self.assertEqual(tg.dl_calls, [], "download RPC must not be called")
        self.assertNotEqual(st.get("state"), "downloaded")

    def _no_ready_file(self, req):
        base = self.env.root(ACC) / "outbox" / req["request_id"] / "attachment"
        self.assertFalse((base / "body").exists(), "partial/invalid bytes became public")

    # ---- tests ----
    def test_downloads_two_types_by_id_with_media_false(self):
        tg = self._tg()
        self._seed(tg)
        owner = self._owner(tg, {"media": False})
        before = self._mirror_snapshot()
        for mid in (101, 102):
            name, _m, _k, data = PAYLOADS[mid]
            req = self._req(mid)
            st = self._submit(owner, req)
            self.assertEqual((st.get("state"), st.get("code"), st.get("exit_code")),
                             ("downloaded", "DOWNLOADED", 0), st)
            res = st["result"]
            want = self.env.root(ACC) / "outbox" / req["request_id"] / "attachment" / "body"
            self.assertEqual(res["path"], str(want))
            self.assertEqual(want.read_bytes(), data)
            self.assertEqual((res["size"], res["sha256"], res["name"]),
                             (len(data), _sha(data), name))
            self.assertEqual((res["message_id"], res["destination_id"]), (mid, "d1"))
        self.assertEqual([c[1] for c in tg.dl_calls], [101, 102])
        self.assertEqual(self._mirror_snapshot(), before, "mirror/state/cursor changed")

    def test_foreign_topic_scope_does_not_call_download(self):
        tg = self._tg()
        self._seed(tg, ids=(101,), topic_id=8)  # message lives in topic 8
        owner = self._owner(tg, {"topic_only": True, "topic_id": 7, "media": False})
        st = self._submit(owner, self._req(101))
        self._assert_refused(st, "ATTACHMENT_NOT_FOUND", tg)

    def test_missing_message_does_not_call_download(self):
        tg = self._tg()
        self._seed(tg, ids=(101,))
        owner = self._owner(tg)
        st = self._submit(owner, self._req(102))  # 102 was never mirrored
        self._assert_refused(st, "ATTACHMENT_NOT_FOUND", tg)

    def test_partial_write_never_becomes_ready_file(self):
        tg = self._tg("partial")
        self._seed(tg, ids=(101,))
        owner = self._owner(tg)
        req = self._req(101)
        st = self._submit(owner, req)
        self.assertEqual(st.get("code"), "ATTACHMENT_DOWNLOAD_FAILED", st)
        self._no_ready_file(req)

    def test_lying_expected_size_never_becomes_ready_file(self):
        tg = self._tg("liar")
        self._seed(tg, ids=(102,))
        owner = self._owner(tg)
        req = self._req(102)
        st = self._submit(owner, req)
        self.assertEqual(st.get("code"), "ATTACHMENT_DOWNLOAD_FAILED", st)
        self._no_ready_file(req)

    def test_same_uuid_replay_does_not_download_again(self):
        tg = self._tg()
        self._seed(tg, ids=(101,))
        owner = self._owner(tg)
        req = self._req(101)
        first = self._submit(owner, req)
        self.assertEqual(first.get("code"), "DOWNLOADED", first)
        again = self._submit(owner, req, nonce="replay")
        self.assertEqual(len(tg.dl_calls), 1, "replay re-downloaded")
        self.assertEqual(again.get("result"), first.get("result"))
        self.assertEqual(open(first["result"]["path"], "rb").read(), PAYLOADS[101][3])

    def test_refresh_control_on_same_fixture(self):
        # Positive control: separates a route failure of this fixture from a product bug.
        tg = self._tg()
        self._seed(tg)
        owner = self._owner(tg, {"media": False})
        req = {"schema_version": 1, "operation": "refresh", "request_id": str(uuid.uuid4()),
               "account": ACC, "created_at": _stamp(), "expires_at": _stamp(600),
               "destination_id": "d1", "checkpoint": True}
        st = self._submit(owner, req)
        self.assertNotEqual(st.get("code"), "INVALID_REQUEST", st)
        self.assertEqual(st.get("exit_code"), 0, st)
        self.assertEqual(tg.dl_calls, [])

    def test_adapter_rejects_foreign_topic_raw_message(self):
        if ADAPTER_FACTORY is None:
            self.skipTest("NOTRUN: real adapter class/factory name and raw-message fixture not declared")
        import io
        adapter, client = ADAPTER_FACTORY(raw_id=101, raw_topic=8, raw_peer=PEER)
        buf = io.BytesIO()
        with self.assertRaises(Exception):
            run(adapter.download_attachment(PEER, message_id=101, topic_id=7,
                                            file=buf, max_bytes=64 << 20))
        self.assertEqual(buf.getvalue(), b"")
        self.assertEqual(getattr(client, "download_calls", []), [])


if __name__ == "__main__":
    unittest.main()
