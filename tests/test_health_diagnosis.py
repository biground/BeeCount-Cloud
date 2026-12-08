"""Health diagnosis uses ledger projections and never delegates calculations to AI."""
import json
import math
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from time import sleep
from types import SimpleNamespace

import pytest
from test_analytics_exclude_flags import _make_client, _push, _two_tokens

from src.main import app
from src.models import Ledger, ReadTxProjection


@pytest.fixture
def ledger(monkeypatch):
    client, sessions = _make_client()
    app_token, web_token = _two_tokens(client, "health-013@example.com")
    app_headers = {"Authorization": f"Bearer {app_token}"}
    web_headers = {"Authorization": f"Bearer {web_token}"}
    _push(client, app_headers, "health-ledger", "ledger", "health-ledger",
          {"syncId": "health-ledger", "ledgerName": "健康账本", "currency": "CNY"})
    entries = [
        ("income", "income", 1000, "工资", "2026-06-15T02:00:00+00:00"),
        ("food", "expense", 200, "餐饮", "2026-06-15T04:00:00+00:00"),
        ("rent", "expense", 300, "房租", "2026-06-15T05:00:00+00:00"),
        ("tea", "expense", 25, "奶茶", "2026-06-15T14:30:00+00:00"),
        ("delivery", "expense", 25, "外卖", "2026-06-15T15:00:00+00:00"),
        ("unknown", "expense", 50, "其他", "2026-06-15T05:00:00+00:00"),
    ]
    for sync_id, kind, amount, category, happened in entries:
        _push(client, app_headers, "health-ledger", "transaction", sync_id,
              {"syncId": sync_id, "type": kind, "amount": amount,
               "categoryName": category, "happenedAt": happened})
    _push(client, app_headers, "health-ledger", "transaction", "excluded",
          {"syncId": "excluded", "type": "expense", "amount": 999,
           "categoryName": "餐饮", "excludeFromStats": True,
           "happenedAt": "2026-06-15T02:00:00+00:00"})
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-codexhost")
    try:
        yield client, sessions, app_headers, web_headers
    finally:
        app.dependency_overrides.clear()
        client.close()


@pytest.fixture
def model(monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if args[1:3] == ["delegate", "start"]:
            payload = {"thread": "test-thread"}
        elif args[1:3] == ["thread", "wait"]:
            payload = {"status": "completed", "timedOut": False}
        else:
            payload = {"status": "completed", "result": {"text": json.dumps({
                "summary": "支出结构仍有调整空间。",
                "suggestions": ["提前安排饮品预算。"]}, ensure_ascii=False)}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload, ensure_ascii=False))
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def diagnose(client, headers, period="month", **params):
    return client.get("/api/v1/analytics/health-diagnosis", headers=headers, params={
        "ledger_id": "health-ledger", "period": period, "anchor_date": "2026-06-15",
        "tz_offset_minutes": 480, **params,
    })


