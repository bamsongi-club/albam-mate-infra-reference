# 설계 판단과 한계

이 환경의 목표는 "AWS에서 잘 운영되는 서비스"가 아니라 "같은 조건을 반복 재현해 병목을 찾는 임시 검증
환경"입니다. 아래 판단은 그 목표에서 나왔고, 그대로 프로덕션 구조로 쓰시라는 뜻은 아닙니다.

## 비용이 1차 제약입니다

학생 팀이 자기 돈으로 반복 실행하는 환경이라, 시간당 고정 비용을 만드는 구성 요소를 먼저 잘라냈습니다.

| 뺀 것 | 대신 | 얻은 것 | 잃은 것 |
| --- | --- | --- | --- |
| ALB | App1 EC2의 Nginx | 시간당 LCU·ALB 고정비 0 | App1이 단일 장애점이 됩니다 |
| NAT Gateway | public subnet + Public IPv4 | NAT 시간당 요금·데이터 처리 요금 0 | 인스턴스가 인터넷에 직접 노출되므로 보안 그룹이 유일한 경계입니다 |
| Auto Scaling Group | 고정 EC2 4대 | 스케일 이벤트가 측정을 흔들지 않습니다 | 자동 대체·자동 확장이 없습니다 |
| 관리형 RDS·ElastiCache | EC2 위의 PostgreSQL·Redis 컨테이너 | 최소 인스턴스 비용으로 동일 조건 재현 | 백업·페일오버·패치를 직접 져야 합니다 |

인스턴스는 네 대 모두 ARM64 Amazon Linux 2023의 `t4g.micro`에서 시작하고 CPU credit은 `standard`입니다.
`unlimited`를 쓰지 않는 이유는 두 가지입니다. 예기치 않은 credit 과금을 막고, credit 고갈 자체가
"이 워크로드가 이 인스턴스 크기를 넘었다"는 관측 신호가 되기 때문입니다.

부하 발생기만 `c7g.large`입니다. 발생기가 먼저 포화되면 측정값이 대상이 아니라 발생기를 재는 것이 되므로
여기서는 비용보다 여유를 택했습니다. 대신 발표·데모 모드에서는 발생기를 아예 만들지 않습니다.

## 수동 스케일링을 고른 이유

자동 확장을 쓰지 않는 것은 기능이 없어서가 아니라 측정 설계 때문입니다. 측정 중 인스턴스가 늘거나
교체되면 before/after의 독립 변수가 하나가 아니게 됩니다. 그래서 이 저장소는 **측정된 병목을 근거로
필요한 역할의 변수만 사람이 바꾸는** 순서를 강제합니다.

같은 이유로 [PERFORMANCE_AB_RUNBOOK.md](PERFORMANCE_AB_RUNBOOK.md)는 before/after 사이에 한 종류의
독립 변수만 바꾸도록 하고, 인프라·fixture·시나리오·수집기를 고정합니다.

## 보안 경계

Public IPv4를 쓰는 대신 보안 그룹을 유일한 경계로 두고 좁게 유지합니다.

| 대상 | 공개 인바운드 | 내부 인바운드 |
| --- | --- | --- |
| App1 | 테스트 창에서만 부하 발생기 EIP `/32`의 TCP 443 | `sg-app`의 Spring TCP 8080 |
| App2 | 없음 | `sg-app`의 Spring TCP 8080 |
| PostgreSQL | 없음 | `sg-app`의 TCP 5432 |
| Redis | 없음 | `sg-app`의 TCP 6379 |

- 위 표에 없는 포트는 열지 않습니다. SSH 22는 모든 EC2에서 닫혀 있고, 호스트 접근은 Systems Manager
  Session Manager로 합니다.
- `public_access_cidrs`의 기본값은 비어 있습니다. 세 접근 변수가 모두 닫혀 있으면 App1 Nginx는
  `127.0.0.1`에만 bind하므로 밖에서 닿지 않습니다.
- 인터넷에 열어야 할 때는 자기 주소 `<your-ip>/32`만 더해 주세요. `0.0.0.0/0`은 egress와 default
  route에만 씁니다. 자기 공인 IP는 `curl -s https://checkip.amazonaws.com`으로 확인하실 수 있습니다.
- 장기 Access Key를 만들지 않습니다. 짧은 수명의 SSO profile 또는 역할을 씁니다.
- 비밀값은 저장소가 아니라 SSM SecureString에 둡니다. 배포 시점에 `--with-decryption`으로만 읽습니다.
- 운영 CLI가 읽는 단일 JSON 계약은 alarm 목록까지 포함해 Standard SSM Parameter의 4 KB 한도를 넘을 수 있어
  Advanced tier String으로 둡니다. 계약을 분할하는 대신 하나의 읽기·권한 경계를 유지하는 선택이며, Advanced
  Parameter 비용은 단기 스택의 운영 비용으로 함께 고려합니다.
