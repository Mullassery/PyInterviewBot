"""Signed outbound webhooks: how an ATS or automation tool hears about events.

Events are queued in ``webhook_deliveries`` (an outbox) and delivered with
retries and exponential backoff, so a slow or failing receiver never blocks
an interview. Each request carries:

- ``X-PyInterviewBot-Event``: the event name
- ``X-PyInterviewBot-Delivery``: a unique delivery id (receivers dedupe on it)
- ``X-PyInterviewBot-Signature``: ``t=<unix>,v1=<hex>`` where ``v1`` is
  HMAC-SHA256 over ``"<t>.<raw body>"`` with the subscription secret

Payloads carry identifiers, stage and summary metrics only: never transcript
text, code or integrity event detail.

Targets must be ``https`` and must not resolve to private, loopback,
link-local or reserved addresses (checked at subscribe time and again at
delivery, against DNS rebinding). ``PYINTERVIEWBOT_ALLOW_INSECURE_WEBHOOKS=1``
relaxes both for local development.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx

from . import recruiting_store

logger = logging.getLogger(__name__)

EVENTS = frozenset(
    {
        "session.started",
        "session.completed",
        "review.recorded",
        "candidate.stage_changed",
        "assessment.submitted",
        "integrity.identity_recorded",
    }
)
MAX_ATTEMPTS = 6
BASE_BACKOFF_S = 30
TIMEOUT_S = 10.0

# Tests inject an httpx transport here.
transport: httpx.AsyncBaseTransport | None = None


class WebhookError(ValueError):
    pass


def _insecure_allowed() -> bool:
    return os.environ.get("PYINTERVIEWBOT_ALLOW_INSECURE_WEBHOOKS", "").strip() in {
        "1",
        "true",
        "yes",
    }


def _public_address(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            return False
    return bool(infos)


def validate_target(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise WebhookError("webhook url must be an absolute http(s) url")
    if parsed.username or parsed.password:
        raise WebhookError("webhook url must not embed credentials")
    if _insecure_allowed():
        return
    if parsed.scheme != "https":
        raise WebhookError("webhook url must use https")
    if not _public_address(parsed.hostname):
        raise WebhookError("webhook url must resolve to a public address")


def sign(secret: str, timestamp: int, body: bytes) -> str:
    digest = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify(secret: str, header: str, body: bytes, tolerance_s: int = 300) -> bool:
    """Verify a signature header; a reference implementation for receivers."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp = int(parts["t"])
    except (KeyError, ValueError):
        return False
    if abs(time.time() - timestamp) > tolerance_s:
        return False
    expected = sign(secret, timestamp, body).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))


async def subscribe(tenant_subject: str, url: str, events: list[str]) -> dict[str, Any]:
    unknown = sorted(set(events) - EVENTS)
    if unknown:
        raise WebhookError(f"unknown events {unknown}; available: {sorted(EVENTS)}")
    await asyncio.to_thread(validate_target, url)
    secret = "whsec_" + secrets.token_urlsafe(32)
    subscription_id = await recruiting_store.create_subscription(
        tenant_subject, url, events, secret
    )
    # The secret is returned once, at creation.
    return {"id": subscription_id, "url": url, "events": sorted(events), "secret": secret}


def session_payload(row: Any, **extra: Any) -> dict[str, Any]:
    keys = row.keys() if hasattr(row, "keys") else []

    def value(name: str) -> Any:
        return row[name] if name in keys else None

    payload = {
        "session_id": value("id"),
        "template_id": value("template_id"),
        "pipeline_stage": value("pipeline_stage"),
        "ats": {
            "system": value("ats_system"),
            "candidate_id": value("ats_candidate_id"),
            "application_id": value("ats_application_id"),
        },
    }
    payload.update(extra)
    return payload


