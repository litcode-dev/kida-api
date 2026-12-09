import enum

from pydantic import BaseModel, Field


class UploadPurpose(str, enum.Enum):
    """Target bucket, key prefix, allowed MIME types, and size limit for a presigned upload."""

    broadcast_image = "broadcast_image"
    push_image = "push_image"
    app_cover_image = "app_cover_image"
    app_image = "app_image"
    app_installer = "app_installer"
    thumbnail = "thumbnail"


class PresignUploadRequest(BaseModel):
    purpose: UploadPurpose
    content_type: str = Field(
        min_length=1,
        max_length=120,
        description="MIME type of the file to upload (must match the Content-Type sent in the PUT request).",
    )
    filename: str | None = Field(
        default=None,
        max_length=255,
        description="Original filename (used to preserve the installer filename for `app_installer`).",
    )
    file_size: int | None = Field(
        default=None,
        ge=1,
        description="Optional file size in bytes, validated against the purpose's maximum before signing.",
    )


class PresignUploadResponse(BaseModel):
    upload_url: str
    method: str = "PUT"
    headers: dict[str, str]
    expires_in: int
    s3_key: str
    storage_uri: str
    public_url: str | None = None
    purpose: UploadPurpose
