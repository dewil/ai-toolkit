#!/usr/bin/env python3
"""Read-only preconditions for opt-in mail, release and task completion hooks."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


class Refused(Exception):
    pass


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Refused("Duplicate JSON field")
    return result


def read_object(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    if not isinstance(obj, dict):
        raise Refused("Expected a JSON object")
    for value in obj.values():
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise Refused("Expected nonempty text fields")
        value.encode("utf-8")
    return obj


def mail(args):
    raw = sys.stdin.buffer.read()
    message = read_object(raw)
    if set(message) != {"subject", "body"}:
        raise Refused("Provide subject and body with a single-line subject")
    if message["subject"].splitlines() != [message["subject"]]:
        raise Refused("Remove line breaks from subject")
    if hashlib.sha256(raw).hexdigest() != args.proofread_sha256:
        raise Refused("Run proofread on the final subject and body and refresh their SHA-256")
    try:
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()
    except OSError:
        # Prevent another flush of a failed pipe during interpreter shutdown.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        raise Refused("Mail output failed; discard the partial payload") from None


def release(args):
    repo = args.repo.resolve(strict=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"

    def git(*argv):
        return subprocess.check_output(
            ["git", "-c", "core.fsmonitor=false", "-C", str(repo), *argv],
            env=env, stderr=subprocess.PIPE, timeout=20,
        ).rstrip(b"\n")

    if os.fsdecode(git("rev-parse", "--show-toplevel")) != str(repo):
        raise Refused("Select the repository root")
    head = git("rev-parse", "--verify", "HEAD").decode("ascii")
    if args.reviewed != head or args.tested != head:
        raise Refused("Verify tests and review for the exact release commit")
    if any(row[:1].islower() or row.startswith(b"S")
           for row in git("ls-files", "-v", "-z").split(b"\0")):
        raise Refused("Use a full checkout without hidden index flags")
    if git("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"):
        raise Refused("Preserve local changes and use a clean release tree")
    if git("rev-parse", "--verify", "HEAD").decode("ascii") != head:
        raise Refused("HEAD changed during verification")
    print(head)


def finish(args):
    receipt = read_object(args.receipt.read_bytes())
    fields = {"task", "acceptance", "cleanup", "evidence"}
    if receipt.get("cleanup") == "retained":
        fields.update(("reason", "recheck_at"))
        stamp = datetime.fromisoformat(receipt.get("recheck_at", ""))
        if stamp.tzinfo is None or stamp <= datetime.now(timezone.utc):
            raise Refused("Schedule the next cleanup check with a future timestamp and offset")
    elif receipt.get("cleanup") != "clean":
        raise Refused("Record cleanup or the reason for retaining resources")
    if set(receipt) != fields or receipt["task"] != args.task or receipt["acceptance"] != "pass":
        raise Refused("Verify task, acceptance, evidence and cleanup before closing")
    path = Path(__file__).resolve().with_name("session-cost.py")
    try:
        spec = importlib.util.spec_from_file_location("session_cost", path)
        cost = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cost)
        report = cost.task_report(args.ledger)
    except (Exception, SystemExit) as error:
        # A broken dependency must never signal success or expose ledger data.
        raise Refused("Check session-cost.py and the task ledger") from error
    if (not isinstance(report, dict) or report.get("task_id") != args.task
            or not isinstance(report.get("rows"), list) or not report["rows"]
            or report.get("coverage") not in ("complete", "partial")):
        raise Refused("Provide a nonempty usage ledger for this task")
    print(json.dumps({"coverage": report["coverage"], "cleanup": receipt["cleanup"]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    check_mail = actions.add_parser("mail", allow_abbrev=False)
    check_mail.add_argument("--proofread-sha256", required=True)
    check_release = actions.add_parser("release", allow_abbrev=False)
    check_release.add_argument("--repo", type=Path, required=True)
    check_release.add_argument("--tested", required=True)
    check_release.add_argument("--reviewed", required=True)
    check_finish = actions.add_parser("finish", allow_abbrev=False)
    check_finish.add_argument("--task", required=True)
    check_finish.add_argument("--ledger", type=Path, required=True)
    check_finish.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        {"mail": mail, "release": release, "finish": finish}[args.action](args)
        return 0
    except Refused as error:
        print(error, file=sys.stderr)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError,
            ImportError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        print(f"{args.action}: check input, required files and permissions", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
