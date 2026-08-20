# 인증·알림 성능 A/B 실행 계약

> 규칙을 정의하는 **계약 문서**이며 완료된 측정 결과가 아닙니다. 이 저장소에는 이 캠페인의
> 판정값이 들어 있지 않습니다. 실제로 측정까지 간 사례는 [OPS-02 사례](OPS02_CASE_STUDY.md)에,
> 전체 맥락은 [저장소 홈](../README.md)에 있습니다.

이 문서는 인증 처리량과 알림 relay 병목을 같은 release 계열·같은 인프라에서 비교하기 위한 실행 계약이다. 인프라 생성 성공이나 정적 검사는 측정 결과가 아니다. 각 단계는 `judgment.json`이 있는 유효 Run으로 완료한다.

## 변경 경계

- 앱 소스와 k6 시나리오는 `perf.env`의 정확한 `RELEASE_SHA`에서 가져온다.
- backend/web/PostgreSQL/Redis 이미지는 tag가 아니라 digest로 고정한다.
- AMI, AZ, 인스턴스 타입, Terraform lock checksum, fixture와 수집 주기를 manifest에 남긴다.
- before와 after 사이에는 한 종류의 독립 변수만 바꾼다. 인프라·fixture·시나리오·수집기는 바꾸지 않는다.
- `.run/**`, `perf.env`, `*.tfvars`, backend 설정, Terraform state/plan과 개인 결과는 커밋하지 않는다.
- `INVALID` Run은 실패 경계나 개선 근거로 사용하지 않고 같은 조건으로 다시 실행한다.

## 0. 측정 전 준비

앱 release에는 다음 준비가 먼저 들어가야 한다.

1. 인증 단계별 Timer를 추가한다. metric 이름은 `auth.login.stage.duration`, `stage` tag는 `request-limit`, `user-lookup`, `bcrypt-permit`, `bcrypt-verify`, `session-save`로 고정한다.
2. Timer는 애플리케이션 시작 시 다섯 stage를 모두 등록하고 이메일·IP·사용자 ID 같은 고카디널리티 값은 넣지 않는다. infra 수집기는 각 stage의 count·total time·max를 15초마다 기록하고 Run 증가량과 평균을 계산한다.
3. `load-tests/k6/jiho/`의 시나리오와 fixture를 같은 release에 포함한다.
4. before release를 빌드해 backend/web image digest와 OCI revision label이 `RELEASE_SHA`와 일치하는지 확인한다.
5. `load_generator_enabled=true`, `load_test_access_enabled=false`로 plan을 확인한 뒤 stack을 만들고 배포·health·fixture 전제조건을 검증한다.

Timer가 없으면 req/s의 무릎은 찾을 수 있어도 bcrypt permit, 사용자 조회, Redis 세션 저장 중 어디서 시간이 증가했는지는 판별할 수 없다.

## 1. 인증 before 경계 탐색

고정 performance profile을 배포한 뒤 정상 로그인 `1 → 2 → 4 → 8 → 16 req/s`를 순서대로 실행한다.

```bash
./run-auth-notification.sh deploy performance
PERF_STATE_RESET_ACK=<stack-id> PERF_CAMPAIGN_ID=auth-before-<release8> ./run-auth-notification.sh campaign auth
```

각 Run에서 다음을 함께 본다.

- k6: 처리율, p95/p99, 실패율, `dropped_iterations`, bcrypt 슬롯 거절
- Timer: 요청 제한, 사용자 조회, permit, bcrypt, 세션 저장의 count 증가량·total time 증가량·평균·max
- App: CPU, heap, GC, live thread, Tomcat busy, Hikari active/pending
- Redis: 연결 증가량, rejected connection, error reply, TCP `SYN-SENT`/`TIME-WAIT`

최초 FAIL 전 마지막 PASS를 정상 로그인 before 경계로 잡고, 같은 rate에서 `wrong`과 `missing`을 각각 3회 실행한다.

## 2. bcrypt permit A/B

