import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from test_bill_notifications import api as bills_api

from src.main import start_bill_reanalyze, stop_bill_reanalyze
from src.models import AttachmentFile, AuditLog, BillReanalyzeJob, ReadTxProjection, SyncChange
from src.routers import attachments, bill_reanalyze
from src.services.bill_notifications import parser_module

reanalyze_api = bills_api
BATCH = "/api/v1/transactions/reanalyze-batch"
STATUS = "/api/v1/transactions/reanalyze-status"
NOW = "2026-12-09T02:30:00Z"


def push(api, tx_id, amount, *, at=NOW, attachments=None, device_id=None, **fields):
    client, _, auth, _ = api
    payload = dict(syncId=tx_id, type="expense", amount=amount, happenedAt=NOW,
                   categoryName="购物消费", accountName="我的钱包", note="超市", **fields)
    if attachments is not None:
        payload["attachments"] = attachments
    response = client.post("/api/v1/sync/push", json={
        "device_id": device_id or auth["device_id"], "return_results": True, "changes": [{
            "ledger_id": "home", "entity_type": "transaction", "entity_sync_id": tx_id,
            "action": "upsert", "payload": payload, "updated_at": at,
        }],
    })
    assert response.status_code == 200, response.text
    return response.json()["results"][0]


def item(tx, op=None, **fields):
    return dict(tx_id=tx, item_operation_id=op or tx, reanalyze_note="重新分类", **fields)


def submit(api, op, items):
    client, _, auth, _ = api
    return client.post(BATCH, json=dict(ledger_id="home", device_id=auth["device_id"],
                                       operation_id=op, tz_offset_minutes=480, items=items))


def jobs(api, batch_id):
    response = api[0].get(STATUS, params={"ledger_id": "home", "batch_id": batch_id})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def drain(api, monkeypatch):
    client, sessions, _, _ = api
    monkeypatch.setattr(bill_reanalyze, "SessionLocal", sessions)

    async def wait_for_jobs():
        await start_bill_reanalyze()
        try:
            async with asyncio.timeout(5):
                while True:
                    with sessions() as db:
                        statuses = list(db.scalars(select(BillReanalyzeJob.status)))
                    if statuses and all(status not in {"queued", "processing"} for status in statuses):
                        return
                    await asyncio.sleep(0.02)
        finally:
            await stop_bill_reanalyze()

    client.portal.call(wait_for_jobs)


@pytest.fixture
def local_model(monkeypatch):
    batches = []
    session = None
    execute = bill_reanalyze.execute_batch

    def capture_session(db, batch):
        nonlocal session
        session = db
        return execute(db, batch)

    monkeypatch.setattr(bill_reanalyze, "execute_batch", capture_session)

    def stub(reply):
        def delegate(parser, task, count, *, fresh):
            data = json.loads(task.split("\nREANALYZE_JSON\n", 1)[1])
            rows = data["items"]
            assert fresh and count == len(rows)
            assert session is not None and not session.in_transaction()
            for row in rows:
                for path in row["images"]:
                    assert Path(path).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
            batches.append(rows)
            return json.dumps(reply(rows), ensure_ascii=False)

        monkeypatch.setattr(parser_module().BillParser, "_delegate", delegate)
        monkeypatch.setenv("BILL_REANALYZE_THROTTLE_SECONDS", "0.05")
        return batches

    return stub


def upload(api, monkeypatch, tmp_path, index=0):
    monkeypatch.setattr(attachments, "_attachment_root", lambda: tmp_path)
    image = b"\x89PNG\r\n\x1a\n" + str(index).encode()
    response = api[0].post("/api/v1/attachments/upload", data={"ledger_id": "home"},
                           files={"file": (f"receipt-{index}.png", image, "image/png")})
    assert response.status_code == 200, response.text
    result = response.json()
    return dict(cloud_file_id=result["file_id"], file_name=result["file_name"], sha256=result["sha256"], sort_order=index)


