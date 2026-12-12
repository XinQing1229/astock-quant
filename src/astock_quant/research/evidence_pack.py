"""L5 Paper Soak & Read-Only Research Evidence Pack release gate (Fail-Closed)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from astock_quant.core.time_utils import now_cn_iso, today_cn_str
from astock_quant.models import (
    ExperimentRecord,
    L5GateCheck,
    L5GateResult,
    PaperSoakSummary,
    ReleaseEvidencePack,
)
from astock_quant.storage.releases import ReleaseRepository, compute_release_content_hash


def _get_code_version() -> str:
    try:
        from importlib.metadata import version

        return version("astock-quant")
    except Exception:
        return "0.1.0"


def collect_paper_soak_summary(
    service: Any,
    *,
    account: str = "paper",
    start_date: str | None = None,
    end_date: str | None = None,
    lookback_days: int = 90,
) -> PaperSoakSummary:
    """Aggregate paper-trading soak duration, execution shortfall, skip rate, and risk events."""
    eff_end = str(end_date or today_cn_str())[:10]
    if start_date:
        eff_start = str(start_date)[:10]
    else:
        try:
            eff_start = (date.fromisoformat(eff_end) - timedelta(days=max(1, int(lookback_days)))).isoformat()
        except ValueError:
            eff_start = "2000-01-01"

    reports = service.db.list_signal_reports(account, start_date=eff_start, end_date=eff_end, mode=None)
    soak_dates: set[str] = set()
    etf_prem_blocks = 0
    dd_guard_dates: set[str] = set()

    for rep in reports:
        if not isinstance(rep, dict):
            continue
        td = str(rep.get("as_of_date") or rep.get("trade_date") or "")[:10]
        if td:
            soak_dates.add(td)
        dg = rep.get("drawdown_guard")
        if isinstance(dg, dict) and str(dg.get("active_level") or "NORMAL").upper() != "NORMAL" and td:
            dd_guard_dates.add(td)
        for o in rep.get("orders") or []:
            if not isinstance(o, dict):
                continue
            reasons = list(o.get("warnings") or []) + list(o.get("reasons") or [])
            if any(("溢价" in str(r) or "premium" in str(r).lower()) for r in reasons):
                if not o.get("executable", True):
                    etf_prem_blocks += 1

    shortfall = service.compute_execution_shortfall(
        account=account,
        start_date=eff_start,
        end_date=eff_end,
        mode=None,
    )
    sig_cnt = int(shortfall.signal_order_count)
    skip_rate = (float(shortfall.missed_count) / float(sig_cnt)) if sig_cnt > 0 else 0.0
    assumed_bps = round(float(getattr(service.config.backtest, "slippage_rate", 0.001)) * 10000.0, 2)
    w_slip = round(float(shortfall.weighted_slippage_bps), 2)
    slip_dev = round(w_slip - assumed_bps, 2) if (sig_cnt > 0 and (shortfall.matched_count + shortfall.partial_count) > 0) else 0.0

    actual_start = min(soak_dates) if soak_dates else eff_start
    actual_end = max(soak_dates) if soak_dates else eff_end

    return PaperSoakSummary(
        account=account,
        start_date=actual_start,
        end_date=actual_end,
        soak_trading_days=len(soak_dates),
        signal_order_count=sig_cnt,
        matched_count=int(shortfall.matched_count),
        partial_count=int(shortfall.partial_count),
        missed_count=int(shortfall.missed_count),
        unplanned_count=int(shortfall.unplanned_count),
        fill_rate=round(float(shortfall.fill_rate), 4),
        manual_skip_rate=round(skip_rate, 4),
        weighted_slippage_bps=w_slip,
        assumed_slippage_bps=assumed_bps,
        slippage_deviation_bps=slip_dev,
        etf_premium_block_count=etf_prem_blocks,
        drawdown_guard_trigger_days=len(dd_guard_dates),
    )


def evaluate_l5_gate(
    *,
    content_hash: str,
    dataset_hash: str,
    paper_soak: PaperSoakSummary,
    experiment_id: int | None = None,
    experiment_dataset_hash: str = "",
    experiment_content_hash: str = "",
    experiment_dsr: float | None = None,
    expected_content_hash: str | None = None,
    min_soak_days: int = 20,
    excellent_soak_days: int = 40,
    max_slippage_dev_bps: float = 10.0,
    excellent_slippage_dev_bps: float = 5.0,
    max_skip_rate: float = 0.10,
    excellent_skip_rate: float = 0.05,
    min_experiment_dsr: float = 0.65,
) -> L5GateResult:
    """Evaluate Fail-Closed L5 gate (Evidence Pack hash integrity, Experiment DSR & Paper Soak)."""
    checks: list[L5GateCheck] = []
    block_reasons: list[str] = []
    insufficient_reasons: list[str] = []

    cand_hash = str(content_hash or "").strip()
    ds_hash = str(dataset_hash or "").strip()
    exp_ds_hash = str(experiment_dataset_hash or "").strip()
    exp_cfg_hash = str(experiment_content_hash or "").strip()

    # 1. Config content_hash integrity (no unverified tamper vs expected/experiment hash)
    hash_present = len(cand_hash) >= 16
    expected_ok = True if not expected_content_hash else (cand_hash == str(expected_content_hash).strip())
    exp_cfg_ok = True if not exp_cfg_hash else (cand_hash == exp_cfg_hash)
    hash_ok = hash_present and expected_ok and exp_cfg_ok
    if not hash_present:
        hash_actual = "候选配置缺少有效 content_hash"
    elif not expected_ok:
        hash_actual = f"配置哈希不匹配 (candidate={cand_hash[:12]} != expected={str(expected_content_hash)[:12]})"
    elif not exp_cfg_ok:
        hash_actual = f"配置已被修改，与实验哈希不一致 (candidate={cand_hash[:12]} != exp={exp_cfg_hash[:12]})"
    else:
        hash_actual = f"SHA-256={cand_hash[:12]}… (哈希完整且一致)"
    checks.append(
        L5GateCheck(
            name="config_hash_integrity",
            passed=hash_ok,
            actual=hash_actual,
            threshold="候选配置 content_hash 有效且与绑定实验/目标哈希严格一致",
            detail="防止发布前临时篡改参数导致回测与实盘脱节",
        )
    )
    if not hash_ok:
        block_reasons.append(hash_actual)

    # 2. Linked research experiment + dataset_hash binding + DSR check
    if experiment_id is None:
        exp_ok = False
        exp_excellent = False
        exp_actual = "缺少关联研究实验记录（证据不足）"
        insufficient_reasons.append("缺少与当前配置及数据集绑定的研究实验记录")
    else:
        ds_match = bool(ds_hash) and (exp_ds_hash == ds_hash)
        dsr_ok = (experiment_dsr is not None) and (float(experiment_dsr) >= min_experiment_dsr)
        exp_ok = ds_match and dsr_ok
        exp_excellent = exp_ok and (experiment_dsr is not None) and (float(experiment_dsr) >= 0.85)
        dsr_txt = f"{experiment_dsr:.4f}" if experiment_dsr is not None else "缺失"
        ds_note = "dataset_hash一致" if ds_match else f"dataset_hash不匹配({exp_ds_hash[:8] or '无'}!={ds_hash[:8] or '无'})"
        exp_actual = f"实验#{experiment_id} ({ds_note}, DSR={dsr_txt})"
        if not exp_ok:
            block_reasons.append(f"研究实验绑定未通过 ({exp_actual})")
    checks.append(
        L5GateCheck(
            name="evidence_experiment_binding",
            passed=exp_ok,
            actual=exp_actual,
            threshold=f"存在有效实验记录, dataset_hash 一致且 DSR >= {min_experiment_dsr:.2f}",
            detail="将研究证据包强绑定至当前数据集与通过 DSR 校验的实验",
        )
    )

    # 3. Paper soak duration (20-40 trading days)
    soak_days = int(paper_soak.soak_trading_days)
    soak_ok = soak_days >= min_soak_days
    soak_excellent = soak_days >= excellent_soak_days
    checks.append(
        L5GateCheck(
            name="paper_soak_duration",
            passed=soak_ok,
            actual=f"模拟盘({paper_soak.account})已浸泡 {soak_days} 个交易日 ({paper_soak.start_date}~{paper_soak.end_date})",
            threshold=f"浸泡交易日 >= {min_soak_days} 天 (优秀 >= {excellent_soak_days} 天)",
            detail="新策略进入实盘前必须在 paper 账本完成充分模拟盘浸泡",
        )
    )
    if not soak_ok:
        insufficient_reasons.append(f"模拟盘浸泡样本不足 ({soak_days} < {min_soak_days} 交易日)")

    # 4. Paper execution shortfall deviation vs backtest slippage assumption
    filled_orders = int(paper_soak.matched_count) + int(paper_soak.partial_count)
    if paper_soak.signal_order_count == 0 or filled_orders == 0:
        slip_ok = soak_ok
        slip_excellent = False
        slip_actual = (
            f"浸泡期尚无已成交信号单（建议单={paper_soak.signal_order_count}, 成交=0）"
        )
        if not soak_ok:
            pass
    else:
        dev = abs(float(paper_soak.slippage_deviation_bps))
        slip_ok = dev <= max_slippage_dev_bps
        slip_excellent = dev <= excellent_slippage_dev_bps
        slip_actual = (
            f"实测滑点={paper_soak.weighted_slippage_bps:+.2f} bps vs 假设={paper_soak.assumed_slippage_bps:.1f} bps "
            f"(偏差={paper_soak.slippage_deviation_bps:+.2f} bps)"
        )
        if not slip_ok:
            block_reasons.append(
                f"模拟盘实测执行缺口偏差超限 ({paper_soak.slippage_deviation_bps:+.2f} bps, 允许 ±{max_slippage_dev_bps:.0f} bps)"
            )
    checks.append(
        L5GateCheck(
            name="paper_execution_shortfall",
            passed=slip_ok,
            actual=slip_actual,
            threshold=f"实测滑点相对回测假设偏差 <= ±{max_slippage_dev_bps:.0f} bps (优秀 <= ±{excellent_slippage_dev_bps:.0f} bps)",
            detail="检验 14:30 尾盘实测执行摩擦是否显著偏离回测假设",
        )
    )

    # 5. Paper manual discipline (skip rate)
    skip_rate = float(paper_soak.manual_skip_rate)
    if paper_soak.signal_order_count == 0:
        skip_ok = soak_ok
        skip_excellent = False
        skip_actual = "浸泡期无建议单记录"
    else:
        skip_ok = skip_rate <= max_skip_rate
        skip_excellent = skip_rate <= excellent_skip_rate
        skip_actual = (
            f"人工跳过/漏单率={skip_rate:.1%} "
            f"(漏单 {paper_soak.missed_count} / 建议单 {paper_soak.signal_order_count}, 成交率 {paper_soak.fill_rate:.1%})"
        )
        if not skip_ok:
            block_reasons.append(
                f"模拟盘人工跳过率过高 ({skip_rate:.1%} > {max_skip_rate:.0%})"
            )
    checks.append(
        L5GateCheck(
            name="paper_manual_discipline",
            passed=skip_ok,
            actual=skip_actual,
            threshold=f"人工跳过率 <= {max_skip_rate:.0%} (优秀 <= {excellent_skip_rate:.0%})",
            detail="防止情绪化人工跳单破坏系统执行纪律",
        )
    )

    all_reasons = insufficient_reasons + block_reasons
    passed = all(c.passed for c in checks)
    if passed and exp_excellent and soak_excellent and slip_excellent and skip_excellent:
        tier = "EXCELLENT"
    elif passed:
        tier = "PASS"
    elif insufficient_reasons and not block_reasons:
        tier = "INSUFFICIENT_DATA"
    else:
        tier = "FAIL"

    if passed:
        summary = (
            f"L5 发布门禁通过 ({tier})：证据包哈希={cand_hash[:12]}…、"
            f"实验#{experiment_id} (DSR={experiment_dsr:.3f})、"
            f"paper浸泡={soak_days}天、滑点偏差={paper_soak.slippage_deviation_bps:+.1f}bps、"
            f"跳过率={skip_rate:.1%}"
        )
    elif tier == "INSUFFICIENT_DATA":
        summary = "L5 发布门禁阻断 (INSUFFICIENT_DATA · 证据不足)：" + "；".join(all_reasons)
    else:
        summary = "L5 发布门禁阻断 (FAIL)：" + "；".join(all_reasons)

    return L5GateResult(
        passed=passed,
        tier=tier,
        candidate_content_hash=cand_hash,
        dataset_hash=ds_hash,
        experiment_id=experiment_id,
        checks=checks,
        block_reasons=all_reasons,
        summary=summary,
    )


def _select_linked_experiment(
    experiments: list[ExperimentRecord],
    *,
    experiment_id: int | None,
    dataset_hash: str,
    scoring_mode: str,
) -> ExperimentRecord | None:
    if experiment_id is not None:
        return next((e for e in experiments if e.id == int(experiment_id)), None)
    if not experiments:
        return None

    def _exp_ds_hash(exp: ExperimentRecord) -> str:
        dv = (exp.params or {}).get("data_version") or {}
        return str(dv.get("dataset_hash") or "")

    # Prefer latest walk_forward matching current dataset_hash & scoring_mode, then any matching dataset_hash
    for split_pref in ("walk_forward", None):
        for exp in experiments:
            if split_pref is not None and exp.split_type != split_pref:
                continue
            if dataset_hash and _exp_ds_hash(exp) != dataset_hash:
                continue
            if scoring_mode and exp.scoring_mode != scoring_mode:
                continue
            return exp
    return None


def build_release_evidence_pack(
    service: Any,
    *,
    source: str = "draft",
    draft_id: str = "default",
    strategy_key: str | None = None,
    release_id: int | None = None,
    experiment_id: int | None = None,
    account: str = "paper",
    start_date: str | None = None,
    end_date: str | None = None,
    min_soak_days: int = 20,
    gate_summaries: dict[str, dict[str, Any]] | None = None,
) -> ReleaseEvidencePack:
    """Build a read-only L5 ReleaseEvidencePack binding candidate config, dataset, experiment & paper soak."""
    repo = ReleaseRepository(service.db)
    draft_revision: int | None = None
    resolved_release_id: int | None = None
    version_tag = ""

    if source == "release":
        rel = (
            repo.get_release(release_id)
            if release_id is not None
            else repo.get_active_release(strategy_key=strategy_key)
        )
        if rel is None:
            raise ValueError(f"发布版本不存在: release_id={release_id}")
        strategy_json = dict(rel.strategy_json)
        profiles_json = dict(rel.profiles_json)
        universe_spec_json = dict(rel.universe_spec_json)
        resolved_universe_json = list(rel.resolved_universe_json)
        content_hash = str(rel.content_hash)
        resolved_release_id = rel.release_id
        version_tag = rel.version_tag
    else:
        draft = repo.get_draft(draft_id=draft_id, strategy_key=strategy_key)
        strategy_json = dict(draft.strategy_json)
        profiles_json = dict(draft.profiles_json)
        universe_spec_json = dict(draft.universe_spec_json)
        resolved_universe_json = list(draft.resolved_universe_json)
        content_hash = compute_release_content_hash(
            strategy_json, profiles_json, universe_spec_json, resolved_universe_json
        )
        draft_revision = draft.revision
        resolved_release_id = draft.base_release_id

    scoring_mode = str(strategy_json.get("scoring_mode") or service.config.strategy.scoring_mode)
    profile_name = str(strategy_json.get("active_profile") or service.config.strategy.active_profile)

    cur_ver = service.db.compute_current_data_version()
    dataset_hash = str(cur_ver.get("dataset_hash") or "")

    exps = service.db.list_experiments(limit=200)
    linked_exp = _select_linked_experiment(
        exps,
        experiment_id=experiment_id,
        dataset_hash=dataset_hash,
        scoring_mode=scoring_mode,
    )
    exp_ds_hash = ""
    exp_cfg_hash = ""
    if linked_exp is not None:
        dv = (linked_exp.params or {}).get("data_version") or {}
        exp_ds_hash = str(dv.get("dataset_hash") or "")
        exp_cfg_hash = str((linked_exp.params or {}).get("config_content_hash") or "")

    paper_soak = collect_paper_soak_summary(
        service,
        account=account,
        start_date=start_date,
        end_date=end_date,
    )
    l5_gate = evaluate_l5_gate(
        content_hash=content_hash,
        dataset_hash=dataset_hash,
        paper_soak=paper_soak,
        experiment_id=(linked_exp.id if linked_exp is not None else None),
        experiment_dataset_hash=exp_ds_hash,
        experiment_content_hash=exp_cfg_hash,
        experiment_dsr=(linked_exp.dsr if linked_exp is not None else None),
        min_soak_days=min_soak_days,
    )

    return ReleaseEvidencePack(
        generated_at=now_cn_iso(),
        source=source,
        draft_id=draft_id,
        draft_revision=draft_revision,
        release_id=resolved_release_id,
        version_tag=version_tag,
        content_hash=content_hash,
        dataset_hash=dataset_hash,
        code_version=_get_code_version(),
        scoring_mode=scoring_mode,
        profile_name=profile_name,
        experiment_id=(linked_exp.id if linked_exp is not None else None),
        experiment_tag=(linked_exp.tag if linked_exp is not None else ""),
        experiment_split_type=(linked_exp.split_type if linked_exp is not None else ""),
        experiment_dataset_hash=exp_ds_hash,
        experiment_content_hash=exp_cfg_hash,
        experiment_dsr=(linked_exp.dsr if linked_exp is not None else None),
        experiment_trial_count=(linked_exp.trial_count if linked_exp is not None else 0),
        gate_summaries=dict(gate_summaries or {}),
        paper_soak=paper_soak,
        l5_gate=l5_gate,
    )
