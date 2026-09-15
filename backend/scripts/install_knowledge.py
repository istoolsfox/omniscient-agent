"""多学科知识库安装/退役脚本。

知识交付方式已从 ohmo skills（渐进加载）切换为「常驻手册 + 本地检索注入」
（见 docs/KNOWLEDGE_RAG.md；skill 路线退役原因：inproc 主路径 enable_tools=False
使 skill 工具不可调、实测选择漏调 41%+调偏 26%、整文件注入噪音大）。

缺省行为 = **退役**：把已装到 OpenHarness 用户级技能目录的知识 skill 副本删除，
不再复制任何东西——知识改由 backend/services/knowledge_context.py 每轮注入。
`--with-skills` 可恢复旧行为（把 backend/knowledge/<学科>/ 复制为 skills，
供 subprocess 备路径或纯 skill 模式使用）。

目标路径（OpenHarness loader 实际扫描的位置，OPENHARNESS_CONFIG_DIR/skills）：
- 默认：本机主用户 —— $OHMO_RUN_DIR/skills（缺省 ~/.openharness/skills）
- --user <id>：沙箱用户 —— users/<id>/.openharness/skills
- --all-users：全部已注册沙箱用户

用法：
    python backend/scripts/install_knowledge.py                 # 退役（清理已装知识 skill）
    python backend/scripts/install_knowledge.py --all-users     # 全部沙箱用户退役
    python backend/scripts/install_knowledge.py --with-skills   # 旧行为：安装为 skills
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import run_cwd  # noqa: E402
from users import get_user, list_users  # noqa: E402

KNOWLEDGE_SRC = Path(_BACKEND_DIR) / "knowledge"


def knowledge_skill_names() -> list[str]:
    """知识学科目录名（含合法 SKILL.md 的子目录）。"""
    names = []
    for skill_dir in sorted(p for p in KNOWLEDGE_SRC.iterdir() if p.is_dir()):
        if (skill_dir / "SKILL.md").is_file():
            names.append(skill_dir.name)
    return names


def _validate_skill(skill_dir: Path) -> tuple[str, str] | None:
    """校验 SKILL.md frontmatter（name/description），返回 (name, description)。"""
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return None
    name = ""
    description = ""
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if key == "name":
                name = value
            elif key == "description" and value:
                description = value
    if name and name != skill_dir.name:
        print(f"    [警告] {skill_dir.name}/SKILL.md 的 name={name!r} 与目录名不一致")
    if not description:
        print(f"    [错误] {skill_dir.name}/SKILL.md 缺少 description（模型靠它决定何时调用）")
        return None
    return name or skill_dir.name, description


def install_to(target_skills_dir: Path, label: str) -> int:
    """把 knowledge 下所有 skill 目录复制到目标 skills 目录。返回安装数。"""
    if not KNOWLEDGE_SRC.is_dir():
        print(f"[错误] 找不到知识库源目录 {KNOWLEDGE_SRC}")
        return -1

    count = 0
    for skill_dir in sorted(p for p in KNOWLEDGE_SRC.iterdir() if p.is_dir()):
        meta = _validate_skill(skill_dir)
        if meta is None:
            continue
        dest = target_skills_dir / skill_dir.name
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(skill_dir, dest)
        count += 1
        print(f"  + {meta[0]:<14} -> {dest}")
    if count:
        print(f"    [{label}] 共安装 {count} 个 skill")
    return count


def retire_to(target_skills_dir: Path, label: str) -> int:
    """删除目标 skills 目录里的知识 skill 副本（知识改走检索注入）。返回清理数。"""
    count = 0
    for name in knowledge_skill_names():
        dest = target_skills_dir / name
        if dest.is_dir():
            shutil.rmtree(dest)
            count += 1
            print(f"  - {name:<14} (已退役 -> {dest})")
    print(f"    [{label}] 共清理 {count} 个知识 skill（知识改由检索注入，见 docs/KNOWLEDGE_RAG.md）")
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多学科知识库 skills 安装/退役")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--user", action="append", default=[], help="沙箱用户 ID（可重复）")
    group.add_argument("--all-users", action="store_true", help="操作全部已注册沙箱用户")
    parser.add_argument(
        "--with-skills", action="store_true",
        help="旧行为：把知识学科安装为 skills（缺省为退役清理）",
    )
    args = parser.parse_args(argv)

    action = install_to if args.with_skills else retire_to
    installed_any = False

    if not args.user and not args.all_users:
        print(f"[1/1] 本机主用户（{run_cwd() / 'skills'}）")
        n = action(run_cwd() / "skills", "主用户")
        installed_any = n > 0
    else:
        step = 1
        if args.all_users:
            users = list_users()
            if not users:
                print("没有已注册的沙箱用户")
            for user in users:
                print(f"[{step}] 用户 {user.user_id}（{user.home / '.openharness' / 'skills'}）")
                n = action(user.home / ".openharness" / "skills", user.user_id)
                installed_any = installed_any or n > 0
                step += 1
        else:
            for uid in args.user:
                try:
                    user = get_user(uid)
                    home = user.home
                except (KeyError, FileNotFoundError, ValueError):
                    print(f"[{step}] 用户 {uid}：未找到沙箱，跳过（先跑 setup_user.py --user {uid}）")
                    step += 1
                    continue
                print(f"[{step}] 用户 {uid}（{home / '.openharness' / 'skills'}）")
                n = action(home / ".openharness" / "skills", uid)
                installed_any = installed_any or n > 0
                step += 1

    print()
    if args.with_skills:
        print("完成。skill 在对话中的生效方式：system prompt 只列名称+描述，")
        print("聊到相关话题时模型自动调用 skill(name=...) 加载全文（渐进披露）。")
        print("注意：inproc 主路径 enable_tools=False，skill 工具不可调——")
        print("仅 subprocess 备路径可用。生产推荐缺省（检索注入）模式。")
    else:
        print("完成。知识现经由「MANUAL 常驻 + 本地检索」每轮注入对话，")
        print("详见 docs/KNOWLEDGE_RAG.md；评测：python backend/scripts/eval_knowledge.py")
    return 0 if installed_any else 0  # 退役无副本可清也算成功


if __name__ == "__main__":
    sys.exit(main())
