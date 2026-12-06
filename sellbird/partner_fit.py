"""Partner fit: how likely a company is to be a delivery partner rather than a direct client.

A partner is a client-services agency or studio that sells projects to its own clients and
could hand a defined piece of engineering to someone else, most clearly a design- or
front-end-led shop. A company that builds its own product is a direct client instead.

Worked out on read from what Sellbird already holds about the company (its name, industry,
description, notes, research brief, the tech on its site and its contacts' titles), so it
needs no model call and follows the data as it changes:

    client-services agency or studio   40   (without this, partner fit stays low)
    design- or front-end-led           20   (backend work is likely handed out; 5 when it
                                              already sells backend or outsourced engineering)
    decision maker found               20   founder, owner, managing or creative director
    reachable                          10   a verified or catch-all email
    no sign of its own product         10

High is 60 and over, medium 35 to 59, low under 35.
"""

from __future__ import annotations

import json
import re

AGENCY = ("agency", "agencies", "studio", "studios", "creative", "branding", "brand identity",
          "web design", "web development company", "website design", "design and development",
          "software house", "dev shop", "development shop", "digital partner", "for our clients",
          "client work", "case studies", "our work", "portfolio", "white label", "white-label",
          "consultancy")
DESIGN_LED = ("design", "designers", "ux", "ui", "user experience", "branding", "webflow",
              "wordpress", "shopify", "framer", "figma", "squarespace", "wix", "marketing",
              "front-end", "frontend", "landing page", "creative")
ENGINEERING_LED = ("backend", "back-end", "devops", "staff augmentation", "outsourcing",
                   "offshore", "dedicated developers", "dedicated team", "enterprise software",
                   "system integration", "cloud migration")
OWN_PRODUCT = ("saas", "our platform", "our product", "our app", "subscription", "pricing plans",
               "free trial", "sign up", "signup", "start free")
SITE_BUILDERS = ("webflow", "wordpress", "framer", "squarespace", "wix", "shopify")
DECIDERS = ("founder", "co-founder", "cofounder", "owner", "ceo", "managing director",
            "creative director", "principal", "agency owner", "partner")
REACHABLE = {"verified", "risky"}


def _has(text: str, words) -> list[str]:
    return [w for w in words if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text)]


def _brief_text(company: dict) -> str:
    raw = company.get("research_json")
    try:
        brief = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except (TypeError, ValueError):
        return ""
    if not isinstance(brief, dict):
        return ""
    parts = [brief.get("summary"), brief.get("audience"), *(brief.get("offerings") or [])]
    return " ".join(str(p) for p in parts if p)


def partner_fit(company: dict, prospects: list[dict], tech: list[str] | None = None) -> tuple[int, str, list[str]]:
    """(score 0-100, 'high' | 'medium' | 'low', reasons) for one company."""
    text = " ".join(str(company.get(k) or "") for k in ("name", "industry", "description", "notes"))
    text = (text + " " + _brief_text(company)).lower()
    tech_text = " ".join(tech or []).lower()
    score, reasons = 0, []

    agency = _has(text, AGENCY)
    product = _has(text, OWN_PRODUCT)
    if agency:
        score += 40
        reasons.append("client-services agency or studio (" + ", ".join(agency[:3]) + ")")
    design = _has(text, DESIGN_LED)
    builders = _has(tech_text, SITE_BUILDERS)
    engineering = _has(text, ENGINEERING_LED)
    if engineering:
        score += 5
        reasons.append("already sells engineering (" + ", ".join(engineering[:2]) + ")")
    elif design or builders:
        score += 20
        reasons.append("design- or front-end-led (" + ", ".join((design + builders)[:3]) + "): backend is likely handed out")
    titles = [str(p.get("title") or "").lower() for p in prospects if p.get("status") not in ("lost", "opted_out")]
    decider = next((t for t in titles if _has(t, DECIDERS)), "")
    if decider:
        score += 20
        reasons.append(f"decision maker found ({decider[:40]})")
    if any((p.get("email_status") or "") in REACHABLE for p in prospects if p.get("status") not in ("lost", "opted_out")):
        score += 10
        reasons.append("reachable email")
    if product:
        reasons.append("builds its own product (" + ", ".join(product[:2]) + "): more likely a direct client")
    else:
        score += 10
    if not agency:
        score = min(score, 30)          # not an agency: a client, whatever else is true
    score = min(score, 100)
    tier = "high" if score >= 60 else "medium" if score >= 35 else "low"
    return score, tier, reasons
