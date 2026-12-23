"""Personal, localhost-only bridge between ThetaForge and IBKR paper trading."""
import os
import asyncio
import hmac
import json
import math
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from ib_insync import IB, Bag, ComboLeg, FuturesOption, LimitOrder, Option, ScannerSubscription, Stock
import ib_insync.connection as ib_connection


HOST = os.getenv("IBKR_HOST", "127.0.0.1")
PAPER_PORT = int(os.getenv("IBKR_PAPER_PORT", "4002"))
CLIENT_ID = int(os.getenv("IBKR_BRIDGE_CLIENT_ID", "17"))
ACCESS_TOKEN = os.getenv("BRIDGE_ACCESS_TOKEN", "")
PAPER_ONLY = os.getenv("PAPER_TRADING_ONLY", "true").lower() == "true"
DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
PAPER_ORDER_LEDGER_FILE = os.path.join(DATA_DIR, "paper_order_ledger.json")
# Do not construct IB() at import time. On Windows uvicorn creates its running
# asyncio loop after importing this module; an IB instance created too early can
# retain a Future from that old loop ("attached to a different loop").
ib: IB | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Create and dispose the IB client on uvicorn's active event loop."""
    global ib
    # ib_insync 0.9.x asks the event-loop policy for a loop when opening its
    # socket. With Python 3.12 on Windows that policy can return a different
    # Proactor loop from the one running FastAPI, producing an
    # "_OverlappedFuture ... attached to a different loop" error. Always use
    # the loop currently executing this request/application instead.
    ib_connection.getLoop = asyncio.get_running_loop
    ib = IB()
    _ensure_order_ledger()
    try:
        yield
    finally:
        if ib and ib.isConnected():
            ib.disconnect()
        ib = None


app = FastAPI(title="ThetaForge Local IBKR Bridge", version="0.3.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://thetaforge-terminal.pages.dev",
    ],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-ThetaForge-Bridge-Token"],
    allow_private_network=True,
)


@app.middleware("http")
async def allow_private_network_dashboard(request, call_next):
    """Permit the authenticated GitHub dashboard to call this localhost API.

    Chromium browsers send a Private Network Access preflight when an HTTPS page
    reaches a loopback HTTP service. This header is required for that local-only
    connection and does not expose the Bridge to the public internet.
    """
    response = await call_next(request)
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


class OptionQuoteLeg(BaseModel):
    symbol: str = Field(min_length=1, max_length=12)
    expiry: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    strike: float = Field(gt=0)
    right: Literal["C", "P"]
    # "FOP" = CME micro futures option (MES/MNQ only, see
    # ALLOWED_FUTURES_OPTION_ROOTS); the trading class names the series.
    sec_type: Literal["OPT", "FOP"] = "OPT"
    trading_class: str | None = Field(default=None, max_length=12)


class OptionQuoteRequest(BaseModel):
    legs: list[OptionQuoteLeg] = Field(min_length=1, max_length=12)


class ComboOrderLeg(OptionQuoteLeg):
    action: Literal["BUY", "SELL"]


class PaperComboOrder(BaseModel):
    """An Advisor structure submitted to the paper-only IBKR Bridge."""
    legs: list[ComboOrderLeg] = Field(min_length=1, max_length=4)
    quantity: int = Field(default=1, gt=0, le=10)
    capital_limit: float = Field(gt=0)
    recommendation_id: str | None = Field(default=None, max_length=120)
    strategy: str | None = Field(default=None, max_length=80)
    conditions: dict[str, Any] | None = Field(default=None)
    # Capital bucket this order belongs to (see BUCKET_STARTING_CAPITAL).
    bucket: Literal["algo_trader", "infinity_1k"] = "algo_trader"


class CloseComboRequest(BaseModel):
    """Close an open paper position by referencing its entry ledger id.

    The Bridge mirrors the parent record's own legs (reversing each action), so
    a caller can never mismatch the structure. No new capital is reserved for a
    close; the parent's reservation is released once the close order is placed.
    """
    ledger_id: str = Field(min_length=1, max_length=80)
    reason: str = Field(default="managed_exit", min_length=1, max_length=80)
    capital_limit: float = Field(gt=0)


class PaperStockOrder(BaseModel):
    """A long-only paper stock/ETF buy submitted to the Bridge.

    Long stock is the ONLY equity side this Bridge accepts: short stock is
    undefined risk, so it is rejected outright. The stop price defines the
    position's risk (shares x (entry - stop)) for the weekly capital
    reservation; the Bridge independently re-verifies IBKR quotes (live
    preferred, frozen/delayed accepted) before placing the order.
    """
    symbol: str = Field(min_length=1, max_length=12)
    shares: int = Field(gt=0, le=10000)
    capital_limit: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    target_price: float | None = Field(default=None, gt=0)
    recommendation_id: str | None = Field(default=None, max_length=120)
    strategy: str | None = Field(default=None, max_length=80)
    conditions: dict[str, Any] | None = Field(default=None)
    # Capital bucket this order belongs to (see BUCKET_STARTING_CAPITAL).
    bucket: Literal["algo_trader", "infinity_1k"] = "algo_trader"


class CloseStockRequest(BaseModel):
    """Close a long equity paper position by referencing its entry ledger id."""
    ledger_id: str = Field(min_length=1, max_length=80)
    reason: str = Field(default="managed_exit", min_length=1, max_length=80)
    capital_limit: float = Field(gt=0)


class PositionMetaUpdate(BaseModel):
    """Metadata-only update on an equity entry: the trailing-stop anchor."""
    ledger_id: str = Field(min_length=1, max_length=80)
    highest_high: float = Field(gt=0)


# CME micro equity-index futures whose options the Bridge will trade -- as
# defined-risk spreads and condors only. A single short futures option is a
# margined naked position, never cash-secured, so single-leg FOP orders are
# refused outright. The contract multiplier always comes from IBKR's own
# qualified contract (MES 5, MNQ 2), never from the caller.
ALLOWED_FUTURES_OPTION_ROOTS = {"MES": "CME", "MNQ": "CME"}


def _option_contract(leg: "OptionQuoteLeg"):
    expiry = leg.expiry.replace("-", "")
    if leg.sec_type == "FOP":
        exchange = ALLOWED_FUTURES_OPTION_ROOTS.get(leg.symbol.upper())
        if exchange is None:
            raise HTTPException(status_code=422, detail="Futures options are limited to MES and MNQ")
        return FuturesOption(leg.symbol.upper(), expiry, leg.strike, leg.right, exchange,
                             tradingClass=leg.trading_class or "")
    return Option(leg.symbol.upper(), expiry, leg.strike, leg.right, "SMART")


def _contract_multiplier(qualified) -> int:
    """The one multiplier for a structure, from IBKR's qualified contracts."""
    multipliers = {int(float(getattr(contract, "multiplier", 0) or 100)) for contract in qualified}
    if len(multipliers) != 1:
        raise HTTPException(status_code=422, detail="Legs carry different contract multipliers")
    return multipliers.pop()


def _combo_exchange(legs) -> str:
    sec_types = {leg.sec_type for leg in legs}
    if len(sec_types) != 1:
        raise HTTPException(status_code=422, detail="Cannot mix equity options and futures options in one order")
    if sec_types.pop() == "FOP":
        roots = {leg.symbol.upper() for leg in legs}
        if len(roots) != 1 or not roots <= ALLOWED_FUTURES_OPTION_ROOTS.keys():
            raise HTTPException(status_code=422, detail="Futures options are limited to MES and MNQ, one root per order")
        return ALLOWED_FUTURES_OPTION_ROOTS[roots.pop()]
    return "SMART"


