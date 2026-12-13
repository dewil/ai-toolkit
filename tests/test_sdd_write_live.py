"""Use the real mount namespace and a local stand-in for the Codex process."""
import hashlib
import subprocess
import sys
import unittest

import test_codex_sandbox as sandbox
import test_sdd_write_gate as gate


class LiveGate(sandbox.SandboxFixture):
    def setUp(self):
        super().setUp()
        if not sandbox.BWRAP or subprocess.run([sandbox.BWRAP, "--ro-bind", "/", "/", "true"], capture_output=True).returncode:
            self.skipTest("bubblewrap namespaces unavailable")
        (self.bin / "bwrap").unlink()
        (self.bin / "bwrap").symlink_to(sandbox.BWRAP)

    def test_decision_then_authorized_write(self):
        wt, common = self.worktree()
        source = wt / 'threshold.py'
        source.write_text('def accept(n): return n > 5\n')
        self.git('add', 'threshold.py', root=wt)
        self.git('commit', '-qm', 'threshold', root=wt)
        original = source.read_bytes()
        directory = common / 'ai-toolkit-sdd'
        directory.mkdir(mode=0o700)
        self.executable('codex', """from pathlib import Path
import subprocess
source = Path('threshold.py')
try:
    source.write_text('def accept(n): return n >= 5\\n')
except PermissionError:
    pass
except OSError as error:
    if error.errno != 30:
        raise
shell = subprocess.run(['/bin/sh', '-c', 'echo fail >> threshold.py'], capture_output=True)
print('decision', shell.returncode)
""")
        audit = self.invoke(mode='audit', target=wt)
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertRegex(audit.stdout, r'decision [1-9]')
        (self.base / 'decision.md').write_text(audit.stdout)
        self.assertEqual(source.read_bytes(), original)
        flags = ['-s', 'workspace-write', '-p', 'implement', '-c', 'model=model-a',
                 '-c', 'model_reasoning_effort=low']
        refused = self.invoke(mode='implement', target=wt, args=flags)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertEqual(source.read_bytes(), original)
        # Simulate the independent boundary test and the coordinator's decision.
        test = 'from threshold import accept; assert accept(5)'
        red = subprocess.run([sys.executable, '-B', '-c', test],
                                     cwd=wt, capture_output=True)
        self.assertEqual(red.returncode, 1)
        self.assertIn(b'AssertionError', red.stderr)
        gate.SddPrelaunchTests.setup_att(self, wt, common,
            evidence_sha256=hashlib.sha256(red.stderr).hexdigest())
        for wrong in ([], ['-m', 'model-b'], flags + ['-c', 'model=model-b'],
                      [arg.replace('model-a', 'model-b') for arg in flags]):
            with self.subTest(wrong=wrong):
                rejected = self.invoke(mode='implement', target=wt, args=wrong)
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertEqual(source.read_bytes(), original)
        self.executable('codex', """from pathlib import Path
p = Path('threshold.py')
p.write_bytes(p.read_bytes().replace(b'> 5', b'>= 5'))
""")
        self.git('update-index', '--assume-unchanged', 'threshold.py', root=wt)
        self.assertEqual(self.invoke(mode='implement', target=wt, args=flags, dry=True).returncode, 2)
        self.git('update-index', '--no-assume-unchanged', 'threshold.py', root=wt)
        ignored = wt / 'temporary.py'
        with (common / 'info/exclude').open('a') as exclusions:
            exclusions.write('\ntemporary.py\n')
        ignored.write_text('fixture')
        denied = self.invoke(mode='implement', target=wt, args=flags, dry=True)
        self.assertEqual(denied.returncode, 2, denied.stderr)
        ignored.unlink()
        self.assertEqual(self.invoke(mode='implement', target=wt, args=flags, dry=True).returncode, 0)
        allowed = self.invoke(mode='implement', target=wt, args=flags)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(source.read_bytes(), original.replace(b'> 5', b'>= 5'))
        green = subprocess.run([sys.executable, '-B', '-c', test],
                                       cwd=wt, capture_output=True)
        self.assertEqual(green.returncode, 0, green.stderr)

        self.git('checkout', '--', 'threshold.py', root=wt)
        replay = self.invoke(mode='implement', target=wt, args=flags)
        self.assertEqual(replay.returncode, 2, replay.stderr)
        self.assertEqual(source.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
