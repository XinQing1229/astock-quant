import React, { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { X, AlertTriangle, CheckCircle2, Ban, RefreshCw } from "lucide-react";
import {
  ApiError,
  confirmFrontTrades,
  createBatchUuid,
  skipFrontOrder,
  type AccountType,
  type ActionableOrderView,
} from "../../api/client";
import { formatPrice } from "../../theme/chartTokens";

interface OrderConfirmModalProps {
  open: boolean;
  mode?: "confirm" | "skip";
  account: AccountType;
  tradeDate: string;
  releaseId: number;
  versionTag: string;
  isIntradayPreview: boolean;
  hasNewerRelease?: boolean;
  onRefreshForNewRelease?: () => void;
  order: ActionableOrderView | null;
  onClose: () => void;
  onSuccess: () => void;
}

export const OrderConfirmModal: React.FC<OrderConfirmModalProps> = ({
  open,
  mode = "confirm",
  account,
  tradeDate,
  releaseId,
  versionTag,
  isIntradayPreview,
  hasNewerRelease = false,
  onRefreshForNewRelease,
  order,
  onClose,
  onSuccess,
}) => {
  const [sharesInput, setSharesInput] = useState<string>("0");
  const [priceInput, setPriceInput] = useState<string>("");
  const [note, setNote] = useState<string>("");
  const [liveConfirmed, setLiveConfirmed] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string>("");

  // Reset form state whenever modal opens for a new order
  useEffect(() => {
    if (!open || !order) return;
    const nextShares = Math.max(0, order.remaining_shares);
    const nextPrice = Number(order.suggested_limit_price || order.ref_price || 0);
    setSharesInput(String(nextShares));
    setPriceInput(nextPrice > 0 ? String(nextPrice) : "");
    setNote("");
    setLiveConfirmed(false);
    setSubmitting(false);
    setErrorMsg("");
  }, [open, mode, order?.code, order?.side, order?.remaining_shares, order?.suggested_limit_price, order?.ref_price]);

  useEffect(() => {
    if (!open || !order) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !submitting) onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, order, submitting, onClose]);

  // Stable batch UUID per modal session so retries / double-clicks hit backend idempotency
  const batchUuid = useMemo(() => createBatchUuid(), [open, mode, order?.code, order?.side]);

  if (!open || !order) return null;

  const isLive = account === "live";
  const isBuy = order.side === "BUY";
  const isSkipMode = mode === "skip";
  const parsedShares = Number.parseInt(sharesInput, 10);
  const parsedPrice = Number.parseFloat(priceInput);

  const versionConflict = hasNewerRelease || errorMsg.includes("活跃发布版本已变更");

  const handleRefreshNewRelease = () => {
    onClose();
    onRefreshForNewRelease?.();
  };

  const validationError = (() => {
    if (hasNewerRelease) {
      return `后台已发布更新的生产版本（当前快照来自 ${versionTag}），旧版本建议单已锁定；请先点击「按新版本重算」后再确认成交。`;
    }
    if (isIntradayPreview) {
      return "14:30 前盘中预览态已锁定，禁止确认成交。";
    }
    if (isBuy && order.protected_holding) {
      return "脱池保护态持仓禁止买入或加仓。";
    }
    if (!Number.isInteger(parsedShares) || parsedShares <= 0) {
      return "成交股数必须为正整数。";
    }
    if (parsedShares > order.remaining_shares) {
      return `成交股数 (${parsedShares}) 不能超过剩余可确认股数 (${order.remaining_shares})。`;
    }
    if (isBuy && parsedShares % 100 !== 0) {
      return "买入股数必须为 100 股整数倍。";
    }
    if (!isBuy && parsedShares % 100 !== 0 && parsedShares !== order.current_shares) {
      return "卖出股数必须为 100 股整数倍（零股仅允许一次性清仓）。";
    }
    if (!Number.isFinite(parsedPrice) || parsedPrice <= 0) {
      return "成交均价必须大于 0。";
    }
    if (isLive && !liveConfirmed) {
      return "请先勾选确认本次记账归属 LIVE 实盘账本。";
    }
    return "";
  })();

  const handleConfirm = async () => {
    if (validationError || submitting) return;
    setSubmitting(true);
    setErrorMsg("");
    try {
      await confirmFrontTrades({
        account,
        trade_date: tradeDate,
        expected_active_release_id: releaseId,
        submission_batch_uuid: batchUuid,
        entries: [
          {
            code: order.code,
            side: order.side,
            shares: parsedShares,
            price: parsedPrice,
            note: note.trim() || `前台确认 (${versionTag})`,
            name: order.name,
            entry_atr: 0,
          },
        ],
      });
      onSuccess();
      onClose();
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(err.detail);
      } else {
        setErrorMsg(err instanceof Error ? err.message : "提交失败");
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleSkip = async () => {
    if (submitting) return;
    setSubmitting(true);
    setErrorMsg("");
    try {
      await skipFrontOrder({
        account,
        trade_date: tradeDate,
        expected_active_release_id: releaseId,
        idempotency_key: `skip:${batchUuid}:${order.code}:${order.side}`,
        code: order.code,
        side: order.side,
        reason: note.trim() || "前台手动跳过",
      });
      onSuccess();
      onClose();
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err.detail : "跳过失败");
    } finally {
      setSubmitting(false);
    }
  };

  const modalContent = (
    <div
      data-testid="order-confirm-modal"
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
    >
      <div
        className="fixed inset-0 bg-slate-900/50 transition-opacity"
        onClick={() => {
          if (!submitting) onClose();
        }}
        aria-hidden="true"
      />
      <div
        role="dialog"
        aria-modal="true"
        className="relative z-10 w-full max-w-md rounded-2xl bg-white shadow-2xl overflow-hidden border border-slate-200"
      >
        <div
          className={`px-5 py-4 flex items-center justify-between ${
            isLive && !isSkipMode ? "bg-red-600 text-white" : "bg-slate-800 text-white"
          }`}
        >
          <div>
            <div className="text-xs font-bold uppercase tracking-wider opacity-90">
              {isLive
                ? isSkipMode
                  ? "LIVE 实盘账本 · 跳过建议"
                  : "LIVE 实盘账本 · 二次锁定确认"
                : "PAPER 模拟盘账本"}{" "}
              · {versionTag}
            </div>
            <h3 className="text-lg font-bold mt-0.5">
              {isSkipMode
                ? `跳过${isBuy ? "买入" : "卖出"}建议`
                : isBuy
                  ? "确认买入成交"
                  : "确认卖出成交"}{" "}
              · {order.name} ({order.code})
            </h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-lg hover:bg-white/15 cursor-pointer"
            aria-label="关闭弹窗"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="p-5 space-y-4">
          <div className="grid grid-cols-3 gap-2 rounded-xl bg-slate-50 p-3 text-xs">
            <div>
              <div className="text-slate-500">建议总股数</div>
              <div className="font-semibold text-slate-900 mt-0.5">
                {order.suggested_shares} 股
              </div>
            </div>
            <div>
              <div className="text-slate-500">已确认 / 剩余</div>
              <div className="font-semibold text-slate-900 mt-0.5">
                {order.confirmed_shares} / {order.remaining_shares} 股
              </div>
            </div>
            <div>
              <div className="text-slate-500">建议限价</div>
              <div className="font-semibold text-slate-900 mt-0.5">
                {formatPrice(order.suggested_limit_price || order.ref_price)}
              </div>
            </div>
          </div>

          {isSkipMode ? (
            <>
              <div className="rounded-xl border border-slate-200 bg-slate-50/70 px-3.5 py-2.5 text-xs text-slate-600">
                跳过后本次决策将不再提示该建议单，也不会写入账本成交记录。
              </div>

              <label className="block text-sm">
                <span className="text-slate-700 font-medium">跳过原因（可选）</span>
                <input
                  type="text"
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="如：价格偏高、暂不加仓或已手动处理"
                  className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-800 focus:outline-none"
                />
              </label>

              {errorMsg && (
                <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
                  {errorMsg}
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={onClose}
                  className="px-3 py-2 rounded-lg text-xs font-medium text-slate-600 hover:bg-slate-100 cursor-pointer"
                >
                  取消
                </button>
                {versionConflict && onRefreshForNewRelease ? (
                  <button
                    type="button"
                    onClick={handleRefreshNewRelease}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-amber-600 text-xs font-semibold text-white hover:bg-amber-700 cursor-pointer"
                  >
                    <RefreshCw className="w-3.5 h-3.5" />
                    按新版本重算
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleSkip}
                    disabled={submitting || hasNewerRelease}
                    data-testid="skip-order-btn"
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-slate-800 text-xs font-semibold text-white hover:bg-slate-900 cursor-pointer disabled:opacity-40"
                  >
                    <Ban className="w-3.5 h-3.5" />
                    {submitting ? "提交中..." : "确认跳过"}
                  </button>
                )}
              </div>
            </>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-3">
                <label className="block text-sm">
                  <span className="text-slate-700 font-medium">实际成交股数</span>
                  <input
                    type="number"
                    step={100}
                    min={1}
                    max={order.remaining_shares}
                    value={sharesInput}
                    onChange={(e) => setSharesInput(e.target.value)}
                    data-testid="confirm-shares-input"
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-800 focus:outline-none"
                  />
                </label>
                <label className="block text-sm">
                  <span className="text-slate-700 font-medium">实际成交均价 (¥)</span>
                  <input
                    type="number"
                    step="0.001"
                    min="0.001"
                    value={priceInput}
                    onChange={(e) => setPriceInput(e.target.value)}
                    data-testid="confirm-price-input"
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-800 focus:outline-none"
                  />
                </label>
              </div>

              <label className="block text-sm">
                <span className="text-slate-700 font-medium">备注（可选）</span>
                <input
                  type="text"
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="如：部分成交，余量继续保留"
                  className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-800 focus:outline-none"
                />
              </label>

              {isLive && (
                <label className="flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 p-3 text-xs text-red-900 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={liveConfirmed}
                    onChange={(e) => setLiveConfirmed(e.target.checked)}
                    data-testid="live-lock-checkbox"
                    className="mt-0.5"
                  />
                  <span>
                    我已核对券商 App 实际成交，确认记入 <strong>LIVE 实盘账本</strong>（幂等批次{" "}
                    <code className="font-mono">{batchUuid.slice(0, 8)}</code>）。
                  </span>
                </label>
              )}

              {validationError && (
                <div
                  data-testid="confirm-validation-error"
                  className="flex items-center gap-2 rounded-lg bg-amber-50 border border-amber-200 px-3 py-2 text-xs text-amber-800"
                >
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  <span>{validationError}</span>
                </div>
              )}

              {errorMsg && (
                <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
                  {errorMsg}
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={onClose}
                  className="px-3 py-2 rounded-lg text-xs font-medium text-slate-600 hover:bg-slate-100 cursor-pointer"
                >
                  取消
                </button>
                {versionConflict && onRefreshForNewRelease ? (
                  <button
                    type="button"
                    onClick={handleRefreshNewRelease}
                    data-testid="modal-refresh-release-btn"
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-amber-600 text-xs font-semibold text-white hover:bg-amber-700 cursor-pointer"
                  >
                    <RefreshCw className="w-3.5 h-3.5" />
                    按新版本重算
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleConfirm}
                    disabled={Boolean(validationError) || submitting}
                    data-testid="submit-confirm-btn"
                    className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-semibold text-white cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
                      isBuy ? "bg-red-600 hover:bg-red-700" : "bg-green-600 hover:bg-green-700"
                    }`}
                  >
                    <CheckCircle2 className="w-4 h-4" />
                    {submitting ? "提交中..." : "确认成交入账"}
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );

  return typeof document !== "undefined"
    ? createPortal(modalContent, document.body)
    : modalContent;
};
