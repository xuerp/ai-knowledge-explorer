# A0 信源、事实与决策证据离线审计

先打开新目录中的 `summary.md`，再按链接进入四份清单。用 `manifest.json` 核对输入、算法、版本和检查结果。只采用六个文件齐全、清单中 `complete=true` 且进程退出码为 0 的结果。合成反例即使暴露现有缺陷，也能完成审计。

## 本地运行

从工作树根目录运行。使用 Python 3.12 和项目现有后端依赖。下面的解释器路径适用于并列的 app 工作树。

```powershell
$py = (Resolve-Path '../app/backend/.venv/Scripts/python.exe').Path
$parent = Join-Path (Get-Location).Path ('artifacts/source-quality-a0-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $parent -ErrorAction Stop | Out-Null
Push-Location backend
try {
    foreach ($name in @('one','two')) {
        & $py -B -m scripts.audit_source_quality --output-dir (Join-Path $parent $name)
        if ($LASTEXITCODE -ne 0) { throw 'A0 audit failed' }
    }
} finally {
    Pop-Location
}
foreach ($name in @('summary.md','manifest.json','sources.json','facts.json','gaps.json','retrieval.json')) {
    $a = Get-FileHash -LiteralPath (Join-Path $parent "one/$name")
    $b = Get-FileHash -LiteralPath (Join-Path $parent "two/$name")
    if ($a.Hash -ne $b.Hash) { throw "Result changed $name" }
}
Get-Content -LiteralPath (Join-Path $parent 'one/summary.md') -Encoding UTF8
```

- 只接受帮助选项或一个新输出目录。必须位于本工作树 `artifacts/` 下，父目录已经存在。不要预建 one 和 two。工具拒绝覆盖、目录跳转、URL 和网络共享路径。先在内存中完成校验，再独占新目录，最后发布运行清单。失败时保留现场，换新目录重跑。
- 四个输入固定为[公开快照](../src/data/generated/snapshot.json)、[冻结快照](eval/snapshots/public_snapshot_2026-11-07.json)、[题集](eval/retrieval_golden_set.v2.jsonl)和[冻结清单](eval/golden-v2-manifest.json)。公开快照（catalog）和冻结清单（manifest）先将 CRLF 替换为 LF，再计算 SHA-256 并与入口固定值核对。题集（questions）和冻结快照（snapshot）按原始字节计算 SHA-256，与清单提供的值核对。若公开快照已在主线更新，先重新确认来源与公开范围，再在独立评审中更新公开快照哈希。禁止用私人导出替换输入或重写冻结基准。
- 基线提交号、分支及未提交改动在交付报告中记录。工具不运行 Git，不访问外部网络，不接收数据库地址。唯一数据库为词法评估器使用的进程内 `sqlite://`。模拟抽取调用走 `httpx.MockTransport`，不使用供应商账号。测试使用独立临时目录。
- 输出采用 UTF-8 和 LF。对象键排序，检索排名保持原始顺序。Git 状态、当前时刻、耗时、个人路径和运行随机标识均不写入结果。跨版本比较时先核对运行清单中的规则、合成案例和输入版本。

## 清单读法

四份清单都从 `datasets` 进入，按 `sourceKind` 和 `scope` 定位组，不依赖数组下标。每组有 `status`、`counts`、`items` 和 `limitations`。真实运行 `operations` 与授权报告 `owner-reports` 只提供 `not-provided` 占位。未知数为 `null`，空分母显示“暂无样本”。不可跨组合并分母。

### sources.json

- `catalog / evidence` 以证据 ID 为主键。每条记录只含域名、来源性质、摘录类型与引用索引。通过 `references` 和 `consumers` 双向核对。时间线的键包括所属实体，同名事件在不同实体下分别保留。未统计其他引用，不能据此清理数据。
- `states` 按 claims、edges、timeline 统计未给 ID、全解析、部分缺失、全部缺失四种状态，依次为 none、all、partial、missing。重复 ID 单列，悬空数按引用方内去重。证据总数等于 referenced 加 other。可解析仅证明存在关联。
- `sameAddress` 仅去掉 URL 片段，保留路径和查询的差异，输出组指纹、域名和成员 ID。不要据此直接合并或删除。
- `synthetic / entry` 分别演示主入口失败、主入口未检查、逐次记录不足。404/410 核对地址，403 核对权限，429 遵循重试时间，5xx 退避重试，304 有缓存可复用，200 空正文核对页面结构。旧 content 仅提示检查记录。没有探测实际网站。

### facts.json

