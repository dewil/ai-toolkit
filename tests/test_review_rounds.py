"""Тесты scripts/action-check.py review-round (только публичный CLI)."""
import hashlib, json, os, subprocess, sys, tempfile, unittest, uuid
from pathlib import Path

CLI = str(Path(__file__).resolve().parent.parent / "scripts" / "action-check.py")
SHA = "a" * 40
def sha(c): return c * 40

# Сценарии B (проверка текста rules/sdd-pipeline.md и указателей, не CLI):
# B1 цель и критерии зафиксированы до первого ревью, дальше неизменны.
# B2 нарушение старого критерия/инварианта блокирует; новый критерий только с решением пользователя, иначе бэклог.
# B3 ограничения, безопасность, права, сохранность данных не ослабляются.
# B4 риск принимается явно: последствия и владелец; отсутствие инцидента не довод.
# B5 два раунда подряд с проблемой в одной области: стоп и пересмотр подхода с пользователем.
# B6 рост оценки >50%: расширение останавливается сразу, не ждёт ревью.
# B7 сначала минимальный безопасный результат; проверки риска по достижимости и последствиям.
# B8 промежуточно целевые проверки; стабильный кандидат: полный CI и сверка одного SHA; после правки CI заново на новом SHA.
# B9 лимит исчерпан без PASS: не объявлять готовность; число ревью не разрешает выпуск.
# B10 обычный review отдельно от SDD; без подключения вызова правила обязательны, автоблокировки нет.

