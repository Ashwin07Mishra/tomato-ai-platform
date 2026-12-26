"""Prompt registry through the gateway, and promotion without a deploy. Needs gateway (+mock) and control running."""
import os
import time

import httpx
import pytest

GW = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")
CP = os.environ.get("CONTROL_URL", "http://127.0.0.1:8001")
MOCK = os.environ.get("MOCK_URL", "http://127.0.0.1:9000")
ADMIN = (os.environ.get("ADMIN_USER", "admin"), os.environ.get("ADMIN_PASSWORD", "admin"))
TTL = float(os.environ.get("CONFIG_TTL", "10"))

try:
    httpx.get(f"{GW}/healthz", timeout=2).raise_for_status()
    httpx.get(f"{CP}/admin/login", timeout=2).raise_for_status()
except Exception:
    pytest.skip("gateway/control not running", allow_module_level=True)


def test_prompt_versions_and_promotion_without_deploy():
    t = httpx.post(f"{GW}/api/eval/team", json={}).json()
    key, team_id = t["api_key"], t["team_id"]
    cp = httpx.Client(base_url=CP, auth=ADMIN)
    r = cp.post("/admin/prompts", data={"team_id": team_id, "name": "greeter"})
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    cp.post(f"/admin/prompts/{pid}/versions", data={"system": "V1 greet {{name}} politely", "params": "{}"})
    cp.post(f"/admin/prompts/{pid}/versions", data={"system": "V2 greet {{name}} like a pirate", "params": "{}"})
    assert cp.post(f"/api/admin/prompts/{pid}/promote", json={"version": 1}).json()["ok"]

    def call(variables):
        return httpx.post(f"{GW}/v1/chat/completions", headers={"Authorization": f"Bearer {key}", "X-Tomato-Cache": "off"},
                          json={"model": "auto", "prompt": {"name": "greeter", "label": "production", "variables": variables},
                                "messages": [{"role": "user", "content": "hi"}]})

    assert call({"name": "Asha"}).status_code == 200
    assert httpx.get(f"{MOCK}/v1/_requests").json()[-1]["messages"][0]["content"] == "V1 greet Asha politely"

    assert cp.post(f"/api/admin/prompts/{pid}/promote", json={"version": 2}).json()["ok"]
    time.sleep(TTL + 1)  # gateway config cache TTL; no restart, no deploy
    assert call({"name": "Asha"}).status_code == 200
    assert httpx.get(f"{MOCK}/v1/_requests").json()[-1]["messages"][0]["content"] == "V2 greet Asha like a pirate"

    r = call({})
    assert r.status_code == 400 and r.json()["error"]["code"] == "prompt_error"   # missing variable


def test_admin_pages_handle_bad_input():
    cp = httpx.Client(base_url=CP, auth=ADMIN, timeout=20)
    for path in ("teams/999999", "prompts/999999", "evals/999999", f"traces/{'0' * 8}-0000-0000-0000-{'0' * 12}"):
        assert cp.get(f"/admin/{path}").status_code == 404, path
    assert cp.get("/admin/traces/abc").status_code == 400
    assert cp.get("/admin/traces?team=&session=&provider=&status=").status_code == 200  # the "All teams" filter
    assert cp.post("/admin/datasets", data={"team_id": "x", "name": "n"}).status_code == 400
    assert httpx.get(f"{CP}/admin/teams", headers={"Authorization": "Basic a"}).status_code == 303
    assert not any("built-in method" in cp.get(f"/admin/{p}").text for p in ("datasets", "teams"))
    prompts = cp.get("/admin/prompts").text
    pid = prompts.split('href="/admin/prompts/')[1].split('"')[0]
    assert "<h1></h1>" not in cp.get(f"/admin/prompts/{pid}").text
    assert "error" not in cp.get("/admin/insights").text.split("Circuit breakers")[1].split("Opens after")[0]
