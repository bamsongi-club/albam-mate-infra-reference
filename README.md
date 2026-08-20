# Albam Mate Infrastructure Reference

**AWS EC2 4대 위에서 성능 병목을 반복 재현해 측정하고, 증거를 회수한 뒤 남김없이 내리는 임시 검증
환경입니다.** Terraform, Ansible, CloudWatch로 구성했습니다.

이 저장소와 공개 앱 저장소를 나란히 clone하면 자기 AWS 계정에서
`bootstrap → rebase → deploy → loadtest → destroy`를 그대로 실행할 수 있습니다.

```bash
git clone https://github.com/bamsongi-club/albam-mate-infra-reference.git
git clone https://github.com/bamsongi-club/albam-mate.git
```

`rebase`와 `deploy`는 앱 저장소 체크아웃에서 Compose 파일과 이미지 소스를 읽으므로 두 저장소가 모두
필요합니다. 앱 저장소를 찾지 못하면 `run.sh`가 중단됩니다.

2026-08-20에 이 스냅샷 그대로 `apply → deploy → 내부 health → destroy`를 한 번 돌렸습니다. 다만
`rebase`(이미지 빌드)와 `loadtest`까지 이어서 완주한 검증은 아직 아닙니다. 어디까지 확인했는지는
[증명하는 것과 증명하지 않는 것](#증명하는-것과-증명하지-않는-것)에 정리했습니다.

Bamsongi Club의 비공개 운영 저장소에서 2026-08-20 시점을 떼어 정제한 **날짜 고정 스냅샷**입니다.
운영 정본은 비공개 저장소에 남아 있고 이곳으로 자동 동기화하지 않습니다. 원본 SHA와 정제 범위는
[스냅샷 출처](SOURCE_SNAPSHOT.md)에 정리했습니다.

## 60초 요약

성능 병목을 찾으려고 클라우드에 검증 환경을 올리면 보통 세 가지가 한꺼번에 문제가 됩니다.

- **비용.** 관리형 로드밸런서와 NAT Gateway는 아무것도 안 해도 시간당 요금이 붙습니다.
- **측정 오염.** 자동 확장이 도는 환경에서는 before/after의 독립 변수가 하나로 유지되지 않습니다.
- **주장 부풀리기.** "구현했다"가 슬그머니 "배포했다", "측정했다"로 읽히기 시작합니다.

이 저장소는 각각에 이렇게 답합니다.

| 문제 | 이 저장소의 답 |
| --- | --- |
| 비용 | ALB·NAT·ASG·관리형 DB를 전부 빼고 `t4g.micro` 4대에 고정합니다. 필요할 때만 올리고 바로 내립니다 |
| 측정 오염 | 스케일 이벤트를 없애고, 주입은 값·대상·TTL을 미리 고정한 **bounded** 주입만 허용합니다 |
| 주장 부풀리기 | `planned`·`implemented`·`verified`·`deployed`·`measured`·`teardown`을 별도 축으로 적습니다 |

세 번째가 이 저장소에서 가장 중요합니다. 실제로 AWS에서 돌려 값을 얻은 것은 일곱 항목 중 **한
건**뿐이고, 그 사실을 숨기지 않고 표로 적어 두었습니다.

## 바로 확인하기

AWS 계정 없이 새 clone에서 그대로 돌아갑니다. CI가 도는 게이트와 같습니다.

```bash
terraform -chdir=stacks/aws/p1 init -backend=false -input=false -lockfile=readonly
terraform -chdir=stacks/aws/p1 test
python3 scripts/check-public-boundary.py
```

`terraform test`는 `mock_provider "aws"`를 쓰므로 자격증명도 과금도 필요하지 않습니다. 전체 게이트
목록은 [자격증명 없이 검증하기](#자격증명-없이-검증하기)에 있습니다.

## 아키텍처

App1 EC2의 Nginx가 유일한 외부 진입점이고, App1 로컬 Spring과 App2 Spring으로 요청을 분산합니다.
PostgreSQL과 Redis는 각각 별도 EC2에서 돌고 보안 그룹 참조로만 열립니다. 부하 발생기는 분리된 VPC에
있으며 App1의 Elastic IP로만 접근합니다.

```text
Load Generator (별도 VPC, c7g.large)
        |  EIP /32 · TCP 443 · 테스트 창에서만
        v
   App1 Nginx --+--> App1 Spring --+--> PostgreSQL (t4g.micro)
                +--> App2 Spring --+--> Redis      (t4g.micro)
```

Mermaid 다이어그램(런타임 흐름, 수명주기)과 모듈 구조는 [아키텍처](docs/ARCHITECTURE.md)에 있습니다.

### 설계 제약

- App1 EC2의 Nginx를 단일 외부 진입점으로 씁니다.
- Spring EC2 2대, PostgreSQL EC2 1대, Redis EC2 1대를 고정 생성합니다.
- 네 EC2는 모두 ARM64 Amazon Linux 2023의 `t4g.micro`, CPU credit `standard`로 시작합니다.
- ALB, Auto Scaling Group, 자동 확장·자동 대체, NAT Gateway를 쓰지 않습니다.
- 네 EC2는 public subnet과 Public IPv4를 쓰고, App1에만 Elastic IP를 붙입니다.
- SSH는 열지 않고 Systems Manager Session Manager를 씁니다.
- 측정된 병목을 근거로 필요한 역할의 변수만 사람이 바꿉니다.
- `stack_id` 하나가 리소스 이름·태그·state key를 모두 가르므로 팀원끼리 간섭하지 않습니다.

## 핵심 판단

| 뺀 것 | 대신 | 얻은 것 | 잃은 것 |
| --- | --- | --- | --- |
| ALB | App1 EC2의 Nginx | 시간당 고정비 0 | App1이 단일 장애점 |
| NAT Gateway | public subnet + Public IPv4 | NAT 요금 0 | 보안 그룹이 유일한 경계 |
| Auto Scaling Group | 고정 EC2 4대 | 스케일 이벤트가 측정을 흔들지 않음 | 자동 대체·확장 없음 |
| 관리형 RDS·ElastiCache | EC2 위 컨테이너 | 최소 비용으로 동일 조건 재현 | 백업·페일오버를 직접 부담 |

CPU credit을 `unlimited`가 아니라 `standard`로 두는 것도 같은 계열의 판단입니다. 예기치 않은 과금을
막고, credit 고갈 자체를 "이 워크로드가 이 인스턴스 크기를 넘었다"는 관측 신호로 씁니다.

각 판단의 배경과 대가는 [설계 판단과 한계](docs/DESIGN_DECISIONS.md)에 적었습니다.

## 보안 경계

| 대상 | 공개 인바운드 | 내부 인바운드 |
| --- | --- | --- |
| App1 | 테스트 창에서만 부하 발생기 EIP `/32`의 TCP 443 | `sg-app`의 Spring TCP 8080 |
| App2 | 없음 | `sg-app`의 Spring TCP 8080 |
| PostgreSQL | 없음 | `sg-app`의 TCP 5432 |
| Redis | 없음 | `sg-app`의 TCP 6379 |

- `public_access_cidrs` 기본값은 비어 있습니다. 세 접근 변수가 모두 닫히면 App1 Nginx는
  `127.0.0.1`에만 bind하므로 밖에서 닿지 않습니다.
- 열어야 한다면 자기 주소 `<your-ip>/32`만 더해 주세요. `0.0.0.0/0`은 egress와 default route에만
  씁니다.
- 장기 Access Key를 만들지 않고, 비밀값은 SSM SecureString에만 둡니다.
- 이 저장소에는 state, plan, 실제 `tfvars`, `backend.hcl`, `perf.env`, 키·인증서가 들어 있지
  않습니다. 기계 검사는 [`scripts/check-public-boundary.py`](scripts/check-public-boundary.py)가
  담당하고, 규칙은 [공개 정책](docs/PUBLICATION_POLICY.md)에 있습니다.

## 증명하는 것과 증명하지 않는 것

| 증명합니다 | 증명하지 않습니다 |
| --- | --- |
| 이 스냅샷 그대로 AWS에 올라가고 내려갑니다 (2026-08-20) | `rebase`·`loadtest`까지의 완주. 아직 안 돌렸습니다 |
| 자격증명 없이 Terraform 계약 테스트가 통과합니다 | 가용성·복구 시간. App1이 단일 진입점입니다 |
| 통제 주입이 병목 계열을 실제로 분리했습니다 (OPS-02) | 프로덕션 용량. `t4g.micro` 4대의 숫자입니다 |
| teardown 후 잔존 0건을 재조회로 확인했습니다 | 그 alarm 수정본의 재측정. 같은 스택에 재배포하지 않았습니다 |
| 정적 검증이 놓친 결함을 실제 배포가 두 번 잡아냈습니다 | 누출 탐지의 완전성. 열거한 패턴만 잡습니다 |
| 공개 스냅샷에 비밀값·실제 식별자가 없습니다 | 성능 개선 수치. 이 저장소에 없습니다 |

항목별 사실 수준입니다.

| 항목 | 사실 수준 |
| --- | --- |
| 공개 인프라 배포 스모크 | 2026-08-20 `apply → deploy → health → destroy` **완주** |
| P1 전체 수용 실행 | `apply → test → destroy → reapply` 연속 완주는 **미완료** |
| OPS-02 지연·포화 관측 | 구현·배포·**실측**·teardown 확인 완료 |
| OPS-03 실패·이상 관측 | 구현·정적 검증까지. AWS 배포·실측 없음 |
| OPS-04 AI 사용량·비용 관측 | 구현·정적 검증까지. 가격 적격성 미충족으로 배포 **차단됨** |
| 인증·알림 A/B | **실행 계약**이며 완료된 측정이 아님 |
| 계획 종료·재기동 운영 CLI | 구현·자동 테스트까지. AWS 실측 없음 |
| 공개본 배포 완주 | **부분**. `rebase`·`loadtest` 미확인 |

이 저장소에서 가장 값이 나가는 부분이 여기라고 봅니다. **정적 검증이 통과한 코드에서 결함이 두 번
나왔고, 둘 다 실제로 한 번 올려 봐야만 드러나는 종류였습니다.** 하나는 alarm 정의가 실제 metric
dimension과 어긋난 건이고, 다른 하나는 운영 계약 JSON이 SSM Parameter의 4 KB 한도를 넘은 건입니다.

회차 기록은 [OPS-02 사례](docs/OPS02_CASE_STUDY.md)에, 전체 표와 배포 스모크 결과는
[증거 상태](docs/EVIDENCE_STATUS.md)에 있습니다.

## 배포하기

### 사전 조건

- Terraform `>= 1.10` (CI는 1.15.8을 씁니다)
- 짧은 수명의 AWS SSO profile 또는 역할
- 대상 계정에서 VPC, EC2, IAM, Route 53, S3, ECR, SSM 리소스를 만들 권한
- 전역에서 고유한 Terraform state bucket 이름
- Docker (Ansible 제어 노드를 컨테이너로 띄웁니다)와 AWS Session Manager plugin
- 공개 앱 저장소를 나란히 clone

```bash
git clone https://github.com/bamsongi-club/albam-mate-infra-reference.git
git clone https://github.com/bamsongi-club/albam-mate.git
cd albam-mate-infra-reference
```

`run.sh`는 bash 스크립트라 macOS·Linux에서 그대로 돌고, Windows에서는 Git Bash로 실행하시면 됩니다.

### 1. bootstrap

원격 state bucket, Object Lock receipt bucket, ECR 저장소를 만듭니다. 계정당 한 번입니다.

```bash
cp bootstrap/aws/terraform.tfvars.example bootstrap/aws/terraform.tfvars
terraform -chdir=bootstrap/aws init
terraform -chdir=bootstrap/aws plan -out bootstrap.tfplan
terraform -chdir=bootstrap/aws apply bootstrap.tfplan
```

bootstrap의 로컬 state에는 state bucket과 ECR 정보가 들어가므로 Git에 커밋하지 마세요.

### 2. 설정 세 개

```bash
cp perf.env.example perf.env
cp stacks/aws/p1/backend.hcl.example stacks/aws/p1/backend.hcl
cp stacks/aws/p1/terraform.tfvars.example stacks/aws/p1/terraform.tfvars
```

- `terraform.tfvars`: `stack_id`, `owner`, `internal_zone_name`, `ssm_parameter_prefix`, `expires_at`과
  bootstrap output의 bucket·table 이름을 채웁니다.
- `backend.hcl`: `bucket`과 `key`의 마지막 경로를 자기 `stack_id`로 바꿉니다.
- `perf.env`: `AWS_PROFILE`, 앱 저장소 경로, release SHA, 이미지 digest, k6 버전을 채웁니다.

세 파일 모두 `.gitignore`가 막습니다. 이미지는 태그가 아니라 digest로 고정합니다. 팀끼리 결과를
비교하려면 이미지·AMI·인스턴스 타입이 같아야 합니다.

### 3. 비밀값

```bash
./run.sh secrets
```

`ALBAM_MATE_DB_PASSWORD`는 32자 무작위로 자동 생성됩니다. OAuth 값은 Enter로 건너뛰면 소셜 로그인만
막히고 앱은 정상 기동하므로, 부하 측정만 하실 때는 비워 두셔도 됩니다. 이미 있는 값은 Enter로
유지됩니다.

### 4. 인프라와 앱

최신 `origin/develop`을 이미지 빌드부터 배포까지 한 번에 진행합니다.

```bash
./run.sh rebase
```

`rebase`는 앱 저장소를 fetch하고 정확한 `origin/develop` 커밋을 ARM64 backend/web 이미지로 빌드해
**자기 계정의 ECR**에 SHA 태그로 게시합니다. 같은 SHA 이미지가 있으면 재사용합니다. 게시 후 digest를
`perf.env`에 기록하고 `apply`를 호출합니다.

`./run.sh up`(= `apply`)은 이미지를 새로 빌드하지 않고 `perf.env`에 이미 고정된 release로 Terraform
apply를 한 뒤, **이어서 호스트 준비와 앱 배포까지 수행합니다.** 인프라만 조정할 생각으로 실행해도 앱이
함께 재배포되므로 짧은 중단이 생길 수 있습니다. 인프라를 그대로 두고 앱만 다시 올릴 때는
`./run.sh deploy`를 쓰시면 됩니다. `deploy`는 앱 저장소의 release SHA에서 Compose 파일 네 개만
`git archive`로 읽고 데이터 노드 → App2 → App1 순서로 올립니다. 앱 저장소는 수정하지 않습니다.

**앱을 건드리지 않고 Terraform 리소스만 맞추려면** Terraform을 직접 실행하세요. 이 경우 Ansible 단계가
돌지 않아 컨테이너는 그대로 남지만, `run.sh`가 걸어 주는 스택 전용 잠금도 함께 건너뛰므로 다른 사람이
같은 스택을 만지고 있지 않은지 먼저 확인하셔야 합니다. 호스트 설정의 자세한 내용은
[Ansible 안내](ansible/README.md)에 있습니다.

### 5. 부하 테스트

```bash
./run.sh loadtest ./my-scenario.js --fixture /secure/albam-mate/chat-users.json
```

k6 스크립트를 부하 발생기에 올려 실행하고 요약 JSON과 콘솔 로그를 `.run/results/`로 가져옵니다.
`--fixture`를 주면 fixture를 generator에 `0600`으로 한시 복사하고 실행 뒤 제거합니다. 대상 URL·
Origin·fixture 경로는 러너가 고정하고, `K6_CHAT_MODE`나 VU·duration 같은 허용된 `K6_*` profile만 호출
환경에서 전달할 수 있습니다.

부하 시나리오와 fixture는 이 저장소가 아니라 앱 저장소가 소유합니다.
`run-auth-notification.sh`의 기본값 `load-tests/k6/jiho`는 공개 앱 저장소
[bamsongi-club/albam-mate](https://github.com/bamsongi-club/albam-mate)의 `develop`에 실재하는 시나리오
디렉터리 예시입니다. 개인 이름이 남아 있지만 실제 경로라서 바꾸지 않았습니다. 자기 시나리오를 쓰시려면
이 값을 자기 디렉터리로 바꾸시면 됩니다.

A/B 비교로 병목을 좁히실 때는 [인증·알림 A/B 실행 계약](docs/PERFORMANCE_AB_RUNBOOK.md)의 순서를
따라 주세요.

### 6. 내리기

```bash
./run.sh destroy
```

실측 회차에서는 evidence가 `VALID`이고 주입 cleanup이 확인되기 전까지 `destroy` 자체가 실패합니다.
삭제 후에는 같은 `StackId`의 EC2·EBS·EIP·VPC·CloudWatch·Route 53 잔존을 별도로 재조회합니다.
bootstrap이 소유한 bucket·table과 공유 ECR은 P1 teardown 대상이 아니므로 남는 비용 경계로 따로
확인해 주세요.

스택을 지우지 않고 잠시 세워 두실 때는 [운영 CLI](docs/OPERATIONS_CLI.md)의 계획 종료·재기동을
쓰시면 됩니다.

## 코드 지도

```text
bootstrap/aws/                  # 원격 state S3, Object Lock 결과 S3와 ECR 저장소
modules/aws/                    # network / security / identity / app-ec2 / data-ec2 / load-generator
stacks/aws/p1/                  # P1 root module, App1 Elastic IP와 private DNS
cloud-init/                     # SSM 준비와 데이터 볼륨 마운트
ansible/                        # SSM 기반 Docker 설치, Compose 배포, k6 실행
scripts/                        # 운영 CLI, evidence collector, 계약 테스트, 공개 경계 검사
run.sh                          # up / deploy / loadtest / ops / destroy 진입점
run-auth-notification.sh        # 인증·알림 A/B 캠페인 러너
```

## 자격증명 없이 검증하기

CI가 도는 네 게이트입니다. 새 clone에서 그대로 재현됩니다.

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

네 번째 게이트인 Gitleaks는 CI에서 전체 이력을 검사합니다.

**이 범위 밖:** `run.sh deploy`·`loadtest`·`ops*-measure`는 AWS 계정, 앱 저장소 체크아웃, `.run/`
산출물을 전제하므로 무자격증명으로 재현할 수 없습니다. CI에서도 실행하지 않습니다.

## 한계

- App1이 단일 외부 진입점이므로 가용성을 재지 못합니다. 고가용성 구조가 아닙니다.
- `t4g.micro` 4대에서 나온 숫자는 병목 위치를 알려줄 뿐 프로덕션 용량 산정값이 아닙니다.
- 외부 DNS·공인 TLS 발급·갱신, fixture 생성, `pg_dump` 자동 복원, GitHub OIDC apply role, 만료 스택
  무인 destroy는 자동화하지 않았습니다.
- 브라우저로 App1에 접속하면 사설 CA 때문에 인증서 경고가 뜹니다. 정상입니다.
- 이 저장소는 팀 운영 배포 대상이 아닙니다. 운영 정본은 비공개 저장소입니다.

전체 목록은 [설계 판단과 한계](docs/DESIGN_DECISIONS.md)의 한계 절에 있습니다.

## 문서 지도

### 판단을 보고 싶으시면

1. [아키텍처](docs/ARCHITECTURE.md): 런타임·수명주기 흐름과 모듈 구조
2. [설계 판단과 한계](docs/DESIGN_DECISIONS.md): ALB·NAT·ASG를 뺀 이유, 보안 경계, 답할 수 없는 것
3. [증거 상태](docs/EVIDENCE_STATUS.md): 항목별 사실 수준과 그렇게 적은 근거

### 실제 결과를 보고 싶으시면

- [OPS-02 사례](docs/OPS02_CASE_STUDY.md): 통제 주입으로 병목 계열을 분리한 회차와 거기서 드러난 문제

### 계약을 확인하고 싶으시면

규칙을 정의하는 문서들입니다. 원본의 서술체를 그대로 두었습니다.

| 문서 | 내용 |
| --- | --- |
| [OPS-02 관측 경계](docs/OPS02_OBSERVABILITY.md) | 지연·포화 수집·조회 계약 |
| [OPS-03 관측 경계](docs/OPS03_OBSERVABILITY.md) | 실패·이상 로그·경보 계약 |
| [OPS-04 관측 경계](docs/OPS04_OBSERVABILITY.md) | AI 사용량·비용 관측과 배포 차단 gate |
| [인증·알림 A/B 실행 계약](docs/PERFORMANCE_AB_RUNBOOK.md) | before/after 비교 순서와 중단 조건 |

### 운영하거나 기여하시려면

| 문서 | 내용 |
| --- | --- |
| [운영 CLI](docs/OPERATIONS_CLI.md) | 계획 종료·재기동, 잠금과 receipt |
| [Ansible 안내](ansible/README.md) | 플레이북 구조와 SSM 실행 |
| [기여 안내](CONTRIBUTING.md) | PR 조건과 검증 명령 |
| [보안 제보](SECURITY.md) | 취약점·공개 경계 위반 제보 |

### 공개 경계가 궁금하시면

| 문서 | 내용 |
| --- | --- |
| [스냅샷 출처](SOURCE_SNAPSHOT.md) | 원본 SHA, 정제 범위, 스냅샷 버전 |
| [공개 정책](docs/PUBLICATION_POLICY.md) | 경계 규칙, allowlist, 갱신 절차 |

## 이 저장소에 없는 것

관리형 로드밸런서, Auto Scaling, NAT Gateway, 관리형 데이터베이스, 외부 DNS와 공인 TLS 인증서,
부하 시나리오와 fixture, 비공개 저장소의 커밋 이력, 실제 AWS 계정 식별자, 비밀값, evidence 원본,
팀 운영 데이터, 그리고 성능 개선 수치는 포함하지 않습니다.

부하 시나리오와 fixture는 공개 앱 저장소
[bamsongi-club/albam-mate](https://github.com/bamsongi-club/albam-mate)가 소유합니다. 나머지는 의도적으로
비웠거나 아직 만들지 않았습니다.

## 라이선스

[MIT](LICENSE) · Copyright (c) 2026 Bamsongi Club contributors
