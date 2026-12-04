import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import State

from src.database import Base, get_db
from src.main import app
from src.models import Ledger, LedgerMember, ReadTxProjection, User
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
    monkeypatch.setenv("BILL_INGEST_COALESCE_SECONDS", "0")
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
        assert kwargs.get("env", os.environ)["CODEXHOST_RUNTIME_TOKEN"] == "only-in-child-env"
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
            event("income", "到账28.50元，商户：小李面馆", BANK)]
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


def test_failed_model_batch_leaves_no_receipt_or_transaction(api, monkeypatch):
    _, sessions, _, post = api
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "missing-bill-parser-test-executable")
    assert post([event(), event("ai", "午餐流水")]).status_code == 503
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
    *_, post = api
    entry = event("securities", "银证转账：证券账户资金到账120元，付款方式：招商银行", BANK)
    tx = post([entry]).json()["results"][0]["transaction"]
    assert tx["account"] == "证券账户"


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


def test_ingest_coalesces_burst_notifications_into_single_ai_call_and_backfills_note(api, host, monkeypatch):
    _, sessions, _, post = api
    monkeypatch.setenv("BILL_INGEST_COALESCE_SECONDS", "0.25")
    cmb = event("cmb-burst", "您尾号1234账户消费11.40元，余额99.00元", BANK, "2026-12-03T09:11:02+08:00")
    wechat = event("wx-burst", "商户：麦当劳\n支付11.40元，余额80.00元", WECHAT, "2026-12-03T09:11:03+08:00")

    with ThreadPoolExecutor(2) as pool:
        f1 = pool.submit(post, [cmb])
        f2 = pool.submit(post, [wechat])
        r1, r2 = f1.result(), f2.result()

    assert r1.status_code == 200 and r2.status_code == 200
    assert len(host) == 1
    assert {row["event_id"] for row in host[0]} == {"cmb-burst", "wx-burst"}
    statuses = [r1.json()["results"][0]["status"], r2.json()["results"][0]["status"]]
    assert sorted(statuses) == ["duplicate", "recorded"]
    with sessions() as db:
        rows = db.scalars(select(ReadTxProjection)).all()
        assert len(rows) == 1
        assert rows[0].note == "面馆"


def test_note_falls_back_to_notification_text_when_merchant_empty(api):
    _, sessions, _, post = api
    response = post([event("plain-note", "你已成功付款28.50元", ALIPAY)])
    assert response.status_code == 200, response.text
    with sessions() as db:
        tx = db.scalar(select(ReadTxProjection))
        assert tx is not None and "28.50" in (tx.note or "")
