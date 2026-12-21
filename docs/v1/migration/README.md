# 历史规范迁移与原文归档

本目录回答三个问题：旧版本提出了什么、v1 在哪里保留或修正、哪些结论仍需实际工程证据。**v1 是完整设计文档基线，不是 PsiOS 软件 1.0 发布，也不代表任何软件功能已经通过工程验证。**

## 1. 阅读入口

| 文件 | 内容与使用方式 |
|---|---|
| [v0-to-v1.md](v0-to-v1.md) | v0.1–v0.6 来源关系、迁移顺序、术语/字段/状态变化和不能自动转换的事项 |
| [legacy-requirements.md](legacy-requirements.md) | 245 个旧规范编号逐项定位到 v1；包含选定原句、章节和来源 |
| [legacy-tests.md](legacy-tests.md) | 141 个旧验收编号逐项保留；原场景继续作为 NotRun 的工程义务 |
| [id-conflicts.md](id-conflicts.md) | P0 工作项同号不同义、ADR 编号/范围变化、计数和章节错误 |
| [rebuild_legacy_registry.py](rebuild_legacy_registry.py) | 从本包归档和当前文档重建旧编号登记、定义引用和两份逐项表；默认只演练，不写文件 |
| [legacy-requirements.json](../registries/legacy-requirements.json) | 所有定义块、引用、范围展开、来源行号及明确映射的机器登记 |
| [source-inventory.json](../sources/source-inventory.json) | 15 个原始输入的身份、原上传名称、原文件/页面 ID、字节数和 SHA-256 |
| [archive](../sources/archive/README.md) | 原文件逐字节归档；使用 ASCII 文件名便于解压和脚本处理 |

## 2. 盘点范围和计数口径

本次读取全部 10 份 Project Markdown/TXT 输入、两份已取得的 Space 正文导出、两份对应元数据。Space 元数据保留页面 ID、序列和块摘要，用于解释正文来自哪次导出。元数据及 ZIP 不参与规范编号的正文计数。

旧规范以规范化编号去重：**245 项 = BASE 固定约束 20 项 + 专业规范 225 项**。同一条在 v0.2、v0.3、v0.4、v0.5、导入 v0.6 和 Space v0.6 中重复出现，只计算一次逻辑编号；各来源文本没有被覆盖或抹去。JSON 保留 1,297 处规范定义，并记录来源章节、原句和引用位置。

旧验收以原测试编号去重：**141 项 = XAT 45 + WF-AT 12 + ACC 36 + 专章 T 系列 37 + 基础 AT 系列 11**。JSON 保留 656 处测试定义。旧稿的“v0.5 现有 29 个跨模块场景”是过期计数；实际 v0.5 为 XAT-01～37，v0.6 新增 XAT-38～45。不能用这一错误计数删去 8 个旧场景。

本包还记录 15 个风险编号、25 个 ADR 编号、17 种历史工作项编号拼写。它们没有混进 245 项规范或 141 项测试的分母。工作项身份是 **`(source_id, legacy_id)`**；同一个 P0-04 出现在不同来源，不能假定是同一工作。

对 `TFS-001～016`、`XAT-30～34/36～37` 等明确范围逐项展开；没有数字的 `SEC-T`、`AGT-T` 等族级引用不虚构额外条目。已提供材料中没有独立 PRJ-xxx 或 WF-xxx 规范系列，Project 要求属于 WFL 系列；WF-AT 是验收系列。源文未编号的架构说明不作为新的“唯一编号”计数，重要边界与新增问题仍在正文和缺陷台账中处理。

## 3. 迁移结果怎么理解

| 字段/状态 | 精确定义 |
|---|---|
| `superseded_by` | 旧目标保留，但旧句中的错误、歧义或不完整保证由列出的 v1 条款替代；实施时不得选择更宽松旧语义 |
| `consolidated_into` | 原目标/场景被并入列出的一个或多个 v1 条款、章节或验收行；合并不减少原覆盖 |
| `retained_context` | 产品边界、待决实现或可选能力门槛被明确保留；不代表删除、安全豁免或已经实现 |
| `Mapped` | 已人工选择能够解释该条去向的文档位置，并校验目标存在 |
| `NeedsReview` | 没有足够明确的目的地，不能凭相似词或同编号猜测；需修正正文或映射后再消除 |
| `Defined` | 至少一个来源存在条款/测试定义，而不只是交叉引用 |
| `NotVerified` / `NotRun` | 没有把文档修订、哈希检查或链接检查冒充产品实现验证/测试执行 |

当前 **245/245 旧规范、141/141 旧测试均有明确文档去向，定位覆盖率为 100%**；没有 `NeedsReview` 的规范或测试编号，也没有仅有引用而缺少原定义的编号。此百分比只描述本次编号迁移的可追溯性，**不等于逐字语义等价证明、需求实现率、测试通过率或安全保证**。历史 ADR 仍须走实际决策流程；历史工作项仍未因登记而变成已创建 Issue。

## 4. 可复核方法

在解压后的 PsiOS-v1 根目录运行：

```bash
python migration/rebuild_legacy_registry.py
```

默认是只读演练：读取 `sources/archive/` 与 `docs/`，校验归档文本 SHA-256，展开编号、重建原句位置，检查显式映射的新条款/测试存在，打印汇总，但不写任何文件。`--write` 才会重写 `migration/legacy-requirements.md` 与 `migration/legacy-tests.md`；`--json PATH` 把机器登记写到显式路径。

**不要就地覆盖 `registries/legacy-requirements.json`。** 它是封印发布件，由 `docs/releases/restore_v1.py` 从 v1 交付 ZIP 恢复，且只接受固定摘要；就地重生成会让 `--verify-current` 以 `Refusing to overwrite modified file` 失败。需要核对机器登记时，用 `--json /tmp/legacy-requirements.json` 输出到包外再比对。`--json` 参数若解析到该封印路径（含相对路径、绝对路径或符号链接），脚本会以非零码拒绝且不写任何文件。

脚本只使用 Python 标准库，不访问网络、不安装运行时依赖。若把 `--write` 或 `--json` 的结果入库，必须同步重建派生合订本并重新封印 `MANIFEST.sha256`，否则发布校验会失败。手工维护的映射仍需语义复核；脚本不会以关键词相似度自动批准迁移。

`--check` 把已提交的两份逐项表与当前归档的生成结果逐字节比对，不一致时以非零码点名文件退出，用于发现“归档已改、迁移表未重建”的漂移。若 `registries/legacy-requirements.json` 存在，还按 legacy_id 比对其中 `canonical_source.original_text`，一并点名登记表与归档不一致的条目（包括两份表未列出的 ADR/P0 引用）。它只报告差异，不改写文件。

脚本失败、缺条款或出现未知旧编号时应修正输入/映射后重建。不要删除未匹配旧要求来让覆盖率变成 100%。最终文件摘要和打包结果由本包的发布清单记录；来源摘要与输出摘要用途不同。
