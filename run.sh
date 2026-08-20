#!/usr/bin/env bash
# 성능 테스트 스택 실행기. macOS / Linux / Git Bash(Windows) 공통.
#
#   ./run.sh apply                     인프라 생성·앱 배포 (up 별칭)
#   ./run.sh rebase|release [--sha <40-SHA>]
#                                               release 재빌드·생성·배포
#   ./run.sh release-sha <app-sha>     원격 추적 브랜치의 지정 full SHA 배포
#   ./run.sh release --sha <app-sha>   release-sha와 동일
#   ./run.sh destroy                   인프라·서버 삭제 (down 별칭)
#   ./run.sh up                        apply 별칭
#   ./run.sh secrets [--defaults]      앱 비밀값을 SSM 에 생성 (최초 1회)
#   ./run.sh deploy                    Compose 배포
#   ./run.sh loadtest <k6-script.js> [--fixture <fixture.json>]
#                                               부하 실행 후 결과 회수
#   ./run.sh ops02-measure --run-id <id> --infra-sha <sha>
#                                               네 통제 phase 실행·정리·증거 수집
#   ./run.sh ops03-measure --run-id <id> --infra-sha <sha>
#                                               5xx·Redis·scheduler 장애/복구 실측
#   ./run.sh ops03-confirm-sns --run-id <id> --confirm-stack-id <id>
#                                               실제 경고·복구 수신 확인 뒤 측정 닫기
#   ./run.sh ops status                         운영 상태·alarm·EC2 조회
#   ./run.sh ops initialize-active --confirm-stack-id <id>
#   ./run.sh ops plan-stop --planned-until <UTC> --confirm-stack-id <id>
#   ./run.sh ops extend --planned-until <UTC> --confirm-stack-id <id>
#   ./run.sh ops restart --confirm-stack-id <id>
#   ./run.sh ops recover --confirm-stack-id <id>
#   ./run.sh ops verify-alert-cycle --alarm-name <name> --confirm-stack-id <id>
#   ./run.sh room-k6 <bundle-directory>          앱 소유 ROOM bundle 원격 실행
#   ./run.sh ops05-chat <run-id> fanout|reconnect|send|reject|rate-user
#   ./run.sh ops05-recovery <action> <isolated-target>
#                                               격리 chat fixture·계약 실행
#   ./run.sh down                      전부 삭제
#   ./run.sh status                    현재 상태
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
ANSIBLE_IMAGE="albam-mate-infra-ansible:2.19.5"
OPS02_APP_MERGE_SHA="d45ac020cf689bed679a8d7f11ebdf956eb7a800"
OPS03_APP_MERGE_SHA="d317b5e60956e2f9a5fdc3e996bdcae9c551f32f"

die() { echo "오류: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 이 필요합니다."; }
require_uint_range() {
  local name="$1" value="$2" minimum="$3" maximum="$4"
  case "$value" in
    ""|*[!0-9]*) die "$name 은 $minimum 이상 $maximum 이하의 정수여야 합니다: $value" ;;
  esac
  [ "$value" -ge "$minimum" ] && [ "$value" -le "$maximum" ] \
    || die "$name 은 $minimum 이상 $maximum 이하의 정수여야 합니다: $value"
}

PYTHON_BIN=""

# Windows에서는 python3가 Microsoft Store alias일 수 있다. 실제로 실행 가능한
# Python 3를 먼저 확인하고, python3가 안 되면 python을 사용한다.
select_python3() {
  local candidate
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 \
      && "$candidate" -c 'import sys; raise SystemExit(sys.version_info.major != 3)' >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "$candidate")"
      return
    fi
  done
  die "실행 가능한 Python 3가 필요합니다. python3 또는 python을 설치하세요."
}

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

  export AWS_PROFILE AWS_REGION
  export TF_VAR_release_sha="$RELEASE_SHA"
}

# release 는 기존 backend/web digest가 아직 없을 수 있으므로 load_env 와 분리한다.
# 두 이미지는 최신 커밋으로 build·push한 뒤 load_env 로 최종 검증한다.
load_publish_env() {
  local env_file="$REPO_ROOT/perf.env"
  [ -f "$env_file" ] || die "perf.env 가 없습니다. perf.env.example 을 복사해서 채우세요."
  # shellcheck disable=SC1090
  set -a; . "$env_file"; set +a
  APP_REPO="${APP_REPO_OVERRIDE:-${APP_REPO:-}}"
  for v in APP_REPO IMAGE_NAMESPACE POSTGRES_IMAGE REDIS_IMAGE \
           K6_VERSION K6_SHA256 AWS_PROFILE AWS_REGION; do
    [ -n "${!v:-}" ] || die "perf.env 에 $v 가 비어 있습니다."
  done
  case "$IMAGE_NAMESPACE" in
    */*) ;;
    *) die "perf.env 의 IMAGE_NAMESPACE 형식이 잘못되었습니다: $IMAGE_NAMESPACE" ;;
  esac
  for v in POSTGRES_IMAGE REDIS_IMAGE; do
    case "${!v}" in *@sha256:*) ;; *) die "perf.env 의 $v 는 digest여야 합니다: ${!v}" ;; esac
    local digest="${!v##*@sha256:}"
    case "$digest" in *[!0-9a-f]* | "") die "perf.env 의 $v digest가 잘못되었습니다." ;; esac
    [ "${#digest}" -eq 64 ] || die "perf.env 의 $v digest는 64자리여야 합니다."
  done
  case "$K6_SHA256" in *[!0-9a-f]* | "") die "perf.env 의 K6_SHA256 형식이 잘못되었습니다." ;; esac
  [ "${#K6_SHA256}" -eq 64 ] || die "perf.env 의 K6_SHA256은 64자리여야 합니다."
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

tfvar_or_default() {
  local key="$1" fallback="$2" v
  v="$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*\"\([^\"]*\)\".*/\1/p" \
        "$STACK_DIR/terraform.tfvars" | head -1)"
  echo "${v:-$fallback}"
}

load_operations_contract() {
  local project_name stack_id parameter_name target tmp
  project_name="$(tfvar_or_default project_name albam-mate)"
  stack_id="$(tfvar stack_id)"
  parameter_name="/$project_name/ops/$stack_id/contract"
  target="$WORK_DIR/operations-contract.json"
  mkdir -p "$WORK_DIR"
  tmp="$(mktemp "$WORK_DIR/.operations-contract.XXXXXX")"
  chmod 600 "$tmp"
  if ! aws ssm get-parameter \
      --name "$parameter_name" \
      --query 'Parameter.Value' \
      --output text > "$tmp"; then
    rm -f "$tmp"
    die "운영 계약을 읽지 못했습니다: $parameter_name"
  fi
  mv "$tmp" "$target"
  echo "$target"
}

tf_init() {
  [ -f "$STACK_DIR/backend.hcl" ] || die "stacks/aws/p1/backend.hcl 이 없습니다. backend.hcl.example 을 복사하세요."
  [ -f "$STACK_DIR/terraform.tfvars" ] || die "stacks/aws/p1/terraform.tfvars 가 없습니다. terraform.tfvars.example 을 복사하세요."
  tf init -reconfigure -backend-config=backend.hcl >/dev/null
}