@pytest.mark.parametrize("in_header", [False, True], ids=["body", "header"])
def test_reanalyze_accepts_same_device_push_skipped_by_incremental_pull(reanalyze_api, monkeypatch, in_header):
    client, sessions, auth, _ = reanalyze_api
    monkeypatch.setattr("src.deps.SessionLocal", sessions)
    device_id = auth["device_id"]
    assert push(reanalyze_api, "tx_baseline", 10)["status"] == "accepted"
    initial = client.get("/api/v1/sync/pull", params={"since": 0, "device_id": device_id})
    assert initial.status_code == 200
    app_cursor = initial.json()["server_cursor"]
    pushed = push(reanalyze_api, "tx_local", 30)
    assert pushed["status"] == "accepted" and pushed["change_id"] > app_cursor > 0
    incremental = client.get("/api/v1/sync/pull", params={"since": app_cursor, "device_id": device_id})
    assert incremental.status_code == 200
    assert incremental.json()["changes"] == [] and incremental.json()["server_cursor"] == app_cursor

    rows = [item("tx_local", base_change_id=app_cursor, edited_fields={"note": "用户本机修改"})]
    body = dict(ledger_id="home", operation_id="same-device", tz_offset_minutes=480, items=rows)
    if in_header:
        accepted = client.post(BATCH, json=body, headers={"X-Device-Id": device_id})
    else:
        accepted = client.post(BATCH, json=dict(body, device_id=device_id))
    assert accepted.status_code == 202, accepted.text
    replay = submit(reanalyze_api, "same-device", rows)
    assert replay.status_code == 202 and replay.json() == accepted.json()


def test_reanalyze_rejects_a_newer_edit_from_another_device(reanalyze_api):
    client, sessions, _, _ = reanalyze_api
    initial = push(reanalyze_api, "tx_conflict", 30)
    assert initial["status"] == "accepted"
    other = client.post("/api/v1/auth/login", json={
        "email": "bills@example.com", "password": "example-123", "client_type": "app",
        "device_name": "another phone", "platform": "android",
    })
    assert other.status_code == 200
    changed = push(reanalyze_api, "tx_conflict", 31, device_id=other.json()["device_id"],
                   at=(datetime.fromisoformat(NOW) + timedelta(seconds=1)).isoformat())
    assert changed["status"] == "accepted" and changed["change_id"] > initial["change_id"]

    response = submit(reanalyze_api, "other-device", [item("tx_conflict", base_change_id=initial["change_id"])])
    assert response.status_code == 409 and response.json()["detail"] == "Transaction has changed"
    with sessions() as db:
        assert db.scalar(select(BillReanalyzeJob)) is None


def test_unchanged_update_reports_zero_cursor_without_a_sync_change(reanalyze_api, local_model, monkeypatch):
    client, _, auth, _ = reanalyze_api
    pushed = push(reanalyze_api, "tx_unchanged", 30, categoryKind="expense")
    assert pushed["status"] == "accepted"
    calls = local_model(lambda rows: [{
        "item_operation_id": rows[0]["item_operation_id"], "mode": "update", "transaction": {"note": "超市"},
    }])
    accepted = submit(reanalyze_api, "unchanged", [item(
        "tx_unchanged", base_change_id=pushed["change_id"], attachments=[],
        edited_fields={"type": "expense", "amount": 30, "happened_at": NOW, "note": "超市", "tags": []},
    )])
    assert accepted.status_code == 202
    drain(reanalyze_api, monkeypatch)
    result, = jobs(reanalyze_api, accepted.json()["batch_id"])
    assert len(calls) == 1 and (result["status"], result["mode"], result["max_change_id"]) == ("succeeded", "update", 0)
    pull = client.get("/api/v1/sync/pull", params={"since": pushed["change_id"], "device_id": auth["device_id"]})
    assert pull.status_code == 200 and pull.json()["changes"] == []


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_parser_configuration_error_releases_the_job_into_backoff(reanalyze_api, monkeypatch, error):
    def unavailable(*args):
        raise error("parser configuration unavailable")

    monkeypatch.setattr(parser_module(), "BillParser", unavailable)
    monkeypatch.setenv("BILL_REANALYZE_THROTTLE_SECONDS", "0")
    assert push(reanalyze_api, "tx_retry", 30)["status"] == "accepted"
    accepted = submit(reanalyze_api, "retry", [item("tx_retry")])
    assert accepted.status_code == 202
    with reanalyze_api[1]() as db:
        batch, _ = bill_reanalyze.claim_batch(db)
        assert batch is not None
        bill_reanalyze.execute_batch(db, batch)
        job = db.scalar(select(BillReanalyzeJob))
        assert job.status == "queued" and job.attempts == 1
        remaining = job.retry_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
        assert timedelta(0) < remaining <= timedelta(seconds=30)


