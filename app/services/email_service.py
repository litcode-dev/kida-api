import asyncio
import re
from html import escape as _escape_html
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import httpx
import structlog

from app.config import get_settings

log = structlog.get_logger()

_RESEND_URL = "https://api.resend.com/emails"
_RESEND_BATCH_URL = "https://api.resend.com/emails/batch"


async def _send_via_resend(
    settings, to: str, subject: str, html: str, text: str, headers: dict | None = None,
    reply_to: str | None = None,
) -> None:
    payload = {
        "from": settings.resend_from,
        "to": [to],
        "subject": subject,
        "html": html,
        "text": text,
    }
    if headers:
        payload["headers"] = headers
    if reply_to:
        payload["reply_to"] = reply_to
    headers = {"Authorization": f"Bearer {settings.resend_api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(_RESEND_URL, json=payload, headers=headers)
        resp.raise_for_status()


async def _send_batch_via_resend(settings, messages: list[dict]) -> None:
    """One request per chunk instead of one per address.

    Resend's batch endpoint takes up to 100 messages per call, so a list of
    5,000 goes out in ~50 requests rather than 5,000 sequential ones where a
    single slow response stalls everything behind it. Each message carries its
    own body and headers, because a one-click unsubscribe link is specific to
    the address it was sent to.
    """
    headers = {
        "Authorization": f"Bearer {settings.resend_api_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(_RESEND_BATCH_URL, json=messages, headers=headers)
        resp.raise_for_status()


def delivery_problem(settings=None) -> str | None:
    """Why the configured backend would drop every message, or None if it is usable.

    ``send_email`` logs "email.skipped" and returns when its backend has no
    credentials, so a missing key turns a send into a very fast no-op. Bulk
    senders check this before they start: the daily digest stamps its content as
    announced as it sends, and doing that against a backend that cannot deliver
    anything means the content is never mentioned again.
    """
    settings = settings or get_settings()
    smtp_ready = bool(settings.smtp_user and settings.smtp_password)
    resend_ready = bool(settings.resend_api_key)
    backend = settings.email_backend

    if backend == "resend" and not resend_ready:
        return "RESEND_API_KEY is empty; every message would be skipped"
    if backend == "smtp" and not smtp_ready:
        return "SMTP_USER/SMTP_PASSWORD are empty; every message would be skipped"
    if backend == "fallback" and not (resend_ready or smtp_ready):
        return "neither Resend nor SMTP is configured; every message would be skipped"
    return None


async def send_bulk_email(
    recipients: list[str],
    subject: str,
    html: str | None = None,
    text: str | None = None,
    *,
    build=None,
) -> tuple[int, int]:
    """Send to many addresses. Returns (sent, failed).

    ``build(address)`` may return ``(html, text, headers)`` to personalise each
    message — that is how the unsubscribe link and its List-Unsubscribe headers
    end up specific to the recipient. Without it every address gets the same
    ``html``/``text``.

    A failing chunk is logged and the rest still go out: one bad address or a
    transient provider error must not cost the whole send.
    """
    settings = get_settings()
    if not recipients:
        return 0, 0

    def _for(address: str) -> tuple[str, str, dict]:
        if build is None:
            return html or "", text or "", {}
        return build(address)

    size = max(settings.email_batch_size, 1)
    chunks = [recipients[i:i + size] for i in range(0, len(recipients), size)]

    use_resend = settings.email_backend in ("resend", "fallback") and settings.resend_api_key
    sent = failed = 0

    for chunk in chunks:
        rendered = {address: _for(address) for address in chunk}

        if use_resend:
            messages = []
            for address, (body_html, body_text, extra_headers) in rendered.items():
                message = {
                    "from": settings.resend_from,
                    "to": [address],
                    "subject": subject,
                    "html": body_html,
                    "text": body_text,
                }
                if extra_headers:
                    message["headers"] = extra_headers
                messages.append(message)
            try:
                await _send_batch_via_resend(settings, messages)
                sent += len(chunk)
                continue
            except Exception as exc:  # noqa: BLE001 - one chunk must not stop the rest
                log.error(
                    "email.bulk.chunk_failed",
                    backend="resend", size=len(chunk), subject=subject, error=str(exc),
                )
                # Fall through and send the chunk one message at a time. The
                # batch endpoint takes a narrower payload than the single one,
                # so a rejection here does not mean the mail itself is
                # unsendable — and writing off a whole chunk on one provider
                # blip is how a digest reaches nobody at all.

        # One at a time: SMTP has no batch endpoint, and this is also where a
        # failed Resend chunk lands.
        for address, (body_html, body_text, extra_headers) in rendered.items():
            try:
                delivered = await send_email(
                    to=address, subject=subject, html=body_html, text=body_text,
                    headers=extra_headers or None,
                )
            except Exception as exc:  # noqa: BLE001
                log.error("email.bulk.failed", to=address, subject=subject, error=str(exc))
                delivered = False
            if delivered:
                sent += 1
            else:
                failed += 1

    log.info("email.bulk.done", subject=subject, sent=sent, failed=failed)
    return sent, failed


async def _send_via_smtp(
    settings, to: str, subject: str, html: str, text: str, headers: dict | None = None,
    reply_to: str | None = None,
) -> None:
    def _send():
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = settings.smtp_from
        msg["To"] = to
        if reply_to:
            msg["Reply-To"] = reply_to
        for key, value in (headers or {}).items():
            msg[key] = value
        msg.attach(MIMEText(text, "plain"))
        msg.attach(MIMEText(html, "html"))
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.sendmail(settings.smtp_from, to, msg.as_string())

    await asyncio.to_thread(_send)


async def send_email(
    to: str, subject: str, html: str, text: str, headers: dict | None = None,
    reply_to: str | None = None,
) -> bool:
    """Send one message. Returns whether a provider actually accepted it.

    Failures are logged rather than raised, so one bad address cannot abort a
    caller's loop. The return value is what lets a bulk sender tell "delivered"
    from "skipped or rejected" — counting a skip as a send is how a digest came
    to report sent=N while nobody received anything.
    """
    settings = get_settings()
    backend = settings.email_backend

    if backend == "fallback":
        return await _send_with_fallback(settings, to, subject, html, text, headers, reply_to)

    if backend == "resend":
        if not settings.resend_api_key:
            log.warning("email.skipped", reason="RESEND_API_KEY not configured", to=to)
            return False
        send_fn = _send_via_resend(settings, to, subject, html, text, headers, reply_to)
    else:
        if not settings.smtp_user or not settings.smtp_password:
            log.warning("email.skipped", reason="SMTP credentials not configured", to=to)
            return False
        send_fn = _send_via_smtp(settings, to, subject, html, text, headers, reply_to)

    try:
        await send_fn
        log.info("email.sent", to=to, subject=subject, backend=backend)
        return True
    except httpx.HTTPStatusError as exc:
        log.error("email.failed", to=to, subject=subject, backend=backend,
                  status=exc.response.status_code, body=exc.response.text)
    except Exception as exc:
        log.error("email.failed", to=to, subject=subject, backend=backend, error=str(exc))
    return False


async def _send_with_fallback(
    settings, to: str, subject: str, html: str, text: str, headers: dict | None = None,
    reply_to: str | None = None,
) -> bool:
    if not settings.resend_api_key:
        log.warning("email.fallback.resend_skipped", reason="RESEND_API_KEY not configured", to=to)
    else:
        try:
            await _send_via_resend(settings, to, subject, html, text, headers, reply_to)
            log.info("email.sent", to=to, subject=subject, backend="resend")
            return True
        except httpx.HTTPStatusError as exc:
            log.warning("email.fallback.resend_failed", to=to,
                        status=exc.response.status_code, body=exc.response.text)
        except Exception as exc:
            log.warning("email.fallback.resend_failed", to=to, error=str(exc))

    if not settings.smtp_user or not settings.smtp_password:
        log.error("email.failed", to=to, subject=subject,
                  reason="Resend failed and SMTP credentials not configured")
        return False

    try:
        await _send_via_smtp(settings, to, subject, html, text, headers, reply_to)
        log.info("email.sent", to=to, subject=subject, backend="smtp")
        return True
    except Exception as exc:
        log.error("email.failed", to=to, subject=subject, backend="smtp", error=str(exc))
    return False


# ── Shared footer snippets ─────────────────────────────────────────────────────

DEFAULT_SITE_URL = "https://kida.litcode.com.ng"


def _site_url() -> str:
    """The Kida site, as every email link and footer spells it.

    One setting rather than the same literal in fifteen templates, so moving
    the domain is a config change and not a hunt through the markup. This is
    the plain website — ``_app_link`` is the separate value for a CTA that
    should open the app instead.
    """
    return (get_settings().site_url or DEFAULT_SITE_URL).rstrip("/")


def _site_host() -> str:
    """The same address without its scheme, for footers that print it as text."""
    return re.sub(r"^https?://", "", _site_url())


def _brand_footer(
    unsubscribe_email: str = "support@litcode.com.ng",
    unsubscribe_url: str | None = None,
) -> str:
    """Brand footer. Pass ``unsubscribe_url`` on marketing mail for a one-click
    link; without it the footer keeps the mailto, which is right for
    transactional mail nobody should be unsubscribing from."""
    year = datetime.now(timezone.utc).year
    unsubscribe_link = (
        f'<a href="{unsubscribe_url}"'
        f' style="color:#1FBF62;text-decoration:underline;font-size:11px;">Unsubscribe</a>'
        if unsubscribe_url
        else f'<a href="mailto:{unsubscribe_email}?subject=Unsubscribe"'
             f' style="color:#1FBF62;text-decoration:underline;font-size:11px;">Unsubscribe</a>'
    )
    return f"""
      <!-- BRAND FOOTER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px;border-radius:0 0 8px 8px;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="width:40px;vertical-align:middle;">
              <img src="{_escape_html(get_settings().email_logo_url, quote=True)}"
                   alt="Kida" width="36" height="36"
                   style="display:block;border-radius:4px;" />
            </td>
            <td style="padding-left:12px;vertical-align:middle;">
              <p style="margin:0;font-size:11px;font-weight:700;color:#fff;letter-spacing:0.1em;text-transform:uppercase;">KIDA</p>
              <p style="margin:2px 0 0 0;font-size:11px;color:#aaa;">Professional Music Production Samples</p>
            </td>
          </tr>
          <tr>
            <td colspan="2" style="padding-top:16px;border-top:1px solid #1f1f1f;margin-top:16px;">
              <p style="margin:12px 0 0 0;font-size:11px;color:#aaa;line-height:1.8;">
                Nigeria &middot; <a href="{_site_url()}" style="color:#1FBF62;text-decoration:none;">{_site_host()}</a><br>
                &copy; {year} Litcode. All rights reserved.<br>
                {unsubscribe_link}
              </p>
            </td>
          </tr>
        </table>
      </td></tr>"""


def _text_footer(unsubscribe_url: str | None = None) -> str:
    year = datetime.now(timezone.utc).year
    unsubscribe = (
        f"Unsubscribe: {unsubscribe_url}"
        if unsubscribe_url
        else "To unsubscribe, email support@litcode.com.ng with subject: Unsubscribe"
    )
    return (
        f"\n\n---\n"
        f"Kida | Professional Music Production Samples\n"
        f"Nigeria | {_site_host()}\n"
        f"© {year} Litcode. All rights reserved.\n"
        f"{unsubscribe}"
    )


# ── Templates ─────────────────────────────────────────────────────────────────

def verification_html(full_name: str, code: str, ttl_minutes: int) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">VERIFY EMAIL</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">ALMOST THERE.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Verify your</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">email.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; ACCOUNT SECURITY</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#333;">
          Use the code below to verify your email and finish setting up your Kida account.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 24px 0;">
          <tr><td align="center" style="background:#0a0a0a;padding:24px;border-radius:6px;">
            <p style="margin:0;font-size:40px;font-weight:800;letter-spacing:0.28em;color:#1FBF62;font-family:'Courier New',monospace;">{code}</p>
          </td></tr>
        </table>
        <p style="margin:0;font-size:13px;line-height:1.6;color:#777;">
          This code expires in {ttl_minutes} minutes. If you didn't create a Kida account, you can safely ignore this email.
        </p>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def verification_text(full_name: str, code: str, ttl_minutes: int) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Use the code below to verify your email and finish setting up your Kida account.\n\n"
        f"Verification code: {code}\n\n"
        f"This code expires in {ttl_minutes} minutes.\n"
        f"If you didn't create a Kida account, you can safely ignore this email."
        + _text_footer()
    )


def password_reset_html(full_name: str, code: str, ttl_minutes: int) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">PASSWORD RESET</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">FORGOT YOUR PASSWORD?</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Reset your</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">password.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; ACCOUNT SECURITY</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#333;">
          Use the code below to set a new password for your Kida account.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 24px 0;">
          <tr><td align="center" style="background:#0a0a0a;padding:24px;border-radius:6px;">
            <p style="margin:0;font-size:40px;font-weight:800;letter-spacing:0.28em;color:#1FBF62;font-family:'Courier New',monospace;">{code}</p>
          </td></tr>
        </table>
        <p style="margin:0;font-size:13px;line-height:1.6;color:#777;">
          This code expires in {ttl_minutes} minutes. If you didn't ask to reset your password, you can safely ignore this email &mdash; your password won't change.
        </p>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def password_reset_text(full_name: str, code: str, ttl_minutes: int) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Use the code below to set a new password for your Kida account.\n\n"
        f"Reset code: {code}\n\n"
        f"This code expires in {ttl_minutes} minutes.\n"
        f"If you didn't ask to reset your password, you can safely ignore this email "
        f"- your password won't change."
        + _text_footer()
    )


