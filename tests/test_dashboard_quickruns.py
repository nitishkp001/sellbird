"""Quick runs: the search presets, one click each, from the dashboard.

For the days a scheduled run was missed because the computer was off. The run
is the Discover tab's own, with the provider and cap chosen, and the last run
of each preset is remembered so a missed day shows.
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import sellbird.collectors.discover as discover
import sellbird.config as config_module
import sellbird.dashboard as dash
import sellbird.pipeline as pipeline
from sellbird.state import StateManager


@pytest.fixture
def client(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "sellbird.db"
        monkeypatch.setattr(dash, "DB_PATH", db)
        monkeypatch.setattr(dash, "WEB_DIR", Path(__file__).resolve().parent.parent / "sellbird" / "web")
        dash.token_store.configure(Path(tmp) / "data" / "dashboard-token")
        token = dash.token_store.get()
        monkeypatch.setattr(dash, "_discovery_task", None)
        monkeypatch.setattr(dash, "_discovery_report", None)
        monkeypatch.setattr(config_module, "load_config", lambda *a, **k: SimpleNamespace())
        monkeypatch.setattr(config_module, "load_env", lambda: SimpleNamespace(
            model_dump=lambda: {"serper_api_key": "k"}))
        monkeypatch.setattr(dash, "_quick_provider", lambda env: "serper")
        monkeypatch.setattr(dash, "_discovery_queries", lambda body, cfg: [object()] * 4)
        monkeypatch.setattr(discover, "estimate_cost", lambda provider, queries: 0.004)
        with TestClient(dash.app, base_url="http://127.0.0.1:5555",
                        headers={"Authorization": f"Bearer {token}"}) as c:
            c.db_path = db
            yield c


def fake_run(report=None, errors=None):
    async def run_prospecting(state, config, provider, queries, max_spend=1.0, **kw):
        return SimpleNamespace(
            discover=report or {"new_companies": 3, "known_companies": 9, "actual_cost": 0.0,
                                "queries_succeeded": 4, "found": 20, "junk": 5},
            profiled_companies=3, profile_observations=12, errors=errors or [])
    return run_prospecting


def test_every_preset_has_a_card_with_its_cost(client):
    data = client.get("/api/quickruns").json()
    assert [c["key"] for c in data["cards"]] == ["funding", "yc", "accelerator", "hiring"]
    assert data["cap"] == 0.10 and data["running"] is False
    for card in data["cards"]:
        assert card["problem"] == "" and card["queries"] == 4 and card["cost"] == 0.004
        assert card["last"] is None


def test_without_a_search_key_every_card_says_so_and_nothing_runs(client, monkeypatch):
    monkeypatch.setattr(dash, "_quick_provider", lambda env: "")
    data = client.get("/api/quickruns").json()
    assert all("search key" in c["problem"] for c in data["cards"])
    r = client.post("/api/quickruns/funding/run")
    assert r.status_code == 400 and r.json()["success"] is False


def test_a_preset_that_cannot_run_shows_why(client, monkeypatch):
    def refuse(body, cfg):
        if body["preset"] == "hiring":
            raise ValueError("set icp.hiring_signals")
        return [object()] * 4
    monkeypatch.setattr(dash, "_discovery_queries", refuse)
    cards = {c["key"]: c for c in client.get("/api/quickruns").json()["cards"]}
    assert cards["hiring"]["problem"] == "set icp.hiring_signals"
    assert cards["funding"]["problem"] == ""


def test_an_unknown_run_is_refused(client):
    assert client.post("/api/quickruns/nope/run").status_code == 404


def test_run_now_starts_the_preset_with_the_provider_and_cap_and_remembers_it(client, monkeypatch):
    seen = {}

    async def run_prospecting(state, config, provider, queries, max_spend=1.0, **kw):
        seen.update(provider=provider, max_spend=max_spend, queries=len(queries))
        return await fake_run()(state, config, provider, queries, max_spend=max_spend)

    monkeypatch.setattr(pipeline, "run_prospecting", run_prospecting)
    r = client.post("/api/quickruns/funding/run")
    assert r.status_code == 200 and r.json() == {"success": True, "queries": 4}

    # The run is a background task on the app's loop; poll until it is done.
    import time
    for _ in range(50):
        data = client.get("/api/quickruns").json()
        if not data["running"]:
            break
        time.sleep(0.1)
    assert seen == {"provider": "serper", "max_spend": 0.10, "queries": 4}
    last = {c["key"]: c["last"] for c in data["cards"]}["funding"]
    assert last["new_companies"] == 3 and last["known_companies"] == 9
    assert last["source"] == "dashboard" and last["ok"] is True
    assert data["last_report"]["new_companies"] == 3
    assert {c["key"]: c["last"] for c in data["cards"]}["yc"] is None


def test_a_second_run_while_one_is_going_is_refused(client, monkeypatch):
    class Busy:
        def done(self):
            return False
    monkeypatch.setattr(dash, "_discovery_task", Busy())
    assert client.get("/api/quickruns").json()["running"] is True
    r = client.post("/api/quickruns/funding/run")
    assert r.status_code == 409 and "already going" in r.json()["message"]


@pytest.mark.asyncio
async def test_the_last_run_of_a_preset_is_stored_per_preset(tmp_path):
    state = StateManager(str(tmp_path / "last.db"))
    await state.init_db()
    result = SimpleNamespace(discover={"new_companies": 2, "known_companies": 17, "actual_cost": 0.0,
                                       "queries_succeeded": 4}, profiled_companies=2, errors=[])
    await pipeline.record_preset_run(state, "funding", result, source="scheduled or CLI")
    last = await pipeline.last_preset_run(state, "funding")
    assert last["new_companies"] == 2 and last["source"] == "scheduled or CLI" and last["ok"]
    assert await pipeline.last_preset_run(state, "yc") is None


@pytest.mark.asyncio
async def test_a_run_with_no_successful_search_is_recorded_as_not_ok(tmp_path):
    state = StateManager(str(tmp_path / "last.db"))
    await state.init_db()
    result = SimpleNamespace(discover={"queries_succeeded": 0}, profiled_companies=0,
                             errors=["Serper answered 401"])
    await pipeline.record_preset_run(state, "funding", result, source="dashboard")
    last = await pipeline.last_preset_run(state, "funding")
    assert last["ok"] is False and "401" in last["error"]


def test_the_shell_has_the_quick_runs_page(client):
    shell = client.get("/").text
    assert 'id="quickruns"' in shell and "quickruns-content" in shell
    assert "/static/quickruns.js" in shell
    assert "quickruns:" in client.get("/static/app.js").text   # reachable from the Outbound tabs
    assert client.get("/static/quickruns.js").status_code == 200
