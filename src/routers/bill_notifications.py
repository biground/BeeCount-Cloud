import asyncio
import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..database import get_db
from ..deps import get_current_user, require_any_scopes
from ..models import Ledger, User
from ..security import SCOPE_APP_WRITE, SCOPE_WEB_WRITE
from ..services.bill_notifications import process
from ..websocket_manager import broadcast_to_ledger
from .write._shared import _broadcast_shared_resource_events

router = APIRouter(dependencies=[Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_WRITE))])
Identifier = Annotated[str, Field(min_length=1, max_length=128)]


class Notification(BaseModel):
    event_id: Identifier
    package_name: str = Field(min_length=1, max_length=255)
    app_name: str = Field(max_length=255)
    title: str = Field(max_length=4096)
    content: str = Field(max_length=32768)
    posted_at: AwareDatetime


class Ingest(BaseModel):
    device_id: Identifier
    ledger_id: Identifier | None = None
    items: list[Notification] = Field(min_length=1, max_length=500)


class BatchImport(BaseModel):
    ledger_id: Identifier | None = None
    items: list[str | dict[str, str | int | float | None]] = Field(min_length=1, max_length=5000)


_COALESCE_LOCK_BY_LOOP: dict[int, tuple[asyncio.Lock, dict[tuple[int, str | None], list[tuple[list[dict], asyncio.Future]]]]] = {}


def _coalesce_window() -> float:
    try:
        return max(0.0, float(os.getenv("BILL_INGEST_COALESCE_SECONDS", "5.0")))
    except ValueError:
        return 5.0


def _loop_state():
    loop = asyncio.get_running_loop()
    key = id(loop)
    state = _COALESCE_LOCK_BY_LOOP.get(key)
    if state is None:
        state = (asyncio.Lock(), {})
        _COALESCE_LOCK_BY_LOOP[key] = state
    return loop, state[0], state[1]


async def _receive(request, db, user, external, items, mode):
    results, lid, external, cursor, now, events = await run_in_threadpool(process, db, user, external, items, mode)
    if cursor:
        if events:
            await _broadcast_shared_resource_events(request=request, db=db, owner_user_id=db.get(Ledger, lid).user_id, events=events)
        await broadcast_to_ledger(db=db, ws_manager=request.app.state.ws_manager, ledger_id=lid, payload={
            "type": "sync_change", "ledgerId": external, "serverCursor": cursor, "serverTimestamp": now.isoformat(),
        })
    return {"accepted": sum(r["status"] == "recorded" for r in results), "results": results}


async def _receive_coalesced(request, db, user, external, rows):
    window = _coalesce_window()
    if window <= 0:
        return await _receive(request, db, user, external, rows, "notifications")
    loop, lock, pending = _loop_state()
    bucket_key = (user.id, external)
    future: asyncio.Future = loop.create_future()
    is_leader = False
    async with lock:
        bucket = pending.get(bucket_key)
        if bucket is None:
            bucket = [(rows, future)]
            pending[bucket_key] = bucket
            is_leader = True
        else:
            bucket.append((rows, future))
    if not is_leader:
        return await future
    try:
        await asyncio.sleep(window)
    except BaseException as exc:
        async with lock:
            entries = pending.pop(bucket_key, bucket)
        for _, waiter in entries[1:]:
            if not waiter.done():
                waiter.set_exception(exc)
        raise
    async with lock:
        entries = pending.pop(bucket_key, bucket)
    merged = [row for req_rows, _ in entries for row in req_rows]
    try:
        combined = await _receive(request, db, user, external, merged, "notifications")
    except BaseException as exc:
        for _, waiter in entries[1:]:
            if not waiter.done():
                waiter.set_exception(exc)
        raise
    all_results = combined["results"]
    offset = 0
    leader_response = None
    for index, (req_rows, waiter) in enumerate(entries):
        part = all_results[offset:offset + len(req_rows)]
        offset += len(req_rows)
        response = {"accepted": sum(r["status"] == "recorded" for r in part), "results": part}
        if index == 0:
            leader_response = response
        elif not waiter.done():
            waiter.set_result(response)
    return leader_response


@router.post("/ingest")
async def ingest(body: Ingest, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = [item.model_dump(mode="json") for item in body.items]
    return await _receive_coalesced(request, db, user, body.ledger_id, rows)


@router.post("/batch-import")
async def batch_import(body: BatchImport, request: Request, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    for item in body.items:
        if isinstance(item, dict) and "package_name" in item and not all(
            isinstance(item.get(key, ""), str) for key in ("package_name", "title", "content", "posted_at")
        ):
            raise HTTPException(422, "Invalid historical notification")
    response = await _receive(request, db, user, body.ledger_id, body.items, "import")
    response["stats"] = {s: sum(r["status"] == s for r in response["results"]) for s in ("recorded", "ignored", "duplicate")}
    return response
