"""Unit tests for product_lookup_service.py (A4).

Tests the pipeline service in isolation: no real DB (SQLite in-memory),
no real HTTP calls (OFF client mocked), no real OpenAI calls (monkeypatched).

Coverage:
- parse_nutrition (formerly _parse_nutrition in telegram.py)
- _parse_portion_grams
- BarcodeOFFStrategy: barcode found (with/without portion), not found, no barcode
- VisionFallbackStrategy: happy path, vision_result=None
- Pipeline runner (resolve_meal_nutrition): barcode wins, vision fallback, both fail
- strategy_tried tracking in signals
- resolution_source / resolution_signals surfaced correctly
- /reprocess path: image inputs go through the pipeline
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.services import ai_call_log_service as ai_log
from app.services.open_food_facts_service import OFFLookupResult
from app.services.product_lookup_service import (
    BarcodeOFFStrategy,
    ImageSignals,
    LabelOCRStrategy,
    NameOFFStrategy,
    NameWebSearchStrategy,
    SavedFoodRAGStrategy,
    VisionFallbackStrategy,
    _build_pipeline,
    _build_rag_query_text,
    _parse_label_json,
    _parse_portion_grams,
    _parse_web_nutrition_response,
    _scale_label_nutrition,
    _scale_off_nutrition,
    parse_nutrition,
    resolve_meal_nutrition,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_NUTRITION = {
    "foods": ["Pringles Original"],
    "calories": 524,
    "protein": 6,
    "fats": 30,
    "carbs": 55,
    "portion": "1 tube (150g)",
}

_OFF_RESULT = OFFLookupResult(
    barcode="4607195501226",
    off_code="4607195501226",
    product_name="Чипсы Pringles Original",
    brand="Pringles",
    calories_per_100g=520.0,
    proteins_per_100g=5.5,
    fats_per_100g=31.0,
    carbohydrates_per_100g=53.0,
    raw_data={"code": "4607195501226"},
    from_cache=False,
)


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        yield session
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture(autouse=True)
def patch_ai_log_session(monkeypatch):
    """Point ai_call_log_service.SessionLocal at an in-memory SQLite DB."""
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(ai_log, "SessionLocal", Session)
    yield
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture(autouse=True)
def patch_product_lookup_session(monkeypatch):
    """Point product_lookup_service.SessionLocal at an in-memory SQLite DB."""
    import app.services.product_lookup_service as pls

    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(pls, "SessionLocal", Session)
    yield
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture(autouse=True)
def default_no_name_search(monkeypatch):
    """Default the A8 name-search to a miss so no test makes a real OFF search
    call; the NameOFFStrategy tests override this with an explicit monkeypatch."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=None),
    )


@pytest.fixture(autouse=True)
def default_no_label_ocr(monkeypatch):
    """Default the A10 label-OCR to a null-basis miss so existing pipeline
    tests make no real OpenAI calls; LabelOCRStrategy tests override this."""
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService,
        "extract_nutrition_label",
        AsyncMock(return_value=json.dumps({"basis": None})),
    )


@pytest.fixture(autouse=True)
def default_no_web_search(monkeypatch):
    """Default the A9 web_search to a no-identification miss so existing pipeline
    tests make no real Responses-API calls; NameWebSearchStrategy tests override this.
    """
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService,
        "web_search_nutrition",
        AsyncMock(return_value=json.dumps({"identification": None})),
    )


# ---------------------------------------------------------------------------
# parse_nutrition
# ---------------------------------------------------------------------------


def test_parse_nutrition_accepts_json_string():
    result = parse_nutrition(json.dumps(_NUTRITION))
    assert result["calories"] == 524
    assert result["foods"] == ["Pringles Original"]


def test_parse_nutrition_accepts_dict():
    result = parse_nutrition(dict(_NUTRITION))
    assert result["carbs"] == 55


def test_parse_nutrition_normalizes_string_foods():
    raw = {**_NUTRITION, "foods": "chips"}
    assert parse_nutrition(raw)["foods"] == ["chips"]


def test_parse_nutrition_normalizes_empty_foods():
    raw = {**_NUTRITION, "foods": []}
    assert parse_nutrition(raw)["foods"] == []


def test_parse_nutrition_coerces_non_string_foods():
    raw = {**_NUTRITION, "foods": [{"name": "chips"}, 42]}
    result = parse_nutrition(raw)
    assert all(isinstance(x, str) for x in result["foods"])


def test_parse_nutrition_rejects_null():
    with pytest.raises(ValueError, match="expected a JSON object"):
        parse_nutrition("null")


def test_parse_nutrition_rejects_missing_keys():
    with pytest.raises(ValueError, match="missing keys"):
        parse_nutrition(json.dumps({"foods": []}))


# ---------------------------------------------------------------------------
# _parse_portion_grams
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "portion, expected",
    [
        ("1 serving (300g)", 300.0),
        ("200г", 200.0),
        ("150 g", 150.0),
        ("1 tube (150g)", 150.0),
        ("1 порция (75 г)", 75.0),
        # review M2: spelled-out Russian grams (the \b-based regex missed these)
        ("около 250 грамм", 250.0),
        ("250 граммов", 250.0),
        ("300 гр", 300.0),
        # review M2: kilograms (were unhandled → silently fell to per-100g)
        ("1 кг", 1000.0),
        ("1,5 кг", 1500.0),
        ("0.5 kg", 500.0),
        ("2 cups (480 ml)", None),  # ml, not grams
        ("", None),
        (None, None),
        ("some text without weight", None),
    ],
)
def test_parse_portion_grams(portion, expected):
    vision_result = {"portion": portion} if portion is not None else {"portion": None}
    assert _parse_portion_grams(vision_result) == expected


def test_parse_portion_grams_none_result():
    assert _parse_portion_grams(None) is None


# ---------------------------------------------------------------------------
# BarcodeOFFStrategy
# ---------------------------------------------------------------------------


def test_barcode_off_strategy_no_barcode(db_session):
    """If no barcode in signals → None (next strategy)."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
    )
    strategy = BarcodeOFFStrategy()
    result = asyncio.run(strategy.resolve(signals, db_session))
    assert result is None


def test_barcode_off_strategy_off_not_found(db_session, monkeypatch):
    """OFF returns None (product not found) → strategy returns None."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=None),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_NUTRITION,
        portion_grams=150.0,
    )
    strategy = BarcodeOFFStrategy()
    result = asyncio.run(strategy.resolve(signals, db_session))
    assert result is None


def test_barcode_off_strategy_hit_with_portion(db_session, monkeypatch):
    """OFF found + vision gave portion → nutrition is scaled."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_NUTRITION,
        portion_grams=150.0,
    )
    strategy = BarcodeOFFStrategy()
    result = asyncio.run(strategy.resolve(signals, db_session))

    assert result is not None
    assert result.source == "barcode_off"
    assert result.confidence_tier == "high"

    # 520 * 1.5 = 780; round(..., 1) applied so allow 0.1 tolerance
    assert result.nutrition["calories"] == pytest.approx(780.0, abs=0.2)
    assert result.nutrition["protein"] == pytest.approx(
        8.25, abs=0.1
    )  # round(8.25,1)→8.2
    assert result.nutrition["fats"] == pytest.approx(46.5, abs=0.2)
    assert result.nutrition["carbs"] == pytest.approx(79.5, abs=0.2)
    assert result.nutrition["portion"] == "150г"
    assert result.nutrition["foods"] == ["Чипсы Pringles Original"]
    assert result.portion_grams == 150.0


def test_barcode_off_strategy_hit_no_portion(db_session, monkeypatch):
    """No vision portion estimate → use per-100g values as-is."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=None,
        portion_grams=None,
    )
    strategy = BarcodeOFFStrategy()
    result = asyncio.run(strategy.resolve(signals, db_session))

    assert result is not None
    assert result.nutrition["calories"] == 520.0
    assert result.nutrition["portion"] == "100г"
    assert result.portion_grams is None


def test_barcode_off_strategy_signals_payload(db_session, monkeypatch):
    """Signals dict has all required keys for transparency/misprediction."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_NUTRITION,
        portion_grams=100.0,
    )
    result = asyncio.run(BarcodeOFFStrategy().resolve(signals, db_session))

    s = result.signals
    assert s["barcode_raw"] == "4607195501226"
    assert s["barcode_detected"] is True
    assert s["product_name"] == "Чипсы Pringles Original"
    assert s["brand"] == "Pringles"
    assert s["off_code"] == "4607195501226"
    assert s["off_from_cache"] is False
    assert isinstance(s["off_latency_ms"], int)
    assert s["confidence_tier"] == "high"
    assert s["strategy_chosen"] == "barcode_off"
    assert "vision_foods" in s


def test_barcode_off_strategy_off_exception_returns_none(db_session, monkeypatch):
    """If OFF lookup raises, strategy swallows and returns None."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(side_effect=RuntimeError("network failure")),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="1234567890",
        vision_result=_NUTRITION,
        portion_grams=100.0,
    )
    result = asyncio.run(BarcodeOFFStrategy().resolve(signals, db_session))
    assert result is None
    # The REAL call site, not a hand-seeded one: removing note_failure()
    # from this except block must break a test, or the error/miss
    # distinction in resolution_signals is decorative.
    assert "RuntimeError" in signals.failures.get("barcode_off", "")


