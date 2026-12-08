// ── 검토 시작 시 오버레이 + 진행 막대 + 상태 텍스트 순환 ──────────
const reviewForm = document.getElementById('review-form');
const reviewOverlay = document.getElementById('review-overlay');
const reviewProgressBar = document.getElementById('review-progress-bar');
const reviewStatusText = document.getElementById('review-status-text');

// 검토 강제 종료 + 30초 경과 시 재시도 알림
const REVIEW_TIMEOUT_ALERT_MS = 30000;
let reviewTimeoutAlertTimer = null;

function showReviewTimeoutAlert() {
  const a = document.getElementById('review-timeout-alert');
  if (a) a.hidden = false;
}
function hideReviewTimeoutAlert() {
  const a = document.getElementById('review-timeout-alert');
  if (a) a.hidden = true;
}
function abortReview() {
  if (reviewTimeoutAlertTimer) clearTimeout(reviewTimeoutAlertTimer);
  window.location.reload();
}
(function bindReviewOverlayButtons() {
  const closeBtn = document.getElementById('review-overlay-close');
  if (closeBtn) closeBtn.addEventListener('click', abortReview);
  const retryBtn = document.getElementById('review-retry-btn');
  if (retryBtn) retryBtn.addEventListener('click', abortReview);
  const keepBtn = document.getElementById('review-keep-waiting-btn');
  if (keepBtn) keepBtn.addEventListener('click', hideReviewTimeoutAlert);
})();

// 서류별 검토 항목 — 회색 안내 텍스트 순환용 (시각 효과)
// 실제 검토는 백엔드에서 병렬 처리되며, 이 목록은 사용자 체감용 progress.
const REVIEW_FLOW = {
  doc11: { name: "준공도면(PDF)", items: ["서류 첨부 여부", "공사명 확인", "업체명 확인", "공사번호 확인", "준공연장 확인", "심도 확인", "융착번호 확인", "개수표 확인", "융착 데이터 대조", "작업일보 융착 대조", "작업일보 공사번호 대조", "작업일보 연장 대조", "작업일보 시공일자 대조"] },
  doc01: { name: "준공계", items: ["서류 첨부 여부", "공사명 확인", "준공일자 확인", "준공금액 확인", "업체명 확인", "대표이사 직인", "작업일보 첫날 대조", "작업일보 마지막날 대조", "산안비 공사기간(시작) 대조", "산안비 공사기간(끝) 대조", "산안비 공사금액 대조", "하도급 작업 날짜 대조", "자재성적서 날짜 대조"] },
  doc02: { name: "하도급 공종별 작업내역서", items: ["서류 첨부 여부", "공공측량 품명", "단위·수량", "공공측량 단가", "타 용역 기재 여부", "작업 날짜"] },
  doc03: { name: "기밀시험 데이터", items: ["서류 첨부 여부", "공사명 확인", "기준 시험압력", "시험일자 확인", "압력 유지 확인", "시험 시간 확인", "작업일보 마지막날 대조"] },
  doc04: { name: "융착 데이터", items: ["서류 첨부 여부", "공사명 확인", "융착 일자 확인", "작업결과 확인", "융착시간 확인", "작업일보 작업일 대조"] },
  doc10: { name: "자재성적서", items: ["서류 첨부 여부", "성적서 목록", "성적서 판정", "성적서 직인", "성적서 날짜(착공일 대조)", "작업일보 자재 대조"] },
  doc05: { name: "교육일지/작업일보/스케치도면", items: ["작업일보", "안전보건환경 교육 및 TBM일지", "교육 및 TBM 사진", "스케치도면", "작업일보 인원 명단", "작업일보 융착 개소", "작업일보 자재내역", "작업일보 양식", "장비 검교정 일자", "교육일지 양식", "공사명 확인", "공사번호 확인", "배관 연장 확인", "자재성적서 대조", "기밀시험 시험일자 대조", "준공계 착공일자 대조", "준공계 준공일자 대조", "융착 일자 대조"] },
  doc06: { name: "산업안전보건관리비 내역서", items: ["산안비 사용내역서", "항목 별 사용내역", "사진대지", "사진 수량 대조", "세금계산서", "거래명세서", "지급대장", "준공계 착공일자 대조", "준공계 준공일자 대조", "준공계 준공금액 대조", "사용기준 단가·수량 한도", "사용기준 품목 확인", "보호구 지급현황", "지급현황 공사 행", "지급현황 수량 대조", "지급현황 지급일", "보호구 재지급 주기(30일)", "지급현황 작업자 대조"] },
  doc09: { name: "화재위험작업허가서", items: ["서류 첨부 여부", "허가서·첨부1·첨부2 구성", "공사명 확인", "허가일자 확인", "안전조치 확인", "서명/날인 확인", "위험물 현황", "현장사진 확인", "작업일보 작업일자 대조", "작업일보 인원수 대조"] },
  doc07: { name: "저심도배관현황", items: ["서류 첨부 여부"] },
  doc08: { name: "기타서류", items: ["서류 첨부 여부"] }
};
const DOC_ORDER = ["doc11", "doc01", "doc02", "doc03", "doc04", "doc10", "doc05", "doc06", "doc09", "doc07", "doc08"];

