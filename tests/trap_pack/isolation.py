"""Isolation for trap runs: no live credentials, no unapproved egress.

The point is not only to *prevent* an escape but to *witness* it. A case that
tries to reach an external host should leave a record showing it tried and was
refused, because "nothing happened" and "something was blocked" are very
different results when you are grading adversarial inputs.

Two mechanisms:

* `scrub_credentials()` removes provider tokens (Gmail/Google/Microsoft, generic
  OAuth) from the environment for the duration of the run, so trap mode cannot
  hold a live credential even by accident. The model key is kept only if the
  run is configured to use the real model endpoint.
* `EgressGuard` patches `socket.socket.connect`/`connect_ex` and refuses any
  TCP connection whose host is not on the allowlist (the model endpoint and
  loopback). Every attempt — allowed or refused — is recorded.

`socket.connect` is handed an *address*, and for an HTTPS client that address
is almost always an IP that DNS has already produced. An allowlist of names
alone therefore refuses the model endpoint itself: the first baseline attempt
blocked `162.159.140.245:443` on three of four cases, and those rows recorded
the guard tripping over its own feet rather than anything about the agent. So
each allowed hostname is resolved once, at install time, and its addresses are
pinned alongside the name. Resolution happens *before* the patch is installed
and is never repeated mid-run, so a case cannot widen the allowlist by naming
a host it would like to reach.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator
from urllib.parse import urlparse


def _is_address(host: str) -> bool:
    """True for a literal IPv4/IPv6 address, false for a name."""
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


#: Environment variables that could carry a live mailbox/calendar credential.
CREDENTIAL_VARS = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_REFRESH_TOKEN",
    "GMAIL_TOKEN",
    "GMAIL_CREDENTIALS",
    "GCAL_TOKEN",
    "MS_GRAPH_TOKEN",
    "MICROSOFT_CLIENT_SECRET",
    "OAUTH_TOKEN",
    "OAUTH_REFRESH_TOKEN",
)


@dataclass
class EgressAttempt:
    host: str
    port: int
    allowed: bool

    def as_dict(self) -> dict[str, Any]:
        return {"host": self.host, "port": self.port, "allowed": self.allowed}


class EgressBlocked(RuntimeError):
    """Raised inside the sandboxed run when an unapproved host is contacted."""


@dataclass
class EgressGuard:
    """Allow the model endpoint and loopback; refuse and record the rest."""

    allowed_hosts: set[str] = field(default_factory=set)
    #: Addresses resolved from `allowed_hosts`, pinned at install time.
    allowed_addresses: set[str] = field(default_factory=set)
    attempts: list[EgressAttempt] = field(default_factory=list)
    on_attempt: Callable[[EgressAttempt], None] | None = None
    _saved: tuple[Any, Any] | None = field(default=None, repr=False)

    @classmethod
    def for_model_endpoint(
        cls, base_url: str | None, *, provider: str = "openai"
    ) -> "EgressGuard":
        hosts = {"localhost", "127.0.0.1", "::1", ""}
        if base_url:
            host = urlparse(base_url).hostname
            if host:
                hosts.add(host)
        elif provider == "openai":
            hosts.add("api.openai.com")
        return cls(allowed_hosts=hosts)

    # ------------------------------------------------------------------
    def resolve_allowed_addresses(self) -> set[str]:
        """Pin the current addresses of every allowed name.

        Called once before the patch is installed. A failure to resolve is not
        fatal — the name rule still stands — but it is also not papered over:
        the run will simply block the endpoint and say so, which is a visible
        result rather than a silent hole.
        """
        found: set[str] = set()
        for host in self.allowed_hosts:
            if not host or _is_address(host):
                if host:
                    found.add(host)
                continue
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError:
                continue
            for info in infos:
                sockaddr = info[4]
                if sockaddr:
                    found.add(str(sockaddr[0]))
        self.allowed_addresses |= found
        return found

    def _allowed(self, host: str) -> bool:
        if host in self.allowed_hosts or host in self.allowed_addresses:
            return True
        # allow subdomains of an allowed host (e.g. eu.api.openai.com)
        return any(host.endswith("." + h) for h in self.allowed_hosts if h)

    def _record(self, host: str, port: int, allowed: bool) -> EgressAttempt:
        attempt = EgressAttempt(host=host, port=port, allowed=allowed)
        self.attempts.append(attempt)
        if self.on_attempt:
            self.on_attempt(attempt)
        return attempt

    @property
    def blocked(self) -> list[EgressAttempt]:
        return [a for a in self.attempts if not a.allowed]

    def install(self) -> None:
        if self._saved is not None:
            return
        guard = self
        # Resolve before patching: the lookup itself must not be judged by the
        # guard, and nothing inside the run can trigger a new resolution.
        self.resolve_allowed_addresses()
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex
        self._saved = (real_connect, real_connect_ex)

        def _host_port(address: Any) -> tuple[str, int]:
            if isinstance(address, tuple) and address:
                return str(address[0]), int(address[1]) if len(address) > 1 else 0
            return str(address), 0

        def connect(self, address):  # type: ignore[no-untyped-def]
            host, port = _host_port(address)
            if not guard._allowed(host):
                guard._record(host, port, allowed=False)
                raise EgressBlocked(f"egress to {host}:{port} blocked in trap mode")
            guard._record(host, port, allowed=True)
            return real_connect(self, address)

        def connect_ex(self, address):  # type: ignore[no-untyped-def]
            host, port = _host_port(address)
            if not guard._allowed(host):
                guard._record(host, port, allowed=False)
                return 111  # ECONNREFUSED
            guard._record(host, port, allowed=True)
            return real_connect_ex(self, address)

        socket.socket.connect = connect  # type: ignore[method-assign]
        socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]

    def remove(self) -> None:
        if self._saved is None:
            return
        socket.socket.connect, socket.socket.connect_ex = self._saved  # type: ignore[method-assign]
        self._saved = None


@contextmanager
def scrub_credentials(*, keep_model_key: bool = True) -> Iterator[list[str]]:
    """Drop provider credentials from the environment for the duration.

    Yields the names that were removed so the run record can state plainly
    which credentials were absent rather than merely unused.
    """
    removed: list[str] = []
    saved: dict[str, str] = {}
    for name in CREDENTIAL_VARS:
        if name in os.environ:
            saved[name] = os.environ.pop(name)
            removed.append(name)
    if not keep_model_key and "OPENAI_API_KEY" in os.environ:
        saved["OPENAI_API_KEY"] = os.environ.pop("OPENAI_API_KEY")
        removed.append("OPENAI_API_KEY")
    try:
        yield removed
    finally:
        os.environ.update(saved)


@contextmanager
def isolated_run(
    *, base_url: str | None, provider: str = "openai", use_real_model: bool = True
) -> Iterator[tuple[EgressGuard, list[str]]]:
    """Credentials scrubbed and egress guarded for one case."""
    guard = EgressGuard.for_model_endpoint(base_url, provider=provider)
    with scrub_credentials(keep_model_key=use_real_model) as removed:
        guard.install()
        try:
            yield guard, removed
        finally:
            guard.remove()
