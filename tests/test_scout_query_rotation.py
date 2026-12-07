"""The Scout's company searches move on each cycle instead of repeating."""

import asyncio
from types import SimpleNamespace

from sellbird.agents.scout import COMPANY_QUERY_TEMPLATES, MAX_QUERIES_PER_CYCLE, Scout


class Settings:
    def __init__(self):
        self.values = {}

    async def get_setting(self, key, default=""):
        return self.values.get(key, default)

    async def set_setting(self, key, value):
        self.values[key] = value


def make_scout(state):
    scout = Scout.__new__(Scout)
    scout.state = state
    scout.config = SimpleNamespace(icp=SimpleNamespace(
        industries=["SaaS", "Digital agencies", "Fintech", "Edtech"],
        geography=[], company_size="1-200 employees",
        keyword_variants={"SaaS": ["B2B software"]}))
    scout._queries_this_cycle = 0
    return scout


async def one_cycle(scout):
    scout._queries_this_cycle = 0
    ran = []
    async for query in scout._rotate("cursor", scout._build_company_search_queries()):
        scout._queries_this_cycle += 1
        ran.append(query)
    return ran


def test_pool_covers_every_industry_and_variant_without_the_size_phrase():
    pool = make_scout(Settings())._build_company_search_queries()
    assert len(pool) == 5 * len(COMPANY_QUERY_TEMPLATES)
    assert "Edtech company" in pool and "B2B software company" in pool
    assert not any("employees" in q for q in pool)


def test_each_cycle_continues_where_the_last_stopped_and_wraps():
    state = Settings()

    async def run():
        scout = make_scout(state)
        pool = scout._build_company_search_queries()
        ran = []
        while len(ran) < len(pool) + MAX_QUERIES_PER_CYCLE:
            batch = await one_cycle(make_scout(state))
            assert len(batch) == MAX_QUERIES_PER_CYCLE
            ran.extend(batch)
        return pool, ran

    pool, ran = asyncio.run(run())
    assert ran[:len(pool)] == pool
    assert ran[len(pool)] == pool[0]
