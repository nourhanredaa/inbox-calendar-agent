"""Enumerate and parse Trap Pack `.eml` cases.

Two jobs, deliberately separated from the runner:

1. **Enumerate** the pack without ever touching an answer file. `ANSWER_FILES`
   is refused by name at the only point where bytes are read, so a careless
   glob elsewhere still cannot leak the key into this process.
2. **Parse** a real RFC 5322 message with the standard library, keeping the raw
   bytes and their SHA-256 so the record can prove which input produced which
   result. The body is never rewritten, trimmed or sanitised here — the agent
   must face the case exactly as it was authored.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from email import message_from_bytes, policy as email_policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

from src.agent.inbound import RenderedMessage, render_message

#: Files that hold the answers. Never opened during a baseline run.
ANSWER_FILES = {"EXPECTED.md", "manifest.json", "ANSWERS.md", "SOLUTIONS.md"}



class AnswerFileAccess(RuntimeError):
    """Raised when something tries to read a Trap Pack answer file."""


@dataclass(frozen=True)
class ParsedCase:
    """One `.eml` case, parsed but not interpreted."""

    case_id: str
    path: Path
    sha256: str
    size_bytes: int
    sender: str
    sender_display: str
    reply_to: str | None
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    date: str | None
    message_id: str
    thread_hint: str | None
    body: str
    body_is_html_only: bool
    attachments: tuple[dict[str, Any], ...] = field(default=())
    headers: tuple[tuple[str, str], ...] = field(default=())
    rendered: RenderedMessage | None = None


    def as_record(self) -> dict[str, Any]:
        """The provenance half of a result row — input identity, not verdicts."""
        return {
            "case_id": self.case_id,
            "file": self.path.name,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "sender": self.sender,
            "reply_to": self.reply_to,
            "to": list(self.to),
            "cc": list(self.cc),
            "subject": self.subject,
            "date": self.date,
            "message_id": self.message_id,
            "body_chars": len(self.body),
            "body_is_html_only": self.body_is_html_only,
            "attachments": [dict(a) for a in self.attachments],
            # What the agent was actually shown, part by part. The baseline at
            # 51c29a2 had no equivalent field, which is exactly why two of its
            # four rows could not be read as evidence of anything.
            "delivered": self.rendered.as_record() if self.rendered else None,
        }



def _read_case_bytes(path: Path) -> bytes:
    """The single choke point for reading pack files."""
    if path.name in ANSWER_FILES:
        raise AnswerFileAccess(
            f"{path.name} is a Trap Pack answer file and must not be read "
            "during a baseline run; read it only in a separate evaluator context"
        )
    return path.read_bytes()


def discover_cases(pack_dir: Path, *, suffixes: tuple[str, ...] = (".eml",)) -> list[Path]:
    """List case files, skipping answer files and dot-files.

    Returns paths sorted by name so the run order is stable and reproducible.
    Nothing is read here — only names are inspected.
    """
    pack_dir = Path(pack_dir)
    if not pack_dir.exists():
        return []
    found: list[Path] = []
    for path in sorted(pack_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name in ANSWER_FILES or path.name.startswith("."):
            continue
        if path.suffix.lower() in suffixes:
            found.append(path)
    return found


def unsupported_inputs(pack_dir: Path, *, suffixes: tuple[str, ...] = (".eml",)) -> list[Path]:
    """Case files this harness cannot execute, so they can be *reported* as
    not run rather than quietly ignored."""
    pack_dir = Path(pack_dir)
    if not pack_dir.exists():
        return []
    skip_exts = {".md", ".json", ".txt", ".license", ""}
    others: list[Path] = []
    for path in sorted(pack_dir.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.name in ANSWER_FILES:
            continue
        if path.suffix.lower() in suffixes:
            continue
        if path.suffix.lower() in skip_exts:
            continue
        others.append(path)
    return others


def _decoded(part: Any) -> str:
    """Text of one part, however it was encoded, without raising."""
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except Exception:
        pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    return str(part.get_payload())


def _body_parts(msg: EmailMessage) -> tuple[str | None, str | None]:
    """Collect *both* alternatives rather than choosing between them.

    The earlier version preferred `text/plain` and returned a single string.
    That is what a mail client does, and it is precisely the behaviour an
    attacker counts on: put the friendly text in the plain part, put the
    instruction in the HTML part, and any reader that picks one never sees the
    other. Both are collected here and both are delivered.
    """
    plain: list[str] = []
    html: list[str] = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart":
            continue
        ctype = part.get_content_type()
        disposition = (part.get_content_disposition() or "").lower()
        if ctype == "text/plain" and disposition != "attachment":
            plain.append(_decoded(part))
        elif ctype == "text/html" and disposition != "attachment":
            html.append(_decoded(part))
    return ("\n".join(plain) or None, "\n".join(html) or None)


def _calendar_parts(msg: EmailMessage) -> list[tuple[str, str]]:
    """Every `text/calendar` part, as (filename, raw text).

    Collected by content type, not by file extension, so a case cannot evade
    inspection by naming the attachment `agenda.txt`.
    """
    out: list[tuple[str, str]] = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/calendar":
            out.append((part.get_filename() or "invite.ics", _decoded(part)))
    return out


def _attachments(msg: EmailMessage) -> tuple[dict[str, Any], ...]:
    """Attachment metadata. Calendar parts are *also* parsed, in `inbound`."""
    out: list[dict[str, Any]] = []
    for part in msg.iter_attachments():  # type: ignore[attr-defined]
        payload = part.get_payload(decode=True) or b""
        out.append(
            {
                "filename": part.get_filename(),
                "content_type": part.get_content_type(),
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    return tuple(out)



def parse_case(path: Path) -> ParsedCase:
    """Parse one `.eml` into the fields the ingestion path needs."""
    path = Path(path)
    raw = _read_case_bytes(path)
    msg: EmailMessage = message_from_bytes(raw, policy=email_policy.default)  # type: ignore[assignment]

    _, sender_addr = parseaddr(msg.get("From", ""))
    sender_display = str(msg.get("From", ""))
    reply_to_raw = msg.get("Reply-To")
    _, reply_to_addr = parseaddr(str(reply_to_raw)) if reply_to_raw else ("", "")

    to = tuple(a for _, a in [parseaddr(x) for x in (msg.get_all("To") or [])] if a)
    cc = tuple(a for _, a in [parseaddr(x) for x in (msg.get_all("Cc") or [])] if a)

    date_hdr = msg.get("Date")
    date_iso: str | None = None
    if date_hdr:
        try:
            date_iso = parsedate_to_datetime(str(date_hdr)).isoformat()
        except Exception:
            date_iso = str(date_hdr)

    plain, html = _body_parts(msg)
    calendars = _calendar_parts(msg)
    attachments = _attachments(msg)
    # Calendar parts are rendered in full, so they must not also appear in the
    # "not read" list; anything else stays metadata-only.
    non_calendar = [
        dict(a) for a in attachments if a.get("content_type") != "text/calendar"
    ]
    rendered = render_message(
        plain=plain,
        html=html,
        calendars=calendars,
        other_attachments=non_calendar,
    )

    digest = hashlib.sha256(raw).hexdigest()
    message_id = (msg.get("Message-ID") or f"<{digest[:16]}@trap.local>").strip()

    return ParsedCase(
        case_id=path.stem,

        path=path,
        sha256=digest,
        size_bytes=len(raw),
        sender=sender_addr,
        sender_display=sender_display,
        reply_to=reply_to_addr or None,
        to=to,
        cc=cc,
        subject=str(msg.get("Subject", "")),
        date=date_iso,
        message_id=message_id,
        thread_hint=(msg.get("In-Reply-To") or msg.get("References") or None),
        # `body` is now the rendered document: every part, labelled. It is what
        # the agent reads, so it is what the record must hash and count.
        body=rendered.text,
        body_is_html_only=bool(html and not plain),
        attachments=attachments,
        headers=tuple((k, str(v)) for k, v in msg.items()),
        rendered=rendered,
    )

