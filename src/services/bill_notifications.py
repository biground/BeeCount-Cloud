"""Apply parsed bills through Cloud's existing projection and sync writers."""
import importlib.util
import json
import logging
import os
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from threading import Lock

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update

from ..concurrency import lock_ledger_for_materialize
from ..ledger_access import ROLE_OWNER, WRITABLE_ROLES, list_accessible_ledgers
from ..models import (
    BillNotificationReceipt as Receipt,
)
from ..models import (
    ReadTxProjection,
    SyncChange,
    User,
    UserAccountProjection,
    UserCategoryProjection,
    UserTagProjection,
)
from ..routers.read._shared import _is_ledger_deleted
from ..routers.write._shared import (
    _diff_entity_list,
    _load_ledger_for_write,
    _payload_with_actor,
    _projection_row_to_tx_dict,
)
from ..snapshot_mutator import (
    create_account,
    create_category,
    create_tag,
    create_transaction,
    update_transaction,
)

logger = logging.getLogger(__name__)
_parser_lock = Lock()
_live_tx = and_(ReadTxProjection.ledger_id == Receipt.ledger_id, ReadTxProjection.sync_id == Receipt.tx_id)
LEASE = timedelta(minutes=11)
MAX_ATTEMPTS = 8


def parser_module(name="bill_parser"):
    with _parser_lock:
        return _load_parser(name)


@lru_cache
def _load_parser(name):
    root = Path(os.environ.get("BILL_PARSER_WORKSPACE", Path(__file__).resolve().parents[3] / "bill-parser-workspace"))
    path = root / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"beecount_{name}", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise HTTPException(503, "Bill parser workspace unavailable")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (OSError, ImportError) as exc:
        raise HTTPException(503, "Bill parser workspace unavailable") from exc
    return module


def target_ledger(db, user_id, external):
    if external is not None:
        return _load_ledger_for_write(db, user_id=user_id, ledger_external_id=external, roles=WRITABLE_ROLES)[0]
    owned = list_accessible_ledgers(db, user_id=user_id, roles={ROLE_OWNER})
    for ledger in sorted(owned, key=lambda row: (row.created_at, row.id)):
        if not _is_ledger_deleted(db, ledger_id=ledger.id):
            return ledger
    raise HTTPException(409, "Create or sync a personal ledger, or specify ledger_id")


def _receipts(user_id, ledger_id, keys):
    return select(Receipt).where(Receipt.user_id == user_id, Receipt.ledger_id == ledger_id, Receipt.event_id.in_(keys))


def _known_ids(db, user_id, ledger_id, keys, *, reimport=False):
    query = _receipts(user_id, ledger_id, keys).with_only_columns(Receipt.event_id)
    if reimport:
        query = query.outerjoin(ReadTxProjection, _live_tx).where(or_(Receipt.tx_id.is_(None), ReadTxProjection.sync_id.is_not(None)))
    return set(db.scalars(query))


def known_tags(db, ledger):
    return list(db.scalars(select(UserTagProjection.name).where(
        UserTagProjection.user_id == ledger.user_id, UserTagProjection.name.is_not(None))))


def _match(db, receipt, parser):
    window = timedelta(seconds=parser.rules["dedup_seconds"])
    settlement = timedelta(days=parser.deferred["settlement_days"])
    nearby = Receipt.happened_at.between(receipt.happened_at - window, receipt.happened_at + window)
    open_orders = Receipt.pending.is_(True) & Receipt.happened_at.between(receipt.happened_at - settlement, receipt.happened_at)
    exact = Receipt.order_ref == receipt.order_ref if receipt.order_ref else False
    candidates = db.scalars(select(Receipt).join(ReadTxProjection, _live_tx).where(
        Receipt.user_id == receipt.user_id, Receipt.ledger_id == receipt.ledger_id,
        Receipt.amount_cents == receipt.amount_cents, Receipt.tx_type == receipt.tx_type,
        ReadTxProjection.tx_type == receipt.tx_type,
        func.coalesce(ReadTxProjection.currency_code, parser.ledger_currency) == receipt.currency,
        or_(nearby, open_orders, exact)))
    matched, settle = parser.match(receipt, candidates)
    if not settle:
        return matched, None
    tx = db.get(ReadTxProjection, (receipt.ledger_id, matched.tx_id))
    if (tx and tx.tx_type == receipt.tx_type and round(tx.amount * 100) == receipt.amount_cents
            and parser.pending_tag in (tx.tags_csv or "").split(",")):
        return matched, tx
    return None, None  # The user may have edited or deleted the pending transaction.


RESOURCES: dict[str, tuple[type[UserCategoryProjection | UserAccountProjection | UserTagProjection], Callable, str]] = {
    "category": (UserCategoryProjection, create_category, "categories"),
    "account": (UserAccountProjection, create_account, "accounts"),
    "tag": (UserTagProjection, create_tag, "tags"),
}