# 앱 저장소 경로는 perf.env 의 절대 경로 또는 infra 기준 상대 경로를 받는다.
resolve_app_repo() {
  local path="$APP_REPO"
  case "$path" in
    /*) ;;
    *) path="$REPO_ROOT/$path" ;;
  esac
  cd "$path" 2>/dev/null && pwd
}

# 앱 저장소의 정확한 release SHA에서 Compose 파일만 꺼내고, 이미지 digest를
# 고정하는 override 를 생성한다. 앱 저장소는 읽기만 하고 건드리지 않는다.
build_bundle() {
  need git
  local app_repo
  # git 은 Windows 바이너리라 /c/... 를 못 읽는다. 네이티브 경로로 넘긴다.
  app_repo="$(resolve_app_repo)" \
    || die "APP_REPO 경로를 찾을 수 없습니다: $APP_REPO"
  app_repo="$(host_path "$app_repo")"

  git -C "$app_repo" cat-file -e "${RELEASE_SHA}^{commit}" 2>/dev/null \
    || die "앱 저장소($app_repo)에 해당 커밋이 없습니다: $RELEASE_SHA"

  rm -rf "$BUNDLE_DIR"; mkdir -p "$BUNDLE_DIR/overrides"
  git -C "$app_repo" archive --format=tar "$RELEASE_SHA" -- \
    compose.production.yml compose.app2.yml compose.db.yml compose.redis.yml \
    | tar -x -C "$BUNDLE_DIR"

  # 앱의 compose 는 environment 를 명시 선언하고 env_file 을 쓰지 않는다.
  # --env-file 값은 ${...} 치환에만 쓰이므로, 컨테이너에 새 변수를 넣으려면
  # 인프라가 소유한 override 의 environment 에 써야 한다.
  #
  # 임시 우회: application-production.yml 에 app.room.status-correction 의
  # lock-at-most-for 와 execution-warning-threshold 가 없어 production
  # 프로파일로는 기동하지 못한다. 앱 저장소가 고쳐지면 아래 두 줄을 지운다.
  #
  # start_period 는 t4g.micro 대응이다. 앱 기본값 90s + retries 12 x 10s = 210초가
  # 한계인데 이 인스턴스에서는 기동에 212초가 걸려 간발의 차로 unhealthy 로
  # 판정됐다. 인스턴스 타입은 인프라가 정하므로 여유도 여기서 준다.
  render_spring_override() {
    local otlp_gateway="$1"
    printf '    environment:\n      APP_ROOM_STATUSCORRECTION_LOCKATMOSTFOR: "2m"\n      APP_ROOM_STATUSCORRECTION_EXECUTIONWARNINGTHRESHOLD: "30s"\n      ALBAM_MATE_OTLP_METRICS_URL: "http://%s:4318/v1/metrics"\n      MANAGEMENT_OTLP_METRICS_EXPORT_STEP: "10s"\n    healthcheck:\n      start_period: 300s\n' "$otlp_gateway"
  }

  { printf 'services:\n  spring:\n    image: %s\n' "$BACKEND_IMAGE"
    render_spring_override '172.30.1.1'
    printf '  web:\n    image: %s\n' "$WEB_IMAGE"
    printf 'networks:\n  application:\n    name: albam-mate-app1-observability\n'
  } > "$BUNDLE_DIR/overrides/compose.production.override.yml"

  { printf 'services:\n  spring:\n    image: %s\n' "$BACKEND_IMAGE"
    render_spring_override '172.30.2.1'
    printf '    networks:\n      - application\n'
    printf 'networks:\n  application:\n    name: albam-mate-app2-observability\n'
  } > "$BUNDLE_DIR/overrides/compose.app2.override.yml"
  printf 'services:\n  postgres:\n    image: %s\n' \
    "$POSTGRES_IMAGE" > "$BUNDLE_DIR/overrides/compose.db.override.yml"
  printf 'services:\n  redis:\n    image: %s\n' \
    "$REDIS_IMAGE" > "$BUNDLE_DIR/overrides/compose.redis.override.yml"
}

# Terraform 출력으로 Ansible 인벤토리와 변수를 만든다.
# jq 없이 terraform output -raw 만 쓴다. 팀원이 추가로 설치할 게 없도록.
write_ansible_inputs() {
  mkdir -p "$WORK_DIR"
  tf output -raw ansible_inventory_yaml > "$WORK_DIR/inventory.yml"

  local zone stack_id loadtest_fixture_enabled loadtest_fixture_filename
  zone="$(tf output -raw internal_zone_name)"
  stack_id="$(tf output -raw stack_id)"
  loadtest_fixture_enabled=false
  loadtest_fixture_filename=""
  if [ -n "${K6_LOADTEST_FIXTURE_FILENAME:-}" ]; then
    loadtest_fixture_enabled=true
    loadtest_fixture_filename="$K6_LOADTEST_FIXTURE_FILENAME"
  fi

  # 값에 작은따옴표가 들어갈 일이 없는 항목들이라 단순 인용으로 충분하다.
  cat > "$WORK_DIR/vars.yml" <<EOF
deployment_bundle_dir: '/runner/project/.run/bundle'
results_dir: '/runner/project/.run/results'
deployment_profile: 'performance'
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
loadtest_fixture_enabled: $loadtest_fixture_enabled
loadtest_fixture_filename: '$loadtest_fixture_filename'
deployment_profile: 'performance'
k6_environment:
EOF

  # 검증 runner가 받아도 되는 시나리오 profile만 전달한다. 대상 URL·Origin·fixture
  # 경로는 Terraform 출력과 --fixture로만 정해, 부하 스크립트가 다른 호스트나
  # 임의 파일을 읽도록 바뀌지 않게 한다.
  local k6_name k6_value
  for k6_name in \
    K6_CHAT_MODE \
    K6_CHAT_VUS \
    K6_CHAT_ITERATIONS \
    K6_SEND_INTERVAL_SECONDS \
    K6_LOGIN_INTERVAL_SECONDS \
    K6_WS_HOLD_MS \
    K6_WS_EVENT_TIMEOUT_MS \
    K6_HISTORY_MAX_PAGES \
    K6_HISTORY_MIN_MESSAGES \
    K6_FANOUT_ROOM_ID \
    K6_FANOUT_SUBSCRIBER_VUS \
    K6_FANOUT_SENDER_VUS \
    K6_FANOUT_MESSAGES \
    K6_RATE_LIMIT_ATTEMPTS \
    K6_ROOM_RATE_LIMIT_ATTEMPTS \
    K6_RATE_LIMIT_COOLDOWN_SECONDS \
    K6_RECONNECT_MISSED_MESSAGES \
    K6_HTTP_P95_MS \
    K6_HTTP_P99_MS \
    K6_WS_CONNECT_P95_MS \
    K6_WS_CONNECT_P99_MS \
    K6_RAMP_START_RATE \
    K6_RAMP_TARGET_RATE \
    K6_RAMP_UP_DURATION \
    K6_RAMP_STEADY_DURATION \
    K6_RAMP_DOWN_DURATION \
    K6_RAMP_PRE_ALLOCATED_VUS \
    K6_RAMP_MAX_VUS; do
    k6_value="${!k6_name:-}"
    [ -n "$k6_value" ] || continue
    case "$k6_value" in
      *$'\n'*|*$'\r'*|*\'*) die "$k6_name 에 줄바꿈이나 작은따옴표를 넣을 수 없습니다." ;;
    esac
    printf "  %s: '%s'\n" "$k6_name" "$k6_value" >> "$WORK_DIR/vars.yml"
  done
}

ansible_image() {
  need docker
  docker image inspect "$ANSIBLE_IMAGE" >/dev/null 2>&1 && return
  echo "Ansible 제어 이미지를 빌드합니다..."
  docker build --platform linux/amd64 -q -f "$(host_path "$REPO_ROOT/ansible/control/Dockerfile")" \
    -t "$ANSIBLE_IMAGE" "$(host_path "$REPO_ROOT/ansible")" >/dev/null
}

play() {
  local playbook="$1"; shift
  ansible_image
  local aws_dir="${HOME}/.aws"
  local -a docker_aws_profile_args=()
  if [ -z "${AWS_ACCESS_KEY_ID:-}" ] || [ -z "${AWS_SECRET_ACCESS_KEY:-}" ]; then
    docker_aws_profile_args=(-e "AWS_PROFILE=$AWS_PROFILE")
  fi
  [ -d "$aws_dir" ] || die "AWS 설정 디렉터리가 없습니다: $aws_dir"
  docker run --rm \
    -v "$(host_path "$REPO_ROOT"):/runner/project" \
    -v "$(host_path "$aws_dir"):/root/.aws:ro" \
    "${docker_aws_profile_args[@]}" \
    -e "AWS_REGION=$AWS_REGION" \
    -e AWS_ACCESS_KEY_ID \
    -e AWS_SECRET_ACCESS_KEY \
    -e AWS_SESSION_TOKEN \
    -e CHAT_K6_FIXTURE_PASSWORD \
    -e CHAT_K6_FIXTURE_PASSWORD_HASH \
    -e ANSIBLE_CONFIG=/runner/project/ansible/ansible.cfg \
    -e ANSIBLE_ROLES_PATH=/runner/project/ansible/roles \
    "$ANSIBLE_IMAGE" \
    ansible-playbook -i /runner/project/.run/inventory.yml "playbooks/$playbook" \
      -e @/runner/project/.run/vars.yml "$@"
}

build_ops05_chat_bundle() {
  local run_id="$1" app_repo stage_dir
  app_repo="$(resolve_app_repo)" || die "앱 저장소 경로를 찾을 수 없습니다: $APP_REPO"
  app_repo="$(host_path "$app_repo")"
  stage_dir="$WORK_DIR/ops05-chat/$run_id/bundle"
  [ ! -e "$stage_dir" ] || die "같은 OPS-05 chat Run ID가 이미 있습니다: $run_id"
  mkdir -p "$stage_dir"
  git -C "$app_repo" archive --format=tar "$RELEASE_SHA" -- \
    load-tests/k6/eungi/websocket-contract.js \
    load-tests/k6/eungi/send-contract.js \
    load-tests/k6/eungi/rate-limit-contract.js \
    load-tests/k6/eungi/lib/chat.js \
    load-tests/k6/eungi/fixtures/rooms.sql \
    | tar -x -C "$stage_dir"
  cp "$REPO_ROOT/ansible/playbooks/files/ops05-chat-business-rejection.js" \
    "$stage_dir/ops05-chat-business-rejection.js"
  mv "$stage_dir/load-tests/k6/eungi/websocket-contract.js" "$stage_dir/websocket-contract.js"
  mv "$stage_dir/load-tests/k6/eungi/send-contract.js" "$stage_dir/send-contract.js"
  mv "$stage_dir/load-tests/k6/eungi/rate-limit-contract.js" "$stage_dir/rate-limit-contract.js"
  mv "$stage_dir/load-tests/k6/eungi/lib" "$stage_dir/lib"
  mv "$stage_dir/load-tests/k6/eungi/fixtures" "$stage_dir/fixtures"
  rm -rf "$stage_dir/load-tests"
}

cmd_ops05_chat() {
  [ "$#" -eq 2 ] || die "사용법: ./run.sh ops05-chat <run-id> fanout|reconnect|send|reject|rate-user"
  local run_id="$1" chat_case="$2" controller_dir scenario_file
  case "$run_id" in ""|*[!a-z0-9._-]*) die "OPS-05 chat Run ID 형식이 잘못되었습니다: $run_id" ;; esac
  [ "${#run_id}" -le 64 ] || die "OPS-05 chat Run ID는 64자 이하여야 합니다."
  case "$chat_case" in
    fanout|reconnect) scenario_file=websocket-contract.js ;;
    send) scenario_file=send-contract.js ;;
    reject) scenario_file=ops05-chat-business-rejection.js ;;
    rate-user) scenario_file=rate-limit-contract.js ;;
    *) die "OPS-05 chat case는 fanout, reconnect, send, reject, rate-user 중 하나입니다." ;;
  esac
  [ -n "${CHAT_K6_FIXTURE_PASSWORD:-}" ] || die "CHAT_K6_FIXTURE_PASSWORD가 필요합니다."
  [ -n "${CHAT_K6_FIXTURE_PASSWORD_HASH:-}" ] || die "CHAT_K6_FIXTURE_PASSWORD_HASH가 필요합니다."
  need terraform; need aws; need git
  load_env; tf_init; build_ops05_chat_bundle "$run_id"; write_ansible_inputs
  controller_dir="$WORK_DIR/ops05-chat/$run_id"
  cat >> "$WORK_DIR/vars.yml" <<EOF
chat_k6_run_id: '$run_id'
chat_k6_case: '$chat_case'
chat_k6_scenario_file: '$scenario_file'
chat_k6_bundle_dir: '/runner/project/.run/ops05-chat/$run_id/bundle'
chat_k6_controller_dir: '/runner/project/.run/ops05-chat/$run_id'
EOF
  local status=0
  play ops05-chat-k6.yml || status=$?
  rm -f "$controller_dir/fixture.json"
  [ "$status" -eq 0 ] || return "$status"
  echo "OPS-05 chat 결과: $controller_dir"
}

cmd_ops05_recovery() {
  [ "$#" -eq 2 ] || die "사용법: ./run.sh ops05-recovery <action> <isolated-target>"
  local action="$1" target="$2"
  case "$action" in
    notification-arm|notification-fail|notification-disarm|chat-arm|chat-disarm|waitqueue-arm|waitqueue-disarm) ;;
    *) die "지원하지 않는 OPS-05 recovery action입니다: $action" ;;
  esac
  case "$target" in ""|*[!a-z0-9._-]*) die "OPS-05 recovery target 형식이 잘못되었습니다: $target" ;; esac
  [ "${#target}" -le 80 ] || die "OPS-05 recovery target은 80자 이하여야 합니다."
  need terraform; need aws
  load_env; tf_init; write_ansible_inputs
  cat >> "$WORK_DIR/vars.yml" <<EOF
ops05_recovery_action: '$action'
ops05_recovery_target: '$target'
EOF
  play ops05-recovery-control.yml
  echo "OPS-05 recovery control 완료: $action"
}

# Docker controller는 검증된 ROOM bundle 하나만 이 고정 경로에 mount한다.
# app repository 전체를 controller에 노출하지 않는다.
room_k6_controller_bundle_path() {
  local run_id="$1" fixture_id="$2"
  printf '/runner/app/build/k6/room/%s/%s' "$run_id" "$fixture_id"
}

# 실행별 controller 임시 파일도 bundle과 같은 run/fixture 경로로 분리한다.
room_k6_controller_stage_path() {
  local run_id="$1" fixture_id="$2"
  printf '/runner/project/.run/room-k6/%s/%s' "$run_id" "$fixture_id"
}

# 이 helper는 room-k6-bundle.py validate가 build 하위 위치, ID, symbolic link
# 부재와 release 결속을 검증한 뒤에만 호출한다.
room_k6_bundle_mount() {
  local bundle="$1" run_id="$2" fixture_id="$3"
  local controller_bundle_path host_bundle_path
  controller_bundle_path="$(room_k6_controller_bundle_path "$run_id" "$fixture_id")"
  host_bundle_path="$(host_path "$bundle")"
  printf '%s:%s' "$host_bundle_path" "$controller_bundle_path"
}

# raw DB/k6 artifact를 bundle로 회수해야 하므로 이 실행 경로의 bundle mount는 RW다.
# 앱 CLI는 controller 호스트에서만 호출하며 Ansible 안에서는 실행하지 않는다.
play_room_k6() {
  local bundle="$1" run_id="$2" fixture_id="$3"; shift 3
  local bundle_mount controller_stage_dir
  bundle_mount="$(room_k6_bundle_mount "$bundle" "$run_id" "$fixture_id")" || return 1
  controller_stage_dir="$(room_k6_controller_stage_path "$run_id" "$fixture_id")"
  ansible_image
  local aws_dir="${HOME}/.aws"
  local -a docker_aws_profile_args=()
  if [ -z "${AWS_ACCESS_KEY_ID:-}" ] || [ -z "${AWS_SECRET_ACCESS_KEY:-}" ]; then
    docker_aws_profile_args=(-e "AWS_PROFILE=$AWS_PROFILE")
  fi
  [ -d "$aws_dir" ] || die "AWS 설정 디렉터리가 없습니다: $aws_dir"
  docker run --rm \
    -v "$(host_path "$REPO_ROOT"):/runner/project" \
    -v "$bundle_mount" \
    -v "$(host_path "$aws_dir"):/root/.aws:ro" \
    "${docker_aws_profile_args[@]}" \
    -e "AWS_REGION=$AWS_REGION" \
    -e AWS_ACCESS_KEY_ID \
    -e AWS_SECRET_ACCESS_KEY \
    -e AWS_SESSION_TOKEN \
    -e ROOM_K6_FIXTURE_PASSWORD \
    -e ANSIBLE_CONFIG=/runner/project/ansible/ansible.cfg \
    -e ANSIBLE_ROLES_PATH=/runner/project/ansible/roles \
    "$ANSIBLE_IMAGE" \
    ansible-playbook -i "$controller_stage_dir/inventory.yml" playbooks/room-k6.yml \
      -e @"$controller_stage_dir/vars.yml" "$@"
}

room_k6_read_exit_code() {
  local path="$1" value=""
  [ -f "$path" ] || { printf 'null'; return; }
  value="$(tr -d '\r\n' < "$path")"
  case "$value" in
    ''|*[!0-9]*) printf 'null' ;;
    *) printf '%s' "$value" ;;
  esac
}

# app execution-options의 k6Environment는 값 의미를 해석하지 않고,
# object<string,string> 구조만 확인해 quote-safe YAML mapping으로 전달한다.
room_k6_write_environment_yaml() {
  local execution_options_file="$1" vars_file="$2"
  "$PYTHON_BIN" - "$(host_path "$execution_options_file")" "$(host_path "$vars_file")" <<'PY'
import json
import re
import sys

execution_options_file, vars_file = sys.argv[1:]
with open(execution_options_file, encoding="utf-8") as source:
    options = json.load(source)

environment = options.get("k6Environment") if isinstance(options, dict) else None
if not isinstance(environment, dict):
    raise SystemExit("app execution-options의 k6Environment는 object여야 합니다.")

entries = []
for name, value in environment.items():
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise SystemExit("app execution-options의 환경 변수 이름이 안전하지 않습니다.")
    if not isinstance(value, str):
        raise SystemExit("app execution-options의 환경 변수 값은 string이어야 합니다.")
    entries.append((name, value))

with open(vars_file, "a", encoding="utf-8") as output:
    if not entries:
        output.write("room_k6_environment: {}\n")
    else:
        output.write("room_k6_environment:\n")
        for name, value in sorted(entries):
            output.write(f"  {json.dumps(name, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}\n")
PY
}

write_room_k6_ansible_inputs() {
  local run_id="$1" fixture_id="$2" stage_dir="$3" execution_options_file="$4" scenario="$5"
  local target_https_url load_test_access_enabled controller_bundle_dir controller_stage_dir
  controller_bundle_dir="$(room_k6_controller_bundle_path "$run_id" "$fixture_id")"
  controller_stage_dir="$(room_k6_controller_stage_path "$run_id" "$fixture_id")"
  tf output -raw ansible_inventory_yaml > "$stage_dir/inventory.yml" || return 1
  target_https_url="$(tf output -raw target_https_url)" || return 1
  load_test_access_enabled="$(tf output -raw load_test_access_enabled)" || return 1

  cat > "$stage_dir/vars.yml" <<EOF || return 1
release_sha: '$RELEASE_SHA'
target_https_url: '$target_https_url'
load_test_access_enabled: $load_test_access_enabled
room_k6_target_environment: 'aws-room-k6'
# The same read-only collector supplies ROOM resource evidence for every
# scenario.  T3-specific signal aggregation remains limited to scenario t3.
room_k6_t3_enabled: true
room_k6_bundle_dir: '$controller_bundle_dir'
room_k6_run_id: '$run_id'
room_k6_fixture_id: '$fixture_id'
room_k6_prepare_exit_code_file: '$controller_stage_dir/prepare.rc'
room_k6_resource_query_exit_code_file: '$controller_stage_dir/resource-query.rc'
room_k6_snapshot_exit_code_file: '$controller_stage_dir/snapshot.rc'
room_k6_k6_exit_code_file: '$controller_stage_dir/k6.rc'
EOF
  room_k6_write_environment_yaml "$execution_options_file" "$stage_dir/vars.yml"
}

room_k6_read_manifest_window() {
  local manifest_path="$1" expected_run_id="$2" expected_fixture_id="$3" expected_scenario="$4"
  [ -f "$manifest_path" ] || return 1
  "$PYTHON_BIN" - "$manifest_path" "$expected_run_id" "$expected_fixture_id" "$expected_scenario" <<'PY'
from datetime import datetime, timezone
import json
import sys

manifest_path, expected_run_id, expected_fixture_id, expected_scenario = sys.argv[1:]
with open(manifest_path, encoding="utf-8") as source:
    manifest = json.load(source)

if not isinstance(manifest, dict) \
        or manifest.get("schemaVersion") != 2 \
        or manifest.get("runId") != expected_run_id \
        or manifest.get("fixtureId") != expected_fixture_id \
        or manifest.get("scenario") != expected_scenario \
        or manifest.get("runState") != "COMPLETED" \
        or manifest.get("completed") is not True \
        or not isinstance(manifest.get("k6ExitCode"), int) \
        or isinstance(manifest.get("k6ExitCode"), bool):
    raise SystemExit(1)

def parse_utc(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise SystemExit(1)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise SystemExit(1)
    if parsed.tzinfo != timezone.utc:
        raise SystemExit(1)
    return parsed

started = parse_utc(manifest.get("startedAtUtc"))
finished = parse_utc(manifest.get("finishedAtUtc"))
if finished < started:
    raise SystemExit(1)
print(f"{manifest['startedAtUtc']}\t{manifest['finishedAtUtc']}")
PY
}

write_room_k6_execution() {
  local bundle="$1" app_repo="$2" stack_id="$3" target_https_url="$4" started_at="$5"
  local prepare_code="$6" resource_query_code="$7" before_snapshot_code="$8" k6_code="$9" after_snapshot_code="${10}" execution_options_file="${11}"
  local finished_at
  finished_at="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  "$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/room-k6-bundle.py")" write-execution \
    --bundle "$bundle" \
    --app-root "$app_repo" \
    --release-sha "$RELEASE_SHA" \
    --stack-id "$stack_id" \
    --target-https-url "$target_https_url" \
    --started-at "$started_at" \
    --finished-at "$finished_at" \
    --k6-version "$K6_VERSION" \
    --prepare-exit-code "$prepare_code" \
    --resource-query-exit-code "$resource_query_code" \
    --before-snapshot-exit-code "$before_snapshot_code" \
    --k6-exit-code "$k6_code" \
    --after-snapshot-exit-code "$after_snapshot_code" \
    --execution-options-file "$execution_options_file"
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
  SECRET_NAME="$name" SECRET_VALUE="$value" "$PYTHON_BIN" -c \
    'import json,os,sys; json.dump({"Name":os.environ["SECRET_NAME"],"Type":"SecureString","Overwrite":True,"Value":os.environ["SECRET_VALUE"]}, sys.stdout)' \
    > "$tmp"
  aws ssm put-parameter --cli-input-json "file://$(host_path "$tmp")" \
    --output text --query Version >/dev/null
  rm -f "$tmp"
}

cmd_secrets() {
  need aws; select_python3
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
  existing="$(aws ssm get-parameters-by-path --path "$prefix" --recursive \
                --query 'Parameters[].Name' --output text 2>/dev/null || true)"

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

# ECR 태그가 이미 있으면 immutable repository에서도 같은 release를 재실행할 수
# 있도록 build를 건너뛰고 digest만 재사용한다.
ecr_digest_for_tag() {
  local repository="$1" tag="$2" digest hex
  digest="$(aws ecr describe-images \
    --repository-name "$repository" \
    --image-ids "imageTag=$tag" \
    --query 'imageDetails[0].imageDigest' \
    --output text 2>/dev/null || true)"
  case "$digest" in
    sha256:*) ;;
    *) return 1 ;;
  esac
  hex="${digest#sha256:}"
  case "$hex" in *[!0-9a-f]* | "") return 1 ;; esac
  [ "${#hex}" -eq 64 ] || return 1
  printf '%s\n' "$digest"
}

publish_release_image() {
  local label="$1" repository="$2" context="$3" dockerfile="${4:-}"
  local image_ref="$IMAGE_NAMESPACE/$label:$RELEASE_SHA" digest

  if digest="$(ecr_digest_for_tag "$repository" "$RELEASE_SHA")"; then
    echo "ECR $label 이미지 재사용: $RELEASE_SHA ($digest)" >&2
  else
    echo "ECR $label 이미지 build/push: $RELEASE_SHA" >&2
    if [ -n "$dockerfile" ]; then
      docker buildx build --platform linux/arm64 \
        --build-arg "ALBAM_MATE_REVISION=$RELEASE_SHA" \
        --file "$(host_path "$dockerfile")" \
        --tag "$image_ref" --push "$(host_path "$context")" >&2
    else
      docker buildx build --platform linux/arm64 \
        --build-arg "ALBAM_MATE_REVISION=$RELEASE_SHA" \
        --tag "$image_ref" --push "$(host_path "$context")" >&2
    fi
    digest="$(ecr_digest_for_tag "$repository" "$RELEASE_SHA")" \
      || die "ECR $label 이미지 push 후 digest를 찾지 못했습니다: $image_ref"
  fi
  printf '%s\n' "$digest"
}

update_perf_env_images() {
  local env_file="$REPO_ROOT/perf.env" tmp
  tmp="$(mktemp "$WORK_DIR/.perf.env.XXXXXX")"
  chmod 600 "$tmp"
  awk -v release="$RELEASE_SHA" -v backend="$1" -v web="$2" '
    /^RELEASE_SHA=/    { print "RELEASE_SHA=" release; found_release=1; next }
    /^BACKEND_IMAGE=/  { print "BACKEND_IMAGE=" backend; found_backend=1; next }
    /^WEB_IMAGE=/      { print "WEB_IMAGE=" web; found_web=1; next }
    { print }
    END {
      if (!found_release) print "RELEASE_SHA=" release
      if (!found_backend) print "BACKEND_IMAGE=" backend
      if (!found_web) print "WEB_IMAGE=" web
    }
  ' "$env_file" > "$tmp" || { rm -f "$tmp"; die "perf.env 갱신에 실패했습니다."; }
  mv "$tmp" "$env_file"
}

cmd_release() (
  local requested_release=""
  case "$#" in
    0) ;;
    2)
      [ "$1" = "--sha" ] || die "release 옵션은 --sha <40자리 commit SHA>만 지원합니다."
      requested_release="$2"
      ;;
    *) die "사용법: ./run.sh release [--sha <40자리 commit SHA>]" ;;
  esac

  if [ -n "$requested_release" ]; then
    case "$requested_release" in
      *[!0-9a-f]* | "") die "release --sha는 40자리 소문자 commit SHA여야 합니다: $requested_release" ;;
    esac
    [ "${#requested_release}" -eq 40 ] \
      || die "release --sha는 40자리 commit SHA여야 합니다: $requested_release"
  fi

  need aws; need docker; need git; need terraform
  load_publish_env

  local app_repo registry image_namespace backend_repository web_repository
  app_repo="$(resolve_app_repo)" \
    || die "앱 저장소 경로를 찾을 수 없습니다: $APP_REPO"
  app_repo="$(host_path "$app_repo")"

  if [ -n "$requested_release" ]; then
    local app_head upstream_ref upstream_head
    RELEASE_SHA="$requested_release"
    git -C "$app_repo" cat-file -e "${RELEASE_SHA}^{commit}" 2>/dev/null \
      || die "앱 저장소($app_repo)에 명시한 release commit이 없습니다: $RELEASE_SHA"
    git -C "$app_repo" diff --quiet HEAD -- . \
      && git -C "$app_repo" diff --cached --quiet HEAD -- . \
      || die "지정 release 앱 워크트리가 깨끗하지 않습니다: $app_repo"
    app_head="$(git -C "$app_repo" rev-parse HEAD)"
    [ "$app_head" = "$RELEASE_SHA" ] \
      || die "지정 release SHA가 앱 워크트리 HEAD와 다릅니다: $RELEASE_SHA != $app_head"
    upstream_ref="$(git -C "$app_repo" rev-parse --abbrev-ref --symbolic-full-name '@{upstream}')" \
      || die "지정 release 브랜치에 원격 추적 브랜치가 없습니다."
    git -C "$app_repo" fetch origin develop
    git -C "$app_repo" fetch origin
    upstream_head="$(git -C "$app_repo" rev-parse "$upstream_ref")"
    [ "$upstream_head" = "$RELEASE_SHA" ] \
      || die "지정 release SHA가 원격 추적 브랜치($upstream_ref) HEAD와 다릅니다."
  else
    echo "origin/develop 최신 커밋을 확인합니다..."
    git -C "$app_repo" fetch origin develop
    RELEASE_SHA="$(git -C "$app_repo" rev-parse origin/develop)"
  fi
  case "$RELEASE_SHA" in
    *[!0-9a-f]* | "") die "release SHA 형식이 잘못되었습니다: $RELEASE_SHA" ;;
  esac
  [ "${#RELEASE_SHA}" -eq 40 ] || die "release SHA가 40자 전체가 아닙니다: $RELEASE_SHA"
  echo "배포할 release: $RELEASE_SHA"

  registry="${IMAGE_NAMESPACE%%/*}"
  image_namespace="${IMAGE_NAMESPACE#*/}"
  backend_repository="$image_namespace/backend"
  web_repository="$image_namespace/web"
  aws ecr describe-repositories \
    --repository-names "$backend_repository" "$web_repository" \
    --output json >/dev/null 2>&1 \
    || die "ECR 저장소가 없습니다. bootstrap을 먼저 적용하세요: $backend_repository, $web_repository"

  mkdir -p "$WORK_DIR"
  local source_dir
  source_dir="$(mktemp -d "$WORK_DIR/release-src.XXXXXX")"
  trap 'rm -rf "$source_dir"' EXIT
  git -C "$app_repo" archive --format=tar "$RELEASE_SHA" \
    | tar -x -C "$source_dir"

  aws ecr get-login-password --region "$AWS_REGION" \
    | docker login --username AWS --password-stdin "$registry" >/dev/null

  local backend_digest web_digest
  backend_digest="$(publish_release_image backend "$backend_repository" "$source_dir")"
  web_digest="$(publish_release_image web "$web_repository" \
    "$source_dir/frontend" "$source_dir/frontend/Dockerfile.production")"

  update_perf_env_images \
    "$IMAGE_NAMESPACE/backend@$backend_digest" \
    "$IMAGE_NAMESPACE/web@$web_digest"
  echo "perf.env에 $RELEASE_SHA 이미지 digest를 기록했습니다."

  # infra가 내려간 경우 apply로 다시 만들고, 올라와 있으면 변경 없이 deploy만 진행한다.
  cmd_up
)

