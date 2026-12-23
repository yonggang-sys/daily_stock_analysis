#!/usr/bin/env bash
# 与上游同步：确定性解决 runner 冲突，其余冲突尽量三方合并，真冲突保留诊断。
#
# 为什么需要这个脚本
# ------------------
# 本仓把工作流里的 ubuntu job 钉在 ubuntu-26.04，上游倾向 ubuntu-latest / ubuntu-24.04。
# 双方改同一行 `runs-on:` 必然冲突；GitHub 网页的「Sync fork」遇到任何冲突就整体拒绝。
#
# 冲突处理策略（2026-12-03 加固）
# --------------------------------
# 1. modify/delete（上游删文件）：本仓只改过 runner → 跟随删除；有实质改动 → abort 并报告。
# 2. modify/modify：先把本仓 runner 行归一化为 merge-base 值，再做三方合并。
#    - 合并成功 → 采用结果，最后统一回注 26.04（吸收上游其余改动，不丢本仓补丁）。
#    - 仍有冲突 → 保留冲突标记，写入诊断报告并 abort，不推送。
# 3. 零冲突 → 直接提交。
#
# workflow 文件剥离（2026-12-09 新增）
# ------------------------------------
# GitHub 平台禁止 GITHUB_TOKEN（GitHub App installation token）创建/更新
# .github/workflows/* 文件。Sync #34（schedule 首次真 push）即因此被拒：
#   refusing to allow a GitHub App to create or update workflow ... without workflows permission
# 而 workflow 的 `permissions:` 段写 `workflows: write` 会被 422 拒绝（平台有意防自我修改），
# 仓库又无 PAT secret。故合并后一律保留本仓自有 workflow 版本，不把上游 workflow 改动
# 纳入推送提交。本仓 workflow 已独立分拆（00-daily-analysis 停用 schedule、
# local-ci-reports 承担 repository_dispatch / ci-trigger），第 4b 步断言保证这些补丁不被破坏。
#
# 为什么不用 `git merge -X ours`
# ------------------------------
# 实测（/tmp/mt3）：`-X ours` 会把冲突 hunk 邻近的上游行改动一起判给本仓。
# 例：上游同时改了 `runs-on` 和紧邻的 `OTHER: v1 -> v2`，-X ours 后 OTHER 退回 v1，
# 上游修复被静默丢弃。本脚本的归一化 + 三方合并没有这个问题。
#
# 用法
# ----
#   bash scripts/sync_upstream.sh            # 只合并，不推送
#   PUSH=1 bash scripts/sync_upstream.sh     # 合并 + 推送 origin
#
# 环境变量
#   UPSTREAM_REMOTE  默认 upstream
#   UPSTREAM_BRANCH  默认 main
#   ORIGIN_REMOTE    默认 origin
#   PUSH=1           合并后推送
#   PYTHON           指定解释器（默认 python3）
#   SYNC_CONFLICT_REPORT  冲突诊断输出路径（默认 /tmp/sync_conflicts.txt）
#   GITHUB_OUTPUT    Actions 下写 merged/strategy/behind_before 供通知步骤使用

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

UPSTREAM_REMOTE="${UPSTREAM_REMOTE:-upstream}"
UPSTREAM_BRANCH="${UPSTREAM_BRANCH:-main}"
ORIGIN_REMOTE="${ORIGIN_REMOTE:-origin}"
PUSH="${PUSH:-0}"
PYTHON="${PYTHON:-python3}"
CONFLICT_REPORT="${SYNC_CONFLICT_REPORT:-/tmp/sync_conflicts.txt}"

