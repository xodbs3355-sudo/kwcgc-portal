"""
도시가스 공사 준공서류 검토 포털 — Flask 버전
"""
import base64
import io
import json
import os
import pickle
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, send_file, flash, jsonify
)

import config
import auth
import ppe_status
import reviewer
import output
import prompts_store
import unit_prices_store
import usage_store
import chat
import share_store
import order_parser
import drawing_pdf
from documents import DOCUMENTS

DRAWING_DOC_ID = "doc11"   # 준공도면(PDF) — 필수 서류, 통합 PDF 출력에서 제외 (SRM 에 별도 제출)


def _is_admin() -> bool:
    return auth.is_admin(session.get("company", ""))


def _apply_overrides(all_results: dict, overrides: dict | None) -> dict:
    """all_results 에 검토자 수동 OK 처리(manual_overrides) 적용.
    overrides = {doc_name: [item_idx, ...]}
    토글된 항목의 '결과'를 OK로 변경하고 '검토자_확인' = True, '원본_결과'를 보존.
    """
    if not overrides:
        return all_results
    out = {}
    for doc_name, rows in all_results.items():
        override_set = set(overrides.get(doc_name) or [])
        if not override_set:
            out[doc_name] = rows
            continue
        new_rows = []
        for i, row in enumerate(rows):
            if i in override_set and row.get("결과") != "OK":
                new_row = dict(row)
                new_row["원본_결과"] = row.get("결과")
                new_row["결과"] = "OK"
                new_row["검토자_확인"] = True
                new_rows.append(new_row)
            else:
                new_rows.append(row)
        out[doc_name] = new_rows
    return out


def _compute_adjustment_required(project_info: dict) -> bool | None:
    """발주연장 대비 준공연장이 1.0m 이상 차이나면 정산 대상.
    값이 부족하거나 변환 실패 시 None.
    """
    try:
        ext_raw = (project_info.get("extension", "") or "").strip()
        order_raw = (project_info.get("order_extension", "") or "").strip()
        if ext_raw and order_raw:
            diff = abs(float(ext_raw) - float(order_raw))
            return diff >= 1.0
    except (ValueError, TypeError):
        pass
    return None


app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(32))
# 자동 로그아웃: 마지막 사용 후 6시간이 지나면 로그인 쿠키가 만료된다
#   (요청마다 만료 시각이 다시 6시간 뒤로 밀림 — Flask SESSION_REFRESH_EACH_REQUEST 기본값 True)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=6)


def _length_formula(project_info: dict) -> dict | None:
    """검토 결과 요약 '정산 여부' 계산식 표시용 — 준공(평면)·발주 연장과 증감(m).
    둘 중 하나라도 없거나 숫자가 아니면 None (화면에는 '-')."""
    ext_raw = (project_info.get("extension", "") or "").strip()
    order_raw = (project_info.get("order_extension", "") or "").strip()
    if not (ext_raw and order_raw):
        return None
    try:
        ext, order = float(ext_raw), float(order_raw)
    except (ValueError, TypeError) as e:
        app.logger.info("정산 계산식 표시 생략 — 연장 값이 숫자가 아님(%r, %r): %s", ext_raw, order_raw, e)
        return None
    return {"ext": ext, "order": order, "diff": round(ext - order, 2)}


# ── 검토 결과 화면: 'AI가 읽은 값' 안내문구를 카드마다 반복하지 않고 서류당 1번만 ──
#   reviewer 가 비고 끝에 붙이는 " ※ AI가 …" 문장을 화면에서만 떼어 내고,
#   카드에는 'AI 판독' 표시, 서류 맨 위에는 안내 박스 1개를 둔다 (저장된 검토 결과는 그대로).
_AI_NOTE_MARK = "※ AI가"


@app.template_filter("strip_ai_note")
def _strip_ai_note(text):
    s = str(text or "")
    i = s.find(_AI_NOTE_MARK)
    return s[:i].rstrip() if i >= 0 else s


@app.template_test("ai_read")
def _is_ai_read(item):
    return isinstance(item, dict) and _AI_NOTE_MARK in str(item.get("비고") or "")
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024 * 16  # 행당 200MB × 16 여유


@app.context_processor
def inject_admin_flag():
    return {"is_admin": _is_admin()}


# 정적 파일 캐시 무효화용 버전 — style.css/app.js의 mtime 합산
def _compute_asset_version() -> str:
    base = os.path.dirname(os.path.abspath(__file__))
    paths = [
        os.path.join(base, "static", "css", "style.css"),
        os.path.join(base, "static", "js", "app.js"),
    ]
    mtimes = []
    for p in paths:
        try:
            mtimes.append(int(os.path.getmtime(p)))
        except OSError:
            pass
    return str(sum(mtimes)) if mtimes else "0"


_ASSET_VERSION_CACHE = {"value": _compute_asset_version()}


@app.context_processor
def inject_asset_version():
    # 부팅 시 1회 계산 캐시 반환 — CSS/JS 수정 시 Flask 재시작 필요.
    # (Railway 배포 = git push → 자동 재시작이라 운영에선 자동 반영됨)
    return {"asset_version": _ASSET_VERSION_CACHE["value"]}


@app.context_processor
def inject_global_session_info():
    """헤더 등에서 사용할 전역 데이터 — 등록된 연도 / 현재 선택 연도."""
    return {
        "available_years": unit_prices_store.list_years(),
        "sess_project_info": session.get("project_info", {}),
    }


@app.before_request
def _auto_set_default_year():
    """로그인 상태에서 session 에 year 없으면 자동으로 현재 연도 또는 최신 연도 설정.
    헤더 드롭다운이 항상 합리적인 기본값을 갖도록.
    """
    if "company" not in session:
        return
    info = session.get("project_info", {})
    if info.get("year"):
        return
    years = unit_prices_store.list_years()
    if not years:
        return
    current_year = str(unit_prices_store.default_applicable_year())
    chosen = current_year if current_year in years else years[0]
    info = dict(info)
    info["year"] = chosen
    session["project_info"] = info


# ── 세션 저장소 (업로드된 파일 bytes 는 디스크 임시 파일로) ─────────
SESSION_DIR = os.path.join(tempfile.gettempdir(), "kwcgc_uploads")
os.makedirs(SESSION_DIR, exist_ok=True)


def _session_file_path(sess_id: str) -> str:
    return os.path.join(SESSION_DIR, f"{sess_id}.pkl")


def _session_meta_path(sess_id: str) -> str:
    """파일 이름만 보관하는 경량 메타 (file_names 만 필요한 페이지용)."""
    return os.path.join(SESSION_DIR, f"{sess_id}.names.json")


def _session_results_path(sess_id: str) -> str:
    """검토 결과 (쿠키 4KB 한도를 넘어 브라우저가 버리므로 업로드 파일과 같은 임시 폴더에 둠)."""
    return os.path.join(SESSION_DIR, f"{sess_id}.results.json")


def _session_paths(sess_id: str) -> tuple:
    return (_session_file_path(sess_id), _session_meta_path(sess_id), _session_results_path(sess_id))


# 업로드 임시 파일 자동 삭제: 마지막 사용(저장·읽기) 후 이 시간이 지나면 지운다.
# '공사 불러오기'는 브라우저(IndexedDB)에 보관된 파일을 다시 올리므로 영향 없음.
UPLOAD_TTL_SECONDS = 6 * 60 * 60
_PURGE_INTERVAL_SECONDS = 10 * 60   # 청소 검사는 최대 10분에 한 번만
_last_purge_at = 0.0


