import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from threading import Lock
from typing import Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
from SharekhanApi.sharekhanConnect import SharekhanConnect
import requests
from sqlalchemy.orm import Session

from equities import _inr_to_jpy_rate
from models import WealthAsset
from networth import (
    create_or_update_snapshot,
    get_current_user_id,
    get_db,
)


router = APIRouter(prefix="/equities/sharekhan", tags=["Indian Equities"])

_SHAREKHAN_LOGIN_URL = "https://api.sharekhan.com/skapi/auth/login.html"
_STATE_TTL = timedelta(minutes=10)
_pending_states: dict[str, tuple[int, datetime]] = {}
_user_sessions: dict[int, dict[str, str]] = {}
_session_lock = Lock()
SHAREKHAN_INSTITUTION = "Sharekhan"
SHAREKHAN_SOURCE_TYPE = "api"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
QUOTE_TIMEOUT_SECONDS = 5


def _setting(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{name} is not configured on the backend",
        )
    return value


def _find_string(payload: Any, names: set[str]) -> str | None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key.lower() in names and isinstance(value, (str, int)):
                text = str(value).strip()
                if text:
                    return text
        for value in payload.values():
            result = _find_string(value, names)
            if result:
                return result
    elif isinstance(payload, list):
        for value in payload:
            result = _find_string(value, names)
            if result:
                return result
    return None


def _canonical_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _normalize_request_token(token: str) -> str:
    """Restore query-decoded Base64 before the Sharekhan SDK decrypts it."""
    normalized = unquote(token).strip().replace(" ", "+")
    return normalized + ("=" * (-len(normalized) % 4))


