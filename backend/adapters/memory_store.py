"""用户长期记忆的统一实现（core.ports.MemoryStore）。

修掉的 P0 问题：旧版沉淀管线 `remember_facts` 走 OpenHarness 的
`get_project_memory_dir(cwd)`（数据目录 + cwd 哈希桶），而聊天 runtime、
evolution 提炼、proactive 记忆回调用的都是 ohmo 工作区 `<home>/.ohmo/memory`
——沉淀出的"稳定事实"落在一个聊天上下文永远读不到的地方。

现在写入/读取统一收口到本类：
- 写：ohmo 的 `add_memory_entry(workspace=<home>/.ohmo)`（与 evolution 同一函数，
  天然签名去重）；ohmo 不可导入时抛 MemoryUnavailable，由调用方降级；
- 读：纯文件操作（glob `.ohmo/memory/*.md`），不需要 ohmo 可导入。

组装见 factory.get_memory_store()。
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from config import ensure_openharness_importable, ohmo_bin, openharness_src
from core.ports import MemoryEntry, MemoryUnavailable

if TYPE_CHECKING:
    pass

MEMORY_SUBDIR = Path(".ohmo") / "memory"


class OhmoWorkspaceMemoryStore:
    """<home>/.ohmo/memory 为唯一真相源的记忆存取。"""

    # ---------- 读（纯文件，零依赖） ----------

    @staticmethod
    def _dir(home: Path) -> Path:
        return Path(home) / MEMORY_SUBDIR

    def list_markdowns(self, home: Path) -> list[Path]:
        d = self._dir(home)
        if not d.is_dir():
            return []
        try:
            return sorted(d.glob("*.md"))
        except OSError:
            return []

    def read_texts(self, home: Path, *, max_chars: int = 1000, limit: int = 50) -> list[str]:
        out: list[str] = []
        for p in self.list_markdowns(home)[:limit]:
            try:
                text = p.read_text(encoding="utf-8")[:max_chars].strip()
            except OSError:
                continue
            if text:
                out.append(text)
        return out

    def exists(self, home: Path, title: str) -> bool:
        stem = _title_stem(title)
        return any(p.stem == stem for p in self.list_markdowns(home))

    # ---------- 记忆透明面板（列/读/删，纯文件操作） ----------

    def list_entries(self, home: Path, *, max_chars: int = 500, limit: int = 200) -> list[MemoryEntry]:
        """全部记忆，最近更新的在前。单条读取失败跳过，不拖垮整个列表。"""
        out: list[MemoryEntry] = []
        for p in self.list_markdowns(home):
            try:
                stat = p.stat()
                text = p.read_text(encoding="utf-8")[:max_chars].strip()
            except OSError:
                continue
            if not text:
                continue
            out.append(MemoryEntry(
                title=p.stem,
                content=text,
                updated_at=datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
            ))
        out.sort(key=lambda e: e.updated_at, reverse=True)
        return out[:limit]

    def read_entry(self, home: Path, title: str) -> str | None:
        path = self._resolve_entry(home, title)
        if path is None:
            return None
        try:
            return path.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def delete(self, home: Path, title: str) -> bool:
        path = self._resolve_entry(home, title)
        if path is None:
            return False
        try:
            os.remove(path)
        except OSError:
            return False
        return True

    def _resolve_entry(self, home: Path, title: str) -> Path | None:
        """标题 → 记忆文件路径；containment 校验防路径穿越，越界一律 None。

        只允许单段纯文件名（不含分隔符），且解析后必须仍落在 memory 目录内——
        这样任何构造的标题（../../etc 等）都只能指向目录内不存在的文件。
        """
        mem_dir = self._dir(home)
        name = str(title or "").strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            return None
        stem = name[:-3] if name.endswith(".md") else name
        path = (mem_dir / f"{stem}.md").resolve()
        try:
            if path.parent != mem_dir.resolve():
                return None
        except OSError:
            return None
        return path if path.is_file() else None


    # ---------- 写（需 ohmo 记忆组件） ----------

    def add(self, home: Path, title: str, content: str) -> bool:
        """新增记忆，返回是否真的新增（同主题已存在 → False）。

        抛 MemoryUnavailable = ohmo 组件不可用，调用方自行降级。
        可用性检查先行——缺依赖时绝不静默吞掉，调用方才能正确降级。
        """
        home = Path(home)
        add_entry = _load_ohmo_add_entry()
        if self.exists(home, title):
            return False
        try:
            path = add_entry(
                workspace=str(home / ".ohmo"),
                title=title,
                content=content,
            )
        except ValueError:
            return False  # ohmo 侧签名/重复校验拒绝 → 视为已存在
        return path is not None


def _title_stem(title: str) -> str:
    """与 ohmo add_memory_entry 的文件命名对齐：标题 → 文件 stem。

    ohmo 侧以标题做文件名（非法字符替换/截断），这里做同规则近似：
    保守起见同时用原始标题与清洗后标题比对。
    """
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", title)[:64]
    return cleaned.strip("_") or title[:64]


def _load_ohmo_add_entry() -> Any:
    """导入 ohmo.memory.add_memory_entry（注入 OpenHarness 源码路径）。

    不可用时抛 MemoryUnavailable（注意 config.ensure_openharness_importable
    本身缺依赖不抛错，这里必须显式验证 import 结果）。
    """
    ensure_openharness_importable()
    try:
        import openharness  # noqa: F401
    except ImportError as exc:
        raise MemoryUnavailable(f"openharness 不可导入: {exc}") from exc
    # ohmo 包在 OpenHarness 仓库根（源码目录布局），补进 sys.path
    try:
        import ohmo.memory  # noqa: F401
    except ImportError:
        src = openharness_src()
        root = Path(src).parent if src else None
        if root is None:
            bin_path = Path(ohmo_bin())
            try:
                for parent in bin_path.resolve().parents:
                    if (parent / "ohmo").is_dir():
                        root = parent
                        break
            except OSError:
                root = None
        if root and str(root) not in sys.path:
            sys.path.insert(0, str(root))
    try:
        from ohmo.memory import add_memory_entry

        return add_memory_entry
    except ImportError as exc:
        raise MemoryUnavailable(f"ohmo.memory 不可导入: {exc}") from exc
