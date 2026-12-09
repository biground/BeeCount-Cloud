import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event as sql_event, select
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import State

from src.database import Base, get_db
from src.main import app, start_bill_ingest, start_ws_relay, stop_bill_ingest
from src.models import BillNotificationReceipt, DeviceSyncFailure, Ledger, LedgerMember, ReadTxProjection, User
from src.routers import bill_notifications as ingest_router
from src.routers import ws
from src.websocket_manager import WSConnectionManager

INGEST = "/api/v1/notifications/ingest"
IMPORT = "/api/v1/notifications/batch-import"
ALIPAY = "com.eg.android.AlipayGphone"
WECHAT = "com.tencent.mm"
BANK = "cmb.pb"
TAOBAO = "com.taobao.taobao"


def event(key="one", content="你已成功付款28.50元", package=ALIPAY, at="2026-12-01T15:15:00+08:00"):
    return dict(event_id=key, package_name=package, app_name="支付通知", title="交易提醒",
                content=content, posted_at=at)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-local-tags")
    monkeypatch.setenv("BILL_PARSER_RECORDS_DIR", str(tmp_path / "local-records"))
    monkeypatch.delenv("BILL_PARSER_BRIDGE_URL", raising=False)
    replies = {}
    real_run = subprocess.run

    def local_tags(argv, **kwargs):
        if argv[0] != "mock-local-tags":
            return real_run(argv, **kwargs)
        if argv[1:3] == ["delegate", "start"]:
            options = dict(zip(argv[3::2], argv[4::2], strict=True))
            task = Path(options["--task-file"]).read_text(encoding="utf-8")
            if "TAGGING_JSON\n" not in task:
                raise FileNotFoundError("unexpected transaction parsing model call")
            data = json.loads(task.split("TAGGING_JSON\n", 1)[1])
            thread = "codex://threads/" + options["--request-id"]
            replies[thread] = [{"id": item["id"], "tags": item["transaction"].get("tags") or ["日常消费"]}
                               for item in data["transactions"]]
            result = {"thread": thread}
        elif argv[1:3] == ["thread", "wait"]:
            result = {"status": "completed", "timedOut": False}
        else:
            result = {"status": "completed", "result": {"text": json.dumps(replies[argv[3]], ensure_ascii=False)}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

    monkeypatch.setattr(subprocess, "run", local_tags)
    engine = create_engine(f"sqlite:///{tmp_path / 'bills.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False)

    def override():
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    monkeypatch.setattr(ws, "SessionLocal", sessions)
    monkeypatch.setattr(app.router, "lifespan_context", lambda _: nullcontext())
    monkeypatch.setattr(app, "state", State({"ws_manager": WSConnectionManager()}))
    # Exercise the real JWT, ledger membership, projection and pull paths.
    with TestClient(app) as client:
        register = client.post("/api/v1/auth/register", json={
            "email": "bills@example.com", "password": "example-123", "client_type": "app",
            "device_name": "phone", "platform": "android",
        })
        assert register.status_code == 200, register.text
        auth = register.json()
        client.headers["Authorization"] = "Bearer " + auth["access_token"]
        with sessions.begin() as db:
            owner = db.scalar(select(User))
            for external in ("home", "travel"):
                ledger = Ledger(user_id=owner.id, external_id=external)
                db.add(ledger)
                db.flush()
                db.add(LedgerMember(ledger_id=ledger.id, user_id=owner.id, role="owner"))

        def post(items, **kwargs):
            return client.post(INGEST, json=dict(device_id=auth["device_id"], items=items, **kwargs))

        yield client, sessions, auth, post
    engine.dispose()


@pytest.fixture
def host(monkeypatch, tmp_path):
    batches, replies, task_paths = [], {}, []
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-bill-host")
    monkeypatch.setenv("BILL_PARSER_RECORDS_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("CODEXHOST_RUNTIME_TOKEN", "only-in-child-env")
    for name in ("HARNESS", "MODEL", "THINKING"):
        monkeypatch.delenv("BILL_PARSER_" + name, raising=False)
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "mock-bill-host":
            return real_run(argv, **kwargs)
        assert "CODEXHOST_RUNTIME_TOKEN" not in kwargs["env"]
        if argv[1:3] == ["delegate", "start"]:
            options = dict(zip(argv[3::2], argv[4::2], strict=True))
            task_paths.append(Path(options["--task-file"]))
            task = task_paths[-1].read_text(encoding="utf-8")
            assert "only-in-child-env" not in task
            assert options["--model"] == os.getenv("BILL_PARSER_MODEL", "gemini-4-neon")
            assert options["--thinking"] == os.getenv("BILL_PARSER_THINKING", "medium")
            assert options["--harness"] == "antigravity"
            assert Path(options["--cwd"]).name == "bill-parser-workspace"
            thread = "codex://threads/" + options["--request-id"]
            if "TAGGING_JSON\n" in task:
                data = json.loads(task.split("TAGGING_JSON\n", 1)[1])
                replies[thread] = [{"id": item["id"], "tags": item["transaction"].get("tags") or ["日常消费"]}
                                   for item in data["transactions"]]
            else:
                batch = json.loads(task.split("\nINPUT_JSON\n")[1])
                batches.append(batch)
                replies[thread] = [{"event_id": row["event_id"], "transaction": {
                    "amount": 13.2 if row["event_id"] == "b" else 9.9,
                    "type": "expense", "category": "餐饮", "account": "支付宝",
                    "merchant": "面馆", "tags": [], "happened_at": "2026-11-01T12:00:00+08:00",
                }} for row in reversed(batch)]
            data = {"thread": thread}
        elif argv[1:3] == ["thread", "wait"]:
            data = {"status": "completed", "timedOut": False}
        else:
            assert argv[1:3] == ["thread", "read"]
            data = {"status": "completed", "result": {
                "availability": "available", "text": json.dumps(replies[argv[3]], ensure_ascii=False)}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    monkeypatch.setattr(subprocess, "run", run)
    yield batches
    assert not any(path.exists() for path in task_paths)
    records = list((tmp_path / "records").glob("*.json"))
    assert len(records) == len(replies)
    for path in records:
        assert set(json.loads(path.read_text(encoding="utf-8"))) == {"thread", "started_at", "count"}


def test_phone_receives_committed_bill_and_can_pull_it(api):
    client, sessions, auth, post = api
    with client.websocket_connect("/ws?token=" + auth["access_token"]) as socket:
        response = post([event()])
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["accepted"] == 1
        tx = result["results"][0]["transaction"]
        assert tx["amount"] == 28.5 and tx["account"] == "我的钱包"
        frame = socket.receive_json()
        assert frame["type"] == "sync_change" and frame["ledgerId"] == "home"
        changes = client.get("/api/v1/sync/pull", params={"device_id": auth["device_id"]}).json()["changes"]
        assert any(c["entity_sync_id"] == tx["id"] and c["change_id"] == frame["serverCursor"] for c in changes)
    with sessions() as db:
        stored = db.scalar(select(ReadTxProjection))
        assert stored.sync_id == tx["id"] and stored.account_sync_id and stored.category_sync_id
    assert post([event()]).json()["results"][0]["status"] == "duplicate"


def test_async_header_accepts_mixed_batch_before_model_and_replays_receipts(api, monkeypatch):
    client, _, auth, _ = api
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "missing-bill-parser-test-executable")
    at = datetime.now(timezone(timedelta(hours=8))).isoformat()
    body = {"device_id": auth["device_id"], "items": [
        event("local", "消费¥28.50，余额99.00元，商户：小李面馆", at=at),
        event("long-tail", "晚餐账单见备注", at=at),
    ]}
    response = client.post(INGEST, headers={"X-Ingest-Async": "1"}, json=body)
    assert response.status_code == 202
    result = response.json()
    assert [r["status"] for r in result["results"]] == ["recorded", "queued"]
    assert result["last_recorded_at"] and result["today_expense"] == 28.5
    assert client.get(f"{INGEST}/long-tail").json()["status"] == "queued"
    replay = client.post(INGEST, headers={"X-Ingest-Async": "1"}, json=body)
    assert replay.status_code == 202 and replay.json()["results"] == result["results"]


def test_durable_work_is_processed_after_worker_restart_and_retries(api, host, monkeypatch):
    client, sessions, auth, _ = api
    monkeypatch.setenv("BILL_INGEST_THROTTLE_SECONDS", "0")
    body = {"device_id": auth["device_id"], "items": [event("async", "晚餐账单见备注")]}
    response = client.post(INGEST, headers={"X-Ingest-Async": "1"}, json=body)
    assert response.status_code == 202 and not host

    with sessions() as worker:
        batch, _ = ingest_router._claim_next_batch(worker)
        assert batch[2][0]["event_id"] == "async"
        with monkeypatch.context() as patch:
            patch.setenv("CODEXHOST_CLI_PATH", "missing-async-test-executable")
            ingest_router._execute_batch(worker, batch)
    assert client.get(f"{INGEST}/async").json()["status"] == "queued"
    with sessions.begin() as worker:
        row = worker.scalar(select(BillNotificationReceipt))
        assert row.attempts == 1 and row.queued_payload["content"]
        assert row.retry_at > datetime.now(timezone.utc).replace(tzinfo=None)
        row.retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    monkeypatch.setattr(ingest_router, "SessionLocal", sessions)
    async def drain_after_start():
        await start_bill_ingest()
        try:
            async with asyncio.timeout(5):
                while True:
                    with sessions() as worker:
                        if worker.scalar(select(BillNotificationReceipt.retry_at)) is None:
                            break
                    await asyncio.sleep(0.01)
        finally:
            await stop_bill_ingest()

    client.portal.call(drain_after_start)
    receipt = client.get(f"{INGEST}/async").json()
    assert receipt["status"] == "recorded" and receipt["transaction"]["amount"] == 9.9
    assert len(host) == 1
    with sessions() as worker:
        row = worker.scalar(select(BillNotificationReceipt))
        assert row.queued_payload is None and row.retry_at is None


def test_async_worker_drains_a_hundred_in_five_calls_with_one_item_backoff(api, host, monkeypatch):
    client, sessions, auth, _ = api
    monkeypatch.setenv("BILL_INGEST_THROTTLE_SECONDS", "0.05")
    run = subprocess.run

    def omit_one_event(argv, **kwargs):
        response = run(argv, **kwargs)
        if argv[1:3] == ["thread", "read"]:
            reply = json.loads(response.stdout)
            reply["result"]["text"] = json.dumps([
                row for row in json.loads(reply["result"]["text"]) if row["event_id"] != "tail-033"
            ])
            response.stdout = json.dumps(reply)
        return response

    monkeypatch.setattr(subprocess, "run", omit_one_event)
    headers = {"X-Ingest-Async": "1"}
    body = {"device_id": auth["device_id"], "ledger_id": "home"}
    local = client.post(INGEST, headers=headers, json=dict(body, items=[event("tier-1")]))
    assert local.status_code == 200 and local.json()["results"][0]["status"] == "recorded"
    response = client.post(INGEST, headers=headers, json=dict(body, items=[
        event(f"tail-{i:03}", "晚餐账单见备注", at=(datetime(2026, 12, 1, tzinfo=timezone.utc)
                                               + timedelta(minutes=5 * i)).isoformat()) for i in range(100)
    ]))
    assert response.status_code == 202 and not host

    monkeypatch.setattr(ingest_router, "SessionLocal", sessions)

    async def drain():
        await start_bill_ingest()
        try:
            async with asyncio.timeout(8):
                while True:
                    with sessions() as db:
                        if db.scalar(select(BillNotificationReceipt.event_id).where(
                                BillNotificationReceipt.attempts == 0,
                                BillNotificationReceipt.retry_at.is_not(None))) is None:
                            break
                    await asyncio.sleep(0.02)
        finally:
            await stop_bill_ingest()

    client.portal.call(drain)
    assert [len(batch) for batch in host] == [20] * 5
    with sessions() as db:
        receipts = list(db.scalars(select(BillNotificationReceipt).where(BillNotificationReceipt.event_id.like("tail-%"))))
        assert sum(r.result_json is not None and r.result_json["status"] == "recorded" for r in receipts) == 99
        failed, = [r for r in receipts if r.result_json is None]
        assert failed.event_id == "tail-033" and failed.attempts == 1 and failed.queued_payload
        assert timedelta(seconds=10) < failed.retry_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc) < timedelta(seconds=35)


def test_async_window_flushes_later_arrivals_without_mixing_ledgers(api, host, monkeypatch):
    client, sessions, auth, _ = api
    monkeypatch.delenv("BILL_INGEST_THROTTLE_SECONDS", raising=False)
    start = datetime.now(timezone.utc)
    for ledger_id, event_id in [("home", "first"), ("travel", "travel"), ("home", "second")]:
        response = client.post(INGEST, headers={"X-Ingest-Async": "1"}, json={
            "device_id": auth["device_id"], "ledger_id": ledger_id,
            "items": [event(event_id, "晚餐账单见备注")],
        })
        assert response.status_code == 202
    with sessions.begin() as db:
        batch, delay = ingest_router._claim_next_batch(db)
        assert batch is None and 0 < delay <= 10
        first = db.scalar(select(BillNotificationReceipt).where(BillNotificationReceipt.event_id == "first"))
        assert first.retry_at.replace(tzinfo=timezone.utc) >= start + timedelta(seconds=10)
        first.retry_at = start
    with sessions() as db:
        batch, _ = ingest_router._claim_next_batch(db)
        assert {row["event_id"] for row in batch[2]} == {"first", "second"}
        ingest_router._execute_batch(db, batch)
        waiting, delay = ingest_router._claim_next_batch(db)
        assert waiting is None and delay > 0
    assert len(host) == 1
    assert client.get(f"{INGEST}/travel", params={"ledger_id": "travel"}).json()["status"] == "queued"


def test_async_terminal_failure_records_only_recoverable_paid_amounts(api, host, monkeypatch):
    client, sessions, auth, _ = api
    response = client.post(INGEST, headers={"X-Ingest-Async": "1"}, json={
        "device_id": auth["device_id"], "items": [event("paid", "午餐流水¥28.50"), event("unknown", "晚餐流水")],
    })
    assert response.status_code == 202
    run = subprocess.run

    def no_model_items(argv, **kwargs):
        result = run(argv, **kwargs)
        if argv[1:3] == ["thread", "read"]:
            result.stdout = json.dumps({"status": "completed", "result": {"text": "[]"}})
        return result

    monkeypatch.setattr(subprocess, "run", no_model_items)
    with sessions.begin() as db:
        for receipt in db.scalars(select(BillNotificationReceipt)):
            receipt.attempts = 7
            receipt.retry_at = datetime.now(timezone.utc)
    with sessions() as db:
        for _ in range(2):
            batch, _ = ingest_router._claim_next_batch(db)
            assert len(batch[2]) == 1
            ingest_router._execute_batch(db, batch)
    assert len(host) == 2
    paid = client.get(f"{INGEST}/paid").json()
    assert paid["degraded"] and paid["transaction"]["amount"] == 28.50
    assert paid["transaction"]["tags"] == ["待核对"]
    assert client.get(f"{INGEST}/unknown").json()["status"] == "failed"
    assert client.post(INGEST, headers={"X-Ingest-Async": "1"}, json={
        "device_id": auth["device_id"], "items": [event("paid", "午餐流水¥28.50"), event("unknown", "晚餐流水")],
    }).status_code == 200


def test_empty_pull_and_both_ping_frames_leave_database_unchanged(api, monkeypatch):
    client, sessions, auth, _ = api
    engine = sessions.kw["bind"]
    statements, commits = [], []
    monkeypatch.setattr("sys.argv", ["uvicorn", "server:app", "--workers", "1"])
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    client.portal.call(start_ws_relay)
    assert app.state.ws_manager._relay is None
    monkeypatch.delitem(app.dependency_overrides, get_db)
    monkeypatch.setattr("src.database.SessionLocal", sessions)
    monkeypatch.setattr("src.deps.SessionLocal", sessions)

    @sql_event.listens_for(engine, "before_cursor_execute")
    def observe(_, __, sql, *args):
        statements.append(sql)

    @sql_event.listens_for(engine, "commit")
    def commit(_):
        commits.append(True)

    resp = client.get("/api/v1/sync/pull", params={"device_id": auth["device_id"], "since": 2000},
                      headers={"X-Device-ID": auth["device_id"]})
    assert resp.status_code == 200 and not resp.json()["changes"]
    assert statements and all(sql.lstrip().startswith("SELECT") for sql in statements) and not commits

    with client.websocket_connect("/ws?token=" + auth["access_token"]) as socket:
        statements.clear()
        for frame in ('{"type":"ping"}', '"ping"'):
            socket.send_text(frame)
            assert socket.receive_json() == {"type": "pong"}
        assert not statements


def test_empty_pull_clears_existing_failure(api):
    client, sessions, auth, _ = api
    from src.services.sync_health import record_failure

    with sessions.begin() as db:
        record_failure(db, auth["device_id"], "pull", "server_error")
    response = client.get("/api/v1/sync/pull", params={"device_id": auth["device_id"], "since": 2000})
    assert response.status_code == 200 and response.json()["changes"] == []
    with sessions() as db:
        assert db.get(DeviceSyncFailure, (auth["device_id"], "pull")) is None


def test_preference_applies_existing_category_and_teaches_merchant_memory(api):
    client, sessions, auth, _ = api
    from src.models import UserCategoryProjection

    with sessions.begin() as db:
        uid = db.scalar(select(User.id))
        db.add(UserCategoryProjection(user_id=uid, sync_id="work-dining", name="工作餐", kind="expense"))
    body = {"device_id": auth["device_id"], "items": [
        {**event("preferred", "支付成功¥28，商户：启腾"), "preferred_category_id": "work-dining"},
        event("learned", "支付成功¥18，商户：启腾旗舰店"),
    ]}
    headers = {"X-Ingest-Async": "1"}
    first = client.post(INGEST, headers=headers, json={**body, "items": body["items"][:1]})
    next_bill = client.post(INGEST, headers=headers, json={**body, "items": body["items"][1:]})
    assert first.status_code == next_bill.status_code == 200
    assert first.json()["results"][0]["preferred_category_id"] == "work-dining"
    assert next_bill.json()["results"][0]["transaction"]["category"] == "工作餐"


def test_order_identity_matches_beyond_window_but_different_orders_stay_separate(api):
    *_, post = api
    first = event("first", "支付成功28.50元，商户：小李面馆，订单号：order001")
    another = event("another", "支付成功28.50元，商户：小李面馆，订单号：order002", WECHAT)
    delayed = event("delayed", "消费28.50元，订单号：order001", BANK, "2026-12-01T15:17:00+08:00")
    assert [r["status"] for r in post([first, another, delayed]).json()["results"]] == [
        "recorded", "recorded", "duplicate",
    ]


def test_multiple_ai_inputs_filter_and_replay(api, host):
    *_, post = api
    rows = [event("a", "晚餐账单见备注"), event("b", "午餐账单见备注"),
            event("c", "您本次验证码123456"), event("d", package="unknown.app")]
    response = post(rows, ledger_id="travel")
    assert response.status_code == 200, response.text
    assert [r["status"] for r in response.json()["results"]] == ["recorded", "recorded", "ignored", "ignored"]
    assert [r["transaction"]["amount"] for r in response.json()["results"][:2]] == [9.9, 13.2]
    assert [[r["event_id"] for r in batch] for batch in host] == [["a", "b"]]
    assert post(rows, ledger_id="travel").json()["accepted"] == 0
    assert len(host) == 1


def test_import_chunks_raw_lines_csv_records_and_history(api, host):
    client, sessions, _, _ = api
    body = {"items": [f"2026-11-01 晚餐小票 第{i}行" for i in range(51)]}
    body["items"].extend([{"交易日期": "2026-11-01", "实付": "9.90"}, event("from-phone"),
                          event("spam", "登录提醒")])
    response = client.post(IMPORT, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["stats"] == {"recorded": 53, "ignored": 1, "duplicate": 0}
    assert [len(chunk) for chunk in host] == [25, 25, 2]
    assert client.post(IMPORT, json=body).json()["stats"]["duplicate"] == 54
    assert len(host) == 3
    with sessions() as db:
        assert len(db.scalars(select(ReadTxProjection)).all()) == 53


def test_cross_channel_window_direction_and_merchant(api):
    *_, post = api
    rows = [event("w", "成功付款28.50元，商户：小李面馆", WECHAT),
            event("b", "消费28.50元，商户：小李面馆旗舰店", BANK, "2026-12-01T15:15:30+08:00"),
            event("later", "消费28.50元，商户：小李面馆", BANK, "2026-12-01T15:15:31+08:00"),
            event("different", "消费28.50元，商户：书店", BANK),
            event("income", "退款到账28.50元，商户：小李面馆", BANK)]
    statuses = [post([row]).json()["results"][0]["status"] for row in rows]
    assert statuses == ["recorded", "duplicate", "recorded", "recorded", "recorded"]


def test_deferred_order_and_actual_charge_keep_id_and_order_date(api, host):
    _, sessions, _, post = api
    order = event("order", "先用后付，0元下单，订单金额59.90元，商户：青叶茶店", TAOBAO)
    charge = event("charge", "扣款成功59.90元，商户：青叶茶店", BANK, "2026-12-08T10:00:00+08:00")
    original = post([order]).json()["results"][0]["transaction"]
    assert original["tags"] == ["先用后付", "待扣款"] and original["amount"] == 59.9
    updated = post([charge]).json()["results"][0]
    assert updated["status"] == "recorded" and updated["transaction"]["id"] == original["id"]
    assert updated["transaction"]["tags"] == ["先用后付"] and updated["transaction"]["account"] == "我的钱包"
    assert post([charge]).json()["results"][0]["status"] == "duplicate"
    with sessions() as db:
        tx, = db.scalars(select(ReadTxProjection)).all()
        assert tx.account_name == "我的钱包" and tx.tags_csv == "先用后付" and tx.happened_at.day == 1
    assert host == []


def test_concurrent_retries_only_write_once(api):
    _, sessions, _, post = api
    with ThreadPoolExecutor(2) as pool:
        statuses = list(pool.map(lambda _: post([event()]).json()["results"][0]["status"], range(2)))
    assert sorted(statuses) == ["duplicate", "recorded"]
    with sessions() as db:
        assert len(db.scalars(select(ReadTxProjection)).all()) == 1


def test_concurrent_portfolio_batch_replay_returns_one_batch(api):
    client, _, _, _ = api
    trade = {"symbol": "600519", "name": "证券测试", "asset_type": "stock", "side": "buy",
             "price": "10.00", "shares": 100, "traded_at": "2026-12-01T15:15:00+08:00"}
    url = "/api/v1/portfolio/trades?ledger_id=home"
    payload = {"operation_id": "retry-batch", "trades": [trade, trade]}
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: client.post(url, json=payload), range(2)))
    assert responses[0].status_code == responses[1].status_code == 200
    assert responses[0].json() == responses[1].json()
    assert len(client.get(url).json()) == 2


def test_auth_and_ledger_membership_before_parsing(api, host):
    client, sessions, _, post = api
    assert post([event()], ledger_id="foreign").status_code == 404
    with sessions.begin() as db:
        travel = db.scalar(select(Ledger).where(Ledger.external_id == "travel"))
        db.get(LedgerMember, (travel.id, travel.user_id)).role = "viewer"
    assert post([event("forbidden", "午餐账单见备注")], ledger_id="travel").status_code == 404
    client.headers.pop("Authorization")
    assert post([event()]).status_code == 401 and host == []


def test_settlement_prefers_order_number_and_preserves_an_unrelated_order(api):
    *_, post = api
    orders = [event(key, f"先用后付，订单金额36元，订单号：{key}，商户：花店", TAOBAO)
              for key in ("ORDER101", "ORDER102")]
    original = post(orders).json()["results"]
    pay = event("paid", "先用后付已成功扣款36元，订单号：ORDER102，商户：花店", BANK,
                "2026-12-04T15:15:00+08:00")
    updated = post([pay]).json()["results"][0]["transaction"]
    assert updated["id"] == original[1]["transaction"]["id"] and updated["tags"] == ["先用后付"]


def test_failed_model_batch_leaves_no_receipt_or_transaction(api, monkeypatch, caplog):
    _, sessions, _, post = api
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "missing-bill-parser-test-executable")
    response = post([event(), event("ai", "午餐流水")])
    assert response.status_code == 503
    log = next(json.loads(record.message) for record in caplog.records if '"bill_ingest_failed"' in record.message)
    assert log["request_id"] == response.headers["x-request-id"] and log["status"] == 503
    assert log["stack"][-1]["type"] == "FileNotFoundError" and log["stack"][-1]["frames"]
    assert "missing-bill-parser-test-executable" not in json.dumps(log)
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-local-tags")
    assert post([event()]).json()["accepted"] == 1