cmd_up_locked() {
  tf apply "$@"
  echo "인프라 생성 완료. 앱 배포를 시작합니다..."
  if [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ]; then
    cmd_deploy_locked
  else
    # 최초 잠금 table 도입 apply 뒤에는 새 계약으로 deploy lock을 획득한다.
    cmd_deploy
  fi
  cmd_status
}

cmd_up() {
  need terraform
  load_env; tf_init
  ops_run_lifecycle guard-active cmd_up_locked __up-locked "$@"
}

cmd_deploy_locked() {
  # 비밀값이 없으면 앱이 DB 비밀번호 없이 뜨다가 실패한다. 개수가 아니라
  # 필수 이름이 실제로 있는지 확인한다. 개수만 보면 중간에 끊긴 secrets 실행을
  # 통과시켜 버린다.
  local prefix present missing=""
  prefix="$(tfvar ssm_parameter_prefix)"
  # --output text 는 탭으로 구분하므로 공백으로 정규화해야 매칭된다.
  present="$(aws ssm get-parameters-by-path --path "$prefix" --recursive \
               --query 'Parameters[].Name' --output text 2>/dev/null \
             | tr -s '[:space:]' ' ' || true)"
  for name in ALBAM_MATE_DB_NAME ALBAM_MATE_DB_USER ALBAM_MATE_DB_PASSWORD; do
    case " $present " in *" $prefix/$name "*) ;; *) missing="$missing $name" ;; esac
  done
  [ -z "$missing" ] \
    || die "$prefix 아래에 필수 비밀값이 없습니다:$missing. 먼저 ./run.sh secrets 를 실행하세요."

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
  echo
  echo "배포 완료: $(tf output -raw target_https_url)"
  if [ "$(tf output -raw external_access_enabled)" != "true" ]; then
    echo "다만 지금은 외부에서 접속할 수 없다. terraform.tfvars 의"
    echo "public_access_cidrs 를 채우고 ./run.sh up 을 다시 실행하면 열린다."
  else
    echo "인증서가 스택 전용 자체 서명이라 브라우저 경고가 뜬다. 정상이다."
  fi
}