def _touch_session_files(sess_id: str) -> None:
    """읽을 때마다 파일의 '마지막 수정 시각'을 지금으로 갱신 → 사용 중인 세션은 지워지지 않음."""
    for path in _session_paths(sess_id):
        if os.path.exists(path):
            try:
                os.utime(path, None)
            except OSError as e:
                app.logger.warning("업로드 파일 사용시각 갱신 실패(%s): %s", path, e)


def purge_old_uploads(force: bool = False) -> int:
    """SESSION_DIR 에서 마지막 사용 후 UPLOAD_TTL_SECONDS 가 지난 파일 삭제. 삭제 개수 반환."""
    global _last_purge_at
    now = time.time()
    if not force and now - _last_purge_at < _PURGE_INTERVAL_SECONDS:
        return 0
    _last_purge_at = now
    removed = 0
    try:
        names = os.listdir(SESSION_DIR)
    except OSError as e:
        app.logger.warning("업로드 임시폴더 목록 읽기 실패: %s", e)
        return 0
    for name in names:
        if not (name.endswith(".pkl") or name.endswith(".names.json") or name.endswith(".results.json")):
            continue
        path = os.path.join(SESSION_DIR, name)
        try:
            if now - os.path.getmtime(path) > UPLOAD_TTL_SECONDS:
                os.remove(path)
                removed += 1
        except OSError as e:
            app.logger.warning("오래된 업로드 파일 삭제 실패(%s): %s", name, e)
    if removed:
        app.logger.info("업로드 임시파일 자동 삭제: %d개 (마지막 사용 후 %d시간 경과)",
                        removed, UPLOAD_TTL_SECONDS // 3600)
    return removed


@app.before_request
def _purge_old_uploads_hook():
    purge_old_uploads()


def load_uploaded() -> dict:
    """전체 업로드 데이터 (bytes 포함) — Gemini 검토/미리보기/PDF 출력용."""
    sess_id = session.get("sess_id")
    if not sess_id:
        return {}
    path = _session_file_path(sess_id)
    if not os.path.exists(path):
        return {}
    _touch_session_files(sess_id)
    with open(path, "rb") as f:
        return pickle.load(f)


def load_file_names() -> dict:
    """파일 이름만 빠르게 로드 — bytes 가 필요 없는 페이지 (입력/결과) 에서 사용.

    수십MB 짜리 pickle 전체를 deserialize 하지 않고 작은 JSON 만 읽음.
    옛 세션 (meta.json 없음) 은 pkl 에서 추출하여 자동 마이그레이션.
    반환: {doc_id: [filename, ...]}
    """
    sess_id = session.get("sess_id")
    if not sess_id:
        return {}
    meta_path = _session_meta_path(sess_id)
    _touch_session_files(sess_id)
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except (json.JSONDecodeError, OSError):
            pass
    # 마이그레이션: 옛 세션은 pkl 에서 이름 추출 후 meta 생성
    pkl_path = _session_file_path(sess_id)
    if not os.path.exists(pkl_path):
        return {}
    try:
        with open(pkl_path, "rb") as f:
            uploaded = pickle.load(f)
        names = {did: [name for name, _b in flist] for did, flist in uploaded.items()}
        _write_file_names(sess_id, names)
        return names
    except Exception:
        return {}


def _write_file_names(sess_id: str, names: dict) -> None:
    """meta.json 만 단독 쓰기 (save_uploaded 와 분리해서 사용 가능)."""
    try:
        with open(_session_meta_path(sess_id), "w", encoding="utf-8") as f:
            json.dump(names, f, ensure_ascii=False)
    except OSError:
        pass


def save_uploaded(data: dict):
    sess_id = session.get("sess_id")
    if not sess_id:
        sess_id = secrets.token_hex(16)
        session["sess_id"] = sess_id
    with open(_session_file_path(sess_id), "wb") as f:
        pickle.dump(data, f)
    # 파일 이름만 별도 저장 (다음 페이지 진입을 빠르게)
    names = {did: [name for name, _b in flist] for did, flist in data.items()}
    _write_file_names(sess_id, names)


def save_results(all_results: dict) -> None:
    """검토 결과를 서버 임시 폴더에 저장 (업로드 파일과 같은 규칙: 마지막 사용 6시간 후 자동 삭제).
    예전처럼 쿠키(session)에 넣으면 4KB 를 넘어 브라우저가 쿠키를 버려 결과가 사라진다."""
    sess_id = session.get("sess_id")
    if not sess_id:
        sess_id = secrets.token_hex(16)
        session["sess_id"] = sess_id
    path = _session_results_path(sess_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(all_results or {}, f, ensure_ascii=False)
    os.replace(tmp, path)          # 쓰는 도중 읽혀도 반쯤 쓴 파일이 보이지 않게
    session.pop("review_results", None)   # 예전 방식(쿠키) 잔재 제거


def load_results() -> dict:
    """검토 결과 읽기. 없으면 {} (예전 방식으로 쿠키에 남아 있으면 그것을 사용)."""
    sess_id = session.get("sess_id")
    if sess_id:
        path = _session_results_path(sess_id)
        if os.path.isfile(path):
            _touch_session_files(sess_id)
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f) or {}
            except (OSError, json.JSONDecodeError) as e:
                app.logger.warning("검토 결과 파일 읽기 실패(%s): %s", path, e)
                return {}
    return session.get("review_results") or {}


def clear_uploaded():
    sess_id = session.pop("sess_id", None)
    if sess_id:
        for path in _session_paths(sess_id):
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass


# ── 라우트 ────────────────────────────────────────────────────────
@app.route("/")
def index():
    if "company" not in session:
        return redirect(url_for("login"))
    # 최초 진입 시 default_skip 적용
    if "skips" not in session:
        session["skips"] = {d["id"]: True for d in DOCUMENTS if d.get("default_skip")}
    # 파일 bytes 불필요 — 이름만 빠른 경로로 로드 (큰 pickle deserialize 회피)
    file_names = load_file_names()
    notes = session.get("notes", {})
    skips = session.get("skips", {})
    project_info = session.get("project_info", {})
    return render_template(
        "upload.html",
        company=session["company"],
        documents=DOCUMENTS,
        file_names=file_names,
        notes=notes,
        skips=skips,
        project_info=project_info,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        if auth.verify_login(username, password):
            session["company"] = username
            session.permanent = True   # 6시간 자동 로그아웃 적용
            return redirect(url_for("index"))
        flash("아이디 또는 비밀번호가 올바르지 않습니다.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    clear_uploaded()
    # 채팅 컨텍스트 메모리 해제
    chat_id = session.get("chat_id")
    if chat_id:
        chat.clear(chat_id)
    session.clear()
    return redirect(url_for("login"))


# ── 서버 재시작 = 서버 임시폴더(첨부·검토 결과)가 비워짐 → 쿠키의 입력값·발주서도 같이 비워 화면을 맞춘다 ──
#   서버가 켜질 때마다 새 번호(_BOOT_ID)를 만들고, 쿠키 번호와 다르면 '새 공사'처럼 비운다 (단가 적용 연도는 유지).
#   gunicorn --workers 1 (Procfile) 이라 번호는 프로세스 하나에서만 만들어진다.
_BOOT_ID = secrets.token_hex(8)


@app.before_request
def _reset_after_server_restart():
    if "company" not in session or request.endpoint == "static":
        return
    if not session.permanent:   # 이 기능 배포 전에 로그인한 쿠키도 6시간 만료로 전환
        session.permanent = True
    prev = session.get("boot_id")
    if prev == _BOOT_ID:
        return
    if prev is not None:
        year = (session.get("project_info") or {}).get("year")
        for key in ("review_results", "manual_overrides", "just_reviewed", "chat_id"):
            session.pop(key, None)
        session["project_info"] = {"year": year} if year else {}
        session["skips"] = {d["id"]: True for d in DOCUMENTS if d.get("default_skip")}
        app.logger.info("서버 재시작 감지(부팅 번호 %s → %s) — 입력값·발주서 초기화, 단가 적용 연도 %s 유지",
                        prev, _BOOT_ID, year or "-")
    session["boot_id"] = _BOOT_ID


@app.route("/project/new", methods=["POST"])
def new_project():
    """새 공사 — 준공정보·발주서·첨부 파일·검토 결과·OK 처리·챗봇 대화를 비움.
    로그인 상태와 단가 적용 연도는 유지. (검토한 공사는 브라우저에 자동 저장돼 '공사 불러오기'로 복원 가능)"""
    if "company" not in session:
        return jsonify({"ok": False, "error": "로그인이 필요합니다."}), 401
    year = (session.get("project_info") or {}).get("year")
    clear_uploaded()
    chat_id = session.pop("chat_id", None)
    if chat_id:
        try:
            chat.clear(chat_id)
        except Exception as e:
            app.logger.warning("새 공사: 챗봇 대화 정리 실패(무시하고 계속): %s", e)
    for key in ("review_results", "manual_overrides", "just_reviewed"):
        session.pop(key, None)
    session["project_info"] = {"year": year} if year else {}
    session["skips"] = {d["id"]: True for d in DOCUMENTS if d.get("default_skip")}
    return jsonify({"ok": True, "redirect": url_for("index")})


@app.route("/upload/<doc_id>", methods=["POST"])
def upload_file(doc_id: str):
    """단일 서류 항목의 파일 업로드 (다중 가능)."""
    if "company" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401

    if not any(d["id"] == doc_id for d in DOCUMENTS):
        return jsonify({"ok": False, "error": "invalid doc_id"}), 400

    files = request.files.getlist("files")
    uploaded = load_uploaded()
    existing = uploaded.get(doc_id, [])
    rejected = []   # 받지 않은 파일과 사유 (준공도면 검사) — 화면에서 알림으로 표시
    accepted = 0
    for f in files:
        if not f or not f.filename:
            continue
        ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
        if ext not in ("pdf", "jpg", "jpeg", "png") and not (doc_id == "doc06" and ext in ppe_status.XLSX_EXTS):
            continue
        data = f.read()
        if ext in ppe_status.XLSX_EXTS:
            try:
                ppe_status.read(data)
            except ValueError as e:
                app.logger.warning("보호구 지급현황 첨부 거부(%s): %s", f.filename, e)
                rejected.append({"name": f.filename, "reason": f"보호구 지급현황 엑셀이 아님 — {e}"})
                continue
        if doc_id == DRAWING_DOC_ID:
            reason = drawing_pdf.check_upload(f.filename, data)
            if reason:
                app.logger.warning("준공도면 첨부 거부(%s): %s", f.filename, reason[:80])
                rejected.append({"name": f.filename, "reason": reason})
                continue
        existing.append((f.filename, data))
        accepted += 1
    uploaded[doc_id] = existing
    save_uploaded(uploaded)

    # 이번에 새로 받은 파일이 있을 때만 자동 입력 (모두 거절됐으면 하지 않음)
    autofill = _autofill_from_files(doc_id, existing) if accepted else None

    return jsonify({
        "ok": True,
        "files": [name for name, _b in existing],
        "rejected": rejected,
        "autofill": autofill,
    })


# ── 첨부 서류 → 준공정보 칸 자동 입력 ───────────────────────────────
# 준공도면 → 준공연장(평면연장, AI 없음) / 준공계 → 준공일자(AI 1회) / 산안비 → 총 사용금액(AI 1회)
# · 칸이 비어 있거나, 이전에 자동 입력한 값 그대로일 때만 채운다.
# · 업체가 직접 입력한 값은 바꾸지 않는다. 준공일자·산안비는 이때 AI 를 부르지 않는다(비용) —
#   검토 때 서류와 입력값을 대조하는 카드가 따로 있다. 준공연장은 계산 비용이 없어 다르면 알려 준다.
# · 자동 입력한 값은 project_info["autofill"] 에 기록 (사용자가 고쳤는지 구분용).
_AUTOFILL_FIELD = {DRAWING_DOC_ID: "extension", "doc01": "date", "doc06": "safety_fee"}


def _drawing_plan_length(files: list) -> tuple[str | None, str]:
    """준공도면 파일들의 평면연장 합. 파일마다 수평+수직 = 연장표 합계여야 믿는다."""
    hor = ver = tab = 0.0
    for name, data in files:
        try:
            r = drawing_pdf.plan_length(data)
        except Exception as e:
            app.logger.warning("평면연장 계산 실패(%s): %s", name, e)
            r = None
        if not r:
            return None, f"{name}: 연장표를 찾지 못해 평면연장을 계산하지 못함 — 직접 입력하세요"
        if not r["일치"]:
            return None, (f"{name}: 입체도 숫자 합({r['수평'] + r['수직']:g}m)이 연장표 합계"
                          f"({r['연장표']}m)와 달라 평면연장을 자동 입력하지 않음 — 직접 입력하세요")
        hor += r["수평"]; ver += r["수직"]; tab += r["연장표"]
    return f"{round(hor, 1):g}", f"도면 입체도 수평 {round(hor, 1):g}m (수직 {round(ver, 1):g}m 제외, 연장표 {round(tab, 1):g}m)"


def _autofill_from_files(doc_id: str, files: list) -> dict | None:
    field = _AUTOFILL_FIELD.get(doc_id)
    if not field or not files:
        return None
    info = dict(session.get("project_info", {}))
    auto = dict(info.get("autofill") or {})
    cur = str(info.get(field) or "").strip()
    user_owned = bool(cur) and cur != auto.get(field)
    files = [(n, b) for n, b in files if not ppe_status.is_excel(n)]   # 지급현황 엑셀은 자동 입력 대상 아님
    if not files:
        return None
    if doc_id == DRAWING_DOC_ID:
        value, detail = _drawing_plan_length(files)
    elif user_owned:
        return {"field": field, "status": "kept", "value": cur}
    else:
        value, detail = reviewer.quick_extract(doc_id, files, company=session.get("company"))
    if value is None:
        return {"field": field, "status": "failed", "detail": detail}
    if user_owned:
        same = cur == value
        if field == "extension":
            try:
                same = abs(float(cur) - float(value)) < 0.05
            except ValueError:
                same = False
        return {"field": field, "status": "kept", "value": cur, "doc_value": value,
                "same": same, "detail": detail}
    info[field] = value
    auto[field] = value
    info["autofill"] = auto
    session["project_info"] = info
    return {"field": field, "status": "filled", "value": value, "detail": detail}


def _autofill_after_remove(doc_id: str, files: list) -> dict | None:
    """첨부 삭제 후: 자동 입력값이 그대로면 남은 파일로 다시 계산(준공도면) 또는 비움(파일 없음)."""
    field = _AUTOFILL_FIELD.get(doc_id)
    if not field:
        return None
    info = dict(session.get("project_info", {}))
    auto = dict(info.get("autofill") or {})
    cur = str(info.get(field) or "").strip()
    if not cur or cur != auto.get(field):
        return None   # 직접 입력한 값 — 건드리지 않음
    if files and doc_id == DRAWING_DOC_ID:
        return _autofill_from_files(doc_id, files)
    if files:
        return None   # 준공계·산안비: 남은 파일로 다시 읽지 않음(AI 비용) — 값 유지
    info[field] = ""
    auto.pop(field, None)
    info["autofill"] = auto
    session["project_info"] = info
    return {"field": field, "status": "cleared", "value": ""}


@app.route("/remove/<doc_id>/<int:idx>", methods=["POST"])
def remove_file(doc_id: str, idx: int):
    if "company" not in session:
        return jsonify({"ok": False}), 401
    uploaded = load_uploaded()
    files = uploaded.get(doc_id, [])
    autofill = None
    if 0 <= idx < len(files):
        files.pop(idx)
        uploaded[doc_id] = files
        save_uploaded(uploaded)
        autofill = _autofill_after_remove(doc_id, files)
    return jsonify({
        "ok": True,
        "files": [name for name, _b in uploaded.get(doc_id, [])],
        "autofill": autofill,
    })


@app.route("/note/<doc_id>", methods=["POST"])
def save_note(doc_id: str):
    if "company" not in session:
        return jsonify({"ok": False}), 401
    notes = session.get("notes", {})
    notes[doc_id] = request.form.get("note", "")
    session["notes"] = notes
    return jsonify({"ok": True})


@app.route("/skip/<doc_id>", methods=["POST"])
def save_skip(doc_id: str):
    """해당없음 체크박스 상태 저장."""
    if "company" not in session:
        return jsonify({"ok": False}), 401
    skips = session.get("skips", {})
    # 1~8번(필수)도 예외 상황이면 해당없음 가능 — 결과에 '담당자 확인 필요'로 표시
    skips[doc_id] = request.form.get("skip") == "true"
    session["skips"] = skips
    return jsonify({"ok": True})


@app.route("/project-info", methods=["POST"])
def save_project_info():
    """공사명/준공일자/준공금액/PLP 여부 저장."""
    if "company" not in session:
        return jsonify({"ok": False}), 401
    info = session.get("project_info", {})
    field = request.form.get("field", "")
    if field in ("name", "date", "amount", "extension", "order_extension",
                 "land_fee", "safety_fee", "road_material", "year"):
        info[field] = request.form.get("value", "")
    elif field in ("plp", "permit_fee"):
        info[field] = (request.form.get("value", "") == "true")
    else:
        return jsonify({"ok": False, "error": "invalid field"}), 400
    session["project_info"] = info
    return jsonify({"ok": True})


# ── 발주서 업로드 (발주정보 자동입력) ─────────────────────────────
# 발주정보는 project_info["order"] 에 넣어 둔다 → 공사 저장/불러오기(IndexedDB)에
# 그대로 함께 저장된다. 검토 로직·AI 프롬프트는 project_info 의 정해진 키만
# 골라 쓰므로 "order" 키는 기존 검토에 영향이 없다.


def _apply_order_to_project_info(info: dict, order: dict) -> None:
    """발주정보 → 준공정보 칸 자동입력 (발주서에 값이 있는 항목만). 입력 후 사용자가 수정 가능."""
    if order.get("project_name"):
        info["name"] = order["project_name"]
    n = order.get("length_m")
    if isinstance(n, int) and 1 <= n <= 10:
        info["order_extension"] = str(n)
    if order.get("old_pipe") in ("PLP", "PE"):
        info["plp"] = (order["old_pipe"] == "PLP")
    if order.get("road") in ("ASP", "ASP 外"):
        info["road_material"] = order["road"]
    if order.get("permit_fee") in ("포함", "미포함"):
        info["permit_fee"] = (order["permit_fee"] == "포함")
    fee = order.get("occupancy_fee")
    if isinstance(fee, int):
        # 일시점용료 = 발주 프로그램이 계산한 점용료 그대로 (면제·사유지 0원)
        info["land_fee"] = "{:,}".format(fee)


# 단가는 매년 5월 1일부터 새 단가 — 예: 2026년 단가 = 2026-05-01 ~ 2027-04-30 발주분
_UNIT_PRICE_START_MONTH = 5


def _year_from_order(info: dict, order: dict) -> dict | None:
    """발주서 '일자'로 단가 적용 연도를 정해 info["year"] 에 넣는다.
    반환(화면 말풍선용): {"kind": "changed"|"no_date"|"no_table", "date", "year"} / 바뀐 게 없으면 None."""
    raw = (order.get("order_date") or "").strip()
    try:
        d = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as e:
        app.logger.info("발주서 일자로 단가 연도 계산 불가(%r): %s", raw, e)
        return {"kind": "no_date"}
    year = str(d.year if d.month >= _UNIT_PRICE_START_MONTH else d.year - 1)
    if year not in unit_prices_store.list_years():
        app.logger.info("발주서 일자 %s → %s년 단가표 없음, 연도 유지", raw, year)
        return {"kind": "no_table", "date": raw, "year": year}
    if info.get("year") == year:
        return None
    info["year"] = year
    return {"kind": "changed", "date": raw, "year": year}


@app.route("/order-upload", methods=["POST"])
def order_upload():
    if "company" not in session:
        return jsonify({"ok": False, "error": "로그인이 필요합니다."}), 401
    f = request.files.get("file")
    if not f or not f.filename or not f.filename.lower().endswith(".pdf"):
        return jsonify({"ok": False, "error": "발주서 PDF 파일을 선택하세요."}), 400
    try:
        order = order_parser.parse_pdf(f.read())
    except order_parser.OrderParseError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    order["file_name"] = f.filename

    info = dict(session.get("project_info", {}))
    info["order"] = order
    _apply_order_to_project_info(info, order)
    year_notice = _year_from_order(info, order)
    session["project_info"] = info
    # PLP 여부가 정해지면 화재위험작업허가서 해당없음도 맞춰 둔다 (PLP 체크박스와 같은 동작)
    if "plp" in info and order.get("old_pipe"):
        skips = dict(session.get("skips", {}))
        skips["doc09"] = not info["plp"]
        session["skips"] = skips
    return jsonify({"ok": True, "year_notice": year_notice})


@app.route("/order-remove", methods=["POST"])
def order_remove():
    """발주서 첨부 해제 — 자동입력된 값은 그대로 둔다."""
    if "company" not in session:
        return jsonify({"ok": False}), 401
    info = dict(session.get("project_info", {}))
    info.pop("order", None)
    session["project_info"] = info
    return jsonify({"ok": True})


@app.route("/review", methods=["POST"])
def review():
    if "company" not in session:
        return redirect(url_for("login"))

    # ── 입력값 동기 보장 (race 해결) ──
    # 검토 시작 폼이 모든 project_info 값을 hidden 으로 같이 보냄 →
    # blur fetch 의 도달 여부와 무관하게 검토 시작 시점의 최신 값을 보장.
    _PROJECT_INFO_FIELDS = (
        "name", "date", "amount", "extension", "order_extension",
        "land_fee", "safety_fee", "road_material", "year",
    )
    _PROJECT_INFO_BOOL_FIELDS = ("plp", "permit_fee")
    if (any(f in request.form for f in _PROJECT_INFO_FIELDS)
            or any(f in request.form for f in _PROJECT_INFO_BOOL_FIELDS)):
        _info = session.get("project_info", {})
        for _field in _PROJECT_INFO_FIELDS:
            if _field in request.form:
                _info[_field] = request.form.get(_field, "")
        for _bf in _PROJECT_INFO_BOOL_FIELDS:
            if _bf in request.form:
                _info[_bf] = (request.form.get(_bf) == "true")
        session["project_info"] = _info

    # 발주서 미첨부 → 검토하지 않음 (기존관 PLP·공사명 등 판정 기준이 발주서에서 옴)
    if not (session.get("project_info") or {}).get("order"):
        return redirect(url_for("index", need_order=1))

    uploaded = load_uploaded()
    skips = dict(session.get("skips", {}))
    # 필수 서류(1~8번)가 첨부도 해당없음 체크도 없으면 → 검토하지 않음 (화면에서도 먼저 막음)
    missing = [d["num"] for d in DOCUMENTS
               if d.get("required") and not uploaded.get(d["id"]) and not skips.get(d["id"])]
    if missing:
        return redirect(url_for("index", need_docs=",".join(missing)))
    project_info = session.get("project_info", {})
    company = session.get("company", "")

    # doc01 준공금액 검증용 — 단가표 기반 최종 공사비 미리 계산
    adjustment_required = _compute_adjustment_required(project_info)
    final_cost, final_cost_meta = unit_prices_store.compute_final_cost(
        project_info, adjustment_required
    )

    all_results = {}
    jobs = []
    for doc in DOCUMENTS:
        did = doc["id"]
        name = doc["name"]
        # 해당없음 체크된 서류는 SKIP 처리.
        # 단 필수 서류(1~8번)는 예외 상황이므로 '보완 또는 확인'(WARN)으로 올려 담당자가 확인하게 한다.
        if skips.get(did) and doc.get("required"):
            all_results[name] = [{
                "항목": "해당없음 처리",
                "결과": "WARN",
                "추출값": "-",
                "비고": "해당없음 체크 — 일반적으로 필수 서류이므로 공사지원담당자 확인 필요",
            }]
            continue
        if skips.get(did):
            all_results[name] = [{
                "항목": "해당없음 처리",
                "결과": "SKIP",
                "추출값": "-",
                "비고": "사용자가 해당없음 체크",
            }]
            continue
        files = uploaded.get(did, [])
        jobs.append((did, name, files))

    # Gemini API 병렬 호출 — 서류별로 동시에 검토.
    # 단, 산안비 서류(doc06)를 먼저 검토하고 그 결과가 나온 뒤에 준공계(doc01)를 검토한다.
    # (산안비 인정금액이 준공금액 대조에 쓰이므로 — 인정금액 반영 로직은 후속 작업)
    # 나머지 서류는 doc06 과 동시에 진행되므로, 늘어나는 시간은 doc01 검토 시간만큼이다.
    # 서류별 검토 소요시간(초) — 검토 1건마다 서버 로그에 한 줄 남김 (개발자 확인용, 화면 미표시)
    review_t0 = time.perf_counter()
    doc_secs: dict[str, float] = {}

    if jobs:
        def _timed_review(did, name, files, *args):
            t0 = time.perf_counter()
            try:
                return reviewer.review_document(did, name, files, *args)
            finally:
                doc_secs[name] = time.perf_counter() - t0

        def _submit(executor, did, name, files):
            return executor.submit(
                _timed_review, did, name, files, project_info, company,
                final_cost if did == "doc01" else None,
                final_cost_meta if did == "doc01" else None,
            )

        with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
            futures = {}
            doc06_future = None
            doc01_job = None
            for did, name, files in jobs:
                if did == "doc01":
                    doc01_job = (did, name, files)
                    continue
                fut = _submit(executor, did, name, files)
                futures[fut] = name
                if did == "doc06":
                    doc06_future = fut
            if doc01_job is not None:
                if doc06_future is not None:
                    try:
                        doc06_future.result()   # doc06 완료 대기 (오류는 아래 결과 수집에서 그대로 드러남)
                    except Exception as e:
                        app.logger.warning("doc06 검토 오류 — doc01 은 계속 진행: %s", e)
                futures[_submit(executor, *doc01_job)] = doc01_job[1]
            for future, name in futures.items():
                all_results[name] = future.result()

    # 검토시간 로그 — Railway 로그(Deploy Logs)에서 "[검토시간]" 으로 검색해 확인
    try:
        parts = ", ".join(f"{n} {s:.1f}s" for n, s in
                          sorted(doc_secs.items(), key=lambda kv: -kv[1]))
        print(f"[검토시간] 전체 {time.perf_counter() - review_t0:.1f}s | {company} | "
              f"{project_info.get('name', '')} | {parts}", flush=True)
    except Exception as e:
        app.logger.warning("검토시간 로그 기록 실패: %s", e)

    # 서류 간 대조 (예: 기밀시험 시험일자 ↔ 준공계 착공일자) — 모든 서류 검토 후 1회
    extracted = {}
    try:
        extracted = reviewer.apply_cross_checks(all_results, project_info) or {}
    except Exception as e:
        app.logger.warning("서류 간 대조 실패(검토 결과는 그대로 사용): %s", e)

    # 준공계에서 AI 가 읽은 착공일자 → QR 공유 페이지 '공사 정보' 표시용으로 보관
    start = reviewer._date_2or4((extracted.get("준공계") or {}).get("착공일자"))
    info = dict(session.get("project_info", {}))
    if start:
        info["start_date"] = start.strftime("%Y-%m-%d")
    else:
        info.pop("start_date", None)
    # 준공도면 연장표 합계(총연장) → 검토 결과·QR 공유 페이지 요약 표시용으로 보관
    total = (extracted.get("준공도면(PDF)") or {}).get("연장_합계")
    if total is not None:
        info["total_length"] = f"{total:g}"
    else:
        info.pop("total_length", None)
    session["project_info"] = info

    save_results(all_results)

    # 채팅 컨텍스트 구축 (검토 결과 + PDF 텍스트 추출본) — In-memory 보관
    try:
        old_chat_id = session.get("chat_id")
        if old_chat_id:
            chat.clear(old_chat_id)
        new_id = chat.new_chat_id()
        context = chat.build_context(all_results, uploaded, project_info, DOCUMENTS)
        chat.save(new_id, context)
        session["chat_id"] = new_id
    except Exception:
        # 채팅 컨텍스트 빌드 실패가 검토 자체를 막으면 안 됨
        session.pop("chat_id", None)

    # 공사 저장은 브라우저(IndexedDB)에서 수행 — 검토 직후 1회만 export.
    # 결과 페이지가 이 플래그를 보고 /project/export 를 호출해 로컬에 저장한다.
    session["just_reviewed"] = True

    return redirect(url_for("result"))


@app.route("/review/override", methods=["POST"])
def review_override():
    """검토자가 카드별로 'OK 처리' 토글 — session 에 manual_overrides 누적."""
    if "company" not in session:
        return jsonify({"ok": False, "error": "로그인이 필요합니다."}), 401
    data = request.get_json(silent=True) or {}
    doc_name = (data.get("doc_name") or "").strip()
    item_idx = data.get("item_idx")
    override = bool(data.get("override"))
    if not doc_name or item_idx is None:
        return jsonify({"ok": False, "error": "doc_name / item_idx 필요"}), 400
    try:
        item_idx = int(item_idx)
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "item_idx 정수 아님"}), 400

    overrides = session.get("manual_overrides", {}) or {}
    doc_overrides = list(overrides.get(doc_name, []))
    if override:
        if item_idx not in doc_overrides:
            doc_overrides.append(item_idx)
    else:
        doc_overrides = [i for i in doc_overrides if i != item_idx]
    if doc_overrides:
        overrides[doc_name] = doc_overrides
    else:
        overrides.pop(doc_name, None)
    session["manual_overrides"] = overrides
    return jsonify({"ok": True, "override": override})


@app.route("/result")
def result():
    if "company" not in session:
        return redirect(url_for("login"))
    all_results = load_results()
    if not all_results:
        # 시공사: 검토 결과 없으면 1번 탭으로 보냄
        # 관리자: 테스트/검수용으로 빈 상태 진입 허용
        if not _is_admin():
            return redirect(url_for("index"))
        all_results = {}

    # 검토 직후 진입이면 1회만 브라우저 저장 트리거 (플래그는 소비 후 제거)
    just_reviewed = bool(session.pop("just_reviewed", False))

    # 검토자 수동 OK 처리(manual_overrides) 적용
    overrides = session.get("manual_overrides") or {}
    all_results = _apply_overrides(all_results, overrides)

    # 서류 단위 집계 (각 슬롯은 서류 개수, 합 ≤ DOCUMENTS 총 개수)
    counts = {"OK": 0, "NG": 0, "WARN": 0, "SKIP": 0}
    for _doc_name, rows in all_results.items():
        if not rows:
            continue
        has_ng   = any(r["결과"] == "NG"   for r in rows)
        has_warn = any(r["결과"] == "WARN" for r in rows)
        all_skip = all(r["결과"] == "SKIP" for r in rows)
        if all_skip:
            counts["SKIP"] += 1   # 해당 없음
        elif has_ng:
            counts["NG"] += 1     # 보완 또는 확인 (NG 포함)
        elif has_warn:
            counts["WARN"] += 1   # 보완 또는 확인 (WARN 만)
        else:
            counts["OK"] += 1     # 양호
    verdict_pass = (counts["NG"] + counts["WARN"]) == 0

    # 첨부 파일명 (미리보기용) — bytes 불필요, 빠른 경로 로드
    file_names = load_file_names()

    # 정산 여부 + 최종 공사비 계산 — 헬퍼로 통합 (reviewer 와 공통 사용)
    project_info = session.get("project_info", {})
    adjustment_required = _compute_adjustment_required(project_info)
    if adjustment_required is True:
        adjustment_label = "정산 대상"
    elif adjustment_required is False:
        adjustment_label = "정산 비대상"
    else:
        adjustment_label = "-"
    final_cost, final_cost_meta = unit_prices_store.compute_final_cost(
        project_info, adjustment_required
    )

    return render_template(
        "result.html",
        company=session["company"],
        all_results=all_results,
        counts=counts,
        verdict_pass=verdict_pass,
        documents=DOCUMENTS,
        file_names=file_names,
        project_info=project_info,
        adjustment_label=adjustment_label,
        adjustment_required=adjustment_required,
        final_cost=final_cost,
        final_cost_meta=final_cost_meta,
        length_formula=_length_formula(project_info),
        just_reviewed=just_reviewed,
    )


@app.route("/preview/<doc_id>/<int:idx>")
def preview_file(doc_id: str, idx: int):
    """첨부 파일 미리보기 — 검토 결과 우측 패널에서 사용."""
    if "company" not in session:
        return "", 401
    uploaded = load_uploaded()
    files = uploaded.get(doc_id, [])
    if idx < 0 or idx >= len(files):
        return "", 404
    filename, file_bytes = files[idx]
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext in ppe_status.XLSX_EXTS:   # 엑셀은 출력용 PDF 로 그려서 보여 줌
        try:
            file_bytes, ext = ppe_status.render_pdf(file_bytes), "pdf"
            filename = filename.rsplit(".", 1)[0] + ".pdf"
        except Exception as e:
            app.logger.warning("지급현황 미리보기 생성 실패(%s): %s", filename, e)
            return "", 404
    mime = {
        "pdf":  "application/pdf",
        "jpg":  "image/jpeg",
        "jpeg": "image/jpeg",
        "png":  "image/png",
    }.get(ext, "application/octet-stream")
    # conditional=True → Range 요청 지원
    # (PDF.js 가 스캔본 큰 PDF 의 첫 페이지에 필요한 부분만 먼저 받아서 빠르게 렌더링)
    response = send_file(
        io.BytesIO(file_bytes),
        mimetype=mime,
        download_name=filename,
        as_attachment=False,
        conditional=True,
    )
    # ETag — 같은 파일 재요청 시 304 응답으로 절약
    response.set_etag(f"preview-{doc_id}-{idx}-{len(file_bytes)}")
    # 1시간 브라우저 캐시 (같은 파일 재요청 시 즉시 표시)
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@app.after_request
def _static_long_cache(response):
    """정적 자산 강력 캐시 (1년 immutable) — 첫 진입 후엔 304 검증 요청조차 안 함.

    - /static/pdfjs/ : 버전 고정 디렉토리. 변경 없음 → 안전.
    - /static/css/, /static/js/ : style.css?v=<mtime>, app.js?v=<mtime>
      형태로 이미 asset_version 쿼리 무효화 사용 중. 파일 수정 시 mtime
      이 바뀌어 ?v= 값이 변경 → 브라우저가 새 URL 로 인식 → 새로 받음.
      따라서 1년 immutable 캐시 적용해도 수정 즉시 반영됨.
    """
    try:
        path = request.path
        if (path.startswith("/static/pdfjs/")
                or path.startswith("/static/css/")
                or path.startswith("/static/js/")):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    except Exception:
        pass
    return response


@app.route("/warmup", methods=["POST"])
def warmup():
    """Gemini 모델 워밍업 — 결과 검토 전 cold start 줄임."""
    if "company" not in session:
        return jsonify({"ok": False}), 401
    if not config.GEMINI_API_KEY:
        return jsonify({"ok": False, "reason": "no_key"})
    try:
        import google.generativeai as genai
        genai.configure(api_key=config.GEMINI_API_KEY)
        model = genai.GenerativeModel(config.GEMINI_MODEL)
        _ = model.generate_content("ping").text  # 최소 호출로 connection/auth 워밍업
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:120]})


