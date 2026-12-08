"""救援终端字库修字台：FastAPI 修字页。

旧工具按字位画图标，新菜单按 Unicode 取字。本页上传底库与补字库
（只收 16×16 点阵、256 字位、单字符映射的 PSF2），把选中字符的点阵
换成补字库里的点阵，锁定字位原样保留，相同点阵共用字位。

另附烧录导出：上传修字台生成的 PSF2 与终端 Intel HEX 备份，填写字库
起始地址，按 256 字节页只导出点阵有变化的整页（页内其余字节取备份原值）。
"""
from __future__ import annotations

import html
import re
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response

from .burn import BurnError, BurnPlan, build_burn_plan
from .intelhex import HexError, parse_hex
from .patcher import PatchFailure, PatchResult, patch_font
from .psf2 import FontFormatError, Psf2Font

MAX_UPLOAD = 1 << 20          # PSF2 上传上限 1 MiB（正常字库约 8.7 KiB）
MAX_HEX_UPLOAD = 32 << 20     # 备份上传上限 32 MiB（含 1 MiB 无关数据的备份约 2.5 MiB）
SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"
SAMPLE_FILES = {
    "base.psf2": "底库样例（U+4E00–U+4EFF，256 字位，点阵两两不同）",
    "patch.psf2": "补字库样例（前 32 字位为 U+4E00–U+4E1F 的新点阵）",
    "shared.psf2": "共享字位样例（10–13、20–21 号字位点阵重复，修补后腾出 4 个空位）",
    "truncated.psf2": "截断样例（点阵数据中途被截断，用于验证拒收）",
    "badmagic.psf2": "坏魔数样例（用于验证拒收）",
    "backup.hex": "完整烧录备份（字库区 0xC880 起，跨 64 KiB 边界，末页含校准数据）",
    "missing_page.hex": "缺原值备份（只留字库区，缺少首页前缀与末页校准数据）",
    "conflict.hex": "地址冲突备份（同一地址写入两个不同字节值）",
    "trunc_tail.hex": "尾部损坏备份（结束记录前的数据记录被截断）",
    "badsum.hex": "校验和错误备份（结束记录校验和被改写）",
    "big_1mib.hex": "性能备份（1 MiB 无关数据 + 字库区，乱序记录）",
}

app = FastAPI(title="救援终端字库修字台")
app.state.last_result = None  # 上一份成品：{"bytes", "filename", "time", "stats"}
app.state.last_burn = None    # 上一份烧录文件：{"bytes", "filename", "time", "plan", "font_name", "backup_name"}


# ------------------------------------------------------------------ 输入解析
def parse_chars(text: str) -> list[str]:
    """要换的字符：空白、半角/全角逗号只作分隔，其余每个字符都是一个目标。"""
    seen: dict[str, None] = {}
    for ch in text:
        if ch.isspace() or ch in ",，":
            continue
        seen.setdefault(ch)
    return list(seen)


def parse_locked(text: str) -> set[int]:
    """锁定字位：十进制、0x 十六进制、a-b 区间，逗号/空白分隔，范围 0~255。"""
    positions: set[int] = set()
    tokens = [t for t in re.split(r"[\s,，]+", text.strip()) if t]
    bad: list[str] = []
    for tok in tokens:
        m = re.fullmatch(r"(0[xX][0-9a-fA-F]+|\d+)(?:-(0[xX][0-9a-fA-F]+|\d+))?", tok)
        if not m:
            bad.append(tok)
            continue
        a = _to_int(m.group(1))
        b = _to_int(m.group(2)) if m.group(2) else a
        if a > b:
            a, b = b, a
        if b > 255:
            bad.append(tok)
            continue
        positions.update(range(a, b + 1))
    if bad:
        raise PatchFailure(
            "输入无效",
            "无法识别的锁定字位：" + "、".join(bad) + "（支持十进制、0x 十六进制和 a-b 区间，范围 0~255）",
        )
    return positions


def _to_int(token: str) -> int:
    return int(token, 16) if token.lower().startswith("0x") else int(token, 10)


def parse_address(text: str) -> int:
    """字库起始地址：十进制或 0x 十六进制，允许下划线与前后空白。"""
    token = text.strip().replace("_", "")
    try:
        if token.lower().startswith("0x"):
            return int(token, 16)
        return int(token, 10)
    except ValueError:
        raise PatchFailure(
            "输入无效",
            f"无法识别的字库起始地址 {text!r}（支持十进制与 0x 十六进制）",
        ) from None


# ------------------------------------------------------------------ 路由
@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return page("修字台", render_home())


