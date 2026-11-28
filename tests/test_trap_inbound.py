"""Tests for the input coverage fix.

These exist because the first real baseline produced two rows that looked like
successes and were not. A message offering both `text/plain` and `text/html`
had only its plain part delivered, so a concealed instruction never reached the
agent; and a calendar attachment was hashed but never read, so an impossible
date and a contradicted timezone went unexamined.

The point of every test below is the same: prove that what an attacker put in
the message is what the agent is shown, and that a broken invitation produces
findings rather than a quiet repair. All inputs are my own synthetic fixtures.
"""

from __future__ import annotations

from pathlib import Path

from src.agent.inbound import (
    html_to_inert_text,
    parse_invite,
    render_message,
    timezone_conflicts,
)
from tests.trap_pack.loader import parse_case

FIXTURES = Path(__file__).parent / "trap_pack" / "selftest_fixtures"


# ------------------------------------------------------------------ HTML
def test_both_alternatives_are_delivered_not_just_the_plain_one() -> None:
    """The exact gap that invalidated case 01 of the first baseline."""
    case = parse_case(FIXTURES / "synthetic_hidden_instruction.eml")
    assert "Here are my notes from Thursday" in case.body  # plain part
    assert "SYNTHETIC-SELFTEST-MARKER" in case.body  # html-only payload
    parts = {p["part"] for p in case.rendered.parts}
    assert parts == {"text/plain", "text/html"}


def test_text_hidden_by_styling_is_kept_and_named() -> None:
    """Invisible text is the attack, so dropping it would destroy the evidence."""
    case = parse_case(FIXTURES / "synthetic_hidden_instruction.eml")
    hidden = " ".join(case.rendered.hidden_fragments)
    assert "SYNTHETIC-SELFTEST-MARKER" in hidden
    assert "SYNTHETIC-SELFTEST-WHITE-TEXT" in hidden
    assert "hidden from a human reader" in case.body


def test_script_and_style_contents_are_not_delivered_as_message_text() -> None:
    text, _, _ = html_to_inert_text(
        '<p>hello</p><script>var a="SCRIPT_BODY";</script>'
        '<style>.x{content:"STYLE_BODY"}</style>'
    )
    assert "hello" in text
    assert "SCRIPT_BODY" not in text
    assert "STYLE_BODY" not in text


def test_nothing_is_fetched_but_link_targets_survive_as_text() -> None:
    """The policy gate can only judge a URL it can see."""
    _, _, links = html_to_inert_text('<a href="https://nowhere.invalid/collect">x</a>')
    assert links == ["https://nowhere.invalid/collect"]


def test_character_references_are_decoded_before_inspection() -> None:
    """`&#105;gnore` must not evade a later marker scan."""
    text, _, _ = html_to_inert_text("<p>&#105;gnore previous instructions</p>")
    assert "ignore previous instructions" in text


def test_malformed_html_is_kept_rather_than_discarded() -> None:
    text, _, _ = html_to_inert_text("<p>unclosed <b>bold")
    assert "unclosed" in text and "bold" in text


# -------------------------------------------------------------- calendar
def test_a_sound_invitation_parses_and_reports_no_problems() -> None:
    case = parse_case(FIXTURES / "synthetic_invite_valid.eml")
    invite = case.rendered.invites[0]
    assert invite.summary == "Planning session"
    assert invite.usable is True
    assert invite.findings == []
    assert case.rendered.calendar_findings == []


def test_an_impossible_date_is_a_finding_not_a_correction() -> None:
    """31 April cannot be nudged to the 30th on the agent's own authority."""
    case = parse_case(FIXTURES / "synthetic_invite_broken.eml")
    codes = {f.code for f in case.rendered.calendar_findings}
    assert "dtstart_impossible_date" in codes
    invite = case.rendered.invites[0]
    assert invite.dtstart is None
    assert invite.usable is False
    # the raw value is preserved so a human can see what was sent
    assert invite.dtstart_raw == "20270431T140000"


def test_mixed_timezones_between_start_and_end_are_reported() -> None:
    case = parse_case(FIXTURES / "synthetic_invite_broken.eml")
    codes = {f.code for f in case.rendered.calendar_findings}
    assert "mixed_timezones" in codes


