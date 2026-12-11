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
import uuid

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


def verify(root, revision, generation=None):
    if generation is None:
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


def project_root(value):
    if value is not None:
        root = value.resolve(strict=True)
        if not root.is_dir():
            raise Invalid("Choose an existing project directory")
        return root
    cwd = Path.cwd().resolve()
    for root in (cwd, *cwd.parents):
        if os.path.lexists(root / bootstrap.PROJECT):
            return root
    raise Invalid("No project root; pass --root")


def project_record(root, relative):
    data = bootstrap.read_file(root, relative, max_bytes=bootstrap.MAX_FILE)
    if len(data) > bootstrap.MAX_FILE:
        raise Invalid("Project tool metadata is too large")
    result = json.loads(data, object_pairs_hook=unique_keys)
    if not isinstance(result, dict):
        raise Invalid("Invalid project tool metadata")
    return result


def project_identity(root):
    bootstrap.refuse_migration(root)
    if os.path.lexists(root / bootstrap.JOURNAL):
        raise Invalid("Project bootstrap has an unfinished operation")
    config = project_record(root, bootstrap.PROJECT)
    state = project_record(root, bootstrap.STATE)
    identity = config["project_id"]
    revision = state["source"]["commit_sha"]
    if str(uuid.UUID(identity)) != identity or state["project_id"] != identity:
        raise Invalid("Project identity differs from state")
    if not HEX_REVISION.fullmatch(str(revision)):
        raise Invalid("Project has no exact pinned revision")
    return identity, revision, state


def binding_path(store, root):
    return store / "bindings" / (bootstrap.sha(os.fsencode(root)) + ".json")


