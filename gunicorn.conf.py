"""gunicorn 서버 설정 — 서버(gunicorn)가 시작할 때 이 파일을 자동으로 읽는다.

Railway 시작 명령이 Procfile 과 달라도 여기 값이 적용되게 하려고 둔 파일
(명령줄에 같은 항목을 직접 적으면 명령줄 값이 우선).

· 동시 처리: 프로세스 1개 + 스레드 8개 (= 요청 8건을 동시에 처리)
  검토 1건은 대부분 Google AI 응답을 기다리는 시간이라 CPU 부담이 작다.
  프로세스를 1개로 두는 이유: 사용량 기록 잠금 등이 한 프로세스 안에서만 유효하기 때문.
"""
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = 1
worker_class = "gthread"
threads = 8
timeout = 120


def on_starting(server):
    server.log.info("gunicorn.conf.py 적용: worker_class=%s, workers=%s, threads=%s",
                    server.cfg.worker_class_str, server.cfg.workers, server.cfg.threads)