def _build_note(row, bill):
    note = " · ".join(dict.fromkeys(
        part.strip() for part in (bill.get("merchant"), bill.get("note")) if isinstance(part, str) and part.strip()
    ))
    if note:
        return note[:200]
    raw = ""
    if isinstance(row, dict):
        if "record" in row:
            rec = row["record"]
            raw = rec if isinstance(rec, str) else " ".join(f"{k}:{v}" for k, v in rec.items() if v)
        else:
            raw = row.get("content") or row.get("title") or ""
    return " ".join(str(raw).split())[:80]


def resource_writer(db, ledger, user, parser, cursors, events, now, tx_type, device_id, currency=None):
    def resource(kind, name, parent=None):
        if not name:
            return None
        model, create, key = RESOURCES[kind]
        query = select(model.sync_id).where(model.user_id == ledger.user_id, model.name == name)
        parent_id = None
        if kind == "category":
            query = query.where(UserCategoryProjection.kind == tx_type)
            if parent:
                parent_id = resource("category", parent)
                query = query.where(UserCategoryProjection.parent_sync_id == parent_id,
                                    UserCategoryProjection.parent_name == parent)
        if kind == "tag":
            # ponytail: scan owner tags per label; add a normalized-key index if dictionaries grow large.
            found = next((tag.sync_id for tag in db.scalars(select(UserTagProjection).where(
                UserTagProjection.user_id == ledger.user_id)) if tag.name and
                parser.tag_key(tag.name) == parser.tag_key(name)), None)
        else:
            found = db.scalar(query.order_by(model.sync_id).limit(1))
        if found or (ledger.user_id != user.id and kind != "tag"):
            return found
        fields = {"name": name, "kind": tx_type, "currency": currency or ledger.currency}
        snapshot = {}
        if parent:
            fields.update(parent_sync_id=parent_id, parent_name=parent, level=2)
            snapshot = {"categories": [{"syncId": parent_id, "name": parent, "kind": tx_type, "level": 1}]}
        snap, sid = create(snapshot, _payload_with_actor(fields, user))
        created = snap[key][-1]
        owner = db.get(User, ledger.user_id) if kind == "tag" else user
        _diff_entity_list(db, ledger, owner, device_id, now, [], [created], kind, cursors)
        if kind == "tag":
            parser.known_tags.append(name)
        events.append({"resource_type": kind, "action": "upsert", "sync_id": sid, "payload": created})
        return sid

    return resource


def _write(db, ledger, user, bill, previous, parser, cursors, events, now, row=None):
    resource = resource_writer(db, ledger, user, parser, cursors, events, now, bill["type"], "bill-parser", bill.get("currency"))
    tags = bill["tags"]
    if previous:
        tags = [t for t in (previous.tags_csv or "").split(",") if t and t != parser.pending_tag]
    tags = parser.normalize_tags(tags)
    account = bill["account"]
    fields = {"tags": tags, "tag_ids": [sid for name in tags if (sid := resource("tag", name))]}
    if account and bill["type"] != "transfer":
        fields.update(account_name=account, account_id=resource("account", account))
    if bill["type"] == "transfer":
        for prefix, name in (("from", bill.get("from_account") or account), ("to", bill.get("to_account"))):
            if name:
                fields.update({f"{prefix}_account_name": name, f"{prefix}_account_id": resource("account", name)})
    if previous:
        old = [_projection_row_to_tx_dict(previous)]
        sid = previous.sync_id
        snapshot = update_transaction({"items": old}, sid, _payload_with_actor(fields, user, ledger=ledger))
    else:
        category = bill.get("subcategory") or bill["category"]
        parent = bill["category"] if bill.get("subcategory") and bill["category"] else None
        preferred = row.get("preferred_category_id") if row else None
        chosen = db.get(UserCategoryProjection, (ledger.user_id, preferred)) if preferred else None
        if chosen and chosen.kind == bill["type"] and chosen.name:
            category, category_id = chosen.name, chosen.sync_id
        else:
            category_id = resource("category", category, parent)
        note = _build_note(row, bill)
        fields.update(tx_type=bill["type"], amount=bill["amount"], happened_at=bill["happened_at"],
                      note=note, category_name=category, category_kind=bill["type"],
                      category_id=category_id)
        if bill.get("currency"):
            fields["currency_code"] = bill["currency"]
        old = []
        snapshot, sid = create_transaction({}, _payload_with_actor(fields, user, ledger=ledger))
    item = snapshot["items"][0]
    _diff_entity_list(db, ledger, user, "bill-parser", now, old, [item], "transaction", cursors)
    result = {"id": sid, "amount": item["amount"], "type": item["type"], "account": item.get("accountName", ""),
              "category": item.get("categoryName", ""), "merchant": bill["merchant"], "tags": tags}
    if not previous and chosen and chosen.kind == bill["type"] and chosen.name:
        result["preferred_category_id"] = chosen.sync_id
    return result