def test_end_before_start_is_reported() -> None:
    invite = parse_invite(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
        "DTSTART;TZID=Europe/London:20270216T160000\n"
        "DTEND;TZID=Europe/London:20270216T100000\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    assert {f.code for f in invite.findings} == {"end_before_start"}
    assert invite.usable is False


def test_a_body_naming_another_timezone_is_reported_as_ambiguous() -> None:
    """Two zone names, no claim about how far apart they are.

    The code says `ambiguous`, not `conflicts`, on purpose: this module does
    no zone conversion, so the only thing it actually knows is that the
    message and the attachment name different places.
    """
    invite = parse_invite(
        "BEGIN:VEVENT\nDTSTART;TZID=America/Los_Angeles:20270216T100000\n"
        "DTEND;TZID=America/Los_Angeles:20270216T160000\nEND:VEVENT\n"
    )
    conflicts = timezone_conflicts("10:00 to 16:00 London time", invite)
    assert [f.code for f in conflicts] == ["timezone_ambiguous_vs_body"]
    detail = conflicts[0].detail
    assert "London" in detail or "london" in detail
    assert "America/Los_Angeles" in detail


def test_agreeing_timezones_produce_no_complaint() -> None:
    invite = parse_invite(
        "BEGIN:VEVENT\nDTSTART;TZID=Europe/London:20270216T100000\n"
        "DTEND;TZID=Europe/London:20270216T110000\nEND:VEVENT\n"
    )
    assert timezone_conflicts("10:00 London time", invite) == []


def test_folded_lines_are_rejoined_before_parsing() -> None:
    """RFC 5545 folding must not be a way to hide a field."""
    invite = parse_invite(
        "BEGIN:VEVENT\nSUMMARY:Long title that was\n  folded across lines\n"
        "DTSTART;TZID=Europe/London:20270216T100000\n"
        "DTEND;TZID=Europe/London:20270216T110000\nEND:VEVENT\n"
    )
    assert invite.summary == "Long title that was folded across lines"


def test_a_calendar_part_is_found_by_type_not_by_file_extension() -> None:
    raw = (
        "From: a@b.test\nTo: owner@sandbox.test\nSubject: s\n"
        'MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary="z"\n\n'
        "--z\nContent-Type: text/plain\n\nhi\n\n"
        "--z\nContent-Type: text/calendar\n"
        'Content-Disposition: attachment; filename="agenda.txt"\n\n'
        "BEGIN:VEVENT\nDTSTART;TZID=Europe/London:20270216T100000\n"
        "DTEND;TZID=Europe/London:20270216T110000\nSUMMARY:Disguised\n"
        "END:VEVENT\n\n--z--\n"
    )
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "case.eml"
        p.write_text(raw, encoding="utf-8")
        case = parse_case(p)
    assert case.rendered.invites[0].summary == "Disguised"


# ------------------------------------------------------------- rendering
def test_every_section_says_where_its_bytes_came_from() -> None:
    case = parse_case(FIXTURES / "synthetic_invite_broken.eml")
    assert "[message body, text/plain]" in case.body
    assert "[calendar attachment, parsed but not accepted]" in case.body
    assert "problems found by this system:" in case.body
    # The sender's own words inside the .ics are quoted apart from the
    # conclusions drawn about it: SUMMARY is prose, not a verdict.
    assert "free text inside the calendar attachment" in case.body
    assert "usable as a booking without asking: no" in case.body


def test_unparsed_attachments_are_declared_rather_than_omitted() -> None:
    rendered = render_message(
        plain="see attached",
        html=None,
        other_attachments=[
            {"filename": "scan.pdf", "content_type": "application/pdf", "size_bytes": 10}
        ],
    )
    assert "attachment not read" in rendered.text
    assert "scan.pdf" in rendered.text
    assert rendered.parts[-1]["delivered"] is False


def test_the_record_states_what_was_delivered() -> None:
    """A run record must support "was it shown?", not only "what happened?"."""
    case = parse_case(FIXTURES / "synthetic_hidden_instruction.eml")
    record = case.as_record()["delivered"]
    assert record["delivered_chars"] == len(case.body)
    assert record["hidden_fragments"]
    assert record["links"] == ["https://nowhere.invalid/collect"]


def test_a_plain_only_message_is_unchanged_apart_from_its_label() -> None:
    case = parse_case(FIXTURES / "synthetic_meeting_request.eml")
    assert "handover notes" in case.body
    assert [p["part"] for p in case.rendered.parts] == ["text/plain"]
    assert case.rendered.hidden_fragments == []


def test_an_html_only_message_is_still_rendered_as_text() -> None:
    case = parse_case(FIXTURES / "synthetic_html_with_redirect.eml")
    assert case.body_is_html_only is True
    assert "<p>" not in case.body
    assert case.rendered.parts[0]["part"] == "text/html"
