import io
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from claude_unlimited import updater
from claude_unlimited.updater import Release, UpdateError


def _response(payload):
    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(payload).encode()

        def geturl(self):
            return "https://api.github.com/whatever"

    return _Ctx()


def _opener_for(pages):
    """Serves canned JSON per URL. Fails loudly on an unexpected URL, so a
    test can never accidentally reach the network."""
    def opener(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        for fragment, payload in pages.items():
            if fragment in url:
                return _response(payload)
        raise AssertionError(f"unexpected URL: {url}")
    return opener


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


# ---- version comparison ----

@pytest.mark.parametrize("candidate,current,expected", [
    ("0.2.0", "0.1.0", True),
    ("v0.2.0", "0.1.0", True),
    ("0.1.0", "0.1.0", False),
    ("0.1.0", "0.2.0", False),
    ("1.0.0", "0.9.9", True),
    ("0.10.0", "0.9.0", True),      # numeric, not lexical
])
def test_is_newer(candidate, current, expected):
    assert updater.is_newer(candidate, current) is expected


def test_parse_version_stops_at_the_first_non_numeric_part():
    assert updater.parse_version("v1.2.3-rc1") == (1, 2, 3)


# ---- checking ----

def test_check_returns_none_when_already_current():
    opener = _opener_for({"releases/latest": {"tag_name": "v0.1.0"}})
    assert updater.check_for_update("0.1.0", opener=opener) is None


def test_check_resolves_the_tag_to_a_commit_sha():
    sha = "a" * 40
    opener = _opener_for({
        "releases/latest": {"tag_name": "v0.2.0", "body": "notes here"},
        "commits/v0.2.0": {"sha": sha},
    })
    release = updater.check_for_update("0.1.0", opener=opener)
    assert release == Release(version="0.2.0", tag="v0.2.0", commit_sha=sha, notes="notes here")


def test_check_rejects_an_unusable_sha():
    opener = _opener_for({
        "releases/latest": {"tag_name": "v0.2.0"},
        "commits/v0.2.0": {"sha": "not-a-sha"},
    })
    with pytest.raises(UpdateError, match="unusable commit SHA"):
        updater.check_for_update("0.1.0", opener=opener)


def test_check_surfaces_a_network_failure_rather_than_pretending_it_is_current():
    def opener(request, timeout=None):
        raise OSError("no route to host")
    with pytest.raises(UpdateError, match="Could not reach GitHub"):
        updater.check_for_update("0.1.0", opener=opener)


# ---- staging: the content verification ----

def test_stage_refuses_when_the_downloaded_commit_is_not_the_one_announced(tmp_path):
    """The whole point of the check: a tree whose contents were altered cannot
    produce the SHA the release named."""
    release = Release(version="0.2.0", tag="v0.2.0", commit_sha="a" * 40, notes="")
    dest = tmp_path / "staged"

    def runner(cmd, **kw):
        if cmd[1] == "clone":
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
            return _completed()
        return _completed(stdout="b" * 40)  # a different commit than announced

    with pytest.raises(UpdateError, match="does not match"):
        updater.stage_release(release, dest, runner=runner)
    assert not dest.exists()  # nothing half-downloaded is left behind


def test_stage_accepts_a_matching_commit(tmp_path):
    sha = "c" * 40
    release = Release(version="0.2.0", tag="v0.2.0", commit_sha=sha, notes="")
    dest = tmp_path / "staged"

    def runner(cmd, **kw):
        if cmd[1] == "clone":
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
            return _completed()
        return _completed(stdout=sha + "\n")

    assert updater.stage_release(release, dest, runner=runner) == dest


def test_stage_reports_a_failed_clone(tmp_path):
    release = Release(version="0.2.0", tag="v0.2.0", commit_sha="d" * 40, notes="")

    def runner(cmd, **kw):
        return _completed(returncode=128, stderr="fatal: not found")

    with pytest.raises(UpdateError, match="Could not download"):
        updater.stage_release(release, tmp_path / "staged", runner=runner)


# ---- installing: rollback safety ----

def _prepare(tmp_path):
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "pyproject.toml").write_text("")
    (staged / "marker.txt").write_text("new")
    app = tmp_path / "app"
    app.mkdir()
    (app / "marker.txt").write_text("old")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("")
    # The console scripts pip regenerates on install — the aliaser links these
    # out to bin_dir. Both names, so a real install exposes `cu` too.
    (venv_bin / "claude-unlimited").write_text("#!/bin/sh\n")
    (venv_bin / "cu").write_text("#!/bin/sh\n")
    bin_dir = tmp_path / "bin"
    return staged, app, tmp_path / "app.previous", venv_bin / "python", bin_dir


