import errno
import io
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_telegram_session_owner_client import terminal
from test_telegram_session_owner_fakes import (
    Base, FakeClock, import_client, import_owner, send_request,
    write_heartbeat, write_package,
)


class Receipt(Base):
    def setUp(self):
        super().setUp()
        self.client = import_client()
        self.store = import_owner().Store()
        self.root = self.env.root("a")
        self.clock = FakeClock()
        self.request = send_request()
        self.rid = self.request["request_id"]
        self.path = self.root / "status" / f"{self.rid}.json"
        self.done = terminal(self.rid, self.request)
        write_heartbeat(self.root, now=self.clock.utc())

    def write_receipt(self, receipt):
        self.store.atomic_write(self.path, self.client._json(receipt))

    def submit(self):
        return self.client.submit(
            self.root, self.request, clock=self.clock, timeout=1, store=self.store,
        )

    def assert_reply(self, reply, code, exit_code, state):
        self.assertEqual(
            (reply["request_id"], reply["code"], reply["exit_code"], reply["state"]),
            (self.rid, code, exit_code, state),
        )

    def mutate_receipt(self, change, *, before_read=False):
        publish, read = self.store.publish, self.store.read_bounded
        queued = dict(self.done, state="queued", code="QUEUED", exit_code=4)
        reads = []

        def publish_with_receipt(source, dest):
            publish(source, dest)
            self.write_receipt(queued)

        def read_with_change(path, **kwargs):
            if path != self.path:
                return read(path, **kwargs)
            reads.append(path)
            if before_read:
                change(len(reads))
            data = read(path, **kwargs)
            if not before_read:
                change(len(reads))
            return data

        with patch.object(self.store, "publish", side_effect=publish_with_receipt) as publication:
            with patch.object(self.store, "read_bounded", side_effect=read_with_change):
                reply = self.submit()
        publication.assert_called_once()
        return reply, len(reads)

    def test_receipt_replaced_three_times_returns_verified_sent(self):
        reply, reads = self.mutate_receipt(
            lambda count: self.write_receipt(self.done) if count <= 3 else None,
        )
        self.assert_reply(reply, "SENT", 0, "sent")
        self.assertEqual(reads, 4)

    def test_continuously_replaced_receipt_stops_after_three_rereads(self):
        reply, reads = self.mutate_receipt(lambda count: self.write_receipt(self.done))
        self.assert_reply(reply, "WAIT_TIMEOUT", 4, "queued")
        self.assertEqual(reads, 4)
        self.assert_reply(self.client.status(self.root, self.rid, clock=self.clock), "SENT", 0, "sent")

    def test_receipt_replaced_before_open_is_rechecked(self):
        reply, reads = self.mutate_receipt(
            lambda count: self.write_receipt(self.done) if count == 1 else None,
            before_read=True,
        )
        self.assert_reply(reply, "SENT", 0, "sent")
        self.assertEqual(reads, 2)

    def test_foreign_hash_in_replacement_is_a_conflict(self):
        foreign = dict(self.done, request_hash="0" * 64)
        reply, _ = self.mutate_receipt(lambda count: self.write_receipt(foreign) if count == 1 else None)
        self.assert_reply(reply, "REQUEST_ID_CONFLICT", 2, "rejected")

    def test_receipt_and_package_disappear_after_publication(self):
        def disappear(count):
            self.path.unlink()
            self.store.remove(self.root / "outbox" / self.rid)

        reply, reads = self.mutate_receipt(disappear)
        self.assert_reply(reply, "WAIT_TIMEOUT", 4, "queued")
        self.assertEqual(reads, 1)

    def test_unreadable_receipt_after_publication_has_original_id(self):
        publish = self.store.publish

        def publish_with_broken_receipt(source, dest):
            publish(source, dest)
            self.store.atomic_write(self.path, b"{")

        with patch.object(self.store, "publish", side_effect=publish_with_broken_receipt) as publication:
            self.assert_reply(self.submit(), "WAIT_TIMEOUT", 4, "queued")
        publication.assert_called_once()

    def test_incomplete_receipt_after_publication_has_original_id(self):
        publish = self.store.publish
        incomplete = dict(self.done)
        del incomplete["exit_code"]

        def publish_with_incomplete_receipt(source, dest):
            publish(source, dest)
            self.write_receipt(incomplete)

        with patch.object(self.store, "publish", side_effect=publish_with_incomplete_receipt) as publication:
            self.assert_reply(self.submit(), "WAIT_TIMEOUT", 4, "queued")
        publication.assert_called_once()

    def test_missing_receipt_hash_after_publication_is_uncertain(self):
        incomplete = dict(self.done)
        del incomplete["request_hash"]
        reply, _ = self.mutate_receipt(
            lambda count: self.write_receipt(incomplete) if count == 1 else None,
        )
        self.assert_reply(reply, "WAIT_TIMEOUT", 4, "queued")

    def test_publish_error_after_rename_and_package_removal_is_uncertain(self):
        publish = self.store.publish

        def publish_then_fail(source, dest):
            publish(source, dest)
            self.store.remove(dest)
            raise OSError(errno.EIO, "fsync")

        with patch.object(self.store, "publish", side_effect=publish_then_fail) as publication:
            self.assert_reply(self.submit(), "WAIT_TIMEOUT", 4, "queued")
        publication.assert_called_once()

    def test_observed_package_disappears_during_dedupe(self):
        package = write_package(self.root, self.request)
        read = self.store.read_bounded

        def read_then_remove(path, **kwargs):
            data = read(path, **kwargs)
            if path == package / "request.json":
                self.store.remove(package)
            return data

        with patch.object(self.store, "read_bounded", side_effect=read_then_remove):
            with patch.object(self.store, "publish") as publication:
                self.assert_reply(self.submit(), "WAIT_TIMEOUT", 4, "queued")
        publication.assert_not_called()

    def test_existing_package_confirms_acceptance_when_receipt_is_unreadable(self):
        self.store.atomic_write(self.path, b"{")
        with patch.object(self.store, "publish") as publication:
            self.assert_reply(self.submit(), "INVALID_CONFIG", 2, "rejected")
            write_package(self.root, self.request)
            self.assert_reply(self.submit(), "WAIT_TIMEOUT", 4, "queued")
        publication.assert_not_called()

    def test_preflight_permissions_and_quota_reject_without_publication(self):
        with patch.object(self.store, "publish") as publication:
            self.root.chmod(0o750)
            self.assert_reply(self.submit(), "UNSAFE_PATH", 2, "rejected")
            self.root.chmod(0o700)
            with patch.object(self.client, "SPOOL_LIMIT", 0):
                self.assert_reply(self.submit(), "QUEUE_FULL", 2, "rejected")
        publication.assert_not_called()

    def test_definite_publish_refusal_rolls_back_only_the_unpublished_package(self):
        with patch.object(self.store, "publish", side_effect=PermissionError(errno.EACCES, "rename")) as publication:
            self.assert_reply(self.submit(), "INVALID_REQUEST", 2, "rejected")
        publication.assert_called_once()
        self.assertEqual(list((self.root / "tmp").iterdir()), [])
        self.assertFalse((self.root / "outbox" / self.rid).exists())

    def test_uncertain_publication_does_not_remove_tmp_package(self):
        inspect = self.store.inspect
        attempted = False

        def publish(source, dest):
            nonlocal attempted
            attempted = True
            raise OSError(errno.EIO, "publish")

        def unverified_destination(path):
            if attempted and path == self.root / "outbox" / self.rid:
                raise PermissionError(errno.EACCES, "probe")
            return inspect(path)

        with patch.object(self.store, "publish", side_effect=publish) as publication:
            with patch.object(self.store, "inspect", side_effect=unverified_destination):
                self.assert_reply(self.submit(), "WAIT_TIMEOUT", 4, "queued")
        publication.assert_called_once()
        self.assertTrue((publication.call_args.args[0] / "request.json").exists())

    def test_accepted_send_returns_verified_terminal_receipt(self):
        cases = (("scheduled", "SCHEDULED", 0), ("rejected", "REQUEST_EXPIRED", 2))
        with patch.object(self.store, "publish") as publication:
            for state, code, exit_code in cases:
                with self.subTest(state=state):
                    receipt = dict(self.done, state=state, code=code, exit_code=exit_code)
                    self.write_receipt(receipt)
                    self.assertEqual(self.submit(), receipt)
        publication.assert_not_called()
        self.assertEqual(self.clock.sleeps, [])

    def test_verified_paced_receipt_returns_queued_without_waiting(self):
        queued = dict(self.done, state="queued", code="QUEUED", exit_code=4, pace_wait=25)
        reply, reads = self.mutate_receipt(lambda count: self.write_receipt(queued) if count == 1 else None)
        self.assert_reply(reply, "QUEUED", 4, "queued")
        self.assertEqual(reply["pace_wait"], 25)
        self.assertEqual(reads, 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_invalid_paced_receipt_remains_uncertain(self):
        queued = dict(self.done, state="queued", code="QUEUED", exit_code=4, pace_wait=25)
        del queued["exit_code"]
        reply, _ = self.mutate_receipt(lambda count: self.write_receipt(queued) if count == 1 else None)
        self.assert_reply(reply, "WAIT_TIMEOUT", 4, "queued")
        self.assertEqual(self.clock.sleeps, [])


class ReceiptStore(Base):
    def setUp(self):
        super().setUp()
        self.store = import_owner().Store()
        self.path = self.base / "receipt.json"
        self.store.atomic_write(self.path, b"receipt")

    def test_bounded_private_read_checks_open_file_identity(self):
        before = self.path.stat()
        identity = (before.st_dev, before.st_ino)
        self.assertEqual(self.store.read_bounded(self.path, max_bytes=7, private=True,
                                                 expected_identity=identity), b"receipt")
        self.store.atomic_write(self.path, b"new")
        with self.assertRaises(OSError) as error:
            self.store.read_bounded(self.path, max_bytes=7, private=True, expected_identity=identity)
        self.assertEqual(error.exception.errno, errno.ESTALE)

    def test_private_mode_refuses_other_permissions_and_preserves_old_readers(self):
        self.path.chmod(0o644)
        self.assertEqual(self.store.read(self.path), b"receipt")
        with self.assertRaises(OSError):
            self.store.read_bounded(self.path, max_bytes=7, private=True)

    def test_private_acl_is_checked_on_the_descriptor(self):
        getxattr = os.getxattr

        def acl(subject, name, **kwargs):
            if isinstance(subject, int) and name == "system.posix_acl_access":
                return b"extended ACL"
            return getxattr(subject, name, **kwargs)

        with patch.object(os, "getxattr", side_effect=acl):
            with self.assertRaises(OSError):
                self.store.read_bounded(self.path, max_bytes=7, private=True)

    def test_size_bound_remains_active_for_private_reads(self):
        with self.assertRaises(OSError) as error:
            self.store.read_bounded(self.path, max_bytes=6, private=True)
        self.assertEqual(error.exception.errno, errno.EFBIG)


class LegacyReceipt(Base):
    def test_unsafe_send_checks_same_uuid_without_resubmitting(self):
        import telegram_owner_cli as cli

        root = self.env.root("a")
        request = send_request()
        rid = request["request_id"]
        args = SimpleNamespace(timeout=0)
        route = SimpleNamespace(account_root=lambda account: root, registry=None, store=None)
        refusal = cli.client._reply(request, "UNSAFE_PATH")
        sent = terminal(rid, request)
        scheduled = terminal(rid, request, state="scheduled", code="SCHEDULED")
        queued = terminal(rid, request, state="queued", code="QUEUED", exit_code=4)
        sending = terminal(rid, request, state="sending", code="SENDING")
        waiting = cli.client._wait_timeout(request)
        for receipt, expected in ((sent, sent), (scheduled, scheduled),
                                  (queued, cli.client._queued(request, queued)),
                                  (sending, cli.client._wait_timeout(request, sending)),
                                  (dict(sent, request_hash="0" * 64), refusal),
                                  (waiting, waiting),
                                  (cli.client._reply({"request_id": rid}, "NOT_FOUND"), refusal)):
            with self.subTest(receipt=receipt["code"]):
                with patch.object(cli.client, "submit", return_value=refusal) as submit:
                    with patch.object(cli.client, "status", return_value=receipt) as status:
                        with patch("sys.stderr", new_callable=io.StringIO):
                            self.assertEqual(cli.execute(route, request, args), expected)
                submit.assert_called_once()
                status.assert_called_once()
                self.assertEqual(status.call_args.args, (root, rid))

    def test_explicit_uuid_package_disappears_before_cli_dedupe(self):
        import telegram_owner_cli as cli

        root = self.env.root("a")
        request = send_request()
        rid = request["request_id"]
        package = write_package(root, request)
        store = import_owner().Store()
        args = SimpleNamespace(timeout=0, request_id=rid)
        route = SimpleNamespace(account_root=lambda account: root, registry=None, store=store)
        read = store.read_bounded

        def remove_then_read(path, **kwargs):
            if path == package / "request.json":
                store.remove(package)
            return read(path, **kwargs)

        with patch.object(store, "read_bounded", side_effect=remove_then_read):
            with patch.object(cli.client, "submit") as submit:
                reply = cli.execute(route, request, args)
        submit.assert_not_called()
        self.assertEqual((reply["request_id"], reply["code"], reply["exit_code"]),
                         (rid, "WAIT_TIMEOUT", 4))

    def test_explicit_uuid_package_disappears_after_cli_validates_it(self):
        import telegram_owner_cli as cli

        root = self.env.root("a")
        request = send_request()
        rid = request["request_id"]
        package = write_package(root, request)
        store = import_owner().Store()
        args = SimpleNamespace(timeout=0, request_id=rid)
        route = SimpleNamespace(account_root=lambda account: root, registry=None, store=store)
        read_package = cli.client._read_package

        def read_then_remove(*args):
            result = read_package(*args)
            store.remove(package)
            return result

        with patch.object(cli.client, "_read_package", side_effect=read_then_remove):
            with patch.object(cli.client, "submit") as submit:
                reply = cli.execute(route, request, args)
        submit.assert_not_called()
        self.assertEqual((reply["request_id"], reply["code"], reply["exit_code"]),
                         (rid, "WAIT_TIMEOUT", 4))


class IndependentReceipt(Base):
    def setUp(self):
        super().setUp()
        self.client = import_client()
        self.store = import_owner().Store()
        self.root = self.env.root("a")
        self.clock = FakeClock()
        self.request = send_request()
        self.rid = self.request["request_id"]
        self.path = self.root / "status" / f"{self.rid}.json"
        write_heartbeat(self.root, now=self.clock.utc())

    def submit(self):
        return self.client.submit(self.root, self.request, clock=self.clock,
                                  timeout=0.25, store=self.store)

    def uncertain(self, reply):
        self.assertEqual(reply["request_id"], self.rid)
        self.assertEqual((reply["code"], reply["exit_code"]), ("WAIT_TIMEOUT", 4))

    def test_existing_package_json_becomes_unreadable(self):
        package = write_package(self.root, self.request)
        read = self.store.read_bounded

        def malformed(path, **kwargs):
            if path == package / "request.json":
                path.write_bytes(b"{")
            return read(path, **kwargs)

        with patch.object(self.store, "publish", wraps=self.store.publish) as publication:
            with patch.object(self.store, "read_bounded", side_effect=malformed):
                reply = self.submit()
        publication.assert_not_called()
        self.uncertain(reply)

    def test_existing_package_and_receipt_missing_hash(self):
        write_package(self.root, self.request)
        receipt = terminal(self.rid, self.request)
        del receipt["request_hash"]
        self.store.atomic_write(self.path, self.client._json(receipt))
        with patch.object(self.store, "publish", wraps=self.store.publish) as publication:
            reply = self.submit()
        publication.assert_not_called()
        self.uncertain(reply)

    def test_publish_succeeds_then_probe_is_unreadable(self):
        publish, inspect = self.store.publish, self.store.inspect
        published = False

        def publish_fault(source, dest):
            nonlocal published
            publish(source, dest)
            published = True
            raise OSError(errno.EIO, "synthetic fsync failure after rename")

        def inspect_fault(path):
            if published and path.parent == self.root / "tmp":
                raise PermissionError(errno.EACCES, "synthetic failed publication probe")
            return inspect(path)

        with patch.object(self.store, "publish", side_effect=publish_fault) as publication:
            with patch.object(self.store, "inspect", side_effect=inspect_fault):
                reply = self.submit()
        publication.assert_called_once()
        self.assertTrue((self.root / "outbox" / self.rid / "request.json").exists())
        self.uncertain(reply)

    def test_cli_existing_package_malformed_json(self):
        import telegram_owner_cli as cli
        package = write_package(self.root, self.request)
        read = self.store.read_bounded

        def malformed(path, **kwargs):
            if path == package / "request.json":
                path.write_bytes(b"{")
            return read(path, **kwargs)

        args = SimpleNamespace(timeout=0.25, request_id=self.rid)
        route = SimpleNamespace(account_root=lambda _: self.root, registry=None, store=self.store)
        with patch.object(cli.client, "submit") as submit:
            with patch.object(self.store, "read_bounded", side_effect=malformed):
                with patch("sys.stderr", new_callable=io.StringIO):
                    try:
                        reply = cli.execute(route, self.request, args)
                    except (OSError, ValueError, TypeError, KeyError, self.client._Error) as error:
                        self.fail(f"accepted CLI request raised {type(error).__name__}: {error}")
        submit.assert_not_called()
        self.uncertain(reply)

    def test_no_receipt_wait_deadline_and_one_publication(self):
        with patch.object(self.store, "publish", wraps=self.store.publish) as publication:
            start = self.clock.monotonic()
            reply = self.submit()
        publication.assert_called_once()
        self.assertLessEqual(self.clock.monotonic() - start, 0.250001)
        self.uncertain(reply)

    def test_pre_acceptance_malformed_request_is_refused(self):
        self.request["schema_version"] = 999
        with patch.object(self.store, "publish", wraps=self.store.publish) as publication:
            reply = self.submit()
        publication.assert_not_called()
        self.assertEqual((reply["code"], reply["exit_code"]), ("INVALID_REQUEST", 2))

    def test_existing_conflicting_hash_is_refused(self):
        receipt = terminal(self.rid, self.request)
        receipt["request_hash"] = "0" * 64
        self.store.atomic_write(self.path, self.client._json(receipt))
        with patch.object(self.store, "publish", wraps=self.store.publish) as publication:
            reply = self.submit()
        publication.assert_not_called()
        self.assertEqual((reply["code"], reply["exit_code"]), ("REQUEST_ID_CONFLICT", 2))


class OpenedFileChecks(Base):
    def test_mode_is_checked_after_open_and_legacy_reader_keeps_working(self):
        store = import_owner().Store()
        path = self.base / "receipt.json"
        store.atomic_write(path, b"ok")
        original_open = os.open

        def open_after_mode_change(name, flags, *args, **kwargs):
            if name == path.name:
                path.chmod(0o644)
            return original_open(name, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=open_after_mode_change):
            with self.assertRaises(PermissionError):
                store.read_bounded(path, max_bytes=8, private=True)
        self.assertEqual(store.read_bounded(path, max_bytes=8), b"ok")

    def test_identity_option_alone_checks_descriptor(self):
        store = import_owner().Store()
        path = self.base / "receipt.json"
        store.atomic_write(path, b"ok")
        st = path.stat()
        store.atomic_write(path, b"new")
        with self.assertRaises(OSError) as error:
            store.read_bounded(path, max_bytes=8, expected_identity=(st.st_dev, st.st_ino))
        self.assertEqual(error.exception.errno, errno.ESTALE)

if __name__ == "__main__":
    unittest.main(verbosity=2)
