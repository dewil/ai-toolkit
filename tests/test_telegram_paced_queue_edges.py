"""Synthetic controls for consent, recovery admission and terminal receipts."""

import json
from pathlib import Path
from contextlib import ExitStack
import os
import unittest
import uuid

from test_telegram_session_owner_fakes import (
    Base, FakeClock, FakeStore, NOW, import_client, read_status, run,
    send_request, write_file, write_heartbeat, write_package,
)


class PacedQueueEdges(Base):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.client = import_client()
        self.root = self.env.root('a')
        self.store = FakeStore()

    def registered_degraded(self):
        write_heartbeat(self.root, now=NOW, age=25, state='degraded')
        write_file(self.root / 'installation.json', self.env.registry_path.read_bytes())

    def start(self):
        owner = self.env.make_owner('a', clock=self.clock, store=self.store)
        self.assertEqual(run(owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(owner.close()))
        return owner

    def submit(self, request):
        return self.client.submit(self.root, request, clock=self.clock, timeout=0,
                                  store=self.store)

    def test_degraded_dry_run_and_recovery_admission(self):
        self.registered_degraded()
        request = send_request('a', expires_at=None)
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        reply = self.client.dry_run(self.root, request, installation_config=None,
                                    clock=self.clock, store=self.store)
        self.assertEqual(reply['code'], 'LOCAL_CHECK_OK')
        self.assertEqual(self.store.log, [])
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)
        for mode in ('scheduled', 'remind', 'folder'):
            with self.subTest(mode=mode):
                special = send_request('a')
                if mode == 'scheduled':
                    special['schedule'].update(at=NOW + 3607, exact_minute=True)
                elif mode == 'remind':
                    special['schedule'].update(remind=True)
                else:
                    special = {key: special[key] for key in ('schema_version', 'account',
                               'request_id', 'created_at', 'expires_at')}
                    special.update(operation='read_folder', folder_id='default', since=int(NOW), cursors={})
                expected = 'OWNER_UNAVAILABLE' if mode == 'folder' else 'QUEUED'
                reply = self.submit(special)
                self.assertEqual(reply['code'], expected)
                package = self.root / 'outbox' / special['request_id'] / 'request.json'
                self.assertEqual(package.is_file(), mode != 'folder')
        self.assertEqual(len(list((self.root / 'outbox').iterdir())), 2)

    def test_recovery_rejects_protected_attachment_before_copy(self):
        from hashlib import sha256

        self.registered_degraded()
        protected = Path(self.env.accounts['a']['auth_path'])
        data = protected.read_bytes()
        request = send_request('a', expires_at=None, files=[{'source': str(protected),
            'name': 'attachment.json', 'size': len(data), 'sha256': sha256(data).hexdigest()}])
        self.assertEqual(self.submit(request)['code'], 'ATTACHMENT_DENIED')
        self.assertFalse((self.root / 'outbox').exists())
        self.assertFalse((self.root / 'tmp').exists())

    def test_original_uuid_returns_sent_after_pacing(self):
        owner = self.start()
        write_package(self.root, send_request('a', peer=15, text='seed'))
        run(owner.step())
        queued = send_request('a', peer=15, expires_at=None)
        write_package(self.root, queued)
        run(owner.step())
        self.assertEqual(self.submit(queued)['code'], 'QUEUED')
        self.clock.advance(50)
        run(owner.step())
        self.assertEqual(self.submit(queued)['code'], 'SENT')
        self.assertEqual(len(owner.fake.tg.sends()), 2)

    def test_corrupted_deferred_package_does_not_block_another_chat(self):
        owner = self.start()
        write_package(self.root, send_request('a', peer=15, text='seed'))
        run(owner.step())
        queued = send_request('a', peer=15, expires_at=None)
        request_path = write_package(self.root, queued) / 'request.json'
        run(owner.step())
        self.assertEqual(read_status(self.root, queued['request_id'])['code'], 'QUEUED')
        earlier = request_path.stat()
        write_file(request_path, json.dumps(dict(queued, text='changed')))
        os.utime(request_path, ns=(earlier.st_atime_ns, earlier.st_mtime_ns))
        other = send_request('a', peer=16, expires_at=None)
        write_package(self.root, other)
        self.clock.advance(50)
        run(owner.step())
        run(owner.step())
        self.assertEqual(read_status(self.root, queued['request_id'])['code'], 'REQUEST_ID_CONFLICT')
        self.assertEqual(read_status(self.root, other['request_id'])['code'], 'SENT')
        self.assertEqual([call[1]['text'] for call in owner.fake.tg.sends()], ['seed', other['text']])

    def test_deadline_after_sending_marker_prevents_rpc(self):
        owner = self.start()
        request = send_request('a', expires_at=NOW + 5)
        write_package(self.root, request)
        original = self.store.atomic_write

        def write(path, data):
            original(path, data)
            if path.name == request['request_id'] + '.json' and json.loads(data)['state'] == 'sending':
                self.clock.advance(5)

        self.store.atomic_write = write
        run(owner.step())
        self.assertEqual(read_status(self.root, request['request_id'])['code'], 'REQUEST_EXPIRED')
        self.assertEqual(owner.fake.tg.sends(), [])

    def test_stopping_waits_for_an_inflight_publisher(self):
        owner = self.start()
        self.registered_degraded()
        first = send_request('a', expires_at=None)
        self.assertEqual(self.submit(first)['code'], 'QUEUED')
        states = []
        with ExitStack() as held:
            held.enter_context(self.store.lock(self.root / 'quota.lock'))

            def release(iteration):
                if iteration == 25:
                    states.append(json.loads((self.root / 'heartbeat.json').read_bytes())['state'])
                    held.close()

            self.clock.on_sleep = release
            run(owner.close())
        self.assertEqual(states, ['degraded'])
        self.assertEqual(json.loads((self.root / 'heartbeat.json').read_bytes())['state'], 'stopping')
        self.assertEqual(self.client.status(self.root, first['request_id'], clock=self.clock)['code'], 'QUEUED')
        second = send_request('a', rid=str(uuid.uuid4()), expires_at=None)
        self.assertEqual(self.submit(second)['code'], 'OWNER_UNAVAILABLE')
        self.assertFalse((self.root / 'outbox' / second['request_id']).exists())


if __name__ == '__main__':
    unittest.main()
