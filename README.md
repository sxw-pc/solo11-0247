# 自定义资源演进编排所

离线模拟 Operator 自定义资源的模式契约、逐对象迁转和控制器副作用。SQLite 保留 schema 与转换边、资源 UID/版本、迁转检查点、外部副作用与回执、删除终结器及原始命令事件。不会连接真实 Kubernetes 集群。

```sh
python -m crdevolve demo --db demo.sqlite
python -m crdevolve replay --db demo.sqlite
python -m unittest discover -s tests -v
```

`schema`、`migration`、`reconcile` 各有正常与失败 fixture。正常路径依次注册旧模式、提交旧对象、批准转换并迁转、申请配额副作用、确认回执、收齐释放回执后删除。失败路径覆盖丢字段转换、资源 UID 或版本冲突、字段所有权冲突以及迟到回执。`replay` 从原始事件重跑并逐表核对。独立运行单入口时用 `python -m crdevolve schema --db state.sqlite --fixture fixtures/schema_normal.json`，其他入口同理；跨入口样例需要在同一个新数据库按顺序执行。
