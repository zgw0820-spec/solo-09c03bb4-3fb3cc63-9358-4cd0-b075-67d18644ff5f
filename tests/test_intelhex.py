"""Intel HEX 解析与生成的单元测试。"""
import pytest

from app.intelhex import HexError, build_hex, parse_hex


def rec(addr: int, rtype: int, payload: bytes) -> str:
    body = bytes([len(payload)]) + addr.to_bytes(2, "big") + bytes([rtype]) + payload
    return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()


def expect(category: str, data: bytes) -> HexError:
    with pytest.raises(HexError) as excinfo:
        parse_hex(data)
    assert excinfo.value.category == category
    return excinfo.value


class TestBuildAndParse:
    def test_round_trip(self):
        segs = [(0x1000, bytes(range(64))), (0x2000, bytes(range(32)))]
        data = build_hex(segs)
        img = parse_hex(data)
        assert img.segments == [(0x1000, bytes(range(64))), (0x2000, bytes(range(32)))]
        assert img.byte_count == 96
        assert img.record_count == 3

    def test_crosses_64k_boundary(self):
        data = build_hex([(0xFFF0, bytes(range(0x20)))])
        img = parse_hex(data)
        assert img.slice(0xFFF0, 0x10010) == bytes(range(0x20))
        text = data.decode()
        assert ":020000040000" in text and ":020000040001" in text

    def test_record_len_respected(self):
        data = build_hex([(0x0000, bytes(range(256)) * 2)], record_len=16)
        assert all(int(line[1:3], 16) <= 16 for line in data.decode().splitlines() if line[7:9] == "00")

    def test_adjacent_identical_bytes_merge(self):
        img = parse_hex(build_hex([(0, b"\x01\x02"), (2, b"\x02\x03")]))
        assert img.segments == [(0, b"\x01\x02\x02\x03")]
        assert img.byte_count == 4


class TestOutOfOrderAndOverlap:
    def test_records_may_be_out_of_order(self):
        data = "\r\n".join([rec(0x22, 0, b"\x22\x23"), rec(0x00, 0, b"\x00\x01"), rec(0, 1, b"")])
        img = parse_hex(data.encode())
        assert img.segments == [(0, b"\x00\x01"), (0x22, b"\x22\x23")]

    def test_same_address_same_value_is_ok(self):
        data = "\r\n".join([rec(0x10, 0, b"\x05\x06"), rec(0x10, 0, b"\x05\x06"), rec(0, 1, b"")])
        img = parse_hex(data.encode())
        assert img.slice(0x10, 0x12) == b"\x05\x06"

    def test_overlap_conflict(self):
        data = "\r\n".join([rec(0x10, 0, b"\x05\x06"), rec(0x11, 0, b"\x07\x08"), rec(0, 1, b"")])
        err = expect("地址冲突", data.encode())
        assert "0x00000011" in err.detail and "06" in err.detail and "07" in err.detail

    def test_split_across_64k_windows(self):
        data = "\r\n".join(
            [rec(0, 4, (1).to_bytes(2, "big")), rec(0xFFF0, 0, b"\x11" * 0x20), rec(0, 1, b"")]
        )
        img = parse_hex(data.encode())
        assert img.slice(0x1FFF0, 0x20010) == b"\x11" * 0x20


class TestRejections:
    def test_empty(self):
        expect("空文件", b"")

    def test_missing_eof(self):
        expect("缺少结束记录", rec(0, 0, b"\x01\x02").encode())

    def test_garbage_after_eof(self):
        data = "\r\n".join([rec(0, 0, b"\x01"), rec(0, 1, b""), rec(0, 0, b"\x02")])
        expect("结束记录后有多余内容", data.encode())

    def test_unknown_record_type(self):
        expect("记录类型不支持", rec(0, 2, b"\xaa\xbb").encode())

    def test_truncated_record(self):
        err = expect("截断", b":04000000010203F2")
        assert "第 1 行" in err.detail

    def test_truncated_short_line(self):
        expect("截断", b":0400")

    def test_bad_checksum(self):
        expect("校验和错误", rec(0, 0, b"\x01").encode()[:-1] + b"0")

    def test_not_colon(self):
        expect("格式错误", b"00000001FF")

    def test_odd_length(self):
        expect("格式错误", b":00000001F")

    def test_non_hex(self):
        expect("格式错误", b":00000001FG")

    def test_eof_with_data(self):
        expect("格式错误", rec(0, 1, b"\x00").encode())

    def test_double_eof(self):
        data = "\r\n".join([rec(0, 1, b""), rec(0, 1, b"")])
        expect("结束记录后有多余内容", data.encode())

    def test_ela_wrong_length(self):
        expect("格式错误", rec(0, 4, b"\x01").encode())

    def test_address_outside_32bit(self):
        data = "\r\n".join(
            [rec(0, 4, (0xFFFF).to_bytes(2, "big")), rec(0xFFFF, 0, b"\x01\x02"), rec(0, 1, b"")]
        )
        expect("地址越界", data.encode())


class TestImageQueries:
    def test_gaps_and_slice(self):
        img = parse_hex(build_hex([(0x100, b"\xaa" * 16), (0x200, b"\xbb" * 16)]))
        assert img.gaps(0x100, 0x210) == [(0x110, 0x200)]
        assert img.gaps(0x100, 0x110) == []
        assert img.get(0x10F) == 0xAA
        assert img.get(0x110) is None
        assert img.slice(0x100, 0x110) == b"\xaa" * 16
        with pytest.raises(HexError) as excinfo:
            img.slice(0x100, 0x210)
        assert excinfo.value.category == "缺原值"

    def test_intervals(self):
        img = parse_hex(build_hex([(0x10, b"\x00" * 4), (0x20, b"\x00" * 8)]))
        assert img.intervals() == [(0x10, 0x14), (0x20, 0x28)]
