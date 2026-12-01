import io
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import test_bill_notifications
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from src.models import Ledger, LedgerMember, ReadTxProjection, UserTagProjection
from src.routers.screenshots import screenshot_parser_module
from src.services.bill_notifications import parser_module

api = test_bill_notifications.api
URL = "/api/v1/screenshots/parse"


@pytest.fixture
def screenshot_host(api, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-screenshot-host")
    monkeypatch.setenv("BILL_PARSER_RECORDS_DIR", str(tmp_path / "records"))
    state = {"reply": {}, "tasks": [], "images": []}
    replies, thread_images = {}, {}
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "mock-screenshot-host":
            return real_run(argv, **kwargs)
        if argv[1:3] == ["delegate", "start"]:
            options = dict(zip(argv[3::2], argv[4::2], strict=True))
            assert (options["--harness"], options["--model"], options["--thinking"]) == (
                "antigravity", "gemini-4-neon", "medium"
            )
            task = Path(options["--task-file"]).read_text(encoding="utf-8")
            state["tasks"].append(task)
            thread = "codex://threads/" + options["--request-id"]
            if "SCREENSHOT_PATH\n" in task:
                image = Path(task.split("SCREENSHOT_PATH\n", 1)[1].splitlines()[0])
                assert image.is_file()
                state["images"].append(image)
                thread_images[thread] = image
                replies[thread] = state["reply"]
            elif "FILE_MAPPING_JSON\n" in task:
                replies[thread] = {"source_format": "CSV", "column_mapping": {
                    "happened_at": "日期", "amount": "金额", "type": "类型", "merchant": "商户", "note": "备注"}}
            else:
                data = json.loads(task.split("TAGGING_JSON\n", 1)[1])
                replies[thread] = [{"id": item["id"], "tags": state.get("tag_reply") or item["transaction"].get("tags") or ["日常消费"]}
                                   for item in data["transactions"]]
            result = {"thread": thread}
        elif argv[1:3] == ["thread", "wait"]:
            assert argv[3] not in thread_images or thread_images[argv[3]].exists()
            result = {"status": "completed", "timedOut": False}
        else:
            result = {"status": "completed", "result": {"text": json.dumps(replies[argv[3]], ensure_ascii=False)}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

    monkeypatch.setattr(subprocess, "run", run)
    return state


def image_bytes(fmt="PNG", color="white", lines=()):
    buffer = io.BytesIO()
    image = Image.new("RGB", (480, 520), color)
    font_path = Path("C:/Windows/Fonts/msyh.ttc")
    font = ImageFont.truetype(str(font_path), 22) if font_path.exists() else ImageFont.load_default()
    draw = ImageDraw.Draw(image)
    for index, line in enumerate(lines):
        draw.text((24, 35 + index * 55), line, fill="black", font=font)
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def transaction(kind="expense", merchant="小李面馆", tags=None):
    return {"type": kind, "amount": 28.5, "happened_at": "2026-12-01T15:15:00+08:00",
            "merchant": merchant, "account": "支付宝", "category": "餐饮", "subcategory": "",
            "from_account": "", "to_account": "", "note": "", "currency": "CNY",
            "tags": tags or ["餐饮外卖"]}


@pytest.mark.parametrize(("fmt", "kind", "expected_kind", "merchant", "account", "tags", "lines"), [
    pytest.param("PNG", "expense", "expense", "小李面馆", "微信零钱", ["餐饮外卖"],
                 ["微信支付 - 支付成功", "金额 28.50", "商户 小李面馆", "支付方式 微信零钱", "2026-12-01 15:15:00"], id="wechat-expense"),
    pytest.param("JPEG", "income", "income", "公司", "支付宝", ["工资"],
                 ["支付宝 - 收款成功", "收入 28.50", "付款方 公司", "2026-12-01 15:15:00"], id="alipay-income"),
    pytest.param("JPEG", "refund", "income", "书店", "支付宝", ["退款"],
                 ["支付宝 - 退款成功", "退款 28.50", "商户 书店", "2026-12-01 15:15:00"], id="alipay-refund"),
    pytest.param("WEBP", "expense", "expense", "淘宝商家", "", ["先用后付", "待扣款", "网购"],
                 ["淘宝先用后付 - 待扣款", "应付 28.50", "店铺 淘宝商家", "2026-12-01 15:15:00"], id="taobao-pay-later"),
    pytest.param("PNG", "expense", "expense", "银行扣款商户", "招商银行", ["固定订阅"],
                 ["银行交易明细 - 自动扣款", "支出 28.50", "商户 银行扣款商户", "2026-12-01 15:15:00"], id="bank-debit"),
])
def test_screenshot_preview_recognizes_transaction_without_writing(api, screenshot_host, fmt, kind, expected_kind,
                                                                  merchant, account, tags, lines):
    client, sessions, _, _ = api
    screenshot_host["reply"] = transaction(kind, merchant, tags)
    screenshot_host["reply"]["account"] = account
    response = client.post(URL + "?auto_record=false", files={"file": ("bill." + fmt.lower(), image_bytes(fmt, lines=lines))},
                           data={"ledger_id": "home", "tz_offset_minutes": "480"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["preview_id"] and body["transaction"]["type"] == expected_kind
    assert body["transaction"]["amount"] == 28.5
    assert body["transaction"]["merchant"] == merchant and body["transaction"]["tags"] == tags
    assert body["transaction"]["account"] == account
    assert body["transaction"]["happened_at"].startswith("2026-12-01T07:15:00")
    assert not any(path.exists() for path in screenshot_host["images"])
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None


def test_new_tag_is_created_once_and_synced_before_transaction(api, screenshot_host):
    client, sessions, auth, _ = api
    screenshot_host["reply"] = transaction(tags=[" Outdoor "])
    with client.websocket_connect("/ws?token=" + auth["access_token"]) as socket:
        response = client.post(URL, files={"file": ("one.png", image_bytes())}, data={"ledger_id": "home"})
        assert response.status_code == 200, response.text
        assert response.json()["results"][0]["transaction"]["tags"] == ["Outdoor"]
        assert socket.receive_json()["type"] == "sync_change"
        changes = client.get("/api/v1/sync/pull", params={"device_id": auth["device_id"]}).json()["changes"]
        assert [c["entity_type"] for c in changes if c["entity_type"] in ("tag", "transaction")] == ["tag", "transaction"]
    screenshot_host["reply"] = transaction(tags=["out door"])
    response = client.post(URL, files={"file": ("two.png", image_bytes(color="black"))}, data={"ledger_id": "home"})
    assert response.status_code == 200, response.text
    with sessions() as db:
        assert [tag.name for tag in db.scalars(select(UserTagProjection))] == ["Outdoor"]
        txs = db.scalars(select(ReadTxProjection)).all()
        assert len(txs) == 2 and all(tx.tags_csv == "Outdoor" and tx.tag_sync_ids_json for tx in txs)


def test_concurrent_screenshots_create_only_one_tag(api, screenshot_host):
    client, sessions, _, _ = api
    screenshot_host["reply"] = transaction(tags=["家庭聚会"])
    def record(color):
        return client.post(URL, files={"file": ("bill.png", image_bytes(color=color))}, data={"ledger_id": "home"})
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(record, ["white", "gray"]))
    assert [result.status_code for result in results] == [200, 200]
    assert [result.json()["accepted"] for result in results] == [1, 1]
    with sessions() as db:
        tags = db.scalars(select(UserTagProjection)).all()
        txs = db.scalars(select(ReadTxProjection)).all()
        assert len(tags) == 1 and tags[0].name == "家庭聚会" and len(txs) == 2
        assert all(tags[0].sync_id in tx.tag_sync_ids_json for tx in txs)


def test_notification_tagging_receives_existing_tags_and_original_context(api, screenshot_host):
    client, _, _, post = api
    screenshot_host["reply"] = transaction(tags=["可报销"])
    assert client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"}).status_code == 200
    screenshot_host["tag_reply"] = ["报销"]
    response = post([test_bill_notifications.event("work-trip", "成功付款5.20元，商户：车站，可报销的差旅")])
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["transaction"]["tags"] == ["可报销"]
    task = next(task for task in screenshot_host["tasks"] if "TAGGING_JSON\n" in task)
    data = json.loads(task.split("TAGGING_JSON\n", 1)[1])
    assert "可报销" in data["known_tags"]
    assert "可报销的差旅" in data["transactions"][0]["context"]


def test_file_import_tags_every_row_using_existing_tags_and_original_context(api, screenshot_host):
    client, _, _, _ = api
    screenshot_host["reply"] = transaction(tags=["可报销"])
    assert client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"}).status_code == 200
    screenshot_host["tag_reply"] = ["报销"]
    content = "日期,金额,类型,商户,备注\n2026-11-01,19,支出,车站,待报销差旅\n".encode()
    response = client.post("/api/v1/import/ai-file/preview", files={"file": ("bill.csv", content)},
                           data={"ledger_id": "home", "tz_offset_minutes": "480"})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["sample_transactions"][0]["tags"] == ["可报销"]
    task = next(task for task in screenshot_host["tasks"] if "TAGGING_JSON\n" in task)
    data = json.loads(task.split("TAGGING_JSON\n", 1)[1])
    assert "可报销" in data["known_tags"] and "待报销差旅" in data["transactions"][0]["context"]
    assert client.post("/api/v1/import/ai-file/commit", json={"preview_id": preview["preview_id"]}).json()["accepted"] == 1


def test_shared_ledger_editor_creates_tag_in_owner_dictionary_and_broadcasts(api, screenshot_host):
    client, sessions, owner, _ = api
    with sessions() as db:
        ledger = db.scalar(select(Ledger).where(Ledger.external_id == "home"))
        ledger_id, owner_id = ledger.id, ledger.user_id
    editor = client.post("/api/v1/auth/register", json={"email": "editor@example.com", "password": "example-123",
                         "client_type": "app", "device_name": "phone", "platform": "android"}).json()
    from src.models import User
    with sessions.begin() as db:
        editor_id = db.scalar(select(User.id).where(User.email == "editor@example.com"))
        db.add(LedgerMember(ledger_id=ledger_id, user_id=editor_id, role="editor"))
    client.headers["Authorization"] = "Bearer " + editor["access_token"]
    screenshot_host["reply"] = transaction(tags=["团队活动"])
    with client.websocket_connect("/ws?token=" + owner["access_token"]) as owner_socket:
        with client.websocket_connect("/ws?token=" + editor["access_token"]) as editor_socket:
            response = client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"})
            assert response.status_code == 200, response.text
            with pytest.raises(WebSocketDisconnect) as disconnect:
                editor_socket.receive_json()
            assert disconnect.value.code == 1012  # Existing shared-resource reconciliation contract.
            assert owner_socket.receive_json()["type"] == "sync_change"
    with sessions() as db:
        tag = db.scalar(select(UserTagProjection))
        assert tag.user_id == owner_id and tag.name == "团队活动"
        assert db.scalar(select(ReadTxProjection)).tag_sync_ids_json


def test_screenshot_and_notification_share_30_second_dedup(api, screenshot_host):
    client, sessions, _, post = api
    screenshot_host["reply"] = transaction()
    notification = test_bill_notifications.event(content="成功付款28.50元，商户：小李面馆")
    assert post([notification]).json()["accepted"] == 1
    response = client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"})
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == 0 and response.json()["results"][0]["status"] == "duplicate"
    with sessions() as db:
        assert len(db.scalars(select(ReadTxProjection)).all()) == 1


def test_notification_after_screenshot_is_also_deduplicated(api, screenshot_host):
    client, sessions, _, post = api
    screenshot_host["reply"] = transaction()
    assert client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"}).json()["accepted"] == 1
    notification = test_bill_notifications.event(content="成功付款28.50元，商户：小李面馆")
    assert post([notification]).json()["results"][0]["status"] == "duplicate"
    with sessions() as db:
        assert len(db.scalars(select(ReadTxProjection)).all()) == 1


def test_matching_order_number_deduplicates_different_merchant_names(api, screenshot_host):
    client, sessions, _, post = api
    notification = test_bill_notifications.event(content="成功付款28.50元，商户：财付通，订单号：A123456")
    assert post([notification]).json()["accepted"] == 1
    screenshot_host["reply"] = {**transaction(merchant="小李面馆"), "order_ref": "A123456"}
    response = client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"})
    assert response.status_code == 200 and response.json()["results"][0]["status"] == "duplicate"
    with sessions() as db:
        assert len(db.scalars(select(ReadTxProjection)).all()) == 1


def test_distinct_order_numbers_do_not_collapse_same_amount_and_merchant(api, screenshot_host):
    client, sessions, _, post = api
    notification = test_bill_notifications.event(content="成功付款28.50元，商户：小李面馆，订单号：A123456")
    assert post([notification]).json()["accepted"] == 1
    screenshot_host["reply"] = {**transaction(), "order_ref": "B123456"}
    response = client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"})
    assert response.status_code == 200 and response.json()["accepted"] == 1
    with sessions() as db:
        assert len(db.scalars(select(ReadTxProjection)).all()) == 2


def test_parser_accepts_a_file_path_and_bytes(api, screenshot_host, tmp_path):
    screenshot_host["reply"] = transaction()
    path = tmp_path / "input.webp"
    path.write_bytes(image_bytes("WEBP"))
    parser = parser_module().BillParser()
    assert screenshot_parser_module().parse_screenshot(path, parser)["merchant"] == "小李面馆"
    assert screenshot_parser_module().parse_screenshot(path.read_bytes(), parser)["merchant"] == "小李面馆"
    assert path.exists() and not any(image.exists() for image in screenshot_host["images"])


def test_screenshot_rejects_unauthorized_or_invalid_input_before_model(api, screenshot_host):
    client, _, _, _ = api
    assert client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "foreign"}).status_code == 404
    assert client.post(URL, files={"file": ("bill.png", b"not an image")}, data={"ledger_id": "home"}).status_code == 400
    assert screenshot_host["tasks"] == []
    client.headers.pop("Authorization")
    assert client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"}).status_code == 401


def test_malformed_image_model_reply_is_retryable_and_does_not_write(api, screenshot_host):
    client, sessions, _, _ = api
    screenshot_host["reply"] = ["not a transaction"]
    response = client.post(URL, files={"file": ("bill.png", image_bytes())}, data={"ledger_id": "home"})
    assert response.status_code == 503
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None


def test_screenshot_transfer_preserves_both_accounts(api, screenshot_host):
    client, sessions, _, _ = api
    screenshot_host["reply"] = {**transaction("transfer", "", ["账户互转"]),
                                "account": "", "from_account": "银行卡", "to_account": "支付宝"}
    response = client.post(URL, files={"file": ("transfer.png", image_bytes())}, data={"ledger_id": "home"})
    assert response.status_code == 200 and response.json()["accepted"] == 1
    with sessions() as db:
        tx = db.scalar(select(ReadTxProjection))
        assert tx.tx_type == "transfer" and tx.from_account_name == "银行卡" and tx.to_account_name == "支付宝"


def test_preview_confirmation_rechecks_permissions_and_reuses_draft(api, screenshot_host):
    client, sessions, _, _ = api
    screenshot_host["reply"] = transaction()
    preview = client.post(URL + "?auto_record=false", files={"file": ("bill.png", image_bytes())},
                          data={"ledger_id": "home"}).json()
    calls = len(screenshot_host["tasks"])
    with sessions.begin() as db:
        ledger = db.scalar(select(Ledger).where(Ledger.external_id == "home"))
        db.get(LedgerMember, (ledger.id, ledger.user_id)).role = "viewer"
    assert client.post(URL, data={"preview_id": preview["preview_id"]}).status_code == 404
    with sessions.begin() as db:
        ledger = db.scalar(select(Ledger).where(Ledger.external_id == "home"))
        db.get(LedgerMember, (ledger.id, ledger.user_id)).role = "owner"
    result = client.post(URL, data={"preview_id": preview["preview_id"]})
    assert result.status_code == 200 and result.json()["accepted"] == 1
    assert len(screenshot_host["tasks"]) == calls
    assert client.post(URL, data={"preview_id": preview["preview_id"]}).json()["accepted"] == 0
