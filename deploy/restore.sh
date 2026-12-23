#!/usr/bin/env bash
# 복원: backup.sh 결과 폴더를 빈 설치에 되살린다. 같은 TVE_BLOB_KEY가 .env에 있어야 한다.
#   deploy/restore.sh <백업 폴더>
# 지금 설치의 DB와 원문 파일은 백업의 것으로 바뀐다. 이전 버전의 백업은 스키마를 올린 뒤 켠다.
set -euo pipefail
cd "$(dirname "$0")"
IN="${1:?백업 폴더를 지정하세요}"
COMPOSE=(docker compose -f docker-compose.yml --env-file .env)
in_app() { "${COMPOSE[@]}" run --rm -T --entrypoint sh app -c "$1"; }

# 1. 앱을 멈추기 전에 백업을 읽을 수 있는지 확인한다
(cd "$IN" && sha256sum -c SHA256SUMS)
if ! "${COMPOSE[@]}" exec -T db pg_restore --list < "$IN/db.dump" > /dev/null; then
  echo "오류: DB 덤프를 읽을 수 없습니다: $IN/db.dump. 아무것도 바꾸지 않았습니다" >&2
  exit 1
fi

STATE="기존 DB와 원문 파일은 그대로입니다. 원인을 고친 뒤 다시 복원하거나, 복원을 그만두려면 앱·워커를 켜세요"
failed() {
  local code=$?
  [ "$code" = 0 ] && return
  in_app 'rm -rf /data/blobs/.restore' < /dev/null > /dev/null 2>&1 || true
  echo "오류: 복원하지 못했습니다. $STATE" >&2
}
trap failed EXIT

"${COMPOSE[@]}" stop app worker

# 2. 원문 파일을 임시 위치에 먼저 푼다 (기존 파일은 DB를 되살린 뒤에 지운다)
in_app 'cd /data/blobs && rm -rf .restore && mkdir .restore && tar -C .restore -xf - && test -d .restore/blobs' \
  < "$IN/blobs.tar"

# 3. 스키마를 비우고 되살린다. 백업 뒤에 생긴 테이블이 남으면 스키마를 올릴 때 충돌한다.
#    덤프를 끝까지 읽었을 때만 commit을 보내므로, 중간에 실패하면 기존 DB가 그대로 남는다.
{
  echo "begin; drop schema public cascade; create schema public;"
  "${COMPOSE[@]}" exec -T db pg_restore --file=- < "$IN/db.dump"
  echo "commit;"
} | "${COMPOSE[@]}" exec -T db psql -U tve -d tve --quiet --set ON_ERROR_STOP=1 > /dev/null

# 4. 원문 파일을 바꾼다
STATE="DB는 백업으로 바뀌었지만 원문 파일은 다 바꾸지 못했습니다. 앱·워커를 켜지 말고 원인을 고친 뒤 다시 복원하세요"
in_app 'cd /data/blobs && find . -mindepth 1 -maxdepth 1 ! -name .restore -exec rm -rf {} + \
  && find .restore/blobs -mindepth 1 -maxdepth 1 -exec mv {} . \; && rm -rf .restore'

# 5. 앱을 켜기 전에 스키마를 설치된 버전에 맞춘다
STATE="DB와 원문 파일은 백업으로 바뀌었지만 스키마를 올리지 못했습니다. 앱·워커를 켜지 말고 백업을 만든 버전 이상의 이미지인지 확인한 뒤 다시 복원하세요"
"${COMPOSE[@]}" run --rm -T app tve-admin migrate

STATE="복원은 끝났지만 앱·워커를 켜거나 감사 로그를 검증하지 못했습니다. 로그와 런북 §6을 확인하세요"
"${COMPOSE[@]}" start app worker
"${COMPOSE[@]}" exec -T app tve-admin verify-audit
trap - EXIT
echo "복원 완료. 'tve-admin check'로 설정을 점검하세요"