def _memory(db, module, user_id, ledger):
    category = UserCategoryProjection
    tx = ReadTxProjection
    history = db.execute(select(tx.tx_type, func.coalesce(Receipt.merchant, tx.note),
                                func.coalesce(category.parent_name, tx.category_name), tx.sync_id)
                         .select_from(tx)
                         .outerjoin(Receipt, and_(_live_tx, Receipt.user_id == user_id, Receipt.merchant != ""))
                         .outerjoin(category, and_(category.user_id == ledger.user_id, category.sync_id == tx.category_sync_id))
                         .where(tx.ledger_id == ledger.id, tx.category_name.is_not(None),
                                or_(tx.created_by_user_id == user_id,
                                    and_(tx.created_by_user_id.is_(None), tx.user_id == user_id)))
                         .distinct())
    return module.category_memory((kind, merchant, name) for kind, merchant, name, _ in history)


def receipt_result(receipt):
    if receipt.result_json is not None:
        return receipt.result_json.copy()
    return {"event_id": receipt.event_id, "status": "queued" if receipt.queued_payload is not None else "duplicate"}


def retry_delay(attempt):
    return timedelta(seconds=min(3600, 30 * 2 ** (attempt - 1)))


def defer_receipt(receipt, now, reason, *, terminal=False):
    if terminal or receipt.attempts >= MAX_ATTEMPTS:
        receipt.result_json = {"event_id": receipt.event_id, "status": "failed", "reason": reason}
        receipt.queued_payload = receipt.retry_at = None
    else:
        receipt.retry_at = now + retry_delay(receipt.attempts)


def _degraded_bill(module, parser, row):
    text = module.row_text(row)
    amount = module.paid_amount(text, False)
    if amount is None or not 0 < amount < 10**12:
        return None
    income = module.INCOME.search(text) and not module.EXPENSE.search(text)
    return {"type": "income" if income else "expense", "amount": float(amount),
            "category": "补贴理财" if income else "购物消费", "merchant": "", "tags": ["待核对"],
            "happened_at": row["posted_at"], "account": parser.rules["packages"].get(row["package_name"], "")}


def log_ingest_failure(exc, *, request_id=None):
    stack = []
    cause = exc
    while cause is not None:
        error = {"type": type(cause).__name__, "frames": [
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
            for frame in traceback.extract_tb(cause.__traceback__)
        ]}
        if isinstance(upstream_status := getattr(cause, "upstream_status", None), int):
            error["upstream_status"] = upstream_status
        stack.append(error)
        cause = cause.__cause__
    logger.error("%s", json.dumps({"event": "bill_ingest_failed", "request_id": request_id,
                                  "status": getattr(exc, "status_code", 500), "stack": stack}))


