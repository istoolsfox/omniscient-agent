# 评测体系（Evals）

> 方法论来源：`03-resources/references/ai-evals/`（Hamel Husain《Evals FAQ》+
> Lenny's《Advanced Evals》深度总结，2026-09）。核心结论：**error analysis 是
> evals 中最重要的活动**——先人工读真实 traces 注释失败，再为"发现的错误"
>（不是想象的错误）写自动化 evaluator；binary 判据 + pass-all rate，
> 不做加权综合分仪表盘。

## 三层结构

| 层 | 是什么 | 工具 | 状态 |
|---|---|---|---|
| 1. 错误发现（error discovery） | 人工读 traces → open coding 注释 → axial coding 聚类出失败分类 | `scripts/eval_error_analysis.py` | 已建，待跑首轮（服务器真实数据） |
| 2. 确定性护栏（guardrails） | 在线拦截 + 离线可重复断言：注入防御、危机识别、识人量规硬约束 | `tests/`（test_shiren 等）+ `core/safety.py` | 持续运行 |
| 3. 回归评测集（evaluators） | 已确认的失败模式固化成用例：注入样本库、知识检索 hit@k | `scripts/injection_battery.py`、`scripts/eval_knowledge.py` | 持续运行 |

## 第 1 层用法（服务器上跑，读真实对话）

```bash
cd ~/omniscient-agent/backend
.venv/bin/python scripts/eval_error_analysis.py sample --n 30   # 生成 evals/review_sheet.md
# 人工在表里每块"注释:"行后写一行：
#   注释: 用户说累，ohmo 列了五条建议没先接情绪 ｜标签: 共情错位 ｜级别: P2
#   没问题就写：注释: OK
.venv/bin/python scripts/eval_error_analysis.py annotate evals/review_sheet.md
.venv/bin/python scripts/eval_error_analysis.py axial           # 聚类 → 优先级清单
```

纪律（工具表头也写死了）：
1. **前 30 条纯人工**，不跑任何自动评分（防 automation bias / criteria drift）；
2. **只注第一个失败**（上游失败比下游重要）；
3. **注释要可执行**："回复不好"是废注释；
4. **不猜根因**，记用户视角什么坏了；
5. 好样本写 `OK`，防止全注成失败骗过聚类。

axial 产出的高频分类 → 才值得建第 2/3 层的自动 evaluator（"为发现的错误写
evaluator，不为想象的错误写"）。

## 判据设计原则（写新 evaluator 前必读）

- **binary（Pass/Fail）优于 1-5 打分**：想追踪"准确性"就把"1-5 分"拆成
  5 个独立 binary 检查；
- **pass-all rate**：一条样本须通过全部检查才算过；反对加权综合分；
- **全绿 = 该退役**：100% 通过率说明挑战不够，健康的长测集应在 70-95%；
- guardrail（在线拦截，如 crisis/safety）与 evaluator（离线测量）职责不同，
  但判定逻辑应复用；**生产失败（如危机漏判）必须回流成 CI 用例**。

## 已有资产对照

- `injection_battery.py`：46+ 攻击模板，pass-all 口径（第 3 层）；
- `eval_knowledge.py`：hit@k（第 3 层，RAG 检索评测）；
- `tests/test_shiren.py`：识人量规硬约束（免责声明/死刑话术/风险分级/
  注入边界标记）——第 2 层，binary；
- 待办：首轮人工 error analysis（100 条起步，服务器 chat.jsonl）。
