"""서비스 바탕: 설정·DB·원문 저장소·감사 로그·LLM 게이트웨이·백신 연결."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..llm.gateway import Gateway, GatewayConfig, audited_tokens
from ..scanning import ClamdScanner, Scanner
from ..storage import BlobStore, Database, DbAuditLog
from ._common import Settings


class ServiceBase:
    def __init__(
        self,
        settings: Settings,
        *,
        gateway: Gateway | None = None,
        transport: Any | None = None,
    ) -> None:
        self.settings = settings
        if settings.database_url.startswith("sqlite:///"):
            Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(
                parents=True, exist_ok=True
            )
        self.db = Database(settings.database_url)
        self.blobs = BlobStore(settings.blob_dir, settings.master_key())
        self.audit = DbAuditLog(self.db)
        if gateway is None and settings.llm_config:
            gateway = Gateway(GatewayConfig.load(settings.llm_config), audit=self.audit)
        if gateway is not None:
            gateway.audit = self.audit  # LLM 호출도 같은 감사 체인에 남긴다
            # 토큰 한도는 재시작·프로세스와 관계없이 저장된 사용량으로 센다
            gateway.budgets.used_tokens = audited_tokens(self.audit.query)
        self.gateway = gateway
        self.transport = transport
        self.scanner: Scanner | None = (
            ClamdScanner.from_url(settings.av_url) if settings.av_url else None
        )
