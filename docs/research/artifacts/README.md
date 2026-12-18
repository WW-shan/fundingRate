# 研究结果工件

## 五所高 APR 分钟回放

[研究报告](../minute-capture.md)列出筛选逻辑、收益拆解、已知数据差异与复现步骤。[小时换仓](../carry-rotation.md)另列 270 个配置。分钟实验在已研究过的区间继续筛选，不能当成新的独立验证。

- [冻结信号](minute_signals.csv)与[数据审计](minute_history_audit.json)可按信号行号关联各逐笔文件。
- [固定排程](minute_capture_summary.csv.gz)附带[部分规则的逐笔对比](minute_capture_events.csv.gz)。[逐批重检](adaptive_capture_summary.csv.gz)保留所有 5,184 个配置的分段汇总。
- [候选延迟](candidate_delay_summary.csv)、[逐笔](candidate_delay_events.csv)、[活跃日](candidate_daily.csv)及[整日重采样](candidate_day_bootstrap.csv)用于等名义检验。
- [金额与执行压力](candidate_size_stress.csv.gz)保留 4,816 个配置。[对应逐笔](candidate_size_events.csv.gz)限 1% 参与率、零额外延迟。

## 分钟成交量约束的已实现损益

见[按分钟成交量约束的容量损益回放](../sized-capture.md)。该回放把 1% 分钟成交量参与率应用于每笔配对基础币数量，并单列未平仓残量；容量仅为历史成交量上限代理。

结算前多批进场和结算后分批退出的成交额敏感性见[分钟级名义容量代理](../minute-capacity.md)，使用五所1,356个榜首时点和0.1%/1%/5%成交额参与率。逐点事件、规则汇总和合约单位元数据分别保存在 minute_capacity_events.csv.gz、minute_capacity_summary.csv 和 minute_capacity_metadata.json；该容量结果不等于真实成交或已实现收益。

本目录保存研究结果，不包含完整原始行情。当前参数证据见[轮换情景网格回放](../rotation-scenario-grid.md)；早期 30/180 天和旧成交额口径只保留作历史记录。

## 1. APR 与单次结算换算

见主手册第 2 节。核心结论：

- 1000% APR：1h = 11.42bps/次，2h = 22.83bps，4h = 45.66bps，8h = 91.32bps。
- 36bps 往返成本下，1h 需要约 4 次结算才接近回本；8h 一次已有余量。

## 2. 高 APR 结算事件初探（30 天样本，已降级为历史假设）

- 样本：10 个高 APR/高波动币，5 家交易所，30 天，1h 价格，实际结算费率。
- 方向：在观察到结算费率差后，下一 bar 开盘进入；持有 N 个结算周期；使用下一期实际结算现金流和价格基差。
- 成本：4 次 taker + 15bps 滑点；未含真实盘口冲击（另做深度快照）。
- 结果见 `highapr_event_summary.csv` 和 `persistence_summary.csv`。

关键结论：

- 单次结算、entry ≥30bps：34 个事件，胜率 35.3%，中位 -21.9bps，均值 -17.4bps；一次性追高不稳。
- 4h、连续 2 期 ≥20bps、持有 3 期：41 个事件，胜率 73.2%，中位 +37.1bps，均值 +12.7bps。
- 持有 4 期：胜率 75.0%，中位 +64.6bps，均值 +13.0bps。
- 持有 6 期：中位 +97.1bps，但 p10 -361.8bps，尾部风险显著放大。

### 为什么降级

180 天复测补上了不同结算间隔、组合去重、动态退出和数据完整性检查；在该排查口径下没有配置通过。因此下表的胜率不再用于选择实盘参数，只用于说明早期研究如何得出假设。

## 3. 180 天逐腿现金流排查（已由全币种第一排名取代）

- 完整报告：[`../high-apr-180d-cashflow-backtest.md`](../high-apr-180d-cashflow-backtest.md)。
- `cashflow_backtest_summary.csv`：固定/动态持有在三档成本和不同并发数下的结果。
- `cashflow_monthly_stability.csv`：一仓规则的逐月结果。
- `capacity_execution_matrix.csv`：$100–$1000 的分批成交时间代理。
- `funding_history_quality.csv`：各交易所、币种的历史记录断档与可清理范围。
- `risk_envelope.csv`：单腿最大逆行、尾损，以及 2% 维持保证金假设下各杠杆的样本跌破次数。

## 6. 校正后轮换情景网格（当前权威结果）

- 完整数据、筛选、训练/测试与风险解释见 [`../rotation-scenario-grid.md`](../rotation-scenario-grid.md)。
- `replay_rotation_grid_summary.csv.gz`：两个时间窗 40,512 行成本/规则摘要，保留全部场景参数、收益分位数、费用、资金占用和数据审计。
- `replay_rotation_grid_monthly.csv.gz`：所有场景按入场月的汇总。
- `replay_rotation_selection.json` 与 `replay_rotation_frozen_comparisons.csv`：只按训练期冻结的两条交互过滤规则，以及未重选的独立测试表现。
- `replay_rotation_selected_events.csv.gz`、`replay_rotation_selected_monthly.csv`：冻结规则逐笔、逐月数据。
- `replay_rotation_capacity_grid.csv`、`replay_rotation_capacity_events.csv`：基于前一日 quote turnover 的容量代理。
- `replay_rotation_margin_stress.csv`：独立钱包、杠杆、额外缓冲和维持保证金敏感性。它不模拟真实强平或 ADL。
- `replay_rotation_analysis_metadata.json`：窗口、训练/测试输入 SHA-256、数据归档 manifest/audit 哈希与代理模型限制。