async def emit(tenant_subject: str, event: str, data: dict[str, Any]) -> list[str]:
    if event not in EVENTS:
        raise WebhookError(f"unknown event '{event}'")
    subscriptions = await recruiting_store.list_subscriptions(tenant_subject, active_only=True)
    envelope = {
        "event": event,
        "occurred_at": datetime.now(UTC).isoformat(),
        "data": data,
    }
    delivery_ids = [
        await recruiting_store.enqueue_delivery(sub["id"], tenant_subject, event, envelope)
        for sub in subscriptions
        if event in sub["events"]
    ]
    from . import ats_connectors  # local import: ats_connectors is a sibling consumer

    ats_job = await ats_connectors.enqueue(tenant_subject, event, data)
    auto = os.environ.get("PYINTERVIEWBOT_WEBHOOK_DISPATCH", "auto") == "auto"
    if delivery_ids and auto:
        _schedule_dispatch()
    if ats_job and auto:
        ats_connectors.schedule_dispatch()
    return delivery_ids


async def emit_safely(tenant_subject: str, event: str, data: dict[str, Any]) -> None:
    """Emit without ever failing the caller's request."""
    try:
        await emit(tenant_subject, event, data)
    except Exception:
        logger.exception("failed to enqueue webhook event %s", event)


_background: set[asyncio.Task[Any]] = set()


def _schedule_dispatch() -> None:
    try:
        task = asyncio.get_running_loop().create_task(dispatch_due())
    except RuntimeError:
        return
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _deliver(delivery: dict[str, Any]) -> tuple[bool, int | None, str | None]:
    if not delivery["active"]:
        return False, None, "subscription inactive"
    try:
        await asyncio.to_thread(validate_target, delivery["url"])
    except WebhookError as exc:
        return False, None, str(exc)
    body = json.dumps(
        {"id": delivery["id"], **json.loads(delivery["payload_json"])},
        separators=(",", ":"),
    ).encode()
    timestamp = int(time.time())
    headers = {
        "content-type": "application/json",
        "user-agent": "PyInterviewBot-Webhooks/1",
        "x-pyinterviewbot-event": delivery["event"],
        "x-pyinterviewbot-delivery": delivery["id"],
        "x-pyinterviewbot-signature": sign(delivery["secret"], timestamp, body),
    }
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT_S, transport=transport, follow_redirects=False
        ) as client:
            response = await client.post(delivery["url"], content=body, headers=headers)
    except httpx.HTTPError as exc:
        return False, None, f"{type(exc).__name__}: {exc}"[:300]
    if 200 <= response.status_code < 300:
        return True, response.status_code, None
    return False, response.status_code, f"receiver returned {response.status_code}"


async def dispatch_due(limit: int = 50) -> dict[str, int]:
    now = datetime.now(UTC)
    counts = {"delivered": 0, "retrying": 0, "failed": 0}
    for delivery in await recruiting_store.due_deliveries(now.isoformat(), limit):
        ok, status, error = await _deliver(delivery)
        attempts = int(delivery["attempts"]) + 1
        if ok:
            await recruiting_store.update_delivery(
                delivery["id"],
                status="delivered",
                attempts=attempts,
                response_status=status,
                last_error=None,
                delivered_at=datetime.now(UTC).isoformat(),
            )
            counts["delivered"] += 1
            continue
        final = attempts >= MAX_ATTEMPTS or error == "subscription inactive"
        backoff = timedelta(seconds=BASE_BACKOFF_S * (2 ** (attempts - 1)))
        await recruiting_store.update_delivery(
            delivery["id"],
            status="failed" if final else "pending",
            attempts=attempts,
            response_status=status,
            last_error=error,
            next_attempt_at=(now + backoff).isoformat(),
        )
        counts["failed" if final else "retrying"] += 1
    return counts


async def dispatch_loop(interval_s: float) -> None:  # pragma: no cover - timing loop
    from . import ats_connectors

    while True:
        try:
            await dispatch_due()
            await ats_connectors.dispatch_due()
        except Exception:
            logger.exception("webhook dispatch pass failed")
        await asyncio.sleep(interval_s)


__all__ = [
    "EVENTS",
    "WebhookError",
    "dispatch_due",
    "dispatch_loop",
    "emit",
    "emit_safely",
    "session_payload",
    "sign",
    "subscribe",
    "validate_target",
    "verify",
]
