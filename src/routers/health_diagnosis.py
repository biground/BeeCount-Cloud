"""Authenticated, cached consumption health reports."""
import json
import os
import re
import unicodedata
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user, require_any_scopes
from ..models import HealthDiagnosisCache, User
from ..security import SCOPE_APP_WRITE, SCOPE_WEB_READ
from ..services.bill_notifications import parser_module
from ..services.health_diagnosis import calculate, period_range
from .read._shared import _require_ledger

router = APIRouter()
_flights: dict[tuple[str, str, str, int], Future] = {}
_flights_lock = Lock()
NUMBERS = re.compile(r"[A-Za-z零〇一二三四五六七八九十百千万亿两半倍%％]|翻番")


def _facts(data):
    def ratio(value):
        return "暂无数据" if value is None else f"{value:g}%"

    latte_count = data["latte"]["count"]
    latte = "暂不可用" if latte_count is None else f"{latte_count}笔"
    return (f"本期支出 {data['currency']} {data['totals']['expense']:.2f}；"
            f"食品支出占比 {ratio(data['engel']['food_ratio'])}；"
            f"小额消费 {latte}；夜间支出占比 {ratio(data['volatility']['night_ratio'])}。")


def _rule_analysis(data):
    if not data["latte"]["available"]:
        return {"source": "rules", "summary": "当前账本非人民币，拿铁因子与综合评分暂不可用。",
                "suggestions": ["先查看收入、支出和消费节奏等已有指标。"]}
    if data["health_score"] is None:
        return {"source": "rules", "summary": "数据不足，暂无法计算完整健康评分。",
                "suggestions": ["补全收入和支出记录，再查看消费结构。"]}
    suggestions = []
    if data["latte"]["count"]:
        suggestions.append("为饮品、外卖和订阅设定单独预算，定期检查是否仍然需要。")
    if (data["engel"]["fixed_ratio"] or 0) > 35:
        suggestions.append("梳理固定支出，优先检查可以调整的长期费用。")
    if (data["volatility"]["night_ratio"] or 0) > 0:
        suggestions.append("夜间购物前先加入清单，隔天再决定是否购买。")
    if not suggestions:
        suggestions.append("持续记录收支，定期回顾预算和储蓄结余。")
    return {"source": "rules", "summary": f"当前诊断为{data['label']}，请结合账本记录与实际生活需要解读。",
            "suggestions": suggestions[:3]}


def _model_analysis(data):
    cli = os.environ.get("CODEXHOST_CLI_PATH")
    if not cli or data["health_score"] is None:
        return None
    prompt = (
        "根据以下已计算的消费指标写克制、非评判式的中文诊断和可执行习惯建议。"
        "只返回 JSON：summary 字符串、suggestions 字符串数组（至多三条）。"
        "只使用中文与标点，不允许输出英文、数字、中文数字、金额或百分号；不要推测收入来源或消费动机。"
        "不要调用工具、访问文件或提问。客观数字由系统另外展示。\n"
        + json.dumps(data, ensure_ascii=False)
    )
    try:
        parser = parser_module()
        raw = parser.BillParser()._delegate(
            prompt, None, timeout=45, task_name="消费健康诊断", cwd=Path(__file__).resolve().parents[2],
        ).strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
        result = json.loads(raw)
        summary, suggestions = result["summary"], result["suggestions"]
        if (not isinstance(summary, str) or not summary.strip() or len(summary) > 500
                or not isinstance(suggestions, list) or not 1 <= len(suggestions) <= 3
                or any(not isinstance(s, str) or not s.strip() or len(s) > 200 for s in suggestions)):
            raise ValueError("invalid model result")
        prose = summary + " ".join(suggestions)
        if NUMBERS.search(prose) or any(unicodedata.numeric(char, None) is not None for char in prose):
            raise ValueError("numeric model result")
        return {"source": "ai", "summary": summary.strip(), "suggestions": [s.strip() for s in suggestions]}
    except (HTTPException, RuntimeError, ValueError, KeyError, TypeError):
        return None


@router.get("/health-diagnosis")
def health_diagnosis(
    response: Response,
    ledger_id: str = Query(min_length=1, max_length=128),
    period: Literal["day", "week", "month", "quarter", "year"] = "month",
    anchor_date: date | None = None,
    refresh: bool = False,
    tz_offset_minutes: int = Query(default=0, ge=-720, le=840),
    _scopes: set[str] = Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_READ)),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    ledger, _ = _require_ledger(db, user_id=user.id, ledger_external_id=ledger_id, is_admin=False)
    zone = timezone(timedelta(minutes=tz_offset_minutes))
    anchor = anchor_date or datetime.now(zone).date()
    if not 1902 <= anchor.year <= 9997:
        raise HTTPException(422, "anchor_date outside supported range")
    start, _ = period_range(period, anchor)
    key = (ledger.id, period, start.isoformat(), tz_offset_minutes)
    cached = db.get(HealthDiagnosisCache, key)
    if cached is not None and not refresh:
        return cached.result
    with _flights_lock:
        flight = _flights.get(key)
        if flight is None:
            flight = _flights[key] = Future()
            leader = True
        else:
            leader = False
    if not leader:
        db.rollback()
        return flight.result()
    try:
        data = calculate(db, ledger, period, anchor, tz_offset_minutes)
        db.rollback()
        data["analysis"] = _model_analysis(data) or _rule_analysis(data)
        data["analysis"]["facts"] = _facts(data)
        data["generated_at"] = datetime.now(timezone.utc).isoformat()
        result = _save(db, key, data, refresh)
        flight.set_result(result)
        return result
    except Exception as exc:
        flight.set_exception(exc)
        raise
    finally:
        with _flights_lock:
            del _flights[key]


def _save(db, key, data, refresh):
    cached = db.get(HealthDiagnosisCache, key)
    if cached is not None and not refresh:
        return cached.result
    if cached is None:
        ledger_id, period, start, offset = key
        db.add(HealthDiagnosisCache(ledger_id=ledger_id, period=period, period_start=start,
                                    tz_offset_minutes=offset, result=data))
    else:
        cached.result = data
        cached.generated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError:  # Separate workers may have populated the same cache entry.
        db.rollback()
        cached = db.get(HealthDiagnosisCache, key)
        if cached is None:
            raise
        if refresh:
            cached.result = data
            cached.generated_at = datetime.now(timezone.utc)
            db.commit()
        else:
            return cached.result
    return data
