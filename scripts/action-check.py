#!/usr/bin/env python3
"""Coordinator checks for write access, mail, release and task completion."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import uuid


class Refused(Exception):
    pass


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Refused("Duplicate JSON field")
    return result


def read_object(raw, *, allow_spaces=False):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    if not isinstance(obj, dict):
        raise Refused("Expected a JSON object")
    for value in obj.values():
        if not isinstance(value, str) or not (value if allow_spaces else value.strip()) or "\0" in value:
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


def git_environment():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"

    return env


def write(args):
    root = args.worktree.resolve(strict=True)
    metadata = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        env=git_environment(), stderr=subprocess.PIPE, timeout=15,
    )
    common = Path(os.fsdecode(metadata).rstrip("\n")).resolve(strict=True)
    check_sdd_write(root, common, dry_run=args.dry_run, task=args.task, model=args.model)


def check_sdd_write(root, common, *, dry_run, task=None, model=None, validate_launch=None):
    """Opt in outside the writable tree. The coordinator attests the independent RED."""
    directory = common / "ai-toolkit-sdd"
    try:
        info = directory.lstat()
    except FileNotFoundError as error:
        raise Refused("SDD: no coordinator policy for this repository") from error
    except OSError as error:
        raise Refused("SDD: cannot check repository policy") from error
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise Refused("SDD: expected a private coordinator directory (0700)")

    def git(*args):
        result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args], capture_output=True,
                                env=git_environment(), timeout=15)
        if result.returncode:
            raise Refused("SDD: cannot verify worktree and HEAD")
        return os.fsdecode(result.stdout).rstrip("\n")

    if Path(git("rev-parse", "--show-toplevel")).resolve(strict=True) != root:
        raise Refused("SDD: select the exact worktree root")
    if Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True) != common:
        raise Refused("SDD: Git directory differs from the selected repository")
    metadata = Path(git("rev-parse", "--absolute-git-dir")).resolve(strict=True)
    if metadata.parent != common / "worktrees":
        raise Refused("SDD: expected a registered linked worktree")
    receipt = directory / (metadata.name + ".json")
    try:
        fd = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise Refused("SDD: expected a private coordinator record (0600)")
            raw = stream.read(16385)
            if len(raw) > 16384:
                raise Refused("SDD: oversized coordinator record")
            record = json.loads(raw, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError) as error:
        raise Refused("SDD: use audit until the coordinator records independent RED for "
                             + receipt.name) from error
    fields = {"schema_version", "root", "head", "task", "author_model", "tester_model",
              "red", "evidence_sha256"}
    if (not isinstance(record, dict) or set(record) != fields
            or type(record["schema_version"]) is not int or record["schema_version"] != 1
            or any(not isinstance(record[k], str) or not record[k].strip()
                   for k in fields - {"schema_version"})):
        raise Refused("SDD: invalid coordinator record schema")
    models = {record[key].strip().casefold() for key in ("author_model", "tester_model")}
    if (len(models) != 2 or "unknown" in models or record["red"] != "confirmed"
            or not re.fullmatch("[0-9a-f]{64}", record["evidence_sha256"])):
        raise Refused("SDD: independent RED evidence is incomplete")
    if record["root"] != str(root) or record["head"] != git("rev-parse", "--verify", "HEAD"):
        raise Refused("SDD: worktree or HEAD changed, verify independent tests again")
    if task is not None and record["task"] != task:
        raise Refused("SDD: coordinator record is for a different task")
    if model is not None and record["author_model"] != model:
        raise Refused("SDD: selected model differs from coordinator record")
    if validate_launch is not None:
        validate_launch(record["author_model"])
    if any(row[:1].islower() or row.startswith("S")
           for row in git("ls-files", "-v", "-z").split("\0")):
        raise Refused("SDD: use a full checkout without hidden index flags")
    if git("status", "--porcelain=v1", "--untracked-files=all", "--ignored=traditional",
           "--ignore-submodules=none"):
        raise Refused("SDD: worktree changed, preserve changes and recheck before writing")
    if not dry_run:
        # The coordinator serializes issuance. A second launcher must lose the
        # unlink race even if it already read the same authorization.
        try:
            if not os.path.samestat(info, receipt.lstat()):
                raise Refused("SDD: coordinator record changed during preflight")
            receipt.unlink()
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        except OSError as error:
            raise Refused("SDD: cannot consume this authorization; recheck with coordinator") from error


def check_models(record):
    authors = record["authors"]
    if not isinstance(authors, list) or not authors:
        raise Refused("Identify all significant authors, including test authors")
    models = set()
    for model in [*authors, record["reviewer"]]:
        if (not isinstance(model, str) or not model or model != model.strip()
                or not model.isprintable() or model.casefold() in models or model.casefold() == "unknown"):
            raise Refused("Expected distinct known authors and an independent reviewer")
        models.add(model.casefold())


def check_review_receipt(args, repo, head, changed):
    """Check a trusted coordinator's attestation, not its provenance."""
    name = args.review_receipt
    if Path(name).is_relative_to(repo):
        raise Refused("Keep the review receipt outside the release tree")
    record = json.loads(snapshot(name).decode("utf-8"), object_pairs_hook=unique_object)
    fields = {"schema_version", "base", "head", "verdict", "authors", "reviewer", "paths"}
    if (not isinstance(record, dict) or set(record) != fields
            or type(record["schema_version"]) is not int or record["schema_version"] != 1
            or record["base"] != args.base or record["head"] != head
            or record["verdict"] != "PASS"):
        raise Refused("Expected a passing review for this base and candidate")

    check_models(record)
    paths = record["paths"]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise Refused("Missing reviewed paths")
    reviewed = {p.encode("utf-8") for p in paths}
    actual = set(changed.removesuffix(b"\0").split(b"\0"))
    if not changed or len(reviewed) != len(paths) or reviewed != actual:
        raise Refused("Review all changed paths, including tests and deletions")


