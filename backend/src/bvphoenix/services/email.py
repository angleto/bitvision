"""Pluggable email sender + transactional email builders.

Two backends selected by configuration:

* **Dev** (when ``BVP_SMTP_HOST`` is empty, or ``BVP_EMAIL_PROVIDER``
  is explicitly ``stub`` / ``log``) — writes the RFC 822 message to
  ``logs/dev_emails.eml`` and prints it to stdout. Visible in docker
  logs. No external dependencies.
* **Prod** — stdlib ``smtplib``, with the transport security mode
  chosen by ``BVP_SMTP_SECURITY`` (``starttls`` / ``implicit`` /
  ``none``).

Delivery failure is **observable**. The transport raises
:class:`EmailDeliveryError`, carrying a discriminated ``error_code``
and a ``retriable`` flag, and the two public entry points differ only
in how they surface it:

* :func:`send_email` — ``async``; offloads the blocking socket work to
  a worker thread and lets :class:`EmailDeliveryError` propagate.
* :func:`send_email_sync` — returns a :class:`DeliveryOutcome` instead
  of raising, for callers that persist the failure rather than bubble
  it (the notifier layer and the delivery ledger).

Historical note, because it cost an outage: this module used to expose
helpers that "never raise" and returned ``None`` either way. Callers
had no value to inspect, so a share-link notify endpoint reported HTTP
200 and wrote a ``share_email_sent`` audit row for messages that never
left the pod. Swallowing a transport error is a decision for the call
site to make explicitly, never a property of the transport.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import smtplib
import socket
import ssl
import sys
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage as StdlibEmailMessage
from pathlib import Path
from typing import Literal, Protocol

from fastapi import Request

from bvphoenix.config import Settings, get_settings

logger = logging.getLogger(__name__)

DEV_EMAIL_LOG_PATH = Path("logs/dev_emails.eml")

# Discriminated failure codes. These are persisted on the delivery
# ledger and echoed to API clients, so they are part of the contract:
# add cases, don't repurpose existing ones.
ERROR_CONNECT_TIMEOUT = "smtp_connect_timeout"
ERROR_UNREACHABLE = "smtp_unreachable"
ERROR_CONNECT_FAILED = "smtp_connect_failed"
ERROR_DNS = "smtp_dns_failure"
ERROR_AUTH = "smtp_auth_failed"
ERROR_RECIPIENT_REFUSED = "smtp_recipient_refused"
ERROR_SENDER_REFUSED = "smtp_sender_refused"
ERROR_TLS = "smtp_tls_failed"
ERROR_INSECURE_AUTH = "smtp_insecure_auth_refused"
ERROR_DISCONNECTED = "smtp_server_disconnected"
ERROR_NOT_CONFIGURED = "smtp_not_configured"
ERROR_UNKNOWN = "smtp_unknown_error"

# Codes worth retrying. A refused recipient or a rejected credential
# will be refused identically on the next attempt; a dropped packet or
# a disconnect will not.
_RETRIABLE_CODES: frozenset[str] = frozenset(
    {
        ERROR_CONNECT_TIMEOUT,
        ERROR_UNREACHABLE,
        ERROR_CONNECT_FAILED,
        ERROR_DNS,
        ERROR_DISCONNECTED,
        ERROR_UNKNOWN,
    }
)


class EmailDeliveryError(Exception):
    """A message could not be handed to the relay.

    ``error_code`` is one of the ``ERROR_*`` constants above.
    ``detail`` is operator-facing and may name hosts, ports and
    resolved addresses; it must never carry message bodies.
    """

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(f"{error_code}: {detail}")
        self.error_code = error_code
        self.detail = detail

    @property
    def retriable(self) -> bool:
        return self.error_code in _RETRIABLE_CODES


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """Result of a non-raising send attempt."""

    ok: bool
    error_code: str | None = None
    error_detail: str | None = None
    retriable: bool = False

    @classmethod
    def success(cls) -> DeliveryOutcome:
        return cls(ok=True)

    @classmethod
    def from_error(cls, exc: EmailDeliveryError) -> DeliveryOutcome:
        return cls(
            ok=False,
            error_code=exc.error_code,
            error_detail=exc.detail,
            retriable=exc.retriable,
        )


class EmailSender(Protocol):
    def send(self, message: StdlibEmailMessage) -> None:  # pragma: no cover - protocol
        ...


class DevEmailSender:
    """File-based sender used when no SMTP host is configured."""

    def __init__(self, log_path: Path = DEV_EMAIL_LOG_PATH) -> None:
        self.log_path = log_path

    def send(self, message: StdlibEmailMessage) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("ab") as fh:
            fh.write(b"\n----- BEGIN DEV EMAIL -----\n")
            fh.write(message.as_bytes())
            fh.write(b"\n----- END DEV EMAIL -----\n")
        # ``message.get_content()`` raises ``KeyError`` on multipart
        # roots (the content manager only ships handlers for the leaf
        # text/* and application/* types). For dev logging we just want
        # the plain-text body, which lives on the first ``text/plain``
        # part; iter_parts() walks the tree safely.
        preview = ""
        try:
            if message.is_multipart():
                for part in message.walk():
                    if part.get_content_type() == "text/plain":
                        preview = part.get_content()
                        break
            else:
                preview = message.get_content()
        except Exception:
            preview = "(multipart preview unavailable)"
        sys.stdout.write(
            f"[dev-email] to={message['To']} subject={message['Subject']}\n{preview}\n"
        )
        sys.stdout.flush()


def _describe_targets(host: str, port: int) -> str:
    """Best-effort rendering of what ``host`` resolves to.

    Purely diagnostic: any failure here must not mask the delivery
    error we are in the middle of reporting.
    """
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except Exception:
        return "unresolved"
    seen: list[str] = []
    for info in infos:
        family, sockaddr = info[0], info[4]
        label = "IPv6" if family == socket.AF_INET6 else "IPv4"
        rendered = f"{label} {sockaddr[0]}"
        if rendered not in seen:
            seen.append(rendered)
    return ", ".join(seen) or "unresolved"


def _connect_failure(host: str, port: int, excs: list[BaseException]) -> EmailDeliveryError:
    """Turn every failed connect attempt into one discriminated error."""
    rendered = "; ".join(f"{type(e).__name__}: {e}" for e in excs) or "no detail"
    detail = f"connect to {host}:{port} failed [{_describe_targets(host, port)}] -> {rendered}"
    # A timeout outranks an unreachable: when a host resolves to both a
    # v4 and a v6 address on a v4-only pod, the v6 leg is *expected* to
    # be unreachable and says nothing. The v4 timeout is the real signal
    # and the one an operator needs to see first.
    if any(isinstance(e, TimeoutError) for e in excs):
        return EmailDeliveryError(ERROR_CONNECT_TIMEOUT, detail)
    unreachable = {errno.ENETUNREACH, errno.EHOSTUNREACH}
    if excs and all(isinstance(e, OSError) and e.errno in unreachable for e in excs):
        return EmailDeliveryError(ERROR_UNREACHABLE, detail)
    return EmailDeliveryError(ERROR_CONNECT_FAILED, detail)


def _diagnostic_connect(host: str, port: int, timeout: float, source: object) -> socket.socket:
    """``create_connection`` that reports *every* address it tried.

    ``socket.create_connection`` discards all but the last exception
    unless ``all_errors=True``, and ``smtplib`` never passes the flag.
    For a dual-stack host reached from a v4-only pod that means the
    surfaced error is the trailing IPv6 ``ENETUNREACH`` while the real
    blocker is the IPv4 timeout — exactly backwards for diagnosis, and
    the reason the 2026-07-31 outage read as an IPv6 routing problem.
    """
    try:
        return socket.create_connection((host, port), timeout, source, all_errors=True)  # type: ignore[arg-type]
    except ExceptionGroup as eg:
        raise _connect_failure(host, port, list(eg.exceptions)) from eg


class _DiagnosticSMTP(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):  # type: ignore[no-untyped-def]
        return _diagnostic_connect(host, port, timeout, self.source_address)


class _DiagnosticSMTP_SSL(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):  # type: ignore[no-untyped-def]
        # Mirrors smtplib.SMTP_SSL._get_socket, but over our connect.
        # Upstream reads ``self._host``; the ``host`` argument carries
        # the same value and is visible to the type checker.
        raw = _diagnostic_connect(host, port, timeout, self.source_address)
        return self.context.wrap_socket(raw, server_hostname=host)


def _classify(exc: BaseException, host: str, port: int) -> EmailDeliveryError:
    """Map a transport exception onto a discriminated delivery error."""
    if isinstance(exc, EmailDeliveryError):
        return exc
    where = f"{host}:{port}"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return EmailDeliveryError(ERROR_AUTH, f"{where} rejected the credentials: {exc}")
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return EmailDeliveryError(ERROR_RECIPIENT_REFUSED, f"{where} refused every recipient")
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return EmailDeliveryError(
            ERROR_SENDER_REFUSED, f"{where} refused the envelope sender: {exc}"
        )
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return EmailDeliveryError(ERROR_DISCONNECTED, f"{where} dropped the connection: {exc}")
    if isinstance(exc, ssl.SSLError):
        return EmailDeliveryError(ERROR_TLS, f"TLS handshake with {where} failed: {exc}")
    if isinstance(exc, socket.gaierror):
        return EmailDeliveryError(ERROR_DNS, f"cannot resolve {host}: {exc}")
    if isinstance(exc, TimeoutError):
        return EmailDeliveryError(ERROR_CONNECT_TIMEOUT, f"{where} timed out: {exc}")
    if isinstance(exc, OSError) and exc.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}:
        return EmailDeliveryError(ERROR_UNREACHABLE, f"{where} unreachable: {exc}")
    if isinstance(exc, OSError):
        return EmailDeliveryError(ERROR_CONNECT_FAILED, f"{where}: {exc}")
    return EmailDeliveryError(ERROR_UNKNOWN, f"{where}: {type(exc).__name__}: {exc}")


class SmtpEmailSender:
    """SMTP client with an explicit transport-security mode.

    Raises :class:`EmailDeliveryError` on any failure. It never returns
    a partial success: either the relay accepted the message, or the
    caller gets a code it can act on.
    """

    def __init__(self, settings: Settings) -> None:
        self.host = settings.smtp_host
        self.port = settings.smtp_port
        self.username = settings.smtp_username
        self.password = settings.smtp_password
        self.security = settings.resolved_smtp_security
        self.timeout = settings.smtp_timeout_seconds

    def send(self, message: StdlibEmailMessage) -> None:
        try:
            self._send(message)
        except EmailDeliveryError:
            raise
        except Exception as exc:
            raise _classify(exc, self.host, self.port) from exc

    def _send(self, message: StdlibEmailMessage) -> None:
        context = ssl.create_default_context()
        if self.security == "implicit":
            client: smtplib.SMTP = _DiagnosticSMTP_SSL(
                self.host, self.port, timeout=self.timeout, context=context
            )
        else:
            client = _DiagnosticSMTP(self.host, self.port, timeout=self.timeout)
        with client as smtp:
            smtp.ehlo()
            if self.security == "starttls":
                smtp.starttls(context=context)
                # RFC 3207: the session resets on upgrade, so the
                # capability list has to be re-fetched before AUTH.
                smtp.ehlo()
            if self.username:
                if self.security == "none":
                    # Refuse rather than leak. The credential is a TEM
                    # API token and the body of a share invitation
                    # carries a landing URL that grants access to PHI;
                    # neither may cross the wire in the clear.
                    raise EmailDeliveryError(
                        ERROR_INSECURE_AUTH,
                        f"refusing to authenticate to {self.host}:{self.port} "
                        "over an unencrypted channel (smtp_security='none')",
                    )
                smtp.login(self.username, self.password)
            smtp.send_message(message)


def _get_sender(settings: Settings | None = None) -> EmailSender:
    settings = settings or get_settings()
    # ``stub`` / ``log`` are an explicit opt-out, honoured even when a
    # host is configured — tests use it to pin the dev sender against
    # environment leakage. It is NOT the default: making it so meant a
    # single missing ConfigMap key could divert all production mail
    # into a file inside an ephemeral pod, reporting success.
    provider = (getattr(settings, "email_provider", "") or "").lower().strip()
    if provider in ("stub", "log"):
        return DevEmailSender()
    if settings.smtp_host:
        return SmtpEmailSender(settings)
    if provider == "smtp":
        # Asked for a real relay and none is configured. Failing loudly
        # beats writing the message to a file and calling it sent.
        raise EmailDeliveryError(
            ERROR_NOT_CONFIGURED,
            "BVP_EMAIL_PROVIDER=smtp but BVP_SMTP_HOST is empty",
        )
    return DevEmailSender()


@dataclass(frozen=True, slots=True)
class EmailAttachment:
    """One MIME attachment carried alongside an EmailMessage.

    Used by the notification dispatcher (sprint C3) to attach the
    one-shot .ics file to an event / task reminder so the recipient's
    calendar app imports it directly from the email — no separate
    download step. ``filename`` ends up as ``Content-Disposition:
    attachment; filename=...``; ``mime_type`` is split on ``/`` into
    maintype/subtype for the stdlib EmailMessage API."""

    filename: str
    mime_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class EmailMessage:
    """High-level message used by call sites that don't care about MIME."""

    to: str
    subject: str
    body_text: str
    body_html: str | None = None
    # Per-message extras (sprint C). All optional so existing call
    # sites (password reset, share invitation, verification) keep
    # their current shape.
    attachments: tuple[EmailAttachment, ...] = ()
    reply_to: str | None = None
    # RFC 8058 one-click unsubscribe pair. When both are set the
    # email client surfaces a native "Unsubscribe" button — much
    # higher signal-to-spam ratio than a plain footer link.
    list_unsubscribe_url: str | None = None
    list_unsubscribe_post_url: str | None = None
    # Extra headers (e.g. ``Precedence: bulk``, ``Auto-Submitted:
    # auto-generated``). Kept as a tuple of (name, value) so the
    # frozen dataclass stays hashable and immutable.
    extra_headers: tuple[tuple[str, str], ...] = ()


