"""
준공도면(PDF) 전용 처리 — 첨부 검사 + 융착번호 라벨 직접 읽기 (AI 없이 PDF 내부 글자로).

· 첨부 검사 (check_upload)
  - PDF 만 허용
  - AutoCAD "DWG To PDF.pc3" 출력만 허용: PDF 의 '만든 프로그램'(Producer)에 "pdfplot" 이 있어야 함
    (2026-12 시험 도면 44건: pdfplot 25건 / Microsoft Print To PDF 17건 / 기타 2건 —
     Print To PDF·편집 프로그램으로 다시 저장한 파일은 융착번호 글자 정보가 없음)
  - 화면에 세로로 보이는(돌아간) 도면은 받지 않음 — 쪽 크기 + 회전(/Rotate) 값으로 판단
· 라벨 읽기 (extract_labels)
  - 글꼴이 TrueType 이면 쪽 글자층에, SHX 글꼴이면 주석(Annotation)의 /Contents 에 글자가 들어 있음
    (AutoCAD PDFSHX 기본값 1 — SHX 글자를 주석으로 함께 저장)
  - "E/F D05" / "EA1" 같은 융착번호만 골라냄. "E/F S/T 75X63mm" 같은 부속 표기는 해당 없음
  - 2026-12 시험: pdfplot 도면 25건 모두 사람이 확인한 라벨과 일치 (AI 판독은 같은 도면에서 1회 오독)
· 평면연장 (plan_length) — 입체도 배관 길이를 수평(평면연장)·수직으로 나눠 합산, 연장표 합계와 대조
  (pdfplumber 사용 — MIT 라이선스. 2026-12 시험 도면 26건 모두 사람이 본 값과 일치, 1장 0.5~4.3초)
"""
import io
import logging
import math
import re

log = logging.getLogger(__name__)

# 'E/F' 접두어가 붙은 라벨 — 한 줄에 다른 글자와 붙어 나와도 찾음 (예: "315mmE/F B05")
_EF_LABEL_RE = re.compile(r"E\s*/\s*F\s*([A-Z]{1,2})(\d{1,2})(?!\d)")
# 접두어 없는 라벨 — 한 줄(또는 주석 하나)이 라벨 하나뿐일 때만 (예: "EA1", "D05", "C1")
_BARE_LABEL_RE = re.compile(r"^(E?[A-Z])(\d{1,2})$")

# 형식 거절(PDF 아님·열 수 없음·DWG To PDF.pc3 출력물 아님) 시 화면 안내 — 세 경우 같은 문구.
# 구체적 사유(만든 프로그램 등)는 서버 로그에만 남김.
# 브라우저 알림창 폭(한글 약 35자)을 넘지 않도록 줄바꿈을 직접 넣음
FORMAT_REJECT_MSG = ("준공도면(PDF)이 허용되지 않는 첨부형식입니다.\n"
                     "오토캐드에서 PDF 출력 시 프린터를\n"
                     "'DWG To PDF.pc3'로 선택하세요.\n\n"
                     "아울러, 도면은 여러 장 합치지 말고\n"
                     "장마다 출력해서 모두 첨부하세요.\n\n"
                     "(자세한 내용은 '준공도면(PDF)' 첨부 입력란의\n"
                     "물음표(?)를 확인하세요.)")


def _open(data: bytes):
    from pypdf import PdfReader
    return PdfReader(io.BytesIO(data))


def producer_of(data: bytes) -> str:
    try:
        meta = _open(data).metadata
        return str((meta or {}).get("/Producer") or "")
    except Exception as e:
        log.warning("준공도면 Producer 읽기 실패: %s", e)
        return ""


def _portrait_pages(reader) -> list[int]:
    """화면에 세로로 보이는 쪽 번호(1부터)."""
    out = []
    for i, page in enumerate(reader.pages, 1):
        box = page.mediabox
        w, h = float(box.width), float(box.height)
        rot = int(page.get("/Rotate", 0) or 0) % 360
        if rot in (90, 270):
            w, h = h, w
        if h > w:
            out.append(i)
    return out


