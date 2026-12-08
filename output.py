"""
검토 결과 첨부 파일 PDF 병합 출력.
"""
import io
import logging
import os

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter, PdfReader
from pypdf.annotations import Link
from pypdf.generic import Fit


log = logging.getLogger(__name__)

# A4 — 300 DPI 기준 픽셀
A4_W_PX = 2480   # 210mm × 300/25.4
A4_H_PX = 3508   # 297mm × 300/25.4
MM_TO_PX = 300 / 25.4  # 1mm ≈ 11.81px @ 300DPI
PX_TO_PT = 72.0 / 300.0  # PIL 픽셀(300DPI) → PDF user space(pt)
A4_H_PT = A4_H_PX * PX_TO_PT  # ≈ 841.92pt

# 저장소에 번들된 한글 폰트 (OFL 라이선스) — 운영 서버에 한글 폰트가
# 없어도 깨지지 않도록 보장
_BUNDLED_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "static", "fonts", "NanumGothic.ttf")


def _load_korean_font(size: int) -> ImageFont.ImageFont:
    """한글 지원 폰트 로드. 번들 폰트 우선, 실패 시 시스템 폰트, 최후 기본."""
    candidates = [
        _BUNDLED_FONT,                                             # 저장소 번들 (1순위)
        "malgun.ttf",                                              # Windows 맑은 고딕
        "MalgunGothic.ttf",
        "NanumGothic.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",         # Linux Nanum
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",            # Linux 대체 CJK
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",              # macOS
        "arial.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _image_to_pdf_bytes(img_bytes: bytes) -> bytes:
    """이미지 bytes → PDF bytes 변환."""
    img = Image.open(io.BytesIO(img_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    return buf.getvalue()


def _make_qr_page_pdf(share_url: str, project_name: str = "") -> bytes:
    """QR 공유 안내 A4 1페이지 PDF bytes 생성 — 가운데 정렬(중앙 집중형).

    위에서부터: ─ 검토 결과 QR 공유 ─ / 공사명 / QR(55mm) / 안내 / 발행·유효일 / 주소(작게)
    발행·유효일은 이 페이지를 만드는 시점 기준 (공유 기록과 같은 순간에 생성되므로 share_store 와 같은 날짜).
    """
    import datetime
    import qrcode
    from share_store import SHARE_TTL_DAYS

    page = Image.new("RGB", (A4_W_PX, A4_H_PX), "white")
    draw = ImageDraw.Draw(page)
    mm = lambda v: int(v * MM_TO_PX)
    cx = A4_W_PX // 2

    def center(text: str, y: int, font, fill: str) -> float:
        w = draw.textlength(text, font=font)
        draw.text((cx - w / 2, y), text, fill=fill, font=font)
        return w

    # 제목 — 양옆에 가는 회색 선
    title_y = mm(66)
    w = center("검토 결과 QR 공유", title_y, _load_korean_font(72), "#1a1a1a")
    gap, line_len, line_y = mm(6), mm(22), title_y + mm(3.4)
    draw.line((cx - w / 2 - gap - line_len, line_y, cx - w / 2 - gap, line_y), fill="#9aa0ab", width=5)
    draw.line((cx + w / 2 + gap, line_y, cx + w / 2 + gap + line_len, line_y), fill="#9aa0ab", width=5)

    if project_name:
        center(project_name, mm(82), _load_korean_font(56), "#1a1a1a")

    # QR — 가운데 55mm
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(share_url)
    qr.make(fit=True)
    qr_size_px = mm(55)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    qr_img = qr_img.resize((qr_size_px, qr_size_px), Image.NEAREST)   # 칸 경계가 흐려지지 않게
    qr_y = mm(100)
    page.paste(qr_img, (cx - qr_size_px // 2, qr_y))

    issued = datetime.date.today()
    expires = issued + datetime.timedelta(days=SHARE_TTL_DAYS)
    center("QR 코드를 스캔하면 검토 결과를 볼 수 있습니다.", qr_y + qr_size_px + mm(7), _load_korean_font(34), "#5f6570")
    center(f"발행 {issued:%Y-%m-%d} · 유효 {expires:%Y-%m-%d}까지", qr_y + qr_size_px + mm(17), _load_korean_font(30), "#8a8f9a")
    # 주소 — 스캔이 안 될 때 직접 입력용
    shown_url = share_url.split("://", 1)[-1]   # 'https://' 는 빼고 표시 (주소창에 입력하면 자동으로 붙음)
    center(shown_url, qr_y + qr_size_px + mm(26), _load_korean_font(30), "#6b6f7a")

    buf = io.BytesIO()
    page.save(buf, format="PDF", resolution=300.0)
    return buf.getvalue()


def _make_toc_page_pdf(entries: list[tuple[str, int]], share_url: str | None = None,
                       project_name: str = ""                       ) -> tuple[bytes, list[tuple[tuple[float, float, float, float], int]]]:
    """목차 페이지 PDF + 링크 영역 좌표 생성.

    entries: [(서류명, 최종 PDF 내 시작 페이지 0-idx), ...]
    share_url: 있으면 하단에 '검토 결과 QR' 박스 (마지막 QR 페이지까지 내리지 않아도 되게)
    project_name: QR 박스 왼쪽 가운데에 표시할 공사명 (길면 두 줄)
    반환: (pdf_bytes, link_specs)
      link_specs: [((x1, y1, x2, y2), target_page_0idx), ...]  좌표는 PDF user space(pt, 좌하단 원점)
    """
    page = Image.new("RGB", (A4_W_PX, A4_H_PX), "white")
    draw = ImageDraw.Draw(page)

    # 글자를 키우고 테두리(stroke)를 같은 색으로 덧그려 굵게 — 번들 폰트가 보통 굵기 하나뿐이라
    title_font = _load_korean_font(96)
    entry_font = _load_korean_font(56)

    # 제목 (가운데 정렬)
    title = "목     차"
    tb = draw.textbbox((0, 0), title, font=title_font)
    title_w = tb[2] - tb[0]
    title_y = int(35 * MM_TO_PX)
    draw.text(((A4_W_PX - title_w) // 2, title_y), title, fill="#1a1a1a", font=title_font,
              stroke_width=2, stroke_fill="#1a1a1a")

    # 제목 아래 구분선
    rule_y = title_y + (tb[3] - tb[1]) + int(8 * MM_TO_PX)
    margin_x = int(25 * MM_TO_PX)
    draw.line([(margin_x, rule_y), (A4_W_PX - margin_x, rule_y)], fill="#666", width=5)

    # 구분선 아래 오른쪽 안내 — PDF 화면에서 항목(링크)을 누르면 해당 쪽으로 이동
    hint = "항목을 누르면 해당 페이지로 이동합니다."
    hint_font = _load_korean_font(44)
    hb = draw.textbbox((0, 0), hint, font=hint_font)
    draw.text((A4_W_PX - margin_x - (hb[2] - hb[0]), rule_y + int(3 * MM_TO_PX)), hint, fill="#5f6570", font=hint_font)

    # 하단 QR 박스 (높이 40mm, 바닥에서 12mm 위)
    box_top = A4_H_PX - int(12 * MM_TO_PX) - int(40 * MM_TO_PX) if share_url else A4_H_PX - int(15 * MM_TO_PX)

    # 본문 — 항목당 16mm, 항목이 많아 QR 박스에 닿을 것 같으면 그만큼 줄임
    body_top = rule_y + int(13 * MM_TO_PX)   # 안내 문구 한 줄만큼 아래로
    avail = box_top - int(6 * MM_TO_PX) - body_top
    row_height = min(int(16 * MM_TO_PX), avail // max(len(entries), 1))

    link_specs: list[tuple[tuple[float, float, float, float], int]] = []

    for idx, (name, target_idx) in enumerate(entries):
        row_top = body_top + idx * row_height
        text_y = row_top + int(3 * MM_TO_PX)

        label = f"{idx + 1}. {name}"
        draw.text((margin_x, text_y), label, fill="#1f1f1f", font=entry_font,
                  stroke_width=1, stroke_fill="#1f1f1f")

        page_label = str(target_idx + 1)  # 사용자에게는 1-based로 표시
        pb = draw.textbbox((0, 0), page_label, font=entry_font)
        page_w = pb[2] - pb[0]
        page_x = A4_W_PX - margin_x - page_w
        draw.text((page_x, text_y), page_label, fill="#1f1f1f", font=entry_font,
                  stroke_width=1, stroke_fill="#1f1f1f")

        # 점선 leader
        lb = draw.textbbox((0, 0), label, font=entry_font)
        label_w = lb[2] - lb[0]
        dot_start = margin_x + label_w + int(4 * MM_TO_PX)
        dot_end = page_x - int(4 * MM_TO_PX)
        dot_y = text_y + (pb[3] - pb[1]) - 6
        if dot_end > dot_start:
            for x in range(dot_start, dot_end, 18):
                draw.ellipse([x, dot_y, x + 6, dot_y + 6], fill="#9a9a9a")

        # 링크 영역 (행 전체를 탭 가능 영역으로) — PIL 좌표(px, 좌상단) → PDF(pt, 좌하단)
        rect_left = (margin_x - 10) * PX_TO_PT
        rect_right = (A4_W_PX - margin_x + 10) * PX_TO_PT
        rect_top_pt = A4_H_PT - row_top * PX_TO_PT
        rect_bot_pt = A4_H_PT - (row_top + row_height) * PX_TO_PT
        link_specs.append(((rect_left, rect_bot_pt, rect_right, rect_top_pt), target_idx))

    if share_url:
        try:
            import qrcode
            mm = lambda v: int(v * MM_TO_PX)
            draw.rounded_rectangle((margin_x, box_top, A4_W_PX - margin_x, box_top + mm(40)),
                                   radius=mm(3), outline="#d9dce1", width=4, fill="#fafbfc")
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=2)
            qr.add_data(share_url)
            qr.make(fit=True)
            qs = mm(24)
            qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            # 오른쪽: [검토 결과 QR] 글자(QR 폭에 맞춤) + 그 아래 QR — 둘을 묶어 카드 세로 가운데
            label = "검토 결과 QR"
            lsize = 60
            while lsize > 20 and draw.textlength(label, font=_load_korean_font(lsize)) > qs:
                lsize -= 1
            label_font = _load_korean_font(lsize)
            lb = draw.textbbox((0, 0), label, font=label_font)
            lh, gap = lb[3] - lb[1], mm(2)
            qx = A4_W_PX - margin_x - mm(6) - qs
            top = box_top + (mm(40) - (lh + gap + qs)) // 2
            draw.text((qx + (qs - (lb[2] - lb[0])) // 2 - lb[0], top - lb[1]), label,
                      fill="#3d4250", font=label_font, stroke_width=1, stroke_fill="#3d4250")
            page.paste(qr_img.resize((qs, qs), Image.NEAREST), (qx, top + lh + gap))
            # 왼쪽: 공사명 — 가장 긴 공사명이 카드 왼쪽~QR 앞(여백 10mm)에 한 줄로 맞는 글자 크기
            if project_name:
                tx = margin_x + mm(8)
                max_w = qx - mm(10) - tx
                ref = "홍천군 홍천읍 갈마곡리 1111-111번지 인입공급관"
                nsize = 64
                while nsize > 30 and draw.textlength(ref, font=_load_korean_font(nsize)) > max_w:
                    nsize -= 1
                name_font = _load_korean_font(nsize)
                # 기준보다 더 긴 이름은 어절 단위로 두 줄
                lines, cur = [], ""
                for word in project_name.split():
                    t = f"{cur} {word}".strip()
                    if not cur or draw.textlength(t, font=name_font) <= max_w:
                        cur = t
                    else:
                        lines.append(cur)
                        cur = word
                lines.append(cur)
                if len(lines) > 2:
                    lines = [lines[0], " ".join(lines[1:])]
                nb = draw.textbbox((0, 0), "가", font=name_font)
                line_h = int((nb[3] - nb[1]) * 1.5)
                y = box_top + (mm(40) - line_h * (len(lines) - 1) - (nb[3] - nb[1])) // 2 - nb[1]
                for ln in lines:
                    draw.text((tx, y), ln, fill="#1a1a1a", font=name_font, stroke_width=1, stroke_fill="#1a1a1a")
                    y += line_h
        except Exception as e:
            log.warning("목차 QR 박스 생성 실패(목차만 출력): %s", e)

    buf = io.BytesIO()
    page.save(buf, format="PDF", resolution=300.0)
    return buf.getvalue(), link_specs


def merge_attachments_to_pdf(uploaded_files: dict, documents: list,
                              share_url: str | None = None,
                              project_name: str = "") -> bytes:
    """첨부 파일들(PDF + 이미지)을 하나의 PDF로 병합.

    uploaded_files: {doc_id: [(filename, bytes), ...]}
    documents:      DOCUMENTS 리스트 (서류 순서 보장용)
    share_url:      검토 결과 공유 URL (있으면 마지막에 QR 페이지 추가)
    project_name:   QR 페이지에 표시할 공사명
    반환: 통합 PDF bytes
    """
    # 1단계: 첨부 파일을 임시 writer에 모으면서 서류별 시작 페이지(첨부 영역 내 0-idx) 기록
    attachments_writer = PdfWriter()
    doc_entries: list[tuple[str, int]] = []  # (서류명, 첨부 영역 내 시작 페이지 0-idx)

    for doc in documents:
        did = doc["id"]
        files = uploaded_files.get(did, [])
        if not files:
            continue

        first_page_offset = len(attachments_writer.pages)
        added_any = False

        for filename, file_bytes in files:
            ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
            try:
                if ext == "pdf":
                    pdf_bytes = file_bytes
                elif ext in ("jpg", "jpeg", "png"):
                    pdf_bytes = _image_to_pdf_bytes(file_bytes)
                elif ext in ("xlsx", "xlsm"):
                    import ppe_status   # 보호구 지급현황 — 표를 다시 그려 A4 가로 페이지로
                    try:
                        pdf_bytes = ppe_status.render_pdf(file_bytes)
                    except Exception as e:
                        log.warning("보호구 지급현황 PDF 변환 실패(%s): %s", filename, e)
                        continue
                else:
                    continue

                reader = PdfReader(io.BytesIO(pdf_bytes))
                for page in reader.pages:
                    attachments_writer.add_page(page)
                added_any = True
            except Exception:
                continue

        if added_any:
            doc_entries.append((doc["name"], first_page_offset))

    # 2단계: 최종 writer 조립 (목차 → 첨부 → QR)
    writer = PdfWriter()
    toc_page_count = 0
    link_specs: list[tuple[tuple[float, float, float, float], int]] = []

    # 목차 페이지 (첨부가 1건이라도 있을 때만)
    if doc_entries:
        try:
            # 최종 PDF 기준 절대 페이지(0-idx)로 변환 — 목차 페이지 수만큼 뒤로 밀림
            # 목차는 1페이지 가정 (DOCUMENTS는 최대 10개 → 1페이지 내 수용 가능)
            toc_entries_render = [(name, 1 + off) for name, off in doc_entries]
            toc_pdf, link_specs = _make_toc_page_pdf(toc_entries_render, share_url, project_name)
            toc_reader = PdfReader(io.BytesIO(toc_pdf))
            for page in toc_reader.pages:
                writer.add_page(page)
            toc_page_count = len(toc_reader.pages)
        except Exception:
            toc_page_count = 0
            link_specs = []

    # 첨부 페이지
    for page in attachments_writer.pages:
        writer.add_page(page)

    # 사이드바 북마크(아웃라인) — 뷰어에 따라 표시
    for name, attach_offset in doc_entries:
        try:
            writer.add_outline_item(name, toc_page_count + attach_offset)
        except Exception:
            pass

    # 목차 페이지에 클릭 가능한 링크 주석 추가
    if toc_page_count and link_specs:
        for rect, target_idx in link_specs:
            try:
                writer.add_annotation(
                    page_number=0,
                    annotation=Link(rect=rect, target_page_index=target_idx, fit=Fit.fit()),
                )
            except Exception:
                continue

    # 마지막 페이지에 QR 추가
    if share_url:
        try:
            qr_pdf = _make_qr_page_pdf(share_url, project_name)
            qr_reader = PdfReader(io.BytesIO(qr_pdf))
            for page in qr_reader.pages:
                writer.add_page(page)
        except Exception:
            pass

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
