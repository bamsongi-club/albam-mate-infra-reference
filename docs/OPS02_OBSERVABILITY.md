# OPS-02 지연·포화 관측 경계

> 규칙을 정의하는 **계약 문서**입니다. 무엇을 수집하고 무엇을 수집하지 않는지를 고정합니다.
> 이 계약으로 실제 측정한 결과는 [OPS-02 사례](OPS02_CASE_STUDY.md)에, 전체 맥락은
> [저장소 홈](../README.md)에 있습니다.

이 문서는 앱 이슈 [albam-mate#732](https://github.com/bamsongi-club/albam-mate/issues/732)의 승인 T1~T3와 앱 PR [albam-mate#799](https://github.com/bamsongi-club/albam-mate/pull/799) merge
`d45ac020cf689bed679a8d7f11ebdf956eb7a800`을 인프라 수집·조회 경계에 연결한다.
구현·배포·실측·teardown 상태는 아래의 실행 결과에서 서로 분리해 기록한다.

## 기준선 감사

OPS-01 기준선은 앱 OTLP receiver, host metric, bounded container 상태 metric과 애플리케이션
JSON log group을 제공했다. OPS-02에는 다음 경계가 없었다.

- Nginx stdout timing에서 `upstream_addr`를 중앙 전송 전에 App1·App2로 바꾸는 경계
- release가 붙은 host/container memory, PostgreSQL waiting lock, Redis latency 지속 수집
- HTTP percentile, Tomcat, Hikari, JVM, host/container, PostgreSQL, Redis를 같은 UTC·release로
  비교하는 dashboard와 재수집 계약
- 실제 CloudWatch 이름과 허용 label/dimension을 고정하는 회귀 검사

## 수집 흐름

`nginx-timing-observer.py`는 App1의 release manifest
`/etc/albam-mate/app1.nonsecret.env`와 현재 release label이 같은 `web`·`spring` 컨테이너만
읽는다. App1 Spring container IP와 manifest의 `ALBAM_MATE_APP2_HOST` DNS 결과로 마지막
`upstreamAddress`를 `app1|app2`로 바꾼다. 매핑되지 않은 주소는 버리고 raw URI, query,
client 식별자, IP, container ID를 `/var/log/albam-mate/nginx-timing.json*`에 쓰지 않는다.
CloudWatch Agent는 이 정제 파일만 전용 log group으로 보낸다. Docker log 전체 경로는 수집하지 않는다.

`ops02-observer.py`는 각 role의 release manifest가 생긴 뒤 로컬 StatsD
`127.0.0.1:8125`로 bounded gauge를 보낸다. PostgreSQL은 `pg_locks WHERE NOT granted`,
Redis는 같은 host의 `redis-cli PING` 왕복 시간을 수집한다. Redis 값에는 `docker exec`
고정 오버헤드가 포함되므로 배포 간 절대 SLA가 아니라 같은 Run의 상대 원인 신호로만 사용한다.

## CloudWatch 이름과 cardinality

CloudWatch Agent OTLP 경로는 앱이 보낸 OpenTelemetry metric 이름을 그대로 보존한다. 실제 AWS
수집 결과에서 배포 속성 dimension은 `stackId`, `release`, `role`처럼 prefix 없이 생성됐다.
StatsD metric 이름은 CloudWatch Agent가 점(`.`)을 밑줄(`_`)로 정규화하므로 조회 계약도 정규화된
이름을 사용한다.

| 계열 | 실제 조회 이름 | 허용 label/dimension |
| --- | --- | --- |
| HTTP | `http.server.requests` | 배포 6개 + `method`, 정규화 `uri`, `status`, `outcome`, 제한된 `error`·`exception` |
| Tomcat | `tomcat.threads.busy`, `tomcat.threads.config.max` | 배포 6개 + 배포 connector `name` |
| Hikari | `hikaricp.connections.pending`, `hikaricp.connections.max` | 배포 6개 + 고정 `pool` |
| JVM | `jvm.memory.used`, `jvm.memory.max` | 배포 6개 + Micrometer 유한 `area`, `id` |
| host memory | `albam_host_memory_used_bytes`, `albam_host_memory_total_bytes` | 배포 6개, `service=host`, role 4개 |
| container memory | `albam_container_memory_used_bytes`, `albam_container_memory_limit_bytes` | 배포 6개, `service=spring|web`, role 2개 |
| PostgreSQL | `albam_postgresql_waiting_locks` | 배포 6개, `service=postgres`, `role=postgres` |
| Redis | `albam_redis_ping_latency_milliseconds` | 배포 6개, `service=redis`, `role=redis` |

앱 OTLP의 배포 6개 resource dimension은 `service.name`, `deployment.environment`,
`service.instance.id`, `stackId`, `role`, `release`다. StatsD의 배포 6개 tag는 `environment`, `stackId`,
`service`, `role`, `instanceId`, `release`다.
CloudWatch Agent의 전역 EC2 append 규칙 때문에 실제 `CWAgent` metric에는 AWS가 채운 `InstanceId`도
추가된다. 따라서 이 계열의 허용 dimension은 위 6개와 대문자 `InstanceId`까지 정확히 7개다.
`release`는 40자리 commit SHA이며 role은 `app1|app2|postgres|redis`만 허용한다.
request ID, user/room/message ID, raw URI/query, IP, container ID/name은 금지한다.

Nginx 정제 log는 `method=GET|POST|PUT|PATCH|DELETE|OPTIONS`,
`routeGroup=api|uploads|chat_websocket|other`, `upstreamRole=app1|app2`만 허용한다.
HTTP 상태는 100~599 정수 field이며 metric dimension으로 발행하지 않는다.

## Dashboard와 검증

Terraform은 `${project_name}-${stack_id}-ops02` dashboard를 만든다.

- Nginx Logs Insights: 1분 bin의 request p50/p95/p99와 upstream p95를
  `routeGroup`, `upstreamRole`, `release`로 비교
- CloudWatch PromQL dashboard: HTTP p50/p95/p99, Tomcat busy/max, Hikari pending/max, JVM used/max
- Metrics Insights SQL: host/container memory, PostgreSQL waiting lock, Redis local PING latency

모든 query는 `stackId`를 제한하고 series를 `release`로 표시한다. Dashboard 시간 선택기는 하나의
UTC 구간으로 맞춘다. 표시된 값은 측정 후보이며 측정 전 SLA·SLO·최종 용량 threshold가 아니다.

## 고정 배포와 일괄 실행

앱 이미지는 최신 branch가 아니라 merge SHA를 직접 지정해 한 번만 build·push·apply·deploy한다.
`perf.env`의 image digest와 `RELEASE_SHA`는 이 명령이 같은 SHA로 갱신한다.

```bash
APP_REPO_OVERRIDE=/absolute/path/to/albam-mate \
  ./run.sh release-sha d45ac020cf689bed679a8d7f11ebdf956eb7a800
```

infra PR merge 뒤에는 깨끗한 infra merge SHA와 위 앱 merge SHA가 일치할 때만 다음 일괄 명령을
실행한다. 명령은 operations lock을 한 번 획득한 채 `baseline → slow-request → db-pool-wait →
recovery`를 순서대로 실행한다. 같은 Run ID가 이미 있으면 재실행하지 않는다.

```bash
./run.sh ops02-measure \
  --run-id ops02-20260819-01 \
  --infra-sha <albam-mate-infra-merge-sha>
```

- `slow-request`: App2 host의 기본 IPv4 경로 NIC에 400ms bounded `netem` 지연을 적용한다.
- `db-pool-wait`: PostgreSQL container의 고정 `eth0` network namespace에만 1500ms bounded `netem`
  지연을 적용하고 4 req/s를 60초 동안 실행한다. DB 응답은 늦추되 host의 SSM 제어 경로는 건드리지
  않는다. 동적 VU 할당 중 요청을 놓치지 않도록 최대치와 같은 100 VU를 phase 시작 전에 할당하며,
  `dropped_iterations == 0`과 15초 graceful-stop 계약은 그대로 강제한다.
- 각 주입은 다음 phase 전에 제거하며 `EXIT`, `INT`, `TERM`에도 정리 trap을 실행한다. 기존
  비기본 qdisc가 있으면 덮어쓰지 않고 실패한다. 컨트롤러가 강제 종료돼도 host-side 20분 TTL이
  같은 Run ID와 owner marker에 기록된 host NIC 또는 PostgreSQL container ID·network namespace의
  주입만 정리하며, 정상 정리는 apply 전 qdisc 상태와 정확히 일치해야 한다. App2 child qdisc
  allowlist는 고정 AL2023 ARM64/ENA NIC의 기본 `fq_codel` 파라미터만 허용하고, PostgreSQL은 배포된
  container ID와 실행 중 PID를 다시 확인한 뒤 그 namespace의 `eth0`만 변경한다.
- 네 k6 Run은 같은 app release, infra SHA, image digest, stack, fixture를 manifest로 검증한다.
- CloudWatch 지연 도착은 같은 Run을 최대 15회 재조회한다. 새 부하 Run을 만들지 않는다.
- 운영 계약의 bounded alarm 목록은 같은 UTC 구간의 상태와 state-update history를 함께 보존한다.
  새 용량 임계값이나 OPS-02 전용 alarm을 측정 전에 만들지는 않는다.
- 앱 OTLP export step은 10초로 고정하고 PromQL도 10초 step으로 조회한다. 단기 스택에서 datapoint가
  기본 1분 대비 약 6배 늘어나는 측정 비용 경계이며 series cardinality는 늘리지 않는다.

`.run/ops02/<run-id>/run-state.json`은 PID, 시작·종료, 고정 SHA와 최종 evidence 위치를 기록한다.
`COMPLETED`와 `cleanupVerified=true`, `evidence/ops02-evidence.json`의 `VALID`를 모두 확인하기
전에는 `destroy`하지 않는다. 실패하면 결과와 주입 로그를 보존하고 teardown을 중단한다.
실측 시작 때 만드는 전역 `teardown-block.json`은 위 세 조건을 모두 통과한 뒤에만 제거되므로,
미완료·INVALID 실행이 남아 있으면 `./run.sh destroy` 자체가 실패한다.

## Evidence manifest와 collector

일괄 실행기는 네 개의 immutable k6 manifest를 다음 release-scoped manifest로 합친 뒤 collector를
실행한다. 수동 재수집도 같은 manifest와 output directory를 사용하며 부하를 다시 실행하지 않는다.

```json
{
  "schemaVersion": 1,
  "environment": "perf",
  "stackId": "reference-demo",
  "release": "0123456789abcdef0123456789abcdef01234567",
  "startedAt": "2026-08-18T00:00:00Z",
  "finishedAt": "2026-08-18T00:20:00Z",
  "phases": [
    {"name": "baseline", "startedAt": "2026-08-18T00:00:00Z", "finishedAt": "2026-08-18T00:05:00Z"},
    {"name": "slow-request", "startedAt": "2026-08-18T00:05:00Z", "finishedAt": "2026-08-18T00:10:00Z"},
    {"name": "db-pool-wait", "startedAt": "2026-08-18T00:10:00Z", "finishedAt": "2026-08-18T00:15:00Z"},
    {"name": "recovery", "startedAt": "2026-08-18T00:15:00Z", "finishedAt": "2026-08-18T00:20:00Z"}
  ]
}
```

```bash
python3 scripts/collect-ops02-evidence.py \
  --manifest .run/ops02-manifest.json \
  --output-dir .run/ops02-evidence \
  --region ap-northeast-2 \
  --log-group /albam-mate/perf/reference-demo/ops02/nginx-timing \
  --operations-contract .run/ops02/ops02-20260819-01/operations-contract.json
```

collector는 query 원문과 raw 응답을 보존하고 다음을 `VALID` 조건으로 검사한다.

- 네 phase가 같은 UTC window와 release에서 순서대로 존재하고 각 phase에 필수 metric sample이 존재
- 각 phase는 실제 k6 시작·종료만 사용하고 주입·정리 gap을 앞 phase에 포함하지 않는다.
- App2 upstream 중앙값이 `slow-request`에서 baseline보다 250ms 이상 증가하고 recovery에서 baseline
  +150ms 안으로 복귀하며, baseline/slow/recovery에 각각 최소 15/30/15 App2 표본과 recovery 성공
  follow-up row가 존재한다. 이 차이는 400ms 통제 주입 확인 margin이며 SLO·용량 임계값이 아니다.
- HTTP p50/p95/p99를 포함한 모든 CloudWatch native metric 결과가 각 실제 phase window에 존재한다.
- 같은 Hikari pending series의 `db-pool-wait`에서 `1 이상`, `recovery`에서 더 늦은 `0`이 존재
- Nginx row가 같은 release이며 `upstreamRole=app1|app2`
- 운영 계약에 등록된 모든 alarm의 최종 상태가 조회되고 실행 구간 state-update history가 원문으로 보존

collector는 public PromQL query-range의 label catalog가 비어 있더라도 실제 `CWAgent` series를
Metrics Insights와 MetricStat으로 직접 조회한다. dashboard와 collector는 같은 실제 metric 이름과
dimension 경계를 사용한다. `VALID`는 수집 계약 통과일 뿐 성능 합격이나 용량 확정이 아니다.

## 2026-08-19 실행 결과

상태 축은 다음처럼 분리한다.

- planned: 앱 merge `d45ac020cf689bed679a8d7f11ebdf956eb7a800`과 infra phase runner merge
  `52eca3724b5d21414a144e4b90a6eb98b65f33d4`를 고정하고, 한 stack·release에서
  `baseline → slow-request → db-pool-wait → recovery`를 실행했다.
- implemented: 앱 HTTP/JVM/Tomcat/Hikari/Nginx timing과 infra host/container/PostgreSQL/Redis,
  bounded netem, manifest/evidence/cleanup gate를 구현했다. 실측 중 발견한 CloudWatch 실제 이름,
  native query, root disk alarm dimension과 비대화형 destroy 보정은 이 문서와 같은 변경에 반영한다.
- deployed: 임시 stack `perf-ops02-819`에 위 앱 merge를 backend
  `sha256:9b1219e7603ef769ebd67db91b23b519e61878252b45b4fcb58f61db5da172a3`, web
  `sha256:95a7dbc5437938df168d02c0387aad2a146f98c4adf5e4233eaadddf96485cbf`로 고정 배포했다.
  이 실행 뒤 발견한 source 보정은 이미 측정한 임시 stack에 재배포하지 않았다.
- measured: Run `ops02-20260819-044303`, UTC `2026-08-18T19:44:48Z`~`20:11:13Z`의 네 phase와
  양쪽 주입 cleanup을 완료했고, 후속 재수집은 부하를 다시 만들지 않고 같은 manifest를 사용했다.

| phase | request error / dropped | median | p95 | max |
| --- | --- | ---: | ---: | ---: |
| baseline | `0 / 0` | 9.17ms | 11.07ms | 18.31ms |
| slow-request | `0 / 0` | 1,208.49ms | 1,611.85ms | 2,014.59ms |
| db-pool-wait | `0 / 0` | 16,750.74ms | 19,451.15ms | 32,677.81ms |
| recovery | `0 / 0` | 7.84ms | 10.56ms | 17.95ms |

- App2 Nginx upstream 중앙값·표본 수는 baseline `0.009s / 60`, slow-request `1.609s / 121`,
  recovery `0.008s / 55`였다.
- Hikari pending은 baseline·slow-request에서 `0`, db-pool-wait에서 app1·app2 각각 최대 `35`를
  관측했고, recovery에서 두 role 모두 `0`으로 돌아왔다.
- Nginx 정제 row 712개와 필수 HTTP p50/p95/p99, Tomcat, Hikari, JVM, host/container,
  PostgreSQL, Redis series가 실제 phase window마다 존재해 evidence는 `VALID`이며 invalid reason은 0개다.
  evidence SHA-256은 `3ebaa9ba44156711763f2fbba4cf91f5fad8bf7c4ca9ae423608867ba5d0d5b6`다.
- 등록 alarm 16개는 모두 조회됐다. 12개는 `OK`, root disk 4개는 실제 root series에 없는
  `StackId`·`Role` dimension을 alarm이 요구해 무데이터 `ALARM`이었다. 실제 series가
  `InstanceId`·`fstype=xfs`·`path=/` 세 dimension임을 teardown 전에 확인했고 이 변경에서 alarm
  계약을 수정했다. 이 수정은 이번 임시 stack에서 재배포·재측정된 결과가 아니다.
- App2·PostgreSQL cleanup log SHA-256은 각각
  `95f4bed49265c0cf2fbf36ea5b70e75f920f126768df9134a530d4b778b451e2`,
  `52ff82c12b313b63bbd8f76a00e4312b11af18f5a77754a829f7664e1082fe9c`이며 owner marker,
  TTL timer와 netem이 남지 않았음을 확인했다.

## 증거 회수 뒤 teardown

일괄 실행의 state, 네 phase 결과, 합성 manifest, query 원문·raw 응답과 최종 evidence를 먼저
회수·검증한다. 그 뒤에만 `./run.sh destroy`를 한 번 실행한다. destroy receipt와 Terraform state를
회수한 뒤 같은 `StackId`의 EC2, EBS, EIP, VPC·subnet·security group, CloudWatch log/dashboard/alarm,
Route 53 private zone 잔존 여부를 재조회한다. bootstrap의 state·receipt bucket과 lock table은 P1
stack teardown 대상이 아니므로 남는 비용 경계로 별도 기록한다.

Run `ops02-20260819-044303`은 evidence `VALID`와 양쪽 cleanup을 확인한 뒤 UTC
`2026-08-18T20:45:26Z`~`20:47:54Z`에 Terraform 리소스 103개를 삭제했다. 최종 state는 0개이고,
EC2 5개는 모두 `terminated`이며 EBS, EIP, VPC, subnet, security group, CloudWatch alarm/dashboard/log
group, Route 53 private zone, IAM role/policy, SNS, operations lock item은 0개다. Terraform 밖에서 만든
stack prefix SSM SecureString 9개도 이름과 prefix를 검증해 삭제했고 잔존 0개를 확인했다.

bootstrap 소유 경계에는 state object 1개(3,701 bytes), receipt 3개(1,799 bytes), 비어 있는
PAY_PER_REQUEST lock table이 남는다. 공유 ECR 두 repository에는 전체 107 images, 약 6.04GB가 있고,
이 Run의 앱 merge image 두 개가 약 174.3MB를 차지한다. 공유 release repository는 다른 배포가 참조할
수 있어 이번 임시 stack teardown에서 삭제하지 않았다.

## 이어서 읽기

- [OPS-02 사례](OPS02_CASE_STUDY.md): 이 계약으로 실제 측정한 회차와 관측값
- [OPS-03 관측 경계](OPS03_OBSERVABILITY.md): 실패·이상 계열의 계약
- [증거 상태](EVIDENCE_STATUS.md): 항목별 사실 수준
- [저장소 홈](../README.md): 배포 절차와 검증 범위
