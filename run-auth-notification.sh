#!/usr/bin/env bash
# 성능 테스트 스택 실행기. macOS / Linux / Git Bash(Windows) 공통.
#
#   ./run-auth-notification.sh up                        인프라 생성
#   ./run-auth-notification.sh secrets [--defaults]      앱 비밀값을 SSM 에 생성 (최초 1회)
#   ./run-auth-notification.sh deploy [contract|performance]  Compose 배포
#   ./run-auth-notification.sh loadtest <scenario>       고정 SHA의 fixture·k6 실행 후 결과 회수
#   ./run-auth-notification.sh campaign <auth|notification|fanout>  재개 가능한 공식 campaign
#   ./run-auth-notification.sh down                      전부 삭제
#   ./run-auth-notification.sh status                    현재 상태
#
# 설정은 두 파일. stacks/aws/p1/terraform.tfvars 가 인프라,
# perf.env 가 애플리케이션 이미지와 k6.

set -euo pipefail

# Git Bash(MSYS)는 "/"로 시작하는 인자와 환경 변수를 Windows 경로로 바꿔버린다.
# SSM 경로가 "/albam-mate/..." 라 그대로 두면 망가진다. macOS/Linux 에서는 무해하다.
export MSYS_NO_PATHCONV=1
export MSYS2_ARG_CONV_EXCL='*'

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STACK_DIR="$REPO_ROOT/stacks/aws/p1"
WORK_DIR="$REPO_ROOT/.run"
BUNDLE_DIR="$WORK_DIR/bundle"
LOAD_TEST_BUNDLE_DIR="$WORK_DIR/loadtest"
APP_LOAD_TEST_DIR="load-tests/k6/jiho"
ANSIBLE_IMAGE="albam-mate-infra-ansible:2.19.5"

die() { echo "오류: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 이 필요합니다."; }

# Git Bash 의 /tmp 는 Windows 용 aws.exe 가 못 읽는다. 네이티브 경로로 바꿔준다.
host_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}

load_env() {
  local env_file="$REPO_ROOT/perf.env"
  [ -f "$env_file" ] || die "perf.env 가 없습니다. perf.env.example 을 복사해서 채우세요."
  # shellcheck disable=SC1090
  set -a; . "$env_file"; set +a
  APP_REPO="${APP_REPO_OVERRIDE:-${APP_REPO:-}}"
  for v in APP_REPO RELEASE_SHA IMAGE_NAMESPACE BACKEND_IMAGE WEB_IMAGE \
           POSTGRES_IMAGE REDIS_IMAGE K6_VERSION K6_SHA256 AWS_PROFILE AWS_REGION; do
    [ -n "${!v:-}" ] || die "perf.env 에 $v 가 비어 있습니다."
  done

  # 태그는 같은 이름이 다른 내용을 가리킬 수 있어 팀원 간 결과 비교가 깨진다.
  # 네 이미지 모두 digest 로 고정한다.
  for v in BACKEND_IMAGE WEB_IMAGE POSTGRES_IMAGE REDIS_IMAGE; do
    case "${!v}" in
      *@sha256:*) ;;
      *) die "perf.env 의 $v 는 태그가 아니라 digest 여야 합니다: ${!v}" ;;
    esac
    local digest="${!v##*@sha256:}"
    case "$digest" in
      *[!0-9a-f]* | "") die "perf.env 의 $v digest 가 64자리 소문자 16진수가 아닙니다: sha256:$digest" ;;
    esac
    [ "${#digest}" -eq 64 ] \
      || die "perf.env 의 $v digest 길이가 ${#digest}자입니다(64자여야 함): sha256:$digest"
  done

  # release SHA 도 40자리 전체여야 한다. compose_deployment 롤이 같은 걸 요구한다.
  case "$RELEASE_SHA" in
    *[!0-9a-f]* | "") die "perf.env 의 RELEASE_SHA 는 40자리 소문자 16진수여야 합니다: $RELEASE_SHA" ;;
  esac
  [ "${#RELEASE_SHA}" -eq 40 ] \
    || die "perf.env 의 RELEASE_SHA 가 ${#RELEASE_SHA}자입니다(40자 전체 SHA 여야 함)."

  # k6 아카이브 체크섬도 같은 이유로 고정한다.
  case "$K6_SHA256" in
    *[!0-9a-f]* | "") die "perf.env 의 K6_SHA256 은 64자리 소문자 16진수여야 합니다." ;;
  esac
  [ "${#K6_SHA256}" -eq 64 ] || die "perf.env 의 K6_SHA256 이 ${#K6_SHA256}자입니다(64자여야 함)."

  SPRING_MEMORY_LIMIT="${SPRING_MEMORY_LIMIT:-512m}"
  case "$SPRING_MEMORY_LIMIT" in
    512m | 1g) ;;
    *) die "SPRING_MEMORY_LIMIT는 512m 또는 1g 여야 합니다: $SPRING_MEMORY_LIMIT" ;;
  esac

  export AWS_PROFILE AWS_REGION
}

tf() { terraform -chdir="$(host_path "$STACK_DIR")" "$@"; }

# terraform.tfvars 에서 값을 하나 읽는다. secrets 는 스택을 올리기 전에도
# 실행할 수 있어야 해서 terraform output 대신 파일을 본다.
tfvar() {
  local key="$1" v
  v="$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*\"\([^\"]*\)\".*/\1/p" \
        "$STACK_DIR/terraform.tfvars" | head -1)"
  [ -n "$v" ] || die "terraform.tfvars 에서 $key 를 찾을 수 없습니다."
  echo "$v"
}

tf_init() {
  [ -f "$STACK_DIR/backend.hcl" ] || die "stacks/aws/p1/backend.hcl 이 없습니다. backend.hcl.example 을 복사하세요."
  [ -f "$STACK_DIR/terraform.tfvars" ] || die "stacks/aws/p1/terraform.tfvars 가 없습니다. terraform.tfvars.example 을 복사하세요."
  tf init -reconfigure -backend-config=backend.hcl >/dev/null
}

verify_perf_state_reset_guard() {
  need aws
  local stack_id rows count=0 instance_id environment tagged_stack
  stack_id="$(tf output -raw stack_id)"
  [ "${PERF_STATE_RESET_ACK:-}" = "$stack_id" ] \
    || die "용량 Run의 상태 초기화에는 PERF_STATE_RESET_ACK=$stack_id 가 필요합니다."

  rows="$(aws ec2 describe-instances \
    --filters "Name=tag:StackId,Values=$stack_id" "Name=instance-state-name,Values=running" \
    --query 'Reservations[].Instances[].[InstanceId,Tags[?Key==`Environment`].Value|[0],Tags[?Key==`StackId`].Value|[0]]' \
    --output text | tr -d '\r')" \
    || die "성능 스택 태그 조회에 실패했습니다: $stack_id"

  while IFS=$'\t' read -r instance_id environment tagged_stack; do
    [ -n "$instance_id" ] || continue
    [ "$environment" = "perf" ] \
      || die "초기화 대상 $instance_id 의 Environment 태그가 perf가 아닙니다: $environment"
    [ "$tagged_stack" = "$stack_id" ] \
      || die "초기화 대상 $instance_id 의 StackId 태그가 다릅니다: $tagged_stack"
    count=$((count + 1))
  done <<< "$rows"
  [ "$count" -ge 5 ] \
    || die "App·PostgreSQL·Redis·부하 발생기를 포함한 성능 전용 스택을 확인하지 못했습니다: $count nodes"
}

