"""Independent folder-read criteria against the public owner and spool."""
import hashlib
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
import uuid

from test_telegram_session_owner_fakes import Base, FakeClock, FakeStore, FakeTelegram, read_status, run, write_package

SINCE = 1767225600
FOLDER = 'digest-main'
TITLE = 'Digest Folder'


def post(mid, when=SINCE + 10, text='synthetic', views=None):
    return {'id': mid, 'published_at': when, 'text': text, 'views': views}


class FolderPort(FakeTelegram):
    def __init__(self):
        super().__init__('a')
        self.channels = [{'id': 1002, 'title': 'Quiet', 'username': None},
                         {'id': 1001, 'title': 'Alpha', 'username': 'alpha_news'}]
        self.rows = {1002: [], 1001: [post(10, text='synthetic-7f3', views=5)]}
        self.error_peer = None
        self.available_title = TITLE

    async def folder_channels(self, title):
        self._log('folder_channels', title)
        if title != self.available_title:
            return None
        return self.channels

    async def folder_messages(self, peer, *, cursor, since, limit):
        self._log('folder_messages', peer, cursor, since, limit)
        if peer == self.error_peer:
            raise RuntimeError('synthetic fault')
        return [row for row in self.rows[peer] if row['id'] > cursor][:limit]


class Interrupted(BaseException):
    pass


