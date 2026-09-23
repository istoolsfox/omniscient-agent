# 代码原则与风格（本项目唯一标准）

> 所有人（和人机协作）写代码前先读这页。原则冲突时，按本页排序取舍：
> **安全 > 正确 > 简洁 > 性能 > 功能丰富**。

## 一、分层与依赖（依赖倒置）

```
core/        纯策略与端口（ports.py、crisis、ratelimit、safety）——零业务依赖
adapters/    具体实现（ohmo_gateway、knowledge_retriever、memory_store）+ factory 组装点
services/    业务流程（knowledge_context 注入、sediment 沉淀、people_reading 识人）
chat/        对话循环（decider 决策、ohmo_chat CLI 入口）
根特性模块    proactive/mood/voice/games 等单功能模块：与 services 同层同纪律，
             只被 server 或调度器调用，不 import server
server.py    表现层：协议适配 + 状态码映射，业务逻辑一律下沉
```

规则：
1. **依赖只允许向下**：`server → services → adapters → core`。下层绝不 import 上层；
   横向模块间共享的常量/类型放更下层（如 core/ports），不做"A import B、B import A"。
2. **组装只在 factory**：`adapters/factory.py` 是全项目唯一"选具体实现"的地方。
   其他模块只拿接口（`OhmoGateway`/`MemoryStore`/`KnowledgeRetriever`），
   测试注入假实现即可，不许 patch 模块属性当常规手段。
3. **每个模块只做一件事**：文件头部 docstring 用 3 行以内说清楚"本模块负责什么、
   不负责什么"。两个功能开始共享一半代码时才合并；只是"看起来相关"不合并。
4. **旁路网关的 LLM 直连用"轻封装 + 注入"，不立端口**：不经 ohmo 人格网关的
   LLM 调用（proactive、sediment、people_reading、voice…）允许模块内 lazy import
   openai 自建 client，但必须：client 可由入参注入（测试喂假实现，不 patch
   模块属性）、显式 timeout + max_retries、模型/base_url 读 env 有默认值。
   OhmoGateway 是"人格网关"的端口，不是"任意 LLM 调用"的端口——这些调用没有
   多实现替换需求，注入参数够用。DEEPSEEK_* env 组装已在 ≥3 处重复：再新增
   直连点前先收敛成共享 helper（挂 adapters），不许出现第 8 份拷贝。
   反例：为新功能单独定义一个 LLMPort Protocol + factory 分支——只有一种实现
   的端口是 ceremony；也反例：在函数里直接 `from openai import OpenAI` 且
   不留注入缝，测试只能 patch。

## 二、什么功能能加，什么不能加

**能加**（同时满足才算）：
- 服务于"安全、类人、被记住"这三个产品核心之一；
- 失败可静默降级，绝不拖垮聊天主链路；
- 一处实现、一处配置（env 可覆盖）、有默认值。

**不能加**：
- 需要常驻大依赖的（torch / 向量数据库 / 消息队列）——服务器只有 2 vCPU / 1.6GB；
- "先存下来以后再说"的数据：无界增长的内存 dict、只增不轮转的文件（要么有上限淘汰，
  要么明确写入生命周期）；
- 给 LLM 的"自主决定权"用在不安全路径上：危机识别、限额、拦截必须确定性代码，
  不依赖模型自觉；
- 同一功能的两套实现（CLI 与服务端分叉的行为必须收敛到共享模块/常量）。

## 三、安全红线（写每行代码都要过一遍）

1. **所有外部输入不可信**：用户消息、HTTP 头、路径参数、LLM 输出，进 prompt /
   路径 / 命令前先清洗（NUL/控制字符剥离、USER_ID_RE 白名单、长度截断）。
2. **护栏与传输解耦**：防注入前缀、输出泄漏校验挂在网关装饰层（`HardenedOhmoGateway`），
   换传输实现安全语义不丢。
3. **花钱的接口必有闸**：LLM 调用必须有超时 + 限流/冷却；外部 HTTP 必须显式 timeout。
   对话主链路请求路径 ≤15s，后台 ≤30s。长任务端点（语音合成、识人分析这类
   "一次几十秒、用户知情等待"的调用）可放宽到 60s，但必须同时满足：独立低配额
   限流桶、`run_in_threadpool` 执行（不堵事件循环）、前端明示耗时。
   反例：超时放宽了却共用聊天限流桶——刷一次长分析等于烧几十次聊天的钱。
