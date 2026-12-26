-- 合格股票池缓存：排除 ST/退市/北交所/B股，随股票名称/分类数据更新时刷新
CREATE TABLE IF NOT EXISTS stock_pool (
    symbol VARCHAR PRIMARY KEY,
    name   VARCHAR
);

-- 板块每日涨跌幅缓存：每日 raw_basic_daily 写入后刷新一次
-- block RPS 的多周期复合收益率仅基于此表做窗口函数，无需再扫大表
CREATE TABLE IF NOT EXISTS block_daily_pct (
    trade_date    DATE    NOT NULL,
    block_code    VARCHAR NOT NULL,
    block_name    VARCHAR,
    block_type    VARCHAR,
    block_pct_1d  DOUBLE,
    member_count  INTEGER,
    rising_count  INTEGER,
    limit_up_count INTEGER,
    PRIMARY KEY (trade_date, block_code)
);

CREATE TABLE IF NOT EXISTS rps_stock_daily (
    trade_date DATE NOT NULL,
    symbol VARCHAR NOT NULL,
    name VARCHAR,
    rps5 DOUBLE, rps10 DOUBLE, rps20 DOUBLE, rps50 DOUBLE, rps120 DOUBLE, rps250 DOUBLE,  -- 改为 DOUBLE
    pct_5d DOUBLE, pct_10d DOUBLE, pct_20d DOUBLE, pct_50d DOUBLE, pct_120d DOUBLE, pct_250d DOUBLE,
    close_qfq DOUBLE,
    hhv60_qfq DOUBLE, hhv150_qfq DOUBLE, hhv250_qfq DOUBLE,
    h_div_hhv60 DOUBLE, h_div_hhv150 DOUBLE, h_div_hhv250 DOUBLE,
    close_bfq DOUBLE, floatmv DOUBLE, totalmv DOUBLE, turnover DOUBLE, amount DOUBLE, change_pct DOUBLE,
    is_new_high_60 INTEGER, is_new_low_60 INTEGER, is_above_ma20 INTEGER,  -- 个股宽度标志位
    amt_iqr_upper DOUBLE, is_volume_surge INTEGER,                         -- 放量指标（线性插值 R-7：近20根有成交日线含当日，成交额 > Q3 + 1.5*IQR）
    amt_iqr_upper_tukey DOUBLE, is_volume_surge_tukey INTEGER,             -- 放量指标（Tukey 二分法：前后半段各自取中位数）
    PRIMARY KEY (trade_date, symbol)
);

-- 板块市场宽度：新高新低（NH-NL / High-Low Index）+ MA20 站上占比
CREATE TABLE IF NOT EXISTS block_breadth_daily (
    trade_date DATE NOT NULL,
    block_code VARCHAR NOT NULL,
    block_name VARCHAR,
    block_type VARCHAR,
    member_count       INTEGER,   -- 当日纳入计算的成员数（在 rps_stock_daily 中）
    new_high_count     INTEGER,   -- 60 日新高家数
    new_low_count      INTEGER,   -- 60 日新低家数
    nh_nl              INTEGER,    -- 新高 - 新低
    high_low_index     DOUBLE,    -- NH / (NH + NL) * 100
    high_low_index_ma10 DOUBLE,   -- High-Low Index 的 10 日均值（平滑）
    above_ma20_count   INTEGER,   -- 站上 MA20 的家数
    breadth_ma20       DOUBLE,    -- 站上 MA20 占比 %
    PRIMARY KEY (trade_date, block_code)
);

-- 全市场 TRIN（阿姆斯指标 Arms Index）：(上涨家数/下跌家数) / (上涨量/下跌量)
-- market: ALL=全A / SH=沪市 / SZ=深市 / BJ=北交所；<1 买方占优，>1 卖方占优
CREATE TABLE IF NOT EXISTS market_trin_daily (
    trade_date   DATE    NOT NULL,
    market       VARCHAR NOT NULL,
    adv_count    INTEGER,   -- 上涨家数（change_pct > 0）
    dec_count    INTEGER,   -- 下跌家数（change_pct < 0）
    flat_count   INTEGER,   -- 平盘家数
    adv_volume   DOUBLE,    -- 上涨股成交量合计
    dec_volume   DOUBLE,    -- 下跌股成交量合计
    adv_amount   DOUBLE,    -- 上涨股成交额合计
    dec_amount   DOUBLE,    -- 下跌股成交额合计
    ad_ratio     DOUBLE,    -- 涨跌家数比 adv / dec
    trin         DOUBLE,    -- TRIN（成交量口径，经典定义）
    trin_amt     DOUBLE,    -- TRIN（成交额口径，A股量价差异大时更稳健）
    trin_ma10    DOUBLE,    -- TRIN 10 日均值
    trin_open10  DOUBLE,    -- Open-10 TRIN：10 日累计家数/累计量 再求比值
    PRIMARY KEY (trade_date, market)
);

