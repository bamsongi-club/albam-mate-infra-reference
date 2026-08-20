# OPS-02 사례: 통제 주입으로 병목 위치를 분리한 회차

이 문서는 2026-08-19 회차에서 실제로 무엇을 했고 무엇을 봤는지를 요약합니다. 수집·조회 계약의 원문은
[OPS02_OBSERVABILITY.md](OPS02_OBSERVABILITY.md)에 있습니다. 여기 있는 숫자는 이 크기의 임시 스택에서
나온 관측값이며 SLA·SLO·용량 임계값이 아닙니다.

AWS 계정 식별자는 이 저장소 어디에도 없습니다. 반면 이미지 digest와 evidence SHA-256 같은 무결성 값은
자격증명이 아니라 "이 측정이 정확히 어떤 이미지에서 나왔는지"를 고정하는 값이라, 실행 기록인
[OPS02_OBSERVABILITY.md](OPS02_OBSERVABILITY.md)에 그대로 남겨 두었습니다. 읽기 쉽도록 이 요약
문서에서만 생략했습니다. 원시 evidence 본문과 CloudWatch raw 응답은 비공개 정본에만 있습니다.

## 무엇을 확인하려 했는가

"느리다"는 관측만으로는 원인을 고를 수 없습니다. 애플리케이션 지연인지, DB 대기인지, 호스트 자원인지를
가르려면 **어디를 얼마나 늦출지 아는 상태에서** 신호가 예상한 계열에서만 움직이는지 봐야 합니다.

그래서 한 스택·한 release에서 네 phase를 순서대로 실행했습니다.

| phase | 주입 | 기대 |
| --- | --- | --- |
| `baseline` | 없음 | 정상 응답 시간의 기준선 |
| `slow-request` | App2 호스트 NIC에 400ms bounded `netem` | App2 upstream 지연만 증가 |
| `db-pool-wait` | PostgreSQL 컨테이너 `eth0`에 1500ms bounded `netem` | Hikari pending 증가 |
| `recovery` | 주입 제거 | baseline 근처로 복귀 |

주입은 각 phase 다음에 제거하고, `EXIT`·`INT`·`TERM` trap과 호스트 측 20분 TTL이 컨트롤러가 죽어도
같은 Run owner marker의 주입만 정리합니다. 기존 비기본 qdisc가 있으면 덮어쓰지 않고 실패합니다.

## 관측값

Run은 UTC `2026-08-18T19:44:48Z`~`20:11:13Z`의 네 phase입니다.

| phase | request error / dropped | median | p95 | max |
| --- | --- | ---: | ---: | ---: |
| baseline | `0 / 0` | 9.17ms | 11.07ms | 18.31ms |
| slow-request | `0 / 0` | 1,208.49ms | 1,611.85ms | 2,014.59ms |
| db-pool-wait | `0 / 0` | 16,750.74ms | 19,451.15ms | 32,677.81ms |
| recovery | `0 / 0` | 7.84ms | 10.56ms | 17.95ms |

- App2 Nginx upstream 중앙값과 표본 수는 baseline `0.009s / 60`, slow-request `1.609s / 121`,
  recovery `0.008s / 55`였습니다.
- Hikari pending은 baseline·slow-request에서 `0`, db-pool-wait에서 app1·app2 각각 최대 `35`였고
  recovery에서 두 role 모두 `0`으로 돌아왔습니다.
- Nginx 정제 row 712개와 HTTP p50/p95/p99, Tomcat, Hikari, JVM, host/container, PostgreSQL, Redis
  series가 각 phase window마다 존재해 evidence는 `VALID`, invalid reason은 0개였습니다.

읽는 방법은 이렇습니다. `slow-request`에서 전체 응답 시간이 올라갔지만 Hikari pending은 `0`으로
남았습니다. 지연이 커넥션 풀 대기가 아니라 upstream 왕복에서 생겼다는 뜻입니다. 반대로
`db-pool-wait`에서는 응답 시간과 Hikari pending이 함께 올라갔습니다. 두 phase가 같은 "느림"을 서로 다른
계열로 분리해 줍니다.

`db-pool-wait`의 중앙값이 주입한 1500ms보다 훨씬 큰 것은 커넥션 대기가 큐로 쌓이기 때문이며, 주입
지연과 직접 비교할 값은 아닙니다.

## 무엇이 걸렸는가

측정 자체보다 중요한 결과가 하나 있습니다. **등록된 alarm 16개 중 12개는 `OK`였고, root disk alarm
4개는 무데이터 `ALARM`이었습니다.** alarm이 `StackId`·`Role` dimension을 요구했지만 실제 series는
`InstanceId`·`fstype=xfs`·`path=/` 세 dimension이었기 때문입니다.

즉 alarm 정의가 실제 metric 모양과 어긋나 있었고, 실측을 하기 전에는 그 사실이 드러나지 않았습니다.
teardown 전에 실제 series 모양을 확인했고 같은 변경에서 alarm 계약을 고쳤습니다.

**이 수정본은 그 임시 스택에 재배포·재측정되지 않았습니다.** 고친 계약이 실제로 붙는지는 다음 배포
회차에서 확인해야 합니다.

## teardown

evidence `VALID`와 양쪽 주입 cleanup을 확인한 뒤 UTC `2026-08-18T20:45:26Z`~`20:47:54Z`에 Terraform
리소스 103개를 삭제했습니다. 최종 state 0개, EC2 5개 모두 `terminated`, EBS·EIP·VPC·subnet·보안 그룹·
CloudWatch alarm/dashboard/log group·Route 53 private zone·IAM role/policy·SNS·operations lock item은
모두 0개였습니다. Terraform 밖에서 만든 스택 prefix SSM SecureString 9개도 이름과 prefix를 검증해
삭제하고 잔존 0개를 확인했습니다.

남는 비용 경계는 따로 기록했습니다. bootstrap이 소유한 state object, receipt object, 비어 있는
PAY_PER_REQUEST lock table은 P1 스택 teardown 대상이 아닙니다. 공유 ECR 저장소도 다른 배포가 참조할 수
있어 이 회차에서 삭제하지 않았습니다.

## 옮겨 갈 수 있는 부분

이 저장소를 참고하실 때 재사용할 만한 것은 숫자가 아니라 절차입니다.

1. 주입은 **bounded**여야 합니다. 값·대상·TTL·정리 조건을 미리 고정하고, 정리 실패 시 teardown을
   막습니다.
2. phase window는 실제 k6 시작·종료만 씁니다. 주입·정리 gap을 앞 phase에 포함하면 값이 오염됩니다.
3. evidence는 부하를 다시 만들지 않고 같은 manifest로 재조회합니다. 지연 도착은 재조회로 해결합니다.
4. alarm은 실측 전까지 "설정했다" 이상을 주장하지 않습니다. 실제 series와 dimension이 맞는지는 한 번
   돌려 봐야 압니다.

## 이어서 읽기

- [OPS-02 관측 경계](OPS02_OBSERVABILITY.md): 이 회차가 따른 수집·조회 계약
- [증거 상태](EVIDENCE_STATUS.md): 이 회차가 표에서 차지하는 자리
- [아키텍처](ARCHITECTURE.md): 주입 대상이 된 구성
- [저장소 홈](../README.md): 배포 절차와 검증 범위