# 앱 저장소의 정확한 release SHA에서 Compose 파일만 꺼내고, 이미지 digest를
# 고정하는 override 를 생성한다. 앱 저장소는 읽기만 하고 건드리지 않는다.
build_bundle() {
  need git
  local app_repo
  # git 은 Windows 바이너리라 /c/... 를 못 읽는다. 네이티브 경로로 넘긴다.
  app_repo="$(cd "$APP_REPO" 2>/dev/null && pwd)" \
    || die "APP_REPO 경로를 찾을 수 없습니다: $APP_REPO"
  app_repo="$(host_path "$app_repo")"

  git -C "$app_repo" cat-file -e "${RELEASE_SHA}^{commit}" 2>/dev/null \
    || die "앱 저장소($app_repo)에 해당 커밋이 없습니다: $RELEASE_SHA"

  rm -rf "$BUNDLE_DIR"; mkdir -p "$BUNDLE_DIR/overrides"
  git -C "$app_repo" archive --format=tar "$RELEASE_SHA" -- \
    compose.production.yml compose.app2.yml compose.db.yml compose.redis.yml \
    | tar -x -C "$BUNDLE_DIR"

  # start_period 는 t4g.micro 대응이다. 앱 기본값 90s + retries 12 x 10s = 210초가
  # 한계인데 이 인스턴스에서는 기동에 212초가 걸려 간발의 차로 unhealthy 로
  # 판정됐다. 인스턴스 타입은 인프라가 정하므로 여유도 여기서 준다.
  local spring_override
  spring_override=$(printf '    environment:\n      SERVER_TOMCAT_THREADS_MAX: ${SERVER_TOMCAT_THREADS_MAX:-200}\n    mem_limit: %s\n    healthcheck:\n      start_period: 300s\n' "$SPRING_MEMORY_LIMIT")

  { printf 'services:\n  spring:\n    image: %s\n' "$BACKEND_IMAGE"
    printf '%s\n' "$spring_override"
    printf '  web:\n    image: %s\n' "$WEB_IMAGE"
  } > "$BUNDLE_DIR/overrides/compose.production.override.yml"

  { printf 'services:\n  spring:\n    image: %s\n' "$BACKEND_IMAGE"
    printf '%s\n' "$spring_override"
  } > "$BUNDLE_DIR/overrides/compose.app2.override.yml"
  printf 'services:\n  postgres:\n    image: %s\n' \
    "$POSTGRES_IMAGE" > "$BUNDLE_DIR/overrides/compose.db.override.yml"
  printf 'services:\n  redis:\n    image: %s\n' \
    "$REDIS_IMAGE" > "$BUNDLE_DIR/overrides/compose.redis.override.yml"
}

# 앱 저장소의 정확한 release SHA에서 fixture와 k6 모듈 전체를 꺼낸다.
# 배포 이미지와 시나리오가 다른 커밋을 가리키는 실행은 허용하지 않는다.
build_loadtest_bundle() {
  need git
  local scenario="$1" app_repo
  app_repo="$(cd "$APP_REPO" 2>/dev/null && pwd)" \
    || die "APP_REPO 경로를 찾을 수 없습니다: $APP_REPO"
  app_repo="$(host_path "$app_repo")"

  git -C "$app_repo" cat-file -e "${RELEASE_SHA}^{commit}" 2>/dev/null \
    || die "앱 저장소($app_repo)에 해당 커밋이 없습니다: $RELEASE_SHA"
  git -C "$app_repo" cat-file -e "${RELEASE_SHA}:${APP_LOAD_TEST_DIR}/${scenario}.js" 2>/dev/null \
    || die "release SHA에 시나리오가 없습니다: ${APP_LOAD_TEST_DIR}/${scenario}.js ($RELEASE_SHA)"
  git -C "$app_repo" cat-file -e "${RELEASE_SHA}:${APP_LOAD_TEST_DIR}/fixtures/users.sql" 2>/dev/null \
    || die "release SHA에 사용자 fixture가 없습니다: ${APP_LOAD_TEST_DIR}/fixtures/users.sql ($RELEASE_SHA)"
  case "$scenario" in
    mixed-load-capacity | notification-polling-capacity | redis-session-diagnostic)
      git -C "$app_repo" cat-file -e "${RELEASE_SHA}:${APP_LOAD_TEST_DIR}/fixtures/notification-backlog.sql" 2>/dev/null \
        || die "release SHA에 알림 백로그 fixture가 없습니다: ${APP_LOAD_TEST_DIR}/fixtures/notification-backlog.sql ($RELEASE_SHA)"
      ;;
  esac

  rm -rf "$LOAD_TEST_BUNDLE_DIR"
  mkdir -p "$LOAD_TEST_BUNDLE_DIR"
  git -C "$app_repo" archive --format=tar "$RELEASE_SHA" -- "$APP_LOAD_TEST_DIR" \
    | tar -x -C "$LOAD_TEST_BUNDLE_DIR"
}

require_uint_range() {
  local name="$1" value="$2" minimum="$3" maximum="$4"
  case "$value" in
    *[!0-9]* | "") die "$name 은(는) $minimum 이상 $maximum 이하의 정수여야 합니다: $value" ;;
  esac
  [ "$value" -ge "$minimum" ] && [ "$value" -le "$maximum" ] \
    || die "$name 은(는) $minimum 이상 $maximum 이하의 정수여야 합니다: $value"
}

require_capacity_multiplier() {
  local value="$1"
  case "$value" in
    0.5 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10) ;;
    *) die "MIXED_LOAD_MULTIPLIER는 0.5 또는 1부터 10까지의 정수여야 합니다: $value" ;;
  esac
}