def test_settlement_maps_alipay_funding_account_to_wallet(api):
    *_, post = api
    pending = event("deferred", "淘宝0元下单，确认收货后扣款36元，商户：花店", TAOBAO)
    post([pending]).raise_for_status()
    pay = event("deducted", "先用后付扣款成功36元，商户：花店，扣款账户：招行", ALIPAY)
    tx = post([pay]).json()["results"][0]["transaction"]
    assert tx["account"] == "我的钱包" and tx["tags"] == ["先用后付"]


def test_broker_transfer_notification_maps_to_securities(api):
    _, sessions, _, post = api
    entry = event("securities", "银证转账：证券账户资金到账120元，付款方式：招商银行", BANK)
    tx = post([entry]).json()["results"][0]["transaction"]
    assert tx["type"] == "transfer"
    with sessions() as db:
        stored = db.get(ReadTxProjection, (db.scalar(select(Ledger.id).where(Ledger.external_id == "home")), tx["id"]))
        assert (stored.from_account_name, stored.to_account_name) == ("我的钱包", "证券账户")


def test_single_ai_bill_and_environment_override(api, host, monkeypatch):
    *_, post = api
    monkeypatch.setenv("BILL_PARSER_MODEL", "test-model")
    monkeypatch.setenv("BILL_PARSER_THINKING", "low")
    response = post([event("single-ai", "午餐账单见备注")])
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["transaction"]["amount"] == 9.9
    assert len(host) == 1


