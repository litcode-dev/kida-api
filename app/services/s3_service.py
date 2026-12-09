import asyncio
import hashlib
from urllib.parse import urlparse

import boto3
import structlog
from botocore.config import Config
from botocore.exceptions import ClientError
from app.config import get_settings

log = structlog.get_logger()
settings = get_settings()

# Cloudflare R2 validates the SigV4 credential scope against the region "auto"
# and rejects a real AWS region name. Other S3-compatible stores (MinIO,
# LocalStack) ignore the region, so only R2 is special-cased here.
_R2_HOST = "r2.cloudflarestorage.com"


def _signing_region(endpoint_url: str) -> str:
    return "auto" if _R2_HOST in endpoint_url else settings.aws_region


def _normalize_endpoint(raw: str) -> str:
    """Accept the endpoint as the storage provider's console displays it.

    Cloudflare shows an R2 endpoint as a bare host, and boto3 refuses anything
    without a scheme with "Invalid endpoint: <host>" — raised while building
    the client, so a value pasted as shown took the whole API down rather than
    failing the requests that use it. A host on its own means https.
    """
    endpoint = raw.strip()
    if not endpoint:
        return ""
    if "://" not in endpoint:
        endpoint = f"https://{endpoint}"
    endpoint = endpoint.rstrip("/")
    if not urlparse(endpoint).netloc:
        raise ValueError(f"S3_ENDPOINT_URL names no host: {raw!r}")
    return endpoint


def build_content_client():
    """A client for the bucket the catalogue lives in, wherever that is.

    S3_ENDPOINT_URL was accepted in the environment but never passed to boto3,
    so every request went to AWS whatever it said — which answers a Cloudflare
    R2 key with "InvalidAccessKeyId: The AWS Access Key Id you provided does
    not exist in our records" and looks like a credentials problem rather than
    a request sent to the wrong company.

    The API and the Celery tasks both build their client here, so moving the
    bucket moves all of them at once: a worker still writing to the old store
    while the API reads the new one leaves uploads stuck in "processing"
    forever.
    """
    endpoint_url = _normalize_endpoint(settings.s3_endpoint_url)
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url or None,
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=settings.aws_secret_access_key,
        region_name=_signing_region(endpoint_url),
        # Explicit rather than inherited: an S3-compatible store accepts SigV4
        # and nothing older.
        config=Config(signature_version="s3v4"),
    )


# boto3 clients are thread-safe — reuse one instance to avoid per-call
# construction overhead. Built on first use rather than at import: boto3
# validates the endpoint as it constructs the client, and doing that while the
# module is being imported turns a mistyped setting into a service that cannot
# start at all — no health check, no login, nothing to read the error from
# except the crash loop.
_client = None


def _get_client():
    global _client
    if _client is None:
        _client = build_content_client()
    return _client


# The desktop app installers live in their own bucket with their own
# credentials, which is a different bucket from the catalogue's above whether
# or not both are on R2. Constructed lazily so the app still boots when this
# one isn't configured.
_r2_client = None


def _get_r2_client():
    global _r2_client
    if _r2_client is None:
        _r2_client = boto3.client(
            "s3",
            endpoint_url=settings.r2_endpoint_url,
            aws_access_key_id=settings.r2_access_key_id,
            aws_secret_access_key=settings.r2_secret_access_key,
            region_name="auto",
            config=Config(signature_version="s3v4"),
        )
    return _r2_client


async def generate_r2_presigned_url(
    key: str, expiry_seconds: int = 900, bucket: str | None = None
) -> str:
    """Generate a pre-signed GET URL for an object in the Cloudflare R2 bucket.

    ``bucket`` defaults to R2_BUCKET_NAME; the R2 credentials must be able to
    read whichever bucket is named.
    """
    def _presign():
        return _get_r2_client().generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket or settings.r2_bucket_name, "Key": key},
            ExpiresIn=expiry_seconds,
        )

    return await asyncio.to_thread(_presign)


