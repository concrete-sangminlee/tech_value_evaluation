"""작업 워커: 대기 중인 분석 작업을 처리한다 (TVE_INLINE_JOBS=0 일 때).

python -m tve_core.worker

SIGTERM·SIGINT를 받으면 처리 중인 작업을 끝낸 뒤 멈춘다 (컨테이너 재시작 시 작업 유실 방지).
"""

from __future__ import annotations

import logging
import signal
import time
from types import FrameType

from .logs import setup_logging
from .service import ProjectService, Settings

log = logging.getLogger("tve.worker")


class _Stop:
    requested = False

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        self.requested = True


def main(poll_seconds: float = 2.0, *, once: bool = False) -> int:
    setup_logging()
    service = ProjectService(Settings.from_env())
    stop = _Stop()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("worker started")
    last_recovery = 0.0
    while not stop.requested:
        if time.monotonic() - last_recovery > service.settings.job_stale_seconds / 2:
            recovered = service.recover_stale_jobs()
            if recovered["requeued"] or recovered["failed"]:
                log.warning("stale jobs recovered", extra=recovered)
            last_recovery = time.monotonic()
        job_id = service.process_next()
        if once:
            return 0
        if job_id is None:
            time.sleep(poll_seconds)
    log.info("worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
