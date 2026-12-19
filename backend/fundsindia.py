import io
import csv
import re
from datetime import datetime
from typing import Any

import pandas as pd
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from equities import _inr_to_jpy_rate
from models import WealthAsset
from networth import create_or_update_snapshot, get_current_user_id, get_db


router = APIRouter(prefix="/mutual-funds/fundsindia", tags=["Indian Mutual Funds"])
stock_router = APIRouter(prefix="/equities/fundsindia", tags=["Indian Equities"])

FUNDSINDIA_INSTITUTION = "FundsIndia"
FUNDSINDIA_SOURCE_TYPE = "fundsindia_report"
FUNDSINDIA_STOCK_SOURCE_TYPE = "fundsindia_stock_report"
CAS_INSTITUTION = "CAMS/KFintech CAS"
CAS_SOURCE_TYPE = "cas_pdf"
MAX_REPORT_SIZE = 10 * 1024 * 1024


def _canonical(value: Any) -> str:
    if value is None or pd.isna(value):
        return ""
    return re.sub(r"[^a-z0-9]", "", str(value).strip().lower())


def _number(value: Any) -> float | None:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "na", "n/a", "-", "--"}:
        return None
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    if cleaned in {"", ".", "-"}:
        return None
    try:
        result = float(cleaned)
    except ValueError:
        return None
    return -abs(result) if negative else result


FIELD_ALIASES = {
    "scheme": {
        "scheme", "schemename", "fund", "fundname", "security",
        "securityname", "description", "productname",
    },
    "folio": {"folio", "foliono", "folionumber", "accountno"},
    "units": {"units", "unitbalance", "balanceunits", "quantity", "qty"},
    "nav": {"nav", "currentnav", "latestnav", "marketprice"},
    "invested": {
        "invested", "investedamount", "investmentvalue", "cost",
        "costvalue", "purchasevalue", "netinvestment", "amountinvested",
    },
    "current": {
        "currentvalue", "marketvalue", "valuation", "presentvalue",
        "value", "currentvaluation",
    },
}

STOCK_FIELD_ALIASES = {
    "name": {
        "stock", "stockname", "scrip", "scripname", "security",
        "securityname", "company", "companyname", "description",
    },
    "symbol": {
        "symbol", "tradingsymbol", "ticker", "scripcode", "securitycode",
    },
    "isin": {"isin", "isincode", "isinno"},
    "quantity": {
        "quantity", "qty", "holdingqty", "availableqty", "balanceqty",
        "netqty", "shares", "units",
    },
    "average_price": {
        "averageprice", "avgprice", "averagebuyprice", "avgbuyprice",
        "buyprice", "costprice", "purchaseprice",
    },
    "last_price": {
        "ltp", "lastprice", "lasttradedprice", "currentprice",
        "marketprice", "closeprice", "closingprice",
    },
    "invested": {
        "invested", "investedamount", "investmentvalue", "cost",
        "costvalue", "purchasevalue", "buyvalue", "amountinvested",
    },
    "current": {
        "currentvalue", "marketvalue", "valuation", "presentvalue",
        "holdingvalue", "value",
    },
}


def _field_for_header(value: Any) -> str | None:
    key = _canonical(value)
    for field, aliases in FIELD_ALIASES.items():
        if key in aliases:
            return field
    return None


def _stock_field_for_header(value: Any) -> str | None:
    key = _canonical(value)
    for field, aliases in STOCK_FIELD_ALIASES.items():
        if key in aliases:
            return field
    return None


def _find_header_row(frame: pd.DataFrame) -> int:
    best_index = -1
    best_score = 0
    for index in range(min(len(frame), 30)):
        fields = {_field_for_header(value) for value in frame.iloc[index].tolist()}
        fields.discard(None)
        score = len(fields)
        if "scheme" in fields and score > best_score:
            best_index, best_score = index, score
    if best_index < 0 or best_score < 2:
        raise ValueError(
            "Could not find FundsIndia report columns. Export the Holdings Report "
            "with scheme name and current value (or units and NAV)."
        )
    return best_index


def _find_stock_header_row(frame: pd.DataFrame) -> int:
    best_index = -1
    best_score = 0
    for index in range(min(len(frame), 30)):
        fields = {
            _stock_field_for_header(value) for value in frame.iloc[index].tolist()
        }
        fields.discard(None)
        score = len(fields)
        has_identity = "name" in fields or "symbol" in fields
        if has_identity and "quantity" in fields and score > best_score:
            best_index, best_score = index, score
    if best_index < 0 or best_score < 3:
        raise ValueError(
            "Could not find FundsIndia stock columns. Export the Equity Holdings "
            "Report with stock/symbol, quantity and current value or market price."
        )
    return best_index


