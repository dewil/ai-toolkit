"""Synthetic CLI regressions for spec.md: exactly three RED test methods.

Run: nice -n 19 python3 -B test_session_cost_unknowns.py -v
CANON_ROOT selects the tested checkout; default: this checkout.
Temporary files stay beside this file; children run sequentially at nice 19.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
CANON_ROOT = Path(os.environ.get("CANON_ROOT", str(HERE.parent))).resolve()
SCRIPT = CANON_ROOT / "scripts" / "session-cost.py"
PRIVATE = "SYNTHETIC_CONTENT_MUST_NOT_BE_REPORTED"
CACHE_FIELDS = ("cache_read_input_tokens", "cache_creation_input_tokens")


def claude(mid="message-a", **changes):
    usage = dict(input_tokens=10, output_tokens=3,
                 cache_read_input_tokens=20, cache_creation_input_tokens=5)
    usage.update(changes)
    return dict(type="assistant", sessionId="synthetic-claude", message=dict(
        id=mid, model="model-a", usage=usage,
        content=[dict(type="text", text=PRIVATE)]))


def codex_start(adapter=None):
    payload = dict(id="synthetic-codex")
    if adapter is not None:
        payload["model_provider"] = adapter
    return [dict(type="session_meta", payload=payload),
            dict(type="turn_context", payload=dict(model="model-a"))]


def usage(input=100, output=20):
    return dict(type="event_msg", payload=dict(type="token_count", info=dict(
        total_token_usage=dict(input_tokens=input, output_tokens=output,
                               cached_input_tokens=40,
                               cache_write_input_tokens=10,
                               reasoning_output_tokens=5))))


def measured(ident="call-a", **changes):
    value = dict(id=ident, role="author", vendor="unknown", model="model-a",
                 platform="codex", access="unknown", status="measured",
                 source="synthetic:receipt", tokens=dict(
                     input=100, output=20, cache_read=40,
                     cache_write=10, reasoning=5))
    value.update(changes)
    return value


class SyntheticCLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tmp-cost-", dir=HERE)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def cli(self, *args):
        # Explicit paths only; no session discovery or environment changes to HOME.
        result = subprocess.run(
            ["nice", "-n", "19", sys.executable, "-B", str(SCRIPT),
             *map(str, args)], cwd=self.root, capture_output=True,
            text=True, timeout=15)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        return result

    def payload(self, result, code=0):
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def bad(self, result):
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.strip())

    def jsonl(self, lines, name="source.jsonl"):
        path = self.root / name
        path.write_text("".join(json.dumps(line) + "\n" for line in lines),
                        encoding="utf-8")
        return path

    def append(self, path, lines):
        with path.open("a", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(line) + "\n" for line in lines))

    def snapshot(self, provider, path, checkpoint=None):
        args = ["--snapshot", "--provider", provider, "--file", path]
        if checkpoint is not None:
            args += ["--since", checkpoint]
        return self.cli(*args)

    def checkpoint(self, provider, path):
        result = self.snapshot(provider, path)
        data = self.payload(result)
        self.assertEqual(data["offset"], path.stat().st_size)
        self.assertEqual(data["prefix_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        saved = self.root / "checkpoint.json"
        saved.write_text(result.stdout, encoding="utf-8")
        return saved, data

    def ledger_path(self, records):
        path = self.root / "ledger.json"
        path.write_text(json.dumps(dict(schema_version=1,
                                       task_id="NIGHT-SYNTHETIC", records=records)),
                        encoding="utf-8")
        return path

    def report(self, records, code=0):
        return self.payload(self.cli("--task-ledger", self.ledger_path(records), "--json"), code)

    def table(self, output):
        lines = [line for line in output.splitlines() if line.startswith("|")]
        headings = [cell.strip() for cell in lines[0].strip("|").split("|")]
        return [dict(zip(headings, (cell.strip() for cell in line.strip("|").split("|"))))
                for line in lines[2:]]


class FindingsRed(SyntheticCLI):
    def test_a_missing_claude_cache_is_rejected_without_measured_output(self):
        failures = []
        # One RED method covers either field, both fields, and both snapshot modes.
        for absent in ((CACHE_FIELDS[0],), (CACHE_FIELDS[1],), CACHE_FIELDS):
            for mode in ("checkpoint", "delta"):
                incomplete = claude("message-b")
                for field in absent:
                    del incomplete["message"]["usage"][field]
                path = self.jsonl([claude()])
                if mode == "delta":
                    saved, _ = self.checkpoint("claude", path)
                    self.append(path, [incomplete])
                else:
                    path = self.jsonl([incomplete])
                    saved = None
                result = self.snapshot("claude", path, saved)
                if (result.returncode, result.stdout) != (2, "") or not result.stderr.strip():
                    data = json.loads(result.stdout) if result.stdout else {}
                    failures.append(dict(absent=absent, mode=mode, rc=result.returncode,
                                         groups=data.get("groups"), records=data.get("records")))
        self.assertEqual(failures, [], "A: unreported Claude cache cannot establish inclusive input")

    def test_b_codex_adapter_name_is_not_vendor_evidence(self):
        observed = []
        for adapter in ("synthetic-adapter", "openai"):
            path = self.jsonl(codex_start(adapter) + [usage()])
            saved, _ = self.checkpoint("codex", path)
            self.append(path, [usage(110, 23)])
            records = self.payload(self.snapshot("codex", path, saved))["records"]
            self.assertEqual(len(records), 1)
            observed.append(records[0]["vendor"])
        self.assertEqual(observed, ["unknown", "unknown"],
                         "B: model_provider is a connection name, including plausible vendor names")

    def test_c_complete_markdown_row_uses_coverage_vocabulary(self):
        result = self.cli("--task-ledger", self.ledger_path([measured()]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("complete coverage", result.stdout)
        rows = self.table(result.stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["coverage"], "complete",
                         "C: row coverage must agree with the complete header")


class PreservedGreen(SyntheticCLI):
    def test_claude_explicit_zero_cache_is_measured(self):
        path = self.jsonl([claude(cache_read_input_tokens=0, cache_creation_input_tokens=0)])
        saved, _ = self.checkpoint("claude", path)
        self.append(path, [claude("message-b", input_tokens=50, output_tokens=8,
                                 cache_read_input_tokens=0, cache_creation_input_tokens=0)])
        records = self.payload(self.snapshot("claude", path, saved))["records"]
        self.assertEqual(records[0]["status"], "measured")
        self.assertEqual(records[0]["tokens"], dict(input=50, output=8,
                         cache_read=0, cache_write=0, reasoning=None))
        self.assertEqual(self.report(records)["measured_tokens"], 58)

    def test_claude_known_cache_dedup_and_snapshot_excludes_children(self):
        path = self.jsonl([claude()])
        saved, before = self.checkpoint("claude", path)
        latest = claude(input_tokens=15, output_tokens=8)
        empty = claude(); empty["message"]["usage"] = {}
        self.append(path, [claude(), empty, latest, latest])
        child = path.with_suffix("") / "subagents"
        child.mkdir(parents=True)
        (child / "child.jsonl").write_text(json.dumps(claude(input_tokens=999999)) + "\n")
        result = self.payload(self.snapshot("claude", path, saved))
        self.assertEqual(before["groups"]["model-a"]["input"], 35)
        records = result["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["tokens"], dict(input=5, output=5,
                         cache_read=0, cache_write=0, reasoning=None))
        self.assertEqual(self.report(records)["measured_tokens"], 10)

    def test_claude_invalid_cache_stays_atomic_error(self):
        for field in CACHE_FIELDS:
            for value in (None, True, -1):
                with self.subTest(field=field, value=value):
                    self.bad(self.snapshot("claude", self.jsonl([claude(**{field: value})])))

    def test_legacy_sparse_usage_and_dedup_remain_compatible(self):
        event = claude(cache_read_input_tokens=0, cache_creation_input_tokens=0)
        for field in CACHE_FIELDS:
            del event["message"]["usage"][field]
        path = self.jsonl([event, event])
        data = self.payload(self.cli("--file", path, "--json"))
        self.assertEqual(data["messages"], 1)
        self.assertEqual(data["tokens"], dict(input=10, output=3, cache_read=0, cache_write=0))
        self.assertEqual(data["grand_total"], 13)

    def test_codex_known_delta_stable_ids_and_native_source(self):
        path = self.jsonl(codex_start() + [usage()])
        saved, before = self.checkpoint("codex", path)
        self.append(path, [usage(110, 23), usage(110, 23)])
        raw = path.read_bytes()
        first = self.payload(self.snapshot("codex", path, saved))
        self.assertEqual(first, self.payload(self.snapshot("codex", path, saved)))
        self.assertEqual(path.read_bytes(), raw)
        record = first["records"][0]
        self.assertEqual(record["tokens"], dict(input=10, output=3,
                         cache_read=0, cache_write=0, reasoning=0))
        self.assertEqual(record["vendor"], "unknown")
        self.assertEqual(record["access"], "unknown")
        self.assertEqual(record["source"]["begin"], before["offset"])
        self.assertEqual(record["source"]["end"], len(raw))
        self.assertEqual(record["source"]["prefix_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.report([record, record])["measured_tokens"], 13)

    def test_codex_invalid_adapter_metadata_stays_error(self):
        for value in ("", "   ", 3, True):
            with self.subTest(value=value):
                self.bad(self.snapshot("codex", self.jsonl(codex_start(value) + [usage()])))

    def test_codex_events_explicit_vendor_is_preserved(self):
        events = [dict(type="thread.started", thread_id="synthetic-thread"),
                  dict(type="turn.started"), dict(type="turn.completed", usage=dict(
                      input_tokens=11, output_tokens=3, cached_input_tokens=7))]
        path = self.jsonl(events)
        data = self.payload(self.cli("--codex-events", "--file", path,
                                    "--run-id", "synthetic-run", "--role", "reviewer",
                                    "--vendor", "confirmed-synthetic-vendor"))
        self.assertEqual(data["coverage"], "complete")
        self.assertEqual(data["records"][0]["vendor"], "confirmed-synthetic-vendor")
        self.assertEqual(data["records"][0]["tokens"], dict(input=11, output=3,
                         cache_read=7, cache_write=None, reasoning=None))

    def test_json_complete_uses_input_output_only_and_keeps_null_breakdown(self):
        record = measured(tokens=dict(input=100, output=20, cache_read=None,
                                      cache_write=0, reasoning=None))
        data = self.report([record])
        self.assertEqual(data["coverage"], "complete")
        self.assertEqual(data["measured_tokens"], 120)
        self.assertEqual(data["rows"][0]["total"], 120)
        self.assertEqual(data["rows"][0]["tokens"], record["tokens"])
        self.assertEqual(record["status"], "measured")

    def test_mixed_markdown_stays_partial_and_unknown_only_is_listed(self):
        gap = measured("gap", status="unknown", tokens=None, reason="synthetic gap")
        only = measured("only", model="only-unknown-model", status="unknown",
                        tokens=None, reason="synthetic unsupported source")
        path = self.ledger_path([measured(), gap, only])
        result = self.cli("--task-ledger", path)
        self.assertEqual(result.returncode, 3, result.stderr)
        rows = self.table(result.stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["coverage"], "partial")
        self.assertEqual(rows[0]["measured total"], "120")
        self.assertIn("only-unknown-model", result.stdout)
        data = self.payload(self.cli("--task-ledger", path, "--json"), 3)
        self.assertEqual(data["unknown_records"], 2)
        self.assertIsNone(data["rows"][0]["total"])
        self.assertEqual(data["measured_tokens"], 120)

    def test_unknown_usage_keeps_confirmed_money(self):
        record = measured(status="unknown", tokens=None, reason="synthetic missing usage",
                          money=dict(amount="0.25", currency="USD", kind="actual",
                                     source="synthetic independent receipt", as_of="2026-10-07"))
        data = self.report([record], 3)
        self.assertEqual(data["coverage"], "partial")
        self.assertEqual(data["money_totals"], [dict(currency="USD", kind="actual", amount="0.25")])
        self.assertIsNone(data["rows"][0]["total"])

    def test_conflicting_record_id_and_native_overlap_stay_errors(self):
        conflict = measured(); conflict["tokens"]["output"] += 1
        self.bad(self.cli("--task-ledger", self.ledger_path([measured(), conflict]), "--json"))
        source = dict(session_id="synthetic-codex", provider="codex", begin=10, end=20,
                      source_file="/synthetic/source.jsonl", prefix_sha256="a" * 64)
        second = dict(source, begin=15, end=25)
        self.bad(self.cli("--task-ledger", self.ledger_path([
            measured("one", source=source), measured("two", source=second)]), "--json"))

    def test_checkpoint_prefix_drift_stays_atomic_error(self):
        path = self.jsonl(codex_start() + [usage()])
        saved, _ = self.checkpoint("codex", path)
        path.write_bytes(path.read_bytes().replace(b"synthetic-codex", b"different-codex"))
        self.bad(self.snapshot("codex", path, saved))


if __name__ == "__main__":
    unittest.main()