# ---------------------------------------------------------------------------
# NameOFFStrategy (A8)
# ---------------------------------------------------------------------------

_SINGLE_FOOD = {**_NUTRITION, "foods": ["Pringles Original"]}


def _patch_search(monkeypatch, return_value=None, side_effect=None):
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=return_value, side_effect=side_effect),
    )


def test_name_off_no_vision_foods_returns_none(db_session, monkeypatch):
    """No usable food name → None without touching OFF."""
    search = AsyncMock(return_value=_OFF_RESULT)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        search,
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_NUTRITION, "foods": []},
        portion_grams=150.0,
    )
    result = asyncio.run(NameOFFStrategy().resolve(signals, db_session))
    assert result is None
    search.assert_not_called()


def test_name_off_too_many_foods_skips_search(db_session, monkeypatch):
    """A multi-item plate (too many foods) is not a packaged product → skip."""
    search = AsyncMock(return_value=_OFF_RESULT)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        search,
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_NUTRITION, "foods": ["rice", "chicken", "broccoli"]},
        portion_grams=300.0,
    )
    result = asyncio.run(NameOFFStrategy().resolve(signals, db_session))
    assert result is None
    search.assert_not_called()


def test_name_off_hit_scales_and_is_medium(db_session, monkeypatch):
    _patch_search(monkeypatch, return_value=_OFF_RESULT)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameOFFStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "name_off"
    assert result.confidence_tier == "medium"
    # 520 * 1.5 = 780 (scaled via the shared helper, same as barcode path)
    assert result.nutrition["calories"] == pytest.approx(780.0, abs=0.2)
    assert result.nutrition["portion"] == "150г"
    assert result.nutrition["foods"] == ["Чипсы Pringles Original"]
    assert result.description == "Чипсы Pringles Original"


def test_name_off_search_miss_returns_none(db_session, monkeypatch):
    _patch_search(monkeypatch, return_value=None)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    assert asyncio.run(NameOFFStrategy().resolve(signals, db_session)) is None


def test_name_off_search_exception_returns_none(db_session, monkeypatch):
    _patch_search(monkeypatch, side_effect=RuntimeError("network"))
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    assert asyncio.run(NameOFFStrategy().resolve(signals, db_session)) is None


def test_name_off_signals_payload(db_session, monkeypatch):
    """Name-search signals: barcode_raw kept off (not a barcode result),
    name_query recorded, off_from_cache False, medium tier."""
    _patch_search(monkeypatch, return_value=_OFF_RESULT)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(NameOFFStrategy().resolve(signals, db_session))

    s = result.signals
    assert s["barcode_raw"] is None  # keeps the reply's "Штрих-код:" line off
    assert s["barcode_detected"] is False
    assert s["product_name"] == "Чипсы Pringles Original"
    assert s["off_from_cache"] is False
    assert s["confidence_tier"] == "medium"
    assert s["strategy_chosen"] == "name_off"
    assert s["name_query"] == "Pringles Original"
    assert "barcode_unresolved" not in s  # no barcode was present


def test_name_off_records_unresolved_barcode(db_session, monkeypatch):
    """When a barcode was detected but didn't resolve, name-search preserves it
    under barcode_unresolved (for analytics) without surfacing it in the reply."""
    _patch_search(monkeypatch, return_value=_OFF_RESULT)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(NameOFFStrategy().resolve(signals, db_session))

    s = result.signals
    assert s["barcode_raw"] is None  # not surfaced (would misattribute)
    assert s["barcode_detected"] is True
    assert s["barcode_unresolved"] == "4607195501226"


# ---------------------------------------------------------------------------
# VisionFallbackStrategy
# ---------------------------------------------------------------------------


def test_vision_fallback_returns_nutrition(db_session):
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=300.0,
    )
    result = asyncio.run(VisionFallbackStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "vision"
    assert result.confidence_tier == "low"
    assert result.nutrition == _NUTRITION
    assert result.portion_grams == 300.0


def test_vision_fallback_no_vision_returns_none(db_session):
    """If vision analysis failed (vision_result=None) → None (pipeline exhausts)."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=None,
        portion_grams=None,
    )
    result = asyncio.run(VisionFallbackStrategy().resolve(signals, db_session))
    assert result is None


def test_vision_fallback_signals_barcode_not_detected(db_session):
    """When no barcode found, signals still record barcode_detected=False."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=None,
    )
    result = asyncio.run(VisionFallbackStrategy().resolve(signals, db_session))
    assert result.signals["barcode_detected"] is False
    assert result.signals["barcode_raw"] is None


def test_vision_fallback_signals_barcode_detected_but_not_chosen(db_session):
    """Barcode found but pipeline still chose vision → signals reflect that."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="123456789012",  # barcode present but OFF didn't find it
        vision_result=_NUTRITION,
        portion_grams=None,
    )
    result = asyncio.run(VisionFallbackStrategy().resolve(signals, db_session))
    assert result.signals["barcode_detected"] is True
    assert result.signals["strategy_chosen"] == "vision"


# ---------------------------------------------------------------------------
# resolve_meal_nutrition — integration (with mocked OpenAI + OFF)
# ---------------------------------------------------------------------------


def _make_fake_openai_service(barcode_return, vision_return):
    """Signature-bound fake OpenAIService.

    create_autospec (not a bare MagicMock) so a call with a kwarg the real
    service does not accept raises TypeError here instead of passing silently —
    a plain mock accepts anything, which is how a caption argument could be
    added to the pipeline and dropped at the service without a single test
    noticing.
    """
    from unittest.mock import create_autospec

    from app.services.openai_service import OpenAIService

    svc = create_autospec(OpenAIService, instance=True)
    # create_autospec does not synthesise attributes assigned in __init__.
    svc.model = "gpt-4o-mini"
    svc.extract_barcode_from_image.return_value = barcode_return
    svc.analyze_food_image.return_value = json.dumps(vision_return)
    return svc


@pytest.fixture()
def mock_telegram_service(monkeypatch):
    """Replace telegram_service.openai_service accessed via lazy import."""

    def _patch(barcode_return, vision_return):
        return _make_fake_openai_service(barcode_return, vision_return)

    return _patch


async def _build_signals(barcode_return, vision_return, image_data_url):
    """Build ImageSignals directly (bypasses the real OpenAI calls)."""
    from app.services.product_lookup_service import _parse_portion_grams

    vision_parsed = (
        parse_nutrition(json.dumps(vision_return)) if vision_return else None
    )
    return ImageSignals(
        image_data_url=image_data_url,
        barcode=barcode_return,
        vision_result=vision_parsed,
        portion_grams=_parse_portion_grams(vision_parsed),
    )


def test_pipeline_barcode_wins(monkeypatch):
    """When barcode found and OFF has the product, result is barcode_off."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals("4607195501226", _NUTRITION, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    assert result.source == "barcode_off"
    assert result.confidence_tier == "high"
    assert result.signals["strategy_chosen"] == "barcode_off"
    assert result.signals["strategy_tried"] == ["saved_rag", "barcode_off"]


def test_pipeline_falls_back_to_vision_when_off_not_found(monkeypatch):
    """Barcode found but OFF has no record → vision fallback."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals("9999999999999", _NUTRITION, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=None),
    )
    # A8 name search also misses → the pipeline continues to the vision fallback.
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=None),
    )

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    assert result.source == "vision"
    assert result.confidence_tier == "low"
    # All strategies were tried in order before vision won.
    assert result.signals["strategy_tried"] == [
        "saved_rag",
        "barcode_off",
        "name_off",
        "label_ocr",
        "name_web",
        "vision",
    ]


def test_pipeline_falls_back_when_no_barcode(monkeypatch):
    """No barcode in image → skip BarcodeOFFStrategy → vision fallback."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, _NUTRITION, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    assert result.source == "vision"
    assert "barcode_off" in result.signals["strategy_tried"]
    assert "vision" in result.signals["strategy_tried"]


def test_pipeline_raises_runtime_error_when_vision_also_fails(monkeypatch):
    """Both barcode (None) and vision (None) → RuntimeError."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, None, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)

    with pytest.raises(RuntimeError, match="Pipeline exhausted"):
        asyncio.run(
            resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
        )


def test_pipeline_propagates_model_unavailable_error(monkeypatch):
    """ModelUnavailableError from vision → re-raised for self-heal handling."""
    import app.services.product_lookup_service as pls
    from app.services.openai_service import ModelUnavailableError

    err = ModelUnavailableError("gpt-old", Exception("deprecated"))

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        raise err

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)

    with pytest.raises(ModelUnavailableError):
        asyncio.run(
            resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
        )


def test_build_pipeline_order():
    """Pipeline order: saved_rag → barcode_off → name_off → label_ocr → name_web → vision.

    ADR-0003 §4a: SavedFoodRAGStrategy runs first so a repeat barcoded item is
    served from the personal DB without an OFF call.
    """
    order = [s.source_id for s in _build_pipeline()]
    assert order == [
        "saved_rag",
        "barcode_off",
        "name_off",
        "label_ocr",
        "name_web",
        "vision",
    ]


def test_pipeline_name_off_wins_when_no_barcode(monkeypatch):
    """No barcode, single vision food, OFF name-search hits → name_off wins."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, _SINGLE_FOOD, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    assert result.source == "name_off"
    assert result.confidence_tier == "medium"
    assert result.signals["strategy_tried"] == ["saved_rag", "barcode_off", "name_off"]
    assert result.signals["strategy_chosen"] == "name_off"


