#!/usr/bin/env python3
"""Plan, apply and recover updates to an existing .AI client (stdlib, POSIX)."""
from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import uuid

# Cache the pinned helper pair once; installed scripts may change during replay.
spec = importlib.util.spec_from_file_location('ai_sync_bootstrap', Path(__file__).with_name('ai-bootstrap.py'))
ab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ab)
Invalid = ab.Invalid
JOURNAL = '.ai-bootstrap/sync.json'
START = '.AI/START.md'
CORE = ('schema_version', 'layout_version', 'project_id', 'project_type', 'adapters')


def retirement_archive(path, receipt):
    if not path.startswith('skills/'):
        raise Invalid('Retirement is limited to skill sources')
    ab.destination(path)
    return '.ai-bootstrap/retired/' + receipt['sha256'] + '/' + path


def digest(value):
    return ab.sha(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode())


def refuse_other(root):
    for path in (ab.JOURNAL, ab.MIGRATION_JOURNAL):
        if ab.descriptor(root, path) is not None:
            raise Invalid('Pending bootstrap/migration transaction')


def regular(root, path):
    desc = ab.descriptor(root, path)
    if desc is not None and (desc['kind'] != 'file' or desc['mode'] & ~0o777):
        raise Invalid(f'Unsafe regular file/mode: {path}')
    return desc


def metadata(root, outputs=True):
    config = ab.json_file(root, ab.PROJECT)
    state = ab.load_state(root)
    if any(type(state.get(k)) is not int for k in ('schema_version', 'layout_version')):
        raise Invalid('Invalid state versions')
    for key, allowed in (('project_type', ab.TYPES), ('adapters', ab.ADAPTERS)):
        entries = config.get(key)
        if (not isinstance(entries, list) or any(not isinstance(p, str) or p not in allowed for p in entries)
                or len(entries) != len(set(entries))):
            raise Invalid(f'Invalid project {key}')
    if type(config.get('schema_version')) is not int or type(config.get('layout_version')) is not int:
        raise Invalid('Invalid project versions')
    intent = ab.json_file(root, ab.INTENT)
    if any(type(intent.get(k)) is not int for k in ('schema_version', 'layout_version')):
        raise Invalid('Invalid intent versions')
    if any(intent.get(k) != config.get(k) for k in CORE):
        raise Invalid('Intent identity/configuration differs')
    exclusions = []
    for key in ('local_only', 'skip_sync', 'overrides'):
        entries = intent.get(key)
        if not isinstance(entries, list) or any(not isinstance(p, str) for p in entries) or len(entries) != len(set(entries)):
            raise Invalid(f'Invalid intent {key}')
        for p in entries:
            ab.destination(p)
            if any(c in p for c in '*?[]'):
                raise Invalid('Exclusions are exact paths')
        exclusions.extend(entries)
    if len(exclusions) != len(set(exclusions)):
        raise Invalid('Overlapping exclusions')
    locals_ = state.get('local_files', [])
    if len(locals_) != len(set(locals_)) or not set(locals_) <= set(intent['local_only']):
        raise Invalid('Registered local ownership cannot be forgotten')
    if set(intent['local_only']) & set(state['source_files']):
        raise Invalid('Local ownership overlaps source state')
    if not set(intent['overrides']) <= set(state['source_files']):
        raise Invalid('Override requires a known upstream base')
    ab.validate_paths(list(state['source_files']) + exclusions)
    ab.validate_paths([ab.destination(p) for p in set(state['source_files']) | set(exclusions)])
    external = ab.external_tool_paths(state)
    for path in set(state['source_files']) | set(intent['local_only']):
        if path in external:
            if ab.descriptor(root, ab.destination(path), hash_file=False) is not None:
                raise Invalid(f'Legacy tool copy still present: {path}')
        elif regular(root, ab.destination(path)) is None:
            raise Invalid(f'Local deletion: {path}')
    sync = state.get('sync')
    if sync is not None and (not isinstance(sync, dict) or type(sync.get('schema_version')) is not int or sync.get('schema_version') != 1):
        raise Invalid('Unknown sync metadata')
    expected = sync.get('managed_start_sha256') if sync is not None else state.get('bootstrap_files', {}).get(START)
    start_bytes = ab.read_file(root, START)
    intact = ab.sha(start_bytes) == expected
    # Published migration appended this deterministic catalogue without updating
    # its bootstrap receipt. Prove the original prefix, never bless raw current bytes.
    if not intact and sync is None and isinstance(state.get('migration'), dict):
        catalogue = '\n'.join(f'- [{ab.destination(p)}]({ab.destination(p)[4:]})' for p in sorted(locals_))
        suffix = ('\n## Local project sources\n' + catalogue + '\n').encode()
        intact = start_bytes.endswith(suffix) and ab.sha(start_bytes[:-len(suffix)]) == expected
    if not re.fullmatch('[0-9a-f]{64}', str(expected)) or not intact:
        raise Invalid('Managed START was edited')
    ab.assert_layout(root)
    ab.assert_links(root)
    if outputs:
        ab.assert_outputs(root, state)
    ab.private_tracked(root)
    ab.private_ignored(root)
    return config, intent, state


