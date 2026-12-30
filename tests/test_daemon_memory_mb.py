"""_memory_mb() per platform, with ctypes.windll faked in for the Windows
branch.

The Windows case proves the ctypes plumbing (struct layout, handle, function
names, byte math). That a real Windows answers with a figure is shown by
test_get_process_stats_are_real in test_dashboard_service_api.py.
"""

import ctypes
import os
from unittest.mock import MagicMock, patch

import pytest

import claude_unlimited.daemon as daemon

# `resource` is POSIX-only and daemon.py imports it conditionally, so on
# Windows `daemon.resource` does not exist at all and these two fail at the
# monkeypatch rather than on an assertion. They are testing POSIX byte math;
# skipping is the honest result, and it keeps the Windows run's failures
# meaningful. The Windows case below fakes windll and runs everywhere.
posix_only = pytest.mark.skipif(os.name == "nt",
                                reason="POSIX-only: daemon.resource is not imported on Windows")


@posix_only
def test_memory_mb_darwin_divides_by_bytes_per_mb(monkeypatch):
    monkeypatch.setattr(daemon.platform, "system", lambda: "Darwin")
    fake_usage = MagicMock(ru_maxrss=200 * 1024 * 1024)  # macOS: bytes
    monkeypatch.setattr(daemon.resource, "getrusage", lambda who: fake_usage)
    assert daemon._memory_mb() == 200.0


@posix_only
def test_memory_mb_linux_divides_by_kb_per_mb(monkeypatch):
    monkeypatch.setattr(daemon.platform, "system", lambda: "Linux")
    fake_usage = MagicMock(ru_maxrss=200 * 1024)  # Linux: KB
    monkeypatch.setattr(daemon.resource, "getrusage", lambda who: fake_usage)
    assert daemon._memory_mb() == 200.0


def test_memory_mb_windows_reads_working_set_via_ctypes(monkeypatch):
    monkeypatch.setattr(daemon.platform, "system", lambda: "Windows")

    fake_windll = MagicMock()
    fake_windll.kernel32.GetCurrentProcess.return_value = -1   # what the real one returns

    def fake_get_process_memory_info(handle, counters_byref, cb):
        assert isinstance(handle, ctypes.c_void_p) and handle.value == ctypes.c_void_p(-1).value   # all 64 bits
        assert cb == ctypes.sizeof(daemon._PROCESS_MEMORY_COUNTERS)
        # counters_byref is the ctypes.byref() of the struct instance
        # _memory_mb() constructed — fill in WorkingSetSize the way the Win32
        # API call would.
        ptr = ctypes.cast(counters_byref, ctypes.POINTER(daemon._PROCESS_MEMORY_COUNTERS))
        ptr.contents.WorkingSetSize = 300 * 1024 * 1024  # 300 MB, in bytes
        return 1

    fake_windll.psapi.GetProcessMemoryInfo.side_effect = fake_get_process_memory_info

    with patch("ctypes.windll", fake_windll, create=True):
        result = daemon._memory_mb()

    assert result == 300.0
    assert fake_windll.kernel32.GetCurrentProcess.called
    assert fake_windll.psapi.GetProcessMemoryInfo.called
