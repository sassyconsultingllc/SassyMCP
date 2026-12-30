# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Supervisor: startup grace, non-zero exit when everything failed, and no
host/port pinned on the child unless the operator gave them."""
from __future__ import annotations

import argparse
import sys
import threading
import time

from sassymcp import supervisor as sup_mod
from sassymcp.supervisor import ChildSpec, Supervisor

PY = sys.executable


def _paths(tmp_path):
    return {"pidfile": tmp_path / "supervisor.pid",
            "registry": tmp_path / "supervisor-children.json",
            "cmdfile": tmp_path / "supervisor.cmd"}


def test_refused_probes_during_startup_do_not_recycle_the_child(tmp_path, monkeypatch):
    monkeypatch.setattr(sup_mod, "_probe_http", lambda url, timeout: False)
    spec = ChildSpec(role="bridge", cmd=[PY, "-c", "import time; time.sleep(30)"],
                     readiness_url="http://127.0.0.1:9/mcp")
    sup = Supervisor([spec], **_paths(tmp_path))
    child = sup.children["bridge"]
    try:
        sup._start_child(child)
        pid = child.proc.pid
        for _ in range(sup_mod.READINESS_FAILS_TO_UNHEALTHY + 3):
            sup._tick()
        assert child.state == "running" and child.proc.pid == pid, \
            "a slow-starting child was killed inside the startup grace"
        assert child.readiness == "starting"
        assert child.consecutive_health_fails == 0 and child.restart_count == 0

        # once the grace is over the same failures do recycle it
        child.started_epoch = time.time() - sup_mod.STARTUP_GRACE - 1
        for _ in range(sup_mod.READINESS_FAILS_TO_UNHEALTHY):
            sup._tick()
        assert child.state == "restarting" and child.proc is None
    finally:
        sup.shutdown()


def test_startup_grace_is_thirty_seconds():
    assert sup_mod.STARTUP_GRACE == 30.0


def test_child_that_dies_during_grace_is_still_restarted(tmp_path, monkeypatch):
    monkeypatch.setattr(sup_mod, "_probe_http", lambda url, timeout: False)
    spec = ChildSpec(role="bridge", cmd=[PY, "-c", "import sys; sys.exit(3)"],
                     readiness_url="http://127.0.0.1:9/mcp")
    sup = Supervisor([spec], **_paths(tmp_path))
    child = sup.children["bridge"]
    try:
        sup._start_child(child)
        child.proc.wait(timeout=10)
        sup._tick()
        assert child.state == "restarting" and child.last_exit_code == 3
    finally:
        sup.shutdown()


def test_supervisor_exits_nonzero_when_every_child_hit_its_cap(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sup_mod, "HEALTH_INTERVAL", 0.02)
    monkeypatch.setattr(sup_mod, "BACKOFF_BASE", 0.02)
    monkeypatch.setattr(sup_mod, "BACKOFF_CAP", 0.05)
    monkeypatch.setattr(sup_mod, "MAX_RESTARTS", 2)
    monkeypatch.setattr(sup_mod, "STABLE_UPTIME", 999)
    flap = [PY, "-c", "import sys; sys.exit(7)"]
    sup = Supervisor([ChildSpec(role="a", cmd=flap), ChildSpec(role="b", cmd=flap)],
                     **_paths(tmp_path))
    result: dict = {}
    t = threading.Thread(target=lambda: result.setdefault("rc", sup.run()), daemon=True)
    t.start()
    t.join(timeout=30)
    try:
        assert not t.is_alive(), "supervisor idled forever with every child failed"
        assert result["rc"] == 1
        out = capsys.readouterr().out
        assert "every managed child has FAILED" in out and "exiting with code 1" in out
        assert not (tmp_path / "supervisor.pid").exists()
    finally:
        sup._stop.set()
        t.join(timeout=10)


def test_supervisor_keeps_running_while_one_child_is_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(sup_mod, "HEALTH_INTERVAL", 0.02)
    monkeypatch.setattr(sup_mod, "BACKOFF_BASE", 0.02)
    monkeypatch.setattr(sup_mod, "BACKOFF_CAP", 0.05)
    monkeypatch.setattr(sup_mod, "MAX_RESTARTS", 1)
    monkeypatch.setattr(sup_mod, "STABLE_UPTIME", 999)
    sup = Supervisor([ChildSpec(role="dead", cmd=[PY, "-c", "import sys; sys.exit(7)"]),
                      ChildSpec(role="alive", cmd=[PY, "-c", "import time; time.sleep(30)"])],
                     **_paths(tmp_path))
    result: dict = {}
    t = threading.Thread(target=lambda: result.setdefault("rc", sup.run()), daemon=True)
    t.start()
    try:
        deadline = time.time() + 20
        while time.time() < deadline and sup.children["dead"].state != "failed":
            time.sleep(0.02)
        assert sup.children["dead"].state == "failed"
        time.sleep(0.2)
        assert t.is_alive() and sup.children["alive"].state == "running"
    finally:
        sup._stop.set()
        t.join(timeout=20)
    assert result["rc"] == 0


def _args(host=None, port=None):
    return argparse.Namespace(host=host, port=port, tunnel_mode="none", tunnel_name="sassymcp")


def test_host_and_port_are_not_pinned_unless_given(monkeypatch):
    monkeypatch.delenv("SASSYMCP_HOST", raising=False)
    monkeypatch.setenv("SASSYMCP_PORT", "23456")
    spec = sup_mod._build_specs(_args())[0]
    assert "--http" in spec.cmd
    assert "--host" not in spec.cmd and "--port" not in spec.cmd

    # the probe follows the bind the child will resolve for itself, each start
    assert spec.readiness_url_fn().endswith(":23456/mcp")
    monkeypatch.setenv("SASSYMCP_PORT", "23457")
    assert spec.readiness_url_fn().endswith(":23457/mcp")


def test_explicit_host_and_port_are_passed_through(monkeypatch):
    monkeypatch.setenv("SASSYMCP_PORT", "23456")
    spec = sup_mod._build_specs(_args(host="127.0.0.1", port=9001))[0]
    assert spec.cmd[-4:] == ["--host", "127.0.0.1", "--port", "9001"]
    assert spec.readiness_url_fn() == "http://127.0.0.1:9001/mcp"

    only_port = sup_mod._build_specs(_args(port=9002))[0]
    assert "--host" not in only_port.cmd and only_port.cmd[-2:] == ["--port", "9002"]


def test_readiness_url_is_resolved_again_on_every_start(tmp_path):
    urls = iter(["http://127.0.0.1:1111/mcp", "http://127.0.0.1:2222/mcp"])
    spec = ChildSpec(role="bridge", cmd=[PY, "-c", "import time; time.sleep(30)"],
                     readiness_url_fn=lambda: next(urls))
    sup = Supervisor([spec], **_paths(tmp_path))
    child = sup.children["bridge"]
    try:
        sup._start_child(child)
        assert spec.readiness_url.endswith(":1111/mcp")
        sup._reap_child(child)
        sup._start_child(child)
        assert spec.readiness_url.endswith(":2222/mcp")
    finally:
        sup.shutdown()
