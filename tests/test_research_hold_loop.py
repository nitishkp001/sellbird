"""A prospect the Writer holds back must not keep Scout from running.

With writer.research on, the Writer skips every prospect whose company brief
has nothing usable in it. Those prospects stay 'new', and counting them as
writable made the heartbeat choose write_campaign every cycle, so Scout never
ran again and no new prospects arrived.
"""

from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio

from sellbird.main import _research_gate, decide_next_action
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager

CONFIG = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
    provider="gmail", require_approval=True)))


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "hold.db"))
    await state.init_db()
    return state


async def add(state, n, email_status="risky"):
    company_id = await state.add_company(Company(
        name=f"Acme {n}", domain=f"acme{n}.example.test", website=f"https://acme{n}.example.test"))
    await state.add_prospect(Prospect(
        first_name=f"P{n}", last_name="Doe", title="Owner", company=f"Acme {n}",
        company_id=company_id, email=f"p{n}@acme{n}.example.test", email_status=email_status,
    ))
    return company_id


async def next_action(state, gate):
    summary = await state.get_state_summary(gate)
    return await decide_next_action(None, state, CONFIG, summary=summary)


@pytest.mark.asyncio
async def test_held_back_prospects_lead_back_to_prospecting(state):
    for n in range(3):
        company_id = await add(state, n)
        await state.set_company_research(company_id, {"usable": False})
    assert await next_action(state, gate=True) == "prospect"


@pytest.mark.asyncio
async def test_a_company_not_yet_researched_still_counts(state):
    await add(state, 1)
    assert await next_action(state, gate=True) == "write_campaign"


@pytest.mark.asyncio
async def test_a_usable_brief_still_counts(state):
    company_id = await add(state, 1)
    await state.set_company_research(company_id, {"usable": True})
    assert await next_action(state, gate=True) == "write_campaign"


@pytest.mark.asyncio
async def test_without_the_research_gate_nothing_changes(state):
    company_id = await add(state, 1)
    await state.set_company_research(company_id, {"usable": False})
    assert await next_action(state, gate=False) == "write_campaign"


@pytest.mark.asyncio
async def test_a_stale_brief_is_retried(state):
    # The Writer researches a company again once its brief is 30 days old, so
    # its prospects count as writable again.
    company_id = await add(state, 1)
    await state.set_company_research(company_id, {"usable": False})
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute(
            "UPDATE companies SET research_checked_at = datetime('now', '-31 days')")
        await db.commit()
    assert await next_action(state, gate=True) == "write_campaign"


@pytest.mark.asyncio
async def test_one_usable_prospect_among_held_ones_still_writes(state):
    held = await add(state, 1)
    await state.set_company_research(held, {"usable": False})
    ready = await add(state, 2)
    await state.set_company_research(ready, {"usable": True})
    assert await state.count_writable_prospects(research_gate=True) == 1


def test_the_gate_follows_writer_research():
    assert _research_gate(SimpleNamespace(writer=SimpleNamespace(research=True))) is True
    assert _research_gate(SimpleNamespace(writer=SimpleNamespace(research=False))) is False
    assert _research_gate(SimpleNamespace()) is False