def test_pipeline_name_off_skipped_multi_food_falls_to_vision(monkeypatch):
    """A multi-food plate: name search is skipped, vision fallback wins, and
    search_by_name is never called."""
    import app.services.product_lookup_service as pls

    plate = {**_NUTRITION, "foods": ["rice", "chicken", "broccoli"]}

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, plate, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    search = AsyncMock(return_value=_OFF_RESULT)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        search,
    )

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    assert result.source == "vision"
    assert result.signals["strategy_tried"] == [
        "saved_rag",
        "barcode_off",
        "name_off",
        "label_ocr",
        "name_web",
        "vision",
    ]
    search.assert_not_called()


# ---------------------------------------------------------------------------
# Resolution signals shape — keys required by ADR §5
# ---------------------------------------------------------------------------


def test_barcode_off_result_signals_include_all_adr_keys(monkeypatch):
    """All keys from ADR §5 resolution_signals contract are present."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals("4607195501226", _NUTRITION, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    required_keys = {
        "barcode_raw",
        "barcode_detected",
        "product_name",
        "brand",
        "off_code",
        "off_from_cache",
        "off_latency_ms",
        "portion_grams",
        "confidence_tier",
        "strategy_tried",
        "strategy_chosen",
        "vision_foods",
        "vision_portion_raw",
    }
    assert required_keys.issubset(result.signals.keys())


def test_vision_fallback_signals_include_all_adr_keys(monkeypatch):
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, _NUTRITION, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    required_keys = {
        "barcode_raw",
        "barcode_detected",
        "confidence_tier",
        "strategy_tried",
        "strategy_chosen",
        "vision_foods",
        "vision_portion_raw",
    }
    assert required_keys.issubset(result.signals.keys())


# ---------------------------------------------------------------------------
# Integration with telegram.py: resolution data stored in draft + MealCreate
# ---------------------------------------------------------------------------
# LabelOCRStrategy (A10)
# ---------------------------------------------------------------------------

_LABEL_SINGLE_FOOD = {**_NUTRITION, "foods": ["Pringles Original"], "portion": "150г"}
_LABEL_PER_100G = json.dumps(
    {
        "basis": "per_100g",
        "serving_grams": None,
        "package_grams": None,
        "calories": 520.0,
        "protein": 5.5,
        "fats": 31.0,
        "carbs": 53.0,
    }
)


def _patch_label_ocr(monkeypatch, return_value=None, side_effect=None):
    """Monkeypatch extract_nutrition_label on the OpenAIService class."""
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService,
        "extract_nutrition_label",
        AsyncMock(return_value=return_value, side_effect=side_effect),
    )


def test_label_ocr_vision_result_none_returns_none(db_session):
    """If Phase-1 vision failed (vision_result=None) → None without OCR call."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=None,
        portion_grams=None,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_too_many_foods_returns_none(db_session):
    """Multi-item plate (> 2 foods) → skip label OCR."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_NUTRITION, "foods": ["rice", "chicken", "broccoli"]},
        portion_grams=300.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_per_100g_scales_to_portion(db_session, monkeypatch):
    """per_100g label + vision portion → macros scaled to portion."""
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "label_ocr"
    assert result.confidence_tier == "medium"
    # 520 * 1.5 = 780; round(..., 1)
    assert result.nutrition["calories"] == pytest.approx(780.0, abs=0.2)
    assert result.nutrition["protein"] == pytest.approx(
        8.2, abs=0.2
    )  # 5.5*1.5=8.25→8.2
    assert result.nutrition["fats"] == pytest.approx(46.5, abs=0.2)
    assert result.nutrition["carbs"] == pytest.approx(79.5, abs=0.2)
    assert result.nutrition["portion"] == "150г"
    assert result.nutrition["foods"] == ["Pringles Original"]
    assert result.portion_grams == 150.0


def test_label_ocr_per_100g_no_portion_uses_label_numbers(db_session, monkeypatch):
    """per_100g + no vision portion estimate → label numbers as-is, '100г' portion."""
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_LABEL_SINGLE_FOOD, "portion": "1 serving"},  # no grams
        portion_grams=None,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.nutrition["calories"] == 520.0
    assert result.nutrition["portion"] == "100г"
    assert result.portion_grams is None


def test_label_ocr_per_serving_with_grams_scales(db_session, monkeypatch):
    """per_serving with serving_grams=30 + vision portion 90g → scaled ×3."""
    label = json.dumps(
        {
            "basis": "per_serving",
            "serving_grams": 30.0,
            "package_grams": None,
            "calories": 156.0,  # per 30g serving
            "protein": 1.65,
            "fats": 9.3,
            "carbs": 15.9,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_LABEL_SINGLE_FOOD, "portion": "90г"},
        portion_grams=90.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "label_ocr"
    # 90 / 30 = factor 3 → 156 * 3 = 468
    assert result.nutrition["calories"] == pytest.approx(468.0, abs=0.5)
    assert result.nutrition["portion"] == "90г"


def test_label_ocr_per_package_with_grams_scales(db_session, monkeypatch):
    """per_package with package_grams=100 + vision portion 50g → scaled ×0.5."""
    label = json.dumps(
        {
            "basis": "per_package",
            "serving_grams": None,
            "package_grams": 100.0,
            "calories": 200.0,
            "protein": 4.0,
            "fats": 8.0,
            "carbs": 28.0,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_LABEL_SINGLE_FOOD, "portion": "50г"},
        portion_grams=50.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.nutrition["calories"] == pytest.approx(100.0, abs=0.5)
    assert result.nutrition["portion"] == "50г"


def test_label_ocr_per_serving_no_grams_returns_none(db_session, monkeypatch):
    """per_serving with no serving_grams → basis-ambiguous → None (fall through)."""
    label = json.dumps(
        {
            "basis": "per_serving",
            "serving_grams": None,
            "package_grams": None,
            "calories": 156.0,
            "protein": 1.65,
            "fats": 9.3,
            "carbs": 15.9,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_per_package_no_grams_returns_none(db_session, monkeypatch):
    """per_package with no package_grams → basis-ambiguous → None."""
    label = json.dumps(
        {
            "basis": "per_package",
            "serving_grams": None,
            "package_grams": None,
            "calories": 520.0,
            "protein": 5.5,
            "fats": 31.0,
            "carbs": 53.0,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_basis_null_returns_none(db_session, monkeypatch):
    """basis=null (illegible label) → None (fall through to vision)."""
    _patch_label_ocr(monkeypatch, return_value=json.dumps({"basis": None}))
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_incomplete_macros_returns_none(db_session, monkeypatch):
    """If any macro value is null (illegible digit) → None."""
    label = json.dumps(
        {
            "basis": "per_100g",
            "serving_grams": None,
            "package_grams": None,
            "calories": 520.0,
            "protein": None,  # illegible
            "fats": 31.0,
            "carbs": 53.0,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_extract_raises_returns_none(db_session, monkeypatch):
    """If extract_nutrition_label raises (network / model error) → None (non-blocking)."""
    _patch_label_ocr(monkeypatch, side_effect=RuntimeError("OpenAI unavailable"))
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None
    # The REAL call site, not a hand-seeded one: removing note_failure()
    # from this except block must break a test, or the error/miss
    # distinction in resolution_signals is decorative.
    assert "RuntimeError" in signals.failures.get("label_ocr", "")


def test_label_ocr_non_numeric_macro_returns_none(db_session, monkeypatch):
    """A JSON-valid but non-numeric macro (units / 'n/a') must fall through to
    vision, not raise out of the pipeline (regression: unguarded float())."""
    label = json.dumps(
        {
            "basis": "per_100g",
            "serving_grams": None,
            "package_grams": None,
            "calories": "120 kcal",  # unit-suffixed — not a bare number
            "protein": 5.5,
            "fats": 31.0,
            "carbs": 53.0,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_non_numeric_serving_grams_returns_none(db_session, monkeypatch):
    """A non-numeric serving_grams ('30г') must fall through, not raise
    (regression: unguarded float() on the basis)."""
    label = json.dumps(
        {
            "basis": "per_serving",
            "serving_grams": "30г",  # unit-suffixed — not numeric
            "package_grams": None,
            "calories": 520.0,
            "protein": 5.5,
            "fats": 31.0,
            "carbs": 53.0,
        }
    )
    _patch_label_ocr(monkeypatch, return_value=label)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))
    assert result is None


def test_label_ocr_model_unavailable_reraises(db_session, monkeypatch):
    """A deprecated/missing model must propagate to the self-heal handler, not be
    masked as a routine label-OCR miss (extract_nutrition_label uses _create())."""
    from app.services.openai_service import ModelUnavailableError

    _patch_label_ocr(
        monkeypatch,
        side_effect=ModelUnavailableError("gpt-x", RuntimeError("model_not_found")),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    with pytest.raises(ModelUnavailableError):
        asyncio.run(LabelOCRStrategy().resolve(signals, db_session))


def test_label_ocr_signals_payload(db_session, monkeypatch):
    """Signals dict has the required ADR §5 keys + label-specific extras."""
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))

    assert result is not None
    s = result.signals
    # ADR §5 required keys
    required_keys = {
        "barcode_raw",
        "barcode_detected",
        "product_name",
        "brand",
        "off_code",
        "off_from_cache",
        "off_latency_ms",
        "portion_grams",
        "confidence_tier",
        "strategy_tried",
        "strategy_chosen",
        "vision_foods",
        "vision_portion_raw",
    }
    assert required_keys.issubset(s.keys())
    # label-specific extras
    assert s["barcode_raw"] is None
    assert s["barcode_detected"] is False
    assert s["off_from_cache"] is False  # never cached
    assert s["confidence_tier"] == "medium"
    assert s["strategy_chosen"] == "label_ocr"
    assert s["label_basis"] == "per_100g"
    assert s["label_basis_grams"] == 100.0
    assert isinstance(s["label_ocr_latency_ms"], int)


def test_label_ocr_records_unresolved_barcode(db_session, monkeypatch):
    """When a barcode was detected but didn't resolve, label_ocr preserves it
    in signals for analytics without surfacing it in the reply."""
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_LABEL_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(LabelOCRStrategy().resolve(signals, db_session))

    assert result is not None
    s = result.signals
    assert s["barcode_raw"] is None  # not surfaced in reply
    assert s["barcode_detected"] is True
    assert s["barcode_unresolved"] == "4607195501226"


def test_label_ocr_pipeline_wins_when_name_off_misses(monkeypatch):
    """No barcode, name-search miss, label OCR hits per_100g → label_ocr wins."""
    import app.services.openai_service as ois
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, _LABEL_SINGLE_FOOD, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    # name_off: miss (autouse handles it)
    # label_ocr: hit
    monkeypatch.setattr(
        ois.OpenAIService,
        "extract_nutrition_label",
        AsyncMock(return_value=_LABEL_PER_100G),
    )

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    assert result.source == "label_ocr"
    assert result.confidence_tier == "medium"
    assert result.signals["strategy_tried"] == [
        "saved_rag",
        "barcode_off",
        "name_off",
        "label_ocr",
    ]
    assert result.signals["strategy_chosen"] == "label_ocr"


# ---------------------------------------------------------------------------
# _scale_label_nutrition unit tests
# ---------------------------------------------------------------------------


def test_scale_label_nutrition_with_portion():
    nutrition = _scale_label_nutrition(
        calories=500.0,
        protein=5.0,
        fats=30.0,
        carbs=50.0,
        basis_grams=100.0,
        portion_grams=200.0,
        foods=["test food"],
    )
    assert nutrition["calories"] == pytest.approx(1000.0, abs=0.1)
    assert nutrition["protein"] == pytest.approx(10.0, abs=0.1)
    assert nutrition["portion"] == "200г"
    assert nutrition["foods"] == ["test food"]


def test_scale_label_nutrition_no_portion_uses_basis():
    nutrition = _scale_label_nutrition(
        calories=500.0,
        protein=5.0,
        fats=30.0,
        carbs=50.0,
        basis_grams=100.0,
        portion_grams=None,
        foods=["test food"],
    )
    assert nutrition["calories"] == 500.0
    assert nutrition["portion"] == "100г"


# ---------------------------------------------------------------------------
# _parse_web_nutrition_response unit tests (A9)
# ---------------------------------------------------------------------------


def test_parse_web_response_clean_json():
    """Clean JSON with identification and all macros → dict with all fields."""
    raw = json.dumps(
        {
            "identification": "Pringles Original",
            "calories_per_100g": 524.0,
            "protein_per_100g": 6.0,
            "fats_per_100g": 30.0,
            "carbs_per_100g": 55.0,
        }
    )
    result = _parse_web_nutrition_response(raw)
    assert result["identification"] == "Pringles Original"
    assert result["off_query"] == "Pringles Original"
    assert result["confidence_path"] == "off_requery"
    assert result["calories_per_100g"] == 524.0
    assert result["protein_per_100g"] == 6.0
    assert result["fats_per_100g"] == 30.0
    assert result["carbs_per_100g"] == 55.0
    assert "nutrition_prose" in result


def test_parse_web_response_embedded_in_prose():
    """JSON embedded in prose (model adds preamble) → still parsed."""
    raw = (
        "Based on web search results:\n"
        '{"identification": "Lay\'s Classic", "calories_per_100g": 536, '
        '"protein_per_100g": 7, "fats_per_100g": 31, "carbs_per_100g": 55}'
    )
    result = _parse_web_nutrition_response(raw)
    assert result["identification"] == "Lay's Classic"
    assert result["calories_per_100g"] == 536.0


def test_parse_web_response_markdown_block():
    """JSON wrapped in ```json ... ``` markdown block → still parsed."""
    raw = (
        "Here is the nutrition info:\n"
        "```json\n"
        '{"identification": "Kind Bar", "calories_per_100g": 430, '
        '"protein_per_100g": 10, "fats_per_100g": 20, "carbs_per_100g": 50}\n'
        "```"
    )
    result = _parse_web_nutrition_response(raw)
    assert result["identification"] == "Kind Bar"
    assert result["calories_per_100g"] == 430.0


def test_parse_web_response_null_macros_still_parsed():
    """Null macro values are allowed — prose path uses them gracefully."""
    raw = json.dumps(
        {
            "identification": "Generic Chips",
            "calories_per_100g": None,
            "protein_per_100g": None,
            "fats_per_100g": None,
            "carbs_per_100g": None,
        }
    )
    result = _parse_web_nutrition_response(raw)
    assert result["identification"] == "Generic Chips"
    assert result["calories_per_100g"] is None


def test_parse_web_response_null_identification_raises():
    """null identification → ValueError (no product found)."""
    raw = json.dumps(
        {
            "identification": None,
            "calories_per_100g": 500.0,
            "protein_per_100g": 5.0,
            "fats_per_100g": 25.0,
            "carbs_per_100g": 60.0,
        }
    )
    with pytest.raises(ValueError, match="no product identification"):
        _parse_web_nutrition_response(raw)


def test_parse_web_response_empty_string_raises():
    """Empty response → ValueError."""
    with pytest.raises(ValueError, match="empty response"):
        _parse_web_nutrition_response("")


def test_parse_web_response_no_json_raises():
    """Totally unparseable (no JSON) → ValueError."""
    with pytest.raises(ValueError):
        _parse_web_nutrition_response("The product could not be found in any database.")


def test_parse_web_response_non_dict_json_raises():
    """JSON array or scalar (not object) → ValueError."""
    with pytest.raises(ValueError):
        _parse_web_nutrition_response('["Pringles", 524]')


# ---------------------------------------------------------------------------
# NameWebSearchStrategy unit tests (A9)
# ---------------------------------------------------------------------------


def _patch_web_search(monkeypatch, return_value=None, side_effect=None):
    """Monkeypatch web_search_nutrition on the OpenAIService class."""
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService,
        "web_search_nutrition",
        AsyncMock(return_value=return_value, side_effect=side_effect),
    )


_WEB_HIT_RESPONSE = json.dumps(
    {
        "identification": "Pringles Original",
        "calories_per_100g": 520.0,
        "protein_per_100g": 5.5,
        "fats_per_100g": 31.0,
        "carbs_per_100g": 53.0,
    }
)


def test_name_web_vision_none_returns_none(db_session):
    """If Phase-1 vision failed (vision_result=None) → None without web call."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=None,
        portion_grams=None,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result is None