UP_REF="${UPSTREAM_REMOTE}/${UPSTREAM_BRANCH}"

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
warn() { printf '\033[33m!  %s\033[0m\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

emit_output() {
    [ -z "${GITHUB_OUTPUT:-}" ] && return 0
    {
        echo "merged=${MERGED:-0}"
        echo "strategy=${STRATEGY:-none}"
        echo "behind_before=${BEHIND:-0}"
    } >> "$GITHUB_OUTPUT"
}

# 该路径在本仓相对 merge-base 的改动，是否只有 runner 行。
is_runner_only() {
    local file="$1"
    local mb nonrunner
    mb="$(git merge-base HEAD "$UP_REF")"
    nonrunner="$(git diff "$mb"..HEAD -- "$file" 2>/dev/null \
        | grep '^[+-]' | grep -v '^+++' | grep -v '^---' | grep -v 'runs-on:' | wc -l | tr -d ' ')"
    [ "$nonrunner" = "0" ]
}

# 用 SHA 而非 "remote/branch:path" 形式：Git for Windows 会把后者里的
# 冒号/斜杠做 MSYS 路径转换（upstream/main:x/y -> upstream\main;x\y），
# 导致误判为「上游已删除」。CI 的 Linux 无此问题，但 SHA 形式两边都稳。
upstream_sha() {
    git rev-parse "$UP_REF" 2>/dev/null
}

upstream_has_file() {
    local sha
    sha="$(upstream_sha)" || return 1
    [ -n "$sha" ] && git cat-file -e "${sha}:$1" 2>/dev/null
}

# 合并后保留本仓自有 workflow 版本，剥离上游对 .github/workflows/* 的改动。
# 原因：GITHUB_TOKEN 无权推送 workflow 文件改动（GitHub 平台限制，见文件头注释）。
# 实现：用 HEAD（本仓）版本覆盖 index + 工作区中全部 workflow 文件；上游新增的
# workflow 文件从索引与工作区一并移除，避免把它们带进推送提交。
keep_fork_workflows() {
    local added removed n=0
    # 上游新增的 workflow 文件：从 index 和工作区删除（本仓没有对应文件）
    added="$(git diff --cached --name-only --diff-filter=A -- .github/workflows 2>/dev/null || true)"
    if [ -n "$added" ]; then
        while IFS= read -r f; do
            [ -z "$f" ] && continue
            git rm -f --quiet -- "$f" 2>/dev/null || rm -f -- "$f" 2>/dev/null || true
            n=$((n + 1))
        done <<< "$added"
    fi
    # 已存在的 workflow 文件：恢复为本仓 HEAD 版本（含解决合并冲突）
    git checkout HEAD -- .github/workflows 2>/dev/null || true
    # workflow 契约测试必须与本仓独立维护的 workflow 版本配套，否则上游 CI 改动
    # 会让本仓契约测试红灯（2026-12-23 合并 28 个上游提交时暴露）。
    git checkout HEAD -- \
        tests/test_ci_workflow_contract.py \
        tests/test_ci_workflow_news_cache.py \
        tests/test_daily_analysis_workflow_data_sources.py \
        tests/test_daily_analysis_workflow_llm_env.py \
        tests/test_daily_analysis_workflow_notification_env.py 2>/dev/null || true
    # 上游新增的纯 workflow 契约测试（断言上游 workflow 文件/结构）不进入本仓：
    # 本仓 workflow 由自身独立维护，任何新增的、引用 .github/workflows/ 的测试都会导致 CI 红灯。
    # 按本次合并 staged 新增文件通用识别，避免每次上游新增此类测试都要手工加名单。
    local upstream_wf_test removed_wf_tests=0
    while IFS= read -r upstream_wf_test; do
        [ -z "$upstream_wf_test" ] && continue
        case "$upstream_wf_test" in
            tests/*test_*.py) ;;
            *) continue ;;
        esac
        if [ -f "$upstream_wf_test" ] && grep -qE '(\.github/workflows/|"\.github"[[:space:]]*/[[:space:]]*"workflows"|WORKFLOWS|workflows/)' "$upstream_wf_test"; then
            git rm -f --quiet -- "$upstream_wf_test" 2>/dev/null || true
            removed_wf_tests=$((removed_wf_tests + 1))
        fi
    done <<< "$(git diff --cached --name-only --diff-filter=A -- tests 2>/dev/null || true)"
    echo "  已保留本仓 workflow 版本（剥离上游 workflow 改动，新增 $n 个、上游 workflow 契约测试 $removed_wf_tests 个已移除）"
}

