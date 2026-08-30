"""Runtime diagnostics for Jarvis's privileged macOS control surface.

The checks run inside the actual Jarvis host process.  That distinction matters:
macOS privacy grants belong to a code identity, so a successful check from Terminal
does not prove the launchd-hosted Jarvis process has the same access.

The module is intentionally read-only.  It never opens System Settings or triggers
permission prompts; callers can safely expose the report through an authenticated
status endpoint and run it at startup.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable


Capability = dict[str, Any]


def _result(
    name: str,
    *,
    status: str,
    ready: bool,
    critical: bool,
    detail: str,
    remediation: str | None = None,
) -> Capability:
    item: Capability = {
        "name": name,
        "status": status,
        "ready": ready,
        "critical": critical,
        "detail": detail,
    }
    if remediation:
        item["remediation"] = remediation
    return item


def _check_accessibility() -> Capability:
    try:
        import ApplicationServices  # type: ignore

        trusted = bool(ApplicationServices.AXIsProcessTrusted())
    except Exception as exc:
        return _result(
            "accessibility",
            status="unavailable",
            ready=False,
            critical=True,
            detail=f"Could not query AXIsProcessTrusted: {exc}",
            remediation="Install PyObjC and run Jarvis from a macOS GUI login session.",
        )
    return _result(
        "accessibility",
        status="granted" if trusted else "denied",
        ready=trusted,
        critical=True,
        detail=(
            "Jarvis may inspect and control accessible UI elements."
            if trusted
            else "This Jarvis process is not trusted as an Accessibility client."
        ),
        remediation=None if trusted else (
            "Enable the Jarvis host in System Settings > Privacy & Security > Accessibility."
        ),
    )


def _check_screen_capture() -> Capability:
    try:
        import Quartz  # type: ignore

        granted = bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception as exc:
        return _result(
            "screen_capture",
            status="unavailable",
            ready=False,
            critical=True,
            detail=f"Could not query Screen Recording access: {exc}",
            remediation="Install PyObjC with Quartz support and restart Jarvis.",
        )
    return _result(
        "screen_capture",
        status="granted" if granted else "denied",
        ready=granted,
        critical=True,
        detail=(
            "Jarvis may capture the screen for visual verification."
            if granted
            else "This Jarvis process cannot capture protected screen content."
        ),
        remediation=None if granted else (
            "Enable the Jarvis host in System Settings > Privacy & Security > "
            "Screen & System Audio Recording, then restart it."
        ),
    )


def _check_shortcuts() -> Capability:
    executable = shutil.which("shortcuts")
    if not executable:
        return _result(
            "shortcuts",
            status="unavailable",
            ready=False,
            critical=False,
            detail="The macOS shortcuts command was not found.",
        )
    try:
        completed = subprocess.run(
            [executable, "list"], capture_output=True, text=True, timeout=8
        )
    except subprocess.TimeoutExpired:
        return _result(
            "shortcuts",
            status="blocked",
            ready=False,
            critical=False,
            detail="The Shortcuts helper did not respond within 8 seconds.",
            remediation="Open Shortcuts once in this login session, then rerun the doctor.",
        )
    except Exception as exc:
        return _result(
            "shortcuts",
            status="error",
            ready=False,
            critical=False,
            detail=f"Could not query Shortcuts: {exc}",
        )
    if completed.returncode == 0:
        count = len([line for line in completed.stdout.splitlines() if line.strip()])
        return _result(
            "shortcuts",
            status="ready",
            ready=True,
            critical=False,
            detail=f"Shortcuts CLI is responsive ({count} shortcuts visible).",
        )
    error = (completed.stderr or completed.stdout or "unknown error").strip()
    return _result(
        "shortcuts",
        status="blocked",
        ready=False,
        critical=False,
        detail=f"Shortcuts CLI failed: {error[:240]}",
        remediation="Open Shortcuts once and verify this Jarvis login session can use it.",
    )


def _check_apple_events() -> Capability:
    executable = shutil.which("osascript")
    if not executable:
        return _result(
            "apple_events",
            status="unavailable",
            ready=False,
            critical=False,
            detail="osascript was not found.",
        )
    try:
        completed = subprocess.run(
            [executable, "-e", 'return "ok"'],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        return _result(
            "apple_events",
            status="error",
            ready=False,
            critical=False,
            detail=f"AppleScript runtime check failed: {exc}",
        )
    ready = completed.returncode == 0
    return _result(
        "apple_events",
        status="available" if ready else "blocked",
        ready=ready,
        critical=False,
        detail=(
            "AppleScript runtime is available; Automation consent remains app-specific."
            if ready
            else (completed.stderr or "AppleScript runtime returned an error.").strip()[:240]
        ),
        remediation=None if ready else "Verify Automation permissions for the Jarvis host.",
    )


def _check_host_identity() -> Capability:
    executable = os.path.realpath(sys.executable)
    if platform.system() != "Darwin" or not shutil.which("codesign"):
        return _result(
            "host_identity",
            status="unavailable",
            ready=False,
            critical=False,
            detail=f"Stable macOS code identity cannot be inspected for {executable}.",
        )
    try:
        completed = subprocess.run(
            ["codesign", "-dv", "--verbose=4", executable],
            capture_output=True,
            text=True,
            timeout=5,
        )
        output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
    except Exception as exc:
        return _result(
            "host_identity",
            status="error",
            ready=False,
            critical=False,
            detail=f"Could not inspect {executable}: {exc}",
        )
    team = next(
        (line.split("=", 1)[1].strip() for line in output.splitlines()
         if line.startswith("TeamIdentifier=")),
        "",
    )
    ad_hoc = "Signature=adhoc" in output or not team or team == "not set"
    return _result(
        "host_identity",
        status="unstable" if ad_hoc else "stable",
        ready=not ad_hoc,
        critical=False,
        detail=(
            f"{executable} is ad-hoc or unsigned; privacy grants may not survive upgrades."
            if ad_hoc
            else f"Signed host identity detected (Team ID {team})."
        ),
        remediation=None if not ad_hoc else (
            "Move Mac control into the signed Jarvis Mac Bridge with a stable bundle ID."
        ),
    )


def _check_server_binding() -> Capability:
    host = os.getenv("JARVIS_HOST", "127.0.0.1").strip() or "127.0.0.1"
    local = host in {"127.0.0.1", "::1", "localhost"}
    return _result(
        "server_binding",
        status="local_only" if local else "network_exposed",
        ready=local,
        critical=True,
        detail=(
            f"Jarvis is configured to bind to {host}."
            if local
            else f"Jarvis is configured to accept network connections on {host}."
        ),
        remediation=None if local else (
            "Set JARVIS_HOST=127.0.0.1 unless authenticated remote control is intentional."
        ),
    )


def _check_native_bridge() -> Capability:
    try:
        from tools.mac_bridge_client import MacBridgeClient

        client = MacBridgeClient(timeout=1.5)
        ping = client.ping()
        caps = client.capabilities()
    except Exception as exc:
        return _result(
            "native_bridge",
            status="unavailable",
            ready=False,
            critical=False,
            detail=f"Native Jarvis Mac Bridge is not reachable: {exc}",
            remediation="Run scripts/install_mac_bridge.sh, then grant its macOS permissions.",
        )
    permissions = [name for name in ("accessibility", "screen_capture", "input_control") if caps.get(name)]
    return _result(
        "native_bridge",
        status="ready" if len(permissions) == 3 else "needs_permissions",
        ready=len(permissions) == 3,
        critical=False,
        detail=(f"Bridge {ping.get('version', '?')} is reachable; permissions: "
                f"{', '.join(permissions) if permissions else 'none'}"),
        remediation=None if len(permissions) == 3 else (
            "Use the Jarvis menu-bar item to request Accessibility and Screen Recording access."
        ),
    )


_CHECKS: tuple[Callable[[], Capability], ...] = (
    _check_server_binding,
    _check_host_identity,
    _check_native_bridge,
    _check_accessibility,
    _check_screen_capture,
    _check_apple_events,
    _check_shortcuts,
)


def build_report() -> dict[str, Any]:
    capabilities = [check() for check in _CHECKS]
    blocked = [item["name"] for item in capabilities if item["critical"] and not item["ready"]]
    warnings = [
        item["name"] for item in capabilities
        if not item["critical"] and not item["ready"]
    ]
    ready_count = sum(bool(item["ready"]) for item in capabilities)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "process": {
            "pid": os.getpid(),
            "executable": os.path.realpath(sys.executable),
        },
        "ready_for_mac_control": not blocked,
        "summary": {
            "ready": ready_count,
            "total": len(capabilities),
            "blocked_critical": blocked,
            "warnings": warnings,
        },
        "capabilities": capabilities,
    }


_cache_lock = threading.Lock()
_cached_at = 0.0
_cached_report: dict[str, Any] | None = None


def get_report(*, refresh: bool = False, ttl_seconds: float = 10.0) -> dict[str, Any]:
    global _cached_at, _cached_report
    now = time.monotonic()
    with _cache_lock:
        if refresh or _cached_report is None or now - _cached_at >= ttl_seconds:
            _cached_report = build_report()
            _cached_at = now
        return _cached_report


def format_summary(report: dict[str, Any]) -> str:
    state = "READY" if report["ready_for_mac_control"] else "BLOCKED"
    summary = report["summary"]
    lines = [
        f"Mac control: {state} ({summary['ready']}/{summary['total']} checks ready)",
    ]
    for item in report["capabilities"]:
        marker = "OK" if item["ready"] else ("BLOCK" if item["critical"] else "WARN")
        lines.append(f"[{marker}] {item['name']}: {item['detail']}")
    return "\n".join(lines)


def main() -> int:
    report = get_report(refresh=True)
    if "--json" in sys.argv:
        print(json.dumps(report, indent=2))
    else:
        print(format_summary(report))
    return 0 if report["ready_for_mac_control"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