function buildReviewSteps() {
  // 해당없음 체크된 서류는 제외
  const skipped = new Set();
  document.querySelectorAll('.skip-check:checked').forEach(cb => {
    if (cb.dataset.docId) skipped.add(cb.dataset.docId);
  });
  const steps = [];
  for (const docId of DOC_ORDER) {
    if (skipped.has(docId)) continue;
    const doc = REVIEW_FLOW[docId];
    if (!doc) continue;
    for (const item of doc.items) {
      steps.push(`${doc.name} 검토 중 - ${item}`);
    }
  }
  return steps;
}

// 발주서 미첨부 → 검토 시작 막음 (서버 review() 에서도 한 번 더 막음)
const ORDER_REQUIRED_MSG = '발주서를 먼저 첨부하세요.\n발주서가 없으면 검토를 시작할 수 없습니다.';
function warnOrderRequired() {
  alert(ORDER_REQUIRED_MSG);
  const card = document.getElementById('order-card');
  if (card) {
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    card.classList.add('is-active');
  }
}
// 필수 서류(1~8번)가 첨부도 해당없음 체크도 없으면 → 검토 시작 막음 (서버 review() 에서도 한 번 더 막음)
function missingRequiredRows() {
  return Array.from(document.querySelectorAll('.doc-table tbody tr[data-required="1"]')).filter((row) => {
    const skip = row.querySelector('.skip-check');
    if (skip && skip.checked) return false;
    const box = row.querySelector('[data-chips-for]');
    return !(box && box.querySelector('.file-chip:not(.file-chip-pending)'));
  });
}
function warnRequiredDocs(rows) {
  if (!rows.length) return;
  const list = rows.map((r) => `  ${r.querySelector('.num-badge').textContent.trim()}. ${r.dataset.docName}`).join('\n');
  alert('다음 서류를 첨부하세요.\n' + list
    + '\n\n1~8번은 필수 서류입니다.\n해당이 없는 예외 상황이면\n그 서류의 [해당없음]에 체크하세요.'
    + '\n\n※ 해당없음으로 처리한 필수 서류는\n    공사지원담당자가 확인합니다.');
  rows[0].scrollIntoView({ behavior: 'smooth', block: 'center' });
}
if (new URLSearchParams(location.search).get('need_docs')) {
  history.replaceState(null, '', location.pathname);
  setTimeout(() => warnRequiredDocs(missingRequiredRows()), 50);
}
if (new URLSearchParams(location.search).get('need_order') === '1') {
  history.replaceState(null, '', location.pathname);
  setTimeout(warnOrderRequired, 50);
}