# Terraform 출력으로 Ansible 인벤토리와 변수를 만든다.
# jq 없이 terraform output -raw 만 쓴다. 팀원이 추가로 설치할 게 없도록.
write_ansible_inputs() {
  mkdir -p "$WORK_DIR"
  tf output -raw ansible_inventory_yaml > "$WORK_DIR/inventory.yml"

  local zone stack_id
  zone="$(tf output -raw internal_zone_name)"
  stack_id="$(tf output -raw stack_id)"

  # 값에 작은따옴표가 들어갈 일이 없는 항목들이라 단순 인용으로 충분하다.
  cat > "$WORK_DIR/vars.yml" <<EOF
deployment_bundle_dir: '/runner/project/.run/bundle'
results_dir: '/runner/project/.run/results'
deployment_profile: '${DEPLOYMENT_PROFILE:-contract}'
release_sha: '$RELEASE_SHA'
aws_region: '$AWS_REGION'
ecr_registry: '${IMAGE_NAMESPACE%%/*}'
image_namespace: '$IMAGE_NAMESPACE'
ssm_parameter_prefix: '$(tf output -raw ssm_parameter_prefix)'
backend_image: '$BACKEND_IMAGE'
web_image: '$WEB_IMAGE'
postgres_image: '$POSTGRES_IMAGE'
redis_image: '$REDIS_IMAGE'
postgres_host: 'postgres.$zone'
redis_host: 'redis.$zone'
app2_host: 'app-b.$zone'
app1_public_ip: '$(tf output -raw nginx_public_ip)'
target_https_url: '$(tf output -raw target_https_url)'
load_test_access_enabled: $(tf output -raw load_test_access_enabled)
external_access_enabled: $(tf output -raw external_access_enabled)
albam_mate_stack_id: '$stack_id'
k6_version: '$K6_VERSION'
k6_archive_sha256: '$K6_SHA256'
load_test_bundle_dir: '/runner/project/.run/loadtest/${APP_LOAD_TEST_DIR}'
load_test_run_id: '${LOAD_TEST_RUN_ID:-unset}'
load_test_scenario_file: '${LOAD_TEST_SCENARIO_FILE:-unset}'
load_test_user_count: ${LOAD_TEST_USER_COUNT:-100}
load_test_notification_backlog_enabled: ${LOAD_TEST_NOTIFICATION_BACKLOG_ENABLED:-false}
load_test_notification_backlog_room_count: ${NOTIFICATION_BACKLOG_ROOM_COUNT:-10}
load_test_notification_backlog_per_user: ${NOTIFICATION_BACKLOG_PER_USER:-300}
load_test_notification_backlog_unread_percent: ${NOTIFICATION_BACKLOG_UNREAD_PERCENT:-5}
load_test_state_reset_enabled: ${LOAD_TEST_STATE_RESET_ENABLED:-false}
performance_state_reset_ack: '${PERF_STATE_RESET_ACK:-}'
load_test_environment:
  AUTH_CASE: '${AUTH_CASE:-correct}'
  RATE_LIMIT_CASE: '${RATE_LIMIT_CASE:-signup}'
  CAPACITY_PROFILE_ACK: '${CAPACITY_PROFILE_ACK:-}'
  LOAD_TEST_USER_COUNT: '${LOAD_TEST_USER_COUNT:-100}'
  AUTH_CAPACITY_CASE: '${AUTH_CAPACITY_CASE:-correct}'
  AUTH_CAPACITY_RATE: '${AUTH_CAPACITY_RATE:-1}'
  AUTH_CAPACITY_DURATION_SECONDS: '${AUTH_CAPACITY_DURATION_SECONDS:-180}'
  AUTH_CAPACITY_PRE_ALLOCATED_VUS: '${AUTH_CAPACITY_PRE_ALLOCATED_VUS:-20}'
  AUTH_CAPACITY_MAX_VUS: '${AUTH_CAPACITY_MAX_VUS:-100}'
  REDIS_DIAGNOSTIC_MODE: '${REDIS_DIAGNOSTIC_MODE:-authenticated-session}'
  MIXED_LOAD_MULTIPLIER: '${MIXED_LOAD_MULTIPLIER:-1}'
  MIXED_HALF_SCALE_ACK: '${MIXED_HALF_SCALE_ACK:-}'
  MIXED_EVENT_MAX_VUS: '${MIXED_EVENT_MAX_VUS:-20}'
  NOTIFICATION_CONTRACT_EVENT_COUNT: '${NOTIFICATION_CONTRACT_EVENT_COUNT:-10}'
  NOTIFICATION_CONTRACT_POLL_INTERVAL_MS: '${NOTIFICATION_CONTRACT_POLL_INTERVAL_MS:-1000}'
  NOTIFICATION_CONTRACT_TIMEOUT_SECONDS: '${NOTIFICATION_CONTRACT_TIMEOUT_SECONDS:-120}'
  NOTIFICATION_POLLING_VUS: '${NOTIFICATION_POLLING_VUS:-20}'
  NOTIFICATION_POLLING_DURATION_SECONDS: '${NOTIFICATION_POLLING_DURATION_SECONDS:-120}'
  NOTIFICATION_POLLING_INTERVAL_SECONDS: '${NOTIFICATION_POLLING_INTERVAL_SECONDS:-10}'
  NOTIFICATION_PANEL_OPEN_PERCENT: '${NOTIFICATION_PANEL_OPEN_PERCENT:-10}'
  NOTIFICATION_FANOUT_RECIPIENTS: '${NOTIFICATION_FANOUT_RECIPIENTS:-5}'
  NOTIFICATION_FANOUT_EVENT_COUNT: '${NOTIFICATION_FANOUT_EVENT_COUNT:-100}'
  NOTIFICATION_FANOUT_POLL_INTERVAL_MS: '${NOTIFICATION_FANOUT_POLL_INTERVAL_MS:-1000}'
  NOTIFICATION_FANOUT_TIMEOUT_SECONDS: '${NOTIFICATION_FANOUT_TIMEOUT_SECONDS:-300}'
  OPS02_PHASE: '${OPS02_PHASE:-}'
  ALBAM_MATE_RELEASE: '${ALBAM_MATE_RELEASE:-}'
  OPS02_RATE: '${OPS02_RATE:-1}'
  OPS02_DURATION_SECONDS: '${OPS02_DURATION_SECONDS:-120}'
  OPS02_PRE_ALLOCATED_VUS: '${OPS02_PRE_ALLOCATED_VUS:-10}'
  OPS02_MAX_VUS: '${OPS02_MAX_VUS:-50}'
EOF
}

ansible_image() {
  need docker
  docker image inspect "$ANSIBLE_IMAGE" >/dev/null 2>&1 && return
  echo "Ansible 제어 이미지를 빌드합니다..."
  docker build -q -f "$(host_path "$REPO_ROOT/ansible/control/Dockerfile")" \
    -t "$ANSIBLE_IMAGE" "$(host_path "$REPO_ROOT/ansible")" >/dev/null
}

play() {
  local playbook="$1"; shift
  ansible_image
  local aws_dir="${HOME}/.aws"
  local -a aws_auth_args=()
  [ -d "$aws_dir" ] || die "AWS 설정 디렉터리가 없습니다: $aws_dir"
  if [ -n "${AWS_ACCESS_KEY_ID:-}" ]; then
    for name in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN; do
      [ -n "${!name:-}" ] && aws_auth_args+=( -e "$name" )
    done
  else
    aws_auth_args+=( -e "AWS_PROFILE=$AWS_PROFILE" )
  fi
  docker run --rm \
    -v "$(host_path "$REPO_ROOT"):/runner/project" \
    -v "$(host_path "$aws_dir"):/root/.aws:ro" \
    "${aws_auth_args[@]}" \
    -e "AWS_REGION=$AWS_REGION" \
    -e ANSIBLE_CONFIG=/runner/project/ansible/ansible.cfg \
    -e ANSIBLE_ROLES_PATH=/runner/project/ansible/roles \
    "$ANSIBLE_IMAGE" \
    ansible-playbook -i /runner/project/.run/inventory.yml "playbooks/$playbook" \
      -e @/runner/project/.run/vars.yml "$@"
}

# 앱이 SSM SecureString 으로 읽는 값들. compose_deployment 롤이
# ssm_parameter_prefix 아래를 통째로 읽어 환경 변수로 만든다.
SECRET_NAMES="ALBAM_MATE_DB_NAME ALBAM_MATE_DB_USER ALBAM_MATE_DB_PASSWORD
ALBAM_MATE_GOOGLE_OAUTH_CLIENT_ID ALBAM_MATE_GOOGLE_OAUTH_CLIENT_SECRET
ALBAM_MATE_NAVER_OAUTH_CLIENT_ID ALBAM_MATE_NAVER_OAUTH_CLIENT_SECRET
ALBAM_MATE_KAKAO_OAUTH_CLIENT_ID ALBAM_MATE_KAKAO_OAUTH_CLIENT_SECRET"

put_secret() {
  local name="$1" value="$2" tmp
  mkdir -p "$WORK_DIR"
  tmp="$(mktemp "$WORK_DIR/.secret.XXXXXX")"; chmod 600 "$tmp"
  # 값을 명령행 인자로 넘기면 ps 에 노출된다. 파일로 넘기고 바로 지운다.
  SECRET_NAME="$name" SECRET_VALUE="$value" python3 -c \
    'import json,os,sys; json.dump({"Name":os.environ["SECRET_NAME"],"Type":"SecureString","Overwrite":True,"Value":os.environ["SECRET_VALUE"]}, sys.stdout)' \
    > "$tmp"
  aws ssm put-parameter --cli-input-json "file://$(host_path "$tmp")" \
    --output text --query Version >/dev/null
  rm -f "$tmp"
}

