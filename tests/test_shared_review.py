import hashlib, json, os, subprocess, sys, tempfile, threading, unittest, uuid
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "action-check.py"
A, B, C = "a" * 40, "b" * 40, "c" * 40
H = "e" * 64


def canon(o):
    return json.dumps(o, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        (self.tmp / "home").mkdir()
        self.root = self.tmp / "proj"
        (self.root / ".AI").mkdir(parents=True)
        self.pid = str(uuid.uuid4())
        (self.root / ".AI" / "project.json").write_text(json.dumps({"project_id": self.pid}))

    def cli(self, *a):
        env = {"HOME": str(self.tmp / "home"), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *map(str, a)], cwd=self.tmp,
                              env=env, capture_output=True, text=True, timeout=60)

    def b(self, goal="g1", kind="review"):
        return ["--root", self.root, "--goal", goal, "--kind", kind]

    def reserve(self, rnd, rid, cand=A, goal="g1", kind="review", parts=()):
        x = [v for p in parts for v in ("--part", p)]
        return self.cli("review-round", *self.b(goal, kind), "--round", rnd, "--candidate", cand,
                        "--request-id", rid, "--actor", "init", *x)

    def status(self, rid, goal="g1", kind="review"):
        return self.cli("review-status", *self.b(goal, kind), "--request-id", rid)

    def finish(self, rnd, rid, verdict, ev=H, cand=A, part=None, goal="g1", kind="review"):
        x = ["--part", part] if part else []
        return self.cli("review-finish", *self.b(goal, kind), "--request-id", rid, "--round", rnd,
                        "--candidate", cand, "--verdict", verdict, "--evidence-sha256", ev, *x)

    def rejected(self, r):
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")