@pytest.mark.parametrize("period,start,end,days,health_score", [
    ("day", "2026-06-15", "2026-06-16", 1, 80.41),
    ("week", "2026-06-15", "2026-06-22", 7, 75.52),
    ("month", "2026-06-01", "2026-07-01", 30, 72.42),
    ("quarter", "2026-04-01", "2026-07-01", 91, 72.42),
    ("year", "2026-01-01", "2027-01-01", 365, 72.42),
])
def test_five_periods_calculate_exact_metrics(ledger, model, period, start, end, days, health_score):
    client, _, _, headers = ledger
    response = diagnose(client, headers, period)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["range"] == {"start": start, "end_exclusive": end, "days": days}
    assert data["totals"] == {"income": 1000, "expense": 600, "savings": 400, "count": 6}
    assert data["allocation"]["needs"] == 300 + 200
    assert data["allocation"]["wants"] == 50
    assert data["allocation"]["unclassified"] == 50
    assert data["allocation"]["needs_ratio"] == 50
    assert data["allocation"]["wants_ratio"] == 5
    assert data["allocation"]["savings_ratio"] == 40
    assert data["engel"]["food_amount"] == 250
    assert data["engel"]["food_ratio"] == pytest.approx(250 / 600 * 100, abs=.01)
    assert data["engel"]["fixed_amount"] == 300
    assert data["engel"]["safety_margin_ratio"] == 70
    assert data["latte"]["count"] == 2
    assert data["latte"]["total"] == 50
    assert data["latte"]["annual_spend"] == pytest.approx(50 * 365 / days, abs=.01)
    contribution = (50 * 365 / days) / 12
    future = contribution * ((1 + .05 / 12) ** 120 - 1) / (.05 / 12)
    assert data["latte"]["compound_future_value"] == pytest.approx(future, abs=.02)
    assert data["volatility"]["daily_stddev"] == pytest.approx(600 * math.sqrt(days - 1) / days, abs=.01)
    assert data["volatility"]["night_ratio"] == pytest.approx(50 / 600 * 100, abs=.01)
    assert data["volatility"]["weekend_ratio"] == 0
    assert data["allocation"]["score"] == 75
    assert data["engel"]["score"] == 73.33
    assert data["latte"]["score"] == 83.33
    assert data["health_score"] == health_score
    assert data["analysis"]["source"] == "ai"
    assert "600.00" in data["analysis"]["facts"]
    assert "41.67%" in data["analysis"]["facts"]
    assert "8.33%" in data["analysis"]["facts"]


def test_cache_refresh_and_codexhost_arguments(ledger, model):
    client, _, app_headers, headers = ledger
    first_response = diagnose(client, headers)
    assert first_response.headers["Cache-Control"] == "no-store"
    first = first_response.json()
    assert len(model) == 3
    _push(client, app_headers, "health-ledger", "transaction", "new-spending",
          {"syncId": "new-spending", "type": "expense", "amount": 100, "categoryName": "餐饮",
           "happenedAt": "2026-06-15T06:00:00+00:00"})
    assert diagnose(client, headers).json() == first
    assert len(model) == 3
    refreshed = diagnose(client, headers, refresh="true")
    assert refreshed.status_code == 200
    assert refreshed.json()["totals"]["expense"] == 700
    assert len(model) == 6
    start = model[0]
    assert start[start.index("--harness") + 1] == "antigravity"
    assert start[start.index("--model") + 1] == "gemini-4-neon"
    assert start[start.index("--thinking") + 1] == "medium"
    assert "--steer" not in start


def test_diagnosis_and_bill_share_two_detached_codexhost_slots(monkeypatch, tmp_path):
    from src.routers import health_diagnosis
    from src.services.bill_notifications import parser_module

    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-host")
    monkeypatch.setenv("CODEXHOST_THREAD_ID", "mock-parent")
    monkeypatch.setenv("BILL_PARSER_PERSISTENT_THREAD", "0")
    monkeypatch.setenv("BILL_PARSER_RECORDS_DIR", str(tmp_path))
    barrier, lock = Barrier(3), Lock()
    active = peak = 0
    reply = json.dumps({"summary": "消费保持稳定", "suggestions": ["继续记录日常收支"]})

    def run(argv, **kwargs):
        nonlocal active, peak
        assert "CODEXHOST_THREAD_ID" not in kwargs["env"]
        command = argv[1:3]
        if command == ["delegate", "start"]:
            with lock:
                active += 1
                peak = max(peak, active)
            result = {"thread": argv[argv.index("--request-id") + 1]}
        elif command == ["thread", "wait"]:
            sleep(0.08)
            result = {"status": "completed"}
        else:
            assert command == ["thread", "read"]
            with lock:
                active -= 1
            result = {"status": "completed", "result": {"text": reply}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

    def invoke(index):
        barrier.wait(timeout=3)
        if index == 0:
            return health_diagnosis._model_analysis({"health_score": 70})["source"]
        return parser_module().BillParser()._delegate("local bill test", 1)

    monkeypatch.setattr(subprocess, "run", run)
    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(invoke, range(3))) == ["ai", reply, reply]
    assert peak == 2


