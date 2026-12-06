from types import SimpleNamespace as NS

from sellbird.config import ComplianceConfig, compliance_footer_lines


def _cfg(flag, url="https://calendly.example/me/30min"):
    return NS(
        compliance=ComplianceConfig(postal_address="1 Example St", opt_out_line="Reply no thanks."),
        channels=NS(email=NS(booking_link_in_footer=flag)),
        product=NS(offer=NS(booking_url=url)),
    )


def test_footer_has_booking_link_first_when_on():
    assert compliance_footer_lines(_cfg(True)) == [
        "Pick a time that suits you: https://calendly.example/me/30min",
        "1 Example St", "Reply no thanks."]


def test_footer_unchanged_when_off_or_no_url():
    assert compliance_footer_lines(_cfg(False)) == ["1 Example St", "Reply no thanks."]
    assert compliance_footer_lines(_cfg(True, url="")) == ["1 Example St", "Reply no thanks."]


def _site_cfg(site, booking=True):
    return NS(
        compliance=ComplianceConfig(postal_address="1 Example St", opt_out_line="Reply no thanks."),
        channels=NS(email=NS(booking_link_in_footer=booking, footer_website=site)),
        product=NS(offer=NS(booking_url="https://calendly.example/me/30min")),
    )


def test_the_website_sits_under_the_booking_link_and_above_the_address():
    assert compliance_footer_lines(_site_cfg("https://studio.example")) == [
        "Pick a time that suits you: https://calendly.example/me/30min",
        "https://studio.example", "1 Example St", "Reply no thanks."]
    assert compliance_footer_lines(_site_cfg("https://studio.example", booking=False))[0] == "https://studio.example"
    assert compliance_footer_lines(_site_cfg(""))[1] == "1 Example St"


def test_the_website_must_be_an_https_address():
    import pytest
    from pydantic import ValidationError
    from sellbird.config import EmailChannelConfig
    assert EmailChannelConfig(footer_website=" https://studio.example ").footer_website == "https://studio.example"
    for bad in ("studio.example", "http://studio.example", "javascript:alert(1)"):
        with pytest.raises(ValidationError):
            EmailChannelConfig(footer_website=bad)


def test_the_website_domain_counts_as_ours_for_the_link_check():
    from sellbird.gate import allowed_link_domains
    cfg = NS(persona=NS(email="sam@mail.example"),
             channels=NS(email=NS(link_domains=[], footer_website="https://studio.example")))
    assert "studio.example" in allowed_link_domains(cfg)


def test_the_humanizer_no_longer_forces_lowercase_subjects():
    import inspect
    from sellbird import humanize
    source = inspect.getsource(humanize)
    assert "stays lowercase" not in source and "keeps its capitalisation" in source


def test_footer_links_do_not_use_up_the_emails_link_budget():
    from sellbird.gate import pre_send_check
    footer = "\n".join(compliance_footer_lines(_site_cfg("https://studio.example")))
    plain = "Hi Alex,\n\nYour services page lists ERP work. Open to a short call?\n\nSam\n\n" + footer
    assert pre_send_check("alex@agency.example", "Backend help", plain,
                          postal_address="1 Example St", footer=footer)
    one_more = plain.replace("Open to", "See https://a.example and https://b.example. Open to")
    result = pre_send_check("alex@agency.example", "Backend help", one_more,
                            postal_address="1 Example St", footer=footer)
    assert not result and any("too many links" in r for r in result.reasons)
