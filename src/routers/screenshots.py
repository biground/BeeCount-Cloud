"""Authenticated screenshot preview and recording."""
import hashlib
import importlib.util
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..database import get_db
from ..deps import get_current_user, require_any_scopes
from ..models import Ledger, User
from ..security import SCOPE_APP_WRITE, SCOPE_WEB_WRITE
from ..services.bill_notifications import known_tags, parser_module, process, target_ledger
from ..services.import_data.cache import get_token_data, save_token_data
from ..services.import_data.schema import ImportData, ImportFieldMapping
from ..websocket_manager import broadcast_to_ledger
from .write._shared import _broadcast_shared_resource_events

router = APIRouter(dependencies=[Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_WRITE))])


@dataclass
class ScreenshotData(ImportData):
    items: list[dict] = field(default_factory=list)
    drafts: list[dict] = field(default_factory=list)


@lru_cache
def screenshot_parser_module():
    root = Path(os.environ.get("BILL_PARSER_WORKSPACE", Path(__file__).resolve().parents[3] / "bill-parser-workspace"))
    path = root / "screenshot_parser.py"
    if not path.is_file():
        raise HTTPException(503, "Screenshot parser workspace unavailable")
    spec = importlib.util.spec_from_file_location("beecount_screenshot_parser", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prepare(db, user, external, payload, offset):
    ledger = target_ledger(db, user.id, external)
    currency, external, tags = ledger.currency, ledger.external_id, known_tags(db, ledger)
    db.rollback()
    parser = parser_module()
    screenshots = screenshot_parser_module()
    try:
        bill = screenshots.parse_screenshot(payload, parser.BillParser(currency, tags), offset)
    except (parser.ParseError, screenshots.ScreenshotResultError) as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    event_id = "screenshot_" + hashlib.sha256(payload).hexdigest()
    order_ref = "订单号：" + bill["order_ref"] if bill["order_ref"] else ""
    item = {"event_id": event_id, "package_name": "screenshot", "posted_at": bill["happened_at"],
            "content": " ".join([bill["merchant"], bill["note"], order_ref, *bill["tags"]])}
    draft = {"event_id": event_id, "status": "parsed", "transaction": bill}
    return external, item, draft


@router.post("/parse")
async def parse(request: Request, file: UploadFile | None = File(default=None),
                ledger_id: str | None = Form(default=None), preview_id: str | None = Form(default=None),
                auto_record: bool = Query(default=True), auto_record_form: bool | None = Form(default=None, alias="auto_record"),
                tz_offset_minutes: int = Form(default=480, ge=-840, le=840),
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if auto_record_form is not None:
        auto_record = auto_record_form
    if preview_id:
        entry = get_token_data(token=preview_id, user_id=user.id)
        if entry is None or not isinstance(entry.data, ScreenshotData):
            raise HTTPException(410, "预览已过期，请重新上传")
        external, items, drafts = entry.target_ledger_id, entry.data.items, entry.data.drafts
        target_ledger(db, user.id, external)
    else:
        if file is None:
            raise HTTPException(422, "请提供截图")
        payload = await file.read(10 * 1024 * 1024 + 1)
        if not payload:
            raise HTTPException(400, "图片为空")
        if len(payload) > 10 * 1024 * 1024:
            raise HTTPException(413, "图片不能超过 10 MB")
        external, item, draft = await run_in_threadpool(_prepare, db, user, ledger_id, payload, tz_offset_minutes)
        items, drafts = [item], [draft]
    if not auto_record:
        data = ScreenshotData(source_format="generic", headers=[], rows=[], suggested_mapping=ImportFieldMapping(),
                              items=items, drafts=drafts)
        token, expires = save_token_data(user_id=user.id, data=data, mapping=data.suggested_mapping,
                                         target_ledger_id=external, dedup_strategy="skip_duplicates")
        return {"preview_id": token, "expires_at": expires, "ledger_id": external, "transaction": drafts[0]["transaction"]}
    results, lid, external, cursor, now, events = await run_in_threadpool(process, db, user, external, items, "screenshot", drafts)
    if cursor:
        if events:
            await _broadcast_shared_resource_events(ws_manager=request.app.state.ws_manager, db=db,
                                                    owner_user_id=db.get(Ledger, lid).user_id, events=events)
        await broadcast_to_ledger(db=db, ws_manager=request.app.state.ws_manager, ledger_id=lid, payload={
            "type": "sync_change", "ledgerId": external, "serverCursor": cursor, "serverTimestamp": now.isoformat(),
        })
    return {"accepted": sum(row["status"] == "recorded" for row in results), "results": results}
