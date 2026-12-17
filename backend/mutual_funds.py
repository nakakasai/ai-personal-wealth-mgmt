import io
import re
from datetime import datetime
from typing import Any

import pdfplumber
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from equities import _inr_to_jpy_rate
from models import WealthAsset
from networth import create_or_update_snapshot, get_current_user_id, get_db


router = APIRouter(prefix="/mutual-funds/cas", tags=["Indian Mutual Funds"])

MAX_CAS_SIZE = 15 * 1024 * 1024
CAS_INSTITUTION = "CAMS/KFintech CAS"
CAS_SOURCE_TYPE = "cas_pdf"


def _amount(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value.replace(",", "").replace("₹", "").strip())
    except ValueError:
        return None


def _clean_line(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _safe_scheme_name(lines: list[str], index: int) -> str:
    """Find the nearest human-readable scheme name before a balance line."""
    ignored = (
        "folio no", "pan:", "registrar", "opening unit", "closing unit",
        "transaction", "date ", "email id", "mobile", "nominee",
    )
    for candidate in reversed(lines[max(0, index - 9):index]):
        lowered = candidate.lower()
        if not candidate or any(item in lowered for item in ignored):
            continue
        candidate = re.sub(r"\bISIN\s*:?\s*[A-Z0-9]+.*$", "", candidate, flags=re.I)
        candidate = re.sub(r"\bAdvisor\s*:.*$", "", candidate, flags=re.I)
        candidate = _clean_line(candidate).strip("-:|")
        if len(candidate) >= 5 and any(character.isalpha() for character in candidate):
            return candidate[:255]
    return "Mutual Fund Scheme"


def _find_number(patterns: list[str], text: str) -> float | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if match:
            value = _amount(match.group(1))
            if value is not None:
                return value
    return None


def _parse_cas_text(text: str) -> list[dict[str, Any]]:
    """Parse CAMS/KFintech CAS holdings without retaining PAN or folio data.

    CAS layouts differ by RTA and statement version, so matching is based on
    labelled balance, NAV, valuation and cost fields rather than coordinates.
    """
    lines = [_clean_line(line) for line in text.splitlines() if _clean_line(line)]
    schemes: list[dict[str, Any]] = []
    seen: set[tuple[str, float, float]] = set()

    for index, line in enumerate(lines):
        if not re.search(r"(?:closing\s+(?:unit\s+)?balance|unit\s+balance)", line, re.I):
            continue

        block = " ".join(lines[index:min(len(lines), index + 7)])
        units = _find_number(
            [
                r"closing\s+(?:unit\s+)?balance\s*[:\-]?\s*([\d,]+(?:\.\d+)?)",
                r"unit\s+balance\s*[:\-]?\s*([\d,]+(?:\.\d+)?)",
            ],
            block,
        )
        nav = _find_number(
            [
                r"NAV(?:\s+on\s+[^:|]+)?\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
                r"NAV\s+(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
            ],
            block,
        )
        current_value = _find_number(
            [
                r"(?:valuation|market\s+value|current\s+value)\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
            ],
            block,
        )
        invested_value = _find_number(
            [
                r"(?:cost\s+value|amount\s+invested|invested\s+value)\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
            ],
            block,
        )

        if units is None:
            continue
        if current_value is None and nav is not None:
            current_value = units * nav
        if current_value is None or current_value < 0:
            continue

        name = _safe_scheme_name(lines, index)
        isin_match = re.search(r"\b(IN[EF][A-Z0-9]{9})\b", " ".join(lines[max(0, index - 9):index + 2]))
        key = (name.lower(), round(units, 6), round(current_value, 2))
        if key in seen:
            continue
        seen.add(key)
        schemes.append(
            {
                "scheme_name": name,
                "isin": isin_match.group(1) if isin_match else None,
                "units": round(units, 6),
                "nav": round(nav, 6) if nav is not None else None,
                "invested_value": round(invested_value, 2) if invested_value is not None else None,
                "current_value": round(current_value, 2),
            }
        )

    return schemes


def _extract_pdf(contents: bytes, password: str) -> str:
    try:
        with pdfplumber.open(io.BytesIO(contents), password=password or None) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as exc:
        message = str(exc).lower()
        if "password" in message or "decrypt" in message:
            detail = "The CAS PDF password is incorrect"
        else:
            detail = "The uploaded file could not be read as a CAS PDF"
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail) from exc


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
    schemes = _parse_cas_text(text)
    if not schemes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "No mutual-fund holdings were found. Upload a detailed CAMS/KFintech "
                "CAS with 'Without Zero Balance Folios' selected."
            ),
        )

    total_current_inr = round(sum(item["current_value"] for item in schemes), 2)
    costs = [item["invested_value"] for item in schemes if item["invested_value"] is not None]
    total_invested_inr = round(sum(costs), 2) if costs else None
    fx_rate, fx_rate_date = _inr_to_jpy_rate()
    total_current_jpy = round(total_current_inr * fx_rate, 2)
    total_invested_jpy = (
        round(total_invested_inr * fx_rate, 2) if total_invested_inr is not None else None
    )

    asset = (
        db.query(WealthAsset)
        .filter(
            WealthAsset.user_id == user_id,
            WealthAsset.institution == CAS_INSTITUTION,
            WealthAsset.source_type == CAS_SOURCE_TYPE,
        )
        .first()
    )
    note = (
        f"CAS: INR {total_current_inr:,.2f} current value; "
        f"{len(schemes)} schemes; converted at 1 INR = {fx_rate:.6f} JPY "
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

    db.commit()
    db.refresh(asset)
    create_or_update_snapshot(db, user_id)

    total_gain = (
        round(total_current_inr - total_invested_inr, 2)
        if total_invested_inr is not None
        else None
    )
    return {
        "source": CAS_INSTITUTION,
        "scheme_count": len(schemes),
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
