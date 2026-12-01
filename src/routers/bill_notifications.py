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


async def _receive(request, db, user, external, items, mode):
    results, lid, external, cursor, now, events = await run_in_threadpool(process, db, user, external, items, mode)
    if cursor:
        if events:
            await _broadcast_shared_resource_events(request=request, db=db, owner_user_id=db.get(Ledger, lid).user_id, events=events)
        await broadcast_to_ledger(db=db, ws_manager=request.app.state.ws_manager, ledger_id=lid, payload={
            "type": "sync_change", "ledgerId": external, "serverCursor": cursor, "serverTimestamp": now.isoformat(),
        })
    return {"accepted": sum(r["status"] == "recorded" for r in results), "results": results}


@router.post("/ingest")
async def ingest(body: Ingest, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = [item.model_dump(mode="json") for item in body.items]
    return await _receive(request, db, user, body.ledger_id, rows, "notifications")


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
