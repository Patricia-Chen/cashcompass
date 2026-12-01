"""Import (S5): upload a statement, review the mapping and de-duplication, then
confirm to enter the rows into the ledger (PRD US-1.3, FR-04; import report per
US-1.3 AC5).

The uploaded file is stored under ``data_dir/imports`` and referenced by an
``ImportBatch`` row. Parsing, column mapping and de-duplication are the
deterministic work of :mod:`app.engines.ingest`; nothing is written until the user
confirms the preview, and the confirmed write reuses the ledger's de-duplicating
``create()``, so an import can never double-insert.
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.agent.tools.ingest import extract_receipt
from app.auth.deps import CurrentUser, CsrfDep, ScopedDep
from app.config import get_settings
from app.data.models import ImportBatch, Transaction, TxDirection, TxSource
from app.data.repositories import TxDraft, fingerprint
from app.engines import ingest
from app.web.render import render
from app.web.routes._forms import error_redirect, limited

log = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/import", tags=["import"])

_MAX_BYTES = 2 * 1024 * 1024  # far larger than any personal statement
_IMPORT_DIR = Path(settings.data_dir).resolve() / "imports"
_RECEIPT_DIR = Path(settings.data_dir).resolve() / "receipts"
_RECEIPT_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_MAX_IMAGE_BYTES = 6 * 1024 * 1024
_MAP_FIELDS = ("date", "amount", "debit", "credit", "description", "category",
               "currency", "account")


def _batch_or_none(scoped: Any, batch_id: int) -> Optional[ImportBatch]:
    return scoped.db.scalars(
        select(ImportBatch).where(
            ImportBatch.id == batch_id, ImportBatch.user_id == scoped.user_id
        )
    ).first()


def _read_stored(batch: ImportBatch) -> str:
    return Path(batch.file_path).read_text(encoding="utf-8", errors="replace")


def _record_receipt_drafts(scoped: Any, drafts: list[dict[str, Any]]) -> tuple[int, int]:
    """Write confirmed receipt drafts. The fingerprint doubles as the idempotency
    key, so re-confirming the same receipt skips rather than doubles."""
    inserted = skipped = 0
    for entry in drafts:
        draft = entry.get("draft") or {}
        try:
            occurred_on = date.fromisoformat(str(draft.get("occurred_on"))[:10])
            amount = Decimal(str(draft.get("amount")))
        except (ValueError, InvalidOperation, TypeError):
            skipped += 1
            continue
        if amount <= 0:
            skipped += 1
            continue
        currency = draft.get("currency") or "HKD"
        merchant = draft.get("merchant")
        fp = fingerprint(scoped.user_id, occurred_on=occurred_on, amount=amount,
                         currency=currency, merchant=merchant)
        exists = scoped.db.scalars(
            select(Transaction.id).where(
                Transaction.user_id == scoped.user_id,
                Transaction.dedup_fingerprint == fp)
        ).first()
        if exists is not None:
            skipped += 1
            continue
        confidence = draft.get("auto_confidence")
        scoped.transactions.create(
            TxDraft(
                direction=TxDirection(draft.get("direction") or "expense"), amount=amount,
                currency=currency, occurred_on=occurred_on,
                merchant_raw=draft.get("merchant_raw"), merchant=merchant,
                note=draft.get("note"), category_id=draft.get("category_id"),
                auto_confidence=(Decimal(str(confidence)) if confidence else None),
                provisional=bool(draft.get("provisional")), source=TxSource.receipt,
            ),
            idem=f"receipt:{fp}", actor="user",
        )
        inserted += 1
    scoped.commit()
    return inserted, skipped


@router.get("", response_class=HTMLResponse)
def import_page(request: Request, user: CurrentUser, scoped: ScopedDep,
                error: Optional[str] = Query(default=None)) -> Any:
    batches = scoped.db.scalars(
        select(ImportBatch).where(ImportBatch.user_id == scoped.user_id)
        .order_by(ImportBatch.created_at.desc()).limit(20)
    ).all()
    return render(request, "import.html", active="import", scoped=scoped,
                  mode="upload", batches=batches, error=error)


@router.post("/upload")
def upload(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
           file: UploadFile = File(...)) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    name = (file.filename or "statement.csv").strip()
    if not name.lower().endswith(".csv"):
        return RedirectResponse(
            error_redirect("/import", "Only .csv statement files can be imported."), 303)
    raw = file.file.read()
    if len(raw) > _MAX_BYTES:
        return RedirectResponse(error_redirect("/import", "That file is larger than 2 MB."), 303)
    if not raw.strip():
        return RedirectResponse(error_redirect("/import", "That file is empty."), 303)

    sha = hashlib.sha256(raw).hexdigest()
    existing = scoped.db.scalars(
        select(ImportBatch).where(
            ImportBatch.user_id == scoped.user_id, ImportBatch.file_sha256 == sha)
    ).first()
    if existing is not None:
        return RedirectResponse(f"/import/{existing.id}", 303)

    _IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    stored = _IMPORT_DIR / f"{sha}.csv"
    stored.write_bytes(raw)
    text = raw.decode("utf-8", errors="replace")
    preview = ingest.build_preview(name, text, scoped)
    batch = ImportBatch(
        user_id=scoped.user_id, file_name=name[:500], file_sha256=sha,
        file_path=str(stored), adapter=preview.adapter,
        row_count=preview.read, status="uploaded",
    )
    scoped.db.add(batch)
    scoped.commit()
    log.info("import batch %s uploaded by user %s (%d rows)", batch.id, scoped.user_id, preview.read)
    return RedirectResponse(f"/import/{batch.id}", 303)


@router.get("/{batch_id}", response_class=HTMLResponse)
def review(request: Request, user: CurrentUser, scoped: ScopedDep, batch_id: int,
           error: Optional[str] = Query(default=None)) -> Any:
    batch = _batch_or_none(scoped, batch_id)
    if batch is None:
        return RedirectResponse(error_redirect("/import", "That import was not found."), 303)
    if batch.status == "imported":
        return render(request, "import.html", active="import", scoped=scoped,
                      mode="result", batch=batch, error=error)
    if batch.adapter == "receipt":
        # A receipt batch that was uploaded but never confirmed: re-read the
        # stored image so the review always shows server-extracted figures.
        result = extract_receipt(scoped, Path(batch.file_path))
        if not result.get("ok"):
            return RedirectResponse(
                error_redirect("/import", "That receipt could not be re-read."), 303)
        return render(request, "import.html", active="import", scoped=scoped,
                      mode="receipt_review", batch=batch, receipt=result,
                      aggregate=False, error=error)
    preview = ingest.build_preview(batch.file_name, _read_stored(batch), scoped)
    return render(request, "import.html", active="import", scoped=scoped,
                  mode="review", batch=batch, preview=preview, error=error)


@router.post("/{batch_id}/confirm")
def confirm(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
            batch_id: int,
            map_date: Optional[str] = Form(default=None),
            map_amount: Optional[str] = Form(default=None),
            map_debit: Optional[str] = Form(default=None),
            map_credit: Optional[str] = Form(default=None),
            map_description: Optional[str] = Form(default=None),
            map_category: Optional[str] = Form(default=None),
            map_currency: Optional[str] = Form(default=None),
            map_account: Optional[str] = Form(default=None)) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    batch = _batch_or_none(scoped, batch_id)
    if batch is None:
        return RedirectResponse(error_redirect("/import", "That import was not found."), 303)
    if batch.status == "imported":
        return RedirectResponse(f"/import/{batch.id}", 303)

    override = {
        field: value for field, value in zip(_MAP_FIELDS, (
            map_date, map_amount, map_debit, map_credit,
            map_description, map_category, map_currency, map_account))
        if value
    }
    preview = ingest.build_preview(
        batch.file_name, _read_stored(batch), scoped, mapping_override=override
    )
    result = ingest.commit(scoped, preview, batch_id=batch.id, actor="user")
    batch.row_count = result.read
    batch.inserted_count = result.inserted
    batch.skipped_duplicate_count = result.skipped
    batch.status = "imported"
    scoped.commit()
    log.info("import batch %s committed: %s", batch.id, result)
    return RedirectResponse(f"/import/{batch.id}", 303)


@router.post("/receipt")
def upload_receipt(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                   aggregate: Optional[str] = Form(default=None),
                   file: UploadFile = File(...)) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    name = (file.filename or "receipt.png").strip()
    ext = Path(name).suffix.lower()
    if ext not in _RECEIPT_EXT:
        return RedirectResponse(
            error_redirect("/import", "Receipts must be a PNG, JPEG, WEBP or GIF image."), 303)
    raw = file.file.read()
    if not raw or len(raw) > _MAX_IMAGE_BYTES:
        return RedirectResponse(
            error_redirect("/import", "That image is empty or larger than 6 MB."), 303)

    want_aggregate = (aggregate or "").lower() in {"1", "true", "on", "yes"}
    sha = hashlib.sha256(raw).hexdigest()
    existing = scoped.db.scalars(
        select(ImportBatch).where(
            ImportBatch.user_id == scoped.user_id, ImportBatch.file_sha256 == sha)
    ).first()
    if existing is not None:
        # The same image was uploaded before: show its batch instead of failing
        # on the (user, sha) uniqueness constraint.
        return RedirectResponse(f"/import/{existing.id}", 303)
    _RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    stored = _RECEIPT_DIR / f"{sha}{ext}"
    stored.write_bytes(raw)

    result = extract_receipt(scoped, stored, aggregate=want_aggregate)
    if result.get("not_a_receipt"):
        return RedirectResponse(
            error_redirect("/import", "That image does not look like a receipt."), 303)
    if not result.get("ok"):
        detail = result.get("error") or "no usable line items"
        return RedirectResponse(error_redirect("/import", f"Could not read that receipt: {detail}."), 303)

    batch = ImportBatch(
        user_id=scoped.user_id, file_name=name[:500], file_sha256=sha,
        file_path=str(stored), adapter="receipt",
        row_count=result["item_count"], status="uploaded",
    )
    scoped.db.add(batch)
    scoped.commit()
    return render(request, "import.html", active="import", scoped=scoped,
                  mode="receipt_review", batch=batch, receipt=result,
                  aggregate=want_aggregate)


@router.post("/receipt/{batch_id}/confirm")
def confirm_receipt(request: Request, user: CurrentUser, scoped: ScopedDep, _csrf: CsrfDep,
                    batch_id: int, aggregate: Optional[str] = Form(default=None)) -> Any:
    blocked = limited(request, user.id)
    if blocked is not None:
        return blocked
    batch = _batch_or_none(scoped, batch_id)
    if batch is None or batch.adapter != "receipt":
        return RedirectResponse(error_redirect("/import", "That receipt was not found."), 303)
    if batch.status == "imported":
        return RedirectResponse(f"/import/{batch.id}", 303)
    want_aggregate = (aggregate or "").lower() in {"1", "true", "on", "yes"}
    # Re-extract from the stored image so the server, never the client, is the
    # source of truth for every amount that is written.
    result = extract_receipt(scoped, Path(batch.file_path), aggregate=want_aggregate)
    if not result.get("ok"):
        return RedirectResponse(
            error_redirect("/import", "That receipt could not be re-read; nothing was added."), 303)
    inserted, skipped = _record_receipt_drafts(scoped, result["drafts"])
    batch.row_count = result["item_count"]
    batch.inserted_count = inserted
    batch.skipped_duplicate_count = skipped
    batch.status = "imported"
    scoped.commit()
    log.info("receipt batch %s committed: inserted=%d skipped=%d", batch.id, inserted, skipped)
    return RedirectResponse(f"/import/{batch.id}", 303)