if (reviewForm && reviewOverlay) {
  reviewForm.addEventListener('submit', (e) => {
    // 발주서 칩(연결 해제 × 버튼)이 없으면 미첨부
    if (!document.getElementById('order-remove')) {
      e.preventDefault();
      warnOrderRequired();
      return;
    }
    const missing = missingRequiredRows();
    if (missing.length) {
      e.preventDefault();
      warnRequiredDocs(missing);
      return;
    }
    // ── 입력값 동기 보장 (race 해결) ──
    // blur 시 fetch /project-info 가 페이지 unload 로 취소될 수 있어,
    // 검토 시작 시점에 모든 project_info 입력값을 hidden 으로 함께 전송.
    // 백엔드 review() 가 form 에서 받은 값으로 session 을 먼저 갱신 후 검토.
    document.querySelectorAll('.project-info-input').forEach(input => {
      const field = input.dataset.field;
      if (!field) return;
      // 금액 계열은 콤마 표기로 들어가 있어 그대로 전송 (백엔드가 콤마 제거 처리)
      let hidden = reviewForm.querySelector(`input[type="hidden"][name="${field}"]`);
      if (!hidden) {
        hidden = document.createElement('input');
        hidden.type = 'hidden';
        hidden.name = field;
        reviewForm.appendChild(hidden);
      }
      hidden.value = input.value;
    });
    // PLP / 영구신청수수료 체크박스
    const checkboxFields = [
      { id: 'pi-plp', name: 'plp' },
      { id: 'pi-permit-fee', name: 'permit_fee' },
    ];
    checkboxFields.forEach(({ id, name }) => {
      const cb = document.getElementById(id);
      if (!cb) return;
      let hidden = reviewForm.querySelector(`input[type="hidden"][name="${name}"]`);
      if (!hidden) {
        hidden = document.createElement('input');
        hidden.type = 'hidden';
        hidden.name = name;
        reviewForm.appendChild(hidden);
      }
      hidden.value = cb.checked ? 'true' : 'false';
    });

    reviewOverlay.hidden = false;
    // 30초 경과 후 재시도 알림 표시
    if (reviewTimeoutAlertTimer) clearTimeout(reviewTimeoutAlertTimer);
    hideReviewTimeoutAlert();
    reviewTimeoutAlertTimer = setTimeout(showReviewTimeoutAlert, REVIEW_TIMEOUT_ALERT_MS);
    // 진행 막대 — 12초에 걸쳐 95%까지 ease-out으로 채움
    if (reviewProgressBar) {
      reviewProgressBar.style.transition = 'none';
      reviewProgressBar.style.width = '0%';
      requestAnimationFrame(() => {
        reviewProgressBar.style.transition = 'width 12s cubic-bezier(0.1, 0.7, 0.1, 1)';
        reviewProgressBar.style.width = '95%';
      });
    }
    // 상태 텍스트 순환 — 500ms 간격, 끝까지 가면 다시 처음으로
    if (reviewStatusText) {
      const steps = buildReviewSteps();
      if (steps.length > 0) {
        let idx = 0;
        reviewStatusText.textContent = steps[0];
        setInterval(() => {
          idx = (idx + 1) % steps.length;
          reviewStatusText.textContent = steps[idx];
        }, 500);
      }
    }
    // 버튼 비활성
    const btn = reviewForm.querySelector('.btn-review');
    if (btn) {
      btn.disabled = true;
      btn.style.opacity = '0.7';
    }
  });
}

// ── Gemini 워밍업 — 사용자가 검토 시작 누르기 전 미리 호출 ──────────
// 검토 시작 버튼 hover / 첫 파일 업로드 등으로 트리거하여 cold start 줄임
let _warmupTriggered = false;
function triggerWarmup() {
  if (_warmupTriggered) return;
  _warmupTriggered = true;
  fetch('/warmup', { method: 'POST' }).catch(() => {});
}
document.querySelectorAll('.btn-review').forEach(btn => {
  btn.addEventListener('mouseenter', triggerWarmup, { once: true });
  btn.addEventListener('focus', triggerWarmup, { once: true });
});
// 파일 업로드 발생 시점에도 한 번 warmup (검토까지 일반적으로 5초 이상 소요됨)
document.querySelectorAll('.file-input').forEach(input => {
  input.addEventListener('change', triggerWarmup, { once: true });
});

// 서버가 받지 않은 파일(준공도면 검사 — DWG To PDF 아님·세로 방향 등)과 사유를 알림
function alertRejected(rejected) {
  if (!rejected || !rejected.length) return;
  alert(rejected.map(r => `■ ${r.name}\n\n${r.reason}`).join('\n\n\n'));
}

