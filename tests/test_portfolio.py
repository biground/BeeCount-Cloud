import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_analytics_exclude_flags import _make_client, _push, _two_tokens

from src.main import app


@pytest.fixture
def portfolio():
    client, sessions = _make_client()
    app_token, web_token = _two_tokens(client, 'portfolio-017@example.com')
    app_headers = {'Authorization': f'Bearer {app_token}'}
    headers = {'Authorization': f'Bearer {web_token}'}
    for ledger in ('invest', 'other'):
        _push(client, app_headers, ledger, 'ledger', ledger,
              {'syncId': ledger, 'ledgerName': ledger, 'currency': 'CNY'})
    yield client, sessions, headers
    app.dependency_overrides.clear()
    client.close()


def trade(client, headers, **values):
    body = {'symbol': '600519', 'name': '贵州茅台', 'asset_type': 'stock', 'side': 'buy',
            'price': '10', 'shares': 100, 'traded_at': '2026-06-01T10:00:00+08:00', **values}
    return client.post('/api/v1/portfolio/trades?ledger_id=invest', headers=headers, json=body)


def test_trade_operation_id_replays_original_and_rejects_changed_amount(portfolio):
    client, _, headers = portfolio
    first = trade(client, headers, operation_id='submit-1')
    assert first.status_code == 200
    assert trade(client, headers, operation_id='submit-1').json() == first.json()
    assert trade(client, headers, operation_id='submit-1', price='11').status_code == 409
    assert trade(client, headers, operation_id='submit-2').json()['id'] != first.json()['id']


def test_fees_positions_and_isolation(portfolio, monkeypatch):
    client, _, headers = portfolio
    buy = trade(client, headers).json()
    assert Decimal(str(buy['commission'])) == Decimal('5')
    assert Decimal(str(buy['transfer_fee'])) == Decimal('.01')
    sell = trade(client, headers, side='sell', price='12', shares=40, traded_at='2026-06-02T10:00:00+08:00').json()
    assert Decimal(str(sell['stamp_duty'])) == Decimal('.24')
    assert Decimal(str(sell['transfer_fee'])) == Decimal('.00')
    etf = trade(client, headers, symbol='510300', name='ETF', asset_type='etf', side='buy').json()
    assert Decimal(str(etf['stamp_duty'])) == Decimal('0')
    assert Decimal(str(etf['transfer_fee'])) == Decimal('0')
    cfg = {'commission_rate': '.00015', 'min_commission': '0', 'stamp_duty_rate': '.0005', 'transfer_fee_rate': '.00001', 'initial_cash': '10000'}
    assert client.put('/api/v1/portfolio/fee-config?ledger_id=invest', headers=headers, json=cfg).status_code == 200
    etf_sell = trade(client, headers, symbol='510300', name='ETF', asset_type='etf', side='sell', shares=50, price='10', traded_at='2026-06-03T10:00:00+08:00').json()
    assert Decimal(str(etf_sell['commission'])) == Decimal('.08')
    assert Decimal(str(etf_sell['stamp_duty'])) == Decimal('0')
    assert Decimal(str(etf_sell['transfer_fee'])) == Decimal('0')
    from src.services import portfolio as service
    monkeypatch.setattr(service, 'fetch_quotes', lambda symbols: {s: {'price': Decimal('13'), 'previous_close': Decimal('11'), 'updated_at': '2026-06-03T15:00:00+08:00'} for s in symbols})
    assert client.post('/api/v1/portfolio/refresh-quotes?ledger_id=invest', headers=headers).status_code == 200
    data = client.get('/api/v1/portfolio/summary?ledger_id=invest', headers=headers).json()
    stock = next(p for p in data['positions'] if p['symbol'] == '600519')
    assert stock['shares'] == 60
    assert float(stock['cost_basis']) == pytest.approx(530.25)
    assert float(stock['daily_pnl']) == pytest.approx(120)
    assert float(stock['floating_pnl']) == pytest.approx(249.75)
    assert float(stock['return_rate']) == pytest.approx(249.75 / 530.25 * 100, abs=.01)
    assert float(data['market_value']) == 1430
    assert data['total_assets'] is not None
    assert client.get('/api/v1/portfolio/summary?ledger_id=other', headers=headers).json()['positions'] == []
    assert trade(client, headers, side='sell', shares=1000).status_code == 409


def test_screenshot_preview_and_batch(portfolio, monkeypatch):
    client, _, headers = portfolio
    from src.routers import portfolio as router
    monkeypatch.setattr(router, 'parse_image', lambda payload: [{'symbol': '600519', 'name': '贵州茅台', 'asset_type': 'stock', 'side': 'buy', 'price': '10', 'shares': 100, 'traded_at': '2026-06-01T10:00:00+08:00'}])
    response = client.post('/api/v1/portfolio/screenshot/parse', headers=headers, data={'ledger_id': 'invest'}, files={'file': ('x.png', b'\x89PNG\r\n\x1a\nimage', 'image/png')})
    assert response.status_code == 200, response.text
    rows = response.json()['trades']
    assert float(rows[0]['commission']) == 5
    saved = client.post('/api/v1/portfolio/trades?ledger_id=invest', headers=headers, json={'trades': rows})
    assert saved.status_code == 200, saved.text
    assert len(client.get('/api/v1/portfolio/trades?ledger_id=invest', headers=headers).json()) == 1