RESERVING_ORDER_STATUSES = {
    "ApiPending", "PendingSubmit", "PreSubmitted", "Submitted",
    "PendingCancel", "Filled", "Unknown",
}
TERMINAL_ORDER_STATUSES = {"ApiCancelled", "Cancelled", "Inactive"}
WORKING_ORDER_STATUSES = {"ApiPending", "PendingSubmit", "PreSubmitted", "Submitted"}
NEW_YORK = ZoneInfo("America/New_York")

# Every order this Bridge places is a DAY limit. The paper account only has
# delayed (15-min) stock quotes, so a limit pinned to the snapshot ask/bid
# often sat on the wrong side of the real market and expired unfilled (24 of
# 48 Oct-2026 entries) — and a stop-loss SELL in a falling market almost never
# fills at a 15-minute-old bid. A small marketable buffer on non-live quotes
# makes fills near-certain while still capping the price paid/received.
STALE_QUOTE_LIMIT_BUFFER_PCT = 0.005


def _marketable_limit(price: float, side: str, quote_quality: str) -> float:
    """Limit price for a DAY order: the quote itself when live, otherwise a
    buffer through it (BUY above the ask, SELL below the bid)."""
    if quote_quality == "live":
        return round(price, 2)
    factor = 1 + STALE_QUOTE_LIMIT_BUFFER_PCT if side == "BUY" else 1 - STALE_QUOTE_LIMIT_BUFFER_PCT
    return round(price * factor, 2)


def _new_york_date(iso_timestamp: str | None):
    try:
        moment = datetime.fromisoformat(str(iso_timestamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(NEW_YORK).date()


def _reconcile_lapsed_orders(records: list[dict[str, Any]], today_ny) -> bool:
    """Resolve ledger states IBKR will never report again. Returns changed.

    1. A DAY order still recorded as working from an EARLIER New York session
       has expired: IBKR stops reporting it after the session, so its last-seen
       "Submitted" froze in the ledger forever, reserving capital and (before
       the executor fix) hiding the name from the duplicate guard. Unfilled ->
       Inactive; partially filled -> Filled at the filled quantity.
    2. A closing order that ended without a fill must not keep its parent
       marked closed: both close endpoints set closed_by at submission, so a
       stop-loss sell that expired unfilled left the position held at IBKR but
       invisible to the exit manager, with a phantom realized P&L in the journal.
    """
    changed = False
    by_id = {str(record.get("id")): record for record in records}
    for record in records:
        status = str(record.get("status", ""))
        submitted_day = _new_york_date(record.get("submitted_at"))
        if status in WORKING_ORDER_STATUSES and submitted_day and submitted_day < today_ny:
            filled = float(record.get("filled", 0) or 0)
            if filled > 0:
                record.update({"status": "Filled", "quantity": filled, "remaining": 0.0})
            else:
                record["status"] = "Inactive"
            record["error_message"] = "DAY order lapsed at the session close (resolved by the Bridge)"
            record["updated_at"] = datetime.now(timezone.utc).isoformat()
            status = record["status"]
            changed = True
        if record.get("close_of") and status in TERMINAL_ORDER_STATUSES \
                and float(record.get("filled", 0) or 0) <= 0 and not record.get("unlinked"):
            parent = by_id.get(str(record.get("close_of")))
            if parent is not None and parent.get("closed_by") == record.get("id"):
                parent.pop("closed_by", None)
                parent.pop("closed_at", None)
                parent["updated_at"] = datetime.now(timezone.utc).isoformat()
            record["unlinked"] = True
            changed = True
    return changed


def _ensure_order_ledger() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(PAPER_ORDER_LEDGER_FILE):
        _write_order_ledger([])


def _read_order_ledger() -> list[dict[str, Any]]:
    _ensure_order_ledger()
    try:
        with open(PAPER_ORDER_LEDGER_FILE, "r", encoding="utf-8") as handle:
            value = json.load(handle)
            return value if isinstance(value, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _write_order_ledger(records: list[dict[str, Any]]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    temporary = f"{PAPER_ORDER_LEDGER_FILE}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(records, handle, indent=2)
    os.replace(temporary, PAPER_ORDER_LEDGER_FILE)


def _current_week_key(moment: datetime | None = None) -> str:
    current = moment or datetime.now(timezone.utc)
    year, week, _ = current.isocalendar()
    return f"{year}-W{week:02d}"


# Capital buckets sharing the one paper account and the one ledger.
# "algo_trader" is the original book, budgeted by the caller's weekly
# capital_limit. A bucket listed here is an account of its own: its equity is
# its starting capital plus its own realized P&L (so it compounds), and its
# open risk may never exceed that equity -- the Bridge, not the caller, holds
# this limit. "$1000 to Infinity" started 2026-11-05.
BUCKET_STARTING_CAPITAL = {"infinity_1k": 1000.0}
DEFAULT_BUCKET = "algo_trader"


def _bucket_of(record: dict[str, Any]) -> str:
    return str(record.get("bucket") or DEFAULT_BUCKET)


def _bucket_state(records: list[dict[str, Any]], bucket: str) -> dict[str, Any]:
    """Equity, realized P&L, open risk and available risk for one bucket."""
    mine = [record for record in records if _bucket_of(record) == bucket]
    realized = sum(
        float(record.get("realized_pnl", 0) or 0)
        for record in mine
        if record.get("close_of") and record.get("status") == "Filled"
    )
    open_risk = sum(
        float(record.get("max_loss_total", 0) or 0)
        for record in mine
        if not record.get("close_of") and not record.get("closed_by")
        and record.get("status", "Unknown") in RESERVING_ORDER_STATUSES
    )
    start = BUCKET_STARTING_CAPITAL.get(bucket)
    equity = (start + realized) if start is not None else None
    return {
        "bucket": bucket,
        "starting_capital": start,
        "realized_pnl": round(realized, 2),
        "equity": round(equity, 2) if equity is not None else None,
        "open_risk": round(open_risk, 2),
        "available": round(max(equity - open_risk, 0.0), 2) if equity is not None else None,
        "open_positions": sum(
            1 for record in mine
            if not record.get("close_of") and not record.get("closed_by")
            and float(record.get("filled", 0) or 0) > 0
        ),
    }


def _check_bucket_capital(records: list[dict[str, Any]], bucket: str, total_risk: float,
                          capital_limit: float) -> None:
    """Raise 422 when this order would breach its bucket's limit.

    Self-funded buckets check open risk against their own equity; the default
    book keeps the weekly reservation against the caller's capital_limit,
    counting only its own records.
    """
    if bucket in BUCKET_STARTING_CAPITAL:
        state = _bucket_state(records, bucket)
        if state["open_risk"] + total_risk > state["equity"]:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Bucket {bucket}: open risk ${state['open_risk']:.2f} plus this order's "
                    f"${total_risk:.2f} exceeds its ${state['equity']:.2f} equity"
                ),
            )
        return
    capital_reserved = _reserved_capital(records, bucket=bucket)
    if capital_reserved + total_risk > capital_limit:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Weekly reserved capital ${capital_reserved:.2f} plus this order's "
                f"${total_risk:.2f} maximum loss exceeds the ${capital_limit:.2f} limit"
            ),
        )