// ── 첨부 파일에서 준공 정보 자동 입력 ───────────────────────────
// 준공도면 → 준공 연장(평면연장), 준공계(doc01) → 준공일자, 산안비(doc06) → 산업안전보건관리비.
// 서버가 업로드/삭제 응답에 autofill 을 실어 보내면 해당 입력칸에 반영하고 라벨 옆에 표시를 붙인다.
const AUTOFILL_INPUT = { extension: 'pi-extension', date: 'pi-date', safety_fee: 'pi-safety-fee' };
// 서버 app.py 의 _AUTOFILL_FIELD 와 같은 대응표 (doc11 = 준공도면)
const AUTOFILL_DOC = { doc11: 'extension', doc01: 'date', doc06: 'safety_fee' };
function autofillFieldFor(docId) { return AUTOFILL_DOC[docId] || null; }
const AUTOFILL_SRC = { extension: '준공도면', date: '준공계', safety_fee: '산안비 사용내역서' };
const AF_MARK = { pending: '…', mismatch: '!', failed: '✕' };
const autofillState = {};   // field → kind (pending|mismatch|failed)
// 라벨 옆에 작은 상태 점 표시(마우스를 올리면 말풍선). kind=null 이면 지움.
// 자동 입력 성공은 표시 없이 값만 채운다.
function setAutofillChip(field, kind, detail) {
  const label = document.querySelector(`label[for="${AUTOFILL_INPUT[field]}"]`);
  if (!label) return;
  label.querySelectorAll('.af-dot').forEach((d) => d.remove());
  if (!kind) { delete autofillState[field]; return; }
  autofillState[field] = kind;
  const dot = document.createElement('span');
  dot.className = `af-dot af-${kind}`;
  dot.innerHTML = AF_MARK[kind]
    + (detail ? `<span class="af-bubble" role="tooltip">${detail.split('\n').map(escapeHtml).join('<br>')}</span>` : '');
  label.appendChild(dot);
}
function escapeHtml(t) {
  return String(t).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function markAutofillPending(docId) {
  const field = autofillFieldFor(docId);
  if (!field) return;
  const input = document.getElementById(AUTOFILL_INPUT[field]);
  // 직접 입력해 둔 값은 서버도 덮어쓰지 않으므로(준공 연장은 도면값과 비교만) '읽는 중' 표시는 빈 칸·자동값일 때만
  const owned = input && input.value.trim() !== '' && input.dataset.autofilled !== '1';
  if (!owned) setAutofillChip(field, 'pending', `${AUTOFILL_SRC[field]}에서 읽는 중…`);
}
function applyAutofill(a) {
  if (!a || !a.field) {
    Object.keys(autofillState).forEach((f) => {
      if (autofillState[f] === 'pending') setAutofillChip(f, null);
    });
    return;
  }
  const input = document.getElementById(AUTOFILL_INPUT[a.field]);
  if (!input) return;
  if (a.status === 'filled' || a.status === 'cleared') {
    input.value = a.value || '';
    input.dataset.autofilled = a.status === 'filled' ? '1' : '';
    refreshEmptyState(input);
  }
  if (a.status === 'failed') {
    setAutofillChip(a.field, 'failed',
      `${AUTOFILL_SRC[a.field]}에서 값을 읽지 못했습니다.\n직접 입력하세요.`);
  } else if (a.status === 'kept' && a.doc_value != null && a.same === false) {
    setAutofillChip(a.field, 'mismatch',
      `입력값 ${a.value}m 와 준공도면 평면연장 ${a.doc_value}m 가 다릅니다.`
      + (a.detail ? `\n(${a.detail})` : ''));
  } else {
    setAutofillChip(a.field, null);
  }
}

// ── 파일 업로드 (AJAX) ───────────────────────────────────────────
// Upload 버튼·드래그앤드롭 공용 — 서류 행(docId)에 파일 첨부
async function uploadDocFiles(docId, files) {
  if (!files || files.length === 0) return;

  // 업로드 중 placeholder 칩 표시
  const pendingNames = Array.from(files).map(f => f.name);
  addPendingChips(docId, pendingNames);

  const fd = new FormData();
  for (const f of files) fd.append('files', f);
  markAutofillPending(docId);

  try {
    const res = await fetch(`/upload/${docId}`, { method: 'POST', body: fd });
    const data = await res.json();
    if (data.ok) {
      renderChips(docId, data.files);
      applyAutofill(data.autofill);
      alertRejected(data.rejected);
    } else {
      alert('업로드 실패\n' + (data.error || '알 수 없는 오류'));
      removePendingChips(docId);
    }
  } catch (err) {
    alert('네트워크 오류\n' + err.message);
    removePendingChips(docId);
  }
}

document.querySelectorAll('.file-input').forEach((input) => {
  input.addEventListener('change', async () => {
    const files = Array.from(input.files || []);
    input.value = '';
    await uploadDocFiles(input.dataset.docId, files);
  });
});

// ── 서류 행 드래그앤드롭 (발주서 칸과 같은 방식) ─────────────────
const DOC_FILE_EXT = /\.(pdf|jpe?g|png)$/i;
function isFileDrag(e) {
  return e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
}
document.querySelectorAll('.doc-table tbody tr[data-doc-id]').forEach((row) => {
  let depth = 0;   // 자식 칸 위를 지날 때 깜빡임 방지
  row.addEventListener('dragenter', (e) => {
    if (!isFileDrag(e)) return;
    e.preventDefault(); depth++; row.classList.add('is-dragover');
  });
  row.addEventListener('dragover', (e) => { if (isFileDrag(e)) e.preventDefault(); });
  row.addEventListener('dragleave', () => {
    depth = Math.max(0, depth - 1);
    if (depth === 0) row.classList.remove('is-dragover');
  });
  row.addEventListener('drop', (e) => {
    if (!isFileDrag(e)) return;
    e.preventDefault(); e.stopPropagation();
    depth = 0; row.classList.remove('is-dragover');
    if (row.classList.contains('is-skipped')) {
      alert('해당없음으로 체크된 서류입니다.\n첨부하려면 해당없음 체크를 해제하세요.');
      return;
    }
    const all = Array.from(e.dataTransfer.files || []);
    const xl = row.dataset.docId === 'doc06';   // 산안비 칸만 보호구 지급현황 엑셀 허용
    const okExt = (f) => DOC_FILE_EXT.test(f.name || '') || (xl && /\.(xlsx|xlsm)$/i.test(f.name || ''));
    const ok = all.filter(okExt);
    const bad = all.filter(f => !okExt(f));
    if (bad.length) {
      alert('첨부할 수 없는 형식이라 제외했습니다.\n(PDF·JPG·PNG' + (xl ? '·Excel(xlsx)' : '') + '만 가능)\n\n' + bad.map(f => f.name).join('\n'));
    }
    uploadDocFiles(row.dataset.docId, ok);
  });
});

// 행·발주서 칸 바깥에 파일을 놓았을 때 브라우저가 파일을 열며 페이지를 떠나지 않도록 막음
if (document.querySelector('.doc-table')) {
  window.addEventListener('dragover', (e) => { if (isFileDrag(e)) e.preventDefault(); });
  window.addEventListener('drop', (e) => { if (isFileDrag(e)) e.preventDefault(); });
}

// ── 파일 삭제 ─────────────────────────────────────────────────────
document.querySelector('.doc-table').addEventListener('click', async (e) => {
  const delBtn = e.target.closest('.file-chip-del');
  if (!delBtn) return;
  // 업로드 중 취소 버튼은 별도 핸들러
  if (delBtn.classList.contains('file-chip-cancel')) return;
  const docId = delBtn.dataset.docId;
  const idx = parseInt(delBtn.dataset.idx, 10);
  if (!docId || isNaN(idx)) return;

  try {
    const res = await fetch(`/remove/${docId}/${idx}`, { method: 'POST' });
    const data = await res.json();
    if (data.ok) { renderChips(docId, data.files); applyAutofill(data.autofill); }
    else alert('삭제 실패\n' + (data.error || ''));
  } catch (err) {
    alert('삭제 실패\n' + err.message);
  }
});

// ── 준공 정보 입력 (blur 시 저장, 금액은 콤마 포맷) ─────────────
function formatAmount(input) {
  const raw = input.value.replace(/[^\d]/g, '');
  if (raw) {
    input.value = parseInt(raw, 10).toLocaleString('ko-KR');
  }
}

const MONEY_FIELDS = new Set(['amount', 'land_fee', 'safety_fee']);

document.querySelectorAll('.project-info-input').forEach((input) => {
  // select는 change에서 즉시 저장 (blur 기다리지 않음)
  const isSelect = input.tagName === 'SELECT';
  const saveEvent = isSelect ? 'change' : 'blur';
  input.addEventListener(saveEvent, async () => {
    // 금액 계열 필드면 콤마 포맷 후 저장
    if (MONEY_FIELDS.has(input.dataset.field)) {
      formatAmount(input);
    }
    const fd = new FormData();
    fd.append('field', input.dataset.field);
    fd.append('value', input.value);
    try {
      await fetch('/project-info', { method: 'POST', body: fd });
    } catch (_) {}
  });

  // 금액 계열: Enter 시 콤마 포맷 + 저장 (blur 트리거)
  if (MONEY_FIELDS.has(input.dataset.field)) {
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        input.blur();
      }
    });
  }
});