cmd_secrets() {
  need aws; need python3
  load_env
  local prefix defaults_only=""
  prefix="$(tfvar ssm_parameter_prefix)"
  [ "${1:-}" = "--defaults" ] && defaults_only=1

  echo "SSM 비밀값을 $prefix 아래에 만든다."
  if [ -n "$defaults_only" ]; then
    echo "--defaults: 입력 없이 기본값으로 채운다. OAuth 는 미설정으로 둔다."
  else
    echo "Enter 만 치면 그 값은 건너뛴다 (이미 있으면 그대로 유지)."
    echo "OAuth 값을 비워두면 소셜 로그인만 안 되고 앱은 정상 기동한다."
  fi
  echo

  local existing
  if ! existing="$(aws ssm get-parameters-by-path --path "$prefix" --recursive \
                    --query 'Parameters[].Name' --output text \
                  | tr -s '[:space:]' ' ')"; then
    die "$prefix 아래 SSM 비밀값 목록 조회에 실패했습니다. AWS 인증과 권한을 확인하세요."
  fi

  for name in $SECRET_NAMES; do
    local full="$prefix/$name" have="" value=""
    case " $existing " in *" $full "*) have="(이미 있음)" ;; esac

    if [ "$name" = "ALBAM_MATE_DB_PASSWORD" ] && [ -z "$have" ]; then
      # head 를 뒤에 두면 tr 이 SIGPIPE 로 죽고 pipefail 이 스크립트를 끝낸다.
      # 앞에서 고정량을 읽고 뒤 단계들이 입력을 끝까지 소비하게 한다.
      value="$(head -c 512 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9' | cut -c1-32)"
      [ "${#value}" -eq 32 ] || die "비밀번호 생성에 실패했습니다."
      put_secret "$full" "$value"
      echo "  $name 자동 생성함 (32자 무작위)"
      continue
    fi

    if [ -n "$defaults_only" ]; then
      [ -n "$have" ] && { echo "  $name 유지"; continue; }
      value=""
    else
      printf '  %s %s: ' "$name" "$have"
      # Git Bash 에서는 /dev/tty 가 보이지만 열리지 않을 수 있어 실제로 열어 본다.
      if { : < /dev/tty; } 2>/dev/null; then
        read -rs value < /dev/tty || value=""
      else
        read -rs value || value=""
      fi
      echo
    fi
    if [ -z "$value" ]; then
      if [ -n "$have" ]; then continue; fi
      case "$name" in
        ALBAM_MATE_DB_NAME) value="albam_mate" ;;
        ALBAM_MATE_DB_USER) value="albam_mate" ;;
        *) value="unset" ;;   # OAuth 미설정 표시. 앱은 뜨고 소셜 로그인만 막힌다.
      esac
      echo "    → 기본값 사용"
    fi
    put_secret "$full" "$value"
  done

  echo
  echo "완료. 확인: aws ssm get-parameters-by-path --path $prefix --recursive --query 'Parameters[].Name'"
}

cmd_up() {
  need terraform
  load_env; tf_init
  tf apply
  echo "완료. 다음은 ./run-auth-notification.sh deploy"
}

cmd_deploy() {
  need terraform; need aws
  load_env; tf_init
  DEPLOYMENT_PROFILE="${1:-contract}"
  case "$DEPLOYMENT_PROFILE" in
    contract | performance) ;;
    *) die "배포 프로파일은 contract 또는 performance 여야 합니다: $DEPLOYMENT_PROFILE" ;;
  esac

  # 비밀값이 없으면 앱이 DB 비밀번호 없이 뜨다가 실패한다. 개수가 아니라
  # 필수 이름이 실제로 있는지 확인한다. 개수만 보면 중간에 끊긴 secrets 실행을
  # 통과시켜 버린다.
  local prefix present missing=""
  prefix="$(tfvar ssm_parameter_prefix)"
  # --output text 는 탭으로 구분하므로 공백으로 정규화해야 매칭된다.
  if ! present="$(aws ssm get-parameters-by-path --path "$prefix" --recursive \
                   --query 'Parameters[].Name' --output text \
                 | tr -s '[:space:]' ' ')"; then
    die "$prefix 아래 SSM 비밀값 목록 조회에 실패했습니다. AWS 인증과 권한을 확인하세요."
  fi
  for name in ALBAM_MATE_DB_NAME ALBAM_MATE_DB_USER ALBAM_MATE_DB_PASSWORD; do
    case " $present " in *" $prefix/$name "*) ;; *) missing="$missing $name" ;; esac
  done
  [ -z "$missing" ] \
    || die "$prefix 아래에 필수 비밀값이 없습니다:$missing. 먼저 ./run-auth-notification.sh secrets 를 실행하세요."

  build_bundle
  write_ansible_inputs

  # 새로 만든 EC2 에는 Docker·Compose·k6 가 없다. site.yml 이 이를 설치하고
  # (bootstrap) CloudWatch Agent 를 붙인 뒤 (monitoring) 준비 상태를 확인한다
  # (verify). 두 번째 배포부터는 Ansible 이 멱등이라 금방 지나간다.
  if [ "${SKIP_SETUP:-}" = "1" ]; then
    echo "SKIP_SETUP=1 이므로 호스트 준비를 건너뜁니다."
  else
    echo "== 호스트 준비 (Docker · Compose · k6 · CloudWatch) =="
    play site.yml
  fi

  echo "== 애플리케이션 배포 =="
  play deploy.yml
  echo "배포 프로파일: $DEPLOYMENT_PROFILE"
  echo
  echo "배포 완료: $(tf output -raw target_https_url)"
  if [ "$(tf output -raw external_access_enabled)" != "true" ]; then
    echo "다만 지금은 외부에서 접속할 수 없다. terraform.tfvars 의"
    echo "public_access_cidrs 를 채우고 ./run-auth-notification.sh up 을 다시 실행하면 열린다."
  else
    echo "인증서가 스택 전용 자체 서명이라 브라우저 경고가 뜬다. 정상이다."
  fi
}

capture_run_source_evidence() {
  local run_dir="$1" patch_file="$1/infra-dirty.patch" head_sha patch_sha dirty repo_root_native run_dir_native
  repo_root_native="$(host_path "$REPO_ROOT")"
  run_dir_native="$(host_path "$run_dir")"
  head_sha="$(git -C "$repo_root_native" rev-parse HEAD)"
  git -C "$repo_root_native" diff --binary --no-ext-diff HEAD > "$patch_file"
  while IFS= read -r untracked_file; do
    [ -n "$untracked_file" ] || continue
    git -C "$repo_root_native" diff --binary --no-index -- /dev/null "$untracked_file" >> "$patch_file" || [ "$?" -eq 1 ]
  done < <(git -C "$repo_root_native" ls-files --others --exclude-standard)
  git -C "$repo_root_native" status --porcelain=v1 --untracked-files=all > "$run_dir/infra-status.txt"
  patch_sha="$(sha256sum "$patch_file" | awk '{print $1}')"
  dirty=false
  [ -s "$run_dir/infra-status.txt" ] && dirty=true
  python3 - "$run_dir_native/infra-source.json" "$head_sha" "$patch_sha" "$dirty" <<'PY'
import json
import sys

path, head, patch_sha, dirty = sys.argv[1:]
with open(path, "w", encoding="utf-8") as output:
    json.dump({
        "head": head,
        "dirty": dirty == "true",
        "dirtyPatchSha256": patch_sha,
        "dirtyPatchFile": "infra-dirty.patch",
        "statusFile": "infra-status.txt",
    }, output, ensure_ascii=False, indent=2, sort_keys=True)
    output.write("\n")
PY
  tf output -json > "$run_dir/terraform-output.json"
}

collect_and_evaluate_run() {
  local run_dir="$1" baseline_args=() evaluation_status=0 repo_root_native run_dir_native baseline_dir_native
  repo_root_native="$(host_path "$REPO_ROOT")"
  run_dir_native="$(host_path "$run_dir")"
  if [ -f "$run_dir/manifest.json" ]; then
    python3 "$repo_root_native/scripts/collect-cloudwatch.py" \
      --run-dir "$run_dir_native" \
      --terraform-output "$run_dir_native/terraform-output.json" \
      --region "$AWS_REGION" \
      || echo "CloudWatch collection failed" > "$run_dir/cloudwatch-error.txt"
  fi
  if [ -n "${BASELINE_RUN_ID:-}" ]; then
    [ -d "$WORK_DIR/results/$BASELINE_RUN_ID" ] \
      || die "BASELINE_RUN_ID 결과를 찾을 수 없습니다: $BASELINE_RUN_ID"
    baseline_dir_native="$(host_path "$WORK_DIR/results/$BASELINE_RUN_ID")"
    baseline_args=(--baseline-dir "$baseline_dir_native")
  fi
  python3 "$repo_root_native/scripts/classify-redis-failures.py" --run-dir "$run_dir_native" \
    || echo "Redis failure classification failed" > "$run_dir/redis-classification-error.txt"
  python3 "$repo_root_native/scripts/evaluate-performance-run.py" \
    --run-dir "$run_dir_native" "${baseline_args[@]}" || evaluation_status=$?
  return "$evaluation_status"
}