def _number(value: Any, default: float = 0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("₹", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return default
    return default


def _value(item: dict[str, Any], *aliases: str) -> Any:
    normalized = {_canonical_key(str(key)): value for key, value in item.items()}
    for alias in aliases:
        key = _canonical_key(alias)
        if key in normalized and normalized[key] not in (None, ""):
            return normalized[key]
    return None


_QUANTITY_FIELDS = (
    "quantity", "qty", "totalQty", "holdingQty", "freeQty", "dpQty",
    "balanceQty", "totalQuantity", "netQty", "aval", "avlQty",
    "availableQty", "investmentQty",
)


def _looks_like_holding(item: dict[str, Any]) -> bool:
    return _value(item, *_QUANTITY_FIELDS) is not None and _value(
        item,
        "companyName", "scripName", "tradingSymbol", "symbol",
        "securityName", "displayName", "scrip", "scripCode", "name", "isin",
    ) is not None


def _holding_rows(payload: Any) -> list[dict[str, Any]]:
    """Find the holdings array across known and legacy Sharekhan envelopes."""
    candidates: list[list[dict[str, Any]]] = []

    def visit(value: Any) -> None:
        if isinstance(value, list):
            rows = [row for row in value if isinstance(row, dict)]
            if rows:
                candidates.append(rows)
            for row in value:
                visit(row)
        elif isinstance(value, dict):
            for child in value.values():
                visit(child)

    visit(payload)
    if not candidates:
        return []
    return max(
        candidates,
        key=lambda rows: sum(1 for row in rows if _looks_like_holding(row)),
    )


def _normalize_holding(item: dict[str, Any]) -> dict[str, Any] | None:
    quantity = _number(_value(item, *_QUANTITY_FIELDS))
    if quantity == 0:
        return None

    average_price = _number(
        _value(
            item,
            "averagePrice", "avgPrice", "costPrice", "buyAvgPrice",
            "purchasePrice", "averageCost", "holdPrice", "buyPrice",
        )
    )
    last_price = _number(
        _value(
            item,
            "ltp", "lastPrice", "lastTradedPrice", "closingPrice",
            "closePrice", "marketPrice", "currentPrice", "nsePrice",
            "nseLtp", "bseLtp", "mktPrice",
        )
    )
    invested_value = _number(
        _value(
            item,
            "investedValue", "costValue", "investmentValue", "holdValue",
            "buyValue",
        )
    ) or quantity * average_price
    current_value = _number(
        _value(
            item,
            "marketValue", "currentValue", "valuation", "holdingValue",
            "mktValue",
        )
    )
    live_price_available = bool(last_price or current_value)
    if not current_value and last_price:
        current_value = quantity * last_price
    if not last_price and current_value and quantity:
        last_price = current_value / quantity
    if not current_value:
        # The Sharekhan holdings endpoint may omit quotes. Preserve a usable,
        # explicitly-labelled cost-basis estimate instead of inventing an LTP.
        current_value = invested_value

    gain_loss = current_value - invested_value
    return {
        "name": str(
            _value(
                item,
                "companyName", "scripName", "securityName", "displayName",
                "tradingSymbol", "symbol", "scrip", "scripCode", "name", "isin",
            )
            or "Unknown security"
        ),
        "symbol": _value(
            item, "tradingSymbol", "symbol", "scrip", "scripCode", "name"
        ),
        "exchange": _value(item, "exchange", "exchangeCode"),
        "isin": _value(item, "isin", "isinCode"),
        "quantity": round(quantity, 6),
        "average_price": round(average_price, 4),
        "last_price": round(last_price, 4) if live_price_available else None,
        "invested_value": round(invested_value, 2),
        "current_value": round(current_value, 2),
        "gain_loss": round(gain_loss, 2),
        "gain_loss_percentage": round(
            gain_loss / invested_value * 100 if invested_value else 0,
            2,
        ),
        "live_price_available": live_price_available,
        "price_source": "Sharekhan" if live_price_available else None,
        "currency": "INR",
    }


def _yahoo_symbol(symbol: Any, exchange: Any) -> str | None:
    text = str(symbol or "").strip().upper()
    if not text:
        return None
    if text.endswith((".NS", ".BO")):
        return text
    exchange_text = str(exchange or "NSE").strip().upper()
    suffix = ".BO" if exchange_text in {"BSE", "B"} else ".NS"
    return f"{text}{suffix}"


def _fetch_yahoo_quote(symbol: str) -> tuple[float | None, int | None]:
    """Fetch a delayed exchange quote without making the portfolio request fail."""
    try:
        response = requests.get(
            YAHOO_CHART_URL.format(symbol=quote(symbol, safe=".")),
            params={"interval": "1d", "range": "1d"},
            headers={"User-Agent": "AI-Finance-MVP/1.0"},
            timeout=QUOTE_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        result = response.json().get("chart", {}).get("result") or []
        if not result:
            return None, None
        meta = result[0].get("meta") or {}
        price = _number(meta.get("regularMarketPrice"))
        timestamp = meta.get("regularMarketTime")
        return (price if price > 0 else None), (
            int(timestamp) if isinstance(timestamp, (int, float)) else None
        )
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return None, None


def _apply_market_quotes(holdings: list[dict[str, Any]]) -> datetime | None:
    """Fill missing Sharekhan prices using delayed NSE/BSE market quotes."""
    targets: dict[str, list[dict[str, Any]]] = {}
    for holding in holdings:
        if holding["live_price_available"]:
            continue
        symbol = _yahoo_symbol(holding.get("symbol"), holding.get("exchange"))
        if symbol:
            targets.setdefault(symbol, []).append(holding)

    if not targets:
        return None

    latest_timestamp: int | None = None
    worker_count = min(6, len(targets))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(_fetch_yahoo_quote, symbol): symbol
            for symbol in targets
        }
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                price, timestamp = future.result()
            except Exception:
                continue
            if price is None:
                continue
            if timestamp is not None:
                latest_timestamp = max(latest_timestamp or timestamp, timestamp)
            for holding in targets[symbol]:
                invested = holding["invested_value"]
                current = holding["quantity"] * price
                gain_loss = current - invested
                holding.update(
                    last_price=round(price, 4),
                    current_value=round(current, 2),
                    gain_loss=round(gain_loss, 2),
                    gain_loss_percentage=round(
                        gain_loss / invested * 100 if invested else 0,
                        2,
                    ),
                    live_price_available=True,
                    price_source="Yahoo Finance (delayed NSE/BSE quote)",
                )

    return (
        datetime.utcfromtimestamp(latest_timestamp)
        if latest_timestamp is not None
        else None
    )


def _session_for(user_id: int) -> dict[str, str]:
    with _session_lock:
        session = _user_sessions.get(user_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Sharekhan is not connected. Start the connection again.",
        )
    return session


def _resolve_customer_id(session: dict[str, str], supplied: str | None) -> str:
    customer_id = (supplied or session.get("customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Sharekhan did not return the customer ID. Enter your Sharekhan "
                "customer ID once on the dashboard."
            ),
        )
    if supplied:
        session["customer_id"] = customer_id
    return customer_id


def _sharekhan_response(user_id: int, customer_id: str | None = None) -> tuple[str, Any]:
    session = _session_for(user_id)
    resolved_customer_id = _resolve_customer_id(session, customer_id)
    try:
        client = SharekhanConnect(
            api_key=_setting("SHAREKHAN_API_KEY"),
            access_token=session["access_token"],
            vendor_key=os.getenv("SHAREKHAN_VENDOR_KEY", "").strip() or None,
        )
        response = client.holdings(resolved_customer_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Sharekhan holdings request failed: {str(exc)[:250]}",
        ) from exc
    return resolved_customer_id, response


def _portfolio(user_id: int, customer_id: str | None = None) -> dict[str, Any]:
    resolved_customer_id, response = _sharekhan_response(user_id, customer_id)
    rows = _holding_rows(response)
    holdings = [holding for row in rows if (holding := _normalize_holding(row))]
    if rows and not holdings:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                "Sharekhan returned holdings, but their fields were not recognized. "
                "Use the raw holdings endpoint to inspect the response format."
            ),
        )

    market_price_as_of = _apply_market_quotes(holdings)
    total_invested = sum(item["invested_value"] for item in holdings)
    total_current = sum(item["current_value"] for item in holdings)
    total_gain_loss = total_current - total_invested
    quoted_count = sum(1 for item in holdings if item["live_price_available"])
    fx_rate, fx_rate_date = _inr_to_jpy_rate()
    return {
        "broker": SHAREKHAN_INSTITUTION,
        "customer_id": resolved_customer_id,
        "currency": "INR",
        "base_currency": "JPY",
        "holding_count": len(holdings),
        "quoted_holding_count": quoted_count,
        "valuation_is_estimated": quoted_count < len(holdings),
        "price_source": (
            "Yahoo Finance delayed NSE/BSE quotes with Sharekhan fallback"
            if quoted_count
            else "Sharekhan cost basis"
        ),
        "total_invested_value": round(total_invested, 2),
        "total_current_value": round(total_current, 2),
        "total_gain_loss": round(total_gain_loss, 2),
        "total_gain_loss_percentage": round(
            total_gain_loss / total_invested * 100 if total_invested else 0,
            2,
        ),
        "inr_to_jpy_rate": round(fx_rate, 6),
        "fx_rate_date": fx_rate_date,
        "total_invested_value_jpy": round(total_invested * fx_rate, 2),
        "total_current_value_jpy": round(total_current * fx_rate, 2),
        "total_gain_loss_jpy": round(total_gain_loss * fx_rate, 2),
        "price_as_of": market_price_as_of or datetime.utcnow(),
        "holdings": holdings,
    }


