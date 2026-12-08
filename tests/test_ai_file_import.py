import io
import json
import subprocess
from pathlib import Path

import pytest
import test_bill_notifications
from openpyxl import Workbook
from sqlalchemy import select

from src.models import Ledger, LedgerMember, ReadTxProjection, UserCategoryProjection

api = test_bill_notifications.api


PREVIEW = "/api/v1/import/ai-file/preview"
COMMIT = "/api/v1/import/ai-file/commit"


@pytest.fixture
def file_host(monkeypatch, tmp_path):
    calls, replies = [], {}
    monkeypatch.setenv("CODEXHOST_CLI_PATH", "mock-file-host")
    monkeypatch.setenv("BILL_PARSER_RECORDS_DIR", str(tmp_path / "records"))
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "mock-file-host":
            return real_run(argv, **kwargs)
        if argv[1:3] == ["delegate", "start"]:
            options = dict(zip(argv[3::2], argv[4::2], strict=True))
            assert (options["--harness"], options["--model"], options["--thinking"]) == (
                "antigravity", "gemini-4-neon", "medium"
            )
            task = Path(options["--task-file"]).read_text(encoding="utf-8")
            thread = f"codex://threads/file-{len(replies)}"
            if "FILE_MAPPING_JSON\n" in task:
                data = json.loads(task.split("FILE_MAPPING_JSON\n", 1)[1])
                calls.append(("mapping", data))
                headers = data["headers"]
                aliases = {
                    "happened_at": ["交易时间", "日期"], "amount": ["金额(元)", "金额"],
                    "type": ["收/支", "类型"], "category": ["一级分类", "分类"],
                    "subcategory": ["二级分类"], "account": ["付款账户", "账户"],
                    "to_account": ["转入账户"], "merchant": ["交易对方", "商户"],
                    "note": ["备注"], "tags": ["标签"], "currency": ["币种"],
                }
                mapping = {key: next((name for name in names if name in headers), None)
                           for key, names in aliases.items()}
                replies[thread] = {"source_format": "测试记账 App", "column_mapping": mapping}
            elif "TAGGING_JSON\n" in task:
                data = json.loads(task.split("TAGGING_JSON\n", 1)[1])
                replies[thread] = [{"id": item["id"], "tags": item["transaction"].get("tags") or ["日常消费"]}
                                   for item in data["transactions"]]
            else:
                data = json.loads(task.split("FILE_ROWS_JSON\n", 1)[1])
                calls.append(("rows", data))
                replies[thread] = [{"row_id": row["row_id"], "transaction": {
                    "type": "income", "amount": "2.00", "happened_at": "2026-11-01T14:00:00+08:00",
                    "category": "退款", "subcategory": "", "account": "支付宝", "to_account": "",
                    "merchant": "书店", "note": "冲正退款", "tags": ["退款"],
                }} for row in data["rows"]]
            result = {"thread": thread}
        elif argv[1:3] == ["thread", "wait"]:
            result = {"status": "completed", "timedOut": False}
        else:
            result = {"status": "completed", "result": {"text": json.dumps(replies[argv[3]], ensure_ascii=False)}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def upload(client, filename, payload, ledger="home"):
    return client.post(PREVIEW, files={"file": (filename, payload)},
                       data={"ledger_id": ledger, "tz_offset_minutes": "480"})


def test_standard_alipay_parses_locally_and_reimports_a_deleted_row(api):
    client, sessions, _, _ = api
    content = ("支付宝交易记录\n交易时间,交易分类,交易对方,商品说明,收/支,金额,交易状态,交易订单号\n"
               "2026-11-01 12:00,餐饮美食,面馆,午饭,支出,18.50,交易成功,ORDER1\n"
               "2026-11-01 13:00,餐饮美食,面馆,午饭,不计收支,0.00,交易关闭,ORDER2\n").encode()
    preview = upload(client, "alipay.csv", content)
    assert preview.status_code == 200 and preview.json()["source_format"] == "支付宝"
    first = preview.json()
    assert (first["estimated_count"], first["ignored_count"], first["expense_total"]) == (1, 1, 18.5)
    assert client.post(COMMIT, json={"preview_id": first["preview_id"]}).json()["accepted"] == 1
    with sessions.begin() as db:
        db.delete(db.scalar(select(ReadTxProjection)))
    replay = upload(client, "alipay.csv", content).json()
    assert replay["estimated_count"] == 1 and replay["duplicate_count"] == 1
    assert client.post(COMMIT, json={"preview_id": replay["preview_id"]}).json()["accepted"] == 1


def test_standard_wechat_sends_only_unknown_row_to_model(api, file_host):
    client, _, _, _ = api
    workbook = Workbook()
    ws = workbook.active
    ws.append(["微信支付账单"])
    ws.append(["交易时间", "交易类型", "收/支", "金额(元)", "支付方式", "当前状态"])
    ws.append(["2026-11-01 12:00", "零钱提现", "/", 50, "银行账户", "提现已到账"])
    ws.append(["2026-11-01 13:00", "新类型", "/", 2, "零钱", "待核对"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    response = upload(client, "wechat.xlsx", buffer.getvalue())
    assert response.status_code == 200
    assert [(kind, len(payload["rows"])) for kind, payload in file_host] == [("rows", 1)]
    transfer, _ = response.json()["sample_transactions"]
    assert (transfer["type"], transfer["from_account"], transfer["to_account"]) == ("transfer", "零钱", "银行账户")


def test_gbk_preview_commit_replay_and_sync(api, file_host):
    client, sessions, auth, _ = api
    csv_text = (
        "某账单导出说明\n收入合计,2.00\n\n"
        "日期,类型,金额,分类,账户,转入账户,商户,备注,标签\n"
        "2026-11-01 12:00,支出,18.50,餐饮,支付宝,,面馆,午饭,工作\n"
        "2026-11-01 12:00,支出,18.50,餐饮,支付宝,,面馆,午饭,工作\n"
        "2026-11-01 13:00,收入,2000,工资,银行卡,,公司,薪水,\n"
        "2026-11-01 13:30,转账,100,,银行卡,支付宝,,转余额,\n"
        "2026-11-01 14:00,冲正,2,退款,支付宝,,书店,冲正退款,退款\n"
    )
    response = upload(client, "bills.csv", csv_text.encode("gbk"))
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["source_format"] == "测试记账 App"
    assert preview["column_mapping"]["happened_at"] == "日期"
    assert preview["estimated_count"] == 5 and preview["duplicate_count"] == 0
    assert preview["income_total"] == 2002 and preview["expense_total"] == 37
    assert [call[0] for call in file_host] == ["mapping", "rows"]
    assert len(file_host[0][1]["rows"]) == 5
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None
    with client.websocket_connect("/ws?token=" + auth["access_token"]) as socket:
        result = client.post(COMMIT, json={"preview_id": preview["preview_id"]})
        assert result.status_code == 200, result.text
        assert result.json()["accepted"] == 5
        frame = socket.receive_json()
        assert frame["type"] == "sync_change" and frame["ledgerId"] == "home"
        changes = client.get("/api/v1/sync/pull", params={"device_id": auth["device_id"]}).json()["changes"]
        assert sum(c["entity_type"] == "transaction" for c in changes) == 5
    with sessions() as db:
        stored = db.scalars(select(ReadTxProjection)).all()
        assert sorted(tx.tx_type for tx in stored) == ["expense", "expense", "income", "income", "transfer"]
        transfer = next(tx for tx in stored if tx.tx_type == "transfer")
        assert (transfer.from_account_name, transfer.to_account_name, transfer.note) == ("银行卡", "支付宝", "转余额")
        expense = next(tx for tx in stored if tx.tx_type == "expense")
        assert "面馆" in expense.note and "午饭" in expense.note and expense.tags_csv == "工作"
        assert expense.happened_at.hour == 4
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).json()["accepted"] == 0
    replay = upload(client, "bills.csv", csv_text.encode("gbk")).json()
    assert replay["estimated_count"] == 0 and replay["duplicate_count"] == 5


def test_xlsx_selects_transaction_sheet_and_preserves_categories(api, file_host):
    client, sessions, _, _ = api
    workbook = Workbook()
    workbook.active.title = "汇总"
    workbook.active.append(["说明", "2026 年账单汇总"])
    sheet = workbook.create_sheet("交易明细")
    sheet.append(["导出说明"])
    sheet.append(["交易时间", "收/支", "金额(元)", "一级分类", "二级分类", "付款账户", "交易对方", "备注", "标签"])
    sheet.append(["2026-10-01 08:30", "支出", 12.8, "餐饮", "早餐", "微信", "包子店", "早餐", "家庭"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    response = upload(client, "records.xlsx", buffer.getvalue())
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["sheet_names"] == ["交易明细"] and preview["estimated_count"] == 1
    assert preview["sample_transactions"][0]["subcategory"] == "早餐"
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).json()["accepted"] == 1
    with sessions() as db:
        tx = db.scalar(select(ReadTxProjection))
        assert tx.category_name == "早餐" and tx.account_name == "微信"
        child = db.scalar(select(UserCategoryProjection).where(UserCategoryProjection.name == "早餐"))
        assert child.parent_name == "餐饮" and child.parent_sync_id


def test_invalid_file_permissions_and_model_failure_are_safe(api, monkeypatch):
    client, sessions, _, _ = api
    assert upload(client, "bills.txt", b"hello").status_code == 400
    assert upload(client, "bills.csv", b"a,b\n1,2", ledger="foreign").status_code == 404
    response = upload(client, "bills.csv", "日期,金额\n2026-11-01,10".encode())
    assert response.status_code == 503
    assert client.post(COMMIT, json={"preview_id": "unknown"}).status_code == 410
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None


def test_multiple_transaction_sheets_preserve_unmapped_columns(api, file_host):
    client, sessions, _, _ = api
    workbook = Workbook()
    workbook.active.title = "一月"
    for sheet in (workbook.active, workbook.create_sheet("二月")):
        sheet.append(["日期", "类型", "金额", "分类", "账户", "订单号"])
        sheet.append(["2026-01-01 09:00", "支出", 10, "餐饮", "现金", sheet.title + "001"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    preview = upload(client, "two.xlsx", buffer.getvalue()).json()
    assert preview["sheet_names"] == ["一月", "二月"] and preview["estimated_count"] == 2
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).json()["accepted"] == 2
    with sessions() as db:
        notes = {tx.note for tx in db.scalars(select(ReadTxProjection))}
        assert any("一月001" in (note or "") for note in notes)
        assert any("二月001" in (note or "") for note in notes)


def test_ambiguous_rows_are_chunked_and_model_errors_do_not_write(api, file_host, monkeypatch):
    client, sessions, _, _ = api
    text = "日期,类型,金额,分类,账户,备注\n" + "".join(
        f"2026-11-01 14:00,冲正,2,退款,支付宝,第{i}笔\n" for i in range(27)
    )
    response = upload(client, "fuzzy.csv", text.encode("utf-8-sig"))
    assert response.status_code == 200, response.text
    assert [len(value["rows"]) for kind, value in file_host if kind == "rows"] == [25, 2]
    assert response.json()["estimated_count"] == 27
    mocked_run = subprocess.run

    def incomplete(argv, **kwargs):
        reply = mocked_run(argv, **kwargs)
        if argv[1:3] == ["thread", "read"]:
            payload = json.loads(reply.stdout)
            if payload["result"]["text"].startswith("["):
                payload["result"]["text"] = "[]"
                reply.stdout = json.dumps(payload)
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", incomplete)
        assert upload(client, "fuzzy.csv", text.encode()).status_code == 503
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None


def test_preview_is_user_scoped_and_commit_rechecks_ledger_permissions(api, file_host):
    client, sessions, _, _ = api
    csv_text = "日期,类型,金额,分类,账户\n2026-01-01,支出,10,餐饮,现金\n"
    preview = upload(client, "bills.csv", csv_text.encode()).json()
    original_token = client.headers["Authorization"]
    other = client.post("/api/v1/auth/register", json={"email": "other@example.com", "password": "example-123",
                        "client_type": "app", "device_name": "phone", "platform": "android"}).json()
    client.headers["Authorization"] = "Bearer " + other["access_token"]
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).status_code == 410
    client.headers["Authorization"] = original_token
    with sessions.begin() as db:
        ledger = db.scalar(select(Ledger).where(Ledger.external_id == "home"))
        db.get(LedgerMember, (ledger.id, ledger.user_id)).role = "viewer"
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).status_code == 404


def test_identical_ambiguous_rows_keep_distinct_preview_drafts_at_commit(api, file_host, monkeypatch):
    client, sessions, _, _ = api
    mocked_run = subprocess.run

    def inconsistent(argv, **kwargs):
        response = mocked_run(argv, **kwargs)
        if argv[1:3] == ["thread", "read"]:
            body = json.loads(response.stdout)
            result = json.loads(body["result"]["text"])
            if isinstance(result, list) and len(result) == 2 and "transaction" in result[0]:
                result[1]["transaction"]["amount"] = 99
                body["result"]["text"] = json.dumps(result)
                response.stdout = json.dumps(body)
        return response

    monkeypatch.setattr(subprocess, "run", inconsistent)
    row = "2026-11-01 14:00,冲正,2,退款,支付宝,书店\n"
    content = "日期,类型,金额,分类,账户,商户\n" + row * 2
    preview = upload(client, "same.csv", content.encode()).json()
    assert [tx["amount"] for tx in preview["sample_transactions"]] == [2, 99]
    assert preview["duplicate_count"] == 0
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).json()["accepted"] == 2
    with sessions() as db:
        assert sorted(db.scalars(select(ReadTxProjection.amount))) == [2, 99]


def test_gb18030_and_explicit_refund_remain_intact(api, file_host):
    client, sessions, _, _ = api
    text = "导出说明\n日期,类型,金额,分类,账户,备注\n2026-11-01,退款,12.50,购物,支付宝,𠀀商品退款\n"
    preview = upload(client, "refund.csv", text.encode("gb18030")).json()
    assert preview["income_total"] == 12.5 and preview["expense_total"] == 0
    assert preview["sample_transactions"][0]["tags"] == ["退款"]
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).json()["accepted"] == 1
    with sessions() as db:
        tx = db.scalar(select(ReadTxProjection))
        assert tx.tx_type == "income" and tx.note == "𠀀商品退款"