def test_reanalyze_idempotently_accepts_and_coalesces_five_text_updates(reanalyze_api, local_model, monkeypatch):
    api = reanalyze_api
    def reply(rows):
        assert rows[0]["transaction"]["note"] == "本地编辑"
        return [{"item_operation_id": row["item_operation_id"], "mode": "update", "transaction": {
            "amount": 45.12, "category": "餐饮食品", "note": "午餐 · 牛肉面", "tags": ["外卖"],
        }} for row in reversed(rows)]

    calls = local_model(reply)
    for i in range(4):
        assert push(api, f"tx_{i}", 30)["status"] == "accepted"
    rows = [item(f"tx_{i}", edited_fields={"note": "本地编辑"}) for i in range(4)]
    rows.append(item("tx_4", edited_fields={"note": "本地编辑", "amount": 30, "happened_at": NOW}))
    accepted = submit(api, "first", rows[:2])
    later = submit(api, "second", rows[2:])
    assert accepted.status_code == later.status_code == 202 and not calls
    first_id, second_id = accepted.json()["batch_id"], later.json()["batch_id"]
    replay = submit(api, "first", rows[:2])
    assert replay.status_code == 202 and replay.json() == accepted.json()
    assert submit(api, "first", rows).status_code == 409
    drain(api, monkeypatch)
    assert [len(batch) for batch in calls] == [5]
    assert submit(api, "first", rows[:2]).json() == accepted.json()
    assert all(row["mode"] == "update" and row["status"] == "succeeded" and row["max_change_id"]
               for row in jobs(api, first_id) + jobs(api, second_id))
    with api[1]() as db:
        transactions = list(db.scalars(select(ReadTxProjection)))
        assert {tx.sync_id for tx in transactions} == {f"tx_{i}" for i in range(5)}
        for tx in transactions:
            assert (tx.amount, tx.category_name, tx.note, tx.tags_csv) == (45.12, "餐饮食品", "午餐 · 牛肉面", "餐饮外卖")
            assert tx.category_sync_id and tx.tag_sync_ids_json
            assert db.get(SyncChange, tx.source_change_id).updated_by_device_id == "bill-reanalyze"