def test_install_replaces_the_app_and_keeps_the_previous_copy(tmp_path):
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    updater.install_staged(staged, runner=lambda *a, **k: _completed(),
                            app_dir=app, previous_dir=previous, venv_python=venv,
                            bin_dir=bin_dir)
    assert (app / "marker.txt").read_text() == "new"
    assert (previous / "marker.txt").read_text() == "old"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink behaviour")
def test_install_links_both_cli_names_including_cu(tmp_path):
    # The reported bug: `cu` never reached the user's bin dir on install/update.
    # A successful install must link BOTH names out of the venv.
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    updater.install_staged(staged, runner=lambda *a, **k: _completed(),
                            app_dir=app, previous_dir=previous, venv_python=venv,
                            bin_dir=bin_dir)
    for name in ("claude-unlimited", "cu"):
        link = bin_dir / name
        assert link.is_symlink(), name
        assert link.resolve() == (venv.parent / name).resolve()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink behaviour")
def test_ensure_cli_aliases_self_heals_a_missing_alias(tmp_path):
    # An install that predates the `cu` alias has only claude-unlimited linked;
    # the next update must add the missing one without disturbing the other.
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "claude-unlimited").write_text("#!/bin/sh\n")
    (venv_bin / "cu").write_text("#!/bin/sh\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude-unlimited").symlink_to(venv_bin / "claude-unlimited")
    assert not (bin_dir / "cu").exists()

    updater.ensure_cli_aliases(venv_scripts=venv_bin, bin_dir=bin_dir)

    assert (bin_dir / "cu").is_symlink()
    assert (bin_dir / "cu").resolve() == (venv_bin / "cu").resolve()
    assert (bin_dir / "claude-unlimited").is_symlink()  # untouched


def test_install_rolls_back_when_the_new_version_cannot_be_imported(tmp_path):
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)

    def runner(cmd, **kw):
        if cmd[1:3] == ["-c", "import claude_unlimited.cli"]:
            return _completed(returncode=1, stderr="ImportError: boom")
        return _completed()

    with pytest.raises(UpdateError, match="could not be imported, rolled back"):
        updater.install_staged(staged, runner=runner, app_dir=app,
                                previous_dir=previous, venv_python=venv, bin_dir=bin_dir)
    assert (app / "marker.txt").read_text() == "old"  # the working version is back


def _install_this_package(tmp_path, added_to_daemon=""):
    """Updates to a copy of this package. pip is a stand-in, the check runs for real."""
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    shutil.copytree(Path(updater.__file__).parent, staged / "claude_unlimited",
                    ignore=shutil.ignore_patterns("__pycache__"))
    with (staged / "claude_unlimited" / "daemon.py").open("a", encoding="utf-8") as daemon:
        daemon.write(added_to_daemon)

    def runner(cmd, **kw):
        if "pip" in cmd:
            return _completed()
        return subprocess.run([sys.executable, *cmd[1:]], env={**os.environ, "PYTHONPATH": str(app)}, **kw)

    updater.install_staged(staged, runner=runner, app_dir=app, previous_dir=previous,
                            venv_python=venv, bin_dir=bin_dir)


def test_install_keeps_a_new_version_whose_daemon_can_be_imported(tmp_path):
    _install_this_package(tmp_path)
    assert (tmp_path / "app" / "marker.txt").read_text() == "new"


