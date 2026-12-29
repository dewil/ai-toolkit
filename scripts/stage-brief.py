#!/usr/bin/env python3
"""Opt-in local handoff of a manually anonymized, accepted milestone."""
import argparse
from datetime import date
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid


LIMIT = 16 * 1024
TEXT = {"project", "stage", "constraint", "choice", "risk", "personal", "others",
        "result", "environment", "unchecked", "basis"}
# Obvious leaks only. Human review of meaning and indirect identifiers is required.
PRIVATE = re.compile(
    r"[/\\@`]|\bwww\.|\b(?:token|password|api[_-]?key|secret)\s*[:=]|"
    r"\bbearer\s|-----BEGIN |\b(?:\d{1,3}\.){3}\d{1,3}\b", re.I)


def require(ok):
    if not ok:
        raise ValueError("Invalid input")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def parse(data):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(obj, dict))
    return obj


def version(obj):
    require(type(obj["schema_version"]) is int and obj["schema_version"] == 1)


def canonical(value, *, stage=False):
    require(isinstance(value, str))
    key = uuid.UUID(value)
    require(str(key) == value and (not stage or key.version == 4))
    return value


def read(path, private=True):
    require(path.is_absolute() and os.path.realpath(path, strict=True) == str(path))
    with open(path, "rb", opener=lambda p, flags: os.open(
            p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
        info = os.fstat(src.fileno())
        require(stat.S_ISREG(info.st_mode))
        if private:
            require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_nlink == 1)
        data = src.read(8 * LIMIT + 1)
        require(len(data) <= 8 * LIMIT)
        return parse(data)


def project(root):
    require(root and os.path.realpath(root, strict=True) == root)
    return canonical(read(Path(root) / ".AI/project.json", private=False)["project_id"])


def validate(raw):
    require(len(raw) <= LIMIT)
    obj = parse(raw)
    version(obj)
    require(set(obj) == TEXT | {"schema_version", "id", "revision", "accepted",
                                "event", "date", "publication"})
    canonical(obj["id"], stage=True)
    require(type(obj["revision"]) is int and 1 <= obj["revision"] <= 10**9)
    require(obj["accepted"] is True and obj["event"] in ("stage", "responsibility", "result"))
    require(obj["publication"] == "separate-approval")
    require(date.fromisoformat(obj["date"]).isoformat() == obj["date"])
    for key in TEXT:
        s = obj[key]
        require(isinstance(s, str) and 0 < len(s) <= 500 and s == s.strip()
                and s.isprintable() and not PRIVATE.search(s))
    return obj


def hc(*args):
    result = subprocess.run(["hc", *args], stdin=subprocess.DEVNULL,
                            capture_output=True, check=True, timeout=15)
    return parse(result.stdout)


def route(sender):
    config = read(Path.home() / ".config/ai-toolkit/portfolio" / (sender + ".json"))
    version(config)
    require(set(config) == {"schema_version", "enabled", "terminal", "recipient_project_id"})
    require(config["enabled"] is True and re.fullmatch("t[a-z0-9]+", config["terminal"]))
    recipient = canonical(config["recipient_project_id"])
    require(recipient != sender)
    return recipient, config["terminal"]


def verify_terminal(sender, target):
    recipient, terminal = target
    actual = hc("get", terminal)
    require(actual["address"] == terminal and project(actual["foreground"]["cwd"]) == recipient)
    require(route(sender) == target)


def queue(create):
    path = Path.home()
    require(path.is_absolute() and path.resolve(strict=True) == path)
    for name in (".local", "state", "ai-toolkit", "portfolio-v1"):
        path /= name
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        require(stat.S_ISDIR(path.lstat().st_mode))
    return path


def confirm_storage(folder, fd):
    # Commit the file entry, then every directory entry up to the durable HOME.
    # A previous interrupted attempt may already have created the whole chain.
    os.fsync(fd)
    home = Path.home()
    while folder != home:
        folder = folder.parent
        parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


class SyncUncertain(OSError):
    """The new state is visible, but persistence has not been confirmed."""


def save(path, record, fd):
    # Keep the original JSON bytes, including whitespace, for digest verification.
    data = json.dumps(record, ensure_ascii=False).encode()
    require(len(data) <= 8 * LIMIT)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
            try:
                confirm_storage(path.parent, fd)
            except OSError as error:
                raise SyncUncertain() from error
        finally:
            Path(out.name).unlink(missing_ok=True)


def summary(raw, state):
    obj = validate(raw)
    return dict(id=obj["id"], revision=obj["revision"],
                sha256=hashlib.sha256(raw).hexdigest(), state=state)


def load(path, sid):
    row = read(path)
    version(row)
    require(set(row) == {"schema_version", "sender", "recipient", "received", "pending"})
    require(canonical(row["sender"]) != canonical(row["recipient"]))
    previous = 0
    for field in ("received", "pending"):
        if row[field] is not None:
            obj = validate(row[field].encode())
            require(obj["id"] == sid)
            if field == "pending":
                require(obj["revision"] == previous + 1)
            previous = obj["revision"]
    require(previous > 0)
    return row


def handle(args, owner, sid, raw, target, folder, fd):
    path = folder / (sid + ".json")
    if os.path.lexists(path):
        row = load(path, sid)
        # A previous rename may be visible even though its directory sync failed.
        # Confirm it under the same lock before returning or advancing any state.
        confirm_storage(folder, fd)
    else:
        require(args.cmd == "submit" and not args.retry)
        row = dict(schema_version=1, sender=owner, recipient=target[0], received=None, pending=None)

    sender = row["sender"]
    pending = row["pending"]
    if args.cmd == "receive":
        require(row["recipient"] == owner)
        destination = route(sender)
        require(destination == (owner, os.environ.get("HC_TERMINAL_ID")))
        for field in ("pending", "received"):
            text = row[field]
            if text is None:
                continue
            data = text.encode()
            obj = validate(data)
            if str(obj["revision"]) != args.revision or hashlib.sha256(data).hexdigest() != args.sha256:
                continue
            verify_terminal(sender, destination)
            if field == "pending":
                row.update(received=text, pending=None)
                save(path, row, fd)
            return 0, obj
        raise ValueError("Invalid input")

    require(sender == owner)
    current = pending or row["received"]
    state = "pending" if pending else "received"
    if args.cmd == "status":
        return 0, summary(current.encode(), state)
    require(row["recipient"] == target[0])
    text = raw.decode("utf-8")
    if current == text and (not pending or not args.retry):
        return 0, summary(raw, state)
    info = summary(raw, "pending")
    if args.retry:
        require(pending == text)
    else:
        require(not pending)
        last = validate(current.encode())["revision"] if current else 0
        require(info["revision"] == last + 1)
        verify_terminal(sender, target)
        row["pending"] = text
        try:
            save(path, row, fd)
        except SyncUncertain:
            return 3, info
    try:
        verify_terminal(sender, target)
        # No client text, file path, project identity or commands in the terminal.
        notice = f"[stage-brief v1] id={sid} revision={info['revision']} sha256={info['sha256']}"
        require(hc("send", target[1], notice).get("started") is True)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, RecursionError):
        return 3, info
    return 0, info


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Check stage-brief arguments\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("submit", "status", "receive"):
        sub = actions.add_parser(cmd, allow_abbrev=False)
        sub.add_argument("--root", required=True)
        if cmd == "submit":
            sub.add_argument("--approved-sha256", required=True)
            sub.add_argument("--retry", action="store_true")
        else:
            sub.add_argument("--id", required=True)
        if cmd == "receive":
            sub.add_argument("--revision", required=True)
            sub.add_argument("--sha256", required=True)
    args = parser.parse_args()
    require(os.environ.get("AI_TOOLKIT_PROJECT_ROOT", args.root) == args.root)
    owner = project(args.root)
    raw = target = None
    if args.cmd == "submit":
        raw = sys.stdin.buffer.read(LIMIT + 1)
        require(hashlib.sha256(raw).hexdigest() == args.approved_sha256)
        sid = validate(raw)["id"]
        target = route(owner)
    else:
        sid = canonical(args.id, stage=True)
    require(not (Path.home() / ".local/state/ai-toolkit/portfolio-v1").is_relative_to(args.root))
    folder = queue(args.cmd == "submit")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        meta = os.fstat(fd)
        require(meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == 0o700)
        fcntl.flock(fd, fcntl.LOCK_EX)
        code, result = handle(args, owner, sid, raw, target, folder, fd)
    finally:
        os.close(fd)
    output = json.dumps(result, ensure_ascii=False)
    try:
        output.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        output = json.dumps(result)
    print(output)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            subprocess.SubprocessError):
        print("Check stage, approval, route and private state. Verify status before retry.", file=sys.stderr)
        sys.exit(2)