def release_changes(git, base, head):
    config = git("config", "--name-only", "--list", "-z").lower().split(b"\0")
    grafts = git("rev-parse", "--path-format=absolute", "--git-path", "info/grafts")
    if (git("rev-parse", "--is-shallow-repository") != b"false"
            or git("for-each-ref", "--count=1", "--format=%(refname)", "refs/replace/")
            or os.path.lexists(grafts) or b"extensions.partialclone" in config
            or any(key.startswith(b"remote.") and key.endswith(b".promisor") for key in config)):
        raise Refused("Use complete, unmodified Git history")
    if base == "ROOT":
        if git("rev-list", "--parents", "-n", "1", head) != head.encode():
            raise Refused("ROOT requires a parentless commit")
        return git("ls-tree", "-r", "--name-only", "-z", head)
    require_ancestor(git, base, head)
    return git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--ignore-submodules=none", "--name-only", "-z", base, head, "--")


def release(args):
    repo = args.repo.resolve(strict=True)
    git = git_reader(repo)
    head = git("rev-parse", "--verify", "HEAD").decode("ascii")
    if args.reviewed != head or args.tested != head:
        raise Refused("Verify tests and review for the exact release commit")
    if args.pr_head is not None or args.integration_tree is not None:
        parents = git("rev-list", "--parents", "-n", "1", head).decode().split()
        tree = git("rev-parse", "--verify", head + "^{tree}").decode()
        if parents != [head, args.base, args.pr_head] or tree != args.integration_tree:
            raise Refused("Merge parents or integration tree changed")
    changed = release_changes(git, args.base, head)
    check_review_receipt(args, repo, head, changed)
    if any(row[:1].islower() or row.startswith(b"S")
           for row in git("ls-files", "-v", "-z").split(b"\0")):
        raise Refused("Use a full checkout without hidden index flags")
    if git("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"):
        raise Refused("Preserve local changes and use a clean release tree")
    if git("rev-parse", "--verify", "HEAD").decode("ascii") != head:
        raise Refused("HEAD changed during verification")
    print(head)


TEXT_LIMIT = 1 << 20