- `catalog / claims` 的分母只含直接事实。先用 [canonical_predicate](../backend/app/claim_normalization.py) 规范别名，再按[受控映射 CLASSES](../backend/scripts/source_quality_metrics.py)精确分类。price、feature、limit、access、lifecycle、other 依次为价格、功能、限制、接入与使用条件、生命周期和其他。未映射键、缺谓词、综合规格、目录摘要及缺少直接事实的实体另列。日期只展示有无。
- 价格键为 input-price、output-price、api-price、pricing、official-api-pricing 和 pricing-changed-on，复合价格只计一次。严格组保留实体、规范谓词、规范值及原值、主语、双语陈述、置信度与有效期，要求明确的起止日、已验证且证据全解析。价格还限定为明确方向、美元金额、千或百万 token 单位和 standard 或 pro 档的受控表达。无法确认的相同记录只列 possible。每个 confirmed 组扣减成员数减一，保留全部来源。此保守规则可能漏掉措辞不同的同义项。
- `synthetic / price-controls` 中 P0 和 P3 重复，P1 换套餐，P2 换单位。`funnel` 以 2026-12-25 UTC 零点为截止，最近 30 天和之前 30 天均左闭右开，缺时间单列。事件 ID 去重，保留同一快照的不同尝试。运行和反馈通过明确 ID 对照，不相加。完整反馈的五种去向之和等于总数，截断明细排除并计数。published 与 rejected 表示历史匹配。审核状态、期初积压、预留、实际请求、重试和费用分别统计。任一次费用未知则总费用未知。
- `synthetic / segments` 用现有抽取器测量逐段名额、处理段数、完整性、模拟请求、重复和引文定位拒绝。priorBudgets 为基线观察，observed 为本次行为。时间耗尽和名额用尽可共享错误码。quality 用单段重复及无法锚定的候选检查过滤。分段回执按段求和，不再加单段的顶层副本。未复现真实调度或预算扣费。

### gaps.json

`synthetic / saved-results` 仅接收脚本内的匿名样本。views 分列原始、重开及当前证据，区分逐句引用和仅保存在集合里的 ID。模型、规则、降级、旧版分别计数。点击只影响统计，不决定纳入。已有事实、请求状态和报告显示状态独立。

按版本实体、属性、维度、入口、地区、套餐、计量条件和有效期归组。不适用用 not-applicable 表示，未知范围保留为独立线索。人工标注按报告和位置关联，只有上层维度时需另有映射。未标注原文只计数。实测、分析、建议、待补条件不进入公共问题。相反肯否说法指向同一问题并保留冲突。明确不支持可解决疑问，同时该硬条件仍不通过。

优先级从关键错引、硬条件阻断、首选或主动请求到其他。每个优先级内先按独立任务数降序，任一缺少关联时统一改为独立报告数，再按最近日期和稳定范围键排序。R1 至 R3 共同涉及时间戳，R1 和 R2 复用任务。Q2 同时关联时长上限。补齐一项后另一项独立开放。无写回动作。

### retrieval.json

- `lexical-v2 / sqlite-top8` 遵循[v2 协议](eval/CURRENT_PROTOCOL.md)。逐题保留实际顺序、预期事实、缺失 ID、指标、是否全命中和可公开的降级码。fractions 列逐题分子和分母，meanInputs 列平均值的求和与题数。Precision 分母固定为 8。实体按检索器实际返回的直接或派生引用归属展开家族。各组 failed 保留未全命中题号。耗时与原问题不导出。
- `synthetic / validator` 将预标 expected、实际保留 kept、原因和差异分开。检查正确引用、跨实体、错功能、错套餐、肯否相反及合法比较。stages 区分缺资料、两路未命中、合并去重后超出前 40 条、长度裁剪、输入未知及逐句剔除信息缺失。调用现有 fit_request 再核对字节预算，超限仍不发送。actualInput 只代表模拟留痕。没有历史漏检率、线上准确率或实际生成结论。

## 验收索引

每一行对应[离线测试](../backend/tests/test_source_quality_audit.py)中的同编号函数。验收前后复跑已有离线回归组，核对测试数量、退出码和新增文件范围。集成测试同时检查输入哈希、传输隔离、字节一致性和失败保护。

| 测试 | 复核位置 |
|---|---|
| T01 | manifest 的 inputs、categories、catalog、frozen 和损坏输入拒绝 |
| T02 | sources 的 states、consumers、sameAddress 和证据反向引用 |
| T03 | entry 的 attempts、primary 和 signals |
| T04 | claims 的 classes、priceBreakdown、issues、confirmed、possible 和 price-controls |
| T05 | funnel 的 matchedCandidates、feedbackTotals、windows 和负例 |
| T06 | segments 的 observed、risk 和单段回执 |
| T07 | saved-results 的 mentions、requestLinks、unresolved 和复扫对照 |
| T08 | views、paths、独立状态、冲突、排序和未授权占位 |
| T09 | sqlite-top8 的 metrics、failed、逐题结果和耗时扰动对照 |
| T10 | validator 的 stages、fitted、fits 和 sent |
| T11 | validator 的 items、逐句校验调用和剔除原因 |
| T12 | 非法参数、私密标记和异常信息隔离 |
| T13 | 实际入口的 DNS、套接字、HTTP、应用、供应商、向量及建库拦截与输入哈希 |
| T14 | 两个新目录的六份文件、已有目录、写入中断和空分母 |

