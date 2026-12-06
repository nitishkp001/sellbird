"""When the brain budget is spent, approved first emails still go; nothing else does."""
import asyncio

import pytest

import sellbird.agents.sender as sender_mod
from sellbird.config import SellbirdConfig
from tests.test_outbox_native import (  # noqa: F401  (fixture)
    FakeProvider, _now_iso, make_sender, seed_campaign, seed_prospect, state,
)
from tests.test_send_window import BASE, _Brain, _patch_heartbeat


async def approve_all(state):
    for item in await state.get_outbox(status="pending_review"):
        await state.update_outbox_item(item["id"], status="approved", approved_by="you", send_at=_now_iso())


@pytest.mark.asyncio
async def test_first_only_sends_first_emails_and_holds_the_rest(state):
    a = await seed_prospect(state, "ann@acme.example")
    b = await seed_prospect(state, "bob@beta.example")
    sender = make_sender(state, FakeProvider())
    await seed_campaign(state, [a, b])
    await sender._run_native()                                  # stages steps 1 and 2 for both
    await approve_all(state)
    reply = await state.add_outbox_item(prospect_id=a, to_email="ann@acme.example", subject="Re: hi",
                                        body="Thanks.", send_at=_now_iso(), status="approved", kind="reply")
    await state.update_outbox_item(reply, approved_by="you")
    sender.first_only = True
    await sender._drain_due()
    sent = sorted(m["to"] for m in sender.provider.sent)
    assert sent == ["ann@acme.example", "bob@beta.example"]
    assert all(m["subject"].startswith("hi") for m in sender.provider.sent)   # step 1 only
    left = await state.get_outbox(status="approved")
    assert sorted((i["kind"], i["step"]) for i in left) == [("reply", 1), ("sequence", 2), ("sequence", 2)]


@pytest.mark.asyncio
async def test_without_the_flag_nothing_changes(state):
    sender = make_sender(state, FakeProvider())
    assert sender.first_only is False


class SpentBrain(_Brain):
    async def is_within_budget(self, *a, **k):
        return False


@pytest.mark.asyncio
async def test_a_spent_budget_still_sends_but_runs_nothing_else(state, monkeypatch):
    cfg = SellbirdConfig(**BASE, channels={"email": {"provider": "gmail"}})
    calls, stop = [], asyncio.Event()
    main_mod = _patch_heartbeat(monkeypatch, cfg, state, calls, stop)
    monkeypatch.setattr(main_mod, "in_quiet_hours", lambda c: False)
    monkeypatch.setattr(main_mod, "Brain", SpentBrain)
    seen_flag = []
    stub = sender_mod.Sender

    class Watching(stub):
        async def run(self):
            seen_flag.append(self.first_only)
            return await super().run()
    monkeypatch.setattr(sender_mod, "Sender", Watching)
    await asyncio.wait_for(main_mod.heartbeat(stop), timeout=30)
    assert calls == ["send"] and seen_flag == [True]       # no replies, writing, prospecting or research
