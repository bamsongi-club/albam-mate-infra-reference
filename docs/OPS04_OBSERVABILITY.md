# OPS-04 AI 사용량·추정 비용 관측 경계

> 규칙을 정의하는 **계약 문서**입니다. 현재 판정은 `BLOCKED_REAPPROVAL`이라 배포할 수 없습니다.
> 그 판단의 배경은 [설계 판단과 한계](DESIGN_DECISIONS.md)의 관측 절에, 전체 맥락은
> [저장소 홈](../README.md)에 있습니다.

이 문서는 앱 이슈 [albam-mate#872](https://github.com/bamsongi-club/albam-mate/issues/872)의 승인 T1~T6와 공개 가격 snapshot을 비공개 CloudWatch 관측에 연결하는 배포 경계를 정의한다. 구현·자동 검증·AWS 배포·실측·teardown 상태는 서로 분리한다.

## Dashboard와 가격 적격성

목표 dashboard `${project_name}-${stack_id}-ops04`는 고정 `release`에서 요청 수, input/output/total token, 비용 경고만 조회한다. prompt·응답·Tool 원문, 사용자·session 식별자, request ID와 임의 tag는 조회하거나 저장하지 않는다.

가격 snapshot은 공개 앱 저장소 `docs/measurements/ops-04/`가 소유한다. 현재 앱 meter에는 cached input 여부와 요청별 272,000 input token 초과 여부를 판정할 bounded 신호가 없다. 따라서 aggregate token에 standard 요율을 곱한 숫자는 유효한 비용 추정이 아니며, 비용은 `NO_OBSERVATION`이다. 해당 신호가 준비되기 전에는 숫자 비용 query를 만들지 않는다.

앱 이슈 [albam-mate#872](https://github.com/bamsongi-club/albam-mate/issues/872) 승인 T1의 `outcome`은 [albam-mate#852](https://github.com/bamsongi-club/albam-mate/issues/852)가 실제로 고정한 bounded `status` tag를 뜻한다. 인프라는 별도 `outcome` label을 추정하거나 추가하지 않는다.

## 배포 차단 gate

`ops04_enabled`의 기본값은 `false`다. `true`로 변경하면 Terraform precondition이 다음 조건을 모두 확인하고, 하나라도 충족하지 않으면 dashboard와 alarm 적용을 차단한다.

- cached input·장문 요청의 가격 적격성 신호가 `AVAILABLE`이다.
- 모든 P2 신규 application OTLP meter의 release별 series 수가 닫혀 있다.
- 전체 series 합계가 승인 상한 128 이하이다.
- 14일 중앙 로그 ingestion과 alarm PromQL API sample 수가 측정됐다.

현재 인벤토리는 AI usage meter만으로도 알려진 series가 상한을 넘고, 알려진 월 비용 하한도 `$10`을 넘는다. 공통 JVM/HTTP meter 일부와 중앙 로그 사용량도 미관측이다. 따라서 현재 판정은 `BLOCKED_REAPPROVAL`이며 `ops04_enabled=true`로 배포할 수 없다.

gate가 열리면 `${project_name}-${stack_id}-ops04-cost-warning` alarm은 같은 release의 `assistant.cost.warning.events` 5분 증가량을 SNS warning·OK action에 연결한다. 자동 quota 변경·feature 활성화·서버 재시작은 수행하지 않는다.

## 전체 P2 관측 비용

`scripts/ops04-cost-assumptions.json`은 OPS-04 증분만이 아니라 다음 T5 범위를 목록화한다.

- P2 신규 application OTLP meter별 series와 export당 datapoint
- P2 중앙 로그 group 수·14일 보존·월 ingestion
- P2 standard alarm metric 수와 dashboard 수
- PromQL alarm이 읽는 월 API sample 수
- P2 예산에서 제외해 별도 표시하는 기존 host 관측 alarm·dashboard·metric 비용

계산기는 실제 수집 byte 기준 OTel ingestion, 중앙 로그, 유료 dashboard, standard alarm, metric API query를 합산한다. 값이 하나라도 누락되면 합계를 `0`으로 대체하지 않고 `NO_OBSERVATION`으로 유지한다. series 상한 초과나 완성된 합계의 월 `$10` 초과는 `BLOCKED_REAPPROVAL`이다.

```powershell
python scripts/estimate-ops04-monthly-cost.py --assumptions scripts/ops04-cost-assumptions.json
python scripts/test-ops04-cost.py
python scripts/test-ops-state.py
terraform -chdir=stacks/aws/p1 test
```

## AWS 실측과 증거 경계

가격 적격성 계약과 비용 gate가 준비되고 재승인된 뒤에만 고정 release로 한 번 배포한다. 같은 UTC 구간에서 요청·token·가격 snapshot 재계산, `$4` warning과 `OK → ALARM → OK`, 실제 SNS warning·복구 수신을 연결하고 receipt를 보존한 뒤 teardown한다.

## 현재 상태

- planned: 앱 이슈 [albam-mate#872](https://github.com/bamsongi-club/albam-mate/issues/872) 승인 T1~T6와 공개 가격 snapshot을 고정했다.
- implemented: 숫자 비용 오표시를 제거하고, 전체 P2 비용 인벤토리와 Terraform 배포 차단 gate를 구현했다.
- verified: 로컬 Python·Terraform 정적/계약 검증 범위만 기록한다.
- deployable: 가격 적격성·series·로그·query sample 조건 미충족으로 차단됐다.
- deployed: 이번 변경을 AWS에 적용하지 않았다.
- measured: 실제 metric 도착, 비용 재계산, SNS warning·복구와 teardown을 실행하지 않았다.

## 이어서 읽기

- [설계 판단과 한계](DESIGN_DECISIONS.md): 관측을 좁게 유지하는 이유
- [OPS-03 관측 경계](OPS03_OBSERVABILITY.md): 실패·이상 계열의 계약
- [증거 상태](EVIDENCE_STATUS.md): 항목별 사실 수준
- [저장소 홈](../README.md): 배포 절차와 검증 범위