4. **先限流后副作用**：先查配额，再建会话/写库/外呼。危机消息走高配额专用桶而非无限放行。
5. **多用户隔离靠环境与锁**：沙箱环境的整窗交换（`sandbox_env`）持 `_INPROC_LOCK`；
   任何读进程环境来构造子进程/路径的代码必须与该锁互斥。
6. **密钥只存哈希、失败不泄内部**：HTTP 错误文案给用户可读信息，不回路径/原始异常。
7. **LLM 输出的内容红线必须有确定性兜底**：prompt 里写"铁律"只是第一层。凡
   "绝不允许出现在用户面前"的内容（人格定性死刑话术、跟踪/监控教学、辱骂、
   凭据泄漏），必须有 regex/结构层判定这第二层，且失败可降级到第三层（换指令
   重生成一次 → 仍违规则删句）。范式见 `services/people_reading.py`：
   `violates`/`content_violation` 判定 → 重生成 → `scrub` 按行删；免责声明用
   "剥掉已知文本再统一追加"的幂等操作，不做关键词探测（正文可意外满足关键词
   而绕过）。护栏函数必须是可穷举测试的纯函数，每条 pattern 配回归断言锚点
   （tests/test_shiren.py）；红队新变体先加测试再补 pattern。
   反例：只靠 system prompt 写"你不许说 X"——换模型、降级模型或提示注入即失效。
8. **登录/猜解类接口双桶限流**：按 IP 的桶可被伪造头绕过（同机直连 + 旋转
   X-Real-IP，红队实测 416 req/s 且 IP 桶零拦截），账号维度必须有第二道桶
   （`u:{username}`），两道都过才放行。信任转发头（X-Real-IP）只允许在
   "直连地址是回环"时采信（见 server.py `_client_ip`）。
   反例：登录端点只按 IP 限流——攻击者转着头就能定向爆破单一账号，IP 桶全程无感。
9. **用户可自定义的凭据统一过熵检查**：所有"用户/站长可设密码"的入口（创建
   账号、重置 token）必须走 `users.assert_acceptable_custom_token`（长度 +
   弱口令黑名单片段 + 字符类别数），策略单点维护；pydantic Field 的长度限制
   只是传输层粗校验，不承担该策略。随机生成的 token 不走此检查（43 位天然
   满足）。改下限只改 `MIN_CUSTOM_TOKEN_LEN` 一处。
   反例：在端点里再写一套 `len >= 12` 判断——两处策略必然漂移，弱口令从宽的那处漏进来。

## 四、正确性惯例

- **时间一律走 `config.now_local()/today_local()`**（业务时区，缺省 Asia/Shanghai），
  禁止裸 `datetime.now()`/`date.today()` 做日界/时间窗判断——服务器多为 UTC。
- **写文件必原子**：`唯一临时名（带 pid）+ os.replace`。多进程/多线程会到的地方没有例外。
- **水位线只推进到"本批末行"**：任何"读窗口 + 推进游标"的组合，游标不得超过实际
  处理到的位置，否则截断的积压被永久跳过。
- **后台线程三件事**：daemon=True、异常兜底（增强功能失败静默打点）、有界
  （固定池或冷却表上限，不无条件起线程）。
- **可测试性**：时间、时钟、LLM 客户端、网关一律由入参注入；纯函数（危机 detect、
  wake_window、extract_payload）单独成体，可穷举测试。

## 五、简洁标准

- **一个函数只做一件事**：超过 ~40 行先考虑拆；简单函数不许为了"以后可能"加参数。
- **不写防御性废话**：不 `try/except pass` 两层嵌套；不缓存失败结果（OSError 后
  缓存空串那种）。
- **注释只写代码说不出的**：为什么这么做、踩过什么坑、语义约定；不复述代码。
- **删胜于修，修胜于加**：能用删掉坏逻辑解决的，不引入新机制；能复用现有
  limiter/锁/原子写惯例的，不发明新写法。
- **命名跟领域走**：`水位线/watermark`、`sent_windows`、`crisis_hit`——一个概念
  一个名字，全库统一。

