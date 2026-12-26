"""AWS Signature Version 4 signing with the standard library only.

botocore ships in the Lambda runtime and could do this, but a stdlib
signer keeps one identical code path locally and in Lambda, and the
algorithm is small. test_spike.py verifies byte-identical signatures
against botocore's SigV4Auth when botocore is available.

Credentials are passed in by the caller (from environment / Lambda
execution role). Nothing here logs or returns secret material.
"""
from __future__ import annotations  # `dict | None` hints on Python 3.9 (local) and 3.12 (Lambda)

import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign_request(method: str, url: str, body: bytes, *,
                 access_key: str, secret_key: str, session_token: str = "",
                 region: str, service: str = "aps",
                 extra_headers: dict | None = None,
                 now: datetime | None = None) -> dict:
    """Return headers to add to the request (Authorization, X-Amz-Date, ...)."""
    now = now or datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    parts = urlsplit(url)

    headers = {"host": parts.netloc, "x-amz-date": amz_date}
    if session_token:
        headers["x-amz-security-token"] = session_token
    signed_names = sorted(headers)
    canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in signed_names)
    signed_headers = ";".join(signed_names)

    canonical_uri = quote(parts.path or "/", safe="/~")
    canonical_query = "&".join(sorted(parts.query.split("&"))) if parts.query else ""
    payload_hash = hashlib.sha256(body).hexdigest()
    canonical_request = "\n".join([
        method.upper(), canonical_uri, canonical_query,
        canonical_headers, signed_headers, payload_hash,
    ])

    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])

    k_date = _hmac(("AWS4" + secret_key).encode(), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()

    out = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "X-Amz-Date": amz_date,
    }
    if session_token:
        out["X-Amz-Security-Token"] = session_token
    if extra_headers:
        out.update(extra_headers)
    return out
