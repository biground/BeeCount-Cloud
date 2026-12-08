"""Private, ledger-scoped securities data; no bookkeeping transactions are created."""
import importlib.util
import os
from datetime import timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..concurrency import lock_ledger_for_materialize
from ..database import get_db
from ..deps import get_current_user, require_any_scopes
from ..ledger_access import WRITABLE_ROLES
from ..models import PortfolioFeeConfig, PortfolioQuote, PortfolioTrade, PortfolioTradeReceipt, User
from ..security import SCOPE_APP_WRITE, SCOPE_WEB_READ, SCOPE_WEB_WRITE
from ..services import portfolio as service
from ..services.bill_notifications import parser_module
from .read._shared import _require_ledger
from .write._shared import _hash_request, _load_ledger_for_write

router = APIRouter()
read_scope = Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_READ))
write_scope = Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_WRITE))
Amount = Decimal


class FeeConfig(BaseModel):
    commission_rate: Amount = Field(default=Decimal('.00015'), ge=0, le=1, max_digits=12, decimal_places=8)
    min_commission: Amount = Field(default=Decimal('5'), ge=0, le=10000, decimal_places=2)
    stamp_duty_rate: Amount = Field(default=Decimal('.0005'), ge=0, le=1, max_digits=12, decimal_places=8)
    transfer_fee_rate: Amount = Field(default=Decimal('.00001'), ge=0, le=1, max_digits=12, decimal_places=8)
    initial_cash: Amount | None = Field(default=None, ge=0, le=1000000000000, decimal_places=2)


class Trade(BaseModel):
    symbol: str = Field(pattern=r'^\d{6}$')
    name: str = Field(min_length=1, max_length=128)
    asset_type: Literal['stock', 'etf']
    side: Literal['buy', 'sell', 'dividend']
    price: Amount = Field(ge=0, le=10000000, decimal_places=4)
    shares: int = Field(ge=0, le=1000000000)
    gross_amount: Amount | None = Field(default=None, ge=0, le=1000000000000, decimal_places=2)
    commission: Amount | None = Field(default=None, ge=0, le=1000000000000, decimal_places=2)
    stamp_duty: Amount | None = Field(default=None, ge=0, le=1000000000000, decimal_places=2)
    transfer_fee: Amount | None = Field(default=None, ge=0, le=1000000000000, decimal_places=2)
    total_fee: Amount | None = Field(default=None, ge=0, le=1000000000000, decimal_places=2)
    traded_at: AwareDatetime
    note: str = Field(default='', max_length=2000)

    @model_validator(mode='after')
    def validate_trade(self):
        service.market(self.symbol)
        if not self.name.strip():
            raise ValueError('证券名称不能为空')
        if self.side == 'dividend':
            if not self.gross_amount or self.shares or self.price:
                raise ValueError('分红填写金额，价格和股数为零')
        elif self.price <= 0 or self.shares <= 0:
            raise ValueError('买卖必须填写正价格和股数')
        if self.asset_type == 'etf' and (self.stamp_duty or self.transfer_fee):
            raise ValueError('ETF 免印花税和过户费')
        return self


class TradeSubmission(Trade):
    operation_id: str | None = Field(default=None, min_length=1, max_length=64)


class TradeBatch(BaseModel):
    trades: list[Trade] = Field(min_length=1, max_length=200)
    operation_id: str | None = Field(default=None, min_length=1, max_length=64)


def ledger(db, user, external, write=False):
    if write:
        return _load_ledger_for_write(db, user_id=user.id, ledger_external_id=external, roles=WRITABLE_ROLES)[0]
    return _require_ledger(db, user_id=user.id, ledger_external_id=external, is_admin=False)[0]


def config_for(db, user, lid):
    row = db.get(PortfolioFeeConfig, (user.id, lid))
    return FeeConfig.model_validate({key: getattr(row, key) for key in FeeConfig.model_fields}) if row else FeeConfig()


def trades_for(db, user, lid):
    return list(db.scalars(select(PortfolioTrade).where(PortfolioTrade.user_id == user.id,
        PortfolioTrade.ledger_id == lid).order_by(PortfolioTrade.traded_at, PortfolioTrade.id)))


def ordered(rows):
    return sorted(rows, key=lambda row: (row.traded_at.replace(tzinfo=row.traded_at.tzinfo or timezone.utc).astimezone(timezone.utc),
                                         0 if row.side == 'buy' else 1, row.id or ''))


def serialized(row):
    data = {key: getattr(row, key) for key in ('id', 'symbol', 'name', 'asset_type', 'side', 'price', 'shares',
        'gross_amount', 'commission', 'stamp_duty', 'transfer_fee', 'total_fee', 'net_amount', 'traded_at', 'note')}
    data['traded_at'] = service.as_utc(row.traded_at).isoformat()
    return data


