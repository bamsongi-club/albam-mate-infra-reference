# Albam Mate Infrastructure

Albam Mate P1 검증 환경을 AWS에 재현하기 위한 Terraform 저장소다.

팀원이 각자 자기 스택을 올려 같은 조건에서 부하 테스트를 돌리고 내리는 것이 목적이다. `stack_id` 하나만 다르게 두면 리소스 이름·태그·state key가 전부 갈라지므로 서로 간섭하지 않는다.

현재 코드는 P1 AWS 리소스와 임시 성능 실행 수명주기를 구현한다. Terraform·Ansible 정적 검증과 기존 P1 호스트 준비 이력은 있지만, 새 `apply → test → destroy → reapply` 전체 수용 실행은 아직 완료하지 않았다.

## 현재 고정한 P1 방향

- App1 EC2의 Nginx를 단일 외부 진입점으로 사용한다.
- App1 Nginx는 App1 로컬 Spring과 App2 Spring으로 요청을 분산한다.
- Spring EC2 2대, PostgreSQL EC2 1대, Redis EC2 1대를 고정 생성한다.
- 네 EC2는 모두 ARM64 Amazon Linux 2023의 `t4g.micro`와 CPU credit `standard`로 시작한다.
- ALB, Auto Scaling Group, 자동 확장·자동 대체와 NAT Gateway는 사용하지 않는다.
- 네 대상 EC2는 public subnet과 Public IPv4를 사용한다. App1에는 직접 HTTPS 테스트용 Elastic IP를 연결한다.
- 인터넷 인바운드는 테스트 창에서만 부하 발생기 Elastic IP `/32`가 App1 Nginx `443`에 접근하도록 허용한다.
- App2 Spring `8080`, PostgreSQL `5432`와 Redis `6379`는 보안 그룹 참조로만 허용한다.
- PostgreSQL·Redis 데이터는 루트 볼륨과 분리한 암호화 EBS에 저장한다.
- SSH는 열지 않고 Systems Manager Session Manager를 사용한다.
- 측정된 병목을 근거로 필요한 역할의 변수만 수동 변경한다.

App1 장애 시 전체 외부 진입점이 중단된다. 이 구성은 P1 비용·부하 검증용이며 최종 용량이나 고가용성 운영 구조가 아니다.

애플리케이션 저장소의 ADR-0051은 2026-08-06 `승인됨`·`미검증`이다. 이 저장소의 코드는 승인된 방향의 1차 구현이지만 실제 AWS 배포·복구·부하 검증 완료를 의미하지 않는다.

## 1차 구현 범위

```text
bootstrap/aws/                  # 원격 state S3, Object Lock 결과 S3와 ECR 저장소
modules/aws/
├─ network/                    # VPC, app/data public subnet, Internet Gateway
├─ security/                   # Nginx/app/PostgreSQL/Redis 보안 그룹
├─ identity/                   # 역할별 SSM/CloudWatch/ECR instance profile
├─ app-ec2/                    # 고정 App1·App2 EC2
├─ data-ec2/                   # PostgreSQL·Redis EC2와 별도 EBS
└─ load-generator/             # 분리 VPC의 SSM 전용 c7g.large 부하 발생기
stacks/aws/p1/                  # P1 root module, App1 Elastic IP와 private DNS
cloud-init/                    # SSM 준비와 데이터 볼륨 마운트
ansible/                       # SSM 기반 Docker 설치, Compose 배포, k6 실행
run.sh                          # up / deploy / loadtest / down 진입점
```

Terraform은 네트워크와 AWS 리소스를, cloud-init은 SSM 준비와 데이터 볼륨 마운트를 담당한다. Ansible은 SSM으로 Docker·CloudWatch Agent·k6를 준비하고 애플리케이션 저장소의 Compose bundle을 역할 순서대로 실행한다. 이미지 빌드·게시, fixture와 도메인 부하 시나리오는 애플리케이션 저장소가 소유한다.

## 보안 그룹 경계

| 대상 | 공개 인바운드 | 내부 인바운드 |
| --- | --- | --- |
| App1 | 테스트 창에서만 부하 발생기 EIP `/32`의 TCP 443 | `sg-app`의 Spring TCP 8080 |
| App2 | 없음 | `sg-app`의 Spring TCP 8080 |
| PostgreSQL | 없음 | `sg-app`의 TCP 5432 |
| Redis | 없음 | `sg-app`의 TCP 6379 |

Public IPv4가 있더라도 위 인바운드 규칙 외 포트는 열지 않는다. 모든 EC2에서 SSH 22는 닫혀 있다.

## 사전 조건

