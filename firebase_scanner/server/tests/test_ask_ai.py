"""ถาม AI: an answer may only ever come from the asker's own factory."""
import inspect
from unittest.mock import patch

import pytest

import ask_ai


@pytest.fixture(autouse=True)
def _empty_answer_cache():
    ask_ai._answer_cache.clear()
    yield
    ask_ai._answer_cache.clear()


def _orders_by_factory(factory_id=None, force=False):
    return {"f1": [{"id": "a", "factory_id": "f1"}],
            "f2": [{"id": "b", "factory_id": "f2"}],
            None: [{"id": "a"}, {"id": "b"}]}[factory_id]


def _ask(question, factory_id):
    with patch.object(ask_ai.analytics, "load_orders", side_effect=_orders_by_factory) as lo, \
         patch.object(ask_ai, "_plan", return_value={"intent": "unsupported"}) as plan:
        out = ask_ai.ask(question, "gemini", "k", "m", factory_id=factory_id)
    return out, lo, plan


class TestFactoryScope:
    def test_factory_id_must_be_given(self):
        # No default: forgetting it must fail, not quietly read every factory.
        param = inspect.signature(ask_ai.ask).parameters["factory_id"]
        assert param.default is inspect.Parameter.empty
        with pytest.raises(TypeError):
            ask_ai.ask("q", "gemini", "k", "m")

    def test_reads_only_the_askers_factory(self):
        _, lo, plan = _ask("ใช้แป้งเท่าไหร่", "f1")
        lo.assert_called_once_with(factory_id="f1")
        # The model is shown that factory's orders only (material/product names).
        assert plan.call_args.args[1] == [{"id": "a", "factory_id": "f1"}]

    def test_super_admin_reads_every_factory(self):
        _, lo, _ = _ask("ใช้แป้งเท่าไหร่", None)
        lo.assert_called_once_with(factory_id=None)

    def test_cached_answer_is_not_served_to_another_factory(self):
        first, _, _ = _ask("ใช้แป้งเท่าไหร่", "f1")
        assert first["cached"] is False
        other, lo, plan = _ask("ใช้แป้งเท่าไหร่", "f2")
        assert other["cached"] is False
        lo.assert_called_once_with(factory_id="f2")
        plan.assert_called_once()

    def test_same_factory_still_uses_the_cache(self):
        _ask("ใช้แป้งเท่าไหร่", "f1")
        again, lo, _ = _ask("  ใช้แป้งเท่าไหร่ ", "f1")
        assert again["cached"] is True
        lo.assert_not_called()

    def test_super_admin_cache_is_separate_from_a_factory(self):
        _ask("ใช้แป้งเท่าไหร่", None)
        out, _, _ = _ask("ใช้แป้งเท่าไหร่", "f1")
        assert out["cached"] is False
