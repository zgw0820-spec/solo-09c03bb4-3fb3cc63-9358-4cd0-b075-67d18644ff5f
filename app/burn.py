"""烧录导出：把新 PSF2 点阵铺到已备份的终端字库区，只导出点阵有变化的整页。

规则：

- 字库按字位顺序写入：第 0~255 字位各 32 字节，共 8192 字节，从填写的
  字库起始地址开始连续排列；
- 烧录器按对齐的 256 字节页擦写，导出以整页为单位：页内字库以外的字节
  （例如同页的校准数据）一律取备份原值；
- 只有点阵至少有一个字节与备份不同的页才导出；一页都没变则无需烧录；
- 字库区（8192 字节）与每个待烧页都必须有完整原值，缺任何字节都拒绝导出，
  并在报错中标出缺失的地址区间。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .intelhex import ADDRESS_SPACE, HexImage, build_hex, span_text

PAGE_SIZE = 256
FONT_BYTES = 256 * 32  # PSF2：256 字位 × 32 字节 = 8192


class BurnError(Exception):
    """烧录导出失败。category 为中文分类：缺原值 / 地址越界 / 输入无效。"""

    def __init__(self, category: str, detail: str):
        self.category = category
        self.detail = detail
        super().__init__(f"{category}: {detail}")


@dataclass
class PageInfo:
    index: int              # 页号（按 256 字节页，从地址 0 起算）
    start: int              # 页起始地址（256 对齐）
    data: bytes             # 整页最终烧录数据（字库取新值，其余取备份原值）
    changed_bytes: int      # 本页内字库字节的变化数


@dataclass
class BurnPlan:
    font_start: int
    font_end: int
    page_size: int
    changed_bytes: int                  # 8192 字节点阵中与备份不同的字节总数
    pages: list[PageInfo] = field(default_factory=list)
    hex_bytes: bytes | None = None      # 没有变化时为 None（无需烧录）

    @property
    def no_change(self) -> bool:
        return not self.pages

    @property
    def export_bytes(self) -> int:
        return sum(len(p.data) for p in self.pages)


def build_burn_plan(
    font_bitmaps: bytes, image: HexImage, font_start: int, page_size: int = PAGE_SIZE
) -> BurnPlan:
    """按新点阵与备份的差异生成烧录计划。任何越界或缺原值都抛 BurnError。"""
    if len(font_bitmaps) != FONT_BYTES:
        raise BurnError(
            "输入无效",
            f"字库点阵应为 {FONT_BYTES} 字节（256 字位 × 32 字节），实际 {len(font_bitmaps)} 字节",
        )
    if isinstance(font_start, bool) or not isinstance(font_start, int):
        raise BurnError("输入无效", "字库起始地址必须是整数")
    if font_start < 0:
        raise BurnError("输入无效", f"字库起始地址不能为负（{font_start}）")
    if page_size <= 0 or page_size & (page_size - 1) != 0:
        raise BurnError("输入无效", f"页大小必须是 2 的幂（{page_size}）")
    # 字库起始地址不要求与页对齐：页边界按绝对地址 0 起算，首末页可夹带
    # 字库区以外的备份字节（例如校准数据），导出时整页照备份原值保留。
    font_end = font_start + FONT_BYTES
    if font_end > ADDRESS_SPACE:
        raise BurnError(
            "地址越界",
            f"字库区 0x{font_start:08X}–0x{font_end - 1:08X} 超出 32 位地址空间",
        )

    # 字库区必须具备完整原值（无论最终是否导出）
    gaps = image.gaps(font_start, font_end)
    if gaps:
        raise BurnError(
            "缺原值",
            f"字库区 0x{font_start:08X}–0x{font_end - 1:08X} 在备份中缺少原值：{span_text(gaps)}",
        )

    # 逐字节点阵与备份比对，按整页汇总差异
    changed_by_page: dict[int, int] = {}
    for offset in range(FONT_BYTES):
        page = (font_start + offset) // page_size
        if font_bitmaps[offset] != image.get(font_start + offset):
            changed_by_page[page] = changed_by_page.get(page, 0) + 1
    if not changed_by_page:
        return BurnPlan(font_start, font_end, page_size, 0)

    # 每个待烧页同样必须具备完整原值；整页以备份为底，再把字库字节换成新值
    pages: list[PageInfo] = []
    page_gaps: list[tuple[int, int]] = []
    for index in sorted(changed_by_page):
        start = index * page_size
        end = start + page_size
        gaps = image.gaps(start, end)
        if gaps:
            page_gaps.extend(gaps)
            continue
        data = bytearray(image.slice(start, end))
        lo = max(start, font_start)
        hi = min(end, font_end)
        data[lo - start : hi - start] = font_bitmaps[lo - font_start : hi - font_start]
        pages.append(PageInfo(index, start, bytes(data), changed_by_page[index]))
    if page_gaps:
        raise BurnError("缺原值", f"待烧页在备份中缺少原值：{span_text(page_gaps)}")

    # 相邻页合并为连续区间，交给 Intel HEX 编码（跨 64 KiB 时自动加 04 型记录）
    segments: list[tuple[int, bytes]] = []
    for page in pages:
        if segments and segments[-1][0] + len(segments[-1][1]) == page.start:
            segments[-1] = (segments[-1][0], segments[-1][1] + page.data)
        else:
            segments.append((page.start, page.data))
    hex_bytes = build_hex(segments)
    return BurnPlan(
        font_start=font_start,
        font_end=font_end,
        page_size=page_size,
        changed_bytes=sum(changed_by_page.values()),
        pages=pages,
        hex_bytes=hex_bytes,
    )
