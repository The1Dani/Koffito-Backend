import base64

from koffito.auth import totp

# RFC 6238 appendix B, SHA-1 seed "12345678901234567890" (8-digit codes, last 6 digits here).
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()
VECTORS = {59: "94287082", 1111111109: "07081804", 1234567890: "89005924", 2000000000: "69279037"}


def test_rfc_6238_vectors():
    for t, code in VECTORS.items():
        assert totp.code_at(RFC_SECRET, t // 30) == code[-6:]


def test_matching_step_accepts_drift_and_rejects_replay():
    now = 1234567890
    step = now // 30
    code = totp.code_at(RFC_SECRET, step - 1)
    assert totp.matching_step(RFC_SECRET, code, after=None, now=now) == step - 1
    assert totp.matching_step(RFC_SECRET, code, after=step - 1, now=now) is None
    assert totp.matching_step(RFC_SECRET, "12345", after=None, now=now) is None
    assert (
        totp.matching_step(RFC_SECRET, totp.code_at(RFC_SECRET, step - 5), after=None, now=now)
        is None
    )


def test_secret_round_trips_encrypted():
    secret = totp.new_secret()
    blob = totp.encrypt(secret, "master")
    assert secret not in blob
    assert totp.decrypt(blob, "master") == secret
