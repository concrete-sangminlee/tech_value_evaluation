# 설치 안내 (단일 기관 설치형)

> 대상: 고객사 IT·보안 담당자, 설치 지원 담당(우리)
> 관련: [보안 아키텍처](../architecture/security.md) §3 프로파일, [운영 런북](runbook.md), [ADR-0002](../decisions/0002-single-tenant-deployment-profiles.md)

워크벤치는 기관 하나에 인스턴스 하나를 설치한다. 구성은 컨테이너 3개다.

| 컨테이너 | 역할 | 외부 노출 |
|---|---|---|
| `app` | 웹 화면·JSON API (uvicorn) | 사내 리버스 프록시 뒤 `127.0.0.1:8000` |
| `worker` | 분석 작업 처리 (에이전트·LLM 호출) | 없음 |
| `db` | PostgreSQL 16 | 없음 |

원문 파일은 `blobs` 볼륨에 프로젝트별 데이터 키로 암호화해 저장한다 (AES-256-GCM, 봉투 암호화). 마스터 키 `TVE_BLOB_KEY`는 환경 변수로만 주입하고 백업에 넣지 않는다.

---

## 1. 준비물

| 항목 | 최소 | 권장 |
|---|---|---|
| 서버 | 2 vCPU, 4GB RAM, 50GB 디스크 | 4 vCPU, 8GB RAM, 200GB (문서량에 비례) |
| OS | Docker Engine 24 이상과 Compose v2가 도는 리눅스 | |
| TLS | 사내 리버스 프록시(nginx 등)와 인증서 | |
| 외부 송신 | 프로파일별 (§3) | |
| LLM | 프로파일별 (§3). 없어도 수작업 입력·산정·보고서 작성은 된다 | |

---

## 2. 설치 순서

```bash
git clone <배포 저장소> tve && cd tve
docker build -f deploy/Dockerfile -t tve-workbench:latest .
```

사내 TLS 검사 프록시 뒤라 패키지 내려받기가 실패하면 CA 묶음을 빌드 비밀로 넘긴다 (이미지에 남지 않는다).

```bash
docker build --secret id=ca_bundle,src=/etc/ssl/certs/corp-ca.crt -f deploy/Dockerfile -t tve-workbench:latest .
```

HWP(구형 한글) 변환이 필요하면 `--build-arg WITH_LIBREOFFICE=1`을 더한다. 이미지가 약 600MB 커진다.

설정 파일을 만든다.

```bash
cp deploy/.env.example deploy/.env
docker run --rm tve-workbench tve-admin gen-key >> deploy/.env
```

`deploy/.env`에서 `POSTGRES_PASSWORD`, `TVE_PROFILE`, LLM 항목을 채운다. 위에서 덧붙인 키 두 줄과 빈 값으로 남은 같은 이름의 줄 중 빈 줄을 지운다.

```bash
docker compose -f deploy/docker-compose.yml --env-file deploy/.env up -d
docker compose -f deploy/docker-compose.yml --env-file deploy/.env exec app tve-admin create-admin admin "관리자"
docker compose -f deploy/docker-compose.yml --env-file deploy/.env exec app tve-admin check
```

`tve-admin check`가 "운영 설정 점검: 통과"를 출력해야 한다. 경고가 남으면 설치를 끝내지 않는다.

### 2.1 리버스 프록시 (예: nginx)

세션 쿠키는 HTTPS 전용이다 (`TVE_SECURE_COOKIES=1`). 반드시 TLS 뒤에 둔다.

```nginx
server {
    listen 443 ssl;
    server_name tve.example.internal;
    ssl_certificate     /etc/nginx/tls/tve.crt;
    ssl_certificate_key /etc/nginx/tls/tve.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 100m;          # 업로드 상한과 맞춘다

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 300s;        # 가치 산정·보고서 생성
    }
}
```

프록시가 다른 호스트에 있으면 `.env`의 `TVE_BIND`를 내부 주소로, `FORWARDED_ALLOW_IPS`를 프록시 주소로 바꾼다.

---

## 3. 프로파일별 설정

| 항목 | S: 전용 클라우드 | P: 고객 클라우드 | A: 폐쇄망 |
|---|---|---|---|
| `TVE_PROFILE` | `S` | `P` | `A` (외부 연동 프록시가 모든 송신을 막는다) |
| LLM 설정 | `core/config/llm.profile-s.example.yaml` | `llm.profile-p.example.yaml` (Bedrock 서울, 교차 리전 추론 끔) | `llm.profile-a.example.yaml` (사내 추론 서버) |
| 송신 허용 | LLM API + 공공 데이터 호스트 | 고객 정책 (VPC 엔드포인트 권장) | 없음 (사내 추론 서버만) |
| 공공 데이터 키 | `.env`의 `TVE_DART_API_KEY`, `TVE_KIPRIS_ACCESS_KEY`, `TVE_KOSIS_API_KEY`, `TVE_ECOS_API_KEY` | 같음 | 쓰지 않음 |

LLM 설정 파일은 `deploy/config/llm.yaml`에 두면 컨테이너의 `/config/llm.yaml`로 읽기 전용으로 붙는다. 모델 식별자와 키는 설정 파일 안에서 `env:` 참조로만 쓰고 값은 `.env`에 적는다. 예시 파일이 읽는 변수는 다음과 같다.

