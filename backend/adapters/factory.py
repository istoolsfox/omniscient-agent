"""适配器组装点（Composition Root）——全项目唯一"选具体实现"的地方。

高层模块只在这里拿到接口实例：
    from adapters.factory import build_default_gateway, get_memory_store

换实现 = 改这一个文件，高层零改动（开闭原则的落点）。
"""

from __future__ import annotations

from functools import lru_cache

from adapters.memory_store import OhmoWorkspaceMemoryStore
from adapters.ohmo_gateway import (
    ChainedOhmoGateway,
    HardenedOhmoGateway,
    InprocOhmoGateway,
    SubprocessOhmoGateway,
    ohmo_available,
)
from core.ports import KnowledgeRetriever, MemoryStore, OhmoGateway

__all__ = [
    "build_default_gateway",
    "get_memory_store",
    "get_knowledge_retriever",
    "ohmo_available",
    "HardenedOhmoGateway",
    "ChainedOhmoGateway",
    "InprocOhmoGateway",
    "SubprocessOhmoGateway",
    "OhmoWorkspaceMemoryStore",
]


@lru_cache(maxsize=1)
def build_default_gateway() -> OhmoGateway:
    """默认回复网关：安全护栏包住"主备链"（inproc 优先，失败回退 subprocess）。

    护栏放在链外层：无论走哪条传输路径，防注入与输出校验都生效。
    """
    return HardenedOhmoGateway(
        ChainedOhmoGateway(
            primary=InprocOhmoGateway(),
            fallback=SubprocessOhmoGateway(),
        )
    )


@lru_cache(maxsize=1)
def get_memory_store() -> MemoryStore:
    """默认记忆存取（.ohmo/memory 唯一真相源）。"""
    return OhmoWorkspaceMemoryStore()


@lru_cache(maxsize=1)
def get_knowledge_retriever() -> KnowledgeRetriever | None:
    """默认知识检索器（本地索引 + 词法/语义 provider 自动选择）。

    KNOWLEDGE_RETRIEVAL=0 或语料缺失时返回 None（功能整体关闭，聊天不受影响）。
    """
    from adapters.knowledge_retriever import LocalKnowledgeRetriever

    return LocalKnowledgeRetriever.open()
