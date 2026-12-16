"""Unit tests for firestore_store.py — logic tests with mocked Firestore."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from unittest.mock import MagicMock, patch
import firestore_store as store


# ---------------------------------------------------------------------------
# get_permissions: admin lockout prevention
# ---------------------------------------------------------------------------
class TestGetPermissions:
    def test_defaults_when_no_data(self):
        mock_doc = MagicMock()
        mock_doc.exists = False
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            perms = store.get_permissions()
        assert "admin" in perms
        assert "approver" in perms
        assert "reviewer" in perms
        assert "staff" in perms
        assert "users" in perms["admin"]
        assert "settings" in perms["admin"]

    def test_admin_always_keeps_must_have_perms(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {
            "role_permissions": {
                "admin": ["dashboard", "scan"],
                "approver": ["dashboard"],
                "staff": ["dashboard"],
            }
        }
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            perms = store.get_permissions()
        assert "users" in perms["admin"]
        assert "settings" in perms["admin"]
        assert "dashboard" in perms["admin"]

    def test_missing_role_gets_default(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {
            "role_permissions": {
                "admin": ["dashboard", "users", "settings"],
            }
        }
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            perms = store.get_permissions()
        assert "approver" in perms
        assert "reviewer" in perms
        assert "staff" in perms


# ---------------------------------------------------------------------------
# save_permissions: admin lockout prevention
# ---------------------------------------------------------------------------
class TestSavePermissions:
    def test_admin_must_have_enforced(self):
        input_perms = {"admin": ["scan"], "approver": [], "staff": []}
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "get_permissions", return_value=input_perms):
            mock_db().collection().document().set = MagicMock()
            store.save_permissions(input_perms)
        assert "users" in input_perms["admin"]
        assert "settings" in input_perms["admin"]
        assert "dashboard" in input_perms["admin"]


# ---------------------------------------------------------------------------
# save_settings: selective merge
# ---------------------------------------------------------------------------
class TestSaveSettings:
    def test_provider_update(self):
        with patch.object(store, "get_settings", return_value=dict(store.DEFAULT_SETTINGS)), \
             patch.object(store, "db") as mock_db:
            mock_db().collection().document().set = MagicMock()
            result = store.save_settings({"provider": "gemini"})
        assert result["provider"] == "gemini"

    def test_empty_api_key_not_overwritten(self):
        existing = dict(store.DEFAULT_SETTINGS)
        existing["api_keys"] = {"claude": "sk-real-key", "gemini": "", "openai": ""}
        with patch.object(store, "get_settings", return_value=existing), \
             patch.object(store, "db") as mock_db:
            mock_db().collection().document().set = MagicMock()
            result = store.save_settings({"api_keys": {"claude": ""}})
        # empty value should NOT overwrite existing key
        assert result["api_keys"]["claude"] == "sk-real-key"

    def test_new_api_key_overwrites(self):
        existing = dict(store.DEFAULT_SETTINGS)
        existing["api_keys"] = {"claude": "old-key", "gemini": "", "openai": ""}
        with patch.object(store, "get_settings", return_value=existing), \
             patch.object(store, "db") as mock_db:
            mock_db().collection().document().set = MagicMock()
            result = store.save_settings({"api_keys": {"claude": "new-key"}})
        assert result["api_keys"]["claude"] == "new-key"

    def test_drive_folder_update(self):
        with patch.object(store, "get_settings", return_value=dict(store.DEFAULT_SETTINGS)), \
             patch.object(store, "db") as mock_db:
            mock_db().collection().document().set = MagicMock()
            result = store.save_settings({"drive_folder_id": "abc123"})
        assert result["drive_folder_id"] == "abc123"

    def test_models_merge(self):
        existing = dict(store.DEFAULT_SETTINGS)
        existing["models"] = {"claude": "old-model", "gemini": "g1", "openai": "o1"}
        with patch.object(store, "get_settings", return_value=existing), \
             patch.object(store, "db") as mock_db:
            mock_db().collection().document().set = MagicMock()
            result = store.save_settings({"models": {"claude": "new-model"}})
        assert result["models"]["claude"] == "new-model"
        assert result["models"]["gemini"] == "g1"


# ---------------------------------------------------------------------------
# update_order: allowed fields filter
# ---------------------------------------------------------------------------
class TestUpdateOrder:
    def test_filters_disallowed_fields(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "get_order", return_value={"id": "123"}):
            mock_update = MagicMock()
            mock_db().collection().document().update = mock_update
            store.update_order("123", {
                "order_no": "OD001",
                "status": "approved",  # should be filtered out
                "scanned_by": "hacker",  # should be filtered out
                "product_name": "ขนมปัง",
            })
        call_args = mock_update.call_args[0][0]
        assert "order_no" in call_args
        assert "product_name" in call_args
        assert "status" not in call_args
        assert "scanned_by" not in call_args
        assert call_args["edited"] is True


# ---------------------------------------------------------------------------
# get_user_role: first-user-is-admin logic
# ---------------------------------------------------------------------------
class TestGetUserRole:
    def test_existing_user_returns_role(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {"role": "approver"}
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            role = store.get_user_role("uid1", "user@test.com")
        assert role == "approver"

    def test_first_user_becomes_admin(self):
        mock_doc = MagicMock()
        mock_doc.exists = False
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "_count_users", return_value=0), \
             patch.object(store, "_create_user_doc") as mock_create:
            mock_db().collection().document().get.return_value = mock_doc
            role = store.get_user_role("uid1", "first@test.com")
        assert role == "super_admin"
        mock_create.assert_called_once_with("uid1", "first@test.com", "super_admin", "system")

    def test_subsequent_user_becomes_staff(self):
        mock_doc = MagicMock()
        mock_doc.exists = False
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "_count_users", return_value=3), \
             patch.object(store, "_create_user_doc") as mock_create:
            mock_db().collection().document().get.return_value = mock_doc
            role = store.get_user_role("uid2", "new@test.com")
        assert role == "staff"
        mock_create.assert_called_once_with("uid2", "new@test.com", "staff", "auto")


# ---------------------------------------------------------------------------
# find_by_order_no: duplicate detection
# ---------------------------------------------------------------------------
class TestFindByOrderNo:
    def test_none_returns_none(self):
        assert store.find_by_order_no(None) is None

    def test_empty_returns_none(self):
        assert store.find_by_order_no("") is None


# ---------------------------------------------------------------------------
# update_user_role: validation
# ---------------------------------------------------------------------------
class TestUpdateUserRole:
    def test_invalid_role_raises(self):
        with pytest.raises(ValueError, match="role"):
            store.update_user_role("uid1", "superadmin")


# ---------------------------------------------------------------------------
# DEFAULT constants validation
# ---------------------------------------------------------------------------
class TestDefaults:
    def test_valid_roles(self):
        assert store.VALID_ROLES == {"super_admin", "admin", "approver", "reviewer", "staff"}

    def test_all_default_roles_present(self):
        for role in store.VALID_ROLES:
            assert role in store.DEFAULT_PERMISSIONS

    def test_admin_has_all_perms(self):
        admin_perms = store.DEFAULT_PERMISSIONS["admin"]
        assert "users" in admin_perms
        assert "settings" in admin_perms
        assert "approve" in admin_perms
        assert "delete" in admin_perms
        assert "export" in admin_perms

    def test_dead_letter_constants(self):
        assert store.MAX_RETRY == 3
        assert store.LOG_RETENTION_DAYS == 90
        assert store.DEAD_LETTER == "dead_letter"


# ---------------------------------------------------------------------------
# fail_pending: dead letter queue after MAX_RETRY
# ---------------------------------------------------------------------------
class TestFailPending:
    def test_first_failure_stays_pending(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {"status": "pending", "retry_count": 0}
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            mock_db().collection().document().update = MagicMock()
            result = store.fail_pending("p1", Exception("oops"))
        assert result == "failed"

    def test_moves_to_dead_letter_after_max_retry(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {"status": "failed", "retry_count": 2,
                                          "filename": "x.jpg", "storage_path": "p/x"}
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            mock_db().collection().document().set = MagicMock()
            mock_db().collection().document().delete = MagicMock()
            result = store.fail_pending("p1", Exception("still failing"))
        assert result == "dead"

    def test_permanent_failure_skips_the_retries(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {"status": "pending", "retry_count": 0}
        with patch.object(store, "db") as mock_db:
            mock_db().collection().document().get.return_value = mock_doc
            result = store.fail_pending("p1", Exception("locked"), permanent=True)
        assert result == "dead"


# ---------------------------------------------------------------------------
# merge_order_page: a re-upload of a signed-off order is a duplicate, not an error
# ---------------------------------------------------------------------------
class TestMergeOrderPageLocked:
    def _run(self, current, data):
        snap = MagicMock()
        snap.exists = True
        snap.to_dict.return_value = current
        with patch.object(store, "db") as mock_db:
            ref = mock_db().collection().document()
            ref.get.return_value = snap
            outcome = store.merge_order_page("o1", data)
        return outcome, ref

    def test_same_page_of_approved_order_is_duplicate(self):
        outcome, ref = self._run({"status": "approved", "pages": [1, 2], "page_total": 2},
                                 {"order_no": "1", "page_no": 2, "page_total": 2})
        assert outcome == "duplicate"
        ref.update.assert_not_called()

    def test_single_page_approved_order_rescan_is_duplicate(self):
        outcome, _ = self._run({"status": "exported"}, {"order_no": "1", "page_no": 1})
        assert outcome == "duplicate"

    def test_new_page_of_approved_order_is_still_locked(self):
        outcome, ref = self._run({"status": "approved", "pages": [1], "page_total": 2},
                                 {"order_no": "1", "page_no": 2, "page_total": 2})
        assert outcome == "locked"
        ref.update.assert_not_called()


# ---------------------------------------------------------------------------
# Permission migration: a release that adds pages must not remove access
# ---------------------------------------------------------------------------
class TestPermissionMigration:
    def test_defaults_include_the_analytics_pages(self):
        for role in ("admin", "approver", "staff"):
            granted = store.DEFAULT_PERMISSIONS[role]
            for key in ("ask", "forecast", "health"):
                assert key in granted, f"{role} missing {key}"

    def test_old_saved_permissions_are_topped_up(self):
        old = {
            "admin": ["dashboard", "scan", "orders", "users", "settings"],
            "approver": ["dashboard", "scan", "orders"],
            "staff": ["dashboard", "scan"],
        }
        with patch.object(store, "get_settings",
                          return_value={"role_permissions": old, "perm_version": 1}), \
             patch.object(store, "db") as db:
            perms = store.get_permissions()
            db.assert_called()      # persisted once, not recomputed on every read
        for role in ("admin", "approver", "staff"):
            for key in ("ask", "forecast", "health"):
                assert key in perms[role]

    def test_current_version_is_left_alone(self):
        saved = {
            "admin": ["dashboard", "users", "settings"],
            "approver": ["dashboard"],
            "staff": ["dashboard"],
        }
        with patch.object(store, "get_settings",
                          return_value={"role_permissions": saved,
                                        "perm_version": store.PERM_VERSION}), \
             patch.object(store, "db") as db:
            perms = store.get_permissions()
            db.assert_not_called()
        # An admin who deliberately removed a page keeps it removed.
        assert "ask" not in perms["approver"]

    def test_admin_cannot_be_locked_out(self):
        with patch.object(store, "get_settings",
                          return_value={"role_permissions": {"admin": []},
                                        "perm_version": store.PERM_VERSION}), \
             patch.object(store, "db"):
            perms = store.get_permissions()
        for must in ("dashboard", "users", "settings"):
            assert must in perms["admin"]


# ---------------------------------------------------------------------------
# Review flags: a scan that lost a column must not pass as complete
# ---------------------------------------------------------------------------
class TestReviewReasons:
    def _lines(self, plan=1.5, unit="KG"):
        return [{"item_no": "M1", "quantity": 3, "plan": plan, "unit": unit}
                for _ in range(3)]

    def test_complete_scan_has_no_reasons(self):
        assert store._review_reasons({
            "plan_total": 23400, "actual_total": 23393, "lines": self._lines()}) == []

    def test_missing_header_totals_are_flagged(self):
        reasons = store._review_reasons({
            "plan_total": None, "actual_total": None, "lines": self._lines()})
        assert any("ยอดผลิต Plan" in r for r in reasons)
        assert any("ยอดผลิตจริง" in r for r in reasons)

    def test_whole_column_missing_is_flagged(self):
        # This is the signature of a crop that cut the right-hand columns away.
        reasons = store._review_reasons({
            "plan_total": 23400, "actual_total": 23393,
            "lines": self._lines(plan=None, unit=None)})
        assert any("ปริมาณที่ต้องใช้" in r for r in reasons)
        assert any("หน่วย" in r for r in reasons)

    def test_one_blank_line_is_not_a_missing_column(self):
        lines = self._lines()
        lines[0]["plan"] = None
        assert store._review_reasons({
            "plan_total": 1, "actual_total": 1, "lines": lines}) == []

    def test_no_lines_means_nothing_to_judge(self):
        assert store._review_reasons({"plan_total": None, "lines": []}) == []


# ---------------------------------------------------------------------------
# 3-stage approval workflow: staff -> reviewer -> approver
# ---------------------------------------------------------------------------
class TestReviewWorkflow:
    def test_new_order_starts_as_staff_draft(self):
        with patch.object(store, "db") as mock_db:
            mock_add = MagicMock()
            mock_add.return_value = (None, MagicMock(id="new-id"))
            mock_db().collection().add = mock_add
            store.add_order({"order_no": "OD001", "lines": []}, "src.jpg", "claude")
        doc = mock_add.call_args[0][0]
        assert doc["status"] == "draft"

    def test_confirm_review_sets_pending_approval(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "get_order", return_value={"id": "o1", "status": "pending_approval"}):
            mock_update = MagicMock()
            mock_db().collection().document().update = mock_update
            store.confirm_review("o1", "reviewer@test.com")
        call_args = mock_update.call_args[0][0]
        assert call_args["status"] == "pending_approval"
        assert call_args["reviewed_by"] == "reviewer@test.com"

    def test_return_order_to_review_records_reason(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "get_order", return_value={"id": "o1", "status": "returned_to_review"}):
            mock_update = MagicMock()
            mock_db().collection().document().update = mock_update
            store.return_order_to_review("o1", "approver@test.com", "ยอดไม่ตรง")
        call_args = mock_update.call_args[0][0]
        assert call_args["status"] == "returned_to_review"
        assert call_args["rejection_reason"] == "ยอดไม่ตรง"
        assert call_args["returned_by"] == "approver@test.com"

    def test_submit_for_review_sets_pending_review(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "get_order", return_value={"id": "o1", "status": "pending_review"}):
            mock_update = MagicMock()
            mock_db().collection().document().update = mock_update
            store.submit_for_review("o1", "staff@test.com")
        call_args = mock_update.call_args[0][0]
        assert call_args["status"] == "pending_review"
        assert call_args["submitted_by"] == "staff@test.com"


# ---------------------------------------------------------------------------
# DEFAULT_PERMISSIONS: reviewer/approver split
# ---------------------------------------------------------------------------
class TestReviewerApproverPermissions:
    def test_reviewer_has_review_perms_not_approve(self):
        reviewer_perms = store.DEFAULT_PERMISSIONS["reviewer"]
        assert "confirm_review" in reviewer_perms
        assert "return_to_review" not in reviewer_perms
        assert "approve" not in reviewer_perms

    def test_approver_has_approve_and_return(self):
        approver_perms = store.DEFAULT_PERMISSIONS["approver"]
        assert "approve" in approver_perms
        assert "return_to_review" in approver_perms
        assert "confirm_review" not in approver_perms

    def test_staff_and_reviewer_can_edit_order(self):
        assert "edit_order" in store.DEFAULT_PERMISSIONS["staff"]
        assert "edit_order" in store.DEFAULT_PERMISSIONS["reviewer"]


class TestLegacySupervisorRole:
    def test_supervisor_user_is_read_as_approver(self):
        with patch.object(store, "db") as mock_db:
            doc = MagicMock(exists=True)
            doc.to_dict.return_value = {"role": "supervisor", "factory_id": "f1"}
            mock_db().collection().document().get.return_value = doc
            info = store.get_user_info("uid1", "sup@test.com")
        assert info["role"] == "approver"
        assert info["factory_id"] == "f1"

    def test_saved_supervisor_permissions_carry_over_to_approver(self):
        saved = {"role_permissions": {"super_admin": ["users"], "admin": ["users"],
                                      "supervisor": ["orders", "approve"], "staff": []},
                 "perm_version": store.PERM_VERSION}
        with patch.object(store, "get_settings", return_value=saved), \
             patch.object(store, "db"):
            perms = store.get_permissions()
        assert "supervisor" not in perms
        assert perms["approver"] == ["orders", "approve"]
        assert "confirm_review" in perms["reviewer"]

    def test_v4_permissions_grant_move_status_to_approver(self):
        saved = {"role_permissions": {"super_admin": ["users"], "admin": ["users"],
                                      "approver": ["orders", "approve"],
                                      "reviewer": ["orders"], "staff": []},
                 "perm_version": 4}
        with patch.object(store, "get_settings", return_value=saved), \
             patch.object(store, "db"):
            perms = store.get_permissions()
        assert "move_status" in perms["approver"]
        assert "move_status" not in perms["reviewer"]


class TestOrdersForExport:
    @staticmethod
    def _doc(i, status):
        d = MagicMock()
        d.id = f"o{i}"
        d.to_dict.return_value = {"status": status, "scanned_at": None}
        return d

    def test_streams_every_match_with_no_page_cap(self):
        docs = [self._doc(i, "approved") for i in range(2500)]
        with patch.object(store, "db") as mock_db:
            q = MagicMock()
            mock_db().collection.return_value = q
            q.where.return_value = q
            q.stream.return_value = iter(docs)
            out = store.orders_for_export(factory_id="f1", status="approved")
        assert len(out) == 2500
        q.limit.assert_not_called()
        assert ("status", "==", "approved") in [c.args for c in q.where.call_args_list]

    def test_status_all_is_not_pushed_into_the_query(self):
        with patch.object(store, "db") as mock_db:
            q = MagicMock()
            mock_db().collection.return_value = q
            q.where.return_value = q
            q.stream.return_value = iter([])
            store.orders_for_export(factory_id="f1", status="all")
        assert [c.args for c in q.where.call_args_list] == [("factory_id", "==", "f1")]


class TestListOrdersStatusFilter:
    @staticmethod
    def _doc(i, status):
        d = MagicMock()
        d.id = f"o{i}"
        d.to_dict.return_value = {"status": status, "scanned_at": None}
        return d

    def test_firestore_filters_the_stages_instead_of_python(self):
        docs = [self._doc(i, "pending_approval") for i in range(5, 9)]
        with patch.object(store, "db") as mock_db:
            q = MagicMock()
            mock_db().collection.return_value = q
            q.where.return_value = q
            q.order_by.return_value = q
            q.limit.return_value = q
            q.stream.return_value = iter(docs)
            out, cursor = store.list_orders(limit=3, statuses=("pending_approval",))
        assert [o["id"] for o in out] == ["o5", "o6", "o7"]
        assert cursor == "o7"
        assert ("status", "in", ["pending_approval"]) in [c.args for c in q.where.call_args_list]
        q.limit.assert_called_once_with(4)

    def test_hidden_orders_do_not_shorten_the_page_without_the_index(self):
        # No composite index yet: fall back to reading and skipping in Python.
        docs = [self._doc(i, "draft") for i in range(5)] + \
               [self._doc(i, "pending_approval") for i in range(5, 9)]
        with patch.object(store, "db") as mock_db:
            q = MagicMock()
            mock_db().collection.return_value = q
            q.where.return_value = q
            q.order_by.return_value = q
            q.limit.return_value = q
            q.stream.side_effect = [RuntimeError("needs index"), iter(docs)]
            out, cursor = store.list_orders(limit=3, statuses=("pending_approval",))
        assert [o["id"] for o in out] == ["o5", "o6", "o7"]
        assert cursor == "o7"


class TestFutureDocumentDate:
    def test_date_weeks_ahead_is_flagged_as_a_likely_day_month_swap(self):
        with patch("firestore_store._days_from_today", return_value="2026-09-28"):
            reasons = store._review_reasons({"document_date": "2026-10-09", "lines": []})
        assert any("อยู่ในอนาคต" in r for r in reasons)

    def test_date_within_the_grace_period_is_not_flagged(self):
        with patch("firestore_store._days_from_today", return_value="2026-09-28"):
            assert store._review_reasons({"document_date": "2026-09-25", "lines": []}) == []

    def test_missing_date_is_not_flagged_here(self):
        assert store._review_reasons({"document_date": None, "lines": []}) == []


class TestCounts:
    def test_sap_pending_is_approved_minus_exported(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "_count", side_effect=[1420, 1050]):
            q = MagicMock(); mock_db().collection.return_value = q; q.where.return_value = q
            assert store.sap_pending_count(factory_id="f1") == 370

    def test_sap_pending_is_none_without_the_index(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "_count", side_effect=Exception("needs index")):
            q = MagicMock(); mock_db().collection.return_value = q; q.where.return_value = q
            assert store.sap_pending_count(factory_id="f1") is None

    def test_status_counts_covers_every_stage(self):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "_count", return_value=7):
            q = MagicMock(); mock_db().collection.return_value = q; q.where.return_value = q
            out = store.status_counts(factory_id="f1")
        assert set(out) == set(store.ORDER_STATUSES)
        assert all(v == 7 for v in out.values())


class TestSapStatusCounted:
    @staticmethod
    def _doc(date, exported=False):
        d = MagicMock()
        d.to_dict.return_value = {"document_date": date, "exported_at": "x" if exported else None}
        return d

    def _run(self, counts, docs):
        with patch.object(store, "db") as mock_db, \
             patch.object(store, "_count", side_effect=counts):
            q = MagicMock(); mock_db().collection.return_value = q
            q.where.return_value = q; q.order_by.return_value = q
            q.stream.return_value = iter(docs)
            return store.sap_status_counted(factory_id="f1"), q

    def test_oldest_is_the_first_unexported_in_date_order(self):
        docs = [self._doc(""), self._doc("2026-01-02", exported=True),
                self._doc("2026-01-05"), self._doc("2026-02-01")]
        out, q = self._run([10, 7], docs)
        assert out == {"pending": 3, "exported": 7, "oldest_pending": "2026-01-05"}
        q.order_by.assert_called_once_with("document_date")

    def test_nothing_pending_reads_no_orders(self):
        out, q = self._run([5, 5], [])
        assert out == {"pending": 0, "exported": 5, "oldest_pending": None}
        q.stream.assert_not_called()


class TestParkPending:
    def test_keeps_the_retry_count(self):
        with patch.object(store, "db") as mock_db:
            ref = mock_db().collection().document()
            assert store.park_pending("p1", "quota") == "failed"
        fields = ref.update.call_args[0][0]
        assert fields["status"] == "failed"
        assert "retry_count" not in fields


# ---------------------------------------------------------------------------
# settings cache: permission checks no longer read settings on every request
# ---------------------------------------------------------------------------
class TestSettingsCache:
    def _db(self, mock_db, data):
        doc = MagicMock()
        doc.exists = True
        doc.to_dict.return_value = data
        mock_db.return_value.collection.return_value.document.return_value.get.return_value = doc
        return mock_db.return_value.collection.return_value.document.return_value.get

    def test_second_read_is_cached(self):
        with patch.object(store, "db") as mock_db:
            get = self._db(mock_db, {"provider": "claude"})
            assert store.get_settings()["provider"] == "claude"
            assert store.get_settings()["provider"] == "claude"
            assert get.call_count == 1

    def test_provider_defaults_to_gemini(self):
        with patch.object(store, "db") as mock_db:
            self._db(mock_db, {"drive_folder_id": "x"})
            assert store.get_settings()["provider"] == "gemini"

    def test_callers_cannot_change_the_cached_copy(self):
        with patch.object(store, "db") as mock_db:
            self._db(mock_db, {"models": {"claude": "m1"}})
            store.get_settings()["models"]["claude"] = "changed"
            assert store.get_settings()["models"]["claude"] == "m1"
            # ...nor the defaults behind it.
            assert store.DEFAULT_SETTINGS["models"].get("claude") != "changed"

    def test_save_settings_clears_cache(self):
        with patch.object(store, "db") as mock_db:
            get = self._db(mock_db, {"provider": "claude"})
            store.get_settings()
            store.save_settings({"provider": "gemini"})
            store.get_settings()
            assert get.call_count >= 2

    def test_cache_expires(self, monkeypatch):
        with patch.object(store, "db") as mock_db:
            get = self._db(mock_db, {})
            store.get_settings()
            real = store.time.monotonic
            monkeypatch.setattr(store.time, "monotonic",
                                lambda: real() + store.SETTINGS_CACHE_TTL + 1)
            store.get_settings()
            assert get.call_count == 2


# ---------------------------------------------------------------------------
# orders_for_export: a date range is read from Firestore, not filtered in Python
# ---------------------------------------------------------------------------
class TestOrdersForExportRange:
    def _query(self, mock_db, rows=()):
        q = MagicMock(name="query")
        q.where.return_value = q
        q.order_by.return_value = q
        docs = []
        for i, r in enumerate(rows):
            d = MagicMock()
            d.id = f"o{i}"
            d.to_dict.return_value = dict(r)
            docs.append(d)
        q.stream.return_value = docs
        mock_db.return_value.collection.return_value = q
        return q

    def _wheres(self, q):
        return [c.args for c in q.where.call_args_list]

    def test_document_date_range_goes_to_firestore(self):
        with patch.object(store, "db") as mock_db:
            q = self._query(mock_db, [{"document_date": "2026-12-01"}])
            out = store.orders_for_export("f1", "approved", "document_date",
                                          "2026-12-01", "2026-12-03")
        w = self._wheres(q)
        assert ("document_date", ">=", "2026-12-01") in w
        assert ("document_date", "<=", "2026-12-03") in w
        assert [o["id"] for o in out] == ["o0"]

    def test_scanned_at_range_uses_bangkok_days(self):
        import datetime as dt
        with patch.object(store, "db") as mock_db:
            q = self._query(mock_db)
            store.orders_for_export("f1", "approved", "scanned_at",
                                    "2026-12-01", "2026-12-01")
        w = {(a[0], a[1]): a[2] for a in self._wheres(q)}
        lo, hi = w[("scanned_at", ">=")], w[("scanned_at", "<")]
        assert lo.utcoffset() == dt.timedelta(hours=7)
        assert hi - lo == dt.timedelta(days=1)

    def test_no_dates_reads_whole_status(self):
        with patch.object(store, "db") as mock_db:
            q = self._query(mock_db)
            store.orders_for_export("f1", "approved", "document_date", None, None)
        assert all(a[0] != "document_date" for a in self._wheres(q))

    def test_all_factories_does_not_need_a_missing_index(self):
        with patch.object(store, "db") as mock_db:
            q = self._query(mock_db)
            store.orders_for_export(None, "approved", "document_date",
                                    "2026-12-01", "2026-12-03")
        assert all(a[0] != "document_date" for a in self._wheres(q))

    def test_falls_back_to_full_read_when_index_missing(self):
        with patch.object(store, "db") as mock_db:
            q = self._query(mock_db, [{"document_date": "2026-12-01"}])
            calls = {"n": 0}
            rows = q.stream.return_value

            def stream():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise Exception("FAILED_PRECONDITION: needs index")
                return rows
            q.stream.side_effect = stream
            out = store.orders_for_export("f1", "approved", "document_date",
                                          "2026-12-01", "2026-12-03")
        assert calls["n"] == 2
        assert len(out) == 1


class TestListOrdersKeep:
    def _db(self, mock_db, rows):
        q = MagicMock(name="query")
        q.where.return_value = q
        q.order_by.return_value = q
        q.limit.return_value = q
        docs = []
        for i, r in enumerate(rows):
            d = MagicMock()
            d.id = f"o{i}"
            d.to_dict.return_value = dict(r)
            docs.append(d)
        q.stream.return_value = docs
        mock_db.return_value.collection.return_value = q
        return q

    def test_keep_fills_the_page_from_unlimited_stream(self):
        rows = [{"status": "approved", "exported_at": "x"}] * 3 + \
               [{"status": "approved"}] * 3
        with patch.object(store, "db") as mock_db:
            q = self._db(mock_db, rows)
            out, nxt = store.list_orders(limit=2, factory_id="f1", statuses=("approved",),
                                         keep=lambda o: not o.get("exported_at"))
        q.limit.assert_not_called()     # a limit would cut off before the page fills
        assert [o["id"] for o in out] == ["o3", "o4"]
        assert nxt == "o4"

    def test_without_keep_the_query_is_limited(self):
        with patch.object(store, "db") as mock_db:
            q = self._db(mock_db, [{"status": "draft"}])
            store.list_orders(limit=5, factory_id="f1", statuses=("draft",))
        q.limit.assert_called_once_with(6)


class TestDashboardStatsDoc:
    def test_all_factories_id_is_not_reserved(self):
        assert store._dash_stats_id("__all__") == "all_factories"
        assert store._dash_stats_id("abc") == "abc"

    def test_round_trip(self):
        with patch.object(store, "db") as mock_db:
            ref = mock_db.return_value.collection.return_value.document.return_value
            store.save_dashboard_stats("f1", {"uploaders": []}, 12.5)
            ref.set.assert_called_once_with({"at": 12.5, "stats": {"uploaders": []}})
            doc = MagicMock(exists=True)
            doc.to_dict.return_value = {"at": 12.5, "stats": {"uploaders": []}}
            ref.get.return_value = doc
            assert store.get_dashboard_stats("f1") == {"at": 12.5, "stats": {"uploaders": []}}
            ref.get.return_value = MagicMock(exists=False)
            assert store.get_dashboard_stats("f1") is None
