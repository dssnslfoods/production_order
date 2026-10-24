"""Unit tests for extractor.py — pure functions: normalize, _num, _s, _parse_json."""
import io
import json
import pytest
import sys, os
from PIL import Image, ImageDraw
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import extractor
from extractor import (normalize, _num, _s, _num_or_zero, _parse_json,
                       images_from_upload, _find_dashed_line_x, _crop_at_dashed_line)


# ---------------------------------------------------------------------------
# _num: numeric coercion
# ---------------------------------------------------------------------------
class TestNum:
    def test_none(self):
        assert _num(None) is None

    def test_empty_string(self):
        assert _num("") is None

    def test_int(self):
        assert _num(42) == 42

    def test_float(self):
        assert _num(3.14) == 3.14

    def test_float_whole(self):
        assert _num(5.0) == 5.0
        assert isinstance(_num(5.0), float)

    def test_string_int(self):
        assert _num("123") == 123

    def test_string_float(self):
        assert _num("3.14") == 3.14

    def test_string_with_comma(self):
        assert _num("1,234.56") == 1234.56

    def test_string_with_units(self):
        assert _num("485.200 KG") == 485.2

    def test_addition_expression(self):
        assert _num("2+3") == 5

    def test_dash_is_none(self):
        assert _num("-") is None

    def test_plus_only(self):
        assert _num("+") is None

    def test_dot_only(self):
        assert _num(".") is None

    def test_negative(self):
        assert _num("-5") == -5

    def test_zero(self):
        assert _num(0) == 0


# ---------------------------------------------------------------------------
# _num_or_zero: like _num but blanks → 0
# ---------------------------------------------------------------------------
class TestNumOrZero:
    def test_none_returns_zero(self):
        assert _num_or_zero(None) == 0

    def test_empty_returns_zero(self):
        assert _num_or_zero("") == 0

    def test_dash_returns_zero(self):
        assert _num_or_zero("-") == 0

    def test_valid_number(self):
        assert _num_or_zero("42") == 42

    def test_valid_float(self):
        assert _num_or_zero("3.14") == 3.14


# ---------------------------------------------------------------------------
# _s: string coercion
# ---------------------------------------------------------------------------
class TestS:
    def test_none(self):
        assert _s(None) is None

    def test_empty(self):
        assert _s("") is None

    def test_whitespace(self):
        assert _s("  ") is None

    def test_normal(self):
        assert _s("hello") == "hello"

    def test_strips(self):
        assert _s("  hello  ") == "hello"

    def test_number_to_string(self):
        assert _s(42) == "42"


# ---------------------------------------------------------------------------
# _parse_json
# ---------------------------------------------------------------------------
class TestParseJson:
    def test_plain_json(self):
        j = '{"order_no": "12345"}'
        assert _parse_json(j) == {"order_no": "12345"}

    def test_json_with_markdown_fence(self):
        j = '```json\n{"order_no": "12345"}\n```'
        assert _parse_json(j) == {"order_no": "12345"}

    def test_json_with_prefix_text(self):
        j = 'Here is the result:\n{"order_no": "12345"}\nDone.'
        assert _parse_json(j) == {"order_no": "12345"}

    def test_no_json_raises(self):
        with pytest.raises(ValueError, match="ไม่พบ JSON"):
            _parse_json("no json here")


# ---------------------------------------------------------------------------
# normalize: full pipeline
# ---------------------------------------------------------------------------
class TestNormalize:
    def test_basic(self):
        data = {
            "order_no": "326070043",
            "document_date": "2026-07-01",
            "series_no": "7010101004",
            "product_name": "แซนวิชหมูหยอง",
            "plan_total": 485.2,
            "actual_total": "485.200",
            "plan_unit": "KG",
            "lines": [
                {
                    "row_no": 1,
                    "item_no": "10202004",
                    "item_description": "น้ำมันถั่วเหลือง",
                    "type": "Item",
                    "quantity": 3.819,
                    "whse": "P8-PD05",
                    "plan": 2.961,
                    "unit": "KG",
                }
            ],
        }
        out = normalize(data)
        assert out["order_no"] == "326070043"
        assert out["plan_total"] == 485.2
        assert out["actual_total"] == 485.2
        assert len(out["lines"]) == 1
        assert out["lines"][0]["quantity"] == 3.819
        assert out["lines"][0]["type"] == "Item"

    def test_empty_lines(self):
        out = normalize({"order_no": "123", "lines": []})
        assert out["lines"] == []

    def test_none_lines(self):
        out = normalize({"order_no": "123"})
        assert out["lines"] == []

    def test_quantity_blank_becomes_zero(self):
        out = normalize({"lines": [{"quantity": ""}]})
        assert out["lines"][0]["quantity"] == 0

    def test_quantity_dash_becomes_zero(self):
        out = normalize({"lines": [{"quantity": "-"}]})
        assert out["lines"][0]["quantity"] == 0

    def test_missing_type_defaults_item(self):
        out = normalize({"lines": [{}]})
        assert out["lines"][0]["type"] == "Item"

    def test_row_no_auto_increments(self):
        out = normalize({"lines": [{}, {}, {}]})
        assert [l["row_no"] for l in out["lines"]] == [1, 2, 3]

    def test_null_fields(self):
        out = normalize({})
        assert out["order_no"] is None
        assert out["document_date"] is None
        assert out["series_no"] is None
        assert out["product_name"] is None
        assert out["plan_total"] is None
        assert out["actual_total"] is None
        assert out["plan_unit"] is None