cmd_deploy() {
  need terraform; need aws
  load_env; tf_init
  ops_run_lifecycle guard-active cmd_deploy_locked __deploy-locked "$@"
}

cmd_loadtest() {
  local script="" fixture=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --fixture)
        [ "$#" -ge 2 ] || die "--fixture 뒤에 JSON 파일 경로가 필요합니다."
        fixture="$2"
        shift 2
        ;;
      --*) die "알 수 없는 loadtest 옵션입니다: $1" ;;
      *)
        [ -z "$script" ] || die "k6 스크립트는 하나만 지정할 수 있습니다: $1"
        script="$1"
        shift
        ;;
    esac
  done
  [ -n "$script" ] || die "k6 스크립트 경로가 필요합니다. 예: ./run.sh loadtest ./my-scenario.js"
  [ -f "$script" ] || die "스크립트를 찾을 수 없습니다: $script"
  [ -z "$fixture" ] || [ -f "$fixture" ] || die "fixture를 찾을 수 없습니다: $fixture"
  need terraform
  load_env; tf_init

  [ -n "$(tf output -raw load_generator_instance_id 2>/dev/null)" ] \
    || die "부하 발생기가 없습니다. terraform.tfvars 에서 load_generator_enabled = true 로 두고 ./run.sh up 을 실행하세요."
  local open
  open="$(tf output -raw load_test_access_enabled 2>/dev/null || echo false)"
  [ "$open" = "true" ] || die "load_test_access_enabled = true 로 두고 ./run.sh up 을 먼저 실행하세요."

  mkdir -p "$WORK_DIR/results"
  cp "$script" "$WORK_DIR/scenario.js"
  local staged_fixture=""
  if [ -n "$fixture" ]; then
    staged_fixture="$WORK_DIR/k6-fixture.json"
    install -m 600 "$fixture" "$staged_fixture"
    K6_LOADTEST_FIXTURE_FILENAME="$(basename "$staged_fixture")"
    export K6_LOADTEST_FIXTURE_FILENAME
  else
    unset K6_LOADTEST_FIXTURE_FILENAME
  fi
  write_ansible_inputs

  # threshold 위반이면 실패로 끝나야 한다. 다만 결과 위치는 알려주고
  # k6 의 종료 코드를 그대로 물려준다.
  local status=0
  play loadtest.yml || status=$?
  if [ -n "$staged_fixture" ]; then
    rm -f "$staged_fixture"
  fi
  unset K6_LOADTEST_FIXTURE_FILENAME
  echo "결과: $WORK_DIR/results/"
  if [ "$status" -ne 0 ]; then
    echo "k6 가 실패로 끝났다 (threshold 위반이거나 요청 실패). 위 로그와 결과 파일을 확인하라." >&2
  fi
  return "$status"
}

