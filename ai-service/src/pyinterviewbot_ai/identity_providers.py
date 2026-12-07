"""Built-in identity verification through an external provider.

The provider does the document and selfie checks; this service never sees
the images or the person's document data. It only creates a verification
session, hands the candidate the provider's link, and records the decision
the provider sends back to a signed webhook.

Supported provider: ``veriff`` (set ``PYINTERVIEWBOT_IDV_PROVIDER=veriff``).

- ``VERIFF_API_KEY``: sent as ``X-AUTH-CLIENT``.
- ``VERIFF_SHARED_SECRET``: verifies the decision webhook's
  ``X-HMAC-SIGNATURE`` (hex HMAC-SHA256 of the raw body).
- ``VERIFF_BASE_URL``: the API host shown in the provider's customer portal.
  There is deliberately no default, because the provider changes hosts.
- ``PYINTERVIEWBOT_IDV_RETURN_URL`` (optional): where the candidate lands
  after verifying.

Point the provider's decision webhook at ``POST /integrations/identity/veriff``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx

from . import db, recruiting_store, webhooks

logger = logging.getLogger(__name__)

TIMEOUT_S = 15.0
# Tests inject an httpx transport here.
transport: httpx.AsyncBaseTransport | None = None

DECISION_MAP = {
    "approved": "verified",
    "declined": "failed",
    "resubmission_requested": "pending",
    "review": "pending",
    "expired": "incomplete",
    "abandoned": "incomplete",
}


class IdentityProviderError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        """Carry the HTTP status the API should answer with."""
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class VeriffConfig:
    api_key: str
    shared_secret: str
    base_url: str
    return_url: str | None


def configured_provider() -> str | None:
    value = os.environ.get("PYINTERVIEWBOT_IDV_PROVIDER", "").strip().lower()
    return value or None


def veriff_config() -> VeriffConfig:
    api_key = os.environ.get("VERIFF_API_KEY", "").strip()
    secret = os.environ.get("VERIFF_SHARED_SECRET", "").strip()
    base = os.environ.get("VERIFF_BASE_URL", "").strip().rstrip("/")
    if not (api_key and secret and base):
        raise IdentityProviderError(
            "identity verification needs VERIFF_API_KEY, VERIFF_SHARED_SECRET and "
            "VERIFF_BASE_URL",
            503,
        )
    if not base.startswith("https://"):
        raise IdentityProviderError("VERIFF_BASE_URL must be an https url", 503)
    return VeriffConfig(
        api_key, secret, base, os.environ.get("PYINTERVIEWBOT_IDV_RETURN_URL")
    )


async def start_verification(
    session_id: UUID, row: Any, requested_by: str
) -> dict[str, str]:
    if configured_provider() != "veriff":
        raise IdentityProviderError(
            "no identity provider is configured (set PYINTERVIEWBOT_IDV_PROVIDER)", 503
        )
    config = veriff_config()
    reference = f"idv_{uuid4().hex}"
    verification: dict[str, Any] = {"vendorData": reference}
    if config.return_url:
        verification["callback"] = config.return_url
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport) as client:
            response = await client.post(
                f"{config.base_url}/v1/sessions",
                json={"verification": verification},
                headers={
                    "X-AUTH-CLIENT": config.api_key,
                    "content-type": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        raise IdentityProviderError(
            f"identity provider unreachable: {exc}", 502
        ) from exc
    if response.status_code >= 300:
        raise IdentityProviderError(
            f"identity provider refused the request ({response.status_code})", 502
        )
    body = response.json().get("verification") or {}
    url, provider_id = body.get("url"), body.get("id")
    if not url or not provider_id:
        raise IdentityProviderError(
            "identity provider response had no session url", 502
        )
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO identity_requests (reference, session_id, provider, "
            "provider_session_id, verification_url, status, requested_by, created_at) "
            "VALUES (?, ?, 'veriff', ?, ?, 'pending', ?, ?)",
            (reference, str(session_id), provider_id, url, requested_by, db._now()),
        )
        await conn.commit()
    await recruiting_store.add_identity_check(
        session_id,
        {
            "provider": "veriff",
            "status": "pending",
            "reference": reference,
            "detail": "verification link created",
            "recorded_by": requested_by,
        },
    )
    return {"reference": reference, "verification_url": url, "status": "pending"}


async def latest_request(session_id: UUID) -> dict[str, str] | None:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT reference, status, verification_url FROM identity_requests "
            "WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
            (str(session_id),),
        )
        found = await cursor.fetchone()
    if found is None:
        return None
    return {"reference": found[0], "status": found[1], "verification_url": found[2]}


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


async def handle_veriff_decision(
    body: bytes, headers: dict[str, str]
) -> dict[str, str]:
    config = veriff_config()
    if not verify_signature(
        config.shared_secret, body, headers.get("x-hmac-signature")
    ):
        raise IdentityProviderError("invalid signature", 401)
    client = headers.get("x-auth-client")
    if client is not None and not hmac.compare_digest(client, config.api_key):
        raise IdentityProviderError("invalid client", 401)
    try:
        verification = json.loads(body).get("verification") or {}
    except (ValueError, AttributeError) as exc:
        raise IdentityProviderError("malformed decision payload", 400) from exc
    reference = verification.get("vendorData")
    decision = verification.get("status")
    status = DECISION_MAP.get(str(decision))
    if not reference or status is None:
        raise IdentityProviderError(
            "decision payload lacks vendorData or a known status", 400
        )
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT session_id FROM identity_requests WHERE reference = ?", (reference,)
        )
        found = await cursor.fetchone()
        if found is None:
            # Unknown reference: acknowledge so the provider stops retrying.
            logger.warning("identity decision for unknown reference")
            return {"recorded": "false"}
        await conn.execute(
            "UPDATE identity_requests SET status = ?, decided_at = ? WHERE reference = ?",
            (status, db._now(), reference),
        )
        await conn.commit()
    session_id = UUID(found[0])
    # Only the decision and its machine-readable code are kept: no document
    # numbers, names, dates of birth or images.
    detail = f"provider decision: {decision}"
    if verification.get("code") is not None:
        detail += f" (code {verification.get('code')})"
    await recruiting_store.add_identity_check(
        session_id,
        {
            "provider": "veriff",
            "status": status,
            "reference": reference,
            "detail": detail,
            "recorded_by": "provider:veriff",
        },
    )
    row = await db.get_session_row(session_id)
    if row is not None:
        await webhooks.emit_safely(
            row["owner_subject"],
            "integrity.identity_recorded",
            webhooks.session_payload(row, identity_status=status, provider="veriff"),
        )
    return {"recorded": "true", "status": status}


__all__ = [
    "DECISION_MAP",
    "IdentityProviderError",
    "configured_provider",
    "handle_veriff_decision",
    "latest_request",
    "start_verification",
    "verify_signature",
]