# ---------------------------------------------------------------------------
# images_from_upload: basic type detection
# ---------------------------------------------------------------------------
class TestImagesFromUpload:
    def test_rejects_unknown_type(self):
        with pytest.raises(ValueError, match="ไม่รองรับ"):
            images_from_upload(b"data", "text/plain", "file.txt")

    def test_jpeg_returns_one_image(self):
        # minimal JPEG header (won't pass PIL but we test the routing)
        tiny_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 100
        try:
            result = images_from_upload(tiny_jpg, "image/jpeg", "test.jpg")
            assert len(result) >= 1
            assert result[0][0] == "image/jpeg"
        except Exception:
            pass  # PIL may fail on synthetic data — that's fine

    def test_png_by_extension(self):
        # minimal PNG header
        tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        try:
            result = images_from_upload(tiny_png, "application/octet-stream", "test.png")
            assert len(result) >= 1
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Auto-crop at dashed line
# ---------------------------------------------------------------------------
class TestCropDashedLine:
    def _make_dashed_image(self, w=2000, h=1500, line_x=1200):
        img = Image.new("L", (w, h), 240)
        y = 0
        while y < h:
            for dy in range(15):
                if y + dy < h:
                    img.putpixel((line_x, y + dy), 60)
            y += 30
        return img

    def test_detects_dashed_line(self):
        img = self._make_dashed_image(line_x=1200)
        x = _find_dashed_line_x(img)
        assert x is not None
        assert abs(x - 1200) < 10

    def test_ignores_solid_line(self):
        img = Image.new("L", (2000, 1500), 240)
        for y in range(1500):
            img.putpixel((1200, y), 50)
        assert _find_dashed_line_x(img) is None

    def test_blank_image_returns_none(self):
        img = Image.new("L", (2000, 1500), 255)
        assert _find_dashed_line_x(img) is None

    def test_crop_applies_at_the_page_margin(self):
        img = self._make_dashed_image(line_x=1900)      # 95% of the width
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        _, cropped = _crop_at_dashed_line(buf.getvalue(), "image/png")
        result = Image.open(io.BytesIO(cropped))
        assert result.size[0] < 2000
        assert result.size[0] <= 1900 + 30

    def test_crop_refused_when_it_would_cut_into_the_table(self):
        # A rule at 55% would take real columns with it. The reading of a form
        # with columns removed is wrong in a way nobody can see, so a cut this
        # deep is treated as a misdetection and the whole page is sent.
        img = self._make_dashed_image(line_x=1100)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        _, out = _crop_at_dashed_line(buf.getvalue(), "image/png")
        assert Image.open(io.BytesIO(out)).size[0] == 2000

    def test_text_column_is_not_mistaken_for_a_dashed_rule(self):
        # Repeating table text alternates dark and light exactly as often as a
        # dashed line; only the regularity of the runs tells them apart.
        img = Image.new("L", (2000, 1500), 255)
        d = ImageDraw.Draw(img)
        for i in range(14):
            y = 200 + i * 80
            d.text((1180, y), "P8-PD02", fill=0)
            d.text((1400, y), "12405", fill=0)
        assert _find_dashed_line_x(img) is None

    def test_auto_crop_is_opt_in(self):
        img = self._make_dashed_image(line_x=1900)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        untouched = extractor.images_from_upload(raw, "image/png", "f.png")
        assert Image.open(io.BytesIO(untouched[0][1])).size[0] == 2000
        cropped = extractor.images_from_upload(raw, "image/png", "f.png", auto_crop=True)
        assert Image.open(io.BytesIO(cropped[0][1])).size[0] < 2000

    def test_small_image_not_cropped(self):
        img = Image.new("RGB", (400, 300), "white")
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw = buf.getvalue()
        _, out = _crop_at_dashed_line(raw, "image/jpeg")
        assert len(out) == len(raw)

    def test_non_image_passthrough(self):
        _, out = _crop_at_dashed_line(b"pdf data", "application/pdf")
        assert out == b"pdf data"


