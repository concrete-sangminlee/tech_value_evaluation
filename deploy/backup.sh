#!/usr/bin/env bash
# 백업: DB 덤프 + 원문 파일(암호화 상태 그대로) + 감사 로그 검증·내보내기.
#   deploy/backup.sh [출력 폴더]   (기본 deploy/backups/<시각>)
# 마스터 키(TVE_BLOB_KEY)는 백업에 넣지 않는다. 키는 별도 보관소에 둔다 (docs/ops/runbook.md §4).
set -euo pipefail
umask 077  # 백업 파일은 소유자만 읽는다
cd "$(dirname "$0")"
COMPOSE=(docker compose -f docker-compose.yml --env-file .env)
OUT="${1:-backups/$(date +%Y%m%d-%H%M%S)}"
mkdir -p "$OUT"

"${COMPOSE[@]}" exec -T app tve-admin verify-audit | tee "$OUT/audit-verify.txt"
"${COMPOSE[@]}" exec -T db pg_dump -U tve -d tve --format=custom > "$OUT/db.dump"
"${COMPOSE[@]}" exec -T app tar -C /data -cf - blobs > "$OUT/blobs.tar"
"${COMPOSE[@]}" exec -T app sh -c 'tve-admin export-audit /tmp/audit.jsonl >/dev/null && cat /tmp/audit.jsonl' > "$OUT/audit.jsonl"
(cd "$OUT" && sha256sum db.dump blobs.tar audit.jsonl > SHA256SUMS)
echo "백업 완료: $OUT"