class TrackedRounds(Base):
    def test_reserve_status_finish_and_repeat(self):
        r = self.reserve(1, "r1")
        self.assertEqual(r.returncode, 0, r.stderr)
        j = json.loads(r.stdout)
        for k, v in (("request_id", "r1"), ("actor", "init"), ("candidate", A), ("state", "reserved")):
            self.assertEqual(j[k], v)
        self.rejected(self.reserve(1, "r1"))
        s = json.loads(self.status("r1").stdout)
        self.assertEqual((s["state"], s["evidence_sha256"], s["round"]), ("reserved", None, 1))
        self.assertEqual(self.status("r1").stdout, self.status("r1").stdout)
        f = self.finish(1, "r1", "PASS")
        self.assertEqual(f.returncode, 0, f.stderr)
        self.assertEqual(json.loads(f.stdout)["evidence_sha256"], H)
        self.assertEqual(self.finish(1, "r1", "PASS").stdout, f.stdout)
        self.rejected(self.finish(1, "r1", "NEEDS_FIX"))
        self.rejected(self.finish(1, "r1", "PASS", ev="f" * 64))
        self.rejected(self.finish(1, "nope", "PASS"))

    def test_interrupted_blocks_all_then_abort_keeps_number(self):
        self.assertEqual(self.reserve(1, "r1").returncode, 0)
        self.rejected(self.reserve(2, "r2"))
        self.rejected(self.cli("review-round", *self.b(), "--round", 2, "--candidate", A))
        self.assertEqual(json.loads(self.status("r1").stdout)["state"], "reserved")
        self.assertEqual(self.finish(1, "r1", "ABORTED").returncode, 0)
        self.assertEqual(json.loads(self.status("r1").stdout)["state"], "ABORTED")
        self.rejected(self.reserve(1, "r1b"))
        self.assertEqual(self.reserve(2, "r2").returncode, 0)
        self.finish(2, "r2", "NEEDS_FIX")
        self.rejected(self.reserve(3, "r3"))

    def test_half_pair_and_legacy_continuation(self):
        self.rejected(self.cli("review-round", *self.b(), "--round", 1, "--candidate", A, "--request-id", "x"))
        self.rejected(self.cli("review-round", *self.b(), "--round", 1, "--candidate", A, "--actor", "x"))
        self.assertEqual(self.cli("review-round", *self.b(), "--round", 1, "--candidate", A).returncode, 0)
        self.assertEqual(self.reserve(2, "r2").returncode, 0)
        self.finish(2, "r2", "PASS")
        self.rejected(self.cli("review-round", *self.b("g1", "review"), "--round", 3, "--candidate", A))

    def test_concurrent_last_number_single_winner(self):
        self.assertEqual(self.reserve(1, "r1").returncode, 0)
        self.finish(1, "r1", "NEEDS_FIX")
        out = []
        ts = [threading.Thread(target=lambda i=i: out.append(self.reserve(2, "c%d" % i).returncode)) for i in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(out), [0, 2])

    def test_parts(self):
        self.rejected(self.reserve(1, "r1", parts=["a", "a"]))
        self.assertEqual(self.reserve(1, "r1", parts=["a", "b"]).returncode, 0)
        self.assertEqual(json.loads(self.status("r1").stdout)["parts"], {"a": None, "b": None})
        self.assertEqual(self.finish(1, "r1", "PASS", part="a").returncode, 0)
        self.assertEqual(self.finish(1, "r1", "PASS", part="a").returncode, 0)
        self.rejected(self.finish(1, "r1", "NEEDS_FIX", part="a"))
        self.rejected(self.finish(1, "r1", "ABORTED", part="b"))
        self.rejected(self.finish(1, "r1", "PASS", part="zz"))
        p = json.loads(self.status("r1").stdout)["parts"]
        self.assertEqual(p["a"], {"verdict": "PASS", "evidence_sha256": H})
        self.assertIsNone(p["b"])
        self.rejected(self.finish(1, "r1", "PASS"))
        self.rejected(self.finish(1, "r1", "NEEDS_FIX"))
        self.assertEqual(self.finish(1, "r1", "NEEDS_FIX", part="b").returncode, 0)
        self.rejected(self.finish(1, "r1", "PASS"))
        self.assertEqual(self.finish(1, "r1", "NEEDS_FIX").returncode, 0)
        self.rejected(self.cli("review-round", *self.b("g2"), "--round", 1, "--candidate", A, "--part", "a"))


    def test_partial_loss_aborts_only_with_evidence(self):
        self.assertEqual(self.reserve(1, "attempt", parts=["one", "two"]).returncode, 0)
        self.assertEqual(self.finish(1, "attempt", "PASS", part="one").returncode, 0)
        self.rejected(self.reserve(2, "replacement"))
        self.rejected(self.finish(1, "attempt", "ABORTED", ev=""))
        self.assertEqual(self.finish(1, "attempt", "ABORTED").returncode, 0)
        self.rejected(self.finish(1, "attempt", "PASS", part="two"))
        self.rejected(self.reserve(2, "attempt"))
        self.rejected(self.cli("review-round", *self.b(), "--round", 2, "--candidate", A))
        self.assertEqual(self.reserve(2, "next", B).returncode, 0)
        self.assertEqual(json.loads(self.status("attempt").stdout)["parts"]["one"]["verdict"], "PASS")

    def test_finish_reserve_interleaving(self):
        self.assertEqual(self.reserve(1, "first").returncode, 0)
        out = {}
        def finish():
            out["finish"] = self.finish(1, "first", "NEEDS_FIX").returncode
        t = threading.Thread(target=finish)
        t.start()
        later = self.reserve(2, "second", B)
        t.join()
        if out["finish"] != 0:
            self.assertEqual(later.returncode, 2)
            self.assertEqual(self.finish(1, "first", "NEEDS_FIX").returncode, 0)
        if later.returncode != 0:
            self.assertEqual(self.reserve(2, "second", B).returncode, 0)
        self.assertEqual(json.loads(self.status("first").stdout)["state"], "NEEDS_FIX")
        self.assertEqual(json.loads(self.status("second").stdout)["state"], "reserved")


