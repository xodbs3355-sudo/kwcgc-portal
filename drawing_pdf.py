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
"""
import io
import logging
import re

log = logging.getLogger(__name__)

# 'E/F' 접두어가 붙은 라벨 — 한 줄에 다른 글자와 붙어 나와도 찾음 (예: "315mmE/F B05")
_EF_LABEL_RE = re.compile(r"E\s*/\s*F\s*([A-Z]{1,2})(\d{1,2})(?!\d)")
# 접두어 없는 라벨 — 한 줄(또는 주석 하나)이 라벨 하나뿐일 때만 (예: "EA1", "D05", "C1")
_BARE_LABEL_RE = re.compile(r"^(E?[A-Z])(\d{1,2})$")

# 형식 거절(PDF 아님·열 수 없음·DWG To PDF.pc3 출력물 아님) 시 화면 안내 — 세 경우 같은 문구.
# 구체적 사유(만든 프로그램 등)는 서버 로그에만 남김.
FORMAT_REJECT_MSG = ("준공도면(PDF)이 허용되지 않는 첨부형식입니다.\n"
                     "오토캐드에서 PDF 출력 시 프린터를 'DWG To PDF.pc3'로 선택하세요.\n\n"
                     "아울러, 도면은 여러 장 합치지 말고 장마다 출력해서 모두 첨부하세요.\n\n"
                     "(자세한 내용은 '준공도면(PDF)' 첨부 입력란의 물음표(?)를 확인하세요.)")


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
        return (f"도면이 세로 방향입니다({pages}쪽). 플롯(인쇄) 창의 '도면 방향'을 가로로 바꿔 "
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