def _reserved_capital(records: list[dict[str, Any]], week_key: str | None = None,
                      bucket: str | None = None) -> float:
    selected_week = week_key or _current_week_key()
    return round(sum(
        float(record.get("max_loss_total", 0) or 0)
        for record in records
        if record.get("week_key") == selected_week
        and (bucket is None or _bucket_of(record) == bucket)
        and record.get("status", "Unknown") in RESERVING_ORDER_STATUSES
        and not record.get("closed_by")
        and not record.get("close_of")
    ), 2)


def _sym_str_same(record: dict[str, Any], contract: Any) -> bool:
    """Identity guard: does this IB contract plausibly belong to the record?

    IB orderIds are session-scoped (they reset on every gateway restart), so
    a numeric match alone can silently pair an old ledger record with a
    different order placed after a reconnect. Comparing the underlying
    symbol (and asset class for equity records) makes that mis-association
    impossible in practice.
    """
    if contract is None:
        return False
    symbol = str(record.get("symbol", "") or "").upper()
    if not symbol or str(getattr(contract, "symbol", "") or "").upper() != symbol:
        return False
    if record.get("asset_class") == "equity":
        return str(getattr(contract, "secType", "") or "").upper() == "STK"
    return True


def _max_wing_width(legs: list[dict[str, Any]]) -> float | None:
    """Widest same-right strike distance between a sold and a bought leg."""
    widths = [
        abs(float(sold["strike"]) - float(bought["strike"]))
        for sold in legs if sold.get("action") == "SELL"
        for bought in legs if bought.get("action") == "BUY" and bought.get("right") == sold.get("right")
    ]
    return max(widths) if widths else None


def _option_close_pnl(parent: dict[str, Any], close: dict[str, Any], fill_price: float, filled: float) -> float:
    """Realized P&L of an option close from its fill.

    Ledger prices are per unit of the underlying. The close BUYs the mirrored
    structure, so its average fill is what was paid per unit (negative when a
    bought spread is sold for a credit); the entry's net credit is negative
    for a debit. Dollars = (entry credit - close cost) x multiplier x qty.
    """
    multiplier = float(close.get("multiplier") or parent.get("multiplier") or 100)
    entry_credit = float(parent.get("net_credit", 0) or 0)
    return round((entry_credit - fill_price) * multiplier * filled, 2)


