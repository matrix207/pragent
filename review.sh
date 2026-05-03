#!/bin/bash
# Spec 装配契约评审入口(Layer 3 + Layer 4)
#
# 本地模式(评审当前工作分支):
#   cd ~/code/your-project
#   ~/code/pragent/review.sh
#
# PR 模式(评审已提交的 PR/MR):
#   cd ~/code/your-project
#   ~/code/pragent/review.sh https://github.com/team/proj/pull/42
#   ~/code/pragent/review.sh https://gitcode.com/team/proj/merge_requests/13
#
# 产物落到 $PRAGENT_HOME/runs/<project>/<sha>-<timestamp>/,不污染目标项目。

set -e

PRAGENT_HOME="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(pwd)"
PROJECT_NAME="$(basename "$PROJECT_ROOT")"

if [[ ! -d ".git" ]]; then
  echo "❌ 当前目录不是 git 仓库:$PROJECT_ROOT" >&2
  exit 1
fi

if [[ -z "${REVIEW_API_KEY:-}" ]]; then
  echo "❌ 环境变量 REVIEW_API_KEY 未设置" >&2
  exit 1
fi

BASE_BRANCH="${BASE_BRANCH:-origin/main}"

# ---- 模式判定:PR URL / 单 commit / 范围 / 本地 HEAD ----
PR_URL=""
HEAD_REF="HEAD"
HEAD_SHA="$(git rev-parse --short HEAD)"
PR_NUMBER=""
MODE_LABEL=""   # "pr" | "commit" | "range"(本地 HEAD 模式留空)

if [[ -n "${1:-}" ]]; then
  ARG="$1"
  if [[ "$ARG" == "--full" || "$ARG" == "--full-project" ]]; then
    # ---- 全项目模式 ----
    # 用 git "空树"(SHA1: 4b825dc...)作为 base,等价于 "整个仓库都是新增内容",
    # 让现有 diff-based 的预分析逻辑零修改地扫整个代码库。
    EMPTY_TREE=$(git mktree </dev/null 2>/dev/null) || EMPTY_TREE="4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    BASE_BRANCH="$EMPTY_TREE"
    HEAD_REF="HEAD"
    HEAD_SHA="$(git rev-parse --short HEAD)"
    MODE_LABEL="full"
    export REVIEW_FULL_PROJECT=1
    echo "▶ 全项目模式(diff = empty-tree...$HEAD_SHA)"
    echo "   注:跳过 Layer 3(语义评审在全代码库上不实用),只跑 Layer 4 装配契约扫描"
  elif [[ "$ARG" =~ ^https?:// ]]; then
    # ---- PR 模式 ----
    PR_URL="$ARG"
    MODE_LABEL="pr"
    echo "▶ PR 模式:$PR_URL"
    PR_INFO_OUT=$(python3 "$PRAGENT_HOME/tools/_pr_utils.py" "$PR_URL")
    # _pr_utils.py 把信息写到 stdout(KEY=VALUE),诊断写 stderr
    while IFS= read -r line; do
      case "$line" in
        HEAD_REF=*|HEAD_SHA=*|PR_NUMBER=*|PR_OWNER=*|PR_REPO=*|PR_HOST=*)
          export "${line?}"
          ;;
      esac
    done <<< "$PR_INFO_OUT"
    HEAD_SHA="$(git rev-parse --short "$HEAD_REF")"
    echo "   解析后:$PR_OWNER/$PR_REPO#$PR_NUMBER  HEAD=$HEAD_SHA"
  elif [[ "$ARG" == *...* ]]; then
    # ---- 范围模式(三点) ----
    BASE_INPUT="${ARG%%...*}"
    HEAD_INPUT="${ARG##*...}"
    BASE_BRANCH="$(git rev-parse --verify "$BASE_INPUT" 2>/dev/null)" \
      || { echo "❌ 无法解析 base ref:$BASE_INPUT" >&2; exit 1; }
    HEAD_REF="$(git rev-parse --verify "$HEAD_INPUT" 2>/dev/null)" \
      || { echo "❌ 无法解析 head ref:$HEAD_INPUT" >&2; exit 1; }
    HEAD_SHA="$(git rev-parse --short "$HEAD_REF")"
    MODE_LABEL="range"
    echo "▶ 范围模式:$(git rev-parse --short "$BASE_BRANCH")...$HEAD_SHA"
  elif [[ "$ARG" == *..* ]]; then
    # ---- 范围模式(两点) ----
    BASE_INPUT="${ARG%%..*}"
    HEAD_INPUT="${ARG##*..}"
    BASE_BRANCH="$(git rev-parse --verify "$BASE_INPUT" 2>/dev/null)" \
      || { echo "❌ 无法解析 base ref:$BASE_INPUT" >&2; exit 1; }
    HEAD_REF="$(git rev-parse --verify "$HEAD_INPUT" 2>/dev/null)" \
      || { echo "❌ 无法解析 head ref:$HEAD_INPUT" >&2; exit 1; }
    HEAD_SHA="$(git rev-parse --short "$HEAD_REF")"
    MODE_LABEL="range"
    echo "▶ 范围模式:$(git rev-parse --short "$BASE_BRANCH")..$HEAD_SHA"
  else
    # ---- 单 commit 模式:vs 父节点 ----
    HEAD_REF="$(git rev-parse --verify "$ARG" 2>/dev/null)" \
      || { echo "❌ 无法解析 commit-ish:$ARG" >&2; exit 1; }
    BASE_BRANCH="$(git rev-parse --verify "$ARG^" 2>/dev/null)" \
      || { echo "❌ 无法解析 commit 的父节点(可能是根 commit):$ARG^" >&2; exit 1; }
    HEAD_SHA="$(git rev-parse --short "$HEAD_REF")"
    MODE_LABEL="commit"
    echo "▶ 单 commit 模式:$HEAD_SHA(vs 父节点 $(git rev-parse --short "$BASE_BRANCH"))"
  fi
fi

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
case "$MODE_LABEL" in
  pr)
    RUN_DIR="$PRAGENT_HOME/runs/$PROJECT_NAME/pr-$PR_NUMBER-$HEAD_SHA-$TIMESTAMP"
    ;;
  commit|range|full)
    RUN_DIR="$PRAGENT_HOME/runs/$PROJECT_NAME/$MODE_LABEL-$HEAD_SHA-$TIMESTAMP"
    ;;
  *)
    RUN_DIR="$PRAGENT_HOME/runs/$PROJECT_NAME/$HEAD_SHA-$TIMESTAMP"
    ;;