def password_changed_html(full_name: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">PASSWORD CHANGED</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">ALL SET.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Password</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">changed.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; ACCOUNT SECURITY</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 16px 0;font-size:15px;line-height:1.6;color:#333;">
          The password for your Kida account was just changed, and every device signed in to it has been signed out. Log in again with your new password.
        </p>
        <p style="margin:0;font-size:13px;line-height:1.6;color:#777;">
          If you didn't do this, reset your password straight away from the Kida sign-in screen and contact support@litcode.com.ng.
        </p>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def password_changed_text(full_name: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"The password for your Kida account was just changed, and every device "
        f"signed in to it has been signed out. Log in again with your new password.\n\n"
        f"If you didn't do this, reset your password straight away from the Kida "
        f"sign-in screen and contact support@litcode.com.ng."
        + _text_footer()
    )


def registration_html(full_name: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">WELCOME</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">YOU'RE IN.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Make your</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">sound.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; PREMIUM LOOPS &nbsp;&middot;&nbsp; DRONE PADS &nbsp;&middot;&nbsp; DRUM KITS</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 28px 0;font-size:15px;line-height:1.6;color:#333;">
          Your Kida account is ready. Browse premium loops, drone pads and drum kits built for serious producers. Buy what you need one at a time, or subscribe for more.
        </p>
        <a href="{_site_url()}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Browse Loops &rarr;
        </a>
      </td></tr>

      <!-- WHAT'S INSIDE -->
      <tr><td style="background:#f2ede4;padding:28px 32px;border-top:1px solid #ddd8ce;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="text-align:left;width:33%;">
              <p style="margin:0;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#888;">Premium</p>
              <p style="margin:4px 0 0 0;font-size:17px;font-weight:800;color:#0a0a0a;">Loops</p>
            </td>
            <td style="text-align:center;width:33%;">
              <p style="margin:0;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#888;">Ambient</p>
              <p style="margin:4px 0 0 0;font-size:17px;font-weight:800;color:#0a0a0a;">Drone Pads</p>
            </td>
            <td style="text-align:right;width:33%;">
              <p style="margin:0;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#888;">Full</p>
              <p style="margin:4px 0 0 0;font-size:17px;font-weight:800;color:#0a0a0a;">Drum Kits</p>
            </td>
          </tr>
        </table>
      </td></tr>

      <!-- SUBSCRIPTION -->
      <tr><td style="background:#f2ede4;padding:0 32px 32px 32px;">
        <table width="100%" cellpadding="0" cellspacing="0" style="background:#0a0a0a;border-radius:6px;">
          <tr><td style="padding:22px 24px;">
            <p style="margin:0 0 6px 0;color:#1FBF62;font-size:11px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">Kida Premium</p>
            <p style="margin:0;color:#fff;font-size:14px;line-height:1.6;">
              Subscribe for access to more loops, drone pads, drum kits and setlists.
            </p>
          </td></tr>
        </table>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def registration_text(full_name: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Your Kida account is ready.\n\n"
        f"Browse premium loops, drone pads and drum kits built for serious "
        f"musicians. Buy what you need one at a time, or subscribe for access "
        f"to more loops, drone pads, drum kits and setlists.\n\n"
        f"Get started: {_site_url()}"
        + _text_footer()
    )


def new_user_admin_html(
    full_name: str,
    email: str,
    provider: str,
    user_id: str,
    signed_up_at: datetime,
) -> str:
    """Internal signup notification — plain and information-dense on purpose.

    Goes to the team inbox, not a customer, so it skips the marketing hero and
    the unsubscribe footer the customer-facing templates carry.
    """
    when = signed_up_at.strftime("%b %d, %Y at %H:%M UTC")
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">NEW SIGNUP</td>
          </tr>
        </table>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:32px;">
        <p style="margin:0 0 24px 0;font-size:17px;font-weight:700;color:#0a0a0a;">
          {full_name} just created an account.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="font-size:14px;color:#333;">
          <tr>
            <td style="padding:8px 0;width:110px;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Name</td>
            <td style="padding:8px 0;">{full_name}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Email</td>
            <td style="padding:8px 0;"><a href="mailto:{email}" style="color:#1FBF62;text-decoration:none;">{email}</a></td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Signed up via</td>
            <td style="padding:8px 0;">{provider}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">When</td>
            <td style="padding:8px 0;">{when}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">User ID</td>
            <td style="padding:8px 0;font-family:monospace;font-size:12px;color:#666;">{user_id}</td>
          </tr>
        </table>
      </td></tr>

      <!-- FOOTER -->
      <tr><td style="background:#0a0a0a;padding:20px 32px;border-radius:0 0 8px 8px;">
        <p style="margin:0;font-size:11px;color:#aaa;">
          Automated notification from the Kida API. Not a customer email.
        </p>
      </td></tr>

    </table>
  </td></tr>
</table>
</body>
</html>"""


def new_user_admin_text(
    full_name: str,
    email: str,
    provider: str,
    user_id: str,
    signed_up_at: datetime,
) -> str:
    when = signed_up_at.strftime("%b %d, %Y at %H:%M UTC")
    return (
        f"{full_name} just created a Kida account.\n\n"
        f"Name:          {full_name}\n"
        f"Email:         {email}\n"
        f"Signed up via: {provider}\n"
        f"When:          {when}\n"
        f"User ID:       {user_id}\n\n"
        f"---\n"
        f"Automated notification from the Kida API. Not a customer email."
    )


def account_deleted_html(full_name: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">GOODBYE</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">ACCOUNT DELETED.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Until</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">next time.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; PREMIUM LOOPS &nbsp;&middot;&nbsp; DRONE PADS &nbsp;&middot;&nbsp; DRUM KITS</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 28px 0;font-size:15px;line-height:1.6;color:#333;">
          Your Kida account has been permanently deleted. All your data has been removed from our systems.
          We're sorry to see you go. If you ever want to come back, you're always welcome.
        </p>
        <a href="{_site_url()}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Come Back &rarr;
        </a>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def account_deleted_text(full_name: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Your Kida account has been permanently deleted. "
        f"All your data has been removed from our systems.\n\n"
        f"We're sorry to see you go. If you ever want to come back: {_site_url()}"
        + _text_footer()
    )


def account_deleted_admin_html(
    full_name: str,
    email: str,
    provider: str,
    user_id: str,
    joined_at: datetime | None,
    deleted_at: datetime,
    actor: str = "user",
) -> str:
    """Internal account-deletion notification — the counterpart to new_user_admin_html.

    The account is already gone by the time this is built, so every value is
    passed in rather than looked up. ``actor`` distinguishes a self-deletion from
    an admin removal.
    """
    when = deleted_at.strftime("%b %d, %Y at %H:%M UTC")
    joined = joined_at.strftime("%b %d, %Y") if joined_at else "unknown"
    headline = (
        f"{full_name} was deleted by an admin."
        if actor == "admin"
        else f"{full_name} deleted their account."
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">ACCOUNT DELETED</td>
          </tr>
        </table>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:32px;">
        <p style="margin:0 0 24px 0;font-size:17px;font-weight:700;color:#0a0a0a;">
          {headline}
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="font-size:14px;color:#333;">
          <tr>
            <td style="padding:8px 0;width:110px;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Name</td>
            <td style="padding:8px 0;">{full_name}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Email</td>
            <td style="padding:8px 0;">{email}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Signed up via</td>
            <td style="padding:8px 0;">{provider}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Joined</td>
            <td style="padding:8px 0;">{joined}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Deleted</td>
            <td style="padding:8px 0;">{when}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Deleted by</td>
            <td style="padding:8px 0;">{actor}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">User ID</td>
            <td style="padding:8px 0;font-family:monospace;font-size:12px;color:#666;">{user_id}</td>
          </tr>
        </table>
        <p style="margin:24px 0 0 0;font-size:13px;line-height:1.6;color:#666;">
          The account and all its data have been removed. This record is the only
          trace left. The user row no longer exists.
        </p>
      </td></tr>

      <!-- FOOTER -->
      <tr><td style="background:#0a0a0a;padding:20px 32px;border-radius:0 0 8px 8px;">
        <p style="margin:0;font-size:11px;color:#aaa;">
          Automated notification from the Kida API. Not a customer email.
        </p>
      </td></tr>

    </table>
  </td></tr>
</table>
</body>
</html>"""


def account_deleted_admin_text(
    full_name: str,
    email: str,
    provider: str,
    user_id: str,
    joined_at: datetime | None,
    deleted_at: datetime,
    actor: str = "user",
) -> str:
    when = deleted_at.strftime("%b %d, %Y at %H:%M UTC")
    joined = joined_at.strftime("%b %d, %Y") if joined_at else "unknown"
    headline = (
        f"{full_name}'s Kida account was deleted by an admin."
        if actor == "admin"
        else f"{full_name} deleted their Kida account."
    )
    return (
        f"{headline}\n\n"
        f"Name:          {full_name}\n"
        f"Email:         {email}\n"
        f"Signed up via: {provider}\n"
        f"Joined:        {joined}\n"
        f"Deleted:       {when}\n"
        f"Deleted by:    {actor}\n"
        f"User ID:       {user_id}\n\n"
        f"The account and all its data have been removed. This record is the only\n"
        f"trace left. The user row no longer exists.\n\n"
        f"---\n"
        f"Automated notification from the Kida API. Not a customer email."
    )


def loop_request_admin_html(
    request_type: str,
    artist_name: str,
    song_title: str,
    reference_link: str | None,
    notes: str | None,
    requester_name: str,
    requester_email: str,
    request_id: str,
    requested_at: datetime,
) -> str:
    """Internal loop/stems request notification, in the same shell as the other
    team-inbox templates.

    Every value here is typed by a user, so all of it is escaped before it lands
    in the markup — ``notes`` especially, which is 2,000 characters of free text.
    """
    from html import escape

    when = requested_at.strftime("%b %d, %Y at %H:%M UTC")
    kind = "STEMS" if request_type == "stems" else "LOOP"
    artist = escape(artist_name)
    song = escape(song_title)
    name = escape(requester_name)
    email = escape(requester_email)

    if reference_link:
        link = escape(reference_link)
        reference_row = f"""
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Reference</td>
            <td style="padding:8px 0;word-break:break-all;"><a href="{escape(reference_link, quote=True)}" style="color:#1FBF62;text-decoration:none;">{link}</a></td>
          </tr>"""
    else:
        reference_row = """
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Reference</td>
            <td style="padding:8px 0;color:#888;">none provided</td>
          </tr>"""

    if notes:
        notes_block = (
            '<p style="margin:24px 0 0 0;font-size:11px;letter-spacing:0.1em;'
            'text-transform:uppercase;color:#888;">Notes</p>'
            '<p style="margin:8px 0 0 0;font-size:14px;line-height:1.6;color:#333;'
            'white-space:pre-wrap;">'
            f'{escape(notes).replace(chr(10), "<br>")}'
            "</p>"
        )
    else:
        notes_block = ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">{kind} REQUEST</td>
          </tr>
        </table>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:32px;">
        <p style="margin:0 0 24px 0;font-size:17px;font-weight:700;color:#0a0a0a;">
          {name} requested {"stems" if request_type == "stems" else "a loop"} for &ldquo;{song}&rdquo;.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="font-size:14px;color:#333;">
          <tr>
            <td style="padding:8px 0;width:110px;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Type</td>
            <td style="padding:8px 0;">{escape(request_type)}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Artist</td>
            <td style="padding:8px 0;">{artist}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Song</td>
            <td style="padding:8px 0;">{song}</td>
          </tr>{reference_row}
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Requested by</td>
            <td style="padding:8px 0;"><a href="mailto:{escape(requester_email, quote=True)}" style="color:#1FBF62;text-decoration:none;">{email}</a></td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">When</td>
            <td style="padding:8px 0;">{when}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Request ID</td>
            <td style="padding:8px 0;font-family:monospace;font-size:12px;color:#666;">{request_id}</td>
          </tr>
        </table>
        {notes_block}
      </td></tr>

      <!-- FOOTER -->
      <tr><td style="background:#0a0a0a;padding:20px 32px;border-radius:0 0 8px 8px;">
        <p style="margin:0;font-size:11px;color:#aaa;">
          Automated notification from the Kida API. Not a customer email.
        </p>
      </td></tr>

    </table>
  </td></tr>
</table>
</body>
</html>"""


def loop_request_admin_text(
    request_type: str,
    artist_name: str,
    song_title: str,
    reference_link: str | None,
    notes: str | None,
    requester_name: str,
    requester_email: str,
    request_id: str,
    requested_at: datetime,
) -> str:
    when = requested_at.strftime("%b %d, %Y at %H:%M UTC")
    what = "stems" if request_type == "stems" else "a loop"
    body = (
        f'{requester_name} requested {what} for "{song_title}".\n\n'
        f"Type:          {request_type}\n"
        f"Artist:        {artist_name}\n"
        f"Song:          {song_title}\n"
        f"Reference:     {reference_link or 'none provided'}\n"
        f"Requested by:  {requester_name} <{requester_email}>\n"
        f"When:          {when}\n"
        f"Request ID:    {request_id}\n"
    )
    if notes:
        body += f"\nNotes:\n{notes}\n"
    return (
        body
        + "\n---\n"
        + "Automated notification from the Kida API. Not a customer email."
    )


def contact_admin_html(
    name: str,
    email: str,
    subject: str | None,
    message: str,
    received_at: datetime,
) -> str:
    """Contact form message for the team inbox, in the same shell as the other
    team-inbox templates. Every value is typed by a stranger, so all of it is
    escaped before it lands in the markup."""
    from html import escape

    when = received_at.strftime("%b %d, %Y at %H:%M UTC")
    sender = escape(name)
    address = escape(email)
    topic = escape(subject) if subject else '<span style="color:#888;">none given</span>'
    body = escape(message).replace(chr(10), "<br>")

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">CONTACT FORM</td>
          </tr>
        </table>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:32px;">
        <p style="margin:0 0 24px 0;font-size:17px;font-weight:700;color:#0a0a0a;">
          {sender} sent a message.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="font-size:14px;color:#333;">
          <tr>
            <td style="padding:8px 0;width:110px;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">From</td>
            <td style="padding:8px 0;"><a href="mailto:{escape(email, quote=True)}" style="color:#1FBF62;text-decoration:none;">{address}</a></td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">Subject</td>
            <td style="padding:8px 0;">{topic}</td>
          </tr>
          <tr>
            <td style="padding:8px 0;color:#888;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;">When</td>
            <td style="padding:8px 0;">{when}</td>
          </tr>
        </table>
        <p style="margin:24px 0 0 0;font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#888;">Message</p>
        <p style="margin:8px 0 0 0;font-size:14px;line-height:1.6;color:#333;white-space:pre-wrap;">{body}</p>
      </td></tr>

      <!-- FOOTER -->
      <tr><td style="background:#0a0a0a;padding:20px 32px;border-radius:0 0 8px 8px;">
        <p style="margin:0;font-size:11px;color:#aaa;">
          Sent from the Kida contact form. Reply to this email to answer the sender.
        </p>
      </td></tr>

    </table>
  </td></tr>
</table>
</body>
</html>"""


def contact_admin_text(
    name: str,
    email: str,
    subject: str | None,
    message: str,
    received_at: datetime,
) -> str:
    when = received_at.strftime("%b %d, %Y at %H:%M UTC")
    return (
        f"{name} sent a message.\n\n"
        f"From:     {name} <{email}>\n"
        f"Subject:  {subject or 'none given'}\n"
        f"When:     {when}\n\n"
        f"Message:\n{message}\n"
        "\n---\n"
        "Sent from the Kida contact form. Reply to this email to answer the sender."
    )


# Copy for each status the requester is told about. "new" is deliberately
# absent: moving a request back to new is an internal correction, not news the
# person who asked is waiting on.
_LOOP_REQUEST_STATUS_COPY = {
    "in_progress": {
        "tag": "REQUEST UPDATE",
        "hero_top": "We're on",
        "hero_accent": "your request.",
        "subject": "We're working on your {what} request",
        "lead": "Good news. We've started work on the {what} you asked for.",
        "body": (
            "We'll email you again as soon as it lands in Kida. No need to "
            "request it a second time."
        ),
        "cta": None,
    },
    "fulfilled": {
        "tag": "REQUEST READY",
        "hero_top": "Your request",
        "hero_accent": "is ready.",
        "subject": "Your {what} request is ready",
        "lead": "The {what} you asked for is now in Kida.",
        "body": "Open the app and search for it to hear what we made.",
        "cta": "Open Kida",
    },
    "declined": {
        "tag": "REQUEST UPDATE",
        "hero_top": "We can't make",
        "hero_accent": "this one.",
        "subject": "About your {what} request",
        "lead": "We've had a look, and this is not one we're able to produce.",
        "body": (
            "It happens for all sorts of reasons, and it says nothing about the "
            "track you picked. Send us another one whenever you like, and we read "
            "every request that comes in."
        ),
        "cta": None,
    },
}


def _status_copy(status: str, loop_id: str | None) -> dict:
    """The copy for a status, adjusted when the email can link straight to the loop."""
    copy = _LOOP_REQUEST_STATUS_COPY[status]
    if status == "fulfilled" and loop_id:
        copy = {
            **copy,
            "body": "Tap below to open it in Kida and hear what we made.",
            "cta": "Open the loop",
        }
    return copy


def _app_link() -> str:
    """Where a CTA sends someone who should end up in the app.

    A Universal Link (iOS) / App Link (Android): an https:// URL the OS hands
    to the app when it is installed and the browser opens as an ordinary page
    when it is not, so the button works either way. Configured rather than
    hardcoded, because a path only becomes an app link once the domain serves
    apple-app-site-association and assetlinks.json for it — that is a deploy
    detail, not a template one.
    """
    return get_settings().app_deep_link_url or _site_url()


def _loop_app_link(loop_id: str | None) -> str:
    """The app link for one loop: ``<app link>/loops/<id>``, or the bare app
    link when there is no loop to point at.

    Still an https:// URL, so with the app installed the OS opens the loop's
    detail page directly (Universal Link / App Link), and without it the
    browser lands on the same path on the site, which can hand off to the
    desktop app or offer the download.
    """
    base = _app_link()
    if not loop_id:
        return base
    from urllib.parse import quote

    return f"{base.rstrip('/')}/loops/{quote(str(loop_id), safe='')}"


def loop_request_status_html(
    full_name: str,
    status: str,
    request_type: str,
    artist_name: str,
    song_title: str,
    admin_response: str | None = None,
    loop_id: str | None = None,
) -> str:
    """Tell the requester their loop or stems request moved.

    ``admin_response`` replaces the canned closing line when an admin wrote
    one — it exists for what the stock copy cannot say, so leaving both in
    would have the mail answer the same question twice.

    ``loop_id`` is the loop an admin attached when fulfilling it: the button
    then opens that loop rather than the app's home screen, and the stock
    closing line stops telling the reader to go and search for it.

    Raises KeyError for a status nobody is emailed about, so a caller that
    forgets to filter fails loudly rather than sending a blank notice.
    """
    from html import escape

    copy = _status_copy(status, loop_id)
    what = "stems" if request_type == "stems" else "loop"
    year = datetime.now(timezone.utc).year
    name = escape(full_name)
    artist = escape(artist_name)
    song = escape(song_title)

    # The admin's own words when there are any, escaped and with their line
    # breaks kept — it is staff prose, not markup.
    closing = (
        escape(admin_response).replace(chr(10), "<br>")
        if admin_response
        else copy["body"]
    )

    cta = ""
    if copy["cta"]:
        cta = (
            f'<a href="{escape(_loop_app_link(loop_id), quote=True)}" '
            'style="display:inline-block;margin-top:4px;padding:14px 28px;'
            'background:#0a0a0a;color:#fff;font-size:14px;font-weight:700;'
            'text-decoration:none;border-radius:4px;letter-spacing:0.02em;">'
            f"{copy['cta']} &rarr;</a>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">{copy["tag"]}</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;font-size:40px;font-weight:800;line-height:1.08;color:#fff;letter-spacing:-0.02em;">{copy["hero_top"]}</p>
        <p style="margin:0;font-size:40px;font-weight:800;line-height:1.08;color:#1FBF62;letter-spacing:-0.02em;">{copy["hero_accent"]}</p>
        <p style="margin:16px 0 0 0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; KIDA &nbsp;&middot;&nbsp; {what.upper()} REQUEST</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 32px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {name},</p>
        <p style="margin:0 0 20px 0;font-size:15px;line-height:1.6;color:#333;">
          {copy["lead"].format(what=what)}
        </p>

        <!-- THE REQUEST -->
        <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 24px 0;border-left:3px solid #1FBF62;">
          <tr><td style="padding:2px 0 2px 14px;">
            <p style="margin:0;font-size:17px;font-weight:700;color:#0a0a0a;">{song}</p>
            <p style="margin:2px 0 0 0;font-size:14px;color:#666;">{artist}</p>
          </td></tr>
        </table>

        <p style="margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#333;">
          {closing}
        </p>
        {cta}
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def loop_request_status_text(
    full_name: str,
    status: str,
    request_type: str,
    artist_name: str,
    song_title: str,
    admin_response: str | None = None,
    loop_id: str | None = None,
) -> str:
    copy = _status_copy(status, loop_id)
    what = "stems" if request_type == "stems" else "loop"
    body = (
        f"Hi {full_name},\n\n"
        f"{copy['lead'].format(what=what)}\n\n"
        f"  {song_title}\n"
        f"  {artist_name}\n\n"
        f"{admin_response or copy['body']}\n"
    )
    if copy["cta"]:
        body += f"\n{copy['cta']}: {_loop_app_link(loop_id)}\n"
    return body + _text_footer()


def loop_request_status_subject(status: str, request_type: str) -> str:
    """The subject line for a status notice, so the task does not re-derive it."""
    what = "stems" if request_type == "stems" else "loop"
    return _LOOP_REQUEST_STATUS_COPY[status]["subject"].format(what=what)


def purchase_html(full_name: str, product_title: str, product_type: str, amount: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">PURCHASE</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">CONFIRMED.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Your sound</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">is ready.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{datetime.now(timezone.utc).year} &nbsp;&middot;&nbsp; PREMIUM LOOPS &nbsp;&middot;&nbsp; DRONE PADS &nbsp;&middot;&nbsp; DRUM KITS</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 20px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 28px 0;">
          <tr style="background:#e8e3d9;">
            <td style="padding:12px 16px;font-size:12px;font-weight:700;color:#555;text-transform:uppercase;letter-spacing:0.08em;width:40%;">Item</td>
            <td style="padding:12px 16px;font-size:14px;color:#0a0a0a;font-weight:600;">{product_title}</td>
          </tr>
          <tr>
            <td style="padding:12px 16px;font-size:12px;font-weight:700;color:#555;text-transform:uppercase;letter-spacing:0.08em;">Type</td>
            <td style="padding:12px 16px;font-size:14px;color:#0a0a0a;">{product_type}</td>
          </tr>
          <tr style="background:#e8e3d9;">
            <td style="padding:12px 16px;font-size:12px;font-weight:700;color:#555;text-transform:uppercase;letter-spacing:0.08em;">Amount Paid</td>
            <td style="padding:12px 16px;font-size:14px;color:#0a0a0a;font-weight:700;">&#8358;{amount}</td>
          </tr>
        </table>
        <p style="margin:0 0 28px 0;font-size:15px;line-height:1.6;color:#333;">
          Your purchase is available in your library immediately.
        </p>
        <a href="{_site_url()}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Go to Library &rarr;
        </a>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def purchase_text(full_name: str, product_title: str, product_type: str, amount: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Purchase confirmed!\n\n"
        f"Item: {product_title}\n"
        f"Type: {product_type}\n"
        f"Amount Paid: ₦{amount}\n\n"
        f"Your purchase is available in your library immediately.\n"
        f"Go to Library: {_site_url()}"
        + _text_footer()
    )


def newsletter_subscribe_html(email: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">NEWSLETTER</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">YOU'RE SUBSCRIBED.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Stay in</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">the loop.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; NEWS &nbsp;&middot;&nbsp; DROPS &nbsp;&middot;&nbsp; UPDATES</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 28px 0;font-size:15px;line-height:1.6;color:#333;">
          <strong>{email}</strong> is now subscribed to Kida news and marketing emails.
          You'll be the first to hear about new loops, drone pads, drum kits, and exclusive drops.
        </p>
        <a href="{_site_url()}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Browse Loops &rarr;
        </a>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def newsletter_subscribe_text(email: str) -> str:
    return (
        f"You're subscribed!\n\n"
        f"{email} is now subscribed to Kida news and marketing emails.\n"
        f"You'll be the first to hear about new loops, drone pads, drum kits, "
        f"and exclusive drops.\n\n"
        f"Browse: {_site_url()}"
        + _text_footer()
    )


def _other_builds_html(other_links: list[tuple[str, str]] | None) -> str:
    """'Also available for' links to an app's other desktop builds."""
    if not other_links:
        return ""
    items = " &nbsp;&middot;&nbsp; ".join(
        f'<a href="{_escape_html(link, quote=True)}" style="color:#0a0a0a;font-weight:700;'
        f'text-decoration:underline;">{_escape_html(label)}</a>'
        for label, link in other_links
    )
    return f"""
        <p style="margin:24px 0 0 0;font-size:14px;line-height:1.6;color:#333;">
          Also available for: {items}
        </p>"""


def app_download_html(
    os_label: str, link: str, expires_at: datetime, app_name: str = "Kida",
    other_links: list[tuple[str, str]] | None = None,
) -> str:
    """``other_links`` are (OS label, link) pairs for the app's other desktop
    builds, which the same link covers."""
    app_name = _escape_html(app_name)
    expires = expires_at.strftime("%b %d, %Y")
    others = _other_builds_html(other_links)
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px;border-radius:8px 8px 0 0;color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA &nbsp;&middot;&nbsp; DESKTOP APP</td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:8px 32px 32px 32px;">
        <p style="margin:0;font-size:40px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Download for</p>
        <p style="margin:0;font-size:40px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">{os_label}.</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#333;">
          Here's your download link for <strong>{app_name}</strong> on <strong>{os_label}</strong>.
          This link expires on <strong>{expires}</strong>.
        </p>
        <a href="{link}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Download {app_name} &rarr;
        </a>{others}
        <p style="margin:24px 0 0 0;font-size:12px;line-height:1.6;color:#777;">
          If the button doesn't work, paste this link into your browser:<br>{link}
        </p>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def app_download_text(
    os_label: str, link: str, expires_at: datetime, app_name: str = "Kida",
    other_links: list[tuple[str, str]] | None = None,
) -> str:
    expires = expires_at.strftime("%b %d, %Y")
    others = "".join(f"{label}: {other}\n" for label, other in (other_links or []))
    if others:
        others = f"Also available for:\n{others}\n"
    return (
        f"Download {app_name} for {os_label}\n\n"
        f"Here's your download link for {app_name}:\n{link}\n\n"
        f"{others}"
        f"This link expires on {expires}."
        + _text_footer()
    )


def newsletter_unsubscribe_html(email: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">NEWSLETTER</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">UNSUBSCRIBED.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">We'll miss</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">you.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; NEWS &nbsp;&middot;&nbsp; DROPS &nbsp;&middot;&nbsp; UPDATES</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 28px 0;font-size:15px;line-height:1.6;color:#333;">
          <strong>{email}</strong> has been removed from Kida's mailing list.
          You won't receive any more marketing emails from us. Changed your mind?
        </p>
        <a href="{_site_url()}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Resubscribe &rarr;
        </a>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def newsletter_unsubscribe_text(email: str) -> str:
    return (
        f"You've been unsubscribed.\n\n"
        f"{email} has been removed from Kida's mailing list.\n"
        f"You won't receive any more marketing emails from us.\n\n"
        f"Changed your mind? Resubscribe at: {_site_url()}"
        + _text_footer()
    )


def content_digest_html(sections, total: int, unsubscribe_url: str | None = None) -> str:
    """The daily roundup: everything that went live, grouped by type.

    ``sections`` is a list of (content_type, label, items) where each item has
    ``title`` and an optional ``subtitle``. ``unsubscribe_url`` is signed for
    one recipient, so this is rendered per address rather than once per send.
    """
    blocks = []
    for _key, label, items in sections:
        rows = "".join(
            f"""
            <tr><td style="padding:6px 0;border-bottom:1px solid #eee;">
              <p style="margin:0;font-size:15px;font-weight:700;color:#0a0a0a;">{item.title}</p>
              {f'<p style="margin:2px 0 0 0;font-size:12px;color:#777;">{item.subtitle}</p>' if item.subtitle else ''}
            </td></tr>"""
            for item in items
        )
        blocks.append(f"""
          <tr><td style="padding:20px 0 6px 0;">
            <p style="margin:0;font-size:11px;font-weight:800;letter-spacing:0.14em;text-transform:uppercase;color:#1FBF62;">{label}</p>
          </td></tr>
          <tr><td><table width="100%" cellpadding="0" cellspacing="0">{rows}</table></td></tr>""")

    headline = "1 new drop on Kida" if total == 1 else f"{total} new drops on Kida"

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#fff;border-radius:8px;">
      <tr><td style="padding:32px 32px 8px 32px;">
        <p style="margin:0 0 6px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">FRESH DROPS</p>
        <h1 style="margin:0;font-size:24px;color:#0a0a0a;">{headline}</h1>
        <p style="margin:10px 0 0 0;font-size:14px;color:#555;line-height:1.6;">
          Here is everything that went live since the last roundup.
        </p>
      </td></tr>
      <tr><td style="padding:0 32px;"><table width="100%" cellpadding="0" cellspacing="0">{''.join(blocks)}</table></td></tr>
      <tr><td style="padding:0 32px 32px 32px;"></td></tr>
      {_brand_footer(unsubscribe_url=unsubscribe_url)}
    </table>
  </td></tr>
</table>
</body>
</html>"""


def content_digest_text(sections, total: int, unsubscribe_url: str | None = None) -> str:
    headline = "1 new drop on Kida" if total == 1 else f"{total} new drops on Kida"
    lines = [headline, "", "Everything that went live since the last roundup:", ""]
    for _key, label, items in sections:
        lines.append(f"{label.upper()}")
        for item in items:
            suffix = f" ({item.subtitle})" if item.subtitle else ""
            lines.append(f"  - {item.title}{suffix}")
        lines.append("")
    return "\n".join(lines).rstrip() + _text_footer(unsubscribe_url)


def account_suspended_html(full_name: str, reason: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">ACCOUNT</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#e53e3e;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">SUSPENDED.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">Your account</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#e53e3e;letter-spacing:-0.02em;">is suspended.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; KIDA &nbsp;&middot;&nbsp; ACCOUNT NOTICE</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 16px 0;font-size:15px;line-height:1.6;color:#333;">
          Your Kida account has been suspended by our team. You will not be able to log in or access any content until the suspension is lifted.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 28px 0;">
          <tr><td style="background:#fff0f0;border-left:3px solid #e53e3e;padding:14px 16px;border-radius:0 4px 4px 0;">
            <p style="margin:0 0 4px 0;font-size:11px;font-weight:700;color:#e53e3e;letter-spacing:0.1em;text-transform:uppercase;">REASON</p>
            <p style="margin:0;font-size:14px;color:#0a0a0a;">{reason}</p>
          </td></tr>
        </table>
        <a href="mailto:support@litcode.com.ng"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Contact Support &rarr;
        </a>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def account_suspended_text(full_name: str, reason: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Your Kida account has been suspended by our team.\n\n"
        f"Reason: {reason}\n\n"
        f"You will not be able to log in or access any content until the suspension is lifted.\n"
        f"If you believe this is a mistake, please contact us at support@litcode.com.ng."
        + _text_footer()
    )


def account_unsuspended_html(full_name: str) -> str:
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">ACCOUNT</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 8px 32px;">
        <p style="margin:0 0 16px 0;color:#1FBF62;font-size:12px;font-weight:800;letter-spacing:0.15em;text-transform:uppercase;">RESTORED.</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#fff;letter-spacing:-0.02em;">You're back</p>
        <p style="margin:0;font-size:52px;font-weight:800;line-height:1.05;color:#1FBF62;letter-spacing:-0.02em;">in.</p>
      </td></tr>

      <!-- META STRIP -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; KIDA &nbsp;&middot;&nbsp; ACCOUNT NOTICE</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 28px 32px;">
        <p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">Hi {full_name},</p>
        <p style="margin:0 0 28px 0;font-size:15px;line-height:1.6;color:#333;">
          Your Kida account has been reinstated. You can now log in and access all your content again.
          Welcome back. We're glad to have you.
        </p>
        <a href="{_site_url()}"
           style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;
                  font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;
                  letter-spacing:0.02em;">
          Go to Kida &rarr;
        </a>
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def account_unsuspended_text(full_name: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"Your Kida account has been reinstated.\n\n"
        f"You can now log in and access all your content again.\n"
        f"Welcome back: {_site_url()}"
        + _text_footer()
    )


def _broadcast_paragraphs(body: str) -> str:
    """Render an admin-authored plain-text body as HTML paragraphs.

    The body is escaped — it is operator input, but it lands in a lot of
    inboxes, so a stray "<" should not be able to break the markup.
    """
    from html import escape

    blocks = [b.strip() for b in body.split("\n\n") if b.strip()]
    return "".join(
        '<p style="margin:0 0 16px 0;font-size:15px;line-height:1.6;color:#333;">'
        f'{escape(block).replace(chr(10), "<br>")}'
        "</p>"
        for block in blocks
    )


_BROADCAST_FONTS = {
    "sans": "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif",
    "serif": "Georgia,'Times New Roman',Times,serif",
    "mono": "'SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace",
}


def _normalize_broadcast_images(
    images: list[dict] | None,
    image_url: str | None,
) -> list[dict]:
    if images:
        normalized = []
        for idx, item in enumerate(images):
            d = item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
            d["_idx"] = idx
            normalized.append(d)
        normalized.sort(key=lambda x: (int(x.get("position", 0)), x["_idx"]))
        return normalized
    if image_url:
        return [{"url": image_url, "placement": "top", "layout": "full", "position": 0, "_idx": 0}]
    return []


def _render_single_image(img: dict, default_alt: str, width: int, dark: bool = False) -> str:
    from html import escape

    src = escape(str(img["url"]), quote=True)
    alt = escape(str(img.get("alt") or default_alt), quote=True)
    tag = (
        f'<img src="{src}" alt="{alt}" width="{width}" '
        f'style="display:block;width:100%;max-width:{width}px;height:auto;'
        'border-radius:6px;border:0;" />'
    )
    link_url = img.get("link_url")
    if link_url:
        tag = (
            f'<a href="{escape(str(link_url), quote=True)}" target="_blank" '
            f'rel="noopener noreferrer" style="display:block;text-decoration:none;">{tag}</a>'
        )
    caption = img.get("caption")
    if caption:
        caption_color = "#aaa" if dark else "#666"
        tag += (
            f'<p style="margin:6px 0 0 0;font-size:12px;line-height:1.4;color:{caption_color};">'
            f"{escape(str(caption))}</p>"
        )
    return tag


def _render_image_group(imgs: list[dict], default_alt: str, dark: bool = False) -> str:
    """Render an ordered list of images, pairing adjacent ``grid`` items into 2-column rows."""
    if not imgs:
        return ""
    out: list[str] = []
    i = 0
    while i < len(imgs):
        cur = imgs[i]
        if cur.get("layout") == "grid" and i + 1 < len(imgs) and imgs[i + 1].get("layout") == "grid":
            left = _render_single_image(cur, default_alt, width=222, dark=dark)
            right = _render_single_image(imgs[i + 1], default_alt, width=222, dark=dark)
            out.append(
                '<table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 20px 0;">'
                "<tr>"
                f'<td width="49%" valign="top" style="padding-right:6px;">{left}</td>'
                f'<td width="49%" valign="top" style="padding-left:6px;">{right}</td>'
                "</tr></table>"
            )
            i += 2
        else:
            rendered = _render_single_image(cur, default_alt, width=456, dark=dark)
            out.append(f'<div style="margin:0 0 20px 0;">{rendered}</div>')
            i += 1
    return "".join(out)


def _inject_after_paragraphs_html(
    sanitized_html: str,
    after_map: dict[int, list[dict]],
    default_alt: str,
) -> tuple[str, list[dict]]:
    """Insert ``after_paragraph`` image groups after the Nth closing ``</p>`` tag."""
    if not after_map:
        return sanitized_html, []

    import re

    pieces = re.split(r"(</p>)", sanitized_html, flags=re.IGNORECASE)
    paragraph_num = 0
    inserted: set[int] = set()
    rebuilt: list[str] = []
    for piece in pieces:
        rebuilt.append(piece)
        if piece.lower() == "</p>":
            paragraph_num += 1
            if paragraph_num in after_map:
                rebuilt.append(_render_image_group(after_map[paragraph_num], default_alt))
                inserted.add(paragraph_num)

    overflow: list[dict] = []
    for num in sorted(after_map):
        if num not in inserted:
            overflow.extend(after_map[num])
    return "".join(rebuilt), overflow


def _render_plain_body_with_images(
    body: str,
    after_map: dict[int, list[dict]],
    default_alt: str,
    *,
    text_color: str = "#333333",
    font_size: int = 15,
    text_align: str = "left",
) -> tuple[str, list[dict]]:
    from html import escape

    blocks = [b.strip() for b in body.split("\n\n") if b.strip()]
    out: list[str] = []
    inserted: set[int] = set()
    for idx, block in enumerate(blocks, start=1):
        out.append(
            f'<p style="margin:0 0 16px 0;font-size:{font_size}px;line-height:1.6;'
            f'color:{text_color};text-align:{text_align};">'
            f'{escape(block).replace(chr(10), "<br>")}'
            "</p>"
        )
        if idx in after_map:
            out.append(_render_image_group(after_map[idx], default_alt))
            inserted.add(idx)

    overflow: list[dict] = []
    for num in sorted(after_map):
        if num not in inserted:
            overflow.extend(after_map[num])
    return "".join(out), overflow


def _render_broadcast_footer(
    tpl: dict,
    *,
    unsubscribe_url: str | None = None,
    radius: int = 8,
) -> str:
    from html import escape

    year = datetime.now(timezone.utc).year
    accent = tpl["accent_color"]
    unsub_href = (
        escape(unsubscribe_url, quote=True)
        if unsubscribe_url
        else "mailto:support@litcode.com.ng?subject=Unsubscribe"
    )
    unsub_link = (
        f'<a href="{unsub_href}" '
        f'style="color:{accent};text-decoration:underline;font-size:11px;">Unsubscribe</a>'
    )

    if not tpl["show_footer"]:
        # Always keep a subtle unsubscribe line so marketing mail stays compliant.
        return (
            f'<tr><td align="center" style="padding:16px 24px 8px 24px;">'
            f'<p style="margin:0;font-size:11px;color:#666;">'
            f'Don&rsquo;t want these emails? {unsub_link}</p>'
            "</td></tr>"
        )

    bg = tpl["footer_bg_color"]
    fg = tpl["footer_text_color"]
    brand = escape(tpl["brand_name"])
    tagline = escape(tpl["footer_tagline"] or "Professional Music Production Samples")
    note_html = ""
    if tpl.get("footer_note"):
        note_html = (
            f'<p style="margin:0 0 12px 0;font-size:12px;line-height:1.6;color:{fg};">'
            f'{escape(tpl["footer_note"]).replace(chr(10), "<br>")}</p>'
        )

    return f"""
      <!-- BRAND FOOTER -->
      <tr><td style="background:{bg};padding:24px 32px;border-radius:0 0 {radius}px {radius}px;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="width:40px;vertical-align:middle;">
              <img src="{_escape_html(get_settings().email_logo_url, quote=True)}"
                   alt="{brand}" width="36" height="36"
                   style="display:block;border-radius:4px;" />
            </td>
            <td style="padding-left:12px;vertical-align:middle;">
              <p style="margin:0;font-size:11px;font-weight:700;color:#fff;letter-spacing:0.1em;text-transform:uppercase;">{brand}</p>
              <p style="margin:2px 0 0 0;font-size:11px;color:{fg};">{tagline}</p>
            </td>
          </tr>
          <tr>
            <td colspan="2" style="padding-top:16px;border-top:1px solid #1f1f1f;margin-top:16px;">
              {note_html}
              <p style="margin:12px 0 0 0;font-size:11px;color:{fg};line-height:1.8;">
                Nigeria &middot; <a href="{_site_url()}" style="color:{accent};text-decoration:none;">{_site_host()}</a><br>
                &copy; {year} Litcode. All rights reserved.<br>
                {unsub_link}
              </p>
            </td>
          </tr>
        </table>
      </td></tr>"""


def _resolve_template_config(template: dict | None) -> dict:
    from app.schemas.broadcast import BroadcastTemplateConfig

    if isinstance(template, BroadcastTemplateConfig):
        return template.model_dump(mode="json")
    merged = BroadcastTemplateConfig.model_validate(template or {})
    return merged.model_dump(mode="json")


def broadcast_html(
    subject: str,
    body: str,
    heading: str | None = None,
    cta_label: str | None = None,
    cta_url: str | None = None,
    image_url: str | None = None,
    body_html: str | None = None,
    images: list[dict] | None = None,
    font_family: str = "sans",
    template: dict | None = None,
    custom_html: str | None = None,
    unsubscribe_url: str | None = None,
) -> str:
    """An admin-authored announcement in the customizable Kida shell (or full custom HTML)."""
    from html import escape
    from app.utils.email_html_sanitizer import sanitize_email_html, sanitize_full_email_html

    tpl = _resolve_template_config(template)
    font_stack = _BROADCAST_FONTS.get(font_family, _BROADCAST_FONTS["sans"])
    preheader_html = ""
    if tpl.get("preheader"):
        preheader_html = (
            '<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">'
            f'{escape(tpl["preheader"])}'
            "</div>"
        )

    # Full custom HTML mode bypasses the Kida shell while still sanitizing markup
    # and ensuring an unsubscribe link is present.
    if custom_html and custom_html.strip():
        sanitized_custom = sanitize_full_email_html(custom_html)
        unsub_target = (
            escape(unsubscribe_url, quote=True)
            if unsubscribe_url
            else "mailto:support@litcode.com.ng?subject=Unsubscribe"
        )
        has_unsub = "{{unsubscribe_url}}" in sanitized_custom or "unsubscribe" in sanitized_custom.lower()
        rendered_custom = sanitized_custom.replace("{{unsubscribe_url}}", unsub_target)
        fallback_unsub = ""
        if not has_unsub:
            fallback_unsub = (
                '<div style="text-align:center;padding:16px;font-size:11px;color:#666;">'
                f'<a href="{unsub_target}" style="color:#1FBF62;text-decoration:underline;">Unsubscribe</a>'
                "</div>"
            )
        return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:{tpl['outer_bg_color']};font-family:{font_stack};">
{preheader_html}
{rendered_custom}
{fallback_unsub}
</body>
</html>"""

    year = datetime.now(timezone.utc).year
    title_text = heading or subject
    hero = escape(title_text)
    max_width = tpl["max_width"]
    radius = tpl["border_radius"]
    outer_bg = tpl["outer_bg_color"]
    header_bg = tpl["header_bg_color"]
    header_fg = tpl["header_text_color"]
    accent = tpl["accent_color"]
    header_align = tpl["header_align"]
    heading_size = tpl["heading_size"]
    body_bg = tpl["body_bg_color"]
    body_fg = tpl["body_text_color"]
    body_align = tpl["body_align"]
    font_size = tpl["font_size"]

    all_images = _normalize_broadcast_images(images, image_url)
    hero_imgs = [img for img in all_images if img.get("placement") == "hero"]
    top_imgs = [img for img in all_images if img.get("placement", "top") == "top"]
    bottom_imgs = [img for img in all_images if img.get("placement") == "bottom"]
    after_map: dict[int, list[dict]] = {}
    for img in all_images:
        if img.get("placement") == "after_paragraph" and img.get("after_paragraph"):
            after_map.setdefault(int(img["after_paragraph"]), []).append(img)

    hero_img_block = ""
    if hero_imgs:
        hero_img_block = (
            '<div style="margin-top:20px;">'
            f"{_render_image_group(hero_imgs, title_text, dark=True)}"
            "</div>"
        )
    top_img_block = _render_image_group(top_imgs, title_text)

    if body_html and body_html.strip():
        sanitized = sanitize_email_html(body_html)
        body_block, overflow_imgs = _inject_after_paragraphs_html(sanitized, after_map, title_text)
    else:
        body_block, overflow_imgs = _render_plain_body_with_images(
            body,
            after_map,
            title_text,
            text_color=body_fg,
            font_size=font_size,
            text_align=body_align,
        )

    bottom_img_block = _render_image_group(overflow_imgs + bottom_imgs, title_text)

    cta = ""
    if cta_label and cta_url:
        cta_display = "block" if tpl["cta_full_width"] else "inline-block"
        cta_width_css = "width:100%;box-sizing:border-box;text-align:center;" if tpl["cta_full_width"] else ""
        cta = (
            f'<div style="margin-top:16px;text-align:{tpl["cta_align"]};">'
            f'<a href="{escape(cta_url, quote=True)}" '
            f'style="display:{cta_display};{cta_width_css}padding:14px 28px;'
            f'background:{tpl["cta_bg_color"]};color:{tpl["cta_text_color"]};'
            f'font-size:14px;font-weight:700;text-decoration:none;'
            f'border-radius:{tpl["cta_border_radius"]}px;letter-spacing:0.02em;">'
            f'{escape(cta_label)} &rarr;</a></div>'
        )

    header_section = ""
    if tpl["show_header"]:
        brand_html = (
            f'<img src="{escape(tpl["header_logo_url"], quote=True)}" '
            f'alt="{escape(tpl["brand_name"])}" height="24" '
            'style="display:block;height:24px;width:auto;border:0;" />'
            if tpl.get("header_logo_url")
            else escape(tpl["brand_name"])
        )
        badge_html = escape(tpl["header_badge"]) if tpl["header_badge"] else ""
        eyebrow_html = (
            f'<p style="margin:0 0 12px 0;color:{accent};font-size:12px;font-weight:800;'
            f'letter-spacing:0.15em;text-transform:uppercase;">{escape(tpl["eyebrow"])}</p>'
            if tpl.get("eyebrow")
            else ""
        )
        if tpl["subtitle"] is None:
            subtitle_content = f"{year} &nbsp;&middot;&nbsp; PREMIUM LOOPS &nbsp;&middot;&nbsp; DRONE PADS &nbsp;&middot;&nbsp; DRUM KITS"
        elif tpl["subtitle"].strip():
            subtitle_content = escape(tpl["subtitle"])
        else:
            subtitle_content = ""
        subtitle_html = (
            f'<p style="margin:16px 0 0 0;color:{header_fg};font-size:11px;'
            f'letter-spacing:0.12em;text-transform:uppercase;opacity:0.85;">{subtitle_content}</p>'
            if subtitle_content
            else ""
        )
        header_section = f"""
      <!-- HEADER -->
      <tr><td style="background:{header_bg};padding:24px 32px 0 32px;border-radius:{radius}px {radius}px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:{header_fg};font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">{brand_html}</td>
            <td align="right" style="color:{header_fg};font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">{badge_html}</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:{header_bg};padding:32px 32px 28px 32px;border-bottom:1px solid #1f1f1f;text-align:{header_align};">
        {eyebrow_html}
        <p style="margin:0;font-size:{heading_size}px;font-weight:800;line-height:1.15;color:{header_fg};letter-spacing:-0.02em;">{hero}</p>
        {subtitle_html}
        {hero_img_block}
      </td></tr>"""

    body_radius = ""
    if not tpl["show_header"] and not tpl["show_footer"]:
        body_radius = f"border-radius:{radius}px;"
    elif not tpl["show_header"]:
        body_radius = f"border-radius:{radius}px {radius}px 0 0;"
    elif not tpl["show_footer"]:
        body_radius = f"border-radius:0 0 {radius}px {radius}px;"

    footer_section = _render_broadcast_footer(tpl, unsubscribe_url=unsubscribe_url, radius=radius)

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:{outer_bg};font-family:{font_stack};">
{preheader_html}
<table width="100%" cellpadding="0" cellspacing="0" style="background:{outer_bg};font-family:{font_stack};">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="{max_width}" cellpadding="0" cellspacing="0" style="max-width:{max_width}px;width:100%;font-family:{font_stack};">
      {header_section}

      <!-- BODY -->
      <tr><td style="background:{body_bg};padding:36px 32px 32px 32px;font-family:{font_stack};color:{body_fg};font-size:{font_size}px;text-align:{body_align};{body_radius}">
        {top_img_block}
        {body_block}
        {bottom_img_block}
        {cta}
      </td></tr>

      {footer_section}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def broadcast_text(
    subject: str,
    body: str,
    heading: str | None = None,
    cta_label: str | None = None,
    cta_url: str | None = None,
    image_url: str | None = None,
    body_html: str | None = None,
    images: list[dict] | None = None,
    font_family: str = "sans",
    template: dict | None = None,
    custom_html: str | None = None,
    unsubscribe_url: str | None = None,
) -> str:
    plain = body.strip()
    if not plain and (custom_html or body_html):
        from app.utils.email_html_sanitizer import html_to_plain_text
        plain = html_to_plain_text(custom_html or body_html or "")
    parts = [heading or subject, "", plain]
    if cta_label and cta_url:
        parts += ["", f"{cta_label}: {cta_url}"]
    return "\n".join(parts) + _text_footer(unsubscribe_url=unsubscribe_url)


def _simple_notice_html(tag: str, hero_top: str, hero_accent: str, paragraphs: str) -> str:
    """Shared shell for the short account-status notices."""
    year = datetime.now(timezone.utc).year
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#e8e3d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#e8e3d9;">
  <tr><td align="center" style="padding:32px 16px;">
    <table width="520" cellpadding="0" cellspacing="0" style="max-width:520px;width:100%;">

      <!-- HEADER -->
      <tr><td style="background:#0a0a0a;padding:24px 32px 0 32px;border-radius:8px 8px 0 0;">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="color:#fff;font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;">KIDA</td>
            <td align="right" style="color:#fff;font-size:11px;letter-spacing:0.08em;text-transform:uppercase;">{tag}</td>
          </tr>
        </table>
      </td></tr>

      <!-- HERO -->
      <tr><td style="background:#0a0a0a;padding:32px 32px 28px 32px;border-bottom:1px solid #1f1f1f;">
        <p style="margin:0;font-size:40px;font-weight:800;line-height:1.08;color:#fff;letter-spacing:-0.02em;">{hero_top}</p>
        <p style="margin:0;font-size:40px;font-weight:800;line-height:1.08;color:#1FBF62;letter-spacing:-0.02em;">{hero_accent}</p>
        <p style="margin:16px 0 0 0;color:#fff;font-size:11px;letter-spacing:0.12em;text-transform:uppercase;">{year} &nbsp;&middot;&nbsp; KIDA ACCOUNT</p>
      </td></tr>

      <!-- BODY -->
      <tr><td style="background:#f2ede4;padding:36px 32px 32px 32px;">
        {paragraphs}
      </td></tr>

      {_brand_footer()}

    </table>
  </td></tr>
</table>
</body>
</html>"""


def account_invitation_html(full_name: str, email: str) -> str:
    """Sent when an admin adds an account. Carries no code: reset codes last
    minutes and an invitation may sit unread for days."""
    paragraphs = (
        '<p style="margin:0 0 8px 0;font-size:17px;font-weight:700;color:#0a0a0a;">'
        f"Hi {_escape_html(full_name)},</p>"
        '<p style="margin:0 0 20px 0;font-size:15px;line-height:1.6;color:#333;">'
        "The Kida team has created an account for you with "
        f"<strong>{_escape_html(email)}</strong>."
        "</p>"
        '<p style="margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#333;">'
        "To get started, choose <strong>Forgot password</strong> on the sign-in "
        "screen and enter this email address. We'll send you a code to set your "
        "password. You can also sign in with Google or Apple if they use this "
        "address."
        "</p>"
        f'<a href="{_escape_html(_site_url(), quote=True)}" '
        'style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;'
        'font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;'
        'letter-spacing:0.02em;">Go to Kida &rarr;</a>'
        '<p style="margin:24px 0 0 0;font-size:14px;line-height:1.6;color:#666;">'
        "Weren't expecting this? Contact support@litcode.com.ng."
        "</p>"
    )
    return _simple_notice_html("INVITATION", "Your account", "is ready.", paragraphs)


def account_invitation_text(full_name: str, email: str) -> str:
    return (
        f"Hi {full_name},\n\n"
        f"The Kida team has created an account for you with {email}.\n\n"
        "To get started, choose Forgot password on the sign-in screen and enter\n"
        "this email address. We'll send you a code to set your password. You can\n"
        "also sign in with Google or Apple if they use this address.\n\n"
        f"Go to Kida: {_site_url()}\n\n"
        "Weren't expecting this? Contact support@litcode.com.ng."
        + _text_footer()
    )


def deletion_request_html(confirm_url: str, ttl_minutes: int) -> str:
    """Confirmation link for a deletion asked for from the public web page.

    Addressed to nobody by name: the request arrives with an address and nothing
    else, and the person reading it may not be the account holder. Naming them
    would leak that the address is registered to whoever opened the mail.
    """
    window = f"{ttl_minutes} minutes" if ttl_minutes < 120 else f"{ttl_minutes // 60} hours"
    paragraphs = (
        '<p style="margin:0 0 20px 0;font-size:15px;line-height:1.6;color:#333;">'
        "Someone asked us to delete the Kida account registered to this address. "
        "If that was you, confirm below."
        "</p>"
        '<p style="margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#333;">'
        f"This link works once and expires in <strong>{window}</strong>. Using it "
        "<strong>deletes the account straight away</strong>. There is no waiting "
        "period and it cannot be undone."
        "</p>"
        f'<a href="{confirm_url}" '
        'style="display:inline-block;padding:14px 28px;background:#0a0a0a;color:#fff;'
        'font-size:14px;font-weight:700;text-decoration:none;border-radius:4px;'
        'letter-spacing:0.02em;">Confirm deletion &rarr;</a>'
        '<p style="margin:24px 0 0 0;font-size:14px;line-height:1.6;color:#666;">'
        "Didn't ask for this? Ignore this email. Nothing happens unless the link "
        "above is used, and we will not email you about it again."
        "</p>"
    )
    return _simple_notice_html("ACCOUNT DELETION", "Confirm your", "deletion.", paragraphs)


def deletion_request_text(confirm_url: str, ttl_minutes: int) -> str:
    window = f"{ttl_minutes} minutes" if ttl_minutes < 120 else f"{ttl_minutes // 60} hours"
    return (
        "Someone asked us to delete the Kida account registered to this address.\n"
        "If that was you, confirm with the link below.\n\n"
        f"{confirm_url}\n\n"
        f"This link works once and expires in {window}. Using it deletes the account\n"
        "straight away. There is no waiting period and it cannot be undone.\n\n"
        "Didn't ask for this? Ignore this email. Nothing happens unless the link\n"
        "above is used, and we will not email you about it again."
        + _text_footer()
    )