def test_incomplete_model_result_is_retryable_and_does_not_partially_commit(api, host, monkeypatch):
    _, sessions, _, post = api
    mocked_run = subprocess.run

    def incomplete(argv, **kwargs):
        response = mocked_run(argv, **kwargs)
        if argv[1:3] == ["thread", "read"]:
            response.stdout = json.dumps({"status": "completed", "result": {"text": "[]"}})
        return response

    rows = [event(), event("ai", "午餐账单见备注")]
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", incomplete)
        assert post(rows).status_code == 503
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None
    assert post(rows).json()["accepted"] == 2


def test_delayed_cross_channel_notification_backfills_note_without_ai(api, host):
    _, sessions, _, post = api
    cmb = event("cmb-burst", "您尾号1234账户消费11.40元，余额99.00元", BANK, "2026-12-03T09:11:02+08:00")
    wechat = event("wx-burst", "商户：麦当劳\n支付11.40元，余额80.00元", WECHAT, "2026-12-03T09:11:27+08:00")
    r1, r2 = post([cmb]), post([wechat])
    assert r1.status_code == 200 and r2.status_code == 200
    assert not host
    statuses = [r1.json()["results"][0]["status"], r2.json()["results"][0]["status"]]
    assert statuses == ["recorded", "duplicate"]
    with sessions() as db:
        rows = db.scalars(select(ReadTxProjection)).all()
        assert len(rows) == 1
        assert rows[0].note == "麦当劳"


def test_note_falls_back_to_notification_text_when_merchant_empty(api):
    _, sessions, _, post = api
    response = post([event("plain-note", "你已成功付款28.50元", ALIPAY)])
    assert response.status_code == 200, response.text
    with sessions() as db:
        tx = db.scalar(select(ReadTxProjection))
        assert tx is not None and "28.50" in (tx.note or "")