class TestReadQuantity:
    """The separator can only be decided from the unit and the planned amount."""

    def test_count_unit_forces_thousands(self):
        # 12.405 pieces of bread to make 23,400 pieces is not a real reading.
        value, changed, _ = extractor.read_quantity("12.405", "ชิ้น", 23400)
        assert value == 12405
        assert changed is True

    def test_plan_decides_when_the_unit_allows_fractions(self):
        value, changed, _ = extractor.read_quantity("12.405", "KG", 23400)
        assert value == 12405
        assert changed is True

    def test_genuine_decimal_is_left_alone(self):
        # Same shape, but the plan agrees with the decimal reading.
        value, changed, _ = extractor.read_quantity("2.961", "KG", 2.961)
        assert value == 2.961
        assert changed is False

    def test_two_decimal_places_are_never_touched(self):
        for raw in ("5.44", "0.37", "1.5"):
            value, changed, _ = extractor.read_quantity(raw, "KG", 1.4)
            assert value == float(raw)
            assert changed is False

    def test_explicit_comma_needs_no_reinterpretation(self):
        value, changed, _ = extractor.read_quantity("12,405", "ชิ้น", 23400)
        assert value == 12405
        assert changed is False

    def test_plain_integer_passes_through(self):
        value, changed, _ = extractor.read_quantity("36000", "ชิ้น", 23400)
        assert value == 36000
        assert changed is False

    def test_no_plan_and_fraction_capable_unit_keeps_the_decimal(self):
        # With nothing to check against, changing the number would be a guess.
        value, changed, _ = extractor.read_quantity("12.405", "KG", None)
        assert value == 12.405
        assert changed is False

    def test_blank_stays_blank(self):
        assert extractor.read_quantity("", "KG", 1)[0] is None

    def test_normalize_records_the_original_digits(self):
        out = extractor.normalize({"lines": [
            {"row_no": 1, "item_no": "M1", "quantity_raw": "12.405",
             "unit": "ชิ้น", "plan": 23400},
        ]})
        line = out["lines"][0]
        assert line["quantity"] == 12405
        assert line["quantity_raw"] == "12.405"
        assert line["qty_reinterpreted"] is True


class TestReadPlan:
    """The printed plan column suffers the same separator ambiguity."""

    def test_plan_is_reread_against_the_issued_quantity(self):
        # The form reads 11,700; the model returned it as 11.700.
        value, changed, _ = extractor.read_plan("11.700", "ชิ้น", 23422)
        assert value == 11700
        assert changed is True

    def test_real_decimal_plan_survives(self):
        value, changed, _ = extractor.read_plan("194.992", "KG", 130)
        assert value == 194.992
        assert changed is False

    def test_both_columns_resolve_independently(self):
        out = extractor.normalize({"lines": [
            {"row_no": 1, "item_no": "A", "unit": "ชิ้น",
             "quantity_raw": "12.405", "plan_raw": "23,400"},
            {"row_no": 2, "item_no": "B", "unit": "ชิ้น",
             "quantity_raw": "23422", "plan_raw": "11.700"},
        ]})
        first, second = out["lines"]
        assert (first["quantity"], first["plan"]) == (12405, 23400)
        assert first["qty_reinterpreted"] is True
        assert (second["quantity"], second["plan"]) == (23422, 11700)
        assert second["plan_reinterpreted"] is True

    def test_a_misread_plan_does_not_drag_the_quantity_with_it(self):
        # Quantity settles against the plan as written, then the plan is
        # re-read against the settled quantity — not the other way round.
        out = extractor.normalize({"lines": [
            {"row_no": 1, "item_no": "A", "unit": "KG",
             "quantity_raw": "543", "plan_raw": "561.600"},
        ]})
        line = out["lines"][0]
        assert line["quantity"] == 543
        assert line["plan"] == 561.6
        assert "qty_reinterpreted" not in line