cmd_loadtest() {
  local scenario="${1:-}"
  [ -n "$scenario" ] || die "시나리오 이름이 필요합니다. 예: ./run-auth-notification.sh loadtest auth-login-contract"
  case "$scenario" in
    *[!a-z0-9-]* | "") die "시나리오 이름은 영문 소문자, 숫자, 하이픈만 사용할 수 있습니다: $scenario" ;;
  esac
  load_env

  AUTH_CASE="${AUTH_CASE:-correct}"
  RATE_LIMIT_CASE="${RATE_LIMIT_CASE:-signup}"
  CAPACITY_PROFILE_ACK="${CAPACITY_PROFILE_ACK:-}"
  PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}"
  LOAD_TEST_USER_COUNT="${LOAD_TEST_USER_COUNT:-100}"
  AUTH_CAPACITY_CASE="${AUTH_CAPACITY_CASE:-correct}"
  AUTH_CAPACITY_RATE="${AUTH_CAPACITY_RATE:-1}"
  AUTH_CAPACITY_DURATION_SECONDS="${AUTH_CAPACITY_DURATION_SECONDS:-180}"
  AUTH_CAPACITY_PRE_ALLOCATED_VUS="${AUTH_CAPACITY_PRE_ALLOCATED_VUS:-20}"
  AUTH_CAPACITY_MAX_VUS="${AUTH_CAPACITY_MAX_VUS:-100}"
  REDIS_DIAGNOSTIC_MODE="${REDIS_DIAGNOSTIC_MODE:-authenticated-session}"
  MIXED_LOAD_MULTIPLIER="${MIXED_LOAD_MULTIPLIER:-1}"
  MIXED_HALF_SCALE_ACK="${MIXED_HALF_SCALE_ACK:-}"
  MIXED_EVENT_MAX_VUS="${MIXED_EVENT_MAX_VUS:-20}"
  NOTIFICATION_BACKLOG_ROOM_COUNT="${NOTIFICATION_BACKLOG_ROOM_COUNT:-10}"
  NOTIFICATION_BACKLOG_PER_USER="${NOTIFICATION_BACKLOG_PER_USER:-300}"
  NOTIFICATION_BACKLOG_UNREAD_PERCENT="${NOTIFICATION_BACKLOG_UNREAD_PERCENT:-5}"
  LOAD_TEST_NOTIFICATION_BACKLOG_ENABLED=false
  LOAD_TEST_STATE_RESET_ENABLED=false
  DEPLOYMENT_PROFILE=performance
  NOTIFICATION_CONTRACT_EVENT_COUNT="${NOTIFICATION_CONTRACT_EVENT_COUNT:-10}"
  NOTIFICATION_CONTRACT_POLL_INTERVAL_MS="${NOTIFICATION_CONTRACT_POLL_INTERVAL_MS:-1000}"
  NOTIFICATION_CONTRACT_TIMEOUT_SECONDS="${NOTIFICATION_CONTRACT_TIMEOUT_SECONDS:-120}"
  NOTIFICATION_POLLING_VUS="${NOTIFICATION_POLLING_VUS:-20}"
  NOTIFICATION_POLLING_DURATION_SECONDS="${NOTIFICATION_POLLING_DURATION_SECONDS:-120}"
  NOTIFICATION_POLLING_INTERVAL_SECONDS="${NOTIFICATION_POLLING_INTERVAL_SECONDS:-10}"
  NOTIFICATION_PANEL_OPEN_PERCENT="${NOTIFICATION_PANEL_OPEN_PERCENT:-10}"
  NOTIFICATION_FANOUT_RECIPIENTS="${NOTIFICATION_FANOUT_RECIPIENTS:-5}"
  NOTIFICATION_FANOUT_EVENT_COUNT="${NOTIFICATION_FANOUT_EVENT_COUNT:-100}"
  NOTIFICATION_FANOUT_POLL_INTERVAL_MS="${NOTIFICATION_FANOUT_POLL_INTERVAL_MS:-1000}"
  NOTIFICATION_FANOUT_TIMEOUT_SECONDS="${NOTIFICATION_FANOUT_TIMEOUT_SECONDS:-300}"
  OPS02_PHASE="${OPS02_PHASE:-}"
  ALBAM_MATE_RELEASE="${ALBAM_MATE_RELEASE:-}"
  OPS02_RATE="${OPS02_RATE:-1}"
  OPS02_DURATION_SECONDS="${OPS02_DURATION_SECONDS:-120}"
  OPS02_PRE_ALLOCATED_VUS="${OPS02_PRE_ALLOCATED_VUS:-10}"
  OPS02_MAX_VUS="${OPS02_MAX_VUS:-50}"

  case "$AUTH_CASE" in correct | wrong | missing) ;; *) die "AUTH_CASE가 잘못되었습니다: $AUTH_CASE" ;; esac
  case "$RATE_LIMIT_CASE" in signup | login-ip | login-failure-reset | xff) ;; *) die "RATE_LIMIT_CASE가 잘못되었습니다: $RATE_LIMIT_CASE" ;; esac
  case "$AUTH_CAPACITY_CASE" in correct | wrong | missing) ;; *) die "AUTH_CAPACITY_CASE가 잘못되었습니다: $AUTH_CAPACITY_CASE" ;; esac
  case "$REDIS_DIAGNOSTIC_MODE" in public-control | authenticated-session) ;; *) die "REDIS_DIAGNOSTIC_MODE가 잘못되었습니다: $REDIS_DIAGNOSTIC_MODE" ;; esac
  case "$CAPACITY_PROFILE_ACK" in "" | auth-notification-perf-v1) ;; *) die "CAPACITY_PROFILE_ACK가 잘못되었습니다: $CAPACITY_PROFILE_ACK" ;; esac
  require_uint_range AUTH_CAPACITY_RATE "$AUTH_CAPACITY_RATE" 1 1000
  require_uint_range AUTH_CAPACITY_DURATION_SECONDS "$AUTH_CAPACITY_DURATION_SECONDS" 30 3600
  require_uint_range AUTH_CAPACITY_PRE_ALLOCATED_VUS "$AUTH_CAPACITY_PRE_ALLOCATED_VUS" 1 500
  require_uint_range AUTH_CAPACITY_MAX_VUS "$AUTH_CAPACITY_MAX_VUS" 1 500
  require_capacity_multiplier "$MIXED_LOAD_MULTIPLIER"
  require_uint_range MIXED_EVENT_MAX_VUS "$MIXED_EVENT_MAX_VUS" 1 200
  require_uint_range NOTIFICATION_BACKLOG_ROOM_COUNT "$NOTIFICATION_BACKLOG_ROOM_COUNT" 1 1000
  require_uint_range NOTIFICATION_BACKLOG_PER_USER "$NOTIFICATION_BACKLOG_PER_USER" 1 10000
  require_uint_range NOTIFICATION_BACKLOG_UNREAD_PERCENT "$NOTIFICATION_BACKLOG_UNREAD_PERCENT" 0 100
  require_uint_range NOTIFICATION_CONTRACT_EVENT_COUNT "$NOTIFICATION_CONTRACT_EVENT_COUNT" 2 100
  require_uint_range NOTIFICATION_CONTRACT_POLL_INTERVAL_MS "$NOTIFICATION_CONTRACT_POLL_INTERVAL_MS" 100 10000
  require_uint_range NOTIFICATION_CONTRACT_TIMEOUT_SECONDS "$NOTIFICATION_CONTRACT_TIMEOUT_SECONDS" 30 600
  require_uint_range NOTIFICATION_POLLING_VUS "$NOTIFICATION_POLLING_VUS" 1 500
  require_uint_range NOTIFICATION_POLLING_DURATION_SECONDS "$NOTIFICATION_POLLING_DURATION_SECONDS" 30 3600
  require_uint_range NOTIFICATION_POLLING_INTERVAL_SECONDS "$NOTIFICATION_POLLING_INTERVAL_SECONDS" 1 60
  require_uint_range NOTIFICATION_PANEL_OPEN_PERCENT "$NOTIFICATION_PANEL_OPEN_PERCENT" 0 100
  require_uint_range NOTIFICATION_FANOUT_RECIPIENTS "$NOTIFICATION_FANOUT_RECIPIENTS" 1 10
  require_uint_range NOTIFICATION_FANOUT_EVENT_COUNT "$NOTIFICATION_FANOUT_EVENT_COUNT" 1 100
  require_uint_range NOTIFICATION_FANOUT_POLL_INTERVAL_MS "$NOTIFICATION_FANOUT_POLL_INTERVAL_MS" 100 10000
  require_uint_range NOTIFICATION_FANOUT_TIMEOUT_SECONDS "$NOTIFICATION_FANOUT_TIMEOUT_SECONDS" 30 1200
  case "$OPS02_PHASE" in
    "" | baseline | slow-request | db-pool-wait | recovery) ;;
    *) die "OPS02_PHASE가 잘못되었습니다: $OPS02_PHASE" ;;
  esac
  require_uint_range OPS02_RATE "$OPS02_RATE" 1 1000
  require_uint_range OPS02_DURATION_SECONDS "$OPS02_DURATION_SECONDS" 60 900
  require_uint_range OPS02_PRE_ALLOCATED_VUS "$OPS02_PRE_ALLOCATED_VUS" 1 500
  require_uint_range OPS02_MAX_VUS "$OPS02_MAX_VUS" 1 500
  [ "$OPS02_MAX_VUS" -ge "$OPS02_PRE_ALLOCATED_VUS" ] \
    || die "OPS02_MAX_VUS는 OPS02_PRE_ALLOCATED_VUS 이상이어야 합니다."
  case "$scenario" in
    ops02-latency-saturation)
      [ "$CAPACITY_PROFILE_ACK" = "auth-notification-perf-v1" ] \
        || die "$scenario 실행 전 고정 성능 프로파일을 배포하고 CAPACITY_PROFILE_ACK=auth-notification-perf-v1을 지정하세요."
      [ -n "$OPS02_PHASE" ] || die "$scenario 실행에는 OPS02_PHASE가 필요합니다."
      [ "$ALBAM_MATE_RELEASE" = "$RELEASE_SHA" ] \
        || die "ALBAM_MATE_RELEASE는 배포 RELEASE_SHA와 정확히 같아야 합니다."
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 2 500
      ;;
    redis-session-diagnostic)
      [ "$CAPACITY_PROFILE_ACK" = "auth-notification-perf-v1" ] \
        || die "$scenario 실행 전 고정 성능 프로파일을 배포하고 CAPACITY_PROFILE_ACK=auth-notification-perf-v1을 지정하세요."
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 150 500
      LOAD_TEST_NOTIFICATION_BACKLOG_ENABLED=true
      LOAD_TEST_STATE_RESET_ENABLED=true
      ;;
    mixed-load-capacity)
      [ "$CAPACITY_PROFILE_ACK" = "auth-notification-perf-v1" ] \
        || die "$scenario 실행 전 고정 성능 프로파일을 배포하고 CAPACITY_PROFILE_ACK=auth-notification-perf-v1을 지정하세요."
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 2 20000
      local mixed_online_sessions mixed_required_users
      if [ "$MIXED_LOAD_MULTIPLIER" = "0.5" ]; then
        case "$MIXED_HALF_SCALE_ACK" in
          fixed-sequence | one-x-failed) ;;
          *) die "0.5x는 공식 고정 순서의 MIXED_HALF_SCALE_ACK=fixed-sequence 또는 1x 실패 뒤 one-x-failed로만 실행할 수 있습니다." ;;
        esac
        mixed_online_sessions=150
      else
        mixed_online_sessions=$((300 * MIXED_LOAD_MULTIPLIER))
      fi
      mixed_required_users="$(((mixed_online_sessions + MIXED_EVENT_MAX_VUS) * 2))"
      [ "$LOAD_TEST_USER_COUNT" -ge "$mixed_required_users" ] \
        || die "LOAD_TEST_USER_COUNT는 ${MIXED_LOAD_MULTIPLIER}x 혼합 부하에 필요한 ${mixed_required_users} 이상이어야 합니다."
      LOAD_TEST_NOTIFICATION_BACKLOG_ENABLED=true
      LOAD_TEST_STATE_RESET_ENABLED=true
      ;;
    auth-capacity)
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 2 500
      [ "$CAPACITY_PROFILE_ACK" = "auth-notification-perf-v1" ] \
        || die "$scenario 실행 전 고정 성능 프로파일을 배포하고 CAPACITY_PROFILE_ACK=auth-notification-perf-v1을 지정하세요."
      [ "$AUTH_CAPACITY_MAX_VUS" -ge "$AUTH_CAPACITY_PRE_ALLOCATED_VUS" ] \
        || die "AUTH_CAPACITY_MAX_VUS는 PRE_ALLOCATED_VUS 이상이어야 합니다."
      [ "$LOAD_TEST_USER_COUNT" -ge "$AUTH_CAPACITY_MAX_VUS" ] \
        || die "LOAD_TEST_USER_COUNT는 AUTH_CAPACITY_MAX_VUS 이상이어야 합니다."
      LOAD_TEST_STATE_RESET_ENABLED=true
      ;;
    notification-polling-capacity)
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 2 500
      [ "$CAPACITY_PROFILE_ACK" = "auth-notification-perf-v1" ] \
        || die "$scenario 실행 전 고정 성능 프로파일을 배포하고 CAPACITY_PROFILE_ACK=auth-notification-perf-v1을 지정하세요."
      [ "$LOAD_TEST_USER_COUNT" -ge "$NOTIFICATION_POLLING_VUS" ] \
        || die "LOAD_TEST_USER_COUNT는 NOTIFICATION_POLLING_VUS 이상이어야 합니다."
      LOAD_TEST_NOTIFICATION_BACKLOG_ENABLED=true
      LOAD_TEST_STATE_RESET_ENABLED=true
      ;;
    notification-fanout-capacity)
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 2 500
      [ "$CAPACITY_PROFILE_ACK" = "auth-notification-perf-v1" ] \
        || die "$scenario 실행 전 고정 성능 프로파일을 배포하고 CAPACITY_PROFILE_ACK=auth-notification-perf-v1을 지정하세요."
      [ "$LOAD_TEST_USER_COUNT" -ge "$((NOTIFICATION_FANOUT_RECIPIENTS + 1))" ] \
        || die "LOAD_TEST_USER_COUNT는 fan-out 수신자 수 + 1 이상이어야 합니다."
      LOAD_TEST_STATE_RESET_ENABLED=true
      ;;
    *)
      require_uint_range LOAD_TEST_USER_COUNT "$LOAD_TEST_USER_COUNT" 2 500
      ;;
  esac

  LOAD_TEST_RUN_ID="${ALBAM_MATE_RUN_ID:-$(date -u +%Y%m%dt%H%M%Sz)-${scenario}-${RELEASE_SHA:0:8}-$$}"
  LOAD_TEST_RUN_ID="${LOAD_TEST_RUN_ID,,}"
  case "$LOAD_TEST_RUN_ID" in
    [a-z0-9]* ) ;;
    *) die "Run ID는 영문 소문자 또는 숫자로 시작해야 합니다: $LOAD_TEST_RUN_ID" ;;
  esac
  case "$LOAD_TEST_RUN_ID" in
    *[!a-z0-9._-]*) die "Run ID에는 영문 소문자, 숫자, 점, 밑줄, 하이픈만 사용할 수 있습니다: $LOAD_TEST_RUN_ID" ;;
  esac
  [ "${#LOAD_TEST_RUN_ID}" -le 80 ] || die "Run ID는 80자 이하여야 합니다: $LOAD_TEST_RUN_ID"
  LOAD_TEST_SCENARIO_FILE="${scenario}.js"

  need terraform
  need aws
  need git
  need python3
  need sha256sum
  tf_init
  [ -n "$(tf output -raw load_generator_instance_id 2>/dev/null)" ] \
    || die "부하 발생기가 없습니다. terraform.tfvars 에서 load_generator_enabled = true 로 두고 ./run-auth-notification.sh up 을 실행하세요."
  local open
  open="$(tf output -raw load_test_access_enabled 2>/dev/null || echo false)"
  [ "$open" = "true" ] || die "load_test_access_enabled = true 로 두고 ./run-auth-notification.sh up 을 먼저 실행하세요."
  if [ "$LOAD_TEST_STATE_RESET_ENABLED" = "true" ]; then
    verify_perf_state_reset_guard
  fi

  [ ! -e "$WORK_DIR/results/$LOAD_TEST_RUN_ID" ] \
    || die "같은 Run ID의 결과가 이미 있습니다: $WORK_DIR/results/$LOAD_TEST_RUN_ID"
  build_loadtest_bundle "$scenario"
  write_ansible_inputs
  mkdir -p "$WORK_DIR/results/$LOAD_TEST_RUN_ID"
  capture_run_source_evidence "$WORK_DIR/results/$LOAD_TEST_RUN_ID"

  # threshold 위반이면 실패로 끝나야 한다. 다만 결과 위치는 알려주고
  # k6 의 종료 코드를 그대로 물려준다.
  local status=0 evaluation_status=0
  play auth-notification-loadtest.yml || status=$?
  collect_and_evaluate_run "$WORK_DIR/results/$LOAD_TEST_RUN_ID" || evaluation_status=$?
  echo "Run ID: $LOAD_TEST_RUN_ID"
  echo "결과: $WORK_DIR/results/$LOAD_TEST_RUN_ID/"
  if [ "$evaluation_status" -ne 0 ]; then
    echo "Run 판정이 PASS가 아니다. judgment.json과 run-summary.md를 확인하라." >&2
    return "$evaluation_status"
  fi
  if [ "$status" -ne 0 ]; then
    echo "k6/Ansible 실행은 실패했지만 판정기가 이를 반영하지 못했다. 결과를 확인하라." >&2
    return "$status"
  fi
  return 0
}