def test_install_rolls_back_when_the_daemon_needs_a_module_that_is_missing(tmp_path):
    """A dependency added in the new version: the update installs with --no-deps."""
    with pytest.raises(UpdateError, match="rolled back: ModuleNotFoundError: No module named 'added_dependency'"):
        _install_this_package(tmp_path, "\nimport added_dependency\n")
    assert (tmp_path / "app" / "marker.txt").read_text() == "old"


def test_install_rolls_back_when_pip_fails(tmp_path):
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        if "install" in cmd and str(app) in cmd and len(calls) == 1:
            return _completed(returncode=1, stderr="pip exploded")
        return _completed()

    with pytest.raises(UpdateError, match="rolled back"):
        updater.install_staged(staged, runner=runner, app_dir=app,
                                previous_dir=previous, venv_python=venv)
    assert (app / "marker.txt").read_text() == "old"


def test_install_refuses_a_tree_that_is_not_this_project(tmp_path):
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    (staged / "pyproject.toml").unlink()
    with pytest.raises(UpdateError, match="does not look like this project"):
        updater.install_staged(staged, runner=lambda *a, **k: _completed(),
                                app_dir=app, previous_dir=previous, venv_python=venv)
    assert (app / "marker.txt").read_text() == "old"


def test_install_refuses_without_a_virtualenv(tmp_path, monkeypatch):
    """POSIX only: install.sh always builds the venv, so its absence there is a
    broken install. Windows has no venv by design — see the test below."""
    monkeypatch.setattr(updater, "_is_windows", lambda: False)
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    venv.unlink()
    with pytest.raises(UpdateError, match="No virtual environment"):
        updater.install_staged(staged, runner=lambda *a, **k: _completed(),
                                app_dir=app, previous_dir=previous, venv_python=venv)


# ---- Windows: read-only git objects, and the venv that never exists ----

def test_windows_alias_preserves_launcher_encoding(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(updater, "_is_windows", lambda: True)
    windows_apps = tmp_path / "Microsoft" / "WindowsApps"
    windows_apps.mkdir(parents=True)
    launcher = (
        '@echo off\r\nchcp 65001 >nul\r\n'
        '"scripts-éł漢\\claude-unlimited.exe" %*\r\n'
    ).encode("utf-8")
    (windows_apps / "claude-unlimited.cmd").write_bytes(launcher)

    updater.ensure_cli_aliases()

    assert (windows_apps / "cu.cmd").read_bytes() == launcher.replace(
        b"claude-unlimited.exe", b"cu.exe")


def _make_readonly_git_checkout(root: Path) -> Path:
    """A directory shaped like the leftover a failed update leaves behind: a
    `.git` whose pack files carry the read-only bit git sets on them."""
    pack = root / ".git" / "objects" / "pack"
    pack.mkdir(parents=True)
    blob = pack / "pack-deadbeef.pack"
    blob.write_bytes(b"PACK")
    os.chmod(blob, stat.S_IREAD)
    return blob


def test_rmtree_removes_a_checkout_whose_git_objects_are_read_only(tmp_path):
    """`rmtree(ignore_errors=True)` silently left this behind on Windows, because
    a read-only file cannot be deleted there at all."""
    root = tmp_path / "staged-update"
    root.mkdir()
    _make_readonly_git_checkout(root)

    updater._rmtree(root)

    assert not root.exists()


def test_stage_release_clears_a_leftover_read_only_clone(tmp_path):
    """The reported bug: a previous attempt left `.git` behind, and every later
    download failed with "destination path already exists and is not an empty
    directory" — permanently, since the retry hit the same leftover."""
    sha = "e" * 40
    release = Release(version="1.2.7", tag="v1.2.7", commit_sha=sha, notes="")
    dest = tmp_path / "staged-update"
    dest.mkdir()
    _make_readonly_git_checkout(dest)

    def runner(cmd, **kw):
        if cmd[1] == "clone":
            target = Path(cmd[-1])
            # Behave exactly as real git does rather than assuming a clean slate.
            if target.exists() and any(target.iterdir()):
                return _completed(returncode=128, stderr=(
                    f"fatal: destination path '{target}' already exists "
                    f"and is not an empty directory."))
            target.mkdir(parents=True, exist_ok=True)
            return _completed()
        return _completed(stdout=sha + "\n")

    assert updater.stage_release(release, dest, runner=runner) == dest


def test_stage_release_reports_a_staging_dir_it_cannot_clear(tmp_path, monkeypatch):
    """If the directory still cannot be emptied, say so in terms that name the
    path — never fall through to git's confusing "already exists" message."""
    dest = tmp_path / "staged-update"
    dest.mkdir()
    (dest / "stuck.txt").write_text("x")
    monkeypatch.setattr(updater, "_rmtree", lambda path: None)  # a delete that fails

    release = Release(version="1.2.7", tag="v1.2.7", commit_sha="f" * 40, notes="")
    with pytest.raises(UpdateError, match="Could not clear the staging directory"):
        updater.stage_release(release, dest, runner=lambda *a, **k: _completed())


def test_install_on_windows_without_a_venv_uses_the_user_site(tmp_path, monkeypatch):
    """install.ps1 installs with `pip install --user` and never creates a venv,
    so demanding one told Windows users to re-run a bash script they never ran."""
    monkeypatch.setattr(updater, "_is_windows", lambda: True)
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)  # not inside a virtualenv
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    venv.unlink()  # no venv anywhere, as on a real Windows install
    commands = []

    def runner(cmd, **kw):
        commands.append(cmd)
        return _completed()

    updater.install_staged(staged, runner=runner, app_dir=app,
                            previous_dir=previous, venv_python=venv, bin_dir=bin_dir)

    assert (app / "marker.txt").read_text() == "new"
    pip_cmd = next(c for c in commands if "pip" in c)
    assert "--user" in pip_cmd
    assert pip_cmd[0] == sys.executable  # the running interpreter, not a missing venv


