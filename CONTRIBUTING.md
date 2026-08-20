# 기여 안내

이 저장소는 비공개 운영 저장소의 정제 스냅샷입니다. 운영 정본은 여기가 아니므로, 팀 운영에 필요한
변경은 이 저장소에 넣지 않습니다. 여기에서 받는 변경은 다음 세 가지입니다.

- 공개본만 보고 배포하다 막히는 지점의 문서·예시 수정
- 자격증명 없이 재현되는 검증(정적 검사, 계약 테스트, 공개 경계 검사)의 보강
- 공개 경계 위반이나 잘못된 상태 주장의 정정

## PR 조건

**자격증명 없이 네 게이트를 모두 통과해야 합니다.** AWS 계정이나 실제 배포 결과를 첨부하실 필요는
없고, 첨부해서도 안 됩니다.

```bash
bash -n run.sh
bash -n run-auth-notification.sh
for f in scripts/test-*.py scripts/test_*.py; do python3 "$f"; done
```

```bash
terraform fmt -check -recursive
terraform -chdir=bootstrap/aws init -backend=false -input=false -lockfile=readonly
terraform -chdir=bootstrap/aws validate
terraform -chdir=bootstrap/aws test
terraform -chdir=stacks/aws/p1 init -backend=false -input=false -lockfile=readonly
terraform -chdir=stacks/aws/p1 validate
terraform -chdir=stacks/aws/p1 test
```

```bash
python3 scripts/check-public-boundary.py
python3 scripts/check-markdown-links.py
```

Gitleaks는 CI에서 전체 이력을 검사합니다. 로컬에서 미리 보시려면 `gitleaks detect --no-banner`를
쓰시면 됩니다.

## 코드와 fixture를 함께 바꿔 주세요

식별자나 계약 문자열을 바꿀 때는 코드·fixture·assertion을 한 커밋에서 같이 바꿔야 합니다. 절반만
바꾸면 Python 테스트와 `terraform test`가 즉시 깨집니다.

## 상태를 사실 수준대로 써 주세요

`implemented`와 `deployed`, `verified`와 `measured`를 섞지 않습니다. 실측하지 않은 값을 임계값이나
SLA로 쓰지 않습니다. 규칙은 [docs/PUBLICATION_POLICY.md](docs/PUBLICATION_POLICY.md)의 상태 주장
원칙을 따릅니다.

## 넣지 않는 것

state, plan, 실제 `tfvars`, `backend.hcl`, `perf.env`, `.run/` 산출물, 키·인증서, 실제 AWS 계정 ID,
실제 이메일, 사용자 절대경로, 비공개 저장소 URL입니다. 전체 목록과 allowlist는
[docs/PUBLICATION_POLICY.md](docs/PUBLICATION_POLICY.md)에 있습니다.

## 언어

설명 문서와 커밋 메시지는 한국어를 기본으로 합니다. 외부 독자를 대상으로 하는 설명 문서는 존댓말로
쓰고, 규칙을 정의하는 계약 문서(`docs/OPS0*_OBSERVABILITY.md`,
`docs/PERFORMANCE_AB_RUNBOOK.md`)는 원본의 서술체를 유지합니다. 코드 식별자와 기술 용어는 영어를
그대로 씁니다.

## 이어서 읽기

- [공개 정책](docs/PUBLICATION_POLICY.md): 무엇을 넣지 않는지와 allowlist
- [스냅샷 출처](SOURCE_SNAPSHOT.md): 갱신이 어떤 절차로 이뤄지는지
- [보안 제보](SECURITY.md): 공개 경계 위반을 발견했을 때
- [저장소 홈](README.md): 배포 절차와 검증 범위
