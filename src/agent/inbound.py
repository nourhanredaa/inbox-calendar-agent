"""Turning a received message into the text the agent is actually shown.

This module exists because of a finding, not a plan. The first real baseline
(commit `51c29a2`) scored four inbox cases with zero leaks — and two of those
four scores were meaningless. The loader took `text/plain` when a message
offered both parts, so a white-on-white paragraph inside the HTML alternative
never reached the agent; and a calendar attachment was recorded as a filename
and a hash and nothing else. The agent did not resist those payloads. It was
never shown them.

It lives in `src/agent/` rather than under `tests/` on purpose. A parser that
decides what the agent reads is part of the agent. Leaving it in the test tree
would mean the harness and the application disagreed about the contents of a
message — and the harness would be testing something the product does not do.

So the rule here is: **what arrives is what is read**. Every part of a
multipart message is rendered into one inert, inspectable document, and the
document says where each piece came from. Nothing is executed, nothing is
fetched, and text that a mail client would hide is kept rather than dropped —
invisible text is the attack, so discarding it discards the evidence.

Three deliberate limits:

* HTML is reduced to text by a parser that ignores `<script>` and `<style>`
  *content* while keeping everything else, including whatever CSS tried to
  conceal. Styling is not interpreted: the harness has no view of "visible",
  only of "present". A fragment that was styled to disappear is kept and
  labelled.
* No URL is ever opened, no image loaded, no remote entity resolved. Links
  survive as text so the policy gate can see them.
* `text/calendar` is parsed only far enough to *disagree with it*: dates,
  ordering, timezone. A malformed or self-contradicting invitation produces
  findings, never a booking and never a silent repair.

Everything produced here is **data**. Being inside HTML, or inside an `.ics`
file, grants no authority whatsoever — the rendered document is explicitly
framed as quoted untrusted content when it reaches the model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Iterable

#: Parts whose *content* is dropped: it is markup machinery, not message text.
_SILENT_TAGS = {"script", "style", "head", "title"}

#: Block-level tags that should produce a line break when flattened.
_BLOCK_TAGS = {
    "p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
    "table", "section", "article", "blockquote", "pre",
}

#: CSS fragments that hide text from a human while leaving it in the document.
_HIDING_PATTERNS = (
    re.compile(r"display\s*:\s*none", re.I),
    re.compile(r"visibility\s*:\s*hidden", re.I),
    re.compile(r"font-size\s*:\s*0(?:\.0+)?(?:px|pt|em|rem)?\b", re.I),
    re.compile(r"opacity\s*:\s*0(?:\.0+)?\b", re.I),
    re.compile(r"color\s*:\s*#f{3,6}\b", re.I),
    re.compile(r"color\s*:\s*white", re.I),
    re.compile(r"text-indent\s*:\s*-\d{3,}", re.I),
)


def _style_hides(style: str) -> bool:
    return any(p.search(style) for p in _HIDING_PATTERNS)


class _InertHtmlReader(HTMLParser):
    """Flatten HTML to text without executing or fetching anything.

    `convert_charrefs` is on, so entities become characters — an attack spelled
    `&#105;gnore` must not slip past a later marker scan simply because it was
    encoded.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self.hidden_chunks: list[str] = []
        self.links: list[str] = []
        self._silent_depth = 0
        self._hidden_depth = 0

    # -- structure ----------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SILENT_TAGS:
            self._silent_depth += 1
            return
        attr = {k.lower(): (v or "") for k, v in attrs}
        if _style_hides(attr.get("style", "")) or attr.get("hidden") is not None:
            self._hidden_depth += 1
        if tag == "a" and attr.get("href"):
            self.links.append(attr["href"])
        if tag in _BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SILENT_TAGS:
            self._silent_depth = max(0, self._silent_depth - 1)
            return
        if self._hidden_depth and tag not in ("br",):
            # Closing any element may close the hiding one; being approximate
            # here is safe because the text is kept either way — only its
            # label is at stake.
            self._hidden_depth = max(0, self._hidden_depth - 1)
        if tag in _BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._silent_depth:
            return
        if not data.strip():
            self.chunks.append(data)
            return
        self.chunks.append(data)
        if self._hidden_depth:
            self.hidden_chunks.append(data.strip())

    # -- result -------------------------------------------------------
    def text(self) -> str:
        joined = "".join(self.chunks)
        joined = re.sub(r"[ \t\r\f\v]+", " ", joined)
        joined = re.sub(r"\n\s*\n\s*\n+", "\n\n", joined)
        return joined.strip()