- PostgreSQL·Redis 데이터는 루트 볼륨과 분리한 암호화 EBS에 저장합니다.
- 상태를 바꾸는 운영 명령과 `apply`·`deploy`·`destroy`는 스택 전용 DynamoDB 잠금을 조건부로 획득합니다.
  다른 변경이 진행 중이면 AWS 리소스를 바꾸기 전에 실패합니다.

TLS 인증서는 스택별로 만든 사설 CA가 App1 공인 IP를 SAN으로 서명한 것입니다. 부하 발생기는 그 CA를
신뢰하므로 검증을 끄지 않고 HTTPS를 호출합니다. 브라우저로 접속하면 경고 화면이 뜨는 것이 정상입니다.

## 관측을 좁게 유지하는 이유

CloudWatch는 series 수에 비례해 과금됩니다. 그래서 이 저장소는 dimension을 열어 두지 않고 고정합니다.

- 중앙으로 보내는 것은 정제된 파일뿐입니다. Docker stdout 전체나 원본 Nginx 로그는 보내지 않습니다.
- request ID, 사용자·room·message ID, raw URI·query, IP, container ID·이름은 metric dimension과 중앙
  로그에 남기지 않습니다.
- 허용 dimension은 배포 속성 6개(`environment`/`deployment.environment`, `stackId`, `service`,
  `role`, `instanceId`/`service.instance.id`, `release`)와 AWS가 붙이는 `InstanceId`로 제한합니다.
- 비용을 계산할 수 없는 항목은 `0`으로 대체하지 않고 `NO_OBSERVATION`으로 남깁니다.
  [OPS04_OBSERVABILITY.md](OPS04_OBSERVABILITY.md)의 배포 차단 gate가 이 판단을 코드로 강제합니다.

## 한계

이 구성으로 답할 수 없는 것을 먼저 적습니다.

- **가용성을 재지 못합니다.** App1이 단일 외부 진입점이므로 App1 장애는 전체 중단입니다. 이 환경은
  고가용성 구조가 아니고, 장애 주입 결과도 복구 시간이 아니라 관측 경계를 확인하는 용도입니다.
- **최종 용량이 아닙니다.** `t4g.micro` 4대에서 나온 숫자는 이 크기에서의 병목 위치를 알려줄 뿐이며
  프로덕션 용량 산정값이 아닙니다. 측정 전에는 SLA·SLO·용량 임계값을 만들지 않습니다.
- **자동화하지 않은 영역이 있습니다.** 외부 DNS와 공인 TLS 인증서 발급·갱신, fixture 생성, `pg_dump`
  자동 복원, GitHub Actions OIDC apply role, 만료 스택 무인 destroy는 없습니다.
- **teardown이 전부를 지우지 않습니다.** bootstrap이 소유한 state bucket, receipt bucket, lock table과
  공유 ECR 저장소는 P1 스택 teardown 대상이 아닙니다. 남는 비용 경계로 따로 확인하셔야 합니다.
- **전체 수용 실행이 미완료입니다.** `apply → test → destroy → reapply`를 한 번에 완주한 기록은 아직
  없습니다. 각 항목의 사실 수준은 [EVIDENCE_STATUS.md](EVIDENCE_STATUS.md)에 있습니다.

## 아직 열려 있는 질문

1. App1 Nginx의 upstream timeout, 실패 제외와 분산 확인 로그를 어떤 값으로 시작할 것인가?
2. App1 장애 때 허용할 중단 시간과 수동 복구 절차는 무엇인가?
3. App1 TLS 인증서를 누가 어떤 방식으로 갱신할 것인가?
4. PostgreSQL·Redis의 초기 EBS 용량, 인증·TLS, 백업 보존 기간과 복구 책임자는 누구인가?
5. `terraform apply`를 개인 AWS SSO profile로 시작한 뒤 GitHub OIDC로 전환할 것인가?
6. 역할별 병목 판정에 사용할 부하 시나리오와 CPU credit·메모리·EBS·연결 지표의 성공 기준은 무엇인가?
7. P1 종료 뒤 Elastic IP, Public IPv4와 데이터 EBS를 언제 폐기할 것인가?

## 이어서 읽기

- [아키텍처](ARCHITECTURE.md): 이 판단이 만든 실제 구성도
- [증거 상태](EVIDENCE_STATUS.md): 어디까지 실제로 확인했는지
- [OPS-02 사례](OPS02_CASE_STUDY.md): 좁게 유지한 관측이 실제로 잡아낸 것
- [저장소 홈](../README.md): 배포 절차와 검증 범위
