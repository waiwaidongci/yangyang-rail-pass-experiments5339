# 铁路通勤票购买路径实验操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `create_journey` | journey |
| 2 | `configure_seed` | configured |
| 3 | `write_experiment` | revision |
| 4 | `activate_experiment` | state |
| 5 | `route_event` | event, sequence |
| 6 | `record_checkout_sample` | state |
| 7 | `route_event` | event, sequence |
| 8 | `route_trace` | original_served_plan, gate_changed |
| 9 | `record_checkout_sample` | state |
| 10 | `record_checkout_sample` | state |
| 11 | `write_experiment` | revision |
| 12 | `activate_experiment` | state, revision |
| 13 | `route_event` | event, sequence |
| 14 | `route_trace` | original_served_plan |
| 15 | `routing_summary` | route_count, dispositions |
| 16 | `verify_audit` | valid, checked |