@app.get("/burn", response_class=HTMLResponse)
async def burn_index() -> str:
    return page("烧录导出", render_burn_home())


@app.post("/patch", response_class=HTMLResponse)
async def do_patch(
    base_file: UploadFile = File(...),
    patch_file: UploadFile = File(...),
    chars: str = Form(""),
    locked: str = Form(""),
) -> HTMLResponse:
    try:
        base_data = await read_upload(base_file, "底库")
        patch_data = await read_upload(patch_file, "补字库")
        base = Psf2Font.parse(base_data, name=f"底库 {base_file.filename or ''}".strip())
        patch = Psf2Font.parse(patch_data, name=f"补字库 {patch_file.filename or ''}".strip())
        targets = parse_chars(chars)
        locked_set = parse_locked(locked)
        result = patch_font(base, patch, targets, locked_set)
    except (FontFormatError, PatchFailure) as exc:
        return HTMLResponse(page("修补失败", render_failure(exc.category, exc.detail)), status_code=400)

    now = datetime.now()
    filename = f"patched_{now:%Y%m%d_%H%M%S}.psf2"
    app.state.last_result = {
        "bytes": result.font_bytes,
        "filename": filename,
        "time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "stats": result,
    }
    return HTMLResponse(page("修补成功", render_success(result, filename, app.state.last_burn)))


@app.get("/download")
async def download() -> Response:
    last = app.state.last_result
    if last is None:
        return HTMLResponse(
            page("还没有成品", "<p class='err'>尚未生成过成品字库，请先在<a href='/'>修字台</a>完成一次修补。</p>"),
            status_code=404,
        )
    return Response(
        content=last["bytes"],
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{last["filename"]}"'},
    )


@app.post("/burn", response_class=HTMLResponse)
async def do_burn(
    font_file: UploadFile = File(...),
    backup_file: UploadFile = File(...),
    font_start: str = Form(""),
) -> HTMLResponse:
    """烧录导出：新 PSF2 + 终端备份 + 字库起始地址 → 只含变化页的 Intel HEX。"""
    try:
        font_data = await read_upload(font_file, "字库", MAX_UPLOAD)
        backup_data = await read_upload(backup_file, "备份", MAX_HEX_UPLOAD)
        font = Psf2Font.parse(font_data, name=f"字库 {font_file.filename or ''}".strip())
        if not font_start.strip():
            raise PatchFailure("输入无效", "请填写字库起始地址（十进制或 0x 十六进制）")
        start = parse_address(font_start)
        image = parse_hex(backup_data, name=f"备份 {backup_file.filename or ''}".strip())
        plan = build_burn_plan(b"".join(font.bitmaps), image, start)
    except (FontFormatError, PatchFailure, HexError, BurnError) as exc:
        return HTMLResponse(
            page("烧录导出被拒", render_burn_failure(exc.category, exc.detail)), status_code=400
        )

    if plan.no_change:
        # 没有变化：不出新文件，页面明确提示无需烧录；上一份烧录文件保留可下载
        return HTMLResponse(page("无需烧录", render_burn_no_change(plan)))

    now = datetime.now()
    filename = f"burn_{start:08X}_{now:%Y%m%d_%H%M%S}.hex"
    app.state.last_burn = {
        "bytes": plan.hex_bytes,
        "filename": filename,
        "time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "plan": plan,
        "font_name": font_file.filename or "",
        "backup_name": backup_file.filename or "",
    }
    return HTMLResponse(page("烧录文件已生成", render_burn_success(plan, filename)))


@app.get("/download_hex")
async def download_hex() -> Response:
    last = app.state.last_burn
    if last is None:
        return HTMLResponse(
            page(
                "还没有烧录文件",
                "<p class='err'>尚未生成过烧录文件，请先在<a href='/burn'>烧录导出</a>生成。</p>",
            ),
            status_code=404,
        )
    return Response(
        content=last["bytes"],
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{last["filename"]}"'},
    )


@app.get("/samples", response_class=HTMLResponse)
async def samples_index() -> str:
    items = "".join(
        f"<li><a href='/samples/{esc(name)}'>{esc(name)}</a>：{esc(desc)}</li>"
        for name, desc in SAMPLE_FILES.items()
    )
    return page("样库目录", f"<h1>样库目录</h1><ul>{items}</ul><p><a href='/'>返回修字台</a></p>")


