from __future__ import annotations


class AuthError(Exception):
    """Authentication failed."""


class LoginRejected(AuthError):
    """Medicover reported invalid credentials or a temporary sign-in block."""


class ReauthRequired(AuthError):
    """The account needs user intervention before it can recover its session."""


class MfaRequired(Exception):
    """MFA is required — holds interim context for async_submit_mfa."""

    def __init__(self, mfa_code_id: str, csrf: str, return_url: str) -> None:
        self.mfa_code_id = mfa_code_id
        self.csrf = csrf
        self.return_url = return_url


class InvalidGrant(Exception):
    """Refresh token is invalid or expired."""


class ApiError(Exception):
    """Generic Medicover API error."""


class BookingError(ApiError):
    """Sanitized booking failure, without medical data or server response text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
