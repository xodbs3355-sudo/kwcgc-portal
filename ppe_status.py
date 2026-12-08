"""산안비 「보호구 지급현황(누계)」 엑셀 — 읽기 + PDF 페이지로 다시 그리기.

업체가 공사마다 행을 추가해 가는 누계 시트. 이 프로그램은 '보호구 지급현황(누계)' 시트만 본다
(같은 파일의 사용항목 안내·첨부예시 시트는 무시).

시트 구조 (2026 양식 기준 — 칸 위치가 아니라 B열 제목 글자로 찾는다):
  B '기준연도' | C 연도 | D~ 제목
  B '작업자명'  | D~ 작업자 이름 (3칸 병합: 안전모·안전화·안전조끼)
  B '보호구 품목' | D~ 품목명
  B '연간 지급횟수' / '최근 지급일' (수식)
  B '공사명' | C '업체명'  ← 이 행 아래가 공사별 지급일 (엑셀 날짜)
"""
from __future__ import annotations

import io
import logging
import re
from datetime import date, datetime

log = logging.getLogger(__name__)

SHEET_NAME = "보호구 지급현황(누계)"
XLSX_EXTS = ("xlsx", "xlsm")


def is_excel(filename: str) -> bool:
    return (filename or "").lower().rsplit(".", 1)[-1] in XLSX_EXTS


def _norm(s) -> str:
    return "".join(str(s or "").split())


def _find_sheet(wb):
    """'보호구 지급현황(누계)' 시트 — 띄어쓰기 차이 허용, 없으면 '지급현황'+'누계' 포함 시트."""
    want = _norm(SHEET_NAME)
    for ws in wb.worksheets:
        if _norm(ws.title) == want:
            return ws
    for ws in wb.worksheets:
        t = _norm(ws.title)
        if "지급현황" in t and "누계" in t:
            return ws
    return None


