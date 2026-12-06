"""Recent news about one company: funding, launches, hires, announcements.

Research reads a company's own site. Its own site rarely says it just raised a
round or hired a head of engineering, so this asks a search API for news about
it. One query per company; the results are title, source, date and a snippet.

Order: Serper's news endpoint, then TinyFish search. With neither key there is
no search, and research carries on from the site alone. Nothing here scrapes a
search page.

Search results can be about a different company with a similar name, and they
are text from outside, so the caller fences them and keeps only items whose
link really appeared in the results (see research.clean_brief).
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote_plus

import httpx

logger = logging.getLogger("sellbird.news")

MAX_RESULTS = 6
SNIPPET_CHARS = 240
SERPER_NUM = 10          # Serper answers 400 above 10 results
TIMEOUT = 12.0
TOPICS = 'funding OR raises OR raised OR "Series A" OR seed OR launches OR announces OR hires'


def _clip(value, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _name_for(company) -> str:
    name = _clip(getattr(company, "name", ""), 80)
    if name:
        return name
    domain = (getattr(company, "domain", "") or "").split(".")[0]
    return domain.replace("-", " ").strip()


def query_for(company) -> str:
    name = _name_for(company)
    return f'"{name}" ({TOPICS})' if name else ""


def _mentions(item: dict, company) -> bool:
    """The result names the company or its domain. A result that doesn't is
    about someone else with a similar word in it."""
    hay = f"{item['title']} {item['snippet']} {item['url']}".lower()
    name = _name_for(company).lower()
    domain = (getattr(company, "domain", "") or "").lower()
    return bool((name and name in hay) or (domain and domain in hay))


async def _serper_news(client: httpx.AsyncClient, query: str, key: str) -> list[dict]:
    resp = await client.post(
        "https://google.serper.dev/news",
        json={"q": query, "num": SERPER_NUM},
        headers={"X-API-KEY": key, "Content-Type": "application/json"},
    )
    if resp.status_code != 200:
        logger.info(f"news: Serper answered {resp.status_code}; trying the next search backend")
        return []
    data = resp.json()
    out = []
    for r in (data.get("news") or []) if isinstance(data, dict) else []:
        if isinstance(r, dict) and r.get("link"):
            out.append({"title": _clip(r.get("title"), 160), "snippet": _clip(r.get("snippet"), SNIPPET_CHARS),
                        "source": _clip(r.get("source"), 60), "date": _clip(r.get("date"), 40),
                        "url": str(r["link"])})
    return out


async def _tinyfish(client: httpx.AsyncClient, query: str, key: str) -> list[dict]:
    resp = await client.get(
        f"https://api.search.tinyfish.ai?query={quote_plus(query)}",
        headers={"X-API-Key": key, "Accept": "application/json"},
    )
    if resp.status_code != 200:
        logger.info(f"news: TinyFish search answered {resp.status_code}")
        return []
    data = resp.json()
    out = []
    for r in (data.get("results") or []) if isinstance(data, dict) else []:
        if isinstance(r, dict) and r.get("url"):
            out.append({"title": _clip(r.get("title"), 160), "snippet": _clip(r.get("snippet"), SNIPPET_CHARS),
                        "source": "", "date": "", "url": str(r["url"])})
    return out


async def search_company_news(company, *, serper_key: str = "", tinyfish_key: str = "") -> list[dict]:
    """News results that name the company: dicts of title, snippet, source,
    date, url. Empty when there is no key, no hit or the search fails. Never raises."""
    query = query_for(company)
    if not query or not (serper_key or tinyfish_key):
        return []
    backends = []
    if serper_key:
        backends.append(lambda c: _serper_news(c, query, serper_key))
    if tinyfish_key:
        backends.append(lambda c: _tinyfish(c, query, tinyfish_key))
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
            for backend in backends:
                try:
                    results = await backend(client)
                except (httpx.HTTPError, ValueError) as e:
                    logger.debug(f"news search failed: {e}")
                    continue
                kept = [r for r in results if _mentions(r, company)]
                if kept:
                    return kept[:MAX_RESULTS]
    except Exception as e:                                  # research must never stop the Writer
        logger.warning(f"news: search failed for {getattr(company, 'domain', '?')}: {e}")
    return []