def snapshot(name, *, private=False):
    path = Path(name)
    if not path.is_absolute() or os.path.realpath(name, strict=True) != name:
        raise Refused("Use an absolute canonical document path without symlinks")
    with open(path, "rb", opener=lambda p, flags: os.open(
            p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
        before = os.fstat(src.fileno())
        if private and (before.st_uid != os.getuid() or before.st_nlink != 1
                        or stat.S_IMODE(before.st_mode) != 0o600):
            raise Refused("Expected a private owner-only record")
        if not stat.S_ISREG(before.st_mode) or before.st_size > TEXT_LIMIT:
            raise Refused("Expected a regular document up to 1 MiB")
        data = src.read(TEXT_LIMIT + 1)
        after = path.lstat()
    if (not os.path.samestat(before, after) or len(data) != before.st_size
            or before.st_ctime_ns != after.st_ctime_ns or os.path.realpath(name, strict=True) != name):
        raise Refused("Document changed during verification")
    if b"\0" in data:
        raise Refused("Expected UTF-8 text without NUL")
    data.decode("utf-8")
    return data


def text_pin(task, name, data):
    if not task.strip():
        raise Refused("Provide a task ID")
    identity = json.dumps(["exact-text-v1", task, name], ensure_ascii=True).encode()
    return hashlib.sha256(identity + b"\0" + data).hexdigest()


def publish_once(path, data):
    # Publish once, never replace another coordinator's plan.
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            pass


def project_identity(root):
    if not root or os.path.realpath(root, strict=True) != root:
        raise Refused("Check the project root")
    config = json.loads(snapshot(str(Path(root) / ".AI/project.json")),
                        object_pairs_hook=unique_object)
    project = config["project_id"]
    if str(uuid.UUID(str(project))) != project:
        raise Refused("Check project identity")

    return project


def private_directory(project, leaf, create):
    directory = Path.home()
    if not directory.is_absolute() or os.path.realpath(directory, strict=True) != str(directory):
        raise Refused("Check the coordinator home")
    for part in (".local", "state", "ai-toolkit", "projects", project, leaf):
        directory /= part
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        try:
            info = directory.lstat()
        except FileNotFoundError:
            if not create:
                return None
            raise
        if not stat.S_ISDIR(info.st_mode):
            raise Refused("Invalid local state directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise Refused("Check private permissions on the state directory")

    return directory


def positive_number(value):
    if type(value) is not int or not 1 <= value <= 10**9:
        raise Refused("Expected a positive integer up to 1000000000")
    return value


def decimal_number(text):
    if not re.fullmatch(r"[1-9][0-9]{0,9}", text):
        raise Refused("Use positive decimal integers")
    return positive_number(int(text))


def identifier(value, limit):
    if (not isinstance(value, str) or not 0 < len(value) <= limit
            or not value.isprintable() or value != value.strip()):
        raise Refused("Invalid goal ID or decision reference")
    return value


def round_history(path, identity):
    try:
        path.lstat()
    except FileNotFoundError:
        return []
    history = json.loads(snapshot(str(path), private=True), object_pairs_hook=unique_object)
    if (not isinstance(history, dict) or set(history) != {*identity, "schema_version", "rounds"}
            or type(history["schema_version"]) is not int or history["schema_version"] not in (1, 2)
            or any(history[k] != v for k, v in identity.items())
            or not isinstance(history["rounds"], list) or not history["rounds"]):
        raise Refused("Check the original goal, review kind and history")
    if check_tracking(history["rounds"]) != history["schema_version"]:
        raise Refused("Review history version mismatch")
    return history["rounds"]


def decision(args, identity, number, minutes):
    if args.approval is None:
        return None
    if Path(args.approval).is_relative_to(args.root):
        raise Refused("Keep the decision outside the project")
    record = json.loads(snapshot(args.approval, private=True), object_pairs_hook=unique_object)
    expected = dict(identity, source="user", round=number, candidate=args.candidate,
                    estimate_minutes=minutes)
    if (not isinstance(record, dict) or set(record) != {*expected, "decision_ref"}
            or type(record["round"]) is not int
            or type(record["estimate_minutes"]) is not type(minutes)
            or any(record[k] != v for k, v in expected.items())):
        raise Refused("A separate user decision for this round and candidate is required")
    return identifier(record["decision_ref"], 1024)


def check_rounds(kind, rounds):
    """Replay the same policy for stored entries and the proposed reservation."""
    limit = 4 if kind == "sdd" else 2
    references = set()
    baseline = approved = None
    for index, row in enumerate(rounds, 1):
        if (not isinstance(row["candidate"], str)
                or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", row["candidate"])):
            raise Refused("Expected a complete candidate hash in each review round")
        minutes = row["estimate_minutes"]
        if minutes is not None:
            positive_number(minutes)
        if index == 1:
            baseline = approved = minutes
        if (minutes is None) != (baseline is None):
            raise Refused("Keep estimates consistent with the first review")
        growth = minutes is not None and 2 * minutes > 3 * baseline and minutes > approved
        ref = row["decision_ref"]
        if index > limit or growth:
            if ref is None:
                raise Refused("Stop: review limit or estimate exceeded; request a user decision")
            if identifier(ref, 1024) in references:
                raise Refused("A previous user decision cannot authorize another round")
            references.add(ref)
            if growth:
                approved = minutes
        elif ref is not None:
            raise Refused("Unexpected decision for a round within budget")


def exact_keys(obj, names):
    if not isinstance(obj, dict) or set(obj) != set(names):
        raise Refused("Unexpected JSON fields")


def digest(value, *, git=False):
    pattern = r"[0-9a-f]{40}(?:[0-9a-f]{24})?" if git else r"[0-9a-f]{64}"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise Refused("Invalid revision or digest")
    return value


TRACKED = {"request_id", "actor", "state", "evidence_sha256"}
PART_RESULTS = ("PASS", "NEEDS_FIX")


def check_tracking(rows):
    seen = set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise Refused("Invalid history record")
        fields = {"candidate", "estimate_minutes", "decision_ref"}
        if "request_id" not in row:
            exact_keys(row, fields)
            if seen:
                raise Refused("Use a tracked review for this goal")
            continue
        exact_keys(row, fields | TRACKED | ({"parts"} if "parts" in row else set()))
        key = identifier(row["request_id"], 256)
        identifier(row["actor"], 256)
        if key in seen:
            raise Refused("Duplicate request; consult review-status")
        seen.add(key)
        state = row["state"]
        if state == "reserved":
            if i != len(rows) - 1 or row["evidence_sha256"] is not None:
                raise Refused("Resolve the pending review before another launch")
        else:
            if state not in (*PART_RESULTS, "ABORTED"):
                raise Refused("Unknown review outcome")
            digest(row["evidence_sha256"])
        if "parts" in row:
            parts = row["parts"]
            if not isinstance(parts, dict) or not 1 <= len(parts) <= 128:
                raise Refused("Invalid review parts")
            for part, result in parts.items():
                identifier(part, 256)
                if result is not None:
                    exact_keys(result, ("verdict", "evidence_sha256"))
                    if result["verdict"] not in PART_RESULTS:
                        raise Refused("Invalid part outcome")
                    digest(result["evidence_sha256"])
                if state in PART_RESULTS and (result is None or
                        (state == "PASS" and result["verdict"] != "PASS")):
                    raise Refused("Review all parts before the integrated verdict")
    return 2 if seen else 1


def store_rounds(directory, fd, path, identity, rounds):
    version = check_tracking(rounds)
    check_rounds(identity["kind"], rounds)
    raw = json.dumps(dict(identity, schema_version=version, rounds=rounds)).encode()
    if len(raw) > TEXT_LIMIT:
        raise Refused("Review history too large")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        try:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            os.fsync(fd)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


@contextmanager
def locked_history(args, goal, write=False):
    import fcntl

    if os.environ.get("AI_TOOLKIT_PROJECT_ROOT", args.root) != args.root:
        raise Refused("Use the project selected by the launcher")
    project = project_identity(args.root)
    identity = dict(project_id=project, goal=identifier(goal, 256), kind=args.kind)
    if (Path.home() / ".local/state/ai-toolkit/projects" / project / "review-rounds").is_relative_to(args.root):
        raise Refused("Keep the review history outside the project")
    directory = private_directory(project, "review-rounds", write)
    if directory is None:
        yield identity, []
        return
    path = directory / (hashlib.sha256(goal.encode()).hexdigest() + ".json")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Refused("Unsafe review directory")
        fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        rows = round_history(path, identity)
        check_rounds(args.kind, rows)
        original = json.dumps(rows) if write else None
        yield identity, rows
        if write and json.dumps(rows) != original:
            store_rounds(directory, fd, path, identity, rows)
    finally:
        os.close(fd)


def review_round(args):
    number = decimal_number(args.round)
    minutes = decimal_number(args.estimate_minutes) if args.estimate_minutes is not None else None
    if (args.actor is None) != (args.request_id is None) or (args.part and args.actor is None):
        raise Refused("Specify both request ID and actor for tracked reviews")
    output = dict(goal=args.goal, kind=args.kind, round=number, dry_run=args.dry_run)
    with locked_history(args, args.goal, not args.dry_run) as (identity, rows):
        if number != len(rows) + 1:
            raise Refused(f"Expected review round {len(rows) + 1}")
        row = dict(candidate=args.candidate, estimate_minutes=minutes,
                   decision_ref=decision(args, identity, number, minutes))
        if args.request_id is not None:
            tracked = dict(request_id=args.request_id, actor=args.actor,
                           candidate=args.candidate, state="reserved")
            output.update(tracked)
            row.update(tracked, evidence_sha256=None)
            if args.part:
                if len(set(args.part)) != len(args.part):
                    raise Refused("Duplicate part")
                row["parts"] = dict.fromkeys(args.part)
        rows.append(row)
        check_tracking(rows)
        check_rounds(args.kind, rows)
    print(json.dumps(output))


def finish_request(args, number, row):
    if number != decimal_number(args.round) or row["candidate"] != args.candidate:
        raise Refused("Review identity mismatch")
    evidence = digest(args.evidence_sha256)
    if args.part is not None:
        if (row["state"] != "reserved" or args.part not in row.get("parts", {})
                or args.verdict not in PART_RESULTS):
            raise Refused("Invalid or closed review part")
        result = dict(verdict=args.verdict, evidence_sha256=evidence)
        if row["parts"][args.part] not in (None, result):
            raise Refused("Part already recorded")
        row["parts"][args.part] = result
    elif row["state"] == "reserved":
        row.update(state=args.verdict, evidence_sha256=evidence)
    elif (row["state"], row["evidence_sha256"]) != (args.verdict, evidence):
        raise Refused("Review already closed")


def review_request(args):
    write = args.action == "review-finish"
    request = identifier(args.request_id, 256)
    with locked_history(args, args.goal, write) as (_, rows):
        for number, row in enumerate(rows, 1):
            if row.get("request_id") == request:
                if write:
                    finish_request(args, number, row)
                result = dict(goal=args.goal, kind=args.kind, round=number,
                              candidate=row["candidate"])
                result.update({k: row[k] for k in TRACKED})
                if "parts" in row:
                    result["parts"] = row["parts"]
                break
        else:
            raise Refused("Unknown review request")
    print(json.dumps(result, sort_keys=True))


def read_json(name):
    raw = snapshot(name)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object), raw


def review_manifest(name):
    doc, _ = read_json(name)
    exact_keys(doc, ("schema_version", "project_id", "goal_id", "criteria_sha256", "target", "repos"))
    if (type(doc["schema_version"]) is not int or doc["schema_version"] != 1
            or str(uuid.UUID(str(doc["project_id"]))) != doc["project_id"]):
        raise Refused("Invalid project or manifest version")
    identifier(doc["goal_id"], 256)
    identifier(doc["target"], 256)
    digest(doc["criteria_sha256"])
    repos = doc["repos"]
    if not isinstance(repos, list) or not 1 <= len(repos) <= 128:
        raise Refused("Expected 1 to 128 components")
    seen = set()
    changed = {}
    observed = {}
    for item in repos:
        exact_keys(item, ("repo_id", "base", "head", "role", "inputs_sha256"))
        key = identifier(item["repo_id"], 256)
        base = digest(item["base"], git=True)
        head = digest(item["head"], git=True)
        expected = "pinned" if base == head else "changed"
        if key in seen or len(base) != len(head) or item["role"] != expected:
            raise Refused("Duplicate component or invalid role")
        seen.add(key)
        if expected == "changed":
            changed[key] = head
        observed[key] = dict(head=head, inputs_sha256=digest(item["inputs_sha256"]))
    if not changed:
        raise Refused("No changed components")
    repos.sort(key=lambda r: r["repo_id"])
    payload = json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return doc, hashlib.sha256(payload).hexdigest(), changed, observed


def review_snapshot(args):
    doc, sid, changed, expected = review_manifest(args.manifest)
    if args.action == "release-set":
        with locked_history(args, doc["goal_id"]) as (identity, rows):
            if (identity["project_id"] != doc["project_id"] or args.snapshot_id != sid
                    or not rows or rows[-1].get("request_id") != args.request_id
                    or rows[-1]["candidate"] != sid or rows[-1]["state"] != "PASS"):
                raise Refused("Require the latest passing review of this exact snapshot")
            observed, _ = read_json(args.observed)
            integration, raw = read_json(args.integration)
            exact_keys(integration, ("snapshot_id", "verdict", "changed"))
            if (observed != expected or integration["snapshot_id"] != sid
                    or integration["verdict"] != "PASS"
                    or hashlib.sha256(raw).hexdigest() != rows[-1]["evidence_sha256"]):
                raise Refused("Snapshot, deployment inputs or integration result changed")
            reports = integration["changed"]
            exact_keys(reports, changed)
            for key, head in changed.items():
                entry = reports[key]
                exact_keys(entry, ("head", "ci_sha256", "review_sha256"))
                if entry["head"] != head:
                    raise Refused("Evidence for a different component revision")
                digest(entry["ci_sha256"])
                digest(entry["review_sha256"])
    print(json.dumps(dict(snapshot_id=sid)))


def git_reader(repo):
    """Bound reads from an operator-selected trusted Git checkout."""
    import select
    import time

    env = git_environment()
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

    def git(*argv, patch=False):
        command = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                   "-c", "core.quotePath=true", "-C", str(repo), *argv]
        if "--name-only" not in argv and not patch:
            return subprocess.check_output(command, env=env, stderr=subprocess.PIPE,
                                           timeout=20).rstrip(b"\n")
        remaining = (32 if patch else 1) * TEXT_LIMIT
        deadline = time.monotonic() + 20
        result = hashlib.sha256() if patch else bytearray()
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, bufsize=0) as proc:
            try:
                while True:
                    wait = deadline - time.monotonic()
                    if wait <= 0 or not select.select([proc.stdout], [], [], wait)[0]:
                        raise Refused("Git diff timed out")
                    block = os.read(proc.stdout.fileno(), min(65536, remaining + 1))
                    if not block:
                        break
                    remaining -= len(block)
                    if remaining < 0:
                        raise Refused("Git diff exceeds review limits")
                    if patch:
                        result.update(block)
                    else:
                        result.extend(block)
                if proc.wait(timeout=max(0, deadline - time.monotonic())):
                    raise Refused("Cannot read Git diff")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        return result.hexdigest() if patch else bytes(result)

    if os.fsdecode(git("rev-parse", "--show-toplevel")) != str(repo):
        raise Refused("Select the repository root")
    return git


def require_ancestor(git, ancestor, head):
    if (ancestor == head or not re.fullmatch("[0-9a-f]{%d}" % len(head), ancestor)
            or git("rev-parse", "--verify", ancestor + "^{commit}") != ancestor.encode()):
        raise Refused("Select a full ancestor commit")
    git("merge-base", "--is-ancestor", ancestor, head)


def verify_packet(args, packet):
    fields = {"authors", "reviewer", "route_ready"}
    options = (args.repo, args.repo_id, args.head, args.base, args.baseline)
    if not any(x is not None for x in options) and args.previous_snapshot is None:
        exact_keys(packet, fields)
        return
    if not all(options):
        raise Refused("Provide all component arguments")
    if args.previous_snapshot is not None:
        fields.add("previous")
    exact_keys(packet, fields | {"repo_id", "paths", "diff_sha256", "evidence"})
    if identifier(packet["repo_id"], 256) != args.repo_id:
        raise Refused("Unexpected repository")
    git = git_reader(Path(args.repo).resolve(strict=True))
    head = digest(args.head, git=True)
    if git("rev-parse", "--verify", "HEAD") != head.encode():
        raise Refused("Stale candidate")
    start = digest(args.base, git=True)
    if args.previous_snapshot is not None:
        prev = packet["previous"]
        exact_keys(prev, ("snapshot_id", "head", "coverage_ref"))
        if digest(prev["snapshot_id"]) != args.previous_snapshot:
            raise Refused("Previous snapshot mismatch")
        identifier(prev["coverage_ref"], 1024)
        start = digest(prev["head"], git=True)
        require_ancestor(git, args.base, start)
    changed = release_changes(git, start, head)
    if args.baseline != args.base:
        require_ancestor(git, args.base, digest(args.baseline, git=True))
        require_ancestor(git, args.baseline, head)
    evidence = packet["evidence"]
    if not isinstance(evidence, list) or len(evidence) != 2:
        raise Refused("Require baseline and candidate evidence")
    expected = {"baseline": args.baseline, "candidate": head}
    for item in evidence:
        exact_keys(item, ("role", "revision", "digest"))
        if item["revision"] != expected.pop(item["role"]):
            raise Refused("Evidence for a different revision")
        digest(item["digest"])
    paths = packet["paths"]
    if not changed or not isinstance(paths, list):
        raise Refused("Invalid packet paths")
    actual = set(changed.decode("utf-8").removesuffix("\0").split("\0"))
    for name in [*paths, *actual]:
        if (not isinstance(name, str) or not name or name.startswith("/") or "\0" in name
                or any(x in ("", ".", "..") for x in name.split("/"))):
            raise Refused("Unsafe packet path")
    supplied = set(paths)
    if len(supplied) != len(paths):
        raise Refused("Duplicate packet paths")
    if actual != supplied:
        raise Refused(json.dumps(dict(missing=sorted(actual - supplied), extra=sorted(supplied - actual))))
    patch = git("diff", "--no-color", "--binary", "--full-index", "--no-ext-diff",
                "--no-textconv", "--no-renames", "--ignore-submodules=none", start, head, "--",
                patch=True)
    if patch != packet["diff_sha256"] or git("rev-parse", "--verify", "HEAD") != head.encode():
        raise Refused("Patch or candidate changed")


def review_preflight(args):
    packet, _ = read_json(args.packet)
    if not isinstance(packet, dict) or packet.get("route_ready") is not True:
        raise Refused("Verify the independent route before starting")
    check_models(packet)
    verify_packet(args, packet)
    print(json.dumps({"ready": True}))


def registered_text(task, planned=None):
    """Only the project launcher supplies the identity for automatic checks."""
    root = os.environ.get("AI_TOOLKIT_PROJECT_ROOT")
    if root is None:
        return None
    project = project_identity(root)
    directory = private_directory(project, "exact-text", planned is not None)
    if directory is None:
        return None
    path = directory / (hashlib.sha256(task.encode()).hexdigest() + ".json")
    if planned is not None:
        name, pin = planned
        data = json.dumps(dict(project=project, task=task, file=name, pin=pin)).encode()
        publish_once(path, data)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if planned is None:
            return None
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise Refused("Check private permissions on the text plan")
    raw = snapshot(str(path))
    record = read_object(raw)
    if (set(record) != {"project", "task", "file", "pin"}
            or record["project"] != project or record["task"] != task):
        raise Refused("Check the registered project and task")
    stored = record["file"], record["pin"]
    if planned is not None and stored != planned:
        raise Refused("A different replacement is already registered for this task")
    return stored, path.with_suffix(".verified"), hashlib.sha256(raw).hexdigest().encode()


def confirm_text(path, digest):
    publish_once(path, digest)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or snapshot(str(path)) != digest):
        raise Refused("Check the local completion receipt")