ops02_injection() {
  local action="$1" target="$2" delay_ms="$3" run_id="$4" log_file="$5" status=0
  write_ansible_inputs
  play ops02-injection.yml \
    -e "ops02_action=$action" \
    -e "ops02_target_role=$target" \
    -e "ops02_delay_ms=$delay_ms" \
    -e "ops02_run_id=$run_id" \
    > "$log_file" 2>&1 || status=$?
  if [ "$status" -ne 0 ]; then
    echo "OPS-02 $target $action 실패. 로그: $log_file" >&2
    tail -80 "$log_file" >&2 || true
  fi
  return "$status"
}

cmd_ops02_measure_locked() {
  local run_id="" infra_sha="" duration_seconds="${OPS02_DURATION_SECONDS:-120}" db_duration_seconds=60
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --run-id)
        [ "$#" -ge 2 ] || die "--run-id 뒤에 값이 필요합니다."
        run_id="$2"; shift 2
        ;;
      --infra-sha)
        [ "$#" -ge 2 ] || die "--infra-sha 뒤에 값이 필요합니다."
        infra_sha="$2"; shift 2
        ;;
      --duration-seconds)
        [ "$#" -ge 2 ] || die "--duration-seconds 뒤에 값이 필요합니다."
        duration_seconds="$2"; shift 2
        ;;
      *) die "알 수 없는 ops02-measure 옵션입니다: $1" ;;
    esac
  done
  [ -n "$run_id" ] || die "ops02-measure에는 --run-id가 필요합니다."
  [ -n "$infra_sha" ] || die "ops02-measure에는 --infra-sha가 필요합니다."
  case "$run_id" in
    [a-z0-9]* ) ;;
    *) die "OPS-02 Run ID는 영문 소문자 또는 숫자로 시작해야 합니다: $run_id" ;;
  esac
  case "$run_id" in
    *[!a-z0-9._-]*) die "OPS-02 Run ID에는 영문 소문자, 숫자, 점, 밑줄, 하이픈만 사용할 수 있습니다." ;;
  esac
  [ "${#run_id}" -le 48 ] || die "OPS-02 Run ID는 phase suffix를 위해 48자 이하여야 합니다."
  case "$infra_sha" in
    *[!0-9a-f]* | "") die "infra SHA는 40자리 소문자 16진수여야 합니다: $infra_sha" ;;
  esac
  [ "${#infra_sha}" -eq 40 ] || die "infra SHA는 40자리 전체 SHA여야 합니다."
  require_uint_range OPS02_DURATION_SECONDS "$duration_seconds" 60 300
  [ "$RELEASE_SHA" = "$OPS02_APP_MERGE_SHA" ] \
    || die "OPS-02 앱 release는 merge SHA $OPS02_APP_MERGE_SHA 여야 합니다: $RELEASE_SHA"

  local repo_root_native current_infra_sha state_dir manifest_file evidence_dir operations_contract_file log_group environment
  repo_root_native="$(host_path "$REPO_ROOT")"
  current_infra_sha="$(git -C "$repo_root_native" rev-parse HEAD)"
  [ "$current_infra_sha" = "$infra_sha" ] \
    || die "현재 infra HEAD가 고정 merge SHA와 다릅니다: $current_infra_sha != $infra_sha"
  [ -z "$(git -C "$repo_root_native" status --porcelain=v1 --untracked-files=all)" ] \
    || die "OPS-02 실측은 깨끗한 infra merge SHA에서만 실행합니다."

  state_dir="$WORK_DIR/ops02/$run_id"
  manifest_file="$state_dir/manifest.json"
  evidence_dir="$state_dir/evidence"
  operations_contract_file="$state_dir/operations-contract.json"
  [ ! -e "$state_dir" ] || die "같은 OPS-02 Run ID가 이미 존재합니다: $state_dir"
  [ ! -e "$WORK_DIR/ops02/teardown-block.json" ] \
    || die "완료되지 않은 OPS-02 실측이 teardown을 차단하고 있습니다: $WORK_DIR/ops02/teardown-block.json"
  mkdir -p "$state_dir"
  printf '{"runId":"%s","appMergeSha":"%s","infraMergeSha":"%s","blockedAt":"%s"}\n' \
    "$run_id" "$OPS02_APP_MERGE_SHA" "$infra_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$WORK_DIR/ops02/teardown-block.json"
  printf '{"status":"RUNNING","pid":%s,"runId":"%s","appMergeSha":"%s","infraMergeSha":"%s","startedAt":"%s"}\n' \
    "$$" "$run_id" "$OPS02_APP_MERGE_SHA" "$infra_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$state_dir/run-state.json"

  OPS02_ACTIVE_INJECTION=""
  OPS02_CLEANUP_FAILED=0
  OPS02_CLEANUP_RUN_ID="$run_id"
  OPS02_CLEANUP_STATE_DIR="$state_dir"
  cleanup_active_injection() {
    [ -n "${OPS02_ACTIVE_INJECTION:-}" ] || return 0
    local cleanup_delay=400
    [ "$OPS02_ACTIVE_INJECTION" = "postgres" ] && cleanup_delay=1500
    if ops02_injection clear "$OPS02_ACTIVE_INJECTION" "$cleanup_delay" "$OPS02_CLEANUP_RUN_ID" \
        "$OPS02_CLEANUP_STATE_DIR/cleanup-${OPS02_ACTIVE_INJECTION}-$(date -u +%H%M%S).log"; then
      OPS02_ACTIVE_INJECTION=""
      return 0
    fi
    OPS02_CLEANUP_FAILED=1
    return 1
  }
  trap 'cleanup_active_injection || true' EXIT
  trap 'cleanup_active_injection || true; exit 130' INT
  trap 'cleanup_active_injection || true; exit 143' TERM

  CAPACITY_PROFILE_ACK=auth-notification-perf-v1 \
    ALBAM_MATE_RUN_ID="$run_id-baseline" OPS02_PHASE=baseline \
    ALBAM_MATE_RELEASE="$RELEASE_SHA" OPS02_RATE=1 \
    OPS02_DURATION_SECONDS="$duration_seconds" OPS02_PRE_ALLOCATED_VUS=10 OPS02_MAX_VUS=50 \
    bash "$REPO_ROOT/run-auth-notification.sh" loadtest ops02-latency-saturation

  OPS02_ACTIVE_INJECTION=app2
  ops02_injection apply app2 400 "$run_id" "$state_dir/apply-app2.log"
  CAPACITY_PROFILE_ACK=auth-notification-perf-v1 \
    ALBAM_MATE_RUN_ID="$run_id-slow-request" OPS02_PHASE=slow-request \
    ALBAM_MATE_RELEASE="$RELEASE_SHA" OPS02_RATE=2 \
    OPS02_DURATION_SECONDS="$duration_seconds" OPS02_PRE_ALLOCATED_VUS=10 OPS02_MAX_VUS=50 \
    bash "$REPO_ROOT/run-auth-notification.sh" loadtest ops02-latency-saturation
  cleanup_active_injection

  OPS02_ACTIVE_INJECTION=postgres
  ops02_injection apply postgres 1500 "$run_id" "$state_dir/apply-postgres.log"
  CAPACITY_PROFILE_ACK=auth-notification-perf-v1 \
    ALBAM_MATE_RUN_ID="$run_id-db-pool-wait" OPS02_PHASE=db-pool-wait \
    ALBAM_MATE_RELEASE="$RELEASE_SHA" OPS02_RATE=4 \
    OPS02_DURATION_SECONDS="$db_duration_seconds" OPS02_PRE_ALLOCATED_VUS=100 OPS02_MAX_VUS=100 \
    bash "$REPO_ROOT/run-auth-notification.sh" loadtest ops02-latency-saturation
  cleanup_active_injection

  CAPACITY_PROFILE_ACK=auth-notification-perf-v1 \
    ALBAM_MATE_RUN_ID="$run_id-recovery" OPS02_PHASE=recovery \
    ALBAM_MATE_RELEASE="$RELEASE_SHA" OPS02_RATE=1 \
    OPS02_DURATION_SECONDS="$duration_seconds" OPS02_PRE_ALLOCATED_VUS=10 OPS02_MAX_VUS=50 \
    bash "$REPO_ROOT/run-auth-notification.sh" loadtest ops02-latency-saturation

  [ "$OPS02_CLEANUP_FAILED" -eq 0 ] || die "OPS-02 injection 정리가 실패했습니다. teardown 전에 수동 확인이 필요합니다."
  environment="$(tfvar_or_default environment perf)"
  python3 "$(host_path "$REPO_ROOT/scripts/build-ops02-run-manifest.py")" \
    --results-dir "$(host_path "$WORK_DIR/results")" \
    --run-prefix "$run_id" \
    --environment "$environment" \
    --app-sha "$OPS02_APP_MERGE_SHA" \
    --infra-sha "$infra_sha" \
    --output "$(host_path "$manifest_file")"

  tf output -json operations_contract > "$operations_contract_file"

  log_group="$(tf output -raw ops02_nginx_timing_log_group)"
  local attempt=1 evidence_status=3
  while [ "$attempt" -le 15 ]; do
    python3 "$(host_path "$REPO_ROOT/scripts/collect-ops02-evidence.py")" \
      --manifest "$(host_path "$manifest_file")" \
      --output-dir "$(host_path "$evidence_dir")" \
      --region "$AWS_REGION" \
      --log-group "$log_group" \
      --operations-contract "$(host_path "$operations_contract_file")" \
      && evidence_status=0 || evidence_status=$?
    [ "$evidence_status" -eq 0 ] && break
    echo "CloudWatch 증거가 아직 VALID가 아닙니다 ($attempt/15). 60초 뒤 같은 Run을 재조회합니다."
    attempt=$((attempt + 1))
    [ "$attempt" -le 15 ] && sleep 60
  done
  [ "$evidence_status" -eq 0 ] \
    || die "OPS-02 evidence가 15회 재조회 뒤에도 VALID가 아닙니다. 증거를 보존하고 teardown을 중단합니다."

  trap - EXIT INT TERM
  printf '{"status":"COMPLETED","pid":%s,"runId":"%s","appMergeSha":"%s","infraMergeSha":"%s","finishedAt":"%s","evidence":"evidence/ops02-evidence.json","cleanupVerified":true}\n' \
    "$$" "$run_id" "$OPS02_APP_MERGE_SHA" "$infra_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$state_dir/run-state.json"
  rm -f "$WORK_DIR/ops02/teardown-block.json"
  echo "OPS-02 실측 완료: $state_dir"
  echo "증거 검증 완료 전에는 destroy하지 않았습니다."
}

