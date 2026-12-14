export const JOB_STAGE_LABELS: Record<string, string> = {
  queued: "排队等待执行",
  running: "正在执行",
  loading_bars: "正在加载本地历史日线",
  fetching_quotes: "正在拉取 14:30 实时盘口行情",
  allocating_orders: "正在计算信号与生成建议单",
  syncing_data: "正在同步行情数据",
  fetching_bars: "正在拉取最新盘口与日线",
  computing_signals: "正在计算信号与风控",
  saving_snapshot: "正在写入决策快照",
  completed: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
};

export const MARKET_REGIME_LABELS: Record<string, string> = {
  BULL: "牛市进攻",
  NEUTRAL: "震荡平衡",
  BEAR: "熊市防御",
  DEFENSIVE: "防御保守",
  RISK_OFF: "风控避险",
};

export const ORDER_KIND_LABELS: Record<string, string> = {
  STOP_LOSS: "硬止损",
  HARD_STOP: "硬止损",
  TRAILING_STOP: "移动止盈",
  BREAKOUT_BUY: "突破买入",
  PULLBACK_BUY: "回踩买入",
  LIMIT_BUY: "限价买入",
  LIMIT_SELL: "限价卖出",
  TAKE_PROFIT: "止盈卖出",
  BUY_TRIGGER: "买点触发",
  SELL_TRIGGER: "卖点警戒",
};

export const DIFF_CHANGE_LABELS: Record<string, string> = {
  added: "新增",
  removed: "移除",
  modified: "修改",
};

export const JOB_STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export const FACTOR_LABELS: Record<string, string> = {
  trend_quality: "趋势质量",
  tail_stability: "尾部稳定",
  volume_price_alpha: "量价 Alpha",
  pullback_control: "回撤控制",
  fundamental_quality: "基本面质量",
};
