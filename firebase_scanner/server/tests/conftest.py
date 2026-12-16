"""Shared test setup: no test may see another test's cached settings or user."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

import auth  # noqa: E402
import firestore_store as store  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_process_caches():
    store.invalidate_settings_cache()
    auth.forget_user()
    yield
    store.invalidate_settings_cache()
    auth.forget_user()
