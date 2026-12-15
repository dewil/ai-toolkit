#!/usr/bin/env python3
"""New client bootstrap and recoverable context builder. Python 3.11+, stdlib.

No legacy migration, automatic provider configuration, or vector-service writes.
Use an explicit bundle for development; production sources are pinned HTTPS URLs.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import unicodedata
import urllib.request
import uuid

VERSION = 2
LAYOUT = 1
STATE = '.AI/canon/canon.state.json'
PROJECT = '.AI/project.json'
INTENT = '.AI/canon/canon.intent.yaml'
POLICY = '.AI/canon/context-policy.json'
TXN = '.ai-bootstrap'
JOURNAL = TXN + '/journal.json'
MIGRATION_JOURNAL = TXN + '/migration.json'
TYPES = {'coding', 'wiki', 'management', 'education', 'documentation'}
ADAPTERS = {'claude', 'codex', 'kimi'}
TEMPLATES = ('START.md', 'project.md', 'MEMORY.md', 'context-policy.json')
LINKS = {'.claude/' + a: '../.AI/' + b for a, b in (
    ('rules', 'rules'), ('skills', 'skills'), ('agents', 'roles'),
    ('commands', 'commands'), ('memory', 'memory'))}
LINKS['.agents/skills'] = '../.AI/skills'
IGNORE = ('\n# ai-bootstrap: private and local files\n/.AI/memory/\n'
          '/.AI/project.md\n/.AI/canon/\n/.ai-bootstrap/\n'
          '/.claude/settings.local.json\n')
MAX_FILE = 4 * 1024 * 1024
MAX_PACKAGE = 32 * 1024 * 1024


class Invalid(ValueError):
    pass


def read_mountinfo():
    """Public test seam; production always inspects its own Linux namespace."""
    return Path('/proc/self/mountinfo').read_text()


def mount_preflight(root):
    """Refuse masked metadata before inspecting client or source contents."""
    guidance = 'Environment mount check failed; use an ordinary terminal'
    try:
        if not sys.platform.startswith('linux'):
            raise Invalid('Linux mountinfo is required')
        text = read_mountinfo()
        if not isinstance(text, str) or not text.strip():
            raise Invalid('Empty mountinfo')

        def decode(field):
            # mountinfo uses exactly these kernel octal escapes, not shell escapes.
            if re.search(r'\\(?!040|011|012|134)', field):
                raise Invalid('Invalid mountinfo escape')
            return re.sub(r'\\(040|011|012|134)',
                          lambda m: chr(int(m[1], 8)), field)

        mounts = []
        namespace_root = re.compile(
            r'(?:mnt|net|uts|ipc|pid|user|cgroup|time|'
            r'pid_for_children|time_for_children):\[[0-9]+\]')
        for line in text.splitlines():
            fields = line.split(' ')
            if ('' in fields or fields.count('-') != 1 or len(fields) < 10):
                raise Invalid('Malformed mountinfo')
            separator = fields.index('-')
            if (separator < 6 or len(fields) != separator + 4 or
                    not fields[0].isdigit() or not fields[1].isdigit() or
                    not re.fullmatch(r'[0-9]+:[0-9]+', fields[2])):
                raise Invalid('Malformed mountinfo fields')
            for field in fields:
                decode(field)
            mount_root = decode(fields[3])
            mountpoint = decode(fields[4])
            filesystem = decode(fields[separator + 1])
            if (not mountpoint.startswith('/') or
                    '..' in Path(mountpoint).parts):
                raise Invalid('Invalid mountinfo path')
            if not mount_root.startswith('/'):
                if (filesystem != 'nsfs' or
                        not namespace_root.fullmatch(mount_root)):
                    raise Invalid('Invalid mountinfo root')
            elif '..' in Path(mount_root).parts:
                raise Invalid('Invalid mountinfo path')
            mounts.append(Path(mountpoint))
    except (OSError, ValueError, TypeError) as error:
        raise Invalid(guidance + ': mountinfo unavailable or malformed') from error
    actual = root.resolve()
    trees = [actual / p for p in ('.agents', '.git', '.claude', 'docs/dev',
                                  '.AI', '.ai-bootstrap')]
    files = [actual / p for p in ('CLAUDE.md', 'AGENTS.md', '.gitignore')]
    for mount in mounts:
        if mount in files or any(mount == p or p in mount.parents for p in trees):
            raise Invalid(f'Environment blocked by mountpoint {mount}; use an ordinary terminal')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def blob(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + '\n').encode()


def path_key(path):
    return unicodedata.normalize('NFC', path).casefold()


def safe_relative(rel):
    if not isinstance(rel, str) or not rel or len(rel) > 1024:
        raise Invalid('Invalid relative path')
    if '\\' in rel or ':' in rel or any(ord(c) < 32 for c in rel):
        raise Invalid(f'Unsafe path: {rel!r}')
    parts = rel.split('/')
    if rel.startswith('/') or any(p in ('', '.', '..') for p in parts):
        raise Invalid(f'Unsafe path: {rel!r}')
    if any(p.rstrip(' .') != p or p.split('.')[0].upper() in
           {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)),
            *(f'LPT{i}' for i in range(1, 10))} for p in parts):
        raise Invalid(f'Nonportable path: {rel!r}')
    return rel


def destination(rel):
    safe_relative(rel)
    top, sep, tail = rel.partition('/')
    if not sep or top not in ('rules', 'skills', 'agents', 'commands', 'scripts'):
        raise Invalid(f'Not a canon source: {rel}')
    return rel if top == 'scripts' else '.AI/' + ('roles' if top == 'agents' else top) + '/' + tail


def unjournaled_transaction_dir(root):
    """Identify a transaction directory without inspecting unknown entries."""
    if (root / '.AI').exists() or (root / '.AI').is_symlink():
        return False
    folder = root / TXN
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            return False
    except FileNotFoundError:
        return False
    for name in ('journal.json', 'sync.json', 'migration.json'):
        try:
            (folder / name).lstat()
        except FileNotFoundError:
            continue
        return False
    return True


def unjournaled_diagnostic():
    return ('No bootstrap journal is present. Automatic replay is '
            'unavailable; artifacts are preserved. Perform a read-only inventory '
            'and make a separate manual decision.')


def checked(root, rel):
    """Never follow an intermediate symlink, even one resolving inside root."""
    safe_relative(rel)
    current = root
    parts = PurePosixPath(rel).parts
    for index, part in enumerate(parts):
        if current.is_dir():
            for sibling in current.iterdir():
                if sibling.name != part and path_key(sibling.name) == path_key(part):
                    raise Invalid(f'Case/Unicode collision with existing path: {sibling}')
        current /= part
        if index < len(parts) - 1 and (current.is_symlink() or (current.exists() and not current.is_dir())):
            raise Invalid(f'Unsafe parent: {current}')
    return root / rel


def descriptor(root, rel, hash_file=True):
    path = checked(root, rel)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return {'kind': 'link', 'target': os.readlink(path)}
    if stat.S_ISDIR(info.st_mode):
        return {'kind': 'dir'}
    if not stat.S_ISREG(info.st_mode):
        raise Invalid(f'Unsupported filesystem object: {rel}')
    result = {'kind': 'file', 'mode': stat.S_IMODE(info.st_mode)}
    if hash_file:
        result['sha256'] = sha(path.read_bytes())
    return result


def read_file(root, rel, max_bytes=None):
    desc = descriptor(root, rel, hash_file=max_bytes is None)
    if not desc or desc['kind'] != 'file':
        raise Invalid(f'Missing regular source: {rel}')
    path = checked(root, rel)
    if max_bytes is None:
        return path.read_bytes()
    with path.open('rb') as source:
        return source.read(max_bytes + 1)


def json_file(root, rel):
    try:
        value = json.loads(read_file(root, rel))
    except (ValueError, UnicodeError) as error:
        raise Invalid(f'Invalid JSON: {rel}: {error}') from error
    if not isinstance(value, dict):
        raise Invalid(f'Expected object: {rel}')
    return value


def selection(value, allowed, label):
    entries = value.split(',') if value else []
    if any(v not in allowed for v in entries):
        raise Invalid(f'Unknown {label}: {value}')
    return sorted(set(entries))


def manifest(text):
    sections, current = {}, None
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith('#'):
            continue
        if line == item and re.fullmatch(r'[a-z]+:', item):
            current = item[:-1]
            if current not in TYPES | {'universal'} or current in sections:
                raise Invalid(f'Unknown/duplicate manifest section: {current}')
            sections[current] = []
        elif line.startswith('  - ') and current:
            name = item[2:].split(' #', 1)[0].strip()
            destination(name)
            sections[current].append(name)
        else:
            raise Invalid(f'Unsupported manifest line: {line!r}')
    if 'universal' not in sections:
        raise Invalid('Manifest has no universal section')
    return sections


def loader(args):
    if args.source_base:
        base = args.source_base.rstrip('/')
        if not re.fullmatch(r'https://raw\.githubusercontent\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[0-9a-fA-F]{40}', base):
            raise Invalid('source-base must be HTTPS GitHub raw URL pinned to a 40-character commit SHA')

        def get(rel, max_bytes=None):
            safe_relative(rel)
            url = base + '/' + rel
            limit = min(MAX_FILE, max_bytes) if max_bytes is not None else MAX_FILE
            with urllib.request.urlopen(url, timeout=30) as response:
                if response.url != url:
                    raise Invalid('Source redirect is not the pinned URL')
                data = response.read(limit + 1)
            if len(data) > MAX_FILE:
                raise Invalid(f'Source too large: {rel}')
            if max_bytes is not None and len(data) > max_bytes:
                raise Invalid('Source package too large')
            return data

        return get, {'kind': 'https', 'base': base, 'commit_sha': base.rsplit('/', 1)[1]}
    if args.bundle:
        bundle = Path(args.bundle).resolve()
        if not bundle.is_dir():
            raise Invalid('Bundle directory does not exist')

        def get(rel, max_bytes=None):
            limit = min(MAX_FILE, max_bytes) if max_bytes is not None else MAX_FILE
            data = read_file(bundle, rel, limit)
            if len(data) > MAX_FILE:
                raise Invalid(f'Source too large: {rel}')
            if max_bytes is not None and len(data) > max_bytes:
                raise Invalid('Source package too large')
            return data

        # Local machine path must not leak into generated public context.
        return get, {'kind': 'bundle'}
    raise Invalid('Choose --source-base or an explicit --bundle')


def validate_paths(paths):
    seen = {}
    components = {}
    for path in paths:
        safe_relative(path)
        key = path_key(path)
        if key in seen and seen[key] != path:
            raise Invalid(f'Case/Unicode path collision: {seen[key]}, {path}')
        seen[key] = path
        for component in [PurePosixPath(path), *PurePosixPath(path).parents]:
            if str(component) == '.':
                continue
            normalized = path_key(str(component))
            if normalized in components and components[normalized] != str(component):
                raise Invalid(f'Case/Unicode directory collision: {components[normalized]}, {component}')
            components[normalized] = str(component)
    for key, path in seen.items():
        for parent in PurePosixPath(key).parents:
            if str(parent) in seen:
                raise Invalid(f'File/parent collision: {path}')


TOOL_GUIDE = (
    '\n## Локальные инструменты\n\n'
    'Инструменты канона установлены вне проекта. В инструкциях команду '
    '`python3 scripts/NAME.py ARGS` выполняй как '
    '`ai-toolkit run NAME.py -- ARGS` из корня проекта. '
    'При запуске из другой папки укажи `ai-toolkit run --root PROJECT NAME.py -- ARGS`. '
    'Для пути к каноническому ресурсу используй `ai-toolkit path scripts/NAME`.\n'
).encode()
TOOL_RECEIPT = "receipt.json"
TOOL_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
TOOL_SKILL_CODE = {".py", ".sh", ".bash", ".js", ".mjs"}

def is_tool_source(path):
    safe_relative(path)
    return path.startswith("scripts/") or (
        path.startswith("skills/") and PurePosixPath(path).suffix in TOOL_SKILL_CODE
    )


def tool_store_has_marker(directory):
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
            if tool_store_has_marker(directory):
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
        if tool_store_has_marker(directory) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Invalid("The local tool store must be a private directory outside the vault")
        # A directory handle holds the destination even if a path component is
        # renamed after preflight. This first adapter is Linux-only.
        yield Path(f"/proc/self/fd/{directory}")
    finally:
        os.close(directory)


def tool_private(path, kind, modes):
    info = path.lstat()
    matches = stat.S_ISDIR(info.st_mode) if kind == "dir" else stat.S_ISREG(info.st_mode)
    if (not matches or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) not in modes
            or kind == "file" and info.st_nlink != 1):
        raise Invalid(f"Unsafe tool store {kind}: {path.name}")
    return info


def tool_json_object(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise Invalid("Duplicate key in tool receipt")
        data[key] = value
    return data


def tool_binding_path(store, root):
    return store / "bindings" / (sha(os.fsencode(root)) + ".json")


def read_tool_binding(path):
    if tool_private(path, "file", {0o600}).st_size > MAX_FILE:
        raise Invalid("Project tool binding is too large")
    value = json.loads(path.read_bytes(), object_pairs_hook=tool_json_object)
    if (not isinstance(value, dict) or set(value) != {
            "schema_version", "root", "project_id", "revision", "allowed", "device", "inode"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or not isinstance(value["allowed"], list)
            or not all(isinstance(item, str) for item in value["allowed"])):
        raise Invalid("Invalid local project binding")
    return value


def require_tool_binding(store, root, identity, revision, paths):
    physical_root = root.resolve(strict=True)
    path = tool_binding_path(store, physical_root)
    if not os.path.lexists(path):
        raise Invalid("Project has no local tool binding; run bind first")
    tool_private(path.parent, "dir", {0o700})
    record = read_tool_binding(path)
    info = physical_root.stat()
    expected = (str(physical_root), identity, revision, info.st_dev, info.st_ino)
    if tuple(record[key] for key in ("root", "project_id", "revision", "device", "inode")) != expected:
        raise Invalid("Local tool binding differs from the project root, ID or revision")
    missing = sorted(set(paths) - set(record["allowed"]))
    if missing:
        raise Invalid("Missing from local tool binding: " + ", ".join(missing))


def tool_walk_error(error):
    raise error


def verify_tool_generation(root, revision, generation=None):
    if generation is None:
        generation = root / revision
        tool_private(generation, "dir", {0o500})
    index = generation / TOOL_RECEIPT
    if tool_private(index, "file", {0o400}).st_size > MAX_FILE:
        raise Invalid("Tool receipt is too large")
    receipt = json.loads(index.read_bytes(), object_pairs_hook=tool_json_object)
    if (not isinstance(receipt, dict) or set(receipt) != {
            "schema_version", "revision", "manifest_sha256", "files"}
            or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["revision"] != revision
            or not TOOL_HEX_DIGEST.fullmatch(str(receipt["manifest_sha256"]))):
        raise Invalid("Invalid tool receipt")
    files = receipt["files"]
    if not isinstance(files, dict) or not files:
        raise Invalid("Invalid tool file index")
    validate_paths(files)
    expected_dirs = set()
    for path, entry in files.items():
        if (not is_tool_source(path) or not isinstance(entry, dict) or set(entry) != {"sha256", "mode"}
                or not TOOL_HEX_DIGEST.fullmatch(str(entry["sha256"]))
                or entry["mode"] not in (0o400, 0o500)):
            raise Invalid("Invalid indexed tool")
        expected_dirs.update(p.as_posix() for p in PurePosixPath(path).parents if p.parts)
    found = set()
    total = 0
    for where, dirs, names in os.walk(generation, followlinks=False, onerror=tool_walk_error):
        folder = Path(where)
        for name in dirs:
            child = folder / name
            if child.relative_to(generation).as_posix() not in expected_dirs:
                raise Invalid("Unexpected directory in tool generation")
            tool_private(child, "dir", {0o500})
        for name in names:
            child = folder / name
            path = child.relative_to(generation).as_posix()
            if path == TOOL_RECEIPT:
                continue
            entry = files.get(path)
            if entry is None:
                raise Invalid("Unexpected file in tool generation")
            info = tool_private(child, "file", {entry["mode"]})
            total += info.st_size
            if info.st_size > MAX_FILE or total > MAX_PACKAGE:
                raise Invalid("Installed tool package is too large")
            if sha(child.read_bytes()) != entry["sha256"]:
                raise Invalid(f"Installed tool hash mismatch: {path}")
            found.add(path)
    if found != set(files):
        raise Invalid("Incomplete tool generation")
    return receipt



# Claude reads one directory. Keep the compatibility link on the old directory
# until every registered role in the new view has been written and checked.
ROLE_LINK = '.claude/agents'
ROLE_VIEW = '.AI/claude-roles/'
ROLE_TARGET = '../' + ROLE_VIEW.rstrip('/')
ROLE_PROFILES = {
    'agents/code-reviewer.md': b'tools: Read, Grep, Glob, Bash\nmodel: sonnet\neffort: medium\ncolor: yellow\nmemory: project',
    'agents/debugger.md': b'tools: Read, Edit, Bash, Grep, Glob\nmodel: sonnet\neffort: medium\ncolor: red',
}


def project_roles(intent):
    """Ownership is declared in the existing registry, never inferred from YAML."""
    return set(ROLE_PROFILES).intersection(intent['overrides'] + intent['local_only'])


def role_views(sources, owned):
    """Render the two-field portable contract. Preserve existing native roles verbatim."""
    rendered = {}
    for key, profile in ROLE_PROFILES.items():
        if key not in sources or key in owned:
            continue
        data = sources[key]
        newline = b'\r\n' if data.startswith(b'---\r\n') else b'\n'
        header, sep, body = data.partition(newline + b'---' + newline)
        # An older upstream bundle may already contain the native profile.
        if sep and any(not line.startswith((b'name:', b'description:'))
                       for line in header.splitlines()[1:] if line.strip()):
            continue
        header = header.replace(b'\r\n', b'\n')
        prefix = b'---\nname: ' + Path(key).stem.encode() + b'\ndescription: '
        if not sep or not header.startswith(prefix) or not re.fullmatch(
                rb'[^\r\n]+', header[len(prefix):]) or not body.strip():
            raise Invalid(f'Expected name, one-line description and body: {key}')
        rendered[key] = (header + b'\n' + profile).replace(b'\n', newline) + sep + body
    if not rendered and not owned:
        return {}
    return {ROLE_VIEW + k[len('agents/'):]: rendered.get(k, v)
            for k, v in sources.items() if k.startswith('agents/')}


def guard_profiles(old, current, *, sync=False):
    if not sync and old.get('project_roles', []) != current.get('project_roles', []):
        raise Invalid('Role ownership changes require sync')
    protected = set(old.get('portable_roles', [])) - set(current.get('project_roles', []))
    if not protected <= set(current.get('portable_roles', [])):
        raise Invalid('Cannot replace a portable role with a native profile')


def role_paths(state):
    return {p for p in state['context']['outputs'] if p.startswith(ROLE_VIEW)}


def links_for(state):
    return {**LINKS, ROLE_LINK: ROLE_TARGET} if role_paths(state) else LINKS


def output_mode(path):
    return 0o600 if path.startswith(ROLE_VIEW) else 0o644


def check_role_tree(root, state):
    """Never hide a new local agent or adopt an unmanaged file as generated."""
    expected = role_paths(state)
    if not expected:
        return
    for folder in ('.AI/roles/', ROLE_VIEW):
        info = descriptor(root, folder[:-1])
        if info is None:
            continue
        if info != {'kind': 'dir'}:
            raise Invalid(f'Unsafe role directory: {folder}')
        for here, dirs, names in os.walk(root / folder, onerror=tool_walk_error):
            for name in dirs + names:
                path = Path(here) / name
                rel = path.relative_to(root / folder).as_posix()
                if path.is_symlink() or (name in names and ROLE_VIEW + rel not in expected):
                    raise Invalid(f'Unregistered role path: {folder}{rel}; reconcile before sync')


def context(config, sources, start, policy, *, intent=None):
    mandatory = policy.get('mandatory')
    limit = policy.get('max_bytes')
    if (policy.get('schema_version', 1) != 1 or
            not isinstance(mandatory, list) or not mandatory or
            any(not isinstance(v, str) for v in mandatory) or
            len(mandatory) != len(set(mandatory)) or
            type(limit) is not int or not 1 <= limit <= MAX_FILE):
        raise Invalid('Invalid context policy')
    text = ('<!-- generated by ai-bootstrap; edit .AI sources, then build -->\n'
            '# AI-LAYOUT-1\n\n'
            'Корень проекта - клиентский зонтик. Перед работой прочитай .AI/START.md, '
            '.AI/project.md, .AI/memory/MEMORY.md и действующую Markdown-задачу. '
            'История другой сессии не требуется. Полные обязательные нормы ниже.\n\n')
    for canon_path in mandatory:
        if not canon_path.startswith('rules/') or canon_path not in sources:
            raise Invalid(f'Missing mandatory rule: {canon_path}')
        text += f'## Источник: {destination(canon_path)}\n\n' + sources[canon_path].decode('utf-8') + '\n\n'
    data = text.encode()
    if len(data) > limit:
        raise Invalid(f'Context exceeds budget: {len(data)} > {limit} bytes')
    owned = project_roles(intent) if intent is not None else set()
    outputs = role_views(sources, owned)
    adapted = sorted(key for key in ROLE_PROFILES if key in sources and
                     outputs.get(ROLE_VIEW + Path(key).name, sources[key]) != sources[key])
    if set(config['adapters']) & {'codex', 'kimi'}:
        outputs['AGENTS.md'] = data
    if 'claude' in config['adapters']:
        outputs['CLAUDE.md'] = data
    fingerprint = sha(encoded({'config': config, 'policy': policy, 'start': sha(start),
                               'sources': {p: sha(v) for p, v in sources.items()}}))
    receipt = {'inputs_sha256': fingerprint, 'outputs': {p: sha(v) for p, v in outputs.items()}}
    if owned:
        receipt['project_roles'] = sorted(owned)
    if adapted:
        receipt['portable_roles'] = adapted
    return outputs, receipt


def file_action(rel, data, before=None, mode=0o644):
    return {'path': rel, 'before': before,
            'after': {'kind': 'file', 'sha256': sha(data), 'mode': mode},
            'data': base64.b64encode(data).decode()}


def git_metadata_present(root):
    # Match Git's physical working directory even through an alias parent.
    actual_root = root.resolve()
    for folder in (actual_root, *actual_root.parents):
        try:
            (folder / '.git').lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def private_tracked(root):
    if not root.exists():
        return
    try:
        # Git's fatal code 128 also covers a corrupt index/config. Only an
        # explicit absence of a repository permits skipping this boundary.
        git_env = {**os.environ, 'LC_ALL': 'C'}
        repository = subprocess.run(
            ['git', '-C', str(root), 'rev-parse', '--is-inside-work-tree'],
            capture_output=True, timeout=15, env=git_env)
        no_repository = repository.stderr.startswith((
            b'fatal: not a git repository (or any of the parent directories)',
            b'fatal: not a git repository (or any parent up to mount point '))
        if (repository.returncode == 128 and no_repository
                and not any(name in os.environ for name in
                            ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'))):
            # A damaged HEAD can produce that same message while the index
            # still tracks private files, including in an enclosing repo.
            if git_metadata_present(root):
                raise Invalid('Cannot inspect existing Git metadata; private-path tracking is unknown')
            return
        if repository.returncode != 0 or repository.stdout.strip() != b'true':
            raise Invalid('Cannot inspect Git repository; private-path tracking is unknown')
        result = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--',
                                 '.AI/memory', '.AI/project.md', '.AI/canon', TXN,
                                 '.claude/settings.local.json'],
                                capture_output=True, timeout=15, env=git_env)
    except FileNotFoundError:
        if git_metadata_present(root) or any(name in os.environ for name in
                                            ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')):
            raise Invalid('Git is unavailable; private-path tracking is unknown')
        return
    if result.returncode == 0 and result.stdout:
        raise Invalid('Private bootstrap paths are already tracked by Git; reconcile before bootstrap')
    if result.returncode != 0:
        raise Invalid('Cannot inspect Git tracking')


def private_ignored(root):
    """Verify effective Git rules; without Git, require the bootstrap guard lines."""
    probes = ('.AI/memory/MEMORY.md', '.AI/project.md', STATE,
              TXN + '/journal.json', '.claude/settings.local.json')
    try:
        git_root = subprocess.run(['git', '-C', str(root), 'rev-parse', '--is-inside-work-tree'],
                                  capture_output=True, timeout=15)
        if git_root.returncode == 0 and git_root.stdout.strip() == b'true':
            for path in probes:
                result = subprocess.run(['git', '-C', str(root), 'check-ignore', '--no-index', '-q', '--', path],
                                        capture_output=True, timeout=15)
                if result.returncode != 0:
                    raise Invalid(f'Private path is not ignored: {path}')
            return
    except FileNotFoundError:
        pass
    text = read_file(root, '.gitignore').decode()
    if any(line not in text.splitlines() for line in IGNORE.splitlines() if line.startswith('/')):
        raise Invalid('Private ignore protection is missing')


def package(args, root):
    refuse_sync(root)
    try:
        project_id = str(uuid.UUID(args.project_id))
    except (ValueError, TypeError, AttributeError) as error:
        raise Invalid('project-id must be a UUID') from error
    types = selection(args.types, TYPES, 'project type')
    adapters = selection(args.adapters, ADAPTERS, 'adapter')
    if not adapters:
        raise Invalid('At least one adapter is required')
    get, origin = loader(args)
    raw_manifest = get('manifest.yaml')
    sections = manifest(raw_manifest.decode('utf-8'))
    if any(t not in sections for t in types):
        raise Invalid('Selected type is absent from manifest')
    selected = sorted({p for t in ['universal'] + types for p in sections[t]})
    validate_paths(selected)
    validate_paths([destination(p) for p in selected])
    package_bytes = 0

    def package_file(rel):
        nonlocal package_bytes
        data = get(rel, MAX_PACKAGE - package_bytes)
        package_bytes += len(data)
        return data

    sources = {p: package_file(p) for p in selected}
    templates = {name: package_file('templates/ai/' + name) for name in TEMPLATES}
    config = {'schema_version': VERSION, 'layout_version': LAYOUT, 'project_id': project_id,
              'project_type': types, 'adapters': adapters}
    external = {p for p in selected if is_tool_source(p)} if getattr(args, 'external_tools', False) else set()
    catalogue = '\n'.join(f'- [{destination(p)}]({destination(p)[4:]})'
                          for p in selected if not p.startswith('scripts/') and p not in external)
    start = templates['START.md'].decode().replace('{{CATALOG}}', catalogue).encode()
    if external:
        if not re.fullmatch(r'[0-9a-f]{40}', str(origin.get('commit_sha'))):
            raise Invalid('External tools require a pinned bootstrap source')
        start += TOOL_GUIDE
    policy = json.loads(templates['context-policy.json'])
    if not isinstance(policy, dict):
        raise Invalid('Context policy must be an object')
    outputs, ctx = context(config, sources, start, policy)
    canonical = {p: {'path': destination(p), 'sha256': sha(v), 'blob_sha': blob(v),
                     'mode': '100755' if p.startswith('scripts/') else '100644'}
                 for p, v in sources.items()}
    origin['manifest_sha256'] = sha(raw_manifest)
    origin['bundle_sha256'] = sha(encoded({'sources': canonical,
                                          'templates': {k: sha(v) for k, v in templates.items()}}))
    state = {'schema_version': VERSION, 'layout_version': LAYOUT, 'project_id': project_id,
             'source': origin, 'source_files': canonical, 'context': ctx}
    if external:
        state['tool_placement'] = {
            'schema_version': 1, 'revision': origin['commit_sha'],
            'manifest_sha256': origin['manifest_sha256'], 'paths': sorted(external),
        }
        external_tool_sources(state)
        for path in external:
            if descriptor(root, destination(path), hash_file=False) is not None:
                raise Invalid(f'Legacy tool copy still present: {destination(path)}')
    intent = {**config, 'local_only': [], 'skip_sync': [], 'overrides': []}
    files = {destination(p): data for p, data in sources.items() if p not in external}
    files.update({PROJECT: encoded(config), '.AI/project.md': templates['project.md'],
                  '.AI/START.md': start, '.AI/memory/MEMORY.md': templates['MEMORY.md'],
                  POLICY: encoded(policy), INTENT: encoded(intent), **outputs})
    state['bootstrap_files'] = {p: sha(v) for p, v in files.items()}
    files[STATE] = encoded(state)
    private_tracked(root)

    if (root / JOURNAL).exists():
        raise Invalid('Unfinished transaction: run recover')
    if (root / '.AI').exists() or (root / '.AI').is_symlink():
        current = load_state(root)
        if (json_file(root, PROJECT) != config or current['source'] != origin or
                current['source_files'] != canonical or current.get('bootstrap_files') != state['bootstrap_files']):
            raise Invalid('Existing .AI is not the same bootstrap; migration/sync required')
        check(root)
        # Never reclassify local source edits as a new upstream base.
        if any(sha(read_file(root, destination(p))) != v['sha256']
               for p, v in canonical.items() if p not in external):
            raise Invalid('Local source changed; refusing bootstrap over it')
        return [], state
    for rel in ('.claude', '.agents', 'AGENTS.md', 'CLAUDE.md', TXN):
        if descriptor(root, rel) is not None:
            if rel == TXN and unjournaled_transaction_dir(root):
                raise Invalid('Unjournaled bootstrap artifacts found. ' +
                              unjournaled_diagnostic())
            raise Invalid(f'Existing agent path requires migration: {rel}')
    for rel in files:
        if descriptor(root, rel) is not None:
            raise Invalid(f'Would overwrite existing file: {rel}')
    ignore_before = descriptor(root, '.gitignore')
    if ignore_before and ignore_before['kind'] != 'file':
        raise Invalid('Existing .gitignore must be a regular file')
    ignore = read_file(root, '.gitignore') if ignore_before else b''
    # Place rules last, so existing negations do not override them.
    files['.gitignore'] = ignore + IGNORE.encode()
    dirs = {'.AI/' + n for n in ('rules', 'skills', 'roles', 'commands', 'memory')}
    dirs.update(('docs/backlog', 'docs/done'))
    for rel in list(files) + list(LINKS) + list(dirs):
        dirs.update(str(p) for p in PurePosixPath(rel).parents if str(p) != '.')
    actions = []
    for rel in sorted(dirs, key=lambda p: (p.count('/'), p)):
        old = descriptor(root, rel)
        if old is None:
            actions.append({'path': rel, 'before': None, 'after': {'kind': 'dir'}})
        elif old != {'kind': 'dir'}:
            raise Invalid(f'Would replace directory: {rel}')
    # Ignore private paths before installing their contents. Parents are harmless.
    actions.append(file_action('.gitignore', files.pop('.gitignore'), ignore_before))
    for rel, data in sorted(files.items()):
        if rel != STATE:
            actions.append(file_action(rel, data, mode=0o755 if rel.startswith('scripts/') else output_mode(rel)))
    for rel, target in links_for(state).items():
        actions.append({'path': rel, 'before': None, 'after': {'kind': 'link', 'target': target}})
    actions.append(file_action(STATE, files[STATE]))
    return actions, state


def external_tool_paths(state):
    if 'tool_placement' not in state:
        return set()
    placement = state['tool_placement']
    source = state.get('source', {})
    if (not isinstance(placement, dict) or set(placement) != {
            'schema_version', 'revision', 'manifest_sha256', 'paths'}
            or type(placement['schema_version']) is not int or placement['schema_version'] != 1
            or not isinstance(source, dict)
            or not re.fullmatch(r'[0-9a-f]{40}', str(placement['revision']))
            or placement['revision'] != source.get('commit_sha')
            or not TOOL_HEX_DIGEST.fullmatch(str(placement['manifest_sha256']))
            or placement['manifest_sha256'] != source.get('manifest_sha256')):
        raise Invalid('Invalid external tool placement')
    paths = placement['paths']
    if (not isinstance(paths, list) or not paths
            or any(not is_tool_source(path) or path not in state['source_files'] for path in paths)
            or paths != sorted(set(paths))):
        raise Invalid('Invalid external tool path index')
    return set(paths)


def external_tool_sources(state):
    paths = external_tool_paths(state)
    if not paths:
        return {}
    placement = state['tool_placement']
    revision = placement['revision']
    with tool_store() as store:
        receipt = verify_tool_generation(store, revision)
        if receipt['manifest_sha256'] != placement['manifest_sha256']:
            raise Invalid('External tool manifest differs from the project pin')
        sources = {}
        for path in sorted(paths):
            data = state['source_files'][path]
            if receipt['files'].get(path, {}).get('sha256') != data['sha256']:
                raise Invalid(f'External tool differs from source receipt: {path}')
            content = (store / revision / path).read_bytes()
            if sha(content) != data['sha256'] or blob(content) != data['blob_sha']:
                raise Invalid(f'External tool content differs: {path}')
            sources[path] = content
    return sources


def validate_state(state, config=None):
    if not isinstance(state, dict):
        raise Invalid('Invalid state object')
    if state.get('schema_version') != VERSION or state.get('layout_version') != LAYOUT:
        raise Invalid('Unknown state/layout version')
    files = state.get('source_files')
    if not isinstance(files, dict) or not files:
        raise Invalid('Invalid source_files')
    validate_paths(files)
    for path, data in files.items():
        if (not isinstance(data, dict) or data.get('path') != destination(path) or
                not re.fullmatch(r'[0-9a-f]{64}', str(data.get('sha256', ''))) or
                not re.fullmatch(r'[0-9a-f]{40}', str(data.get('blob_sha', ''))) or
                data.get('mode') not in ('100644', '100755')):
            raise Invalid(f'Invalid source state: {path}')
    external_tool_paths(state)
    if config is None:
        return state
    if (not isinstance(config, dict) or config.get('schema_version') != VERSION or config.get('layout_version') != LAYOUT or
            not isinstance(config.get('adapters'), list) or not config['adapters'] or
            not all(a in ADAPTERS for a in config['adapters'])):
        raise Invalid('Invalid project schema/adapters')
    try:
        if str(uuid.UUID(config['project_id'])) != state.get('project_id'):
            raise Invalid('Project identity differs from state')
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise Invalid('Invalid project identity') from error
    local_files = state.get('local_files', [])
    if not isinstance(local_files, list) or any(not isinstance(p, str) for p in local_files) or set(local_files) & set(files):
        raise Invalid('Invalid local-only files')
    validate_paths(list(files) + local_files)
    for path in local_files:
        destination(path)
    ctx = state.get('context')
    expected = ({'AGENTS.md'} if set(config['adapters']) & {'codex', 'kimi'} else set())
    if 'claude' in config['adapters']:
        expected.add('CLAUDE.md')
    if isinstance(ctx, dict) and isinstance(ctx.get('outputs'), dict):
        owned = ctx.get('project_roles', [])
        portable = ctx.get('portable_roles', [])
        for group in (owned, portable):
            if (not isinstance(group, list) or not all(isinstance(n, str) and n in ROLE_PROFILES
                    and (n in files or n in local_files) for n in group) or group != sorted(set(group))):
                raise Invalid('Invalid role receipt')
        if set(owned) & set(portable) or set(portable) & set(local_files):
            raise Invalid('Ambiguous native role ownership')
        if owned or portable:
            expected.update(ROLE_VIEW + p[len('agents/'):] for p in [*files, *local_files] if p.startswith('agents/'))
    if (not isinstance(ctx, dict) or not isinstance(ctx.get('outputs'), dict) or
            set(ctx['outputs']) != expected or
            not re.fullmatch(r'[0-9a-f]{64}', str(ctx.get('inputs_sha256', ''))) or
            any(not re.fullmatch(r'[0-9a-f]{64}', str(v)) for v in ctx['outputs'].values())):
        raise Invalid('Invalid context state')
    return state


def load_state(root):
    return validate_state(json_file(root, STATE), json_file(root, PROJECT))


def current_context(root, state):
    sources = external_tool_sources(state)
    for path, data in state['source_files'].items():
        if path in sources:
            if descriptor(root, data['path'], hash_file=False) is not None:
                raise Invalid(f'Legacy tool copy still present: {data["path"]}')
        else:
            sources[path] = read_file(root, data['path'])
    sources.update({p: read_file(root, destination(p)) for p in state.get('local_files', [])})
    return context(json_file(root, PROJECT), sources, read_file(root, '.AI/START.md'),
                   json_file(root, POLICY), intent=json_file(root, INTENT))


def assert_outputs_for_roles(root, state):
    for rel in role_paths(state):
        expected = state['context']['outputs'][rel]
        if descriptor(root, rel) != {'kind': 'file', 'mode': 0o600, 'sha256': expected}:
            raise Invalid(f'Changed native role output: {rel}')


def check_role_publication(root, state):
    # Recheck at cutover and state commit, not just before replay starts.
    check_role_tree(root, state)
    assert_outputs_for_roles(root, state)


def assert_outputs(root, state):
    assert_outputs_for_roles(root, state)
    for rel, expected in state['context']['outputs'].items():
        if not rel.startswith(ROLE_VIEW) and sha(read_file(root, rel)) != expected:
            raise Invalid(f'Manually edited output: {rel}; reconcile with .AI sources')


def assert_links(root, state=None):
    state = load_state(root) if state is None else state
    for rel, target in links_for(state).items():
        if descriptor(root, rel) != {'kind': 'link', 'target': target}:
            raise Invalid(f'Compatibility link changed: {rel}')


def assert_layout(root):
    for rel in ('.AI/project.md', '.AI/memory/MEMORY.md', INTENT):
        read_file(root, rel)
    intent = json_file(root, INTENT)
    if intent.get('schema_version') != VERSION or intent.get('layout_version') != LAYOUT:
        raise Invalid('Unknown intent/layout version')
    for rel in ('.AI/rules', '.AI/skills', '.AI/roles', '.AI/commands', '.AI/memory',
                'docs/backlog', 'docs/done'):
        if descriptor(root, rel) != {'kind': 'dir'}:
            raise Invalid(f'Missing layout directory: {rel}')


def refuse_sync(root):
    if descriptor(root, TXN + '/sync.json') is not None:
        raise Invalid('Unfinished sync: use ai-sync.py recover')


def refuse_migration(root):
    refuse_sync(root)
    if descriptor(root, MIGRATION_JOURNAL) is not None:
        raise Invalid('Unfinished migration: use ai-migrate.py recover')


def check(root):
    refuse_migration(root)
    if (root / JOURNAL).exists() or (root / JOURNAL).is_symlink():
        raise Invalid('Unfinished transaction: run recover')
    if unjournaled_transaction_dir(root):
        raise Invalid('Unjournaled bootstrap artifacts found. ' +
                      unjournaled_diagnostic())
    state = load_state(root)
    assert_layout(root)
    assert_links(root)
    assert_outputs(root, state)
    check_role_tree(root, state)
    _, ctx = current_context(root, state)
    if ctx != state['context']:
        raise Invalid('Context is stale; run build')
    private_tracked(root)
    private_ignored(root)
    return state


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_project_file(root, path, data, mode):
    # A crash inside replace must not leave a partial file in an agent catalogue.
    if path.relative_to(root).as_posix().startswith(('.AI/roles/', ROLE_VIEW)):
        atomic_bytes(path, data, mode, staging=root / TXN)
    else:
        atomic_bytes(path, data, mode)


def atomic_bytes(path, data, mode=0o600, *, staging=None):
    temp = (staging or path.parent) / ('.' + path.name + '.ai-' + uuid.uuid4().hex)
    try:
        with temp.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
        sync_dir(path.parent)
        if staging is not None:
            sync_dir(staging)
    finally:
        if temp.exists():
            temp.unlink()


@contextlib.contextmanager
def writer(root):
    if os.name != 'posix':
        raise Invalid('This bootstrap writer requires POSIX; this platform adapter is not validated yet')
    import fcntl
    if not root.is_dir():
        raise Invalid('Project root must already exist')
    folder = checked(root, TXN)
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise Invalid('Unsafe transaction directory')
    folder.mkdir(mode=0o700, exist_ok=True)
    lock = folder / 'lock'
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Invalid('Unsafe lock file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Invalid('Another bootstrap/context writer is active') from error
        yield
    finally:
        os.close(fd)


def allowed_action(rel, desc):
    safe_relative(rel)
    if rel in ('.AI', '.claude', '.agents', 'scripts', 'docs', 'docs/backlog', 'docs/done'):
        return desc['kind'] == 'dir'
    if rel == ROLE_LINK and desc == {'kind': 'link', 'target': ROLE_TARGET}:
        return True
    if rel in LINKS:
        return desc == {'kind': 'link', 'target': LINKS[rel]}
    if rel in ('AGENTS.md', 'CLAUDE.md', '.gitignore'):
        return desc['kind'] == 'file'
    return rel.startswith(('.AI/', 'scripts/')) and desc['kind'] in ('file', 'dir')


def validate_journal(journal):
    if journal.get('schema_version') != VERSION or journal.get('layout_version') != LAYOUT:
        raise Invalid('Unknown journal version')
    actions = journal.get('actions')
    if not isinstance(actions, list) or not actions:
        raise Invalid('Invalid journal actions')
    seen = set()
    for action in actions:
        if not isinstance(action, dict):
            raise Invalid('Invalid action')
        rel, after = action.get('path'), action.get('after')
        if not isinstance(after, dict) or after.get('kind') not in ('file', 'dir', 'link'):
            raise Invalid('Invalid target descriptor')
        if not allowed_action(rel, after) or path_key(rel) in seen:
            raise Invalid(f'Unsafe/duplicate journal destination: {rel}')
        seen.add(path_key(rel))
        before = action.get('before')
        if before is not None and (not isinstance(before, dict) or before.get('kind') != 'file' or
                                   (rel not in ('AGENTS.md', 'CLAUDE.md', '.gitignore', STATE) and not rel.startswith(ROLE_VIEW))):
            raise Invalid('Unexpected journal overwrite')
        if after['kind'] == 'file':
            try:
                data = base64.b64decode(action['data'], validate=True)
            except (ValueError, KeyError, TypeError) as error:
                raise Invalid('Invalid journal payload') from error
            modes = (0o600,) if rel.startswith(ROLE_VIEW) else (0o644, 0o755)
            if sha(data) != after.get('sha256') or after.get('mode') not in modes:
                raise Invalid('Journal payload differs from descriptor')
    if actions[-1]['path'] != STATE:
        raise Invalid('State must be committed last')
    # Validate the future state before *any* mutation, not only after applying it.
    try:
        state = json.loads(base64.b64decode(actions[-1]['data']))
        validate_state(state)
    except (ValueError, KeyError, TypeError) as error:
        raise Invalid('Invalid journal future state') from error


def validate_future(root, journal):
    """Validate effective metadata and outputs without applying the journal."""
    validate_journal(journal)
    pending = {a['path']: a for a in journal['actions']}

    def future_bytes(rel):
        action = pending.get(rel)
        if action is None:
            return read_file(root, rel)
        if action['after']['kind'] != 'file':
            raise Invalid(f'Future metadata is not a file: {rel}')
        return base64.b64decode(action['data'])

    state = json.loads(future_bytes(STATE))
    validate_state(state, json.loads(future_bytes(PROJECT)))
    for path in external_tool_sources(state):
        target = destination(path)
        if target in pending or descriptor(root, target, hash_file=False) is not None:
            raise Invalid(f'Bootstrap would install an external tool inside the project: {path}')
    check_role_tree(root, state)
    if ROLE_LINK in pending and pending[ROLE_LINK]['after']['target'] != links_for(state)[ROLE_LINK]:
        raise Invalid('Unexpected native role link')
    if role_paths(state) or any(p.startswith(ROLE_VIEW) for p in pending):
        owned = project_roles(json.loads(future_bytes(INTENT)))
        if sorted(owned) != state['context'].get('project_roles', []):
            raise Invalid('Role ownership differs from intent')
        actual = role_views({p: future_bytes(destination(p)) for p in
                             [*state['source_files'], *state.get('local_files', [])] if p.startswith('agents/')}, owned)
        if set(actual) != role_paths(state) or any(future_bytes(p) != data for p, data in actual.items()):
            raise Invalid('Native role output differs from shared sources')
        prior = load_state(root) if descriptor(root, STATE) else None
        if prior:
            guard_profiles(prior['context'], state['context'])
        for path, action in pending.items():
            if path.startswith(ROLE_VIEW) and action['after']['kind'] == 'file':
                if path not in actual or action['after']['mode'] != 0o600:
                    raise Invalid('Invalid native role destination')
                if action['before'] and descriptor(root, path) != action['after'] and (
                        not prior or action['before']['sha256'] != prior['context']['outputs'].get(path)):
                    raise Invalid('Cannot replace unowned native role')
    policy = json.loads(future_bytes(POLICY))
    if not isinstance(policy, dict) or policy.get('schema_version', 1) != 1:
        raise Invalid('Unknown future context policy version')
    for rel, expected in state['context']['outputs'].items():
        if sha(future_bytes(rel)) != expected:
            raise Invalid(f'Future output differs from receipt: {rel}')
    return state


def finish(root, journal):
    refuse_sync(root)
    state = validate_future(root, journal)
    # Preflight all changes, so one conflict cannot cause additional writes.
    for action in journal['actions']:
        cur = descriptor(root, action['path'])
        if cur != action['before'] and cur != action['after']:
            raise Invalid(f'Transaction conflict: {action["path"]}; preserved, journal retained')
    for action in journal['actions']:
        rel = action['path']
        if rel in (ROLE_LINK, STATE):
            check_role_publication(root, state)
        after = action['after']
        cur = descriptor(root, rel)
        if cur == after:
            continue
        if cur != action['before']:
            raise Invalid(f'Concurrent edit: {rel}; journal retained')
        path = checked(root, rel)
        if after['kind'] == 'dir':
            path.mkdir()
            sync_dir(path.parent)
        elif after['kind'] == 'link':
            path.symlink_to(after['target'], target_is_directory=True)
            sync_dir(path.parent)
        else:
            write_project_file(root, path, base64.b64decode(action['data']), after['mode'])
    # Validate the receipt before declaring the generation committed.
    state = load_state(root)
    check_role_tree(root, state)
    assert_outputs(root, state)
    assert_links(root)
    (root / JOURNAL).unlink()
    sync_dir(root / TXN)


def transact(root, actions):
    refuse_sync(root)
    if not actions:
        return
    journal = {'schema_version': VERSION, 'layout_version': LAYOUT, 'actions': actions}
    validate_journal(journal)
    if descriptor(root, JOURNAL) is not None:
        raise Invalid('Unfinished transaction: run recover')
    atomic_bytes(root / JOURNAL, encoded(journal))
    finish(root, journal)


def build(root):
    refuse_migration(root)
    # Preflight before acquiring a writer, to preserve invalid trees unchanged.
    if descriptor(root, JOURNAL) is not None:
        raise Invalid('Unfinished transaction: run recover')
    state = load_state(root)
    assert_links(root)
    assert_outputs(root, state)
    assert_layout(root)
    private_tracked(root)
    private_ignored(root)
    outputs, ctx = current_context(root, state)
    if set(outputs) != set(state['context']['outputs']):
        raise Invalid('Role layout changes require sync')
    check_role_tree(root, state)
    if ctx == state['context']:
        return False
    with writer(root):
        # Re-read after lock acquisition; never apply a pre-lock plan blindly.
        if descriptor(root, JOURNAL) is not None:
            raise Invalid('Unfinished transaction: run recover')
        state = load_state(root)
        assert_outputs(root, state)
        outputs, ctx = current_context(root, state)
        guard_profiles(state['context'], ctx)
        if set(outputs) != set(state['context']['outputs']):
            raise Invalid('Role layout changes require sync')
        actions = [file_action(p, data, descriptor(root, p), output_mode(p)) for p, data in sorted(outputs.items())]
        state['context'] = ctx
        actions.append(file_action(STATE, encoded(state), descriptor(root, STATE)))
        transact(root, actions)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'apply', 'build', 'check', 'recover'))
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--external-tools', action='store_true',
                        help='use a prepared pinned local tool generation')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--bundle', type=Path)
    source.add_argument('--source-base')
    parser.add_argument('--project-id')
    parser.add_argument('--types', default='')
    parser.add_argument('--adapters', default='claude,codex,kimi')
    args = parser.parse_args(argv)
    if args.root.is_symlink():
        parser.error('Use the actual client root, not a symlink')
    root = args.root.absolute()
    try:
        mount_preflight(root)
        refuse_migration(root)
        if args.command in ('plan', 'apply'):
            actions, state = package(args, root)
            if args.command == 'plan':
                print(json.dumps({'status': 'planned' if actions else 'up-to-date',
                                  'project_id': state['project_id'],
                                  'changes': [{'path': a['path'], 'kind': a['after']['kind']} for a in actions]},
                                 ensure_ascii=False))
                return 0
            if not root.is_dir():
                raise Invalid('Project root must already exist')
            if actions:
                with writer(root):
                    if descriptor(root, JOURNAL) is not None:
                        raise Invalid('Unfinished transaction: run recover')
                    # Compare every planned before-version after acquiring the lock.
                    for a in actions:
                        if descriptor(root, a['path']) != a['before']:
                            raise Invalid(f'Project changed since plan: {a["path"]}')
                    transact(root, actions)
            print(json.dumps({'status': 'applied' if actions else 'up-to-date'}))
        elif args.command == 'check':
            # Schema incompatibility is not merely stale context.
            if descriptor(root, JOURNAL) is not None:
                validate_journal(json_file(root, JOURNAL))
                print('Unfinished transaction: run recover', file=sys.stderr)
                return 1
            if unjournaled_transaction_dir(root):
                print('ai-bootstrap: Unjournaled bootstrap artifacts found. ' +
                      unjournaled_diagnostic(), file=sys.stderr)
                return 1
            load_state(root)
            try:
                check(root)
            except Invalid as error:
                print(str(error), file=sys.stderr)
                return 1
            print(json.dumps({'status': 'ok'}))
        elif args.command == 'build':
            changed = build(root)
            print(json.dumps({'status': 'built' if changed else 'up-to-date'}))
        else:
            if descriptor(root, JOURNAL) is None:
                print(json.dumps({'status': 'no-transaction'}))
                if unjournaled_transaction_dir(root):
                    print('ai-bootstrap: ' + unjournaled_diagnostic(), file=sys.stderr)
                return 0
            journal = json_file(root, JOURNAL)
            validate_future(root, journal)
            with writer(root):
                finish(root, json_file(root, JOURNAL))
            print(json.dumps({'status': 'recovered'}))
        return 0
    except (Invalid, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f'ai-bootstrap: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