campaign_run_status() {
  local run_id="$1" judgment="$WORK_DIR/results/$1/judgment.json" judgment_native
  [ -f "$judgment" ] || { echo INVALID; return; }
  judgment_native="$(host_path "$judgment")"
  python3 - "$judgment_native" <<'PY'
import json
import sys
print(json.load(open(sys.argv[1], encoding="utf-8")).get("status", "INVALID"))
PY
}

run_campaign_case() {
  local run_id="$1" scenario="$2" status
  if [ -f "$WORK_DIR/results/$run_id/judgment.json" ]; then
    status="$(campaign_run_status "$run_id")"
    echo "완료된 Run 건너뜀: $run_id ($status)"
  else
    ALBAM_MATE_RUN_ID="$run_id" cmd_loadtest "$scenario" || true
    status="$(campaign_run_status "$run_id")"
  fi
  case "$status" in
    PASS) return 0 ;;
    FAIL) return 2 ;;
    *) return 3 ;;
  esac
}

verify_credit_spread() {
  local label="$1" results_native; shift
  results_native="$(host_path "$WORK_DIR/results")"
  python3 - "$results_native" "$label" "$@" <<'PY'
import json
import sys
from pathlib import Path

results = Path(sys.argv[1])
label = sys.argv[2]
run_ids = sys.argv[3:]
roles = ("app1", "app2", "postgres", "redis")
problems = []
spreads = {}
for role in roles:
    starts = []
    for run_id in run_ids:
        path = results / run_id / "cloudwatch-summary.json"
        if not path.exists():
            problems.append(f"{run_id}: cloudwatch-summary.json missing")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        value = data.get("roles", {}).get(role, {}).get("cpuCreditBalance", {}).get("start")
        if value is None:
            problems.append(f"{run_id}: {role} start credit missing")
        else:
            starts.append(float(value))
    if starts:
        spreads[role] = max(starts) - min(starts)
        if spreads[role] > 5:
            problems.append(f"{role} start credit spread {spreads[role]:.3f} > 5")
print(json.dumps({"label": label, "runIds": run_ids, "startCreditSpread": spreads, "problems": problems}, ensure_ascii=False))
raise SystemExit(1 if problems else 0)
PY
}

