"""Public CLI probes: review input, evidence binding and merge identity."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/action-check.py'


class ReviewPacket(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.root), LC_ALL='C.UTF-8')
        self.git('init', '-q', '-b', 'main')
        self.base = self.commit('app.txt', 'v1')
        self.red = self.commit('tests.txt', 'expected')
        self.head = self.commit('app.txt', 'v2')
        self.packet = self.root / 'packet.json'
        self.roles = dict(authors=['builder', 'tester'], reviewer='reviewer', route_ready=True)
        self.args = ['--repo', self.repo, '--repo-id', 'app', '--base', self.base,
                     '--head', self.head, '--baseline', self.red]
        self.data = dict(self.roles, repo_id='app', paths=['tests.txt', 'app.txt'],
                         diff_sha256=self.diff(self.base), evidence=[
                             dict(role='baseline', revision=self.red, digest='1' * 64),
                             dict(role='candidate', revision=self.head, digest='2' * 64)])

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.repo, '-c', 'user.name=fixture',
                                        '-c', 'user.email=t@example.invalid', *args], env=self.env)

    def commit(self, path, value):
        (self.repo / path).write_text(value)
        self.git('add', '--', path)
        self.git('commit', '-qm', 'change')
        return self.git('rev-parse', 'HEAD').decode().strip()

    def diff(self, start):
        patch = self.git('-c', 'core.quotePath=true', 'diff', '--no-color', '--binary',
                         '--full-index', '--no-ext-diff', '--no-textconv', '--no-renames',
                         '--ignore-submodules=none', start, self.head, '--')
        return hashlib.sha256(patch).hexdigest()

    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', SCRIPT, *args], env=self.env,
                              cwd=self.root, capture_output=True, timeout=30)

    def pre(self, obj, args=(), expected=2):
        self.packet.write_text(json.dumps(obj))
        result = self.cli('review-preflight', '--packet', self.packet, *args)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertEqual(result.stdout, b'')
        else:
            self.assertEqual(json.loads(result.stdout), {'ready': True})
        return result

    def test_roles_before_red(self):
        self.pre(self.roles, expected=0)
        for override in [dict(reviewer='TESTER'), dict(reviewer='unknown'), dict(route_ready=1),
                         dict(authors=[]), dict(route_ready=False), dict(authors=['unknown'])]:
            self.pre(dict(self.roles, **override))
        self.assertFalse((self.root / '.local').exists())

    def test_actual_packet(self):
        self.pre(self.data, self.args, 0)
        self.pre(self.data, self.args + ['--head', self.head])
        self.pre(dict(self.data, diff_sha256='0' * 64), self.args)
        self.pre(dict(self.data, repo_id='other'), self.args)
        self.pre(dict(self.data, paths=['app.txt', '../private']), self.args)
        result = self.pre(dict(self.data, paths=['app.txt', 'extra']), self.args)
        self.assertEqual(json.loads(result.stderr), {'missing': ['tests.txt'], 'extra': ['extra']})
        old, new = self.data['evidence']
        for ev in [[old], [old, old], [old, dict(new, revision=self.red)],
                   [old, dict(new, digest='invalid')], [new, dict(old, revision=self.head)]]:
            self.pre(dict(self.data, evidence=ev), self.args)
        self.assertFalse((self.root / '.local').exists())

    def test_delta(self):
        args = self.args + ['--previous-snapshot', 'f' * 64]
        data = dict(self.data, paths=['app.txt'], diff_sha256=self.diff(self.red))
        self.pre(data, args)
        prev = dict(snapshot_id='f' * 64, head=self.red, coverage_ref='receipt-old')
        self.pre(dict(data, previous=prev), args, 0)
        for change in [dict(head=self.base), dict(snapshot_id='c' * 64), dict(coverage_ref='')]:
            self.pre(dict(data, previous=dict(prev, **change)), args)

    def test_merge_identity(self):
        self.git('checkout', '-qb', 'side', self.base)
        pr = self.commit('side.txt', 'feature')
        self.git('checkout', '-q', 'main')
        self.git('-c', 'user.name=fixture', '-c', 'user.email=t@example.invalid',
                 'merge', '--no-ff', '-qm', 'merge', 'side')
        merge = self.git('rev-parse', 'HEAD').decode().strip()
        tree = self.git('rev-parse', 'HEAD^{tree}').decode().strip()
        common = ['release', '--repo', self.repo, '--tested', merge, '--reviewed', merge,
                  '--review-receipt', self.packet]
        def probe(base, paths, flags, expected):
            self.packet.write_text(json.dumps(dict(schema_version=1, base=base, head=merge,
                authors=['builder'], reviewer='reviewer', verdict='PASS', paths=paths)))
            result = self.cli(*common, '--base', base, *flags)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertEqual(result.stdout, b'' if expected else (merge + '\n').encode())
        pair = ['--pr-head', pr, '--integration-tree', tree]
        probe(self.head, ['side.txt'], pair, 0)
        for flags in [pair[:2], pair[2:], pair[:3]+[self.head], ['--pr-head', self.base]+pair[2:]]:
            probe(self.head, ['side.txt'], flags, 2)
        probe(self.base, ['app.txt','tests.txt','side.txt'], pair, 2)
        probe(self.head, ['side.txt'], [], 0)


if __name__ == '__main__':
    unittest.main()