def _sync_order_ledger() -> list[dict[str, Any]]:
    records = _read_order_ledger()
    if ib is None or not ib.isConnected():
        return records
    # Prefer the stable identities the Bridge stamped on each order at
    # placement time: orderRef carries the ledger id (unique per record),
    # permId is assigned by IBKR and survives gateway restarts. The bare
    # orderId is only a fallback for records that must still live in the
    # current session, and never overrides the symbol guard.
    trades_by_ref = {
        str(trade.order.orderRef): trade
        for trade in ib.trades()
        if getattr(trade.order, "orderRef", None)
    }
    changed = False
    for record in records:
        trade = trades_by_ref.get(str(record.get("id")))
        if trade is None:
            perm_id = record.get("ibkr_perm_id")
            if perm_id:
                trade = next(
                    (
                        item for item in ib.trades()
                        if int(getattr(item.order, "permId", 0) or 0) == int(perm_id)
                        and _sym_str_same(record, item.contract)
                    ),
                    None,
                )
            elif record.get("ibkr_order_id") is not None:
                candidate = next(
                    (
                        item for item in ib.trades()
                        if int(item.order.orderId) == int(record["ibkr_order_id"])
                        and _sym_str_same(record, item.contract)
                    ),
                    None,
                )
                # A legacy record (placed before orderRef stamping) must only
                # match while its order is still live in THIS session and the
                # candidate carries no other record's stamp. Stale records from
                # prior sessions are left untouched instead of adopting the new
                # session's colliding order ids.
                if candidate is not None and getattr(candidate.order, "orderRef", None):
                    continue
                trade = candidate
        if trade is None:
            continue
        contract = trade.contract
        if not _sym_str_same(record, contract):
            continue
        perm_now = int(getattr(trade.order, "permId", 0) or 0)
        status = str(trade.orderStatus.status or "Unknown")
        filled = float(trade.orderStatus.filled or 0)
        remaining = float(trade.orderStatus.remaining or 0)
        average = float(trade.orderStatus.avgFillPrice or 0)
        # Fills are monotonic. After a Gateway restart IBKR replays the
        # session's completed orders with an EMPTY fill block (filled 0, avg
        # 0); copying that over the record erased real fills (Nov 5 2026: five
        # open stock positions went invisible to the manager and the journal).
        recorded_fill = float(record.get("filled", 0) or 0)
        if filled < recorded_fill:
            filled = recorded_fill
            remaining = float(record.get("remaining", 0) or 0)
        if average <= 0 < float(record.get("average_fill_price", 0) or 0):
            average = float(record["average_fill_price"])
        update = {
            "status": status,
            "filled": filled,
            "remaining": remaining,
            "average_fill_price": average,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if perm_now and perm_now != int(record.get("ibkr_perm_id", 0) or 0):
            update["ibkr_perm_id"] = perm_now
        # Book a close's realized P&L from its actual fill, not the limit it
        # was submitted at. The limit is a marketable worst case: at the open a
        # 1-wide HOOD call spread was closed with a 1.40 limit and filled at
        # 0.08, so the limit-based -$115 was really a +$17 win (Nov 6 2026).
        if record.get("close_of") and update["filled"] > 0:
            parent = next((item for item in records if item.get("id") == record.get("close_of")), None)
            if record.get("asset_class") == "equity":
                basis = float((parent or {}).get("average_fill_price") or (parent or {}).get("entry_price") or 0)
                if basis > 0 and update["average_fill_price"] > 0:
                    update["realized_pnl"] = round((update["average_fill_price"] - basis) * update["filled"], 2)
            elif parent is not None and update["average_fill_price"] != 0:
                update["realized_pnl"] = _option_close_pnl(parent, record, update["average_fill_price"], update["filled"])
        if any(record.get(key) != value for key, value in update.items()):
            record.update(update)
            changed = True
    if _reconcile_lapsed_orders(records, datetime.now(NEW_YORK).date()):
        changed = True
    if changed:
        _write_order_ledger(records)
    return records


async def require_access_token(x_thetaforge_bridge_token: str | None = Header(default=None)) -> None:
    """Authenticate a Bridge request.

    This fails closed. An unset token previously disabled authentication
    silently, which left the order endpoints reachable by anything able to
    address loopback. The comparison is constant-time so that a token cannot be
    recovered by measuring response latency.
    """
    if not ACCESS_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="BRIDGE_ACCESS_TOKEN is not configured. Set it in .env and restart the Bridge.",
        )
    if not hmac.compare_digest(x_thetaforge_bridge_token or "", ACCESS_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid or missing Bridge access token")


async def ensure_connected() -> None:
    if not PAPER_ONLY or PAPER_PORT not in {4002, 7497}:
        raise HTTPException(status_code=503, detail="Bridge is locked to IBKR paper-trading ports only")
    client = ib
    if client is None:
        raise HTTPException(status_code=503, detail="Bridge is still starting; retry in a moment")
    if not client.isConnected():
        try:
            await client.connectAsync(HOST, PAPER_PORT, clientId=CLIENT_ID, timeout=8)
            accounts = client.managedAccounts()
            if not any(account.upper().startswith("DU") for account in accounts):
                client.disconnect()
                raise HTTPException(status_code=503, detail="Connected IBKR session is not a paper account")
        except Exception as error:
            if isinstance(error, HTTPException):
                raise
            raise HTTPException(status_code=503, detail=f"Paper TWS/IB Gateway is unavailable: {error}") from error


@app.get("/health")
async def health():
    return {"mode": "paper_only", "connected": bool(ib and ib.isConnected()), "host": HOST, "port": PAPER_PORT}


@app.get("/")
async def root():
    return {
        "service": "ThetaForge Local IBKR Bridge",
        "mode": "paper_only",
        "status_url": "/health",
        "message": "API service only. Use the ThetaForge dashboard for the trading interface.",
    }


@app.post("/connect")
async def connect(_: None = Depends(require_access_token)):
    await ensure_connected()
    return {"mode": "paper_only", "connected": True}


@app.get("/positions")
async def positions(_: None = Depends(require_access_token)):
    await ensure_connected()
    assert ib is not None
    return [
        {
            "id": str(item.contract.conId or f"{item.contract.symbol}-{item.contract.localSymbol}"),
            "symbol": item.contract.symbol,
            "position": item.position,
            "average_cost": item.avgCost,
            "contract_type": item.contract.secType,
            "strike": item.contract.strike or None,
            "expiry": item.contract.lastTradeDateOrContractMonth or None,
            "right": item.contract.right or None,
        }
        for item in ib.positions()
    ]


@app.get("/orders")
async def paper_orders(
    capital_limit: float | None = Query(default=None, gt=0),
    _: None = Depends(require_access_token),
):
    """Return the Bridge's paper-order ledger reconciled with this TWS session."""
    await ensure_connected()
    records = _sync_order_ledger()
    reserved = _reserved_capital(records)
    return {
        "mode": "paper_only",
        "week_key": _current_week_key(),
        "capital_limit": capital_limit,
        "capital_reserved": reserved,
        "capital_remaining": max(float(capital_limit) - reserved, 0) if capital_limit else None,
        # The whole ledger: the executor and manager build their open-position
        # view from this list. The old [:100] slice would have silently dropped
        # older OPEN positions from management once the ledger passed 100
        # records -- the same failure that orphaned the Sep-29 positions.
        "orders": sorted(records, key=lambda item: item.get("submitted_at", ""), reverse=True),
        "buckets": {
            name: _bucket_state(records, name)
            for name in [DEFAULT_BUCKET, *BUCKET_STARTING_CAPITAL]
        },
    }


@app.post("/orders/{ledger_id}/cancel")
async def cancel_paper_order(ledger_id: str, _: None = Depends(require_access_token)):
    """Cancel an unfilled paper order and release its reservation once IBKR confirms."""
    await ensure_connected()
    assert ib is not None
    records = _sync_order_ledger()
    record = next((item for item in records if item.get("id") == ledger_id), None)
    if record is None:
        raise HTTPException(status_code=404, detail="Paper order was not found")
    if record.get("status") in TERMINAL_ORDER_STATUSES:
        return {"mode": "paper_only", "status": record.get("status"), "id": ledger_id}
    if float(record.get("filled", 0) or 0) > 0:
        raise HTTPException(
            status_code=409,
            detail="This order has a fill. Close the paper position in TWS; cancellation cannot undo a fill.",
        )
    order_id = record.get("ibkr_order_id")
    trade = next(
        (item for item in ib.trades() if int(item.order.orderId) == int(order_id)),
        None,
    ) if order_id is not None else None
    if trade is None:
        raise HTTPException(status_code=409, detail="IBKR no longer has this order in the current session")
    ib.cancelOrder(trade.order)
    record["status"] = "PendingCancel"
    record["updated_at"] = datetime.now(timezone.utc).isoformat()
    _write_order_ledger(records)
    return {"mode": "paper_only", "status": "PendingCancel", "id": ledger_id}


@app.get("/scanner/universe")
async def scanner_universe(_: None = Depends(require_access_token)):
    """Return a broad, current US stock discovery set from TWS scanners."""
    await ensure_connected()
    assert ib is not None
    scans = ("HOT_BY_VOLUME", "TOP_PERC_GAIN", "TOP_PERC_LOSE")
    symbols: list[str] = []
    scan_results: dict[str, int] = {}
    for scan_code in scans:
        subscription = ScannerSubscription(
            numberOfRows=50,
            instrument="STK",
            locationCode="STK.US.MAJOR",
            scanCode=scan_code,
        )
        try:
            rows = await asyncio.to_thread(ib.reqScannerData, subscription)
        except Exception as error:
            raise HTTPException(status_code=503, detail=f"IBKR scanner {scan_code} is unavailable: {error}") from error
        scan_results[scan_code] = len(rows)
        for row in rows:
            symbol = str(row.contractDetails.contract.symbol or "").upper()
            if symbol and symbol not in symbols:
                symbols.append(symbol)
    return {"source": "IBKR TWS scanner", "symbols": symbols[:150], "scan_results": scan_results}


def _quote_number(value) -> float | None:
    """JSON-safe quote value; IBKR uses NaN for unavailable fields."""
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError):
        return None


# IBKR snapshot labels: 1=live, 2=frozen, 3=delayed, 4=delayed-frozen.
# The paper Bridge deliberately accepts any snapshot with a usable bid/ask
# rather than demanding live data: SIGNAL_POLICY.md requires every feed to be
# free, and real-time IBKR market data is a paid subscription. Without one the
# Gateway serves delayed/frozen quotes (error 10089) — which is fine for paper
# fills. The data quality is recorded on the ledger so the journal's honesty
# rule stands.
MARKET_DATA_QUALITY = {1: "live", 2: "frozen", 3: "delayed", 4: "delayed_frozen"}


def _snapshot_quality(tickers) -> str:
    """Label an order's quote freshness from its least-fresh snapshot."""
    if not tickers:
        return "unavailable"
    return MARKET_DATA_QUALITY.get(max(ticker.marketDataType for ticker in tickers), "unavailable")


def _bid_ask_usable(ticker) -> tuple[float | None, float | None]:
    """Return (bid, ask) numbers, or None if the side is missing entirely."""
    return _quote_number(ticker.bid), _quote_number(ticker.ask)


async def _snapshot_tickers(contracts, wait_seconds: float = 2.0):
    """Return a snapshot ticker per contract, live-first with a delayed retry.

    Mirrors market_data_service._snapshot_quote: request live (type 1) first;
    if it returns no usable bid/ask at all (a paper account without a real-time
    subscription gets error 10089 for live), retry once on IBKR's free delayed
    feed (type 3). Delayed-from-our-own-Gateway still beats any third-party
    fallback and is what the Bridge records as quote_quality.
    """
    assert ib is not None

    async def _attempt(data_type: int, wait_seconds: float = wait_seconds) -> list:
        ib.reqMarketDataType(data_type)
        tickers = [ib.reqMktData(c, "", True, False) for c in contracts]
        await asyncio.sleep(wait_seconds)
        return tickers

    tickers = await _attempt(1)
    if all((a[0] is not None or a[1] is not None) for a in (_bid_ask_usable(t) for t in tickers)):
        return tickers
    # Delayed snapshots (SIGNAL_POLICY: no paid IBKR live data) populate on
    # IBKR's ~10-15 second delayed cadence, not the 2s live one — wait long
    # enough for the snapshot to arrive before treating the leg as unpriced.
    return await _attempt(3, wait_seconds=max(wait_seconds * 6.0, 12.0))


