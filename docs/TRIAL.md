# 熔断后随机试跑与同期对照（Trial Recovery）

通勤票新版路径熔断后，系统不再只靠连续健康样本直接恢复，而是先开一轮
**随机试跑（trial round）**：从“原稳定分组本来就会把该乘客分到新版”的人群中，
用独立 HMAC 域随机抽取试跑者；未抽中者与满额溢出者走同期标准路径，作为对照。
只有某市场的试跑失败率不高于对照、且满足该市场沿用的原健康门槛最低样本数时，
才恢复该市场的新版推荐。

实现位于 `service/domain/trial.py`，随 `workflow.configure` 建表，动作经
`workflow.ACTIONS` 暴露给 CLI 与 HTTP（`POST /v1/actions/<action>`），
全部状态落同一个 SQLite 文件，重启可推导。

## 核心规则与对应实现

| 业务规则 | 实现位置 / 表 |
| --- | --- |
| 熔断后从“原分到新版”的乘客里随机抽人 | `trial.apply_routing`：先由 `assignment.decide` 算出不可变的 `planned_plan`，仅当 `planned_plan == 轮次 plan` 时进入；独立域 `trial-draw-v1` 按 0–9999 左闭右开抽桶，阈值 `trial_bp` |
| 留同期标准路径对照 | 未抽中置 `disposition=trial_control`、`served_plan=default`；其回单计入 `control` 队列 |
| 各市场沿用原健康门槛 | 判定读取 `health.policy(journey)` 的 `min_attempts` 等原策略，不另设门槛；每市场分别判定 |
| 试跑失败率不高于对照才恢复推荐 | `trial.round_report` 用交叉相乘精确比较 `trial.failed*control.attempts <= control.failed*trial.attempts`（含等号），且两边样本数均 ≥ `min_attempts`；`evaluate_trial_round` 写 `rail_trial_recoveries` |
| 同一新版跨市场共用在途名额 | 名额池键为 `(journey, plan)`，与轮次/市场无关；`rail_trial_runs.state='open'` 计数；`quota` 取当前轮配置，计数包含所有旧轮未回单运行 |
| 满额走标准路径 | 计数 `>= quota` 时不占位，置 `disposition=trial_quota_full`、服务标准路径，回单归入对照（`overflow` 明细单列） |
| 再次熔断，旧试跑未回单仍占位 | `register_breaker_event`（及 health 状态进入 open/paused 的钩子）只把活动轮置 `superseded` 并清空恢复表，**不删 run**；名额计数照旧包含旧 run |
| 迟到回单只腾名额 | `record_trial_receipt` 按原事件号找决策快照里的 `round_id/arm/run_id`，旧轮回单只更新旧 run、释放共享名额、计入旧轮证据 |
| 新一回恢复另取证 | 新轮 `generation+1`、锚定新 `break_seq`；`evaluate` 对 `superseded` 轮只出报告不写恢复；新轮证据从零累计 |
| 熔断、回单、分流并发按入账先后算 | 每个动作在 `Application` 的 `BEGIN IMMEDIATE` 写事务内完成全部读写；SQLite 写锁使并发操作按提交（入账）顺序线性化；`rail_trial_journal` 记录单调入账序列 |
| 试跑重试不重复占位 | `route_event` 先按事件号 + 请求指纹查 `rail_decisions` 幂等快照，命中即返回，不再走 `decide`/占位；同一事件的回单也按事件唯一且原样重放 |
| 按原号回读实际走法 | `route_trace` 与 `trial_trace(event=...)` 返回固化决策快照的 `original_served_plan` 及当前 run/回单/轮次状态 |

## 动作一览（主名与常用别名）

- 熔断入账：`register_breaker_event`（别名 `trip_breaker`、`trigger_breaker`、
  `circuit_break`、`register_break`、`break_version`）。
  健康样本首次把门禁带入 open/paused、或人工 `override_route pause` 时也会自动
  登记同一熔断台账。
- 开试跑轮：`start_trial_round`（别名 `start_trial`、`open_trial_round`、
  `begin_trial`、`create_trial_round`、`launch_trial`、`configure_trial`）。
  关键入参：`journey`、`round_id`（缺省自动生成）、`plan`（新版路径）、
  `quota`/`inflight_quota`/`max_inflight`（共享在途名额，默认 100）、
  `trial_bp`/`sample_bp`/`sample_basis_points`（抽中试跑的基点比例，默认 10000）、
  `markets`（缺省取实验修订市场或旅程市场）、`experiment`+`revision`+`layer`。
  同 `round_id` 重复提交返回原轮配置（不可改写）。
- 路由：仍用 `route_event`/`route_set`；另有 `route_trial`/`trial_route` 别名入口，
  语义与 `route_event` 完全一致（自动发现当前活动轮）。决策新增 `trial` 上下文与
  顶层 `trial_round`、`trial_arm`；处置取值 `trial_run` / `trial_control` /
  `trial_quota_full`。
- 回单：`record_trial_receipt`（别名 `trial_receipt`、`submit_trial_receipt`、
  `record_trial_result`、`report_trial_result`、`record_trial_callback`）。
  定位用原 `event`（或 `run_id`/`slot_id`）；结果可用 `failed:0|1`、
  `success:true|false`、或 `outcome:"success"|"failed"`（接受中文“成功/失败”），
  可选 `p95_ms`。同事件同结果原样重放，不同结果拒绝改写。
- 分批证据：`record_trial_sample`（别名 `trial_sample`）按
  `(round_id, market, arm, sequence)` 记录 `attempts/failed/p95_ms`，
  序号单调、不可改写或插入更早序号，规则同 `record_checkout_sample`；
  `arm` 取 `trial` 或 `control`。
- 判定/恢复：`evaluate_trial_round`（别名 `evaluate_trial`、`trial_verdict`、
  `submit_trial_verdict`、`assess_trial`、`finish_trial`、`complete_trial`、
  `review_trial`）写入判定与市场恢复；`trial_report`/`read_trial_report`/
  `trial_summary`/`report_trial_round` 为只读报告，不写判定、不动恢复状态。
- 状态与回读：`trial_status`/`trial_overview`（按 `round_id` 或 `journey`），
  `trial_trace`/`trial_readback`（按原事件号），`trial_journal`/`trial_ledger`。

## 演示

```sh
python3 -m service --db state/trial-demo.sqlite3 demo --scenario fixtures/trial-demo.json
python3 -m service --db state/trial-demo.sqlite3 audit
```

`fixtures/trial-demo.json` 用两个市场演示：2 个共享名额跨北区/东区占满、
第三个事件满额走标准、回单腾名额、分批对照证据判定双市场恢复、按原号回读、
再次熔断后开第二代轮次。

## 并发约定

所有业务动作经 `Application.dispatch` 在单个 `BEGIN IMMEDIATE` 事务内提交，
业务拒绝整体回滚（含试跑占位与台账）。直接对同一 SQLite 连接调用领域函数时，
测试用例自行保证连接可见性；文件库 + 多线程入口由写事务串行化。
`tests/test_rail_trial.py` 覆盖跨市场名额、回单幂等、轮次隔离、重启持久化、
三操作并发不变量与同事件 8 线程重试只占一个名额。
