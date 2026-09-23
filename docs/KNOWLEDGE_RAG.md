# 知识检索架构（常驻手册 + RAG 注入）

> 2026-09 定稿。取代「知识 skill 渐进加载」方案。
> 评测：`python backend/scripts/eval_knowledge.py`；索引构建：`python backend/knowledge/build_index.py`。

## 一、为什么放弃 skill 路线

知识原先做成 9 门 ohmo skill（`backend/knowledge/<学科>/SKILL.md + references/`），
依赖模型看 system prompt 里的名称+描述自主调用 `skill(name=...)`。三个致命问题：

1. **主路径根本调不了**：inproc 网关（服务器主路径）`enable_tools=False`
   （P0 安全修复），`skill` 工具未注册——知识在主路径从未到达过模型，
   仅 subprocess 备路径可用。
2. **实测选择不可靠**：用 DeepSeek 真模型复刻 OpenHarness skills 提示词，27 条
   典型话术：精准命中 33%，漏调 41%，多调/调偏 26%。带专有名词的话题
   （湿气/签合同/道德经）全中；含糊情绪话术（"好内耗"）即使关键词在描述里也不触发。
3. **粒度与孤岛**：触发即整文件入上下文（3~6K token，六成是噪音）；
   跨域问题（分手=关系+决策+依恋+意义）要求模型知道敲哪扇门。

## 二、现架构

```
用户消息 ──► decider（回复时机，原有）
                │ reply_now
                ▼
   services/knowledge_context.augment(merged, query, retriever)
     ├─ MANUAL.md 常驻注入（每轮必在，~2.6K 字符：原则/分诊/红线/AI 身份规则）
     ├─ 学科权重（用户可调 / AI 自适应，domain_weights.py）
     └─ retriever.search(query, domain_weights=…) top-3 命中段落（每段 ≤700 字符）
                ▼
   merged = 【内部参考资料护栏】+ 手册 + 命中段落 +【结束】+ 用户消息
                ▼
   OhmoGateway（inproc/subprocess 零改动——注入走 merged 文本通道，与 mood 同路）
```

### 关键设计

| 决策 | 理由 |
|---|---|
| 注入走 merged 文本而非 system prompt | inproc/subprocess 两路径零改动；护栏首行声明"不是用户说的话"，防注入攻击 |
| MANUAL 每轮必在，不依赖检索命中 | "我不想活了"只有 6 个字——最需要红线的消息恰恰检索最弱 |
| 短消息（<8 字）跳过检索 | "哈哈""嗯嗯"无知识可查；手册仍注入 |
| 同文档最多 2 段 + 总量上限 | 防止单篇占满注入窗口 |
| 检索层任何失败静默降级 | 知识层永远不拖垮聊天主链路 |

### 检索器（adapters/knowledge_retriever.py）

- **切块**：按标题层级切，每段带 `学科/文档/标题面包屑` 元数据；超 1100 字符按段落续切。
  语料 = `backend/knowledge/**/*.md`（MANUAL 除外），当前 37 份文档 ≈ 335 段。
- **provider 抽象**（`EMBEDDING_PROVIDER`，缺省 auto）：
  - **语义**：任何 OpenAI 兼容 `/embeddings` 端点（百炼 text-embedding-v3 /
    火山 doubao-embedding / 硅基流动 bge-m3 / 本地 Ollama）。短口语查询与
    书面语文档之间的语义鸿沟只有它能填。查询时调 API（一条消息 ~30 token，
    毫厘级成本）；**语料索引在本地构建**（`build_index.py`），服务器不做批量嵌入。
  - **词法**（无 key 时的底座）：字符 bigram+unigram 稀疏余弦，纯标准库、
    零网络、毫秒级，索引缺失现场重建（秒级）。
- **索引**：`backend/knowledge/index/knowledge_index__<provider>.json`（gitignore 产物）。
  按 provider 分文件；运行期语义索引缺失/查询失败 → 自动降级词法。
  语料哈希按进程缓存：改语料后跑 `build_index.py --force` 或重启服务。

### 知识域权重（可插拔学科的"参考度"旋钮）

每个学科一个 0~1 权重，两种模式（`backend/domain_weights.py`，持久化在
`<沙箱>/knowledge/weights.json`）：

