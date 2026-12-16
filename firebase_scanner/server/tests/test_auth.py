"""Unit tests for auth.py — token verification and role gating."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from unittest.mock import MagicMock, patch
from fastapi import HTTPException

import auth


@pytest.fixture(autouse=True)
def _fresh_user_cache():
    auth.forget_user()
    yield
    auth.forget_user()


# ---------------------------------------------------------------------------
# _allowed: env var parsing
# ---------------------------------------------------------------------------
class TestAllowed:
    def test_empty_env(self, monkeypatch):
        monkeypatch.delenv("ALLOWED_EMAILS", raising=False)
        assert auth._allowed() == set()

    def test_single_email(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "user@test.com")
        assert auth._allowed() == {"user@test.com"}

    def test_multiple_emails(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "a@test.com, B@test.com,  c@test.com  ")
        result = auth._allowed()
        assert result == {"a@test.com", "b@test.com", "c@test.com"}

    def test_lowercased(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "Admin@Test.COM")
        assert auth._allowed() == {"admin@test.com"}

    def test_empty_entries_ignored(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "a@test.com,,, ,b@test.com")
        assert auth._allowed() == {"a@test.com", "b@test.com"}


# ---------------------------------------------------------------------------
# verify_token
# ---------------------------------------------------------------------------
class TestVerifyToken:
    @pytest.mark.asyncio
    async def test_missing_token_raises_401(self):
        with pytest.raises(HTTPException) as exc_info:
            auth.verify_token("")
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_no_bearer_prefix_raises_401(self):
        with pytest.raises(HTTPException) as exc_info:
            auth.verify_token("Token abc123")
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_invalid_token_raises_401(self):
        with patch("auth.store") as mock_store, \
             patch("auth.fb_auth") as mock_fb:
            mock_store._init = MagicMock()
            mock_fb.verify_id_token.side_effect = Exception("invalid")
            with pytest.raises(HTTPException) as exc_info:
                auth.verify_token("Bearer bad-token")
            assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_existing_user_bypasses_allowlist(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "other@test.com")
        with patch("auth.store") as mock_store, \
             patch("auth.fb_auth") as mock_fb:
            mock_store._init = MagicMock()
            mock_fb.verify_id_token.return_value = {"uid": "u1", "email": "notinlist@test.com"}
            mock_store.normalize_role.side_effect = lambda r: r
            mock_store.get_user_doc.return_value = {"uid": "u1", "role": "admin", "factory_id": "f1",
                                                    "factory_code": "FAC1", "factory_name": "Factory 1"}
            result = auth.verify_token("Bearer valid-token")
        assert result["uid"] == "u1"
        assert result["role"] == "admin"
        assert result["factory_id"] == "f1"
        # The user doc is read once, not a second time through get_user_info.
        mock_store.get_user_info.assert_not_called()
        mock_store.get_user_doc.assert_called_once()

    @pytest.mark.asyncio
    async def test_new_user_not_in_allowlist_raises_403(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "allowed@test.com")
        with patch("auth.store") as mock_store, \
             patch("auth.fb_auth") as mock_fb:
            mock_store._init = MagicMock()
            mock_fb.verify_id_token.return_value = {"uid": "u2", "email": "blocked@test.com"}
            mock_store.get_user_doc.return_value = None
            with pytest.raises(HTTPException) as exc_info:
                auth.verify_token("Bearer valid-token")
            assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_empty_allowlist_permits_all(self, monkeypatch):
        monkeypatch.delenv("ALLOWED_EMAILS", raising=False)
        with patch("auth.store") as mock_store, \
             patch("auth.fb_auth") as mock_fb:
            mock_store._init = MagicMock()
            mock_fb.verify_id_token.return_value = {"uid": "u3", "email": "anyone@test.com"}
            mock_store.get_user_doc.return_value = None
            mock_store.get_user_info.return_value = {"role": "staff", "factory_id": None, "factory_code": None, "factory_name": None}
            result = auth.verify_token("Bearer valid-token")
        assert result["role"] == "staff"


# ---------------------------------------------------------------------------
# require_role
# ---------------------------------------------------------------------------
class TestRequireRole:
    @pytest.mark.asyncio
    async def test_allowed_role(self):
        check = auth.require_role("admin", "approver")
        with patch("auth.verify_token") as mock_verify:
            mock_verify.return_value = {"uid": "u1", "email": "a@test.com", "role": "admin"}
            result = check("Bearer token")
        assert result["role"] == "admin"

    @pytest.mark.asyncio
    async def test_denied_role(self):
        check = auth.require_role("admin")
        with patch("auth.verify_token") as mock_verify:
            mock_verify.return_value = {"uid": "u1", "email": "a@test.com", "role": "staff"}
            with pytest.raises(HTTPException) as exc_info:
                check("Bearer token")
            assert exc_info.value.status_code == 403


# ---------------------------------------------------------------------------
# user cache: one Firestore read per user per USER_CACHE_TTL, not per request
# ---------------------------------------------------------------------------
class TestUserCache:
    def _patched(self):
        store_p = patch("auth.store")
        fb_p = patch("auth.fb_auth")
        mock_store, mock_fb = store_p.start(), fb_p.start()
        self._patches = [store_p, fb_p]
        mock_fb.verify_id_token.return_value = {"uid": "u1", "email": "a@test.com"}
        mock_store.normalize_role.side_effect = lambda r: r
        mock_store.get_user_doc.return_value = {"uid": "u1", "role": "staff", "factory_id": "f1"}
        return mock_store, mock_fb

    def teardown_method(self):
        for p in getattr(self, "_patches", []):
            p.stop()

    def test_second_request_uses_cache(self):
        mock_store, mock_fb = self._patched()
        auth.verify_token("Bearer t")
        auth.verify_token("Bearer t")
        assert mock_store.get_user_doc.call_count == 1
        # The token itself is still checked on every request.
        assert mock_fb.verify_id_token.call_count == 2

    def test_forget_user_rereads_role(self):
        mock_store, _ = self._patched()
        assert auth.verify_token("Bearer t")["role"] == "staff"
        mock_store.get_user_doc.return_value = {"uid": "u1", "role": "approver", "factory_id": "f1"}
        auth.forget_user("u1")
        assert auth.verify_token("Bearer t")["role"] == "approver"

    def test_cache_expires(self, monkeypatch):
        mock_store, _ = self._patched()
        auth.verify_token("Bearer t")
        real = auth.time.monotonic
        monkeypatch.setattr(auth.time, "monotonic", lambda: real() + auth.USER_CACHE_TTL + 1)
        auth.verify_token("Bearer t")
        assert mock_store.get_user_doc.call_count == 2

    def test_invalid_token_never_served_from_cache(self):
        mock_store, mock_fb = self._patched()
        auth.verify_token("Bearer t")
        mock_fb.verify_id_token.side_effect = Exception("expired")
        with pytest.raises(HTTPException) as exc_info:
            auth.verify_token("Bearer t")
        assert exc_info.value.status_code == 401

    def test_blocked_new_user_is_not_cached(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_EMAILS", "other@test.com")
        mock_store, _ = self._patched()
        mock_store.get_user_doc.return_value = None
        for _ in range(2):
            with pytest.raises(HTTPException):
                auth.verify_token("Bearer t")
        assert mock_store.get_user_doc.call_count == 2