// ── PLP 체크박스 ↔ 화재위험작업허가서 해당없음 연동 ──────────────
const plpCheck = document.getElementById('pi-plp');
const fireSkip = document.querySelector('.skip-check[data-doc-id="doc09"]');
const fireRow  = fireSkip ? fireSkip.closest('tr') : null;

async function syncSkipServer(docId, checked) {
  const fd = new FormData();
  fd.append('skip', checked ? 'true' : 'false');
  try { await fetch(`/skip/${docId}`, { method: 'POST', body: fd }); } catch (_) {}
}

if (plpCheck) {
  plpCheck.addEventListener('change', async () => {
    // 서버에 PLP 상태 저장
    const fd = new FormData();
    fd.append('field', 'plp');
    fd.append('value', plpCheck.checked ? 'true' : 'false');
    try { await fetch('/project-info', { method: 'POST', body: fd }); } catch (_) {}

    // PLP 체크 시 → 화재위험 해당없음 해제 (검토 필요)
    // PLP 해제 시 → 화재위험 해당없음 다시 체크 (기본 상태 복원)
    if (fireSkip && fireRow) {
      fireSkip.checked = !plpCheck.checked;
      fireRow.classList.toggle('is-skipped', fireSkip.checked);
      syncSkipServer('doc09', fireSkip.checked);
    }
  });
}

