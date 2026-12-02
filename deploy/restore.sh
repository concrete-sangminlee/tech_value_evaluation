#!/usr/bin/env bash
# 복원: backup.sh 결과 폴더를 빈 설치에 되살린다. 같은 TVE_BLOB_KEY가 .env에 있어야 한다.
#   deploy/restore.sh <백업 폴더>
set -euo pipefail
cd "$(dirname "$0")"
IN="${1:?백업 폴더를 지정하세요}"
COMPOSE=(docker compose -f docker-compose.yml --env-file .env)
(cd "$IN" && sha256sum -c SHA256SUMS)

"${COMPOSE[@]}" stop app worker
"${COMPOSE[@]}" exec -T db pg_restore -U tve -d tve --clean --if-exists < "$IN/db.dump"
"${COMPOSE[@]}" run --rm -T --entrypoint sh app -c 'rm -rf /data/blobs/* && tar -C /data -xf -' < "$IN/blobs.tar"
"${COMPOSE[@]}" start app worker
"${COMPOSE[@]}" exec -T app tve-admin verify-audit
echo "복원 완료. 'tve-admin check'로 설정을 점검하세요"