@pytest.mark.parametrize(("amounts", "expected", "discount"), [
    ([200, 157, 100], [143.55, 112.68, 71.77], 12900),
    ([120, 88, 119.99], [120, 88, 119.99, 0.01], 0),
])
def test_image_split_conserves_amount_shares_receipt_and_tombstones_parent(
    reanalyze_api, local_model, monkeypatch, tmp_path, amounts, expected, discount,
):
    api = reanalyze_api
    receipt = upload(api, monkeypatch, tmp_path)
    file_id = receipt["cloud_file_id"]
    parent = push(api, "tx_parent", 328, currencyCode="USD", nativeAmount=2316.01, excludeFromBudget=True,
                  attachments=[{"cloudFileId": file_id, "fileName": receipt["file_name"]}])
    assert parent["status"] == "accepted"
    notes = ["洗洁精·抽纸", "饼干", "便当"]
    calls = local_model(lambda rows: [{
        "item_operation_id": rows[0]["item_operation_id"], "mode": "split", "transactions": [
            {"amount": amount, "category": category, "note": note}
            for amount, note, category in zip(amounts, notes, ("日用品", "零食", "正餐"), strict=True)
        ],
    }])
    accepted = submit(api, "split", [item("tx_parent", attachments=[receipt])])
    assert accepted.status_code == 202, accepted.text
    batch = accepted.json()["batch_id"]
    drain(api, monkeypatch)
    result, = jobs(api, batch)
    assert result["status"] == "succeeded" and result["mode"] == "split"
    child_ids = result["created_tx_ids"]
    assert len(calls) == len(calls[0][0]["images"]) == 1
    client, sessions, auth, _ = api
    with sessions() as db:
        transactions = {tx.sync_id: tx for tx in db.scalars(select(ReadTxProjection))}
        assert set(transactions) == set(child_ids)
        children = [transactions[tid] for tid in child_ids]
        assert [tx.amount for tx in children] == expected
        assert sum(Decimal(str(tx.amount)) for tx in children) == Decimal("328.00")
        assert sum(Decimal(str(tx.native_amount)) for tx in children) == Decimal("2316.01")
        assert [tx.note for tx in children] == notes + (["其他/抹零 · 拆单差额"] if discount == 0 else [])
        assert all(tx.exclude_from_budget and tx.account_name == "我的钱包" and tx.currency_code == "USD"
                   for tx in children)
        assert all(json.loads(tx.attachments_json)[0]["cloudFileId"] == file_id for tx in children)
        assert Path(db.get(AttachmentFile, file_id).storage_path).is_file()
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "bill_reanalyze_split"))
        job = db.scalar(select(BillReanalyzeJob).where(BillReanalyzeJob.batch_id == batch))
        assert job.result_json == audit.metadata_json
        assert audit.metadata_json["parent_tx_id"] == "tx_parent" and audit.metadata_json["created_tx_ids"] == child_ids
        assert audit.metadata_json["discount_cents"] == discount
        assert audit.metadata_json["conservation_diff_cents"] == 0

    pull = client.get("/api/v1/sync/pull", params={"device_id": auth["device_id"], "since": parent["change_id"]}).json()["changes"]
    changes = [row for row in pull if row["entity_type"] == "transaction"]
    assert [row["entity_sync_id"] for row in changes] == child_ids + ["tx_parent"]
    assert [row["action"] for row in changes] == ["upsert"] * len(child_ids) + ["delete"]
    assert changes[-1]["change_id"] == result["max_change_id"]
    assert all(row["updated_by_device_id"] == "bill-reanalyze" for row in changes)
    offline = push(api, "tx_parent", 328, at=(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat())
    assert offline["status"] == "conflict" and offline["reason"] == "entity_deleted"


def test_image_batches_use_at_most_four_images_and_keep_every_attachment(reanalyze_api, local_model, monkeypatch, tmp_path):
    api = reanalyze_api
    images = [upload(api, monkeypatch, tmp_path, i) for i in range(5)]
    calls = local_model(lambda rows: [
        {"item_operation_id": row["item_operation_id"], "mode": "update", "transaction": {"note": "小票"}}
        for row in rows
    ])
    for i in range(3):
        assert push(api, f"tx_{i}", 30)["status"] == "accepted"
    response = submit(api, "images", [item("tx_0", attachments=images), item("tx_1", attachments=images[:2]),
                                       item("tx_2", attachments=images[2:4])])
    assert response.status_code == 202
    drain(api, monkeypatch)
    assert sorted([sorted(len(row["images"]) for row in batch) for batch in calls]) == [[2, 2], [4]]
    with api[1]() as db:
        tx = db.scalar(select(ReadTxProjection).where(ReadTxProjection.sync_id == "tx_0"))
        assert [att["cloudFileId"] for att in json.loads(tx.attachments_json)] == [img["cloud_file_id"] for img in images]


def test_new_reanalysis_supersedes_in_flight_result(reanalyze_api, local_model, monkeypatch):
    api = reanalyze_api
    assert push(api, "tx_later", 30)["status"] == "accepted"
    batches = []

    def reply(rows):
        row, = rows
        if row["item_operation_id"] == "old":
            response = submit(api, "new", [item("tx_later", "new", edited_fields={"note": "用户新编辑"})])
            assert response.status_code == 202, response.text
            batches.append(response.json()["batch_id"])
        return [{"item_operation_id": row["item_operation_id"], "mode": "update", "transaction": {
            "note": "AI 旧结果" if row["item_operation_id"] == "old" else "AI 新结果",
        }}]

    calls = local_model(reply)
    accepted = submit(api, "old", [item("tx_later", "old")])
    assert accepted.status_code == 202
    batches.append(accepted.json()["batch_id"])
    drain(api, monkeypatch)
    assert len(calls) == 2
    assert jobs(api, batches[0])[0]["status"] == "superseded"
    latest = api[0].get(STATUS, params={"ledger_id": "home", "tx_ids": "tx_later,missing"}).json()["items"]
    assert len(latest) == 1 and latest[0]["batch_id"] == batches[1] and latest[0]["status"] == "succeeded"
    with api[1]() as db:
        changes = list(db.scalars(select(SyncChange).where(SyncChange.updated_by_device_id == "bill-reanalyze")))
        change, = changes
        assert change.payload_json["note"] == "AI 新结果"
