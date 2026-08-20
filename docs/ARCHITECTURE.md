# 아키텍처

Albam Mate P1 검증 환경은 EC2 4대와 부하 발생기 1대로 구성됩니다. 관리형 로드밸런서, Auto Scaling
Group, NAT Gateway는 쓰지 않습니다. 그 이유는 [DESIGN_DECISIONS.md](DESIGN_DECISIONS.md)에 있습니다.

## 런타임 흐름

부하 발생기는 별도 VPC에 있고, 대상 스택에는 App1의 Elastic IP를 통해 인터넷 경로로만 접근합니다.
App1의 Nginx가 유일한 외부 진입점이며 App1 로컬 Spring과 App2 Spring으로 요청을 분산합니다.

```mermaid
flowchart LR
    subgraph GEN["부하 VPC"]
        LG["Load Generator<br/>c7g.large · k6"]
    end
    USER["브라우저<br/>(발표·데모)"]

    subgraph TARGET["대상 VPC"]
        subgraph APPSN["app subnet (public)"]
            NGINX["App1 Nginx<br/>TCP 443"]
            SPRING1["App1 Spring<br/>TCP 8080"]
            SPRING2["App2 Spring<br/>TCP 8080"]
        end
        subgraph DATASN["data subnet (public)"]
            PG[("PostgreSQL<br/>TCP 5432")]
            REDIS[("Redis<br/>TCP 6379")]
        end
    end

    LG -->|EIP /32 · 테스트 창| NGINX
    USER -.->|public_access_cidrs| NGINX
    NGINX --> SPRING1
    NGINX --> SPRING2
    SPRING1 --> PG
    SPRING1 --> REDIS
    SPRING2 --> PG
    SPRING2 --> REDIS
```

App1과 App2는 같은 `sg-app` 보안 그룹에 속하고, PostgreSQL과 Redis는 보안 그룹 참조로만 열립니다.
공개 인바운드는 App1의 443 하나뿐이며 기본값은 닫힘입니다. SSH 22는 어느 호스트에서도 열지 않습니다.

## 수명주기

한 번의 검증은 인프라 생성부터 잔존 확인까지가 한 묶음입니다. 증거를 회수하고 검증하기 전에는
teardown이 진행되지 않도록 러너가 막습니다.

```mermaid
flowchart TD
    TF["Terraform apply<br/>VPC · EC2 · EBS · EIP · IAM · CloudWatch"]
    CI["cloud-init<br/>SSM 준비 · 데이터 볼륨 마운트"]
    ANS["Ansible over SSM<br/>Docker · CloudWatch Agent · k6"]
    DEP["deploy<br/>release SHA의 Compose 4개 · digest 고정"]
    OBS["관측 · 측정<br/>metric · 정제 log · alarm · k6"]
    EV["evidence 회수<br/>manifest · raw 응답 · collector 판정"]
    GATE{"evidence VALID<br/>cleanup 확인?"}
    TD["destroy<br/>리소스 삭제 후 잔존 재조회"]
    HOLD["teardown 차단<br/>결과와 주입 로그 보존"]

    TF --> CI --> ANS --> DEP --> OBS --> EV --> GATE
    GATE -->|예| TD
    GATE -->|아니오| HOLD
```

Terraform은 AWS 리소스만 만듭니다. 호스트 안의 설정은 cloud-init과 Ansible이 나눠 갖고, Ansible은
SSH가 아니라 SSM과 EC2 인스턴스 ID로 접속합니다. 이미지 빌드·게시와 부하 시나리오·fixture는 공개 앱
저장소 [bamsongi-club/albam-mate](https://github.com/bamsongi-club/albam-mate)가 소유합니다.

`terraform apply`를 직접 실행하면 Ansible 단계는 돌지 않습니다. `run.sh apply`와 `run.sh rebase`만
인프라 적용 후 배포까지 이어집니다.

## 코드 지도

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
cloud-init/                     # SSM 준비와 데이터 볼륨 마운트
ansible/                        # SSM 기반 Docker 설치, Compose 배포, k6 실행
scripts/                        # 운영 CLI, evidence collector, 계약 테스트
run.sh                          # up / deploy / loadtest / ops / destroy 진입점
run-auth-notification.sh        # 인증·알림 A/B 캠페인 러너
```

## 스택 격리

`stack_id` 하나가 리소스 이름, 태그, 원격 state key, SSM 파라미터 경로, CloudWatch 이름을 모두
결정합니다. 팀원이 각자 다른 `stack_id`를 쓰면 같은 계정 안에서도 서로 간섭하지 않습니다.

`stack_id`는 `^[a-z0-9][a-z0-9-]{2,27}$`를 만족해야 합니다. 이 스냅샷의 예시 값은 `reference-demo`와
`reference-notification`입니다.

## 이어서 읽기

- [설계 판단과 한계](DESIGN_DECISIONS.md): ALB·NAT·ASG를 뺀 이유와 그 대가
- [OPS-02 사례](OPS02_CASE_STUDY.md): 이 구조에서 실제로 측정한 회차
- [운영 CLI](OPERATIONS_CLI.md): 스택을 계획 종료하고 다시 올리는 절차
- [저장소 홈](../README.md): 배포 절차와 검증 범위