def test_name_web_no_vision_foods_returns_none(db_session, monkeypatch):
    """Empty vision foods list → None without web call."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_NUTRITION, "foods": []},
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result is None


def test_name_web_too_many_foods_skips(db_session, monkeypatch):
    """Multi-item plate (> 2 foods) → skip web search."""
    import app.services.openai_service as ois

    web_mock = AsyncMock(return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(ois.OpenAIService, "web_search_nutrition", web_mock)
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_NUTRITION, "foods": ["rice", "chicken", "broccoli"]},
        portion_grams=300.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result is None
    web_mock.assert_not_called()


def test_name_web_off_requery_hit_medium_confidence(db_session, monkeypatch):
    """Web search identifies product, OFF re-query succeeds → medium confidence."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "name_web"
    assert result.confidence_tier == "medium"
    # OFF result: 520 * 1.5 = 780
    assert result.nutrition["calories"] == pytest.approx(780.0, abs=0.2)
    assert result.nutrition["portion"] == "150г"
    assert result.nutrition["foods"] == ["Чипсы Pringles Original"]
    assert result.description == "Чипсы Pringles Original"


def test_name_web_off_requery_hit_no_portion(db_session, monkeypatch):
    """OFF re-query hit but no portion estimate → per-100g numbers, '100г'."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result={**_SINGLE_FOOD, "portion": "1 serving"},
        portion_grams=None,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.confidence_tier == "medium"
    assert result.nutrition["calories"] == 520.0
    assert result.nutrition["portion"] == "100г"


def test_name_web_prose_fallback_low_confidence(db_session, monkeypatch):
    """OFF re-query misses + complete prose macros → low confidence prose path."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=None),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "name_web"
    assert result.confidence_tier == "low"
    # Prose path uses web numbers scaled per-100g: portion=100g → factor=1.0
    assert result.nutrition["calories"] == pytest.approx(520.0, abs=0.2)
    assert result.nutrition["portion"] == "100г"
    assert "web_prose_macros" in result.signals


