"""Queue and materialize transaction reanalysis through the normal sync writer."""
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update

from ..concurrency import lock_ledger_for_materialize
from ..ledger_access import WRITABLE_ROLES
from ..models import AttachmentFile, AuditLog, Ledger, ReadTxProjection, SyncChange, User
from ..models import BillReanalyzeJob as Job
from ..routers.write._shared import (
    _assert_can_modify_entity,
    _diff_entity_list,
    _hash_request,
    _load_ledger_for_write,
    _payload_with_actor,
    _projection_row_to_tx_dict,
)
from ..snapshot_mutator import create_transaction, rescale_native_amount, update_transaction
from ..time_utils import as_utc
from .bill_notifications import (
    LEASE,
    MAX_ATTEMPTS,
    known_tags,
    log_ingest_failure,
    parser_module,
    resource_writer,
    retry_delay,
)

DEVICE_ID = "bill-reanalyze"
TEXT_BATCH_MAX = 20
IMAGE_BATCH_MAX = 4
IMAGE_ITEMS_MAX = 5


def target_ledger(db, user_id, external_id):
    return _load_ledger_for_write(db, user_id=user_id, ledger_external_id=external_id, roles=WRITABLE_ROLES)[0]


def _tombstones(ledger_id):
    return select(SyncChange.entity_sync_id).where(
        SyncChange.ledger_id == ledger_id, SyncChange.entity_type == "transaction", SyncChange.action == "delete",
    )


def _attachment_files(db, ledger_id, file_ids):
    return {row.id: row for row in db.scalars(select(AttachmentFile).where(
        AttachmentFile.ledger_id == ledger_id, AttachmentFile.attachment_kind == "transaction",
        AttachmentFile.id.in_(file_ids),
    ))} if file_ids else {}


def _attachment(ref, file):
    return {"cloudFileId": file.id, "fileName": ref.file_name or file.file_name,
            "originalName": ref.original_name, "fileSize": file.size_bytes, "sha256": file.sha256,
            "width": ref.width, "height": ref.height, "sortOrder": ref.sort_order}


def enqueue(db, user, body, *, request_device_id):
    ledger = target_ledger(db, user.id, body.ledger_id)
    lock_ledger_for_materialize(db, ledger.id)
    ledger = target_ledger(db, user.id, body.ledger_id)
    scope = (Job.user_id == user.id, Job.ledger_id == ledger.id)
    request_payload = body.model_dump(mode="json", exclude_unset=True)
    request_payload["device_id"] = request_device_id
    digest = _hash_request("POST", "/transactions/reanalyze-batch", request_payload)
    prior = db.execute(select(Job.batch_id, Job.request_hash).where(*scope, Job.operation_id == body.operation_id)
                       .limit(1)).first()
    if prior:
        if prior.request_hash != digest:
            raise HTTPException(409, "Operation ID already used for a different reanalysis request")
        batch_id = prior.batch_id
        db.rollback()
    else:
        item_ids = {item.item_operation_id for item in body.items}
        tx_ids = {item.tx_id for item in body.items}
        if len(item_ids) != len(body.items) or len(tx_ids) != len(body.items):
            raise HTTPException(422, "Repeated item_operation_id or tx_id")
        if db.scalar(select(Job.id).where(*scope, Job.item_operation_id.in_(item_ids)).limit(1)):
            raise HTTPException(409, "Item operation ID already used")
        current = {tx.sync_id: (tx, device_id) for tx, device_id in db.execute(
            select(ReadTxProjection, SyncChange.updated_by_device_id)
            .outerjoin(SyncChange, SyncChange.change_id == ReadTxProjection.source_change_id)
            .where(ReadTxProjection.ledger_id == ledger.id, ReadTxProjection.sync_id.in_(tx_ids))
        )}
        missing = tx_ids - current.keys()
        if missing and db.scalar(_tombstones(ledger.id).where(SyncChange.entity_sync_id.in_(missing)).limit(1)):
            raise HTTPException(409, "Transaction has been deleted")
        files = _attachment_files(db, ledger.id, {ref.cloud_file_id for item in body.items for ref in item.attachments or []})
        now = datetime.now(timezone.utc)
        due = now + timedelta(seconds=float(os.getenv("BILL_REANALYZE_THROTTLE_SECONDS", "10")))
        batch_id = str(uuid4())
        for item in body.items:
            tx, last_device_id = current.get(item.tx_id, (None, None))
            _assert_can_modify_entity(db=db, ledger=ledger, current_user=user, entity_sync_id=item.tx_id)
            fields = item.edited_fields.model_dump(mode="json", exclude_unset=True)
            for key in ("amount", "happened_at", "type"):
                if fields.get(key) is None:
                    fields.pop(key, None)
            if "type" in fields:
                fields["category_kind"] = fields["tx_type"] = fields.pop("type")
            if tx is None and not {"amount", "happened_at"} <= fields.keys():
                raise HTTPException(404, "Transaction not found")
            if tx is not None:
                if tx.tx_type == "transfer":
                    raise HTTPException(422, "Transfers cannot be reanalyzed")
                # Incremental pull skips a device's own pushes, so its cursor can lag its edits.
                if (item.base_change_id is not None and tx.source_change_id > item.base_change_id
                        and last_device_id != request_device_id):
                    raise HTTPException(409, "Transaction has changed")
            if item.attachments is not None:
                if any(ref.cloud_file_id not in files for ref in item.attachments):
                    raise HTTPException(404, "Attachment not found in ledger")
                fields["attachments"] = [_attachment(ref, files[ref.cloud_file_id])
                                         for ref in sorted(item.attachments, key=lambda ref: ref.sort_order)]
            db.add(Job(batch_id=batch_id, user_id=user.id, ledger_id=ledger.id, operation_id=body.operation_id,
                       item_operation_id=item.item_operation_id, request_hash=digest, tx_id=item.tx_id,
                       payload_json={"edited_fields": fields, "reanalyze_note": item.reanalyze_note,
                                     "tz_offset_minutes": body.tz_offset_minutes,
                                     "source_change_id": tx.source_change_id if tx else None},
                       image_count=min(len(item.attachments or []), IMAGE_BATCH_MAX),
                       status="queued", retry_at=due, created_at=now, updated_at=now))
        # The worker checks its lease under the same ledger lock before applying model output.
        db.execute(update(Job).where(Job.ledger_id == ledger.id, Job.tx_id.in_(tx_ids), Job.retry_at.is_not(None),
                                     Job.batch_id != batch_id)
                   .values(status="superseded", retry_at=None, updated_at=now, result_json={"error": "superseded"}))
        db.commit()
    return {"batch_id": batch_id, "operation_id": body.operation_id, "status": "accepted", "accepted": len(body.items),
            "items": [{"item_operation_id": item.item_operation_id, "tx_id": item.tx_id, "status": "queued"}
                      for item in body.items]}


