"""A send that can't run must not keep the other jobs from running.

The heartbeat picks one job a cycle, with sending first. When the replies
couldn't be read (an expired Gmail sign-in, say), the send was skipped, but
the cycle had already chosen it, so nothing else ran: no writing, no
prospecting, for as long as the drafts waited to deploy.
"""

import asyncio
from types import SimpleNamespace

import pytest

import sellbird.agents.handler as handler_mod
from sellbird.config import SellbirdConfig
from sellbird.main import decide_next_action
from tests.test_outbox_native import seed_campaign, seed_prospect, state  # noqa: F401  (fixture)
from tests.test_send_window import BASE, _patch_heartbeat

CONFIG = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
    provider="gmail", enabled=True)))


@pytest.mark.asyncio
async def test_drafts_waiting_win_the_cycle_while_sending_can_run(state):
    pid = await seed_prospect(state, "ann@acme.example")
    await seed_campaign(state, [pid])
    summary = await state.get_state_summary()
    assert await decide_next_action(None, state, CONFIG, summary=summary) == "send_campaign"


@pytest.mark.asyncio
async def test_a_blocked_send_leaves_the_next_job_to_the_cycle(state):
    pid = await seed_prospect(state, "ann@acme.example")
    await seed_campaign(state, [pid])
    summary = await state.get_state_summary()
    assert await decide_next_action(
        None, state, CONFIG, summary=summary, sending_blocked=True) != "send_campaign"


@pytest.mark.asyncio
async def test_a_cycle_whose_replies_cannot_be_read_still_prospects(state, monkeypatch):
    pid = await seed_prospect(state, "ann@acme.example")
    await seed_campaign(state, [pid])
    cfg = SellbirdConfig(**BASE, channels={"email": {"provider": "gmail"}})
    calls, stop = [], asyncio.Event()
    main_mod = _patch_heartbeat(monkeypatch, cfg, state, calls, stop)
    monkeypatch.setattr(main_mod, "in_quiet_hours", lambda c: False)

    class BrokenHandler:
        last_read_problem = "Google rejected the saved Gmail sign-in (400)."

        def __init__(self, *a, **k):
            pass

        async def run(self):
            calls.append("replies")
            return False                    # the replies couldn't all be read
    monkeypatch.setattr(handler_mod, "Handler", BrokenHandler)

    await asyncio.wait_for(main_mod.heartbeat(stop), timeout=30)
    assert "send" not in calls              # never sent without reading replies
    assert "replies" in calls
    assert "prospect" in calls or "write" in calls   # and did the next job
    held = await state.current_sends_held()     # the hold is still recorded for Today
    assert held and "Gmail" in held["reason"]


@pytest.mark.asyncio
async def test_when_replies_read_fine_the_send_still_runs_first(state, monkeypatch):
    pid = await seed_prospect(state, "ann@acme.example")
    await seed_campaign(state, [pid])
    cfg = SellbirdConfig(**BASE, channels={"email": {"provider": "gmail"}})
    calls, stop = [], asyncio.Event()
    main_mod = _patch_heartbeat(monkeypatch, cfg, state, calls, stop)
    monkeypatch.setattr(main_mod, "in_quiet_hours", lambda c: False)
    await asyncio.wait_for(main_mod.heartbeat(stop), timeout=30)
    assert calls[:2] == ["replies", "send"]
    assert "prospect" not in calls and "write" not in calls
