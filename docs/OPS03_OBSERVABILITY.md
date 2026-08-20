# OPS-03 실패·이상 관측 경계

> 규칙을 정의하는 **계약 문서**입니다. 이 계약은 아직 AWS에 배포·실측되지 않았습니다.
> 현재 사실 수준은 [증거 상태](EVIDENCE_STATUS.md)에, 전체 맥락은
> [저장소 홈](../README.md)에 있습니다.

이 문서는 앱 이슈 [albam-mate#733](https://github.com/bamsongi-club/albam-mate/issues/733)의 최신 승인 T1~T3와 앱 PR [albam-mate#840](https://github.com/bamsongi-club/albam-mate/pull/840) merge
`d317b5e60956e2f9a5fdc3e996bdcae9c551f32f`을 비공개 인프라 수집·경보·실측 경계에 연결한다.
구현·자동 검증·AWS 배포·실측·teardown 상태는 서로 분리한다.

## 중앙 로그 경계

Spring의 `/var/log/albam-mate/events.json*`과 Docker stdout 전체를 CloudWatch로 직접 보내지 않는다.
각 App host의 `albam-mate-ops03-log-observer`가 현재 release label의 `spring` 컨테이너만 읽고,
문서화된 event·field·level과 `environment`·`stackId`·`role`·`instanceId`·`release` 일치를 다시
검증한 뒤 `/var/log/albam-mate/ops03-events.json*`에 쓴다. Agent는 이 정제 파일만
`/albam-mate/{environment}/{stackId}/ops03/events`로 전송한다.

허용되지 않은 event·field, 금지 key, JSON parsing 실패와 배포 identity 불일치는 원문을 복사하지 않고
`ops03_log_rejected`와 유한 `reasonCode`만 기록한다. 이 event 자체가 warning alarm을 발생시킨다.
이메일·IP·사용자 ID, cookie·token, request/response body, query, 예외 message·stack trace,
Tool 인자·결과와 채팅·알림 원문은 정제 파일과 metric dimension에 남기지 않는다.

OPS-03 event group과 기존 application operations probe group, Nginx timing group의 보존은 14일이다.
로컬 Spring file과 정제 file은 각각 bounded rotation을 사용하며 관측 공백을 값 `0`으로 합성하지 않는다.

## Metric filter, dashboard와 alarm

Terraform은 정제 event와 Nginx 504에서 다음 release-scoped metric을 만든다.

| metric | 원천 | dimension | alarm |
| --- | --- | --- | --- |
| `HttpServerFailures` | `http_request_failed`, `HTTP_SERVER_ERROR` | `StackId`, `Role`, `Release` | role별 critical, 1분 1회 |
| `RedisUnavailable` | Redis `down=1`, `recovered=0` | `StackId`, `Role`, `Release` | role별 critical, 1분 1회 |
| `SchedulerFailures` | 유한 scheduler failure·slow·상한 event | `StackId`, `Role`, `Release` | role별 warning, 1분 1회 |
| `SchedulerCompletions` | 유한 completed event | `StackId`, `Role`, `Release` | dashboard·복구 조사 |
| `NginxTimeouts` | 정제 `nginx_request_timing`, status 504 | `StackId`, `UpstreamRole`, `Release` | role별 critical, 1분 1회 |
| `LogRejections` | `ops03_log_rejected` | `StackId`, `Role`, `Release` | role별 warning, 1분 1회 |

실패 alarm은 고정 event가 없으면 `notBreaching`으로 복구한다. 이는 수집 공백을 정상 `0`으로
해석한다는 뜻이 아니다. 기존 OPS-01 상태·metric·log 도착 검증이 수집 공백을 별도로 소유한다.
모든 alarm은 SNS warning/critical과 OK를 보내며 자동 restart·rollback·scale·데이터 재처리를 하지 않는다.
`${project_name}-${stack_id}-ops03` dashboard는 같은 release의 정제 log, 5xx·504, Redis 전환,
scheduler failure/completion과 bounded alarm만 보여준다.

## 고정 release 실측

앱 이미지는 최신 branch가 아니라 merge SHA를 직접 지정한다.

```bash
APP_REPO_OVERRIDE=/absolute/path/to/albam-mate \
  ./run.sh release-sha d317b5e60956e2f9a5fdc3e996bdcae9c551f32f
```

infra PR merge 뒤 깨끗한 infra merge SHA에서만 한 번 실행한다.

```bash
./run.sh ops03-measure \
  --run-id ops03-20260819-01 \
  --infra-sha <albam-mate-infra-merge-sha>
```

runner는 operations lock과 teardown block을 유지하며 다음을 순서대로 실행한다.

1. `baseline-4xx`: 실사용 계정이 아닌 고정 synthetic login으로 4xx를 만들고 장애 event가 없음을 확인
2. `redis-down-5xx`: Redis container를 owner marker와 15분 TTL 복구 timer 뒤에 중지하고 같은 synthetic
   요청의 5xx, Redis down log·metric·alarm을 확인
3. `redis-recovery`: 같은 container ID만 시작하고 health·explicit recovered log와 alarm OK를 확인
4. `scheduler-failure`: PostgreSQL container를 같은 방식으로 중지해 5초 notification relay scheduler
   failure와 alarm을 확인
5. `scheduler-recovery`: 같은 PostgreSQL container를 시작하고 health와 alarm OK를 확인

dependency 주입은 release env, Compose project/service label, 64자리 container ID와 Run owner marker를
모두 확인한다. `EXIT`, `INT`, `TERM` trap은 현재 target을 즉시 시작하고, controller가 사라져도 host의
15분 TTL timer가 같은 owner marker의 container만 시작한다. 다른 release·Run·container는 중지하거나
시작하지 않는다.

collector는 같은 manifest를 최대 15회 재조회하며 새 장애를 다시 만들지 않는다. 다음을 모두 통과하면
`VALID_AUTOMATED`다.

- baseline 4xx가 `http_request_failed`를 만들지 않음
- 같은 release의 HTTP 5xx에 서버 확정 `requestId`와 `HTTP_SERVER_ERROR`가 있음
- Redis down 뒤 recovered, relay scheduler failure가 정해진 phase에 있음
- 중앙 row에 금지 field와 `ops03_log_rejected`가 없음
- HTTP, Redis, scheduler 대표 alarm이 각각 `OK → ALARM → OK`이고 모든 OPS-03 alarm이 최종 `OK`

CloudWatch raw query·alarm history는 로컬 `.run/ops03/{run-id}/evidence/`에만 보존하고 Git에 넣지 않는다.
비식별 `ops03-evidence.json`도 SNS 이메일의 실제 수신을 자동 증명하지 않는다. 운영자가 warning과 OK
복구 메일을 모두 확인한 뒤에만 다음 명령으로 receipt를 닫고 teardown block을 제거한다.

```bash
./run.sh ops03-confirm-sns \
  --run-id ops03-20260819-01 \
  --confirm-stack-id <stack-id>
```

그 전에는 `destroy`가 실패한다. 확인 뒤 증거와 state를 회수하고 `./run.sh destroy`를 한 번 실행한 뒤
EC2·EBS·EIP·VPC·CloudWatch·Route 53·IAM·SNS와 stack-scoped SSM 잔존을 별도로 재조회한다.

## 현재 상태

- planned: 앱 merge SHA와 이 문서의 phase·경보·증거·teardown 계약을 고정했다.
- implemented: host sanitizer, 14일 log group, metric filter, dashboard, alarm, 안전 주입과 collector를 구현했다.
- verified: 로컬 Python·Bash·Terraform 정적/계약 검증 범위만 기록한다.
- deployed: 아직 AWS에 적용하지 않았다.
- measured: 아직 실제 `OK → ALARM → OK`, SNS 수신과 teardown을 실행하지 않았다.

## 이어서 읽기

- [OPS-02 관측 경계](OPS02_OBSERVABILITY.md): 지연·포화 계열의 계약
- [운영 CLI](OPERATIONS_CLI.md): alarm 검증과 receipt 절차
- [증거 상태](EVIDENCE_STATUS.md): 항목별 사실 수준
- [저장소 홈](../README.md): 배포 절차와 검증 범위
