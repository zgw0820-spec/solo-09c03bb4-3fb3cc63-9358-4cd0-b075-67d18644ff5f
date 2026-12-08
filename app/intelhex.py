"""Intel HEX 备份的解析，以及烧录文件的生成。

备份只接受 00（数据）、01（结束）、04（扩展线性地址）三种记录：

- 数据记录可以乱序出现，解析后按地址合并；
- 同一地址被多条记录写入时，字节值必须一致，否则视为冲突；
- 记录必须完整、校验和必须正确，04 型记录的长度必须为 2；
- 文件必须以 01 型结束记录收尾，结束记录之后不允许再有内容。

解析结果 HexImage 以有序连续区间保存，按地址二分查询/读取；解析时按记录排序
后顺序合并，不做整段地址空间的稀疏数组，因此夹带 1 MiB 无关数据也不会按
最高地址占用内存。
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass

ALLOWED_TYPES = (0x00, 0x01, 0x04)
ADDRESS_SPACE = 0x1_0000_0000  # 32 位地址空间上界（不含）
HEX_DIGITS = b"0123456789abcdefABCDEF"
MAX_RECORD_DATA = 0xFF


class HexError(Exception):
    """备份格式错误。category 为中文分类，detail 标出行号或地址。"""

    def __init__(self, category: str, detail: str):
        self.category = category
        self.detail = detail
        super().__init__(f"{category}: {detail}")


@dataclass(frozen=True)
class DataRecord:
    addr: int
    data: bytes
    line: int


class HexImage:
    """按地址合并后的备份数据。segments 为 (起始地址, 数据) 的有序不重叠区间。"""

    def __init__(
        self,
        segments: list[tuple[int, bytes]],
        byte_count: int,
        record_count: int,
        eof_line: int,
    ):
        self.segments = segments
        self.byte_count = byte_count
        self.record_count = record_count
        self.eof_line = eof_line
        self._starts = [start for start, _ in segments]

    def gaps(self, start: int, end: int) -> list[tuple[int, int]]:
        """返回 [start, end) 中没有原值的连续区间。"""
        if start >= end:
            return []
        missing: list[tuple[int, int]] = []
        cur = start
        i = bisect.bisect_right(self._starts, cur) - 1
        if i >= 0:
            seg_start, seg = self.segments[i]
            if seg_start + len(seg) > cur:
                cur = seg_start + len(seg)
        while cur < end:
            j = bisect.bisect_left(self._starts, cur)
            if j >= len(self.segments):
                missing.append((cur, end))
                break
            seg_start = self.segments[j][0]
            if seg_start > cur:
                missing.append((cur, min(seg_start, end)))
            cur = seg_start + len(self.segments[j][1])
        return missing

    def get(self, addr: int) -> int | None:
        i = bisect.bisect_right(self._starts, addr) - 1
        if i < 0:
            return None
        seg_start, seg = self.segments[i]
        if addr < seg_start + len(seg):
            return seg[addr - seg_start]
        return None

    def slice(self, start: int, end: int) -> bytes:
        """返回 [start, end) 的连续原值；任一字节缺失即报错。"""
        missing = self.gaps(start, end)
        if missing:
            raise HexError("缺原值", "备份在 " + span_text(missing) + " 没有原值")
        out = bytearray()
        cur = start
        while cur < end:
            i = bisect.bisect_right(self._starts, cur) - 1
            seg_start, seg = self.segments[i]
            take = min(end - cur, seg_start + len(seg) - cur)
            out += seg[cur - seg_start : cur - seg_start + take]
            cur += take
        return bytes(out)

    def intervals(self) -> list[tuple[int, int]]:
        return [(start, start + len(seg)) for start, seg in self.segments]


def span_text(spans: list[tuple[int, int]], max_parts: int = 4) -> str:
    shown = "；".join(f"0x{a:08X}–0x{b - 1:08X}（{b - a} 字节）" for a, b in spans[:max_parts])
    if len(spans) > max_parts:
        shown += f"；等共 {len(spans)} 段"
    return shown


# ------------------------------------------------------------------ 解析
def parse_hex(data: bytes, name: str = "备份") -> HexImage:
    """解析 Intel HEX 备份。只收 00/01/04 型记录，数据可乱序。"""
    if not data:
        raise HexError("空文件", f"{name}：没有任何记录")
    records: list[DataRecord] = []
    upper = 0
    eof_line: int | None = None
    for lineno, raw in enumerate(data.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(b":"):
            raise HexError("格式错误", f"{name}：第 {lineno} 行不以冒号开头")
        body = line[1:]
        if len(body) % 2 != 0:
            raise HexError("格式错误", f"{name}：第 {lineno} 行十六进制字符个数为奇数，记录不完整")
        if body.translate(None, HEX_DIGITS):
            raise HexError("格式错误", f"{name}：第 {lineno} 行含非十六进制字符")
        rec = bytes.fromhex(body.decode("ascii"))
        if eof_line is not None:
            raise HexError(
                "结束记录后有多余内容", f"{name}：第 {lineno} 行在 01 型结束记录之后仍有内容"
            )
        if len(rec) < 5:
            raise HexError("截断", f"{name}：第 {lineno} 行记录不完整（只有 {len(rec)} 字节）")
        count, addr16, rtype = rec[0], int.from_bytes(rec[1:3], "big"), rec[3]
        if len(rec) != 5 + count:
            category = "截断" if len(rec) < 5 + count else "格式错误"
            raise HexError(
                category,
                f"{name}：第 {lineno} 行声明 {count} 字节数据，实际记录长 {len(rec)} 字节",
            )
        if rtype not in ALLOWED_TYPES:
            raise HexError(
                "记录类型不支持",
                f"{name}：第 {lineno} 行为 {rtype:02X} 型记录，只收 00、01、04 型",
            )
        if sum(rec) & 0xFF != 0:
            raise HexError("校验和错误", f"{name}：第 {lineno} 行校验和不正确")
        payload = rec[4:-1]
        if rtype == 0x01:
            if count != 0:
                raise HexError(
                    "格式错误", f"{name}：第 {lineno} 行 01 型结束记录应无数据（实际 {count} 字节）"
                )
            eof_line = lineno
            continue
        if rtype == 0x04:
            if count != 2:
                raise HexError(
                    "格式错误", f"{name}：第 {lineno} 行 04 型记录应恰好 2 字节（实际 {count}）"
                )
            upper = int.from_bytes(payload, "big") << 16
            continue
        if count == 0:
            raise HexError("格式错误", f"{name}：第 {lineno} 行 00 型数据记录为空")
        base = upper + addr16
        if base + count > ADDRESS_SPACE:
            raise HexError("地址越界", f"{name}：第 {lineno} 行数据超出 32 位地址空间")
        records.append(DataRecord(base, payload, lineno))
    if eof_line is None:
        raise HexError("缺少结束记录", f"{name}：文件没有 01 型结束记录")
    segments = _merge_records(records)
    return HexImage(
        segments,
        byte_count=sum(len(seg) for _, seg in segments),
        record_count=len(records),
        eof_line=eof_line,
    )


def _merge_records(records: list[DataRecord]) -> list[tuple[int, bytes]]:
    """把乱序记录按地址合并成有序区间；重叠部分逐字节核对，冲突即报错。"""
    records.sort(key=lambda r: (r.addr, r.line))
    segments: list[tuple[int, bytes]] = []
    seg_start: int | None = None
    buf = bytearray()
    for rec in records:
        end = rec.addr + len(rec.data)
        if seg_start is None:
            seg_start, buf = rec.addr, bytearray(rec.data)
            continue
        seg_end = seg_start + len(buf)
        if rec.addr > seg_end:
            segments.append((seg_start, bytes(buf)))
            seg_start, buf = rec.addr, bytearray(rec.data)
            continue
        if rec.addr < seg_end:
            overlap = min(end, seg_end) - rec.addr
            old = buf[rec.addr - seg_start : rec.addr - seg_start + overlap]
            new = rec.data[:overlap]
            if old != new:
                for k in range(overlap):
                    if old[k] != new[k]:
                        at = rec.addr + k
                        raise HexError(
                            "地址冲突",
                            f"地址 0x{at:08X} 同时被赋值为 {old[k]:02X} 和 {new[k]:02X}"
                            f"（第 {rec.line} 行）",
                        )
            if end > seg_end:
                buf += rec.data[overlap:]
        else:  # rec.addr == seg_end，首尾相接
            buf += rec.data
    if seg_start is not None:
        segments.append((seg_start, bytes(buf)))
    return segments


# ------------------------------------------------------------------ 生成
def build_hex(segments: list[tuple[int, bytes]], record_len: int = 32) -> bytes:
    """把有序区间编码成 Intel HEX；跨 64 KiB 窗口时自动插入 04 型记录。"""
    if not (1 <= record_len <= MAX_RECORD_DATA):
        raise ValueError(f"记录数据长度应在 1~{MAX_RECORD_DATA}，实际 {record_len}")
    lines: list[str] = []
    current_upper: int | None = None
    for start, data in segments:
        if not data:
            continue
        pos = 0
        while pos < len(data):
            addr = start + pos
            upper = addr >> 16
            if upper != current_upper:
                lines.append(_record(0, 0x04, upper.to_bytes(2, "big")))
                current_upper = upper
            window_left = 0x1_0000 - (addr & 0xFFFF)
            take = min(record_len, len(data) - pos, window_left)
            lines.append(_record(addr & 0xFFFF, 0x00, data[pos : pos + take]))
            pos += take
    lines.append(_record(0, 0x01, b""))
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def _record(addr: int, rtype: int, payload: bytes) -> str:
    body = bytes([len(payload)]) + addr.to_bytes(2, "big") + bytes([rtype]) + payload
    checksum = (-sum(body)) & 0xFF
    return ":" + (body + bytes([checksum])).hex().upper()