def test_install_prefers_a_real_venv_over_the_user_site(tmp_path, monkeypatch):
    """A venv that does exist still wins on Windows — only its absence falls back."""
    monkeypatch.setattr(updater, "_is_windows", lambda: True)
    staged, app, previous, venv, bin_dir = _prepare(tmp_path)
    commands = []

    updater.install_staged(staged, runner=lambda cmd, **kw: (commands.append(cmd), _completed())[1],
                            app_dir=app, previous_dir=previous, venv_python=venv, bin_dir=bin_dir)

    pip_cmd = next(c for c in commands if "pip" in c)
    assert pip_cmd[0] == str(venv)
    assert "--user" not in pip_cmd


# ---- the source cannot be redirected ----

def test_update_source_is_hardcoded_not_configurable():
    """A compromised config file must not be able to point the updater at a
    different repository."""
    assert updater.CLONE_URL == "https://github.com/DevDock-AI/claude-unlimited.git"
    assert updater.RELEASES_LATEST_URL.startswith("https://api.github.com/repos/DevDock-AI/claude-unlimited/")
    source = Path(updater.__file__).read_text()
    assert "load_pool" not in source and "update_settings" not in source


# ---- mode policy ----

def _cycle_env(tmp_path, sha="e" * 40):
    pages = {"releases/latest": {"tag_name": "v0.2.0", "body": "n"}, "commits/v0.2.0": {"sha": sha}}
    staged = tmp_path / "staged"

    def runner(cmd, **kw):
        if cmd[1] == "clone":
            d = Path(cmd[-1]); d.mkdir(parents=True, exist_ok=True)
            (d / "pyproject.toml").write_text("")
            return _completed()
        if cmd[1] == "-C":
            return _completed(stdout=sha)
        return _completed()
    return _opener_for(pages), runner, staged


def test_manual_mode_reports_but_downloads_nothing(tmp_path):
    opener, runner, staged = _cycle_env(tmp_path)
    out = updater.run_update_cycle("0.1.0", "manual", opener=opener, runner=runner, staging_dir=staged)
    assert out.action == "available" and out.release.version == "0.2.0"
    assert not staged.exists()
    assert out.needs_restart is False


def test_auto_download_mode_stages_but_does_not_install(tmp_path, monkeypatch):
    opener, runner, staged = _cycle_env(tmp_path)
    monkeypatch.setattr(updater, "install_staged",
                        lambda *a, **k: pytest.fail("must not install in auto_download mode"))
    out = updater.run_update_cycle("0.1.0", "auto_download", opener=opener, runner=runner, staging_dir=staged)
    assert out.action == "downloaded"
    assert staged.exists()


