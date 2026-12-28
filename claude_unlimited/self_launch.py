"""Starting this package, or a small helper script, in a new Python process
without running the current folder's code.

`python -m NAME` and `python -c CODE` both put the current folder first on the
import path. `claude-unlimited code` runs in whatever project the user is in,
so a cloned repository holding a `claude_unlimited` package, or just a
`secrets.py`, had its own file run in the process that holds every login.
Every place that starts Python again takes its command from here.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import config

# First in every `-c` script, before any other import: `sys` is built in, and
# entry 0 is the current folder.
DROP_CURRENT_FOLDER = "import sys; sys.path[:1] = []\n"
# The folder that holds this package.
PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)


def module_argv(*args: str, python: str = "", flags: tuple = ()) -> list:
    """The command that runs this package as `python -m` does, without the
    current folder on its import path."""
    python = python or sys.executable
    # Entry 0 is the current folder or the command's own. A package found only
    # there is a checkout run in place: the new process has to be told of it.
    installed = PACKAGE_PARENT in sys.path[1:]
    if installed and sys.version_info >= (3, 11):
        return [python, *flags, "-P", "-m", "claude_unlimited", *args]
    # Python 3.10 has no -P. One line and no single quote, so it also fits a
    # systemd unit.
    first = [] if installed else [PACKAGE_PARENT]
    code = (f"import sys; sys.path[:1] = {json.dumps(first)}; import runpy; "
            'runpy.run_module("claude_unlimited", run_name="__main__", alter_sys=True)')
    return [python, *flags, "-c", code, *args]


def safe_folder() -> str:
    """A folder to start such a process in: our own (0700), never the user's
    current one."""
    config.ensure_app_dir()
    return str(config.APP_DIR)