def process(db, user, external, items, mode, preparsed=None, *, accept_async=False,
            queued_ledger_id=None, claims=None):
    module = parser_module()
    ledger = target_ledger(db, user.id, external)
    consume = queued_ledger_id is not None
    if consume and ledger.id != queued_ledger_id:
        raise HTTPException(403, "Queued ledger no longer accessible")
    external, ledger_id, user_id = ledger.external_id, ledger.id, user.id
    try:
        rows = module.import_rows(items)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(422, "Invalid historical notification") from exc
    if any(not isinstance(r["event_id"], str) or not 0 < len(r["event_id"]) <= 128 for r in rows):
        raise HTTPException(422, "Invalid event_id")
    keys = [row["event_id"] for row in rows]
    reimport = preparsed is not None and mode == "import"
    known = set() if consume else _known_ids(db, user_id, ledger_id, keys, reimport=reimport)
    category = UserCategoryProjection
    ids = {row["preferred_category_id"] for row in rows if row.get("preferred_category_id")}
    preferences = {(sid, kind): name for sid, kind, name in db.execute(select(category.sync_id, category.kind, category.name)
                   .where(category.user_id == ledger.user_id, category.sync_id.in_(ids)))} if ids else {}
    history = _memory(db, module, user_id, ledger) if mode == "notifications" and any(
        row["event_id"] not in known and module.MERCHANT.search(module.row_text(row)) for row in rows
    ) else None
    try:
        parser = module.BillParser(ledger.currency, known_tags(db, ledger), auto_tags=True,
                                   memory=history, category_preferences=preferences)
    except (OSError, ValueError) as exc:
        raise HTTPException(503, "Bill parser configuration unavailable") from exc
    db.rollback()  # Release the connection before the model waits.
    work = [row for row in rows if row["event_id"] not in known]
    try:
        parsed = preparsed if preparsed is not None else parser.parse(
            work, mode, local_only=accept_async, per_item_isolation=consume)
    except (module.ParseError, ValueError) as exc:
        if not consume:
            raise HTTPException(503 if isinstance(exc, module.ParseError) else 422, str(exc)) from exc
        log_ingest_failure(exc)
        parsed = [{"event_id": row["event_id"], "status": "item_error", "error": "账单解析失败"} for row in work]
    drafts: dict[str, dict] = {}
    for draft in parsed:
        if draft["status"] != "duplicate":
            drafts.setdefault(draft["event_id"], draft)
    lock_ledger_for_materialize(db, ledger_id)
    ledger = target_ledger(db, user_id, external)
    if ledger.id != ledger_id:
        raise HTTPException(409, "Target ledger changed during parsing")
    parser.known_tags = known_tags(db, ledger)
    existing_receipts = {receipt.event_id: receipt for receipt in db.scalars(_receipts(user_id, ledger_id, keys))}
    cursors: list[int] = []
    events: list[dict] = []
    now = datetime.now(timezone.utc)
    throttle = timedelta(seconds=float(os.getenv("BILL_INGEST_THROTTLE_SECONDS", "10"))) if accept_async else timedelta()
    results = [{"event_id": key, "status": "duplicate"} for key in keys]
    # Process historical notifications in transaction time order, return the Android input order.
    def by_time(index):
        draft = drafts.get(keys[index], {}).get("transaction")
        return module.timestamp(draft["happened_at"]) if draft else now

    seen = set()
    for index in sorted(range(len(rows)), key=by_time):
        row, key, result = rows[index], keys[index], results[index]
        if key in seen:
            continue
        seen.add(key)
        receipt = existing_receipts.get(key)
        if consume:
            if (receipt is None or receipt.queued_payload is None or receipt.result_json is not None
                    or receipt.attempts != claims[key]):
                continue
        elif receipt is not None:
            if not (reimport and receipt.tx_id and db.get(ReadTxProjection, (ledger_id, receipt.tx_id)) is None):
                if accept_async:
                    results[index] = receipt_result(receipt)
                continue
        if key not in drafts:
            continue  # A previously acknowledged file row was deleted during preview; a new preview can reimport it.
        draft = drafts[key]
        receipt = receipt or Receipt(user_id=user_id, ledger_id=ledger.id, event_id=key)
        if draft["status"] == "queued":
            receipt.queued_payload = row
            receipt.retry_at = now + throttle
            result["status"] = "queued"
            db.add(receipt)
            continue
        bill = draft.get("transaction")
        if draft["status"] == "item_error":
            if receipt.attempts >= MAX_ATTEMPTS:
                bill = _degraded_bill(module, parser, row)
            if bill is None:
                defer_receipt(receipt, now, draft["error"])
                results[index] = receipt_result(receipt)
                continue
            result["degraded"] = True
        if bill:
            for name, value in parser.facts(row, bill).items():
                setattr(receipt, name, value)
        receipt.tx_id = None
        if bill is None:
            result["status"] = "ignored"
        else:
            matched, previous = _match(db, receipt, parser)
            if matched and not previous:
                receipt.tx_id = matched.tx_id
                receipt.happened_at = matched.happened_at
                if bill.get("merchant") and not matched.merchant:
                    existing = db.get(ReadTxProjection, (ledger.id, matched.tx_id))
                    rich_note = _build_note(row, bill)
                    last_change = db.get(SyncChange, existing.source_change_id) if existing else None
                    if (last_change and last_change.updated_by_device_id == "bill-parser"
                            and rich_note and rich_note != (existing.note or "")):
                        old = [_projection_row_to_tx_dict(existing)]
                        snapshot = update_transaction({"items": old}, existing.sync_id,
                                                      _payload_with_actor({"note": rich_note}, user, ledger=ledger))
                        _diff_entity_list(db, ledger, user, "bill-parser", now, old, [snapshot["items"][0]],
                                          "transaction", cursors)
                        matched.merchant = bill["merchant"]
            else:
                tx = _write(db, ledger, user, bill, previous, parser, cursors, events, now, row=row)
                if previous:
                    db.execute(update(Receipt).where(
                        Receipt.user_id == user_id, Receipt.ledger_id == ledger_id,
                        Receipt.tx_id == tx["id"], Receipt.pending.is_(True)).values(pending=False))
                result.update(status="recorded", transaction=tx)
                if preferred := tx.pop("preferred_category_id", None):
                    result["preferred_category_id"] = preferred
                receipt.tx_id = tx["id"]
        if accept_async or consume:
            receipt.result_json = result
            receipt.queued_payload = None
            receipt.retry_at = None
        db.add(receipt)
        db.flush()
    db.commit()
    return results, ledger_id, external, max(cursors, default=0), now, events
