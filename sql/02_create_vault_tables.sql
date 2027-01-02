-- ===========================================================================
-- 不可再生客观事实沉淀库（独立存储于 data/user_vault.db，严禁 DROP / 删除重建）
-- 设计原则：
--   1. 只存客观发生过的原子事实与稀缺外部历史快照，不存随时可重算的策略派生结论；
--   2. 表结构只允许向前兼容 ADD COLUMN IF NOT EXISTS，永不删列或破坏旧列语义；
--   3. 实盘账本类表均预留 extra_json 扩展列，确保未来策略演进不破坏历史数据。
-- ===========================================================================

-- 涨停股池原始快照（东方财富仅保留近 ~60 天）
CREATE TABLE IF NOT EXISTS zt_pool_daily (
    trade_date      DATE    NOT NULL,
    symbol          VARCHAR NOT NULL,
    name            VARCHAR,
    close           DOUBLE,             -- 最新价（收盘）
    pct_change      DOUBLE,             -- 涨跌幅 %
    amount          DOUBLE,             -- 成交额
    floatmv         DOUBLE,             -- 流通市值
    turnover        DOUBLE,             -- 换手率 %
    seal_amount     DOUBLE,             -- 封板资金
    first_seal_time VARCHAR,            -- 首次封板时间 HHMMSS
    last_seal_time  VARCHAR,            -- 最后封板时间 HHMMSS
    open_count      INTEGER,            -- 炸板次数
    zt_stat         VARCHAR,            -- 涨停统计 n/m（m天内n次涨停）
    consecutive     INTEGER,            -- 连板数
    industry        VARCHAR,            -- 所属行业
    PRIMARY KEY (trade_date, symbol)
);

-- 跌停股池原始快照
CREATE TABLE IF NOT EXISTS dt_pool_daily (
    trade_date     DATE    NOT NULL,
    symbol         VARCHAR NOT NULL,
    name           VARCHAR,
    close          DOUBLE,
    pct_change     DOUBLE,
    amount         DOUBLE,
    floatmv        DOUBLE,
    turnover       DOUBLE,
    seal_amount    DOUBLE,              -- 板上成交额（封单资金）
    last_seal_time VARCHAR,             -- 最后封板时间
    consecutive_dt INTEGER,             -- 连续跌停天数
    open_count     INTEGER,             -- 开板次数
    industry       VARCHAR,
    PRIMARY KEY (trade_date, symbol)
);

-- 炸板股池原始快照
CREATE TABLE IF NOT EXISTS zbgc_pool_daily (
    trade_date      DATE    NOT NULL,
    symbol          VARCHAR NOT NULL,
    name            VARCHAR,
    close           DOUBLE,
    pct_change      DOUBLE,
    amount          DOUBLE,
    floatmv         DOUBLE,
    turnover        DOUBLE,
    speed           DOUBLE,             -- 涨速
    first_seal_time VARCHAR,            -- 首次封板时间
    open_count      INTEGER,            -- 炸板次数
    zt_stat         VARCHAR,            -- 涨停统计
    amplitude       DOUBLE,             -- 振幅 %
    industry        VARCHAR,
    PRIMARY KEY (trade_date, symbol)
);

-- 东财行业分类（个股映射）
CREATE TABLE IF NOT EXISTS industry_member (
    symbol          VARCHAR PRIMARY KEY,
    industry_name   VARCHAR
);

-- 当前活跃持仓表（实盘用户状态）
CREATE TABLE IF NOT EXISTS portfolio_positions (
    symbol              VARCHAR PRIMARY KEY,
    name                VARCHAR,
    primary_theme       VARCHAR,
    industry_name       VARCHAR,
    entry_date          DATE    NOT NULL,
    entry_price_bfq     DOUBLE  NOT NULL,
    entry_hfq_factor    DOUBLE  DEFAULT 1.0,  -- 入场日复权因子，用于持仓期除权除息自动折算防误止损
    shares              INTEGER NOT NULL,     -- 持仓股数（100整数倍）
    init_stop_bfq       DOUBLE  NOT NULL,     -- 初始硬止损价（不复权）
    current_stop_bfq    DOUBLE  NOT NULL,     -- 当前动态上移后的止损价（不复权）
    risk_1r_yuan        DOUBLE  NOT NULL,     -- 初始单笔最大计划亏损额（元）
    highest_close_bfq   DOUBLE,               -- 入场以来最高收盘价
    holding_days        INTEGER DEFAULT 0,
    is_leader_mode      BOOLEAN DEFAULT FALSE,-- 15日涨超20%激活领头羊MA20宽幅持仓
    entry_strategy      VARCHAR,
    strategy            VARCHAR DEFAULT '',
    theme_stage_group   VARCHAR DEFAULT 'UNMAPPED',
    role_group          VARCHAR DEFAULT 'UNMAPPED',
    updated_date        DATE,
    extra_json          VARCHAR DEFAULT '{}'  -- 向前兼容扩展字段（JSON）
);

