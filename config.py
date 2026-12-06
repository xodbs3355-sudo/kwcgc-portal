import os

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
USE_MOCK = not bool(GEMINI_API_KEY)

# 서류별 모델 지정 — 여기 없는 서류는 GEMINI_MODEL 사용
# doc05(교육일지/작업일보/스케치도면): 작은 체크 상자(위험성평가 대상/비대상) 판독을
#   Flash-Lite 가 틀려(실측: 45번 공사 3회 모두 오답) 상위 모델 Flash 사용
DOC_MODELS = {
    "doc05": os.environ.get("GEMINI_MODEL_DOC05", "gemini-3.5-flash"),
    "doc11": os.environ.get("GEMINI_MODEL_DOC11", "gemini-3.5-flash"),   # 준공도면 — 최소 생각으로 호출
}


def model_for(doc_id: str | None) -> str:
    """서류 ID 에 맞는 Gemini 모델 이름."""
    return DOC_MODELS.get(doc_id or "", GEMINI_MODEL)
