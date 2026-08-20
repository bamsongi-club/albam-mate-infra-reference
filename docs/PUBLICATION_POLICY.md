# 공개 정책

이 저장소는 비공개 운영 저장소의 정제 스냅샷입니다. 이 문서는 무엇을 공개하고, 무엇을 절대 넣지
않으며, 어떤 절차로 갱신하는지를 고정합니다. 기계 검사는
[`scripts/check-public-boundary.py`](../scripts/check-public-boundary.py)가 수행하고, 이 문서는 그 검사가
왜 그런 규칙을 갖는지를 설명합니다.

## 상태 주장 원칙

문서에 상태를 쓸 때는 사실 수준을 섞지 않습니다. 다음 축을 각각 따로 씁니다.

| 축 | 뜻 |
| --- | --- |
| `planned` | 승인된 계약·범위를 고정했다 |
| `implemented` | 코드가 있다 |
| `verified` | 자격증명 없이 도는 정적·계약 검증을 통과했다 |
| `deployed` | 실제 AWS 계정에 적용했다 |
| `measured` | 실제 실행에서 값을 얻었다 |
| `teardown` | 삭제와 잔존 0건을 재조회로 확인했다 |

`implemented`나 `verified`를 `deployed`·`measured`처럼 쓰지 않습니다. 실측하지 않은 값은 임계값이나
SLA로 표현하지 않습니다. 현재 사실 수준은 [EVIDENCE_STATUS.md](EVIDENCE_STATUS.md)에 모아 두었습니다.

## 절대 넣지 않는 것 (경로 규칙)

파일이 존재하는 것만으로 위반입니다. 검사기의 A 규칙과 `.gitignore`가 이중으로 막습니다.

- Terraform state·plan: `*.tfstate`, `*.tfstate.*`, `*.tfplan`
- 실제 설정: `*.tfvars`, `*.tfvars.json`, `backend.hcl`, `perf.env`, `.env*`
- 작업 디렉터리: `.terraform/`, `.run/`
- 키·인증서: `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.crt`, `*.cer`, `*.ppk`
- 실행 산출물: `*.log`, `evidence/`, `receipts/`, `artifacts/`
- 생성된 Ansible 인벤토리: `ansible/inventories/generated/*.ini|yml|yaml`

`*.example` 접미사가 붙은 템플릿은 이 규칙에서 제외합니다. 템플릿은 내용 규칙으로만 검사합니다.

## 절대 넣지 않는 것 (내용 규칙)

파일은 있어도 되지만 본문에 아래 패턴이 있으면 위반입니다. 검사기의 B 규칙이 담당합니다.

- AWS Access Key ID 형태의 문자열, PEM private key 블록, JWT 형태의 토큰 서명
- allowlist 밖의 12자리 AWS 계정 ID
- allowlist 밖 도메인의 이메일 주소
- 사용자 절대경로. Unix 홈 디렉터리 아래 경로와 Windows 드라이브 문자로 시작하는 사용자 경로를 뜻합니다
- 비공개 원본 저장소의 GitHub URL

정확한 패턴은 검사기의 `USER_ABSOLUTE_PATH`, `PRIVATE_REPO_URL` 등 규칙 상수를 보시면 됩니다. 이 문서에
패턴 문자열을 그대로 적지 않는 이유는, 적는 순간 이 문서 자신이 내용 규칙을 위반하기 때문입니다.

## allowlist

아래 값은 모두 예약된 문서용 값이거나 공개된 사실이며, 현재 추적 파일에 실재합니다. 하나라도 빠지면
검사가 현재의 깨끗한 스냅샷조차 실패합니다.

| 항목 | 근거 |
| --- | --- |
| `bootstrap/aws/.terraform.lock.hcl`, `stacks/aws/p1/.terraform.lock.hcl` | `.terraform/` 디렉터리가 아니라 lock 파일입니다. CI가 `-lockfile=readonly`로 쓰므로 반드시 유지합니다 |
| `stacks/aws/p1/backend.hcl.example` | `.example` 템플릿 |
| `stacks/aws/p1/terraform.tfvars.example`, `bootstrap/aws/terraform.tfvars.example` | `.example` 템플릿 |
| `perf.env.example` | `.example` 템플릿 |
| `123456789012`, `000000000000` | AWS 문서용 예시 계정 ID |
| `example.com`, `example.invalid`, `example.org`, `example.net` | RFC 2606 예약 도메인 |
| placeholder 계정 ARN 3건 | 위 예시 계정 ID만 사용합니다 |
| 본문의 `.run/...` 문자열 | 런타임 작업 디렉터리 참조이며 커밋된 파일이 아닙니다 |
| `scripts/collect-ops02-evidence.py`, `scripts/collect-ops03-evidence.py` | 수집기 코드이며 원시 evidence가 아닙니다 |
| `203.0.113.4` | RFC 5737 TEST-NET-3 |
| 실행 기록의 이미지 digest·evidence SHA-256 | 자격증명이 아니라 측정을 특정 이미지에 고정하는 무결성 값입니다. 원시 evidence 본문과 CloudWatch raw 응답은 공개하지 않습니다 |
| `load-tests/k6/jiho` | 공개 앱 저장소에 실재하는 경로입니다. [SOURCE_SNAPSHOT.md](../SOURCE_SNAPSHOT.md)를 참고해 주세요 |

`scripts/check-public-boundary.py`와 `scripts/test-public-boundary.py`는 규칙 자체를 본문에 담고 있어
내용 규칙에서 제외합니다. 두 파일도 경로 규칙과 Gitleaks 검사는 그대로 받습니다.

## 갱신 절차

1. 원격 `main`에서 새 `SOURCE_SHA`를 고정합니다.
2. `git archive SOURCE_SHA`로 추적 파일만 추출합니다. 작업 트리를 복사하지 않습니다.
3. 식별자 치환을 코드·fixture·assertion에 동시에 적용합니다.
4. 네 게이트를 로컬에서 통과시킵니다. [CONTRIBUTING.md](../CONTRIBUTING.md)의 명령을 그대로 씁니다.
5. 공개 저장소 PR에서 정제 diff, 상태표, 검증 결과를 사람이 검토합니다.
6. `SOURCE_SNAPSHOT.md`를 갱신하고 `vYYYY.MM.DD` 태그와 Release를 발행합니다. 이전 태그는 바꾸지
   않습니다.

비공개 저장소의 이력을 merge하거나 자동 미러링하지 않습니다.

## 이어서 읽기

- [스냅샷 출처](../SOURCE_SNAPSHOT.md): 이번 스냅샷이 실제로 바꾼 것
- [증거 상태](EVIDENCE_STATUS.md): 상태 축을 적용한 결과
- [기여 안내](../CONTRIBUTING.md): PR에서 돌려야 하는 검증 명령
- [저장소 홈](../README.md): 배포 절차와 검증 범위