def test_name_web_prose_fallback_scales_to_portion(db_session, monkeypatch):
    """Prose path: per-100g web numbers scaled to vision portion."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=None),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.confidence_tier == "low"
    # 520 * 1.5 = 780; round(..., 1)
    assert result.nutrition["calories"] == pytest.approx(780.0, abs=0.2)
    assert result.nutrition["portion"] == "150г"


def test_name_web_null_identification_returns_none(db_session, monkeypatch):
    """Web search returns null identification → _parse_web raises ValueError → None."""
    _patch_web_search(
        monkeypatch,
        return_value=json.dumps({"identification": None}),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result is None


def test_name_web_off_requery_miss_no_prose_numbers_returns_none(
    db_session, monkeypatch
):
    """OFF miss + prose macros all null → nothing usable → None."""
    _patch_web_search(
        monkeypatch,
        return_value=json.dumps(
            {
                "identification": "Unknown Product",
                "calories_per_100g": None,
                "protein_per_100g": None,
                "fats_per_100g": None,
                "carbs_per_100g": None,
            }
        ),
    )
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=None),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result is None


def test_name_web_search_raises_returns_none(db_session, monkeypatch):
    """If web_search_nutrition raises (network/auth error) → None (non-blocking)."""
    _patch_web_search(monkeypatch, side_effect=RuntimeError("API error"))
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result is None
    # The REAL call site, not a hand-seeded one: removing note_failure()
    # from this except block must break a test, or the error/miss
    # distinction in resolution_signals is decorative.
    assert "RuntimeError" in signals.failures.get("name_web", "")


def test_name_web_off_requery_raises_falls_to_prose(db_session, monkeypatch):
    """If OFF re-query raises, fall through to prose path (if numbers available)."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(side_effect=RuntimeError("OFF network error")),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    # OFF raised → fallback to prose (which has complete macros in _WEB_HIT_RESPONSE)
    assert result is not None
    assert result.source == "name_web"
    assert result.confidence_tier == "low"


def test_name_web_signals_medium_path(db_session, monkeypatch):
    """Medium-confidence signals: barcode_raw off, name_query recorded, off_code set."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    assert result is not None
    s = result.signals
    # ADR §5 required keys
    required_keys = {
        "barcode_raw",
        "barcode_detected",
        "product_name",
        "brand",
        "off_code",
        "off_from_cache",
        "off_latency_ms",
        "portion_grams",
        "confidence_tier",
        "strategy_tried",
        "strategy_chosen",
        "vision_foods",
        "vision_portion_raw",
    }
    assert required_keys.issubset(s.keys())
    assert s["barcode_raw"] is None  # not a barcode result
    assert s["barcode_detected"] is False
    assert s["confidence_tier"] == "medium"
    assert s["strategy_chosen"] == "name_web"
    assert s["off_from_cache"] is False
    assert "name_query" in s
    assert "web_identification" in s
    assert "barcode_unresolved" not in s  # no barcode present


def test_name_web_signals_records_unresolved_barcode(db_session, monkeypatch):
    """When a barcode was detected but unresolved, signals preserve it."""
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_SINGLE_FOOD,
        portion_grams=100.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))

    assert result is not None
    s = result.signals
    assert s["barcode_raw"] is None  # not surfaced in reply
    assert s["barcode_detected"] is True
    assert s["barcode_unresolved"] == "4607195501226"


def test_name_web_pipeline_wins_after_label_ocr_miss(monkeypatch):
    """No barcode, name-search miss, label-OCR miss, web search prose path wins.

    NameOFFStrategy and NameWebSearchStrategy share search_by_name; both miss
    (autouse default_no_name_search keeps it at None).  NameWebSearchStrategy
    falls through to the prose path and returns low-confidence numbers.
    """
    import app.services.openai_service as ois
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, _SINGLE_FOOD, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    # label_ocr: miss (autouse handles it)
    # name_off: miss (autouse default_no_name_search keeps search_by_name → None)
    # web search: hit with identification + prose numbers
    monkeypatch.setattr(
        ois.OpenAIService,
        "web_search_nutrition",
        AsyncMock(return_value=_WEB_HIT_RESPONSE),
    )
    # search_by_name still returns None (autouse) → name_web falls to prose path

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )

    # name_off misses, label_ocr misses, name_web uses prose → low confidence
    assert result.source == "name_web"
    assert result.confidence_tier == "low"
    assert result.signals["strategy_tried"] == [
        "saved_rag",
        "barcode_off",
        "name_off",
        "label_ocr",
        "name_web",
    ]
    assert result.signals["strategy_chosen"] == "name_web"


# ---------------------------------------------------------------------------
# SavedFoodRAGStrategy (B3 / ADR-0003)
# ---------------------------------------------------------------------------


# Minimal PersonalFood-like object (avoids hitting real pgvector / SQLite)
def _make_pf(**kwargs):
    """Return a SimpleNamespace with PersonalFood-shaped fields."""
    defaults = {
        "id": 1,
        "user_id": 1,
        "canonical_name": "Греческий йогурт",
        "brand": None,
        "per_100g_calories": 60.0,
        "per_100g_proteins": 10.0,
        "per_100g_fats": 0.5,
        "per_100g_carbs": 4.0,
        "barcode": None,
        "usual_grams": None,
        "suggested_grams": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


_MOCK_USER = SimpleNamespace(id=1, telegram_id=12345)


def test_saved_rag_no_telegram_id(db_session):
    """No telegram_id → skip strategy (return None)."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=None,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))
    assert result is None


def test_saved_rag_user_not_found(db_session):
    """User not in DB → return None without exception."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=99999,
    )
    # No user with telegram_id=99999 in the SQLite in-memory DB → returns None.
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))
    assert result is None


def test_saved_rag_phase_a_barcode_hit(db_session, monkeypatch):
    """Phase A: barcode already in personal DB → result without embedding call."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    pf = _make_pf(barcode="4607195501226")
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=pf)
    )
    embed_mock = AsyncMock()
    import app.services.openai_service as ois

    monkeypatch.setattr(ois.OpenAIService, "embed_text", embed_mock)

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "saved_rag"
    assert result.confidence_tier == "medium"
    assert result.signals["saved_match_source"] == "saved_rag_barcode"
    assert result.signals["saved_match_distance"] == 0.0
    assert result.signals["saved_food_id"] == pf.id
    assert result.signals["saved_food_name"] == "Греческий йогурт"
    # Embedding should NOT be called for the barcode short-circuit path.
    embed_mock.assert_not_called()


def test_saved_rag_phase_a_barcode_miss_returns_none(db_session, monkeypatch):
    """Phase A: barcode present but NOT saved → None (F2).

    Must NOT fall through to the fuzzy ANN path: a scanned barcode should be
    resolved by BarcodeOFFStrategy, never fuzzy-matched to a DIFFERENT saved food
    (owner decision #2 — the fuzzy path is for text / no-barcode input).
    """
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    find_similar = MagicMock(return_value=(_make_pf(), 0.08))
    monkeypatch.setattr(cpf.crud_personal_food, "find_similar", find_similar)
    import app.services.openai_service as ois

    embed = AsyncMock(return_value=[0.1] * 1536)
    monkeypatch.setattr(ois.OpenAIService, "embed_text", embed)

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="1234567890123",
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is None  # did NOT fuzzy-match a different saved food
    find_similar.assert_not_called()  # Phase B skipped entirely when barcode present
    embed.assert_not_awaited()


def test_saved_rag_phase_b_ann_hit(db_session, monkeypatch):
    """Phase B: ANN match within threshold → ResolutionResult returned."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    pf = _make_pf()
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=(pf, 0.10))
    )
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.source == "saved_rag"
    assert result.confidence_tier == "medium"
    assert result.description == "Греческий йогурт"
    assert result.signals["saved_food_id"] == 1
    assert result.signals["saved_match_distance"] == 0.10
    assert result.signals["saved_match_source"] == "saved_rag"
    # query_text = joined vision foods from _NUTRITION
    assert result.signals["query_text"] == "Pringles Original"


def test_saved_rag_phase_b_ann_miss(db_session, monkeypatch):
    """Phase B: no ANN match above threshold → None."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=None)
    )
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))
    assert result is None


def test_saved_rag_no_vision_foods_skips_embedding(db_session, monkeypatch):
    """Phase B: no vision foods → query text empty → None; embed_text NOT called."""
    import app.crud.crud_user as cu

    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    embed_mock = AsyncMock()
    import app.services.openai_service as ois

    monkeypatch.setattr(ois.OpenAIService, "embed_text", embed_mock)

    empty_vision = {
        "foods": [],
        "calories": 0,
        "protein": 0,
        "fats": 0,
        "carbs": 0,
        "portion": "100г",
    }
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=empty_vision,
        portion_grams=None,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))
    assert result is None
    embed_mock.assert_not_called()


def test_saved_rag_non_blocking_on_exception(db_session, monkeypatch):
    """Exception inside resolve → None (non-blocking contract, ADR-0003 §4f)."""
    import app.crud.crud_user as cu

    monkeypatch.setattr(
        cu.crud_user,
        "get_by_telegram_id",
        MagicMock(side_effect=RuntimeError("DB down")),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))
    assert result is None


