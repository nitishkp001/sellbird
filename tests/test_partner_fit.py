"""Partner fit: agencies and studios rank as likely partners; product companies don't. All invented."""
import json

from sellbird.partner_fit import partner_fit

FOUNDER = {'title': 'Founder', 'email_status': 'verified', 'status': 'new'}


def co(**k):
    return {'name': 'Example', 'industry': '', 'description': '', 'notes': '', **k}


def test_a_design_studio_with_a_reachable_founder_is_high():
    score, tier, reasons = partner_fit(co(name='Northwind Design Studio', description='Branding and web design for clients.'), [FOUNDER])
    assert tier == 'high' and score >= 60
    assert any('agency or studio' in r for r in reasons) and any('design' in r for r in reasons)


def test_a_product_company_stays_low_whatever_else_is_true():
    score, tier, reasons = partner_fit(co(description='A SaaS platform with pricing plans and a free trial.'), [FOUNDER])
    assert tier == 'low' and score <= 30 and any('own product' in r for r in reasons)


def test_an_engineering_shop_counts_less_than_a_design_led_one():
    eng = partner_fit(co(description='A software development agency offering staff augmentation and devops.'), [FOUNDER])
    design = partner_fit(co(description='A creative agency doing UX and Webflow sites.'), [FOUNDER])
    assert eng[0] < design[0] and any('already sells engineering' in r for r in eng[2])


def test_the_research_brief_and_site_tech_count():
    brief = json.dumps({'summary': 'A digital agency building client websites.', 'offerings': ['web design'], 'audience': 'brands'})
    score, tier, _ = partner_fit(co(research_json=brief), [], tech=['Webflow'])
    assert (score, tier) == (70, 'high')     # agency 40 + design-led 20 + no own product 10; no contact yet


def test_whole_words_only_and_dead_contacts_ignored():
    gone = {'title': 'Founder', 'email_status': 'verified', 'status': 'opted_out'}
    score, tier, reasons = partner_fit(co(name='Studious Ltd', description='Pagination tools.'), [gone])
    assert tier == 'low' and not any('agency' in r for r in reasons) and not any('decision maker' in r for r in reasons)


def test_bad_research_json_is_ignored():
    assert partner_fit(co(research_json='{not json'), [])[1] == 'low'
