"""Capture-by-import tools (PRD section 9.2): `import_statement` (CSV) and
`parse_receipt` (vision).

`import_statement` is read-only: it previews a de-duplicated statement import and
points the user at the Import screen, where the write actually happens after review
(S5, FR-04). `parse_receipt` sends the image to the vision model and returns
categorised drafts with per-field confidence; like every capture path, nothing is
written until the user confirms each draft through `record_transaction`.

The vision call lives here (the tool layer) rather than in `app/engines`, because
engines never call a model (invariant I1). The CSV parsing it previews is the
model-free work of `app.engines.ingest`.
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from pydantic import Field
from sqlalchemy import select

from app import clock
from app.agent.schemas import Envelope, ToolArgs, ToolContext, money_str
from app.agent.tools.registry import tool
from app.config import get_settings
from app.data.models import ImportBatch
from app.engines import categorise as categorise_engine
from app.engines import ingest as ingest_engine
from app.engines.money import money
from app.llm import client as llm

log = logging.getLogger(__name__)
settings = get_settings()

_RECEIPT_DIR = Path(settings.data_dir).resolve() / "receipts"
_CONTENT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".webp": "image/webp", ".gif": "image/gif"}
_MAX_IMAGE_BYTES = 6 * 1024 * 1024


# ── shared helpers ────────────────────────────────────────────────────────
def _today() -> date:
    return clock.today()


def _safe_amount(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return money(Decimal(str(value).replace(",", "").strip()))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _safe_date(value: Any) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def resolve_receipt_path(image_ref: str) -> Optional[Path]:
    """Resolve an uploaded receipt by file name inside the receipts store. Only the
    base name is used, so a reference can never escape the store directory."""
    name = Path(image_ref).name
    if not name:
        return None
    path = _RECEIPT_DIR / name
    return path if path.is_file() else None


def image_data_url(path: Path) -> Optional[str]:
    ctype = _CONTENT_TYPES.get(path.suffix.lower())
    if ctype is None:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data or len(data) > _MAX_IMAGE_BYTES:
        return None
    return f"data:{ctype};base64,{base64.b64encode(data).decode()}"


def extract_receipt(scoped: Any, image_path: Path, *, aggregate: bool = False,
                    today: Optional[date] = None) -> dict[str, Any]:
    """Vision-extract a receipt into categorised drafts. Shared by the
    `parse_receipt` tool and the Import screen's receipt upload.

    Returns a dict with keys: ok, not_a_receipt, error, merchant, occurred_on,
    currency, item_count, drafts. Every amount comes from the model's read of the
    image and is re-validated here; categories come from the same deterministic
    categoriser the rest of capture uses.
    """
    today = today or _today()
    out: dict[str, Any] = {
        "ok": False, "not_a_receipt": False, "error": None, "merchant": None,
        "occurred_on": None, "currency": "HKD", "item_count": 0, "drafts": [],
    }
    if not llm.is_available():
        out["error"] = "no vision-capable model is configured"
        return out
    data_url = image_data_url(image_path)
    if data_url is None:
        out["error"] = "unsupported or oversized image (use PNG/JPEG/WEBP/GIF up to 6 MB)"
        return out

    prompt = (
        "Extract the purchases from this receipt or transaction screenshot. Today is "
        f"{today.isoformat()}. Respond with JSON only, using exactly these keys: "
        "merchant (short name or null), occurred_on (YYYY-MM-DD or null), currency "
        "(HKD, CNY or USD, or null), items (an array of {description, amount} where "
        "amount is a positive number), total (a number or null). Preserve any non-Latin "
        "text verbatim. Never invent an amount. If this is not a receipt or a "
        'transaction screenshot, respond exactly {"not_a_receipt": true}.'
    )
    messages = [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": data_url}},
    ]}]
    try:
        result = llm.complete(messages=messages, tier="parse", temperature=0.0,
                              max_tokens=900, timeout=45.0)
    except Exception as exc:  # noqa: BLE001 - degradation is the designed behaviour
        log.info("receipt vision parse failed: %s", exc)
        out["error"] = "the receipt could not be read by the vision model"
        return out

    raw = (result.content or "").strip()
    if "{" not in raw or "}" not in raw:
        out["error"] = "the vision model did not return a readable result"
        return out
    try:
        payload = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    except ValueError:
        out["error"] = "the vision model returned malformed JSON"
        return out
    if payload.get("not_a_receipt"):
        out["not_a_receipt"] = True
        return out

    merchant = str(payload["merchant"])[:120] if payload.get("merchant") else None
    currency = payload.get("currency") if payload.get("currency") in {"HKD", "CNY", "USD"} else "HKD"
    occurred_on = _safe_date(payload.get("occurred_on")) or today
    date_from_receipt = payload.get("occurred_on") is not None

    items: list[tuple[str, Decimal]] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        amount = _safe_amount(item.get("amount"))
        if amount is None or amount <= 0:
            continue
        description = str(item.get("description") or merchant or "Receipt item")[:200]
        items.append((description, amount))
    if not items:
        total = _safe_amount(payload.get("total"))
        if total is not None and total > 0:
            items.append((str(merchant or "Receipt")[:200], total))
    if not items:
        out["error"] = "no line item with a usable amount could be read"
        return out

    rules = scoped.category_rules.all()
    categories = scoped.categories.all()

    def _draft(description: str, amount: Decimal) -> dict[str, Any]:
        draft: dict[str, Any] = {
            "direction": "expense", "amount": money_str(amount), "currency": currency,
            "occurred_on": occurred_on.isoformat(),
            "merchant": (merchant or description)[:120],
            "merchant_raw": (merchant or description)[:200],
            "note": description[:500], "source": "receipt",
        }
        cat = categorise_engine.categorise(
            merchant_raw=draft["merchant_raw"], note=draft["note"], rules=rules,
            categories=categories, direction="expense", classifier=None,
        )
        draft["category_id"] = cat.category_id
        draft["category_name"] = cat.category_name
        draft["auto_confidence"] = str(cat.confidence)
        draft["provisional"] = cat.provisional
        return {
            "draft": draft,
            "field_confidence": {
                "amount": 0.85, "date": 0.9 if date_from_receipt else 0.5,
                "merchant": 0.75 if merchant else 0.5, "direction": 0.95,
            },
        }

    if aggregate:
        total = money(sum((amount for _, amount in items), Decimal("0")))
        label = f"Receipt ({len(items)} item(s))"
        drafts = [_draft(label, total)] if total > 0 else []
    else:
        drafts = [_draft(description, money(amount)) for description, amount in items]

    out.update({
        "ok": bool(drafts), "merchant": merchant, "occurred_on": occurred_on.isoformat(),
        "currency": currency, "item_count": len(drafts), "drafts": drafts,
    })
    return out


def _resolve_batch(scoped: Any, file_ref: Optional[str]) -> Optional[ImportBatch]:
    base = select(ImportBatch).where(ImportBatch.user_id == scoped.user_id)
    if file_ref and file_ref.strip():
        ref = file_ref.strip()
        if ref.isdigit():
            return scoped.db.scalars(base.where(ImportBatch.id == int(ref))).first()
        needle = Path(ref).name.lower()
        for batch in scoped.db.scalars(base.order_by(ImportBatch.created_at.desc())).all():
            if (batch.file_name.lower() == ref.lower()
                    or Path(batch.file_path).name.lower() == needle
                    or batch.file_name.lower().endswith(needle)):
                return batch
        return None
    recent = scoped.db.scalars(
        base.where(ImportBatch.status == "uploaded").order_by(ImportBatch.created_at.desc())
    ).first()
    return recent or scoped.db.scalars(base.order_by(ImportBatch.created_at.desc())).first()


# ── import_statement ──────────────────────────────────────────────────────
class ImportStatementArgs(ToolArgs):
    file_ref: Optional[str] = Field(
        default=None, max_length=200,
        description="An uploaded statement's file name or import batch id. Defaults "
                    "to your most recent not-yet-imported upload.",
    )
    source: Optional[str] = Field(
        default=None, max_length=40,
        description="Optional adapter hint; the format is auto-detected when omitted.",
    )


@tool(
    "import_statement",
    "Preview a CSV statement import: detect and map its columns, de-duplicate every "
    "row against the ledger, and report rows read / new / duplicate / unreadable "
    "(US-1.3, FR-04). Read-only -- it never writes. Rows enter the ledger only after "
    "the user reviews and confirms them on the Import screen, so summarise the counts "
    "and give the review link; never claim the rows are already saved.",
    args=ImportStatementArgs, kind="compute",
)
def import_statement(ctx: ToolContext, args: ImportStatementArgs) -> Envelope:
    scoped = ctx.scoped
    batch = _resolve_batch(scoped, args.file_ref)
    if batch is None:
        return Envelope.insufficient(
            "No uploaded statement was found. Upload a CSV on the Import screen "
            "(/import) first, then call import_statement again."
        )
    if batch.status == "imported":
        return Envelope.ok(
            {"file_name": batch.file_name, "status": "imported", "rows_read": batch.row_count,
             "inserted": batch.inserted_count, "skipped_duplicate": batch.skipped_duplicate_count,
             "review_link": f"/import/{batch.id}",
             "note": "This file was already imported; re-importing it would skip every "
                     "row as a duplicate."},
            already_imported=True,
        )
    try:
        text = Path(batch.file_path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return Envelope.failed(f"The stored file could not be read: {exc}")

    preview = ingest_engine.build_preview(batch.file_name, text, scoped)
    sample = []
    for row in preview.rows[:10]:
        if row.error is not None:
            sample.append({"line": row.line_no, "status": "failed", "reason": row.error})
        elif row.draft is not None:
            sample.append({
                "line": row.line_no,
                "status": "duplicate" if row.is_duplicate else "new",
                "date": row.draft.occurred_on.isoformat() if row.draft.occurred_on else None,
                "description": row.draft.merchant,
                "amount": money_str(row.draft.amount),
                "direction": row.draft.direction.value,
            })
    return Envelope.ok(
        {"file_name": batch.file_name, "adapter": preview.adapter, "status": batch.status,
         "mapping": preview.mapping, "rows_read": preview.read, "new": preview.new,
         "duplicate": preview.duplicate, "failed": preview.failed,
         "sample_rows": sample, "review_link": f"/import/{batch.id}"},
        presentation_hint=(
            "Report the counts (new / duplicate / unreadable) and the review link. The "
            "user confirms the import on that screen; it is not written yet."
        ),
    )


# ── parse_receipt ─────────────────────────────────────────────────────────
class ParseReceiptArgs(ToolArgs):
    image_ref: str = Field(
        min_length=1, max_length=200,
        description="File name of a receipt or screenshot uploaded to the receipts store.",
    )
    aggregate: bool = Field(
        default=False,
        description="False: one draft per line item. True: a single combined draft "
                    "(US-1.2 AC1).",
    )


@tool(
    "parse_receipt",
    "Extract transactions from a receipt or transaction screenshot with the vision "
    "model, returning one draft per line item (or one aggregated draft) with "
    "per-field confidence (US-1.2). Non-Latin merchant text is preserved verbatim in "
    "merchant_raw (AC4). Drafts are never written here: show them and, once the user "
    "confirms, call record_transaction for each.",
    args=ParseReceiptArgs, kind="parse", model_tier="parse",
)
def parse_receipt(ctx: ToolContext, args: ParseReceiptArgs) -> Envelope:
    path = resolve_receipt_path(args.image_ref)
    if path is None:
        return Envelope.insufficient(
            f"No receipt image named '{Path(args.image_ref).name}' was found in the "
            "receipts store. Upload it on the Import screen first."
        )
    result = extract_receipt(ctx.scoped, path, aggregate=args.aggregate)
    if result.get("not_a_receipt"):
        return Envelope.out_of_scope(
            "That image does not look like a receipt or a transaction screenshot."
        )
    if not result.get("ok"):
        detail = result.get("error") or "the receipt could not be read"
        if "model" in detail:
            return Envelope.failed(
                f"Receipt parsing is unavailable: {detail}. Enter the transaction by "
                "hand or with a quick-capture sentence instead."
            )
        return Envelope.insufficient(f"Receipt parsing found nothing usable: {detail}.")

    return Envelope.ok(
        {"merchant": result["merchant"], "occurred_on": result["occurred_on"],
         "currency": result["currency"], "item_count": result["item_count"],
         "aggregate": args.aggregate, "drafts": result["drafts"]},
        parse_engine="vision", requires_confirmation=True,
        confirm_hint=("Show each draft with its confidence and ask the user to confirm; "
                      "then call record_transaction for each confirmed draft."),
    )