def plan_text(args):
    # Even fully escaped UTF-8 replacements fit with room for JSON syntax.
    limit = 13 * TEXT_LIMIT
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit:
        raise Refused("Replacement request too large")
    change = read_object(raw, allow_spaces=True)
    if set(change) != {"old", "new"} or change["old"] == change["new"]:
        raise Refused("Specify distinct old and new text")
    data = snapshot(args.file)
    if hashlib.sha256(data).hexdigest() != args.source_sha256:
        raise Refused("Source changed; review the original again")
    old, new = change["old"].encode(), change["new"].encode()
    pos = data.find(old)
    if pos < 0 or data.find(old, pos + 1) >= 0:
        raise Refused("Specify a single unambiguous occurrence")
    if len(data) - len(old) + len(new) > TEXT_LIMIT:
        raise Refused("Expected result exceeds 1 MiB")
    pin = text_pin(args.task, args.file, data.replace(old, new, 1))
    registered_text(args.task, (args.file, pin))
    print(pin)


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
    if args.text_pin is not None:
        fields.add("text_file")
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
    result = {"coverage": report["coverage"], "cleanup": receipt["cleanup"]}
    registered = registered_text(args.task)
    expected = registered[0] if registered else None
    if args.text_pin is not None:
        explicit = receipt["text_file"], args.text_pin
        if expected is not None and expected != explicit:
            raise Refused("Explicit replacement differs from the registered plan")
        expected = explicit
    if expected is not None:
        name, pin = expected
        if text_pin(args.task, name, snapshot(name)) != pin:
            raise Refused("Document differs from the planned replacement")
        if registered:
            confirm_text(registered[1], registered[2])
        result["text"] = "exact"
    print(json.dumps(result))