async def _live_option_tickers(legs: list[OptionQuoteLeg]):
    """Qualify legs and fetch snapshots, live-first with a delayed fallback."""
    await ensure_connected()
    assert ib is not None
    _combo_exchange(legs)  # refuses mixed OPT/FOP legs before anything is qualified
    contracts = [_option_contract(leg) for leg in legs]
    qualified = await ib.qualifyContractsAsync(*contracts)
    if len(qualified) != len(contracts):
        raise HTTPException(status_code=422, detail="IBKR could not qualify one or more option contracts")
    tickers = await _snapshot_tickers(qualified)
    if not any((a[0] is not None or a[1] is not None) for a in (_bid_ask_usable(t) for t in tickers)):
        raise HTTPException(status_code=422, detail="No live or delayed IBKR bid/ask data available for the option legs")
    return qualified, tickers


def _defined_risk_per_combo(legs: list[ComboOrderLeg], net_credit: float, multiplier: int = 100) -> float | None:
    """Calculate maximum loss only for structures this Bridge can prove
    defined-risk, in dollars per combo (prices are per unit of the
    underlying; multiplier is the qualified contract's: 100 equity, 5 MES,
    2 MNQ). A single-leg futures option is never provable."""
    if len(legs) == 1:
        leg = legs[0]
        if leg.sec_type == "FOP":
            return None
        if leg.action == "SELL" and leg.right == "P" and net_credit > 0:
            return (leg.strike - net_credit) * multiplier
        # A covered call's stock downside belongs to the already-held shares;
        # ownership is checked separately before the call order is submitted.
        if leg.action == "SELL" and leg.right == "C" and net_credit > 0:
            return 0.0
        return None
    if len(legs) == 2 and {leg.action for leg in legs} == {"BUY", "SELL"} and legs[0].right == legs[1].right:
        width = abs(legs[0].strike - legs[1].strike)
        return (width - net_credit) * multiplier if net_credit >= 0 else abs(net_credit) * multiplier
    if len(legs) == 4 and {leg.right for leg in legs} == {"C", "P"}:
        widths = []
        for right in ("C", "P"):
            side = [leg for leg in legs if leg.right == right]
            if len(side) != 2 or {leg.action for leg in side} != {"BUY", "SELL"}:
                return None
            widths.append(abs(side[0].strike - side[1].strike))
        return (max(widths) - net_credit) * multiplier if net_credit >= 0 else None
    return None


def _available_usd_funds() -> float | None:
    assert ib is not None
    values = [
        _quote_number(item.value)
        for item in ib.accountValues()
        if item.tag == "AvailableFunds" and item.currency == "USD"
    ]
    usable = [value for value in values if value is not None]
    return max(usable) if usable else None


def _owned_shares(symbol: str) -> float:
    assert ib is not None
    return sum(
        max(float(position.position), 0)
        for position in ib.positions()
        if position.contract.secType == "STK" and position.contract.symbol.upper() == symbol.upper()
    )


async def _live_stock_ticker(symbol: str):
    """Qualify a stock and fetch a snapshot, live-first with delayed fallback."""
    await ensure_connected()
    assert ib is not None
    contract = Stock(symbol.upper(), "SMART", "USD")
    qualified = await ib.qualifyContractsAsync(contract)
    if not qualified:
        raise HTTPException(status_code=422, detail="IBKR could not qualify the stock contract")
    tickers = await _snapshot_tickers(qualified)
    ticker = tickers[0]
    if _quote_number(ticker.bid) is None and _quote_number(ticker.ask) is None:
        raise HTTPException(status_code=422, detail="No live or delayed IBKR bid/ask data available for the stock")
    return qualified[0], ticker


@app.post("/options/quotes")
async def option_quotes(request: OptionQuoteRequest, _: None = Depends(require_access_token)):
    """Fetch a bounded IBKR quote snapshot and disclose its data quality.

    The request explicitly asks TWS for live data. IBKR labels the returned
    snapshot as live, frozen, delayed, or delayed-frozen, allowing the
    dashboard to reject anything other than live for executable calculations.
    """
    _, tickers = await _live_option_tickers(request.legs)
    quotes = []
    for leg, ticker in zip(request.legs, tickers):
        bid = _quote_number(ticker.bid)
        ask = _quote_number(ticker.ask)
        quotes.append({
            "symbol": leg.symbol.upper(),
            "expiry": leg.expiry,
            "strike": leg.strike,
            "right": leg.right,
            "bid": bid,
            "ask": ask,
            "last": _quote_number(ticker.last),
            "market_data_type": MARKET_DATA_QUALITY.get(ticker.marketDataType, "unavailable"),
            "executable": ticker.marketDataType == 1 and bid is not None and ask is not None,
        })
    return {"source": "IBKR TWS", "requested_at": datetime.now(timezone.utc).isoformat(), "quotes": quotes}


