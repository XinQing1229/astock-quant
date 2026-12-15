from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response

from astock_quant.config import FeeConfig
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    AccountMeta,
    AccountSummary,
    CashFlowRecord,
    CorporateAction,
    PaperAccountComparisonRow,
    Position,
    TradeRecord,
)
from astock_quant.web_server.common import (
    mark_truncation_header,
    open_admin_account_service,
    open_admin_service,
    open_db,
    validate_account,
)
from astock_quant.web_server.schemas import (
    AdjustCashRequest,
    AdminAccountSummaryResponse,
    ApplyPendingCARequest,
    CreatePaperAccountRequest,
    ImportPositionRequest,
    ManualCARequest,
    NavPointDTO,
    RecordCashFlowRequest,
    RecordTradeRequest,
    ResetAccountRequest,
    UpdateAccountConfigRequest,
)

router = APIRouter()


@router.get("/accounts", response_model=list[AccountMeta])
def list_admin_accounts(
    request: Request,
    include_archived: bool = Query(True),
    account_type: Optional[str] = Query(None),
) -> list[AccountMeta]:
    svc = open_admin_service(request)
    return svc.list_account_metas(
        active_only=not include_archived,
        account_type=account_type,
    )


@router.post("/accounts", response_model=AccountMeta)
def create_admin_paper_account(
    request: Request,
    body: CreatePaperAccountRequest,
) -> AccountMeta:
    svc = open_admin_service(request)
    try:
        return svc.create_paper_account(
            account=body.account,
            label=body.label,
            initial_capital=body.initial_capital,
            strategy_key=body.strategy_key,
            release_id=body.release_id,
            profile_name=body.profile_name,
            auto_fill_mode=body.auto_fill_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/accounts/compare", response_model=list[PaperAccountComparisonRow])
def compare_admin_accounts(
    request: Request,
    include_archived: bool = Query(False),
) -> list[PaperAccountComparisonRow]:
    svc = open_admin_service(request)
    return svc.compare_accounts(
        include_archived=include_archived,
    )


@router.patch("/accounts/{account}", response_model=AccountMeta)
def update_admin_account_config(
    request: Request,
    account: str,
    body: UpdateAccountConfigRequest,
) -> AccountMeta:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_service(request, db=db)
    try:
        return svc.update_account_config(
            acct,
            label=body.label,
            strategy_key=body.strategy_key,
            release_id=body.release_id,
            profile_name=body.profile_name,
            auto_fill_mode=body.auto_fill_mode,
            status=body.status,
            clear_strategy_key=body.clear_strategy_key,
            clear_release_id=body.clear_release_id,
            clear_profile_name=body.clear_profile_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/accounts/{account}")
def delete_admin_paper_account(request: Request, account: str) -> dict[str, object]:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_service(request, db=db)
    try:
        deleted = svc.delete_paper_account(acct)
        return {"account": acct, "deleted": deleted}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/accounts/{account}/summary", response_model=AdminAccountSummaryResponse)
def get_admin_account_summary(request: Request, account: str) -> AdminAccountSummaryResponse:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    response: Response,
    account: str,
    limit: int = Query(200, ge=1, le=1000),
) -> list[TradeRecord]:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
    items = svc.list_trades(acct, limit=limit)
    return mark_truncation_header(
        response, items, limit, endpoint=f"/api/admin/accounts/{acct}/trades", request=request
    )


@router.get("/accounts/{account}/nav", response_model=list[NavPointDTO])
def list_admin_account_nav(request: Request, account: str) -> list[NavPointDTO]:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
    df = svc.list_nav(acct)
    if df is None or df.empty:
        return []
    out: list[NavPointDTO] = []
    for row in df.to_dict(orient="records"):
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
    response: Response,
    account: str,
    limit: int = Query(200, ge=1, le=1000),
) -> list[CashFlowRecord]:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
    items = svc.list_cash_flows(acct, limit=limit)
    return mark_truncation_header(
        response, items, limit, endpoint=f"/api/admin/accounts/{acct}/cashflows", request=request
    )


@router.get("/accounts/{account}/pending-ca", response_model=list[CorporateAction])
def list_admin_account_pending_ca(request: Request, account: str) -> list[CorporateAction]:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
    return svc.list_pending_corporate_actions(acct)


@router.post("/accounts/{account}/import-pos", response_model=Position)
def import_admin_account_position(
    request: Request,
    account: str,
    body: ImportPositionRequest,
) -> Position:
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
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
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_account_service(request, acct, db=db)
    try:
        svc.reset_account(acct, initial_capital=body.initial_capital)
        return svc.get_account_summary(acct)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
