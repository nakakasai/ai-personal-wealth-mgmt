import io
import logging
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import pdfplumber
import pypdfium2 as pdfium
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from equities import _inr_to_jpy_rate
from models import User, WealthAsset
from cas_parser import CasParseError, parse_cas_text
from networth import create_or_update_snapshot, get_current_user_id, get_db


router = APIRouter(prefix="/mutual-funds/cas", tags=["Indian Mutual Funds"])

MAX_CAS_SIZE = 15 * 1024 * 1024
CAS_INSTITUTION = "CAMS/KFintech CAS"
CAS_SOURCE_TYPE = "cas_pdf"
FUNDSINDIA_INSTITUTION = "FundsIndia"
FUNDSINDIA_SOURCE_TYPE = "fundsindia_report"
logger = logging.getLogger(__name__)


def _parse_cas_text(text: str) -> list[dict[str, Any]]:
    """Backward-compatible holdings-only helper."""
    return parse_cas_text(text).schemes


def _extract_pdf_with_pdfplumber(contents: bytes, password: str) -> str:
    with pdfplumber.open(io.BytesIO(contents), password=password or None) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


def _extract_pdf_with_pdfium(contents: bytes, password: str) -> str:
    """Fallback for encrypted CAMS PDFs that pdfminer cannot decode."""
    document = pdfium.PdfDocument(contents, password=password or None)
    pages: list[str] = []
    try:
        for page_number in range(len(document)):
            page = document[page_number]
            text_page = page.get_textpage()
            try:
                pages.append(text_page.get_text_range())
            finally:
                text_page.close()
                page.close()
    finally:
        document.close()
    return "\n".join(pages)


def _is_password_error(exc: Exception) -> bool:
    message = f"{type(exc).__name__}: {exc}".lower()
    return any(
        marker in message
        for marker in (
            "password",
            "decrypt",
            "encrypted",
            "security handler",
            "format error 4",
        )
    )


def _extract_pdf(contents: bytes, password: str) -> str:
    errors: list[Exception] = []
    for extractor in (_extract_pdf_with_pdfplumber, _extract_pdf_with_pdfium):
        try:
            text = extractor(contents, password)
            if text.strip():
                return text
        except Exception as exc:
            errors.append(exc)
            logger.info(
                "CAS extraction failed with %s: %s",
                getattr(extractor, "__name__", type(extractor).__name__),
                exc,
            )

    # One reader may fail generically while another positively identifies an
    # incorrect password. Prefer the specific diagnosis in that case.
    if errors and any(_is_password_error(exc) for exc in errors):
        detail = "The CAS PDF password is incorrect"
    elif not password:
        detail = "This CAS PDF may be password-protected. Enter the password used when requesting it."
    else:
        detail = "The uploaded PDF opened, but no readable CAS text could be extracted"

    logger.warning(
        "Unable to extract CAS PDF with available readers: %s",
        "; ".join(f"{type(exc).__name__}: {exc}" for exc in errors),
    )
    unprocessable = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)
    raise HTTPException(status_code=unprocessable, detail=detail)