def test_screenshot_real_adapter_with_mocked_codexhost(portfolio, monkeypatch, tmp_path):
    client, _, headers = portfolio
    monkeypatch.delenv('BILL_PARSER_BRIDGE_URL', raising=False)
    monkeypatch.setenv('CODEXHOST_CLI_PATH', 'mock-codexhost')
    monkeypatch.setenv('BILL_PARSER_RECORDS_DIR', str(tmp_path))
    def run(args, **kwargs):
        if args[1:3] == ['delegate', 'start']:
            body = {'thread': 'stock-test'}
        elif args[1:3] == ['thread', 'wait']:
            body = {'status': 'completed', 'timedOut': False}
        else:
            body = {'status': 'completed', 'result': {'text': json.dumps({'trades': [
                {'symbol': '600519', 'name': '茅台', 'asset_type': 'stock', 'side': 'buy',
                 'price': '10', 'shares': 100, 'traded_at': '2026-06-01', 'source_type': 'trade'}]})}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(body))
    monkeypatch.setattr('subprocess.run', run)
    response = client.post('/api/v1/portfolio/screenshot/parse', headers=headers, data={'ledger_id': 'invest'},
                           files={'file': ('x.png', b'\x89PNG\r\n\x1a\nimage', 'image/png')})
    assert response.status_code == 200, response.text
    row = response.json()['trades'][0]
    assert row['traded_at'] == '2026-06-01T00:00:00+08:00'
    assert 'commission' in row['fee_estimated']
    assert float(row['commission']) == 5


def test_actual_fee_total_is_used_and_partial_breakdown_is_labeled(portfolio):
    client, _, headers = portfolio
    result = trade(client, headers, total_fee='1.23').json()
    assert float(result['total_fee']) == 1.23
    assert float(result['net_amount']) == -1001.23
    assert '分项为模板估算' in result['note']
    invalid = trade(client, headers, symbol='510300', asset_type='etf', stamp_duty='1')
    assert invalid.status_code == 422


def test_quote_provider_fallback(monkeypatch):
    from src.services import portfolio as service
    def get(url, **kwargs):
        if 'gtimg' in url:
            raise OSError('offline')
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'data': {'f43': 1330, 'f60': 1200, 'f124': 1780470000}})
    monkeypatch.setattr(service.httpx, 'get', get)
    quote = service.fetch_quotes(['600519'])['600519']
    assert quote['price'] == Decimal('13.3')
    assert quote['previous_close'] == Decimal('12')


def test_tencent_quote_market_prefixes_and_decimal_prices(monkeypatch):
    from src.services import portfolio as service
    calls = []
    fields = [''] * 31
    fields[3], fields[4], fields[30] = '4.151', '4.159', '20261202150000'
    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, content=('v="' + '~'.join(fields) + '";').encode('gbk'))
    monkeypatch.setattr(service.httpx, 'get', get)
    result = service.fetch_quotes(['510300', '000001', '830799'])
    assert result['510300']['price'] == Decimal('4.151')
    assert [url.rsplit('=', 1)[-1] for url in calls] == ['sh510300', 'sz000001', 'bj830799']


def test_dividend_delete_permissions_and_consumer_isolation(portfolio, monkeypatch):
    client, _, headers = portfolio
    monkeypatch.setattr('src.routers.health_diagnosis._model_analysis', lambda data: None)
    params = {'ledger_id': 'invest', 'period': 'month', 'anchor_date': '2026-06-15', 'refresh': True}
    before = client.get('/api/v1/analytics/health-diagnosis', headers=headers, params=params).json()
    buy = trade(client, headers).json()
    dividend = trade(client, headers, side='dividend', price='0', shares=0, gross_amount='50',
                     traded_at='2026-06-04T10:00:00+08:00').json()
    assert float(dividend['net_amount']) == 50
    assert float(client.get('/api/v1/portfolio/summary?ledger_id=invest', headers=headers).json()['positions'][0]['cost_basis']) == 955.01
    after = client.get('/api/v1/analytics/health-diagnosis', headers=headers, params=params).json()
    assert before['totals'] == after['totals']
    assert client.delete(f"/api/v1/portfolio/trades/{buy['id']}?ledger_id=invest", headers=headers).status_code == 409
    _, other = _two_tokens(client, 'portfolio-other-017@example.com')
    outsider = {'Authorization': f'Bearer {other}'}
    assert client.get('/api/v1/portfolio/summary?ledger_id=invest', headers=outsider).status_code == 404
    assert client.delete(f"/api/v1/portfolio/trades/{dividend['id']}?ledger_id=invest", headers=outsider).status_code == 404
    assert client.delete(f"/api/v1/portfolio/trades/{dividend['id']}?ledger_id=invest", headers=headers).status_code == 200