def _to_stdlib(msg: EmailMessage, settings: Settings) -> StdlibEmailMessage:
    out = StdlibEmailMessage()
    out["Subject"] = msg.subject
    out["From"] = (
        f"{settings.smtp_from_name} <{settings.smtp_from_address}>"
        if settings.smtp_from_name
        else settings.smtp_from_address
    )
    out["To"] = msg.to
    # The sender address receives nothing, and people do answer these mails.
    reply_to = msg.reply_to or settings.support_email
    if reply_to:
        out["Reply-To"] = reply_to
    if msg.list_unsubscribe_url:
        # RFC 2369 / RFC 8058. Mail clients render an "Unsubscribe"
        # affordance when ``List-Unsubscribe`` is present; the
        # ``List-Unsubscribe-Post`` header opts into the one-click
        # POST form (RFC 8058 §4).
        out["List-Unsubscribe"] = f"<{msg.list_unsubscribe_url}>"
        if msg.list_unsubscribe_post_url:
            out["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    for name, value in msg.extra_headers:
        out[name] = value
    # Body assembly depends on what's present:
    #
    # 1. Plain text only            → set_content(text)
    # 2. Plain text + HTML          → set_content + add_alternative
    # 3. Plain text + attachments   → set_content + add_attachment ×N
    # 4. Plain text + HTML + attachments
    #    → set_content + add_attachment ×N + add_alternative
    #
    # Case 4 is the load-bearing one: stdlib EmailMessage's content
    # manager raises ``KeyError('multipart/mixed')`` if HTML is added
    # BEFORE attachments because the resulting tree (text+html-alt)
    # can't be promoted to mixed cleanly. Adding attachments first
    # gives the root a chance to become multipart/mixed, with the
    # text body as its first part; the HTML alternative then sits as
    # a sibling of the text part.
    out.set_content(msg.body_text)
    for att in msg.attachments:
        mime = att.mime_type.split(";", 1)[0].strip()
        try:
            maintype, subtype = mime.split("/", 1)
        except ValueError:
            maintype, subtype = "application", "octet-stream"
        out.add_attachment(
            att.data,
            maintype=maintype,
            subtype=subtype,
            filename=att.filename,
        )
    if msg.body_html:
        # When attachments are present the root is multipart/mixed
        # and add_alternative will not climb the tree correctly —
        # the HTML must be inserted as an alternative to the text
        # part of the mixed root. Detect that case and use the
        # iter_parts() walk to find the text/plain part directly.
        if msg.attachments:
            text_part = None
            for part in out.iter_parts():
                if part.get_content_type() == "text/plain":
                    text_part = part
                    break
            if text_part is not None:
                text_part.add_alternative(msg.body_html, subtype="html")
            # If no text part somehow exists (shouldn't happen since
            # we always set_content above) we silently drop the HTML
            # alternative — the recipient still gets the plain body.
        else:
            out.add_alternative(msg.body_html, subtype="html")
    return out


def _deliver(message: EmailMessage) -> None:
    """Blocking send. Raises :class:`EmailDeliveryError` on failure."""
    settings = get_settings()
    try:
        sender = _get_sender(settings)
        sender.send(_to_stdlib(message, settings))
    except EmailDeliveryError:
        raise
    except Exception as exc:
        raise _classify(exc, settings.smtp_host or "(dev sender)", settings.smtp_port) from exc


async def send_email(message: EmailMessage) -> None:
    """Dispatch an email, raising :class:`EmailDeliveryError` on failure.

    The socket work runs in a worker thread. It used to run inline on
    the event loop, which meant one blocked relay froze the whole
    uvicorn worker — including ``/health`` — for the connect timeout,
    since the backend image starts uvicorn without ``--workers``.

    Callers that must not fail on a flaky mailer (the auth flows, which
    stay deliberately uninformative to resist account enumeration) are
    expected to catch this explicitly and record the failure, not to
    rely on the transport silently absorbing it.
    """
    await asyncio.to_thread(_deliver, message)


def send_email_sync(message: EmailMessage) -> DeliveryOutcome:
    """Blocking send that reports rather than raises.

    Returns a :class:`DeliveryOutcome` carrying the discriminated
    ``error_code``, the operator-facing ``error_detail`` and whether a
    retry could plausibly succeed. Used by the delivery ledger and the
    notifier layer, which persist the failure instead of propagating it.
    """
    try:
        _deliver(message)
        return DeliveryOutcome.success()
    except EmailDeliveryError as exc:
        logger.error(
            "email delivery failed to %s (subject=%r) code=%s: %s",
            message.to,
            message.subject,
            exc.error_code,
            exc.detail,
        )
        return DeliveryOutcome.from_error(exc)


SUPPORTED_EMAIL_LOCALES: tuple[str, ...] = ("it", "en")


def normalize_locale(value: str | None) -> str:
    """Public alias for :func:`_normalize_locale`.

    Call sites outside this module (the sharing API resolves the locale
    before building an invitation) should not have to reach for a
    private name.
    """
    return _normalize_locale(value)


def _normalize_locale(value: str | None) -> str:
    """Pick a supported locale from a free-form value (cookie, header).

    The platform speaks IT first and EN second; everything else falls
    back to IT. Done at the boundary so every caller of
    :func:`build_share_invitation_email` can stay locale-agnostic.
    """
    if not value:
        return "it"
    primary = value.split(",")[0].split("-")[0].strip().lower()
    return primary if primary in SUPPORTED_EMAIL_LOCALES else "it"


def request_locale(request: Request) -> str:
    """The language of whoever sent ``request``: the one they chose on the
    site, or failing that the one their browser asks for."""
    return _normalize_locale(
        request.cookies.get("BVP_LOCALE") or request.headers.get("accept-language")
    )


SharedKind = Literal["study", "patient", "folder"]

_MONTHS = {
    "en": [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ],
    "it": [
        "gennaio",
        "febbraio",
        "marzo",
        "aprile",
        "maggio",
        "giugno",
        "luglio",
        "agosto",
        "settembre",
        "ottobre",
        "novembre",
        "dicembre",
    ],
}

# What was shared, as the sentence "X has shared ... with you" needs it.
_SHARED_WHAT: dict[str, dict[SharedKind, str]] = {
    "en": {
        "study": "an imaging exam",
        "patient": "a health record",
        "folder": "a folder of medical documents and exams",
    },
    "it": {
        "study": "un esame",
        "patient": "un fascicolo sanitario",
        "folder": "una cartella di documenti ed esami",
    },
}


def email_date(day: date, locale: str | None) -> str:
    """``day`` written out ("21 January 2027"), as a person reads it."""
    return f"{day.day} {_MONTHS[normalize_locale(locale)][day.month - 1]} {day.year}"


def build_share_invitation_email(
    *,
    to: str,
    recipient_name: str | None,
    grantor_name: str,
    shared_kind: SharedKind,
    shared_label: str | None,
    landing_url: str,
    expires_on: date | None,
    deidentified: bool,
    password_protected: bool,
    custom_message: str | None = None,
    locale: str | None = "it",
) -> EmailMessage:
    """Format the "X has shared this with you" email in the requested locale.

    Read by a doctor or a relative who may never have heard of the service,
    so it says who is sending what, what to do, and what to do if the link
    was not expected, with no technical terms.

    ``shared_label`` describes the exam and must carry nothing about the
    patient: a whole record or a folder is named by its kind only, since a
    folder's name is free text. The password itself is never written here;
    the recipient is told to ask the sender, who holds the only copy.

    ``locale`` is the *grantor's*: the recipient's preferred language is not
    known to the backend.
    """
    lang = normalize_locale(locale)
    what = _SHARED_WHAT[lang][shared_kind]
    label_block = f"\n    {shared_label}\n" if shared_label else ""
    custom_block = f"\n{custom_message.strip()}\n" if custom_message else ""
    if lang == "en":
        salutation = f"Dear {recipient_name}," if recipient_name else "Hello,"
        steps = f"\nTo see it, open this link:\n\n    {landing_url}\n"
        if password_protected:
            steps += (
                f"\nYou will be asked for a password. It is not in this email, for safety:\n"
                f"{grantor_name} will give it to you separately.\n"
            )
        notes = (
            f"\nThe link stops working on {email_date(expires_on, lang)}.\n" if expires_on else ""
        )
        if deidentified:
            notes += "\nThe patient's name has been removed from the images you download.\n"
        subject = f"{grantor_name} has shared {what} with you"
        body = (
            f"{salutation}\n\n{grantor_name} has shared {what} with you on bitvision phoenix.\n"
            f"{label_block}{custom_block}{steps}{notes}"
            "\nThis is confidential health information: please do not forward this email.\n"
            "Every time the link is opened, it is recorded.\n"
            f"\nNot expecting it? Do not open the link, and check with {grantor_name}.\n"
        )
    else:
        salutation = f"Gentile {recipient_name}," if recipient_name else "Salve,"
        steps = f"\nPer vedere il contenuto apri questo link:\n\n    {landing_url}\n"
        if password_protected:
            steps += (
                "\nTi verrà chiesta una password. Per sicurezza non è in questa email:\n"
                f"te la comunicherà {grantor_name} separatamente.\n"
            )
        notes = (
            f"\nIl link smette di funzionare il {email_date(expires_on, lang)}.\n"
            if expires_on
            else ""
        )
        if deidentified:
            notes += "\nIl nome del paziente è stato tolto dalle immagini che scarichi.\n"
        subject = f"{grantor_name} ha condiviso con te {what}"
        body = (
            f"{salutation}\n\n{grantor_name} ha condiviso con te {what} su bitvision phoenix.\n"
            f"{label_block}{custom_block}{steps}{notes}"
            "\nSono informazioni sanitarie riservate: non inoltrare questa email.\n"
            "Ogni apertura del link viene registrata.\n"
            f"\nNon te l'aspettavi? Non aprire il link e chiedi conferma a {grantor_name}.\n"
        )
    return EmailMessage(to=to, subject=subject, body_text=body)


def build_password_reset_email(
    *, to: str, reset_url: str, ttl_minutes: int, locale: str
) -> EmailMessage:
    """The copy does not say whether the address has an account: that would
    tell whoever reads the mailbox something the page refuses to tell."""
    if _normalize_locale(locale) == "en":
        subject = "Choose a new bitvision phoenix password"
        text = (
            "Somebody asked to change the bitvision phoenix password for this address.\n\n"
            f"If it was you, open this link within {ttl_minutes} minutes and choose a new one:\n\n"
            f"{reset_url}\n\n"
            "If it was not you, ignore this message: nothing has changed."
        )
    else:
        subject = "Scegli una nuova password per bitvision phoenix"
        text = (
            "Qualcuno ha chiesto di cambiare la password di bitvision phoenix per questo"
            " indirizzo.\n\n"
            f"Se sei tu, apri questo link entro {ttl_minutes} minuti e scegline una nuova:\n\n"
            f"{reset_url}\n\n"
            "Se non sei tu, ignora questo messaggio: non è cambiato niente."
        )
    return EmailMessage(to=to, subject=subject, body_text=text)


def build_email_change_email(*, to: str, link: str, hours: int, locale: str) -> EmailMessage:
    """To the new address: opening the link is what moves the account."""
    if _normalize_locale(locale) == "en":
        subject = "Confirm your new address for bitvision phoenix"
        text = (
            "You asked to use this address to sign in to bitvision phoenix.\n\n"
            f"To confirm, open this link within {hours} hours:\n\n{link}\n\n"
            "Until then the old address keeps working.\n\n"
            "If you did not ask for this, ignore this message: nothing happens."
        )
    else:
        subject = "Conferma il nuovo indirizzo per bitvision phoenix"
        text = (
            "Hai chiesto di usare questo indirizzo per entrare in bitvision phoenix.\n\n"
            f"Per confermare, apri questo link entro {hours} ore:\n\n{link}\n\n"
            "Fino ad allora continua a valere il vecchio indirizzo.\n\n"
            "Se non l'hai chiesto tu, ignora questo messaggio: non succede niente."
        )
    return EmailMessage(to=to, subject=subject, body_text=text)


def build_email_changed_email(
    *, to: str, new_email: str, undo_link: str, days: int, locale: str
) -> EmailMessage:
    """To the old address, with the way back for whoever did not ask."""
    if _normalize_locale(locale) == "en":
        subject = "The address of your bitvision phoenix account has changed"
        text = (
            f"From now on you sign in to bitvision phoenix with {new_email}.\n\n"
            "If it was you, there is nothing to do.\n\n"
            f"If it was NOT you, open this link within {days} days. We ask for the password "
            "you used until today, put this address back and close every login. If you do "
            "not remember it, from the same page you can stop the account:\n\n"
            f"{undo_link}"
        )
    else:
        subject = "È cambiato l'indirizzo del tuo account bitvision phoenix"
        text = (
            f"Da adesso entri in bitvision phoenix con {new_email}.\n\n"
            "Se sei stato tu, non devi fare niente.\n\n"
            f"Se NON sei stato tu, apri questo link entro {days} giorni. Ti chiediamo la "
            "password che usavi fino a oggi, rimettiamo questo indirizzo e chiudiamo tutti "
            "gli accessi. Se non la ricordi, dalla stessa pagina puoi bloccare l'account:\n\n"
            f"{undo_link}"
        )
    return EmailMessage(to=to, subject=subject, body_text=text)


def build_email_moved_by_operator_email(
    *, to: str, new_email: str, support_email: str, locale: str
) -> EmailMessage:
    """To the old address when an administrator moved the account. No link:
    that mailbox may be the one that was stolen."""
    if _normalize_locale(locale) == "en":
        who = f"write at once to {support_email}" if support_email else "tell them at once"
        subject = "The address of your bitvision phoenix account has changed"
        text = (
            f"From now on you sign in to bitvision phoenix with {new_email}. Whoever runs "
            "the service changed it, after checking who was asking.\n\n"
            f"If it was you, there is nothing to do. If it was NOT you, {who}."
        )
    else:
        who = f"scrivi subito a {support_email}" if support_email else "avvisalo subito"
        subject = "È cambiato l'indirizzo del tuo account bitvision phoenix"
        text = (
            f"Da adesso entri in bitvision phoenix con {new_email}. L'ha cambiato chi "
            "gestisce il servizio, dopo aver controllato chi lo chiedeva.\n\n"
            f"Se sei stato tu, non devi fare niente. Se NON sei stato tu, {who}."
        )
    return EmailMessage(to=to, subject=subject, body_text=text)


def build_mfa_removed_email(*, to: str, login_url: str, locale: str) -> EmailMessage:
    """An administrator took the second factor off, after checking who asked."""
    if _normalize_locale(locale) == "en":
        subject = "Two-step verification is off on your bitvision phoenix account"
        text = (
            "As you asked, whoever runs the service turned off the code from your phone. "
            "Every open login was closed.\n\n"
            f"Sign in with your password, then turn it on again from the settings:\n\n{login_url}"
            "\n\nIf you did NOT ask for this, change your password at once from "
            "“Forgot password?” and tell whoever runs the service."
        )
    else:
        subject = "Verifica in due passaggi disattivata su bitvision phoenix"
        text = (
            "Come hai chiesto, chi gestisce il servizio ha disattivato il codice del "
            "telefono. Tutti gli accessi aperti sono stati chiusi.\n\n"
            "Entra con la tua password e poi riattivalo dalle impostazioni:\n\n"
            f"{login_url}\n\n"
            "Se NON l'hai chiesto tu, cambia subito la password da «Password dimenticata?» "
            "e avvisa chi gestisce il servizio."
        )
    return EmailMessage(to=to, subject=subject, body_text=text)


def build_account_exists_email(
    *, to: str, login_url: str, reset_url: str, locale: str
) -> EmailMessage:
    """What a registration sends to an address that already has a
    verified account, in place of telling the caller (migration 0053)."""
    if _normalize_locale(locale) == "en":
        subject = "You already have a bitvision phoenix account"
        text = (
            "Somebody asked to create a bitvision phoenix account for this address, "
            "which already has one. Nothing has changed.\n\n"
            f"If it was you, sign in here:\n\n{login_url}\n\n"
            f"If you do not remember the password, choose a new one here:\n\n{reset_url}\n\n"
            "If it was not you, ignore this message."
        )
    else:
        subject = "Hai già un account su bitvision phoenix"
        text = (
            "Qualcuno ha chiesto di creare un account su bitvision phoenix con questo "
            "indirizzo, che ne ha già uno. Non è cambiato niente.\n\n"
            f"Se sei tu, accedi da qui:\n\n{login_url}\n\n"
            f"Se non ricordi la password, scegline una nuova qui:\n\n{reset_url}\n\n"
            "Se non sei tu, ignora questo messaggio."
        )
    return EmailMessage(to=to, subject=subject, body_text=text)


def build_verification_email(*, to: str, token_url: str, locale: str) -> EmailMessage:
    """The link that gives an account its password.

    Neither registration nor a share-link claim takes one, so that whoever
    reads this mail, and nobody else, chooses it (migration 0053). The copy
    has to say so, because a person who never asked for an account must be
    able to tell that ignoring it leaves nothing behind that anybody can sign
    in to.
    """
    if _normalize_locale(locale) == "en":
        subject = "Choose your bitvision phoenix password"
        text = (
            "Welcome to bitvision phoenix.\n\n"
            "One step is left: open this link and choose your password.\n\n"
            f"{token_url}\n\n"
            "The link lasts 24 hours and works once.\n\n"
            "If you did not ask for an account, ignore this message: nobody can "
            "sign in to it until a password is chosen from this link."
        )
    else:
        subject = "Scegli la tua password per bitvision phoenix"
        text = (
            "Ti diamo il benvenuto su bitvision phoenix.\n\n"
            "Manca un solo passo: apri questo link e scegli la tua password.\n\n"
            f"{token_url}\n\n"
            "Il link vale 24 ore e funziona una volta sola.\n\n"
            "Se non hai chiesto tu un account, ignora questo messaggio: nessuno può "
            "entrarci finché la password non viene scelta da questo link."
        )
    return EmailMessage(to=to, subject=subject, body_text=text)
