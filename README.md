# 影厅清场交班轨

多厅影院保洁值班员用这套工作台处理影厅清场滚动预测与班组排窗。进入工作台可调整本班复核额度，查看每张影厅场次的模型预测、区间、命中规则、处置、影厅窗口和交班去向，并形成下一班可执行、工位可对账的未闭环移交单。导出 JSON 可复算记录。

## 本地运行

```sh
docker compose up -d --build
```

访问 `http://127.0.0.1:18649`。样例是可复算的模拟班次，涵盖正常历史、较迟回执、最新冲突版、缺测单和临时分区。

```sh
docker compose exec -T app python -m cinemaready.entry evaluate --capacity 8 --strategy focus
docker compose exec -T app pytest -q
docker compose down --remove-orphans
```

[字段和时间窗](docs/SPEC.md) · [模块与回归表](docs/DEPTH.md) · [HTTP 与自备数据](docs/RUNBOOK.md)