# ── 검토 결과 채팅 ────────────────────────────────────────────
@app.route("/chat", methods=["POST"])
def chat_ask():
    if "company" not in session:
        return jsonify({"ok": False, "error": "로그인이 필요합니다."}), 401
    chat_id = session.get("chat_id")
    if not chat_id:
        return jsonify({"ok": False, "error": "검토 결과가 없습니다. 먼저 검토를 진행해주세요."}), 400
    message = (request.form.get("message") or "").strip()
    if not message:
        return jsonify({"ok": False, "error": "메시지가 비어있습니다."}), 400
    if len(message) > 2000:
        return jsonify({"ok": False, "error": "메시지가 너무 깁니다 (2000자 이내)."}), 400
    res = chat.ask(chat_id, message, company=session.get("company", ""))
    if not res["ok"]:
        return jsonify({"ok": False, "error": res.get("error") or "알 수 없는 오류"}), 500
    return jsonify({"ok": True, "answer": res["answer"]})


@app.route("/chat/history", methods=["GET"])
def chat_history():
    """페이지 로드 시 이전 대화 복원용."""
    if "company" not in session:
        return jsonify({"ok": False, "history": []}), 401
    chat_id = session.get("chat_id")
    if not chat_id:
        return jsonify({"ok": True, "history": []})
    return jsonify({"ok": True, "history": chat.get_history(chat_id)})


