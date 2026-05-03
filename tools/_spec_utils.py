"""共享:spec 文件的发现与挑选。

挑选优先级:
  1. 环境变量 SPEC_FILES(逗号分隔的相对路径)显式指定。
  2. 在候选根目录(specs/、docs/specs/、docs/design/specs/)下递归收集所有 *.md,
     然后按改动文件名做启发式匹配,选 top-N。
  3. 都失败时返回空列表(调用方需感知"无 spec 上下文"这一事实)。
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SPEC_ROOTS = (
    Path("specs"),
    Path("docs/specs"),
    Path("docs/design/specs"),
)

LESSON_NAME_PATTERN = re.compile(r"(postmortem|gap|lesson|retro|review)", re.IGNORECASE)


def _discover_all_specs() -> list[Path]:
    """汇总所有候选目录下的 *.md(去重并排序)。"""
    files: list[Path] = []
    seen: set[Path] = set()
    for root in SPEC_ROOTS:
        if not root.exists():
            continue
        for md in root.rglob("*.md"):
            resolved = md.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(md)
    return sorted(files, key=lambda p: str(p))


def _changed_files(base_branch: str) -> list[str]:
    head_ref = os.environ.get("HEAD_REF", "HEAD")
    try:
        out = subprocess.check_output(
            ["git", "diff", "--name-only", f"{base_branch}...{head_ref}"],
            text=True,
        )
    except subprocess.CalledProcessError:
        return []
    return [line for line in out.splitlines() if line.strip()]


def _score(spec: Path, changed: list[str]) -> int:
    """spec 与改动文件的相关性打分。

    规则:
      - spec 文件 stem(去后缀的 basename)出现在改动文件路径中:+2
      - 改动文件 stem 出现在 spec stem 中:+1
      - 长度 < 3 的 stem 不参与匹配,避免 "io" "h" 这类无意义命中
    """
    spec_stem = spec.stem.lower()
    if len(spec_stem) < 3:
        return 0
    score = 0
    for f in changed:
        f_lower = f.lower()
        if spec_stem in f_lower:
            score += 2
            continue
        changed_stem = Path(f).stem.lower()
        if len(changed_stem) >= 3 and changed_stem in spec_stem:
            score += 1
    return score


def select_specs(base_branch: str, top_n: int = 3) -> tuple[list[Path], str]:
    """返回 (挑选出的 spec 路径列表, 选择策略说明)。"""
    env_value = os.environ.get("SPEC_FILES", "").strip()
    if env_value:
        paths: list[Path] = []
        missing: list[str] = []
        for raw in env_value.split(","):
            raw = raw.strip()
            if not raw:
                continue
            p = Path(raw)
            if not p.exists():
                missing.append(str(p))
                continue
            paths.append(p)
        reason = f"按 SPEC_FILES 显式指定({len(paths)} 个文件)"
        if missing:
            reason += f";以下路径不存在已忽略:{', '.join(missing)}"
        return paths, reason

    all_specs = _discover_all_specs()
    if not all_specs:
        roots = "、".join(str(r) for r in SPEC_ROOTS)
        return [], f"未找到任何 spec 目录(已尝试 {roots})"

    changed = _changed_files(base_branch)
    if not changed:
        return [], "无 diff,跳过 spec 选择"

    scored = [(s, _score(s, changed)) for s in all_specs]
    scored.sort(key=lambda x: (-x[1], str(x[0])))
    matched = [s for s, sc in scored if sc > 0][:top_n]
    if matched:
        return matched, (
            f"按改动文件名启发式匹配,从 {len(all_specs)} 个候选 spec 中选出 "
            f"{len(matched)} 个最相关"
        )
    return [], (
        f"在 {len(all_specs)} 个候选 spec 中无一与改动文件名匹配,跳过 spec 上下文"
    )


def discover_lesson_docs() -> list[Path]:
    """自动发现"经验文档"——文件名含 postmortem/gap/lesson/retro/review。

    用途:作为评审的"团队失败模式"上下文,让 AI 用同样的语言识别同类问题。
    与 select_specs() 结果可能重叠,调用方需要去重。
    """
    docs: list[Path] = []
    seen: set[Path] = set()
    for root in SPEC_ROOTS:
        if not root.exists():
            continue
        for md in root.rglob("*.md"):
            if not LESSON_NAME_PATTERN.search(md.name):
                continue
            resolved = md.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            docs.append(md)
    return sorted(docs, key=lambda p: str(p))


def render_spec_text(specs: list[Path], per_file_limit: int | None = None) -> str:
    """读取并拼接 spec 内容,可选每篇截断。"""
    parts = []
    for p in specs:
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as exc:
            parts.append(f"### {p}\n(读取失败:{exc})")
            continue
        if per_file_limit is not None:
            text = text[:per_file_limit]
        parts.append(f"### {p}\n{text}")
    return "\n\n".join(parts)