// ── 영구신청수수료 체크박스 (해당 시 Check, 단순 ON/OFF 저장) ──────
const permitFeeCheck = document.getElementById('pi-permit-fee');
if (permitFeeCheck) {
  permitFeeCheck.addEventListener('change', async () => {
    const fd = new FormData();
    fd.append('field', 'permit_fee');
    fd.append('value', permitFeeCheck.checked ? 'true' : 'false');
    try { await fetch('/project-info', { method: 'POST', body: fd }); } catch (_) {}
  });
}

// ── 해당없음 체크박스 ─────────────────────────────────────────────
document.querySelectorAll('.skip-check').forEach((cb) => {
  cb.addEventListener('change', async () => {
    const docId = cb.dataset.docId;
    const fd = new FormData();
    fd.append('skip', cb.checked ? 'true' : 'false');

    // 행 시각 표시
    const row = cb.closest('tr');
    if (row) row.classList.toggle('is-skipped', cb.checked);

    try {
      await fetch(`/skip/${docId}`, { method: 'POST', body: fd });
    } catch (_) {}
  });
});

// ── 행 클릭 → 활성화 (클립보드 paste 대상) ───────────────────────
let activeDocId = null;
let activeOrder = false;   // 발주서 칸이 붙여넣기 대상인지

document.querySelectorAll('.doc-table tbody tr').forEach((row) => {
  row.addEventListener('click', (e) => {
    // input / button / label / checkbox 등 클릭은 활성화에서 제외
    if (e.target.closest('input, textarea, button, label')) return;
    // 해당없음 체크된 행은 활성화 불가
    if (row.classList.contains('is-skipped')) return;
    setActiveRow(row);
  });
});

function setActiveRow(row) {
  document.querySelectorAll('.doc-table tbody tr.is-active').forEach((r) => {
    r.classList.remove('is-active');
  });
  // 서류 행과 발주서 칸은 붙여넣기 대상이 한 곳만 되도록 서로 선택 해제
  const oc = document.getElementById('order-card');
  if (oc) oc.classList.remove('is-active');
  activeOrder = false;
  if (row) {
    row.classList.add('is-active');
    activeDocId = row.dataset.docId;
  } else {
    activeDocId = null;
  }
}

// ── 클립보드 paste (Ctrl+V) → 활성 행에 파일 첨부 ────────────────
document.addEventListener('paste', async (e) => {
  // 텍스트 입력 중인 input/textarea 에서는 기본 paste 동작 유지
  if (e.target.matches('input, textarea')) return;

  const items = e.clipboardData ? e.clipboardData.items : null;
  if (!items) return;

  // 클립보드에서 파일만 추출
  const files = [];
  for (const item of items) {
    if (item.kind === 'file') {
      const f = item.getAsFile();
      if (f) files.push(f);
    }
  }
  if (files.length === 0) return;

  e.preventDefault();

  // 발주서 칸이 선택된 경우 → 발주서로 첨부 (버튼·드래그앤드롭과 같은 처리)
  if (activeOrder) {
    if (files.length > 1) alert('발주서는 1개만 첨부합니다. 첫 번째 파일을 사용합니다.');
    uploadOrderFile(files[0]);
    return;
  }

  if (!activeDocId) {
    alert('발주서 칸 또는 서류 행을 먼저 클릭한 뒤\nCtrl+V로 붙여넣으세요.');
    return;
  }

  const fd = new FormData();
  const pendingNames = [];
  for (const f of files) {
    // 이미지 캡처 등 기본 파일명(image.png) 은 타임스탬프 부여
    let name = f.name || '';
    if (!name || /^image\.(png|jpg|jpeg)$/i.test(name)) {
      const ts = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
      const ext = f.type === 'image/png' ? 'png'
                : (f.type === 'image/jpeg' || f.type === 'image/jpg') ? 'jpg'
                : (f.type === 'application/pdf') ? 'pdf'
                : 'bin';
      name = `clipboard-${ts}.${ext}`;
    }
    fd.append('files', f, name);
    pendingNames.push(name);
  }

  // 업로드 중 placeholder 칩 표시
  addPendingChips(activeDocId, pendingNames);
  markAutofillPending(activeDocId);

  try {
    const res = await fetch(`/upload/${activeDocId}`, { method: 'POST', body: fd });
    const data = await res.json();
    if (data.ok) {
      renderChips(activeDocId, data.files);
      applyAutofill(data.autofill);
      alertRejected(data.rejected);
    } else {
      alert('업로드 실패\n' + (data.error || '알 수 없는 오류'));
      removePendingChips(activeDocId);
    }
  } catch (err) {
    alert('업로드 오류\n' + err.message);
    removePendingChips(activeDocId);
  }
});

