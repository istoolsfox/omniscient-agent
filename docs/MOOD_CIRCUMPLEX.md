# 情绪双维度与 Russell 环状模型（mood.py 校准依据）

## 来源

awesome-public-datasets 清单中 Psychology+Cognition 分类的 **IAPS**（International
Affective Picture System，国际情绪图片系统）采用 **valence × arousal** 双维坐标系标注
情绪刺激——这是情绪研究四十年的事实标准（Russell 1980, Circumplex Model of Affect）。

ohmo 的 `mood.py` 天然就是这套坐标系：

| mood.py | 学术名 | 范围 | 说明 |
|---|---|---|---|
| `valence` | Valence（愉悦度） | -1 ~ +1 | 负=低落，正=愉悦 |
| `energy` | Arousal（唤醒度/能量） | 0 ~ 1 | 低=疲惫平静，高=兴奋激动 |

## 为什么 describe() 按象限命名而不是两维独立拼接

独立阈值拼接会产生对角矛盾的表述：`valence=-0.5, energy=0.9` 会输出
"情绪比较低落、精力充沛"——但在环状模型里这个组合有专门的名字：**烦躁/激动不安**
（高唤醒+负效价）。真人一听就懂，LLM 拿到也更不会说岔语气。

象限 → 复合情绪词对照：

```
              energy 高
        兴奋雀跃 │ 烦躁不安
  心情好 ───────┼─────── 心情差
        平静惬意 │ 疲惫低落
              energy 低
```

当前 `describe()` 的十二格映射即按此设计；测试锁定三档锚点：
`(0.6,0.8)→挺好`、`(-0.5,0.3)→低落`、`(0.0,0.5)→平静`。

## 后续数据校准路径

IAPS 官方图片库需学术授权申请，但**方法可平移**：

1. 若未来收集到用户聊天情绪标注（如 LLM 更新时的 valence/energy 输出日志），
   可按象限统计分布，检验 LLM 自评是否挤在某几格（常见问题：负效价欠采样）；
2. Sentiment140（160 万条带情绪标签推文）可离线训练一个轻量情感分类器，
   对用户消息先做 valence 粗判，再让 LLM 只估 energy——降低单次更新自由度，
   提升稳定性；
3. 阈值调整只需改 `describe()` 的分支常量（0.1 / 0.3 / 0.35 / 0.65），
   不动存储格式。

## 参考

- Russell, J. A. (1980). A circumplex model of affect. JPSP, 39(6), 1161-1178.
- IAPS: https://csea.phhp.ufl.edu/media/iapsmessage.html
- Sentiment140: http://help.sentiment140.com/for-students/
