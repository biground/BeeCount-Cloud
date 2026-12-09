import asyncio
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..concurrency import lock_ledger_for_materialize
from ..database import SessionLocal, get_db
from ..deps import get_current_user, require_any_scopes
from ..models import BillNotificationReceipt as Receipt
from ..models import Ledger, ReadTxProjection, User
from ..security import SCOPE_APP_WRITE, SCOPE_WEB_WRITE
from ..services.bill_notifications import LEASE, defer_receipt, log_ingest_failure, process, receipt_result, target_ledger
from ..time_utils import as_utc
from ..websocket_manager import broadcast_to_ledger
from .write._shared import _broadcast_shared_resource_events

router = APIRouter(dependencies=[Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_WRITE))])
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
BATCH_MAX = 20


class Notification(BaseModel):
    event_id: Identifier
    package_name: str = Field(min_length=1, max_length=255)
    app_name: str = Field(max_length=255)
    title: str = Field(max_length=4096)
    content: str = Field(max_length=32768)
    posted_at: AwareDatetime
    preferred_category_id: str | None = Field(default=None, min_length=1, max_length=255)


class Ingest(BaseModel):
    device_id: Identifier
    ledger_id: Identifier | None = None
    items: list[Notification] = Field(min_length=1, max_length=500)


class BatchImport(BaseModel):
    ledger_id: Identifier | None = None
    items: list[str | dict[str, str | int | float | None]] = Field(min_length=1, max_length=5000)


def _summary(db, lid, tz):
    tx = ReadTxProjection
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    total = db.scalar(select(func.sum(func.coalesce(tx.native_amount, tx.amount))).where(
        tx.ledger_id == lid, tx.tx_type == "expense", tx.exclude_from_stats.is_(False),
        tx.happened_at >= start.astimezone(timezone.utc),
        tx.happened_at < (start + timedelta(days=1)).astimezone(timezone.utc),
    ))
    latest = db.scalar(select(func.max(tx.happened_at)).where(tx.ledger_id == lid))
    return {"today_expense": round(total or 0, 2), "last_recorded_at": as_utc(latest).isoformat() if latest else None}


async def _publish(app, db, output):
    results, lid, external, cursor, now, events = output
    if cursor:
        manager = app.state.ws_manager
        if events:
            await _broadcast_shared_resource_events(ws_manager=manager, db=db, owner_user_id=db.get(Ledger, lid).user_id, events=events)
        await broadcast_to_ledger(db=db, ws_manager=manager, ledger_id=lid, payload={
            "type": "sync_change", "ledgerId": external, "serverCursor": cursor, "serverTimestamp": now.isoformat(),
        })
    return {"accepted": sum(r["status"] == "recorded" for r in results), "results": results}


@router.post("/ingest")
async def ingest(body: Ingest, request: Request, response: Response, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db), x_ingest_async: Annotated[str | None, Header()] = None):
    rows = [item.model_dump(mode="json") for item in body.items]
    accept_async = x_ingest_async == "1"
    loop = asyncio.get_running_loop()
    wake = getattr(request.app.state, "bill_ingest_wake", None)

    def commit():
        output = process(db, user, body.ledger_id, rows, "notifications", accept_async=accept_async)
        queued = accept_async and any(item["status"] == "queued" for item in output[0])
        if queued and wake is not None:
            loop.call_soon_threadsafe(wake.set)
        return output, queued

    try:
        output, queued = await run_in_threadpool(commit)
    except HTTPException as exc:
        if exc.status_code == 503:
            log_ingest_failure(exc, request_id=getattr(request.state, "request_id", None))
        raise
    if queued:
        response.status_code = 202
    summary = await run_in_threadpool(_summary, db, output[1], body.items[-1].posted_at.tzinfo)
    return {**await _publish(request.app, db, output), **summary}