@router.get("/status")
def cas_status(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    asset = (
        db.query(WealthAsset)
        .filter(
            WealthAsset.user_id == user_id,
            WealthAsset.institution == CAS_INSTITUTION,
            WealthAsset.source_type == CAS_SOURCE_TYPE,
        )
        .first()
    )
    if asset is None:
        return {"imported": False}
    return {
        "imported": True,
        "asset_id": asset.id,
        "current_value_jpy": asset.current_value,
        "invested_value_jpy": asset.invested_value,
        "updated_at": asset.updated_at,
        "notes": asset.notes,
    }


@router.post("/import")
async def import_cas(
    file: UploadFile = File(...),
    password: str = Form(default=""),
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    if file.content_type not in {"application/pdf", "application/octet-stream"}:
        raise HTTPException(status_code=415, detail="Upload a PDF CAS statement")

    contents = await file.read(MAX_CAS_SIZE + 1)
    if len(contents) > MAX_CAS_SIZE:
        raise HTTPException(status_code=413, detail="CAS PDF must be 15 MB or smaller")
    if not contents.startswith(b"%PDF"):
        raise HTTPException(status_code=415, detail="The selected file is not a PDF")

    text = _extract_pdf(contents, password)
    try:
        portfolio = parse_cas_text(text)
    except CasParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    schemes = portfolio.schemes
    if not schemes:
        raise HTTPException(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            detail=(
                "No non-zero mutual-fund holdings were found in this CAMS/KFintech "
                "summary or detailed CAS."
            ),
        )

    total_current_inr = float(portfolio.total_current_value)
    total_invested_inr = (
        float(portfolio.total_invested_value)
        if portfolio.total_invested_value is not None else None
    )
    fx_rate, fx_rate_date = _inr_to_jpy_rate()
    def convert_to_jpy(amount: Decimal) -> float:
        return float((amount * Decimal(str(fx_rate))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    total_current_jpy = convert_to_jpy(portfolio.total_current_value)
    total_invested_jpy = (
        convert_to_jpy(portfolio.total_invested_value)
        if portfolio.total_invested_value is not None else None
    )

    # Serialize imports even when no CAS asset exists yet. SQLite (the MVP
    # default) needs a write transaction, while PostgreSQL can lock the user row.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(sql_text("BEGIN IMMEDIATE"))
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    existing = (
        db.query(WealthAsset)
        .filter(
            WealthAsset.user_id == user_id,
            WealthAsset.institution == CAS_INSTITUTION,
            WealthAsset.source_type == CAS_SOURCE_TYPE,
        )
        .order_by(WealthAsset.id)
        .all()
    )
    asset = existing[0] if existing else None
    for duplicate in existing[1:]:
        db.delete(duplicate)
    # A consolidated CAS supersedes a standalone FundsIndia report. Keeping
    # both assets would count the same mutual-fund holdings twice.
    standalone_fundsindia_assets = db.query(WealthAsset).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == FUNDSINDIA_INSTITUTION,
        WealthAsset.source_type == FUNDSINDIA_SOURCE_TYPE,
    ).all()
    for standalone_asset in standalone_fundsindia_assets:
        db.delete(standalone_asset)
    note = (
        f"CAS: INR {total_current_inr:,.2f} current value; "
        f"{len(schemes)} holdings ({portfolio.statement_format} CAS); converted at 1 INR = {fx_rate:.6f} JPY "
        f"(ECB {fx_rate_date}); imported {datetime.utcnow().isoformat()}Z"
    )
    if asset is None:
        asset = WealthAsset(
            user_id=user_id,
            category="Mutual Funds",
            asset_name="Indian Mutual Fund Portfolio",
            institution=CAS_INSTITUTION,
            current_value=total_current_jpy,
            invested_value=total_invested_jpy,
            currency="JPY",
            source_type=CAS_SOURCE_TYPE,
            notes=note,
        )
        db.add(asset)
    else:
        asset.current_value = total_current_jpy
        asset.invested_value = total_invested_jpy
        asset.currency = "JPY"
        asset.notes = note
        asset.updated_at = datetime.utcnow()

    # Snapshot helper commits; flush first because this application's session
    # disables autoflush. Keep the asset update and snapshot in one transaction.
    db.flush()
    create_or_update_snapshot(db, user_id)
    db.refresh(asset)

    total_gain = (
        round(total_current_inr - total_invested_inr, 2)
        if total_invested_inr is not None
        else None
    )
    return {
        "source": CAS_INSTITUTION,
        "scheme_count": len(schemes),
        "statement_format": portfolio.statement_format,
        "reported_market_value": (
            float(portfolio.reported_market_value)
            if portfolio.reported_market_value is not None else None
        ),
        "holdings_market_value": float(portfolio.holdings_market_value),
        "rounding_difference": float(portfolio.total_current_value - portfolio.holdings_market_value),
        "currency": "INR",
        "base_currency": "JPY",
        "total_invested_value": total_invested_inr,
        "total_current_value": total_current_inr,
        "total_gain_loss": total_gain,
        "total_gain_loss_percentage": (
            round(total_gain / total_invested_inr * 100, 2)
            if total_gain is not None and total_invested_inr
            else None
        ),
        "inr_to_jpy_rate": round(fx_rate, 6),
        "fx_rate_date": fx_rate_date,
        "total_invested_value_jpy": total_invested_jpy,
        "total_current_value_jpy": total_current_jpy,
        "asset_id": asset.id,
        "schemes": schemes,
    }

