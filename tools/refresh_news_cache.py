#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 新闻缓存：可观测性检查 + 独立刷新（零 LLM / 零 API Key）。

背景：local-ci-reports.yml 在零 LLM 模式下 main.py 被跳过，ci_emit.py 也不产出
新闻，导致 DirectNewsSearchProvider._save_cache() 从不触发；workflow 却反复把
ci-reports 上的陈旧缓存拉回、再发布回去，形成死循环。本脚本在 CI 中补上真正
的抓取步骤，并让缓存时效可见。

用法：
    python tools/refresh_news_cache.py --inspect   # 只打印缓存时效，不改动文件
    python tools/refresh_news_cache.py --refresh   # 抓全市场快讯并写缓存（再打印时效）

设计约束：
- 直接复用 DirectNewsSearchProvider.search('__global__')：零 Key 四路直连竞速，
  命中后 _save_cache 会写 __global__ 条目（saved_at 为当前时间），消费端 24h TTL
  立即认新。
- 抓取失败时保留原缓存、打印告警、仍返回 0：绝不阻断 CI，也绝不把旧缓存写坏。
- --inspect 只读，永远返回 0：日志步骤不因缓存缺失/过期而失败。
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

CACHE_PATH = os.path.join(ROOT, "data", "news_cache.json")
BJ = timezone(timedelta(hours=8))

# --inspect 是纯日志步骤，不依赖 newspaper 等重型包（本地/CI 均可运行）。
# CI 已 pip install -r requirements.txt，此处 import 成功时 TTL 与消费端同源。
try:
    from src.search_service import DirectNewsSearchProvider  # noqa: E402

    TTL_SECONDS = DirectNewsSearchProvider.CACHE_MAX_AGE_SECONDS
except Exception:  # noqa: BLE001 - 仅 --refresh 真正需要该模块
    DirectNewsSearchProvider = None
    TTL_SECONDS = 24 * 3600  # 与 DirectNewsSearchProvider.CACHE_MAX_AGE_SECONDS 一致


def _fmt(ts):
    try:
        return datetime.fromtimestamp(float(ts), BJ).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "invalid"


def inspect_cache(path=CACHE_PATH):
    """只读检查缓存时效并打印结构化日志；返回统计字典。"""
    tag = "[news-cache]"
    try:
        rel = os.path.relpath(path, ROOT).replace("\\", "/")
    except ValueError:  # Windows 跨盘路径
        rel = path.replace("\\", "/")
    if not os.path.isfile(path):
        print("%s 缓存不存在: %s（将等待刷新步抓取）" % (tag, rel))
        return {"exists": False, "entries": 0, "fresh": 0, "latest": 0.0}

    try:
        size = os.path.getsize(path)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except (OSError, ValueError) as exc:
        print("%s 缓存读取失败(%s): %s（刷新步会重建）" % (tag, rel, exc))
        return {"exists": True, "entries": 0, "fresh": 0, "latest": 0.0, "size": 0}

    if not isinstance(data, dict):
        print("%s 缓存格式异常(%s): 顶层非对象（刷新步会重建）" % (tag, rel))
        return {"exists": True, "entries": 0, "fresh": 0, "latest": 0.0, "size": size}

    now = time.time()
    stamps = []
    fresh = 0
    global_results = 0
    for key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        try:
            saved = float(entry.get("saved_at", 0))
        except (TypeError, ValueError):
            saved = 0.0
        stamps.append((saved, key))
        if 0 < saved <= now and now - saved <= TTL_SECONDS:
            fresh += 1
        if key == "__global__":
            results = entry.get("results") or []
            global_results = len(results) if isinstance(results, list) else 0

    latest, latest_key = max(stamps) if stamps else (0.0, "-")
    age_h = (now - latest) / 3600.0 if latest > 0 else -1.0
    print("%s 文件: %s (%d bytes)" % (tag, rel, size))
    print("%s 条目: %d 个，其中 %d 个在 %d 秒 TTL 内有效" % (tag, len(data), fresh, TTL_SECONDS))
    print("%s 最新 saved_at: %s (key=%s，距今 %.1f 小时)" % (
        tag, _fmt(latest), latest_key, age_h if age_h >= 0 else -1))
    print("%s __global__ 新闻条数: %d" % (tag, global_results))

    if not data:
        print("%s 警告: 缓存为空" % tag)
    elif fresh == 0:
        print("%s 警告: 全部条目已过期（超过 %d 小时），消费端 _load_cache 会全部跳过" % (
            tag, TTL_SECONDS // 3600))
    elif fresh < len(data):
        print("%s 注意: 部分条目已过期（陈旧兜底条目仍在，但 __global__ 有效即可用）" % tag)
    else:
        print("%s 状态: 缓存有效" % tag)
    return {"exists": True, "entries": len(data), "fresh": fresh,
            "latest": latest, "global_results": global_results, "size": size}


def refresh_cache(days=7):
    """四路直连竞速抓全市场快讯；成功写缓存，失败保留原缓存。永远返回 0。"""
    tag = "[news-cache]"
    print("%s 开始刷新: DirectNewsSearchProvider 四路直连（days=%d，零 Key）" % (tag, days))
    if DirectNewsSearchProvider is None:
        print("%s 警告: 无法加载 DirectNewsSearchProvider（CI 请先 pip install -r requirements.txt）" % tag)
        inspect_cache()
        return 0
    try:
        provider = DirectNewsSearchProvider()
        resp = provider.search("__global__", max_results=50, days=days)
    except Exception as exc:  # noqa: BLE001 - CI 脚本绝不因新闻源异常中断
        print("%s 刷新异常（保留原缓存）: %s: %s" % (tag, type(exc).__name__, exc))
        inspect_cache()
        return 0

    count = len(resp.results) if resp.results else 0
    if count:
        print("%s 抓取成功: %d 条（provider=%s）" % (tag, count, resp.provider))
    else:
        print("%s 警告: 本次无可用新闻（保留原缓存）: %s" % (
            tag, resp.error_message or "四路直连源均未返回有效条目"))
    inspect_cache()
    return 0


def main():
    ap = argparse.ArgumentParser(description="CI 新闻缓存检查 / 刷新")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inspect", action="store_true", help="只打印缓存时效，不改动文件")
    mode.add_argument("--refresh", action="store_true", help="抓取全市场快讯并写缓存")
    ap.add_argument("--days", type=int, default=7, help="抓取时间窗（默认 7 天）")
    args = ap.parse_args()
    if args.inspect:
        inspect_cache()
        return 0
    return refresh_cache(days=args.days)


if __name__ == "__main__":
    sys.exit(main())