esac
mkdir -p "$RUN_DIR"

export BASE_BRANCH
export HEAD_REF
export REVIEW_OUTPUT_DIR="$RUN_DIR"

echo "════════════════════════════════"
echo " 🛡️  装配契约评审"
echo "════════════════════════════════"
echo " 项目:       $PROJECT_NAME"
echo " 模式:       ${MODE_LABEL:-local}"
echo " base:       $BASE_BRANCH"
echo " HEAD ref:   $HEAD_REF"
echo " HEAD sha:   $HEAD_SHA"
[[ -n "$PR_URL" ]]               && echo " PR URL:     $PR_URL"
[[ -n "${SPEC_FILES:-}" ]]       && echo " SPEC_FILES: $SPEC_FILES"
echo " 输出目录:    $RUN_DIR"

if [[ "$MODE_LABEL" != "full" ]]; then
  echo ""
  echo "── Layer 3: AI 语义评审(DeepSeek)──"
  python3 "$PRAGENT_HOME/tools/ai-review.py"
fi

echo ""
echo "── Layer 4: 装配契约一致性 ──"
python3 "$PRAGENT_HOME/tools/spec-compliance.py"

# ---- 组装 PR 描述 ----
cd "$RUN_DIR"

SPEC_LINE="(未生成 spec-check.json)"
if [[ -f "spec-check.json" ]]; then
  if command -v jq >/dev/null 2>&1; then
    SPEC_LINE=$(jq -r '
      if .skipped then "⏭️ 跳过(无 spec 可用)"
      elif .aligned then "✅ 与 spec 对齐,未发现装配缺口"
      else
        "❌ 存在装配缺口或 spec 偏差,详见 spec-check.json"
      end' spec-check.json)
  fi
fi

if [[ "$MODE_LABEL" == "full" ]]; then
  REVIEW_BODY="(全项目模式跳过 Layer 3 语义评审)"
else
  REVIEW_BODY="(无 review-report.md)"
  [[ -f "review-report.md" ]] && REVIEW_BODY=$(cat review-report.md)
fi

# 全项目模式没有"PR commit 列表",改成扫描范围说明
if [[ "$MODE_LABEL" == "full" ]]; then
  CHANGE_NOTE="全项目扫描,涵盖 HEAD 处所有 tracked 源文件"
else
  CHANGE_NOTE=$(cd "$PROJECT_ROOT" && git log "$BASE_BRANCH..$HEAD_REF" --pretty=format:"- %s" 2>/dev/null || echo "(无法获取 commit 列表)")
fi

case "$MODE_LABEL" in
  pr)     HEADER_LINE="*评审 PR: $PR_URL  HEAD: \`$HEAD_SHA\`,base: \`$BASE_BRANCH\`*" ;;
  commit) HEADER_LINE="*评审单 commit: \`$HEAD_SHA\` (vs 父节点 \`$(git rev-parse --short "$BASE_BRANCH")\`)*" ;;
  range)  HEADER_LINE="*评审范围: \`$(git rev-parse --short "$BASE_BRANCH")\` ... \`$HEAD_SHA\`*" ;;
  full)   HEADER_LINE="*全项目装配契约扫描 @ HEAD \`$HEAD_SHA\`(base = git 空树)*" ;;
  *)      HEADER_LINE="*评审 SHA: \`$HEAD_SHA\`,base: \`$BASE_BRANCH\`*" ;;
esac

cat > pr-description.md <<EOF
## 变更说明

$CHANGE_NOTE

## DeepSeek 跨模型评审

$REVIEW_BODY

## 装配契约一致性

$SPEC_LINE

---
$HEADER_LINE
*产物目录: \`$RUN_DIR\`*
EOF

echo ""
echo "════════════════════════════════"
echo " ✅ 评审完成"
echo "════════════════════════════════"
echo ""
echo "📄 产物($RUN_DIR):"
ls -1 "$RUN_DIR" | sed 's/^/   - /'
if [[ -z "$PR_URL" ]]; then
  echo ""
  echo "用此创建 PR:"
  echo "   gh pr create --body-file '$RUN_DIR/pr-description.md'"
fi
