"""Synthetic signing vectors adapted from Pelocore, Apache-2.0.

Upstream revision 36927a7b26b2f6afd00460380ac1aa00d8e56673.
Copyright Pelocore contributors. See third_party/pelocore/LICENSE.
"""

from intervalssync.coros_upload_primitives import S3Credentials, sigv4_authorization


def test_sigv4_golden_vector() -> None:
    creds = S3Credentials(
        access_key_id="AKIDEXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG+bPxRiCYEXAMPLEKEY",
        session_token="",
        region="us-west-2",
        bucket="test-bucket",
    )
    auth = sigv4_authorization(
        creds,
        method="PUT",
        host="test-bucket.s3.us-west-2.amazonaws.com",
        key="fit_zip/user-1/abcdef.zip",
        payload_hash="2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        amz_date="20240115T123456Z",
    )
    assert (
        "Signature=0a522294b0ad6389f4efd2a01854b358fa5d58c67d9700a77e3a162e9db195d7" in auth
    )
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date" in auth


def test_sigv4_with_session_token_signs_security_token() -> None:
    creds = S3Credentials(
        access_key_id="AKIDEXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG+bPxRiCYEXAMPLEKEY",
        session_token="SESSION",
        region="us-west-2",
        bucket="test-bucket",
    )
    auth = sigv4_authorization(
        creds,
        method="PUT",
        host="test-bucket.s3.us-west-2.amazonaws.com",
        key="k.zip",
        payload_hash="2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        amz_date="20240115T123456Z",
    )
    assert ";x-amz-security-token" in auth.split("SignedHeaders=")[1].split(",")[0]