def check_upload(filename: str, data: bytes) -> str | None:
    """첨부 가능하면 None, 아니면 사유(사용자에게 보여줄 문장)."""
    if not (filename or "").lower().endswith(".pdf"):
        log.warning("준공도면 형식 거절(%s): PDF 아님", filename)
        return FORMAT_REJECT_MSG
    try:
        reader = _open(data)
        meta = reader.metadata or {}
        producer = str(meta.get("/Producer") or "")
    except Exception as e:
        log.warning("준공도면 PDF 열기 실패(%s): %s", filename, e)
        return FORMAT_REJECT_MSG
    if "pdfplot" not in producer.lower():
        log.warning("준공도면 형식 거절(%s): DWG To PDF.pc3 출력물 아님 (만든 프로그램: %s)",
                    filename, producer.strip() or "표기 없음")
        return FORMAT_REJECT_MSG
    try:
        portrait = _portrait_pages(reader)
    except Exception as e:
        log.warning("준공도면 방향 확인 실패(%s): %s — 방향 검사 생략", filename, e)
        portrait = []
    if portrait:
        pages = ", ".join(map(str, portrait))
        return (f"도면이 세로 방향입니다({pages}쪽).\n"
                "플롯(인쇄) 창의 '도면 방향'을 가로로 바꿔\n"
                "다시 출력해 첨부하세요.")
    return None


def _pick(lines: list[str]) -> list[str]:
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        ef = _EF_LABEL_RE.findall(line)
        if ef:
            out += [a + b for a, b in ef]
        else:
            m = _BARE_LABEL_RE.match(line)
            if m:
                out.append(m.group(1) + m.group(2))
    return out


def extract_labels(data: bytes) -> list[str] | None:
    """융착번호 라벨 목록(중복 포함, 도면에 적힌 수만큼). 글자 정보를 못 읽으면 None."""
    try:
        reader = _open(data)
    except Exception as e:
        log.warning("준공도면 라벨 읽기 — PDF 열기 실패: %s", e)
        return None
    text_lines, annot_lines = [], []
    for page in reader.pages:
        try:
            text_lines += (page.extract_text() or "").splitlines()
        except Exception as e:
            log.warning("준공도면 글자층 읽기 실패: %s", e)
        try:
            for a in page.get("/Annots") or []:
                c = a.get_object().get("/Contents")
                if c:
                    annot_lines += str(c).splitlines()
        except Exception as e:
            log.warning("준공도면 주석 읽기 실패: %s", e)
    labels = _pick(text_lines) + _pick(annot_lines)
    return labels or None


def label_number(label: str) -> int | None:
    """라벨의 숫자 부분 (D05 → 5, EA1 → 1)."""
    m = re.search(r"(\d+)$", label or "")
    return int(m.group(1)) if m else None


# ── 평면연장(수평)·수직연장 — 입체도 글자·선 정보 (pdfplumber) ─────────────

_LEN_NUM_RE = re.compile(r"\d+\.\d+")
_NEW_PIPE_RGB = (0, 255, 0)          # 신설관 선 색(초록)
_GRAY_RGB = {(219, 219, 219), (128, 128, 128)}


def _rgb(col):
    """pdfplumber 색 값 → (r,g,b) 0~255. 알 수 없으면 None."""
    if col is None:
        return None
    if isinstance(col, (int, float)):
        col = (col,)
    col = tuple(col)
    try:
        if len(col) == 1:
            v = round(float(col[0]) * 255); return (v, v, v)
        if len(col) == 3:
            return tuple(round(float(c) * 255) for c in col)
        if len(col) == 4:
            c, m, y, k = (float(v) for v in col)
            return tuple(round(255 * (1 - x) * (1 - k)) for x in (c, m, y))
    except (TypeError, ValueError):
        return None
    return None


def _ang(dx, dy):
    return abs(math.degrees(math.atan2(dy, dx))) % 180


def _adiff(a, b):
    d = abs(a - b) % 180
    return min(d, 180 - d)


