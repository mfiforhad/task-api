from typing import Any


class AppError(Exception):
    status_code = 400
    code = "app_error"
    title = "Application error"

    def __init__(
        self,
        detail: str,
        *,
        extensions: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.detail = detail
        self.extensions = extensions or {}
        self.headers = headers or {}
        super().__init__(detail)


class BadRequestError(AppError):
    status_code = 400
    code = "bad_request"
    title = "Bad request"


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthorized"
    title = "Unauthorized"


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"
    title = "Forbidden"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    title = "Not found"


class LockedError(AppError):
    status_code = 423
    code = "account_locked"
    title = "Account locked"


class TooManyRequestsError(AppError):
    status_code = 429
    code = "rate_limited"
    title = "Too many requests"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    title = "Conflict"


class IdempotencyConflictError(ConflictError):
    code = "idempotency_conflict"
    title = "Idempotency conflict"


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    title = "Payload too large"