def test_shared_ledger_members_have_separate_portfolios(portfolio):
    client, sessions, headers = portfolio
    from sqlalchemy import select

    from src.models import Ledger, LedgerMember, User
    trade(client, headers)
    _, other_token = _two_tokens(client, 'portfolio-member-017@example.com')
    with sessions() as db:
        other_id = db.scalar(select(User.id).where(User.email == 'portfolio-member-017@example.com'))
        ledger_id = db.scalar(select(Ledger.id).where(Ledger.external_id == 'invest'))
        db.add(LedgerMember(user_id=other_id, ledger_id=ledger_id, role='editor'))
        db.commit()
    other_headers = {'Authorization': f'Bearer {other_token}'}
    assert client.get('/api/v1/portfolio/summary?ledger_id=invest', headers=other_headers).json()['positions'] == []
    assert client.get('/api/v1/portfolio/trades?ledger_id=invest', headers=other_headers).json() == []


def test_quote_timestamp_and_older_refresh(portfolio, monkeypatch):
    client, _, headers = portfolio
    from src.services import portfolio as service
    trade(client, headers)
    quote = {'price': Decimal('13'), 'previous_close': Decimal('11'),
             'updated_at': datetime.fromisoformat('2026-06-03T15:00:00+08:00')}
    monkeypatch.setattr(service, 'fetch_quotes', lambda symbols: {'600519': quote})
    client.post('/api/v1/portfolio/refresh-quotes?ledger_id=invest', headers=headers)
    row = client.get('/api/v1/portfolio/summary?ledger_id=invest', headers=headers).json()['positions'][0]
    assert row['quote_updated_at'] == '2026-06-03T07:00:00+00:00'
    quote['price'] = Decimal('12')
    quote['updated_at'] = datetime.fromisoformat('2026-06-02T15:00:00+08:00')
    result = client.post('/api/v1/portfolio/refresh-quotes?ledger_id=invest', headers=headers).json()
    assert result['updated'] == []
    assert float(client.get('/api/v1/portfolio/summary?ledger_id=invest', headers=headers).json()['positions'][0]['price']) == 13


def test_scheduler_only_accepts_current_session_after_close(portfolio, monkeypatch):
    client, sessions, headers = portfolio
    from src.models import PortfolioQuote
    from src.services import portfolio as service
    trade(client, headers)
    quote = {'price': Decimal('13'), 'previous_close': Decimal('11'),
             'updated_at': datetime.fromisoformat('2026-06-02T15:00:00+08:00')}
    monkeypatch.setattr(service, 'fetch_quotes', lambda symbols: {'600519': quote})
    with sessions() as db:
        service.refresh_all(db, datetime.fromisoformat('2026-06-03T15:11:00+08:00'))
        assert db.get(PortfolioQuote, '600519') is None  # stale quote on a holiday
        quote['updated_at'] = datetime.fromisoformat('2026-06-03T15:00:00+08:00')
        service.refresh_all(db, datetime.fromisoformat('2026-06-03T15:09:00+08:00'))
        assert db.get(PortfolioQuote, '600519') is None
        service.refresh_all(db, datetime.fromisoformat('2026-06-03T15:11:00+08:00'))
        assert db.get(PortfolioQuote, '600519') is not None


def test_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command
    from src.config import get_settings
    path = tmp_path / 'migration.db'
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{path.as_posix()}')
    get_settings.cache_clear()
    config = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    try:
        command.upgrade(config, '0029_health_diagnosis_cache')
        command.upgrade(config, '0030_ashare_portfolio')
        engine = create_engine(f'sqlite:///{path.as_posix()}')
        assert {'portfolio_fee_configs', 'portfolio_trades', 'portfolio_quotes'} <= set(inspect(engine).get_table_names())
        command.upgrade(config, 'head')
        assert 'portfolio_trade_receipts' in inspect(engine).get_table_names()
        assert {'queued_payload', 'result_json', 'retry_at', 'currency'} <= {
            column['name'] for column in inspect(engine).get_columns('bill_notification_receipts')
        }
        assert 'request_hash' in {column['name'] for column in inspect(engine).get_columns('sync_operation_receipts')}
        command.downgrade(config, '0029_health_diagnosis_cache')
        assert 'portfolio_trades' not in inspect(engine).get_table_names()
        assert 'portfolio_trade_receipts' not in inspect(engine).get_table_names()
        assert 'health_diagnosis_cache' in inspect(engine).get_table_names()
        engine.dispose()
    finally:
        get_settings.cache_clear()