def test_fallback_on_model_failure_or_invented_numbers(ledger, monkeypatch):
    client, _, _, headers = ledger
    def failed(*args, **kwargs):
        raise OSError("unavailable")
    monkeypatch.setattr(subprocess, "run", failed)
    result = diagnose(client, headers).json()
    assert result["totals"]["expense"] == 600
    assert result["analysis"]["source"] == "rules"
    assert 1 <= len(result["analysis"]["suggestions"]) <= 3


def test_comparisons_latte_threshold_and_ledger_isolation(ledger, model):
    client, _, app_headers, headers = ledger
    for sync_id, amount, category, when in [
        ("may", 100, "餐饮", "2026-05-15T12:00:00+00:00"),
        ("last-year", 120, "餐饮", "2025-06-15T12:00:00+00:00"),
        ("limit", 50, "饮品", "2026-06-15T12:00:00+00:00"),
        ("over", 51, "饮品", "2026-06-15T12:00:00+00:00"),
    ]:
        _push(client, app_headers, "health-ledger", "transaction", sync_id,
              {"syncId": sync_id, "type": "expense", "amount": amount,
               "categoryName": category, "happenedAt": when})
    result = diagnose(client, headers).json()
    assert result["latte"]["count"] == 3
    assert result["latte"]["total"] == 100
    assert result["volatility"]["previous_change_ratio"] == 601
    assert result["volatility"]["year_change_ratio"] == pytest.approx((701 - 120) / 120 * 100, abs=.01)
    _, other = _two_tokens(client, "health-other@example.com")
    forbidden = diagnose(client, {"Authorization": f"Bearer {other}"})
    assert forbidden.status_code == 404


def test_missing_income_and_empty_period_do_not_invent_scores(ledger, model):
    client, _, _, headers = ledger
    response = client.get("/api/v1/analytics/health-diagnosis", headers=headers, params={
        "ledger_id": "health-ledger", "period": "day", "anchor_date": "2026-05-01"})
    assert response.status_code == 200
    assert response.json()["health_score"] is None
    assert response.json()["allocation"]["needs_ratio"] is None


def test_mobile_can_read_its_ledger_diagnosis(ledger, model):
    client, _, app_headers, _ = ledger
    assert diagnose(client, app_headers).status_code == 200


def test_week_comparison_is_stable_for_any_anchor_in_cached_week(ledger, model):
    client, _, app_headers, headers = ledger
    _push(client, app_headers, "health-ledger", "transaction", "prior-week-year",
          {"syncId": "prior-week-year", "type": "expense", "amount": 300, "categoryName": "餐饮",
           "happenedAt": "2025-06-18T12:00:00+00:00"})
    first = diagnose(client, headers, "week").json()
    again = client.get("/api/v1/analytics/health-diagnosis", headers=headers, params={
        "ledger_id": "health-ledger", "period": "week", "anchor_date": "2026-06-21",
        "tz_offset_minutes": 480, "refresh": "true"}).json()
    assert first["volatility"]["year_expense"] == again["volatility"]["year_expense"]


@pytest.mark.parametrize("fabrication", [
    "本月消费999元。", "食品支出过半。", "Spending rose by fifty percent.", "食品占⅔。", "开销翻番。",
])
def test_fabricated_model_numbers_are_rejected(ledger, monkeypatch, fabrication):
    client, _, _, headers = ledger
    def run(args, **kwargs):
        if args[1:3] == ["delegate", "start"]:
            payload = {"thread": "test-thread"}
        elif args[1:3] == ["thread", "wait"]:
            payload = {"status": "completed", "timedOut": False}
        else:
            payload = {"status": "completed", "result": {"text": json.dumps({
                "summary": fabrication, "suggestions": ["控制开销。"]}, ensure_ascii=False)}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload, ensure_ascii=False))
    monkeypatch.setattr(subprocess, "run", run)
    result = diagnose(client, headers).json()
    assert result["analysis"]["source"] == "rules"
    assert fabrication not in json.dumps(result["analysis"], ensure_ascii=False)
    assert result["totals"]["expense"] == 600


