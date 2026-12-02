"""Portfolio arithmetic and public A-share quote retrieval."""
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

import httpx
from sqlalchemy import select

from ..concurrency import lock_sync_writer
from ..models import PortfolioQuote, PortfolioTrade

CHINA = timezone(timedelta(hours=8))
ZERO = Decimal('0')


def money(value):
    return Decimal(value).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)


def as_utc(value):
    return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)


def market(symbol):
    if symbol.startswith(('4', '8', '92')):
        return 'bj'
    if symbol.startswith(('5', '6', '9')):
        return 'sh'
    if symbol.startswith(('0', '1', '2', '3')):
        return 'sz'
    raise ValueError('不支持的证券代码')


def trade_values(row, config):
    gross = money(row.gross_amount if row.side == 'dividend' else row.price * row.shares)
    commission = money(row.commission if row.commission is not None else
                       (ZERO if row.side == 'dividend' else max(gross * config.commission_rate, config.min_commission)))
    stamp = money(row.stamp_duty if row.stamp_duty is not None else
                  (gross * config.stamp_duty_rate if row.side == 'sell' and row.asset_type == 'stock' else ZERO))
    transfer = money(row.transfer_fee if row.transfer_fee is not None else
                     (gross * config.transfer_fee_rate if row.side != 'dividend' and row.asset_type == 'stock' else ZERO))
    total = money(row.total_fee if row.total_fee is not None else commission + stamp + transfer)
    return dict(gross_amount=gross, commission=commission, stamp_duty=stamp, transfer_fee=transfer,
                total_fee=total, net_amount=money(-gross - total if row.side == 'buy' else gross - total))


def positions(trades, quotes):
    items = {}
    for row in trades:
        item = items.setdefault(row.symbol, {'symbol': row.symbol, 'name': row.name, 'asset_type': row.asset_type,
                                             'shares': 0, 'cost_basis': ZERO})
        if row.asset_type != item['asset_type']:
            raise ValueError('同一代码的证券类型不一致')
        item['name'] = row.name
        if row.side == 'buy':
            item['shares'] += row.shares
            item['cost_basis'] -= row.net_amount
        elif row.side == 'sell':
            item['shares'] -= row.shares
            if item['shares'] < 0:
                raise ValueError(f"{row.symbol} 卖出股数超过持仓")
            item['cost_basis'] -= row.net_amount
            if item['shares'] == 0:
                item['cost_basis'] = ZERO
        else:
            if item['shares'] <= 0:
                raise ValueError(f"{row.symbol} 分红时没有持仓")
            item['cost_basis'] -= row.net_amount
    result = []
    for item in items.values():
        if not item['shares']:
            continue
        quote = quotes.get(item['symbol'])
        cost = item['cost_basis']
        item['cost_per_share'] = cost / item['shares']
        item.update(price=quote.price if quote else None, previous_close=quote.previous_close if quote else None,
                    quote_updated_at=as_utc(quote.updated_at).isoformat() if quote else None,
                    market_value=None, daily_pnl=None, floating_pnl=None, return_rate=None)
        if quote:
            value = money(quote.price * item['shares'])
            pnl = money(value - cost)
            item.update(market_value=value, daily_pnl=money((quote.price - quote.previous_close) * item['shares']),
                        floating_pnl=pnl, return_rate=money(pnl / cost * 100) if cost > 0 else None)
        result.append(item)
    return result


def fetch_quotes(symbols):
    result = {}
    for symbol in symbols:
        exchange = market(symbol)
        try:
            response = httpx.get(f'https://qt.gtimg.cn/q={exchange}{symbol}', timeout=5)
            response.raise_for_status()
            fields = response.content.decode('gbk').split('"')[1].split('~')
            quote = {'price': Decimal(fields[3]), 'previous_close': Decimal(fields[4]),
                     'updated_at': datetime.strptime(fields[30], '%Y%m%d%H%M%S').replace(tzinfo=CHINA)}
            if quote['price'] <= 0 or quote['previous_close'] <= 0:
                raise ValueError('invalid quote')
            result[symbol] = quote
            continue
        except (httpx.HTTPError, OSError, ValueError, IndexError, ArithmeticError):
            pass
        try:
            secid = f"{1 if exchange == 'sh' else 0}.{symbol}"
            response = httpx.get('https://push2.eastmoney.com/api/qt/stock/get',
                                 params={'secid': secid, 'fields': 'f43,f58,f60,f124'}, timeout=5)
            response.raise_for_status()
            data = response.json()['data']
            scale = Decimal(10) ** int(data.get('f58', 2))
            quote = {'price': Decimal(str(data['f43'])) / scale,
                     'previous_close': Decimal(str(data['f60'])) / scale,
                     'updated_at': datetime.fromtimestamp(data['f124'], timezone.utc)}
            if quote['price'] <= 0 or quote['previous_close'] <= 0:
                raise ValueError('invalid quote')
            result[symbol] = quote
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, ArithmeticError):
            continue
    return result


def refresh(db, symbols):
    fetched = fetch_quotes(symbols)
    updated, stale = [], []
    if fetched:
        lock_sync_writer(db)
    for symbol, value in fetched.items():
        stamp = value['updated_at']
        if isinstance(stamp, str):
            stamp = datetime.fromisoformat(stamp)
        stamp = as_utc(stamp)
        old = db.get(PortfolioQuote, symbol)
        if old:
            previous = as_utc(old.updated_at)
            if stamp < previous:
                stale.append(symbol)
                continue
            old.price, old.previous_close, old.updated_at = value['price'], value['previous_close'], stamp
        else:
            db.add(PortfolioQuote(symbol=symbol, price=value['price'], previous_close=value['previous_close'], updated_at=stamp))
        updated.append(symbol)
    db.commit()
    return {'updated': updated, 'stale': stale, 'failed': sorted(set(symbols) - set(fetched))}


def refresh_all(db, now):
    """On weekdays after close, only accept quotes bearing today's session date."""
    local = now.astimezone(CHINA)
    if local.weekday() >= 5 or (local.hour, local.minute) < (15, 10):
        return
    symbols = db.scalars(select(PortfolioTrade.symbol).distinct()).all()
    fetched = fetch_quotes(symbols)
    if fetched:
        lock_sync_writer(db)
    for symbol, quote in fetched.items():
        stamp = quote['updated_at']
        if stamp.astimezone(CHINA).date() != local.date():
            continue
        stamp = as_utc(stamp)
        old = db.get(PortfolioQuote, symbol)
        if old and as_utc(old.updated_at) >= stamp:
            continue
        if old is None:
            old = PortfolioQuote(symbol=symbol)
            db.add(old)
        old.price, old.previous_close, old.updated_at = quote['price'], quote['previous_close'], stamp
    db.commit()