cmd_ops02_measure() {
  need terraform; need aws; need git; need python3; need bash
  load_env; tf_init
  ops_run_lifecycle guard-active cmd_ops02_measure_locked __ops02-measure-locked "$@"
}

ops03_injection() {
  local action="$1" target="$2" run_id="$3" log_file="$4" status=0
  write_ansible_inputs
  play ops03-injection.yml \
    -e "ops03_action=$action" \
    -e "ops03_target_role=$target" \
    -e "ops03_run_id=$run_id" \
    > "$log_file" 2>&1 || status=$?
  if [ "$status" -ne 0 ]; then
    echo "OPS-03 $target $action 실패. 로그: $log_file" >&2
    tail -80 "$log_file" >&2 || true
  fi
  return "$status"
}

ops03_probe() {
  local family="$1" log_file="$2" status=0
  write_ansible_inputs
  play ops03-probe.yml -e "ops03_expected_status_family=$family" \
    > "$log_file" 2>&1 || status=$?
  if [ "$status" -ne 0 ]; then
    echo "OPS-03 HTTP ${family}xx probe 실패. 로그: $log_file" >&2
    tail -80 "$log_file" >&2 || true
  fi
  return "$status"
}

cmd_ops03_measure_locked() {
  local run_id="" infra_sha="" alarm_wait_seconds="${OPS03_ALARM_WAIT_SECONDS:-150}"
  local recovery_wait_seconds="${OPS03_RECOVERY_WAIT_SECONDS:-180}"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --run-id)
        [ "$#" -ge 2 ] || die "--run-id 뒤에 값이 필요합니다."
        run_id="$2"; shift 2
        ;;
      --infra-sha)
        [ "$#" -ge 2 ] || die "--infra-sha 뒤에 값이 필요합니다."
        infra_sha="$2"; shift 2
        ;;
      *) die "알 수 없는 ops03-measure 옵션입니다: $1" ;;
    esac
  done
  [ -n "$run_id" ] || die "ops03-measure에는 --run-id가 필요합니다."
  [ -n "$infra_sha" ] || die "ops03-measure에는 --infra-sha가 필요합니다."
  case "$run_id" in
    [a-z0-9]* ) ;;
    *) die "OPS-03 Run ID는 영문 소문자 또는 숫자로 시작해야 합니다: $run_id" ;;
  esac
  case "$run_id" in
    *[!a-z0-9._-]*) die "OPS-03 Run ID에는 영문 소문자, 숫자, 점, 밑줄, 하이픈만 사용할 수 있습니다." ;;
  esac
  [ "${#run_id}" -le 48 ] || die "OPS-03 Run ID는 48자 이하여야 합니다."
  case "$infra_sha" in
    *[!0-9a-f]* | "") die "infra SHA는 40자리 소문자 16진수여야 합니다: $infra_sha" ;;
  esac
  [ "${#infra_sha}" -eq 40 ] || die "infra SHA는 40자리 전체 SHA여야 합니다."
  require_uint_range OPS03_ALARM_WAIT_SECONDS "$alarm_wait_seconds" 60 300
  require_uint_range OPS03_RECOVERY_WAIT_SECONDS "$recovery_wait_seconds" 60 300
  [ "$RELEASE_SHA" = "$OPS03_APP_MERGE_SHA" ] \
    || die "OPS-03 앱 release는 merge SHA $OPS03_APP_MERGE_SHA 여야 합니다: $RELEASE_SHA"

  local repo_root_native current_infra_sha state_dir manifest_file evidence_dir operations_contract_file
  local initial_alarms_file log_group environment stack_id project_name
  repo_root_native="$(host_path "$REPO_ROOT")"
  current_infra_sha="$(git -C "$repo_root_native" rev-parse HEAD)"
  [ "$current_infra_sha" = "$infra_sha" ] \
    || die "현재 infra HEAD가 고정 merge SHA와 다릅니다: $current_infra_sha != $infra_sha"
  [ -z "$(git -C "$repo_root_native" status --porcelain=v1 --untracked-files=all)" ] \
    || die "OPS-03 실측은 깨끗한 infra merge SHA에서만 실행합니다."
  [ "$(tf output -raw load_test_access_enabled 2>/dev/null)" = "true" ] \
    || die "OPS-03 4xx/5xx probe에는 load_test_access_enabled = true가 필요합니다."

  state_dir="$WORK_DIR/ops03/$run_id"
  manifest_file="$state_dir/manifest.json"
  evidence_dir="$state_dir/evidence"
  operations_contract_file="$state_dir/operations-contract.json"
  initial_alarms_file="$state_dir/initial-alarms.json"
  [ ! -e "$state_dir" ] || die "같은 OPS-03 Run ID가 이미 존재합니다: $state_dir"
  [ ! -e "$WORK_DIR/ops03/teardown-block.json" ] \
    || die "완료되지 않은 OPS-03 실측이 teardown을 차단하고 있습니다."
  mkdir -p "$state_dir"
  printf '{"runId":"%s","appMergeSha":"%s","infraMergeSha":"%s","blockedAt":"%s"}\n' \
    "$run_id" "$OPS03_APP_MERGE_SHA" "$infra_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$WORK_DIR/ops03/teardown-block.json"
  printf '{"status":"RUNNING","pid":%s,"runId":"%s","appMergeSha":"%s","infraMergeSha":"%s","startedAt":"%s"}\n' \
    "$$" "$run_id" "$OPS03_APP_MERGE_SHA" "$infra_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$state_dir/run-state.json"

  OPS03_ACTIVE_INJECTION=""
  OPS03_CLEANUP_RUN_ID="$run_id"
  OPS03_CLEANUP_STATE_DIR="$state_dir"
  cleanup_active_ops03_injection() {
    [ -n "${OPS03_ACTIVE_INJECTION:-}" ] || return 0
    if ops03_injection start "$OPS03_ACTIVE_INJECTION" "$OPS03_CLEANUP_RUN_ID" \
        "$OPS03_CLEANUP_STATE_DIR/cleanup-${OPS03_ACTIVE_INJECTION}-$(date -u +%H%M%S).log"; then
      OPS03_ACTIVE_INJECTION=""
      return 0
    fi
    return 1
  }
  trap 'cleanup_active_ops03_injection || true' EXIT
  trap 'cleanup_active_ops03_injection || true; exit 130' INT
  trap 'cleanup_active_ops03_injection || true; exit 143' TERM

  environment="$(tfvar_or_default environment perf)"
  stack_id="$(tfvar stack_id)"
  project_name="$(tfvar_or_default project_name albam-mate)"
  tf output -json operations_contract > "$operations_contract_file"

  local baseline_start baseline_end redis_down_start redis_down_end redis_recovery_start redis_recovery_end
  local scheduler_failure_start scheduler_failure_end scheduler_recovery_start scheduler_recovery_end
  baseline_start="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  ops03_probe 4 "$state_dir/probe-baseline-4xx.log"
  sleep "$alarm_wait_seconds"
  baseline_end="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  aws cloudwatch describe-alarms \
    --alarm-name-prefix "$project_name-$stack_id-ops03-" \
    --output json > "$initial_alarms_file"

  redis_down_start="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  OPS03_ACTIVE_INJECTION=redis
  ops03_injection stop redis "$run_id" "$state_dir/stop-redis.log"
  sleep 20
  ops03_probe 5 "$state_dir/probe-redis-down-5xx.log"
  sleep "$alarm_wait_seconds"
  redis_down_end="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  redis_recovery_start="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  cleanup_active_ops03_injection
  sleep "$recovery_wait_seconds"
  redis_recovery_end="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  scheduler_failure_start="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  OPS03_ACTIVE_INJECTION=postgres
  ops03_injection stop postgres "$run_id" "$state_dir/stop-postgres.log"
  sleep 20
  sleep "$alarm_wait_seconds"
  scheduler_failure_end="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  scheduler_recovery_start="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  cleanup_active_ops03_injection
  sleep "$recovery_wait_seconds"
  scheduler_recovery_end="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  python3 "$(host_path "$REPO_ROOT/scripts/build-ops03-run-manifest.py")" \
    --environment "$environment" --stack-id "$stack_id" \
    --app-sha "$OPS03_APP_MERGE_SHA" --infra-sha "$infra_sha" \
    --baseline-4xx-start "$baseline_start" --baseline-4xx-end "$baseline_end" \
    --redis-down-5xx-start "$redis_down_start" --redis-down-5xx-end "$redis_down_end" \
    --redis-recovery-start "$redis_recovery_start" --redis-recovery-end "$redis_recovery_end" \
    --scheduler-failure-start "$scheduler_failure_start" --scheduler-failure-end "$scheduler_failure_end" \
    --scheduler-recovery-start "$scheduler_recovery_start" --scheduler-recovery-end "$scheduler_recovery_end" \
    --output "$(host_path "$manifest_file")"
  log_group="$(tf output -raw ops03_events_log_group)"

  local attempt=1 evidence_status=3
  while [ "$attempt" -le 15 ]; do
    python3 "$(host_path "$REPO_ROOT/scripts/collect-ops03-evidence.py")" \
      --manifest "$(host_path "$manifest_file")" \
      --operations-contract "$(host_path "$operations_contract_file")" \
      --initial-alarms "$(host_path "$initial_alarms_file")" \
      --output-dir "$(host_path "$evidence_dir")" \
      --region "$AWS_REGION" --log-group "$log_group" \
      && evidence_status=0 || evidence_status=$?
    [ "$evidence_status" -eq 0 ] && break
    echo "CloudWatch OPS-03 증거가 아직 VALID가 아닙니다 ($attempt/15). 60초 뒤 같은 Run을 재조회합니다."
    attempt=$((attempt + 1))
    [ "$attempt" -le 15 ] && sleep 60
  done
  [ "$evidence_status" -eq 0 ] \
    || die "OPS-03 evidence가 15회 재조회 뒤에도 VALID가 아닙니다. 증거를 보존하고 teardown을 중단합니다."

  trap - EXIT INT TERM
  printf '{"status":"AWAITING_SNS_CONFIRMATION","pid":%s,"runId":"%s","appMergeSha":"%s","infraMergeSha":"%s","finishedAt":"%s","evidence":"evidence/ops03-evidence.json","cleanupVerified":true}\n' \
    "$$" "$run_id" "$OPS03_APP_MERGE_SHA" "$infra_sha" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$state_dir/run-state.json"
  echo "OPS-03 자동 증거 수집 완료: $state_dir"
  echo "SNS 경고·복구 이메일 실제 수신 확인 전에는 destroy하지 않습니다."
}