@app.route("/download/pdf")
def download_pdf():
    if "company" not in session:
        return redirect(url_for("login"))
    all_results = load_results()
    overrides = session.get("manual_overrides") or {}
    all_results = _apply_overrides(all_results, overrides)  # 검토자 OK 처리 반영

    # 출력 차단: 보완 또는 확인(NG·WARN) 항목이 남아 있으면 출력하지 않고 결과 화면 안내창으로
    # (큰 업로드 파일을 읽기 전에 먼저 확인)
    if any(r.get("결과") in ("NG", "WARN")
           for rows in all_results.values() for r in (rows or [])):
        return redirect(url_for("result", blocked=1))

    uploaded = load_uploaded()
    if not uploaded:
        flash("첨부된 파일이 없습니다.", "error")
        return redirect(url_for("result"))

    # 검토 결과를 share_store 에 저장하고 QR URL 생성
    # 출력할 때마다 새로 저장 → QR 은 '그 PDF 를 출력한 시점'의 검토 결과를 보여 준다
    # (재검토·시공관리자 확인 변경 후 재출력하면 새 QR. 이전 PDF 의 QR 은 이전 결과 그대로)
    share_url = None
    project_info = session.get("project_info", {})
    company = session.get("company", "")
    if all_results:
        try:
            review_id = share_store.save({
                "company": company,
                "project_info": project_info,
                "all_results": all_results,
            })
            share_url = url_for("share_result", review_id=review_id, _external=True)
        except Exception as e:
            app.logger.warning("QR 공유 결과 저장 실패 — QR 없이 PDF 출력: %s", e)

    # 준공도면은 SRM 포털에 따로 제출하므로 통합 PDF 에서 제외 (검토 결과만 업체에 전달)
    pdf_bytes = output.merge_attachments_to_pdf(
        uploaded, [d for d in DOCUMENTS if d["id"] != DRAWING_DOC_ID],
        share_url=share_url,
        project_name=project_info.get("name", ""),
    )
    return send_file(
        io.BytesIO(pdf_bytes),
        as_attachment=True,
        download_name="준공서류_첨부통합.pdf",
        mimetype="application/pdf",
    )


