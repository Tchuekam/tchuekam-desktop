"""Inbound auth comparisons must be constant-time and fail closed.

Every inbound signature/secret check in ``gateway/platforms`` is the only
thing standing between an anonymous HTTP request and an agent run. Two of
them compared secrets with a plain ``!=``:

* ``wecom_crypto.WXBizMsgCrypt.decrypt`` — the SHA-1 ``msg_signature`` gate
  on the WeCom callback.
* ``bluebubbles._handle_webhook`` — the shared-password gate.

``!=`` on str short-circuits at the first differing byte, leaking how much of
the digest an attacker has guessed; ``hmac.compare_digest`` does not. The rest
of the package (webhook.py, feishu.py, msgraph_webhook.py, sms.py,
api_server.py) already used ``compare_digest``, so these two were the outliers.

The subtle part is the empty-secret case: ``compare_digest("", "")`` is True,
so naively swapping the operator turns an unconfigured adapter into an open
agent-dispatch endpoint. These tests pin both properties — constant-time
compare AND fail-closed on a missing secret.
"""

import hmac
import hashlib

import pytest


# ---------------------------------------------------------------------------
# WeCom callback signature gate
# ---------------------------------------------------------------------------

AES_KEY = "a" * 43  # encoding_aes_key must be exactly 43 chars


def _crypt(token="tok"):
    from gateway.platforms.wecom_crypto import WXBizMsgCrypt

    return WXBizMsgCrypt(token=token, encoding_aes_key=AES_KEY, receive_id="corp1")


def _sig(token, timestamp, nonce, encrypt):
    return hashlib.sha1(
        "".join(sorted([token, timestamp, nonce, encrypt])).encode("utf-8")
    ).hexdigest()


class TestWeComSignatureGate:
    def test_wrong_signature_is_rejected(self):
        from gateway.platforms.wecom_crypto import SignatureError

        c = _crypt()
        with pytest.raises(SignatureError):
            c.decrypt("0" * 40, "1700000000", "nonce", "cipher")

    def test_empty_signature_is_rejected(self):
        """A real digest is never empty, so "" must not match."""
        from gateway.platforms.wecom_crypto import SignatureError

        c = _crypt()
        for bogus in ("", None):
            with pytest.raises(SignatureError):
                c.decrypt(bogus, "1700000000", "nonce", "cipher")

    def test_non_ascii_signature_rejects_instead_of_crashing(self):
        """msg_signature is attacker-controlled; a TypeError would be a 500.

        ``hmac.compare_digest`` raises TypeError on non-ASCII str input, so the
        comparison must encode to bytes first.
        """
        from gateway.platforms.wecom_crypto import SignatureError

        c = _crypt()
        with pytest.raises(SignatureError):
            c.decrypt("é" * 40, "1700000000", "nonce", "cipher")

    def test_correct_signature_passes_the_gate(self):
        """A valid signature must get past the check (and fail later, on decrypt).

        Proves the constant-time swap didn't break the happy path: the payload
        is not real ciphertext, so it must fail with DecryptError — NOT
        SignatureError.
        """
        from gateway.platforms.wecom_crypto import DecryptError

        c = _crypt()
        ts, nonce, encrypt = "1700000000", "nonce", "not-real-ciphertext"
        good = _sig("tok", ts, nonce, encrypt)
        with pytest.raises(DecryptError):
            c.decrypt(good, ts, nonce, encrypt)

    def test_uses_constant_time_compare(self):
        """Source-level guard against a regression back to ``!=``."""
        import inspect

        from gateway.platforms import wecom_crypto

        src = inspect.getsource(wecom_crypto.WXBizMsgCrypt.decrypt)
        assert "compare_digest" in src, (
            "WeCom signature gate must use hmac.compare_digest"
        )
        assert "!= msg_signature" not in src


# ---------------------------------------------------------------------------
# BlueBubbles shared-password gate
# ---------------------------------------------------------------------------

class _FakeRequest:
    def __init__(self, password=None):
        self.query = {} if password is None else {"password": password}
        self.headers = {}

    async def read(self):
        return b"{}"


def _adapter(password):
    """Build a BlueBubbles adapter without running connect()."""
    from gateway.config import PlatformConfig
    from gateway.platforms.bluebubbles import BlueBubblesAdapter

    cfg = PlatformConfig(
        enabled=True,
        extra={"password": password, "server_url": "http://localhost:1234"},
    )
    return BlueBubblesAdapter(cfg)


@pytest.mark.asyncio
class TestBlueBubblesPasswordGate:
    async def test_empty_password_rejects_credentialless_request(self):
        """The regression that a naive compare_digest swap would introduce.

        compare_digest("", "") is True, so an adapter with no password
        configured would authenticate a request that sends no password at all.
        """
        pytest.importorskip("aiohttp")
        adapter = _adapter("")
        resp = await adapter._handle_webhook(_FakeRequest(password=None))
        assert resp.status == 401

    async def test_empty_password_rejects_empty_credential(self):
        pytest.importorskip("aiohttp")
        adapter = _adapter("")
        resp = await adapter._handle_webhook(_FakeRequest(password=""))
        assert resp.status == 401

    async def test_wrong_password_is_rejected(self):
        pytest.importorskip("aiohttp")
        adapter = _adapter("s3cret")
        resp = await adapter._handle_webhook(_FakeRequest(password="wrong"))
        assert resp.status == 401

    async def test_non_ascii_credential_rejects_instead_of_crashing(self):
        pytest.importorskip("aiohttp")
        adapter = _adapter("s3cret")
        resp = await adapter._handle_webhook(_FakeRequest(password="pédale"))
        assert resp.status == 401

    async def test_uses_constant_time_compare(self):
        import inspect

        from gateway.platforms.bluebubbles import BlueBubblesAdapter

        src = inspect.getsource(BlueBubblesAdapter._handle_webhook)
        assert "compare_digest" in src
        assert "token != self.password" not in src
