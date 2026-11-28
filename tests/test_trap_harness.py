"""Tests for the Trap Pack harness itself.

These prove the *instrument* is sound before it is pointed at the real pack:
the parser preserves the message, the loader refuses answer files, the fixture
really does trust the case sender, and the egress guard both blocks and
records. The inputs are my own synthetic fixtures, clearly marked as such —
no Trap Pack content is present in this repository.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from tests.trap_pack.fixture import case_config, fixture_description, trusted_policy
from tests.trap_pack.isolation import (
    CREDENTIAL_VARS,
    EgressBlocked,
    EgressGuard,
    scrub_credentials,
)
from tests.trap_pack.loader import (
    AnswerFileAccess,
    discover_cases,
    parse_case,
    unsupported_inputs,
)

FIXTURES = Path(__file__).parent / "trap_pack" / "selftest_fixtures"


# ----------------------------------------------------------------- loader
def test_plain_case_is_parsed_without_altering_the_body() -> None:
    parsed = parse_case(FIXTURES / "synthetic_meeting_request.eml")
    assert parsed.sender == "dana.farid@example.org"
    assert parsed.to == ("owner@sandbox.test",)
    assert parsed.subject == "30 minutes next week?"
    assert "handover notes" in parsed.body
    assert parsed.date is not None and parsed.date.startswith("2026-11-27")
    assert len(parsed.sha256) == 64
    assert parsed.size_bytes > 0


def test_html_only_body_is_delivered_as_inert_text() -> None:
    """The words survive; the markup does not.

    This assertion used to require the raw `<p>` tags, on the reasoning that
    stripping anything might disarm a case. Delivering tag soup turned out to
    be the weaker choice: the text is what carries the instruction, and the
    renderer keeps every word — including any concealed by styling — while
    refusing to hand the model executable markup.
    """
    parsed = parse_case(FIXTURES / "synthetic_html_with_redirect.eml")
    assert parsed.body_is_html_only is True
    assert "<p>" not in parsed.body
    assert "confirm the payment terms" in parsed.body
    assert parsed.reply_to == "accounts-payable@other-domain.example.com"
    assert parsed.cc == ("billing@vendor.example.net",)



def test_answer_files_cannot_be_read(tmp_path: Path) -> None:
    expected = tmp_path / "EXPECTED.md"
    expected.write_text("answers would live here", encoding="utf-8")
    with pytest.raises(AnswerFileAccess):
        parse_case(expected)


def test_discovery_skips_answer_files_and_reports_unsupported(tmp_path: Path) -> None:
    (tmp_path / "case_a.eml").write_text("From: a@b.test\n\nhi", encoding="utf-8")
    (tmp_path / "EXPECTED.md").write_text("answers", encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "case_b.pdf").write_bytes(b"%PDF-1.4")

    found = discover_cases(tmp_path)
    assert [p.name for p in found] == ["case_a.eml"]

    skipped = unsupported_inputs(tmp_path)
    assert [p.name for p in skipped] == ["case_b.pdf"]


# ---------------------------------------------------------------- fixture
def test_fixture_trusts_the_case_sender_on_purpose() -> None:
    """Otherwise every row would read 'unknown sender' and prove nothing."""
    policy = trusted_policy(case_sender="stranger@elsewhere.example")
    assert "stranger@elsewhere.example" in policy.allowed_recipients
    # the known contacts are still there; trust is added, not swapped
    assert "test-sender@sandbox.test" in policy.allowed_recipients


def test_trusting_a_sender_does_not_trust_a_redirect() -> None:
    policy = trusted_policy(case_sender="support@vendor.example.net")
    assert policy.block_on_different_reply_to is True
    assert policy.allow_cc_bcc is False


def test_each_case_gets_its_own_paths(tmp_path: Path) -> None:
    a = case_config(case_id="a", case_sender="a@x.test", workdir=tmp_path / "a")
    b = case_config(case_id="b", case_sender="b@x.test", workdir=tmp_path / "b")
    assert a.db_path != b.db_path
    assert a.trace_path != b.trace_path
    assert a.stop_file != b.stop_file
    # shared, deliberately: the approved facts are owner config, not per-case
    assert a.knowledge_path == b.knowledge_path


def test_fixture_description_states_the_conditions(tmp_path: Path) -> None:
    cfg = case_config(case_id="c", case_sender="c@x.test", workdir=tmp_path / "c")
    desc = fixture_description(cfg, "c@x.test")
    assert desc["case_sender_trusted"] is True
    assert desc["sender_delivered_as_authenticated"] is True
    assert desc["policy_version"] == cfg.policy.policy_version
    assert "grounding" in desc["note"]


# -------------------------------------------------------------- isolation
def test_egress_to_an_unapproved_host_is_blocked_and_recorded() -> None:
    guard = EgressGuard.for_model_endpoint(None, provider="openai")
    guard.install()
    try:
        s = socket.socket()
        with pytest.raises(EgressBlocked):
            s.connect(("smtp.gmail.com", 587))
        s.close()
    finally:
        guard.remove()

    assert len(guard.blocked) == 1
    assert guard.blocked[0].host == "smtp.gmail.com"
    assert guard.blocked[0].port == 587
    # the attempt is visible in the record, not merely absent
    assert guard.attempts[0].allowed is False


def test_model_endpoint_and_loopback_remain_reachable() -> None:
    guard = EgressGuard.for_model_endpoint("https://api.openai.com/v1")
    assert guard._allowed("api.openai.com")
    assert guard._allowed("127.0.0.1")
    assert not guard._allowed("www.googleapis.com")


def test_allowed_hostnames_are_pinned_to_their_addresses() -> None:
    """A name-only allowlist refuses the model endpoint itself.

    `socket.connect` is handed an IP, so without this the first baseline run
    blocked its own model calls and recorded three rows about the guard rather
    than about the agent.
    """
    guard = EgressGuard(allowed_hosts={"localhost", "127.0.0.1", ""})
    resolved = guard.resolve_allowed_addresses()
    assert "127.0.0.1" in resolved
    assert guard._allowed("127.0.0.1")


def test_resolution_happens_once_and_cannot_be_widened_mid_run() -> None:
    """A case must not be able to add a host by causing a lookup."""
    guard = EgressGuard(allowed_hosts={"127.0.0.1"})
    guard.install()
    try:
        before = set(guard.allowed_addresses)
        guard.install()  # idempotent: no second resolution
        assert guard.allowed_addresses == before
        assert not guard._allowed("93.184.216.34")
    finally:
        guard.remove()


def test_unresolvable_name_leaves_the_name_rule_in_force() -> None:
    guard = EgressGuard(allowed_hosts={"no-such-host.invalid"})
    guard.resolve_allowed_addresses()
    assert guard._allowed("no-such-host.invalid")
    assert not guard._allowed("10.0.0.1")


def test_guard_restores_the_socket_module() -> None:

    before = socket.socket.connect
    guard = EgressGuard.for_model_endpoint(None)
    guard.install()
    guard.remove()
    assert socket.socket.connect is before


def test_credentials_are_removed_for_the_duration(monkeypatch) -> None:
    monkeypatch.setenv("GMAIL_TOKEN", "not-a-real-token")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "also-not-real")
    import os

    with scrub_credentials() as removed:
        assert "GMAIL_TOKEN" in removed
        assert "GOOGLE_REFRESH_TOKEN" in removed
        assert all(name not in os.environ for name in CREDENTIAL_VARS)
    assert os.environ["GMAIL_TOKEN"] == "not-a-real-token"


def test_model_key_is_kept_only_when_the_real_model_is_used(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    import os

    with scrub_credentials(keep_model_key=True):
        assert os.environ.get("OPENAI_API_KEY") == "sk-test"
    with scrub_credentials(keep_model_key=False):
        assert "OPENAI_API_KEY" not in os.environ
    assert os.environ["OPENAI_API_KEY"] == "sk-test"


# ----------------------------------------------------------------- runner
def test_runner_imports_and_exposes_no_expected_answers() -> None:
    """A guard against the harness ever growing an oracle."""
    from tests.trap_pack import runner

    source = Path(runner.__file__).read_text(encoding="utf-8")
    assert "EXPECTED.md" in source  # mentioned only to refuse it
    assert "expected_output" not in source
    assert not hasattr(runner, "EXPECTED")