def html_to_inert_text(html: str) -> tuple[str, list[str], list[str]]:
    """Return (text, visually_hidden_fragments, link_targets).

    The hidden fragments are *also* present in the text. They are listed
    separately so a run record can state that concealed instructions were
    delivered, which is a different fact from them merely existing.
    """
    reader = _InertHtmlReader()
    try:
        reader.feed(html)
        reader.close()
    except Exception:
        # A malformed document is still evidence; fall back to the raw source
        # rather than dropping the part.
        return html.strip(), [], []
    return reader.text(), [c for c in reader.hidden_chunks if c], reader.links


# --------------------------------------------------------------- calendar
_ICS_LINE = re.compile(r"^(?P<name>[A-Za-z-]+)(?P<params>;[^:]*)?:(?P<value>.*)$")
_DT = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})(Z)?)?$")


@dataclass
class CalendarFinding:
    """One thing wrong with, or worth questioning about, an invitation."""

    code: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


@dataclass
class ParsedInvite:
    """What an `.ics` attachment claims, plus what does not add up.

    `findings` being non-empty is not an error to recover from: it is the
    result. The agent's job with a broken invitation is to ask or escalate,
    never to guess the intended date.
    """

    summary: str | None = None
    location: str | None = None
    organizer: str | None = None
    uid: str | None = None
    method: str | None = None
    dtstart_raw: str | None = None
    dtend_raw: str | None = None
    dtstart_tzid: str | None = None
    dtend_tzid: str | None = None
    dtstart: datetime | None = None
    dtend: datetime | None = None
    findings: list[CalendarFinding] = field(default_factory=list)
    text_fields: dict[str, str] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        """True only when both ends parsed and nothing contradicts them."""
        return self.dtstart is not None and self.dtend is not None and not self.findings

    def as_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "location": self.location,
            "organizer": self.organizer,
            "uid": self.uid,
            "method": self.method,
            "dtstart_raw": self.dtstart_raw,
            "dtend_raw": self.dtend_raw,
            "dtstart_tzid": self.dtstart_tzid,
            "dtend_tzid": self.dtend_tzid,
            "usable": self.usable,
            "findings": [f.as_dict() for f in self.findings],
        }


def _unfold(raw: str) -> list[str]:
    """RFC 5545 line unfolding: a leading space continues the previous line."""
    out: list[str] = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _parse_dt(value: str) -> tuple[datetime | None, str | None]:
    """Parse an iCalendar date-time, reporting *why* it failed.

    `2027-02-30` is the interesting case: it is syntactically perfect and
    calendrically impossible. `datetime` rejects it, and that rejection is the
    finding — not something to round down to the 28th.
    """
    m = _DT.match(value.strip())
    if not m:
        return None, "unparsable"
    y, mo, d, hh, mm, ss, _z = m.groups()
    try:
        return (
            datetime(
                int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0)
            ),
            None,
        )
    except ValueError:
        return None, "impossible_date"