- `replay_settlement_count_summary.csv` 与 `replay_settlement_count_events.csv.gz`：新增 32 个训练/测试规则，按两条腿分别收取 1、2、3、5 次结算后退出；比较 1/2 槽、1,000%–10,000% APR 和 21/36/50bps 成本。
- `replay_settlement_count_metadata.json`：数据归档与输出哈希、窗口和模型定义。
- `replay_settlement_hold_summary.csv` 与 `replay_settlement_hold_events.csv.gz`：配对退出对照，忽略已结算费率差翻负，持有到两腿结算目标或最长持仓；另有 `replay_settlement_hold_metadata.json`。
- `replay_settlement_risk_summary.csv` 与 `replay_settlement_risk_events.csv.gz`：在上述持有策略上叠加25/50/100bps配对价格止损的96个规则；`replay_settlement_risk_metadata.json` 说明使用的小时收盘/下小时开盘代理及哈希。
- `funding_persistence_next_settlement.csv`：五所全市场单腿已结算费率诊断，按当前 APR、交易所、结算间隔与训练/已看过的测试窗口统计下一结算方向和幅度持续情况；它不是配对交易利润回测。
- `funding_persistence_metadata.json`：排程聚簇、as-of 预测定义、输入和结果哈希及序列相关/窗口限制。
- `top_pair_persistence.csv`、`top_pair_persistence_events.csv`、`top_pair_persistence.metadata.json`：头部跨所高 APR 差在 1/2/4/8 小时后的原方向持续性、逐簇记录和哈希。翻向或归零不能算正向保留；费率可计算但成交资格后来下降仍保留在结果中。这是已结算费率机制诊断，不是利润回测。
- `pair_fixed_hold_summary.csv`、`pair_fixed_hold_deltas.csv`、`pair_fixed_hold_events.csv`、`pair_fixed_hold_metadata.json`：同一批 top1 机会固定持有 1/2/4/8 小时的费率/价格拆分、36bps 成本后收益及各持有期相对 1 小时的增量。只有共同完整机会进入主对比，不补低排名候选；预计资金费只按过去费率和间隔前推，完整口径和价格代理见 metadata。该对照不模拟账户轮换和实际成交。脚本为 `scripts/research/analyze_pair_next_funding.py`。
- `pair_basis_stop_summary.csv`、`pair_basis_stop_events.csv.gz`、`pair_basis_stop_metadata.json`：703 个 top1 机会比较64组1/2/4/8h最大持仓与25/50/100bps配对基差退出。旧异步high/low拼接结果作废；当前仅用两所同一完整小时close触发，下一小时open执行的零延迟代理。7组在两个已见窗口改善均值及下尾，但仍亏损，不能代表实盘止损。
- `pair_entry_basis_summary.csv`、`pair_entry_basis_events.csv`、`pair_entry_basis_metadata.json`：只用决策前一小时已收盘close的五种冻结入场规则，比较同top1机会的保留率、资金费/价格拆分、21/36/50bps成本敏感性和赢家集中度；被拒绝时不找次优组。已见样本中价差筛选改善均值但36bps后均未稳定盈利，详见[实验记录](../strategy-backtest-design.md)。脚本为 `scripts/research/analyze_pair_entry_basis.py`。
- `pair_combined_filters_summary.csv`、`pair_combined_filters_events.csv.gz`、`pair_combined_filters_metadata.json`：预设的3×5入场/退出交互。唯一两个窗口均值为正的组合是资金费门槛+2h止盈25bps，但去除最佳交易后均值转负；与同接受机会基线相比，止盈反而降低均值。不是已验证盈利规则。
- [`replay_ohlcv_coverage.md`](replay_ohlcv_coverage.md)：校正后全市场高 APR 候选腿的价格覆盖；[`replay_corrected_source_manifest.csv`](replay_corrected_source_manifest.csv)：8,492 个文件的哈希清单。

目前没有一条训练规则同时通过三个月收益稳健性筛选；两条冻结规则在独立测试期的 36bps 成本后均为负。成交额容量和逐所保证金压力只是公开数据代理，不能作为开仓金额建议。

## 5. 当前盘口快照（2026-12-17 15:01 UTC）

见 `live_highapr_snapshot.csv`。这是**单个时点**，不是成交结果；用于说明“资金费差 + 基差 + 深度”的组合判断：

- EGLD Binance/Bybit：资金费差约 +165bps，入场基差约 -129bps，成本约 34bps；基差不变净 +131bps，基差收敛净约 +2bps；$300 深度通过。
- EGLD Binance/OKX：资金费差约 +98bps，基差 -53bps，成本 33bps；基差不变净 +65bps，基差收敛净 +12bps；深度通过。
- ANDD/DAMD：资金费差高，但关键腿 10bps 深度为 0，是薄盘陷阱。
- BARD/BTW/ARK/NES：1h/4h 绝对 APR 高，但跨所单次差只有 0.1–16bps，扣 36bps 成本为负。

## 7. 复现说明

早期研究脚本在开发机临时目录中运行。本轮已将公开 API 补采、归档、轮换回放与风险分析模块保存到 `scripts/research/`，研究依赖见该目录的 `requirements.txt`，完整回放命令见[当前报告](../rotation-scenario-grid.md)。本目录保存结果、参数和哈希清单；完整原始行情及训练/测试逐笔输出另存到本项目 `data/research/fundingrate-replay-2026-12-18.tar.gz`，不随 Git 提交。

## 8. 重要限制

- 30 天、10 个币，样本不足，不能直接推导全市场长期收益。
- 高 APR 事件的历史“预测费率”快照缺失；事件研究使用已结算费率，存在信息滞后。
- 当前盘口快照未覆盖多日流动性补充，分笔执行需要另做盘口时间序列回测。
- ADL、逐腿强平、交易所断线未进入本轮事件研究；这些是实盘前必须补的压力测试。