@router.get("/connect")
def connect_sharekhan(user_id: int = Depends(get_current_user_id)):
    api_key = _setting("SHAREKHAN_API_KEY")
    state_key = secrets.token_urlsafe(32)

    with _session_lock:
        now = datetime.utcnow()
        expired = [
            key
            for key, (_, created_at) in _pending_states.items()
            if now - created_at > _STATE_TTL
        ]
        for key in expired:
            _pending_states.pop(key, None)
        _pending_states[state_key] = (user_id, now)

    login_url = (
        f"{_SHAREKHAN_LOGIN_URL}?api_key={quote(api_key)}"
        f"&state={quote(state_key)}"
    )
    vendor_key = os.getenv("SHAREKHAN_VENDOR_KEY", "").strip()
    version_id = os.getenv("SHAREKHAN_VERSION_ID", "").strip()
    if vendor_key:
        login_url += f"&vendor_key={quote(vendor_key)}"
    if version_id:
        login_url += f"&version_id={quote(version_id)}"
    return {"broker": "Sharekhan", "login_url": login_url}


@router.get("/callback", response_class=RedirectResponse)
def sharekhan_callback(
    request_token: str | None = Query(default=None, alias="requestToken"),
    request_token_snake: str | None = Query(default=None, alias="request_token"),
    state_key: str | None = Query(default=None, alias="state"),
):
    token = request_token or request_token_snake
    if not token or not state_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Sharekhan callback is missing request token or state",
        )

    with _session_lock:
        pending = _pending_states.pop(state_key, None)
    if not pending:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Sharekhan connection request is invalid or expired",
        )

    user_id, created_at = pending
    if datetime.utcnow() - created_at > _STATE_TTL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Sharekhan connection request has expired",
        )

    api_key = _setting("SHAREKHAN_API_KEY")
    secret_key = _setting("SHAREKHAN_SECURE_KEY")
    vendor_key = os.getenv("SHAREKHAN_VENDOR_KEY", "").strip() or None
    version_id = os.getenv("SHAREKHAN_VERSION_ID", "").strip() or None

    try:
        client = SharekhanConnect(api_key=api_key)
        token = _normalize_request_token(token)
        if version_id:
            encrypted_token = client.generate_session(token, secret_key)
        else:
            encrypted_token = client.generate_session_without_versionId(
                token, secret_key
            )
        response = client.get_access_token(
            api_key,
            encrypted_token,
            state_key,
            vendorkey=vendor_key,
            versionId=version_id,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Sharekhan token exchange failed: {str(exc)[:250]}",
        ) from exc

    access_token = _find_string(
        response,
        {"accesstoken", "access_token", "token", "jwt"},
    )
    customer_id = _find_string(
        response,
        {"customerid", "customer_id", "userid", "user_id", "clientid", "client_id"},
    )
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Sharekhan did not return a usable access token",
        )

    with _session_lock:
        _user_sessions[user_id] = {
            "access_token": access_token,
            "customer_id": customer_id or "",
        }

    frontend_url = os.getenv(
        "SHAREKHAN_FRONTEND_URL", "http://localhost:3000"
    ).rstrip("/")
    return RedirectResponse(
        url=f"{frontend_url}?sharekhan=connected",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/status")
def sharekhan_status(user_id: int = Depends(get_current_user_id)):
    with _session_lock:
        session = _user_sessions.get(user_id)
    return {
        "broker": "Sharekhan",
        "connected": bool(session),
        "customer_id_available": bool(session and session.get("customer_id")),
    }


@router.get("/holdings/raw")
def get_sharekhan_holdings_raw(
    customer_id: str | None = Query(default=None),
    user_id: int = Depends(get_current_user_id),
):
    resolved_customer_id, response = _sharekhan_response(user_id, customer_id)

    return {
        "broker": "Sharekhan",
        "customer_id": resolved_customer_id,
        "raw": response,
    }


@router.get("/holdings")
def get_sharekhan_holdings(
    customer_id: str | None = Query(default=None),
    user_id: int = Depends(get_current_user_id),
):
    return _portfolio(user_id, customer_id)


@router.post("/sync")
def sync_sharekhan_equity(
    customer_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    portfolio = _portfolio(user_id, customer_id)
    asset = (
        db.query(WealthAsset)
        .filter(
            WealthAsset.user_id == user_id,
            WealthAsset.institution == SHAREKHAN_INSTITUTION,
            WealthAsset.source_type == SHAREKHAN_SOURCE_TYPE,
        )
        .first()
    )
    valuation_label = (
        "partly estimated at cost because some market quotes were unavailable"
        if portfolio["valuation_is_estimated"]
        else f"valued using {portfolio['price_source']}"
    )
    note = (
        f"Sharekhan: INR {portfolio['total_current_value']:,.2f} current value; "
        f"INR {portfolio['total_invested_value']:,.2f} invested; {valuation_label}; "
        f"converted at 1 INR = {portfolio['inr_to_jpy_rate']} JPY "
        f"(ECB {portfolio['fx_rate_date']}); {portfolio['holding_count']} holdings "
        f"synchronized at {datetime.utcnow().isoformat()}Z"
    )
    if asset is None:
        asset = WealthAsset(
            user_id=user_id,
            category="Equity",
            asset_name="Sharekhan Equity Portfolio",
            institution=SHAREKHAN_INSTITUTION,
            currency="JPY",
            source_type=SHAREKHAN_SOURCE_TYPE,
            current_value=portfolio["total_current_value_jpy"],
            invested_value=portfolio["total_invested_value_jpy"],
            notes=note,
        )
        db.add(asset)
    else:
        asset.current_value = portfolio["total_current_value_jpy"]
        asset.invested_value = portfolio["total_invested_value_jpy"]
        asset.currency = "JPY"
        asset.notes = note
        asset.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(asset)
    create_or_update_snapshot(db, user_id)
    return {
        **portfolio,
        "asset_id": asset.id,
        "synced_at": datetime.utcnow(),
    }


@router.delete("/disconnect")
def disconnect_sharekhan(user_id: int = Depends(get_current_user_id)):
    with _session_lock:
        removed = _user_sessions.pop(user_id, None) is not None
    return {"broker": "Sharekhan", "disconnected": removed}
