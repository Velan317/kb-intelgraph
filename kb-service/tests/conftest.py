import shutil
import subprocess

import pytest


def pytest_sessionstart(session):
    """ClamAV installed but its daemon down makes dozens of tests fail with "Could not connect to clamd"; stop up front instead."""
    from kb import malware_scan
    binary = malware_scan._clamscan_path()
    if not binary or not shutil.which("clamdscan") or "clamdscan" not in binary:
        return  # no ClamAV, or only clamscan (needs no daemon): nothing to check
    try:
        up = subprocess.run([binary, "--config-file", malware_scan._CLAMD_CONF_PATH, "--ping", "1"],
                            capture_output=True, timeout=15).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        up = False
    if not up:
        pytest.exit(
            "ClamAV is installed but the clamd daemon is not running, so the malware-scan tests cannot pass.\n"
            "Start it:  clamd --config-file=/opt/homebrew/etc/clamav/clamd.conf   (then re-run)\n"
            "Or run without ClamAV: make `clamdscan` and `clamscan` unavailable on PATH (the tests then use the built-in heuristic scanner).",
            returncode=3)