cmd_ops03_measure() {
  need terraform; need aws; need git; need python3; need bash
  python3 -c 'import boto3' >/dev/null 2>&1 \
    || die "OPS-03 CloudWatch evidence 수집에는 현재 python3 환경의 boto3가 필요합니다."
  load_env; tf_init
  ops_run_lifecycle guard-active cmd_ops03_measure_locked __ops03-measure-locked "$@"
}

cmd_ops03_confirm_sns_locked() {
  local run_id="" confirm_stack_id=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --run-id) run_id="${2:-}"; shift 2 ;;
      --confirm-stack-id) confirm_stack_id="${2:-}"; shift 2 ;;
      *) die "알 수 없는 ops03-confirm-sns 옵션입니다: $1" ;;
    esac
  done
  [ -n "$run_id" ] || die "ops03-confirm-sns에는 --run-id가 필요합니다."
  [ "$confirm_stack_id" = "$(tfvar stack_id)" ] || die "--confirm-stack-id가 현재 stack과 다릅니다."
  local state_dir="$WORK_DIR/ops03/$run_id" state_file="$WORK_DIR/ops03/$run_id/run-state.json"
  [ -f "$state_file" ] || die "OPS-03 run-state를 찾을 수 없습니다: $state_file"
  grep -q '"status":"AWAITING_SNS_CONFIRMATION"' "$state_file" \
    || die "OPS-03 Run이 SNS 확인 대기 상태가 아닙니다."
  local actor_arn confirmed_at
  actor_arn="$(aws sts get-caller-identity --query Arn --output text)"
  confirmed_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf '{"schemaVersion":1,"runId":"%s","stackId":"%s","confirmedAt":"%s","actorArn":"%s","warningAndRecoveryReceived":true}\n' \
    "$run_id" "$confirm_stack_id" "$confirmed_at" "$actor_arn" > "$state_dir/sns-confirmation.json"
  printf '{"status":"COMPLETED","runId":"%s","appMergeSha":"%s","finishedAt":"%s","evidence":"evidence/ops03-evidence.json","snsConfirmation":"sns-confirmation.json","cleanupVerified":true}\n' \
    "$run_id" "$OPS03_APP_MERGE_SHA" "$confirmed_at" > "$state_file"
  rm -f "$WORK_DIR/ops03/teardown-block.json"
  echo "OPS-03 SNS 경고·복구 수신 확인 완료: $state_dir"
}

cmd_ops03_confirm_sns() {
  need terraform; need aws
  load_env; tf_init
  ops_run_lifecycle guard-active cmd_ops03_confirm_sns_locked __ops03-confirm-sns-locked "$@"
}

cmd_down_locked() {
  [ ! -e "$WORK_DIR/ops02/teardown-block.json" ] \
    || die "OPS-02 evidence가 완료되지 않아 destroy를 거부합니다: $WORK_DIR/ops02/teardown-block.json"
  [ ! -e "$WORK_DIR/ops03/teardown-block.json" ] \
    || die "OPS-03 evidence 또는 SNS 수신 확인이 완료되지 않아 destroy를 거부합니다: $WORK_DIR/ops03/teardown-block.json"
  tf destroy -input=false -auto-approve
  rm -rf "$BUNDLE_DIR" "$WORK_DIR/inventory.yml" "$WORK_DIR/vars.yml"
  echo "삭제 완료. 결과는 $WORK_DIR/results/ 에 남아 있습니다."
}

# ROOM bundle은 앱이 render-bundle으로 만든 뒤에만 이 명령으로 넘긴다.
# 로컬 controller는 DB나 k6를 실행하지 않고, 앱의 DB-free bundle CLI와
# 원격 Ansible transport를 순서대로 연결한다.
cmd_room_k6() {
  [ "$#" -eq 1 ] || die "ROOM k6 bundle 경로 하나만 지정하세요. 예: ./run.sh room-k6 ../albam-mate/build/k6/room/<run-id>/<fixture-id>"

  local bundle_input="$1" app_repo bundle validation run_id fixture_id scenario
  local execution_options_file stage_dir stack_id target_https_url started_at
  local prepare_code=null resource_query_code=null before_snapshot_code=null k6_code=null after_snapshot_code=null
  local status=0 k6_transport_status=0 after_snapshot_status=0 diagnosis_status=0
  local t3_stop_status=0 t3_manifest_window_status=0 t3_window="" t3_window_started_at t3_window_finished_at
  local resource_collection_enabled=true

  need terraform; need node; select_python3
  load_env
  app_repo="$(resolve_app_repo)" \
    || die "APP_REPO 경로를 찾을 수 없습니다: $APP_REPO"
  app_repo="$(host_path "$app_repo")"

  # controller가 Node를 실행하기 전에 bundle 경로·symbolic link·release 결속부터
  # 확인한다. 이 단계가 실패하면 Terraform, AWS, DB를 건드리지 않는다.
  validation="$("$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/room-k6-bundle.py")" validate \
    --bundle "$bundle_input" \
    --app-root "$app_repo" \
    --release-sha "$RELEASE_SHA")" \
    || die "ROOM k6 bundle의 infra transport/release 검증에 실패했습니다."
  IFS=$'\t' read -r bundle run_id fixture_id <<< "$validation"
  [ -n "$bundle" ] && [ -n "$run_id" ] && [ -n "$fixture_id" ] \
    || die "ROOM k6 bundle 검증 결과가 불완전합니다."
  scenario="$($PYTHON_BIN - "$bundle/manifest.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    manifest = json.load(source)
scenario = manifest.get("options", {}).get("scenario")
if scenario not in {"t1", "t2", "t3", "t4", "t5"}:
    raise SystemExit(1)