# ── 공사 저장소 (브라우저 IndexedDB 기반) ─────────────────────────
@app.route("/project/export", methods=["GET"])
def project_export():
    """현재 세션의 공사를 브라우저(IndexedDB) 저장용으로 내보냄.
    검토 결과가 있을 때만 유효. 파일 bytes 는 base64 로 직렬화.
    반환: {ok, company, project_name, project_info, all_results, file_names, files}
    """
    if "company" not in session:
        return jsonify({"ok": False, "error": "로그인이 필요합니다."}), 401
    all_results = load_results()
    project_info = session.get("project_info") or {}
    name = (project_info.get("name") or "").strip()
    if not all_results or not name:
        return jsonify({"ok": False, "error": "저장할 검토 결과가 없습니다."})

    uploaded = load_uploaded()   # {doc_id: [(filename, bytes), ...]}
    files, file_names = {}, {}
    for did, flist in (uploaded or {}).items():
        files[did] = [
            {"name": fn, "b64": base64.b64encode(b).decode("ascii")}
            for fn, b in flist
        ]
        file_names[did] = [fn for fn, _b in flist]

    return jsonify({
        "ok": True,
        "company": session.get("company", ""),
        "project_name": name,
        "project_info": project_info,
        "all_results": all_results,
        "file_names": file_names,
        "files": files,
    })


