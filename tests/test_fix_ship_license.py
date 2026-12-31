# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""A licence-service outage must not delete a paid licence.

Only an explicit inactive/expired/disabled verdict in a well-formed 2xx/4xx
answer may remove license.json. A 5xx, a 429, or a body with no verdict
keeps the file (and with it the instance id needed to free the seat).
"""
from __future__ import annotations

import asyncio
import base64
import importlib
import json
import sys
from pathlib import Path

import pytest


def _fresh(monkeypatch, home: Path):
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SASSYMCP_HOME", str(home))
    for var in ("SASSYMCP_LICENSE_BYPASS", "SASSYMCP_LICENSE_SECRET", "SASSYMCP_BILLING_BASE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SASSYMCP_LS_VARIANT_MAP", json.dumps({"1": {"tier": "pro", "addons": []}}))
    for mod in ("sassymcp._paths", "sassymcp.license", "sassymcp._lemonsqueezy"):
        sys.modules.pop(mod, None)
    importlib.import_module("sassymcp._paths")
    ls = importlib.import_module("sassymcp._lemonsqueezy")
    lic = importlib.import_module("sassymcp.license")
    return lic, ls


def _seed(lic, ls, monkeypatch):
    monkeypatch.setattr(ls, "_post_form", lambda path, fields: {
        "_http_status": 200, "activated": True,
        "license_key": {"id": 1, "status": "active"},
        "instance": {"id": "inst-seed", "name": "n"},
        "meta": {"customer_email": "e@x", "variant_id": 1},
    })
    assert lic.activate_via_lemonsqueezy("SEED-KEY")["valid"]
    data = json.loads(lic.LICENSE_FILE.read_text())
    data["last_online_check"] = 0
    lic.LICENSE_FILE.write_text(json.dumps(data))


@pytest.mark.parametrize("response", [
    {"_http_status": 500, "error": "LS returned non-JSON (500): <html>"},
    {"_http_status": 503, "error": "Service Unavailable"},
    {"_http_status": 429, "error": "Too Many Requests"},
    {"_http_status": 502, "valid": False, "license_key": {"status": "disabled"}},
    {"_http_status": 200, "valid": False, "error": "something odd"},
    {"_http_status": 200, "valid": True, "license_key": "not-an-object"},
    {"_http_status": 404, "error": "Not Found"},
])
def test_non_decisive_answer_keeps_license_and_records_failure(tmp_path, monkeypatch, response):
    lic, ls = _fresh(monkeypatch, tmp_path / "h")
    _seed(lic, ls, monkeypatch)
    monkeypatch.setattr(ls, "_post_form", lambda path, fields: dict(response))

    asyncio.run(lic.weekly_validation_check())

    assert lic.LICENSE_FILE.exists(), "an outage must not delete the licence"
    data = json.loads(lic.LICENSE_FILE.read_text())
    assert data["ls_instance_id"] == "inst-seed"  # still able to free the seat
    assert data["last_check_failure"]["status"]
    assert data["last_online_check"] == 0, "a failed check must be retried, not deferred a week"


@pytest.mark.parametrize("response", [
    {"_http_status": 200, "valid": False, "license_key": {"status": "expired"}},
    {"_http_status": 400, "valid": False, "error": "expired", "license_key": {"status": "expired"}},
    {"_http_status": 200, "valid": True, "license_key": {"status": "disabled"}},
    {"_http_status": 200, "valid": True, "license_key": {"status": "inactive"}},
])
def test_decisive_verdict_still_removes_license(tmp_path, monkeypatch, response):
    lic, ls = _fresh(monkeypatch, tmp_path / "h")
    _seed(lic, ls, monkeypatch)
    monkeypatch.setattr(ls, "_post_form", lambda path, fields: dict(response))

    asyncio.run(lic.weekly_validation_check())

    assert not lic.LICENSE_FILE.exists()


def test_active_answer_clears_a_recorded_failure(tmp_path, monkeypatch):
    lic, ls = _fresh(monkeypatch, tmp_path / "h")
    _seed(lic, ls, monkeypatch)
    monkeypatch.setattr(ls, "_post_form", lambda path, fields: {"_http_status": 503})
    asyncio.run(lic.weekly_validation_check())
    monkeypatch.setattr(ls, "_post_form", lambda path, fields: {
        "_http_status": 200, "valid": True, "license_key": {"status": "active"}})
    asyncio.run(lic.weekly_validation_check())
    data = json.loads(lic.LICENSE_FILE.read_text())
    assert "last_check_failure" not in data
    assert data["last_online_check"] > 0


@pytest.mark.parametrize("status", [500, 503, 429])
def test_deactivate_during_outage_keeps_license(tmp_path, monkeypatch, status):
    lic, ls = _fresh(monkeypatch, tmp_path / "h")
    _seed(lic, ls, monkeypatch)
    monkeypatch.setattr(ls, "_post_form", lambda path, fields: {"_http_status": status})

    result = lic.deactivate_via_lemonsqueezy()

    assert result["status"] == "deferred"
    assert lic.LICENSE_FILE.exists(), "the seat was not freed, so the instance id must survive"


@pytest.mark.parametrize("payload", [5, "just a string", [1, 2], None, True])
def test_key_payload_that_is_not_an_object_is_refused(tmp_path, monkeypatch, payload):
    lic, _ls = _fresh(monkeypatch, tmp_path / "h")
    key = "sassy_pro_" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    assert lic.parse_license_key(key) is None
    result = lic.validate_license(key)  # used to raise AttributeError
    assert result == {"valid": False, "tier": "free", "addons": [], "reason": "invalid_key_format"}


def test_key_with_non_string_signature_is_refused(tmp_path, monkeypatch):
    lic, _ls = _fresh(monkeypatch, tmp_path / "h")
    body = {"email": "a@b", "tier": "pro", "created": 1, "expires": 9e12, "signature": 12345}
    key = "sassy_pro_" + base64.urlsafe_b64encode(json.dumps(body).encode()).decode()
    assert lic.validate_license(key)["reason"] == "invalid_signature"