def _read_report(contents: bytes, filename: str) -> pd.DataFrame:
    lower_name = filename.lower()
    if lower_name.endswith((".xlsx", ".xls")):
        return pd.read_excel(io.BytesIO(contents), header=None, dtype=object)

    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = contents.decode(encoding)
            try:
                dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
                delimiter = dialect.delimiter
            except csv.Error:
                delimiter = ","
            rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
            width = max((len(row) for row in rows), default=0)
            if not width:
                raise ValueError("The FundsIndia report is empty")
            return pd.DataFrame(
                [row + [None] * (width - len(row)) for row in rows],
                dtype=object,
            )
        except (UnicodeDecodeError, csv.Error, ValueError) as exc:
            last_error = exc
    raise ValueError(f"The CSV report could not be read: {last_error}")


def parse_fundsindia_report(contents: bytes, filename: str) -> list[dict[str, Any]]:
    frame = _read_report(contents, filename)
    header_index = _find_header_row(frame)
    headers: list[str | None] = [
        _field_for_header(value) for value in frame.iloc[header_index].tolist()
    ]
    field_indexes = {
        field: index for index, field in enumerate(headers) if field is not None
    }

    holdings: list[dict[str, Any]] = []
    for _, row in frame.iloc[header_index + 1 :].iterrows():
        scheme_value = row.iloc[field_indexes["scheme"]]
        if pd.isna(scheme_value):
            continue
        scheme = str(scheme_value).strip()
        if not scheme:
            continue
        compact_scheme = _canonical(scheme)
        if compact_scheme in {"total", "grandtotal", "portfoliototal"}:
            continue

        def field_number(name: str) -> float | None:
            index = field_indexes.get(name)
            return _number(row.iloc[index]) if index is not None else None

        units = field_number("units")
        nav = field_number("nav")
        current_value = field_number("current")
        if current_value is None and units is not None and nav is not None:
            current_value = units * nav
        if current_value is None or current_value <= 0:
            continue
        invested_value = field_number("invested")
        gain_loss = (
            current_value - invested_value if invested_value is not None else None
        )
        folio_index = field_indexes.get("folio")
        folio = (
            str(row.iloc[folio_index]).strip()
            if folio_index is not None and not pd.isna(row.iloc[folio_index])
            else None
        )
        holdings.append({
            "scheme_name": scheme,
            "folio": folio,
            "units": round(units, 6) if units is not None else None,
            "nav": round(nav, 6) if nav is not None else None,
            "invested_value": (
                round(invested_value, 2) if invested_value is not None else None
            ),
            "current_value": round(current_value, 2),
            "gain_loss": round(gain_loss, 2) if gain_loss is not None else None,
        })

    if not holdings:
        raise ValueError("No non-zero mutual-fund holdings were found in the report.")
    return holdings


def parse_fundsindia_stock_report(
    contents: bytes, filename: str
) -> list[dict[str, Any]]:
    frame = _read_report(contents, filename)
    header_index = _find_stock_header_row(frame)
    headers = [
        _stock_field_for_header(value)
        for value in frame.iloc[header_index].tolist()
    ]
    field_indexes = {
        field: index for index, field in enumerate(headers) if field is not None
    }

    holdings: list[dict[str, Any]] = []
    for _, row in frame.iloc[header_index + 1 :].iterrows():
        identity_field = "name" if "name" in field_indexes else "symbol"
        identity_value = row.iloc[field_indexes[identity_field]]
        if pd.isna(identity_value):
            continue
        name = str(identity_value).strip()
        if not name or _canonical(name) in {
            "total", "grandtotal", "portfoliototal", "equitytotal",
        }:
            continue

        def text_field(field: str) -> str | None:
            index = field_indexes.get(field)
            if index is None or pd.isna(row.iloc[index]):
                return None
            value = str(row.iloc[index]).strip()
            return value or None

        def number_field(field: str) -> float | None:
            index = field_indexes.get(field)
            return _number(row.iloc[index]) if index is not None else None

        quantity = number_field("quantity")
        if quantity is None or quantity <= 0:
            continue
        average_price = number_field("average_price")
        last_price = number_field("last_price")
        invested_value = number_field("invested")
        current_value = number_field("current")
        if invested_value is None and average_price is not None:
            invested_value = quantity * average_price
        if current_value is None and last_price is not None:
            current_value = quantity * last_price
        if current_value is None or current_value <= 0:
            continue
        if last_price is None:
            last_price = current_value / quantity
        gain_loss = (
            current_value - invested_value if invested_value is not None else None
        )
        symbol = text_field("symbol")
        holdings.append({
            "name": name,
            "symbol": symbol or name,
            "isin": text_field("isin"),
            "quantity": round(quantity, 6),
            "average_price": (
                round(average_price, 4) if average_price is not None else None
            ),
            "last_price": round(last_price, 4),
            "invested_value": (
                round(invested_value, 2) if invested_value is not None else None
            ),
            "current_value": round(current_value, 2),
            "gain_loss": round(gain_loss, 2) if gain_loss is not None else None,
            "gain_loss_percentage": (
                round(gain_loss / invested_value * 100, 2)
                if gain_loss is not None and invested_value else None
            ),
            "currency": "INR",
        })

    if not holdings:
        raise ValueError("No non-zero stock holdings were found in the FundsIndia report.")
    return holdings


