"""AI file preview and confirmation using the bill notification writer."""
import hashlib
import importlib.util
import json
import os
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from zipfile import BadZipFile

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ...database import get_db
from ...deps import get_current_user, require_any_scopes
from ...models import Ledger, User
from ...security import SCOPE_APP_WRITE, SCOPE_WEB_WRITE
from ...services.bill_notifications import (
    _known_ids,
    known_tags,
    parser_module,
    process,
    target_ledger,
)
from ...services.import_data.cache import get_token_data, save_token_data
from ...services.import_data.schema import ImportData, ImportFieldMapping
from ...websocket_manager import broadcast_to_ledger
from ..write._shared import _broadcast_shared_resource_events

router = APIRouter(dependencies=[Depends(require_any_scopes(SCOPE_APP_WRITE, SCOPE_WEB_WRITE))])


@dataclass
class AiFileData(ImportData):
    items: list[dict] = field(default_factory=list)
    drafts: list[dict] = field(default_factory=list)


@lru_cache
def file_parser_module():
    root = Path(os.environ.get("BILL_PARSER_WORKSPACE", Path(__file__).resolve().parents[4] / "bill-parser-workspace"))
    path = root / "file_parser.py"
    spec = importlib.util.spec_from_file_location("beecount_file_parser", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise HTTPException(503, "AI file parser workspace unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _preview(db, user, ledger_external, filename, payload, offset):
    ledger = target_ledger(db, user.id, ledger_external)
    ledger_id, external, currency, user_id = ledger.id, ledger.external_id, ledger.currency, user.id
    tags = known_tags(db, ledger)
    db.rollback()
    parser = parser_module()
    file_parser = file_parser_module()
    try:
        result = file_parser.parse_file(filename, payload, parser.BillParser(currency, tags, auto_tags=True), offset)
    except (parser.ParseError, file_parser.ModelResultError) as exc:
        raise HTTPException(503, str(exc)) from exc
    except (ValueError, UnicodeError, BadZipFile, OSError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc

    items, drafts = [], []
    occurrences = Counter()
    for row, tx in result.pop("rows"):
        raw = json.dumps({"record": row}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        occurrences[raw] += 1
        if occurrences[raw] > 1:
            raw += f"#{occurrences[raw]}"
        event_id = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        items.append({"event_id": event_id, "source": row})
        drafts.append({"event_id": event_id, "status": "parsed" if tx else "ignored", "transaction": tx})
    known = _known_ids(db, user_id, ledger_id, [draft["event_id"] for draft in drafts], reimport=True)
    seen = set(known)
    unique, duplicates, ignored = [], 0, []
    for item, draft in zip(items, drafts, strict=True):
        if draft["event_id"] in seen:
            duplicates += 1
        else:
            seen.add(draft["event_id"])
            if draft["transaction"] is None:
                ignored.append(item["source"])
            else:
                unique.append(draft["transaction"])
    data = AiFileData(source_format="generic", headers=[], rows=[], suggested_mapping=ImportFieldMapping(),
                      items=items, drafts=drafts)
    token, expires = save_token_data(user_id=user_id, data=data, mapping=data.suggested_mapping,
                                     target_ledger_id=external, dedup_strategy="skip_duplicates")
    totals: dict[str, dict[str, float]] = {}
    for tx in unique:
        if tx["type"] in {"income", "expense"}:
            bucket = totals.setdefault(tx.get("currency") or currency, {"income": 0.0, "expense": 0.0})
            bucket[tx["type"]] = round(bucket[tx["type"]] + tx["amount"], 2)
    single = next(iter(totals.values())) if len(totals) == 1 else None
    return {**result, "preview_id": token, "expires_at": expires, "ledger_id": external,
            "total_rows": len(drafts), "estimated_count": len(unique), "duplicate_count": duplicates,
            "ignored_count": len(ignored), "ignored_rows": ignored[:10], "sample_transactions": unique[:10],
            "totals_by_currency": totals, "income_total": single["income"] if single else (0 if not totals else None),
            "expense_total": single["expense"] if single else (0 if not totals else None)}


@router.post("/ai-file/preview")
async def preview(file: UploadFile = File(...), ledger_id: str | None = Form(default=None),
                  tz_offset_minutes: int = Form(default=0, ge=-840, le=840),
                  user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if Path(file.filename or "").suffix.lower() not in {".csv", ".xlsx"}:
        raise HTTPException(400, "只支持 CSV 或 XLSX 文件")
    payload = await file.read(10 * 1024 * 1024 + 1)
    if not payload:
        raise HTTPException(400, "文件为空")
    if len(payload) > 10 * 1024 * 1024:
        raise HTTPException(413, "文件不能超过 10 MB")
    return await run_in_threadpool(_preview, db, user, ledger_id, file.filename, payload, tz_offset_minutes)


class CommitRequest(BaseModel):
    preview_id: str


@router.post("/ai-file/commit")
async def commit(body: CommitRequest, request: Request, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    entry = get_token_data(token=body.preview_id, user_id=user.id)
    if entry is None or not isinstance(entry.data, AiFileData):
        raise HTTPException(410, "预览已过期，请重新上传")
    results, lid, external, cursor, now, events = await run_in_threadpool(
        process, db, user, entry.target_ledger_id, entry.data.items, "import", entry.data.drafts)
    if cursor:
        if events:
            await _broadcast_shared_resource_events(ws_manager=request.app.state.ws_manager, db=db,
                                                    owner_user_id=db.get(Ledger, lid).user_id, events=events)
        await broadcast_to_ledger(db=db, ws_manager=request.app.state.ws_manager, ledger_id=lid, payload={
            "type": "sync_change", "ledgerId": external, "serverCursor": cursor, "serverTimestamp": now.isoformat(),
        })
    return {"accepted": sum(row["status"] == "recorded" for row in results), "results": results}