def test_saved_rag_nutrition_scaling_with_portion(db_session, monkeypatch):
    """Macros are scaled by portion_grams/100 (same pattern as _scale_off_nutrition)."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    pf = _make_pf(
        per_100g_calories=60.0,
        per_100g_proteins=10.0,
        per_100g_fats=0.5,
        per_100g_carbs=4.0,
    )
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=(pf, 0.05))
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=200.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.nutrition["calories"] == 120.0  # 60 * 2.0
    assert result.nutrition["protein"] == 20.0  # 10 * 2.0
    assert result.nutrition["fats"] == 1.0  # 0.5 * 2.0
    assert result.nutrition["carbs"] == 8.0  # 4.0 * 2.0
    assert result.nutrition["portion"] == "200г"


def test_saved_rag_scaling_handles_decimal_macros(db_session, monkeypatch):
    """Regression (F1): Postgres returns per_100g_* as Decimal (Numeric columns).

    ``Decimal * float`` raises TypeError, which the strategy's broad ``except → None``
    silently swallowed — killing every scaled saved-match on the production path while
    the (float-macro) SQLite tests stayed green. Macros must be coerced to float.
    """
    from decimal import Decimal

    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    pf = _make_pf(
        per_100g_calories=Decimal("97.00"),
        per_100g_proteins=Decimal("9.00"),
        per_100g_fats=Decimal("5.00"),
        per_100g_carbs=Decimal("3.80"),
    )
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=(pf, 0.05))
    )
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=200.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is not None  # NOT swallowed by the broad except
    assert result.nutrition["calories"] == 194.0  # 97 * 2.0, as float
    assert result.nutrition["protein"] == 18.0  # 9 * 2.0
    assert isinstance(result.nutrition["calories"], float)


def test_saved_rag_nutrition_no_portion_returns_per_100g(db_session, monkeypatch):
    """No portion estimate → per-100g values returned unchanged."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    pf = _make_pf(per_100g_calories=60.0, per_100g_proteins=10.0)
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=(pf, 0.05))
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=None,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is not None
    assert result.nutrition["calories"] == 60.0
    assert result.nutrition["protein"] == 10.0
    assert result.nutrition["portion"] == "100г"