def test_transaction_sheet_takes_priority_over_summary_sheet(api, file_host):
    client, _, _, _ = api
    workbook = Workbook()
    workbook.active.title = "收支汇总"
    workbook.active.append(["日期", "收入", "支出"])
    workbook.active.append(["2026-01-01", 5000, 1000])
    sheet = workbook.create_sheet("交易明细")
    sheet.append(["日期", "类型", "金额", "分类", "账户"])
    sheet.append(["2026-01-01", "支出", 10, "餐饮", "现金"])
    data = io.BytesIO()
    workbook.save(data)
    response = upload(client, "with-summary.xlsx", data.getvalue())
    assert response.status_code == 200, response.text
    assert response.json()["sheet_names"] == ["交易明细"]
    assert response.json()["estimated_count"] == 1


def test_currency_column_is_preserved_and_totals_are_separated(api, file_host):
    client, sessions, _, _ = api
    text = ("日期,类型,金额,分类,账户,币种\n"
            "2026-01-01,收入,10,其他,外币账户,USD\n"
            "2026-01-02,支出,8,餐饮,现金,CNY\n")
    response = upload(client, "currency.csv", text.encode())
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["totals_by_currency"] == {"USD": {"income": 10, "expense": 0},
                                              "CNY": {"income": 0, "expense": 8}}
    assert client.post(COMMIT, json={"preview_id": preview["preview_id"]}).json()["accepted"] == 2
    with sessions() as db:
        assert {tx.currency_code for tx in db.scalars(select(ReadTxProjection))} == {"USD", "CNY"}


def test_non_transaction_rows_are_visible_in_preview(api, file_host, monkeypatch):
    client, sessions, _, _ = api
    mocked_run = subprocess.run

    def non_transaction(argv, **kwargs):
        response = mocked_run(argv, **kwargs)
        if argv[1:3] == ["thread", "read"]:
            body = json.loads(response.stdout)
            result = json.loads(body["result"]["text"])
            if isinstance(result, list) and result and "transaction" in result[0]:
                result[0]["transaction"] = None
                body["result"]["text"] = json.dumps(result)
                response.stdout = json.dumps(body)
        return response

    monkeypatch.setattr(subprocess, "run", non_transaction)
    text = "日期,类型,金额,备注\n2026-01-01,待确认,10,并非完成的交易\n"
    preview = upload(client, "skipped.csv", text.encode()).json()
    assert preview["estimated_count"] == 0 and preview["ignored_count"] == 1
    assert preview["ignored_rows"][0]["备注"] == "并非完成的交易"
    with sessions() as db:
        assert db.scalar(select(ReadTxProjection)) is None
