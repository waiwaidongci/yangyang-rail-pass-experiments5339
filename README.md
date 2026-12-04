# yangyang-rail-pass-experiments

A/B 互斥分流与熔断。服务接收铁路通勤票购买路径实验相关操作，输出带互斥与熔断依据的实验路由回执。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
python3 -m service --db state/trial-demo.sqlite3 demo --scenario fixtures/trial-demo.json
```

新版熔断后的随机试跑、同期对照、跨市场在途名额与轮次恢复协议见 [docs/TRIAL.md](docs/TRIAL.md)，业务规则见 [DOMAIN.md](DOMAIN.md)。

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19411，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。
