# 磁带库盘点台

本地 Flask 网页，给值班员做三件事：

- 按条码查货架（只读），并查看完整变动历史；
- 登记移架或退役：每次操作都向当前写入段追加一行不可变 JSONL 记录；
- 盘点：开始盘点时只记录当时的段引用 + seq 栅栏，**不复制整份目录**；盘点期间照常查带、移架、退役、归并。

目录由若干 **不可变磁盘段** 组成，最后一个段是只追加的写入段。归并只能选相邻两段，
会删掉段内已被较新记录覆盖的条目；退役是终态，退役磁带即使更早的段里还有库位，也不会重新出现。

换盘导致**封存段文件缺失、但 `state.json` 清单与写入段仍在**时，服务重启会自动进入
**应急只读模式**：网页列出缺失段与各自的判断依据，只接受查带；查询按证据给出
“已确认退役 / 已确认在架 / 已确认未登记 / 待确认”四种结论（见下文“换盘应急”）。

## 运行（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:5000
```

数据保存在 named volume `tape-data` 的 `/data` 下；首次启动会写入 4 个演示段。
`docker compose down -v` 可连数据一起清掉。

不装 Docker 也可以直接跑：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python run.py                 # http://localhost:5000
python -m pytest -q           # 自测
```

环境变量：`TAPE_DATA_DIR`（数据目录，默认 `./data`）、`TAPE_DEMO_MODE`（演示重置按钮）、
`TAPE_SEED_DEMO`（首次启动是否写演示数据）、`PORT`。

## 网页演示路径

1. 首页输入 `TAPE-0002` 查带 → 当前库位 `A-04-03`，历史保留段 1/4 的三次移动。
2. 把 `TAPE-0006` 移到 `E-02-01`；对 `TAPE-0008` 登记退役，之后登记库位会被拒绝。
3. 点“开始盘点”→ 打开盘点页。开始盘点只封存写入段、记录段引用与 seq 栅栏；
   段文件用硬链接保护到 `inventories/<id>/protected/`，**不复制条目**。
4. 盘点页按开始目录查 `TAPE-0003`（仍显示 `C-02-03`），但首页把 `TAPE-0003` 移到 `C-09-09`；
   再扫 `TAPE-0003` 会记为“已移架”（relocated），扫描 `TAPE-0021X` 会记为“目录外”。
5. 回首页归并相邻两段（段 1+2）：条目减少，当前库位不变；退役磁带 `TAPE-0013` 的旧库位
   `B-07-02` 不会重新出现。盘点仍在用时，旧段文件可以回收，但盘点页仍能读开始目录。
6. 点“演示写盘失败”：返回 409，原两段保留，盘点期间登记的变动也仍在。
7. 结束盘点 → 保护链接解除；再点“回收快照旧段”可清掉残留的旧段文件。

更多步骤见网页 `/demo`。

## 换盘应急（封存段缺失 → 应急只读）

换盘后若 `state.json` 段清单与末尾写入段还在、部分**封存段文件**不在磁盘上，
服务启动对账时不再直接报错退出，而是进入 `emergency` 应急只读：

- 首页顶部红色横幅与“缺失段清单”卡片列出每个缺失段的 ID、文件名、清单条目数、封存时间，
  以及是否留有**判断依据**（`state.json` 中段记录的 `basis`）；段表新增“文件 / 判断依据”两列。
- 所有写操作一律拒绝并返回 `409 {"emergency_read_only": true}`：移架、退役、封存、归并、
  开始/扫描/结束盘点、回收段、演示重置；页面上的对应表单/按钮停用或不渲染。
- 查带走统一入口 `GET /api/tapes/<条码>` 与 `/tapes/<条码>`（首页查询框 `/?barcode=` 同样生效），
  返回 `mode: "emergency"` 与 `verdict`：

