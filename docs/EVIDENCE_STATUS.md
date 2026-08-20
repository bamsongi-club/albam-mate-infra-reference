# 증거 상태

이 문서는 "코드가 있다"와 "AWS에서 실제로 돌려 봤다"를 섞지 않으려고 만들었습니다. 축의 정의는
[PUBLICATION_POLICY.md](PUBLICATION_POLICY.md)의 상태 주장 원칙을 따릅니다.

| 항목 | planned | implemented | verified | deployed | measured | teardown |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| P1 전체 수용 실행 | O | O | O | 부분 | - | - |
| OPS-02 지연·포화 관측 | O | O | O | O | O | O |
| OPS-03 실패·이상 관측 | O | O | O | - | - | - |
| OPS-04 AI 사용량·비용 관측 | O | O | O | 차단됨 | - | - |
| 인증·알림 A/B | O | O | O | - | - | - |
| 계획 종료·재기동 운영 CLI | O | O | O | - | - | - |
| 공개본 배포 완주 | O | - | - | - | - | - |

`O`는 해당 사실 수준에 도달했다는 뜻이고 `-`는 아직 아니라는 뜻입니다. 빈칸은 만들지 않습니다.

## P1 전체 수용 실행

Terraform·Ansible 정적 검증과 기존 P1 호스트 준비 이력은 있습니다. OPS-02 실측 회차에서 임시 스택
하나에 대한 `apply → deploy → measure → destroy`는 실제로 완주했습니다. 그러나 **한 번의 실행으로
`apply → test → destroy → reapply`를 이어서 통과시킨 전체 수용 실행은 아직 완료하지 않았습니다.**

애플리케이션 저장소의 ADR-0051은 2026-08-06에 `승인됨`·`미검증`입니다. 이 저장소의 코드는 승인된
방향의 1차 구현이며 배포·복구·부하 검증 완료를 뜻하지 않습니다.

## OPS-02 지연·포화 관측

여섯 축이 모두 채워진 유일한 항목입니다. 실행 결과 요약은 [OPS02_CASE_STUDY.md](OPS02_CASE_STUDY.md)에,
수집·조회 계약은 [OPS02_OBSERVABILITY.md](OPS02_OBSERVABILITY.md)에 있습니다.

한 가지 제한을 함께 읽어 주셔야 합니다. 측정 후에 발견한 root disk alarm의 dimension 오류는 같은
변경에서 계약을 고쳤지만, **그 수정본이 같은 임시 스택에 재배포·재측정되지는 않았습니다.**

## OPS-03 실패·이상 관측

host sanitizer, 14일 log group, metric filter, dashboard, alarm, 안전 주입과 collector가 구현돼 있고
로컬 Python·Bash·Terraform 정적·계약 검증을 통과합니다. AWS에는 아직 적용하지 않았고, 실제
`OK → ALARM → OK`, SNS 수신, teardown도 실행하지 않았습니다. 자세한 내용은
[OPS03_OBSERVABILITY.md](OPS03_OBSERVABILITY.md)에 있습니다.

## OPS-04 AI 사용량·추정 비용 관측

비용 인벤토리와 Terraform 배포 차단 gate가 구현돼 있고 정적·계약 검증을 통과합니다. 현재 판정은
`BLOCKED_REAPPROVAL`이라 `ops04_enabled=true`로 배포할 수 없습니다. 가격 적격성 신호가 없으므로 비용은
숫자가 아니라 `NO_OBSERVATION`입니다. 자세한 내용은 [OPS04_OBSERVABILITY.md](OPS04_OBSERVABILITY.md)에
있습니다.

## 인증·알림 A/B

[PERFORMANCE_AB_RUNBOOK.md](PERFORMANCE_AB_RUNBOOK.md)는 **실행 계약**입니다. 어떤 순서로 무엇을 고정하고
무엇을 비교하며 어떤 조건에서 `INVALID`로 중단하는지를 정의합니다. 완료된 측정 결과가 아니며, 이
저장소에는 그 캠페인의 판정값이 들어 있지 않습니다.

## 계획 종료·재기동 운영 CLI

`scripts/ops_state.py`의 상태 전이, 잠금, receipt append와 `verify-alert-cycle`은 구현과 자동 테스트가
있습니다. AWS 배포, 실제 상태 전이, SNS 이메일 수신 실측 증거는 없습니다. `verify-alert-cycle`의 자동
검증도 SNS 발행 경로까지만 증명하며 실제 이메일 수신을 증명하지는 않습니다.

## 공개본 배포 완주

이 공개 스냅샷과 공개 앱 저장소를 나란히 clone해서 낯선 AWS 계정에
`bootstrap → rebase → deploy → loadtest → destroy`를 완주한 검증은 **아직 수행하지 않았습니다.**
배포 경로가 성립하는 근거는 코드에 있습니다.

- 컨테이너 이미지는 배포자 자기 계정의 ECR에서 나옵니다. `bootstrap/aws`가 `aws_ecr_repository`를
  만들고 `run.sh rebase`가 공개 앱 저장소의 `origin/develop`을 ARM64 이미지로 빌드해 SHA 태그로
  게시합니다.
- 비밀값은 저장소에 없습니다. `run.sh secrets`가 SSM SecureString에 넣고 배포 시점에 복호화해 읽습니다.
- 앱 저장소는 공개이며 `deploy`는 release SHA 시점의 Compose 파일 네 개만 읽습니다. 사설 registry
  의존이 없습니다.

근거가 코드에 있다는 것과 실제로 완주했다는 것은 다릅니다. 완주 검증을 수행하면 그 날짜를
[../SOURCE_SNAPSHOT.md](../SOURCE_SNAPSHOT.md)와 이 표에 함께 기록하겠습니다. 그 전까지 이 저장소의
배포 경로는 **미검증**입니다.

## 이어서 읽기

- [OPS-02 사례](OPS02_CASE_STUDY.md): 유일하게 실측까지 간 항목의 회차 기록
- [공개 정책](PUBLICATION_POLICY.md): 상태 축의 정의와 표기 규칙
- [설계 판단과 한계](DESIGN_DECISIONS.md): 측정하지 못한 영역의 배경
- [저장소 홈](../README.md): 배포 절차와 검증 범위
