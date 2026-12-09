import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..database import SessionLocal, get_db
from ..deps import get_current_user, require_any_scopes
from ..models import BillReanalyzeJob as Job
from ..models import User
from ..schemas import ReanalyzeBatchRequest
from ..security import SCOPE_APP_WRITE, SCOPE_WEB_WRITE
from ..services.bill_notifications import log_ingest_failure
from ..services.bill_reanalyze import claim_batch, enqueue, execute_batch, target_ledger
from .bill_notifications import _publish

router = APIRouter(dependencies=[Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_WRITE))])


@router.post("/reanalyze-batch", status_code=202)
async def reanalyze_batch(
    body: ReanalyzeBatchRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    x_device_id: Annotated[str | None, Header(alias="X-Device-Id", min_length=1, max_length=128)] = None,
):
    device_id = x_device_id or body.device_id
    if device_id is None:
        raise HTTPException(422, "Provide X-Device-Id or device_id")
    result = await run_in_threadpool(enqueue, db, user, body, request_device_id=device_id)
    wake = getattr(request.app.state, "bill_reanalyze_wake", None)
    if wake is not None:
        wake.set()
    return result


@router.get("/reanalyze-jobs")
@router.get("/reanalyze-status")
def reanalyze_status(ledger_id: str, tx_ids: Annotated[list[str] | None, Query()] = None, batch_id: str | None = None,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ids = [tx_id for param in tx_ids or [] for tx_id in param.split(",") if tx_id]
    if len(ids) > 100 or not (ids or batch_id):
        raise HTTPException(422, "Specify batch_id or up to 100 tx_ids")
    ledger = target_ledger(db, user.id, ledger_id)
    query = select(Job).where(Job.user_id == user.id, Job.ledger_id == ledger.id)
    if batch_id:
        query = query.where(Job.batch_id == batch_id)
    if ids:
        query = query.where(Job.tx_id.in_(ids))
    items = {}
    for job in db.scalars(query.order_by(Job.created_at.desc(), Job.id.desc())):
        result = job.result_json or {}
        items.setdefault(job.tx_id, {
            "tx_id": job.tx_id, "batch_id": job.batch_id, "status": job.status,
            "mode": result.get("mode"), "max_change_id": result.get("max_change_id"),
            "created_tx_ids": result.get("created_tx_ids", []), "error": result.get("error"),
        })
    return {"items": list(items.values())}


async def consume_pending(app):
    wake = app.state.bill_reanalyze_wake
    while not app.state.bill_reanalyze_stopping:
        wake.clear()
        try:
            with SessionLocal() as db:
                batch, delay = await run_in_threadpool(claim_batch, db)
                if batch:
                    output = await run_in_threadpool(execute_batch, db, batch)
                    await _publish(app, db, output)
                    continue
        except Exception as exc:
            log_ingest_failure(exc)
            delay = 5
        try:
            await asyncio.wait_for(wake.wait(), timeout=delay)
        except TimeoutError:
            pass
