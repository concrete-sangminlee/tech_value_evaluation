"""작업 워커: 대기 중인 분석 작업을 처리한다 (TVE_INLINE_JOBS=0 일 때).

python -m tve_core.worker

SIGTERM·SIGINT를 받으면 처리 중인 작업을 끝낸 뒤 멈춘다 (컨테이너 재시작 시 작업 유실 방지).
"""

from __future__ import annotations

import signal
import time
from types import FrameType

from .service import ProjectService, Settings


class _Stop:
    requested = False

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        self.requested = True


def main(poll_seconds: float = 2.0, *, once: bool = False) -> int:
    service = ProjectService(Settings.from_env())
    stop = _Stop()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print("워커 시작", flush=True)
    while not stop.requested:
        job_id = service.process_next()
        if job_id is not None:
            print(f"작업 {job_id} 처리", flush=True)
        if once:
            return 0
        if job_id is None:
            time.sleep(poll_seconds)
    print("워커 종료", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
