from pydantic import BaseModel, Field


class MfaChallengeResponse(BaseModel):
    mfa_required: bool = True
    mfa_token: str
    expires_in: int = 300


class MfaVerifyRequest(BaseModel):
    mfa_token: str = Field(min_length=20, max_length=4096)
    code: str = Field(min_length=6, max_length=64)


class MfaEnableRequest(BaseModel):
    code: str = Field(min_length=6, max_length=6)


class MfaSetupResponse(BaseModel):
    provisioning_uri: str
