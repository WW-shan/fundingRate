# 研究知识库

本目录记录资金费率套利机制、项目经验和回测证据。当前研究目标是**小资金、高 APR、短周期、轮换复用资金**，不是大容量、长期中性 carry。

## 文件

- [五所跨所资金费套利研究交接](research-handoff.md)可单独交给其他模型，包含原始问题、实验边界、复算示例和独立验证任务。
- [分钟回放与实测结论](minute-capture.md)汇总榜首、分批、价差、预测误差、流动性、入场延迟与资金占用。另见[小时换仓](carry-rotation.md)、[配对容量](minute-capacity.md)、[金额回放](sized-capture.md)和 [Gate 审计](gate-audit.md)。
- [`high-apr-funding-arbitrage-playbook.md`](./high-apr-funding-arbitrage-playbook.md)
  - 主手册：APR/结算 bps 换算、四种策略模式、候选硬闸门、执行、退出、ADL、数据和当前默认决定。
- [`high-apr-180d-cashflow-backtest.md`](./high-apr-180d-cashflow-backtest.md)
  - 逐腿结算现金流、不同结算间隔、动态退出、组合去重、成本压力和分批容量的排查记录；因不符合“只做第一名”的规则，已被下方报告取代。
- [`all-symbol-top-rank-backtest.md`](./all-symbol-top-rank-backtest.md)
  - 历史榜单实验，旧成交额、时序和容量结果已降级。
- [`rotation-scenario-grid.md`](./rotation-scenario-grid.md)
  - 当前权威复测：校正五所成交额/资金费后，枚举 6,912 个离散场景，对照训练与独立测试、退出门槛、短 carry、双槽、过滤、容量及保证金压力。
- [`strategy-backtest-design.md`](./strategy-backtest-design.md)
  - 面向小资金高 APR 的近期实测：头部机会持续性、固定 carry、基差止盈止损、入场价差筛选和预先固定的交互组合，含逐笔工件与局限。
- [`experience-posts.md`](./experience-posts.md)
  - 真实经验帖/复盘摘录：爆仓、单腿、滑点、API 限频、结算偏差、maker/taker、深度陷阱、负费率。
- [`source-matrix.csv`](./source-matrix.csv)
  - 56 个来源的机制矩阵：代码、项目、论文、官方文档、经验帖、厂商文章；包含证据等级、可用机制、适用性和取舍。
- [`artifacts/`](./artifacts/)
  - 全场景汇总、冻结规则逐笔结果、资金费/成交额/价格覆盖与输入哈希清单。

## 证据等级

- **A**：可复现代码/测试、论文或官方文档；可作为工程或方法依据。
- **B**：有明确数据口径的独立研究/复盘；可作假设来源，实盘前需交叉验证。
- **C**：从业者博客、厂商文章、示例代码；可借鉴经验，不能直接当参数。
- **D**：营销、闭源、无代码/无数据来源；只作为功能清单或反例。

## 使用原则

1. 新增项目/文章先进入 `source-matrix.csv`，记录“可抄什么、为什么适合/不适合、证据等级”。
2. 新增经验帖在 `experience-posts.md` 写一页摘要，保留链接和失败模式。
3. 新回测结果放 `artifacts/`，必须写清数据窗口、手续费/滑点、是否使用未来数据、样本数。
4. 任何策略参数进入主手册前，至少经过：样本外、不同时间段、深度/滑点压力测试。
5. 研究结论不直接等于实盘许可；实盘前必须有纸面/影子记录。

## 当前状态

- 校正后数据扫描确有 ≥1,000% APR 差机会，但六千余组合小时不是独立成交。全场景网格中没有一条候选同时通过三个月稳定性筛选；两条训练期冻结规则在 12 月独立测试中，36bps 成本后均为负。
- 价格成交额覆盖与本地公开数据 HTTP smoke 已验证；当前没有使用私有 API Key，也没有真实下单。**实盘金额仍为 0**，不建议把成交额代理直接转成开仓额度。
- 主要未解问题：历史预测费率、盘口/队列与两腿真实成交错配、交易所 mark/维持保证金、ADL 队列和 API/网络故障记录。积累影子与纸面订单日志后再复测。
