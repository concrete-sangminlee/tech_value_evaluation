#!/usr/bin/env bash
# 폐쇄망 설치 번들: 이미지·(선택) 파이썬 휠·배포 파일을 한 폴더에 모으고 체크섬과 서명을 붙인다.
#
#   deploy/offline-bundle.sh keygen <키 폴더>
#       서명 키 쌍 (Ed25519). bundle-signing.pem은 만드는 쪽만 보관하고,
#       bundle-signing.pub.pem은 설치 기관에 번들과 다른 경로(문서·별도 매체)로 전달한다.
#   deploy/offline-bundle.sh build <출력 폴더> --key <개인키.pem> [--version V] [--wheels] [--no-images]
#       인터넷이 되는 곳에서 실행. 이미지(tve-workbench, postgres)는 미리 빌드해 둔다.
#   deploy/offline-bundle.sh verify <번들 폴더> --pub <공개키.pem>
#       반입한 쪽에서 실행. 서명 → 파일별 해시 → 목록에 없는 파일 순서로 확인한다.
#
# 번들에는 비밀값(.env, LLM 설정, 키)을 넣지 않는다. 저장소에 추적되는 배포 파일만 복사한다.
set -euo pipefail
umask 022
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${TVE_IMAGE:-tve-workbench:latest}"
DB_IMAGE="postgres:16-alpine"
SUMS="SHA256SUMS"

die() { echo "오류: $*" >&2; exit 1; }

keygen() {
  local dir="${1:?키 폴더}"
  mkdir -p "$dir"
  [ -e "$dir/bundle-signing.pem" ] && die "이미 키가 있습니다: $dir/bundle-signing.pem"
  (umask 077 && openssl genpkey -algorithm ed25519 -out "$dir/bundle-signing.pem")
  openssl pkey -in "$dir/bundle-signing.pem" -pubout -out "$dir/bundle-signing.pub.pem"
  echo "개인키: $dir/bundle-signing.pem (만드는 쪽만 보관)"
  echo "공개키: $dir/bundle-signing.pub.pem (설치 기관에 별도 경로로 전달)"
  echo "공개키 지문: $(openssl pkey -pubin -in "$dir/bundle-signing.pub.pem" -outform DER | sha256sum | cut -c1-16)"
}

write_sums() {
  # 상대 경로, 정렬, 체크섬·서명 파일 제외 (sha256sum -c 호환)
  (cd "$1" && find . -type f ! -name "$SUMS" ! -name "$SUMS.sig" -printf '%P\n' | LC_ALL=C sort \
    | while IFS= read -r f; do sha256sum -- "$f"; done > "$SUMS")
}

build() {
  local out="" key="" version="" wheels=0 images=1
  out="${1:?출력 폴더}"; shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --key) key="$2"; shift 2 ;;
      --version) version="$2"; shift 2 ;;
      --wheels) wheels=1; shift ;;
      --no-images) images=0; shift ;;
      *) die "알 수 없는 옵션: $1" ;;
    esac
  done
  [ -n "$key" ] || die "--key <개인키.pem>이 필요합니다"
  [ -e "$out" ] && [ -n "$(ls -A "$out" 2>/dev/null)" ] && die "출력 폴더가 비어 있지 않습니다: $out"
  version="${version:-$(git -C "$ROOT" describe --tags --always 2>/dev/null || echo unknown)}"
  mkdir -p "$out/deploy/config" "$out/docs"

  # 1. 배포 파일 (저장소에 추적되는 것만, 비밀값 제외)
  for f in docker-compose.yml .env.example backup.sh restore.sh offline-bundle.sh config/README.txt; do
    cp -p "$ROOT/deploy/$f" "$out/deploy/$f"
  done
  for f in deployment.md runbook.md; do
    [ -f "$ROOT/docs/ops/$f" ] && cp "$ROOT/docs/ops/$f" "$out/docs/$f"
  done

  # 2. 컨테이너 이미지
  if [ "$images" = 1 ]; then
    mkdir -p "$out/images"
    docker image inspect "$IMAGE" >/dev/null || die "이미지가 없습니다: $IMAGE (docker compose build 먼저)"
    docker pull -q "$DB_IMAGE" >/dev/null || true
    docker save "$IMAGE" "$DB_IMAGE" | gzip > "$out/images/tve-images.tar.gz"
  fi

  # 3. 파이썬 휠 (컨테이너 없이 tve-admin을 쓸 때만)
  if [ "$wheels" = 1 ]; then
    mkdir -p "$out/wheels"
    python3 -m pip wheel --quiet --wheel-dir "$out/wheels" "$ROOT/engine" "$ROOT/core[postgres]"
  fi

  cat > "$out/VERSION" <<EOF
version: $version
created: $(date -u +%Y-%m-%dT%H:%M:%SZ)
image: $IMAGE
db_image: $DB_IMAGE
EOF
  write_sums "$out"
  openssl pkeyutl -sign -inkey "$key" -rawin -in "$out/$SUMS" -out "$out/$SUMS.sig"
  echo "번들: $out ($(wc -l < "$out/$SUMS")개 파일, 버전 $version)"
}

verify() {
  local dir="${1:?번들 폴더}" pub=""
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --pub) pub="$2"; shift 2 ;;
      *) die "알 수 없는 옵션: $1" ;;
    esac
  done
  [ -n "$pub" ] || die "--pub <공개키.pem>이 필요합니다 (번들 안의 키는 쓰지 않습니다)"
  [ -f "$dir/$SUMS" ] && [ -f "$dir/$SUMS.sig" ] || die "$SUMS 또는 $SUMS.sig가 없습니다"
  openssl pkeyutl -verify -pubin -inkey "$pub" -rawin -in "$dir/$SUMS" -sigfile "$dir/$SUMS.sig" \
    >/dev/null 2>&1 || die "서명이 맞지 않습니다 (신뢰하지 않는 발행자이거나 체크섬 목록이 바뀜)"
  # 목록의 경로가 번들 밖을 가리키지 않는지
  if cut -c67- "$dir/$SUMS" | grep -qE '(^/|(^|/)\.\.(/|$))'; then
    die "체크섬 목록에 허용되지 않는 경로가 있습니다"
  fi
  (cd "$dir" && sha256sum --quiet --strict -c "$SUMS") || die "해시가 맞지 않는 파일이 있습니다"
  local extra
  extra="$(cd "$dir" && comm -13 <(cut -c67- "$SUMS" | LC_ALL=C sort) \
    <(find . -type f ! -name "$SUMS" ! -name "$SUMS.sig" -printf '%P\n' | LC_ALL=C sort))"
  [ -z "$extra" ] || die "목록에 없는 파일이 있습니다: $extra"
  echo "확인 완료: 서명·해시 일치 ($(wc -l < "$dir/$SUMS")개 파일)"
  sed -n 's/^version: /버전: /p' "$dir/VERSION" 2>/dev/null || true
}

cmd="${1:-}"
shift || true
case "$cmd" in
  keygen) keygen "$@" ;;
  build) build "$@" ;;
  verify) verify "$@" ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
