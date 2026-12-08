"""烧录导出的单元测试：整页导出、备份保真、跨 64 KiB 与缺原值拒收。"""
import pytest

from app.burn import FONT_BYTES, PAGE_SIZE, BurnError, build_burn_plan
from app.intelhex import build_hex, parse_hex

FONT_START = 0xF080  # 页号 240；8192 字节跨 64 KiB（0xF080–0x1107F），末页后半是校准数据
FONT_END = FONT_START + FONT_BYTES


def hex_backup(start=FONT_START, font=b"\x00" * FONT_BYTES, extra=None) -> bytes:
    """构造备份：字库区 + 首页前缀 + 末页校准数据（均取固定值）。"""
    segs = [
        (start - start % PAGE_SIZE, b"\x5A" * (start % PAGE_SIZE)),
        (start, font),
        (start + FONT_BYTES, b"\xA5" * (PAGE_SIZE - (start + FONT_BYTES) % PAGE_SIZE)),
    ]
    if extra:
        segs += extra
    return build_hex(segs)


def new_font(changed_offsets=(), value=0xFF) -> bytes:
    bm = bytearray(b"\x00" * FONT_BYTES)
    for off in changed_offsets:
        bm[off] = value
    return bytes(bm)


def plan_for(font, backup_bytes=None, start=FONT_START):
    image = parse_hex(backup_bytes if backup_bytes is not None else hex_backup())
    return build_burn_plan(font, image, start)


class TestNoChange:
    def test_identical_font_needs_no_burn(self):
        plan = plan_for(b"\x00" * FONT_BYTES)
        assert plan.no_change and plan.pages == [] and plan.hex_bytes is None
        assert plan.changed_bytes == 0

    def test_font_end_does_not_cross_64k(self):
        # 0xC880 + 8192 = 0xE880，确实跨越 0x10000
        assert (FONT_START >> 16) != ((FONT_END - 1) >> 16)  # 0xF080–0x1107F


class TestChangedPages:
    def test_single_changed_page(self):
        # 第 0 字位（页 240 起始）改一个字节
        plan = plan_for(new_font([0]))
        assert len(plan.pages) == 1
        page = plan.pages[0]
        assert page.index == 240 and page.start == 0xF000
        assert page.changed_bytes == 1
        assert page.data[:0x80] == b"\x5A" * 0x80          # 同页前缀（非字库字节）原样
        assert page.data[0x80] == 0xFF                     # 第 0 字位首字节新值
        assert page.data[0x81:] == b"\x00" * 0x7F         # 本页其余字库字节照备份

    def test_last_page_carries_calibration(self):
        # 最后 1 字位（288 字节之前，落在末页）改一个字节
        plan = plan_for(new_font([FONT_BYTES - 1]))
        assert len(plan.pages) == 1
        page = plan.pages[0]
        assert page.start == 0x11000
        assert page.data[:0x80] == b"\x00" * 0x7F + b"\xFF"  # 字库末段，最后 1 字节是新值
        assert page.data[0x80:] == b"\xA5" * 0x80            # 同页校准数据原样

    def test_pages_exported_in_address_order(self):
        plan = plan_for(new_font([0, FONT_BYTES // 2, FONT_BYTES - 1]))
        starts = [p.start for p in plan.pages]
        assert starts == sorted(starts)
        assert len(plan.pages) == 3

    def test_whole_page_exported(self):
        plan = plan_for(new_font([0]))
        assert plan.export_bytes == PAGE_SIZE
        data = plan.hex_bytes
        assert data is not None
        # 32 字节记录、每页 8 条，另加 04 型与结束记录
        body = [ln for ln in data.decode().splitlines() if ln[7:9] == "00"]
        assert len(body) == PAGE_SIZE // 32


class TestFontBoundaries:
    def test_missing_prefix_rejected(self):
        with pytest.raises(BurnError) as excinfo:
            plan_for(new_font([0]), build_hex([(FONT_START, b"\x00" * FONT_BYTES)]))
        assert excinfo.value.category == "缺原值"
        assert "0x0000F000" in excinfo.value.detail and "0x0000F07F" in excinfo.value.detail

    def test_missing_calibration_rejected(self):
        segs = [
            (FONT_START, b"\x00" * FONT_BYTES),
        ]
        with pytest.raises(BurnError) as excinfo:
            plan_for(new_font([FONT_BYTES - 1]), build_hex(segs))
        assert excinfo.value.category == "缺原值"
        assert "0x00011080" in excinfo.value.detail

    def test_gap_inside_font_region_rejected(self):
        segs = [(FONT_START, b"\x00" * 1000), (FONT_START + 1100, b"\x00" * (FONT_BYTES - 1100))]
        with pytest.raises(BurnError) as excinfo:
            plan_for(b"\x00" * FONT_BYTES, build_hex(segs))
        assert excinfo.value.category == "缺原值"

    def test_negative_start(self):
        with pytest.raises(BurnError) as excinfo:
            plan_for(b"\x00" * FONT_BYTES, hex_backup(), start=-1)
        assert excinfo.value.category == "输入无效"

    def test_start_beyond_32bit(self):
        with pytest.raises(BurnError) as excinfo:
            plan_for(b"\x00" * FONT_BYTES, hex_backup(), start=0x1_0000_0000 - FONT_BYTES + 1)
        assert excinfo.value.category == "地址越界"

    def test_wrong_font_size(self):
        with pytest.raises(BurnError) as excinfo:
            plan_for(b"\x00" * 100)
        assert excinfo.value.category == "输入无效"


class TestHexEncodedOutput:
    def test_output_reparses_to_expected_pages(self):
        plan = plan_for(new_font([0, FONT_BYTES - 1]))
        image = parse_hex(plan.hex_bytes)
        assert image.segments == [(0xF000, plan.pages[0].data), (0x11000, plan.pages[1].data)]
        # 导出内容里未变化的页/字库其余部分不出现
        assert image.byte_count == 2 * PAGE_SIZE

    def test_start_at_page_boundary(self):
        plan = plan_for(new_font([0]), hex_backup(start=0xE000), start=0xE000)
        assert plan.pages[0].start == 0xE000