write_campaign_summary() {
  local campaign_dir="$1" campaign_type="$2" normal_boundary="$3" failure_boundary="$4" status="$5" campaign_dir_native
  mkdir -p "$campaign_dir"
  campaign_dir_native="$(host_path "$campaign_dir")"
  python3 - "$campaign_dir_native/summary.json" "$campaign_type" "$normal_boundary" "$failure_boundary" "$status" <<'PY'
import json
import sys
from datetime import datetime, timezone

path, campaign_type, normal_boundary, failure_boundary, status = sys.argv[1:]
data = {
    "campaignType": campaign_type,
    "normalBoundary": normal_boundary or None,
    "failureBoundary": failure_boundary or None,
    "status": status,
    "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
}
with open(path, "w", encoding="utf-8") as output:
    json.dump(data, output, ensure_ascii=False, indent=2, sort_keys=True)
    output.write("\n")
PY
}

cmd_auth_campaign() {
  local campaign_id="$1" campaign_dir="$WORK_DIR/campaigns/$1" normal_rate="" failure_rate="" rate rc
  local exploration_rates=(1 2 4 8 16)
  mkdir -p "$campaign_dir"
  for rate in "${exploration_rates[@]}"; do
    if CAPACITY_PROFILE_ACK=auth-notification-perf-v1 PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}" \
      AUTH_CAPACITY_CASE=correct AUTH_CAPACITY_RATE="$rate" AUTH_CAPACITY_DURATION_SECONDS=180 \
      LOAD_TEST_USER_COUNT=100 run_campaign_case "${campaign_id}-auth-explore-r${rate}" auth-capacity; then
      normal_rate="$rate"
    else
      rc=$?
      [ "$rc" -eq 2 ] || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }
      failure_rate="$rate"
      break
    fi
  done
  [ -n "$failure_rate" ] \
    || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "" INCOMPLETE; die "16 req/s까지 실패 경계를 찾지 못했습니다."; }
  [ -n "$normal_rate" ] \
    || { write_campaign_summary "$campaign_dir" auth "" "$failure_rate" INCOMPLETE; die "1 req/s부터 실패해 정상 경계를 찾지 못했습니다."; }

  while [ "$((failure_rate - normal_rate))" -gt 1 ]; do
    rate=$(((normal_rate + failure_rate) / 2))
    if CAPACITY_PROFILE_ACK=auth-notification-perf-v1 PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}" \
      AUTH_CAPACITY_CASE=correct AUTH_CAPACITY_RATE="$rate" AUTH_CAPACITY_DURATION_SECONDS=180 \
      LOAD_TEST_USER_COUNT=100 run_campaign_case "${campaign_id}-auth-narrow-r${rate}" auth-capacity; then
      normal_rate="$rate"
    else
      rc=$?
      [ "$rc" -eq 2 ] || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }
      failure_rate="$rate"
    fi
  done

  local normal_runs=() failure_runs=() comparison_runs=() repeat auth_case run_id auth_status=COMPLETE
  for rate in "$normal_rate" "$failure_rate"; do
    for repeat in 1 2 3; do
      run_id="${campaign_id}-auth-formal-r${rate}-n${repeat}"
      if CAPACITY_PROFILE_ACK=auth-notification-perf-v1 PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}" \
        AUTH_CAPACITY_CASE=correct AUTH_CAPACITY_RATE="$rate" AUTH_CAPACITY_DURATION_SECONDS=900 \
        LOAD_TEST_USER_COUNT=100 run_campaign_case "$run_id" auth-capacity; then
        rc=0
      else
        rc=$?
      fi
      [ "$rc" -ne 3 ] || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }
      if { [ "$rate" = "$normal_rate" ] && [ "$rc" -ne 0 ]; } \
        || { [ "$rate" = "$failure_rate" ] && [ "$rc" -ne 2 ]; }; then
        write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INCONSISTENT
        return 2
      fi
      if [ "$rate" = "$normal_rate" ]; then normal_runs+=("$run_id"); else failure_runs+=("$run_id"); fi
    done
  done
  verify_credit_spread "auth-normal-$normal_rate" "${normal_runs[@]}" \
    > "$campaign_dir/credit-normal.json" \
    || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }
  verify_credit_spread "auth-failure-$failure_rate" "${failure_runs[@]}" \
    > "$campaign_dir/credit-failure.json" \
    || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }

  for auth_case in wrong missing; do
    comparison_runs=()
    for repeat in 1 2 3; do
      run_id="${campaign_id}-auth-${auth_case}-r${normal_rate}-n${repeat}"
      CAPACITY_PROFILE_ACK=auth-notification-perf-v1 PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}" \
        AUTH_CAPACITY_CASE="$auth_case" AUTH_CAPACITY_RATE="$normal_rate" AUTH_CAPACITY_DURATION_SECONDS=900 \
        LOAD_TEST_USER_COUNT=100 run_campaign_case "$run_id" auth-capacity \
        || { rc=$?; [ "$rc" -ne 3 ] || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }; auth_status=FAIL; }
      comparison_runs+=("$run_id")
    done
    verify_credit_spread "auth-${auth_case}-$normal_rate" "${comparison_runs[@]}" \
      > "$campaign_dir/credit-${auth_case}.json" \
      || { write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" INVALID; return 3; }
  done
  write_campaign_summary "$campaign_dir" auth "$normal_rate" "$failure_rate" "$auth_status"
}