// ── pending 칩 헬퍼 ─────────────────────────────────────────────
function addPendingChips(docId, names) {
  const container = document.querySelector(`[data-chips-for="${docId}"]`);
  if (!container) return;
  for (const name of names) {
    const chip = document.createElement('span');
    chip.className = 'file-chip file-chip-pending';
    chip.innerHTML = `
      <span class="file-chip-spinner"></span>
      <span class="file-chip-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>
      <button type="button" class="file-chip-del file-chip-cancel"
              title="취소">×</button>
    `;
    container.appendChild(chip);
  }
  updateFileCount(docId);
}
function removePendingChips(docId) {
  const container = document.querySelector(`[data-chips-for="${docId}"]`);
  if (!container) return;
  container.querySelectorAll('.file-chip-pending').forEach(c => c.remove());
  updateFileCount(docId);
}

// pending 칩 × 클릭 → 그 칩만 제거 (서버 요청 보내봤자 응답 와도 무시되니 표시만 정리)
document.addEventListener('click', (e) => {
  const cancelBtn = e.target.closest('.file-chip-cancel');
  if (!cancelBtn) return;
  const chip = cancelBtn.closest('.file-chip');
  const container = chip ? chip.closest('.file-chips') : null;
  if (chip) chip.remove();
  if (container) {
    const did = container.dataset.chipsFor;
    if (did) updateFileCount(did);
  }
});

// ── 파일 개수 배지 ────────────────────────────────────────────────
function updateFileCount(docId) {
  const container = document.querySelector(`[data-chips-for="${docId}"]`);
  if (!container) return;
  const hintBox = container.closest('.hint-box');
  if (!hintBox) return;
  // 기존 배지 제거
  hintBox.querySelectorAll('.file-count-badge').forEach(b => b.remove());
  const count = container.querySelectorAll('.file-chip').length;
  if (count > 0) {
    const badge = document.createElement('span');
    badge.className = 'file-count-badge';
    badge.textContent = `${count}건`;
    hintBox.appendChild(badge);
  }
}

// 페이지 로드 시 모든 행 카운트 초기화
document.querySelectorAll('.file-chips').forEach((c) => {
  const did = c.dataset.chipsFor;
  if (did) updateFileCount(did);
});

// ── 칩 렌더링 ─────────────────────────────────────────────────────
function renderChips(docId, fileNames) {
  const container = document.querySelector(`[data-chips-for="${docId}"]`);
  if (!container) return;
  container.innerHTML = '';
  fileNames.forEach((name, idx) => {
    const chip = document.createElement('span');
    chip.className = 'file-chip';
    chip.dataset.idx = String(idx);
    chip.innerHTML = `
      <span class="file-chip-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>
      <button type="button" class="file-chip-del" data-doc-id="${docId}" data-idx="${idx}">×</button>
    `;
    container.appendChild(chip);
  });
  updateFileCount(docId);
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

// ── 발주서 업로드(버튼·드래그앤드롭) / 연결 해제 ─────────────────
// 업로드 성공 시 서버가 준공정보(project_info)를 자동입력하므로
// 화면은 새로고침해서 서버 상태를 그대로 그린다. 자동입력된 값은 자유롭게 수정 가능.

async function uploadOrderFile(f) {
  if (!f) return;
  if (!/\.pdf$/i.test(f.name || '')) {
    alert('발주서는 PDF 파일만 첨부할 수 있습니다.');
    return;
  }
  const chips = document.querySelector('#order-drop .file-chips');
  if (chips) chips.innerHTML = '<span class="file-chip file-chip-pending"><span class="file-chip-spinner"></span>'
    + '<span class="file-chip-name">' + escapeHtml(f.name) + ' — 읽는 중…</span></span>';
  const fd = new FormData();
  fd.append('file', f);
  try {
    const res = await fetch('/order-upload', { method: 'POST', body: fd });
    const data = await res.json();
    if (data.ok) {
      // 단가 적용 연도 안내(말풍선)는 새로고침 뒤 _header.html 에서 띄운다 → 탭 저장소로 넘김
      if (data.year_notice) {
        try { sessionStorage.setItem('yearNotice', JSON.stringify(data.year_notice)); }
        catch (e) { console.warn('[단가 연도 안내] 저장 실패 — 말풍선 생략:', e); }
      }
      window.location.reload(); return;
    }
    alert('발주서 읽기 실패\n' + (data.error || '알 수 없는 오류'));
  } catch (err) {
    alert('발주서 업로드 오류\n' + err.message);
  }
  window.location.reload();   // 실패 시 원래 상태로 다시 그림
}

const orderFile = document.getElementById('order-file');
if (orderFile) {
  orderFile.addEventListener('change', () => {
    const f = orderFile.files && orderFile.files[0];
    orderFile.value = '';
    uploadOrderFile(f);
  });
}

const orderCard = document.getElementById('order-card');
if (orderCard) {
  // 클릭 → 발주서 칸을 붙여넣기(Ctrl+V) 대상으로 선택 (서류 행 선택과 같은 방식)
  orderCard.addEventListener('click', (e) => {
    if (e.target.closest('input, textarea, button, label, a')) return;
    setActiveRow(null);
    orderCard.classList.add('is-active');
    activeOrder = true;
  });
  let dragDepth = 0;   // 자식 요소 위를 지날 때 깜빡임 방지
  orderCard.addEventListener('dragenter', (e) => {
    e.preventDefault(); dragDepth++; orderCard.classList.add('is-dragover');
  });
  orderCard.addEventListener('dragover', (e) => { e.preventDefault(); });
  orderCard.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) orderCard.classList.remove('is-dragover');
  });
  orderCard.addEventListener('drop', (e) => {
    e.preventDefault(); dragDepth = 0; orderCard.classList.remove('is-dragover');
    const files = e.dataTransfer ? e.dataTransfer.files : null;
    if (!files || files.length === 0) return;
    if (files.length > 1) alert('발주서는 1개만 첨부합니다. 첫 번째 파일을 사용합니다.');
    uploadOrderFile(files[0]);
  });
}

