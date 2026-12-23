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


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    """No test may open a browser or wait on a sign-in callback (a test run once opened real Atlassian sign-in pages)."""
    from kb import confluence_connector as cc

    def refuse(*a, **k):
        raise AssertionError("a test tried to open a browser or start an interactive sign-in")
    monkeypatch.setattr("webbrowser.open", refuse)
    monkeypatch.setattr(cc, "_wait_for_callback", refuse)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """The token-owner (/me) and code-host calls go nowhere unless a test fakes them (a test that sets its own transport wins)."""
    import httpx
    from kb import shared_read, web_map

    def refuse(request):
        raise AssertionError(f"a test tried a real network call to {request.url.host}")
    monkeypatch.setattr(shared_read, "TRANSPORT", httpx.MockTransport(refuse))
    monkeypatch.setattr(web_map, "TRANSPORT", httpx.MockTransport(refuse))
