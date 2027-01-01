"""Optional durable job queue integration using Upstash QStash REST API."""

import base64
import hashlib
import hmac
import json
import logging
import os
from typing import Any

import jwt
import requests

logger = logging.getLogger(__name__)
DEFAULT_QSTASH_URL = "https://qstash.upstash.io"
DEFAULT_QSTASH_RETRIES = 2


class QueueUnavailable(RuntimeError):
    """Configured durable queue could not accept a job."""


class QStashQueue:
    def __init__(self) -> None:
        self.url = os.getenv("QSTASH_URL", DEFAULT_QSTASH_URL).rstrip("/")
        self.token = os.getenv("QSTASH_TOKEN", "").strip()
        self.worker_url = os.getenv("QSTASH_WORKER_URL", "").strip()
        self.failure_callback_url = os.getenv("QSTASH_FAILURE_CALLBACK_URL", "").strip()
        self.timeout = os.getenv("QSTASH_TIMEOUT", "").strip()
        self.configured = bool(self.token or self.worker_url)
        self.enabled = bool(self.token and self.worker_url)

    def _retries(self) -> int:
        raw = os.getenv("QSTASH_RETRIES", str(DEFAULT_QSTASH_RETRIES)).strip()
        try:
            value = int(raw)
        except ValueError:
            return DEFAULT_QSTASH_RETRIES
        return max(0, min(value, 5))

    def enqueue(
        self,
        payload: dict[str, Any],
        *,
        deduplication_id: str | None = None,
        delay_seconds: int | None = None,
    ) -> str:
        if not self.enabled or not self.url.startswith("https://") or not self.worker_url.startswith("https://"):
            raise QueueUnavailable("Incomplete or insecure QStash configuration")
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Upstash-Retries": str(self._retries()),
        }
        if deduplication_id:
            headers["Upstash-Deduplication-Id"] = deduplication_id
        if isinstance(delay_seconds, int) and not isinstance(delay_seconds, bool) and delay_seconds > 0:
            headers["Upstash-Delay"] = f"{min(delay_seconds, 600)}s"
        if self.failure_callback_url:
            if not self.failure_callback_url.startswith("https://"):
                raise QueueUnavailable("Insecure QStash failure callback URL")
            headers["Upstash-Failure-Callback"] = self.failure_callback_url
        if self.timeout:
            headers["Upstash-Timeout"] = self.timeout
        publish_url = f"{self.url}/v2/publish/{self.worker_url}"
        try:
            response = requests.post(
                publish_url,
                json=payload,
                headers=headers,
                timeout=(2, 5),
                allow_redirects=False,
            )
            response.raise_for_status()
            data = response.json()
            message_id = data.get("messageId") if isinstance(data, dict) else None
            if not isinstance(message_id, str) or not message_id:
                raise ValueError("Missing QStash messageId")
            return message_id
        except (requests.RequestException, ValueError, TypeError) as exc:
            raise QueueUnavailable("Durable queue publish failed") from exc


def _body_sha256_b64url(raw_body: bytes) -> str:
    digest = hashlib.sha256(raw_body).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verify_qstash_signature(
    signature: str | None,
    raw_body: bytes,
    expected_url: str | None = None,
) -> dict[str, Any]:
    """Verify QStash JWT signature against current or next signing key."""
    if not signature:
        raise ValueError("Missing Upstash-Signature header")
    keys = [
        k
        for k in (
            os.getenv("QSTASH_CURRENT_SIGNING_KEY", "").strip(),
            os.getenv("QSTASH_NEXT_SIGNING_KEY", "").strip(),
        )
        if k
    ]
    if not keys:
        raise ValueError("Missing QStash signing keys on server")

    claims: dict[str, Any] | None = None
    last_error: Exception | None = None
    for key in keys:
        try:
            claims = jwt.decode(
                signature,
                key,
                algorithms=["HS256"],
                issuer="Upstash",
                options={"require": ["iss", "sub", "exp", "nbf", "body"]},
            )
            break
        except jwt.PyJWTError as exc:
            last_error = exc
    if claims is None:
        raise ValueError("Invalid QStash signature") from last_error

    if expected_url and claims.get("sub") != expected_url:
        raise ValueError("QStash signature URL mismatch")

    expected_hash = _body_sha256_b64url(raw_body)
    actual_hash = str(claims.get("body") or "").rstrip("=")
    if not hmac.compare_digest(actual_hash, expected_hash):
        raise ValueError("QStash body digest mismatch")
    return claims


def decode_dlq_job_payload(envelope: dict[str, Any]) -> dict[str, Any]:
    """Extract the original job payload from a QStash failure callback body."""
    raw_source = envelope.get("sourceBody")
    if isinstance(raw_source, str) and raw_source:
        try:
            decoded = base64.b64decode(raw_source).decode("utf-8")
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            pass
    if isinstance(envelope.get("repo"), str):
        return envelope
    return {}