@router.get('/fee-config', dependencies=[read_scope])
def get_config(ledger_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return config_for(db, user, ledger(db, user, ledger_id).id)


@router.put('/fee-config', dependencies=[write_scope])
def put_config(body: FeeConfig, ledger_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lid = ledger(db, user, ledger_id, True).id
    lock_ledger_for_materialize(db, lid)
    row = db.get(PortfolioFeeConfig, (user.id, lid))
    if row is None:
        row = PortfolioFeeConfig(user_id=user.id, ledger_id=lid)
        db.add(row)
    for key, value in body.model_dump().items():
        setattr(row, key, value)
    db.commit()
    return body


@router.get('/trades', dependencies=[read_scope])
def list_trades(ledger_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return [serialized(row) for row in ordered(trades_for(db, user, ledger(db, user, ledger_id).id))]


@router.post('/trades', dependencies=[write_scope])
def create_trades(body: TradeSubmission | TradeBatch, ledger_id: str,
                  user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lid = ledger(db, user, ledger_id, True).id
    lock_ledger_for_materialize(db, lid)
    inputs = body.trades if isinstance(body, TradeBatch) else [body]
    if body.operation_id:
        normalized = [{key: (format(value.normalize(), 'f') if isinstance(value, Decimal) else value)
                       for key, value in trade.model_dump(exclude={'operation_id'}).items()} for trade in inputs]
        for data, trade in zip(normalized, inputs, strict=True):
            data['traded_at'] = trade.traded_at.astimezone(timezone.utc).isoformat()
        request_hash = _hash_request('POST', '/portfolio/trades', {'trades': normalized, 'batch': isinstance(body, TradeBatch)})
        receipt = db.get(PortfolioTradeReceipt, (user.id, lid, body.operation_id))
        if receipt:
            if receipt.request_hash != request_hash:
                raise HTTPException(409, 'Operation ID reused with different payload')
            return receipt.response_json
    config = config_for(db, user, lid)
    rows = []
    for trade in inputs:
        values = trade.model_dump(exclude={'operation_id', 'gross_amount', 'commission', 'stamp_duty', 'transfer_fee', 'total_fee'})
        values['traded_at'] = trade.traded_at.astimezone(timezone.utc)
        if trade.total_fee is not None and any(v is None for v in (trade.commission, trade.stamp_duty, trade.transfer_fee)):
            values['note'] = (values['note'] + '；' if values['note'] else '') + '手续费总额为实际值，分项为模板估算'
        rows.append(PortfolioTrade(user_id=user.id, ledger_id=lid, **values, **service.trade_values(trade, config)))
    try:
        service.positions(ordered(trades_for(db, user, lid) + rows), {})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    db.add_all(rows)
    db.flush()
    result = jsonable_encoder({'trades': [serialized(row) for row in rows]}
                              if isinstance(body, TradeBatch) else serialized(rows[0]))
    if body.operation_id:
        db.add(PortfolioTradeReceipt(user_id=user.id, ledger_id=lid, operation_id=body.operation_id,
                                     request_hash=request_hash, response_json=result))
    db.commit()
    return result


@router.delete('/trades/{trade_id}', dependencies=[write_scope])
def delete_trade(trade_id: str, ledger_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lid = ledger(db, user, ledger_id, True).id
    lock_ledger_for_materialize(db, lid)
    rows = trades_for(db, user, lid)
    row = next((item for item in rows if item.id == trade_id), None)
    if row is None:
        raise HTTPException(404, '交易不存在')
    try:
        service.positions(ordered([item for item in rows if item.id != trade_id]), {})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    db.delete(row)
    db.commit()
    return {'deleted': trade_id}


@router.get('/summary', dependencies=[read_scope])
def summary(ledger_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lid = ledger(db, user, ledger_id).id
    trades = ordered(trades_for(db, user, lid))
    quotes = {q.symbol: q for q in db.scalars(select(PortfolioQuote).where(PortfolioQuote.symbol.in_([t.symbol for t in trades])))}
    positions = service.positions(trades, quotes)
    complete = all(row['market_value'] is not None for row in positions)
    def total(key):
        return sum((row[key] for row in positions), service.ZERO) if complete else None
    cfg = config_for(db, user, lid)
    cash = cfg.initial_cash + sum((t.net_amount for t in trades), service.ZERO) if cfg.initial_cash is not None else None
    value = total('market_value')
    return {'positions': positions, 'market_value': value, 'daily_pnl': total('daily_pnl'),
            'floating_pnl': total('floating_pnl'), 'cash_balance': cash,
            'total_assets': cash + value if cash is not None and value is not None else None,
            'fee_config': cfg.model_dump(), 'quotes_complete': complete}


@router.post('/refresh-quotes', dependencies=[write_scope])
def refresh_quotes(ledger_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lid = ledger(db, user, ledger_id, True).id
    symbols = [p['symbol'] for p in service.positions(ordered(trades_for(db, user, lid)), {})]
    return service.refresh(db, symbols)


@lru_cache
def stock_parser_module():
    root = Path(os.environ.get('BILL_PARSER_WORKSPACE', Path(__file__).resolve().parents[3] / 'bill-parser-workspace'))
    path = root / 'stock_screenshot_parser.py'
    if not path.is_file():
        raise HTTPException(503, '证券截图解析服务不可用')
    spec = importlib.util.spec_from_file_location('beecount_stock_screenshot_parser', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_image(payload):
    parser = parser_module()
    return stock_parser_module().parse_screenshot(payload, parser.BillParser())


@router.post('/screenshot/parse', dependencies=[write_scope])
async def screenshot(file: UploadFile = File(), ledger_id: str = Form(),
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lid = ledger(db, user, ledger_id, True).id
    cfg = config_for(db, user, lid)
    db.rollback()
    payload = await file.read(10 * 1024 * 1024 + 1)
    if not payload or len(payload) > 10 * 1024 * 1024:
        raise HTTPException(400, '图片为空或超过 10 MB')
    try:
        rows = await run_in_threadpool(parse_image, payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(503, '截图识别服务不可用') from exc
    for row in rows:
        estimated = [key for key in ('commission', 'stamp_duty', 'transfer_fee', 'total_fee') if row.get(key) is None]
        try:
            trade = Trade.model_validate(row)
        except ValueError:
            continue  # Missing facts remain editable in the preview; never invent them.
        row.update(service.trade_values(trade, cfg))
        row['fee_estimated'] = estimated
    return {'trades': rows}
