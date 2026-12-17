# 校正数据上的全市场价格覆盖

本报告从独立目录 `/tmp/fundingrate-replay-corrected` 重建。它包含 3,788 个无歧义合约的原始资金费档案、五家交易所的原生 USDT 日成交额、校正后的 Binance/OKX/Gate 资金费，以及审计过的 Bybit/Bitget 资金费。原始 OHLCV 在新目录中保留并补齐。旧 `close × base volume` 成交额代理不再用于这次机会筛选。

扫描按五所全部合格交易所对与小时重新生成候选，没有读取旧候选 pickle。入场 APR 差用年化比率表示，`5` 是 500%，`10` 是 1000%；每腿须满足前一完整 UTC 日原生 USDT quote turnover ≥500,000。该阈值是当前监控口径，不代表盘口深度或保证实际可成交。资金费信号只使用当时最近一次可见结算费率。

| 覆盖条件 | ≥500% APR | ≥1000% APR |
|---|---:|---:|
| 交易所对 × 信号小时 | 16,145 | 6,602 |
| 币种 | 221 | 137 |
| 交易所 × 币种价格腿 | 817 | 515 |
| 应有闭合小时 | 387,678 | 205,465 |
| 已验证闭合小时 | 387,615 | 205,421 |
| 初始回看历史未知小时 | 63 | 44 |
| 信号至最长退出缺失小时 | 0 | 0 |

信号窗口为 2026-09-19 00:00 至 11-30 23:00 UTC，以及独立测试窗口 12-01 00:00 至 12-10 16:00 UTC，端点包含。每条价格腿覆盖首次信号前 25 小时，以及最后信号后最多 4 小时执行等待加 168 小时持有。最后一根所需小时 K 线为 12-17 20:00 UTC，并于 21:00 UTC 闭合。

没有覆盖到的 63 / 44 小时只在少数交易腿的首次机会前回看窗口，不在入场至最长退出区间内：

| APR 门槛 | 交易所 | 币种 | 未知回看小时 |
|---|---|---|---:|
| ≥500% | Bitget / Bybit / OKX | AXIS | 12 / 10 / 11 |
| ≥500% | OKX | BTW | 9 |
| ≥500% | OKX | BWET | 11 |
| ≥500% | OKX | H100 | 10 |
| ≥1000% | Bitget / Bybit / OKX | AXIS | 12 / 10 / 11 |
| ≥1000% | OKX | BTW | 9 |
| ≥1000% | OKX | H100 | 2 |

不能据此推断官方上市日。任何要求完整 25 小时波动率或确认数据的过滤器，都应把这些信号标为“未知”并跳过，不可插值或假设零波动。两个门槛下重复、非整点、无效 OHLCV、缓存和网络抓取错误均为 0；覆盖验证退出码为 1 是因为保留了这些已说明的初始未知回看数据。

价格覆盖不是成交能力证明：数据没有历史订单簿、队列位置、分批成交或 ADL/强平记录。小时 OHLC 的单腿逆向幅度仅供压力筛选，不是交易所清算模拟。原生成交额单位是 USDT；报告没有假设 USDT 与法币 USD 永远等价。

报告与完整数据文件哈希清单：[`replay_ohlcv_coverage.csv`](replay_ohlcv_coverage.csv)、[`replay_ohlcv_1000_coverage.csv`](replay_ohlcv_1000_coverage.csv)、[`replay_ohlcv_backfill_manifest.csv`](replay_ohlcv_backfill_manifest.csv)、[`replay_corrected_source_manifest.csv`](replay_corrected_source_manifest.csv)。新目录中的 `assembly_manifest.csv` 和 `assembly_audit.json` 还记录了全部文件及归档、覆盖报告的 SHA-256。原始归档保持不变，其冻结清单仍为 [`replay_source_manifest.csv`](replay_source_manifest.csv)。

复现价格候选抓取与离线独立校验：

```bash
python3 -B scripts/research/backfill_replay_ohlcv.py \
  --data-dir /tmp/fundingrate-replay-corrected --threshold 5 \
  --report-prefix /tmp/fundingrate-replay-corrected/replay_ohlcv_500_coverage

python3 -B scripts/research/backfill_replay_ohlcv.py \
  --data-dir /tmp/fundingrate-replay-corrected --threshold 5 --verify-only \
  --report-prefix /tmp/fundingrate-replay-corrected/replay_ohlcv_500_final_verify

python3 -B scripts/research/backfill_replay_ohlcv.py \
  --data-dir /tmp/fundingrate-replay-corrected --threshold 10 --verify-only \
  --report-prefix /tmp/fundingrate-replay-corrected/replay_ohlcv_1000_coverage
```