def claim_batch(db):
    now = datetime.now(timezone.utc)
    pending = Job.retry_at.is_not(None)
    eligible = (pending, or_(Job.attempts == 0, Job.retry_at <= now))
    with_images = Job.image_count > 0
    due = func.min(Job.retry_at)
    group = db.execute(select(Job.user_id, Job.ledger_id, with_images).where(*eligible)
                       .group_by(Job.user_id, Job.ledger_id, with_images)
                       .having(or_(due <= now, and_(with_images.is_(False), func.count() >= TEXT_BATCH_MAX),
                                   and_(with_images, or_(func.sum(Job.image_count) >= IMAGE_BATCH_MAX,
                                                         func.count() >= IMAGE_ITEMS_MAX))))
                       .order_by(due).limit(1)).first()
    if group is None:
        next_due = db.scalar(select(due).where(pending))
        return None, max(0.05, (as_utc(next_due) - now).total_seconds()) if next_due else None
    user_id, ledger_id, image_batch = group
    jobs = db.scalars(select(Job).where(*eligible, Job.user_id == user_id, Job.ledger_id == ledger_id,
                                       with_images == image_batch).order_by(Job.retry_at, Job.created_at, Job.id)
                      .limit(IMAGE_ITEMS_MAX if image_batch else TEXT_BATCH_MAX)).all()
    attempts, images = {}, 0
    for job in jobs:
        if images + job.image_count > IMAGE_BATCH_MAX:
            continue
        attempt = job.attempts + 1
        claimed = db.execute(update(Job).where(Job.id == job.id, Job.retry_at == job.retry_at, Job.attempts == job.attempts)
                             .values(attempts=attempt, retry_at=now + LEASE, updated_at=now, status="processing")
                             .execution_options(synchronize_session=False)).rowcount
        if claimed:
            attempts[job.id] = attempt
            images += job.image_count
    db.commit()
    return (user_id, ledger_id, attempts) if attempts else None, 0


def _active_jobs(db, attempts):
    # Preserve claim order while excluding superseded jobs or claims with expired leases.
    jobs = {job.id: job for job in db.scalars(select(Job).where(Job.id.in_(attempts), Job.status == "processing"))}
    return [jobs[key] for key, attempt in attempts.items() if key in jobs and jobs[key].attempts == attempt]


def _access(db, user_id, ledger_id):
    user, ledger = db.get(User, user_id), db.get(Ledger, ledger_id)
    if user is None or not user.is_enabled or ledger is None or target_ledger(db, user_id, ledger.external_id).id != ledger_id:
        raise HTTPException(403, "Reanalysis access removed")
    return user, ledger