@router.get("/ingest/{event_id}")
def ingest_receipt(event_id: str, ledger_id: str | None = None, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    ledger = target_ledger(db, user.id, ledger_id)
    receipt = db.get(Receipt, (user.id, ledger.id, event_id))
    if receipt is None:
        raise HTTPException(404, "Unknown notification")
    return receipt_result(receipt)


@router.post("/batch-import")
async def batch_import(body: BatchImport, request: Request, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    for item in body.items:
        if isinstance(item, dict) and "package_name" in item and not all(
            isinstance(item.get(key, ""), str) for key in ("package_name", "title", "content", "posted_at")
        ):
            raise HTTPException(422, "Invalid historical notification")
    output = await run_in_threadpool(process, db, user, body.ledger_id, body.items, "import")
    response = await _publish(request.app, db, output)
    response["stats"] = {s: sum(r["status"] == s for r in response["results"]) for s in ("recorded", "ignored", "duplicate")}
    return response


def _claim_next_batch(db):
    now = datetime.now(timezone.utc)
    pending = (Receipt.retry_at.is_not(None), Receipt.queued_payload.is_not(None), Receipt.result_json.is_(None))
    eligible = (*pending, or_(Receipt.attempts == 0, Receipt.retry_at <= now))
    isolated = Receipt.attempts >= 3
    due = func.min(Receipt.retry_at)
    group = db.execute(select(Receipt.user_id, Receipt.ledger_id, isolated).where(*eligible)
                       .group_by(Receipt.user_id, Receipt.ledger_id, isolated)
                       .having(or_(due <= now, func.count() >= BATCH_MAX)).order_by(due).limit(1)).first()
    if group is None:
        next_due = db.scalar(select(due).where(*pending))
        return None, max(0.05, (as_utc(next_due) - now).total_seconds()) if next_due else None
    user_id, ledger_id, isolated_retry = group
    receipts = db.scalars(select(Receipt).where(*eligible, Receipt.user_id == user_id,
                          Receipt.ledger_id == ledger_id, isolated == isolated_retry)
                          .order_by(Receipt.attempts, Receipt.retry_at, Receipt.event_id)
                          .limit(1 if isolated_retry else BATCH_MAX)).all()
    payloads, attempts = [], {}
    for receipt in receipts:
        attempt = receipt.attempts + 1
        claimed = db.execute(update(Receipt).where(
            Receipt.user_id == user_id, Receipt.ledger_id == ledger_id, Receipt.event_id == receipt.event_id,
            Receipt.retry_at == receipt.retry_at, Receipt.attempts == receipt.attempts,
        ).values(attempts=attempt, retry_at=now + LEASE).execution_options(synchronize_session=False)).rowcount
        if claimed:
            payloads.append(receipt.queued_payload)
            attempts[receipt.event_id] = attempt
    db.commit()
    return (user_id, ledger_id, payloads, attempts) if payloads else None, 0


def _execute_batch(db, batch):
    user_id, ledger_id, payloads, attempts = batch
    try:
        user, ledger = db.get(User, user_id), db.get(Ledger, ledger_id)
        if user is None or not user.is_enabled or ledger is None:
            raise HTTPException(403, "Notification access removed")
        return process(db, user, ledger.external_id, payloads, "notifications",
                       queued_ledger_id=ledger_id, claims=attempts)
    except Exception as exc:
        log_ingest_failure(exc)
        db.rollback()
        lock_ledger_for_materialize(db, ledger_id)
        now = datetime.now(timezone.utc)
        terminal = isinstance(exc, HTTPException) and exc.status_code < 500
        for event_id, attempt in attempts.items():
            receipt = db.get(Receipt, (user_id, ledger_id, event_id))
            if receipt and receipt.attempts == attempt and receipt.retry_at is not None:
                defer_receipt(receipt, now, "账单入账失败", terminal=terminal)
        db.commit()
        return None


async def consume_pending(app):
    wake = app.state.bill_ingest_wake
    while not app.state.bill_ingest_stopping:
        wake.clear()
        try:
            with SessionLocal() as db:
                batch, delay = await run_in_threadpool(_claim_next_batch, db)
                if batch:
                    output = await run_in_threadpool(_execute_batch, db, batch)
                    if output:
                        await _publish(app, db, output)
                    continue
        except Exception as exc:
            log_ingest_failure(exc)
            delay = 5
        try:
            await asyncio.wait_for(wake.wait(), timeout=delay)
        except TimeoutError:
            pass