# 三方合并单个冲突文件。
# 返回 0：已解决（含跟随删除）；1：仍有冲突/需人工判断（已写诊断报告）。
try_three_way_merge() {
    local f="$1"
    local mb tmp base_runner rc conflict_n

    mb="$(git merge-base HEAD "$UP_REF")"

    # --- modify/delete：上游删除 ---
    if ! upstream_has_file "$f"; then
        if is_runner_only "$f"; then
            git rm -f --quiet -- "$f"
            echo "  ✓ $f 上游已删除，且本仓只改过 runner → 跟随删除"
            return 0
        fi
        warn "$f 上游已删除，但本仓有实质改动（非 runner）→ 不自动删除"
        {
            echo "### $f"
            echo "- 类型：上游删除 / 本仓有实质改动"
            echo "- 本仓相对 merge-base 的改动："
            echo '```diff'
            git diff "$mb"..HEAD -- "$f" | head -40
            echo '```'
            echo "- 处理建议：确认改动是否仍需保留。若只是发布流程迁移，执行 \`git rm $f\` 后重新合并。"
        } >> "$CONFLICT_REPORT"
        return 1
    fi

    tmp="$(mktemp -d)"
    up_sha="$(upstream_sha)"
    git show "${mb}:${f}" > "$tmp/base" 2>/dev/null || : > "$tmp/base"
    git show "HEAD:${f}" > "$tmp/ours"
    git show "${up_sha}:${f}" > "$tmp/theirs"

    # 把本仓 runner 行归一化为 base 值：让 runner 行不参与冲突，
    # 合并成功后统一由 check_ci_runners.py 回注 26.04。
    base_runner="$(grep -m1 'runs-on:' "$tmp/base" 2>/dev/null | sed 's/.*runs-on:[[:space:]]*//' | tr -d '\r')"
    if [ -n "$base_runner" ]; then
        sed -E "s#(runs-on:[[:space:]]*)ubuntu-26\.04#\\1${base_runner}#g" "$tmp/ours" > "$tmp/ours.norm"
        mv "$tmp/ours.norm" "$tmp/ours"
    fi

    set +e
    git merge-file -L ours -L base -L theirs -p "$tmp/ours" "$tmp/base" "$tmp/theirs" > "$tmp/merged" 2>/dev/null
    rc=$?
    set -e

    if [ "$rc" -eq 0 ]; then
        cp "$tmp/merged" "$f"
        git add -- "$f"
        echo "  ✓ $f 三方合并成功（runner 归一化，稍后统一回注 26.04）"
        rm -rf "$tmp"
        return 0
    fi

    # .env.example 中双方同时往注释示例（# LLM_*MODELS=）追加模型名时，
    # 取模型列表并集即可自动消解，避免阻塞无人值守同步。
    if [ "$f" = ".env.example" ] && "$PYTHON" - "$tmp/merged" > "$tmp/resolved" <<'PY'
import re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8")
pat = re.compile(r"^<<<<<<< ours\n(.*?)\n=======\n(.*?)\n>>>>>>> theirs$", re.M | re.S)
def resolve(m):
    o, t = m.group(1).strip(), m.group(2).strip()
    if not (o.startswith("# ") and t.startswith("# ") and "MODELS=" in o and "MODELS=" in t):
        return m.group(0)
    prefix = o.split("MODELS=", 1)[0] + "MODELS="
    om = [x.strip() for x in o.split("MODELS=", 1)[1].split(",") if x.strip()]
    tm = [x.strip() for x in t.split("MODELS=", 1)[1].split(",") if x.strip()]
    return prefix + ",".join(dict.fromkeys(om + tm))
out = pat.sub(resolve, text)
sys.stdout.buffer.write(out.encode("utf-8"))
sys.exit(0 if "<<<<<<< " not in out else 1)
PY
    then
        cp "$tmp/resolved" "$f"
        git add -- "$f"
        echo "  ✓ $f 注释示例冲突已按模型并集自动解决"
        rm -rf "$tmp"
        return 0
    fi

    cp "$tmp/merged" "$f"
    conflict_n="$(grep -cE '^<<<<<<< ' "$tmp/merged" 2>/dev/null || echo '?')"
    echo "  ✗ $f 三方合并仍有 $conflict_n 处冲突，保留标记供诊断"
    {
        echo "### $f（$conflict_n 处冲突）"
        echo '```diff'
        grep -nE '^(<<<<<<< |=======$|>>>>>>> )' "$f" | head -30
        echo '```'
        echo "- 处理建议：手工 \`git merge $UP_REF\`，按标记逐块取舍；本仓补丁清单见第 4 步断言。"
    } >> "$CONFLICT_REPORT"
    rm -rf "$tmp"
    return 1
}