CREATE TABLE IF NOT EXISTS rps_block_daily (
    trade_date DATE NOT NULL,
    block_code VARCHAR NOT NULL,
    block_name VARCHAR,
    block_type VARCHAR,
    bkrps5 DOUBLE, bkrps10 DOUBLE, bkrps15 DOUBLE, bkrps20 DOUBLE, bkrps50 DOUBLE,  -- 改为 DOUBLE
    block_pct_1d DOUBLE, block_pct_5d DOUBLE, block_pct_10d DOUBLE, block_pct_20d DOUBLE, block_pct_50d DOUBLE,
    member_count INTEGER, rising_count INTEGER, limit_up_count INTEGER,
    PRIMARY KEY (trade_date, block_code)
);

CREATE TABLE IF NOT EXISTS sanxianhong_daily (
    trade_date DATE NOT NULL,
    symbol VARCHAR NOT NULL,
    name VARCHAR,
    rps5 DOUBLE, rps10 DOUBLE, rps20 DOUBLE,
    rps50 DOUBLE, rps120 DOUBLE, rps250 DOUBLE,  -- 改为 DOUBLE
    h_div_hhv150 DOUBLE,
    formula_version VARCHAR,
    join_date DATE, consecutive_days INTEGER, total_days_60d INTEGER,
    enter_pool_count_60d INTEGER, last_exit_date DATE,
    close_bfq DOUBLE, floatmv DOUBLE, change_pct DOUBLE, turnover DOUBLE,
    PRIMARY KEY (trade_date, symbol, formula_version)
);

-- ===========================================================================
-- 情绪周期：涨跌停/炸板股池（来自东方财富，akshare 同步）
-- symbol 统一存交易所前缀格式（SH/SZ/BJ + 6位），与 raw_* 表一致
-- ===========================================================================

-- 涨停股池 ak.stock_zt_pool_em
CREATE TABLE IF NOT EXISTS zt_pool_daily (
    trade_date    DATE    NOT NULL,
    symbol        VARCHAR NOT NULL,
    name          VARCHAR,
    close         DOUBLE,             -- 最新价（收盘）
    pct_change    DOUBLE,             -- 涨跌幅 %
    amount        DOUBLE,             -- 成交额
    floatmv       DOUBLE,             -- 流通市值
    turnover      DOUBLE,             -- 换手率 %
    seal_amount   DOUBLE,             -- 封板资金
    first_seal_time VARCHAR,          -- 首次封板时间 HHMMSS
    last_seal_time  VARCHAR,          -- 最后封板时间 HHMMSS
    open_count    INTEGER,            -- 炸板次数
    zt_stat       VARCHAR,            -- 涨停统计 n/m（m天内n次涨停）
    consecutive   INTEGER,            -- 连板数
    industry      VARCHAR,            -- 所属行业
    PRIMARY KEY (trade_date, symbol)
);

-- 跌停股池 ak.stock_zt_pool_dtgc_em
CREATE TABLE IF NOT EXISTS dt_pool_daily (
    trade_date    DATE    NOT NULL,
    symbol        VARCHAR NOT NULL,
    name          VARCHAR,
    close         DOUBLE,
    pct_change    DOUBLE,
    amount        DOUBLE,
    floatmv       DOUBLE,
    turnover      DOUBLE,
    seal_amount   DOUBLE,             -- 板上成交额（封单资金）
    last_seal_time VARCHAR,           -- 最后封板时间
    consecutive_dt INTEGER,           -- 连续跌停天数
    open_count    INTEGER,            -- 开板次数
    industry      VARCHAR,
    PRIMARY KEY (trade_date, symbol)
);

