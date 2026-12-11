import React, { useEffect, useState } from "react";
import { X, AlertTriangle, CheckCircle2, Ban, RefreshCw } from "lucide-react";
import {
  ApiError,
  confirmFrontTrades,
  createBatchUuid,
  skipFrontOrder,
  type AccountType,
  type ActionableOrderView,
} from "@/api/client";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { formatPrice } from "@/lib/format";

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
  const [batchUuid, setBatchUuid] = useState<string>(() => createBatchUuid());

  const orderCode = order?.code;
  const orderSide = order?.side;
  const orderRemainingShares = order?.remaining_shares ?? 0;
  const orderSuggestedPrice = Number(order?.suggested_limit_price || order?.ref_price || 0);

  // Reset form state and generate a fresh idempotency batch UUID whenever modal opens for an order
  useEffect(() => {
    if (!open || !orderCode) return;
    setSharesInput(String(Math.max(0, orderRemainingShares)));
    setPriceInput(orderSuggestedPrice > 0 ? String(orderSuggestedPrice) : "");
    setNote("");
    setLiveConfirmed(false);
    setSubmitting(false);
    setErrorMsg("");
    setBatchUuid(createBatchUuid());
  }, [open, mode, orderCode, orderSide, orderRemainingShares, orderSuggestedPrice]);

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

  return (
    <Dialog
      open={open && Boolean(order)}
      onClose={onClose}
      closeDisabled={submitting}
      testId="order-confirm-modal"
    >
      <div
        className={`flex items-center justify-between px-5 py-4 ${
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
          <h3 className="mt-0.5 text-lg font-bold">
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
          className="cursor-pointer rounded-lg p-1 hover:bg-white/15"
          aria-label="关闭弹窗"
        >
          <X className="h-5 w-5" />
        </button>
      </div>

      <div className="space-y-4 p-5">
        <div className="grid grid-cols-3 gap-2 rounded-xl bg-slate-50 p-3 text-xs">
          <div>
            <div className="text-slate-500">建议总股数</div>
            <div className="mt-0.5 font-semibold text-slate-900">{order.suggested_shares} 股</div>
          </div>
          <div>
            <div className="text-slate-500">已确认 / 剩余</div>
            <div className="mt-0.5 font-semibold text-slate-900">
              {order.confirmed_shares} / {order.remaining_shares} 股
            </div>
          </div>
          <div>
            <div className="text-slate-500">建议限价</div>
            <div className="mt-0.5 font-semibold text-slate-900">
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
              <span className="font-medium text-slate-700">跳过原因（可选）</span>
              <input
                type="text"
                value={note}
                onChange={(e) => setNote(e.target.value)}
                placeholder="如：价格偏高、暂不加仓或已手动处理"
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-800 focus:outline-none"
              />
            </label>

            {errorMsg && (
              <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                {errorMsg}
              </div>
            )}

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button variant="ghost" size="md" onClick={onClose}>
                取消
              </Button>
              {versionConflict && onRefreshForNewRelease ? (
                <Button variant="amber" size="md" onClick={handleRefreshNewRelease}>
                  <RefreshCw className="h-3.5 w-3.5" />
                  按新版本重算
                </Button>
              ) : (
                <Button
                  variant="primary"
                  size="md"
                  onClick={handleSkip}
                  disabled={submitting || hasNewerRelease}
                  data-testid="skip-order-btn"
                >
                  <Ban className="h-3.5 w-3.5" />
                  {submitting ? "提交中..." : "确认跳过"}
                </Button>
              )}
            </div>
          </>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-3">
              <label className="block text-sm">
                <span className="font-medium text-slate-700">实际成交股数</span>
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
                <span className="font-medium text-slate-700">实际成交均价 (¥)</span>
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
              <span className="font-medium text-slate-700">备注（可选）</span>
              <input
                type="text"
                value={note}
                onChange={(e) => setNote(e.target.value)}
                placeholder="如：部分成交，余量继续保留"
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-800 focus:outline-none"
              />
            </label>

            {isLive && (
              <label className="flex cursor-pointer items-start gap-2 rounded-xl border border-red-200 bg-red-50 p-3 text-xs text-red-900">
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
                className="flex items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
              >
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>{validationError}</span>
              </div>
            )}

            {errorMsg && (
              <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                {errorMsg}
              </div>
            )}

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button variant="ghost" size="md" onClick={onClose}>
                取消
              </Button>
              {versionConflict && onRefreshForNewRelease ? (
                <Button
                  variant="amber"
                  size="md"
                  onClick={handleRefreshNewRelease}
                  data-testid="modal-refresh-release-btn"
                >
                  <RefreshCw className="h-3.5 w-3.5" />
                  按新版本重算
                </Button>
              ) : (
                <Button
                  variant={isBuy ? "buy" : "sell"}
                  size="md"
                  onClick={handleConfirm}
                  disabled={Boolean(validationError) || submitting}
                  data-testid="submit-confirm-btn"
                >
                  <CheckCircle2 className="h-4 w-4" />
                  {submitting ? "提交中..." : "确认成交入账"}
                </Button>
              )}
            </div>
          </>
        )}
      </div>
    </Dialog>
  );
};
