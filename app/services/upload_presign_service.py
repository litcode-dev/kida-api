"""Purpose-scoped presigned upload URLs for direct browser-to-storage PUT uploads."""
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.config import get_settings
from app.exceptions import AppError
from app.schemas.upload import PresignUploadRequest, PresignUploadResponse, UploadPurpose
from app.services import s3_service

PRESIGN_UPLOAD_TTL_SECONDS = 600  # 10 minutes
_MB = 1024 * 1024

_IMAGE_MIME_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

_BROADCAST_IMAGE_MIME_TYPES = {
    **_IMAGE_MIME_TYPES,
    "image/gif": "gif",
}

_INSTALLER_MIME_TYPES = {
    "application/octet-stream": "bin",
    "application/x-apple-diskimage": "dmg",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/gzip": "gz",
    "application/x-gzip": "gz",
    "application/vnd.android.package-archive": "apk",
    "application/x-msdownload": "exe",
    "application/vnd.microsoft.portable-executable": "exe",
    "application/x-msi": "msi",
    "application/x-debian-package": "deb",
    "application/x-rpm": "rpm",
}


@dataclass(frozen=True)
class UploadPolicy:
    prefix: str
    allowed_content_types: dict[str, str]
    max_bytes: int
    use_r2: bool = False
    require_public_url: bool = False
    preserve_filename: bool = False


PURPOSE_POLICIES: dict[UploadPurpose, UploadPolicy] = {
    UploadPurpose.broadcast_image: UploadPolicy(
        prefix="broadcasts/images",
        allowed_content_types=_BROADCAST_IMAGE_MIME_TYPES,
        max_bytes=5 * _MB,
        require_public_url=True,
    ),
    UploadPurpose.push_image: UploadPolicy(
        prefix="push/images",
        allowed_content_types=_BROADCAST_IMAGE_MIME_TYPES,
        max_bytes=5 * _MB,
        require_public_url=True,
    ),
    UploadPurpose.app_cover_image: UploadPolicy(
        prefix="apps/covers",
        allowed_content_types=_IMAGE_MIME_TYPES,
        max_bytes=5 * _MB,
    ),
    UploadPurpose.app_image: UploadPolicy(
        prefix="apps/images",
        allowed_content_types=_IMAGE_MIME_TYPES,
        max_bytes=5 * _MB,
    ),
    UploadPurpose.thumbnail: UploadPolicy(
        prefix="thumbnails/uploads",
        allowed_content_types=_IMAGE_MIME_TYPES,
        max_bytes=5 * _MB,
    ),
    UploadPurpose.app_installer: UploadPolicy(
        prefix="apps/installers",
        allowed_content_types=_INSTALLER_MIME_TYPES,
        max_bytes=1024 * _MB,
        use_r2=True,
        preserve_filename=True,
    ),
}


def _sanitize_filename(filename: str | None, default_ext: str) -> str:
    if not filename:
        return f"upload.{default_ext}"
    leaf = Path(filename).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", leaf).strip(".-")
    if not cleaned:
        return f"upload.{default_ext}"
    return cleaned[:120]


async def create_presigned_upload(req: PresignUploadRequest) -> PresignUploadResponse:
    policy = PURPOSE_POLICIES[req.purpose]
    content_type = req.content_type.split(";", 1)[0].strip().lower()

    ext = policy.allowed_content_types.get(content_type)
    if ext is None:
        allowed = ", ".join(sorted(policy.allowed_content_types))
        raise AppError(
            f"Unsupported content_type '{content_type}' for {req.purpose.value}. "
            f"Allowed: {allowed}",
            status_code=422,
        )

    if req.file_size is not None and req.file_size > policy.max_bytes:
        max_mb = policy.max_bytes // _MB
        raise AppError(
            f"File exceeds {max_mb} MB limit for {req.purpose.value}",
            status_code=413,
        )

    settings = get_settings()
    if policy.use_r2:
        if not (settings.r2_endpoint_url and settings.r2_bucket_name):
            raise AppError("R2 storage is not configured for installer uploads", status_code=503)
        bucket = settings.r2_bucket_name
        public_base = ""
        scheme = "r2"
    else:
        bucket = settings.s3_bucket_name
        public_base = (settings.s3_cloudfront_url or "").rstrip("/")
        scheme = "s3"
        if policy.require_public_url and not public_base:
            raise AppError(
                f"Public media URL (S3_CLOUDFRONT_URL) is not configured for {req.purpose.value}",
                status_code=503,
            )

    upload_id = str(uuid.uuid4())
    if policy.preserve_filename:
        safe_name = _sanitize_filename(req.filename, ext)
        key = f"{policy.prefix}/{upload_id}/{safe_name}"
    else:
        key = f"{policy.prefix}/{upload_id}.{ext}"

    upload_url = await s3_service.generate_presigned_upload_url(
        key,
        content_type,
        expiry_seconds=PRESIGN_UPLOAD_TTL_SECONDS,
        use_r2=policy.use_r2,
        bucket=bucket,
    )

    public_url = f"{public_base}/{key}" if public_base else None
    return PresignUploadResponse(
        upload_url=upload_url,
        method="PUT",
        headers={"Content-Type": content_type},
        expires_in=PRESIGN_UPLOAD_TTL_SECONDS,
        s3_key=key,
        storage_uri=f"{scheme}://{bucket}/{key}",
        public_url=public_url,
        purpose=req.purpose,
    )
