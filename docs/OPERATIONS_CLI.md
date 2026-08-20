# 계획 종료·재기동 운영 CLI

`scripts/ops_state.py`는 AWS 인증 운영자만 실행하는 상태 전이 CLI입니다. 애플리케이션과 EC2 role은
별도 SSM 상태를 쓰지 않으며, GitHub Actions에서도 이 CLI를 실행하지 않습니다. 현재 이 저장소에는
구현과 자동 테스트만 있고 AWS 배포·상태 전이·SNS 수신 실측 증거는 없습니다.
([EVIDENCE_STATUS.md](EVIDENCE_STATUS.md))

## 사전 준비

`bootstrap/aws`에서 Terraform state bucket, 별도의 `operations_receipt_bucket_name`,
`operations_lock_table_name`을 설정해 apply합니다.

- receipt bucket은 public access를 차단하고 versioning과 Object Lock `COMPLIANCE` 90일을 사용합니다.
- lock table은 P1 destroy 중에도 lease가 유지되도록 bootstrap에 남습니다.
- bootstrap output의 두 이름을 P1 스택의 같은 변수에 넣습니다.
- 실제 SNS 이메일은 Git에 없는 `terraform.tfvars`의 `operations_alert_email`에서만 설정합니다.
- P1 apply가 출력하는 `operations_operator_policy_arn`은 승인된 사람용 AWS role에만 연결합니다.

## 명령

변경 명령은 대상 스택 오입력을 막기 위해 정확한 `--confirm-stack-id`를 요구합니다.

```bash
./run.sh ops status
./run.sh ops initialize-active --confirm-stack-id reference-demo
./run.sh ops plan-stop --planned-until 2026-08-21T03:00:00Z --confirm-stack-id reference-demo
./run.sh ops extend --planned-until 2026-08-22T03:00:00Z --confirm-stack-id reference-demo
./run.sh ops restart --confirm-stack-id reference-demo
./run.sh ops recover --confirm-stack-id reference-demo
./run.sh ops verify-alert-cycle --alarm-name albam-mate-reference-demo-app-a-status --confirm-stack-id reference-demo
```

## 전이 규칙

`initialize-active`와 계획 종료 전 검증, `restart`·`recover`는 동일 release의 컨테이너 health, 최근
CloudWatch metric과 release log 도착을 확인합니다. `operations_log_group_names`가 비어 있거나 실제 로그
수집이 도착하지 않으면 `ACTIVE` 전환 전에 실패합니다.

계획 종료는 SSM state·초과 Scheduler·alarm action을 기록하고 재조회한 뒤 App2 → App1 → Redis →
PostgreSQL 순으로 멈춥니다.

- 첫 EC2 중지 전 실패는 `ACTIVE`로 rollback합니다.
- 중지 도중 실패는 실제 resource와 `PLANNED_STOP`을 유지합니다.
- 재기동 실패는 실행 중인 서버를 자동으로 다시 끄거나 `ACTIVE`라고 선언하지 않습니다.

## 잠금과 receipt

상태를 바꾸는 운영 명령과 일반 `apply`·`deploy`·`destroy`는 스택 전용 DynamoDB 잠금을 조건부로
획득하며, 다른 변경이 진행 중이면 AWS resource를 변경하기 전에 실패합니다. 잠금 lease는 실행 중 30초마다
갱신되고 각 mutation 전에 소유권을 재확인합니다. 비정상 종료 후에는 마지막 갱신에서 10분 뒤 만료되며,
정상 종료 시 소유자 token을 확인해 즉시 해제합니다.

모든 단계는 `receipts/v1/{environment}/{stackId}/{receiptId}/` 아래에 `If-None-Match: *`로 append하고
S3 VersionId·ETag·본문과 이전 object SHA-256을 재검증합니다. 실제 AWS 실행 전에는 대상 release,
account·region, 이메일 구독 확인과 운영 변경 승인이 별도로 필요합니다.

## alert cycle 검증의 한계

`verify-alert-cycle`은 계약에 포함된 대표 alarm이 실제 `OK`일 때만 CloudWatch `SetAlarmState`로 통제된
`ALARM → OK`를 만들고 history와 receipt를 검증합니다. **이 자동 검증은 SNS 발행 경로까지만 증명합니다.**
실제 이메일 경고·복구 수신은 별도 AWS 실행 증거가 있어야 완료로 판정합니다.

## 관측 경계 요약

App1·App2의 OTLP receiver는 각 호스트의 비라우팅 Docker gateway에만 bind하고, host firewall은 Docker
bridge source 밖의 `4318/tcp` 요청을 거절합니다. root 전용 container observer는 Docker 상태를 로컬
StatsD `127.0.0.1:8125`로만 보내며 `albam.container.running`, `albam.container.restart_count`,
`albam.container.oom_event_count` 세 metric에 bounded `environment`·`stackId`·`service`·`role`·
`instanceId`·`release` dimension만 사용합니다. container ID·이름과 자유 입력값은 중앙 전송하지 않습니다.

## 이어서 읽기

- [OPS-03 관측 경계](OPS03_OBSERVABILITY.md): alarm과 SNS 경로 계약
- [증거 상태](EVIDENCE_STATUS.md): 이 CLI가 어디까지 검증됐는지
- [아키텍처](ARCHITECTURE.md): 수명주기에서 이 CLI의 자리
- [저장소 홈](../README.md): 배포 절차와 검증 범위