| 裁决 | 触发条件 | 页面结论 |
| --- | --- | --- |
| `confirmed_retired` | **现存段正文**里读得到该条码的退役记录 | 已确认退役（含退役 seq/时间/备注/来源段） |
| `confirmed_location` | 现存段有最新库位记录，且全部缺失段依据完整，能排除“缺失段有该带退役索引”或“缺失段有 seq 更晚的库位索引” | 已确认在架，显示现存段库位与 seq |
| `confirmed_unregistered` | 现存段无此条码，且所有缺失段依据完整、依据条码索引中也没有它 | 已确认未登记 |
| `pending` | 依据不足：缺失段无依据、依据显示该条码在缺失段中出现、或存在无法排除的退役/更晚库位 | 待确认（列出裁决理由与依据线索，不把候选库位当成结论） |

**判断依据是什么**：每次**封存**写入段时、每次**归并**产出新段时，都会把段正文提炼成
紧凑索引 `basis = {"v":1,"barcodes": {条码: {"l": 段内最大库位 seq, "r": 段内最大退役 seq}}}`，
随该段元数据一起原子写入 `state.json`（启动对账时对在盘段按正文重建同一口径）。
它只记录“有没有、最新序号是多少”，**不含库位文本、时间、操作员、备注和历史，段正文不另存副本**。
因此缺段后只能做“排除法”裁决，不能还原段内详情。

**无依据兜底**：若缺失段是旧版本产生、清单里没有 `basis`（或首次以缺段状态启动新代码、
无法回补），则除“现存段有退役记录”的条码仍确认退役外，**其余查询（含全新条码）一律 `pending`**。

**恢复**：把原段文件放回 `data/segments/`（Compose 即 named volume `tape-data` 的 `/data/segments`），
重启服务/容器；启动对账确认所有清单段文件在盘后自动回到正常模式，查带与登记恢复。
应急进程本身不写 `state.json`、不补段、不建保护链接、不清理文件，不改动换盘现场。

### 应急演练（Docker Compose）

```bash
docker compose up --build -d
curl -s http://localhost:5000/api/summary >/dev/null     # 首次请求触发建库与依据补齐
mkdir -p ./seg-backup && docker cp tape-library:/data/segments/. ./seg-backup/
# 删除全部封存段，只留写入段（模拟换盘）
docker compose exec -T tape-library python -c "import json,os; s=json.load(open('/data/state.json',encoding='utf-8')); [os.remove(os.path.join('/data/segments',x['file'])) for x in s['segments'] if x['status']!='active']"
docker compose restart
curl -s http://localhost:5000/api/emergency
curl -s http://localhost:5000/api/tapes/TAPE-0008   # confirmed_retired
curl -s http://localhost:5000/api/tapes/TAPE-0002   # confirmed_location A-04-03
curl -s http://localhost:5000/api/tapes/TAPE-9999   # confirmed_unregistered
curl -s http://localhost:5000/api/tapes/TAPE-0013   # pending
# 放回原段并重启
docker cp ./seg-backup/. tape-library:/data/segments/
docker compose restart
curl -s -X POST http://localhost:5000/api/tapes/place -H 'Content-Type: application/json' \
  -d '{"barcode":"TAPE-0006","shelf":"E-02-01"}'      # ok=true
```

没有 Docker 的环境可跑等价的本地端到端演练（自建临时数据目录、起停真实服务并自动断言 25 项）：

```bash
pip install -r requirements.txt
PYTHONPATH=/path/to/deps python3 scripts/simulate_emergency_drill.py
```

## 行为与边界

