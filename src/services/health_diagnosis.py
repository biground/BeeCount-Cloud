"""Deterministic, ledger-currency consumption indicators for calendar periods."""
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from math import sqrt

from sqlalchemy import select

from ..models import ReadTxProjection, UserCategoryProjection

NEEDS = ("餐饮", "食品", "买菜", "食材", "三餐", "居住", "住房", "房租", "房贷", "水电", "物业", "燃气", "交通", "通勤", "医疗", "药品", "保险", "教育", "日用品", "food", "grocer", "rent", "utility", "transport", "medical")
WANTS = ("奶茶", "咖啡", "饮品", "饮料", "外卖", "零食", "甜点", "订阅", "娱乐", "游戏", "购物", "旅行", "电影", "酒吧", "coffee", "tea", "snack", "delivery", "subscription", "entertainment", "shopping")
FOOD = ("餐饮", "食品", "买菜", "食材", "三餐", "奶茶", "咖啡", "饮品", "饮料", "外卖", "零食", "甜点", "food", "grocer", "coffee", "tea", "snack", "delivery")
FIXED = ("房租", "房贷", "水电", "物业", "燃气", "保险", "rent", "mortgage", "utility", "insurance")
LATTE = ("奶茶", "咖啡", "饮品", "饮料", "外卖", "零食", "甜点", "订阅", "coffee", "tea", "snack", "delivery", "subscription")


