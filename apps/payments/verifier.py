"""HMAC-SHA256 signature verification and replay-window checking."""

import hashlib
import hmac
import time


def parse_signature_header(header: str) -> tuple[int, str] | None:
    """Parse `t=<unix seconds>,v1=<hex signature>` header."""
    if not header:
        return None
    parts: dict[str, str] = {}
    for piece in header.split(","):
        piece = piece.strip()
        if "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        parts[k.strip()] = v.strip()

    ts_raw = parts.get("t")
    sig = parts.get("v1")
    if not ts_raw or not sig:
        return None
    try:
        ts = int(ts_raw)
    except ValueError:
        return None
    return ts, sig.lower()


def verify_webhook_signature(
    raw_body: bytes,
    header: str,
    secret: str,
    tolerance_seconds: int = 300,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Verify HMAC-SHA256 signature and timestamp freshness.

    Returns (is_valid, error_reason).
    """
    if not secret:
        return False, "Webhook secret is not configured."

    parsed = parse_signature_header(header)
    if parsed is None:
        return False, "Malformed or missing X-Signature header."

    ts, provided_sig = parsed
    current = int(time.time() if now_ts is None else now_ts)
    if abs(current - ts) > tolerance_seconds:
        return False, "Webhook timestamp is outside the allowed replay tolerance window."

    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, provided_sig):
        return False, "Invalid webhook signature."

    return True, ""