@app.route("/project/restore", methods=["POST"])
def project_restore():
    """브라우저(IndexedDB)에서 보낸 공사를 세션·임시파일·채팅으로 복원."""
    if "company" not in session:
        return jsonify({"ok": False, "error": "로그인이 필요합니다."}), 401
    t0 = time.perf_counter()
    data = request.get_json(silent=True) or {}
    project_info = data.get("project_info") or {}
    all_results = data.get("all_results") or {}
    files_in = data.get("files") or {}
    t_json = time.perf_counter()

    # base64 → bytes 복원: {doc_id: [(filename, bytes), ...]}
    uploaded = {}
    try:
        for did, flist in files_in.items():
            uploaded[did] = [
                (item.get("name") or "", base64.b64decode(item.get("b64") or ""))
                for item in (flist or [])
            ]
    except Exception as e:
        app.logger.warning("공사 불러오기: 첨부파일 복원 실패 — %s", e)
        return jsonify({"ok": False, "error": "파일 복원 실패"}), 400
    t_decode = time.perf_counter()

    # 세션 + 임시 디스크에 복원
    session["project_info"] = project_info
    save_uploaded(uploaded)
    save_results(all_results)
    # skips 는 새로 default 로, 이전 OK 처리는 초기화
    session["skips"] = {d["id"]: True for d in DOCUMENTS if d.get("default_skip")}
    session.pop("manual_overrides", None)
    t_save = time.perf_counter()

    # 채팅 컨텍스트 재구축
    try:
        old_chat_id = session.get("chat_id")
        if old_chat_id:
            chat.clear(old_chat_id)
        if all_results:
            new_id = chat.new_chat_id()
            context = chat.build_context(all_results, uploaded, project_info, DOCUMENTS)
            chat.save(new_id, context)
            session["chat_id"] = new_id
    except Exception as e:
        app.logger.warning("공사 불러오기: 채팅 맥락 재구축 실패(채팅만 영향) — %s", e)
    t_chat = time.perf_counter()

    # 구간별 시간(초) — 느림 원인 측정용. 서버 로그 + 응답에 함께 실어 브라우저 콘솔에서도 확인
    n_files = sum(len(v) for v in uploaded.values())
    n_bytes = sum(len(b) for v in uploaded.values() for _, b in v)
    timing = {
        "json_s": round(t_json - t0, 2), "decode_s": round(t_decode - t_json, 2),
        "save_s": round(t_save - t_decode, 2), "chat_s": round(t_chat - t_save, 2),
        "total_s": round(t_chat - t0, 2), "files": n_files, "mb": round(n_bytes / 1e6, 2),
    }
    app.logger.info("공사 불러오기 서버 처리 시간: %s", timing)

    # 검토 결과 있으면 result, 없으면 upload 페이지로
    target = "result" if all_results else "index"
    return jsonify({"ok": True, "redirect": url_for(target), "timing": timing})


