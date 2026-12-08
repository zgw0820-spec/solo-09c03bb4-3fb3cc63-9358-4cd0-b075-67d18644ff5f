#!/usr/bin/env python3
"""实测脚本：大备份导出耗时与峰值内存。

对 samples/big_1mib.hex（1 MiB 无关数据 + 字库区 + 同页校准数据，乱序记录）
分别测：

- 备份解析（Intel HEX → 地址区间）；
- 烧录计划生成（含整页导出）；
- 独立校准峰值的 tracemalloc 峰值（Python 分配器口径）。

用法：python samples/burn_bench.py [--repeat N]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.burn import build_burn_plan  # noqa: E402
from app.intelhex import parse_hex  # noqa: E402
from app.psf2 import Psf2Font  # noqa: E402
from app.patcher import patch_font  # noqa: E402

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
FONT_START = 0xC880


def measure(fn, repeat: int):
    """返回 (最少耗时秒, 该次 tracemalloc 峰值字节)。"""
    best = float("inf")
    best_peak = 0
    for _ in range(repeat):
        tracemalloc.start()
        t0 = time.perf_counter()
        result = fn()
        elapsed = time.perf_counter() - t0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        if elapsed < best:
            best, best_peak = elapsed, peak
    return best, best_peak, result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=3)
    args = ap.parse_args()

    base = Psf2Font.parse((SAMPLES / "base.psf2").read_bytes())
    patch = Psf2Font.parse((SAMPLES / "patch.psf2").read_bytes())
    patched = patch_font(base, patch, ["一", "丁", "仿"], set())  # 3 个字换阵（含末页）
    new_bitmaps = b"".join(Psf2Font.parse(patched.font_bytes).bitmaps)

    data = (SAMPLES / "big_1mib.hex").read_bytes()
    parse_t, parse_peak, image = measure(lambda: parse_hex(data), args.repeat)
    plan_t, plan_peak, _ = measure(
        lambda: build_burn_plan(new_bitmaps, image, FONT_START), args.repeat
    )

    result = {
        "backup_file": "big_1mib.hex",
        "backup_bytes": len(data),
        "backup_data_bytes": image.byte_count,
        "backup_records": image.record_count,
        "parse_seconds": round(parse_t, 4),
        "parse_peak_bytes": parse_peak,
        "plan_seconds": round(plan_t, 4),
        "plan_peak_bytes": plan_peak,
        "changed_pages": [p.start for p in build_burn_plan(new_bitmaps, image, FONT_START).pages],
        "export_bytes": len(build_burn_plan(new_bitmaps, image, FONT_START).hex_bytes or b""),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