-- 实盘交割账本（永久客观成交事实，只增不改）
CREATE TABLE IF NOT EXISTS trades_ledger (
    trade_id            VARCHAR PRIMARY KEY,
    trade_date          DATE    NOT NULL,
    symbol              VARCHAR NOT NULL,
    name                VARCHAR,
    side                VARCHAR NOT NULL,     -- 'BUY' | 'SELL'
    planned_price       DOUBLE,
    actual_fill_price   DOUBLE  NOT NULL,
    shares              INTEGER NOT NULL,
    commission_tax      DOUBLE  DEFAULT 0.0,
    slippage_bps        DOUBLE,               -- 相对计划价滑点（统一按不利方向为正 bps）
    realized_pnl_yuan   DOUBLE,               -- 仅 SELL 填写净盈亏（元）
    realized_r          DOUBLE,               -- 仅 SELL 填写实现 R 倍数
    exit_reason         VARCHAR,
    primary_theme       VARCHAR DEFAULT '',
    entry_strategy      VARCHAR,
    strategy            VARCHAR DEFAULT '',
    theme_stage_group   VARCHAR DEFAULT 'UNMAPPED',
    role_group          VARCHAR DEFAULT 'UNMAPPED',
    created_at          TIMESTAMP,
    extra_json          VARCHAR DEFAULT '{}'  -- 向前兼容扩展字段（JSON）
);

-- 账户每日净值与回撤归因表（客观账户资金快照）
CREATE TABLE IF NOT EXISTS account_nav_daily (
    trade_date          DATE    PRIMARY KEY,
    equity_yuan         DOUBLE  NOT NULL,
    cash_yuan           DOUBLE  NOT NULL,
    market_value_yuan   DOUBLE  NOT NULL,
    exposure_pct        DOUBLE,
    daily_return_pct    DOUBLE,
    peak_equity_yuan    DOUBLE,
    drawdown_pct        DOUBLE,               -- 负数表示回撤（如 -0.085 = -8.5%）
    open_positions      INTEGER,
    extra_json          VARCHAR DEFAULT '{}'  -- 向前兼容扩展字段（JSON）
);

-- 每日盘后产出的《次日交易执行指令单》（时点决策快照，独立沉淀防主库重建丢失）
CREATE TABLE IF NOT EXISTS swing_order_sheet_daily (
    plan_for_date       DATE    NOT NULL,     -- 计划执行日（次一交易日或基准日 T）
    as_of_date          DATE    NOT NULL,     -- 所依据的收盘数据日期 T
    order_side          VARCHAR NOT NULL,     -- 'SELL' | 'UPDATE_STOP' | 'BUY'
    priority_rank       INTEGER NOT NULL,
    symbol              VARCHAR NOT NULL,
    name                VARCHAR,
    primary_theme       VARCHAR,
    action_reason       VARCHAR,
    shares              INTEGER,              -- 建议买卖股数（100股整数倍）
    ref_close_bfq       DOUBLE,               -- T日不复权收盘价
    limit_low_bfq       DOUBLE,               -- 次日开盘允许成交下界
    limit_high_bfq      DOUBLE,               -- 次日开盘允许追价上界
    stop_price_bfq      DOUBLE,               -- 对应止损保护价
    planned_weight_pct  DOUBLE,               -- 占总权益比例 %
    planned_risk_pct    DOUBLE,               -- 单笔净值风险比例 %
    expected_r          DOUBLE,               -- 历史同类条件样本外期望 R
    strategy            VARCHAR DEFAULT '',
    theme_stage_group   VARCHAR DEFAULT 'UNMAPPED',
    role_group          VARCHAR DEFAULT 'UNMAPPED',
    extra_json          VARCHAR DEFAULT '{}', -- 向前兼容扩展字段（JSON）
    PRIMARY KEY (as_of_date, order_side, symbol)
);