def _current_tx(db, job):
    row = db.get(ReadTxProjection, (job.ledger_id, job.tx_id))
    if row is None:
        deleted = db.scalar(_tombstones(job.ledger_id).where(SyncChange.entity_sync_id == job.tx_id).limit(1))
    else:
        deleted = False
    if deleted or (row.source_change_id if row else None) != job.payload_json["source_change_id"]:
        raise HTTPException(409, "Transaction has changed or been deleted")
    return row


def _base(job, user, ledger, row):
    fields = _payload_with_actor(job.payload_json["edited_fields"], user, ledger=ledger)
    if row is None:
        snapshot, _ = create_transaction({}, fields)
    else:
        current = _projection_row_to_tx_dict(row)
        current.setdefault("createdByUserId", row.user_id)
        snapshot = update_transaction({"items": [current]}, job.tx_id, fields)
    item = snapshot["items"][0]
    item["syncId"] = job.tx_id
    return item


def _cents(value):
    return round(Decimal(str(value)) * 100)


def _split_amounts(base, bills):
    total = _cents(base["amount"])
    amounts = [_cents(bill["amount"]) for bill in bills]
    subtotal = sum(amounts)
    if total < len(amounts):
        raise ValueError("实付金额不足以为每笔拆单分配一分钱")
    if subtotal > total:
        allocated = [max(1, round(Fraction(amount * total, subtotal))) for amount in amounts]
        remaining = total - sum(allocated)
        for index in sorted(range(len(amounts)), key=amounts.__getitem__, reverse=True):
            tail = max(1 - allocated[index], min(amounts[index] - allocated[index], remaining))
            allocated[index] += tail
            remaining -= tail
            if remaining == 0:
                break
        amounts = allocated
    elif subtotal < total:
        amounts.append(total - subtotal)
        bills = [*bills, {"category": "购物消费", "note": "其他/抹零 · 拆单差额", "tags": ["日常购物"]}]

    children, consumed, native_allocated = [], 0, 0
    for amount, bill in zip(amounts, bills, strict=True):
        child = dict(bill, amount=amount / 100)
        if "nativeAmount" in base:
            consumed += amount
            native_total = _cents(base["nativeAmount"])
            native_due = round(rescale_native_amount(total, native_total, consumed))
            child["native_amount"] = (native_due - native_allocated) / 100
            native_allocated = native_due
        children.append(child)
    return children, max(0, subtotal - total)


def _model_fields(db, user, ledger, parser, now, cursors, events, base, bill, *, split):
    kind = base["type"] if split else bill.get("type", base["type"])
    resource = resource_writer(db, ledger, user, parser, cursors, events, now, kind, DEVICE_ID, base.get("currencyCode"))
    fields = {key: bill[key] for key in ("amount", "note", "happened_at", "native_amount") if key in bill}
    if kind != base["type"]:
        fields.update(tx_type=kind, category_name=None, category_id=None, category_kind=None)
    if category := bill.get("subcategory") or bill.get("category"):
        parent = bill.get("category") if bill.get("subcategory") and category != bill.get("category") else None
        fields.update(category_name=category, category_kind=kind, category_id=resource("category", category, parent))
    if "tags" in bill:
        tags = bill["tags"] or []
        fields.update(tags=tags, tag_ids=[sid for name in tags if (sid := resource("tag", name))])
    if not split:
        if account := bill.get("account"):
            if account != base.get("accountName"):
                fields.update(account_name=account, account_id=resource("account", account))
        if currency := bill.get("currency"):
            fields["currency_code"] = currency
    return _payload_with_actor(fields, user, ledger=ledger)


def _write_result(db, job, user, ledger, parser, output, now, cursors, events):
    row = _current_tx(db, job)
    prev = _projection_row_to_tx_dict(row) if row else None
    base = _base(job, user, ledger, row)
    mode = output["mode"]

    def mutate(item, bill):
        fields = _model_fields(db, user, ledger, parser, now, cursors, events, item, bill, split=mode == "split")
        return update_transaction({"items": [item]}, item["syncId"], fields)["items"][0]

    if mode == "update":
        bill = output["transaction"].copy()
        if "tags" in job.payload_json["edited_fields"]:
            bill.setdefault("tags", job.payload_json["edited_fields"]["tags"])
        edited = mutate(base, bill)
        if prev is not None and edited.get("attachments") == []:
            prev.setdefault("attachments", [])
        # Actor stamps and explicit empty fields alone do not change the transaction.
        if prev is None or any(
            prev.get(key) != edited.get(key)
            for key in (prev.keys() | edited.keys()) - {"createdByUserId", "updatedByUserId"}
        ):
            _diff_entity_list(db, ledger, user, DEVICE_ID, now, [prev] if prev else [], [edited], "transaction", cursors)
        return {"mode": mode, "target_tx_id": job.tx_id, "created_tx_ids": [],
                "max_change_id": max(cursors, default=0)}

    bills, discount = _split_amounts(base, output["transactions"])
    children = []
    for bill in bills:
        child = dict(base, syncId=f"tx_{uuid4().hex}")
        child.pop("txIndex", None)
        children.append(mutate(child, {"note": "", **bill}))
    # Upsert children first so attachment GC sees their references when deleting the parent.
    _diff_entity_list(db, ledger, user, DEVICE_ID, now, [prev or base], children, "transaction", cursors)
    result = {"mode": mode, "parent_tx_id": job.tx_id, "parent_amount": base["amount"],
              "created_tx_ids": [tx["syncId"] for tx in children], "max_change_id": max(cursors),
              "conservation_diff_cents": _cents(base["amount"]) - sum(_cents(tx["amount"]) for tx in children),
              "discount_cents": discount}
    db.add(AuditLog(user_id=user.id, ledger_id=ledger.id, action="bill_reanalyze_split", metadata_json=result))
    return result


