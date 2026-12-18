# Gate 分钟数据审计补充

截至 2026-12-18，514 个 Gate 窗口共 43,812 条有成交分钟。另有 1,258 个窗口分钟没有缓存 K 线；逐一检查到对应的 Gate 月度归档 CSV 或十分钟 REST 来源块，未发现来源文件缺失。审计结果将这 1,258 分钟记为 `source_covered_no_bar_minutes`，而 `missing_source_minutes` 为 0。这里的“无 bar”表示源数据在该分钟没有收录可用的成交 K 线，不把它补成零价或前值，也不推断订单簿不可成交。Gate 月归档与交易接口只保留有成交/非零 K 线的分钟。

## EVAA 交叉周期差异

2026-12-03 20:00–21:00 UTC 的 EVAA/USDT:USDT，小时归档和 Gate `candlesticks?interval=1h` 接口给出 `[12.5589, 13.6841, 11.0629, 13.1384]`；把该小时 60 根 Gate 逐笔交易聚合成分钟后得到 `[12.5589, 13.6841, 11.0629, 13.1436]`。开、高、低相同，只有收盘相差 0.0052 USDT（约 3.95 bps）。因此审计保留为一条 mismatch，不通过覆盖原始行情来消除它。

我又对最后一分钟（20:59 UTC）直接调用 Gate 公共 `trades` 接口核对：458 笔记录，458 个不同 ID，时间从 `1796331540.014` 到 `1796331599.942`；按 `(create_time, id)` 排序聚合为开/高/低/收 `[12.8711, 13.1603, 12.8244, 13.1436]`，与本地分钟源块一致。该分钟最后一笔成交价为 13.1436。一次性请求完整小时逐笔时触发接口分页/限流，未能完整重放该小时全部逐笔，所以这个抽查确认了争议收盘分钟的交易序列和本地聚合，不能解释 Gate 小时接口为何给出不同收盘。

下游分钟回测应保留该分钟逐笔聚合值，并对涉及该小时的 EVAA 机会额外做排除敏感性分析；本地小时成交量或资金费现金流不会因这项收盘差异自动重算。争议分钟源块 `EVAA_USDT-1796331000.json` SHA256 为 `5d14307c66d065f383b560f62caac42aad4a7ab54a6f9c096a04ab4498a66436`，含该小时的分钟缓存窗口 `1796331600000.json` SHA256 为 `c7f93c7eb434c5add4bc81f2c02f6804f97c21fee6e81442dc202ab872f69a54`。完整分钟缓存输入摘要列在 `minute_history_audit.json`；Gate 临时逐笔源块不是仓库里的版本化数据。

重跑命令：

```bash
venv/bin/python -m scripts.research.audit_minute_history /tmp/fundingrate-replay-corrected
venv/bin/python -m pytest tests/test_audit_minute_history.py -q
```