class ActionParser(argparse.ArgumentParser):
    def error(self, message):
        # Both subparser errors and leftover arguments can echo sensitive paths.
        if sys.argv[1:2] and (sys.argv[1].startswith("review-") or sys.argv[1] in ("release", "release-set")):
            self.exit(2, "Invalid arguments; see command help\n")
        super().error(message)


def main():
    parser = ActionParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    def subcommand(name, project=False):
        command = actions.add_parser(name, allow_abbrev=False)
        if project:
            command.add_argument("--root", required=True)
            command.add_argument("--kind", choices=("sdd", "review"), required=True)
            if name != "release-set":
                command.add_argument("--goal", required=True)
            command.add_argument("--request-id", required=name != "review-round")
        return command

    check_round = subcommand("review-round", project=True)
    check_round.add_argument("--actor")
    check_round.add_argument("--part", action="append")
    subcommand("review-status", project=True)
    conclude = subcommand("review-finish", project=True)
    conclude.add_argument("--round", required=True)
    conclude.add_argument("--candidate", required=True)
    conclude.add_argument("--verdict", choices=(*PART_RESULTS, "ABORTED"), required=True)
    conclude.add_argument("--evidence-sha256", required=True)
    conclude.add_argument("--part")
    subcommand("review-snapshot").add_argument("--manifest", required=True)
    bundle = subcommand("release-set", project=True)
    for option in ("manifest", "snapshot-id", "observed", "integration"):
        bundle.add_argument("--" + option, required=True)
    before = subcommand("review-preflight")
    before.add_argument("--packet", required=True)
    for option in ("repo", "repo-id", "base", "head", "baseline", "previous-snapshot"):
        before.add_argument("--" + option)
    check_round.add_argument("--round", required=True)
    check_round.add_argument("--candidate", required=True)
    check_round.add_argument("--estimate-minutes")
    check_round.add_argument("--approval")
    check_round.add_argument("--dry-run", action="store_true")
    check_write = actions.add_parser("write", allow_abbrev=False)
    check_write.add_argument("--worktree", type=Path, required=True)
    check_write.add_argument("--task", required=True)
    check_write.add_argument("--model", required=True)
    check_write.add_argument("--dry-run", action="store_true")
    check_mail = actions.add_parser("mail", allow_abbrev=False)
    check_mail.add_argument("--proofread-sha256", required=True)
    check_release = actions.add_parser("release", allow_abbrev=False)
    check_release.add_argument("--repo", type=Path, required=True)
    check_release.add_argument("--pr-head")
    check_release.add_argument("--integration-tree")
    check_release.add_argument("--tested", required=True)
    check_release.add_argument("--reviewed", required=True)
    check_release.add_argument("--base", required=True)
    check_release.add_argument("--review-receipt", required=True)
    check_finish = actions.add_parser("finish", allow_abbrev=False)
    check_finish.add_argument("--text-pin")
    plan = actions.add_parser("plan-text", allow_abbrev=False)
    plan.add_argument("--task", required=True)
    plan.add_argument("--file", required=True)
    plan.add_argument("--source-sha256", required=True)
    check_finish.add_argument("--task", required=True)
    check_finish.add_argument("--ledger", type=Path, required=True)
    check_finish.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if args.action.startswith("review-") or args.action in ("release-set", "release"):
        flags = [x.partition("=")[0] for x in sys.argv[2:] if x.startswith("--")
                 and not (args.action == "review-round" and x.partition("=")[0] == "--part")]
        if len(set(flags)) != len(flags):
            parser.error("Repeated option")
    try:
        {"write": write, "mail": mail, "release": release, "finish": finish,
         "plan-text": plan_text, "review-round": review_round,
         "review-status": review_request, "review-finish": review_request,
         "review-snapshot": review_snapshot, "release-set": review_snapshot,
         "review-preflight": review_preflight}[args.action](args)
        return 0
    except Refused as error:
        print(error, file=sys.stderr)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError,
            ImportError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        print(f"{args.action}: check input, required files and permissions", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