@app.post("/orders/submit-combo")
async def submit_paper_combo(order: PaperComboOrder, _: None = Depends(require_access_token)):
    """Submit one quote-verified, defined-risk combo to IBKR paper TWS.

    Quote liveness is deliberately lenient: live is preferred, but frozen and
    delayed snapshots are accepted for paper fills so the system works without
    a paid real-time data subscription (see SIGNAL_POLICY.md). The snapshot
    quality is recorded on the ledger.
    """
    # Refuse what can never be defined-risk before touching IBKR at all.
    if len(order.legs) == 1 and order.legs[0].sec_type == "FOP":
        raise HTTPException(status_code=422, detail="A single futures option is never defined-risk; spreads and condors only")
    legs = [OptionQuoteLeg(**leg.model_dump(exclude={"action"})) for leg in order.legs]
    qualified, tickers = await _live_option_tickers(legs)
    live_prices = []
    for leg, ticker in zip(order.legs, tickers):
        bid, ask = _bid_ask_usable(ticker)
        if bid is None or ask is None:
            raise HTTPException(status_code=422, detail="Executable IBKR bid/ask data is required before a paper order can be submitted")
        live_prices.append(bid if leg.action == "SELL" else -ask)

    net_credit = sum(live_prices)
    multiplier = _contract_multiplier(qualified)
    combo_exchange = _combo_exchange(order.legs)
    max_loss = _defined_risk_per_combo(order.legs, net_credit, multiplier)
    if max_loss is None or max_loss < 0:
        raise HTTPException(status_code=422, detail="This structure cannot be proven defined-risk by the paper Bridge")
    total_risk = max_loss * order.quantity
    records = _sync_order_ledger()
    _check_bucket_capital(records, order.bucket, total_risk, order.capital_limit)
    capital_reserved = _reserved_capital(records, bucket=order.bucket)

    if len(order.legs) == 1:
        leg = order.legs[0]
        if leg.action != "SELL" or leg.right not in {"C", "P"}:
            raise HTTPException(status_code=422, detail="Only Advisor-recommended cash-secured puts and covered calls support single-leg automation")
        if leg.right == "P":
            available_funds = _available_usd_funds()
            if available_funds is None or total_risk > available_funds:
                raise HTTPException(status_code=422, detail="Insufficient verified IBKR available funds for this cash-secured put")
        elif _owned_shares(leg.symbol) < 100 * order.quantity:
            raise HTTPException(status_code=422, detail="A covered call requires at least 100 owned shares per contract in IBKR")

    if len(order.legs) == 1:
        contract = qualified[0]
        limit_price = round(abs(net_credit), 2)
        ib_order = LimitOrder(order.legs[0].action, order.quantity, limit_price, tif="DAY")
    else:
        bag = Bag(
            symbol=order.legs[0].symbol.upper(),
            exchange=combo_exchange,
            currency="USD",
            comboLegs=[ComboLeg(conId=contract.conId, ratio=1, action=leg.action, exchange=combo_exchange) for contract, leg in zip(qualified, order.legs)],
        )
        # A combo is bought as one structure. Credit combinations therefore have a
        # negative limit price; IBKR interprets that as receiving cash for a buy
        # spread. This prevents execution at a worse net price than live quotes.
        limit_price = round(-net_credit, 2)
        contract = bag
        ib_order = LimitOrder("BUY", order.quantity, limit_price, tif="DAY")
    assert ib is not None
    ledger_id = str(uuid4())
    ib_order.orderRef = ledger_id
    trade = ib.placeOrder(contract, ib_order)
    now = datetime.now(timezone.utc).isoformat()
    status = str(trade.orderStatus.status or "PendingSubmit")
    records.append({
        "id": ledger_id,
        "recommendation_id": order.recommendation_id,
        "strategy": order.strategy,
        "bucket": order.bucket,
        "symbol": order.legs[0].symbol.upper(),
        "legs": [leg.model_dump() for leg in order.legs],
        "quantity": order.quantity,
        "conditions": order.conditions,
        "ibkr_order_id": int(trade.order.orderId),
        "status": status,
        "filled": float(trade.orderStatus.filled or 0),
        "remaining": float(trade.orderStatus.remaining or order.quantity),
        "average_fill_price": float(trade.orderStatus.avgFillPrice or 0),
        "limit_price": limit_price,
        "quote_quality": _snapshot_quality(tickers),
        "net_credit": round(net_credit, 2),
        "multiplier": multiplier,
        "sec_type": order.legs[0].sec_type,
        "max_loss_per_combo": round(max_loss, 2),
        "max_loss_total": round(total_risk, 2),
        "week_key": _current_week_key(),
        "submitted_at": now,
        "updated_at": now,
    })
    _write_order_ledger(records)
    return {
        "mode": "paper_only",
        "status": status,
        "ledger_id": ledger_id,
        "ibkr_order_id": int(trade.order.orderId),
        "limit_price": limit_price,
        "net_credit": round(net_credit, 2),
        "max_loss": round(max_loss, 2),
        "max_loss_total": round(total_risk, 2),
        "capital_reserved": round(capital_reserved + total_risk, 2),
        "capital_remaining": round(order.capital_limit - capital_reserved - total_risk, 2),
        "quantity": order.quantity,
        "message": "Paper combo submitted to IBKR Gateway",
    }


# The former /orders/stage and /orders/{id}/submit pair was removed. It placed
# orders without quote verification, defined-risk proof, capital-limit
# enforcement, or covered/cash-secured checks, and it never reached the ledger,
# so its risk was invisible to weekly capital reservation. Every paper order now
# goes through /orders/submit-combo, which applies all of those controls.


def _mirror_close_legs(parent_legs: list[dict[str, Any]]) -> list[ComboOrderLeg]:
    """Reverse every action on a parent entry's legs to build its close."""
    close_legs = []
    for leg in parent_legs:
        action = "BUY" if leg.get("action") == "SELL" else "SELL"
        close_legs.append(
            ComboOrderLeg(
                symbol=str(leg.get("symbol", "")).upper(),
                expiry=str(leg.get("expiry", "")),
                strike=float(leg.get("strike", 0)),
                right=leg.get("right") if leg.get("right") in {"C", "P"} else "C",
                action=action,
                sec_type=leg.get("sec_type") or "OPT",
                trading_class=leg.get("trading_class"),
            )
        )
    return close_legs


def _same_leg_set(left: list, right: list) -> bool:
    """Structural equality (symbol/expiry/strike/right, ignoring action)."""
    return sorted(
        (str(leg.symbol if hasattr(leg, "symbol") else leg.get("symbol", "")).upper(),
         str(leg.expiry if hasattr(leg, "expiry") else leg.get("expiry", "")),
         round(float(leg.strike if hasattr(leg, "strike") else leg.get("strike", 0)), 4),
         leg.right if hasattr(leg, "right") else leg.get("right"))
        for leg in left
    ) == sorted(
        (str(leg.symbol if hasattr(leg, "symbol") else leg.get("symbol", "")).upper(),
         str(leg.expiry if hasattr(leg, "expiry") else leg.get("expiry", "")),
         round(float(leg.strike if hasattr(leg, "strike") else leg.get("strike", 0)), 4),
         leg.right if hasattr(leg, "right") else leg.get("right"))
        for leg in right
    )