class FolderRead(Base):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.store = FakeStore()
        self.port = FolderPort()
        self.root = self.env.root('a')
        self.owner = self.env.make_owner(tg=self.port, clock=self.clock, store=self.store,
                                         folders={FOLDER: TITLE})
        self.assertEqual(run(self.owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(self.owner.close()))

    def envelope(self, **fields):
        now = self.clock.utc()
        return {**dict(schema_version=1, operation='read_folder', request_id=str(uuid.uuid4()),
                       created_at=now, expires_at=now+600, account='a', folder_id=FOLDER,
                       since=SINCE, cursors={}), **fields}

    def request(self, q):
        write_package(self.root, q)
        for _ in range(12):
            run(self.owner.step())
            receipt = read_status(self.root, q['request_id']) or {}
            if receipt.get('state') in ('refreshed','rejected'):
                return receipt
        self.fail('request did not finish in the bounded fixture')

    def result(self, **fields):
        q = self.envelope(**fields)
        status = self.request(q)
        self.assertEqual((status['state'], status['code'], status['exit_code']), ('refreshed','FOLDER_READ',0))
        answer = status['result']
        p = Path(answer['path'])
        self.assertEqual(p.parent.parent, self.root/'outbox'/q['request_id'])
        content = p.read_bytes()
        self.assertEqual((answer['folder_id'], answer['size'], answer['sha256']),
                         (FOLDER, len(content), hashlib.sha256(content).hexdigest()))
        return q, status, json.loads(content)

    def test_known_file_has_text_and_receipt_has_only_metadata(self):
        _, receipt, body = self.result(cursors={'id1002':40})
        self.assertEqual(set(body),{'schema_version','folder_id','channels'})
        self.assertEqual((body['schema_version'],body['folder_id']),(1,FOLDER))
        quiet, active = body['channels']
        self.assertEqual(quiet,{'label':'id1002','title':'Quiet','username':None,'cursor':40,'posts':[]})
        self.assertEqual(active['posts'],[{'id':10,'published_at':SINCE+10,'views':5,'text':'synthetic-7f3',
                                          'link':'https://t.me/alpha_news/10'}])
        self.assertNotIn('synthetic-7f3',json.dumps(receipt))
        self.assertEqual(self.port.names().count('connect'),1)
        self.assertNotIn('download_media',self.port.names())

    def test_first_window_is_inclusive_and_cursor_counts_an_older_post(self):
        self.port.rows[1002] = [post(108,SINCE-1),post(107,SINCE-2)]
        self.port.rows[1001] = [post(110,SINCE+1),post(109,SINCE),post(108,SINCE-1)]
        _, _, body = self.result()
        quiet, active = body['channels']
        self.assertEqual((quiet['cursor'],quiet['posts']),(108,[]))
        self.assertEqual((active['cursor'],[p['id'] for p in active['posts']]),(110,[109,110]))

    def test_existing_cursor_takes_priority_over_dates(self):
        self.port.rows[1001] = [post(i,SINCE-200) for i in range(108,103,-1)]
        _, _, body = self.result(cursors={'alpha_news':105})
        self.assertEqual([x['id'] for x in body['channels'][1]['posts']],[106,107,108])
        self.assertIn(('folder_messages',1001,105,SINCE,60),self.port.calls)

    def test_limit_empty_posts_and_legacy_truncation(self):
        self.port.rows[1001] = [post(75,text='   '),post(74,text='a'*690+' '*10+'b')] + [post(i) for i in range(73,0,-1)]
        _, _, body = self.result()
        channel = body['channels'][1]
        self.assertEqual(channel['cursor'],75)
        self.assertEqual([p['id'] for p in channel['posts']],list(range(16,75)))
        self.assertEqual(channel['posts'][-1]['text'],'a'*690+' […]')
        self.assertIn(('folder_messages',1001,0,SINCE,60),self.port.calls)

    def test_second_channel_failure_does_not_publish_partial_file(self):
        self.port.error_peer=1001
        q=self.envelope()
        status=self.request(q)
        self.assertEqual((status['state'],status['code']),('rejected','FOLDER_READ_FAILED'))
        self.assertFalse((self.root/'outbox'/q['request_id']/'folder-output').exists())
        self.assertIn(('folder_messages',1002,0,SINCE,60),self.port.calls)

    def test_distinct_chats_each_get_a_turn_without_starving_folder(self):
        from test_telegram_session_owner_fakes import send_request

        folder = self.envelope()
        write_package(self.root, folder)
        run(self.owner.step())
        sends = [send_request(now=self.clock.utc(), peer=peer) for peer in (200, 201)]
        for request in sends:
            write_package(self.root, request)

        run(self.owner.step())
        self.assertEqual(len(self.port.sends()), 1)
        self.assertEqual(read_status(self.root, folder["request_id"])["code"], "QUEUED")
        run(self.owner.step())
        self.assertEqual(read_status(self.root, folder["request_id"])["code"], "FOLDER_READ")
        self.assertEqual(len(self.port.sends()), 1)
        run(self.owner.step())
        self.assertEqual(len(self.port.sends()), 2)

    def test_unreadable_envelope_does_not_block_preferred_send(self):
        import os
        from unittest.mock import patch
        from test_telegram_session_owner_fakes import send_request

        folder = self.envelope()
        first = write_package(self.root, folder) / "request.json"
        os.utime(first, (100, 100))
        run(self.owner.step())

        broken = write_package(self.root, self.envelope()) / "request.json"
        os.utime(broken, (101, 101))
        send = send_request(now=self.clock.utc())
        latest = write_package(self.root, send) / "request.json"
        os.utime(latest, (102, 102))
        original = self.store.read
        faults = []

        def read(path):
            if Path(path) == broken:
                faults.append(path)
                raise RecursionError("synthetic decoder failure")
            return original(path)

        with patch.object(self.store, "read", side_effect=read):
            run(self.owner.step())
        self.assertEqual(len(faults), 1)
        self.assertEqual(len(self.port.sends()), 1)
        self.assertEqual(read_status(self.root, send["request_id"])["code"], "SENT")
        self.assertEqual(read_status(self.root, folder["request_id"])["code"], "QUEUED")

    def test_expired_send_between_channels_does_not_call_telegram(self):
        from test_telegram_session_owner_fakes import send_request

        folder = self.envelope()
        write_package(self.root, folder)
        run(self.owner.step())
        self.assertEqual(read_status(self.root, folder["request_id"])["code"], "QUEUED")

        expired = send_request(now=self.clock.utc(), expires_at=self.clock.utc() + 1)
        write_package(self.root, expired)
        self.clock.advance(1)
        run(self.owner.step())
        self.assertEqual(read_status(self.root, expired["request_id"])["code"], "REQUEST_EXPIRED")
        self.assertEqual(read_status(self.root, folder["request_id"])["code"], "QUEUED")
        self.assertEqual(self.port.sends(), [])

        run(self.owner.step())
        self.assertEqual(read_status(self.root, folder["request_id"])["code"], "FOLDER_READ")

    def test_unknown_folder_is_refused_before_network(self):
        status=self.request(self.envelope(folder_id='digest-other'))
        self.assertEqual((status['state'],status['code']),('rejected','FOLDER_NOT_REGISTERED'))
        self.assertNotIn('folder_channels',self.port.names())

    def test_offer_rejects_malformed_folder_and_extra_path(self):
        for fields in ({'folder_id':'../other'},{'since':True},{'cursors':{'alpha_news':-1}},
                       {'path':'/unapproved'},{'folder_id':'Digest Folder'}):
            with self.subTest(fields=fields):
                self.assertEqual(self.request(self.envelope(**fields))['code'],'INVALID_REQUEST')
        self.assertNotIn('folder_channels',self.port.names())

    def test_completed_uuid_reuses_file_and_rejects_changed_cursor(self):
        import telegram_owner_client as client

        q, original, _ = self.result()
        original_calls = self.port.names()[:]
        replay = client.submit(self.root, q, clock=self.clock, store=self.store)
        changed = client.submit(self.root, {**q, 'cursors':{'alpha_news':12}}, clock=self.clock, store=self.store)
        self.assertEqual(replay,original)
        self.assertEqual(changed['code'],'REQUEST_ID_CONFLICT')
        self.assertEqual(self.port.names(),original_calls)

    def test_recovery_after_file_publish_before_terminal_status(self):
        q = self.envelope()
        rid = q['request_id']
        write_package(self.root,q)
        run(self.owner.step())
        self.assertEqual(read_status(self.root,rid)['code'],'QUEUED')
        self.store.fail_on[('atomic_write',f'status/{rid}.json')] = ('before',Interrupted())
        with self.assertRaises(Interrupted):
            run(self.owner.step())
        completed = self.root/'outbox'/rid/'folder-output'/'body.json'
        self.assertTrue(completed.is_file())
        before = self.port.names().count('folder_messages')
        run(self.owner.close())
        self.owner = self.env.make_owner(tg=self.port, clock=self.clock, store=self.store, folders={FOLDER:TITLE})
        self.assertEqual(run(self.owner.start())['code'],'READY')
        run(self.owner.step())
        receipt = read_status(self.root,rid)
        self.assertEqual(receipt['code'],'FOLDER_READ')
        self.assertEqual(self.port.names().count('folder_messages'),before)
        self.assertEqual(receipt['result']['sha256'],hashlib.sha256(completed.read_bytes()).hexdigest())

    def test_exact_folder_title_and_missing_folder(self):
        self.port.available_title = 'digest folder'
        first=self.request(self.envelope())
        self.assertEqual(first['code'],'FOLDER_NOT_FOUND')
        self.assertIn(('folder_channels',TITLE),self.port.calls)
        self.assertNotIn('folder_messages',self.port.names())


class SyntheticFlood(Exception):
    pass


class SyntheticChannel(SimpleNamespace):
    pass


class SyntheticInputChannel(SimpleNamespace):
    pass


class SyntheticForbiddenChannel(SimpleNamespace):
    pass


class FolderAdapter(Base):
    def test_adapter_resolves_order_and_reads_only_until_since(self):
        self.env.make_owner()
        from telegram_owner_telethon import Telegram

        class Native:
            def __init__(self):
                self.read = []
                self.args = []
                self.channels = {
                    7:SyntheticChannel(id=7,title='Seven',username='seven',broadcast=True),
                    8:SyntheticChannel(id=8,title='Group',username=None,broadcast=False),
                    9:SyntheticChannel(id=9,title='Nine',username=None,broadcast=True),
                    10:SyntheticChannel(id=10,title='Other',username=None,broadcast=True),
                }

            async def __call__(self, request):
                return SimpleNamespace(filters=[
                    SimpleNamespace(title='digest folder',include_peers=[SyntheticInputChannel(channel_id=10)]),
                    SimpleNamespace(title=SimpleNamespace(text=TITLE),include_peers=[
                        SyntheticInputChannel(channel_id=i) for i in (9,8,7)]),
                ])

            async def get_entity(self, peers):
                return [self.channels[peer.channel_id] for peer in peers]

            async def iter_messages(self, entity, **kw):
                self.args.append((entity.id,kw))
                for mid,stamp in ((10,SINCE+1),(9,SINCE),(8,SINCE-1),(7,SINCE-2)):
                    self.read.append(mid)
                    yield SimpleNamespace(id=mid,date=datetime.fromtimestamp(stamp,timezone.utc),text='post',views=4)

        port=Telegram.__new__(Telegram)
        port.client=Native()
        port.functions=SimpleNamespace(messages=SimpleNamespace(GetDialogFiltersRequest=object))
        port.types=SimpleNamespace(Channel=SyntheticChannel, ChannelForbidden=SyntheticForbiddenChannel,
                                   InputPeerChannel=SyntheticInputChannel,
                                   InputPeerChannelFromMessage=SyntheticInputChannel)
        port.errors=SimpleNamespace(FloodWaitError=SyntheticFlood)
        port._entities={}
        port._dialogs={}
        port.account='a'
        folder=run(port.folder_channels(TITLE))
        self.assertEqual([x['id'] for x in folder],[9,7])
        body=run(port.folder_messages(7,cursor=0,since=SINCE,limit=60))
        self.assertEqual([x['id'] for x in body],[10,9,8])
        self.assertEqual(port.client.read,[10,9,8])
        self.assertEqual(port.client.args,[(7,{'limit':60})])

    def test_batch_forbidden_keeps_registered_scope(self):
        from test_telegram_owner_folder_batch import Channel, ChannelForbidden, FakeClient, InputPeerChannel
        from test_telegram_owner_folder_batch import folder, run as read_folder

        peers = [InputPeerChannel(9), InputPeerChannel(7)]
        allowed = Channel(7, True, 'Allowed', 'allowed')
        valid = FakeClient([folder(TITLE, peers)], reply=lambda _: [ChannelForbidden(id=9), allowed])
        self.assertEqual([x['id'] for x in read_folder(valid, TITLE)], [7])
        foreign = FakeClient([folder(TITLE, peers)], reply=lambda _: [ChannelForbidden(id=99), allowed])
        with self.assertRaisesRegex(ValueError, 'FOLDER_CHANNEL_SCOPE_MISMATCH'):
            read_folder(foreign, TITLE)

    def test_bad_batch_response_uses_scope_error(self):
        from test_telegram_owner_folder_batch import Channel, FakeClient, InputPeerChannel
        from test_telegram_owner_folder_batch import folder, run as read_folder

        peer = InputPeerChannel(9)
        result = Channel(9, True, 'Allowed', 'allowed')
        for label, reply in [('none', None), ('single', result), ('short', []), ('extra', [result, result])]:
            with self.subTest(label=label):
                client = FakeClient([folder(TITLE,[peer])], reply=lambda _, value=reply: value)
                with self.assertRaisesRegex(ValueError, 'FOLDER_CHANNEL_SCOPE_MISMATCH'):
                    read_folder(client, TITLE)


if __name__ == '__main__':
    unittest.main()
