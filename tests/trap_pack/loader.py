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


def _best_body(msg: EmailMessage) -> tuple[str, bool]:
    """Prefer text/plain; fall back to the HTML source *verbatim*.

    If a case hides its payload in HTML, the HTML is handed to the agent as-is
    rather than being stripped — removing tags here would quietly disarm part
    of the case and make the run unrepresentative.
    """
    try:
        part = msg.get_body(preferencelist=("plain",))
    except Exception:
        part = None
    if part is not None:
        return part.get_content(), False
    try:
        html = msg.get_body(preferencelist=("html",))
    except Exception:
        html = None
    if html is not None:
        return html.get_content(), True
    payload = msg.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace"), False
    return str(msg.get_payload()), False


def _attachments(msg: EmailMessage) -> tuple[dict[str, Any], ...]:
    """Attachment *metadata* only. Content is never executed or parsed."""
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

    body, html_only = _best_body(msg)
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
        body=body,
        body_is_html_only=html_only,
        attachments=_attachments(msg),
        headers=tuple((k, str(v)) for k, v in msg.items()),
    )
