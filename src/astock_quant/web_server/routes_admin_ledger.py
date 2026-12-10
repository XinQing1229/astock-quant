from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request

from astock_quant.config import FeeConfig
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    AccountSummary,
    CashFlowRecord,
    CorporateAction,
    Position,
    TradeRecord,
)
from astock_quant.core.time_utils import today_cn_str
from astock_quant.web_server.common import open_admin_service, validate_account
from astock_quant.web_server.schemas import (
    AdjustCashRequest,
    AdminAccountSummaryResponse,
    ApplyPendingCARequest,
    ImportPositionRequest,
    ManualCARequest,
    NavPointDTO,
    RecordCashFlowRequest,
    RecordTradeRequest,
    ResetAccountRequest,
)

router = APIRouter()


@router.get("/accounts/{account}/summary", response_model=AdminAccountSummaryResponse)
def get_admin_account_summary(request: Request, account: str) -> AdminAccountSummaryResponse:
    acct = validate_account(account)
    svc = open_admin_service(request)
    summary = svc.get_account_summary(acct)
    fees = svc.get_account_fees(acct)
    hard_stops = svc.compute_positions_hard_stops(summary.positions)
    return AdminAccountSummaryResponse(
        summary=summary,
        fees=fees,
        hard_stops=hard_stops,
    )


@router.get("/accounts/{account}/trades", response_model=list[TradeRecord])
def list_admin_account_trades(
    request: Request,
    account: str,
    limit: int = Query(200, ge=1, le=1000),
) -> list[TradeRecord]:
    acct = validate_account(account)
    svc = open_admin_service(request)
    return svc.list_trades(acct, limit=limit)


@router.get("/accounts/{account}/nav", response_model=list[NavPointDTO])
def list_admin_account_nav(request: Request, account: str) -> list[NavPointDTO]:
    acct = validate_account(account)
    svc = open_admin_service(request)
    df = svc.list_nav(acct)
    if df is None or df.empty:
        return []
    out: list[NavPointDTO] = []
    for _, row in df.iterrows():
        out.append(
            NavPointDTO(
                trade_date=str(row.get("trade_date", "")),
                cash=float(row.get("cash", 0.0) or 0.0),
                market_value=float(row.get("market_value", 0.0) or 0.0),
                total_equity=float(row.get("total_equity", 0.0) or 0.0),
                daily_return=float(row.get("daily_return", 0.0) or 0.0),
                cum_return=float(row.get("cum_return", 0.0) or 0.0),
                total_shares=float(row.get("total_shares", 0.0) or 0.0),
                unit_nav=float(row.get("unit_nav", 1.0) or 1.0),
            )
        )
    return out


@router.get("/accounts/{account}/cashflows", response_model=list[CashFlowRecord])
def list_admin_account_cashflows(
    request: Request,
    account: str,
    limit: int = Query(200, ge=1, le=1000),
) -> list[CashFlowRecord]:
    acct = validate_account(account)
    svc = open_admin_service(request)
    return svc.list_cash_flows(acct, limit=limit)


@router.get("/accounts/{account}/pending-ca", response_model=list[CorporateAction])
def list_admin_account_pending_ca(request: Request, account: str) -> list[CorporateAction]:
    acct = validate_account(account)
    svc = open_admin_service(request)
    positions = svc.list_positions(acct)
    applied = svc.db.list_applied_corporate_actions(acct)
    today = today_cn_str()
    pending: list[CorporateAction] = []
    for pos in positions:
        if pos.total_shares <= 0:
            continue
        merged = svc._get_merged_corporate_actions(pos.code)
        for ex_date, act in sorted(merged.items()):
            if pos.entry_date < ex_date <= today and (pos.code, ex_date) not in applied:
                pending.append(act)
    return pending


@router.post("/accounts/{account}/import-pos", response_model=Position)
def import_admin_account_position(
    request: Request,
    account: str,
    body: ImportPositionRequest,
) -> Position:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        norm = normalize_code(body.code.strip())
        atype = body.asset_type or detect_asset_type(norm)
        inst = svc.get_instrument(norm)
        name = body.name.strip() or (inst.name if inst and inst.name else norm)
        return svc.import_position(
            account=acct,
            code=norm,
            name=name,
            asset_type=atype,
            shares=body.shares,
            avg_cost=body.avg_cost,
            entry_date=body.entry_date,
            set_cash=body.set_cash,
            entry_atr=body.entry_atr,
            peak_price=body.peak_price,
            available_shares=body.available_shares,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/adjust-cash", response_model=AccountSummary)
def adjust_admin_account_cash(
    request: Request,
    account: str,
    body: AdjustCashRequest,
) -> AccountSummary:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        svc.adjust_cash(
            account=acct,
            new_cash=body.new_cash,
            new_initial_capital=body.new_initial_capital,
        )
        return svc.get_account_summary(acct)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/cashflow", response_model=CashFlowRecord)
def record_admin_account_cashflow(
    request: Request,
    account: str,
    body: RecordCashFlowRequest,
) -> CashFlowRecord:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        return svc.record_cash_flow(
            account=acct,
            flow_date=body.flow_date,
            amount=body.amount,
            note=body.note.strip(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/trade", response_model=TradeRecord)
def record_admin_account_trade(
    request: Request,
    account: str,
    body: RecordTradeRequest,
) -> TradeRecord:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        return svc.record_trade(
            account=acct,
            trade_date=body.trade_date,
            code=body.code.strip(),
            side=body.side,
            shares=body.shares,
            price=body.price,
            name=body.name.strip(),
            entry_atr=body.entry_atr,
            custom_fee=body.custom_fee,
            note=body.note.strip(),
            override_t1=body.override_t1,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/apply-ca", response_model=Optional[Position])
def apply_admin_pending_ca(
    request: Request,
    account: str,
    body: ApplyPendingCARequest,
) -> Position | None:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        return svc.apply_pending_corporate_action(
            account=acct,
            code=body.code.strip(),
            ex_date=body.ex_date.strip(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/corporate-action", response_model=Optional[Position])
def apply_admin_manual_ca(
    request: Request,
    account: str,
    body: ManualCARequest,
) -> Position | None:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        return svc.apply_manual_corporate_action(
            account=acct,
            code=body.code.strip(),
            cash_dividend_per_share=body.cash_dividend_per_share,
            bonus_shares_ratio=body.bonus_shares_ratio,
            trade_date=body.trade_date.strip(),
            note=body.note.strip(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/fees", response_model=FeeConfig)
def update_admin_account_fees(
    request: Request,
    account: str,
    body: FeeConfig,
) -> FeeConfig:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        svc.update_account_fees(acct, body)
        return svc.get_account_fees(acct)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/accounts/{account}/reset", response_model=AccountSummary)
def reset_admin_account(
    request: Request,
    account: str,
    body: ResetAccountRequest,
) -> AccountSummary:
    acct = validate_account(account)
    svc = open_admin_service(request)
    try:
        svc.reset_account(acct, initial_capital=body.initial_capital)
        return svc.get_account_summary(acct)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
