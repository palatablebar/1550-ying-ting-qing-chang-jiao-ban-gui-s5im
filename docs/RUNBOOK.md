# TURNAROUND运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/show_handoffs_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/cinemaready/overview` | 默认额度和样例处置 |
| `POST /api/cinemaready/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/cinemaready/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

## 交班移交与查单

`GET /api/cinemaready/handoff` 返回样例班次的未闭环移交单；`POST /api/cinemaready/handoff` 可直接提交 `rows/orders` 与 `decisions`，也可提交完整 `records` 先复算。`POST /api/cinemaready/run` 支持同一组 `decisions`、`next_capacity`、`reserve`、`carry`、`release` 和 `notified` 参数。

每张暂停、人工判读或候补单只能有一个去向：`继续移交` 保留原预测、区间和影厅窗口，或 `释放回池`。已通知班组/售票台的单号不能释放；同影厅同一 `window_key` 或相同倒排 `start/finish` 只按一个窗口组扣减下一班工位。晚到修订使用更高 `revision` 替换旧指令，同版异读返回 `409/HANDOFF_CONFLICT`。

按单号查询可用：

```text
GET /api/cinemaready/tickets/<单号>
GET /api/cinemaready/handoff/<单号>
GET /api/cinemaready/ticket?key=<单号>
```

返回值同时给出模型预测、区间、命中规则、处置、影厅窗口和交班去向。移交凭证恒等核对为：

```text
下一班额度 = 已用 + 紧场预留 + 移交工位（窗口去重后）+ 工位余额
未闭环单工位毛额 = 继续移交毛额 + 释放工位
```

`released` 是释放回池的工位毛额备忘；它不重复占用下一班额度。`current_used/current_balance` 另外记录上一班凭证的已用与结余。

```sh
docker compose exec -T app python -m cinemaready.entry evaluate --input sample_data/show_handoffs_sample.json --capacity 9
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。
