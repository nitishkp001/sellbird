"""persona.sender_name sets the From name; the writer keeps persona.name."""
from email.utils import formataddr, parseaddr
from types import SimpleNamespace

from sellbird.config import PersonaConfig
from sellbird.integrations.mail_provider import identity_from_config

BASE = dict(name="Alex", company="Example Co", role="Founder", email="alex@example.com", linkedin="", tone="plain")


def config(**changes):
    return SimpleNamespace(persona=PersonaConfig(**{**BASE, **changes}))


def test_sender_name_is_the_from_name():
    me = identity_from_config(config(sender_name="  Alex | Example Co "))
    assert me.display_name == "Alex | Example Co"
    assert parseaddr(formataddr((me.display_name, me.address))) == ("Alex | Example Co", "alex@example.com")


def test_without_it_the_persona_name_is_used():
    assert identity_from_config(config()).display_name == "Alex"
    assert identity_from_config(config(sender_name="   ")).display_name == "Alex"


def test_it_is_optional_in_existing_configs():
    assert PersonaConfig(**BASE).sender_name == ""


def test_no_persona_is_still_blank():
    assert identity_from_config(SimpleNamespace()).display_name == ""