- Terraform `>= 1.10`
- 짧은 수명의 AWS SSO profile 또는 역할
- 대상 계정에서 VPC, EC2, IAM, Route 53, S3, ECR과 SSM 리소스를 만들 권한
- 전역에서 고유한 Terraform state bucket 이름
- 호스트 설정을 실행할 때 Linux Ansible 제어 노드와 AWS Session Manager plugin

장기 Access Key, state, plan, 실제 `tfvars`, `backend.hcl`, 인증서와 비밀값은 Git에 저장하지 않는다.

## 사용 순서

### 1. bootstrap

```powershell
Set-Location bootstrap/aws
Copy-Item terraform.tfvars.example terraform.tfvars
terraform init
terraform plan -out bootstrap.tfplan
terraform apply bootstrap.tfplan
```

bootstrap의 로컬 state에는 state bucket과 ECR 정보가 들어가므로 팀이 정한 보안 저장소에서 관리하고 Git에 커밋하지 않는다.

### 2. 설정 두 개

```bash
cp perf.env.example perf.env
cp stacks/aws/p1/backend.hcl.example stacks/aws/p1/backend.hcl
cp stacks/aws/p1/terraform.tfvars.example stacks/aws/p1/terraform.tfvars
```

`terraform.tfvars`의 `stack_id`·`owner`·`internal_zone_name`·`ssm_parameter_prefix`와 `backend.hcl`의 `key`를 자기 이름으로 바꾼다. `perf.env`에는 앱 저장소 경로, release SHA, 이미지 digest, k6 버전을 넣는다. 세 파일 모두 Git에 올라가지 않는다.

이미지는 태그가 아니라 digest로 고정한다. 팀원끼리 결과를 비교하려면 `perf.env`의 이미지·AMI·인스턴스 타입이 같아야 한다.

### 3. 실행

```bash
./run.sh up
```

`apply`(`up` 별칭)는 `terraform apply`를 대화형으로 실행한 뒤 앱 배포까지 이어간다. 이미지를 바꾸지 않고 인프라만 다시 맞출 때 사용한다. 확인할 항목은 다음과 같다.

- AWS 계정·리전과 두 AZ
- 고정 EC2 4대와 모두 `t4g.micro`인 instance type
- ALB, ASG와 NAT Gateway가 없는지
- App1 Elastic IP를 포함한 Public IPv4 수와 비용
- App1 외 EC2에 공개 인바운드가 없는지

앱은 DB 비밀번호와 OAuth 값을 SSM SecureString에서 읽는다. 스택마다 한 번 만든다.

```bash
./run.sh secrets
```

`ALBAM_MATE_DB_PASSWORD`는 32자 무작위로 자동 생성한다. OAuth 값은 Enter로 건너뛰면 소셜 로그인만 막히고 앱은 정상 기동하므로, 부하 측정만 할 때는 비워도 된다. 이미 있는 값은 Enter로 유지된다.

```bash
./run.sh deploy
./run.sh loadtest ./my-scenario.js --fixture /secure/albam-mate/chat-users.json
./run.sh ops03-measure --run-id <id> --infra-sha <infra-merge-sha>
./run.sh destroy
```

`deploy`는 앱 저장소의 release SHA에서 Compose 파일 네 개만 `git archive`로 읽어 digest를 고정한 뒤, Docker 기반 Linux Ansible 제어 노드로 데이터 노드 → App2 → App1 순서로 올린다. 앱 저장소는 수정하지 않는다.

최신 `origin/develop`을 이미지 빌드부터 배포까지 한 번에 진행하려면 `rebase`(`release` 별칭)를 사용한다.

```bash
./run.sh rebase
```

`rebase`는 앱 저장소를 fetch하고 정확한 `origin/develop` 커밋을 ARM64 backend/web 이미지로 빌드해 기존 ECR 저장소에 SHA 태그로 게시한다. 같은 SHA 이미지가 이미 있으면 재사용한다. 게시 후 ECR digest를 `perf.env`에 기록하고 `apply`를 호출하므로, 스택이 내려가 있으면 Terraform으로 다시 만들고 이미 올라와 있으면 변경 없이 앱만 재배포한다. ECR 저장소 자체는 매번 만들거나 지우지 않는다.

`loadtest`는 k6 스크립트를 부하 발생기에 올려 실행하고 요약 JSON과 콘솔 로그를 `.run/results/`로 가져온다. `--fixture`를 주면 실제 계정 fixture를 generator에 `0600`으로 한시 복사하고 실행 뒤 제거한다. fixture는 Git에 저장하지 않는다. 부하 시나리오는 각자 작성하며 이 저장소에 두지 않는다. 스크립트에는 대상 URL·K6 base URL·WebSocket Origin이 Terraform의 `target_https_url`로 주입된다. `K6_CHAT_MODE`, VU·duration·threshold 같은 허용된 `K6_*` profile은 호출 환경에서 전달할 수 있지만, 대상 URL·Origin·fixture 경로는 runner가 고정한다.

