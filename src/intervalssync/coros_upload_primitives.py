"""COROS upload ZIP and SigV4 helpers adapted from Pelocore.

Upstream revision 36927a7b26b2f6afd00460380ac1aa00d8e56673.
Copyright Pelocore contributors. Licensed under Apache-2.0, see
third_party/pelocore/LICENSE. Modified to isolate the archive and signing
helpers from Pelocore's client, authentication, and scheduler.
"""

import hashlib
import hmac
from dataclasses import dataclass
from urllib.parse import quote


@dataclass(frozen=True, repr=False)
class S3Credentials:
    access_key_id: str
    secret_access_key: str
    session_token: str
    region: str
    bucket: str


def build_upload_zip(content: bytes, md5_digest: str, filename: str) -> bytes:
    """Wrap ``content`` in the ZIP layout COROS expects: ``{md5}/{filename}``.

    Uses ``ZIP_STORED`` (no compression) and a fixed 1980 timestamp so output
    is deterministic for identical FIT bytes.
    """
    import io
    import zipfile

    buffer = io.BytesIO()
    date_time = (1980, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in ((f"{md5_digest}/", b""), (f"{md5_digest}/{filename}", content)):
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.compress_type = zipfile.ZIP_STORED
            if name.endswith("/"):
                info.external_attr = 0x10 << 16
            zf.writestr(info, data)
    return buffer.getvalue()


def _uri_encode(path: str) -> str:
    return "/".join(quote(segment, safe="") for segment in path.split("/"))


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def sigv4_authorization(
    creds: S3Credentials,
    *,
    method: str,
    host: str,
    key: str,
    payload_hash: str,
    amz_date: str,
    content_type: str = "application/zip",
) -> str:
    """Build the SigV4 ``Authorization`` header for an S3 PUT (pure, testable)."""
    encoded_key = _uri_encode(key)
    token_header = f"x-amz-security-token:{creds.session_token}\n" if creds.session_token else ""
    signed_headers = (
        "content-type;host;x-amz-content-sha256;x-amz-date"
        + (";x-amz-security-token" if creds.session_token else "")
    )
    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
        + token_header
    )
    canonical_request = "\n".join(
        [method, f"/{encoded_key}", "", canonical_headers, signed_headers, payload_hash]
    )
    scope = f"{amz_date[:8]}/{creds.region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    k_date = _hmac(f"AWS4{creds.secret_access_key}".encode(), amz_date[:8])
    k_region = _hmac(k_date, creds.region)
    k_service = _hmac(k_region, "s3")
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={creds.access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