# ── 검토 결과 공유 (QR 스캔용, 인증 X) ──────────────────────────
@app.route("/r/<review_id>")
def share_result(review_id: str):
    """발주처용 read-only 검토 결과 페이지. UUID 가 비공개 보안 역할."""
    record = share_store.load(review_id)
    if not record:
        return render_template("share_expired.html"), 404
    payload = record.get("payload", {})
    all_results = payload.get("all_results", {})
    project_info = payload.get("project_info", {})

    # CHECK = 시공관리자가 '확인(OK 처리)'한 항목이 있는 서류 → 공사지원담당자가 직접 확인
    counts = {"OK": 0, "NG": 0, "WARN": 0, "SKIP": 0, "CHECK": 0}
    for _name, rows in all_results.items():
        if not rows:
            continue
        has_ng = any(r["결과"] == "NG" for r in rows)
        has_warn = any(r["결과"] == "WARN" for r in rows)
        all_skip = all(r["결과"] == "SKIP" for r in rows)
        has_check = any(r.get("검토자_확인") for r in rows)
        if all_skip:
            counts["SKIP"] += 1
        elif has_ng:
            counts["NG"] += 1
        elif has_warn:
            counts["WARN"] += 1
        elif has_check:
            counts["CHECK"] += 1
        else:
            counts["OK"] += 1
    verdict_pass = (counts["NG"] == 0 and counts["WARN"] == 0)

    # 기존관재질: 발주서 값 우선, 없으면 준공정보의 'PLP 해당' 체크로 표시
    old_pipe = (project_info.get("order") or {}).get("old_pipe") or ""
    if not old_pipe and "plp" in project_info:
        old_pipe = "PLP" if project_info.get("plp") else "PE"   # 기존관 재질은 PE·PLP 둘 중 하나

    # 정산 여부 계산식 + 최종 공사비 — 검토 결과 화면과 같은 방식
    adjustment_required = _compute_adjustment_required(project_info)
    final_cost, _meta = unit_prices_store.compute_final_cost(project_info, adjustment_required)

    return render_template(
        "share_result.html",
        old_pipe=old_pipe,
        adjustment_required=adjustment_required,
        length_formula=_length_formula(project_info),
        final_cost=final_cost,
        documents=DOCUMENTS,
        all_results=all_results,
        project_info=project_info,
        counts=counts,
        verdict_pass=verdict_pass,
        saved_at=record.get("saved_at", ""),
        expires_at=record.get("expires_at", ""),
        company=payload.get("company", ""),
    )


@app.route("/admin/prompts", methods=["GET"])
def admin_prompts():
    if not _is_admin():
        return redirect(url_for("index"))
    items = prompts_store.list_for_admin()
    return render_template(
        "admin_prompts.html",
        company=session["company"],
        items=items,
    )