`run.sh`는 bash 스크립트라 macOS·Linux에서 그대로 돌고 Windows에서는 Git Bash로 실행한다. Ansible은 SSH 대신 SSM과 EC2 인스턴스 ID를 사용한다. Terraform CLI를 직접 실행하면 Ansible은 실행되지 않으며, `run.sh apply`·`rebase`만 인프라 적용 후 배포까지 이어간다.

호스트 준비만 따로 검토하려면 `ansible/` 안에서 플레이북을 직접 돌릴 수도 있다.

```bash
ansible-playbook playbooks/site.yml --check
```

## 계획 종료·재기동 운영 CLI

`scripts/ops_state.py`는 AWS 인증 운영자만 실행하는 상태 전이 CLI다. 애플리케이션과 EC2 role은 별도 SSM 상태를 쓰지 않으며, GitHub Actions에서도 이 CLI를 실행하지 않는다. 현재 저장소에는 구현과 자동 테스트만 있고 AWS 배포·상태 전이·SNS 수신 실측 증거는 없다.

먼저 `bootstrap/aws`에서 Terraform state bucket, 별도의 `operations_receipt_bucket_name`, `operations_lock_table_name`을 설정해 apply한다. receipt bucket은 public access를 차단하고 versioning과 Object Lock `COMPLIANCE` 90일을 사용하며, lock table은 P1 destroy 중에도 lease가 유지되도록 bootstrap에 남는다. bootstrap output의 두 이름을 P1 stack의 같은 변수에 넣고, 실제 SNS 이메일은 Git에 없는 `terraform.tfvars`의 `operations_alert_email`에서만 설정한다. P1 apply가 출력하는 `operations_operator_policy_arn`은 승인된 사람용 AWS role에만 연결한다.

초기 도입과 반복 운영 명령은 다음과 같다. 변경 명령은 대상 stack 오입력을 막기 위해 정확한 `--confirm-stack-id`를 요구한다.

```bash
./run.sh ops status
./run.sh ops initialize-active --confirm-stack-id reference-demo
./run.sh ops plan-stop --planned-until 2026-08-21T03:00:00Z --confirm-stack-id reference-demo
./run.sh ops extend --planned-until 2026-08-22T03:00:00Z --confirm-stack-id reference-demo
./run.sh ops restart --confirm-stack-id reference-demo
./run.sh ops recover --confirm-stack-id reference-demo
./run.sh ops verify-alert-cycle --alarm-name albam-mate-reference-demo-app-a-status --confirm-stack-id reference-demo
```

`initialize-active`와 계획 종료 전 검증, `restart`·`recover`는 동일 release의 컨테이너 health, 최근 CloudWatch metric과 release log 도착을 확인한다. `operations_log_group_names`가 비어 있거나 #730의 실제 로그 수집이 도착하지 않으면 `ACTIVE` 전환 전에 실패한다. 계획 종료는 SSM state·초과 Scheduler·alarm action을 기록하고 재조회한 뒤 App2 → App1 → Redis → PostgreSQL 순으로 멈춘다. 첫 EC2 중지 전 실패는 `ACTIVE`로 rollback하며, 중지 도중 실패는 실제 resource와 `PLANNED_STOP`을 유지한다. 재기동 실패는 실행 중인 서버를 자동으로 다시 끄거나 `ACTIVE`라고 선언하지 않는다.

OPS-02의 Nginx timing 정제, host/container/JVM·Tomcat·Hikari·PostgreSQL·Redis 비교 query와
실측 evidence 경계는 [docs/OPS02_OBSERVABILITY.md](docs/OPS02_OBSERVABILITY.md)를 따른다.
OPS-03의 허용 event·field 정제, 5xx·Redis·scheduler·504 alarm, TTL 안전 주입과
`OK → ALARM → OK` evidence 경계는 [docs/OPS03_OBSERVABILITY.md](docs/OPS03_OBSERVABILITY.md)를 따른다.
OPS-04의 공식 가격 snapshot 연결, `NO_OBSERVATION` 경계, 전체 P2 관측 비용 인벤토리와
배포 차단 gate는 [docs/OPS04_OBSERVABILITY.md](docs/OPS04_OBSERVABILITY.md)를 따른다.
구현·정적 검증은 AWS 배포 또는 실측 완료를 뜻하지 않는다.

