# DESIGN.md — ohmo Web 聊天界面设计系统

> 由已构建的 `backend/web/index.html` 提炼，记录事实而非意图。

## 世界（World）

**一句话**：ohmo 的"存在房间"——深空中性底色上的玻璃对话流，蓝紫渐变是它生命的颜色。

- 气质基准：LobeChat 一族（用户钦定），精致暗色玻璃 + 克制渐变 + 细腻动效。
- 拒绝的默认：通用聊天后台三栏布局、仪表盘感、纯工具化呈现。

## 色彩（Color Strategy: Committed）

| 角色 | 暗色（默认） | 亮色 |
|---|---|---|
| 底色 | `#0d0f13` + 双 radial 紫蓝氛围光 | `#f2f4f8` + 同构氛围光 |
| 面板（玻璃） | `rgba(21,25,32,.74)` + blur 18-22px + 1px `rgba(255,255,255,.075)` 描边 | `rgba(255,255,255,.8)` 同构 |
| 正文/次级/弱化 | `#e9edf4` / `#9aa6b5` / `#6b7684` | `#1a212b` / `#55606e` / `#8a94a2` |
| 强调渐变 | `#2e7cf6 → #8b5cf6`（135deg） | 同 |
| 语义 | 在线 `#43c78d` · 错误 `#f47174` | 同 |

渐变承担：头像环、用户气泡、发送按钮、空状态光晕。光晕阴影（`rgba(104,98,250,…)`）是
LobeChat 特征的刻意保留（检测器 warning 已知并接受）。

## 字体（Type）

系统栈：`system-ui, -apple-system, "PingFang SC", "HarmonyOS Sans SC", "Microsoft YaHei"`。
字阶五级：**12（meta：时间/标签/hint）/ 13（次级：状态/chip/重试）/ 15（正文）/ 19（移动标题）/ 21（标题）**。
正文行高 1.68；气泡内 `pre-wrap` + 迷你 markdown（先转义，仅 **加粗**、`code`、`- `→`•`）。

## 组件语法（Components）

- **气泡**：AI 左·玻璃面板·左下角 6px 收角；用户右·渐变·右下角收角。max-width `min(78%,560px)`，
  移动端 AI 气泡 `calc(100% - 38px)`（扣除头像）。
- **在场光环**（签名系统）：头像外圈 `::after` 呼吸环——待机 3.6s 缓息、思考 1.6s 蓝紫脉冲、
  倾听 4.6s 绿色缓息。状态可被"看见"而非仅文字。
- **倾听状态条**：绿色胶囊 `正在倾听 · 已缓存 N 条` + 呼吸点。
- **主动性消息**：气泡顶部 `✦ 他主动想到了你` 渐变标签 + fadeGlow 入场。
- **打字指示**：三点波 + 8s 后出现耗时安抚文案（"已经想了 23s"/"已经想了 1 分 20 秒，别急"）。
- **错误气泡**：红调玻璃 + 内嵌"重试"按钮（保留原文重发）。
- **空状态**：conic-gradient 光晕头像 + 一句人话自我介绍 + 3 个真实可发送的开场 chip。
- 图标：内联 SVG 手绘（发送/日月/重试/星芒），1.6-1.7px 描边，无 emoji 图标。

## 动效（Motion）

统一入场 `rise`：translateY(9px)+opacity，380ms `cubic-bezier(.16,1,.3,1)`。
一个签名时刻：在场光环系统（见上）。`prefers-reduced-motion` 全局降级。

## 布局（Layout）

居中单列 `max-width: 760px`；header 悬浮身份卡 + 主题切换；composer 玻璃胶囊
（22px 圆角、focus 渐变描边）+ 底部 hint；`100dvh` + `safe-area-inset` + 
`interactive-widget=resizes-content` 适配移动键盘。断点 640px：收紧边距、隐藏 hint、
气泡宽度重算。主题：跟随系统 + 手动切换（localStorage `omni_theme`）。

## 已知取舍

- 检测器 2 条 warning（字阶密度/光晕阴影）为 LobeChat 气质的刻意保留。
- 迷你 markdown 刻不做标题/表格/图片——对话场景收益低、XSS 面大。
- 历史消息时间分隔线依赖 10 分钟间隔启发式。