before 경계와 Timer 근거를 확인한 뒤에만 permit 범위를 조정한다. 후보값은 한 번에 하나만 적용한다.

- before: 현재 hash slot/permit 설정
- after: 후보 hash slot/permit 설정
- 고정: release의 나머지 코드, bcrypt cost, 인프라, fixture, rate, duration, VU, 수집기

after는 before 경계의 `correct`, `wrong`, `missing`을 각각 3회 실행한다. 처리율만 늘어도 CPU 포화, p95 악화, 세션 저장 지연 또는 Redis 연결 폭증이 생기면 개선으로 판정하지 않는다.

## 3. 알림 mixed 단계 상승

인증 A/B와 별도 Run으로 수행한다. `0.5× 3회 → 1× 3회 → 2× 3회` 순서로 실행하며, 각 단계의 세 Run이 모두 유효 PASS일 때만 다음 단계로 간다. PASS와 FAIL이 섞이면 `INCONSISTENT`, 근거가 빠지거나 CPU credit 조건이 어긋나면 `INVALID`로 중단한다.

```bash
PERF_STATE_RESET_ACK=<stack-id> PERF_CAMPAIGN_ID=notification-before-<release8> \
  ./run-auth-notification.sh campaign notification
```

campaign은 `0.5×`에서 `MIXED_HALF_SCALE_ACK=fixed-sequence`를 자동 설정하고 각 단계에 필요한 사용자 수를 각각 340·640·1240으로 고정한다. 개별 복구 탐색에서만 기존 `MIXED_HALF_SCALE_ACK=one-x-failed`를 사용할 수 있다.

## 4. 조회와 relay 병목 격리

최초로 무너진 Run과 직전 PASS를 비교한다.

- 조회 병목 후보: API p95 상승, PostgreSQL active connection/lock/query time 상승, relay backlog는 안정
- relay 병목 후보: `deliveryDelayMs`, `oldestProcessableAgeMs`, processable outbox와 relay duration 상승
- 앱 자원 병목: heap/GC/thread/Tomcat/Hikari가 먼저 포화
- Redis 병목: accepted connection·error reply·rejected connection·TCP 비정상 상태가 먼저 상승

조회와 relay가 동시에 악화되면 추측으로 고르지 않는다. 고정된 Run bundle의 `postgres-top-queries.json`, `relay-summary.json`, App Timer와 Redis 진단을 시간축으로 맞춰 먼저 상승한 신호를 선택한다.

## 5. 한 변수 개선과 재측정

병목별 변경은 별도 앱 PR과 별도 after release로 만든다.

- 조회 병목: 쿼리 또는 인덱스 중 하나만 변경
- relay 병목: batch/쿼리/코드 중 하나만 변경
- bcrypt 병목: permit 범위만 변경하고 bcrypt cost는 유지

동일한 infra checkout, Terraform state, fixture, scenario parameter와 수집 주기로 before/after를 각각 3회 실행한다. manifest의 차이는 앱 release SHA와 image digest, 의도한 설정 하나뿐이어야 한다.

## 완료 조건

- 모든 비교 Run에 `manifest.json`, `infra-source.json`, `effective-settings-*.json`, k6 결과, App/DB/Redis/CloudWatch 지표와 `judgment.json`이 있다.
- before/after의 시작 CPU credit 차이가 역할별 5 이하이고 수집 오류가 없다.
- PASS/FAIL/INVALID와 실패 이유가 자동 판정과 원시 근거에서 일치한다.
- teardown 후 EC2, EBS, EIP, VPC와 Terraform state 잔존 여부를 별도로 확인한다.

## 이어서 읽기

- [OPS-02 사례](OPS02_CASE_STUDY.md): 통제 주입과 phase 분리의 실제 적용
- [설계 판단과 한계](DESIGN_DECISIONS.md): 한 번에 한 변수만 바꾸는 이유
- [증거 상태](EVIDENCE_STATUS.md): 이 문서가 계약이지 측정 결과가 아닌 이유
- [저장소 홈](../README.md): 배포 절차와 검증 범위