@app.get("/samples/{filename}")
async def sample_file(filename: str) -> Response:
    if filename not in SAMPLE_FILES:
        return HTMLResponse(
            page("没有此样库", f"<p class='err'>没有样库 {esc(filename)}。</p><p><a href='/samples'>样库目录</a></p>"),
            status_code=404,
        )
    path = SAMPLES_DIR / filename
    if not path.is_file():
        return HTMLResponse(
            page("样库缺失", f"<p class='err'>样库文件 {esc(filename)} 尚未生成，请运行 samples/make_samples.py。</p>"),
            status_code=404,
        )
    return FileResponse(path, media_type="application/octet-stream", filename=filename)


async def read_upload(upload: UploadFile, label: str, limit: int = MAX_UPLOAD) -> bytes:
    data = await upload.read()
    if not data:
        raise PatchFailure("输入无效", f"{label}没有收到文件内容")
    if len(data) > limit:
        raise PatchFailure("输入无效", f"{label}文件过大（{len(data)} 字节，上限 {limit} 字节）")
    return data


# ------------------------------------------------------------------ 页面渲染
def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{esc(title)} · 救援终端字库修字台</title>
<style>
body {{ font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; margin: 2rem auto; max-width: 60rem; padding: 0 1rem; color: #222; }}
h1 {{ border-bottom: 3px solid #2c5; padding-bottom: .3rem; }}
fieldset {{ margin: 1rem 0; border: 1px solid #bbb; border-radius: 6px; }}
label {{ display: block; margin: .5rem 0 .2rem; font-weight: bold; }}
input[type=text] {{ width: 100%; box-sizing: border-box; padding: .3rem; }}
button {{ padding: .5rem 2rem; font-size: 1rem; background: #2c5; color: #fff; border: 0; border-radius: 6px; cursor: pointer; }}
table {{ border-collapse: collapse; margin: .8rem 0; }}
th, td {{ border: 1px solid #bbb; padding: .3rem .8rem; text-align: left; }}
th {{ background: #eef7ee; }}
.err {{ color: #b00; font-weight: bold; }}
.ok {{ color: #270; font-weight: bold; }}
.note {{ color: #555; font-size: .92rem; }}
code {{ background: #f2f2f2; padding: 0 .3rem; border-radius: 3px; }}
nav a {{ margin-right: 1rem; }}
</style>
</head>
<body>
<nav><a href="/">修字台</a><a href="/burn">烧录导出</a><a href="/download">下载当前成品</a><a href="/samples">样库目录</a></nav>
{body}
</body>
</html>"""


def last_result_block() -> str:
    last = app.state.last_result
    if last is None:
        return "<p class='note'>当前没有可下载的成品。</p>"
    r: PatchResult = last["stats"]
    return f"""<h2>当前成品</h2>
<p>生成时间：{esc(last['time'])}　<a href="/download">下载 {esc(last['filename'])}</a></p>
<table>
<tr><th>换字字符数</th><th>改位字符数</th><th>空位数</th><th>共用字位数</th><th>锁定字位数</th></tr>
<tr><td>{r.replaced}</td><td>{r.moved}</td><td>{r.free_positions}</td><td>{r.shared_positions}</td><td>{len(r.locked)}</td></tr>
</table>"""


def render_home() -> str:
    return f"""<h1>救援终端字库修字台</h1>
<p>旧工具按字位画图标，新菜单按 Unicode 取字。上传底库与补字库，选中字符换用补字库的点阵，
其余字符照旧，锁定字位原样保留；相同点阵自动共用字位，腾得出位置就能完成修补。</p>
<form method="post" action="/patch" enctype="multipart/form-data">
<fieldset><legend>字库（只收 16×16 点阵、256 字位、单字符映射的 PSF2）</legend>
<label>底库（.psf2）</label><input type="file" name="base_file" required>
<label>补字库（.psf2）</label><input type="file" name="patch_file" required>
</fieldset>
<fieldset><legend>修补参数</legend>
<label>要换的字符（直接键入，空白和逗号只作分隔）</label>
<input type="text" name="chars" placeholder="例如：春夏秋冬">
<label>旧工具锁定的字位（0~255，支持 0x 十六进制与 a-b 区间）</label>
<input type="text" name="locked" placeholder="例如：0, 7, 0x20, 64-79">
</fieldset>
<button type="submit">开始修补</button>
</form>
<h2>拒收与报错</h2>
<p class="note">坏魔数、截断、无效映射、规格不符（非 16×16 / 非 256 字位 / 缺映射表）、缺字、
装不下都会报出原因；修补失败不影响已生成的成品，上一份成品仍可下载。</p>
<h2>样库</h2>
<ul>
<li><a href="/samples/base.psf2">base.psf2</a>：底库样例（U+4E00–U+4EFF，256 字位）</li>
<li><a href="/samples/patch.psf2">patch.psf2</a>：补字库样例（前 32 字位为 U+4E00–U+4E1F 的新点阵）</li>
<li><a href="/samples/shared.psf2">shared.psf2</a>：共享字位样例（多字位点阵重复，修补后可腾出空位）</li>
<li><a href="/samples/truncated.psf2">truncated.psf2</a>：截断样例（点阵数据被截断，用于验证拒收）</li>
<li><a href="/samples/badmagic.psf2">badmagic.psf2</a>：坏魔数样例（用于验证拒收）</li>
</ul>
<p><a href="/burn">烧录导出：PSF2 + Intel HEX 备份 → 只含变化页的烧录文件</a></p>
{last_result_block()}"""


def render_success(result: PatchResult, filename: str, burn=None) -> str:
    rows = "".join(
        f"<tr><td>{esc(m.char)}</td><td>U+{ord(m.char):04X}</td>"
        f"<td>{m.old_pos}</td><td>{m.new_pos}</td></tr>"
        for m in result.moves[:100]
    )
    moves_table = (
        f"""<h2>改位明细（前 {min(len(result.moves), 100)} 条）</h2>
<table><tr><th>字符</th><th>码位</th><th>原字位</th><th>新字位</th></tr>{rows}</table>"""
        if result.moves
        else "<p class='note'>没有字符改动字位。</p>"
    )
    burn_hint = (
        f"<p>上一份烧录文件仍可下载：<a href='/download_hex'>{esc(burn['filename'])}</a>（{esc(burn['time'])}）</p>"
        if burn
        else ""
    )
    locked_text = "、".join(map(str, result.locked)) if result.locked else "无"
    return f"""<h1 class='ok'>修补成功</h1>
<table>
<tr><th>换字字符数</th><td>{result.replaced}</td></tr>
<tr><th>改位字符数</th><td>{result.moved}</td></tr>
<tr><th>空位数</th><td>{result.free_positions}</td></tr>
<tr><th>共用字位数</th><td>{result.shared_positions}</td></tr>
<tr><th>锁定字位</th><td>{esc(locked_text)}</td></tr>
</table>
<p><a href="/download"><button>下载成品 {esc(filename)}</button></a></p>
<p><a href="/burn">用这份成品生成烧录文件 →</a></p>
<p class='note'>成品仍是 16×16、256 字位、单字符映射的 PSF2，可再作底库继续修补；
按字位和按字符读回的点阵均已通过本次修补校验。</p>
{burn_hint}
{moves_table}
<p><a href="/">返回修字台</a></p>"""


def render_failure(category: str, detail: str) -> str:
    last = app.state.last_result
    keep = (
        f"<p>上一份成品仍可下载：<a href='/download'>{esc(last['filename'])}</a>（{esc(last['time'])}）</p>"
        if last
        else "<p class='note'>尚没有生成过成品。</p>"
    )
    return f"""<h1 class='err'>修补失败：{esc(category)}</h1>
<p class='err'>{esc(detail)}</p>
{keep}
<p><a href="/">返回修字台</a></p>"""


def render_burn_home() -> str:
    last = app.state.last_burn
    if last is None:
        current = "<p class='note'>当前没有可下载的烧录文件。</p>"
    else:
        plan: BurnPlan = last["plan"]
        current = (
            f"<h2>当前烧录文件</h2><p>生成时间：{esc(last['time'])}　"
            f"<a href='/download_hex'>下载 {esc(last['filename'])}</a></p>"
            f"<p>字库区 0x{plan.font_start:08X}–0x{plan.font_end - 1:08X}，"
            f"变化 {plan.changed_bytes} 字节，导出 {len(plan.pages)} 页（{plan.export_bytes} 字节）。</p>"
        )
    font_hint = app.state.last_result
    prefill = ""
    if font_hint:
        prefill = (
            f"<p class='note'>当前成品 {esc(font_hint['filename'])} 可直接作为“字库”上传："
            f"<a href='/download'>下载</a>。</p>"
        )
    return f"""<h1>烧录导出</h1>
<p>检修员上传修字台生成的 PSF2 与终端的 Intel HEX 备份，填写字库在终端地址空间中的起始地址。
烧录器按对齐的 256 字节页擦写：本页按字位顺序把 8192 字节点阵铺入字库区，
只导出点阵有变化的整页，页内其余字节（例如同页的校准数据）一律照备份原值保留。</p>
<form method="post" action="/burn" enctype="multipart/form-data">
<fieldset><legend>输入（字库为 PSF2；备份只收 00、01、04 型记录）</legend>
<label>修字台生成的 PSF2</label><input type="file" name="font_file" required>
<label>终端 Intel HEX 备份</label><input type="file" name="backup_file" required>
<label>字库起始地址（终端地址空间，十进制或 0x 十六进制）</label>
<input type="text" name="font_start" value="0xC880" required>
</fieldset>
<button type="submit">生成烧录文件</button>
</form>
{prefill}
<h2>拒收与报错</h2>
<p class="note">备份记录截断、校验和有误、同一地址的字节值冲突、只含不支持类型的记录、
缺少 01 型结束记录，以及字库区或待烧页缺原值时，都会标出错处并拒绝本次导出；
拒绝不影响上一份烧录文件。</p>
<h2>样件</h2>
<ul>
<li><a href="/samples/backup.hex">backup.hex</a>：完整备份（字库区 0xC880 起，跨 64 KiB 边界，末页含校准数据）</li>
<li><a href="/samples/missing_page.hex">missing_page.hex</a>：缺原值（只留字库区，缺页面邻接字节）</li>
<li><a href="/samples/conflict.hex">conflict.hex</a>：同一地址两个不同字节值</li>
<li><a href="/samples/trunc_tail.hex">trunc_tail.hex</a>：尾部数据记录被截断</li>
<li><a href="/samples/badsum.hex">badsum.hex</a>：校验和错误</li>
<li><a href="/samples/big_1mib.hex">big_1mib.hex</a>：1 MiB 无关数据 + 字库区，用于实测耗时与内存</li>
</ul>
{current}"""


def render_burn_success(plan: BurnPlan, filename: str) -> str:
    rows = "".join(
        f"<tr><td>{i + 1}</td><td>0x{p.start:08X}–0x{p.start + plan.page_size - 1:08X}</td>"
        f"<td>{p.changed_bytes}</td><td>{plan.page_size}</td></tr>"
        for i, p in enumerate(plan.pages)
    )
    return f"""<h1 class='ok'>烧录文件已生成</h1>
<table>
<tr><th>字库区</th><td>0x{plan.font_start:08X}–0x{plan.font_end - 1:08X}（8192 字节）</td></tr>
<tr><th>点阵变化字节数</th><td>{plan.changed_bytes}</td></tr>
<tr><th>待烧页数</th><td>{len(plan.pages)}（每页 {plan.page_size} 字节，共 {plan.export_bytes} 字节）</td></tr>
<tr><th>字库区跨 64 KiB 边界</th><td>{"是" if (plan.font_start >> 16) != ((plan.font_end - 1) >> 16) else "否"}</td></tr>
</table>
<h2>待烧页地址</h2>
<table><tr><th>#</th><th>页地址</th><th>页内变化字节</th><th>导出字节</th></tr>{rows}</table>
<p><a href="/download_hex"><button>下载烧录文件 {esc(filename)}</button></a></p>
<p class='note'>烧录文件为 Intel HEX：只含上列整页，页内字库以外的字节取备份原值；
写入时先擦除整页，再按 00 型数据记录写入。</p>
<p><a href="/burn">返回烧录导出</a>　<a href="/">返回修字台</a></p>"""


def render_burn_no_change(plan: BurnPlan) -> str:
    last = app.state.last_burn
    keep = (
        f"<p>上一份烧录文件仍可下载：<a href='/download_hex'>{esc(last['filename'])}</a>"
        f"（{esc(last['time'])}）</p>"
        if last
        else ""
    )
    return f"""<h1 class='ok'>无需烧录</h1>
<p>字库区 0x{plan.font_start:08X}–0x{plan.font_end - 1:08X} 的 8192 字节点阵与备份逐字节一致，
没有点阵变化的页，因此不生成烧录文件。</p>
<p class='note'>上传的备份已经包含这份字库；若只想复核，可直接比对按字位读回的点阵。</p>
{keep}
<p><a href="/burn">返回烧录导出</a></p>"""


def render_burn_failure(category: str, detail: str) -> str:
    last = app.state.last_burn
    keep = (
        f"<p>上一份烧录文件仍可下载：<a href='/download_hex'>{esc(last['filename'])}</a>"
        f"（{esc(last['time'])}）</p>"
        if last
        else "<p class='note'>尚没有生成过烧录文件。</p>"
    )
    return f"""<h1 class='err'>烧录导出被拒：{esc(category)}</h1>
<p class='err'>{esc(detail)}</p>
{keep}
<p><a href="/burn">返回烧录导出</a></p>"""