| 예시 파일 | `.env`에 채울 변수 |
|---|---|
| `llm.profile-s.example.yaml` | `ANTHROPIC_API_KEY`, `TVE_MODEL_LIGHT`, `TVE_MODEL_STANDARD`, `TVE_MODEL_HEAVY` |
| `llm.profile-p.example.yaml` | `TVE_BEDROCK_MODEL_LIGHT`, `TVE_BEDROCK_MODEL_STANDARD`, `TVE_BEDROCK_MODEL_HEAVY`, 사내 모델로 넘기려면 `TVE_LOCAL_BASE_URL`, `TVE_LOCAL_MODEL` |
| `llm.profile-a.example.yaml` | `TVE_LOCAL_MODEL` (서버 주소는 파일의 `base_url`에 적는다) |

컨테이너에는 `docker-compose.yml`의 `environment` 목록에 있는 변수만 들어간다. 설정할 수 있는 변수는 모두 `.env.example`에 있고, 비워 두면 기본값을 쓴다 (`TVE_MFA_REQUIRED_ROLES`만 비우면 필수 역할이 없다). 설정 파일에서 다른 변수 이름을 쓰면 `environment` 목록에도 더한다. `.env`를 바꾼 뒤에는 `docker compose ... up -d`로 컨테이너를 다시 만든다. `restart`로는 새 값이 들어가지 않는다.

폐쇄망(A)은 인터넷이 없으므로 이미지를 밖에서 만들어 **서명된 설치 번들**로 옮긴다 (`deploy/offline-bundle.sh`).

1. (처음 한 번, 만드는 쪽) 서명 키를 만든다. 공개키는 번들과 **다른 경로**(공문·별도 매체)로 기관에 전달하고, 기관은 공개키 지문을 전화 등으로 대조한다.

```bash
deploy/offline-bundle.sh keygen ~/tve-keys
```

2. (인터넷이 되는 곳) 이미지를 빌드하고 번들을 만든다. 번들에는 이미지, 배포 파일(`docker-compose.yml`, `.env.example`, 백업·복구 스크립트), 운영 문서, `VERSION`, `SHA256SUMS`, `SHA256SUMS.sig`가 들어간다. `.env`, LLM 설정, 키 같은 비밀값은 넣지 않는다. `--wheels`를 주면 컨테이너 없이 `tve-admin`을 쓸 때 필요한 파이썬 휠도 함께 넣는다.

```bash
docker compose -f deploy/docker-compose.yml build
deploy/offline-bundle.sh build /media/usb/tve-1.0 --key ~/tve-keys/bundle-signing.pem --version 1.0
```

3. (반입한 쪽) 서명, 파일별 해시, 목록에 없는 파일이 끼어 있는지를 확인한 뒤 이미지를 올린다. 공개키는 번들 안에 있는 것을 쓰지 않는다.

```bash
deploy/offline-bundle.sh verify /media/usb/tve-1.0 --pub /etc/tve/bundle-signing.pub.pem
```

```bash
docker load < /media/usb/tve-1.0/images/tve-images.tar.gz
```

기준 데이터 팩(`tve-admin refpack`)은 별도의 서명 팩으로 같은 방식으로 반입한다.

---

## 4. 컨테이너 보안 설정 (기본값)

- 비루트 사용자(uid 10001)로 실행, 루트 파일시스템 읽기 전용, 모든 커널 권한(capability) 제거, `no-new-privileges`
- 원문 파일은 소유자만 읽기(0600), 폴더 0700
- 앱 포트는 기본적으로 `127.0.0.1`에만 연다. DB 포트는 열지 않는다
- 응답 헤더: CSP(`default-src 'self'`, 프레임 금지), `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, HSTS, 페이지 캐시 금지
- 로그인 5회 연속 실패 시 15분 잠금, 세션 8시간, CSRF 토큰, SameSite=Strict

---

## 5. 업그레이드

1. 백업한다 ([runbook.md](runbook.md) §3).
2. 새 이미지를 빌드하거나 반입한다.
3. `docker compose ... up -d`로 교체한다. 워커는 SIGTERM을 받으면 처리 중인 작업을 끝내고 멈춘다.
4. `tve-admin check`와 `tve-admin verify-audit`를 돌린다.

DB 스키마는 Alembic 마이그레이션으로 관리한다. 앱·워커가 시작할 때 최신 버전으로 자동으로 올린다. 여러 컨테이너가 동시에 시작해도 PostgreSQL 잠금으로 한 번만 실행된다. 수동 실행은 `tve-admin migrate`다. 업그레이드 전에는 반드시 백업한다 (되돌리기는 백업 복원으로 한다).

---

## 6. 설치 확인 체크리스트

- [ ] `https://<주소>/healthz` 가 `{"status":"ok", ...}`를 돌려준다
- [ ] `tve-admin check` 통과
- [ ] 관리자 로그인 → 사용자 4종(평가자·검토자·승인자·감사자) 생성
- [ ] 시험 프로젝트에 문서 업로드 → `blobs` 볼륨 파일이 암호문인지 확인 (`grep`으로 회사명이 안 나와야 함)
- [ ] 프로파일 A: 컨테이너 안에서 외부 주소 접속이 실패하는지 확인
- [ ] 백업 → 시험 서버 복원 리허설 ([runbook.md](runbook.md) §3)
- [ ] 시험 프로젝트 삭제 (관리자 화면)