@app.post("/orders/close-combo")
async def close_paper_combo(request: CloseComboRequest, _: None = Depends(require_access_token)):
    """Close an open paper position by mirroring its entry ledger record.

    The closing order reverses every action on the parent's own legs, so the
    caller only names *which* position to close and *why*. All the same safety
    rails as submit-combo apply to the close: IBKR bid/ask verification (live
    preferred, frozen/delayed accepted), defined-risk structure continuity, and
    paper-only mode. A close never reserves new capital; instead the parent's
    weekly reservation is released.
    """
    await ensure_connected()
    assert ib is not None
    records = _sync_order_ledger()
    parent = next((item for item in records if item.get("id") == request.ledger_id), None)
    if parent is None:
        raise HTTPException(status_code=404, detail="Paper order was not found in the ledger")
    if parent.get("close_of"):
        raise HTTPException(status_code=409, detail="This order is itself a closing order; a position closes once")
    if parent.get("closed_by"):
        raise HTTPException(status_code=409, detail="This position is already closed")
    if float(parent.get("filled", 0) or 0) <= 0:
        raise HTTPException(
            status_code=409,
            detail="Cannot close a paper position that has not filled",
        )
    if not parent.get("legs"):
        raise HTTPException(status_code=422, detail="Parent order has no legs; cannot build a closing order")
    # Every submit-combo entry records its proven max loss; a covered call's is
    # legitimately 0 (the shares cover it), so test that one was RECORDED, not
    # that it is positive -- the old "> 0" test made covered calls unclosable.
    if parent.get("max_loss_per_combo") is None and parent.get("max_loss_total") is None:
        raise HTTPException(status_code=422, detail="Parent was not a proven defined-risk structure; refusing to close it")

    parent_legs = parent["legs"]
    close_legs = _mirror_close_legs(parent_legs)
    if len(close_legs) != len(parent_legs):
        raise HTTPException(status_code=422, detail="Could not mirror the parent structure")
    if not _same_leg_set(close_legs, parent_legs):
        raise HTTPException(status_code=422, detail="Closing legs do not match the parent structure")

    legs = [OptionQuoteLeg(**leg.model_dump(exclude={"action"})) for leg in close_legs]
    qualified, tickers = await _live_option_tickers(legs)
    live_prices = []
    for leg, ticker in zip(close_legs, tickers):
        bid, ask = _bid_ask_usable(ticker)
        if bid is None or ask is None:
            raise HTTPException(
                status_code=422,
                detail="Executable IBKR bid/ask data is required before a closing order can be submitted",
            )
        live_prices.append(bid if leg.action == "SELL" else -ask)

    net_credit = sum(live_prices)
    entry_credit = float(parent.get("net_credit", 0) or 0)
    if entry_credit < 0:
        # A bought (debit) spread is closed by selling it: the close receives
        # cash. Before this branch the guard below made debit spreads
        # impossible to exit, leaving them to expiry and exercise risk.
        if len(close_legs) < 2 or net_credit <= 0:
            raise HTTPException(
                status_code=422,
                detail="Closing a bought spread should receive a net credit; refusing a fill that would pay more in",
            )
    elif net_credit >= 0:
        raise HTTPException(
            status_code=422,
            detail="Closing this structure should cost money (net cash out); refusing a fill that would pay the position",
        )
    # Negative for a debit-spread close (cash received); the BUY-the-bag limit
    # below is then negative, IBKR's convention for receiving a net credit.
    cost_to_close = -net_credit
    # A credit vertical/condor can never be worth more than its widest wing.
    # Wide opening quotes priced a 1-wide HOOD spread's close at 1.40 (Nov 6);
    # cap the marketable limit at the width so the order can't pay more.
    width = _max_wing_width(parent_legs)
    if entry_credit >= 0 and width and cost_to_close > width:
        cost_to_close = round(width, 2)
        net_credit = -cost_to_close
    multiplier = _contract_multiplier(qualified)
    combo_exchange = _combo_exchange(close_legs)

    # Close what actually filled; closing the ordered quantity on a partial
    # fill would open a reverse position on the unfilled remainder.
    quantity = int(float(parent.get("filled", 0) or 0)) or int(parent.get("quantity", 1) or 1)
    if len(close_legs) == 1:
        leg = close_legs[0]
        if leg.action != "BUY" or leg.right not in {"C", "P"}:
            raise HTTPException(status_code=422, detail="Only Advisor-recommended single-leg structures support closing")
        contract = qualified[0]
        limit_price = round(cost_to_close, 2)
        ib_order = LimitOrder("BUY", quantity, limit_price, tif="DAY")
    else:
        bag = Bag(
            symbol=close_legs[0].symbol.upper(),
            exchange=combo_exchange,
            currency="USD",
            comboLegs=[
                ComboLeg(conId=contract.conId, ratio=1, action=leg.action, exchange=combo_exchange)
                for contract, leg in zip(qualified, close_legs)
            ],
        )
        limit_price = round(cost_to_close, 2)
        contract = bag
        ib_order = LimitOrder("BUY", quantity, limit_price, tif="DAY")

    ledger_id = str(uuid4())
    ib_order.orderRef = ledger_id
    trade = ib.placeOrder(contract, ib_order)
    now = datetime.now(timezone.utc).isoformat()
    status = str(trade.orderStatus.status or "PendingSubmit")
    # Ledger prices are per unit of the underlying; dollars need the contract
    # multiplier. Omitting it booked a $25 winner as $0.25.
    realized_pnl = (entry_credit - cost_to_close) * multiplier * quantity
    close_record = {
        "id": ledger_id,
        "close_of": request.ledger_id,
        "reason": request.reason,
        "bucket": _bucket_of(parent),
        "strategy": parent.get("strategy"),
        "symbol": parent.get("symbol"),
        "legs": [leg.model_dump() for leg in close_legs],
        "quantity": quantity,
        "ibkr_order_id": int(trade.order.orderId),
        "status": status,
        "filled": float(trade.orderStatus.filled or 0),
        "remaining": float(trade.orderStatus.remaining or quantity),
        "average_fill_price": float(trade.orderStatus.avgFillPrice or 0),
        "limit_price": limit_price,
        "quote_quality": _snapshot_quality(tickers),
        "net_credit": round(net_credit, 2),
        "cost_to_close": round(cost_to_close, 2),
        "realized_pnl": round(realized_pnl, 2),
        "multiplier": multiplier,
        "week_key": _current_week_key(),
        "submitted_at": now,
        "updated_at": now,
    }
    parent["closed_by"] = ledger_id
    parent["closed_at"] = now
    parent["updated_at"] = now
    records.append(close_record)
    _write_order_ledger(records)
    reserved = _reserved_capital(records)
    return {
        "mode": "paper_only",
        "status": status,
        "ledger_id": ledger_id,
        "close_of": request.ledger_id,
        "reason": request.reason,
        "bucket": _bucket_of(parent),
        "ibkr_order_id": int(trade.order.orderId),
        "limit_price": limit_price,
        "net_credit": round(net_credit, 2),
        "cost_to_close": round(cost_to_close, 2),
        "realized_pnl": round(realized_pnl, 2),
        "quantity": quantity,
        "capital_reserved": round(reserved, 2),
        "capital_remaining": round(max(request.capital_limit - reserved, 0), 2),
        "message": "Paper closing order submitted to IBKR Gateway",
    }


@app.post("/orders/stock")
async def submit_paper_stock(order: PaperStockOrder, _: None = Depends(require_access_token)):
    """Submit a long-only paper stock/ETF buy to IBKR paper TWS.

    Mirrors submit-combo's safety rails for equities: quote verification
    (a BUY fills at the ask; live preferred, frozen/delayed accepted for paper
    fills), a hard reject on short side, and the weekly
    capital ledger reserved by the ATR stop distance (shares x (entry - stop)),
    which is the defined risk the Advisor sized the position for. A stop is not
    a hard cap against a gap, so the reservation is deliberately conservative.
    """
    await ensure_connected()
    _, ticker = await _live_stock_ticker(order.symbol)
    ask = _quote_number(ticker.ask)
    if ask is None:
        raise HTTPException(status_code=422, detail="Executable IBKR ask data is required before a paper stock order can be submitted")
    quote_quality = _snapshot_quality([ticker])
    limit_price = _marketable_limit(ask, "BUY", quote_quality)
    # Risk is reserved against the worst price this order may pay.
    entry_price = limit_price
    if order.stop_price >= entry_price:
        raise HTTPException(status_code=422, detail="Stop price must be below the entry price")
    stop_distance = entry_price - order.stop_price
    total_risk = stop_distance * order.shares
    if total_risk <= 0:
        raise HTTPException(status_code=422, detail="Stock order has no positive defined risk")

    records = _sync_order_ledger()
    _check_bucket_capital(records, order.bucket, total_risk, order.capital_limit)
    capital_reserved = _reserved_capital(records, bucket=order.bucket)

    assert ib is not None
    ib_order = LimitOrder("BUY", order.shares, limit_price, tif="DAY")
    ledger_id = str(uuid4())
    ib_order.orderRef = ledger_id
    trade = ib.placeOrder(ticker.contract, ib_order)
    now = datetime.now(timezone.utc).isoformat()
    status = str(trade.orderStatus.status or "PendingSubmit")
    records.append({
        "id": ledger_id,
        "asset_class": "equity",
        "recommendation_id": order.recommendation_id,
        "strategy": order.strategy,
        "bucket": order.bucket,
        "symbol": order.symbol.upper(),
        "quantity": order.shares,
        "conditions": order.conditions,
        "ibkr_order_id": int(trade.order.orderId),
        "status": status,
        "filled": float(trade.orderStatus.filled or 0),
        "remaining": float(trade.orderStatus.remaining or order.shares),
        "average_fill_price": float(trade.orderStatus.avgFillPrice or 0),
        "limit_price": limit_price,
        "quote_quality": quote_quality,
        "entry_price": round(entry_price, 2),
        "stop_price": round(order.stop_price, 2),
        "target_price": round(order.target_price, 2) if order.target_price else None,
        "highest_high": round(entry_price, 2),
        "risk_per_share": round(stop_distance, 2),
        "net_credit": 0.0,
        "max_loss_per_combo": 0.0,
        "max_loss_total": round(total_risk, 2),
        "week_key": _current_week_key(),
        "submitted_at": now,
        "updated_at": now,
    })
    _write_order_ledger(records)
    return {
        "mode": "paper_only",
        "asset_class": "equity",
        "status": status,
        "ledger_id": ledger_id,
        "ibkr_order_id": int(trade.order.orderId),
        "limit_price": limit_price,
        "entry_price": round(entry_price, 2),
        "stop_price": round(order.stop_price, 2),
        "target_price": round(order.target_price, 2) if order.target_price else None,
        "shares": order.shares,
        "max_loss_total": round(total_risk, 2),
        "capital_reserved": round(capital_reserved + total_risk, 2),
        "capital_remaining": round(order.capital_limit - capital_reserved - total_risk, 2),
        "message": "Paper stock order submitted to IBKR Gateway",
    }


