"""Shared exception types for scu_litget (kept dependency-free so every layer can import them)."""

from __future__ import annotations


class BrowserUnavailableError(RuntimeError):
    """Raised when CloakBrowser (or its kernel) is not installed or cannot start."""


class BrowserBusyError(BrowserUnavailableError):
    """Raised when the persistent browser profile lock is held by another scu-litget process."""


class ScuAuthRequiredError(RuntimeError):
    """Raised when the SCU institutional session is missing/expired and cannot be renewed here.

    `reason` is a stable machine-readable code (for example `captcha_required`,
    `credentials_missing`, `invalid_credentials`) so agents can decide whether a human is needed.
    `retry_after` is set when an automatic retry is intentionally blocked (seconds).
    """

    def __init__(self, message: str, *, reason: str = "", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after = retry_after


class HumanVerificationRequiredError(RuntimeError):
    """Raised when a target site still presents a CAPTCHA/anti-bot challenge after automatic handling.

    The browser layer waits for JS challenges; if the gate remains, the caller can retry with
    `--headed` on a desktop or handle the target manually on a machine with a GUI.
    """

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        reason: str = "",
        http_status: int | None = None,
        browser: str = "cloakbrowser-0.6.5",
    ) -> None:
        super().__init__(message)
        self.url = url
        self.reason = reason
        self.http_status = http_status
        self.browser = browser


class FetchFailedError(RuntimeError):
    """Raised when retrieval fails without an auth or challenge gate, carrying diagnostic metadata."""

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        http_status: int | None = None,
        challenge_type: str | None = None,
        browser: str = "cloakbrowser-0.6.5",
    ) -> None:
        super().__init__(message)
        self.url = url
        self.http_status = http_status
        self.challenge_type = challenge_type
        self.browser = browser
