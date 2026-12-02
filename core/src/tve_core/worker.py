"""작업 워커: 대기 중인 분석 작업을 처리한다 (TVE_INLINE_JOBS=0 일 때).

python -m tve_core.worker
"""

from __future__ import annotations

import time

from .service import ProjectService, Settings


def main(poll_seconds: float = 2.0, *, once: bool = False) -> int:
    service = ProjectService(Settings.from_env())
    while True:
        job_id = service.process_next()
        if once:
            return 0
        if job_id is None:
            time.sleep(poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