@app.post("/orders/close-stock")
async def close_paper_stock(request: CloseStockRequest, _: None = Depends(require_access_token)):
    """Close a long paper stock/ETF position by mirroring its entry record.

    The close reverses the entry side (SELL the same quantity) using a
    quote-verified bid as the limit (live preferred, frozen/delayed accepted),
    and the parent's weekly stop-risk reservation is released. Realized P&L is
    (fill - average entry cost) x shares, which the journal folds into the
    parent entry.
    """
    await ensure_connected()
    assert ib is not None
    records = _sync_order_ledger()
    parent = next((item for item in records if item.get("id") == request.ledger_id), None)
    if parent is None:
        raise HTTPException(status_code=404, detail="Paper order was not found in the ledger")
    if parent.get("asset_class") != "equity":
        raise HTTPException(status_code=409, detail="This ledger record is not an equity position")
    if parent.get("close_of"):
        raise HTTPException(status_code=409, detail="This order is itself a closing order; a position closes once")
    if parent.get("closed_by"):
        raise HTTPException(status_code=409, detail="This position is already closed")
    if float(parent.get("filled", 0) or 0) <= 0:
        raise HTTPException(status_code=409, detail="Cannot close a paper position that has not filled")

    # Sell what actually filled; a partially filled entry holds fewer shares
    # than it ordered, and selling the ordered quantity would go short.
    shares = int(float(parent.get("filled", 0) or 0)) or int(parent.get("quantity", 0) or 0)
    if shares <= 0:
        raise HTTPException(status_code=422, detail="Parent equity record has no quantity")
    cost_basis = float(parent.get("average_fill_price") or 0) or float(parent.get("entry_price") or 0)
    if cost_basis <= 0:
        raise HTTPException(status_code=422, detail="Parent equity record has no average cost basis")

    _, ticker = await _live_stock_ticker(str(parent.get("symbol", "")))
    bid = _quote_number(ticker.bid)
    if bid is None:
        raise HTTPException(status_code=422, detail="Executable IBKR bid data is required before a closing order can be submitted")

    quote_quality = _snapshot_quality([ticker])
    limit_price = _marketable_limit(bid, "SELL", quote_quality)
    ib_order = LimitOrder("SELL", shares, limit_price, tif="DAY")
    ledger_id = str(uuid4())
    ib_order.orderRef = ledger_id
    trade = ib.placeOrder(ticker.contract, ib_order)
    now = datetime.now(timezone.utc).isoformat()
    status = str(trade.orderStatus.status or "PendingSubmit")
    realized_pnl = (limit_price - cost_basis) * shares
    close_record = {
        "id": ledger_id,
        "asset_class": "equity",
        "close_of": request.ledger_id,
        "reason": request.reason,
        "bucket": _bucket_of(parent),
        "strategy": parent.get("strategy"),
        "symbol": parent.get("symbol"),
        "quantity": shares,
        "ibkr_order_id": int(trade.order.orderId),
        "status": status,
        "filled": float(trade.orderStatus.filled or 0),
        "remaining": float(trade.orderStatus.remaining or shares),
        "average_fill_price": float(trade.orderStatus.avgFillPrice or 0),
        "limit_price": limit_price,
        "quote_quality": quote_quality,
        "cost_to_close": round(limit_price * shares, 2),
        "realized_pnl": round(realized_pnl, 2),
        "week_key": _current_week_key(),
        "submitted_at": now,
        "updated_at": now,
    }
    parent["closed_by"] = ledger_id
    parent["closed_at"] = now
    parent["updated_at"] = now
    records.append(close_record)
    _write_order_ledger(records)
    reserved = _reserved_capital(records)
    return {
        "mode": "paper_only",
        "asset_class": "equity",
        "status": status,
        "ledger_id": ledger_id,
        "close_of": request.ledger_id,
        "reason": request.reason,
        "bucket": _bucket_of(parent),
        "ibkr_order_id": int(trade.order.orderId),
        "limit_price": limit_price,
        "cost_to_close": round(limit_price * shares, 2),
        "realized_pnl": round(realized_pnl, 2),
        "shares": shares,
        "capital_reserved": round(reserved, 2),
        "capital_remaining": round(max(request.capital_limit - reserved, 0), 2),
        "message": "Paper closing stock order submitted to IBKR Gateway",
    }


@app.post("/orders/{ledger_id}/position-meta")
async def update_position_meta(ledger_id: str, request: PositionMetaUpdate, _: None = Depends(require_access_token)):
    """Ratchet an equity entry's trailing-stop anchor.

    This is a metadata write only — it never touches order status, fills, or
    capital reservation. The auto-manager uses it to persist the highest high
    since entry so the chandelier trail can be recomputed faithfully each
    cycle. Rejects non-equity records and any attempt to lower the anchor.
    """
    records = _read_order_ledger()
    record = next((item for item in records if item.get("id") == ledger_id), None)
    if record is None:
        raise HTTPException(status_code=404, detail="Paper order was not found in the ledger")
    if record.get("asset_class") != "equity":
        raise HTTPException(status_code=422, detail="Only equity positions carry a trailing-stop anchor")
    if record.get("closed_by") or record.get("close_of"):
        raise HTTPException(status_code=409, detail="Closed positions cannot be re-anchored")
    current_high = float(record.get("highest_high") or 0)
    if request.highest_high < current_high:
        raise HTTPException(status_code=422, detail="Trailing anchor only ratchets upward")
    if request.highest_high == current_high:
        return {"mode": "paper_only", "ledger_id": ledger_id, "highest_high": round(current_high, 2), "updated": False}
    record["highest_high"] = round(request.highest_high, 2)
    record["updated_at"] = datetime.now(timezone.utc).isoformat()
    _write_order_ledger(records)
    return {"mode": "paper_only", "ledger_id": ledger_id, "highest_high": round(request.highest_high, 2), "updated": True}