## 六、测试要求

- 每个 bug 修复必须带一个回归断言（钉住触发条件），放对应测试文件。
- 测试不许：发真实网络请求（LLM/ASR 一律注入假实现或 `127.0.0.1:1`）、
  在 setUpClass 起后台线程写临时目录（这是 Errno 66 flake 的根源）、
  改全局状态不还原。
- 断言禁止恒真（字典字面量重复键这类）；测什么写什么，docstring 与断言一致。
- 评测三层纪律（错误发现 → 确定性护栏 → 回归评测集）见 **docs/EVALS.md**：
  先人工注释真实 traces 发现错误，只为"发现的错误"写 evaluator；新护栏
  pattern 先落回归断言再上线（与上条 bug 修复同源）。

## 七、前端单文件页（web/）

**通用纪律**（index.html 与 admin.html 共同遵守）：
- **单文件、零外部依赖**：不引 CDN 脚本/字体/图标（favicon 用内联 SVG data URL），
  不上打包器/npm。Why：页面由 FastAPI 直接吐静态文件，服务器 1.6GB，构建链是纯负债。
- **拼 HTML 必过 `esc()`**：任何后端数据进 innerHTML/属性前转义 `&<>"'`；
  markdown 渲染走 md()——先整体转义再做有限转换，绝不引入原始 HTML；
  纯文本展示（密钥、报告原文）一律 textContent。
- 同一设计语言：CSS 变量（--bg/--panel/--acc-a/--danger…）两页同源复制，
  工具页取向更密更工具化，不另起炉灶。

**独立工具页**（admin.html 模式）——满足任一条就开新页，而不是塞进 index.html：
- 受众或权限不同（站长控制台 vs 用户聊天页）；
- 页面有自己的登录门与鉴权失败路径（401/403 统一登出、回登录门）；
- 与聊天主界面零状态共享（不读 index.html 的任何全局变量）。
规范：会话存 **sessionStorage** 不落 localStorage（关标签即失效——工具页
敏感度高于聊天页）；一次性密钥只在弹层 textContent 展示、关闭即清空；
tab 切换不重复拉全量数据；危险操作（删除账号）双重 confirm 且文案写清
各选项后果。

**浏览器端状态机**（VC 语音通话是范式）——凡"打开 → 循环 → 关闭"的浏览器功能：
- **防重入标志在 `await` 之前置位**：守卫放在 `getUserMedia` 之后才生效的话，
  resolve 前的二次点击会双开，泄漏第一份 stream/AudioContext；
- **异步回调回来先验身份与状态**：捕获构造时的实例再比对（`selfRecorder`）、
  `if (!VC.active) return`、`if (VC.state !== "speaking") return`——await
  间隙里用户可能已挂断/打断/重开；
- **复活守卫**：setTimeout/重试续命路径里再次判活（`if (VC.active && !VC.muted)`），
  不许无条件重启循环；
- **资源释放收敛到一个 close 函数**：timer → recorder → audio → AudioContext →
  track → objectURL 逐项清空，Esc/挂断/鉴权失败全走它，不写第二条释放路径；
- **没检出人声不外呼**：VAD 的 spoke 标志挡在付费 ASR 前——安静房间挂机
  否则变成每 30 秒一次的付费听写死循环。

**index.html 拆分触发线**：当前 ~3500 行仍单文件是有意的（零依赖换可维护性）。
触发任一条必须拆：① 总量 >~4000 行或 script 段 >~3000 行；② 要加下一个
"模式级"功能（自带状态机 + 全局快捷键，如视频通话）；③ 两个功能开始共享
>150 行状态代码。拆分方式：优先按 admin.html 模式开独立工具页，或拆成原生
`<script src>` 多文件——仍不引打包器。

## 八、提交流程

1. 全量测试通过（`backend/.venv` 下 `python -m pytest tests -q`）。注意必须用 pytest：tests/conftest.py 的 .env 基线剥离（防服务器跑测试连上生产库）只在 pytest 下生效，unittest discover 会绕开这层保护；
2. 提交按语义拆分，一次提交只讲一件事；
3. 涉及部署的改动同步 deploy/README.md（端口、限流 env、systemd）。