def _as_date(v, year: int | None) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    m = re.fullmatch(r"\s*(\d{1,2})\s*[/.\-]\s*(\d{1,2})\s*", str(v or ""))
    if m and year:
        try:
            return date(year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def _merged_anchor(ws, row: int, col: int):
    """(row, col) 이 병합 칸 안이면 그 병합의 왼쪽 위 칸 값, 아니면 자기 값."""
    for rng in ws.merged_cells.ranges:
        if rng.min_row <= row <= rng.max_row and rng.min_col <= col <= rng.max_col:
            return ws.cell(rng.min_row, rng.min_col).value
    return ws.cell(row, col).value


def _locate(ws) -> dict:
    """B열(또는 A~C열) 제목 글자로 각 행 위치를 찾는다."""
    labels = {"기준연도": None, "작업자명": None, "보호구품목": None, "공사명": None}
    for r in range(1, min(ws.max_row, 80) + 1):
        for c in range(1, 4):
            t = _norm(ws.cell(r, c).value)
            if t in labels and labels[t] is None:
                labels[t] = (r, c)
    return labels


def read(file_bytes: bytes) -> dict:
    """엑셀 bytes → {'연도', '작업자열': [{'col','작업자','품목'}], '행': [{'row','공사명','업체명','지급': {col: date}}]}
    시트·제목 칸을 못 찾으면 ValueError(사유)."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    except Exception as e:
        raise ValueError(f"엑셀 파일을 열지 못함 ({str(e)[:80]})")
    ws = _find_sheet(wb)
    if ws is None:
        raise ValueError(f"'{SHEET_NAME}' 시트가 없음")
    pos = _locate(ws)
    for key in ("작업자명", "보호구품목", "공사명"):
        if not pos[key]:
            raise ValueError(f"'{SHEET_NAME}' 시트에서 '{key}' 칸을 찾지 못함")
    year = None
    if pos["기준연도"]:
        yr, yc = pos["기준연도"]
        for c in range(yc + 1, yc + 4):
            v = ws.cell(yr, c).value
            if isinstance(v, (int, float)) and 2000 <= int(v) <= 2100:
                year = int(v)
                break
    r_w, c_label = pos["작업자명"]
    r_i = pos["보호구품목"][0]
    r_p, c_p = pos["공사명"]
    first_col = c_p + 2            # 공사명(B)·업체명(C) 다음 열부터 작업자
    cols = []
    for c in range(first_col, ws.max_column + 1):
        item = str(ws.cell(r_i, c).value or "").strip()
        worker = str(_merged_anchor(ws, r_w, c) or "").strip()
        if item and worker:
            cols.append({"col": c, "작업자": worker, "품목": item})
    rows = []
    for r in range(r_p + 1, ws.max_row + 1):
        name = str(ws.cell(r, c_p).value or "").strip()
        comp = str(ws.cell(r, c_p + 1).value or "").strip()
        issued = {}
        for k in cols:
            d = _as_date(ws.cell(r, k["col"]).value, year)
            if d:
                issued[k["col"]] = d
        if name or issued:
            rows.append({"row": r, "공사명": name, "업체명": comp, "지급": issued})
    return {"연도": year, "작업자열": cols, "행": rows, "시트": ws.title}


# ── PDF 다시 그리기 ─────────────────────────────────────────────
# 원본 열 너비·행 높이·글자 크기·굵기·정렬·테두리·배경색을 따라 그린다.
# 작업자가 많으면 가로로 너무 길어져 글자가 작아지므로 작업자 5명씩 끊어 여러 장 (왼쪽 공사명·업체명 열은 매 장 반복).
WORKERS_PER_PAGE = 5
_PX_PER_CHAR = 7.0       # 엑셀 열 너비 1단위 ≈ 7px (96dpi, 근사)
_DPI = 300
_A4_LAND = (3508, 2480)  # A4 가로, 300dpi
_MARGIN = int(10 * _DPI / 25.4)
_BORDER_W = {"thin": 1, "hair": 1, "dotted": 1, "dashed": 1, "medium": 2, "mediumDashed": 2,
             "thick": 3, "double": 3}


def _col_width(ws, col: int) -> float:
    from openpyxl.utils import get_column_letter
    for key, dim in ws.column_dimensions.items():
        lo, hi = dim.min or 0, dim.max or 0
        if (lo <= col <= hi) or key == get_column_letter(col):
            if dim.width:
                return float(dim.width)
    return float(ws.sheet_format.defaultColWidth or (ws.sheet_format.baseColWidth or 8) + 0.71)


def _row_height(ws, row: int) -> float:
    dim = ws.row_dimensions.get(row)
    if dim is not None and dim.height:
        return float(dim.height)
    return float(ws.sheet_format.defaultRowHeight or 15)


def _rgb(color, default=None):
    try:
        v = color.rgb if color is not None else None
        if isinstance(v, str) and len(v) >= 6:
            return "#" + v[-6:]
    except Exception as e:      # 테마 색 등 — 근사색으로
        log.debug("엑셀 색 읽기 실패(근사색 사용): %s", e)
    return default


def _fmt_value(v, number_format: str) -> str:
    if v is None:
        return ""
    if isinstance(v, (datetime, date)):
        if "m" in number_format and "d" in number_format and "y" not in number_format:
            return f"{v.month}/{v.day}"
        return v.strftime("%Y-%m-%d")
    if isinstance(v, (int, float)):
        m = re.search(r'"([^"]+)"', number_format or "")
        n = int(v) if float(v).is_integer() else v
        return f"{n}{m.group(1)}" if m else str(n)
    return str(v)


def render_pdf(file_bytes: bytes) -> bytes:
    """지급현황 시트를 A4 가로 PDF (작업자 5명씩 여러 장) 로."""
    import openpyxl
    from PIL import Image, ImageDraw
    from output import _load_korean_font

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    ws = _find_sheet(wb)
    if ws is None:
        raise ValueError(f"'{SHEET_NAME}' 시트가 없음")
    info = read(file_bytes)
    pos = _locate(ws)
    r_p, c_p = pos["공사명"]
    top_row = min(p[0] for p in pos.values() if p)
    # 출력 행: 머리(제목~공사명 행) + 값이 있는 공사 행만
    out_rows = list(range(top_row, r_p + 1)) + [x["row"] for x in info["행"]]
    fixed_cols = [c_p, c_p + 1]
    name_of: dict[int, str] = {}
    worker_cols: list[list[int]] = []
    groups: list[list[int]] = []      # 작업자 한 명 = 이어진 열 묶음 (안전모·안전화·안전조끼)
    for k in info["작업자열"]:
        if groups and groups[-1][-1] == k["col"] - 1 and groups[-1][0] in name_of and name_of[groups[-1][0]] == k["작업자"]:
            groups[-1].append(k["col"])
        else:
            groups.append([k["col"]])
        name_of[k["col"]] = k["작업자"]
    for i in range(0, len(groups), WORKERS_PER_PAGE):
        worker_cols.append([c for g in groups[i:i + WORKERS_PER_PAGE] for c in g])
    if not worker_cols:
        worker_cols = [[]]

    merges = list(ws.merged_cells.ranges)
    pages = []
    for wcols in worker_cols:
        cols = fixed_cols + wcols
        widths = [_col_width(ws, c) * _PX_PER_CHAR for c in cols]
        heights = [_row_height(ws, r) * 96 / 72 for r in out_rows]
        avail_w, avail_h = _A4_LAND[0] - 2 * _MARGIN, _A4_LAND[1] - 2 * _MARGIN
        k = min(avail_w / sum(widths), avail_h / sum(heights))   # 96dpi px → 300dpi 페이지 px
        xs = [_MARGIN]
        for w in widths:
            xs.append(xs[-1] + w * k)
        ys = [_MARGIN]
        for h in heights:
            ys.append(ys[-1] + h * k)
        col_idx = {c: i for i, c in enumerate(cols)}
        row_idx = {r: i for i, r in enumerate(out_rows)}
        page = Image.new("RGB", _A4_LAND, "white")
        draw = ImageDraw.Draw(page)

        def merge_of(r, c):
            for m in merges:
                if m.min_row <= r <= m.max_row and m.min_col <= c <= m.max_col:
                    return m
            return None

        drawn = set()
        for r in out_rows:
            for c in cols:
                m = merge_of(r, c)
                if m:
                    vis_c = [x for x in cols if m.min_col <= x <= m.max_col]
                    vis_r = [x for x in out_rows if m.min_row <= x <= m.max_row]
                    key = (m.coord, tuple(vis_c))
                    if key in drawn:
                        continue
                    drawn.add(key)
                    x0, x1 = xs[col_idx[vis_c[0]]], xs[col_idx[vis_c[-1]] + 1]
                    y0, y1 = ys[row_idx[vis_r[0]]], ys[row_idx[vis_r[-1]] + 1]
                    cell = ws.cell(m.min_row, m.min_col)
                    edge = {"left": ws.cell(m.min_row, vis_c[0]).border.left,
                            "right": ws.cell(m.min_row, vis_c[-1]).border.right,
                            "top": ws.cell(m.min_row, vis_c[0]).border.top,
                            "bottom": ws.cell(m.max_row if m.max_row in row_idx else vis_r[-1], vis_c[0]).border.bottom}
                else:
                    x0, x1 = xs[col_idx[c]], xs[col_idx[c] + 1]
                    y0, y1 = ys[row_idx[r]], ys[row_idx[r] + 1]
                    cell = ws.cell(r, c)
                    b = cell.border
                    edge = {"left": b.left, "right": b.right, "top": b.top, "bottom": b.bottom}
                    if c == cols[-1] and not getattr(b.right, "style", None):
                        edge["right"] = ws.cell(r, c + 1).border.left     # 페이지 끝 열: 옆 칸의 왼쪽 선을 빌림
                fill = None
                if cell.fill is not None and cell.fill.fill_type == "solid":
                    fill = _rgb(cell.fill.fgColor, "#f2f2f2")
                if fill and fill.lower() != "#ffffff":
                    draw.rectangle((x0, y0, x1, y1), fill=fill)
                for side, (p0, p1) in {"left": ((x0, y0), (x0, y1)), "right": ((x1, y0), (x1, y1)),
                                       "top": ((x0, y0), (x1, y0)), "bottom": ((x0, y1), (x1, y1))}.items():
                    st = getattr(edge[side], "style", None)
                    if st:
                        draw.line((p0, p1), fill=_rgb(edge[side].color, "#000000") or "#000000",
                                  width=max(2, int(_BORDER_W.get(st, 1) * 2.2)))
                text = _fmt_value(cell.value, cell.number_format)
                if not text:
                    continue
                f = cell.font
                size_px = max(10, int((f.sz or 11) * 96 / 72 * k))   # pt → 96dpi px → 페이지 px
                bold = bool(f.b)
                color = _rgb(f.color, "#000000") or "#000000"
                pad = 6 * k
                while True:   # 칸보다 글자가 넓으면 줄임 (엑셀 '셀에 맞춤'과 같은 효과 — 글꼴이 달라 폭이 다를 수 있음)
                    font = _load_korean_font(size_px)
                    tb = draw.textbbox((0, 0), text, font=font, stroke_width=1 if bold else 0)
                    tw, th = tb[2] - tb[0], tb[3] - tb[1]
                    if tw <= (x1 - x0) - 2 * pad or size_px <= 10:
                        break
                    size_px -= 2
                h = (cell.alignment.horizontal or "general")
                if h == "center" or (h == "general" and isinstance(cell.value, (int, float, datetime, date))):
                    tx = (x0 + x1 - tw) / 2 if h == "center" else x1 - pad - tw
                elif h == "right":
                    tx = x1 - pad - tw
                else:
                    tx = x0 + pad
                tx = max(x0 + 1, tx) if tw < (x1 - x0) else (x0 + x1 - tw) / 2
                ty = (y0 + y1 - th) / 2 - tb[1]
                draw.text((tx, ty), text, fill=color, font=font,
                          stroke_width=1 if bold else 0, stroke_fill=color)
        pages.append(page)

    buf = io.BytesIO()
    pages[0].save(buf, format="PDF", resolution=float(_DPI), save_all=True, append_images=pages[1:])
    return buf.getvalue()
