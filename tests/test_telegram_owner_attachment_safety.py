"""Adapter scope and durable result recovery for addressed attachments."""
import io
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from test_telegram_owner_attachment_download import DLTelegram, PAYLOADS
from test_telegram_session_owner_fakes import (
    Base, FakeStore, NOW, import_owner, read_status, run, write_package,
)
import uuid


class Interrupted(BaseException):
    pass


class CorruptPublication(FakeStore):
    def publish(self, source, dest):
        super().publish(source, dest)
        if dest.name == "attachment":
            (dest / "body").write_bytes(b"corrupt")


class Recovery(Base):
    def prepare(self, store=None, **record):
        tg = DLTelegram("a")
        tg.dl_calls = []
        tg.history_data = [{"id": 101, "type": "message", "text": "synthetic",
                            "date_unixtime": 1700000000, "file_name": "report.pdf", **record}]
        dest = self.env.destination()
        dest["project_config"] = {"media": False}
        owner = self.env.make_owner(tg=tg, destinations=[dest], store=store)
        self.assertEqual(run(owner.start())["code"], "READY")
        self.addCleanup(lambda: run(owner.close()))
        rid = str(uuid.uuid4())
        request = {"schema_version": 1, "operation": "download", "request_id": rid,
                   "account": "a", "created_at": NOW, "expires_at": NOW + 600,
                   "destination_id": "d1", "message_id": 101}
        root = self.env.root("a")
        package = write_package(root, request)
        return tg, dest, owner, root, rid, package

    def test_result_published_before_receipt_survives_restart(self):
        store = FakeStore()
        tg, dest, owner, root, rid, package = self.prepare(store)
        store.fail_on[("atomic_write", f"status/{rid}.json")] = ("before", Interrupted())
        with self.assertRaises(Interrupted):
            run(owner.step())
        self.assertEqual((package / "attachment/body").read_bytes(), PAYLOADS[101][3])
        self.assertIsNone(read_status(root, rid))
        run(owner.close())
        successor = self.env.make_owner(tg=tg, destinations=[dest])
        self.assertEqual(run(successor.start())["code"], "READY")
        self.addCleanup(lambda: run(successor.close()))
        run(successor.step())
        status = read_status(root, rid)
        self.assertEqual(status["code"], "DOWNLOADED")
        self.assertEqual(len(tg.dl_calls), 1)

    def test_corrupted_publication_cannot_be_reported_as_downloaded(self):
        _, _, owner, root, rid, _ = self.prepare(CorruptPublication())
        run(owner.step())
        status = read_status(root, rid)
        self.assertEqual(status["code"], "ATTACHMENT_DOWNLOAD_FAILED")
        self.assertEqual(status["result"], {})

    def test_deleted_record_cannot_fetch_attachment(self):
        tg, _, owner, root, rid, _ = self.prepare(deleted=True)
        run(owner.step())
        self.assertEqual(read_status(root, rid)["code"], "ATTACHMENT_NOT_FOUND")
        self.assertEqual(tg.dl_calls, [])

    def test_corrupt_mirror_or_pending_journal_denies_attachment(self):
        for name in ("result.json", ".telegram-owner-journal.json"):
            with self.subTest(name=name):
                tg, _, owner, root, rid, _ = self.prepare()
                path = self.env.projects / "chat1" / name
                path.write_bytes(b"synthetic malformed json")
                run(owner.step())
                self.assertEqual(read_status(root, rid)["code"], "MIRROR_UNAVAILABLE")
                self.assertEqual(tg.dl_calls, [])
                self.assertEqual(path.read_bytes(), b"synthetic malformed json")
                path.unlink()
                run(owner.close())


class PeerChannel:
    def __init__(self, channel_id):
        self.channel_id = channel_id


class Document:
    pass


class Photo:
    pass


class Flood(Exception):
    pass


class RPCError(Exception):
    pass


class Adapter(unittest.TestCase):
    def setUp(self):
        import_owner()
        from telegram_owner_telethon import Telegram
        self.tg = object.__new__(Telegram)
        self.tg.account = "a"
        self.tg.types = SimpleNamespace(PeerChannel=PeerChannel, PeerChat=type("PeerChat", (), {}),
                                        PeerUser=type("PeerUser", (), {}),
                                        MessageMediaDocument=Document, MessageMediaPhoto=Photo)
        self.tg.errors = SimpleNamespace(FloodWaitError=Flood, RPCError=RPCError)
        self.tg.snapshot = SimpleNamespace(topic_id_from_reply=lambda reply: reply)
        self.tg.client = SimpleNamespace(get_messages=AsyncMock(), download_media=AsyncMock())
        self.tg._entities = {("Channel", 1001): object()}
        self.peer = {"account": "a", "kind": "Channel", "id": 1001}
        self.tg.client.get_messages.return_value = SimpleNamespace(
            id=101, peer_id=PeerChannel(1001), reply_to=7, media=Document(),
            file=SimpleNamespace(name="../example.gz", ext=".gz", size=3))

    def test_foreign_topic_or_peer_never_reaches_download(self):
        from telegram_owner_client import _Error
        row = self.tg.client.get_messages.return_value
        for topic, peer_id in ((8, 1001), (7, 1002)):
            with self.subTest(topic=topic, peer_id=peer_id), io.BytesIO() as file:
                row.reply_to, row.peer_id = topic, PeerChannel(peer_id)
                with self.assertRaises(_Error) as failure:
                    run(self.tg.download_attachment(self.peer, message_id=101, topic_id=7,
                                                    file=file, max_bytes=1024))
                self.assertEqual(failure.exception.code, "ATTACHMENT_NOT_FOUND")
                self.assertEqual(file.getvalue(), b"")
        self.tg.client.download_media.assert_not_awaited()

    def test_reads_exact_id_and_returns_filename_metadata(self):
        async def make_file(_msg, *, file):
            file.write(b"GZ\0")
            return file
        self.tg.client.download_media.side_effect = make_file
        with io.BytesIO() as file:
            result = run(self.tg.download_attachment(self.peer, message_id=101, topic_id=7,
                                                     file=file, max_bytes=1024))
            self.assertEqual(file.getvalue(), b"GZ\0")
        self.tg.client.get_messages.assert_awaited_once_with(self.tg._entities[("Channel", 1001)], ids=101)
        self.assertEqual(result, {"name": "example.gz", "size": 3})


if __name__ == "__main__":
    unittest.main()