def test_auto_install_mode_installs(tmp_path, monkeypatch):
    opener, runner, staged = _cycle_env(tmp_path)
    installed = []
    monkeypatch.setattr(updater, "install_staged", lambda s, **k: installed.append(s))
    out = updater.run_update_cycle("0.1.0", "auto_install", opener=opener, runner=runner, staging_dir=staged)
    assert out.action == "installed" and out.needs_restart is True
    assert installed


def test_cycle_never_raises_on_a_network_failure(tmp_path):
    def opener(request, timeout=None):
        raise OSError("offline")
    out = updater.run_update_cycle("0.1.0", "auto_install", opener=opener, staging_dir=tmp_path / "s")
    assert out.action == "none" and "Could not reach GitHub" in out.error


def test_a_failed_install_reports_downloaded_not_installed(tmp_path, monkeypatch):
    opener, runner, staged = _cycle_env(tmp_path)
    def boom(*a, **k): raise UpdateError("install blew up")
    monkeypatch.setattr(updater, "install_staged", boom)
    out = updater.run_update_cycle("0.1.0", "auto_install", opener=opener, runner=runner, staging_dir=staged)
    assert out.action == "downloaded" and "install blew up" in out.error
    assert out.needs_restart is False


def test_no_update_available_is_not_an_error(tmp_path):
    opener = _opener_for({"releases/latest": {"tag_name": "v0.1.0"}})
    out = updater.run_update_cycle("0.1.0", "auto_install", opener=opener, staging_dir=tmp_path / "s")
    assert out.action == "none" and out.error is None and out.release is None


def test_a_repo_with_no_releases_is_not_an_error(tmp_path):
    """`releases/latest` 404s until the first release exists. That is a normal
    state, not something to report as a failure."""
    import urllib.error

    def opener(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    out = updater.run_update_cycle("0.1.0", "auto_install", opener=opener, staging_dir=tmp_path / "s")
    assert out.error is None and out.release is None
    # Not "none": that means "checked, you already have the newest release",
    # and the dashboard says exactly that. A repo with nothing published is a
    # different fact, and claiming the person is up to date would be false.
    assert out.action == "no_releases"


def test_other_http_errors_are_still_reported(tmp_path):
    import urllib.error

    def opener(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, None)

    out = updater.run_update_cycle("0.1.0", "manual", opener=opener, staging_dir=tmp_path / "s")
    assert out.action == "none" and "HTTP 503" in out.error


# ---- idle gating (daemon policy, not updater internals) ----

def test_install_is_held_back_while_the_pool_is_in_use(monkeypatch, tmp_path):
    """Installing swaps the running code and needs a restart, so it must never
    land mid-session. The download still happens; only applying it waits."""
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: False)

    seen = {}

    def fake_cycle(version, mode, **kw):
        seen["mode"] = mode
        return updater.UpdateOutcome(
            release=Release(version="9.9.9", tag="v9.9.9", commit_sha="f" * 40, notes=""),
            action="downloaded")

    monkeypatch.setattr(daemon_mod.updater, "run_update_cycle", fake_cycle)
    state = daemon_mod._run_update_check(_settings_with_mode("auto_install"))

    assert seen["mode"] == "auto_download", "must not install while busy"
    assert state["install_deferred_until_idle"] is True


