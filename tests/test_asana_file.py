"""Blind contract tests for the one-file Asana attachment operation.

Copy this file into tests/ beside ../scripts/asana_file.py, then run with
stdlib unittest. No real service, credential, or network is used.
"""

import base64
import copy
import hashlib
from pathlib import Path
import os
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from asana_file import run


PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAwMCAO+jC1sAAAAASUVORK5CYII="
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class FakeAPI:
    """In-memory API with explicit observation of every write attempt."""

    def __init__(self):
        self.account = "400"
        self.attachments = []
        self.scope_calls = []
        self.files_calls = []
        self.upload_calls = []
        self.scope_error = None
        self.upload_mode = "normal"
        self.after_upload = None
        self.next_gid = 1000

    def scope(self, workspace, project, task):
        self.scope_calls.append((workspace, project, task))
        if self.scope_error is not None:
            raise self.scope_error
        return self.account

    def files(self, task):
        self.files_calls.append(task)
        return copy.deepcopy(self.attachments)

    def upload(self, task, name, data):
        self.upload_calls.append((task, name, data))
        if self.upload_mode == "timeout_without_commit":
            raise TimeoutError("simulated lost upload response")
        gid = str(self.next_gid)
        self.next_gid += 1
        self.attachments.append({"gid": gid, "name": name, "sha256": sha256(data)})
        if self.after_upload is not None:
            self.after_upload(self)
        if self.upload_mode == "timeout_after_commit":
            raise TimeoutError("simulated lost upload response")
        return gid


class AttachmentContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="asana-file-blind-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "report.pdf"
        self.path.write_bytes(PDF)
        self.state = self.root / "state"
        self.api = FakeAPI()
        self.workspace = "100"
        self.project = "200"
        self.task = "300"

    def invoke(self, approval=None, **changes):
        args = {
            "api": self.api,
            "workspace": self.workspace,
            "project": self.project,
            "task": self.task,
            "path": self.path,
            "state": self.state,
        }
        args.update(changes)
        return run(**args, approval=approval)

    def preview(self, **changes):
        result = self.invoke(**changes)
        self.assertIsInstance(result, dict)
        digest = result["digest"]
        self.assertIsInstance(digest, str)
        self.assertTrue(digest)
        self.assertEqual(self.api.upload_calls, [])
        return digest

    def assert_rejected_without_upload(self, approval, **changes):
        before = len(self.api.upload_calls)
        with self.assertRaises(ValueError):
            self.invoke(approval=approval, **changes)
        self.assertEqual(len(self.api.upload_calls), before)

    def invoke_after_lost_response(self, approval):
        """The brief leaves the first unknown-outcome result shape unspecified."""
        try:
            result = self.invoke(approval=approval)
        except (ValueError, TimeoutError):
            return
        self.assertIsInstance(result, dict)

    def test_preview_has_stable_digest_and_does_not_upload(self):
        first = self.preview()
        second = self.preview()
        self.assertEqual(first, second)
        self.assertIn((self.workspace, self.project, self.task), self.api.scope_calls)

    def test_exact_approval_uploads_the_previewed_bytes_and_checks_remote(self):
        digest = self.preview()
        reads_before = len(self.api.files_calls)
        result = self.invoke(approval=digest)
        self.assertIsInstance(result, dict)
        self.assertEqual(self.api.upload_calls, [(self.task, self.path.name, PDF)])
        self.assertGreater(len(self.api.files_calls), reads_before)
        self.assertEqual(self.api.attachments[0]["sha256"], sha256(PDF))

    def test_png_is_supported(self):
        self.path = self.root / "pixel.png"
        self.path.write_bytes(PNG)
        digest = self.preview()
        self.assertIsInstance(self.invoke(approval=digest), dict)
        self.assertEqual(self.api.upload_calls, [(self.task, "pixel.png", PNG)])

    def test_existing_private_state_directory_is_supported(self):
        self.state.mkdir(mode=0o700)
        digest = self.preview()
        self.assertIsInstance(self.invoke(approval=digest), dict)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_wrong_approval_is_rejected(self):
        digest = self.preview()
        self.assert_rejected_without_upload(digest + "-stale")

    def test_changed_file_bytes_invalidate_approval(self):
        digest = self.preview()
        self.path.write_bytes(PDF + b"\n% revised\n")
        self.assert_rejected_without_upload(digest)

    def test_changed_file_name_invalidates_approval(self):
        digest = self.preview()
        renamed = self.root / "other.pdf"
        renamed.write_bytes(PDF)
        self.assert_rejected_without_upload(digest, path=renamed)

    def test_changed_account_invalidates_approval(self):
        digest = self.preview()
        self.api.account = "401"
        self.assert_rejected_without_upload(digest)

    def test_scope_check_failure_prevents_upload(self):
        digest = self.preview()
        self.api.scope_error = ValueError("task is outside verified scope")
        self.assert_rejected_without_upload(digest)

    def test_approval_is_bound_to_each_scope_gid(self):
        for field in ("workspace", "project", "task"):
            with self.subTest(field=field):
                digest = self.preview()
                self.assert_rejected_without_upload(digest, **{field: "999"})

    def test_remote_addition_invalidates_approval(self):
        digest = self.preview()
        self.api.attachments.append({"gid": "901", "name": "unrelated.pdf", "sha256": "a" * 64})
        self.assert_rejected_without_upload(digest)

    def test_remote_deletion_invalidates_approval(self):
        self.api.attachments = [{"gid": "901", "name": "unrelated.pdf", "sha256": "a" * 64}]
        digest = self.preview()
        self.api.attachments.clear()
        self.assert_rejected_without_upload(digest)

    def test_remote_hash_change_invalidates_approval(self):
        self.api.attachments = [{"gid": "901", "name": "unrelated.pdf", "sha256": "a" * 64}]
        digest = self.preview()
        self.api.attachments[0]["sha256"] = "b" * 64
        self.assert_rejected_without_upload(digest)

    def test_same_name_and_hash_attachment_is_not_uploaded_again(self):
        self.api.attachments = [{"gid": "901", "name": self.path.name, "sha256": sha256(PDF)}]
        digest = self.preview()
        self.assertIsInstance(self.invoke(approval=digest), dict)
        self.assertEqual(self.api.upload_calls, [])

    def test_only_matching_name_does_not_count_as_matching_file(self):
        self.api.attachments = [{"gid": "901", "name": self.path.name, "sha256": "a" * 64}]
        digest = self.preview()
        self.assertIsInstance(self.invoke(approval=digest), dict)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_only_matching_hash_does_not_count_as_matching_file(self):
        self.api.attachments = [{"gid": "901", "name": "different.pdf", "sha256": sha256(PDF)}]
        digest = self.preview()
        self.assertIsInstance(self.invoke(approval=digest), dict)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_successful_operation_replay_never_uploads_twice(self):
        digest = self.preview()
        self.assertIsInstance(self.invoke(approval=digest), dict)
        try:
            result = self.invoke(approval=digest)
        except ValueError:
            pass  # Consumed approval may be rejected or verified idempotently.
        else:
            self.assertIsInstance(result, dict)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_lost_response_without_remote_match_never_resends(self):
        digest = self.preview()
        self.api.upload_mode = "timeout_without_commit"
        self.invoke_after_lost_response(digest)
        self.assertEqual(len(self.api.upload_calls), 1)
        self.api.upload_mode = "normal"
        self.invoke_after_lost_response(digest)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_lost_response_with_remote_match_is_only_verified(self):
        digest = self.preview()
        self.api.upload_mode = "timeout_after_commit"
        self.invoke_after_lost_response(digest)
        self.assertEqual(len(self.api.upload_calls), 1)
        self.assertEqual(len(self.api.attachments), 1)
        self.api.upload_mode = "normal"
        self.assertIsInstance(self.invoke(approval=digest), dict)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_new_preview_cannot_authorize_resend_of_unknown_upload(self):
        digest = self.preview()
        self.api.upload_mode = "timeout_without_commit"
        self.invoke_after_lost_response(digest)
        self.assertEqual(len(self.api.upload_calls), 1)
        self.api.upload_mode = "normal"
        try:
            fresh = self.invoke()
        except ValueError:
            pass
        else:
            self.assertIsInstance(fresh, dict)
            self.invoke_after_lost_response(fresh["digest"])
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_upload_must_be_verified_against_remote_hash(self):
        digest = self.preview()
        self.api.after_upload = lambda api: api.attachments[0].update(sha256="f" * 64)
        with self.assertRaises(ValueError):
            self.invoke(approval=digest)
        self.assertEqual(len(self.api.upload_calls), 1)

    def test_unsupported_extension_is_rejected_without_upload(self):
        other = self.root / "report.txt"
        other.write_bytes(b"not an allowed attachment")
        self.assert_rejected_without_upload(None, path=other)

    def test_directory_cannot_be_used_as_the_single_file(self):
        self.assert_rejected_without_upload(None, path=self.root)

    def test_non_numeric_scope_gids_are_rejected_without_upload(self):
        for field in ("workspace", "project", "task"):
            for invalid in ("", "not-a-gid", "123x", 123):
                with self.subTest(field=field, invalid=invalid):
                    self.assert_rejected_without_upload(None, **{field: invalid})

    @unittest.skipUnless(os.name == "posix", "private POSIX directory modes")
    def test_non_private_existing_state_is_rejected(self):
        self.state.mkdir(mode=0o700)
        self.state.chmod(0o777)
        self.assert_rejected_without_upload(None)


class DownloadTests(unittest.TestCase):
    def test_signed_download_host_and_no_token(self):
        import io
        import ssl
        from unittest.mock import Mock
        from asana_file import Asana
        for host, allowed in [('asanausercontent.com', True),
                              ('cdn.asanausercontent.com', True),
                              ('asanausercontent.com.invalid', False),
                              ('invalid@asanausercontent.com', False)]:
            with self.subTest(host=host):
                api = Asana("synthetic", ssl.create_default_context())
                item = dict(gid="123", name="check.pdf")
                api.request = Mock(side_effect=[
                    [item], dict(item, parent={"gid": "456"}, host="asana",
                                 download_url="https://" + host + "/sample")])
                api.opener = Mock()
                api.opener.open.return_value = io.BytesIO(PDF)
                if allowed:
                    self.assertEqual(api.files("456")[0]["sha256"], sha256(PDF))
                    req = api.opener.open.call_args.args[0]
                    self.assertFalse(req.has_header("Authorization"))
                else:
                    with self.assertRaises(ValueError):
                        api.files("456")
                    api.opener.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