def _defer(job, now, error, *, terminal=False):
    if terminal or job.attempts >= MAX_ATTEMPTS:
        job.status, job.retry_at, job.result_json = "failed", None, {"error": error}
    else:
        job.status, job.retry_at = "queued", now + retry_delay(job.attempts)


def execute_batch(db, batch):
    user_id, ledger_id, attempts = batch
    inputs, errors, outputs = [], {}, {}
    batch_error = None
    try:
        user, ledger = _access(db, user_id, ledger_id)
        module = parser_module()
        reanalysis = parser_module("reanalyze_parser")
        try:
            parser = module.BillParser(ledger.currency, known_tags(db, ledger))
        except (OSError, ValueError) as exc:
            raise HTTPException(503, "Bill parser configuration unavailable") from exc
        from ..routers.ai.parse_tx_image import _load_ledger_context

        categories, accounts, _ = _load_ledger_context(db, ledger.external_id, user_id)
        context = {"categories": categories, "accounts": accounts, "standard_accounts": parser.mapping["allowed_accounts"]}
        paths = {}
        for job in _active_jobs(db, attempts):
            key = job.item_operation_id
            try:
                base = _base(job, user, ledger, _current_tx(db, job))
                refs = job.payload_json["edited_fields"].get("attachments", [])[:job.image_count]
                files = _attachment_files(db, ledger.id, [ref["cloudFileId"] for ref in refs])
                if any(ref["cloudFileId"] not in files for ref in refs):
                    raise HTTPException(404, "Attachment not found in ledger")
                paths[key] = [Path(files[ref["cloudFileId"]].storage_path) for ref in refs]
                inputs.append({"item_operation_id": key, "transaction": {k: v for k, v in base.items() if k != "attachments"},
                               "reanalyze_note": job.payload_json["reanalyze_note"],
                               "tz_offset_minutes": job.payload_json["tz_offset_minutes"]})
            except HTTPException as exc:
                errors[key] = {"error": exc.detail, "terminal": True}
        db.rollback()  # Release the connection before reading images or waiting for CodexHost.
        work = []
        for item in inputs:
            key = item["item_operation_id"]
            try:
                work.append(dict(item, images=[path.read_bytes() for path in paths[key]]))
            except OSError:
                errors[key] = {"error": "无法读取账单附件", "terminal": True}
        if work:
            try:
                outputs = reanalysis.parse_reanalysis(work, context, parser)
            except (module.ParseError, OSError, ValueError) as exc:
                log_ingest_failure(exc)
    except HTTPException as exc:
        batch_error = {"error": exc.detail, "terminal": exc.status_code < 500}
        db.rollback()

    lock_ledger_for_materialize(db, ledger_id)
    try:
        user, ledger = _access(db, user_id, ledger_id)
    except HTTPException as exc:
        batch_error = {"error": exc.detail, "terminal": True}
    now = datetime.now(timezone.utc)
    cursors, events = [], []
    for job in _active_jobs(db, attempts):
        job.updated_at = now
        output = batch_error or errors.get(job.item_operation_id) or outputs.get(job.item_operation_id)
        if output is None or "error" in output:
            _defer(job, now, **(output or {"error": "账单重分析失败"}))
            continue
        job_cursors, job_events = [], []
        try:
            with db.begin_nested():
                job.result_json = _write_result(db, job, user, ledger, parser, output, now, job_cursors, job_events)
                job.status, job.retry_at = "succeeded", None
        except HTTPException as exc:
            _defer(job, now, exc.detail, terminal=True)
        except ValueError as exc:
            _defer(job, now, str(exc), terminal=True)
        else:
            cursors.extend(job_cursors)
            events.extend(job_events)
    external = ledger.external_id if cursors else None
    db.commit()
    return [], ledger_id, external, max(cursors, default=0), now, events
