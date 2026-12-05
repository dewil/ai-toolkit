"""Independent folder-read criteria against the public owner and spool."""
import hashlib
import json
from pathlib import Path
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
        self.assertEqual(list(body),['schema_version','folder_id','channels'])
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

    def test_exact_folder_title_and_missing_folder(self):
        self.port.available_title = 'digest folder'
        first=self.request(self.envelope())
        self.assertEqual(first['code'],'FOLDER_NOT_FOUND')
        self.assertIn(('folder_channels',TITLE),self.port.calls)
        self.assertNotIn('folder_messages',self.port.names())


if __name__ == '__main__':
    unittest.main()