# ---------- 0. 前置检查 ----------
say "0/6 前置检查"
: > "$CONFLICT_REPORT"
[ -d .git ] || die "当前目录不是 git 仓库：$REPO_ROOT"
[ -e .git/MERGE_HEAD ] && die "存在未完成的合并（.git/MERGE_HEAD）。先 git merge --abort 或完成它。"
if [ -n "$(git status --porcelain)" ]; then
    git status --short
    die "工作区不干净，先提交或 stash。"
fi
git remote get-url "$UPSTREAM_REMOTE" >/dev/null 2>&1 || die "远程 $UPSTREAM_REMOTE 不存在。先执行：
  git remote add $UPSTREAM_REMOTE https://github.com/ZhuLinsen/daily_stock_analysis.git"
echo "  upstream = $(git remote get-url "$UPSTREAM_REMOTE" | sed 's#//[^@]*@#//***@#')"
echo "  冲突报告 = $CONFLICT_REPORT"

# ---------- 1. 拉取上游 ----------
say "1/6 拉取 $UP_REF"
git fetch "$UPSTREAM_REMOTE" "$UPSTREAM_BRANCH"
BEHIND=$(git rev-list --count "HEAD..${UP_REF}")
if [ "$BEHIND" -eq 0 ]; then
    echo "  已与上游一致，无需合并。"
    emit_output
    exit 0
fi
echo "  上游领先 $BEHIND 个提交"

# ---------- 2. 合并 ----------
say "2/6 合并"
set +e
git merge --no-commit --no-ff "$UP_REF" >/tmp/sync_merge.log 2>&1
MERGE_RC=$?
set -e

# workflow 文件在推送前剥离：必须在冲突统计之前，使 workflow 相关冲突不进入合并提交。
# 注意：merge 可能因 workflow 冲突返回非 0，但剥离后这些冲突已消失，按剩余冲突判断是否可提交。
say "2a/6 剥离上游 workflow 改动"
keep_fork_workflows

CONFLICTS="$(git diff --name-only --diff-filter=U || true)"
if [ "$MERGE_RC" -eq 0 ] && [ -z "$CONFLICTS" ]; then
    echo "  零冲突，直接提交。"
    git commit --no-edit --quiet
    STRATEGY="clean"
    MERGED=1
else
    echo "  冲突文件（$(printf '%s\n' $CONFLICTS | grep -c .) 个）："
    printf '    %s\n' $CONFLICTS
    ALL_OK=1
    while IFS= read -r f; do
        [ -z "$f" ] && continue
        if try_three_way_merge "$f"; then
            :
        else
            ALL_OK=0
        fi
    done <<< "$CONFLICTS"

    if [ "$ALL_OK" -ne 1 ]; then
        git merge --abort 2>/dev/null || git reset --hard HEAD >/dev/null 2>&1 || true
        echo "::error::冲突未能自动解决，仓库已回滚，未推送。"
        cat "$CONFLICT_REPORT" >&2
        die "冲突详情见 $CONFLICT_REPORT"
    fi

    say "2b/6 回注统一 runner"
    "$PYTHON" scripts/check_ci_runners.py --fix
    git add .github/workflows
    git commit --no-edit --quiet
    STRATEGY="three-way + runner 回注"
    MERGED=1
fi
echo "  合并方式：$STRATEGY"

# ---------- 3. runner 版本兜底 ----------
# 2026-12-09 起跳过：workflow 已在第 2a 步整体剥离，本仓 workflow 由自身独立维护，
# 不参与上游合并。若在此再跑 check_ci_runners.py --fix 会产生一条纯 workflow 提交，
# 推送时仍会被 GITHUB_TOKEN 的 workflow 权限拒绝（Sync #34 根因）。runner 对齐改由
# 本仓日常维护流程负责，不在此处自动提交。
say "3/6 统一 runner 版本（已跳过：workflow 由本仓独立维护，避免产生 workflow 提交）"

# ---------- 4. 断言本仓自定义补丁仍在 ----------
say "4/6 断言自定义补丁"
FAIL=0
assert_grep() {
    local file="$1" pattern="$2" label="$3"
    if grep -qF -- "$pattern" "$file" 2>/dev/null; then
        printf '  ✓ %s\n' "$label"
    else
        printf '  ✗ %s（%s 中未找到 %s）\n' "$label" "$file" "$pattern"
        echo "- 补丁丢失：$label（$file 中未找到 \`$pattern\`）" >> "$CONFLICT_REPORT"
        FAIL=1
    fi
}