cmd_notification_campaign() {
  local campaign_id="$1" campaign_dir="$WORK_DIR/campaigns/$1" normal_scale="" failure_scale="" scale rc
  local scales=(0.5 1 2) baseline_run_id="" repeat run_id scale_label users half_scale_ack
  local group_runs=() pass_count fail_count
  mkdir -p "$campaign_dir"
  for scale in "${scales[@]}"; do
    case "$scale" in
      0.5) scale_label=05; users=340; half_scale_ack=fixed-sequence ;;
      1) scale_label=1; users=640; half_scale_ack="" ;;
      2) scale_label=2; users=1240; half_scale_ack="" ;;
    esac
    group_runs=()
    pass_count=0
    fail_count=0
    for repeat in 1 2 3; do
      run_id="${campaign_id}-notification-x${scale_label}-n${repeat}"
      if CAPACITY_PROFILE_ACK=auth-notification-perf-v1 PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}" \
        MIXED_LOAD_MULTIPLIER="$scale" MIXED_HALF_SCALE_ACK="$half_scale_ack" LOAD_TEST_USER_COUNT="$users" \
        NOTIFICATION_BACKLOG_PER_USER=300 NOTIFICATION_BACKLOG_UNREAD_PERCENT=5 \
        BASELINE_RUN_ID="$baseline_run_id" run_campaign_case "$run_id" mixed-load-capacity; then
        rc=0
        pass_count=$((pass_count + 1))
        if [ "$scale" = "1" ] && [ -z "$baseline_run_id" ]; then baseline_run_id="$run_id"; fi
      else
        rc=$?
        [ "$rc" -ne 3 ] \
          || { write_campaign_summary "$campaign_dir" notification "$normal_scale" "$failure_scale" INVALID; return 3; }
        fail_count=$((fail_count + 1))
      fi
      group_runs+=("$run_id")
    done
    verify_credit_spread "notification-$scale" "${group_runs[@]}" \
      > "$campaign_dir/credit-notification-x${scale_label}.json" \
      || { write_campaign_summary "$campaign_dir" notification "$normal_scale" "$failure_scale" INVALID; return 3; }
    if [ "$pass_count" -gt 0 ] && [ "$fail_count" -gt 0 ]; then
      write_campaign_summary "$campaign_dir" notification "$normal_scale" "$scale" INCONSISTENT
      return 2
    fi
    if [ "$fail_count" -eq 3 ]; then
      failure_scale="$scale"
      write_campaign_summary "$campaign_dir" notification "$normal_scale" "$failure_scale" COMPLETE
      return 2
    fi
    normal_scale="$scale"
  done
  write_campaign_summary "$campaign_dir" notification "$normal_scale" "$failure_scale" COMPLETE
}

cmd_fanout_campaign() {
  local campaign_id="$1" campaign_dir="$WORK_DIR/campaigns/$1" recipients repeat run_id rc
  local recipient_counts=(1 5 10) group_runs=() overall_status=COMPLETE
  mkdir -p "$campaign_dir"
  for recipients in "${recipient_counts[@]}"; do
    group_runs=()
    for repeat in 1 2 3; do
      run_id="${campaign_id}-fanout-r${recipients}-n${repeat}"
      CAPACITY_PROFILE_ACK=auth-notification-perf-v1 PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}" \
        NOTIFICATION_FANOUT_RECIPIENTS="$recipients" NOTIFICATION_FANOUT_EVENT_COUNT=100 \
        LOAD_TEST_USER_COUNT="$((recipients + 1))" run_campaign_case "$run_id" notification-fanout-capacity \
        || { rc=$?; [ "$rc" -ne 3 ] || { write_campaign_summary "$campaign_dir" fanout "" "" INVALID; return 3; }; overall_status=FAIL; }
      group_runs+=("$run_id")
    done
    verify_credit_spread "fanout-$recipients" "${group_runs[@]}" \
      > "$campaign_dir/credit-fanout-${recipients}.json" \
      || { write_campaign_summary "$campaign_dir" fanout "" "" INVALID; return 3; }
  done
  write_campaign_summary "$campaign_dir" fanout "" "" "$overall_status"
}

cmd_campaign() {
  local campaign_type="${1:-}" campaign_id="${PERF_CAMPAIGN_ID:-$(date -u +%Y%m%dt%H%M%sz)-${1:-campaign}}"
  case "$campaign_id" in
    [a-z0-9]* ) ;;
    *) die "PERF_CAMPAIGN_ID는 영문 소문자 또는 숫자로 시작해야 합니다: $campaign_id" ;;
  esac
  case "$campaign_id" in
    *[!a-z0-9._-]*) die "PERF_CAMPAIGN_ID에는 영문 소문자, 숫자, 점, 밑줄, 하이픈만 사용할 수 있습니다." ;;
  esac
  [ "${#campaign_id}" -le 36 ] || die "PERF_CAMPAIGN_ID는 36자 이하여야 합니다."
  load_env
  need terraform; need aws; need python3
  tf_init
  PERF_STATE_RESET_ACK="${PERF_STATE_RESET_ACK:-}"
  verify_perf_state_reset_guard
  case "$campaign_type" in
    auth) cmd_auth_campaign "$campaign_id" ;;
    notification) cmd_notification_campaign "$campaign_id" ;;
    fanout) cmd_fanout_campaign "$campaign_id" ;;
    *) die "campaign은 auth, notification, fanout 중 하나여야 합니다." ;;
  esac
  echo "Campaign ID: $campaign_id"
  echo "요약: $WORK_DIR/campaigns/$campaign_id/summary.json"
}

cmd_down() {
  bash "$REPO_ROOT/run.sh" down "$@"
}

cmd_status() {
  need terraform
  load_env; tf_init
  # terraform 은 "No outputs found" 경고를 stdout 으로 내보내므로
  # 빈 상태 판별은 -json 결과로 한다.
  if [ "$(tf output -json 2>/dev/null | tr -d '[:space:]')" = "{}" ]; then
    echo "올라온 스택이 없습니다. ./run-auth-notification.sh up 으로 만드세요."
    return
  fi
  tf output
  echo
  if [ "$(tf output -raw external_access_enabled)" = "true" ]; then
    echo "외부 접속 열림: $(tf output -raw target_https_url)"
  else
    echo "외부 접속 닫힘. terraform.tfvars 의 public_access_cidrs 를 채우고 up 을 다시 실행하세요."
  fi
  echo "다 쓰면 ./run-auth-notification.sh down 으로 내려야 과금이 멈춥니다."
}

case "${1:-}" in
  up)       shift; cmd_up "$@" ;;
  secrets)  shift; cmd_secrets "$@" ;;
  deploy)   shift; cmd_deploy "$@" ;;
  loadtest) shift; cmd_loadtest "$@" ;;
  campaign) shift; cmd_campaign "$@" ;;
  down)     shift; cmd_down "$@" ;;
  status)   shift; cmd_status "$@" ;;
  *) sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