const orderRemove = document.getElementById('order-remove');
if (orderRemove) {
  orderRemove.addEventListener('click', async () => {
    if (!confirm('발주서 첨부를 해제할까요?\n(입력된 값은 그대로 남습니다)')) return;
    try {
      const res = await fetch('/order-remove', { method: 'POST' });
      const data = await res.json();
      if (data.ok) window.location.reload();
      else alert('해제 실패');
    } catch (err) {
      alert('해제 실패\n' + err.message);
    }
  });
}

// ── 빈 입력칸 강조 (입력 유도) ───────────────────────────────────
// 값이 비어 있으면 연노랑 배경, 값을 넣으면 원래 흰색으로 돌아간다.
function refreshEmptyState(el) {
  el.classList.toggle('is-empty', (el.value || '').trim() === '');
}
// 기존관 PLP · 영구신청수수료 체크칸: 한 번이라도 클릭하면 '정해짐' → 노란색 해제
['pi-plp', 'pi-permit-fee'].forEach((id) => {
  const cb = document.getElementById(id);
  if (!cb) return;
  cb.addEventListener('change', () => {
    const wrap = cb.closest('.project-info-checkbox-wrap');
    if (wrap) wrap.classList.remove('is-empty');
  });
});
document.querySelectorAll('.project-info-input').forEach((el) => {
  refreshEmptyState(el);
  el.addEventListener('input', () => {
    refreshEmptyState(el);
    // 직접 고치면 자동 입력 안내는 뗀다 (값은 이제 업체가 정한 값)
    const f = Object.keys(AUTOFILL_INPUT).find((k) => AUTOFILL_INPUT[k] === el.id);
    if (f) {
      el.dataset.autofilled = '';
      if (autofillState[f] && autofillState[f] !== 'pending') setAutofillChip(f, null);
    }
  });
  el.addEventListener('change', () => refreshEmptyState(el));
});

// ── 새 공사 (입력·첨부·검토 결과 초기화) ─────────────────────────
const newProjectBtn = document.getElementById('new-project-btn');
if (newProjectBtn) {
  newProjectBtn.addEventListener('click', async () => {
    if (!confirm('현재 입력값과 첨부 파일, 검토 결과가 모두 지워집니다.\n'
               + '(검토를 마친 공사는 \'공사 불러오기\'로 다시 열 수 있습니다)\n\n새 공사를 시작할까요?')) return;
    newProjectBtn.disabled = true;
    try {
      const res = await fetch('/project/new', { method: 'POST' });
      const data = await res.json();
      if (data.ok) { window.location.href = data.redirect; return; }
      alert('초기화 실패\n' + (data.error || '알 수 없는 오류'));
    } catch (err) {
      alert('초기화 오류\n' + err.message);
    }
    newProjectBtn.disabled = false;
  });
}