-- 炸板股池 ak.stock_zt_pool_zbgc_em
CREATE TABLE IF NOT EXISTS zbgc_pool_daily (
    trade_date    DATE    NOT NULL,
    symbol        VARCHAR NOT NULL,
    name          VARCHAR,
    close         DOUBLE,
    pct_change    DOUBLE,
    amount        DOUBLE,
    floatmv       DOUBLE,
    turnover      DOUBLE,
    speed         DOUBLE,             -- 涨速
    first_seal_time VARCHAR,          -- 首次封板时间
    open_count    INTEGER,            -- 炸板次数
    zt_stat       VARCHAR,            -- 涨停统计
    amplitude     DOUBLE,             -- 振幅 %
    industry      VARCHAR,
    PRIMARY KEY (trade_date, symbol)
);

-- 情绪周期每日聚合：赚钱/亏钱效应指标
CREATE TABLE IF NOT EXISTS sentiment_daily (
    trade_date          DATE NOT NULL,
    zt_count            INTEGER,   -- 涨停家数（收盘封住）
    dt_count            INTEGER,   -- 跌停家数
    zbgc_count          INTEGER,   -- 炸板家数
    zt_seal_rate        DOUBLE,    -- 涨停封板率 = zt / (zt + zbgc)
    dt_seal_rate        DOUBLE,    -- 跌停封板率 = dt 中开板次数=0 占比
    max_consecutive     INTEGER,   -- 最高连板（高度板）
    lianban_count       INTEGER,   -- 连板家数（连板数>=2）
    prev_zt_return      DOUBLE,    -- 昨日涨停今日收益（昨收→今收均值 %）
    prev_lianban_return DOUBLE,    -- 昨日连板今日收益 %
    prev_zbgc_return    DOUBLE,    -- 昨日炸板今日收益 %
    break_count         INTEGER,   -- 当日断板家数（连板>=2 次日未涨停）
    break_risk_count    INTEGER,   -- 断板后3日内最低价较断板前收盘跌幅过半家数
    break_risk_ratio    DOUBLE,    -- break_risk_count / break_count
    PRIMARY KEY (trade_date)
);

-- 东财行业分类（个股映射）
CREATE TABLE IF NOT EXISTS industry_member (
    symbol          VARCHAR PRIMARY KEY,
    industry_name   VARCHAR   -- 东财行业名称
);

-- 活跃度每日门槛（成交额分布，Python 从当日分布计算）
CREATE TABLE IF NOT EXISTS active_threshold_daily (
    trade_date  DATE PRIMARY KEY,
    pareto_amt  DOUBLE,   -- Pareto50% 门槛（亿）：前若干只占全市场成交额一半
    knee_amt    DOUBLE,   -- 右侧拐点门槛（亿）：主体与长尾的边界，可能为 NULL
    total_amt   DOUBLE,   -- 全市场成交额（亿）
    stock_count INTEGER   -- 有成交股票数
);

-- 活跃度每日在榜个股（zone: pareto=资金主力区 / knee=焦点龙头区）
CREATE TABLE IF NOT EXISTS active_pool_daily (
    trade_date       DATE NOT NULL,
    symbol           VARCHAR NOT NULL,
    zone             VARCHAR NOT NULL,   -- 'pareto' / 'knee'
    name             VARCHAR,
    amount_yi        DOUBLE,
    rps50 DOUBLE, rps120 DOUBLE, rps250 DOUBLE,
    change_pct DOUBLE, close_bfq DOUBLE, floatmv DOUBLE,
    consecutive_days INTEGER,            -- 连续在榜天数
    join_date        DATE,               -- 本轮进榜日
    PRIMARY KEY (trade_date, symbol, zone)
);

-- 形态选股每日信号（整合自 Sequoia-X 的 6 个 K 线技术形态策略）
CREATE TABLE IF NOT EXISTS strategy_signals_daily (
    trade_date    DATE    NOT NULL,
    strategy      VARCHAR NOT NULL,      -- turtle / ma_volume / high_tight_flag / limit_up_shakeout / uptrend_limit_down / rps_breakout
    symbol        VARCHAR NOT NULL,
    name          VARCHAR,
    close_bfq     DOUBLE,
    change_pct    DOUBLE,
    turnover      DOUBLE,
    amount        DOUBLE,
    floatmv       DOUBLE,
    rps50         DOUBLE,
    rps120        DOUBLE,
    rps250        DOUBLE,
    signal_note   VARCHAR,               -- 触发形态的关键数值摘要
    PRIMARY KEY (trade_date, strategy, symbol)
);