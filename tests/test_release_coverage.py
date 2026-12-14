import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "action-check.py"


class ReleaseCoverage(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = os.path.realpath(td.name)
        self.home = os.path.join(self.tmp, "home")
        self.rcdir = os.path.join(self.tmp, "rc")
        os.mkdir(self.home)
        os.mkdir(self.rcdir)
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": self.home,
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "LC_ALL": "C.UTF-8"}
        self.n = 0
        self.repo = self.mkrepo("repo", {"a.txt": "1"})
        self.base = self.git(self.repo, "rev-parse", "HEAD")
        self.commit(self.repo, {"tests/test_x.py": "x"})
        self.head = self.git(self.repo, "rev-parse", "HEAD")

    def git(self, repo, *a):
        return subprocess.run(["git", "-C", repo, *a], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, repo, files):
        for name, body in files.items():
            p = os.path.join(repo, name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            Path(p).write_text(body)
        self.git(repo, "add", "-A")
        self.git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "-q", "-m", "m")

    def mkrepo(self, name, files):
        repo = os.path.join(self.tmp, name)
        os.mkdir(repo)
        self.git(repo, "init", "-q", "-b", "main")
        self.commit(repo, files)
        return repo

    def rc(self, raw=None, **over):
        d = {"schema_version": 1, "base": self.base, "head": self.head, "verdict": "PASS",
             "authors": ["model-a", "Model-T"], "reviewer": "model-r",
             "paths": ["tests/test_x.py"]}
        d.update(over)
        self.n += 1
        p = os.path.join(self.rcdir, "r%d.json" % self.n)
        Path(p).write_bytes(json.dumps(d).encode() if raw is None else raw)
        return p

    def cli(self, **kw):
        o = {"repo": self.repo, "tested": self.head, "reviewed": self.head,
             "base": self.base}
        o["review_receipt"] = kw.pop("review_receipt") if "review_receipt" in kw else self.rc()
        o.update(kw)
        args = [x for k, v in o.items() if v is not None
                for x in ("--" + k.replace("_", "-"), v)]
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "release", *args],
                              env=self.env, capture_output=True, text=True, timeout=30)

    def ok(self, r, head=None):
        self.assertEqual((r.returncode, r.stdout, ), (0, (head or self.head) + "\n"), r.stderr)

    def bad(self, r):
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")

    # --- baseline RED: legacy two-SHA command, test-only change, clean tree
    def test_legacy_two_sha_without_report_rc2_on_clean_tree(self):
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.repo, "diff", "--name-only", "HEAD~1", "HEAD"),
                         "tests/test_x.py")
        r = subprocess.run([sys.executable, "-I", str(SCRIPT), "release", "--repo", self.repo,
                            "--tested", self.head, "--reviewed", self.head],
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.bad(r)

    # --- positive controls
    def test_ordinary_pass(self):
        self.ok(self.cli())

    def test_root_pass_any_path_order_and_odd_names(self):
        root = self.mkrepo("root", {"a.txt": "1", "b/c d.txt": "2", "e\nf.txt": "3"})
        h = self.git(root, "rev-parse", "HEAD")
        paths = ["e\nf.txt", "b/c d.txt", "a.txt"]
        r = self.cli(repo=root, tested=h, reviewed=h, base="ROOT",
                     review_receipt=self.rc(base="ROOT", head=h, paths=paths))
        self.ok(r, h)

    # --- negative probes: coverage, base, authorship, compatibility
    def test_missed_paths(self):
        for paths in ([], ["tests/test_x.py", "a.txt"], ["tests/test_x.py"] * 2, ["a.txt"]):
            with self.subTest(paths=paths):
                self.bad(self.cli(review_receipt=self.rc(paths=paths)))

    def test_other_base(self):
        self.git(self.repo, "checkout", "-q", "-b", "side", self.base)
        self.commit(self.repo, {"s.txt": "s"})
        side = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "checkout", "-q", "main")
        for b in (side, self.head, self.base[:12], self.base.upper(), "ROOT"):
            with self.subTest(base=b):
                self.bad(self.cli(base=b, review_receipt=self.rc(base=b)))
        self.bad(self.cli(review_receipt=self.rc(base=side)))

    def test_reviewer_among_authors_casefold(self):
        for rv in ("model-a", "MODEL-T", "Model-A"):
            with self.subTest(reviewer=rv):
                self.bad(self.cli(review_receipt=self.rc(reviewer=rv)))

    def test_old_command_forms_incompatible(self):
        self.bad(self.cli(review_receipt=None))
        self.bad(self.cli(base=None))
        self.bad(self.cli(base=None, review_receipt=None))
        self.bad(self.cli(reviewed=None))

    def test_sha_and_head_mismatch(self):
        other = self.base
        self.bad(self.cli(tested=other))
        self.bad(self.cli(reviewed=other))
        self.bad(self.cli(review_receipt=self.rc(head=other)))
        self.bad(self.cli(tested=self.head[:10], reviewed=self.head[:10]))

    def test_git_state_rejected(self):
        Path(self.repo, "dirty.txt").write_text("d")
        self.bad(self.cli())
        os.remove(os.path.join(self.repo, "dirty.txt"))
        self.ok(self.cli())
        self.git(self.repo, "replace", self.head, self.base)
        self.bad(self.cli())
        self.git(self.repo, "replace", "-d", self.head)
        Path(self.repo, ".git", "shallow").write_text(self.head + "\n")
        self.bad(self.cli())

    def test_root_requires_zero_parents(self):
        self.bad(self.cli(base="ROOT", review_receipt=self.rc(base="ROOT",
                 paths=["a.txt", "tests/test_x.py"])))

    # --- JSON negatives
    def test_json_negative(self):
        good = json.dumps({"schema_version": 1, "base": self.base, "head": self.head,
                           "verdict": "PASS", "authors": ["a"], "reviewer": "r",
                           "paths": ["tests/test_x.py"]})
        raws = [b"\xff\xfe", b"[]", b"", b"null", good.encode() + b" " * (1 << 20),
                good[:-1].encode() + b',"verdict":"PASS"}', good[:-1].encode() + b',"x":1}',
                good.replace('"reviewer": "r",', "").encode()]
        for raw in raws:
            with self.subTest(raw=raw[:40]):
                self.bad(self.cli(review_receipt=self.rc(raw=raw)))
        bad = [dict(schema_version=True), dict(schema_version=2), dict(schema_version=1.0),
               dict(schema_version="1"), dict(schema_version=float("nan")),
               dict(verdict="FAIL"), dict(verdict="pass"), dict(authors=[]),
               dict(authors="a"), dict(authors=["a", "A"]), dict(authors=["unknown"]),
               dict(authors=[" a"]), dict(authors=[""]), dict(reviewer="Unknown"),
               dict(reviewer=" r"), dict(reviewer=["r"]), dict(extra=1)]
        for over in bad:
            with self.subTest(over=over):
                self.bad(self.cli(review_receipt=self.rc(**over)))

    def test_receipt_location_and_type(self):
        good = self.rc()
        link = os.path.join(self.rcdir, "link.json")
        os.symlink(good, link)
        fifo = os.path.join(self.rcdir, "fifo.json")
        os.mkfifo(fifo)
        inside = os.path.join(self.repo, ".git", "r.json")
        Path(inside).write_bytes(Path(good).read_bytes())
        for p in (link, fifo, os.path.relpath(good), inside, self.rcdir,
                  os.path.join(self.rcdir, "missing.json")):
            with self.subTest(path=p):
                self.bad(self.cli(review_receipt=p))

    def test_diagnostics_do_not_echo_receipt(self):
        marker = "SECRET-MARKER-42"
        r = self.cli(review_receipt=self.rc(authors=[marker], reviewer=marker))
        self.bad(r)
        self.assertNotIn(marker, r.stderr)


# Rule B: independent scenarios (checked by reading implement and the shared rule, not by wording)
# B1. Pilot mode, review remarks received: resume of the implementer session is refused;
#     the path is save changes -> validate -> clean verified base -> fresh run with a new one-time
#     permit, original spec, diff, report and RED. No other party's work is lost.
# B2. Pilot mode, requirements changed after remarks: a new independent RED exists before any write.
# B3. Non-pilot mode: resume only for a confirmed implementation session, constraints preserved,
#     separate authority required; a number of rounds never permits bypassing constraints.
# B4. Mode unknown (shared Git dir policy unreadable): writing stops, no fallback to either mode.
# B5. Merge boundary reference points at the correct step, not step 6; every changed path is
#     covered by a check of the final object after the last fix.
# B6. Mixed pairs (new command + old rules, old command + new rules) both stop; no silent
#     fallback to the old command; tooling revision and rules are installed together.

if __name__ == "__main__":
    unittest.main()
