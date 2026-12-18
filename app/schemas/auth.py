from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

MIN_PASSWORD_LENGTH = 12


class RegisterRequest(BaseModel):
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=100)
    full_name: str | None = Field(default=None, max_length=100)
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=128)

    @field_validator("display_name")
    @classmethod
    def display_name_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("display_name cannot be blank")
        return value

    @field_validator("display_name", "full_name")
    @classmethod
    def text_must_not_contain_nul(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("must not contain NUL characters")
        return value

    @field_validator("password")
    @classmethod
    def password_must_have_letters_and_numbers(cls, value: str) -> str:
        if not any(char.isalpha() for char in value):
            raise ValueError("password must contain at least one letter")
        if not any(char.isdigit() for char in value):
            raise ValueError("password must contain at least one digit")
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class ReauthenticateRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)
    mfa_code: str | None = Field(default=None, min_length=6, max_length=64)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    email_verified: bool = False


class RefreshRequest(BaseModel):
    refresh_token: str | None = None


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=16, max_length=256)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=16, max_length=256)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=128)

    @field_validator("new_password")
    @classmethod
    def password_must_have_letters_and_numbers(cls, value: str) -> str:
        if not any(char.isalpha() for char in value):
            raise ValueError("password must contain at least one letter")
        if not any(char.isdigit() for char in value):
            raise ValueError("password must contain at least one digit")
        return value


class MessageResponse(BaseModel):
    message: str


class MeResponse(BaseModel):
    id: UUID
    email: EmailStr
    display_name: str
    full_name: str | None
    role: str
    is_verified: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
