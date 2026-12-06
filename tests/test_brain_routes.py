"""brain.routes: different purposes can think with different models.

A purpose with a route is answered by its own Brain (its provider, its model);
every other purpose keeps the default. A route never falls back to another
provider, and never overwrites the default Brain's health record.
"""

import pytest
import pytest_asyncio
from pydantic import ValidationError

from sellbird.brain import BRAIN_STATUS_KEY, Brain
from sellbird.config import BrainConfig, load_brain_config, route_keys
from sellbird.state import StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "routes.db"))
    await state.init_db()
    return state


def config(**routes):
    return BrainConfig(provider="claude", model="sonnet", routes=routes)


def spy(brain: Brain, calls: list, name: str):
    """Replace a Brain's provider call with one that records who answered."""
    async def fake(prompt, **kw):
        calls.append((name, brain.provider, brain.model, kw.get("agent"), kw.get("task")))
        return f"answer from {name}"
    brain._think_antigravity = fake
    brain._think_codex = fake
    return brain


def test_no_routes_is_the_default_and_changes_nothing():
    cfg = BrainConfig()
    assert cfg.routes == {}
    assert cfg.provider == "claude"


def test_a_route_reads_provider_model_and_effort():
    cfg = config(researcher={"provider": "antigravity", "model": "gemini-3.8-flash-high"},
                 **{"writer.fix_draft": {"provider": "codex", "reasoning_effort": "low"}})
    assert cfg.routes["researcher"].provider == "antigravity"
    assert cfg.routes["writer.fix_draft"].reasoning_effort == "low"


def test_a_mistyped_purpose_is_refused_with_the_valid_ones():
    with pytest.raises(ValidationError) as e:
        config(reasearcher={"provider": "antigravity"})
    assert "researcher" in str(e.value) and "writer.write_sequence" in str(e.value)


def test_a_mistyped_task_is_refused():
    with pytest.raises(ValidationError):
        config(**{"writer.write_sequense": {"model": "sonnet"}})


def test_an_unknown_provider_or_bad_model_is_refused():
    with pytest.raises(ValidationError):
        config(researcher={"provider": "gemini"})
    with pytest.raises(ValidationError):
        config(researcher={"model": "--dangerously-skip-permissions"})


def test_every_agent_and_task_label_the_code_uses_is_routable():
    keys = route_keys()
    for key in ("scout", "researcher", "writer", "reviewer", "handler",
                "scout.score_contacts", "researcher.company_brief",
                "writer.write_sequence", "writer.personal_email", "writer.fix_draft",
                "reviewer.draft_review", "handler.classify_intent",
                "handler.generate_response", "handler.fix_reply"):
        assert key in keys


def test_load_brain_config_reads_routes(tmp_path):
    path = tmp_path / "sellbird.yaml"
    path.write_text(
        "brain:\n  provider: claude\n  model: sonnet\n  routes:\n"
        "    researcher:\n      provider: antigravity\n      model: gemini-3.8-flash-high\n")
    cfg = load_brain_config(str(path))
    assert cfg.routes["researcher"].model == "gemini-3.8-flash-high"


@pytest.mark.asyncio
async def test_a_routed_purpose_is_answered_by_its_own_brain(state):
    brain = Brain(state, config(researcher={"provider": "antigravity",
                                            "model": "gemini-3.8-flash-high"}))
    calls = []
    default = spy(brain, calls, "default")
    spy(brain._route_brains["researcher"], calls, "researcher")

    assert await default.think("p", agent="researcher", task="company_brief") == \
        "answer from researcher"
    assert calls == [("researcher", "antigravity", "gemini-3.8-flash-high",
                      "researcher", "company_brief")]


@pytest.mark.asyncio
async def test_other_purposes_keep_the_default(state):
    brain = Brain(state, config(researcher={"provider": "antigravity"}))
    calls = []
    spy(brain._route_brains["researcher"], calls, "researcher")
    assert brain.route_for("writer", "write_sequence") is brain
    assert brain.route_for("", "") is brain


