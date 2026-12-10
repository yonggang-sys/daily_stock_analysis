# -*- coding: utf-8 -*-
"""CI 新闻缓存刷新链路契约测试。

钉死三件事：
1. 恢复步有可读的时效日志（saved_at / 条数 / TTL 判定），"恢复成功 N bytes" 不再掩盖陈旧缓存；
2. 步骤顺序为 actions/cache@v5 -> 恢复新闻缓存 -> 刷新(--refresh) -> 发布(ci-reports)；
   恢复步必须排在 actions/cache@v5 之后，否则跨 run 缓存会被 cache 旧快照覆盖；
3. --inspect 只读、--refresh 失败不阻断（返回 0）且保留原缓存。
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = os.path.join(ROOT, ".github", "workflows", "local-ci-reports.yml")
SCRIPT = os.path.join(ROOT, "tools", "refresh_news_cache.py")

_pass = 0
_fail = 0


def check(cond, name, detail=""):
    global _pass, _fail
    if cond:
        _pass += 1
        print("PASS", name)
    else:
        _fail += 1
        print("FAIL", name, detail)


def rd(path):
    with io.open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def load_script():
    spec = importlib.util.spec_from_file_location("ci_refresh_news_cache", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


print("[1] workflow 步骤顺序：cache restore -> 恢复新闻缓存 -> 刷新 -> 发布（ci-reports）")
wf = rd(WF)
# 顺序锚点必须唯一且递增：恢复步移到 actions/cache@v5 之后，避免被 cache 旧快照覆盖。
# 恢复步内有 --inspect（刷新步前也有），不能再用它锚定"恢复"位置，改用唯一的步骤名。
needles = [
    "uses: actions/cache@v5",
    "- name: 恢复新闻缓存（跨 run 持久化）",
    "python tools/refresh_news_cache.py --refresh",
    "git push -f origin ci-publish:refs/heads/ci-reports",
]
positions = []
for needle in needles:
    check(needle in wf, "workflow 含: " + needle[:52])
    positions.append(wf.find(needle) if needle in wf else -1)
if all(p >= 0 for p in positions):
    check(positions == sorted(positions),
          "先恢复数据缓存、再恢复新闻缓存、然后刷新、最后发布到 ci-reports（顺序正确）",
          str(positions))
else:
    check(False, "先恢复数据缓存、再恢复新闻缓存、然后刷新、最后发布到 ci-reports（顺序正确）", "缺步骤")
check("git add -f data/news_cache.json" in wf,
      "新闻缓存纳入 ci-reports 发布清单")

print("[2] 刷新脚本契约")
src = rd(SCRIPT)
check('search("__global__", max_results=50' in src,
      "复用 DirectNewsSearchProvider 抓全市场全局快照")
check("保留原缓存" in src and "return 0" in src,
      "抓取失败时保留原缓存且不阻断 CI")
check("--inspect" in src and "--refresh" in src, "两种模式均可用")
check("CACHE_MAX_AGE_SECONDS" in src, "TTL 与消费端同源（不写死独立阈值）")

print("[3] --inspect 输出：陈旧/新鲜缓存判定")
mod = load_script()
tmpd = tempfile.mkdtemp(prefix="ci_news_cache_test_")
probe = os.path.join(tmpd, "news_cache.json")


def capture(path):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        stat = mod.inspect_cache(path)
    return buf.getvalue(), stat


old = time.time() - 65 * 86400
stale = {
    "__global__": {"saved_at": old, "query": "__global__",
                   "provider": "DirectNews", "success": True,
                   "results": [{"title": "old-news"}]},
}
with io.open(probe, "w", encoding="utf-8") as fh:
    json.dump(stale, fh, ensure_ascii=False)
out, stat = capture(probe)
check("全部条目已过期" in out, "陈旧缓存明确标为过期")
check("saved_at" in out and "距今" in out, "打印最新 saved_at 与距今小时")
check(stat["entries"] == 1 and stat["fresh"] == 0, "统计：1 条、0 条有效")

fresh = {"__global__": {"saved_at": time.time(), "query": "__global__",
                        "provider": "DirectNews", "success": True,
                        "results": [{"title": "fresh"}] * 12}}
with io.open(probe, "w", encoding="utf-8") as fh:
    json.dump(fresh, fh, ensure_ascii=False)
out, stat = capture(probe)
check("缓存有效" in out and "__global__ 新闻条数: 12" in out,
      "新鲜缓存判定有效且条数可见")
check(stat["fresh"] == 1 and stat["global_results"] == 12, "统计：1 条有效、12 条新闻")

print("[4] 坏缓存不会让日志步失败")
for payload in ("{bad json", "[]", "null"):
    with io.open(probe, "w", encoding="utf-8") as fh:
        fh.write(payload)
    out, stat = capture(probe)
    check(stat["entries"] == 0, "坏输入安全降级: " + payload[:8])

print("[5] 消费端注释与 workflow 实现一致（防止文档漂移）")
doc = rd(os.path.join(ROOT, "src", "search_service.py"))
a = doc.find("注意（缓存持久化边界）")
b = doc.find(chr(34) * 3, a) if a >= 0 else -1
block = doc[a:b] if a >= 0 and b > a else ""
check(bool(block), "DirectNewsSearchProvider 含缓存持久化边界注释")
check("无法跨 run 持久化" not in block and "架构上不可行" not in block,
      "注释不再声称跨 run 持久化不可行", block[:200])
check("CI workflow" in block and "refresh_news_cache.py" in block and "ci-reports" in block,
      "注释明确 workflow 负责恢复/刷新/发布", block[:200])

print("\nTOTAL pass=%d fail=%d" % (_pass, _fail))


def test_ci_workflow_news_cache_contract():
    """Pytest 收集入口：顶层 check 结果在此转为断言。

    本文件历史上是独立脚本（顶层 sys.exit），被 pytest 当模块 import 时
    SystemExit 触发 INTERNALERROR、no tests ran（CI#29 exit 3）。
    顶层检查逻辑保留以兼容 `python tests/test_ci_workflow_news_cache.py` 直跑，
    此处提供 test 函数让 pytest 能把失败正常计入结果。
    """
    assert _fail == 0, (
        "CI news cache contract failed: %d check(s) failed (see PASS/FAIL above)" % _fail
    )


if __name__ == "__main__":
    sys.exit(1 if _fail else 0)