# 锚点随 workflow 分拆迁移：AI_TARGETS_USED 现位于 local-ci-reports.yml（原 00-daily-analysis.yml 已不含）
assert_grep .github/workflows/local-ci-reports.yml "AI_TARGETS_USED" "自选股来源走 config/ai_targets.json（local-ci-reports.yml）"
assert_grep src/analyzer.py "mark_llm_model_unhealthy" "LLM 模型熔断"
assert_grep src/analyzer.py "llm_model_cooldown_remaining" "熔断冷却查询"
assert_grep src/notification.py "_brief_failure_reason" "摘要行失败原因"

# ---------- 4b. 刚性约束：外部定时器 3 次触发通道必须完好 ----------
# 本仓报告不依赖 GitHub 自带 schedule（不可靠），统一由外部定时器走
# repository_dispatch / push ci-trigger 触发 local-ci-reports.yml。
# 合并上游时若这些通道被破坏，报告将停发 —— 必须 abort。
say "4b/6 断言外部定时器触发通道（刚性约束）"
assert_grep .github/workflows/local-ci-reports.yml "repository_dispatch:" "local-ci-reports 保留 repository_dispatch 触发"
assert_grep .github/workflows/local-ci-reports.yml "branches: [ci-trigger]" "local-ci-reports 保留 ci-trigger push 触发通道"
# 00-daily-analysis.yml 必须保持 schedule 停用（否则与外部定时器重复触发）
# 排除注释行后，检测是否存在活跃的 schedule: 键
if awk '/^[[:space:]]*#/ {next} /^[[:space:]]*schedule:/ {found=1} END {exit !found}' \
    .github/workflows/00-daily-analysis.yml; then
    printf '  ✗ 00-daily-analysis.yml 的 schedule 被复活（与外部定时器重复触发）\n'
    echo "- 刚性约束破坏：00-daily-analysis.yml schedule 复活" >> "$CONFLICT_REPORT"
    FAIL=1
else
    printf '  ✓ 00-daily-analysis.yml schedule 保持停用\n'
fi

if [ -f config/ai_targets.json ]; then
    N=$("$PYTHON" -c "import json;print(len(json.load(open('config/ai_targets.json',encoding='utf-8')).get('targets') or []))" 2>/dev/null || echo 0)
    if [ "$N" -gt 0 ]; then
        printf '  ✓ ai_targets.json 有 %s 只标的\n' "$N"
    else
        printf '  ✗ ai_targets.json targets 为空\n'; FAIL=1
    fi
else
    printf '  ✗ config/ai_targets.json 缺失\n'; FAIL=1
fi

if [ "$FAIL" -ne 0 ]; then
    die "自定义补丁校验未通过（详情见 $CONFLICT_REPORT），请人工复核。合并结果已保留在工作区。"
fi

# ---------- 5. 语法与结构校验 ----------
say "5/6 校验 workflow 与 Python 语法"
"$PYTHON" - <<'PY'
import sys
try:
    import yaml
except ImportError:
    print("  (跳过 YAML 校验：未安装 pyyaml)")
    sys.exit(0)
from pathlib import Path
bad = []
for p in sorted(Path(".github/workflows").glob("*.yml")) + sorted(Path(".github/workflows").glob("*.yaml")):
    try:
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        jobs = (d or {}).get("jobs") or {}
        print(f"  ✓ {p.name}: {len(jobs)} 个 job")
    except Exception as e:
        bad.append(f"{p.name}: {e}")
for b in bad:
    print(f"  ✗ {b}")
sys.exit(1 if bad else 0)
PY

"$PYTHON" -m py_compile main.py ci_emit.py src/analyzer.py src/config.py src/notification.py
echo "  ✓ py_compile 通过"

# ---------- 6. 推送 ----------
say "6/6 结果"
git log --oneline -3
emit_output
if [ "$PUSH" = "1" ]; then
    echo "  推送 $ORIGIN_REMOTE ..."
    git push "$ORIGIN_REMOTE" HEAD
else
    echo "  未推送。确认后执行：git push $ORIGIN_REMOTE HEAD"
fi