class SnapshotAndRelease(Base):
    def man(self, **over):
        m = {"schema_version": 1, "project_id": self.pid, "goal_id": "g1", "criteria_sha256": H, "target": "t",
             "repos": [{"repo_id": "env", "base": C, "head": C, "role": "pinned", "inputs_sha256": "2" * 64},
                       {"repo_id": "app", "base": A, "head": B, "role": "changed", "inputs_sha256": "1" * 64}]}
        m.update(over)
        return m

    def put(self, name, data):
        p = self.tmp / name
        p.write_bytes(data if isinstance(data, bytes) else canon(data))
        return p

    def snap(self, m):
        return self.cli("review-snapshot", "--manifest", self.put("m.json", m))

    def test_snapshot_id_canonical_and_order_independent(self):
        m = self.man()
        want = hashlib.sha256(canon(dict(m, repos=sorted(m["repos"], key=lambda r: r["repo_id"])))).hexdigest()
        r = self.snap(m)
        self.assertEqual(json.loads(r.stdout), {"snapshot_id": want})
        m["repos"].reverse()
        self.assertEqual(json.loads(self.snap(m).stdout), {"snapshot_id": want})

    def test_snapshot_rejections(self):
        ok = self.man()["repos"]
        bad = [dict(extra=1), dict(repos=[ok[0]]), dict(repos=[ok[1], ok[1]]), dict(repos=[]),
               dict(repos=[dict(ok[0], head=A), ok[1]]), dict(repos=[ok[0], dict(ok[1], head=A)]),
               dict(repos=[ok[0], dict(ok[1], head="B" * 40)]), dict(schema_version=True), dict(goal_id=" g1")]
        for o in bad:
            self.rejected(self.snap(self.man(**o)))
        link = self.tmp / "ln.json"
        link.symlink_to(self.put("m.json", self.man()))
        self.rejected(self.cli("review-snapshot", "--manifest", link))
        self.rejected(self.cli("review-snapshot", "--manifest", "rel.json"))

    def stage(self, cand=None, verdict="PASS"):
        m = self.man()
        sid = json.loads(self.snap(m).stdout)["snapshot_id"]
        mp = self.put("m.json", m)
        integ = self.put("i.json", {"snapshot_id": sid, "verdict": "PASS",
                                    "changed": {"app": {"head": B, "ci_sha256": H, "review_sha256": H}}})
        ev = hashlib.sha256(integ.read_bytes()).hexdigest()
        self.assertEqual(self.reserve(1, "q1", cand=cand or sid, kind="sdd").returncode, 0)
        self.assertEqual(self.finish(1, "q1", verdict, ev=ev, cand=cand or sid, kind="sdd").returncode, 0)
        return sid, mp, integ

    def rel(self, sid, mp, integ, obs=None, rid="q1"):
        obs = obs or {"app": {"head": B, "inputs_sha256": "1" * 64}, "env": {"head": C, "inputs_sha256": "2" * 64}}
        return self.cli("release-set", "--manifest", mp, "--snapshot-id", sid, "--root", self.root, "--kind", "sdd",
                        "--request-id", rid, "--observed", self.put("o.json", obs), "--integration", integ)

    def test_release_set_pass_and_stale(self):
        sid, mp, integ = self.stage()
        r = self.rel(sid, mp, integ)
        self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {"snapshot_id": sid}))
        self.rejected(self.rel(sid, mp, integ, rid="other"))
        self.rejected(self.rel("0" * 64, mp, integ))
        self.rejected(self.rel(sid, mp, integ, {"app": {"head": B, "inputs_sha256": "1" * 64},
                                                "env": {"head": C, "inputs_sha256": "9" * 64}}))
        self.rejected(self.rel(sid, mp, integ, {"app": {"head": A, "inputs_sha256": "1" * 64},
                                                "env": {"head": C, "inputs_sha256": "2" * 64}}))
        self.rejected(self.rel(sid, mp, integ, {"app": {"head": B, "inputs_sha256": "1" * 64}}))
        integ.write_bytes(integ.read_bytes() + b" ")
        self.rejected(self.rel(sid, mp, integ))

    def test_release_set_needs_matching_pass_candidate(self):
        sid, mp, integ = self.stage(cand=A)
        self.rejected(self.rel(sid, mp, integ))

    def test_release_set_needs_pass_verdict(self):
        sid, mp, integ = self.stage(verdict="NEEDS_FIX")
        self.rejected(self.rel(sid, mp, integ))


    def test_new_attempt_invalidates_earlier_release(self):
        sid, mp, integ = self.stage()
        self.assertEqual(self.rel(sid, mp, integ).returncode, 0)
        self.assertEqual(self.reserve(2, "q2", kind="sdd", cand=B).returncode, 0)
        self.rejected(self.rel(sid, mp, integ))


# C. Независимый сценарий: репозиторий с base, веткой PR и merge-коммитом.
#    Совпадение родителей (base, pr-head) и дерева -> release проходит; обмен родителей,
#    иное дерево, одиночный --pr-head или --integration-tree -> rc2; вызов без новых флагов как прежде.
# D. Независимый сценарий: пакет с authors/reviewer/route_ready. Конфликт автора и проверяющего,
#    дубли без учёта регистра, unknown, route_ready не true -> rc2. Для changed: расхождение paths ->
#    rc2 и stderr JSON только с missing/extra; неверный diff_sha256, повтор флагов, baseline == HEAD,
#    нарушенная ancestry при дельте, пакет больше 1 МиБ -> rc2; успех даёт {"ready":true}, без записи.

if __name__ == "__main__":
    unittest.main()
