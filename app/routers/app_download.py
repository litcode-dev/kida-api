from app.tasks.dispatch import enqueue
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.rate_limit import limiter
from app.schemas.app_download import AppDownloadRequestBody, AppOS, DesktopAppPublic
from app.schemas.common import success
from app.services import app_download_service
from app.tasks.notification_tasks import send_app_download_email

router = APIRouter(prefix="/app", tags=["app"])


async def _serialize_public_app(app) -> dict:
    links = await app_download_service.public_mobile_links(app)
    cover = await app_download_service.public_cover_image_url(app)
    images = await app_download_service.public_image_urls(app)
    return DesktopAppPublic.from_app(app, links, cover, images).model_dump(mode="json")


@router.get(
    "/apps",
    summary="List apps available for download",
    description=(
        "Public endpoint. Active apps with their platforms, gallery images, and price. "
        "Android and iOS are free, so their download links are included under `links` when "
        "available (private R2/S3 files as a link valid for 1 hour). `cover_image_url` and "
        "`images` are served the same way. Desktop installers are only reachable through "
        "`POST /app/download-request`."
    ),
)
async def list_apps(db: AsyncSession = Depends(get_db)):
    apps = await app_download_service.list_apps(db, active_only=True)
    items = [await _serialize_public_app(app) for app in apps]
    return success(items)


@router.get(
    "/apps/{app_ref}",
    summary="Get public details for a single app",
    description=(
        "Public endpoint for the app detail page. Look up an active app by its UUID "
        "or name (case-insensitive). Returns full description, cover image, ordered "
        "`images` gallery, available platforms, pricing, and free mobile download links."
    ),
    responses={
        200: {"description": "Public details for the app"},
        404: {"description": "App not found or inactive"},
    },
)
async def get_public_app(app_ref: str, db: AsyncSession = Depends(get_db)):
    app = await app_download_service.get_public_app(db, app_ref)
    return success(await _serialize_public_app(app))


@router.post(
    "/download-request",
    summary="Request a desktop app download link",
    description=(
        "Public endpoint. Submit an email address, operating system and optionally "
        "an `app_name` published by an admin (e.g. `Toniq` with `os` = `linux`).\n\n"
        "- **Free app, Android or iOS** (or no `app_name`): a download link is emailed straight "
        "away. It expires after 3 days. If a link was already sent to this address in the "
        "last 15 minutes, no new email goes out and `link_sent` is `false`.\n"
        "- **Paid app on macOS, Windows or Linux**: the response carries `checkout_url`. Once the payment "
        "succeeds a download link, valid for 3 days, is emailed.\n\n"
        "For a macOS, Windows or Linux request the email also links the app's other "
        "desktop builds that are available, through the same token."
    ),
    responses={
        200: {"description": "Download link sent, or checkout started for a paid app"},
        404: {"description": "No active app with this name, or it has no installer for this OS"},
        422: {"description": "Invalid email or unsupported OS"},
        503: {"description": "No payment gateway configured for the app's currency"},
    },
)
@limiter.limit("5/hour")
async def request_download(
    request: Request,
    body: AppDownloadRequestBody,
    db: AsyncSession = Depends(get_db),
):
    result = await app_download_service.request_download(
        db, body.email, body.os, app_name=body.app_name, provider=body.provider,
    )
    app = result.app
    data = {
        "email": body.email,
        "os": body.os,
        "app_name": app.name if app else app_download_service.DEFAULT_APP_NAME,
        "payment_required": result.checkout_url is not None,
    }
    if result.checkout_url is not None:
        req = result.request
        data.update({
            "checkout_url": result.checkout_url,
            "payment_reference": req.payment_reference,
            "payment_provider": req.payment_provider,
            "amount": str(req.amount),
            "currency": req.currency,
        })
        return success(
            message="Complete payment to receive your download link by email",
            data=data,
        )

    if result.request is None:
        # Held back by the per-address cooldown: say so, rather than claim a
        # new email is on its way and leave the user waiting for nothing.
        data["link_sent"] = False
        return success(
            message=(
                "A download link was already sent to this address in the last "
                f"{app_download_service.RESEND_COOLDOWN_MINUTES} minutes. Check your "
                "inbox and spam folder, or try again later."
            ),
            data=data,
        )

    await enqueue(send_app_download_email, str(result.request.id))
    data["link_sent"] = True
    return success(message="Download link sent", data=data)


@router.get(
    "/download/{token}",
    summary="Redeem a desktop app download link",
    description=(
        "Public endpoint. Redirects to a short-lived installer download URL when the "
        "token is valid and unexpired."
    ),
    responses={
        302: {"description": "Redirect to the installer download"},
        402: {"description": "Payment for this download has not been completed"},
        404: {"description": "Unknown download link, or it does not cover the `os` asked for"},
        410: {"description": "Download link has expired, or the app was removed"},
    },
)
async def redeem_download(
    token: str,
    os: AppOS | None = Query(
        default=None,
        description=(
            "Desktop build to download: `macos`, `windows` or `linux`. A link for "
            "one desktop build covers the app's other desktop builds too. Omit it "
            "for the build that was requested."
        ),
    ),
    db: AsyncSession = Depends(get_db),
):
    url = await app_download_service.redeem(db, token, os)
    return RedirectResponse(url, status_code=302)