def test_saved_rag_signals_payload(db_session, monkeypatch):
    """ResolutionResult.signals contains all ADR-0003 §4e required keys."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    pf = _make_pf(brand="Danone")
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=(pf, 0.07))
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))
    assert result is not None

    s = result.signals
    # ADR-0003 §4e provenance keys
    assert s["saved_food_id"] == 1
    assert s["saved_food_name"] == "Греческий йогурт"
    assert s["saved_match_distance"] == 0.07
    assert s["saved_match_source"] == "saved_rag"
    assert s["query_text"] == "Pringles Original"
    # Standard pipeline keys (mirrors other strategies)
    assert s["barcode_raw"] is None
    assert s["barcode_detected"] is False
    assert s["brand"] == "Danone"
    assert s["confidence_tier"] == "medium"
    assert s["strategy_chosen"] == "saved_rag"


# ---------------------------------------------------------------------------
# _build_rag_query_text
# ---------------------------------------------------------------------------


def test_build_rag_query_text_joins_vision_foods():
    """Vision foods are joined into the query text."""
    vision = {**_NUTRITION, "foods": ["Греческий йогурт", "FAGE"]}
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=vision,
        portion_grams=None,
        telegram_id=12345,
    )
    assert _build_rag_query_text(signals) == "Греческий йогурт, FAGE"


def test_build_rag_query_text_empty_foods_returns_none():
    """Empty vision foods list → None."""
    vision = {**_NUTRITION, "foods": []}
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=vision,
        portion_grams=None,
        telegram_id=12345,
    )
    assert _build_rag_query_text(signals) is None


def test_build_rag_query_text_no_vision_result_returns_none():
    """No vision result at all → None."""
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=None,
        portion_grams=None,
        telegram_id=12345,
    )
    assert _build_rag_query_text(signals) is None


def test_build_rag_query_text_filters_blank_strings():
    """Blank/whitespace food entries are filtered out."""
    vision = {**_NUTRITION, "foods": ["  ", "йогурт", ""]}
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=vision,
        portion_grams=None,
        telegram_id=12345,
    )
    assert _build_rag_query_text(signals) == "йогурт"


# ---------------------------------------------------------------------------
# _source_badge — saved_rag case (telegram.py)
# ---------------------------------------------------------------------------
# B6: SavedFoodRAGStrategy — threshold config-driven (ADR-0003 §4)
# ---------------------------------------------------------------------------


def test_saved_rag_threshold_from_config(db_session, monkeypatch):
    """find_similar is called with threshold=settings.SAVED_FOOD_SIM_THRESHOLD.

    ADR-0003 §4 / owner decision 2026-07-09: similarity threshold is a CONFIG
    PARAMETER (SAVED_FOOD_SIM_THRESHOLD), NOT a hardcoded constant.  This test
    asserts the strategy reads it from settings rather than using a literal.
    """
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu
    from app.core.config import settings

    find_similar_mock = MagicMock(return_value=None)  # miss is fine — checking args
    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    monkeypatch.setattr(cpf.crud_personal_food, "find_similar", find_similar_mock)
    import app.services.openai_service as ois

    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_NUTRITION,
        portion_grams=150.0,
        telegram_id=12345,
    )
    asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    find_similar_mock.assert_called_once()
    call_kwargs = find_similar_mock.call_args.kwargs
    # Threshold must come from config, not a hardcoded literal
    assert call_kwargs["threshold"] == settings.SAVED_FOOD_SIM_THRESHOLD
    # user_id must be user-scoped to _MOCK_USER
    assert call_kwargs["user_id"] == _MOCK_USER.id


def test_saved_rag_embed_text_called_with_query_text(db_session, monkeypatch):
    """embed_text receives the joined vision food names as the query string."""
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu

    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "get_by_barcode", MagicMock(return_value=None)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food, "find_similar", MagicMock(return_value=None)
    )
    import app.services.openai_service as ois

    embed_mock = AsyncMock(return_value=[0.1] * 1536)
    monkeypatch.setattr(ois.OpenAIService, "embed_text", embed_mock)

    # One food: beside a second one the strategy steps aside before embedding.
    vision = {**_NUTRITION, "foods": ["Греческий йогурт FAGE"]}
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=vision,
        portion_grams=150.0,
        telegram_id=12345,
    )
    asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    embed_mock.assert_awaited_once_with("Греческий йогурт FAGE")


# ---------------------------------------------------------------------------
# Caption → vision (Gap ①) and the portion contract that rides on it
# ---------------------------------------------------------------------------


def test_extract_signals_forwards_the_caption_to_vision(monkeypatch):
    """The call site, not the function: _extract_signals must PASS the caption."""
    import app.services.product_lookup_service as pls

    svc = _make_fake_openai_service(None, _NUTRITION)
    monkeypatch.setattr(pls, "get_openai_service", lambda: svc)

    signals = asyncio.run(
        pls._extract_signals(
            "data:image/jpeg;base64,abc",
            telegram_id=1,
            input_ref="FID",
            caption="1/3 порции батата с ranch",
        )
    )

    assert (
        svc.analyze_food_image.call_args.kwargs.get("caption")
        == "1/3 порции батата с ranch"
    ), "the caption never reached the vision call"
    # The barcode reader gets the image alone — user prose is noise for digits.
    assert "caption" not in svc.extract_barcode_from_image.call_args.kwargs
    # And it is recorded for transparency / misprediction analysis.
    assert signals.caption == "1/3 порции батата с ranch"
    assert signals.portion_source == "vision+note"


def test_extract_signals_without_caption_marks_portion_source_vision(monkeypatch):
    """Expected answer 'no finding': no caption → no claim that one was used."""
    import app.services.product_lookup_service as pls

    svc = _make_fake_openai_service(None, _NUTRITION)
    monkeypatch.setattr(pls, "get_openai_service", lambda: svc)

    signals = asyncio.run(
        pls._extract_signals(
            "data:image/jpeg;base64,abc", telegram_id=1, input_ref="FID"
        )
    )

    assert svc.analyze_food_image.call_args.kwargs.get("caption") is None
    assert signals.caption is None
    assert signals.portion_source == "vision"


@pytest.mark.parametrize(
    "vision_result, expected",
    [
        # The numeric field wins over the prose.
        ({"portion": "1/3 порции", "portion_grams": 60.0}, 60.0),
        ({"portion": "100 grams", "portion_grams": 100}, 100.0),
        ({"portion": "1 tube (150g)", "portion_grams": "75,5"}, 75.5),
        # Junk in the numeric field falls back to the prose, it does not crash.
        ({"portion": "200г", "portion_grams": "n/a"}, 200.0),
        ({"portion": "200г", "portion_grams": None}, 200.0),
        ({"portion": "200г", "portion_grams": 0}, 200.0),
        # A share WITHOUT a usable number must refuse, not grab the nearest
        # weight: "1/3 от 300 г" is 100 g eaten, and returning 300 would book a
        # 3x overcount under a confident gram basis.
        ({"portion": "1/3 от 300 г"}, None),
        ({"portion": "1 порция (300 г), съедено 1/3"}, None),
        ({"portion": "половина тарелки (400 г)"}, None),
        ({"portion": "half of a 200g pack"}, None),
        # …but a plain count plus a weight is not a share and still parses.
        ({"portion": "1 порция (75 г)"}, 75.0),
        ({"portion": "1 serving (300g)"}, 300.0),
    ],
)
def test_parse_portion_grams_prefers_numbers_and_refuses_shares(
    vision_result, expected
):
    assert _parse_portion_grams(vision_result) == expected


# ---------------------------------------------------------------------------
# strategy_attempts — a strategy that BROKE vs one that found nothing
# ---------------------------------------------------------------------------


def test_signals_record_strategy_error_separately_from_a_miss(monkeypatch):
    """The distinction that would have surfaced both 2026-09-13 defects on day one.

    strategy_tried listed name_web for weeks while every single call died with
    AttributeError. A flat "tried" list cannot tell "searched, found nothing"
    from "never worked at all".
    """
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        signals = await _build_signals(None, _NUTRITION, image_data_url)
        # Simulate what NameWebSearchStrategy does when its SDK surface is gone.
        # (label_ocr stands in for a strategy that merely found nothing.)
        signals.note_failure("name_web", AttributeError("no attribute 'responses'"))
        return signals

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)

    result = asyncio.run(pls.resolve_meal_nutrition("data:image/jpeg;base64,abc"))

    attempts = {a["strategy"]: a for a in result.signals["strategy_attempts"]}
    assert attempts["name_web"]["outcome"] == "error"
    assert "AttributeError" in attempts["name_web"]["error"]
    # A strategy that simply found nothing is a miss, not an error.
    assert attempts["name_off"]["outcome"] == "miss"
    # And the winner is recorded as a hit.
    assert attempts[result.source]["outcome"] == "hit"
    # The legacy key is preserved for rows written before this existed.
    assert result.signals["strategy_tried"][-1] == result.source


# ---------------------------------------------------------------------------
# A macro Open Food Facts does not carry is UNKNOWN, not zero
# ---------------------------------------------------------------------------


def _off_result_missing_protein():
    return OFFLookupResult(
        barcode="4607195501226",
        off_code="4607195501226",
        product_name="Соус Ranch",
        brand="Classic",
        calories_per_100g=300.0,
        proteins_per_100g=None,
        fats_per_100g=30.0,
        carbohydrates_per_100g=5.0,
        from_cache=False,
        raw_data={},
    )


def test_scale_off_nutrition_keeps_unknown_macros_unknown():
    scaled = _scale_off_nutrition(
        _off_result_missing_protein(), 200.0, fallback_food="x"
    )
    assert scaled["protein"] is None, (
        "a macro OFF does not have was reported as 0 — a confident claim that "
        "the food contains no protein"
    )
    assert scaled["calories"] == 600.0  # scaling still applies to what IS known
    assert scaled["fats"] == 60.0


def test_scale_off_nutrition_unscaled_branch_keeps_unknown_macros_unknown():
    scaled = _scale_off_nutrition(
        _off_result_missing_protein(), None, fallback_food="x"
    )
    assert scaled["protein"] is None
    assert scaled["calories"] == 300.0
    assert scaled["portion"] == "100г"


def test_barcode_hit_with_missing_macros_is_not_badged_certain(monkeypatch):
    """An incomplete OFF record is the right product but not a complete answer."""
    import app.services.product_lookup_service as pls

    class _FakeOFF:
        def __init__(self, db):
            pass

        async def lookup(self, barcode):
            return _off_result_missing_protein()

    monkeypatch.setattr(pls, "OpenFoodFactsService", _FakeOFF)
    signals = asyncio.run(_build_signals("4607195501226", _NUTRITION, "data:x"))

    result = asyncio.run(pls.BarcodeOFFStrategy().resolve(signals, db=None))

    assert result is not None
    assert (
        result.confidence_tier == "medium"
    ), "a product with holes in its macros was badged '📦 по штрих-коду (точно)'"
    assert result.signals["off_missing_macros"] == ["белки"]


def test_barcode_hit_with_complete_macros_stays_certain(monkeypatch):
    """Expected answer 'no finding': a complete OFF record keeps high confidence."""
    import app.services.product_lookup_service as pls

    class _FakeOFF:
        def __init__(self, db):
            pass

        async def lookup(self, barcode):
            return _OFF_RESULT

    monkeypatch.setattr(pls, "OpenFoodFactsService", _FakeOFF)
    signals = asyncio.run(_build_signals("4607195501226", _NUTRITION, "data:x"))

    result = asyncio.run(pls.BarcodeOFFStrategy().resolve(signals, db=None))

    assert result.confidence_tier == "high"
    assert result.signals["off_missing_macros"] == []


@pytest.mark.parametrize(
    "vision_result, expected",
    [
        # Kilograms mistaken for grams, or a slipped decimal: 100/0.15 would be a
        # 667x inverse scale into the personal food DB.
        ({"portion": "нет данных", "portion_grams": 0.15}, None),
        ({"portion": "нет данных", "portion_grams": 0.9}, None),
        ({"portion": "нет данных", "portion_grams": 50000}, None),
        # …but the plausible range is not narrow: a real meal can be 1g or 2kg.
        ({"portion": "нет данных", "portion_grams": 1.0}, 1.0),
        ({"portion": "нет данных", "portion_grams": 2000}, 2000.0),
        # An implausible number falls back to the prose rather than to nothing.
        ({"portion": "200г", "portion_grams": 0.2}, 200.0),
    ],
)
def test_parse_portion_grams_rejects_implausible_values(vision_result, expected):
    assert _parse_portion_grams(vision_result) == expected


def test_saved_rag_serves_unknown_macros_as_unknown(monkeypatch):
    """A saved row learned without a macro must not report it as 0.

    build_result coerced every NULL with `or 0`, so a row with calories but no
    protein was served as "Белки: 0г" under the "⭐ из твоей базы" badge — which
    carries no "проверь" qualifier at all.
    """
    import app.services.product_lookup_service as pls

    pf = SimpleNamespace(
        id=3,
        canonical_name="Батат фри",
        brand=None,
        per_100g_calories=150.0,
        per_100g_proteins=None,
        per_100g_fats=5.0,
        per_100g_carbs=25.0,
    )
    signals = asyncio.run(_build_signals(None, _NUTRITION, "data:x"))

    result = pls.SavedFoodRAGStrategy.build_result(
        pf=pf,
        signals_input=signals,
        distance=0.05,
        match_source="saved_rag",
        query_text="батат",
    )

    assert result.nutrition["protein"] is None
    assert result.nutrition["calories"] is not None
    assert result.signals["off_missing_macros"] == ["белки"]


# ---------------------------------------------------------------------------
# The error/miss distinction must cover the strategy it was built for
# ---------------------------------------------------------------------------


def test_saved_rag_records_a_broken_ann_query_as_an_error(db_session, monkeypatch):
    """A failed ANN query must not be filed as 'the personal DB had no match'.

    This is the defect that motivated the whole mechanism: find_similar used to
    swallow its own SQL failure and return None, so the strategy — and therefore
    resolution_signals, the per-meal INFO line and the user-visible warning — all
    said 'saved_rag: miss' while the query was 100% broken.
    """
    import app.crud.crud_personal_food as cpf
    import app.crud.crud_user as cu
    import app.services.openai_service as ois
    from app.crud.crud_personal_food import AnnQueryError

    monkeypatch.setattr(
        cu.crud_user, "get_by_telegram_id", MagicMock(return_value=_MOCK_USER)
    )
    monkeypatch.setattr(
        cpf.crud_personal_food,
        "find_similar",
        MagicMock(side_effect=AnnQueryError("ANN query failed for user_id=1")),
    )
    monkeypatch.setattr(
        ois.OpenAIService, "embed_text", AsyncMock(return_value=[0.1] * 1536)
    )

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
        telegram_id=12345,
    )

    result = asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session))

    assert result is None, "the strategy must stay non-blocking"
    assert "AnnQueryError" in signals.failures.get(
        "saved_rag", ""
    ), "a broken ANN query is still indistinguishable from an empty personal DB"


def test_clean_miss_and_real_fault_are_classified_differently(db_session, monkeypatch):
    """json.JSONDecodeError IS a ValueError — model-contract drift must not pass
    as 'found nothing'."""
    import json as _json

    import app.services.product_lookup_service as pls

    def _run(side_effect):
        signals = ImageSignals(
            image_data_url="data:image/jpeg;base64,abc",
            barcode=None,
            vision_result=_SINGLE_FOOD,
            portion_grams=150.0,
        )
        _patch_web_search(monkeypatch, side_effect=side_effect)
        assert asyncio.run(NameWebSearchStrategy().resolve(signals, db_session)) is None
        return signals.failures.get("name_web")

    # A genuine "nothing found" stays quiet…
    assert _run(pls.NutritionNotFound("web_search: no identification")) is None
    # …while prose instead of JSON is a fault, not a miss.
    assert "JSONDecodeError" in (
        _run(_json.JSONDecodeError("Expecting value", "not json", 0)) or ""
    )
    assert "ValueError" in (_run(ValueError("unexpected payload shape")) or "")


@pytest.mark.parametrize(
    "portion, expected",
    [
        # The Russian share vocabulary the first version of the guard missed. Each
        # of these carries an explicit weight for the WHOLE dish, so the old regex
        # returned that weight and booked a 3-4x overcount — and, via the per-100g
        # write-back, baked it into the personal food DB.
        ("четверть пиццы (400 г)", None),
        ("четвертинка курицы, 800 г", None),
        ("полтарелки борща (300 г)", None),
        ("пол-порции (200 г)", None),
        ("полстакана риса (250 г)", None),
        # …and the words that merely START like them must still parse.
        ("полный стакан (250 г)", 250.0),
        ("1 порция (75 г)", 75.0),
        ("200г", 200.0),
    ],
)
def test_parse_portion_grams_share_vocabulary(portion, expected):
    assert _parse_portion_grams({"portion": portion}) == expected


# ---------------------------------------------------------------------------
# A fenced model reply (Claude via OpenRouter ignores json_object) — each parser
# that reads a model's JSON accepts it (ADR-0004)
# ---------------------------------------------------------------------------


def _fenced(obj) -> str:
    return f"```json\n{json.dumps(obj)}\n```\n\nA note the model added after it."


def test_parse_nutrition_accepts_a_fenced_reply():
    assert parse_nutrition(_fenced(_NUTRITION))["calories"] == _NUTRITION["calories"]


def test_parse_label_json_accepts_a_fenced_reply():
    raw = _fenced({"basis": "per_100g", "calories": 120})
    assert _parse_label_json(raw)["calories"] == 120.0


def test_parse_web_response_takes_the_first_object_of_a_list():
    """gpt-6-luna answered web search with a list of candidates (2026-10-27)."""
    raw = json.dumps(
        [
            {"identification": "Natto (generic)", "calories_per_100g": 211},
            {"identification": "Natto (brand)", "calories_per_100g": 190},
        ]
    )
    assert _parse_web_nutrition_response(raw)["identification"] == "Natto (generic)"


# ---------------------------------------------------------------------------
# Food groups survive whichever strategy wins (stage 5, slice B)
# ---------------------------------------------------------------------------

_TAGS = [{"name": "тофу", "groups": ["legumes", "anchor"]}]


def _resolve_with(monkeypatch, off_result, vision):
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals("4607195501226", vision, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=off_result),
    )
    return asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )


def test_a_database_hit_keeps_the_tags_vision_gave_the_same_photo(monkeypatch):
    result = _resolve_with(
        monkeypatch, _OFF_RESULT, {**_NUTRITION, "food_items": _TAGS}
    )
    assert result.source == "barcode_off"
    assert result.nutrition["food_items"] == _TAGS


def test_vision_fallback_keeps_its_own_tags(monkeypatch):
    result = _resolve_with(monkeypatch, None, {**_NUTRITION, "food_items": _TAGS})
    assert result.source == "vision"
    assert result.nutrition["food_items"] == _TAGS


def test_a_vision_reply_without_tags_leaves_a_database_hit_untagged(monkeypatch):
    result = _resolve_with(monkeypatch, _OFF_RESULT, _NUTRITION)
    assert result.source == "barcode_off"
    assert "food_items" not in result.nutrition


# ---------------------------------------------------------------------------
# A product beside another food: its numbers must not be scaled by the plate
# (a 50 g bar beside a 200 ml coffee was read as 250 g of bar, 1275 kcal).
# ---------------------------------------------------------------------------

_BAR_AND_COFFEE = {
    "foods": ["батончик", "американо"],
    "calories": 260,
    "protein": 4,
    "fats": 12,
    "carbs": 30,
    "portion": "1 батончик (около 50 г) и 1 чашка американо (около 200 мл)",
    "portion_grams": 250,
}


def test_pipeline_label_beside_coffee_reads_the_plate(monkeypatch):
    """The real consumer: label OCR would give 520 kcal/100 g × 250 g = 1300; with a
    coffee in the photo vision's own plate reading wins and the label is never read."""
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, _BAR_AND_COFFEE, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    _patch_search(monkeypatch, return_value=_OFF_RESULT)
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=None)
    )

    assert result.source == "vision"
    assert result.nutrition["calories"] == pytest.approx(260)
    import app.services.openai_service as ois

    ois.OpenAIService.extract_nutrition_label.assert_not_called()
    ois.OpenAIService.web_search_nutrition.assert_not_called()