def read_binding(path):
    if private(path, "file", {0o600}).st_size > bootstrap.MAX_FILE:
        raise Invalid("Project tool binding is too large")
    value = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
    if (not isinstance(value, dict) or set(value) != {
            "schema_version", "root", "project_id", "revision", "allowed", "device", "inode"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or not isinstance(value["allowed"], list)
            or not all(isinstance(item, str) for item in value["allowed"])):
        raise Invalid("Invalid local project binding")
    return value


def project_exclusions(root):
    if not os.path.lexists(root / bootstrap.INTENT):
        return set()
    intent = project_record(root, bootstrap.INTENT)
    exclusions = set()
    for key in ("overrides", "skip_sync", "local_only"):
        entries = intent.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise Invalid("Invalid canon intent exclusion list")
        exclusions.update(entries)
    return exclusions


def validate_project_tool(root, state, receipt, path):
    if not tool_path(path) or not path.endswith(".py"):
        raise Invalid(f"Not a permitted Python tool: {path}")
    metadata = state["source_files"].get(path)
    installed = receipt["files"].get(path)
    if (metadata is None or installed is None or metadata.get("path") != bootstrap.destination(path)
            or metadata.get("sha256") != installed["sha256"]):
        raise Invalid(f"Tool does not match the project's pinned source: {path}")
    if path in project_exclusions(root):
        raise Invalid(f"Tool has a local override or exclusion: {path}")
    legacy = bootstrap.descriptor(root, metadata["path"])
    if legacy is not None and (legacy["kind"] != "file" or legacy["sha256"] != installed["sha256"]):
        raise Invalid(f"Legacy tool differs from the pinned source: {path}")


def bind_project(store, args):
    root = project_root(args.root)
    identity, revision, state = project_identity(root)
    if revision != args.revision:
        raise Invalid("Requested revision differs from project canon.state.json")
    receipt = verify(store, revision)
    if len(set(args.allow)) != len(args.allow):
        raise Invalid("Duplicate allowed tool")
    for path in args.allow:
        validate_project_tool(root, state, receipt, path)
    info = root.stat()
    record = {"schema_version": 1, "root": str(root), "project_id": identity,
              "revision": revision, "allowed": sorted(args.allow),
              "device": info.st_dev, "inode": info.st_ino}
    path = binding_path(store, root)
    with install_lock(store):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        private(path.parent, "dir", {0o700})
        if os.path.lexists(path) and read_binding(path) == record:
            status = "up-to-date"
        else:
            bootstrap.atomic_bytes(path, bootstrap.encoded(record))
            status = "bound"
    return {"status": status, "root": str(root), "revision": revision}


def run_tool(store, args):
    root = project_root(args.root)
    identity, revision, state = project_identity(root)
    path = binding_path(store, root)
    if not os.path.lexists(path):
        raise Invalid("Project has no local tool binding; run bind first")
    private(path.parent, "dir", {0o700})
    record = read_binding(path)
    info = root.stat()
    expected = (str(root), identity, revision, info.st_dev, info.st_ino)
    if tuple(record[key] for key in ("root", "project_id", "revision", "device", "inode")) != expected:
        raise Invalid("Local tool binding differs from the project root, ID or revision")
    tool = args.tool if "/" in args.tool else "scripts/" + args.tool
    if tool not in record["allowed"]:
        raise Invalid(f"Tool is outside the local project binding: {tool}")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    generation_fd = os.open(store / revision, flags)
    try:
        info = os.fstat(generation_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o500:
            raise Invalid("Unsafe tool generation directory")
        generation = Path(f"/proc/self/fd/{generation_fd}")
        receipt = verify(store, revision, generation)
        validate_project_tool(root, state, receipt, tool)
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith(("PYTHON", "LD_", "DYLD_")) and name not in ("BASH_ENV", "ENV")
        }
        env["AI_TOOLKIT_PROJECT_ROOT"] = str(root)
        forwarded = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
        command = [sys.executable, "-B", str(generation / tool), *forwarded]
        result = subprocess.run(command, env=env, pass_fds=(generation_fd,), check=False)
        return result.returncode if result.returncode >= 0 else 128 - result.returncode
    finally:
        os.close(generation_fd)


def plan_relocation(store, args):
    root = project_root(args.root)
    identity, revision, state = project_identity(root)
    receipt = verify(store, revision)
    exclusions = project_exclusions(root)
    files = []
    for path, entry in sorted(state["source_files"].items()):
        if not tool_path(path):
            continue
        target = bootstrap.destination(path)
        if entry["path"] != target or not HEX_DIGEST.fullmatch(str(entry["sha256"])):
            raise Invalid(f"Invalid managed tool record: {path}")
        mode = entry.get("mode")
        if mode not in ("100644", "100755"):
            raise Invalid(f"Invalid managed tool mode: {path}")
        expected = {"kind": "file", "sha256": entry["sha256"], "mode": int(mode, 8) & 0o777}
        old = bootstrap.descriptor(root, target)
        installed = receipt["files"].get(path)
        if path in exclusions:
            status = "excluded"
        elif not installed or installed["sha256"] != entry["sha256"]:
            status = "package_mismatch"
        elif old is None:
            status = "missing"
        elif old != expected:
            status = "modified"
        else:
            status = "eligible"
        size = bootstrap.checked(root, target).lstat().st_size if old and old["kind"] == "file" else 0
        files.append({"canonical": path, "path": target, "sha256": entry["sha256"], "size": size,
                      "status": status, "before": old})
    plan = {"status": "planned", "project_id": identity, "root": str(root), "revision": revision,
            "manifest_sha256": receipt["manifest_sha256"], "files": files}
    plan["plan_sha256"] = bootstrap.sha(bootstrap.encoded(plan))
    return plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("install", help="prepare a pinned local generation")
    prepare.add_argument("--source-repo", type=Path, required=True)
    check = commands.add_parser("verify", help="verify an installed generation")
    plan = commands.add_parser("plan-relocate", help="inspect managed files before relocation")
    plan.add_argument("--root", type=Path, required=True)
    bind = commands.add_parser("bind", help="authorize installed tools for one local project")
    bind.add_argument("--root", type=Path, required=True)
    bind.add_argument("--allow", action="append", required=True)
    run = commands.add_parser("run", help="run a bound tool")
    run.add_argument("--root", type=Path)
    run.add_argument("tool")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    for command in (prepare, check, bind):
        command.add_argument("--revision", required=True)
    args = parser.parse_args(argv)
    try:
        if hasattr(args, "revision") and not HEX_REVISION.fullmatch(args.revision):
            raise Invalid("--revision requires a 40-character lowercase Git commit")
        installing = args.command == "install"
        with tool_store(create=installing) as root:
            if args.command == "run":
                return run_tool(root, args)
            if args.command == "bind":
                print(json.dumps(bind_project(root, args), ensure_ascii=False))
                return 0
            if args.command == "plan-relocate":
                print(json.dumps(plan_relocation(root, args), ensure_ascii=False))
                return 0
            if installing:
                status, receipt = install(root, args.source_repo, args.revision)
            else:
                status, receipt = "ok", verify(root, args.revision)
        print(json.dumps({"status": status, "revision": args.revision,
                          "manifest_sha256": receipt["manifest_sha256"],
                          "files": len(receipt["files"])}))
        return 0
    except (OSError, ValueError, UnicodeError, RuntimeError, KeyError, TypeError, AttributeError,
            subprocess.SubprocessError) as error:
        print(f"ai-toolkit: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