async def upload_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Upload bytes to S3 without blocking the event loop. Returns the S3 key."""
    def _upload():
        _get_client().put_object(
            Bucket=settings.s3_bucket_name,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        return key

    return await asyncio.to_thread(_upload)


async def generate_presigned_url(
    key: str, expiry_seconds: int = 900, bucket: str | None = None
) -> str:
    """Generate a pre-signed GET URL valid for expiry_seconds (default 15 min).

    ``bucket`` defaults to S3_BUCKET_NAME.
    """
    def _presign():
        return _get_client().generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket or settings.s3_bucket_name, "Key": key},
            ExpiresIn=expiry_seconds,
        )

    return await asyncio.to_thread(_presign)


async def generate_presigned_upload_url(
    key: str,
    content_type: str,
    expiry_seconds: int = 600,
    *,
    use_r2: bool = False,
    bucket: str | None = None,
) -> str:
    """Generate a pre-signed PUT URL for direct upload to S3 or R2."""
    def _presign():
        client = _get_r2_client() if use_r2 else _get_client()
        target_bucket = bucket or (settings.r2_bucket_name if use_r2 else settings.s3_bucket_name)
        return client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": target_bucket,
                "Key": key,
                "ContentType": content_type,
            },
            ExpiresIn=expiry_seconds,
            HttpMethod="PUT",
        )

    return await asyncio.to_thread(_presign)


async def get_download_url(key: str, expiry_seconds: int = 900) -> str:
    """Return a download URL for a key.

    Uses a plain CloudFront URL when S3_CLOUDFRONT_URL is configured
    (files are AES-encrypted, so no additional signing is needed).
    Falls back to an S3 presigned URL otherwise.
    """
    if settings.s3_cloudfront_url:
        base = settings.s3_cloudfront_url.rstrip("/")
        return f"{base}/{key}"
    return await generate_presigned_url(key, expiry_seconds)


async def delete_object(key: str) -> None:
    def _delete():
        _get_client().delete_object(Bucket=settings.s3_bucket_name, Key=key)

    await asyncio.to_thread(_delete)


async def object_exists(key: str) -> bool:
    """Whether the bucket actually holds `key`.

    A row naming an object is not evidence the object is there: a bucket
    migration that moved the database but not the bytes leaves every key
    dangling, while the rows go on reporting the loops as ready. Worth one HEAD
    before an action that costs the caller something.

    Only a 404 answers False. A store that refuses us — a signature it rejects,
    a bucket that is not there — raises, because reporting that as a missing
    upload sends whoever reads it looking in the wrong place.
    """
    def _head():
        try:
            _get_client().head_object(Bucket=settings.s3_bucket_name, Key=key)
            return True
        except ClientError as exc:
            error = exc.response.get("Error", {})
            if str(error.get("Code")) in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    return await asyncio.to_thread(_head)


async def delete_objects_after_commit(keys: list[str]) -> None:
    """Remove assets a committed row no longer refers to.

    Replacing an asset has to delete the old object *after* the row that names
    the new one is committed: deleting first and then rolling back — a later
    validator refusing the same request is enough — leaves the row pointing at
    an object that no longer exists, which no retry repairs.

    A failure here is logged rather than raised. The write it belongs to has
    already succeeded, so turning a leftover object into a 500 would tell the
    caller their update was lost and invite a duplicate; an orphan costs
    storage and nothing else.
    """
    for key in keys:
        try:
            await delete_object(key)
        except Exception as exc:  # noqa: BLE001 - an orphan beats a failed update
            log.warning("s3_stale_object_not_deleted", key=key, error=str(exc))


def s3_key_for_raw_loop(loop_id: str) -> str:
    return f"loops/raw/{loop_id}.wav"


def s3_key_for_raw_drone(drone_id: str) -> str:
    return f"drones/raw/{drone_id}.wav"


def s3_key_for_encrypted_loop(loop_id: str) -> str:
    return f"loops/encrypted/{loop_id}.wav.enc"


def s3_key_for_loop_preview(loop_id: str) -> str:
    return f"previews/{loop_id}_preview.mp3"


def content_digest(data: bytes) -> str:
    """Short hash of an asset's bytes, used as part of its key.

    Thumbnail keys used to be derived from the item id and content type alone,
    so replacing a JPEG with another JPEG produced the identical key and the
    identical CloudFront URL — the new image sat in S3 while the CDN and the
    app both went on serving the cached old one. Mixing the content in means a
    different image is always a different URL, with no invalidation needed.
    """
    return hashlib.sha256(data).hexdigest()[:12]


def _thumbnail_key(prefix: str, item_id: str, ext: str, digest: str | None) -> str:
    # Without a digest this returns the historical key, so rows written before
    # content-addressed keys still resolve.
    suffix = f"_{digest}" if digest else ""
    return f"{prefix}/{item_id}_thumbnail{suffix}.{ext}"


def s3_key_for_loop_thumbnail(loop_id: str, ext: str = "jpg", digest: str | None = None) -> str:
    return _thumbnail_key("thumbnails", loop_id, ext, digest)


def s3_key_for_raw_stem(stem_id: str) -> str:
    return f"stems/raw/{stem_id}.wav"


def s3_key_for_encrypted_stem(stem_id: str) -> str:
    return f"stems/encrypted/{stem_id}.wav.enc"


def s3_key_for_stem_preview(stem_id: str) -> str:
    return f"stems/previews/{stem_id}_preview.mp3"


def s3_key_for_encrypted_arrangement_track(track_id: str) -> str:
    return f"stems/arrangements/encrypted/{track_id}.wav.enc"


def s3_key_for_arrangement_track_preview(track_id: str) -> str:
    return f"stems/arrangements/previews/{track_id}_preview.mp3"


def s3_key_for_encrypted_drone(drone_id: str) -> str:
    return f"drones/encrypted/{drone_id}.wav.enc"


def s3_key_for_drone_preview(drone_id: str) -> str:
    return f"drones/previews/{drone_id}_preview.mp3"


def s3_key_for_drone_thumbnail(drone_id: str, ext: str = "jpg", digest: str | None = None) -> str:
    return _thumbnail_key("drones/thumbnails", drone_id, ext, digest)


def s3_key_for_raw_drum_sample(sample_id: str) -> str:
    return f"drum-kits/raw/{sample_id}.wav"


def s3_key_for_encrypted_drum_sample(sample_id: str) -> str:
    return f"drum-kits/encrypted/{sample_id}.wav.enc"


def s3_key_for_drum_sample_preview(sample_id: str) -> str:
    return f"drum-kits/previews/{sample_id}_preview.mp3"


def s3_key_for_drum_kit_thumbnail(kit_id: str, ext: str = "jpg", digest: str | None = None) -> str:
    return _thumbnail_key("drum-kits/thumbnails", kit_id, ext, digest)


def s3_key_for_broadcast_image(image_id: str, ext: str, digest: str) -> str:
    return f"broadcasts/images/{image_id}_{digest}.{ext}"