def test_uses_native_currency_amount(ledger, model):
    client, sessions, _, headers = ledger
    with sessions() as db:
        ledger_id = db.query(Ledger.id).filter_by(external_id="health-ledger").scalar()
        tx = db.get(ReadTxProjection, (ledger_id, "tea"))
        tx.native_amount = 20
        tx.currency_code = "USD"
        db.commit()
    result = diagnose(client, headers).json()
    assert result["totals"]["expense"] == 595
    assert result["latte"]["total"] == 45


def test_night_weekend_and_local_month_boundaries(ledger, model):
    client, _, app_headers, headers = ledger
    for sync_id, when in [
        ("night-weekend", "2026-06-20T19:59:00+00:00"),  # Sunday 03:59 local
        ("morning-weekend", "2026-06-20T20:00:00+00:00"),  # Sunday 04:00 local
        ("next-month", "2026-06-30T16:00:00+00:00"),  # July 1 local
    ]:
        _push(client, app_headers, "health-ledger", "transaction", sync_id,
              {"syncId": sync_id, "type": "expense", "amount": 10,
               "categoryName": "餐饮", "happenedAt": when})
    result = diagnose(client, headers).json()
    assert result["totals"]["expense"] == 620
    assert result["volatility"]["night_amount"] == 60
    assert result["volatility"]["weekend_amount"] == 20


def test_english_tea_keyword_does_not_match_steam(ledger, model):
    client, _, app_headers, headers = ledger
    _push(client, app_headers, "health-ledger", "transaction", "game",
          {"syncId": "game", "type": "expense", "amount": 20, "categoryName": "购物",
           "note": "Steam 游戏", "happenedAt": "2026-06-15T06:00:00+00:00"})
    result = diagnose(client, headers).json()
    assert result["latte"]["count"] == 2
    assert result["latte"]["total"] == 50


def test_non_cny_ledger_marks_latte_and_score_unavailable(ledger, model):
    client, sessions, _, headers = ledger
    with sessions() as db:
        db.query(Ledger).filter_by(external_id="health-ledger").one().currency = "USD"
        db.commit()
    result = diagnose(client, headers).json()
    assert result["currency"] == "USD"
    assert result["latte"]["available"] is False
    assert result["latte"]["count"] is None
    assert result["health_score"] is None
    assert "人民币" in result["analysis"]["summary"]
    assert "补全收入" not in result["analysis"]["suggestions"][0]


def test_negative_expense_is_not_a_small_purchase(ledger, model):
    client, sessions, _, headers = ledger
    with sessions() as db:
        ledger_row = db.query(Ledger).filter_by(external_id="health-ledger").one()
        original = db.get(ReadTxProjection, (ledger_row.id, "tea"))
        db.add(ReadTxProjection(ledger_id=ledger_row.id, sync_id="refund", user_id=ledger_row.user_id,
                                tx_type="expense", amount=-10, category_name="奶茶",
                                happened_at=original.happened_at, source_change_id=0))
        db.commit()
    result = diagnose(client, headers).json()
    assert result["totals"]["expense"] == 590
    assert result["latte"]["count"] == 2
    assert result["latte"]["total"] == 50


def test_food_category_with_drink_note_is_an_elastic_purchase(ledger, model):
    client, _, app_headers, headers = ledger
    _push(client, app_headers, "health-ledger", "transaction", "tea-under-food",
          {"syncId": "tea-under-food", "type": "expense", "amount": 40, "categoryName": "餐饮",
           "note": "下午奶茶", "happenedAt": "2026-06-15T06:00:00+00:00"})
    result = diagnose(client, headers).json()
    assert result["allocation"]["needs"] == 500
    assert result["allocation"]["wants"] == 90
    assert result["engel"]["food_amount"] == 290
    assert result["latte"]["count"] == 3
