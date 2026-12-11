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
HEX_REVISION = re.compile(r"[0-9a-f]{40}")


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
    paths = sorted({path for section in sections.values() for path in section if bootstrap.is_tool_source(path)})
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
            if bootstrap.verify_tool_generation(root, revision) != receipt:
                raise Invalid("Existing tool generation disagrees with the trusted source")
            return "up-to-date", receipt
        stage = Path(tempfile.mkdtemp(prefix=".install-", dir=root))
        try:
            for path, (data, mode) in files.items():
                target = stage / path
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                bootstrap.atomic_bytes(target, data, mode)
            bootstrap.atomic_bytes(stage / bootstrap.TOOL_RECEIPT, bootstrap.encoded(receipt), 0o400)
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
    result = json.loads(data, object_pairs_hook=bootstrap.tool_json_object)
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
    if bootstrap.tool_private(path, "file", {0o600}).st_size > bootstrap.MAX_FILE:
        raise Invalid("Project tool binding is too large")
    value = json.loads(path.read_bytes(), object_pairs_hook=bootstrap.tool_json_object)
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
    if not bootstrap.is_tool_source(path):
        raise Invalid(f"Not a permitted tool asset: {path}")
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
    receipt = bootstrap.verify_tool_generation(store, revision)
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
        bootstrap.tool_private(path.parent, "dir", {0o700})
        if os.path.lexists(path) and read_binding(path) == record:
            status = "up-to-date"
        else:
            bootstrap.atomic_bytes(path, bootstrap.encoded(record))
            status = "bound"
    return {"status": status, "root": str(root), "revision": revision}


def bound_asset(store, args):
    root = project_root(args.root)
    identity, revision, state = project_identity(root)
    path = binding_path(store, root)
    if not os.path.lexists(path):
        raise Invalid("Project has no local tool binding; run bind first")
    bootstrap.tool_private(path.parent, "dir", {0o700})
    record = read_binding(path)
    info = root.stat()
    expected = (str(root), identity, revision, info.st_dev, info.st_ino)
    if tuple(record[key] for key in ("root", "project_id", "revision", "device", "inode")) != expected:
        raise Invalid("Local tool binding differs from the project root, ID or revision")
    tool = args.tool if "/" in args.tool else "scripts/" + args.tool
    if tool not in record["allowed"]:
        raise Invalid(f"Tool is outside the local project binding: {tool}")
    return root, revision, state, tool


def asset_path(store, args):
    root, revision, state, tool = bound_asset(store, args)
    receipt = bootstrap.verify_tool_generation(store, revision)
    validate_project_tool(root, state, receipt, tool)
    return (store / revision / tool).resolve(strict=True)


def run_tool(store, args):
    root, revision, state, tool = bound_asset(store, args)
    if not tool.endswith(".py"):
        raise Invalid(f"Not a permitted Python tool: {tool}")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    generation_fd = os.open(store / revision, flags)
    try:
        info = os.fstat(generation_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o500:
            raise Invalid("Unsafe tool generation directory")
        generation = Path(f"/proc/self/fd/{generation_fd}")
        receipt = bootstrap.verify_tool_generation(store, revision, generation)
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
    receipt = bootstrap.verify_tool_generation(store, revision)
    exclusions = project_exclusions(root)
    files = []
    for path, entry in sorted(state["source_files"].items()):
        if not bootstrap.is_tool_source(path):
            continue
        target = bootstrap.destination(path)
        if entry["path"] != target or not bootstrap.TOOL_HEX_DIGEST.fullmatch(str(entry["sha256"])):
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
    run = commands.add_parser("run", help="run a bound Python tool")
    resource = commands.add_parser("path", help="print the verified path of a bound tool asset")
    for command in (run, resource):
        command.add_argument("--root", type=Path)
        command.add_argument("tool")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    for command in (prepare, check, bind):
        command.add_argument("--revision", required=True)
    args = parser.parse_args(argv)
    try:
        if hasattr(args, "revision") and not HEX_REVISION.fullmatch(args.revision):
            raise Invalid("--revision requires a 40-character lowercase Git commit")
        installing = args.command == "install"
        with bootstrap.tool_store(create=installing) as root:
            if args.command == "run":
                return run_tool(root, args)
            if args.command == "path":
                print(asset_path(root, args))
                return 0
            if args.command == "bind":
                print(json.dumps(bind_project(root, args), ensure_ascii=False))
                return 0
            if args.command == "plan-relocate":
                print(json.dumps(plan_relocation(root, args), ensure_ascii=False))
                return 0
            if installing:
                status, receipt = install(root, args.source_repo, args.revision)
            else:
                status, receipt = "ok", bootstrap.verify_tool_generation(root, args.revision)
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
