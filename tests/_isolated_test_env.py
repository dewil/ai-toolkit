"""Private filesystem paths for offline tests and their subprocesses."""

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from unittest.mock import patch


@contextmanager
def isolated_test_env(*, temp_root=None):
    with tempfile.TemporaryDirectory(prefix="toolkit-test-", dir=temp_root) as directory:
        home = Path(directory) / "home"
        tmp = Path(directory) / "tmp"
        home.mkdir(mode=0o700)
        tmp.mkdir(mode=0o700)
        environment = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "TMPDIR": str(tmp),
            "TEMP": str(tmp),
            "TMP": str(tmp),
        }
        with patch.dict(os.environ, environment), patch.object(tempfile, "tempdir", str(tmp)):
            yield


@contextmanager
def isolated_telegram_env(*, temp_root=None):
    with isolated_test_env(temp_root=temp_root):
        for name in ("AI_TOOLKIT_PROJECT_ROOT", "TELEGRAM_SNAPSHOT_STORE", "TELEGRAM_SNAPSHOT_MEDIA"):
            os.environ.pop(name, None)
        yield


def _owner_temp_root():
    from telegram_owner_client import _safe_parent
    from telegram_session_owner import Store

    store = Store()
    candidates = [os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")]
    candidates.extend(("/tmp", "/var/tmp"))
    rejected = []
    for candidate in dict.fromkeys(filter(None, candidates)):
        try:
            root = Path(candidate).resolve(strict=True)
            # Every component becomes an ancestor of the owner spool and attachments.
            for path in (root, *root.parents):
                info = store.inspect(path)
                if not _safe_parent(info):
                    rejected.append(
                        f"{path} (kind={info['kind']}, uid={info['uid']}, "
                        f"mode={info['mode']:04o}, acl_safe={info['acl_safe']})"
                    )
                    break
            else:
                if os.access(root, os.R_OK | os.W_OK | os.X_OK):
                    return root
                rejected.append(f"{root} (requires read, write and search access)")
        except (OSError, RuntimeError) as error:
            rejected.append(f"{candidate} ({error})")
    details = "; ".join(rejected)
    raise RuntimeError(
        f"Set TMPDIR to a writable owner-test directory with safe ancestors "
        f"(uid={os.getuid()}). Rejected: {details}"
    )


@contextmanager
def isolated_telegram_owner_env():
    with isolated_telegram_env(temp_root=_owner_temp_root()):
        yield