def _tokens(page):
    """글자(char)를 흐름 순서대로 묶어 낱말 토큰 [(글자, x0,top,x1,bottom, 색, 각도)]."""
    out, cur = [], None
    for ch in page.chars:
        t = ch["text"]
        a, b = ch["matrix"][0], ch["matrix"][1]
        # pdfplumber 의 matrix 는 쪽 회전이 이미 반영된 좌표(위가 +y) → 화면 좌표(아래가 +y)
        ang = _ang(a, -b)
        col = _rgb(ch.get("non_stroking_color"))
        box = (ch["x0"], ch["top"], ch["x1"], ch["bottom"])
        if t.strip() == "":
            if cur: out.append(cur); cur = None
            continue
        if cur:
            cx = (cur[3] + cur[1]) / 2; cy = (cur[4] + cur[2]) / 2
            nx = (box[0] + box[2]) / 2; ny = (box[1] + box[3]) / 2
            size = max(ch.get("size") or 0, 4)
            near = (abs(box[0] - cur[3]) < size * 0.8 or abs(box[2] - cur[1]) < size * 0.8 or
                    abs(box[1] - cur[4]) < size * 0.8 or abs(box[3] - cur[2]) < size * 0.8)
            near = near and math.hypot(nx - cx, ny - cy) < size * 1.2 + max(cur[3]-cur[1], cur[4]-cur[2])
            if near and _adiff(ang, cur[6]) < 10 and col == cur[5]:
                cur = (cur[0] + t, min(cur[1], box[0]), min(cur[2], box[1]),
                       max(cur[3], box[2]), max(cur[4], box[3]), col, cur[6])
                continue
            out.append(cur)
        cur = (t, *box, col, ang)
    if cur:
        out.append(cur)
    for an in page.annots:   # SHX 글꼴 도면: 글자가 주석(/Contents)에 들어 있음
        c = (an.get("contents") or "").strip()
        if c:
            out.append((c, an["x0"], an["top"], an["x1"], an["bottom"], (0, 0, 0), None))
    return out


def _segments(page):
    segs = []
    for obj in list(page.lines) + list(page.curves) + list(page.rects):
        rgb = _rgb(obj.get("stroking_color"))
        pts = obj.get("pts") or []
        if obj["object_type"] == "rect":
            x0, t, x1, b = obj["x0"], obj["top"], obj["x1"], obj["bottom"]
            pts = [(x0, t), (x1, t), (x1, b), (x0, b), (x0, t)]
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            L = math.hypot(bx - ax, by - ay)
            if L > 0:
                segs.append((ax, ay, bx, by, L, rgb, obj))
    return segs