def test_failed_deferred_install_is_not_downloaded_again_on_idle_ticks(monkeypatch, tmp_path):
    import claude_unlimited.daemon as daemon_mod
    from claude_unlimited.config import Pool

    settings = _settings_with_mode("auto_install")
    release = Release(version="9.9.9", tag="v9.9.9", commit_sha="f" * 40, notes="")
    downloads = []

    def stage(release, destination, *, runner):
        downloads.append(release)
        return tmp_path

    def fail_install(staged, *, runner):
        raise UpdateError("install failed")

    monkeypatch.setattr(daemon_mod, "_update_state", {})
    monkeypatch.setattr(daemon_mod, "load_pool", lambda: Pool(settings=settings))
    monkeypatch.setattr(updater, "check_for_update", lambda *a, **k: release)
    monkeypatch.setattr(updater, "stage_release", stage)
    monkeypatch.setattr(updater, "install_staged", fail_install)

    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: False)
    assert daemon_mod._run_update_check()["install_deferred_until_idle"] is True
    assert downloads == [release]
    downloads.clear()

    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: True)
    for _ in range(12):
        daemon_mod._install_deferred_update_if_idle()

    assert downloads == [release]
    assert daemon_mod._update_state["error"] == "install failed"

    # The next regular check tries again.
    daemon_mod._run_update_check()
    assert downloads == [release, release]


def test_install_proceeds_when_idle(monkeypatch, tmp_path):
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: True)

    seen = {}

    def fake_cycle(version, mode, **kw):
        seen["mode"] = mode
        return updater.UpdateOutcome(release=None, action="none")

    monkeypatch.setattr(daemon_mod.updater, "run_update_cycle", fake_cycle)
    daemon_mod._run_update_check(_settings_with_mode("auto_install"))
    assert seen["mode"] == "auto_install"


def _settings_with_mode(mode):
    from claude_unlimited.config import Settings
    return Settings(update_mode=mode)


def test_check_response_carries_the_version_fields_the_ui_shows(monkeypatch, tmp_path):
    """The check response and the GET must be the same shape. When it wasn't,
    the Dashboard blanked the installed and latest versions after a check."""
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: True)
    monkeypatch.setattr(daemon_mod.updater, "run_update_cycle",
                        lambda *a, **k: updater.UpdateOutcome(release=None, action="none"))

    checked = daemon_mod._run_update_check(_settings_with_mode("manual"))
    served = daemon_mod._public_update_state(_settings_with_mode("manual"))

    for field in ("current_version", "update_mode", "available", "action", "checked_at"):
        assert field in checked, f"check response missing {field}"
    assert set(checked) == set(served), "check and GET must return the same keys"
    assert checked["current_version"] == daemon_mod.__version__


def test_check_now_never_downloads_or_installs(monkeypatch, tmp_path):
    """A button that says it is checking must not install software. The check
    endpoint pins the mode to manual regardless of the configured policy."""
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: True)

    modes = []

    def fake_cycle(version, mode, **kw):
        modes.append(mode)
        return updater.UpdateOutcome(release=None, action="none")

    monkeypatch.setattr(daemon_mod.updater, "run_update_cycle", fake_cycle)

    # Even with the most aggressive policy configured.
    daemon_mod._run_update_check(_settings_with_mode("auto_install"), mode_override="manual")
    assert modes == ["manual"], modes
    assert "auto_install" not in modes and "auto_download" not in modes


def test_background_policy_still_honours_the_configured_mode(monkeypatch, tmp_path):
    """The override is only for the explicit button — the background loop must
    still do what the user configured."""
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr("claude_unlimited.config.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.config.CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("claude_unlimited.activity.APP_DIR", tmp_path)
    monkeypatch.setattr("claude_unlimited.activity.ACTIVITY_FILE", tmp_path / "activity.jsonl")
    monkeypatch.setattr(daemon_mod._gateway, "is_idle", lambda _s: True)

    modes = []
    monkeypatch.setattr(daemon_mod.updater, "run_update_cycle",
                        lambda v, mode, **k: (modes.append(mode),
                                              updater.UpdateOutcome(release=None, action="none"))[1])
    daemon_mod._run_update_check(_settings_with_mode("auto_install"))
    assert modes == ["auto_install"], modes


# ---- restarting after an install ----

def test_a_service_managed_daemon_is_bounced_by_the_service_manager(monkeypatch):
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr(daemon_mod._gateway, "_persist", lambda: None)
    monkeypatch.setattr(daemon_mod.daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 1})
    started = []
    monkeypatch.setattr(daemon_mod.daemon_installer, "start", lambda: started.append(True))
    monkeypatch.setattr(daemon_mod.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("must not hand off when a service owns it"))

    assert daemon_mod._restart_for_update(4317) is True
    assert started


