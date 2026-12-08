#!/usr/bin/env python3
"""生成演示与测试用样库/备份（确定性输出，可随时重新生成）。

字体（PSF2）：
- base.psf2          底库样例：U+4E00–U+4EFF 共 256 字，点阵两两不同
- patch.psf2         补字库样例：前 32 字位为 U+4E00–U+4E1F 的新点阵，其余为填充字
- shared.psf2        共享字位样例：10–13、20–21 号字位点阵重复，修补后腾出 4 个空位
- truncated.psf2     截断样例：点阵数据中途被截断，用于验证拒收
- badmagic.psf2      坏魔数样例：魔数被改写，用于验证拒收

烧录备份（Intel HEX，字体放在 0xC800 = 51 200，跨 64 KiB 边界，末页含校准数据）：
- backup.hex         完整备份：无关区 + 字库区（与原字库一致）+ 同页校准数据；
                     可直接配合下载的成品导出（只烧变化页），也可配原字库验证“无需烧录”
- missing_page.hex   缺原值样例：删掉最后一个待烧页里的 8 个字节（只留字库区）
- conflict.hex       地址冲突样例：同一地址再写一次不同字节值
- trunc_tail.hex     尾部损坏样例：结束记录前的最后一条数据记录被截断
- badsum.hex         校验和错误样例：结束记录的校验和被改写
- big_1mib.hex       性能样例：1 MiB 无关数据 + 字库区 + 同页校准数据（乱序写入）
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.intelhex import build_hex  # noqa: E402
from app.psf2 import GLYPH_COUNT, Psf2Font  # noqa: E402

OUT = Path(__file__).resolve().parent

FONT_START = 0xC880           # 51 328：8192 字节跨 64 KiB 边界，末页后半是校准数据
UNRELATED_START = 0x10000     # 无关数据区（1 MiB），供性能样例用
UNRELATED_BYTES = 1 << 20
PAGE = 256


def bitmap(tag: str, index: int) -> bytes:
    # 每字节取 SHA-256 摘要，点阵两两不同（32 字节正好是摘要长度）
    return hashlib.sha256(f"{tag}-{index}".encode()).digest()


def make_base() -> bytes:
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT)]
    bitmaps = [bitmap("base", i) for i in range(GLYPH_COUNT)]
    assert len(set(bitmaps)) == GLYPH_COUNT
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars]).build()


def make_patch() -> bytes:
    # 前 32 字位 U+4E00–U+4E1F；末尾 8 字位 U+4EF8–U+4EFF（其中 U+4EFF 落在
    # 字库末页，与同页校准数据一起用来演示“整页导出、其余字节照备份保留”）
    chars = [chr(0x4E00 + i) for i in range(32)]
    chars += [chr(0x6000 + i) for i in range(216)]
    chars += [chr(0x4EF8 + i) for i in range(8)]
    bitmaps = [bitmap("patch", i) for i in range(GLYPH_COUNT)]
    assert len(set(bitmaps)) == GLYPH_COUNT
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars]).build()


def make_shared() -> bytes:
    chars = [chr(0x4E00 + i) for i in range(GLYPH_COUNT)]
    bitmaps = [bitmap("shared", i) for i in range(GLYPH_COUNT)]
    for p in (11, 12, 13):
        bitmaps[p] = bitmaps[10]
    bitmaps[21] = bitmaps[20]
    return Psf2Font(bitmaps=bitmaps, pos_chars=[[c] for c in chars]).build()


def base_bitmaps(font_bytes: bytes) -> bytes:
    return b"".join(Psf2Font.parse(font_bytes).bitmaps)


def calibration_bytes() -> bytes:
    """末页中字库之后的同页校准数据（字库 8192 字节，0xC880 起止于页内 0x80）。"""
    end = FONT_START + 8192
    return bytes([0xA5]) * (PAGE - end % PAGE)


def prefix_bytes() -> bytes:
    """首页中字库之前的同页其它数据（终端配置）。"""
    return bytes([0x5A]) * (FONT_START % PAGE)


def font_region(font_bitmaps: bytes) -> list[tuple[int, bytes]]:
    """字库及其跨页邻接区：首页前缀 + 字库 + 末页校准数据。"""
    page_zero = FONT_START - FONT_START % PAGE
    return [
        (page_zero, prefix_bytes()),
        (FONT_START, font_bitmaps),
        (FONT_START + 8192, calibration_bytes()),
    ]


def write_hex(name: str, segments: list[tuple[int, bytes]]) -> None:
    (OUT / name).write_bytes(build_hex(segments))


def write_lines(name: str, lines: list[str]) -> None:
    (OUT / name).write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))


def make_backup_hex(base: bytes) -> None:
    """完整备份：字库区 + 末页校准数据，外加一段前置无关区。"""
    bitmaps = base_bitmaps(base)
    segments = [(0x0000, bytes(range(256)) * 8)]  # 0x0000–0x07FF 无关区
    segments += font_region(bitmaps)
    write_hex("backup.hex", segments)


def make_missing_page_hex(base: bytes) -> None:
    """缺原值：只保留字库区，删掉首页前缀与末页校准数据。"""
    bitmaps = base_bitmaps(base)
    write_hex("missing_page.hex", [(FONT_START, bitmaps)])


def make_conflict_hex(base: bytes) -> None:
    """地址冲突：在字库第 0 字位首字节处再写一条不同值的数据记录。"""
    bitmaps = base_bitmaps(base)
    segments = font_region(bitmaps)
    lines = build_hex(segments).decode("ascii").splitlines()
    body = bytes([1]) + (FONT_START & 0xFFFF).to_bytes(2, "big") + bytes([0x00]) + bytes([bitmaps[0] ^ 0xFF])
    checksum = (-sum(body)) & 0xFF
    conflict = ":" + (body + bytes([checksum])).hex().upper()
    # 插在结束记录之前
    lines.insert(len(lines) - 1, conflict)
    write_lines("conflict.hex", lines)


def make_trunc_tail_hex(base: bytes) -> None:
    """尾部损坏：结束记录前的最后一条数据记录被截掉一半。"""
    lines = build_hex(font_region(base_bitmaps(base))).decode("ascii").splitlines()
    last_data = len(lines) - 2
    lines[last_data] = lines[last_data][: 1 + 40]  # 砍掉尾部若干十六进制字符
    write_lines("trunc_tail.hex", lines)


def make_badsum_hex(base: bytes) -> None:
    """校验和错误：结束记录的校验和改为 0x00。"""
    lines = build_hex(font_region(base_bitmaps(base))).decode("ascii").splitlines()
    lines[-1] = lines[-1][:-2] + "00"
    write_lines("badsum.hex", lines)


def make_big_1mib_hex(base: bytes) -> None:
    """性能样例：1 MiB 无关数据 + 字库区 + 同页校准数据，乱序写入。"""
    unrelated = bytes((i * 7 + 3) & 0xFF for i in range(UNRELATED_BYTES))
    half = UNRELATED_BYTES // 2
    font_segments = font_region(base_bitmaps(base))
    # 乱序：先高半段无关数据，再字库区，再低半段无关数据，最后同页校准数据
    write_hex(
        "big_1mib.hex",
        [(UNRELATED_START + half, unrelated[half:])]
        + list(font_segments[0:1])
        + [(UNRELATED_START, unrelated[:half])]
        + list(font_segments[1:]),
    )


def main() -> None:
    base = make_base()
    patch = make_patch()
    shared = make_shared()

    (OUT / "base.psf2").write_bytes(base)
    (OUT / "patch.psf2").write_bytes(patch)
    (OUT / "shared.psf2").write_bytes(shared)
    (OUT / "truncated.psf2").write_bytes(base[: 32 + 100 * 32 + 7])
    (OUT / "badmagic.psf2").write_bytes(b"DEAD" + base[4:])

    make_backup_hex(base)
    make_missing_page_hex(base)
    make_conflict_hex(base)
    make_trunc_tail_hex(base)
    make_badsum_hex(base)
    make_big_1mib_hex(base)

    names = [
        "base.psf2", "patch.psf2", "shared.psf2", "truncated.psf2", "badmagic.psf2",
        "backup.hex", "missing_page.hex", "conflict.hex", "trunc_tail.hex",
        "badsum.hex", "big_1mib.hex",
    ]
    for name in names:
        print(f"{name}: {(OUT / name).stat().st_size} 字节")


if __name__ == "__main__":
    main()