- **自适应（auto=True，缺省）**：每轮 reply_now 按检索命中的学科后台微调——
  命中的向 1 靠拢（步长 0.12），未命中的向下限 0.1 缓慢衰减（0.04）。下限
  保证学科不会被"饿死"（权重归零就永远不会再被检索到、无法回升）。无命中
  不漂移。
- **手动（auto=False）**：用户在设置面板自己拖；auto 模式下服务端对 values
  一律 400（前端同时禁用滑杆）——"勾选 AI 时用户不能自己调整"是硬约束。

权重是**相对**语义：检索前按最大值归一（`effective()`），全员相等时等效于
无权重——绝不改变 `KNOWLEDGE_MIN_SCORE` 的绝对校准，调权重不会把所有命中
悄悄压到阈值以下。初始全员 0.5。

接口：`GET/PUT /v1/knowledge/{user_id}/weights`（`values: {学科: 0~1}`，
越界钳制、未知学科丢弃）；注入点在 `services/knowledge_context.augment`
（传 `user_home` 即启用）。

### 实测数据（27 条话术，2026-09-15）

| 路线 | 命中 | 说明 |
|---|---|---|
| skill 渐进加载（DeepSeek 实测） | 33% | 漏调 41% + 调偏 26% |
| 检索 hit@3（词法，零依赖底座） | **78%** | hit@1 59%；语义 provider 预期 90%+ |
| 检索 hit@3（语义，text-embedding-v3） | 待配 key 后复测 | 同一脚本 `--provider` 对照 |

词法弱项=纯同义改写（"内耗"→"精神内耗"、"焦虑"→"心慌"）；强项=字面重叠
（原生家庭/刷手机/艺术展）。语义升级只差配置三行 env。

## 三、运维

```bash
# 看切块统计 / 构建索引（语义 provider 需先配 EMBEDDING_* 三项）
python backend/knowledge/build_index.py --stats
python backend/knowledge/build_index.py --force          # 改了语料后重建

# 评测（含与 skill 路线基线对照）
python backend/scripts/eval_knowledge.py

# 知识 skill 退役/恢复（缺省=退役清理已装副本；--with-skills 恢复旧行为）
python backend/scripts/install_knowledge.py               # 本机主用户
python backend/scripts/install_knowledge.py --all-users   # 全部沙箱用户
```

- 部署：`deploy/sync.sh` 现随常规同步 knowledge/（语料+索引 ~2MB）。
  服务器无 EMBEDDING_* 配置时自动落词法底座；配好后本地 `build_index.py`
  构建语义索引再 sync 即可升级。
- 服务器内存红线（1.6G）：**不要**在服务器跑 torch/sentence-transformers；
  查询向量化走 API，索引构建放本地。

## 四、代码地图

| 文件 | 职责 |
|---|---|
| `backend/knowledge/MANUAL.md` | 常驻行为手册（原则/分诊/红线/AI 身份）——改它=改 ohmo 底色 |
| `backend/knowledge/**` | 知识语料（10 学科 + shiren 识人域，亦即检索库） |
| `backend/knowledge/build_index.py` | 索引构建 CLI |
| `backend/core/ports.py` | `KnowledgeRetriever` / `KnowledgeHit` 端口 |
| `backend/adapters/knowledge_retriever.py` | 切块/索引/词法+语义 provider/检索器 |
| `backend/services/knowledge_context.py` | 注入编排（手册+命中+护栏+降级） |
| `backend/services/people_reading.py` | 智能识人：shiren 域独占检索 + 量规 prompt + 确定性护栏（独立端点，不进聊天链路） |
| `backend/multi_user.py` | 接线点：`reply_now` 时 augment(merged) |
| `backend/scripts/eval_knowledge.py` | 检索评测（27 条话术回归） |

### shiren 识人域的特殊性

`knowledge/shiren/` 除参与聊天 RAG 外，还是 `POST /v1/shiren/{user_id}/analyze`
的独立语料：分析时用 `domain_weights={shiren:1.0, 其余:0}` 独占检索（不吃
哲学/中医语料），量规 `references/rubric.md` 是 prompt 合约（六维结构/置信度
标尺/风险三级），**格式即合约，改它需同步改 `services/people_reading.py`**。
证据分级（学术>传统>经验）与"概率不判决"红线由服务层 `violates/scrub/
ensure_disclaimer` 确定性兜底，详见 `docs/EVALS.md` 第 2 层。
