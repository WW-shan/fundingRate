"""
数据库管理器
负责数据库初始化、连接管理、基本CRUD操作
"""
import sqlite3
import os
import time
from typing import List, Dict, Any, Iterable, Sequence
from loguru import logger
from contextlib import contextmanager


class DatabaseManager:
    def __init__(self, db_path: str = "data/database.db"):
        self.db_path = db_path
        self._ensure_data_directory()

    def _ensure_data_directory(self):
        """确保数据目录存在"""
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    @contextmanager
    def get_connection(self):
        """获取数据库连接（连接阶段重试，避免 contextmanager 重复 yield）"""
        import time

        conn = None
        for attempt in range(3):
            try:
                conn = sqlite3.connect(self.db_path, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=10000")
                conn.execute("PRAGMA synchronous=NORMAL")
                break
            except sqlite3.OperationalError as e:
                if "locked" in str(e) and attempt < 2:
                    logger.warning(f"Database locked, retrying {attempt + 1}/3...")
                    time.sleep(0.1 * (attempt + 1))
                    continue
                raise

        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_database(self):
        """初始化数据库表结构"""
        logger.info("Initializing database...")

        with self.get_connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            cursor = conn.cursor()

            # 配置表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category VARCHAR(50),
                    key VARCHAR(100),
                    value TEXT,
                    is_hot_reload BOOLEAN DEFAULT TRUE,
                    description TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(category, key)
                )
            """)

            # 资金费率历史表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS funding_rates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exchange VARCHAR(20),
                    symbol VARCHAR(20),
                    timestamp BIGINT,
                    funding_rate DECIMAL(10,6),
                    next_funding_time BIGINT,
                    funding_interval BIGINT,
                    UNIQUE(exchange, symbol, timestamp)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_funding_rates
                ON funding_rates(exchange, symbol, timestamp)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_funding_rates_ts
                ON funding_rates(timestamp)
            """)

            # 稳定币价格表（脱锚监控）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS stablecoin_prices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exchange VARCHAR(20),
                    symbol VARCHAR(20),
                    timestamp BIGINT,
                    price DECIMAL(18,8),
                    bid DECIMAL(18,8),
                    ask DECIMAL(18,8),
                    UNIQUE(exchange, symbol, timestamp)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_stablecoin_prices
                ON stablecoin_prices(symbol, timestamp)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_stablecoin_prices_ts
                ON stablecoin_prices(timestamp)
            """)

            # 参考价表（黄金/欧元/股票，来自 Yahoo Finance）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS reference_prices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source VARCHAR(20),
                    symbol VARCHAR(30),
                    timestamp BIGINT,
                    price DECIMAL(18,8),
                    category VARCHAR(20),
                    UNIQUE(source, symbol, timestamp)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_reference_prices
                ON reference_prices(symbol, timestamp)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_reference_prices_ts
                ON reference_prices(timestamp)
            """)

            # 告警表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alert_type VARCHAR(50),
                    level VARCHAR(20),
                    symbol VARCHAR(30),
                    exchange VARCHAR(40),
                    message TEXT,
                    details TEXT,
                    pushed BOOLEAN DEFAULT FALSE,
                    timestamp BIGINT
                )
            """)

            # 推送状态（跨重启去重，避免重启后重复推送当前异常）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS alert_push_state (
                    key TEXT PRIMARY KEY,
                    ts REAL,
                    band INTEGER,
                    level TEXT,
                    last_seen REAL,
                    timestamp BIGINT
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_alerts
                ON alerts(timestamp)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_alerts_dedup
                ON alerts(alert_type, symbol, exchange, timestamp)
            """)

            # 市场价格最新快照表（每所每币仅一行，基差只需最新值）
            # 旧版 market_prices 会按 30s 全量追加，8h 即膨胀到 100 万行，故迁移删除
            cursor.execute("DROP TABLE IF EXISTS market_prices")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS market_prices_latest (
                    exchange VARCHAR(20) NOT NULL,
                    symbol VARCHAR(20) NOT NULL,
                    timestamp BIGINT,
                    spot_bid DECIMAL(18,8),
                    spot_ask DECIMAL(18,8),
                    spot_price DECIMAL(18,8),
                    futures_bid DECIMAL(18,8),
                    futures_ask DECIMAL(18,8),
                    futures_price DECIMAL(18,8),
                    PRIMARY KEY (exchange, symbol)
                )
            """)

            # 爆仓量按分钟、交易所、币种和方向聚合，避免保存海量逐笔记录。
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS liquidation_minutes (
                    bucket BIGINT NOT NULL,
                    exchange VARCHAR(20) NOT NULL,
                    symbol VARCHAR(30) NOT NULL,
                    side VARCHAR(10) NOT NULL,
                    usd_value DECIMAL(24,8) DEFAULT 0,
                    event_count INTEGER DEFAULT 0,
                    max_order_usd DECIMAL(24,8) DEFAULT 0,
                    PRIMARY KEY (bucket, exchange, symbol, side)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_liquidation_minutes_bucket
                ON liquidation_minutes(bucket)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_liquidation_minutes_symbol
                ON liquidation_minutes(symbol, bucket)
            """)

            # 保留扫描器当时实际看到的头部机会。资金费快照本身只留一天，
            # 这里按 5 分钟去重保存全市场排名，供以后做无未来数据的回测。
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS funding_opportunity_snapshots (
                    bucket BIGINT NOT NULL,
                    rank INTEGER NOT NULL,
                    scanned_at BIGINT NOT NULL,
                    symbol VARCHAR(30) NOT NULL,
                    long_exchange VARCHAR(20) NOT NULL,
                    short_exchange VARCHAR(20) NOT NULL,
                    long_funding_rate DECIMAL(18,10),
                    short_funding_rate DECIMAL(18,10),
                    long_interval BIGINT,
                    short_interval BIGINT,
                    long_next_funding_time BIGINT,
                    short_next_funding_time BIGINT,
                    long_apr DECIMAL(18,8),
                    short_apr DECIMAL(18,8),
                    apr_spread DECIMAL(18,8),
                    funding_rate_spread DECIMAL(18,10),
                    interval_mismatch BOOLEAN,
                    long_futures_price DECIMAL(24,10),
                    short_futures_price DECIMAL(24,10),
                    long_spot_price DECIMAL(24,10),
                    short_spot_price DECIMAL(24,10),
                    long_volume DECIMAL(24,8),
                    short_volume DECIMAL(24,8),
                    PRIMARY KEY (bucket, rank)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_funding_opportunity_snapshots_time
                ON funding_opportunity_snapshots(scanned_at)
            """)

            logger.info("Database initialized successfully")

    # 数据保留策略（天）：只保留面板需要的时间窗口，防止数据库无限膨胀
    RETENTION_DAYS = {
        'market_prices_latest': 1,  # 基差最新快照；陈旧行按天清理
        'funding_rates': 1,         # 费率历史仅保留 1 天
        'reference_prices': 1,      # 仅用于最新参考价
        'stablecoin_prices': 8,     # 面板历史曲线最长 7 天
        'liquidation_minutes': 8,   # 爆仓分钟聚合保留 7 天面板窗口
        'alerts': 30,               # 告警历史面板最长 7 天
        'alert_push_state': 2,      # 推送状态（跨重启去重）
        'funding_opportunity_snapshots': 180,  # 扫描器当时看到的头部机会
    }

    def cleanup_old_data(self) -> int:
        """按保留策略清理历史数据，返回删除行数"""
        now_ms = int(time.time() * 1000)
        total = 0
        for table, days in self.RETENTION_DAYS.items():
            cutoff = now_ms - days * 86400 * 1000
            try:
                timestamp_column = (
                    'bucket'
                    if table in {'liquidation_minutes', 'funding_opportunity_snapshots'}
                    else 'timestamp'
                )
                with self.get_connection() as conn:
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE {timestamp_column} < ?", (cutoff,)
                    )
                    deleted = cur.rowcount
                total += max(deleted, 0)
                if deleted:
                    logger.info(f"Retention cleanup: removed {deleted} rows from {table} (>{days}d)")
            except Exception as e:
                logger.error(f"Retention cleanup failed for {table}: {e}")
        return total

    def archive_funding_opportunities(
        self,
        timestamp_ms: int,
        rows: List[Dict[str, Any]],
        *,
        max_rows: int = 20,
        bucket_ms: int = 300_000,
    ) -> int:
        """保存一次扫描中全市场排名靠前的机会，同一时间桶只留最后一次扫描。

        ``rows`` 来自 MarketMonitor.build_cross_exchange_spreads，已经按
        |APR 差| 降序排列。保存的是当时可见的预测费率和下一次结算时间，
        APR 差按空腿减多腿保存；价格仅保存源快照已有值，缺失时保留 NULL。
        不保存成交结果，也不使用任何未来数据。
        """
        if not rows or max_rows <= 0:
            return 0

        bucket = (int(timestamp_ms) // bucket_ms) * bucket_ms
        saved = []
        for rank, row in enumerate(rows[:max_rows], start=1):
            a_is_long = float(row['apr_a']) <= float(row['apr_b'])
            a_suffix, b_suffix = ('a', 'b') if a_is_long else ('b', 'a')
            saved.append((
                bucket,
                rank,
                int(timestamp_ms),
                row['symbol'],
                row[f'exchange_{a_suffix}'],
                row[f'exchange_{b_suffix}'],
                row.get(f'rate_{a_suffix}'),
                row.get(f'rate_{b_suffix}'),
                row.get(f'interval_{a_suffix}'),
                row.get(f'interval_{b_suffix}'),
                row.get(f'next_funding_time_{a_suffix}'),
                row.get(f'next_funding_time_{b_suffix}'),
                row.get(f'apr_{a_suffix}'),
                row.get(f'apr_{b_suffix}'),
                float(row[f'apr_{b_suffix}']) - float(row[f'apr_{a_suffix}']),
                (
                    (float(row.get(f'rate_{b_suffix}')) - float(row.get(f'rate_{a_suffix}')))
                    if row.get(f'rate_{a_suffix}') is not None
                    and row.get(f'rate_{b_suffix}') is not None
                    else None
                ),
                bool(row.get('interval_mismatch')),
                row.get(f'futures_price_{a_suffix}'),
                row.get(f'futures_price_{b_suffix}'),
                row.get(f'spot_price_{a_suffix}'),
                row.get(f'spot_price_{b_suffix}'),
                row.get(f'volume_{a_suffix}'),
                row.get(f'volume_{b_suffix}'),
            ))

        with self.get_connection() as conn:
            conn.execute(
                'DELETE FROM funding_opportunity_snapshots WHERE bucket = ?',
                (bucket,),
            )
            conn.executemany("""
                INSERT INTO funding_opportunity_snapshots (
                    bucket, rank, scanned_at, symbol, long_exchange, short_exchange,
                    long_funding_rate, short_funding_rate, long_interval, short_interval,
                    long_next_funding_time, short_next_funding_time, long_apr, short_apr,
                    apr_spread, funding_rate_spread, interval_mismatch,
                    long_futures_price, short_futures_price, long_spot_price,
                    short_spot_price, long_volume, short_volume
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, saved)
        return len(saved)

    def execute_query(self, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
        """执行查询并返回结果"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]

    def execute_many(self, query: str, params_list: Iterable[Sequence]) -> None:
        """批量写入（单连接单事务，避免逐行建连的性能损耗）"""
        rows = list(params_list)
        if not rows:
            return
        with self.get_connection() as conn:
            conn.executemany(query, rows)

    def set_config(self, category: str, key: str, value: str,
                   is_hot_reload: bool = True, description: str = ""):
        """设置配置值"""
        self.execute_query(
            """
            INSERT INTO config (category, key, value, is_hot_reload, description)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(category, key) DO UPDATE SET
                value = excluded.value,
                is_hot_reload = excluded.is_hot_reload,
                description = excluded.description,
                updated_at = CURRENT_TIMESTAMP
            """,
            (category, key, value, is_hot_reload, description)
        )
