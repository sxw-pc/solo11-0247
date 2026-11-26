# 自定义资源演进编排所

离线模拟 Operator 自定义资源的模式契约、逐对象迁转和控制器副作用。SQLite 保留 schema 与转换边、资源 UID/版本、迁转检查点、外部副作用与回执、删除终结器及原始命令事件。不会连接真实 Kubernetes 集群。

```sh
python -m crdevolve demo --db demo.sqlite
python -m crdevolve replay --db demo.sqlite
python -m unittest discover -s tests -v
```

`schema`、`migration`、`reconcile` 各有正常与失败 fixture。正常路径依次注册旧模式、提交旧对象、批准转换并迁转、申请配额副作用、确认回执、收齐释放回执后删除。失败路径覆盖丢字段转换、资源 UID 或版本冲突、字段所有权冲突以及迟到回执。`replay` 从原始事件重跑并逐表核对。独立运行单入口时用 `python -m crdevolve schema --db state.sqlite --fixture fixtures/schema_normal.json`，其他入口同理；跨入口样例需要在同一个新数据库按顺序执行。

## 版税结算

`crdevolve/license_settlement.py` 按真实调用计费，而不是月底 live 对象数。它与前面的模式/迁转/协调共用同一个事件库与 `replay`：

```sh
python -m crdevolve settlement --db settle.sqlite --fixture fixtures/settlement_normal.json
python -m crdevolve replay --db settle.sqlite
```

- 每次调用按**调用时刻**在该组件上持牌的权利人归属；同一对象的原作者校验组件与再发行商转换组件分别计价、分别归属。
- 迁转检查点重试按 `(component, object, uid, rv)` 去重，只算一次；直调与检查点共用同一键。
- 转让须校验签署人、组件摘要、地域、客户范围与生效时段；签署晚于书面生效起点时，签署时刻之前的调用不静默追溯，而是标记为争议并将净额封存于 `dispute_suspense`。
- 争议可走 `escrow`（平台托管待裁定）或 `guarantee`（凭可执行退款保函先付主张方，败诉后向该方记 `recourse` 追索）。两种路径都不改已开票行。
- 已付发票不可改写：撤销产生 `credit_note` 与新的现金分录，`refund_void` 仅追加退款并把状态改为 `refunded`，行项目与总额保持不变。
- 独立现金去向：平台银行、各发布者应付、平台服务费收入、客户额度、争议托管、追索应收、发布者倒闭后的 estate/unclaimed。
- `ticket`/`verify_ticket` 从一张客户票追溯组件摘要、真实调用、许可合同与银行付款，并复演发布者倒闭后客户已付权益仍完整。

`python -B -m unittest discover -s tests -v` 覆盖重复迁转、跨月迟报、签章晚到、转让争议、退款退票及发布者倒闭；重放后的总账与原始结算一致。