App1·App2의 OTLP receiver는 각 호스트의 비라우팅 Docker gateway에만 bind하고, host firewall은 Docker bridge source 밖의 `4318/tcp` 요청을 거절한다. root 전용 container observer는 Docker 상태를 로컬 StatsD `127.0.0.1:8125`로만 보내며 `albam.container.running`, `albam.container.restart_count`, `albam.container.oom_event_count` 세 metric에 bounded `environment`·`stackId`·`service`·`role`·`instanceId`·`release` dimension만 사용한다. container ID·이름과 자유 입력값은 중앙 전송하지 않는다.

상태를 바꾸는 운영 명령과 일반 `apply`·`deploy`·`destroy`는 스택 전용 DynamoDB 잠금을 조건부로 획득하며, 다른 변경이 진행 중이면 AWS resource를 변경하기 전에 실패한다. 잠금 lease는 실행 중 30초마다 갱신되고 각 mutation 전 소유권을 재확인한다. 비정상 종료 후에는 마지막 갱신에서 10분 뒤 만료되며 정상 종료 시 소유자 token을 확인해 즉시 해제한다.

모든 단계는 `receipts/v1/{environment}/{stackId}/{receiptId}/` 아래에 `If-None-Match: *`로 append하고, S3 VersionId·ETag·본문과 이전 object SHA-256을 재검증한다. 실제 AWS 실행 전에는 대상 release, account·region, 이메일 구독 확인과 운영 변경 승인이 별도로 필요하다.

`verify-alert-cycle`은 계약에 포함된 대표 alarm이 실제 `OK`일 때만 CloudWatch `SetAlarmState`로 통제된 `ALARM → OK`를 만들고 history와 receipt를 검증한다. 이 자동 검증은 SNS 발행 경로까지만 증명하며, 실제 이메일 경고·복구 수신은 별도 AWS 실행 증거가 있어야 완료로 판정한다.

## 두 가지 용도

같은 스택을 부하 테스트와 발표·데모 양쪽에 쓴다. `terraform.tfvars`의 세 값으로 결정한다.

| | 부하 테스트 | 발표·데모 |
| --- | --- | --- |
| `load_generator_enabled` | `true` | `false` |
| `load_test_access_enabled` | `true` | `false` |
| `public_access_cidrs` | `[]` | `["내IP/32"]` |
| App1 443 접근자 | 부하 발생기 EIP `/32` | 지정한 CIDR |
| 뜨는 EC2 | 5대 | 4대 |

데모에서는 부하 발생기(`c7g.large`)를 만들지 않아 시간당 비용이 줄고, `./run.sh apply`와 `deploy`만으로 앱이 뜬 채 유지된다. 자기 공인 IP는 `curl -s https://checkip.amazonaws.com`으로 확인한다. 청중도 직접 접속해야 하면 `["0.0.0.0/0"]`을 쓰되 발표가 끝나면 반드시 `./run.sh destroy`로 내린다.

세 값이 모두 비어 있으면 App1 Nginx는 `127.0.0.1`에만 bind하므로 밖에서 닿지 않는다. `public_access_cidrs`는 CIDR 형식을 검증한다.

인증서는 스택별로 생성한 사설 CA가 App1 공인 IP를 SAN으로 서명한 것이다. 부하 발생기는 그 CA를 신뢰하므로 검증을 끄지 않고 HTTPS를 호출하지만, **브라우저로 접속하면 경고 화면이 뜬다.** 실제 도메인과 공인 인증서를 붙이지 않는 한 정상이며 넘어가면 접속된다.

## 아직 자동화하지 않은 것

- 외부 DNS와 TLS 인증서 발급·갱신
- fixture 생성과 도메인별 부하 시나리오
- `pg_dump` 자동 복원과 반복 fixture 초기화
- GitHub Actions OIDC apply role
- 무인 만료 stack 자동 destroy

## 설계 검토에서 확인할 질문

1. App1 Nginx의 upstream timeout, 실패 제외와 분산 확인 로그를 어떤 값으로 시작할 것인가?
2. App1 장애 때 허용할 중단 시간과 수동 복구 절차는 무엇인가?
3. App1 TLS 인증서를 누가 어떤 방식으로 갱신할 것인가?
4. PostgreSQL·Redis의 초기 EBS 용량, 인증·TLS, 백업 보존 기간과 복구 책임자는 누구인가?
5. `terraform apply`를 개인 AWS SSO profile로 시작한 뒤 GitHub OIDC로 전환할 것인가?
6. 역할별 병목 판정에 사용할 부하 시나리오와 CPU credit·메모리·EBS·연결 지표의 성공 기준은 무엇인가?
7. P1 종료 뒤 Elastic IP, Public IPv4와 데이터 EBS를 언제 폐기할 것인가?