@router.get("/status")
def fundsindia_status(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    asset = db.query(WealthAsset).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == FUNDSINDIA_INSTITUTION,
        WealthAsset.source_type == FUNDSINDIA_SOURCE_TYPE,
    ).first()
    cas_exists = db.query(WealthAsset.id).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == CAS_INSTITUTION,
        WealthAsset.source_type == CAS_SOURCE_TYPE,
    ).first() is not None
    return {
        "imported": asset is not None,
        "covered_by_cas": cas_exists,
        "asset_id": asset.id if asset else None,
        "current_value_jpy": asset.current_value if asset else None,
        "invested_value_jpy": asset.invested_value if asset else None,
        "updated_at": asset.updated_at if asset else None,
    }


@router.post("/import")
async def import_fundsindia_report(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    filename = file.filename or ""
    if not filename.lower().endswith((".csv", ".xlsx", ".xls")):
        raise HTTPException(status_code=415, detail="Upload a FundsIndia CSV or Excel Holdings Report")
    contents = await file.read(MAX_REPORT_SIZE + 1)
    if len(contents) > MAX_REPORT_SIZE:
        raise HTTPException(status_code=413, detail="FundsIndia report must be 10 MB or smaller")
    try:
        holdings = parse_fundsindia_report(contents, filename)
    except (ValueError, ImportError) as exc:
        raise HTTPException(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            detail=str(exc),
        ) from None

    if db.query(WealthAsset.id).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == CAS_INSTITUTION,
        WealthAsset.source_type == CAS_SOURCE_TYPE,
    ).first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Your consolidated CAMS/KFintech CAS already includes FundsIndia "
                "mutual funds. Remove the CAS asset before using a standalone "
                "FundsIndia report, otherwise Net Worth would count them twice."
            ),
        )

    total_current_inr = round(sum(row["current_value"] for row in holdings), 2)
    invested_values = [
        row["invested_value"] for row in holdings
        if row["invested_value"] is not None
    ]
    total_invested_inr = (
        round(sum(invested_values), 2)
        if len(invested_values) == len(holdings) else None
    )
    total_gain = (
        round(total_current_inr - total_invested_inr, 2)
        if total_invested_inr is not None else None
    )
    fx_rate, fx_rate_date = _inr_to_jpy_rate()
    total_current_jpy = round(total_current_inr * fx_rate, 2)
    total_invested_jpy = (
        round(total_invested_inr * fx_rate, 2)
        if total_invested_inr is not None else None
    )

    asset = db.query(WealthAsset).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == FUNDSINDIA_INSTITUTION,
        WealthAsset.source_type == FUNDSINDIA_SOURCE_TYPE,
    ).first()
    note = (
        f"FundsIndia: INR {total_current_inr:,.2f} current value; "
        f"{len(holdings)} holdings; imported from Holdings Report; "
        f"converted at 1 INR = {fx_rate:.6f} JPY (ECB {fx_rate_date}); "
        f"imported {datetime.utcnow().isoformat()}Z"
    )
    if asset is None:
        asset = WealthAsset(
            user_id=user_id,
            category="Mutual Funds",
            asset_name="FundsIndia Mutual Fund Portfolio",
            institution=FUNDSINDIA_INSTITUTION,
            current_value=total_current_jpy,
            invested_value=total_invested_jpy,
            currency="JPY",
            source_type=FUNDSINDIA_SOURCE_TYPE,
            notes=note,
        )
        db.add(asset)
    else:
        asset.current_value = total_current_jpy
        asset.invested_value = total_invested_jpy
        asset.currency = "JPY"
        asset.notes = note
        asset.updated_at = datetime.utcnow()

    db.flush()
    create_or_update_snapshot(db, user_id)
    db.refresh(asset)
    return {
        "source": FUNDSINDIA_INSTITUTION,
        "scheme_count": len(holdings),
        "currency": "INR",
        "base_currency": "JPY",
        "total_invested_value": total_invested_inr,
        "total_current_value": total_current_inr,
        "total_gain_loss": total_gain,
        "total_gain_loss_percentage": (
            round(total_gain / total_invested_inr * 100, 2)
            if total_gain is not None and total_invested_inr else None
        ),
        "inr_to_jpy_rate": round(fx_rate, 6),
        "fx_rate_date": fx_rate_date,
        "total_invested_value_jpy": total_invested_jpy,
        "total_current_value_jpy": total_current_jpy,
        "asset_id": asset.id,
        "holdings": holdings,
    }