def test_pipeline_lone_product_still_takes_the_label(monkeypatch):
    """Control: the same label on a photo of the bar alone is still used."""
    import app.services.product_lookup_service as pls

    alone = {**_BAR_AND_COFFEE, "foods": ["батончик"], "portion_grams": 50}

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals(None, alone, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    _patch_search(monkeypatch, return_value=None)

    result = asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=None)
    )

    assert result.source == "label_ocr"
    assert result.nutrition["calories"] == pytest.approx(260.0, abs=0.2)


def test_barcode_beside_other_food_steps_aside(db_session, monkeypatch):
    lookup = AsyncMock(return_value=_OFF_RESULT)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup", lookup
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=_BAR_AND_COFFEE,
        portion_grams=250.0,
    )
    assert asyncio.run(BarcodeOFFStrategy().resolve(signals, db_session)) is None
    lookup.assert_not_called()


def test_barcode_without_vision_still_resolves(db_session, monkeypatch):
    """Control: no vision reading → no foods to count, the barcode still answers."""
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode="4607195501226",
        vision_result=None,
        portion_grams=None,
    )
    result = asyncio.run(BarcodeOFFStrategy().resolve(signals, db_session))
    assert result is not None and result.source == "barcode_off"


@pytest.mark.parametrize(
    "strategy", [NameOFFStrategy, LabelOCRStrategy, NameWebSearchStrategy]
)
def test_name_and_label_beside_other_food_step_aside(db_session, monkeypatch, strategy):
    """Each would answer (the fakes return a product); none is asked."""
    search = AsyncMock(return_value=_OFF_RESULT)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        search,
    )
    _patch_label_ocr(monkeypatch, return_value=_LABEL_PER_100G)
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    import app.services.openai_service as ois

    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_BAR_AND_COFFEE,
        portion_grams=250.0,
    )
    assert asyncio.run(strategy().resolve(signals, db_session)) is None
    search.assert_not_called()
    ois.OpenAIService.extract_nutrition_label.assert_not_called()
    ois.OpenAIService.web_search_nutrition.assert_not_called()


def test_saved_food_beside_other_food_steps_aside(db_session, monkeypatch):
    import app.services.product_lookup_service as pls

    embed = AsyncMock()
    monkeypatch.setattr(
        pls, "get_openai_service", lambda: SimpleNamespace(embed_text=embed)
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_BAR_AND_COFFEE,
        portion_grams=250.0,
        telegram_id=777,
    )
    from app.crud.crud_user import crud_user
    from app.schemas.user import UserCreate

    crud_user.create(db_session, obj_in=UserCreate(telegram_id=777))
    assert asyncio.run(SavedFoodRAGStrategy().resolve(signals, db_session)) is None
    embed.assert_not_called()


# ---------------------------------------------------------------------------
# 12-04: the source data stays with the meal for good
# ---------------------------------------------------------------------------


def _pipeline_with_vision(monkeypatch, vision):
    import app.services.product_lookup_service as pls

    async def fake_extract(image_data_url, *, telegram_id, input_ref, caption=None):
        return await _build_signals("4607195501226", vision, image_data_url)

    monkeypatch.setattr(pls, "_extract_signals", fake_extract)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.lookup",
        AsyncMock(return_value=_OFF_RESULT),
    )
    return asyncio.run(
        resolve_meal_nutrition("data:image/jpeg;base64,abc", telegram_id=42)
    )


def test_the_photo_sentence_stays_with_whichever_strategy_wins(monkeypatch):
    seen = "  Пачка чипсов\n на столе,  рядом стакан колы. " + "х" * 400
    result = _pipeline_with_vision(monkeypatch, {**_NUTRITION, "seen": seen})
    # a database hit wins, and the photo's sentence is kept all the same
    assert result.source == "barcode_off"
    kept = result.signals["photo_seen"]
    assert kept.startswith("Пачка чипсов на столе, рядом стакан колы.")
    assert len(kept) == 240


@pytest.mark.parametrize("seen", [None, "", "   ", 7, ["пачка"]])
def test_no_sentence_or_a_wrong_one_keeps_nothing(monkeypatch, seen):
    result = _pipeline_with_vision(monkeypatch, {**_NUTRITION, "seen": seen})
    assert result.source == "barcode_off"
    assert "photo_seen" not in result.signals


def test_the_web_numbers_stay_when_the_database_wins(db_session, monkeypatch):
    _patch_web_search(monkeypatch, return_value=_WEB_HIT_RESPONSE)
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result.confidence_tier == "medium"
    assert result.signals["web_prose_macros"] == {
        "calories": 520.0,
        "protein": 5.5,
        "fats": 31.0,
        "carbs": 53.0,
    }


def test_a_web_answer_without_numbers_keeps_no_numbers(db_session, monkeypatch):
    _patch_web_search(
        monkeypatch, return_value=json.dumps({"identification": "Pringles Original"})
    )
    monkeypatch.setattr(
        "app.services.product_lookup_service.OpenFoodFactsService.search_by_name",
        AsyncMock(return_value=_OFF_RESULT),
    )
    signals = ImageSignals(
        image_data_url="data:image/jpeg;base64,abc",
        barcode=None,
        vision_result=_SINGLE_FOOD,
        portion_grams=150.0,
    )
    result = asyncio.run(NameWebSearchStrategy().resolve(signals, db_session))
    assert result.confidence_tier == "medium"
    assert "web_prose_macros" not in result.signals


def test_a_web_answer_with_some_numbers_keeps_those():
    """04.12: the web's numbers are kept even when it gave only some of them."""
    from app.services.product_lookup_service import _web_macros

    assert _web_macros({"calories_per_100g": 520.0}) == {
        "calories": 520.0,
        "protein": None,
        "fats": None,
        "carbs": None,
    }
    assert _web_macros({"identification": "x"}) is None
