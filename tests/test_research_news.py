"""Research can add recent news (a raise, a launch, a hire) from a search API.

News results are outside text. The brief keeps an item only when its link is
one the search really returned, results about another company are dropped
before the model sees them, and research carries on without news when the
search fails or no key is set.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from sellbird import news_search
from sellbird.agents.writer import Writer
from sellbird.models.company import Company
from sellbird.news_search import query_for, search_company_news
from sellbird.research import brief_facts, clean_brief, research_company
from sellbird.state import StateManager

URL_A = "https://news.example.test/acme-raises-seed"
URL_B = "https://news.example.test/acme-launches-api"

RESULTS = [
    {"title": "Acme Robotics raises a $4M seed round", "snippet": "The Berlin startup...",
     "source": "Example Daily", "date": "Mar 5, 2026", "url": URL_A},
    {"title": "Acme Robotics launches a public API", "snippet": "Developers can now...",
     "source": "Example Wire", "date": "2 weeks ago", "url": URL_B},
]


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "news.db"))
    await state.init_db()
    return state


def company(state_id=""):
    return Company(id=state_id, name="Acme Robotics", domain="acmerobotics.example.test",
                   website="https://acmerobotics.example.test")


class FakeBrain:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.reply


async def pages(_company):
    return [("https://acmerobotics.example.test/", "Acme Robotics builds warehouse robots. " * 5)]


BASE_REPLY = {"company_name": "Acme Robotics", "summary": "Warehouse robots.",
              "hooks": ["Builds warehouse robots"], "confidence": "medium",
              "recipient_type": "product_company"}


def test_query_names_the_company_and_the_topics():
    q = query_for(company())
    assert q.startswith('"Acme Robotics"') and "raises" in q and "launches" in q


def test_a_news_item_with_a_returned_link_is_kept_with_its_search_date():
    raw = {**BASE_REPLY, "news": [{"fact": "Raised a $4M seed round", "url": URL_A}]}
    brief = clean_brief(raw, [], RESULTS)
    assert brief["news"] == [{"fact": "Raised a $4M seed round", "date": "Mar 5, 2026",
                              "source": "Example Daily", "url": URL_A}]


def test_a_link_the_search_never_returned_is_dropped():
    raw = {**BASE_REPLY, "news": [{"fact": "Raised $50M", "url": "https://evil.example.test/x"}]}
    assert clean_brief(raw, [], RESULTS)["news"] == []


def test_news_without_any_search_results_is_dropped():
    raw = {**BASE_REPLY, "news": [{"fact": "Raised $4M", "url": URL_A}]}
    assert clean_brief(raw, [], None)["news"] == []


def test_duplicates_and_junk_are_ignored_and_the_list_is_capped():
    many = [{"title": f"t{i}", "snippet": "", "source": "", "date": "", "url": f"https://n.example.test/{i}"}
            for i in range(6)]
    raw = {**BASE_REPLY, "news": ["junk", {"fact": "", "url": many[0]["url"]}]
           + [{"fact": f"fact {i}", "url": many[i]["url"]} for i in range(6)]
           + [{"fact": "again", "url": many[1]["url"]}]}
    news = clean_brief(raw, [], many)["news"]
    assert len(news) == 3
    assert len({n["url"] for n in news}) == 3


def test_news_never_decides_whether_a_company_is_usable():
    raw = {"summary": "x", "hooks": [], "confidence": "medium",
           "news": [{"fact": "Raised $4M", "url": URL_A}]}
    assert clean_brief(raw, [], RESULTS)["usable"] is False


def test_the_writer_sees_news_as_a_dated_sourced_fact():
    brief = {"summary": "Warehouse robots.", "hooks": [], "news": [
        {"fact": "Raised a $4M seed round", "date": "Mar 5, 2026", "source": "Example Daily", "url": URL_A}]}
    assert "- Recent news (Example Daily, Mar 5, 2026): Raised a $4M seed round" in brief_facts(brief)


@pytest.mark.asyncio
async def test_research_puts_fenced_results_in_the_prompt_and_keeps_grounded_news(state):
    brain = FakeBrain({**BASE_REPLY, "news": [{"fact": "Raised a $4M seed round", "url": URL_A}]})

    async def news(_c):
        return RESULTS

    brief = await research_company(brain, state, company(), force=True, fetch=pages, news=news)
    prompt = brain.prompts[0]
    assert "NEWS SEARCH RESULTS" in prompt and URL_A in prompt
    assert '<untrusted source="news search">' in prompt
    assert '"news"' in prompt
    assert [n["url"] for n in brief["news"]] == [URL_A]


@pytest.mark.asyncio
async def test_without_news_the_prompt_has_no_news_section(state):
    brain = FakeBrain(BASE_REPLY)
    brief = await research_company(brain, state, company(), force=True, fetch=pages)
    assert "NEWS SEARCH" not in brain.prompts[0] and '"news"' not in brain.prompts[0]
    assert brief["news"] == []


@pytest.mark.asyncio
async def test_a_failing_search_does_not_stop_research(state):
    brain = FakeBrain(BASE_REPLY)

    async def boom(_c):
        raise RuntimeError("search is down")

    brief = await research_company(brain, state, company(), force=True, fetch=pages, news=boom)
    assert brief["usable"] is True and brief["news"] == []


def mock_client(handler):
    real = httpx.AsyncClient

    def make(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)
    return make


@pytest.mark.asyncio
async def test_serper_news_keeps_only_results_that_name_the_company(monkeypatch):
    def handler(request):
        assert request.url.path == "/news"
        assert request.headers["X-API-KEY"] == "k"
        body = json.loads(request.content)
        assert body["q"].startswith('"Acme Robotics"') and body["num"] <= 10
        return httpx.Response(200, json={"news": [
            {"title": "Acme Robotics raises a seed round", "snippet": "x", "link": URL_A,
             "source": "Example Daily", "date": "Mar 5, 2026"},
            {"title": "Acme Corp sues a rival", "snippet": "another company", "link": "https://n.example.test/o"},
        ]})

    monkeypatch.setattr(news_search.httpx, "AsyncClient", mock_client(handler))
    results = await search_company_news(company(), serper_key="k")
    assert [r["url"] for r in results] == [URL_A]
    assert results[0]["date"] == "Mar 5, 2026"


@pytest.mark.asyncio
async def test_tinyfish_is_the_fallback_when_serper_has_nothing(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "google.serper.dev":
            return httpx.Response(200, json={"news": []})
        return httpx.Response(200, json={"results": [
            {"title": "Acme Robotics hires a CTO", "snippet": "x", "url": URL_B}]})

    monkeypatch.setattr(news_search.httpx, "AsyncClient", mock_client(handler))
    results = await search_company_news(company(), serper_key="k", tinyfish_key="t")
    assert seen == ["google.serper.dev", "api.search.tinyfish.ai"]
    assert [r["url"] for r in results] == [URL_B]


@pytest.mark.asyncio
async def test_no_key_means_no_request(monkeypatch):
    def handler(request):
        raise AssertionError("no request expected")
    monkeypatch.setattr(news_search.httpx, "AsyncClient", mock_client(handler))
    assert await search_company_news(company()) == []


@pytest.mark.asyncio
async def test_a_server_error_gives_no_news_and_no_exception(monkeypatch):
    monkeypatch.setattr(news_search.httpx, "AsyncClient",
                        mock_client(lambda request: httpx.Response(500, text="oops")))
    assert await search_company_news(company(), serper_key="k") == []


def writer_with(research_news, serper="k", tinyfish=""):
    w = Writer.__new__(Writer)
    w.config = SimpleNamespace(writer=SimpleNamespace(research_news=research_news))
    w.env = SimpleNamespace(serper_api_key=serper, tinyfish_api_key=tinyfish)
    return w


def test_the_writer_searches_only_when_asked_and_keyed():
    assert writer_with(False)._news_search() is None
    assert writer_with(True, serper="", tinyfish="")._news_search() is None
    assert writer_with(True)._news_search() is not None
    assert writer_with(True, serper="", tinyfish="t")._news_search() is not None
