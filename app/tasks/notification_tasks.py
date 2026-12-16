import asyncio
import structlog
from app.tasks.celery_app import celery_app

log = structlog.get_logger()

# The statuses a requester is told about, by email, push and in-app. Moving a request back to "new"
# is an internal correction and sends nothing.
NOTIFIED_LOOP_REQUEST_STATUSES = ("in_progress", "fulfilled", "declined")


@celery_app.task
def send_registration_email(user_id: str):
    log.info("registration_email.task_started", user_id=user_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.services.email_service import send_email, registration_html, registration_text
        import uuid

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            if not user:
                log.warning("registration_email.user_not_found", user_id=user_id)
                return
            log.info("registration_email.sending", user_id=user_id, email=user.email)
            await send_email(
                to=user.email,
                subject="Welcome to Kida",
                html=registration_html(user.full_name),
                text=registration_text(user.full_name),
            )
            log.info("registration_email.done", user_id=user_id, email=user.email)

    asyncio.run(_run())


@celery_app.task
def send_account_invitation_email(user_id: str):
    """Tell someone an admin added them, and how to sign in the first time."""
    log.info("account_invitation_email.task_started", user_id=user_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.services.email_service import (
            send_email, account_invitation_html, account_invitation_text,
        )
        import uuid

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            if not user:
                log.warning("account_invitation_email.user_not_found", user_id=user_id)
                return
            await send_email(
                to=user.email,
                subject="Your Kida account is ready",
                html=account_invitation_html(user.full_name, user.email),
                text=account_invitation_text(user.full_name, user.email),
            )
            log.info("account_invitation_email.done", user_id=user_id)

    asyncio.run(_run())


@celery_app.task
def send_verification_email(user_id: str, code: str, ttl_minutes: int):
    log.info("verification_email.task_started", user_id=user_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.services.email_service import send_email, verification_html, verification_text
        import uuid

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            if not user:
                log.warning("verification_email.user_not_found", user_id=user_id)
                return
            log.info("verification_email.sending", user_id=user_id, email=user.email)
            await send_email(
                to=user.email,
                subject="Verify your Kida email",
                html=verification_html(user.full_name, code, ttl_minutes),
                text=verification_text(user.full_name, code, ttl_minutes),
            )
            log.info("verification_email.done", user_id=user_id, email=user.email)

    asyncio.run(_run())


@celery_app.task
def send_password_reset_email(user_id: str, code: str, ttl_minutes: int):
    log.info("password_reset_email.task_started", user_id=user_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.services.email_service import send_email, password_reset_html, password_reset_text
        import uuid

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            if not user:
                log.warning("password_reset_email.user_not_found", user_id=user_id)
                return
            await send_email(
                to=user.email,
                subject="Reset your Kida password",
                html=password_reset_html(user.full_name, code, ttl_minutes),
                text=password_reset_text(user.full_name, code, ttl_minutes),
            )
            log.info("password_reset_email.done", user_id=user_id)

    asyncio.run(_run())


@celery_app.task
def send_password_changed_email(user_id: str):
    """Tell the account holder their password changed, so a reset they didn't
    start doesn't go unnoticed."""
    log.info("password_changed_email.task_started", user_id=user_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.services.email_service import (
            send_email, password_changed_html, password_changed_text,
        )
        import uuid

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            if not user:
                log.warning("password_changed_email.user_not_found", user_id=user_id)
                return
            await send_email(
                to=user.email,
                subject="Your Kida password was changed",
                html=password_changed_html(user.full_name),
                text=password_changed_text(user.full_name),
            )
            log.info("password_changed_email.done", user_id=user_id)

    asyncio.run(_run())


@celery_app.task
def send_new_user_admin_notification(user_id: str):
    """Tell the team inbox that a new account was created.

    Dispatched from the same two points as the user's welcome email: after email
    verification for password signups, and on first-time OAuth account creation.
    Silently skipped when ADMIN_NOTIFICATION_EMAIL is blank.
    """
    log.info("new_user_admin_email.task_started", user_id=user_id)

    async def _run():
        from app.config import get_settings
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.services.email_service import (
            send_email, new_user_admin_html, new_user_admin_text,
        )
        import uuid

        recipient = get_settings().admin_notification_email
        if not recipient:
            log.info("new_user_admin_email.skipped", reason="no recipient configured")
            return

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            if not user:
                log.warning("new_user_admin_email.user_not_found", user_id=user_id)
                return

            provider = user.oauth_provider or "email"
            fields = dict(
                full_name=user.full_name,
                email=user.email,
                provider=provider,
                user_id=str(user.id),
                signed_up_at=user.created_at,
            )
            log.info("new_user_admin_email.sending", user_id=user_id, to=recipient)
            await send_email(
                to=recipient,
                subject=f"New Kida signup: {user.email}",
                html=new_user_admin_html(**fields),
                text=new_user_admin_text(**fields),
            )
            log.info("new_user_admin_email.done", user_id=user_id, to=recipient)

    asyncio.run(_run())


@celery_app.task
def send_account_deleted_admin_notification(
    user_id: str,
    full_name: str,
    email: str,
    provider: str,
    joined_at: str | None,
    actor: str = "user",
):
    """Tell the team inbox that an account was deleted.

    Unlike the signup notification, nothing can be looked up here — the user row
    is gone by the time this runs, so the caller passes every detail through.
    ``joined_at`` is an ISO-8601 string because Celery serializes args as JSON.
    ``actor`` says whether the user or an admin removed the account. It defaults
    to "user" so tasks queued by an older worker before this argument existed
    still run. Silently skipped when ADMIN_NOTIFICATION_EMAIL is blank.
    """
    log.info("account_deleted_admin_email.task_started", user_id=user_id)

    async def _run():
        from datetime import datetime, timezone
        from app.config import get_settings
        from app.services.email_service import (
            send_email, account_deleted_admin_html, account_deleted_admin_text,
        )

        recipient = get_settings().admin_notification_email
        if not recipient:
            log.info("account_deleted_admin_email.skipped", reason="no recipient configured")
            return

        fields = dict(
            full_name=full_name,
            email=email,
            provider=provider,
            user_id=user_id,
            joined_at=datetime.fromisoformat(joined_at) if joined_at else None,
            deleted_at=datetime.now(timezone.utc),
            actor=actor,
        )
        log.info("account_deleted_admin_email.sending", user_id=user_id, to=recipient, actor=actor)
        await send_email(
            to=recipient,
            subject=f"Kida account deleted: {email}",
            html=account_deleted_admin_html(**fields),
            text=account_deleted_admin_text(**fields),
        )
        log.info("account_deleted_admin_email.done", user_id=user_id, to=recipient)

    asyncio.run(_run())


@celery_app.task
def send_loop_request_admin_notification(loop_request_id: str):
    """Tell the team inbox that a user asked for a loop or a set of stems.

    Dispatched after the request row is committed, so everything the email needs
    is looked up here rather than passed through. Silently skipped when
    ADMIN_NOTIFICATION_EMAIL is blank.
    """
    log.info("loop_request_admin_email.task_started", loop_request_id=loop_request_id)

    async def _run():
        from app.config import get_settings
        from app.database import AsyncSessionLocal
        from app.models.loop_request import LoopRequest
        from app.models.user import User
        from app.services.email_service import (
            send_email, loop_request_admin_html, loop_request_admin_text,
        )
        import uuid

        recipient = get_settings().admin_notification_email
        if not recipient:
            log.info("loop_request_admin_email.skipped", reason="no recipient configured")
            return

        async with AsyncSessionLocal() as db:
            loop_request = await db.get(LoopRequest, uuid.UUID(loop_request_id))
            if not loop_request:
                log.warning(
                    "loop_request_admin_email.request_not_found",
                    loop_request_id=loop_request_id,
                )
                return

            user = await db.get(User, loop_request.user_id)
            fields = dict(
                request_type=loop_request.request_type,
                artist_name=loop_request.artist_name,
                song_title=loop_request.song_title,
                reference_link=loop_request.reference_link,
                notes=loop_request.notes,
                requester_name=(user.full_name if user else "A deleted user"),
                requester_email=(user.email if user else "unknown"),
                request_id=str(loop_request.id),
                requested_at=loop_request.created_at,
            )
            label = "Stems" if loop_request.request_type == "stems" else "Loop"
            log.info(
                "loop_request_admin_email.sending",
                loop_request_id=loop_request_id, to=recipient,
            )
            await send_email(
                to=recipient,
                subject=(
                    f"{label} request: {loop_request.song_title} "
                    f"by {loop_request.artist_name}"
                ),
                html=loop_request_admin_html(**fields),
                text=loop_request_admin_text(**fields),
            )
            log.info(
                "loop_request_admin_email.done",
                loop_request_id=loop_request_id, to=recipient,
            )

    asyncio.run(_run())


@celery_app.task
def send_contact_admin_notification(
    name: str, email: str, subject: str | None, message: str
):
    """Forward a contact form message to the team inbox.

    Nothing is stored, so every detail is passed through. Reply-To is the
    sender, so answering the notification answers them. Silently skipped when
    ADMIN_NOTIFICATION_EMAIL is blank.
    """
    log.info("contact_admin_email.task_started", email=email)

    async def _run():
        from datetime import datetime, timezone
        from app.config import get_settings
        from app.services.email_service import (
            send_email, contact_admin_html, contact_admin_text,
        )

        recipient = get_settings().admin_notification_email
        if not recipient:
            log.info("contact_admin_email.skipped", reason="no recipient configured")
            return

        fields = dict(
            name=name,
            email=email,
            subject=subject,
            message=message,
            received_at=datetime.now(timezone.utc),
        )
        log.info("contact_admin_email.sending", email=email, to=recipient)
        await send_email(
            to=recipient,
            subject=f"Contact: {subject}" if subject else f"Contact from {name}",
            html=contact_admin_html(**fields),
            text=contact_admin_text(**fields),
            reply_to=email,
        )
        log.info("contact_admin_email.done", email=email, to=recipient)

    asyncio.run(_run())

@celery_app.task
def send_loop_request_status_email(loop_request_id: str):
    """Tell the requester their loop or stems request moved.

    Only the three statuses a person is waiting on send mail — moving a request
    back to "new" is an internal correction, so the task exits quietly rather
    than emailing about it. Dispatched after the status is committed, so what is
    read here is what was saved.
    """
    log.info("loop_request_status_email.task_started", loop_request_id=loop_request_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.loop_request import LoopRequest
        from app.models.user import User
        from app.services.email_service import (
            send_email,
            loop_request_status_html,
            loop_request_status_subject,
            loop_request_status_text,
        )
        import uuid

        async with AsyncSessionLocal() as db:
            loop_request = await db.get(LoopRequest, uuid.UUID(loop_request_id))
            if not loop_request:
                log.warning(
                    "loop_request_status_email.request_not_found",
                    loop_request_id=loop_request_id,
                )
                return

            if loop_request.status not in NOTIFIED_LOOP_REQUEST_STATUSES:
                log.info(
                    "loop_request_status_email.skipped",
                    loop_request_id=loop_request_id,
                    reason=f"status is {loop_request.status}",
                )
                return

            user = await db.get(User, loop_request.user_id)
            if not user:
                log.warning(
                    "loop_request_status_email.user_not_found",
                    loop_request_id=loop_request_id,
                )
                return

            fields = dict(
                full_name=user.full_name,
                status=loop_request.status,
                request_type=loop_request.request_type,
                artist_name=loop_request.artist_name,
                song_title=loop_request.song_title,
                admin_response=loop_request.admin_response,
                loop_id=str(loop_request.loop_id) if loop_request.loop_id else None,
            )
            log.info(
                "loop_request_status_email.sending",
                loop_request_id=loop_request_id,
                status=loop_request.status,
                email=user.email,
            )
            await send_email(
                to=user.email,
                subject=loop_request_status_subject(
                    loop_request.status, loop_request.request_type
                ),
                html=loop_request_status_html(**fields),
                text=loop_request_status_text(**fields),
            )
            log.info(
                "loop_request_status_email.done",
                loop_request_id=loop_request_id,
                email=user.email,
            )

    asyncio.run(_run())


@celery_app.task
def send_notification_push(notification_id: str):
    """Push a stored in-app notification to every device its user is signed in on.

    Reads the row rather than taking the text as arguments, so the push says
    exactly what the in-app list shows, and a notification whose user has since
    deleted their account (the row cascades away) sends nothing.
    """
    log.info("notification_push.task_started", notification_id=notification_id)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.notification import Notification
        from app.models.user import User
        from app.services import onesignal_service
        import uuid

        problem = onesignal_service.delivery_problem()
        if problem:
            log.warning("notification_push.skipped", notification_id=notification_id, reason=problem)
            return

        async with AsyncSessionLocal() as db:
            notification = await db.get(Notification, uuid.UUID(notification_id))
            if not notification:
                log.warning("notification_push.not_found", notification_id=notification_id)
                return
            user = await db.get(User, notification.user_id)
            if not user:
                return

            result = await onesignal_service.send_to_user(
                str(user.id),
                title=notification.title,
                message=notification.body,
                data={**(notification.data or {}), "notification_id": str(notification.id)},
                subscription_id=user.onesignal_player_id,
            )
            log.info(
                "notification_push.done",
                notification_id=notification_id,
                unreachable=bool(result.get("unreachable")),
            )

    asyncio.run(_run())


@celery_app.task
def send_purchase_confirmation(user_id: str, purchase_id: str):
    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.user import User
        from app.models.purchase import Purchase
        from app.models.loop import Loop
        from app.models.stem_pack import StemPack
        from app.services.onesignal_service import send_purchase_confirmation_notification
        from app.services.email_service import send_email, purchase_html, purchase_text
        import uuid

        async with AsyncSessionLocal() as db:
            user = await db.get(User, uuid.UUID(user_id))
            purchase = await db.get(Purchase, uuid.UUID(purchase_id))
            if not user or not purchase:
                return

            if purchase.loop_id:
                product = await db.get(Loop, purchase.loop_id)
                product_type = "Loop"
            else:
                product = await db.get(StemPack, purchase.stem_pack_id)
                product_type = "Stem Pack"

            if not product:
                return

            # Push notification (OneSignal), to every device the user is signed in on
            await send_purchase_confirmation_notification(
                str(user.id), product.title, subscription_id=user.onesignal_player_id
            )

            # Email
            _amount = f"{purchase.amount_paid:.2f}"
            await send_email(
                to=user.email,
                subject=f"Purchase confirmed: {product.title}",
                html=purchase_html(
                    full_name=user.full_name,
                    product_title=product.title,
                    product_type=product_type,
                    amount=_amount,
                ),
                text=purchase_text(
                    full_name=user.full_name,
                    product_title=product.title,
                    product_type=product_type,
                    amount=_amount,
                ),
            )

    asyncio.run(_run())


@celery_app.task
def send_content_digest(trigger: str = "beat", force: bool = False):
    """One roundup of everything that went live since the last run.

    A push to every device, plus the same thing as an email when
    CONTENT_DIGEST_EMAIL_ENABLED is true — it is false by default, so what goes
    out is the push alone.

    The work itself lives in ``digest_sender.run_digest``, because beat is not
    the only thing that starts it: the API runs the same function on a catch-up
    schedule, and an admin can trigger it by hand. Whichever gets there first
    claims the slot; the others find it taken and do nothing.

    ``trigger`` is recorded on the run row, so "is beat actually firing?" is a
    question the digest history can answer.
    """
    async def _run():
        from app.services.digest_sender import run_digest

        await run_digest(trigger=trigger, force=force)

    asyncio.run(_run())


@celery_app.task
def send_new_content_push(title: str, content_type: str, item_id: str):
    """Broadcast a push notification to all devices when new content goes live."""
    async def _run():
        from app.services.onesignal_service import send_to_all

        type_labels = {
            "loop": "New Loop",
            "drum_kit": "New Drum Kit",
            "drone_pad": "New Drone Pad",
            "stem_pack": "New Stem Pack",
        }
        push_title = type_labels.get(content_type, "New Content on Kida")
        await send_to_all(
            title=push_title,
            message=f'"{title}" just dropped on Kida.',
            data={"type": f"new_{content_type}", f"{content_type}_id": item_id},
        )

    asyncio.run(_run())


@celery_app.task
def send_new_loop_notification(loop_id: str):
    async def _run():
        from app.database import AsyncSessionLocal
        from app.models.loop import Loop
        from app.models.user import User
        from app.services.onesignal_service import send_new_loop_notification as _notify
        from sqlalchemy import select
        import uuid

        async with AsyncSessionLocal() as db:
            loop = await db.get(Loop, uuid.UUID(loop_id))
            if not loop:
                return
            users = (await db.execute(select(User.id, User.onesignal_player_id))).all()
            await _notify(
                [str(uid) for uid, _ in users],
                loop.genre.value,
                loop.title,
                loop_id,
                fallback_subscription_ids={str(uid): sub for uid, sub in users if sub},
            )

    asyncio.run(_run())


# Delays between attempts at a link email the provider refused or could not
# be reached for: about 7 minutes in all before giving up.
APP_DOWNLOAD_EMAIL_RETRY_DELAYS = (30, 120, 300)


@celery_app.task(bind=True, max_retries=len(APP_DOWNLOAD_EMAIL_RETRY_DELAYS))
def send_app_download_email(self, request_id: str):
    """Email the desktop-app download link for a previously created request.

    send_email reports failure by returning False rather than raising, so the
    result is checked here: a failed send is retried, and only a send the
    provider accepted is stamped as emailed (which starts the resend
    cooldown). A request already stamped is not emailed again, so a retry or a
    redelivered task cannot send the link twice.
    """
    log.info("app_download_email.task_started", request_id=request_id,
             attempt=self.request.retries + 1)

    async def _run() -> bool:
        from app.database import AsyncSessionLocal
        from app.models.app_download_request import AppDownloadRequest
        from app.services import app_download_service
        from app.services.email_service import send_email, app_download_html, app_download_text
        import uuid

        async with AsyncSessionLocal() as db:
            req = await db.get(AppDownloadRequest, uuid.UUID(request_id))
            if not req:
                log.warning("app_download_email.request_not_found", request_id=request_id)
                return True

            if req.expires_at is None:
                # A paid request whose payment has not been confirmed.
                log.warning("app_download_email.not_fulfilled", request_id=request_id)
                return True

            if req.emailed_at is not None:
                log.info("app_download_email.already_sent", request_id=request_id)
                return True

            labels = app_download_service.OS_LABELS
            link = app_download_service.build_download_link(req.token)
            os_label = labels.get(req.os, req.os)
            # The app's other desktop builds, which the same token covers.
            other_links = [
                (labels.get(os, os), app_download_service.build_download_link(req.token, os))
                for os in app_download_service.platforms_for(req)[1:]
            ]
            app_name = app_download_service.display_name(req)
            log.info("app_download_email.sending", request_id=request_id, email=req.email,
                     platforms=[req.os, *(label for label, _ in other_links)])
            delivered = await send_email(
                to=req.email,
                subject=f"Your {app_name} download link for {os_label}",
                html=app_download_html(os_label, link, req.expires_at, app_name, other_links),
                text=app_download_text(os_label, link, req.expires_at, app_name, other_links),
            )
            if not delivered:
                return False
            await app_download_service.mark_emailed(db, req)
            log.info("app_download_email.done", request_id=request_id, email=req.email)
            return True

    if asyncio.run(_run()):
        return

    attempt = self.request.retries
    if attempt >= len(APP_DOWNLOAD_EMAIL_RETRY_DELAYS):
        log.error("app_download_email.gave_up", request_id=request_id, attempts=attempt + 1)
        return
    delay = APP_DOWNLOAD_EMAIL_RETRY_DELAYS[attempt]
    log.warning("app_download_email.retrying", request_id=request_id,
                attempt=attempt + 1, retry_in_seconds=delay)
    raise self.retry(countdown=delay)


@celery_app.task
def send_broadcast_email(
    subject: str,
    body: str,
    audience: str,
    heading: str | None = None,
    cta_label: str | None = None,
    cta_url: str | None = None,
    image_url: str | None = None,
    body_html: str | None = None,
    images: list[dict] | None = None,
    font_family: str = "sans",
    template: dict | None = None,
    custom_html: str | None = None,
):
    """Send an admin-authored announcement to a resolved audience.

    Recipients are resolved inside the task rather than passed in, so a large
    audience does not have to travel through the broker and the list reflects
    the moment of sending.

    send_email swallows and logs per-address failures, so one bad address cannot
    abort the run; the summary log line reports how many were attempted.
    """
    log.info("broadcast_email.task_started", audience=audience, subject=subject)

    async def _run():
        from app.database import AsyncSessionLocal
        from app.schemas.broadcast import BroadcastAudience
        from app.services import broadcast_service
        from app.services.email_service import send_email, broadcast_html, broadcast_text

        async with AsyncSessionLocal() as db:
            recipients = await broadcast_service.resolve_recipients(
                db, BroadcastAudience(audience)
            )

        if not recipients:
            log.info("broadcast_email.no_recipients", audience=audience)
            return

        html = broadcast_html(
            subject, body, heading, cta_label, cta_url,
            image_url=image_url, body_html=body_html, images=images,
            font_family=font_family, template=template, custom_html=custom_html,
        )
        text = broadcast_text(
            subject, body, heading, cta_label, cta_url,
            image_url=image_url, body_html=body_html, images=images,
            font_family=font_family, template=template, custom_html=custom_html,
        )

        for email in recipients:
            await send_email(to=email, subject=subject, html=html, text=text)

        log.info(
            "broadcast_email.done",
            audience=audience,
            subject=subject,
            recipients=len(recipients),
        )

    asyncio.run(_run())