@contextlib.contextmanager
def reader(root):
    import fcntl
    path = ab.checked(root, ab.TXN + '/lock')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Invalid('Unsafe lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Invalid('Another writer is active') from error
        yield
    finally:
        os.close(fd)


def healthy(root):
    refuse_other(root)
    if ab.descriptor(root, JOURNAL) is not None:
        raise Invalid('Pending sync: recover first')
    metadata(root)
    return ab.check(root)


def role_switch(old, state):
    ab.guard_profiles(old['context'], state['context'], sync=True)
    before, after = ab.links_for(old)[ab.ROLE_LINK], ab.links_for(state)[ab.ROLE_LINK]
    if before == after:
        return None
    if after != ab.ROLE_TARGET:
        raise Invalid('Cannot downgrade the native role layout')
    return {'path': ab.ROLE_LINK, 'before': {'kind': 'link', 'target': before},
            'after': {'kind': 'link', 'target': after}}


def action_order(path, archives):
    # Materialize all native profiles before the atomic switch. In particular
    # a crash must never expose an unprofiled role to the old Claude reader.
    if path in archives:
        return (0, path)
    if path.startswith(ab.ROLE_VIEW):
        return (1, path)
    return (2 if path == ab.ROLE_LINK else 3, path)


def proposal(args, root):
    refuse_other(root)
    if ab.descriptor(root, JOURNAL) is not None:
        raise Invalid('Pending sync: recover first')
    config, intent, old = metadata(root)
    previous_tools = ab.external_tool_sources(old)
    get, origin = ab.loader(args)
    raw = get('manifest.yaml')
    sections = ab.manifest(raw.decode())
    if any(t not in sections for t in config['project_type']):
        raise Invalid('Selected type absent from manifest')
    selected = sorted({p for t in ['universal'] + config['project_type'] for p in sections[t]})
    ab.validate_paths(selected)
    upstream = {p: get(p) for p in selected}
    external = set(previous_tools)
    new_placement = None
    if external:
        exclusions = set(intent['local_only'] + intent['skip_sync'] + intent['overrides'])
        if external & exclusions or not external <= set(selected) or args.retire_source:
            raise Invalid('External tool retirement or local override requires a separate plan')
        external.update(path for path in selected if path not in old['source_files']
                        and path not in exclusions and ab.is_tool_source(path))
        revision = origin.get('commit_sha')
        if not re.fullmatch(r'[0-9a-f]{40}', str(revision)):
            raise Invalid('External tool update requires a pinned source revision')
        manifest_hash = ab.sha(raw)
        with ab.tool_store() as store:
            receipt = ab.verify_tool_generation(store, revision)
        if receipt['manifest_sha256'] != manifest_hash:
            raise Invalid('Local package differs from the update manifest')
        for path in external:
            if receipt['files'].get(path, {}).get('sha256') != ab.sha(upstream[path]):
                raise Invalid(f'Local package differs from the update source: {path}')
        new_placement = {'schema_version': 1, 'revision': revision,
                         'manifest_sha256': manifest_hash, 'paths': sorted(external)}
    template = get('templates/ai/START.md')
    if sum(map(len, upstream.values())) + len(raw) + len(template) > ab.MAX_PACKAGE:
        raise Invalid('Source package too large')
    if args.bundle:
        bundle = Path(args.bundle).resolve()
        for path in selected + ['manifest.yaml', 'templates/ai/START.md']:
            regular(bundle, path)
    all_paths = sorted(set(selected) | set(old['source_files']) | set(intent['local_only']))
    ab.validate_paths(all_paths)
    ab.validate_paths([ab.destination(p) for p in all_paths])
    state = copy.deepcopy(old)
    effective, changes, conflicts, file_changes = {}, [], [], {}
    requested = getattr(args, 'retire_source', []) or []
    if len(requested) != len(set(requested)):
        raise Invalid('Duplicate retire source')
    retired, archive_guards = {}, set()
    prior_retired = old.get('sync', {}).get('retired_sources', {})
    if not isinstance(prior_retired, dict):
        raise Invalid('Invalid retirement history')
    for path in sorted(requested):
        ab.destination(path)
        if not path.startswith('skills/'):
            raise Invalid('Retirement is limited to skills, not policy rules')
        if path in upstream:
            raise Invalid(f'Retire source still shipped: {path}')
        if path in set(intent['local_only'] + intent['skip_sync'] + intent['overrides']):
            raise Invalid(f'Retire source has local ownership/exclusion: {path}')
        if path not in old['source_files']:
            receipt = prior_retired.get(path)
            if not isinstance(receipt, dict):
                raise Invalid(f'Unknown retire source: {path}')
            archive = retirement_archive(path, receipt)
            data = ab.read_file(root, archive)
            if ab.sha(data) != receipt['sha256'] or ab.blob(data) != receipt['blob_sha'] or ab.descriptor(root, ab.destination(path)) is not None:
                raise Invalid(f'Already-retired source drift: {path}')
            changes.append({'canonical': path, 'path': ab.destination(path), 'class': 'already-retired'})
            continue
        receipt = old['source_files'][path]
        expected = {'kind': 'file', 'sha256': receipt['sha256'], 'mode': int(receipt['mode'], 8) & 0o777}
        if regular(root, ab.destination(path)) != expected:
            raise Invalid(f'Retire source base mismatch: {path}')
        archive = retirement_archive(path, receipt)
        existing = regular(root, archive)
        if existing is not None and existing != expected:
            raise Invalid(f'Retirement backup drift: {path}')
        retired[path] = receipt
        file_changes[archive] = (ab.read_file(root, ab.destination(path)), expected['mode'])
        archive_guards.add(archive)
        del state['source_files'][path]
    for path in all_paths:
        target = ab.destination(path)
        if path in retired:
            changes.append({'canonical': path, 'path': target, 'class': 'retire'})
            continue
        cur = regular(root, target)
        base = old['source_files'].get(path)
        if path in previous_tools:
            data = previous_tools[path]
            cur = {'kind': 'file', 'sha256': ab.sha(data), 'mode': int(base['mode'], 8) & 0o777}
        else:
            data = ab.read_file(root, target) if cur else None
        new = upstream.get(path)
        reason = None
        if path in intent['local_only']:
            cls = 'local-only'
            if new is not None:
                reason = 'ownership-conflict'
        elif path in intent['skip_sync']:
            cls = 'skipped'
        elif path in intent['overrides']:
            cls = 'override'
        elif base is None:
            cls = 'new'
            if cur is not None:
                reason = 'ownership-conflict'
        elif new is None:
            cls = 'removed-upstream'
        elif cur['sha256'] == base['sha256'] == ab.sha(new):
            cls = 'unchanged'
        elif cur['sha256'] == ab.sha(new):
            cls = 'converged'
        elif cur['sha256'] == base['sha256']:
            cls = 'update'
        elif ab.sha(new) == base['sha256']:
            cls = 'local-edit'
        else:
            cls, reason = 'conflict', 'upstream-and-local-edit'
        changes.append({'canonical': path, 'path': target, 'class': cls})
        if reason:
            conflicts.append({'canonical': path, 'path': target, 'reason': reason})
        if not reason and cls in ('new', 'update', 'converged', 'unchanged'):
            data = new
            state['source_files'][path] = {'path': target, 'sha256': ab.sha(new), 'blob_sha': ab.blob(new),
                                          'mode': '100755' if path.startswith('scripts/') else '100644'}
            mode = 0o755 if path.startswith('scripts/') else 0o644
            if path not in external and cur != {'kind': 'file', 'sha256': ab.sha(new), 'mode': mode}:
                file_changes[target] = (new, mode)
        if data is not None and (base is not None or path in intent['local_only'] or cls == 'new'):
            effective[path] = data
    state['local_files'] = sorted(intent['local_only'])
    catalogue = '\n'.join(f'- [{ab.destination(p)}]({ab.destination(p)[4:]})'
                          for p in effective if not p.startswith('scripts/') and p not in external)
    text = template.decode()
    start = (text.replace('{{CATALOG}}', catalogue) if '{{CATALOG}}' in text else text + '\n' + catalogue + '\n').encode()
    if new_placement:
        state['tool_placement'] = new_placement
        start += ab.TOOL_GUIDE
    outputs, ctx = ab.context(config, effective, start, ab.json_file(root, ab.POLICY), intent=intent)
    canonical = {p: {'sha256': ab.sha(v), 'blob_sha': ab.blob(v)} for p, v in upstream.items()}
    origin['manifest_sha256'] = ab.sha(raw)
    origin['bundle_sha256'] = digest({'sources': canonical, 'start_template': ab.sha(template)})
    state['source'], state['context'] = origin, ctx
    state['sync'] = {**state.get('sync', {}), 'schema_version': 1, 'managed_start_sha256': ab.sha(start)}
    if retired:
        state['sync']['retired_sources'] = {**prior_retired, **retired}
    switch = role_switch(old, state)
    if switch:
        if ab.descriptor(root, ab.ROLE_VIEW[:-1]) is not None:
            raise Invalid('Native role output directory already exists')
        changes.append({'canonical': ab.ROLE_LINK, 'path': ab.ROLE_LINK, 'class': 'switch-role-view'})
    ab.check_role_tree(root, state)
    for path in ab.role_paths(state) - ab.role_paths(old):
        if ab.descriptor(root, path) is not None:
            raise Invalid(f'Native role destination already exists: {path}')
    file_changes.update({START: (start, 0o644), **{p: (v, ab.output_mode(p)) for p, v in outputs.items()}})
    # Preserve absence of optional metadata on an otherwise identical generation.
    if not state['local_files'] and 'local_files' not in old:
        del state['local_files']
    file_changes[ab.STATE] = (ab.encoded(state), 0o644)
    generation_changed = ab.read_file(root, ab.STATE) != ab.encoded(state)
    actions, dirs = [], set()
    for path, (data, mode) in file_changes.items():
        if ab.descriptor(root, path) == {'kind': 'file', 'sha256': ab.sha(data), 'mode': mode}:
            continue
        for parent in PurePosixPath(path).parents:
            if str(parent) != '.':
                dirs.add(str(parent))
    for path in sorted(dirs, key=lambda p: (p.count('/'), p)):
        before = ab.descriptor(root, path)
        if before is None:
            actions.append({'path': path, 'before': None, 'after': {'kind': 'dir'}})
        elif before != {'kind': 'dir'}:
            raise Invalid('Unsafe action parent')
    ordered = [*file_changes, *([ab.ROLE_LINK] if switch else [])]
    for path in sorted(ordered, key=lambda p: (p == ab.STATE, action_order(p, archive_guards))):
        if path == ab.ROLE_LINK:
            actions.append(switch)
            continue
        if path == ab.STATE:
            # All backups are written before any deletion; state commits last.
            for canonical, receipt in sorted(retired.items()):
                actions.append({'path': ab.destination(canonical),
                                'before': {'kind': 'file', 'sha256': receipt['sha256'], 'mode': int(receipt['mode'], 8) & 0o777},
                                'after': None})
        data, mode = file_changes[path]
        before = ab.descriptor(root, path)
        if before != {'kind': 'file', 'sha256': ab.sha(data), 'mode': mode} or (generation_changed and path in outputs):
            actions.append(ab.file_action(path, data, before, mode))
    mutated = {a['path'] for a in actions}
    inputs = {ab.PROJECT, ab.INTENT, ab.POLICY, ab.STATE, START, *old['context']['outputs'], *ab.LINKS,
              *(ab.destination(p) for p in effective), *archive_guards}
    guards = {p: ab.descriptor(root, p) for p in sorted(inputs - mutated)}
    value = {'schema_version': 1, 'kind': 'ai-sync', 'root': str(root), 'project_id': config['project_id'],
             'actions': actions, 'inputs': guards, 'state_before': base64.b64encode(ab.read_file(root, ab.STATE)).decode(), 'changes': changes, 'conflicts': conflicts,
             'source': origin, 'source_modes': ({p: ab.descriptor(Path(args.bundle).resolve(), p) for p in selected} if args.bundle else {}), 'effective_sha256': {p: ab.sha(v) for p, v in effective.items()}}
    if retired:
        value['schema_version'] = 2
        value['retire_sources'] = sorted(retired)
    if new_placement:
        value['schema_version'] = 3
    value['plan_sha256'] = digest(value)
    return value


def valid_descriptor(desc, directory=False):
    if desc == {'kind': 'dir'} and directory:
        return
    if (not isinstance(desc, dict) or set(desc) != {'kind', 'sha256', 'mode'} or desc['kind'] != 'file'
            or not re.fullmatch('[0-9a-f]{64}', str(desc['sha256'])) or type(desc['mode']) is not int
            or desc['mode'] & ~0o777):
        raise Invalid('Invalid file descriptor')


def validate_future(root, journal):
    if (not isinstance(journal, dict) or type(journal.get('schema_version')) is not int or journal.get('schema_version') not in (1, 2, 3)
            or journal.get('kind') != 'ai-sync' or journal.get('root') != str(root)
            or journal.get('project_id') != ab.json_file(root, ab.PROJECT).get('project_id')):
        raise Invalid('Foreign sync journal')
    retirement = journal.get('retire_sources', [])
    if (not isinstance(retirement, list) or any(not isinstance(p, str) for p in retirement)
            or retirement != sorted(set(retirement))
            or (journal['schema_version'] != 2 and 'retire_sources' in journal)
            or (journal['schema_version'] == 2 and not retirement)):
        raise Invalid('Invalid retirement journal version/list')
    retired_destinations = {ab.destination(p) for p in retirement}
    unsigned = {k: v for k, v in journal.items() if k != 'plan_sha256'}
    if digest(unsigned) != journal.get('plan_sha256') or journal.get('conflicts') != []:
        raise Invalid('Journal binding/conflicts invalid')
    actions = journal.get('actions')
    if not isinstance(actions, list) or not actions or actions[-1].get('path') != ab.STATE:
        raise Invalid('State must be last')
    pending = {}
    for a in actions:
        path = ab.safe_relative(a['path'])
        if path in pending:
            raise Invalid('Duplicate action')
        pending[path] = a
        if a['after'] is None:
            if path not in retired_destinations or set(a) != {'path', 'before', 'after'}:
                raise Invalid('Unapproved deletion')
            valid_descriptor(a['before'])
            continue
        if path == ab.ROLE_LINK:
            # Validated against both states and the exact operation below.
            continue
        valid_descriptor(a['after'], True)
        if a['before'] is not None:
            valid_descriptor(a['before'])
        if a['after']['kind'] == 'dir':
            if a['before'] is not None or set(a) != {'path', 'before', 'after'}:
                raise Invalid('Invalid parent creation')
        else:
            data = base64.b64decode(a['data'], validate=True)
            if len(data) > ab.MAX_FILE or ab.sha(data) != a['after']['sha256']:
                raise Invalid('Invalid action payload')
    def future(path):
        if path in pending:
            if pending[path]['after'] is None:
                raise Invalid('Retired file used as future source')
            return base64.b64decode(pending[path]['data'], validate=True)
        return ab.read_file(root, path)
    state = json.loads(future(ab.STATE))
    config = ab.json_file(root, ab.PROJECT)
    if any(type(config.get(k)) is not int for k in ('schema_version', 'layout_version')):
        raise Invalid('Project versions must be integers')
    if any(type(state.get(k)) is not int for k in ('schema_version', 'layout_version')):
        raise Invalid('Future state versions must be integers')
    ab.validate_state(state, config)
    old_bytes = base64.b64decode(journal['state_before'], validate=True)
    old = json.loads(old_bytes)
    if any(type(old.get(k)) is not int for k in ('schema_version', 'layout_version')):
        raise Invalid('Original state versions must be integers')
    ab.validate_state(old, config)
    switch = role_switch(old, state)
    if pending.get(ab.ROLE_LINK) != switch:
        raise Invalid('Unexpected or missing role switch')
    ab.check_role_tree(root, state)
    for path in ab.role_paths(state):
        change = pending.get(path)
        if change:
            prior = old['context']['outputs'].get(path)
            before = {'kind': 'file', 'mode': 0o600, 'sha256': prior} if prior else None
            if change['before'] != before:
                raise Invalid('Native role ownership drift')
    if pending[ab.STATE]['before']['sha256'] != ab.sha(old_bytes):
        raise Invalid('Original state receipt differs')
    external = ab.external_tool_paths(state)
    old_external = ab.external_tool_paths(old)
    intent = ab.json_file(root, ab.INTENT)
    excluded = set(intent['local_only'] + intent['skip_sync'] + intent['overrides'])
    loaded_tools = {}
    mutable = {'source', 'source_files', 'local_files', 'context', 'sync'}
    if journal['schema_version'] == 3:
        expected = old_external | {path for path in set(state['source_files']) - set(old['source_files'])
                                   if ab.is_tool_source(path) and path not in excluded}
        if not old_external or external != expected or external & excluded:
            raise Invalid('External tool placement differs from the prior state')
        for path in external:
            target = ab.destination(path)
            if target in pending or ab.descriptor(root, target, hash_file=False) is not None:
                raise Invalid('Update would write an external tool inside the project')
        loaded_tools = ab.external_tool_sources(state)
        mutable.add('tool_placement')
    elif old_external or external:
        raise Invalid('External tools require a version 3 sync journal')
    if {k: v for k, v in old.items() if k not in mutable} != {k: v for k, v in state.items() if k not in mutable}:
        raise Invalid('Protected state metadata changed')
    if set(old['source_files']) - set(state['source_files']) != set(retirement):
        raise Invalid('Tracked source was forgotten')
    intent = ab.json_file(root, ab.INTENT)
    archives = set()
    old_history = old.get('sync', {}).get('retired_sources', {})
    expected_history = dict(old_history)
    for canonical in retirement:
        receipt = old['source_files'][canonical]
        archive = retirement_archive(canonical, receipt)
        archives.add(archive)
        if canonical in set(intent['local_only'] + intent['skip_sync'] + intent['overrides']):
            raise Invalid('Cannot retire an excluded/local source')
        deletion = pending.get(ab.destination(canonical))
        expected = {'kind': 'file', 'sha256': receipt['sha256'], 'mode': int(receipt['mode'], 8) & 0o777}
        if not deletion or deletion['after'] is not None or deletion['before'] != expected:
            raise Invalid('Retirement deletion differs from original source')
        data = future(archive)
        if ab.sha(data) != receipt['sha256'] or ab.blob(data) != receipt['blob_sha']:
            raise Invalid('Retirement backup does not match original source')
        backup = pending.get(archive)
        if backup:
            if backup['after'] != expected or backup['before'] not in (None, expected):
                raise Invalid('Unsafe backup action')
            if actions.index(backup) >= actions.index(deletion):
                raise Invalid('Backup must precede deletion')
        elif regular(root, archive) != expected:
            raise Invalid('Retirement backup missing or changed')
        expected_history[canonical] = receipt
    if state.get('sync', {}).get('retired_sources', {}) != expected_history:
        raise Invalid('Retirement history differs')
    if state.get('local_files', []) != sorted(intent['local_only']):
        raise Invalid('Future local ownership differs')
    for p, receipt in state['source_files'].items():
        if p in loaded_tools:
            continue
        action = pending.get(ab.destination(p))
        if p in old['source_files'] and action is not None:
            before = action['before']
            if before is None or before['sha256'] not in (old['source_files'][p]['sha256'], action['after']['sha256']):
                raise Invalid('Tracked source action would overwrite a local edit')
        if p not in old['source_files']:
            if action is None or action['after']['kind'] != 'file' or action['before'] is not None:
                raise Invalid('New source requires an originally absent destination')
        if receipt != old['source_files'].get(p):
            data = future(ab.destination(p))
            if receipt['sha256'] != ab.sha(data) or receipt['blob_sha'] != ab.blob(data):
                raise Invalid('New upstream receipt differs')
    if state['project_id'] != journal['project_id'] or state['source'] != journal['source']:
        raise Invalid('Future state binding differs')
    sources = {p: loaded_tools[p] if p in loaded_tools else future(ab.destination(p))
               for p in sorted(set(state['source_files']) | set(state.get('local_files', [])))}
    if {p: ab.sha(v) for p, v in sources.items()} != journal['effective_sha256']:
        raise Invalid('Future source receipts differ')
    if state.get('sync', {}).get('schema_version') != 1 or state['sync'].get('managed_start_sha256') != ab.sha(future(START)):
        raise Invalid('Future START receipt differs')
    outputs, ctx = ab.context(config, sources, future(START), ab.json_file(root, ab.POLICY), intent=intent)
    if ctx != state['context'] or any(future(p) != v for p, v in outputs.items()):
        raise Invalid('Future context differs')
    intent = ab.json_file(root, ab.INTENT)
    forbidden = set(intent['local_only']) | set(intent['skip_sync']) | set(intent['overrides'])
    allowed = {ab.destination(p) for p in state['source_files'] if p not in forbidden | external} | {START, ab.STATE, *outputs, *archives}
    if switch:
        allowed.add(ab.ROLE_LINK)
    parents = {str(parent) for p in allowed for parent in PurePosixPath(p).parents if str(parent) != '.'}
    # Parent directory actions intentionally precede their descendants. Validate
    # collisions among approved file destinations; directories must be exact
    # parents of these validated destinations (checked below).
    ab.validate_paths(allowed)
    expected_order = sorted((p for p in pending if pending[p]['after'] and pending[p]['after']['kind'] == 'dir'), key=lambda p: (p.count('/'), p))
    expected_order += sorted((p for p in pending if pending[p]['after'] and pending[p]['after']['kind'] in ('file', 'link') and p != ab.STATE), key=lambda p: action_order(p, archives))
    expected_order += sorted(retired_destinations)
    expected_order.append(ab.STATE)
    if list(pending) != expected_order:
        raise Invalid('Invalid action order')
    for path, a in pending.items():
        if a['after'] is None:
            if path not in retired_destinations:
                raise Invalid('Unapproved retirement')
        elif a['after']['kind'] == 'dir':
            if path not in parents:
                raise Invalid('Unapproved parent')
        elif path == ab.ROLE_LINK:
            continue
        elif path not in allowed or (path not in archives and a['after']['mode'] != (0o755 if path.startswith('scripts/') else ab.output_mode(path))):
            raise Invalid('Unapproved action')
    guards = journal.get('inputs')
    if not isinstance(guards, dict) or set(guards) & set(pending):
        raise Invalid('Invalid guards')
    expected_inputs = {ab.PROJECT, ab.INTENT, ab.POLICY, ab.STATE, START, *outputs, *ab.LINKS,
                       *(ab.destination(p) for p in sources), *archives} - set(pending)
    if set(guards) != expected_inputs:
        raise Invalid('Missing/unapproved input guard')
    for path, desc in guards.items():
        if ab.descriptor(root, path) != desc:
            raise Invalid(f'Input drift: {path}')
    for a in actions:
        if ab.descriptor(root, a['path']) not in (a['before'], a['after']):
            raise Invalid(f'Action drift: {a["path"]}')
    # During replay the cutover may already have completed before state commit.
    ab.assert_links(root, state if switch and ab.descriptor(root, ab.ROLE_LINK) == switch['after'] else old)
    ab.private_tracked(root)
    ab.private_ignored(root)
    return state


def install_action(root, action):
    """Single mutating step; documented seam for independent crash tests."""
    path, after = action['path'], action['after']
    if ab.descriptor(root, path) != action['before']:
        raise Invalid(f'Concurrent edit: {path}')
    target = ab.checked(root, path)
    if after is None:
        target.unlink()
        ab.sync_dir(target.parent)
    elif path == ab.ROLE_LINK:
        temporary = target.parent / ('.agents-' + uuid.uuid4().hex)
        temporary.symlink_to(ab.ROLE_TARGET, target_is_directory=True)
        try:
            if ab.descriptor(root, path) != action['before']:
                raise Invalid('Role link changed during sync')
            os.replace(temporary, target)
            ab.sync_dir(target.parent)
        finally:
            temporary.unlink(missing_ok=True)
    elif after['kind'] == 'dir':
        target.mkdir()
        ab.sync_dir(target.parent)
    else:
        ab.write_project_file(root, target, base64.b64decode(action['data'], validate=True), after['mode'])
    if ab.descriptor(root, path) != after:
        raise Invalid(f'Post-write drift: {path}')


def finish(root, journal, replay=False):
    state = validate_future(root, journal)
    for action in journal['actions']:
        if action['path'] in (ab.ROLE_LINK, ab.STATE):
            ab.check_role_tree(root, state)
            ab.assert_outputs_for_roles(root, state)
        # Recheck retained inputs before each step, including the state commit.
        for path, desc in journal['inputs'].items():
            if ab.descriptor(root, path) != desc:
                raise Invalid(f'Input drift: {path}')
        for previous in journal['actions']:
            if ab.descriptor(root, previous['path']) not in (previous['before'], previous['after']):
                raise Invalid(f'Action drift: {previous["path"]}')
        if ab.descriptor(root, action['path']) != action['after'] or (not replay and action['before'] == action['after']):
            install_action(root, action)
    metadata(root)
    state = ab.load_state(root)
    if ab.current_context(root, state)[1] != state['context']:
        raise Invalid('Final context differs')
    (root / JOURNAL).unlink()
    ab.sync_dir(root / ab.TXN)


RELOCATION = 'ai-toolkit-relocation'
RESTORATION = 'ai-toolkit-relocation-rollback'


def relocation_proposal(root):
    refuse_other(root)
    if ab.descriptor(root, JOURNAL) is not None:
        raise Invalid('Pending sync: recover first')
    config, intent, state = metadata(root)
    if ab.external_tool_paths(state):
        raise Invalid('Project tools have already been relocated')
    revision = state['source'].get('commit_sha')
    if not re.fullmatch(r'[0-9a-f]{40}', str(revision)):
        raise Invalid('Relocation requires a pinned project revision')
    exclusions = set(intent['local_only'] + intent['skip_sync'] + intent['overrides'])
    files = state['source_files']
    paths = sorted(p for p in files if ab.is_tool_source(p) and p not in exclusions)
    if not paths:
        raise Invalid('No participating managed tools')
    placement = {'schema_version': 1, 'revision': revision,
                 'manifest_sha256': state['source']['manifest_sha256'], 'paths': paths}
    future = copy.deepcopy(state)
    future['tool_placement'] = placement
    changes = []
    actions = []
    with ab.tool_store() as store:
        receipt = ab.verify_tool_generation(store, revision)
    if receipt['manifest_sha256'] != placement['manifest_sha256']:
        raise Invalid('Local package differs from the project manifest')
    for path in paths:
        old = files[path]
        target = ab.destination(path)
        before = ab.descriptor(root, target)
        expected = {'kind': 'file', 'sha256': old['sha256'], 'mode': int(old['mode'], 8) & 0o777}
        match = receipt['files'].get(path, {}).get('sha256') == old['sha256']
        status = 'relocate' if match and before == expected else 'conflict'
        changes.append({'canonical': path, 'path': target, 'class': status})
        if status == 'relocate':
            actions.append({'path': target, 'before': before, 'after': None})
    conflicts = [change for change in changes if change['class'] == 'conflict']
    plan = {'schema_version': 1, 'kind': RELOCATION, 'root': str(root),
            'project_id': config['project_id'], 'changes': changes, 'conflicts': conflicts}
    if not conflicts:
        ab.check(root)
        start = ab.read_file(root, START)
        removed_links = {
            f'- [{ab.destination(path)}]({ab.destination(path)[4:]})'.encode()
            for path in paths if path.startswith('skills/')
        }
        next_start = b''.join(line for line in start.splitlines(keepends=True)
                              if line.rstrip(b'\r\n') not in removed_links) + ab.TOOL_GUIDE
        sources = {p: ab.read_file(root, ab.destination(p))
                   for p in set(files) | set(state.get('local_files', []))}
        outputs, context = ab.context(config, sources, next_start, ab.json_file(root, ab.POLICY), intent=intent)
        if any(ab.read_file(root, path) != content for path, content in outputs.items()):
            raise Invalid('Relocation would unexpectedly rewrite a generated entrypoint')
        future['context'] = context
        future.setdefault('sync', {'schema_version': 1})['managed_start_sha256'] = ab.sha(next_start)
        actions.extend((
            ab.file_action(START, next_start, ab.descriptor(root, START)),
            ab.file_action(ab.STATE, ab.encoded(future), ab.descriptor(root, ab.STATE)),
        ))
        retained = {ab.PROJECT, ab.INTENT, ab.POLICY, *outputs, *ab.LINKS}
        retained.update(ab.destination(p) for p in sources if p not in paths)
        plan['actions'] = actions
        plan['inputs'] = {p: ab.descriptor(root, p) for p in sorted(retained)}
    plan['plan_sha256'] = digest(plan)
    return plan


def relocation_authority(store, root, kind, plan_hash):
    folder = store / 'relocations'
    path = folder / (ab.sha(os.fsencode(root)) + '-' + kind + '.json')
    info = root.stat()
    expected = {'root': str(root), 'device': info.st_dev, 'inode': info.st_ino,
                'plan_sha256': plan_hash}
    return path, expected


def relocation_record(path):
    if not os.path.lexists(path):
        raise Invalid('No local authorization for this relocation or rollback')
    ab.tool_private(path.parent, 'dir', {0o700})
    if ab.tool_private(path, 'file', {0o600}).st_size > 4 * ab.MAX_FILE:
        raise Invalid('Local relocation record exceeds size limit')
    return json.loads(path.read_bytes(), object_pairs_hook=ab.tool_json_object)


def authorize_relocation(store, root, journal):
    kind = journal['kind']
    path, expected = relocation_authority(store, root, kind, journal['plan_sha256'])
    expected.update({'operation_id': journal['operation_id'], 'phase': 'pending'})
    if kind == RELOCATION:
        state = ab.load_state(root)
        paths = [entry['canonical'] for entry in journal['changes']]
        ab.require_tool_binding(store, root, state['project_id'], state['source']['commit_sha'], paths)
        backups = {}
        for step in journal['actions'][-2:]:
            name = step['path']
            original = ab.read_file(root, name)
            if ab.descriptor(root, name) != step['before'] or ab.sha(original) != step['before']['sha256']:
                raise Invalid(f'Cannot preserve original relocation metadata: {name}')
            backups[name] = base64.b64encode(original).decode()
        expected.update({'forward': journal, 'backups': backups})
    record = ab.encoded(expected)
    if len(record) > 4 * ab.MAX_FILE:
        raise Invalid('Local relocation record exceeds size limit')
    path.parent.mkdir(mode=0o700, exist_ok=True)
    ab.tool_private(path.parent, 'dir', {0o700})
    ab.sync_dir(store)
    if os.path.lexists(path):
        ab.tool_private(path, 'file', {0o600})
    ab.atomic_bytes(path, record)


def verify_relocation_record(store, root, journal, kind):
    unsigned = {k: v for k, v in journal.items() if k not in ('plan_sha256', 'operation_id')}
    plan_hash = journal.get('plan_sha256')
    operation_id = journal.get('operation_id')
    if (journal.get('kind') != kind or journal.get('schema_version') != 1
            or not re.fullmatch(r'[0-9a-f]{32}', str(operation_id))
            or journal.get('root') != str(root) or journal.get('conflicts') != []
            or plan_hash != digest(unsigned)):
        raise Invalid('Invalid relocation journal')
    authorization, expected = relocation_authority(store, root, kind, plan_hash)
    stored = relocation_record(authorization)
    expected['operation_id'] = operation_id
    if stored.get('phase') not in ('pending', 'committed') or any(
            stored.get(k) != v for k, v in expected.items()):
        raise Invalid('Relocation authorization differs from plan or physical root')
    return stored


def verify_forward(store, root, journal):
    stored = verify_relocation_record(store, root, journal, RELOCATION)
    if stored['forward'] != journal:
        raise Invalid('Local relocation record differs from journal')
    actions = journal['actions']
    if (len(actions) < 3 or actions[-2]['path'] != START
            or actions[-1]['path'] != ab.STATE):
        raise Invalid('Relocation must commit state last')
    state = json.loads(base64.b64decode(actions[-1]['data'], validate=True))
    config = ab.json_file(root, ab.PROJECT)
    ab.validate_state(state, config)
    if state['project_id'] != journal['project_id']:
        raise Invalid('Project identity differs from relocation')
    paths = sorted(ab.external_tool_paths(state))
    if [a['path'] for a in actions[:-2]] != [ab.destination(p) for p in paths]:
        raise Invalid('Unapproved relocation destinations')
    for action, path in zip(actions[:-2], paths):
        source = state['source_files'][path]
        before = {'kind': 'file', 'sha256': source['sha256'], 'mode': int(source['mode'], 8) & 0o777}
        if action != {'path': ab.destination(path), 'before': before, 'after': None}:
            raise Invalid('Relocation deletion differs from trusted source')
    return stored, ab.external_tool_sources(state)


def restoration_recipe(store, root):
    location, _ = relocation_authority(store, root, RELOCATION, None)
    forward = relocation_record(location)['forward']
    receipt, sources = verify_forward(store, root, forward)
    if receipt['phase'] != 'committed':
        raise Invalid('No committed local relocation to roll back')
    data = {ab.destination(path): content for path, content in sources.items()}
    for name in (START, ab.STATE):
        data[name] = base64.b64decode(receipt['backups'][name], validate=True)
    actions = []
    for step in forward['actions']:
        name = step['path']
        if ab.sha(data[name]) != step['before']['sha256']:
            raise Invalid(f'Cannot restore different bytes: {name}')
        actions.append({'path': name, 'before': step['after'], 'after': step['before']})
    plan = {'schema_version': 1, 'kind': RESTORATION, 'root': str(root),
            'project_id': forward['project_id'], 'forward_operation_id': forward['operation_id'],
            'changes': [
                {'path': a['path'], 'class': 'restore'} for a in actions],
            'conflicts': [], 'actions': actions, 'inputs': forward['inputs']}
    plan['plan_sha256'] = digest(plan)
    return plan, data


def check_restore_parents(root, actions):
    for step in actions:
        parent = str(PurePosixPath(step['path']).parent)
        if ab.descriptor(root, parent) != {'kind': 'dir'}:
            raise Invalid(f'Rollback parent directory is missing or unsafe: {parent}')


def restoration_proposal(store, root):
    state = healthy(root)
    if not ab.external_tool_paths(state):
        raise Invalid('Project has no external tool placement to roll back')
    plan, _ = restoration_recipe(store, root)
    check_restore_parents(root, plan['actions'])
    for path, desc in plan['inputs'].items():
        if ab.descriptor(root, path) != desc:
            raise Invalid(f'Rollback input drift: {path}')
    for action in plan['actions']:
        if ab.descriptor(root, action['path']) != action['before']:
            raise Invalid(f'Rollback requires the original relocated revision and paths: {action["path"]}')
    return plan


def finish_relocation(store, root, journal, replay=False):
    data = {}
    kind = journal['kind']
    if kind == RESTORATION:
        receipt = verify_relocation_record(store, root, journal, RESTORATION)
        plan, data = restoration_recipe(store, root)
        if {k: v for k, v in journal.items() if k != 'operation_id'} != plan:
            raise Invalid('Rollback plan differs from the original local record')
        check_restore_parents(root, journal['actions'])
    else:
        receipt, sources = verify_forward(store, root, journal)
        if receipt['phase'] == 'pending':
            state = json.loads(base64.b64decode(journal['actions'][-1]['data'], validate=True))
            ab.require_tool_binding(store, root, state['project_id'], state['source']['commit_sha'], sources)
    actions = journal['actions']
    committed = receipt['phase'] == 'committed'
    for action in actions:
        for path, desc in journal['inputs'].items():
            if ab.descriptor(root, path) != desc:
                raise Invalid(f'Relocation input drift: {path}')
        for previous in actions:
            allowed = (previous['after'],) if committed else (previous['before'], previous['after'])
            if ab.descriptor(root, previous['path']) not in allowed:
                raise Invalid(f'Relocation action drift: {previous["path"]}')
        current = ab.descriptor(root, action['path'])
        if not committed and (current != action['after'] or (not replay and action['before'] == action['after'])):
            if data:
                action = dict(action, data=base64.b64encode(data[action['path']]).decode())
            install_action(root, action)
    _, _, state = metadata(root)
    if ab.current_context(root, state)[1] != state['context']:
        raise Invalid('Relocation context differs')
    if not committed:
        path, _ = relocation_authority(store, root, kind, journal['plan_sha256'])
        ab.atomic_bytes(path, ab.encoded(dict(receipt, phase='committed')))
    (root / JOURNAL).unlink()
    ab.sync_dir(root / ab.TXN)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'apply', 'check', 'recover', 'relocate-plan', 'relocate',
                                            'rollback-relocate-plan', 'rollback-relocate'))
    parser.add_argument('--root', required=True, type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--bundle', type=Path)
    source.add_argument('--source-base')
    parser.add_argument('--expect-plan')
    parser.add_argument('--retire-source', action='append', default=[], metavar='CANONICAL_PATH',
                        help='Explicitly archive and retire an unchanged, no-longer-shipped skill source')
    args = parser.parse_args(argv)
    root = args.root.absolute()
    try:
        if args.retire_source and args.command not in ('plan', 'apply'):
            raise Invalid('--retire-source is only valid for plan/apply')
        if args.root.is_symlink() or not root.is_dir():
            raise Invalid('Use an existing actual client root')
        refuse_other(root)
        if args.command in ('relocate-plan', 'rollback-relocate-plan'):
            with reader(root):
                if args.command == 'relocate-plan':
                    p = relocation_proposal(root)
                else:
                    with ab.tool_store() as store:
                        p = restoration_proposal(store, root)
            print(json.dumps({'status': 'planned', 'applicable': not p['conflicts'],
                              'plan_sha256': p['plan_sha256'], 'changes': p['changes'],
                              'conflicts': p['conflicts']}, ensure_ascii=False))
        elif args.command in ('relocate', 'rollback-relocate'):
            if not re.fullmatch('[0-9a-f]{64}', str(args.expect_plan)):
                raise Invalid('--expect-plan SHA256 is required')
            restoring = args.command == 'rollback-relocate'
            with ab.writer(root), ab.tool_store() as store:
                p = restoration_proposal(store, root) if restoring else relocation_proposal(root)
                if p['conflicts'] or p['plan_sha256'] != args.expect_plan:
                    raise Invalid('Stale or conflicting relocation plan')
                journal = dict(p, operation_id=uuid.uuid4().hex)
                authorize_relocation(store, root, journal)
                ab.atomic_bytes(root / JOURNAL, ab.encoded(journal))
                finish_relocation(store, root, journal)
            print(json.dumps({'status': 'restored' if restoring else 'relocated'}))
        elif args.command == 'plan':
            p = proposal(args, root)
            print(json.dumps({'status': 'planned' if p['actions'] else 'up-to-date', 'applicable': not p['conflicts'],
                              'plan_sha256': p['plan_sha256'], 'changes': p['changes'], 'conflicts': p['conflicts']}, ensure_ascii=False))
        elif args.command == 'apply':
            if not re.fullmatch('[0-9a-f]{64}', str(args.expect_plan)):
                raise Invalid('--expect-plan SHA256 is required')
            with ab.writer(root):
                p = proposal(args, root)
                if p['plan_sha256'] != args.expect_plan or p['conflicts']:
                    raise Invalid('Stale or conflicting plan')
                if p['actions']:
                    validate_future(root, p)
                    ab.atomic_bytes(root / JOURNAL, ab.encoded(p))
                    finish(root, p)
                else:
                    healthy(root)
            print(json.dumps({'status': 'applied' if p['actions'] else 'up-to-date'}))
        elif args.command == 'check':
            with reader(root):
                healthy(root)
            print(json.dumps({'status': 'ok'}))
        else:
            with ab.writer(root):
                refuse_other(root)
                if ab.descriptor(root, JOURNAL) is None:
                    healthy(root)
                else:
                    journal = ab.json_file(root, JOURNAL)
                    if journal.get('kind') in (RELOCATION, RESTORATION):
                        with ab.tool_store() as store:
                            finish_relocation(store, root, journal, replay=True)
                    else:
                        finish(root, journal, replay=True)
            print(json.dumps({'status': 'recovered'}))
        return 0
    except (Invalid, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        print(f'ai-sync: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
