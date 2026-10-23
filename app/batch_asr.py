#!/usr/bin/env python3
"""批量 ASR 转写所有 mp3 文件（纯文本歌词）"""
import sys, time
sys.path.insert(0, '.')
from downloader import downloader
from pathlib import Path

d = Path('downloads')
mp3s = sorted(d.glob('*.mp3'))
targets = [f for f in mp3s if not (d / (f.stem + '.lrc')).exists()]
total = len(targets)

print(f"待处理: {total} 个文件")
print("=" * 60)

for i, f in enumerate(targets, 1):
    size_mb = f.stat().st_size / 1024 / 1024
    print(f"[{i}/{total}] {f.name[:50]} ({size_mb:.1f}MB)", flush=True)

    lrc = downloader._lyrics_from_asr(f, f.stem)
    if lrc:
        lrc_path = d / (f.stem + '.lrc')
        lrc_path.write_text(lrc, encoding='utf-8')
        lines = len(lrc.split('\n'))
        print(f"    ✓ {lines} 行", flush=True)
    else:
        print(f"    ✗ 跳过", flush=True)

    if i < total:
        time.sleep(2)

print("=" * 60)
done = len([f for f in d.glob('*.mp3') if (d / (f.stem + '.lrc')).exists()])
print(f"完成！已有 lrc 的文件数: {done}/{len(mp3s)}")