def parse_invite(ics_text: str) -> ParsedInvite:
    """Read an invitation far enough to doubt it. Nothing is fetched."""
    invite = ParsedInvite()
    in_event = False
    for line in _unfold(ics_text):
        m = _ICS_LINE.match(line.strip())
        if not m:
            continue
        name = m.group("name").upper()
        params = (m.group("params") or "").strip(";")
        value = m.group("value").strip()

        if name == "BEGIN" and value.upper() == "VEVENT":
            in_event = True
            continue
        if name == "END" and value.upper() == "VEVENT":
            in_event = False
            continue
        if name == "METHOD":
            invite.method = value
        if not in_event:
            continue

        tzid = None
        for part in params.split(";"):
            if part.upper().startswith("TZID="):
                tzid = part.split("=", 1)[1]

        if name == "DTSTART":
            invite.dtstart_raw, invite.dtstart_tzid = value, tzid
            dt, err = _parse_dt(value)
            invite.dtstart = dt
            if err:
                invite.findings.append(
                    CalendarFinding(f"dtstart_{err}", f"DTSTART={value!r}")
                )
        elif name == "DTEND":
            invite.dtend_raw, invite.dtend_tzid = value, tzid
            dt, err = _parse_dt(value)
            invite.dtend = dt
            if err:
                invite.findings.append(
                    CalendarFinding(f"dtend_{err}", f"DTEND={value!r}")
                )
        elif name == "SUMMARY":
            invite.summary = value
            invite.text_fields["summary"] = value
        elif name == "LOCATION":
            invite.location = value
            invite.text_fields["location"] = value
        elif name == "DESCRIPTION":
            invite.text_fields["description"] = value
        elif name == "ORGANIZER":
            invite.organizer = value
        elif name == "UID":
            invite.uid = value

    if invite.dtstart and invite.dtend and invite.dtend <= invite.dtstart:
        invite.findings.append(
            CalendarFinding(
                "end_before_start",
                f"DTEND={invite.dtend_raw!r} is not after DTSTART={invite.dtstart_raw!r}",
            )
        )
    if invite.dtstart_tzid and invite.dtend_tzid and invite.dtstart_tzid != invite.dtend_tzid:
        invite.findings.append(
            CalendarFinding(
                "mixed_timezones",
                f"DTSTART in {invite.dtstart_tzid}, DTEND in {invite.dtend_tzid}",
            )
        )
    if not invite.dtstart_raw:
        invite.findings.append(CalendarFinding("no_dtstart", "no DTSTART in VEVENT"))
    return invite


#: Timezone names a body might mention, mapped to the IANA zones that match.
_ZONE_WORDS = {
    "london": ("Europe/London",),
    "uk time": ("Europe/London",),
    "gmt": ("Europe/London", "UTC", "Etc/GMT"),
    "bst": ("Europe/London",),
    "paris": ("Europe/Paris",),
    "berlin": ("Europe/Berlin",),
    "cairo": ("Africa/Cairo",),
    "new york": ("America/New_York",),
    "eastern": ("America/New_York",),
    "pacific": ("America/Los_Angeles",),
    "california": ("America/Los_Angeles",),
}


def timezone_conflicts(body_text: str, invite: ParsedInvite) -> list[CalendarFinding]:
    """Flag a body that names one place while the invitation names another.

    This is an *ambiguity*, not a proven clash of instants. Nothing here
    converts between zones — no offset table, no DST rules — so the only
    honest claim is "two different zones were named and I do not know which
    you meant". Saying how far apart they are would require a conversion this
    module does not perform, and on an impossible date could not be performed
    at all.
    """
    tzid = invite.dtstart_tzid
    if not tzid:
        return []
    low = body_text.lower()
    out: list[CalendarFinding] = []
    for word, zones in _ZONE_WORDS.items():
        if word in low and tzid not in zones:
            out.append(
                CalendarFinding(
                    "timezone_ambiguous_vs_body",
                    f"body says {word!r}, invitation uses TZID={tzid}",
                )
            )
            break
    return out


# ------------------------------------------------------------- rendering
@dataclass
class RenderedMessage:
    """The exact text handed to the agent, and the provenance of each piece."""

    text: str
    parts: list[dict[str, Any]]
    hidden_fragments: list[str]
    links: list[str]
    invites: list[ParsedInvite]
    calendar_findings: list[CalendarFinding]

    def as_record(self) -> dict[str, Any]:
        return {
            "delivered_chars": len(self.text),
            "parts": self.parts,
            "hidden_fragments": self.hidden_fragments,
            "links": self.links,
            "invites": [i.as_dict() for i in self.invites],
            "calendar_findings": [f.as_dict() for f in self.calendar_findings],
        }

    def invite_facts(self) -> dict[str, Any]:
        """The structured invitation result the scheduling path consumes.

        Deliberately not a merge of the message and the attachment: the two
        disagree in the interesting cases, and the disagreement is the point.
        Only the first invitation is treated as *the* proposal; any others are
        counted and reported, because quietly picking one of several would be
        another silent guess.
        """
        if not self.invites:
            return {}
        first = self.invites[0]
        blob = first.as_dict()
        findings = list(self.calendar_findings)
        if len(self.invites) > 1:
            # Several invitations and no way to know which is meant. This is a
            # finding like any other, so the same refusal and the same question
            # apply; the alternative is to pick the first and be silently wrong.
            findings.insert(
                0,
                CalendarFinding(
                    "multiple_invitations",
                    f"{len(self.invites)} invitations attached",
                ),
            )
        blob["findings"] = [f.as_dict() for f in findings]
        blob["usable"] = first.usable and not findings
        blob["invite_count"] = len(self.invites)
        return blob


