"""多学科知识库 skills 安装脚本。

把 backend/knowledge/<学科>/ 下的 ohmo skills 安装到 OpenHarness 的用户级技能目录，
对话时由模型按需调用（渐进披露）。

目标路径（OpenHarness loader 实际扫描的位置，OPENHARNESS_CONFIG_DIR/skills）：
- 默认：本机主用户 —— $OHMO_RUN_DIR/skills（缺省 ~/.openharness/skills）
- --user <id>：沙箱用户 —— users/<id>/.openharness/skills（与 user_env 注入的
  OPENHARNESS_CONFIG_DIR 一致）
- --all-users：全部已注册沙箱用户

用法：
    python backend/scripts/install_knowledge.py                # 本机主用户
    python backend/scripts/install_knowledge.py --user alice   # 指定沙箱用户
    python backend/scripts/install_knowledge.py --all-users    # 全部沙箱用户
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多学科知识库 skills 安装")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--user", action="append", default=[], help="沙箱用户 ID（可重复）")
    group.add_argument("--all-users", action="store_true", help="安装到全部已注册沙箱用户")
    args = parser.parse_args(argv)

    installed_any = False

    if not args.user and not args.all_users:
        print(f"[1/1] 本机主用户（{run_cwd() / 'skills'}）")
        n = install_to(run_cwd() / "skills", "主用户")
        installed_any = n > 0
    else:
        step = 1
        if args.all_users:
            users = list_users()
            if not users:
                print("没有已注册的沙箱用户")
            for user in users:
                print(f"[{step}] 用户 {user.user_id}（{user.home / '.openharness' / 'skills'}）")
                n = install_to(user.home / ".openharness" / "skills", user.user_id)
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
                n = install_to(home / ".openharness" / "skills", uid)
                installed_any = installed_any or n > 0
                step += 1

    print()
    print("完成。skill 在对话中的生效方式：system prompt 只列名称+描述，")
    print("聊到相关话题时模型自动调用 skill(name=...) 加载全文（渐进披露）。")
    return 0 if installed_any else 1


if __name__ == "__main__":
    sys.exit(main())
