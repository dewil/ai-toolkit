"""Private filesystem paths for offline tests and their subprocesses."""

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from unittest.mock import patch


@contextmanager
def isolated_test_env():
    with tempfile.TemporaryDirectory(prefix="toolkit-test-") as directory:
        home = Path(directory) / "home"
        tmp = Path(directory) / "tmp"
        home.mkdir()
        tmp.mkdir()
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
def isolated_telegram_env():
    with isolated_test_env():
        for name in ("AI_TOOLKIT_PROJECT_ROOT", "TELEGRAM_SNAPSHOT_STORE", "TELEGRAM_SNAPSHOT_MEDIA"):
            os.environ.pop(name, None)
        yield