| 场景 | 行为 |
| --- | --- |
| 查带 | 按全目录 seq 解析；退役为终态 |
| 移架 | 追加 `location` 记录，不改旧段 |
| 退役 | 追加 `retire` 记录；已退役再移架被拒 |
| 开始盘点 | 封存当前写入段，记录段引用 + seq 栅栏；硬链接保护段文件，不复制条目 |
| 盘点查带 | 以开始时的快照回答“当时库位”，同时显示当前状态 |
| 盘点扫描 | found → found/relocated/retired_since/retired_at_start/unexpected；未见 → missing |
| 归并 | 仅相邻两段；写出新段 → fsync → `state.json` 原子替换 → 回收旧段 |
| 归并期间登记 | 写盘阶段不持有锁，登记立即落到写入段 |
| 归并写盘失败 | 不替换清单、不留临时文件，原段与期间的登记全部有效 |
| 旧段回收 | 新清单提交后回收；盘点快照通过硬链接独立可读，保护在盘点结束时解除 |
| 重启 | 段文件齐全：校验段文件、重算计数和 seq、重建段级依据、补齐写入段、恢复未结束盘点的保护链接 |
| 缺段启动 | 清单引用的段文件缺失 → 进入应急只读，列出缺失段与依据状态；只应答查带，写操作返回 409 |
| 应急查带 | 现存退役→确认退役；依据可排除缺失段退役/更晚库位→确认现存库位；完整依据证明全无→确认未登记；否则待确认 |
| 依据缺失兜底 | 缺失段无判断依据时，除现存段可确认退役的条码外一律待确认 |
| 缺段恢复 | 原段放回 `segments/` 并重启 → 自动回到正常模式，查带与登记恢复 |

## 磁盘布局

```
data/
  state.json                     # 段清单（含每段 basis 判断依据）、盘点会话、last_seq（原子替换）
  segments/seg-*.jsonl           # 不可变段；最后一段为 active 写入段
  inventories/<inv-id>/
    snapshot.json                # 段引用 + max_seq + 预期条码数（不是目录副本）
    protected/<seg>.jsonl        # 硬链接保护（同 inode，不复制内容）
    checks.jsonl                 # 盘点扫描记录，只追加
```

`state.json` 中每个段记录除 `id/file/status/entry_count/...` 外，还带：

```json
"basis": {"v": 1, "barcodes": {"TAPE-0002": {"l": 36}, "TAPE-0008": {"r": 37}}}
```

`l`/`r` 分别是该段内该条码最大的库位 / 退役 seq；这是应急缺段时的裁决依据，不是段正文副本。

## 自测

```bash
python -m pytest -q
```

测试覆盖：追加只写、退役终态、快照不复制条目、盘点期间移架/退役/归并、归并只选相邻段、
归并删除被覆盖条目、退役旧库位不复活、写盘失败回退、并发登记、重启恢复、段回收和盘点保护；
应急部分覆盖缺段进入只读、缺失段清单与依据状态、四类裁决（确认退役/确认库位/确认未登记/待确认）、
无依据兜底、归并依据随结果生效、全部写接口 409、放回原段重启后恢复登记，以及 Flask 页面/API。

端到端演练脚本 `scripts/simulate_emergency_drill.py` 会起停真实服务并自动断言完整换盘周期
（缺段可确认与只能待确认的查询、写拦截、放回后登记），输出逐项 PASS/FAIL。

## 未完成 / 已知限制

- 单进程文件锁：`TapeLibrary` 用进程内 `RLock` 串行化写；多 worker 部署需要外部锁。
- 归并只在应用内模拟失败（`simulate_failure`）演示回退；没有做磁盘故障注入。
- 没有做条码校验位、货架拓扑校验、权限/审计账号体系。
- 盘中归并后旧段立即回收（依赖同文件系统硬链接）；若跨文件系统无法硬链接，
  代码退化成软链接并保留原段到盘点结束（更慢但不会丢快照），此时“归并成功后立即回收旧段”不成立。
- 盘点期间若在归并**写盘阶段**（锁外）删除保护链接，快照可能短暂不可读；正常操作路径不会发生。
- 归并提交清单失败（`state.json` 写失败）时新段文件已生成但会被删除，旧段不受影响；
  未做真正的断电/磁盘满注入，只用 `simulate_failure` 演示。
- 应急模式在**启动对账**时检测缺段；服务运行期间段文件被外部删除不会自动切换，需重启进入应急。
- 段级依据只是条码 → 最大 seq 的紧凑索引，不能还原缺失段正文里的库位文本、时间、操作员与备注；
  只要依据显示条码曾出现在缺失段，或缺失段完全没有依据，查询结论就是“待确认”，不会猜测库位。
- 本仓库的应急演练已用本地 Python 进程 + HTTP 全流程实测（`scripts/simulate_emergency_drill.py`）；
  若运行环境无 Docker，Compose 演练命令按 `/demo` 与上文等价执行。