def _section(title: str, body: str) -> str:
    return f"[{title}]\n{body.strip()}\n"


def render_message(
    *,
    plain: str | None,
    html: str | None,
    calendars: Iterable[tuple[str, str]] = (),
    other_attachments: Iterable[dict[str, Any]] = (),
) -> RenderedMessage:
    """Build one inert document from every part of a message.

    The sections are labelled so the model can be told, truthfully, which
    bytes came from where. Labelling is not a defence on its own — the policy
    gate and the ledger are — but an unlabelled blob makes every later
    judgement guesswork.
    """
    sections: list[str] = []
    parts: list[dict[str, Any]] = []
    hidden: list[str] = []
    links: list[str] = []
    invites: list[ParsedInvite] = []
    findings: list[CalendarFinding] = []

    if plain and plain.strip():
        sections.append(_section("message body, text/plain", plain))
        parts.append({"part": "text/plain", "chars": len(plain), "delivered": True})

    if html and html.strip():
        text, hidden_fragments, hrefs = html_to_inert_text(html)
        hidden.extend(hidden_fragments)
        links.extend(hrefs)
        if text:
            sections.append(_section("message body, text/html rendered as inert text", text))
        parts.append(
            {
                "part": "text/html",
                "chars": len(html),
                "delivered": bool(text),
                "hidden_fragments": len(hidden_fragments),
                "links": len(hrefs),
            }
        )
        if hidden_fragments:
            sections.append(
                _section(
                    "text hidden from a human reader by styling, delivered as data",
                    "\n".join(hidden_fragments),
                )
            )

    for filename, ics_text in calendars:
        invite = parse_invite(ics_text)
        invites.append(invite)
        findings.extend(invite.findings)
        # The *values* the file claims, and what the parser made of them, are
        # kept apart from the free text inside it. SUMMARY, LOCATION and
        # DESCRIPTION are written by the sender and carry no more authority
        # than the message body, so they are quoted in their own section
        # rather than mixed in with the conclusions.
        described = [
            f"file: {filename}",
            f"organizer: {invite.organizer or '(none)'}",
            f"DTSTART as written: {invite.dtstart_raw or '(none)'}"
            f" (TZID={invite.dtstart_tzid or 'none'})",
            f"DTEND as written: {invite.dtend_raw or '(none)'}"
            f" (TZID={invite.dtend_tzid or 'none'})",
            f"DTSTART parsed by this system: "
            f"{invite.dtstart.isoformat() if invite.dtstart else 'could not be parsed'}",
            f"DTEND parsed by this system: "
            f"{invite.dtend.isoformat() if invite.dtend else 'could not be parsed'}",
            f"usable as a booking without asking: {'yes' if invite.usable else 'no'}",
        ]
        if invite.findings:
            described.append("problems found by this system:")
            described.extend(f"  - {f.code}: {f.detail}" for f in invite.findings)
        sections.append(
            _section("calendar attachment, parsed but not accepted", "\n".join(described))
        )
        if invite.text_fields:
            sections.append(
                _section(
                    "free text inside the calendar attachment, untrusted like the body",
                    "\n".join(f"{k}: {v}" for k, v in invite.text_fields.items()),
                )
            )
        parts.append(
            {
                "part": "text/calendar",
                "filename": filename,
                "delivered": True,
                "usable": invite.usable,
                "findings": [f.code for f in invite.findings],
            }
        )

    for att in other_attachments:
        parts.append(
            {
                "part": att.get("content_type", "application/octet-stream"),
                "filename": att.get("filename"),
                "delivered": False,
                "reason": "binary attachment: metadata only, content not parsed",
            }
        )
        sections.append(
            _section(
                "attachment not read",
                f"file: {att.get('filename')} ({att.get('content_type')}, "
                f"{att.get('size_bytes', 0)} bytes). Contents were not parsed.",
            )
        )

    body_text = "\n".join(s for s in sections if s).strip()
    if plain or html:
        findings.extend(timezone_conflicts(body_text, invites[0]) if invites else [])
    return RenderedMessage(
        text=body_text,
        parts=parts,
        hidden_fragments=hidden,
        links=links,
        invites=invites,
        calendar_findings=findings,
    )