## A1 的最小输入

需要另行授权且按用途分开提供。只保留稳定的匿名关联键和必要的统计字段。

| 用途 | 最小字段 |
|---|---|
| 入口与抓取 | 匿名信源、入口与主备顺序、启停状态、尝试时间和结果码、缓存或有效正文标记、最近成功时间 |
| 抽取与审核 | 路径、运行与快照键、各阶段长度、实际名额、逐段预算和回执、候选与去向、历史匹配、积压及审核时间、展示筛选、预留和费用 |
| 报告影响 | 授权范围、匿名报告与任务关联、生成路径、位置和候选角色、结构化属性及条件码、逐句引用、点击是否已知、请求关联与复验状态 |
| 检索与裁剪 | 生成时版本、可用事实集合、两路排序、过滤去重、输入和裁剪后的事实 ID、逐句处理原因与各阶段留痕是否可用 |

不需要账号、原始任务、模型原句、附件、带参数地址、私有备注、密钥或完整数据库。不可从当前库倒推缺失阶段。A0 工具不提供 A1 导入入口。

## A1 只读最小导出

由本人在独立工作树根目录运行。一次只选已授权的一类，另一个种类需单独授权并重跑。示例使用 PowerShell 7。先确认终端可信，报告查询的邮箱会作为本机进程参数传入。数据库地址通过隐藏输入设置，命令执行后立即清除。不要把地址、账号、邮箱或原始导出贴进对话。

```powershell
$py = (Resolve-Path '../app/backend/.venv/Scripts/python.exe').Path
$kind = 'operations'  # 本人报告改为 'owner-reports'
$cutoff = '2026-12-26'  # UTC 零点，不含当天
$parent = Join-Path (Get-Location).Path 'artifacts/a1-input'
New-Item -ItemType Directory -Path $parent -Force | Out-Null
$target = Join-Path $parent $kind
if (Test-Path -LiteralPath $target) { throw '请保留已有导出，改用新目录' }
$scope = @()
if ($kind -eq 'owner-reports') { $scope = @('--owner-email', (Read-Host '本人邮箱')) }
Push-Location backend
try {
    $env:A1_EXPORT_DATABASE_URL = Read-Host '只读数据库地址' -MaskInput
    & $py -B -m scripts.export_a1_minimal --kind $kind --cutoff $cutoff --output-dir $target @scope
    if ($LASTEXITCODE -ne 0) { throw '导出未完成' }
} finally {
    Remove-Item Env:A1_EXPORT_DATABASE_URL -ErrorAction SilentlyContinue
    Remove-Variable scope -ErrorAction SilentlyContinue
    Pop-Location
}
```

仅接受已有 SQLite 文件或 PostgreSQL。SQLite 用只读 URI，PostgreSQL 设置连接默认只读并在每次事务开始执行只读语句。导出目录必须全新。仅接收退出码 0、同时具备 `export.json` 和 `manifest.json` 的批次。导出脚本的 SHA-256 同样先将 CRLF 替换为 LF，导出数据仍按原始字节计算。核对脚本及数据 SHA-256、记录数、实际覆盖和缺项。不同批次的随机 HMAC 键不可互联。清单没有密钥。

- 事件按 UTC 的 [T−60 天, T−30 天) 和 [T−30 天, T) 统计。登记和审核存量按导出时点单列。审核创建与审核完成分开。状态、长度、调用单位不能证明正文有效、抽取完成或实际金额。缺失字段保留未知。空分母显示“暂无样本”。
- [complete_cycle](../backend/app/operations.py#L172) 写入 [worker](../backend/app/worker.py#L100) 组装的对象。当前顶层整数键白名单为 **空集**。ingestion、digests、emailDelivery、errors、extraction、freshness 均为嵌套结构，全部舍弃。错误仅保留既有状态或分类。
- 报告按匿名记录去重，任务只认明确父子关联。生成时保存、主线重验和导出时的有效性分别记录。逐句引用按位置计，保存集合独有的 ID 单列。损失按任务、候选、维度去重，缺任务关联时以报告区分。硬条件看 requiredDimensions，首选看明确角色。无稳定维度的提示单列。当前最小字段无法证明历史首次失效阶段时，保留不可判定。

另获分析授权后，在 backend 下运行 `& $py -B -m scripts.audit_source_quality_a1 --operations ../artifacts/a1-input/operations --output-dir ../artifacts/a1-analysis-01`。本人报告用 `--owner-reports ../artifacts/a1-input/owner-reports` 替换或追加。只传获准的批次，输出须为 artifacts 下的新目录。两类输入独立计数，未提供的保留占位。仓库示例独立展示。
