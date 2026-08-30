import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tools import mac_capability_doctor as doctor


def _cap(name: str, *, ready: bool, critical: bool):
    return doctor._result(
        name,
        status="ready" if ready else "blocked",
        ready=ready,
        critical=critical,
        detail=name,
    )


def test_report_blocks_only_on_critical_failures(monkeypatch):
    monkeypatch.setattr(
        doctor,
        "_CHECKS",
        (
            lambda: _cap("accessibility", ready=True, critical=True),
            lambda: _cap("screen_capture", ready=False, critical=True),
            lambda: _cap("shortcuts", ready=False, critical=False),
        ),
    )

    report = doctor.build_report()

    assert report["ready_for_mac_control"] is False
    assert report["summary"]["blocked_critical"] == ["screen_capture"]
    assert report["summary"]["warnings"] == ["shortcuts"]


def test_report_can_be_ready_with_optional_warning(monkeypatch):
    monkeypatch.setattr(
        doctor,
        "_CHECKS",
        (
            lambda: _cap("accessibility", ready=True, critical=True),
            lambda: _cap("screen_capture", ready=True, critical=True),
            lambda: _cap("host_identity", ready=False, critical=False),
        ),
    )

    report = doctor.build_report()

    assert report["ready_for_mac_control"] is True
    assert report["summary"]["blocked_critical"] == []
    assert report["summary"]["warnings"] == ["host_identity"]


def test_server_binding_defaults_to_loopback(monkeypatch):
    monkeypatch.delenv("JARVIS_HOST", raising=False)
    result = doctor._check_server_binding()
    assert result["ready"] is True
    assert result["status"] == "local_only"


def test_server_binding_flags_network_exposure(monkeypatch):
    monkeypatch.setenv("JARVIS_HOST", "0.0.0.0")
    result = doctor._check_server_binding()
    assert result["ready"] is False
    assert result["status"] == "network_exposed"