class ReviewRounds(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.tmp = Path(os.path.realpath(t.name))
        self.home = self.tmp / "home"; self.home.mkdir()
        (self.tmp / "ap").mkdir(); self.n = 0
        self.pid = str(uuid.uuid4()); self.root = self.mkroot("p1")
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home)}

    def mkroot(self, name, pid=None):
        r = self.tmp / name; (r / ".AI").mkdir(parents=True)
        (r / ".AI" / "project.json").write_text(json.dumps({"project_id": pid or self.pid}))
        return r

    def cmd(self, goal="g", kind="sdd", n=1, cand=SHA, x=(), root=None):
        return [sys.executable, "-B", CLI, "review-round", "--root", str(root or self.root), "--goal", goal,
                "--kind", kind, "--round", str(n), "--candidate", cand, *map(str, x)]

    def invoke(self, env=None, **k):
        return subprocess.run(self.cmd(**k), env=env or self.env, capture_output=True, text=True, cwd=self.tmp, timeout=60)

    def go(self, n, kind="sdd", goal="g", cand=SHA, est=None, a=None, dry=False):
        x = (["--estimate-minutes", est] if est is not None else []) + (["--approval", a] if a else []) + (["--dry-run"] if dry else [])
        return self.invoke(goal=goal, kind=kind, n=n, cand=cand, x=x)

    def ok(self, p, n, kind="sdd", goal="g", dry=False):
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {"goal": goal, "kind": kind, "round": n, "dry_run": dry})

    def bad(self, p):
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertNotIn(str(self.tmp), p.stderr); self.assertNotIn("SECRET-REF", p.stderr)

    def appr(self, goal="g", kind="review", n=3, cand=SHA, est=None, ref="SECRET-REF#1", **ch):
        d = {"project_id": self.pid, "goal": goal, "kind": kind, "round": n, "candidate": cand,
             "estimate_minutes": est, "source": "user", "decision_ref": ref, **ch}
        self.n += 1; p = self.tmp / "ap" / f"a{self.n}.json"
        p.write_text(json.dumps(d)); p.chmod(0o600); return p

    def hist(self, goal="g"):
        return (self.home / ".local/state/ai-toolkit/projects" / self.pid / "review-rounds"
                / (hashlib.sha256(goal.encode()).hexdigest() + ".json"))

    def test_first_round_storage_and_clean_project(self):
        before = sorted(self.root.rglob("*"))
        self.ok(self.go(1), 1)
        h = self.hist(); d = json.loads(h.read_text())
        self.assertEqual((h.stat().st_mode & 0o777, h.parent.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertEqual((d["schema_version"], d["rounds"][0]["candidate"]), (1, SHA))
        self.assertEqual(sorted(self.root.rglob("*")), before)
        self.ok(self.go(1, goal="g64", cand="b" * 64), 1, goal="g64")

    def test_dry_run_writes_and_spends_nothing(self):
        self.ok(self.go(1, dry=True), 1, dry=True); self.assertFalse((self.home / ".local").exists())
        self.ok(self.go(1), 1); self.bad(self.go(1, dry=True))
        self.ok(self.go(2, dry=True), 2, dry=True); self.ok(self.go(2, dry=True), 2, dry=True)
        self.ok(self.go(2), 2)

    def test_sequence_shared_count_and_kind(self):
        self.bad(self.go(2)); self.bad(self.go(0)); self.ok(self.go(1), 1)
        self.bad(self.go(1, cand=sha("b"))); self.bad(self.go(3)); self.bad(self.go(2, kind="review"))
        self.ok(self.go(1, goal="h"), 1, goal="h")
        other = self.mkroot("p2")  # тот же UUID, другой корень и cwd
        self.ok(self.invoke(n=2, cand=sha("b"), root=other), 2)
        self.bad(self.go(2, cand=sha("c")))

    def test_limits_need_separate_user_decision(self):
        for k, lim in (("review", 2), ("sdd", 4)):
            g = "L" + k
            for i in range(1, lim + 1): self.ok(self.go(i, k, g), i, k, g)
            self.bad(self.go(lim + 1, k, g))
            a = self.appr(g, k, lim + 1, ref="c#" + k)
            self.ok(self.go(lim + 1, k, g, a=a), lim + 1, k, g)
            self.bad(self.go(lim + 2, k, g, a=a))  # чужой раунд
            self.bad(self.go(lim + 2, k, g, a=self.appr(g, k, lim + 2, ref="c#" + k)))  # ссылка уже занята
            self.bad(self.go(lim + 2, k, g))
            self.ok(self.go(lim + 2, k, g, a=self.appr(g, k, lim + 2, ref="d#" + k)), lim + 2, k, g)

    def test_receipt_rejections_do_not_spend(self):
        for i in (1, 2): self.ok(self.go(i, "review"), i, "review")
        for m in (dict(cand=sha("b")), dict(candidate=sha("b")), dict(goal="x"), dict(kind="sdd"), dict(round=4),
                  dict(project_id=str(uuid.uuid4())), dict(source="qa"), dict(source="agent"), dict(estimate_minutes=5),
                  dict(decision_ref=" c"), dict(decision_ref=""), dict(extra=1), dict(round="3"), dict(decision_ref="x" * 1025)):
            with self.subTest(m): self.bad(self.go(3, "review", a=self.appr(**m)))
        p = self.appr(); p.chmod(0o644); self.bad(self.go(3, "review", a=p))
        p = self.appr(); lnk = p.with_name("lnk.json"); lnk.symlink_to(p); self.bad(self.go(3, "review", a=lnk))
        inner = self.root / "r.json"; inner.write_text(self.appr().read_text()); inner.chmod(0o600)
        self.bad(self.go(3, "review", a=inner))
        d = self.appr(); d.write_text(d.read_text().replace('"source": "user"', '"source": "qa", "source": "user"'))
        self.bad(self.go(3, "review", a=d))
        self.bad(self.go(3, "review", a=os.path.relpath(self.appr(), self.tmp)))
        self.ok(self.go(3, "review", a=self.appr()), 3, "review")

    def test_estimate_threshold(self):
        for v in ("0", "-1", "1.5", "abc", "1e3", "true", "1000000001"): self.bad(self.go(1, est=v, dry=True))
        self.ok(self.go(1, est="1000000000", dry=True), 1, dry=True)
        self.ok(self.go(1, est=60), 1); self.ok(self.go(2, est=90), 2)
        self.bad(self.go(3)); self.bad(self.go(3, est=91))  # обязательна; рост >50%
        self.bad(self.go(3, est=91, a=self.appr(kind="sdd", n=3, est=92, ref="e1")))
        self.ok(self.go(3, est=91, a=self.appr(kind="sdd", n=3, est=91, ref="e1")), 3)
        self.bad(self.go(4, est=92)); self.ok(self.go(4, est=91), 4)  # в пределах согласованного
        self.ok(self.go(1, goal="m"), 1, goal="m"); self.bad(self.go(2, goal="m", est=10))  # не добавить посреди

    def test_concurrent_same_round_single_winner(self):
        ps = [subprocess.Popen(self.cmd(cand=sha("%x" % i)), env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, cwd=self.tmp) for i in range(8)]
        res = [(p.communicate(timeout=60)[0], p.returncode) for p in ps]
        self.assertEqual(sorted(r for _, r in res), [0] + [2] * 7)
        self.assertTrue(all(o == "" for o, r in res if r == 2))
        self.assertEqual(len(json.loads(self.hist().read_text())["rounds"]), 1)
        self.ok(self.go(2), 2)

    def test_corrupt_or_unsafe_history_is_kept(self):
        self.ok(self.go(1), 1); h = self.hist(); orig = h.read_text()
        d = json.loads(orig)
        for txt in ("{broken", json.dumps({**d, "schema_version": 2}), json.dumps({**d, "rounds": []}), json.dumps({**d, "x": 1})):
            h.write_text(txt); self.bad(self.go(2)); self.assertEqual(h.read_text(), txt)
        h.write_text(orig); h.chmod(0o644); self.bad(self.go(2))
        h.chmod(0o600); h.parent.chmod(0o755); self.bad(self.go(2)); h.parent.chmod(0o700)
        self.ok(self.go(2), 2)

    def test_invalid_inputs_and_root(self):
        for kw in (dict(goal=" g"), dict(goal="g\n"), dict(goal=""), dict(goal="x" * 257), dict(cand="A" * 40),
                   dict(cand="a" * 39), dict(cand="a" * 63), dict(kind="other"), dict(n=0), dict(n="x")):
            with self.subTest(kw): self.bad(self.invoke(**kw))
        self.ok(self.invoke(goal="x" * 256), 1, goal="x" * 256)
        ln = self.tmp / "ln"; ln.symlink_to(self.root); self.bad(self.invoke(root=ln))
        self.bad(self.invoke(root=self.mkroot("p3", "not-uuid"))); self.bad(self.invoke(root=self.mkroot("p4", self.pid.upper())))
        self.bad(self.invoke(env={**self.env, "AI_TOOLKIT_PROJECT_ROOT": str(self.mkroot("p5", str(uuid.uuid4())))}))
        self.ok(self.go(1), 1)
        self.ok(self.invoke(n=2, env={**self.env, "AI_TOOLKIT_PROJECT_ROOT": str(self.root)}), 2)

    def test_decision_is_consumed_only_on_real_start(self):
        for n in (1, 2):
            self.ok(self.go(n, "review"), n, "review")
        approval = self.appr()
        raw = self.hist().read_bytes()
        for _ in range(2):
            self.ok(self.go(3, "review", a=approval, dry=True), 3, "review", dry=True)
            self.assertEqual(self.hist().read_bytes(), raw)
        self.ok(self.go(3, "review", a=approval), 3, "review")
        self.bad(self.go(3, "review", a=approval))

    def test_same_goal_different_project_and_broken_history(self):
        self.ok(self.go(1), 1)
        other = self.mkroot("independent", str(uuid.uuid4()))
        self.ok(self.invoke(root=other), 1)
        history = self.hist()
        data = json.loads(history.read_bytes())
        for entry in ({"estimate_minutes": True}, {"candidate": "broken"}, {"decision_ref": "bad"}):
            changed = dict(data, rounds=[dict(data["rounds"][0], **entry)])
            history.write_text(json.dumps(changed))
            self.bad(self.go(2))
            self.assertEqual(json.loads(history.read_bytes()), changed)
        backup = history.rename(self.tmp / "original")
        history.symlink_to(backup)
        self.bad(self.go(2))
        self.assertTrue(history.is_symlink())

    def test_total_growth_is_not_compared_to_previous_round(self):
        for n, estimate in enumerate((1080, 1300, 1600), 1):
            self.ok(self.go(n, est=estimate), n)
        self.bad(self.go(4, est=1621))
        self.ok(self.go(4, est=1620), 4)
        self.bad(self.go(5, est=1620))
        self.bad(self.go(5, est=6300, a=self.appr(kind="sdd", n=5, est=1620)))

    def test_parser_never_echoes_private_arguments(self):
        path = str(self.tmp / "SECRET-REF.json")
        self.bad(self.invoke(kind=path))
        self.bad(self.invoke(x=["--unexpected", path]))
        self.bad(self.invoke(x=["--approval", path, "--unknown", path]))


if __name__ == "__main__":
    unittest.main()