@stock_router.get("/status")
def fundsindia_stock_status(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    asset = db.query(WealthAsset).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == FUNDSINDIA_INSTITUTION,
        WealthAsset.source_type == FUNDSINDIA_STOCK_SOURCE_TYPE,
    ).first()
    return {
        "imported": asset is not None,
        "asset_id": asset.id if asset else None,
        "current_value_jpy": asset.current_value if asset else None,
        "invested_value_jpy": asset.invested_value if asset else None,
        "updated_at": asset.updated_at if asset else None,
    }


@stock_router.post("/import")
async def import_fundsindia_stock_report(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    filename = file.filename or ""
    if not filename.lower().endswith((".csv", ".xlsx", ".xls")):
        raise HTTPException(
            status_code=415,
            detail="Upload a FundsIndia CSV or Excel Equity Holdings Report",
        )
    contents = await file.read(MAX_REPORT_SIZE + 1)
    if len(contents) > MAX_REPORT_SIZE:
        raise HTTPException(
            status_code=413,
            detail="FundsIndia stock report must be 10 MB or smaller",
        )
    try:
        holdings = parse_fundsindia_stock_report(contents, filename)
    except (ValueError, ImportError) as exc:
        raise HTTPException(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            detail=str(exc),
        ) from None

    total_current_inr = round(sum(row["current_value"] for row in holdings), 2)
    invested_values = [
        row["invested_value"] for row in holdings
        if row["invested_value"] is not None
    ]
    total_invested_inr = (
        round(sum(invested_values), 2)
        if len(invested_values) == len(holdings) else None
    )
    total_gain = (
        round(total_current_inr - total_invested_inr, 2)
        if total_invested_inr is not None else None
    )
    fx_rate, fx_rate_date = _inr_to_jpy_rate()
    total_current_jpy = round(total_current_inr * fx_rate, 2)
    total_invested_jpy = (
        round(total_invested_inr * fx_rate, 2)
        if total_invested_inr is not None else None
    )

    asset = db.query(WealthAsset).filter(
        WealthAsset.user_id == user_id,
        WealthAsset.institution == FUNDSINDIA_INSTITUTION,
        WealthAsset.source_type == FUNDSINDIA_STOCK_SOURCE_TYPE,
    ).first()
    note = (
        f"FundsIndia Equity: INR {total_current_inr:,.2f} current value; "
        f"{len(holdings)} stocks; imported from Equity Holdings Report; "
        f"converted at 1 INR = {fx_rate:.6f} JPY (ECB {fx_rate_date}); "
        f"imported {datetime.utcnow().isoformat()}Z"
    )
    if asset is None:
        asset = WealthAsset(
            user_id=user_id,
            category="Equity",
            asset_name="FundsIndia Stock Portfolio",
            institution=FUNDSINDIA_INSTITUTION,
            current_value=total_current_jpy,
            invested_value=total_invested_jpy,
            currency="JPY",
            source_type=FUNDSINDIA_STOCK_SOURCE_TYPE,
            notes=note,
        )
        db.add(asset)
    else:
        asset.current_value = total_current_jpy
        asset.invested_value = total_invested_jpy
        asset.currency = "JPY"
        asset.notes = note
        asset.updated_at = datetime.utcnow()

    db.flush()
    create_or_update_snapshot(db, user_id)
    db.refresh(asset)
    return {
        "broker": FUNDSINDIA_INSTITUTION,
        "holding_count": len(holdings),
        "currency": "INR",
        "base_currency": "JPY",
        "total_invested_value": total_invested_inr,
        "total_current_value": total_current_inr,
        "total_gain_loss": total_gain,
        "total_gain_loss_percentage": (
            round(total_gain / total_invested_inr * 100, 2)
            if total_gain is not None and total_invested_inr else None
        ),
        "inr_to_jpy_rate": round(fx_rate, 6),
        "fx_rate_date": fx_rate_date,
        "total_invested_value_jpy": total_invested_jpy,
        "total_current_value_jpy": total_current_jpy,
        "price_as_of": datetime.utcnow(),
        "asset_id": asset.id,
        "holdings": holdings,
    }
