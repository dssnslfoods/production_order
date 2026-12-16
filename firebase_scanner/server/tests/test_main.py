"""Unit tests for main.py — API endpoints and helper functions."""
import io
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from fastapi.testclient import TestClient
from fastapi import HTTPException

# The submodules must be imported before they can be patched by name; without
# this the file only collects when another test module happens to import them
# first, and running it on its own fails.
import firebase_admin.firestore  # noqa: F401
import firebase_admin.storage    # noqa: F401

# Patch firebase_admin before importing main to avoid init errors
with patch.dict(os.environ, {"STORAGE_BUCKET": "test-bucket"}):
    with patch("firebase_admin.initialize_app"), \
         patch("firebase_admin.firestore"), \
         patch("firebase_admin.storage"), \
         patch("google.auth.default", return_value=(MagicMock(), "test-project")):
        import main
        from main import app, _api_key, _masked_config


def _mock_user(role="admin"):
    return {"uid": "test-uid", "email": "test@test.com", "role": role, "factory_id": "f1"}


def _fake_verify_token(authorization: str = ""):
    return _mock_user()


@pytest.fixture
def client():
    app.dependency_overrides[main.auth.verify_token] = _fake_verify_token
    app.dependency_overrides[main.admin_only] = _fake_verify_token
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# _api_key helper
# ---------------------------------------------------------------------------
class TestApiKey:
    def test_from_settings(self):
        with patch("main.store") as mock_store:
            mock_store.get_settings.return_value = {
                "api_keys": {"claude": "sk-from-settings"}
            }
            assert _api_key("claude") == "sk-from-settings"

    def test_from_env_fallback(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_API_KEY", "sk-from-env")
        with patch("main.store") as mock_store:
            mock_store.get_settings.return_value = {"api_keys": {"claude": ""}}
            assert _api_key("claude") == "sk-from-env"

    def test_empty_when_nothing_set(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
        with patch("main.store") as mock_store:
            mock_store.get_settings.return_value = {"api_keys": {}}
            assert _api_key("claude") == ""


# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------
class TestHealth:
    def test_health(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}


# ---------------------------------------------------------------------------
# Config endpoint
# ---------------------------------------------------------------------------
class TestConfig:
    def test_get_config(self, client):
        fake_settings = {
            "provider": "claude",
            "models": {"claude": "m", "gemini": "g", "openai": "o"},
            "api_keys": {"claude": "sk-x", "gemini": "", "openai": ""},
            "drive_folder_id": "",
        }
        with patch("main.store") as mock_store:
            mock_store.get_settings.return_value = fake_settings
            mock_store.get_permissions.return_value = {"admin": ["dashboard"]}
            resp = client.get("/api/config", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        data = resp.json()
        assert "provider" in data
        assert "role" in data
        assert data["role"] == "admin"


    @staticmethod
    def _post_provider(client, settings, body, env=None):
        import os
        with patch("main.store") as mock_store, patch.dict(os.environ, env or {}, clear=False):
            for k in ("CLAUDE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"):
                if not env or k not in env:
                    os.environ.pop(k, None)
            mock_store.get_settings.return_value = settings
            mock_store.get_permissions.return_value = {"admin": ["dashboard"]}
            resp = client.post("/api/config", json=body, headers={"Authorization": "Bearer test"})
            return resp, mock_store

    _SETTINGS = {"provider": "gemini", "models": {"claude": "m", "gemini": "g", "openai": "o"},
                 "api_keys": {"claude": "", "gemini": "", "openai": ""}, "drive_folder_id": ""}

    def test_refuses_a_provider_with_no_key(self, client):
        resp, store = self._post_provider(client, self._SETTINGS, {"provider": "claude"},
                                          env={"GEMINI_API_KEY": "g-key"})
        assert resp.status_code == 400
        assert "claude" in resp.json()["detail"]
        store.save_settings.assert_not_called()

    def test_server_key_counts(self, client):
        resp, store = self._post_provider(client, self._SETTINGS, {"provider": "gemini"},
                                          env={"GEMINI_API_KEY": "g-key"})
        assert resp.status_code == 200
        store.save_settings.assert_called_once_with({"provider": "gemini"})

    def test_admin_entered_key_counts(self, client):
        settings = dict(self._SETTINGS, api_keys={"claude": "sk-x", "gemini": "", "openai": ""})
        resp, store = self._post_provider(client, settings, {"provider": "claude"})
        assert resp.status_code == 200

    def test_key_sent_with_the_switch_counts(self, client):
        resp, store = self._post_provider(
            client, self._SETTINGS, {"provider": "openai", "api_keys": {"openai": "sk-o"}})
        assert resp.status_code == 200

    def test_masked_placeholder_is_not_a_key(self, client):
        resp, store = self._post_provider(
            client, self._SETTINGS, {"provider": "openai", "api_keys": {"openai": "••••1234"}})
        assert resp.status_code == 400

    def test_refuses_an_unknown_provider(self, client):
        resp, store = self._post_provider(client, self._SETTINGS, {"provider": "llama"},
                                          env={"GEMINI_API_KEY": "g-key"})
        assert resp.status_code == 400
        store.save_settings.assert_not_called()

    def test_other_settings_save_without_a_key(self, client):
        resp, store = self._post_provider(client, self._SETTINGS, {"auto_crop": True})
        assert resp.status_code == 200
        store.save_settings.assert_called_once_with({"auto_crop": True})


# ---------------------------------------------------------------------------
# Orders endpoints
# ---------------------------------------------------------------------------
class TestOrders:
    def test_list_orders(self, client):
        with patch("main.store") as mock_store:
            mock_store.list_orders.return_value = (
                [{"id": "1", "order_no": "OD001", "lines": []}], None
            )
            resp = client.get("/api/orders", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert len(resp.json()["orders"]) == 1
        assert resp.json()["next_cursor"] is None

    def test_counts_come_from_firestore_not_a_full_read(self, client):
        with patch("main.store") as mock_store:
            mock_store.status_counts.return_value = {"draft": 2, "approved": 5}
            mock_store.sap_pending_count.return_value = 3
            resp = client.get("/api/orders/counts", headers={"Authorization": "Bearer test"})
        assert resp.json() == {"status_counts": {"draft": 2, "approved": 5}, "sap_pending": 3}
        assert mock_store.status_counts.call_args.kwargs["factory_id"] == "f1"
        mock_store.list_orders.assert_not_called()

    def test_counts_fall_back_when_the_index_is_missing(self, client):
        rows = [{"status": "approved", "document_date": "2026-07-01"}]
        with patch("main.store") as mock_store, \
             patch("main.analytics.load_orders", return_value=rows):
            mock_store.status_counts.return_value = {"approved": 1}
            mock_store.sap_pending_count.return_value = None
            resp = client.get("/api/orders/counts", headers={"Authorization": "Bearer test"})
        assert resp.json()["sap_pending"] == 1

    def test_report_counts_live_and_reads_orders_only_for_the_stats(self, client):
        stats = {"uploaders": [{"email": "a@x", "count": 3}], "variance": {"ready": False},
                 "computed_at": "2026-10-14T05:00:00+00:00"}
        with patch("main.store") as mock_store, \
             patch("main.analytics.dashboard_stats", return_value=stats) as ds:
            mock_store.count_scanned_between.return_value = 4
            mock_store.status_counts.return_value = {"draft": 2, "approved": 0}
            mock_store.count_orders.return_value = 9
            mock_store.list_runs.return_value = []
            mock_store.list_activity.return_value = []
            r = client.get("/api/report", headers={"Authorization": "Bearer test"}).json()
        assert r["today_scanned"] == 4 and r["total_scanned"] == 9
        assert r["status_counts"] == {"draft": 2}          # zero stages left out, as before
        assert r["uploaders"] == stats["uploaders"]
        assert r["stats_computed_at"] == stats["computed_at"]
        assert ds.call_args.kwargs["factory_id"] == "f1"
        mock_store.list_orders.assert_not_called()

    def test_get_order_not_found(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_order.return_value = None
            resp = client.get("/api/orders/nonexist", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 404

    def test_get_order_found(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["edit_order", "confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", 
                "id": "abc", "order_no": "OD001", "source_image": "scans/img.jpg"
            }
            resp = client.get("/api/orders/abc", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert resp.json()["has_image"] is True

    def test_delete_order(self, client):
        def fake_verify(auth_header=""):
            return _mock_user()
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["delete"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001"}
            mock_store.delete_order = MagicMock()
            mock_store.log_activity = MagicMock()
            resp = client.delete("/api/orders/abc", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert resp.json()["deleted"] == "abc"

    def test_update_order(self, client):
        def fake_verify(auth_header=""):
            return _mock_user()
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["edit_order", "confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "pending_review"}
            mock_store.update_order.return_value = {"id": "abc", "order_no": "OD002"}
            mock_store.log_activity = MagicMock()
            resp = client.put("/api/orders/abc",
                              json={"order_no": "OD002"},
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200

    def test_update_order_blocked_after_approval(self, client):
        def fake_verify(auth_header=""):
            return _mock_user()
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["edit_order"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "approved"}
            mock_store.log_activity = MagicMock()
            resp = client.put("/api/orders/abc",
                              json={"order_no": "OD002"},
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def test_approve_order(self, client):
        def fake_verify(auth_header=""):
            return _mock_user()
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["approve"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "pending_approval"}
            mock_store.approve_order.return_value = {"id": "abc", "status": "approved"}
            mock_store.log_activity = MagicMock()
            resp = client.post("/api/orders/abc/approve",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200

    def test_approve_order_wrong_status_rejected(self, client):
        def fake_verify(auth_header=""):
            return _mock_user()
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["approve"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "pending_review"}
            mock_store.log_activity = MagicMock()
            resp = client.post("/api/orders/abc/approve",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def test_confirm_review(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="reviewer")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"reviewer": ["confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "pending_review"}
            mock_store.confirm_review.return_value = {"id": "abc", "status": "pending_approval"}
            mock_store.log_activity = MagicMock()
            resp = client.post("/api/orders/abc/confirm-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200

    def test_confirm_review_allows_returned(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="reviewer")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"reviewer": ["confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "returned_to_review"}
            mock_store.confirm_review.return_value = {"id": "abc", "status": "pending_approval"}
            mock_store.log_activity = MagicMock()
            resp = client.post("/api/orders/abc/confirm-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200

    def test_reviewer_forwards_draft_straight_to_approval(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="reviewer")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"reviewer": ["confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "draft"}
            mock_store.confirm_review.return_value = {"id": "abc", "status": "pending_approval"}
            resp = client.post("/api/orders/abc/confirm-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        mock_store.confirm_review.assert_called_once()
        assert "จากฉบับร่าง" in mock_store.log_activity.call_args[0][3]

    def test_confirm_review_wrong_status_rejected(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="reviewer")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"reviewer": ["confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "approved"}
            mock_store.log_activity = MagicMock()
            resp = client.post("/api/orders/abc/confirm-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def test_confirm_review_requires_permission(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="staff")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"staff": []}
            resp = client.post("/api/orders/abc/confirm-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 403

    def test_return_to_review(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="approver")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"approver": ["return_to_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "pending_approval"}
            mock_store.return_order_to_review.return_value = {"id": "abc",
                                                              "status": "returned_to_review"}
            mock_store.log_activity = MagicMock()
            resp = client.post("/api/orders/abc/return-to-review",
                               json={"reason": "ยอดไม่ตรง"},
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200

    def test_return_to_review_requires_reason(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="approver")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"approver": ["return_to_review"]}
            resp = client.post("/api/orders/abc/return-to-review",
                               json={"reason": ""},
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def test_return_to_review_wrong_status_rejected(self, client):
        def fake_verify(auth_header=""):
            return _mock_user(role="approver")
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"approver": ["return_to_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "pending_review"}
            resp = client.post("/api/orders/abc/return-to-review",
                               json={"reason": "ยอดไม่ตรง"},
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def _move(self, client, orders, body, perms=("move_status",), role="approver"):
        def fake_verify(auth_header=""):
            return _mock_user(role=role)
        with patch("auth.verify_token", new=fake_verify), \
             patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {role: list(perms)}
            mock_store.get_order.side_effect = lambda oid: orders.get(oid)
            resp = client.post("/api/orders/move-status", json=body,
                               headers={"Authorization": "Bearer test"})
        return resp, mock_store

    def test_move_status_moves_pre_approval_orders_only(self, client):
        orders = {
            "a": {"id": "a", "factory_id": "f1", "order_no": "A", "status": "pending_approval"},
            "b": {"id": "b", "factory_id": "f1", "order_no": "B", "status": "approved"},
            "c": {"id": "c", "factory_id": "f2", "order_no": "C", "status": "pending_approval"},
            "d": {"id": "d", "factory_id": "f1", "order_no": "D", "status": "pending_review"},
        }
        resp, store = self._move(client, orders, {"ids": ["a", "b", "c", "d", "zz"],
                                                  "status": "pending_review", "reason": "ผิด workflow"})
        assert resp.status_code == 200
        assert resp.json() == {"moved": 1, "skipped": 4}
        store.move_order_status.assert_called_once_with("a", "pending_review",
                                                        "test@test.com", "ผิด workflow")
        assert store.log_activity.call_args[0][0] == "move_status"

    def test_move_status_requires_reason(self, client):
        resp, store = self._move(client, {}, {"ids": ["a"], "status": "pending_review", "reason": " "})
        assert resp.status_code == 400
        store.move_order_status.assert_not_called()

    def test_move_status_rejects_approved_target(self, client):
        resp, _ = self._move(client, {}, {"ids": ["a"], "status": "approved", "reason": "x"})
        assert resp.status_code == 400

    def test_move_status_requires_permission(self, client):
        resp, _ = self._move(client, {}, {"ids": ["a"], "status": "pending_review", "reason": "x"},
                             perms=(), role="reviewer")
        assert resp.status_code == 403

    def _as(self, role, factory_id="f1"):
        def fake_verify(authorization: str = ""):
            return {"uid": "u", "email": f"{role}@test.com", "role": role,
                    "factory_id": factory_id}
        app.dependency_overrides[main.auth.verify_token] = fake_verify
        self._auth_patch = patch("auth.verify_token", new=fake_verify)
        self._auth_patch.start()

    def teardown_method(self):
        if getattr(self, "_auth_patch", None):
            self._auth_patch.stop()
            self._auth_patch = None

    def test_submit_review(self, client):
        self._as("staff")
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"staff": ["edit_order"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "order_no": "OD001",
                                                 "status": "draft"}
            mock_store.submit_for_review.return_value = {"id": "abc", "status": "pending_review"}
            resp = client.post("/api/orders/abc/submit-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert mock_store.log_activity.call_args[0][0] == "submit_review"

    def test_submit_review_only_from_draft(self, client):
        self._as("staff")
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"staff": ["edit_order"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "returned_to_review"}
            resp = client.post("/api/orders/abc/submit-review",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400
        mock_store.submit_for_review.assert_not_called()

    def test_staff_edits_draft(self, client):
        self._as("staff")
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"staff": ["edit_order"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "draft"}
            resp = client.put("/api/orders/abc", json={"order_no": "X"},
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200

    def test_staff_cannot_edit_once_in_review(self, client):
        self._as("staff")
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"staff": ["edit_order"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "pending_review"}
            resp = client.put("/api/orders/abc", json={"order_no": "X"},
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 403
        mock_store.update_order.assert_not_called()

    def test_nobody_edits_pending_approval(self, client):
        self._as("reviewer")
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"reviewer": ["edit_order", "confirm_review"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "pending_approval"}
            resp = client.put("/api/orders/abc", json={"order_no": "X"},
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def test_other_factory_order_is_not_found(self, client):
        self._as("approver", factory_id="f1")
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"approver": ["approve"]}
            mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "pending_approval",
                                                 "factory_id": "f2"}
            resp = client.post("/api/orders/abc/approve",
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 404
        mock_store.approve_order.assert_not_called()


# ---------------------------------------------------------------------------
# Export endpoint
# ---------------------------------------------------------------------------
class TestExport:
    def test_export_xlsx(self, client):
        with patch("main.store") as mock_store, \
             patch("main.excel_export") as mock_excel:
            mock_store.list_orders.return_value = (
                [{"order_no": "OD001", "status": "approved", "lines": []}], None
            )
            mock_excel.build_workbook.return_value = b"fake-xlsx-data"
            resp = client.get("/api/export", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert "spreadsheetml" in resp.headers["content-type"]

    def test_export_filters_by_status(self, client):
        with patch("main.store") as mock_store, \
             patch("main.excel_export") as mock_excel:
            # The status filter now runs in Firestore, not in the endpoint.
            mock_store.orders_for_export.return_value = [
                {"order_no": "A", "status": "approved", "lines": []}]
            mock_excel.build_workbook.return_value = b"data"
            resp = client.get("/api/export?status=approved",
                              headers={"Authorization": "Bearer test"})
        assert mock_store.orders_for_export.call_args.kwargs["status"] == "approved"
        call_args = mock_excel.build_workbook.call_args[0][0]
        assert len(call_args) == 1
        assert call_args[0]["order_no"] == "A"

    def test_export_passes_date_range_to_store(self, client):
        """The date range reaches the Firestore query, not only the Python filter."""
        with patch("main.store") as mock_store, \
             patch("main.excel_export") as mock_excel:
            mock_store.orders_for_export.return_value = [
                {"order_no": "A", "status": "approved",
                 "document_date": "2026-07-01", "lines": []}]
            mock_excel.build_workbook.return_value = b"data"
            client.get("/api/export/preview?from_date=2026-07-01&to_date=2026-07-02",
                       headers={"Authorization": "Bearer test"})
        kw = mock_store.orders_for_export.call_args.kwargs
        assert (kw["field"], kw["from_date"], kw["to_date"]) == (
            "document_date", "2026-07-01", "2026-07-02")

    def test_export_date_filter(self, client):
        with patch("main.store") as mock_store, \
             patch("main.excel_export") as mock_excel:
            mock_store.orders_for_export.return_value = [
                {"order_no": "A", "status": "approved",
                 "document_date": "2026-07-01", "lines": []},
                {"order_no": "B", "status": "approved",
                 "document_date": "2026-06-15", "lines": []}]
            mock_excel.build_workbook.return_value = b"data"
            resp = client.get("/api/export?from_date=2026-07-01&status=approved",
                              headers={"Authorization": "Bearer test"})
        call_args = mock_excel.build_workbook.call_args[0][0]
        assert len(call_args) == 1
        assert call_args[0]["order_no"] == "A"


# ---------------------------------------------------------------------------
# Cron endpoint
# ---------------------------------------------------------------------------
class TestCron:
    def test_invalid_cron_key(self, client, monkeypatch):
        monkeypatch.setenv("CRON_SECRET", "my-secret")
        resp = client.post("/api/cron/process", headers={"x-cron-key": "wrong"})
        assert resp.status_code == 403

    def test_missing_cron_secret(self, client, monkeypatch):
        monkeypatch.setenv("CRON_SECRET", "")
        resp = client.post("/api/cron/process", headers={"x-cron-key": ""})
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Pending endpoints
# ---------------------------------------------------------------------------
class TestPending:
    def test_list_pending(self, client):
        with patch("main.store") as mock_store:
            mock_store.list_pending.return_value = []
            resp = client.get("/api/pending", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert resp.json()["pending"] == []

    def test_delete_pending_not_found(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_pending.return_value = None
            resp = client.delete("/api/pending/xyz",
                                 headers={"Authorization": "Bearer test"})
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# User management endpoints
# ---------------------------------------------------------------------------
class TestUsers:
    def test_list_users(self, client):
        with patch("main.store") as mock_store:
            mock_store.list_users.return_value = [
                {"uid": "u1", "email": "a@test.com", "role": "admin"}
            ]
            resp = client.get("/api/users", headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        assert len(resp.json()["users"]) == 1

    def test_create_user_invalid_role(self, client):
        with patch("main.store"):
            resp = client.post("/api/users",
                               json={"email": "x@test.com", "password": "123456", "role": "god"},
                               headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400

    def test_delete_self_blocked(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_user_doc.return_value = {"uid": "test-uid", "email": "test@test.com"}
            resp = client.delete("/api/users/test-uid",
                                 headers={"Authorization": "Bearer test"})
        assert resp.status_code == 400
        assert "ลบตัวเอง" in resp.json()["detail"]

    def test_update_user_not_found(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_user_doc.return_value = None
            resp = client.put("/api/users/nonexist",
                              json={"role": "staff"},
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# _process_queue helper
# ---------------------------------------------------------------------------
class TestProcessQueue:
    def test_no_api_key_returns_error(self):
        with patch("main.store") as mock_store, \
             patch("main._api_key", return_value=""):
            mock_store.get_settings.return_value = {"provider": "claude", "models": {"claude": "m"}}
            result = main._process_queue()
        assert "error" in result
        assert result["processed"] == 0

    def test_empty_queue(self):
        with patch("main.store") as mock_store, \
             patch("main._api_key", return_value="sk-key"):
            mock_store.get_settings.return_value = {"provider": "claude", "models": {"claude": "m"}}
            mock_store.list_pending.return_value = []
            result = main._process_queue()
        assert result["processed"] == 0
        assert result["succeeded"] == 0

    def test_skips_completed(self):
        with patch("main.store") as mock_store, \
             patch("main._api_key", return_value="sk-key"):
            mock_store.get_settings.return_value = {"provider": "claude", "models": {"claude": "m"}}
            mock_store.list_pending.return_value = [
                {"id": "p1", "status": "processing", "filename": "x.jpg", "storage_path": "p/x"}
            ]
            result = main._process_queue()
        assert result["processed"] == 0

    def test_retries_failed_items(self):
        with patch("main.store") as mock_store, \
             patch("main._api_key", return_value="sk-key"), \
             patch("main.extractor") as mock_ext:
            mock_store.get_settings.return_value = {"provider": "claude", "models": {"claude": "m"}}
            mock_store.list_pending.return_value = [
                {"id": "p1", "status": "failed", "filename": "x.jpg",
                 "storage_path": "p/x", "retry_count": 1}
            ]
            mock_store.download_bytes.return_value = b"fake-img"
            mock_ext.images_from_upload.return_value = [("image/jpeg", b"img")]
            mock_ext.extract.return_value = {"order_no": "OD001", "lines": []}
            mock_store.find_by_order_no.return_value = None
            result = main._process_queue()
        assert result["processed"] == 1
        assert result["succeeded"] == 1


# ---------------------------------------------------------------------------
# Standardized error responses
# ---------------------------------------------------------------------------
class TestErrorFormat:
    def test_404_has_error_field(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_order.return_value = None
            resp = client.get("/api/orders/nonexist",
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 404
        body = resp.json()
        assert body["error"] is True
        assert body["code"] == 404
        assert "detail" in body

    def test_unhandled_returns_500(self):
        with TestClient(app, raise_server_exceptions=False) as c:
            app.dependency_overrides[main.auth.verify_token] = _fake_verify_token
            app.dependency_overrides[main.admin_only] = _fake_verify_token
            with patch("main.store") as mock_store:
                mock_store.list_orders.side_effect = RuntimeError("db down")
                resp = c.get("/api/orders",
                             headers={"Authorization": "Bearer test"})
            app.dependency_overrides.clear()
        assert resp.status_code == 500
        body = resp.json()
        assert body["error"] is True
        assert body["code"] == 500


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------
class TestPagination:
    def test_orders_with_cursor(self, client):
        with patch("main.store") as mock_store:
            mock_store.get_permissions.return_value = {"admin": ["edit_order", "confirm_review"]}
            mock_store.list_orders.return_value = (
                [{"id": "2", "order_no": "OD002", "lines": []}], None
            )
            resp = client.get("/api/orders?cursor=abc123",
                              headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200
        mock_store.list_orders.assert_called_once_with(limit=100, cursor="abc123", factory_id="f1",
                                                       statuses=None, keep=None)

    def _client_as(self, role, factory_id):
        async def user(authorization: str = ""):
            return {"uid": "u", "email": "u@test.com", "role": role, "factory_id": factory_id}
        app.dependency_overrides[main.auth.verify_token] = user
        return TestClient(app)

    @pytest.mark.parametrize("role", ["admin", "approver", "reviewer", "staff"])
    @pytest.mark.parametrize("path", ["/api/orders", "/api/report", "/api/export/status"])
    def test_user_without_factory_sees_no_factory_data(self, role, path):
        # A first login is auto-created as staff with no factory; None must not
        # fall through to the store as "every factory".
        c = self._client_as(role, None)
        try:
            with patch("main.store") as mock_store:
                mock_store.get_permissions.return_value = {role: ["edit_order"]}
                resp = c.get(path)
            assert resp.status_code == 403
            mock_store.list_orders.assert_not_called()
        finally:
            app.dependency_overrides.clear()

    def test_super_admin_reads_every_factory(self):
        c = self._client_as("super_admin", None)
        try:
            with patch("main.store") as mock_store:
                mock_store.get_permissions.return_value = {"super_admin": ["edit_order"]}
                mock_store.list_orders.return_value = ([], None)
                assert c.get("/api/orders").status_code == 200
            assert mock_store.list_orders.call_args.kwargs["factory_id"] is None
        finally:
            app.dependency_overrides.clear()

    def test_factory_user_reads_only_their_factory(self):
        c = self._client_as("reviewer", "f2")
        try:
            with patch("main.store") as mock_store:
                mock_store.get_permissions.return_value = {"reviewer": ["edit_order"]}
                mock_store.list_orders.return_value = ([], None)
                c.get("/api/orders")
                mock_store.sap_status_counted.return_value = {"pending": 0, "exported": 0,
                                                              "oldest_pending": None}
                c.get("/api/export/status")
            assert mock_store.list_orders.call_args.kwargs["factory_id"] == "f2"
            assert mock_store.sap_status_counted.call_args.kwargs["factory_id"] == "f2"
        finally:
            app.dependency_overrides.clear()

    def _approver_client(self):
        async def approver(authorization: str = ""):
            return _mock_user(role="approver")
        app.dependency_overrides[main.auth.verify_token] = approver
        return TestClient(app)

    def test_approver_list_hides_earlier_stages(self):
        c = self._approver_client()
        try:
            with patch("main.store") as mock_store:
                mock_store.get_permissions.return_value = {"approver": ["approve", "return_to_review"]}
                mock_store.list_orders.return_value = ([], None)
                c.get("/api/orders")
            assert mock_store.list_orders.call_args.kwargs["statuses"] == main.APPROVER_STATUSES
            assert "draft" not in main.APPROVER_STATUSES
            assert "pending_review" not in main.APPROVER_STATUSES
        finally:
            app.dependency_overrides.clear()

    def test_approver_cannot_open_a_draft_directly(self):
        c = self._approver_client()
        try:
            with patch("main.store") as mock_store:
                mock_store.get_permissions.return_value = {"approver": ["approve"]}
                mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "draft"}
                assert c.get("/api/orders/abc").status_code == 404
                mock_store.get_order.return_value = {"factory_id": "f1", "id": "abc", "status": "pending_approval"}
                assert c.get("/api/orders/abc").status_code == 200
        finally:
            app.dependency_overrides.clear()

    def test_approver_given_review_rights_sees_everything(self):
        c = self._approver_client()
        try:
            with patch("main.store") as mock_store:
                mock_store.get_permissions.return_value = {"approver": ["approve", "confirm_review"]}
                mock_store.list_orders.return_value = ([], None)
                c.get("/api/orders")
            assert mock_store.list_orders.call_args.kwargs["statuses"] is None
        finally:
            app.dependency_overrides.clear()

    def test_orders_returns_next_cursor(self, client):
        with patch("main.store") as mock_store:
            mock_store.list_orders.return_value = (
                [{"id": "1"}, {"id": "2"}], "next-id"
            )
            resp = client.get("/api/orders?limit=2",
                              headers={"Authorization": "Bearer test"})
        assert resp.json()["next_cursor"] == "next-id"


# ---------------------------------------------------------------------------
# Image optimization
# ---------------------------------------------------------------------------
class TestImageOptimization:
    def test_optimize_small_image_unchanged(self):
        from PIL import Image as PILImage
        img = PILImage.new("RGB", (100, 100), "red")
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw = buf.getvalue()
        optimized, ct = main._optimize_image(raw, "image/jpeg")
        assert ct == "image/jpeg"
        assert len(optimized) > 0

    def test_optimize_large_image_resized(self):
        from PIL import Image as PILImage
        img = PILImage.new("RGB", (4000, 3000), "blue")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        optimized, ct = main._optimize_image(raw, "image/png")
        assert ct == "image/jpeg"
        result_img = PILImage.open(io.BytesIO(optimized))
        assert max(result_img.size) <= main.IMAGE_MAX_PIXELS

    def test_optimize_keeps_a_phone_portrait_upright(self):
        # A phone stores a portrait page as landscape pixels + EXIF "rotate 90° CW"
        from PIL import Image as PILImage
        img = PILImage.new("RGB", (4000, 3000), "white")
        exif = img.getexif()
        exif[274] = 6
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif.tobytes())
        optimized, _ = main._optimize_image(buf.getvalue(), "image/jpeg")
        w, h = PILImage.open(io.BytesIO(optimized)).size
        assert h > w

    def test_optimize_non_image_passthrough(self):
        raw = b"not an image"
        optimized, ct = main._optimize_image(raw, "application/pdf")
        assert optimized == raw
        assert ct == "application/pdf"


# ---------------------------------------------------------------------------
# Flush — irreversible, so the guards matter more than the happy path
# ---------------------------------------------------------------------------
class TestFlush:
    def test_wrong_confirmation_phrase_deletes_nothing(self, client):
        with patch("main.store") as st:
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            r = client.post("/api/admin/flush",
                            json={"scope": "all", "confirm": "ลบ"})
            assert r.status_code == 400
            st.flush_data.assert_not_called()

    def test_empty_confirmation_deletes_nothing(self, client):
        with patch("main.store") as st:
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            r = client.post("/api/admin/flush", json={"scope": "all"})
            assert r.status_code == 400
            st.flush_data.assert_not_called()

    def test_unknown_scope_is_rejected(self, client):
        with patch("main.store") as st:
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            r = client.post("/api/admin/flush",
                            json={"scope": "everything", "confirm": "ล้างข้อมูล"})
            assert r.status_code == 400
            st.flush_data.assert_not_called()

    def test_default_scope_spares_real_data(self, client):
        # Omitting scope must not wipe production data.
        with patch("main.store") as st, patch("main.analytics"):
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            st.flush_data.return_value = {"orders": 4, "pending": 0,
                                          "dead_letter": 0, "activity": 0, "images": 0}
            r = client.post("/api/admin/flush", json={"confirm": "ล้างข้อมูล"})
            assert r.status_code == 200
            assert st.flush_data.call_args.kwargs["mock_only"] is True

    def test_scope_all_wipes_everything_but_activity_by_default(self, client):
        with patch("main.store") as st, patch("main.analytics"):
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            st.flush_data.return_value = {"orders": 434, "pending": 2,
                                          "dead_letter": 1, "activity": 0, "images": 5}
            r = client.post("/api/admin/flush",
                            json={"scope": "all", "confirm": "ล้างข้อมูล"})
            assert r.status_code == 200
            assert st.flush_data.call_args.kwargs == {"mock_only": False,
                                                      "include_activity": False}
            assert r.json()["deleted"]["orders"] == 434

    def test_flush_is_recorded_in_the_activity_log(self, client):
        with patch("main.store") as st, patch("main.analytics"):
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            st.flush_data.return_value = {"orders": 3, "pending": 0,
                                          "dead_letter": 0, "activity": 0, "images": 0}
            client.post("/api/admin/flush",
                        json={"scope": "all", "confirm": "ล้างข้อมูล"})
            st.log_activity.assert_called_once()
            assert st.log_activity.call_args[0][0] == "flush_data"

    def test_flush_clears_the_analytics_cache(self, client):
        with patch("main.store") as st, patch("main.analytics") as an:
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            st.flush_data.return_value = {"orders": 1, "pending": 0,
                                          "dead_letter": 0, "activity": 0, "images": 0}
            client.post("/api/admin/flush",
                        json={"scope": "all", "confirm": "ล้างข้อมูล"})
            an.invalidate_cache.assert_called_once()

    def test_preview_does_not_delete(self, client):
        with patch("main.store") as st:
            st.FLUSH_CONFIRM = "ล้างข้อมูล"
            st.flush_preview.return_value = {"orders": 434, "pending": 0,
                                             "dead_letter": 0, "activity": 0, "images": 12}
            r = client.get("/api/admin/flush/preview?scope=all")
            assert r.status_code == 200
            assert r.json()["counts"]["orders"] == 434
            st.flush_data.assert_not_called()


# ---------------------------------------------------------------------------
# SAP hand-off tracking — the point is that nothing silently goes unexported
# ---------------------------------------------------------------------------
def _order_row(oid, status="approved", exported=False):
    row = {"id": oid, "order_no": oid, "status": status,
           "document_date": "2026-07-01", "lines": [],
           "approved_by": "test@test.com"}
    if exported:
        row["exported_at"] = "2026-07-02T10:00:00"
    return row


class TestExportTracking:
    # Only an approver's export is the real SAP hand-over; admin exports are tests.
    @pytest.fixture
    def client(self):
        async def approver(authorization: str = ""):
            return _mock_user(role="approver")
        app.dependency_overrides[main.auth.verify_token] = approver
        app.dependency_overrides[main.admin_only] = _fake_verify_token
        yield TestClient(app)
        app.dependency_overrides.clear()

    def test_export_marks_only_approved_orders(self, client):
        rows = [_order_row("a"), _order_row("b"),
                _order_row("c", status="draft")]
        with patch("main.store") as st, patch("main.excel_export") as xl, \
             patch("main.analytics"):
            st.orders_for_export.return_value = rows
            st.get_settings.return_value = {"sap_export_role": "approver"}
            xl.build_workbook.return_value = b"xlsx"
            st.mark_exported.return_value = "batch1"
            r = client.get("/api/export?status=all")
            assert r.status_code == 200
            assert st.mark_exported.call_args[0][0] == ["a", "b"]

    def test_approver_exports_orders_another_approver_approved(self, client):
        # An approver who leaves must not strand the orders they approved.
        rows = [_order_row("mine"), dict(_order_row("theirs"), approved_by="left@test.com")]
        with patch("main.store") as st, patch("main.excel_export") as xl, \
             patch("main.analytics"):
            st.orders_for_export.return_value = rows
            st.get_settings.return_value = {"sap_export_role": "approver"}
            xl.build_workbook.return_value = b"xlsx"
            st.mark_exported.return_value = "batch4"
            client.get("/api/export?only_new=true")
            assert st.mark_exported.call_args[0][0] == ["mine", "theirs"]

    def test_status_is_factory_wide_for_approver(self, client):
        # Every approver sees every approved order, not only the ones they approved.
        rows = [dict(_order_row("theirs"), approved_by="left@test.com")]
        with patch("main.store.sap_status_counted", side_effect=Exception("no index")), \
             patch("main.analytics.load_orders", return_value=rows):
            assert client.get("/api/export/status").json()["pending"] == 1

    def test_batches_are_factory_wide_for_approver(self, client):
        with patch("main.store") as st:
            st.list_export_batches.return_value = [{"id": "b1", "user_email": "other@test.com"}]
            r = client.get("/api/export/batches")
            assert [b["id"] for b in r.json()["batches"]] == ["b1"]

    @pytest.mark.parametrize("status", ["all", "draft", "pending_review",
                                        "returned_to_review", "pending_approval"])
    def test_reviewer_cannot_export_unapproved(self, status):
        async def reviewer(authorization: str = ""):
            return _mock_user(role="reviewer")
        app.dependency_overrides[main.auth.verify_token] = reviewer
        try:
            with patch("main.store") as st, patch("main.excel_export") as xl:
                r = TestClient(app).get(f"/api/export?status={status}")
                assert r.status_code == 403
                xl.build_workbook.assert_not_called()
                st.mark_exported.assert_not_called()
        finally:
            app.dependency_overrides.clear()

    def test_reviewer_exports_approved_without_marking(self):
        async def reviewer(authorization: str = ""):
            return _mock_user(role="reviewer")
        app.dependency_overrides[main.auth.verify_token] = reviewer
        try:
            with patch("main.store") as st, patch("main.excel_export") as xl, \
                 patch("main.analytics"):
                st.orders_for_export.return_value = [_order_row("a")]
                st.get_settings.return_value = {"sap_export_role": "approver"}
                xl.build_workbook.return_value = b"xlsx"
                r = TestClient(app).get("/api/export?status=approved")
                assert r.status_code == 200
                assert [o["id"] for o in xl.build_workbook.call_args[0][0]] == ["a"]
                st.mark_exported.assert_not_called()
        finally:
            app.dependency_overrides.clear()

    def test_only_new_skips_already_exported(self, client):
        rows = [_order_row("a", exported=True), _order_row("b")]
        with patch("main.store") as st, patch("main.excel_export") as xl, \
             patch("main.analytics"):
            st.orders_for_export.return_value = rows
            st.get_settings.return_value = {"sap_export_role": "approver"}
            xl.build_workbook.return_value = b"xlsx"
            st.mark_exported.return_value = "batch2"
            client.get("/api/export?only_new=true")
            assert st.mark_exported.call_args[0][0] == ["b"]

    def test_empty_result_is_an_error_not_an_empty_file(self, client):
        # Handing someone a zero-row workbook looks like a successful export.
        with patch("main.store") as st, patch("main.excel_export") as xl:
            st.list_orders.return_value = ([_order_row("a", exported=True)], None)
            r = client.get("/api/export?only_new=true")
            assert r.status_code == 404
            xl.build_workbook.assert_not_called()

    def test_mark_false_downloads_without_marking(self, client):
        with patch("main.store") as st, patch("main.excel_export") as xl, \
             patch("main.analytics"):
            st.orders_for_export.return_value = [_order_row("a")]
            st.get_settings.return_value = {"sap_export_role": "approver"}
            xl.build_workbook.return_value = b"xlsx"
            r = client.get("/api/export?mark=false")
            assert r.status_code == 200
            st.mark_exported.assert_not_called()

    def test_export_is_logged(self, client):
        with patch("main.store") as st, patch("main.excel_export") as xl, \
             patch("main.analytics"):
            st.orders_for_export.return_value = [_order_row("a")]
            st.get_settings.return_value = {"sap_export_role": "approver"}
            xl.build_workbook.return_value = b"xlsx"
            st.mark_exported.return_value = "batch3"
            client.get("/api/export")
            assert st.log_activity.call_args[0][0] == "export"

    def test_preview_counts_orders_already_sent_to_sap(self, client):
        rows = [_order_row("a"), _order_row("b", exported=True), _order_row("c", exported=True)]
        with patch("main.store") as st:
            st.orders_for_export.return_value = rows
            r = client.get("/api/export/preview?status=approved")
        assert r.json()["orders"] == 3
        assert r.json()["already_exported"] == 2
        st.mark_exported.assert_not_called()

    def test_preview_breaks_the_count_down_by_day(self, client):
        # A 14-15 catch-up that quietly holds all of the 14th must be visible
        # before the file is made.
        rows = [_order_row("a"), _order_row("b"), _order_row("c", exported=True)]
        rows[0]["document_date"] = "2026-10-15"
        rows[1]["document_date"] = rows[2]["document_date"] = "2026-10-14"
        with patch("main.store") as st:
            st.orders_for_export.return_value = rows
            r = client.get("/api/export/preview?status=approved"
                           "&from_date=2026-10-14&to_date=2026-10-15")
        assert r.json()["by_date"] == [
            {"date": "2026-10-14", "orders": 2, "already_exported": 1},
            {"date": "2026-10-15", "orders": 1, "already_exported": 0},
        ]

    def test_status_endpoint_is_counted_in_firestore(self, client):
        counted = {"pending": 3, "exported": 9, "oldest_pending": "2026-06-01"}
        with patch("main.store.sap_status_counted", return_value=counted) as sc, \
             patch("main.analytics.load_orders") as load:
            r = client.get("/api/export/status")
        assert r.json() == counted
        assert sc.call_args.kwargs["factory_id"] == "f1"
        load.assert_not_called()

    def test_status_endpoint_falls_back_to_the_full_read(self, client):
        rows = [_order_row("a"), _order_row("b", exported=True)]
        with patch("main.store.sap_status_counted", side_effect=Exception("needs index")), \
             patch("main.analytics.load_orders", return_value=rows) as load:
            r = client.get("/api/export/status")
            assert r.json() == {"pending": 1, "exported": 1,
                                "oldest_pending": "2026-07-01"}
            assert load.call_args.kwargs["factory_id"] == "f1"

    def test_undo_restores_and_is_logged(self, client):
        with patch("main.store") as st:
            st.undo_export_batch.return_value = 5
            r = client.post("/api/export/batches/b1/undo")
            assert r.json()["cleared"] == 5
            assert st.log_activity.call_args[0][0] == "export_undo"


# ---------------------------------------------------------------------------
# Spent AI quota: stop the run, keep the files' retries, pause the scheduler
# ---------------------------------------------------------------------------
import datetime as _dt
import threading as _threading

_DAILY = Exception("429 RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerDayPerProjectPerModel")


class TestQuotaExhausted:
    def _queue(self, n):
        return [{"id": f"p{i}", "status": "pending", "filename": f"{i}.jpg",
                 "storage_path": f"p/{i}"} for i in range(n)]

    def test_manual_run_stops_at_the_first_quota_error(self):
        with patch("main.store") as mock_store, \
             patch("main._api_key", return_value="sk-key"), \
             patch("main._prepare_images", return_value=([], None)), \
             patch("main.extractor") as mock_ext:
            mock_store.get_settings.return_value = {"provider": "gemini", "models": {"gemini": "m"}}
            mock_store.list_pending.return_value = self._queue(3)
            mock_ext.extract.side_effect = main.QuotaExhaustedError(_DAILY)
            result = main._process_queue()
        assert mock_ext.extract.call_count == 1
        assert result["quota_exhausted"] is True
        mock_store.fail_pending.assert_not_called()
        mock_store.park_pending.assert_called_once()
        mock_store.set_quota_block.assert_called_once()

    def test_cron_skips_ai_while_paused(self, client, monkeypatch):
        monkeypatch.setenv("CRON_SECRET", "s")
        until = _dt.datetime(2026, 10, 25, 8, 5, tzinfo=_dt.timezone.utc)
        with patch("main.store") as mock_store, \
             patch("main._pull_drive", return_value={"pulled": 0}), \
             patch("main._api_key", return_value="sk-key"), \
             patch("main.extractor") as mock_ext:
            mock_store.get_settings.return_value = {"provider": "gemini", "models": {"gemini": "m"}}
            mock_store.get_quota_block.return_value = until
            resp = client.post("/api/cron/process", headers={"x-cron-key": "s"})
        assert resp.json()["quota_paused_until"] == until.isoformat()
        mock_ext.extract.assert_not_called()
        mock_store.list_pending.assert_not_called()

    def test_worker_leaves_files_alone_once_halted(self):
        halt = _threading.Event()
        halt.set()
        with patch("main.store") as mock_store:
            item, outcome = main._process_one_pending(self._queue(1)[0], "gemini", "k", "m", halt)
        assert outcome == "halted"
        mock_store.download_bytes.assert_not_called()

    def test_worker_raises_the_halt_on_quota(self):
        halt = _threading.Event()
        with patch("main.store"), \
             patch("main._prepare_images", return_value=([], None)), \
             patch("main.extractor") as mock_ext:
            mock_ext.extract.side_effect = main.QuotaExhaustedError(_DAILY)
            _, outcome = main._process_one_pending(self._queue(1)[0], "gemini", "k", "m", halt)
        assert outcome == "quota"
        assert halt.is_set()

    def test_daily_quota_resumes_after_the_pacific_reset(self):
        err = main.QuotaExhaustedError(_DAILY)
        utc = _dt.timezone.utc
        before = _dt.datetime(2026, 10, 24, 3, 0, tzinfo=utc)
        after = _dt.datetime(2026, 10, 24, 10, 50, tzinfo=utc)
        assert main._quota_resume_at(err, before) == _dt.datetime(2026, 10, 24, 8, 5, tzinfo=utc)
        assert main._quota_resume_at(err, after) == _dt.datetime(2026, 10, 25, 8, 5, tzinfo=utc)

    def test_spent_balance_is_rechecked_hourly(self):
        err = main.QuotaExhaustedError(Exception("insufficient_quota"))
        now = _dt.datetime(2026, 10, 24, 3, 0, tzinfo=_dt.timezone.utc)
        assert main._quota_resume_at(err, now) == now + _dt.timedelta(hours=1)


# ---------------------------------------------------------------------------
# Uploads run in the threadpool (plain def), and still read the whole file
# ---------------------------------------------------------------------------
class TestUploadsAreNotAsync:
    def test_scan_and_queue_are_plain_functions(self):
        import inspect
        assert not inspect.iscoroutinefunction(main.scan)
        assert not inspect.iscoroutinefunction(main.queue)
        assert not inspect.iscoroutinefunction(main.auth.verify_token)

    def test_queue_reads_each_uploaded_file(self, client):
        with patch("main.store") as mock_store, \
             patch("main._optimize_image", side_effect=lambda raw, ct: (raw, ct)):
            resp = client.post(
                "/api/queue",
                files=[("files", ("a.jpg", b"AAAA", "image/jpeg")),
                       ("files", ("b.jpg", b"BBBBBB", "image/jpeg"))],
                headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["count"] == 2
        sent = [c.args[0] for c in mock_store.add_pending.call_args_list]
        assert sent == [b"AAAA", b"BBBBBB"]

    def test_scan_reads_uploaded_file(self, client):
        with patch("main.store") as mock_store, \
             patch("main.extractor") as mock_ext, \
             patch("main._api_key", return_value="k"), \
             patch("main._optimize_image", side_effect=lambda raw, ct: (raw, ct)), \
             patch("main._prepare_images", return_value=(["img"], None)), \
             patch("main.analytics"):
            mock_store.get_settings.return_value = {"provider": "gemini", "models": {}}
            mock_store.find_by_order_no.return_value = None
            mock_store.add_order.return_value = "new-id"
            mock_ext.extract.return_value = {"order_no": "X1", "lines": [{}]}
            resp = client.post(
                "/api/scan", files={"file": ("a.jpg", b"IMG", "image/jpeg")},
                headers={"Authorization": "Bearer test"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == "new-id"
        assert mock_store.upload_image.call_args.args[0] == b"IMG"


# ---------------------------------------------------------------------------
# /api/orders?status=: the list's status filter is applied by the server
# ---------------------------------------------------------------------------
class TestOrderListStatusFilter:
    def _get(self, client, qs, perms):
        with patch("main.store") as st:
            st.get_permissions.return_value = {"admin": perms}
            st.list_orders.return_value = ([], None)
            resp = client.get("/api/orders" + qs, headers={"Authorization": "Bearer test"})
        return resp, st.list_orders

    def test_single_stage_goes_to_firestore(self, client):
        resp, ls = self._get(client, "?status=pending_approval", ["edit_order"])
        assert resp.status_code == 200
        assert ls.call_args.kwargs["statuses"] == ("pending_approval",)
        assert ls.call_args.kwargs["keep"] is None

    def test_approved_includes_legacy_exported(self, client):
        _, ls = self._get(client, "?status=approved", ["edit_order"])
        assert ls.call_args.kwargs["statuses"] == ("approved", "exported")

    def test_not_exported_skips_marked_orders(self, client):
        _, ls = self._get(client, "?status=not_exported", ["edit_order"])
        kw = ls.call_args.kwargs
        assert kw["statuses"] == ("approved",)
        assert kw["keep"]({"exported_at": None}) and not kw["keep"]({"exported_at": "x"})

    def test_needs_review_keeps_role_limit(self, client):
        # An approver-only role still sees only its stages.
        _, ls = self._get(client, "?status=needs_review", ["approve"])
        kw = ls.call_args.kwargs
        assert kw["statuses"] == main.APPROVER_STATUSES
        assert kw["keep"]({"needs_review": True}) and not kw["keep"]({})

    def test_hidden_stage_returns_nothing_without_reading(self, client):
        resp, ls = self._get(client, "?status=draft", ["approve"])
        assert resp.json() == {"orders": [], "next_cursor": None}
        ls.assert_not_called()

    def test_all_or_unknown_is_the_old_list(self, client):
        for qs in ("", "?status=all", "?status=nonsense"):
            _, ls = self._get(client, qs, ["edit_order"])
            assert ls.call_args.kwargs["statuses"] is None
            assert ls.call_args.kwargs["keep"] is None


# ---------------------------------------------------------------------------
# /api/ask passes the caller's factory, never "every factory" for a factory user
# ---------------------------------------------------------------------------
class TestAskFactoryScope:
    def _post(self, user):
        def as_user(authorization: str = ""):
            return user
        app.dependency_overrides[main.auth.verify_token] = as_user
        try:
            with patch("main.auth.verify_token", new=as_user), \
                 patch("main.store") as st, \
                 patch("main._api_key", return_value="k"), \
                 patch("main.ask_ai.ask", return_value={"answer": "ok"}) as ask:
                st.get_settings.return_value = {"provider": "gemini", "models": {"gemini": "m"}}
                st.get_permissions.return_value = {user["role"]: ["ask"]}
                resp = TestClient(app).post("/api/ask", json={"question": "q"},
                                            headers={"Authorization": "Bearer t"})
        finally:
            app.dependency_overrides.clear()
        return resp, ask

    def test_factory_user_gets_own_factory(self):
        resp, ask = self._post({"uid": "u", "email": "u@x", "role": "approver",
                                "factory_id": "f1"})
        assert resp.status_code == 200
        assert ask.call_args.kwargs["factory_id"] == "f1"

    def test_super_admin_gets_all(self):
        resp, ask = self._post({"uid": "u", "email": "u@x", "role": "super_admin",
                                "factory_id": None})
        assert resp.status_code == 200
        assert ask.call_args.kwargs["factory_id"] is None

    def test_user_without_factory_is_refused(self):
        resp, ask = self._post({"uid": "u", "email": "u@x", "role": "staff",
                                "factory_id": None})
        assert resp.status_code == 403
        ask.assert_not_called()