@pytest.mark.asyncio
async def test_the_most_specific_route_wins(state):
    brain = Brain(state, config(
        writer={"provider": "antigravity", "model": "gemini-3.8-flash-high"},
        **{"writer.write_sequence": {"provider": "codex", "model": "gpt-5.5"}}))
    assert brain.route_for("writer", "write_sequence").provider == "codex"
    assert brain.route_for("writer", "fix_draft").provider == "antigravity"
    assert brain.route_for("writer", "").provider == "antigravity"


@pytest.mark.asyncio
async def test_a_route_without_a_model_does_not_borrow_another_providers(state):
    brain = Brain(state, config(researcher={"provider": "antigravity"}))
    assert brain._route_brains["researcher"].model == ""      # not "sonnet"


@pytest.mark.asyncio
async def test_a_route_on_the_default_provider_keeps_the_default_model(state):
    brain = Brain(state, config(reviewer={"reasoning_effort": "low"}))
    assert brain._route_brains["reviewer"].provider == "claude"
    assert brain._route_brains["reviewer"].model == "sonnet"


@pytest.mark.asyncio
async def test_a_transport_is_never_routed(state):
    async def transport(prompt, **kw):
        return "from transport"
    brain = Brain(state, config(researcher={"provider": "antigravity"}), transport=transport)
    assert brain._route_brains == {}
    assert await brain.think("p", agent="researcher", task="company_brief") == "from transport"


@pytest.mark.asyncio
async def test_a_routed_brain_cannot_overwrite_the_default_health_record(state):
    brain = Brain(state, config(researcher={"provider": "antigravity"}))
    await brain._route_brains["researcher"]._record_status("paused", "agy missing")
    assert await state.get_setting(BRAIN_STATUS_KEY) in (None, "")
    await brain._record_status("paused", "claude down")
    assert "claude down" in await state.get_setting(BRAIN_STATUS_KEY)


@pytest.mark.asyncio
async def test_think_json_goes_through_the_route(state):
    brain = Brain(state, config(researcher={"provider": "antigravity"}))

    async def fake(prompt, **kw):
        return '{"usable": true}'
    brain._route_brains["researcher"]._think_antigravity = fake
    result = await brain.think_json("p", agent="researcher", task="company_brief")
    assert result == {"usable": True}


@pytest.mark.asyncio
async def test_a_broken_route_does_not_fall_back_to_the_default(state, monkeypatch):
    brain = Brain(state, config(researcher={"provider": "antigravity"}))
    default_called = []

    async def default_claude(*a, **k):
        default_called.append(1)
        return "claude answered"

    async def broken(prompt, **kw):
        return ""
    brain._route_brains["researcher"]._think_antigravity = broken
    monkeypatch.setattr(brain, "_think_antigravity", default_claude, raising=False)
    assert await brain.think("p", agent="researcher", task="company_brief") == ""
    assert default_called == []


@pytest.mark.asyncio
async def test_preflight_warns_once_about_a_route_that_cannot_run(state, caplog):
    brain = Brain(state, config(researcher={"provider": "antigravity"}))

    async def down():
        return "Antigravity CLI ('agy') not found."
    brain._route_brains["researcher"].preflight = down

    async def ok():
        return ""
    brain._claude_preflight = ok
    with caplog.at_level("WARNING", logger="sellbird.brain"):
        assert await brain.preflight() == ""      # the default Brain is fine
        await brain.preflight()
    warnings = [r for r in caplog.records if "route 'researcher'" in r.getMessage()]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_routes_summary_lists_each_route(state):
    brain = Brain(state, config(researcher={"provider": "antigravity",
                                            "model": "gemini-3.8-flash-high"}))
    assert brain.routes_summary() == ["researcher: Antigravity (gemini-3.8-flash-high)"]
