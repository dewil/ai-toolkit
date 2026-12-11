#!/usr/bin/env python3
"""Install and verify a local, pinned AI Toolkit tool generation on POSIX."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile

# Reuse the manifest grammar and durability helpers from the trusted sibling.
spec = importlib.util.spec_from_file_location(
    "toolkit_bootstrap", Path(__file__).with_name("ai-bootstrap.py"),
)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
Invalid = bootstrap.Invalid
RECEIPT = "receipt.json"
HEX_REVISION = re.compile(r"[0-9a-f]{40}")
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
SKILL_CODE = {".py", ".sh", ".bash", ".js", ".mjs"}


def tool_path(path):
    bootstrap.safe_relative(path)
    return path.startswith("scripts/") or (
        path.startswith("skills/") and PurePosixPath(path).suffix in SKILL_CODE
    )


def has_marker(directory):
    for marker in (".obsidian", ".stfolder", ".git", ".AI/project.json"):
        try:
            os.stat(marker, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        return True
    return False


@contextlib.contextmanager
def tool_store(create=False):
    value = os.environ.get("XDG_DATA_HOME")
    data_home = Path(value) if value else Path.home() / ".local" / "share"
    root = data_home / "ai-toolkit" / "tools"
    if not root.is_absolute() or ".." in root.parts:
        raise Invalid("The local tool store needs an absolute, normalized path")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    directory = os.open("/", flags)
    try:
        for component in root.parts[1:]:
            if has_marker(directory):
                raise Invalid("The local tool store must be outside project and sync trees")
            try:
                child = os.open(component, flags, dir_fd=directory)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
            if os.fstat(directory).st_uid not in (0, os.getuid()):
                raise Invalid("Unsafe owner in the tool store path")
        info = os.fstat(directory)
        if has_marker(directory) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Invalid("The local tool store must be a private directory outside the vault")
        # A directory handle holds the destination even if a path component is
        # renamed after preflight. This first adapter is Linux-only.
        yield Path(f"/proc/self/fd/{directory}")
    finally:
        os.close(directory)


def private(path, kind, modes):
    info = path.lstat()
    matches = stat.S_ISDIR(info.st_mode) if kind == "dir" else stat.S_ISREG(info.st_mode)
    if (not matches or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) not in modes
            or kind == "file" and info.st_nlink != 1):
        raise Invalid(f"Unsafe tool store {kind}: {path.name}")
    return info


def source_package(repo, revision):
    if (not repo.is_absolute() or repo.resolve(strict=True) != repo or not repo.is_dir()
            or repo.stat().st_uid not in (0, os.getuid())):
        raise Invalid("Choose an existing, absolute trusted Git repository")
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "--literal-pathspecs", "-c", "core.fsmonitor=false",
             "-c", "core.hooksPath=" + os.devnull, "-C", str(repo), *args],
            env=env, stderr=subprocess.PIPE, timeout=15,
        )

    if git("rev-parse", "--verify", f"{revision}^{{commit}}").strip().decode() != revision:
        raise Invalid("The revision must identify an exact Git commit")

    def read(rel):
        raw = git("ls-tree", "-l", "-z", "--full-tree", revision, "--", rel)
        if raw.count(b"\x00") != 1:
            raise Invalid(f"Missing or ambiguous Git object: {rel}")
        header, name = raw[:-1].split(b"\t", 1)
        mode, kind, oid, size = header.split()
        if (name != rel.encode() or kind != b"blob" or mode not in (b"100644", b"100755")
                or int(size) > bootstrap.MAX_FILE):
            raise Invalid(f"Invalid Git file: {rel}")
        body = git("cat-file", "blob", oid.decode())
        if len(body) != int(size) or bootstrap.blob(body).encode() != oid:
            raise Invalid(f"Git file verification failed: {rel}")
        return body, 0o500 if mode == b"100755" else 0o400

    manifest, _ = read("manifest.yaml")
    sections = bootstrap.manifest(manifest.decode())
    paths = sorted({path for section in sections.values() for path in section if tool_path(path)})
    bootstrap.validate_paths(paths)
    if not paths:
        raise Invalid("Manifest selects no tools")
    files = {}
    total = len(manifest)
    for path in paths:
        data, mode = read(path)
        total += len(data)
        if total > bootstrap.MAX_PACKAGE:
            raise Invalid("Tool package is too large")
        files[path] = data, mode
    receipt = {
        "schema_version": 1,
        "revision": revision,
        "manifest_sha256": bootstrap.sha(manifest),
        "files": {p: {"sha256": bootstrap.sha(data), "mode": mode}
                  for p, (data, mode) in files.items()},
    }
    return files, receipt


def unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise Invalid("Duplicate key in tool receipt")
        data[key] = value
    return data


def raise_io(error):
    raise error


def verify(root, revision):
    generation = root / revision
    private(generation, "dir", {0o500})
    index = generation / RECEIPT
    if private(index, "file", {0o400}).st_size > bootstrap.MAX_FILE:
        raise Invalid("Tool receipt is too large")
    receipt = json.loads(index.read_bytes(), object_pairs_hook=unique_keys)
    if (not isinstance(receipt, dict) or set(receipt) != {
            "schema_version", "revision", "manifest_sha256", "files"}
            or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["revision"] != revision
            or not HEX_DIGEST.fullmatch(str(receipt["manifest_sha256"]))):
        raise Invalid("Invalid tool receipt")
    files = receipt["files"]
    if not isinstance(files, dict) or not files:
        raise Invalid("Invalid tool file index")
    bootstrap.validate_paths(files)
    expected_dirs = set()
    for path, entry in files.items():
        if (not tool_path(path) or not isinstance(entry, dict) or set(entry) != {"sha256", "mode"}
                or not HEX_DIGEST.fullmatch(str(entry["sha256"]))
                or entry["mode"] not in (0o400, 0o500)):
            raise Invalid("Invalid indexed tool")
        expected_dirs.update(p.as_posix() for p in PurePosixPath(path).parents if p.parts)
    found = set()
    total = 0
    for where, dirs, names in os.walk(generation, followlinks=False, onerror=raise_io):
        folder = Path(where)
        for name in dirs:
            child = folder / name
            if child.relative_to(generation).as_posix() not in expected_dirs:
                raise Invalid("Unexpected directory in tool generation")
            private(child, "dir", {0o500})
        for name in names:
            child = folder / name
            path = child.relative_to(generation).as_posix()
            if path == RECEIPT:
                continue
            entry = files.get(path)
            if entry is None:
                raise Invalid("Unexpected file in tool generation")
            info = private(child, "file", {entry["mode"]})
            total += info.st_size
            if info.st_size > bootstrap.MAX_FILE or total > bootstrap.MAX_PACKAGE:
                raise Invalid("Installed tool package is too large")
            if bootstrap.sha(child.read_bytes()) != entry["sha256"]:
                raise Invalid(f"Installed tool hash mismatch: {path}")
            found.add(path)
    if found != set(files):
        raise Invalid("Incomplete tool generation")
    return receipt


@contextlib.contextmanager
def install_lock(root):
    path = root / ".install.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise Invalid("Unsafe installation lock")
        fcntl.flock(stream, fcntl.LOCK_EX)
        if any(path.name.startswith(".install-") for path in root.iterdir()):
            print("ai-toolkit: inactive staging directories retained for inspection", file=sys.stderr)
        yield


def install(root, repo, revision):
    files, receipt = source_package(repo, revision)
    generation = root / revision
    with install_lock(root):
        if os.path.lexists(generation):
            if verify(root, revision) != receipt:
                raise Invalid("Existing tool generation disagrees with the trusted source")
            return "up-to-date", receipt
        stage = Path(tempfile.mkdtemp(prefix=".install-", dir=root))
        try:
            for path, (data, mode) in files.items():
                target = stage / path
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                bootstrap.atomic_bytes(target, data, mode)
            bootstrap.atomic_bytes(stage / RECEIPT, bootstrap.encoded(receipt), 0o400)
            for where, _, _ in os.walk(stage, topdown=False):
                os.chmod(where, 0o500)
                bootstrap.sync_dir(Path(where))
            stage.rename(generation)
            bootstrap.sync_dir(root)
        finally:
            if stage.is_dir():
                for where, _, _ in os.walk(stage):
                    os.chmod(where, 0o700)
                shutil.rmtree(stage)
    return "installed", receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("install", help="prepare a pinned local generation")
    prepare.add_argument("--source-repo", type=Path, required=True)
    check = commands.add_parser("verify", help="verify an installed generation")
    for command in (prepare, check):
        command.add_argument("--revision", required=True)
    args = parser.parse_args(argv)
    try:
        if not HEX_REVISION.fullmatch(args.revision):
            raise Invalid("--revision requires a 40-character lowercase Git commit")
        installing = args.command == "install"
        with tool_store(create=installing) as root:
            if installing:
                status, receipt = install(root, args.source_repo, args.revision)
            else:
                status, receipt = "ok", verify(root, args.revision)
        print(json.dumps({"status": status, "revision": args.revision,
                          "manifest_sha256": receipt["manifest_sha256"],
                          "files": len(receipt["files"])}))
        return 0
    except (OSError, ValueError, UnicodeError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"ai-toolkit: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