print(scenario)
PY
)" || die "ROOM k6 bundle scenario를 확인하지 못했습니다."

  # app은 검증된 bundle의 manifest·hash·fixture plan·SQL 계약을 확인한다.
  node "$bundle/tools/fixture.mjs" validate --for-execution --bundle "$bundle" >/dev/null \
    || die "앱 ROOM k6 bundle 검증에 실패했습니다."

  # default·범위 해석은 앱 bundle CLI가 맡고, infra는 생성된 JSON만 전송한다.
  node "$bundle/tools/fixture.mjs" execution-options --bundle "$bundle" >/dev/null \
    || die "앱 ROOM k6 execution options 생성에 실패했습니다."
  execution_options_file="$bundle/execution-options.json"
  [ -f "$execution_options_file" ] \
    || die "앱 ROOM k6 execution-options.json을 찾을 수 없습니다."

  tf_init
  [ -n "${ROOM_K6_FIXTURE_PASSWORD:-}" ] \
    || die "ROOM_K6_FIXTURE_PASSWORD 환경 변수가 필요합니다."
  [ -n "$(tf output -raw load_generator_instance_id 2>/dev/null)" ] \
    || die "부하 발생기가 없습니다. terraform.tfvars 에서 load_generator_enabled = true 로 두고 ./run.sh up 을 실행하세요."
  [ "$(tf output -raw load_test_access_enabled 2>/dev/null || echo false)" = "true" ] \
    || die "load_test_access_enabled = true 로 두고 ./run.sh up 을 먼저 실행하세요."
  stack_id="$(tf output -raw stack_id)"
  target_https_url="$(tf output -raw target_https_url)"

  stage_dir="$WORK_DIR/room-k6/$run_id/$fixture_id"
  [ ! -e "$stage_dir" ] \
    || die "이전 ROOM transport staging이 남아 있습니다: $stage_dir"
  mkdir -p "$stage_dir" || die "ROOM transport staging을 만들지 못했습니다: $stage_dir"
  chmod 700 "$stage_dir" || { rmdir "$stage_dir" 2>/dev/null || true; die "ROOM transport staging 권한을 설정하지 못했습니다."; }
  started_at="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

  # 이 함수가 지우는 것은 infra controller의 임시 전송 파일뿐이다. bundle의
  # fixture·원시 결과·앱 진단 산출물은 보존한다.
  finish_room_k6() {
    local final_status="$1" aggregate_status=0
    if ! write_room_k6_execution \
      "$bundle" "$app_repo" "$stack_id" "$target_https_url" "$started_at" \
      "$prepare_code" "$resource_query_code" "$before_snapshot_code" "$k6_code" "$after_snapshot_code" "$execution_options_file"; then
      echo "infra-execution.json을 기록하지 못했습니다." >&2
      [ "$final_status" -ne 0 ] || final_status=1
    fi
    if ! "$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/refresh-room-k6-summary-digest.py")" \
      --bundle "$bundle" \
      --run-id "$run_id" \
      --fixture-id "$fixture_id"; then
      echo "정규화된 ROOM k6 summary digest를 run manifest에 반영하지 못했습니다." >&2
      [ "$final_status" -ne 0 ] || final_status=1
    fi
    if [ "$scenario" = "t3" ]; then
      if "$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/aggregate-room-k6-t3-signals.py")" \
        --bundle "$bundle" \
        --output "$bundle/t3-signals.json"; then
        :
      else
        aggregate_status=$?
        echo "T3 resource signal 집계가 실패했습니다. t3-signals.json은 PASS artifact로 생성하지 않습니다." >&2
        [ "$final_status" -ne 0 ] || final_status="$aggregate_status"
      fi
    fi
    if "$PYTHON_BIN" "$(host_path "$REPO_ROOT/scripts/aggregate-room-k6-resource-signals.py")" \
      --bundle "$bundle" \
      --output "$bundle/resource-signals.json"; then
      :
    else
      aggregate_status=$?
      echo "ROOM resource signal 집계가 실패했습니다. resource-signals.json은 PASS artifact로 생성하지 않습니다." >&2
      [ "$final_status" -ne 0 ] || final_status="$aggregate_status"
    fi
    # 최종 결과의 의미와 PASS/FAIL 판정은 앱 bundle CLI가 소유한다.
    if node "$bundle/tools/fixture.mjs" aggregate --bundle "$bundle" >/dev/null; then
      :
    else
      aggregate_status=$?
      echo "앱 ROOM k6 final-result 집계에 실패했습니다. raw artifact는 bundle에 남아 있습니다." >&2
      [ "$final_status" -ne 0 ] || final_status="$aggregate_status"
    fi
    rm -rf "$stage_dir"
    return "$final_status"
  }

  if write_room_k6_ansible_inputs "$run_id" "$fixture_id" "$stage_dir" "$execution_options_file" "$scenario"; then
    :
  else
    status=$?
    finish_room_k6 "$status"
    return $?
  fi

  rm -f "$stage_dir/prepare.rc"
  if play_room_k6 "$bundle" "$run_id" "$fixture_id" --tags room-k6-prepare; then
    :
  else
    status=$?
  fi
  prepare_code="$(room_k6_read_exit_code "$stage_dir/prepare.rc")"
  if [ "$status" -ne 0 ]; then
    finish_room_k6 "$status"
    return $?
  fi

  rm -f "$stage_dir/resource-query.rc"
  if play_room_k6 "$bundle" "$run_id" "$fixture_id" --tags room-k6-resource-query; then
    :
  else
    status=$?
  fi
  resource_query_code="$(room_k6_read_exit_code "$stage_dir/resource-query.rc")"
  if [ "$status" -ne 0 ]; then
    finish_room_k6 "$status"
    return $?
  fi

  if node "$bundle/tools/fixture.mjs" hydrate --bundle "$bundle" >/dev/null; then
    :
  else
    status=$?
    finish_room_k6 "$status"
    return $?
  fi

  rm -f "$stage_dir/snapshot.rc"
  if play_room_k6 "$bundle" "$run_id" "$fixture_id" --tags room-k6-snapshot -e room_k6_snapshot_name=before-snapshot.json; then
    :
  else
    status=$?
  fi
  before_snapshot_code="$(room_k6_read_exit_code "$stage_dir/snapshot.rc")"
  if [ "$status" -ne 0 ]; then
    finish_room_k6 "$status"
    return $?
  fi

  if node "$bundle/tools/fixture.mjs" diagnose --bundle "$bundle" --stage before >/dev/null; then
    :
  else
    status=$?
    finish_room_k6 "$status"
    return $?
  fi

  if [ "$resource_collection_enabled" = true ]; then
    if play_room_k6 "$bundle" "$run_id" "$fixture_id" --tags room-k6-t3-start; then
      :
    else
      status=$?
      echo "ROOM resource collector 시작이 실패했습니다." >&2
      finish_room_k6 "$status"
      return $?
    fi
  fi

  rm -f "$stage_dir/k6.rc"
  if play_room_k6 "$bundle" "$run_id" "$fixture_id" --tags room-k6-k6; then
    :
  else
    k6_transport_status=$?
  fi
  k6_code="$(room_k6_read_exit_code "$stage_dir/k6.rc")"

  if [ "$resource_collection_enabled" = true ]; then
    if t3_window="$(room_k6_read_manifest_window "$bundle/run-manifest.json" "$run_id" "$fixture_id" "$scenario")"; then
      IFS=$'\t' read -r t3_window_started_at t3_window_finished_at <<< "$t3_window"
    else
      t3_manifest_window_status=1
      t3_window_started_at="$started_at"
      t3_window_finished_at="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
      echo "run-manifest window가 유효하지 않아 resource collector emergency cleanup window만 controller 시각으로 설정합니다. 최종 결과는 PASS가 될 수 없습니다." >&2
    fi
    if play_room_k6 "$bundle" "$run_id" "$fixture_id" \
      --tags room-k6-t3-stop \
      -e "room_k6_t3_started_at=$t3_window_started_at" \
      -e "room_k6_t3_finished_at=$t3_window_finished_at"; then
      :
    else
      t3_stop_status=$?
      echo "ROOM resource collector stop/fetch가 실패했습니다." >&2
    fi
    if [ "$t3_manifest_window_status" -ne 0 ] && [ "$t3_stop_status" -eq 0 ]; then
      t3_stop_status=1
    fi
  fi

  if [ "$t3_stop_status" -ne 0 ]; then
    finish_room_k6 "$t3_stop_status"
    return $?
  fi
  if [ "$k6_transport_status" -ne 0 ]; then
    if [ "$k6_code" = null ]; then
      echo "ROOM k6 Ansible transport failed before the raw k6 exit code was recorded." >&2
    else
      echo "ROOM k6 Ansible transport failed after raw k6 exit code=$k6_code was recorded." >&2
    fi
    finish_room_k6 "$k6_transport_status"
    return $?
  fi
  [ "$k6_code" != null ] || {
    echo "ROOM k6 transport completed without a raw k6 exit code." >&2
    finish_room_k6 1
    return $?
  }

  rm -f "$stage_dir/snapshot.rc"
  if play_room_k6 "$bundle" "$run_id" "$fixture_id" --tags room-k6-snapshot -e room_k6_snapshot_name=after-snapshot.json; then
    :
  else
    after_snapshot_status=$?
  fi
  after_snapshot_code="$(room_k6_read_exit_code "$stage_dir/snapshot.rc")"
  if [ "$after_snapshot_status" -ne 0 ]; then
    echo "ROOM k6 사후 snapshot 단계가 실패했습니다. k6 raw exit code=$k6_code, after snapshot raw exit code=$after_snapshot_code." >&2
    finish_room_k6 "$after_snapshot_status"
    return $?
  fi
  [ "$after_snapshot_code" != null ] || {
    echo "ROOM k6 사후 snapshot transport가 raw exit code 없이 완료되었습니다." >&2
    finish_room_k6 1
    return $?
  }

  if node "$bundle/tools/fixture.mjs" diagnose --bundle "$bundle" --stage after >/dev/null; then
    :
  else
    diagnosis_status=$?
    echo "ROOM k6 사후 진단이 실패했습니다. k6 raw exit code=$k6_code, after snapshot raw exit code=$after_snapshot_code." >&2
    finish_room_k6 "$diagnosis_status"
    return $?
  fi
  if [ "$k6_code" -ne 0 ]; then
    status="$k6_code"
  else
    status=0
  fi
  finish_room_k6 "$status"
}

cmd_down() {
  need terraform
  load_env; tf_init
  ops_run_lifecycle guard-destroy cmd_down_locked __down-locked "$@"
}

cmd_status() {
  need terraform
  load_env; tf_init
  # terraform 은 "No outputs found" 경고를 stdout 으로 내보내므로
  # 빈 상태 판별은 -json 결과로 한다.
  if [ "$(tf output -json 2>/dev/null | tr -d '[:space:]')" = "{}" ]; then
    echo "올라온 스택이 없습니다. ./run.sh up 으로 만드세요."
    return
  fi
  tf output
  echo
  if [ "$(tf output -raw external_access_enabled)" = "true" ]; then
    echo "외부 접속 열림: $(tf output -raw target_https_url)"
  else
    echo "외부 접속 닫힘. terraform.tfvars 의 public_access_cidrs 를 채우고 up 을 다시 실행하세요."
  fi
  echo "다 쓰면 ./run.sh down 으로 내려야 과금이 멈춥니다."
}

cmd_ops() {
  need aws; need python3
  load_env
  [ "$#" -gt 0 ] || die "ops 하위 명령이 필요합니다: status|initialize-active|plan-stop|extend|restart|recover"
  local contract_file
  contract_file="$(load_operations_contract)"
  python3 "$(host_path "$REPO_ROOT/scripts/ops_state.py")" \
    --contract-file "$(host_path "$contract_file")" \
    --release "$RELEASE_SHA" \
    "$@"
}

# 상태 판정과 실제 lifecycle 명령을 한 lease 안에서 실행해 TOCTOU를 막는다.
# 최초 lock table 도입 전 state에는 lockTableName이 없으므로 한 번의 migration apply만
# legacy 경로로 허용하고, 그 apply가 끝난 뒤 deploy부터 새 lock을 사용한다.
ops_run_lifecycle() {
  local guard="$1" locked_function="$2" internal_command="$3" contract_json contract_file stack_id
  shift 3
  contract_json="$(tf output -json operations_contract 2>/dev/null || true)"
  case "$contract_json" in
    *'"lockTableName"'*) ;;
    *)
      if [ "$internal_command" != "__up-locked" ]; then
        die "operations lock migration이 필요합니다. 먼저 ./run.sh up 으로 bootstrap lock 계약을 반영하세요."
      fi
      "$locked_function" "$@"
      return
      ;;
  esac

  need aws; need python3; need bash
  contract_file="$(load_operations_contract)"
  stack_id="$(tfvar stack_id)"
  python3 "$(host_path "$REPO_ROOT/scripts/ops_state.py")" \
    --contract-file "$(host_path "$contract_file")" \
    --release "$RELEASE_SHA" \
    run-locked \
    --guard "${guard#guard-}" \
    --confirm-stack-id "$stack_id" \
    -- bash "$REPO_ROOT/run.sh" "$internal_command" "$@"
}

case "${1:-}" in
  apply|up)       shift; cmd_up "$@" ;;
  rebase|release) shift; cmd_release "$@" ;;
  release-sha)
    shift
    [ "$#" -eq 1 ] || die "release-sha에는 앱 full SHA 하나가 필요합니다."
    cmd_release --sha "$1"
    ;;
  destroy|down)   shift; cmd_down "$@" ;;
  secrets)  shift; cmd_secrets "$@" ;;
  deploy)   shift; cmd_deploy "$@" ;;
  loadtest) shift; cmd_loadtest "$@" ;;
  ops02-measure) shift; cmd_ops02_measure "$@" ;;
  ops03-measure) shift; cmd_ops03_measure "$@" ;;
  ops03-confirm-sns) shift; cmd_ops03_confirm_sns "$@" ;;
  ops)      shift; cmd_ops "$@" ;;
  room-k6)  shift; cmd_room_k6 "$@" ;;
  ops05-chat) shift; cmd_ops05_chat "$@" ;;
  ops05-recovery) shift; cmd_ops05_recovery "$@" ;;
  status)   shift; cmd_status "$@" ;;
  __up-locked)
    shift
    [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ] || die "내부 up 명령은 operations lock 없이 실행할 수 없습니다."
    need terraform; load_env; tf_init; cmd_up_locked "$@"
    ;;
  __deploy-locked)
    shift
    [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ] || die "내부 deploy 명령은 operations lock 없이 실행할 수 없습니다."
    need terraform; need aws; load_env; tf_init; cmd_deploy_locked "$@"
    ;;
  __down-locked)
    shift
    [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ] || die "내부 down 명령은 operations lock 없이 실행할 수 없습니다."
    need terraform; load_env; tf_init; cmd_down_locked "$@"
    ;;
  __ops02-measure-locked)
    shift
    [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ] || die "내부 OPS-02 실측 명령은 operations lock 없이 실행할 수 없습니다."
    need terraform; need aws; need git; need python3; need bash
    load_env; tf_init; cmd_ops02_measure_locked "$@"
    ;;
  __ops03-measure-locked)
    shift
    [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ] || die "내부 OPS-03 실측 명령은 operations lock 없이 실행할 수 없습니다."
    need terraform; need aws; need git; need python3; need bash
    load_env; tf_init; cmd_ops03_measure_locked "$@"
    ;;
  __ops03-confirm-sns-locked)
    shift
    [ "${ALBAM_MATE_OPS_LOCKED:-}" = "1" ] || die "내부 OPS-03 SNS 확인 명령은 operations lock 없이 실행할 수 없습니다."
    need terraform; need aws; load_env; tf_init; cmd_ops03_confirm_sns_locked "$@"
    ;;
  *) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
