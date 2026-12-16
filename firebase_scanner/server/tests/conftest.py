"""Shared test setup: no test may see another test's cached settings or user."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import auth  # noqa: E402
import firestore_store as store  # noqa: E402


def _no_real_backend(*_a, **_k):
    raise RuntimeError("tests must not reach the real Firestore/Storage; patch store.db")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """This machine has credentials for the live project: never let a test use them."""
    monkeypatch.setattr(store, "db", _no_real_backend)
    monkeypatch.setattr(store, "bucket", _no_real_backend)


@pytest.fixture(autouse=True)
def _clear_process_caches():
    store.invalidate_settings_cache()
    auth.forget_user()
    import analytics
    analytics._cache.clear()
    analytics._stats_cache.clear()
    yield
    store.invalidate_settings_cache()
    auth.forget_user()