def plan_length(data: bytes) -> dict | None:
    """입체도 배관 길이를 수평(평면연장)·수직으로 나눠 합산 — AI 없이 PDF 글자·선 정보로.

    반환: {"수평": m, "수직": m, "연장표": 연장표 합계 m|None, "항목": [(값, "수평"|"수직")], "일치": bool}
          "일치" = 수평+수직 이 연장표 합계와 같음(0.05m 이내) — 다르면 값을 믿지 않는다.
          연장표를 못 찾으면 None.
    규칙 (2026-12 도면 26건으로 확인, 26건 모두 사람이 본 값과 일치):
     1) 길이 숫자: 'd.d' 형식(m 표기 없음 — 깊이·치수는 m 표기), 회색(평면도 바탕) 아님, 연장표 위쪽
     2) '평 면 도' 제목 아래 검정 틀(평면도) 안 숫자 제외
     3) 신설관 초록(0,255,0) 선 중 길이 6pt 이상만 배관으로 봄 (융착점 동그라미·기호 조각 제외)
     4) 숫자에서 12pt 안에 그런 선이 없으면 길이 숫자가 아님
     5) 후보 선(가장 가까운 거리 +3pt 이내) 중 글자 기울기와 같은 방향 선 우선, 없으면 가장 가까운 선
     6) 그 선이 세로(90°±5°)면 수직, 아니면 수평 (강관 구간도 수평이면 평면연장에 포함)
    """
    import time
    import pdfplumber
    t0 = time.perf_counter()
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as e:
        log.warning("준공도면 연장 계산: PDF 열기 실패: %s", e)
        return None
    with pdf:
        hor = ver = 0.0; items = []; table = None; got = False
        for page in pdf.pages:
            toks = _tokens(page)
            segs = _segments(page)
            norm = lambda s: re.sub(r"\s", "", s)
            # 연장표: '연 장(m)' 머리글(가장 왼쪽 = 관경별 연장 칸) + '합 계' 행
            hdrs = [(h["x0"], h["top"], h["x1"], h["bottom"]) for h in page.search(r"연\s*장\s*\(m\)")]
            hdrs += [t[1:5] for t in toks if t[6] is None and norm(t[0]) == "연장(m)"]
            if not hdrs:
                continue
            got = True
            col = min(hdrs, key=lambda h: h[0]); tab_top = min(h[1] for h in hdrs)
            tots = [(h["x0"], h["top"], h["x1"], h["bottom"]) for h in page.search(r"합\s*계")]
            tots += [t[1:5] for t in toks if t[6] is None and norm(t[0]) == "합계"]
            tots = [h for h in tots if h[1] > tab_top]
            if tots:
                tt = max(tots, key=lambda h: h[1]); ym = (tt[1] + tt[3]) / 2
                v = [t for t in toks if abs((t[2] + t[4]) / 2 - ym) < 5 and t[1] > col[0] - 25
                     and t[3] < col[2] + 25 and re.fullmatch(r"\d+(\.\d+)?", t[0])]
                if v:
                    table = (table or 0) + float(min(v, key=lambda t: t[1])[0])
            # 평면도 틀
            frames = []
            titles = [("평면도", h["x0"], h["top"], h["x1"], h["bottom"]) for h in page.search(r"평\s*면\s*도")]
            for t in list(toks) + titles:
                if not norm(t[0]).startswith("평면도"):
                    continue
                cx = (t[1] + t[3]) / 2; best = None
                for r in page.rects:
                    if _rgb(r.get("stroking_color")) != (0, 0, 0):
                        continue
                    w, h = r["x1"] - r["x0"], r["bottom"] - r["top"]
                    if w * h < 0.05 * page.width * page.height:
                        continue
                    if r["x0"] <= cx <= r["x1"] and t[4] - 5 <= r["top"] <= t[4] + 60:
                        if best is None or w * h < best[4]:
                            best = (r["x0"], r["top"], r["x1"], r["bottom"], w * h)
                if best:
                    frames.append(best)
            pipes = [s for s in segs if s[5] == _NEW_PIPE_RGB and s[4] >= 6]
            for t in toks:
                if not _LEN_NUM_RE.fullmatch(t[0]) or t[5] in _GRAY_RGB or t[4] >= tab_top - 5:
                    continue
                cx, cy = (t[1] + t[3]) / 2, (t[2] + t[4]) / 2
                if any(f[0] <= cx <= f[2] and f[1] <= cy <= f[3] for f in frames):
                    continue
                cand = []
                for ax, ay, bx, by, L, _rgbv, _o in pipes:
                    vx, vy = bx - ax, by - ay
                    u = max(0, min(1, ((cx - ax) * vx + (cy - ay) * vy) / (L * L)))
                    cand.append((math.hypot(ax + u * vx - cx, ay + u * vy - cy), _ang(vx, vy)))
                if not cand:
                    continue
                dmin = min(cand)[0]
                if dmin > 12:
                    continue
                near = [c for c in cand if c[0] <= dmin + 3]
                pick = min(near)
                if t[6] is not None:
                    same = [c for c in near if _adiff(c[1], t[6]) <= 15]
                    if same:
                        pick = min(same)
                vertical = _adiff(pick[1], 90) <= 5
                val = float(t[0])
                if vertical: ver += val
                else: hor += val
                items.append((t[0], "수직" if vertical else "수평"))
        if not got:
            log.info("준공도면 연장 계산: 연장표를 찾지 못함 (%.2f초)", time.perf_counter() - t0)
            return None
        hor, ver = round(hor, 1), round(ver, 1)
        tab = round(table, 1) if table is not None else None
        match = tab is not None and bool(items) and abs(hor + ver - tab) < 0.05
        log.info("준공도면 연장 계산: 수평 %s / 수직 %s / 연장표 %s → %s (%.2f초)",
                 hor, ver, tab, "일치" if match else "불일치", time.perf_counter() - t0)
        return {"수평": hor, "수직": ver, "연장표": tab, "항목": items, "일치": match}