def period_range(period: str, anchor: date) -> tuple[date, date]:
    if period == "day":
        return anchor, anchor + timedelta(days=1)
    if period == "week":
        start = anchor - timedelta(days=anchor.weekday())
        return start, start + timedelta(days=7)
    month = {"month": anchor.month, "quarter": (anchor.month - 1) // 3 * 3 + 1, "year": 1}[period]
    length = {"month": 1, "quarter": 3, "year": 12}[period]
    start = date(anchor.year, month, 1)
    next_index = anchor.year * 12 + month - 1 + length
    return start, date(next_index // 12, next_index % 12 + 1, 1)


def _previous_year(value: date) -> date:
    try:
        return value.replace(year=value.year - 1)
    except ValueError:  # leap day
        return value.replace(year=value.year - 1, day=28)


def _percent(numerator, denominator):
    return round(float(numerator / denominator * 100), 2) if denominator else None


def _money(value):
    return round(float(value), 2)


def _score(value):
    return round(max(0, min(100, value)), 2)


def _matches(text, words):
    return any(re.search(r"(?<![a-z])" + word, text) if word.isascii() else word in text for word in words)


def calculate(db, ledger, period: str, anchor: date, tz_offset_minutes: int) -> dict:
    start, end = period_range(period, anchor)
    previous = period_range(period, start - timedelta(days=1))
    # A cached calendar period must not change its comparison when the anchor
    # moves to a different day inside that same period.
    year_ago = period_range(period, _previous_year(start))
    zone = timezone(timedelta(minutes=tz_offset_minutes))
    first = min(start, previous[0], year_ago[0])
    last = max(end, previous[1], year_ago[1])
    rows = db.scalars(select(ReadTxProjection).where(
        ReadTxProjection.ledger_id == ledger.id,
        ReadTxProjection.tx_type.in_(["income", "expense"]),
        ReadTxProjection.exclude_from_stats.is_(False),
        ReadTxProjection.happened_at >= datetime.combine(first, time.min, zone).astimezone(timezone.utc),
        ReadTxProjection.happened_at < datetime.combine(last, time.min, zone).astimezone(timezone.utc),
    )).all()
    categories = {c.sync_id: c for c in db.scalars(select(UserCategoryProjection).where(
        UserCategoryProjection.user_id == ledger.user_id))}

    def local(tx):
        stamp = tx.happened_at
        return (stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp).astimezone(zone)

    def amount(tx):
        return Decimal(str(tx.native_amount if tx.native_amount is not None else tx.amount))

    def category(tx):
        cat = categories.get(tx.category_sync_id)
        return " ".join(filter(None, [tx.category_name, cat.parent_name if cat else None])).casefold()

    def expense_sum(bounds):
        return sum((amount(tx) for tx in rows if tx.tx_type == "expense"
                    and bounds[0] <= local(tx).date() < bounds[1]), Decimal(0))

    current = [tx for tx in rows if start <= local(tx).date() < end]
    income = sum((amount(tx) for tx in current if tx.tx_type == "income"), Decimal(0))
    expenses = [tx for tx in current if tx.tx_type == "expense"]
    expense = sum((amount(tx) for tx in expenses), Decimal(0))
    needs = wants = unknown = food = fixed = night = weekend = latte = Decimal(0)
    latte_count = 0
    days = (end - start).days
    daily = [Decimal(0)] * days
    # 50 CNY is meaningful only where the ledger has CNY-denominated native amounts.
    latte_available = (ledger.currency or "CNY").upper() == "CNY"
    for tx in expenses:
        value = amount(tx)
        kind = category(tx)
        description = (kind + " " + (tx.note or "")).casefold()
        flexible = (_matches(kind, WANTS) or (_matches(description, LATTE)
                    and (not _matches(kind, NEEDS) or _matches(kind, FOOD))))
        stamp = local(tx)
        daily[(stamp.date() - start).days] += value
        if flexible:
            wants += value
        elif _matches(kind, NEEDS):
            needs += value
        else:
            unknown += value
        if _matches(kind, FOOD):
            food += value
        if _matches(kind, FIXED):
            fixed += value
        if stamp.hour >= 22 or stamp.hour < 4:
            night += value
        if stamp.weekday() >= 5:
            weekend += value
        if latte_available and flexible and 0 < value <= 50 and _matches(description, LATTE):
            latte += value
            latte_count += 1

    saving = income - expense
    needs_ratio, wants_ratio, savings_ratio = (_percent(v, income) for v in (needs, wants, saving))
    food_ratio, fixed_ratio = (_percent(v, expense) for v in (food, fixed))
    margin_ratio = _percent(income - fixed, income)
    night_ratio, weekend_ratio = (_percent(v, expense) for v in (night, weekend))
    mean = float(expense) / days
    stddev = sqrt(sum((float(x) - mean) ** 2 for x in daily) / days)
    cv = stddev / mean if mean else None
    annual = float(latte) * 365 / days
    monthly_rate = .05 / 12
    future_value = annual / 12 * ((1 + monthly_rate) ** 120 - 1) / monthly_rate
    prior_expense, year_expense = expense_sum(previous), expense_sum(year_ago)
    previous_change = _percent(expense - prior_expense, prior_expense)
    year_change = _percent(expense - year_expense, year_expense)

    allocation_score = (_score(100 - (abs(needs_ratio - 50) + abs(wants_ratio - 30)
                         + abs(savings_ratio - 20) + float(unknown / income * 100)) / 2)
                        if income > 0 else None)
    engel_score = _score(100 - max(0, (food_ratio or 0) - 30) - max(0, (fixed_ratio or 0) - 35))
    latte_score = _score(100 - float(latte / expense * 200)) if expense and latte_available else 100
    volatility_score = _score(100 - min((cv or 0) * 10, 40) - (night_ratio or 0) * .5
                              - (weekend_ratio or 0) * .2)
    health = (_score(allocation_score * .35 + engel_score * .25 + latte_score * .2 + volatility_score * .2)
              if allocation_score is not None and latte_available else None)
    label = ("数据不足" if health is None else "财务稳健" if health >= 80 else "轻度失衡" if health >= 60
             else "拿铁因子警报" if latte_score < 60 else "需要关注")
    return {
        "period": period, "range": {"start": start.isoformat(), "end_exclusive": end.isoformat(), "days": days},
        "currency": ledger.currency or "CNY", "tz_offset_minutes": tz_offset_minutes,
        "totals": {"income": _money(income), "expense": _money(expense), "savings": _money(saving), "count": len(current)},
        "allocation": {"needs": _money(needs), "wants": _money(wants), "unclassified": _money(unknown),
                       "needs_ratio": needs_ratio, "wants_ratio": wants_ratio, "savings_ratio": savings_ratio,
                       "unclassified_ratio": _percent(unknown, income), "score": allocation_score},
        "engel": {"food_amount": _money(food), "food_ratio": food_ratio, "fixed_amount": _money(fixed),
                  "fixed_ratio": fixed_ratio, "safety_margin_ratio": margin_ratio, "score": engel_score},
        "latte": {"available": latte_available, "count": latte_count if latte_available else None,
                  "total": _money(latte) if latte_available else None,
                  "annual_spend": round(annual, 2) if latte_available else None,
                  "compound_future_value": round(future_value, 2) if latte_available else None,
                  "annual_return_rate": .05, "investment_years": 10, "score": latte_score if latte_available else None},
        "volatility": {"daily_stddev": round(stddev, 2), "daily_cv": round(cv, 2) if cv is not None else None,
                       "night_amount": _money(night), "night_ratio": night_ratio,
                       "weekend_amount": _money(weekend), "weekend_ratio": weekend_ratio,
                       "previous_expense": _money(prior_expense), "previous_change_ratio": previous_change,
                       "year_expense": _money(year_expense), "year_change_ratio": year_change, "score": volatility_score},
        "health_score": health, "label": label,
    }
