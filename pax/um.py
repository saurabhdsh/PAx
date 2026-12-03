"""UM platform connector: signed webhooks out, determinations in.

Out:  every case change is written to the CaseStore outbox in the same
      transaction as the change, then delivered here with retries. Delivery is
      at-least-once; receivers deduplicate on `X-PAx-Event-Id`.

      POST <PAX_UM_WEBHOOK_URL>
      X-PAx-Event: case.created | case.updated | case.determined
      X-PAx-Event-Id: <outbox sequence>
      X-PAx-Timestamp: <unix seconds>
      X-PAx-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>" with PAX_UM_WEBHOOK_SECRET>

In:   the UM platform posts the reviewer's determination to
      POST /v1/cases/{case_id}/determination  (role um:decide)

Standard library only.
"""
from __future__ import annotations

import hashlib
import hmac
import time
import urllib.request
from typing import Callable

from .cases import CaseStore


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify(secret: str, timestamp: str, body: bytes, signature: str, tolerance_s: int = 300) -> bool:
    """For receivers: check the signature and reject stale timestamps (replay protection)."""
    try:
        if abs(time.time() - int(timestamp)) > tolerance_s:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)


class WebhookNotifier:
    def __init__(self, url: str, secret: str, timeout: float = 10.0):
        if not secret:
            raise ValueError("a webhook secret is required")
        self.url, self.secret, self.timeout = url, secret, timeout

    def send(self, event_id: int, event: str, body: bytes) -> None:
        ts = str(int(time.time()))
        req = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-PAx-Event": event, "X-PAx-Event-Id": str(event_id),
            "X-PAx-Timestamp": ts, "X-PAx-Signature": sign(self.secret, ts, body)})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"webhook returned HTTP {resp.status}")


def deliver_pending(store: CaseStore, send: Callable[[int, str, bytes], None], limit: int = 50,
                    max_attempts: int = 10) -> dict[str, int]:
    """Deliver queued case events in order. A failure stops the batch so ordering holds."""
    sent = failed = 0
    for ev in store.pending_events(limit, max_attempts):
        try:
            send(ev["seq"], ev["event"], ev["payload"].encode())
        except Exception as e:  # network, HTTP error, receiver down
            store.mark_event(ev["seq"], False, f"{type(e).__name__}: {e}")
            failed += 1
            break
        store.mark_event(ev["seq"], True)
        sent += 1
    return {"sent": sent, "failed": failed}


__all__ = ["WebhookNotifier", "deliver_pending", "sign", "verify"]
