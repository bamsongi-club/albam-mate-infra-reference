# P1 Ansible

Terraform이 만든 EC2 4대를 Systems Manager(SSM)로 설정한다. SSH와 고정 호스트 IP를 인벤토리에 사용하지 않는다.

현재 플레이북의 범위는 다음과 같다.

- 네 EC2에 Docker와 Docker Compose v2 플러그인을 설치하고 서비스를 활성화한다.
- `/etc/albam-mate`, `/opt/albam-mate` 디렉터리를 준비한다.
- cloud-init이 만든 노드 식별 파일과 PostgreSQL·Redis 데이터 마운트를 확인한다.
- 다섯 EC2에 10초 host metric용 CloudWatch Agent를 구성한다.
- 네 target EC2에 release-scoped OPS-02 host/container/DB gauge를 구성하고 App1 Nginx timing을
  raw upstream 주소 없이 App1·App2 role로 정제한다.
- 전용 부하 발생기에 checksum이 고정된 k6를 설치한다.
- 앱 저장소 release SHA의 Compose bundle을 PostgreSQL → Redis → App2 → App1 순으로 배포한다.
- 실행별 IP-SAN 인증서를 만들고 CA 공개 인증서를 부하 발생기에서만 신뢰한다.

비밀값은 Terraform이나 inventory에 넣지 않고 EC2 역할이 실행별 SSM SecureString 경로에서 읽는다. fixture와 부하 시나리오는 앱 저장소가 소유한다.

## 역할 경계

| 도구 | 담당 범위 |
| --- | --- |
| Terraform | VPC, EC2, EBS, IAM, 보안 그룹, private DNS, Ansible 임시 전송 버킷 |
| cloud-init | 최초 부팅 시 SSM Agent 시작, 노드 식별 파일 생성, 데이터 EBS 포맷·마운트 |
| Ansible | SSM 연결 후 Docker·Docker Compose v2 설치, 공통 디렉터리 준비, 호스트 상태 검증 |

Terraform의 `apply`가 Ansible을 자동 실행하지 않는다. 인프라 생성 실패와 호스트 설정 실패를 분리하고, 생성된 인벤토리를 검토한 다음 플레이북을 실행한다.

## 제어 노드 사전 조건

Ansible 제어 노드는 Linux 환경을 사용한다. Windows에서는 WSL 또는 Linux 컨테이너에서 플레이북을 실행한다.

- `ansible-core`
- Python용 `boto3`, `botocore`
- AWS Session Manager plugin
- `amazon.aws` collection
- 대상 계정의 짧은 수명 AWS SSO 자격 증명

collection은 이 디렉터리에서 설치한다.

```bash
ansible-galaxy collection install -r requirements.yml
```

실행 주체에는 최소한 EC2 조회, SSM 세션 시작·재개·종료와 Ansible 전송 버킷의 객체 조회·생성·삭제 권한이 필요하다. EC2 인스턴스는 기존 `AmazonSSMManagedInstanceCore` instance profile을 사용한다.

## 인벤토리 생성

보통은 `./run.sh deploy`가 Terraform output에서 `.run/inventory.yml`을 만들어 주므로 직접 만들 일은 없다. 인벤토리만 따로 보려면 저장소 루트에서 실행한다.

```bash
terraform -chdir=stacks/aws/p1 output -raw ansible_inventory_yaml > .run/inventory.yml
```

생성 파일에는 EC2 인스턴스 ID, 리전, 임시 전송 버킷 이름만 들어가며 Git에 커밋하지 않는다. 값은 현재 Terraform state에서 다시 생성할 수 있다.

## 검토와 실행

Linux 제어 노드에서 `ansible/` 디렉터리로 이동해 다음 순서로 실행한다.

```bash
ansible-inventory --graph
ansible-playbook playbooks/site.yml --syntax-check
ansible-playbook playbooks/site.yml --check
ansible-playbook playbooks/site.yml
```

`--check`도 접속과 일부 상태 조회를 수행하므로 AWS 권한과 SSM 연결이 필요하다. Docker Compose 다운로드와 checksum은 기존 `/tmp` 경로에서 검증하고, 아직 설치되지 않은 Docker 서비스 시작은 실제 실행까지 미룬다. 첫 실제 실행 전에는 `inventories/generated/p1.yml`의 계정·리전·인스턴스 ID를 확인한다.

## S3 전송 버킷

`amazon.aws.aws_ssm` 연결 플러그인은 명령과 파일을 전달할 때 S3를 사용한다. 이 때문에 Terraform이 state 버킷과 별도인 전용 버킷을 만든다.

- 모든 공개 접근 차단
- S3 관리형 AES-256 암호화
- 객체 1일 후 만료
- 버전 관리 미사용
- stack 폐기 시 임시 객체와 함께 제거

정상 실행에서는 플러그인이 객체를 지우지만, 중단된 실행이 남긴 객체도 수명 주기로 정리한다. 이 버킷에는 state, 비밀값 또는 장기 보관 파일을 넣지 않는다.
