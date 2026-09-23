# 多学科知识库（常驻手册 + 检索注入）

> 功能详情文档（承接自 README）。架构决策与评测数据见 [../KNOWLEDGE_RAG.md](../KNOWLEDGE_RAG.md)。

结合**心理学、医学/中医、玄学/道家、世界观价值观、社会学/人际关系、人生哲学、思维认知、
人文社科**等影响人发展的学说构建知识语料（`backend/knowledge/` 下 9 个学科、37 份文档）。

## 两层知识架构

skill 渐进加载已退役，原因与数据见 [../KNOWLEDGE_RAG.md](../KNOWLEDGE_RAG.md)
（skill 工具在 inproc 主路径不可调，且实测模型自主选择漏调 41%+调偏 26%）：

1. **常驻行为手册**：`knowledge/MANUAL.md`（对话原则/话题分诊/安全红线/AI 身份规则）
   每轮必在注入，行为底色不依赖检索命中；
2. **检索注入（RAG）**：用户消息 → 本地向量检索（`adapters/knowledge_retriever.py`）
   → top-3 知识段落随对话注入。按标题切块 335 段，跨学科自动召回。

| 组件 | 说明 |
|---|---|
| 语料 | `backend/knowledge/<学科>/`：daoism 道家 / divination 玄学 / tcm 中医 / psychology 心理学 / worldview 世界观 / relationships 人际 / philosophy 人生哲学 / thinking 思维认知 / humanities 人文社科 |
| 嵌入 provider | `EMBEDDING_PROVIDER=auto`：配置任一 OpenAI 兼容 /embeddings 端点（百炼/火山/硅基流动/本地 Ollama）→ 语义检索；未配置 → 零依赖词法检索（纯标准库底座） |
| 评测 | 27 条典型话术回归：词法 hit@3 **78%**（skill 路线基线 33%）；`python backend/scripts/eval_knowledge.py` |
| 退役/恢复 skill 模式 | `python backend/scripts/install_knowledge.py`（缺省清理已装知识 skill；`--with-skills` 恢复） |

多用户模式下知识为全局共享（不做用户隔离），检索与注入不增加任何用户数据面。

## 知识域权重（参考度旋钮）

每个学科一个 0~1 的"参考度"，检索得分乘**相对权重**参与排序（全员相等 = 等效无权重）：

- **AI 自适应（auto，缺省）**：随对话命中的学科自动微调（命中 +0.12 向 1 靠拢、
  未命中 -0.04 向下限 0.1 衰减防饿死）；auto 模式下服务端拒收手动 values；
- **手动模式**：用户在设置面板拖滑杆。

```bash
GET /v1/knowledge/{user_id}/weights      # 当前权重 + 学科清单
PUT /v1/knowledge/{user_id}/weights      # {"auto": false, "values": {"tcm": 0.9, ...}}
```

详见 `backend/domain_weights.py` 与 [../KNOWLEDGE_RAG.md](../KNOWLEDGE_RAG.md)。

## 语料更新

安装语料后无需其它步骤：`start.sh` 启动即生效；改了语料跑
`python backend/knowledge/build_index.py --force`（或重启服务自动重建词法索引）。

skill 路线已退役；`install_knowledge.py` 现在缺省只做**清理**（把早期装进各沙箱的知识 skill 移除，
避免旧 skill 与检索注入并存），`--with-skills` 可恢复旧模式：

```bash
python backend/scripts/install_knowledge.py                # 清理旧知识 skill
python backend/scripts/install_knowledge.py --all-users    # 全部沙箱用户一并清理
```

## 开放数据集接入（awesome-public-datasets 精选）

```bash
python backend/scripts/fetch_classics.py    # Gutenberg 公版古籍：道德经/庄子故事/论语/易经全文 → knowledge/ 语料补充
python backend/scripts/fetch_open_data.py   # 八字纳音30术语(CC-BY4.0) + 136款中国茶(非商业)  → references/data/
```

运行时客户端：

- `backend/nutrition.py` —— 食物营养查询（Open Food Facts 免 key；USDA FDC 可选 `FDC_API_KEY`）。
  `python3 backend/nutrition.py 可乐` → 让养生建议有硬数字；
- `backend/wikidata.py` —— Wikidata 实体查询（CC0，中文标签），多学科问答的实体消歧骨架。

## 对话实测（DeepSeek 调用）

- 问道家 → 引用道德经"宠辱若惊，贵大患若身"解释无为
- 问焦虑 → 给出"命名效应/可控不可控清单/4-7-8呼吸"心理学方法
- 问熬夜气血 → 中医思路"动则生阳/人参养荣丸方向/肝经当令"