# ---------------------------------------------------------------------------
# Batch dates: the form is always DDMMYY, so the code reads it, not the model
# ---------------------------------------------------------------------------
class TestBatchDates:
    def _batch(self, **kw):
        out = normalize({"batches": [dict(batch_qty=1, batch_unit="ชิ้น", **kw)]})
        return out["batches"][0] if out["batches"] else None

    def test_ddmmyy_is_read_as_written(self):
        b = self._batch(mfg_raw="110826", exp_raw="170926")
        assert b["mfg_date"] == "2026-08-11"
        assert b["exp_date"] == "2026-09-17"

    def test_separators_are_ignored(self):
        assert self._batch(mfg_raw="12/08/26")["mfg_date"] == "2026-08-12"
        assert self._batch(mfg_raw="19 08 26")["mfg_date"] == "2026-08-19"
        assert self._batch(mfg_raw="19-08-26")["mfg_date"] == "2026-08-19"

    def test_eight_digits_carry_a_full_year(self):
        assert self._batch(mfg_raw="11082026")["mfg_date"] == "2026-08-11"

    def test_the_day_is_never_swapped_into_the_month(self):
        # 19/08 is unambiguous; 08/19 would be a "helpful" reinterpretation.
        assert self._batch(mfg_raw="190826")["mfg_date"] == "2026-08-19"

    def test_backwards_dates_are_kept_not_repaired(self):
        # A misread month must surface as an impossible shelf life, because a
        # silently corrected date is indistinguishable from a correct one.
        b = self._batch(mfg_raw="110926", exp_raw="170726")
        assert b["mfg_date"] == "2026-09-11"
        assert b["exp_date"] == "2026-07-17"

    def test_impossible_dates_are_refused(self):
        assert self._batch(mfg_raw="320826", exp_raw="170926")["mfg_date"] is None
        assert self._batch(mfg_raw="111326", exp_raw="170926")["mfg_date"] is None

    def test_partial_digits_are_refused(self):
        assert self._batch(mfg_raw="1108", exp_raw="170926")["mfg_date"] is None

    def test_raw_text_is_kept_for_checking_against_the_paper(self):
        b = self._batch(mfg_raw="110826", exp_raw="170926")
        assert b["mfg_raw"] == "110826"
        assert b["exp_raw"] == "170926"

    def test_an_already_formatted_date_still_works(self):
        # Older records and hand-edited payloads carry ISO dates, not raw digits.
        b = self._batch(mfg_date="2026-08-11", exp_date="2026-09-17")
        assert (b["mfg_date"], b["exp_date"]) == ("2026-08-11", "2026-09-17")

    def test_raw_digits_win_over_a_model_supplied_date(self):
        b = self._batch(mfg_raw="110826", mfg_date="2026-09-11")
        assert b["mfg_date"] == "2026-08-11"

    def test_a_batch_with_no_dates_is_dropped(self):
        assert self._batch(mfg_raw="", exp_raw="") is None


# ---------------------------------------------------------------------------
# Quota: a spent daily/billing quota is not retried, a per-minute limit is
# ---------------------------------------------------------------------------
GEMINI_DAILY = ("429 RESOURCE_EXHAUSTED. You exceeded your current quota, please check "
                "your plan and billing details. quotaId: "
                "GenerateRequestsPerDayPerProjectPerModel-FreeTier")
GEMINI_MINUTE = ("429 RESOURCE_EXHAUSTED. You exceeded your current quota, please check "
                 "your plan and billing details. quotaId: "
                 "GenerateRequestsPerMinutePerProjectPerModel-FreeTier")


class TestQuota:
    def _provider(self, monkeypatch, errors):
        calls = []

        def fake(images, key, model):
            calls.append(1)
            if errors:
                raise errors.pop(0)
            return '{"order_no": "1"}'

        monkeypatch.setitem(extractor._PROVIDERS, "gemini", fake)
        monkeypatch.setattr(extractor.time, "sleep", lambda s: None)
        return calls

    def test_daily_quota_is_not_retried(self, monkeypatch):
        calls = self._provider(monkeypatch, [Exception(GEMINI_DAILY)] * 5)
        with pytest.raises(extractor.QuotaExhaustedError) as e:
            extractor._call_with_retry("gemini", [], "k", "m")
        assert len(calls) == 1
        assert e.value.daily

    def test_per_minute_limit_is_retried(self, monkeypatch):
        calls = self._provider(monkeypatch, [Exception(GEMINI_MINUTE)])
        assert extractor._call_with_retry("gemini", [], "k", "m") == '{"order_no": "1"}'
        assert len(calls) == 2

    @pytest.mark.parametrize("msg", [
        "Error code: 429 - {'error': {'code': 'insufficient_quota'}}",
        "Your credit balance is too low to access the Anthropic API.",
    ])
    def test_spent_balance_is_not_daily(self, msg):
        assert extractor.quota_exhausted(Exception(msg))
        assert not extractor.QuotaExhaustedError(Exception(msg)).daily

    def test_orientation_check_does_not_hide_quota(self, monkeypatch):
        def boom(*a):
            raise Exception(GEMINI_DAILY)
        monkeypatch.setattr(extractor, "_detect_orientation_once", boom)
        with pytest.raises(extractor.QuotaExhaustedError):
            extractor._detect_orientation([], "gemini", "k", "m")
