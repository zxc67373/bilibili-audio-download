#!/usr/bin/env python3
"""按顺序批量下载分集视频（从 P4 开始）"""
import sys, time, json, urllib.request, urllib.parse
sys.path.insert(0, '.')
from downloader import downloader, task_manager

BASE_URL = "http://www.bilibili.com/video/av66641925"
START = 4
TOTAL = 17

print(f"批量下载: {BASE_URL}")
print(f"从 P{START} 到 P{TOTAL}（共 {TOTAL - START + 1} 集）")
print("=" * 60)

for p in range(START, TOTAL + 1):
    url = f"{BASE_URL}?p={p}"
    print(f"\n[{p}/{TOTAL}] {url}", flush=True)

    tid = task_manager.create_task()
    try:
        result = downloader.download(url, tid)
        task = task_manager.get_task(tid)
        status = task.get('status', '?')
        msg = task.get('message', '')
        if status == 'complete':
            print(f"    ✓ {msg}", flush=True)
        else:
            print(f"    ✗ {status}: {msg}", flush=True)
    except Exception as e:
        print(f"    ✗ 异常: {e}", flush=True)

    if p < TOTAL:
        time.sleep(3)

print("\n" + "=" * 60)
print("批量下载完成")
