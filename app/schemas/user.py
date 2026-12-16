import uuid
from datetime import datetime
from pydantic import BaseModel, EmailStr, Field, field_validator
from app.models.user import UserRole
from app.utils.email_domains import is_undeliverable_domain


def _check_password_strength(v: str) -> str:
    if len(v) < 8:
        raise ValueError("Password must be at least 8 characters")
    return v


def _check_six_digit_code(v: str) -> str:
    v = v.strip()
    if not (v.isdigit() and len(v) == 6):
        raise ValueError("Code must be 6 digits")
    return v


class UserRegister(BaseModel):
    email: EmailStr
    password: str
    full_name: str = Field(max_length=255)

    @field_validator("email")
    @classmethod
    def email_can_receive_mail(cls, v: str) -> str:
        # The account is unusable until a code sent to this address is entered,
        # so an address on a reserved domain could only ever leave behind an
        # account that never verifies.
        if is_undeliverable_domain(v):
            raise ValueError("Use an email address that can receive mail")
        return v

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        return _check_password_strength(v)


class AdminUserCreate(BaseModel):
    """An account added by an admin. No password: the person sets their own."""

    email: EmailStr
    full_name: str = Field(min_length=1, max_length=255)
    role: UserRole = UserRole.user

    @field_validator("full_name", mode="before")
    @classmethod
    def strip_name(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("email")
    @classmethod
    def email_can_receive_mail(cls, v: str) -> str:
        # The invitation is the person's only way to learn the account exists.
        if is_undeliverable_domain(v):
            raise ValueError("Use an email address that can receive mail")
        return v.lower()


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: UserRole
    avatar_url: str | None = None
    created_at: datetime
    is_suspended: bool = False
    suspension_reason: str | None = None
    is_verified: bool = False

    model_config = {"from_attributes": True}


class VerifyEmailRequest(BaseModel):
    email: EmailStr
    code: str

    @field_validator("code")
    @classmethod
    def code_format(cls, v: str) -> str:
        return _check_six_digit_code(v)


class ResendVerificationRequest(BaseModel):
    email: EmailStr


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    code: str
    new_password: str

    @field_validator("code")
    @classmethod
    def code_format(cls, v: str) -> str:
        return _check_six_digit_code(v)

    @field_validator("new_password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        return _check_password_strength(v)


class SuspendRequest(BaseModel):
    reason: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    #: The user's id; the app passes it to OneSignal.login as the external id.
    user_id: uuid.UUID
    full_name: str
    role: UserRole
    avatar_url: str | None = None
    subscribed_to_newsletter: bool = False


class RefreshRequest(BaseModel):
    refresh_token: str


class OAuthCallbackRequest(BaseModel):
    code: str
    state: str | None = None


class GoogleTokenRequest(BaseModel):
    access_token: str


class AppleTokenRequest(BaseModel):
    identity_token: str
    full_name: str | None = Field(default=None, max_length=255)
    email: str | None = Field(default=None, max_length=255)


class DeleteAccountRequest(BaseModel):
    refresh_token: str | None = None
    # Optional, and kept apart from everything else that is being erased — see
    # AccountDeletionReason. Nobody is made to explain themselves to leave.
    reason: str | None = Field(default=None, max_length=1_000)
    # From a fresh Sign in with Apple the app performs on the way to deleting an
    # Apple account. Exchanged for a token so the Apple link can be revoked —
    # see oauth_service.revoke_apple_sign_in. Ignored for other accounts.
    apple_authorization_code: str | None = Field(default=None, max_length=1_000)

    @field_validator("reason", mode="before")
    @classmethod
    def strip_reason(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value


class DeletionRequestCreate(BaseModel):
    """Start the out-of-app deletion route for an address."""

    email: EmailStr


class DeletionRequestConfirm(BaseModel):
    """Redeem the signed link mailed by :class:`DeletionRequestCreate`."""

    token: str
    reason: str | None = Field(default=None, max_length=1_000)

    @field_validator("reason", mode="before")
    @classmethod
    def strip_reason(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value