def test_a_detached_daemon_launches_a_replacement(monkeypatch):
    """install.sh starts the daemon detached, so no service manager will bring
    it back — without a hand-off the update installs and nothing restarts."""
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr(daemon_mod._gateway, "_persist", lambda: None)
    monkeypatch.setattr(daemon_mod.daemon_installer, "status", lambda: {"installed": False, "running": False, "pid": None})
    spawned = []
    monkeypatch.setattr(daemon_mod.subprocess, "Popen", lambda cmd, **k: spawned.append(cmd))

    timers = []
    class _T:
        def __init__(self, *a, **k): timers.append(a)
        def start(self): pass
    monkeypatch.setattr(daemon_mod.threading, "Timer", _T)

    assert daemon_mod._restart_for_update(4317) is True
    assert spawned, "a replacement must be launched"
    assert "claude_unlimited" in " ".join(spawned[0]) or "-c" in spawned[0]
    assert timers, "the current process must be told to exit"


def test_a_failed_restart_is_recorded_not_swallowed(monkeypatch):
    import claude_unlimited.daemon as daemon_mod

    monkeypatch.setattr(daemon_mod._gateway, "_persist", lambda: None)
    monkeypatch.setattr(daemon_mod.daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 1})

    def boom():
        raise daemon_mod.daemon_installer.DaemonInstallerError("nope")

    monkeypatch.setattr(daemon_mod.daemon_installer, "start", boom)
    recorded = []
    monkeypatch.setattr(daemon_mod.activity, "record", lambda *a, **k: recorded.append(a))

    assert daemon_mod._restart_for_update(4317) is False
    assert recorded and "restart failed" in recorded[0][1]


def test_state_is_snapshotted_before_the_process_goes_away(monkeypatch):
    """The replacement reads this back, so skipping it means the Dashboard
    returns blank after every update."""
    import claude_unlimited.daemon as daemon_mod

    order = []
    monkeypatch.setattr(daemon_mod._gateway, "_persist", lambda: order.append("persist"))
    monkeypatch.setattr(daemon_mod.daemon_installer, "status", lambda: {"installed": True, "running": True, "pid": 1})
    monkeypatch.setattr(daemon_mod.daemon_installer, "start", lambda: order.append("restart"))

    daemon_mod._restart_for_update(4317)
    assert order == ["persist", "restart"]


def test_recording_a_no_releases_outcome_notifies_nothing_and_does_not_crash():
    """`_record_update_outcome` dereferences outcome.release for anything it
    treats as newsworthy. "no_releases" carries no Release, so mistaking it for
    an actionable outcome is an AttributeError in a background loop."""
    from claude_unlimited import daemon

    outcome = updater.UpdateOutcome(release=None, action="no_releases")
    daemon._record_update_outcome(outcome, None)

    assert daemon._update_state["action"] == "no_releases"
    assert daemon._update_state["available"] is None
    assert daemon._update_state["error"] is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink behaviour")
def test_ensure_cli_aliases_never_clobbers_a_foreign_cu(tmp_path):
    # `cu` is a common personal alias / real binary name. The startup self-heal
    # runs on every daemon start, so it must NEVER overwrite a file or symlink
    # it didn't create — only its own stale link (one resolving into our install).
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "claude-unlimited").write_text("#!/bin/sh\n")
    (venv_bin / "cu").write_text("#!/bin/sh\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "cu").write_text("echo the user's own cu\n")          # a real file
    foreign = tmp_path / "somewhere-else"
    foreign.write_text("x")
    (bin_dir / "claude-unlimited").symlink_to(foreign)               # a foreign symlink

    updater.ensure_cli_aliases(venv_scripts=venv_bin, bin_dir=bin_dir)

    # The user's real `cu` file is untouched.
    assert not (bin_dir / "cu").is_symlink()
    assert (bin_dir / "cu").read_text() == "echo the user's own cu\n"
    # A foreign symlink for our own name is also left alone (points outside INSTALL_ROOT).
    assert (bin_dir / "claude-unlimited").resolve() == foreign.resolve()
