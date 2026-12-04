"""Apply parsed bills through Cloud's existing projection and sync writers."""
import importlib.util
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import or_, select, update

from ..concurrency import lock_ledger_for_materialize
from ..ledger_access import ROLE_OWNER, WRITABLE_ROLES, list_accessible_ledgers
from ..models import (
    BillNotificationReceipt as Receipt,
)
from ..models import (
    ReadTxProjection,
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


@lru_cache
def parser_module():
    root = Path(os.environ.get("BILL_PARSER_WORKSPACE", Path(__file__).resolve().parents[3] / "bill-parser-workspace"))
    spec = importlib.util.spec_from_file_location("beecount_bill_parser", root / "bill_parser.py")
    if spec is None or spec.loader is None or not (root / "bill_parser.py").is_file():
        raise HTTPException(503, "Bill parser workspace unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def target_ledger(db, user_id, external):
    if external is not None:
        return _load_ledger_for_write(db, user_id=user_id, ledger_external_id=external, roles=WRITABLE_ROLES)[0]
    owned = list_accessible_ledgers(db, user_id=user_id, roles={ROLE_OWNER})
    for ledger in sorted(owned, key=lambda row: (row.created_at, row.id)):
        if not _is_ledger_deleted(db, ledger_id=ledger.id):
            return ledger
    raise HTTPException(409, "Create or sync a personal ledger, or specify ledger_id")


def _known_ids(db, user_id, ledger_id, keys):
    return set(db.scalars(select(Receipt.event_id).where(
        Receipt.user_id == user_id, Receipt.ledger_id == ledger_id, Receipt.event_id.in_(keys))))


def known_tags(db, ledger):
    return list(db.scalars(select(UserTagProjection.name).where(
        UserTagProjection.user_id == ledger.user_id, UserTagProjection.name.is_not(None))))


def _match(db, receipt, parser):
    window = timedelta(seconds=parser.rules["dedup_seconds"])
    settlement = timedelta(days=parser.deferred["settlement_days"])
    nearby = Receipt.happened_at.between(receipt.happened_at - window, receipt.happened_at + window)
    open_orders = Receipt.pending.is_(True) & Receipt.happened_at.between(receipt.happened_at - settlement, receipt.happened_at)
    candidates = db.scalars(select(Receipt).where(
        Receipt.user_id == receipt.user_id, Receipt.ledger_id == receipt.ledger_id,
        Receipt.amount_cents == receipt.amount_cents, Receipt.tx_type == receipt.tx_type, or_(nearby, open_orders)))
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


def _write(db, ledger, user, bill, previous, parser, cursors, events, now, row=None):
    def resource(kind, name, parent=None):
        if not name:
            return None
        model, create, key = RESOURCES[kind]
        query = select(model.sync_id).where(model.user_id == ledger.user_id, model.name == name)
        parent_id = None
        if kind == "category":
            query = query.where(UserCategoryProjection.kind == bill["type"])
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
        fields = {"name": name, "kind": bill["type"], "currency": bill.get("currency") or ledger.currency}
        snapshot = {}
        if parent:
            fields.update(parent_sync_id=parent_id, parent_name=parent, level=2)
            snapshot = {"categories": [{"syncId": parent_id, "name": parent, "kind": bill["type"], "level": 1}]}
        snap, sid = create(snapshot, _payload_with_actor(fields, user))
        created = snap[key][-1]
        owner = db.get(User, ledger.user_id) if kind == "tag" else user
        _diff_entity_list(db, ledger, owner, "bill-parser", now, [], [created], kind, cursors)
        if kind == "tag":
            parser.known_tags.append(name)
        events.append({"resource_type": kind, "action": "upsert", "sync_id": sid, "payload": created})
        return sid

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
        note = _build_note(row, bill)
        fields.update(tx_type=bill["type"], amount=bill["amount"], happened_at=bill["happened_at"],
                      note=note, category_name=category, category_kind=bill["type"],
                      category_id=resource("category", category, parent))
        if bill.get("currency"):
            fields["currency_code"] = bill["currency"]
        old = []
        snapshot, sid = create_transaction({}, _payload_with_actor(fields, user, ledger=ledger))
    item = snapshot["items"][0]
    _diff_entity_list(db, ledger, user, "bill-parser", now, old, [item], "transaction", cursors)
    return {"id": sid, "amount": item["amount"], "type": item["type"], "account": item.get("accountName", ""),
            "category": item.get("categoryName", ""), "merchant": bill["merchant"], "tags": tags}


def process(db, user, external, items, mode, preparsed=None):
    module = parser_module()
    ledger = target_ledger(db, user.id, external)
    parser = module.BillParser(ledger.currency, known_tags(db, ledger), auto_tags=True)
    external, ledger_id, user_id = ledger.external_id, ledger.id, user.id
    try:
        rows = module.import_rows(items)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(422, "Invalid historical notification") from exc
    if any(not isinstance(r["event_id"], str) or not 0 < len(r["event_id"]) <= 128 for r in rows):
        raise HTTPException(422, "Invalid event_id")
    keys = [row["event_id"] for row in rows]
    known = _known_ids(db, user_id, ledger_id, keys)
    db.rollback()  # Release the connection before waiting for Neon.
    try:
        parsed = (preparsed if preparsed is not None else
                  parser.parse([row for row in rows if row["event_id"] not in known], mode))
    except module.ParseError as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    drafts: dict[str, dict] = {}
    for draft in parsed:
        if draft["status"] != "duplicate":
            drafts.setdefault(draft["event_id"], draft)
    lock_ledger_for_materialize(db, ledger_id)
    ledger = target_ledger(db, user_id, external)
    parser.known_tags = known_tags(db, ledger)
    known = _known_ids(db, user_id, ledger_id, keys)
    cursors: list[int] = []
    events: list[dict] = []
    now = datetime.now(timezone.utc)
    results = [{"event_id": key, "status": "duplicate"} for key in keys]
    # Process historical notifications in transaction time order, return the Android input order.
    def by_time(index):
        draft = drafts.get(keys[index], {}).get("transaction")
        return module.timestamp(draft["happened_at"]) if draft else now

    for index in sorted(range(len(rows)), key=by_time):
        row, key, result = rows[index], keys[index], results[index]
        if key in known:
            continue
        known.add(key)
        draft = drafts[key]
        bill = draft.get("transaction")
        facts = parser.facts(row, bill) if bill else {}
        receipt = Receipt(user_id=user_id, ledger_id=ledger.id, event_id=key, **facts)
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
                    if existing and rich_note and rich_note != (existing.note or ""):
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
                receipt.tx_id = tx["id"]
        db.add(receipt)
        db.flush()
    db.commit()
    return results, ledger_id, external, max(cursors, default=0), now, events
