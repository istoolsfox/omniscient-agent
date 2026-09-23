"""端口（Ports）——高层模块定义的接口，适配器层负责实现。

设计原则（依赖倒置）：
- multi_user / server / chat 等高层模块只 import 本文件，不 import 任何具体实现；
- adapters/ 下的实现反向依赖本文件；组装（选哪个实现）只发生在入口
  （adapters.factory.build_default_gateway / server 启动）。

把实现换成"进程内 OpenHarness / 子进程 CLI / 未来任何引擎"，高层一行不改。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from users import User


@runtime_checkable
class OhmoGateway(Protocol):
    """ohmo 回复网关：给一句合并后的用户输入，还一句回复。

    返回 (成功?, 文本)。失败时文本应是给用户看的中文说明（或空串），
    调用方（MultiUserChatService）据此决定缓存重发。
    """

    def generate_reply(self, prompt: str, *, cont: bool, user: User) -> tuple[bool, str]:
        ...


@runtime_checkable
class MemoryStore(Protocol):
    """用户长期记忆的统一读写口——路径与格式的唯一真相源。

    写入走 ohmo 工作区（<home>/.ohmo/memory），与聊天 runtime、
    evolution 提炼、proactive 记忆回调共用同一套文件；
    读取是纯文件操作（不需要 ohmo 可导入）。
    """

    def add(self, home: Path, title: str, content: str) -> bool:
        """新增一条记忆；返回是否真的新增（已存在同名主题返回 False）。

        ohmo 记忆组件不可用时抛 MemoryUnavailable，由调用方降级。
        """
        ...

    def exists(self, home: Path, title: str) -> bool: ...

    def list_markdowns(self, home: Path) -> list[Path]:
        """全部记忆文件路径（按文件名排序）。目录不存在返回空表。"""
        ...

    def read_texts(self, home: Path, *, max_chars: int = 1000, limit: int = 50) -> list[str]:
        """全部记忆的正文（每条截断 max_chars，最多 limit 条）。"""
        ...

    def list_entries(self, home: Path, *, max_chars: int = 500, limit: int = 200) -> list["MemoryEntry"]:
        """全部记忆（标题+正文+更新时间，最近更新在前），记忆透明面板用。"""
        ...

    def read_entry(self, home: Path, title: str) -> str | None:
        """读单条记忆正文；不存在返回 None。"""
        ...

    def delete(self, home: Path, title: str) -> bool:
        """删除单条记忆（用户行使"被遗忘权"）；不存在返回 False。

        title 必须是 list_entries 给出的标题；实现必须做路径containment校验。
        """
        ...


@dataclass(frozen=True)
class MemoryEntry:
    """一条用户长期记忆（文件名=标题，正文=内容）。"""

    title: str
    content: str
    updated_at: str  # ISO 时间戳


@runtime_checkable
class ReplySafetyFilter(Protocol):
    """回复安全过滤器：判断 ohmo 的回复是否疑似泄漏工具结果/敏感内容，
    以及是否含话题越界信号（如围栏代码块）。"""

    def is_leaky(self, text: str) -> bool: ...

    def is_off_topic(self, text: str) -> bool: ...


@dataclass(frozen=True)
class KnowledgeHit:
    """一条检索命中的知识段落（切自 backend/knowledge/ 语料）。"""

    domain: str      # 学科目录名，如 philosophy / tcm
    doc: str         # 文档相对路径，如 philosophy/references/death-and-finitude.md
    heading: str     # 标题路径面包屑，如 "三、哀伤陪伴 > 双程模型"
    score: float     # 相似度得分（provider 内部刻度）
    text: str        # 段落正文


@runtime_checkable
class KnowledgeRetriever(Protocol):
    """知识检索口：给一句用户消息，还给最相关的知识段落。

    失败语义：实现应当自兜底（索引缺失自动重建 / 语义失败降级词法），
    但任何残余异常由调用方（services.knowledge_context）吞掉——
    知识层永远不允许拖垮聊天主链路。
    """

    def search(self, query: str, top_k: "int | None" = None,
               domain_weights: "Mapping[str, float] | None" = None) -> list[KnowledgeHit]:
        """domain_weights：学科 → 相对权重（0~1），乘进得分参与排序；
        None = 不加权。top_k=None 表示由实现取环境配置缺省；显式传参即生效
        （实现不得用环境变量覆盖调用方显式指定的值）。"""
        ...


class MemoryUnavailable(RuntimeError):
    """记忆后端不可用（ohmo 组件缺失等），调用方应降级（如 PG pending_facts）。"""