@app.route("/admin/prompts/save", methods=["POST"])
def admin_prompts_save():
    if not _is_admin():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    doc_id = request.form.get("doc_id", "")
    prompt = request.form.get("prompt", "")
    if not any(d["id"] == doc_id for d in DOCUMENTS):
        return jsonify({"ok": False, "error": "invalid doc_id"}), 400
    # 현재 기본값 버전을 함께 기록 (빈 값이면 기본값 복원)
    prompts_store.save_prompt(doc_id, prompt)
    return jsonify({"ok": True})


@app.route("/admin/prompts/reset", methods=["POST"])
def admin_prompts_reset():
    """단일 서류 프롬프트를 기본값으로 초기화."""
    if not _is_admin():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    doc_id = request.form.get("doc_id", "")
    prompts_store.reset_prompt(doc_id)
    # 기본 프롬프트 반환
    doc = next((d for d in DOCUMENTS if d["id"] == doc_id), None)
    default_prompt = prompts_store.get_default(doc["name"], doc["id"]) if doc else ""
    return jsonify({"ok": True, "default_prompt": default_prompt})


# ── 연간단가표 관리자 라우트 ────────────────────────────────────
@app.errorhandler(unit_prices_store.UnitPricesReadError)
def _unit_prices_read_error(e):
    """단가표 파일을 읽지 못한 상태의 저장·추가·삭제·초기화 요청 — 덮어쓰지 않고 안내."""
    return jsonify({"ok": False, "error": "단가표 파일을 읽지 못해 저장하지 않았습니다.\n(기존 단가는 그대로 보호됩니다)\n관리자에게 문의하세요.\n\n" + str(e)}), 500


@app.route("/admin/unit-prices", methods=["GET"])
def admin_unit_prices():
    if "company" not in session:
        return redirect(url_for("login"))
    if not _is_admin():
        return redirect(url_for("index"))
    years = unit_prices_store.list_years()
    selected = request.args.get("year") or (years[0] if years else "")
    prices = unit_prices_store.get_year(selected) if selected else unit_prices_store._empty_year()
    return render_template(
        "admin_unit_prices.html",
        company=session["company"],
        years=years,
        selected_year=selected,
        prices=prices,
        length_keys=unit_prices_store.LENGTH_KEYS,
        material_keys=unit_prices_store.MATERIAL_KEYS,
        material_display=unit_prices_store.MATERIAL_DISPLAY,
        right_column_items=unit_prices_store.RIGHT_COLUMN_ITEMS,
    )


@app.route("/admin/unit-prices/save", methods=["POST"])
def admin_unit_prices_save():
    if not _is_admin():
        return jsonify({"ok": False}), 403
    year = (request.form.get("year") or "").strip()
    if not year:
        return jsonify({"ok": False, "error": "연도 필수"}), 400

    prices = {}
    for mat in unit_prices_store.MATERIAL_KEYS:
        prices[mat] = {}
        for lk in unit_prices_store.LENGTH_KEYS:
            raw = (request.form.get(f"{mat}__{lk}") or "0").replace(",", "").strip()
            try:
                prices[mat][lk] = int(raw) if raw else 0
            except ValueError:
                prices[mat][lk] = 0
    # 우측 컬럼 단일 항목들 (PLP / ASP 쪽포장 / 영구도로점용허가신청수수료) — 도로재질·연장 무관
    for item in unit_prices_store.RIGHT_COLUMN_ITEMS:
        raw = (request.form.get(item["key"]) or "0").replace(",", "").strip()
        try:
            prices[item["key"]] = int(raw) if raw else 0
        except ValueError:
            prices[item["key"]] = 0

    unit_prices_store.set_year(year, prices)
    return jsonify({"ok": True})


@app.route("/admin/unit-prices/add", methods=["POST"])
def admin_unit_prices_add():
    if not _is_admin():
        return jsonify({"ok": False}), 403
    year = (request.form.get("year") or "").strip()
    if not year.isdigit() or len(year) != 4:
        return jsonify({"ok": False, "error": "4자리 연도를 입력하세요"}), 400
    added = unit_prices_store.add_year(year)
    return jsonify({"ok": True, "added": added})


@app.route("/admin/unit-prices/delete", methods=["POST"])
def admin_unit_prices_delete():
    if not _is_admin():
        return jsonify({"ok": False}), 403
    year = (request.form.get("year") or "").strip()
    if not year:
        return jsonify({"ok": False, "error": "연도 필수"}), 400
    unit_prices_store.delete_year(year)
    return jsonify({"ok": True})


@app.route("/admin/unit-prices/reset", methods=["POST"])
def admin_unit_prices_reset():
    """해당 연도의 단가만 0으로 초기화. 연도 자체는 유지."""
    if not _is_admin():
        return jsonify({"ok": False}), 403
    year = (request.form.get("year") or "").strip()
    if not year:
        return jsonify({"ok": False, "error": "연도 필수"}), 400
    ok = unit_prices_store.reset_year(year)
    if not ok:
        return jsonify({"ok": False, "error": "존재하지 않는 연도"}), 404
    return jsonify({"ok": True})


# ── API 사용량 관리자 라우트 ────────────────────────────────────
@app.route("/admin/usage", methods=["GET"])
def admin_usage():
    if "company" not in session:
        return redirect(url_for("login"))
    if not _is_admin():
        return redirect(url_for("index"))

    # doc_id → 한글 서류명 매핑 (chat 같은 비-document id 는 별도 표기)
    doc_name_map = {d["id"]: d["name"] for d in DOCUMENTS}
    doc_name_map["chat"] = "AI 챗봇"

    # 1회 파일 read 로 4종 집계 동시 계산 (기존: _load_all() 4번)
    metrics = usage_store.compute_admin_metrics(daily_days=30, period="month")
    for row in metrics["by_doc"]:
        row["display"] = doc_name_map.get(row["doc"], row["doc"])

    # Gemini 모델 ID → 화면 표시명
    model_display_map = {
        "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
        "gemini-3.5-flash": "Gemini 3.5 Flash",
        "gemini-2.5-flash-lite": "Gemini 2.5 Flash Lite",
        "gemini-2.5-flash": "Gemini 2.5 Flash",
        "gemini-2.5-pro": "Gemini 2.5 Pro",
    }
    model_display = model_display_map.get(config.GEMINI_MODEL, config.GEMINI_MODEL)
    # 서류별로 다른 모델을 쓰는 경우 함께 표시 (예: 6번 서류 Flash)
    extra = []
    for did, m in config.DOC_MODELS.items():
        if m != config.GEMINI_MODEL:
            num = next((d["num"] for d in DOCUMENTS if d["id"] == did), did)
            extra.append(f"{num}번 서류: {model_display_map.get(m, m)}")
    if extra:
        model_display += " (" + ", ".join(extra) + ")"

    return render_template(
        "admin_usage.html",
        company=session["company"],
        summary=metrics["summary"],
        daily=metrics["daily"],
        by_doc=metrics["by_doc"],
        by_company=metrics["by_company"],
        model_display=model_display,
    )


@app.route("/status")
def status():
    """AI 검토 활성 여부 진단용."""
    key = config.GEMINI_API_KEY or ""
    return jsonify({
        "ai_enabled": not config.USE_MOCK,
        "model": config.GEMINI_MODEL,
        "api_key_set": bool(key),
        "api_key_length": len(key),
        "api_key_preview": (key[:6] + "..." + key[-4:]) if len(key) > 10 else "",
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    # Railway/외부 호스팅: 0.0.0.0, 로컬: 127.0.0.1
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    app.run(host=host, port=port, debug=debug)
