# 스냅샷 출처

이 저장소는 Bamsongi Club의 비공개 운영 저장소 `albam-mate-infra`에서 한 시점을 떼어 정제한
공개 레퍼런스입니다. 비공개 저장소가 계속 정본이고, 이 저장소는 날짜로 고정한 스냅샷입니다.

| 항목 | 값 |
| --- | --- |
| 원본 저장소 | `bamsongi-club/albam-mate-infra` (Private) |
| `SOURCE_SHA` | `f3334479a9b0a97a02c34cc1ad15708a5eeccec1` |
| `SOURCE_SHA` 커밋 시각 | 2026-08-20 00:38:49 +0900 |
| 추출 방식 | `git archive SOURCE_SHA` (추적 파일 129개만) |
| 원본 CI 상태 | `SOURCE_SHA`에서 Infra validation success |
| 공개일 | 2026-08-20 |
| 스냅샷 버전 | `v2026.08.20` |
| 정제 규칙 버전 | `docs/PUBLICATION_POLICY.md` v1 |
| 배포 완주 검증 | 미검증 |

## 원본 이력을 옮기지 않은 이유

`git archive`로 추적 파일만 꺼냈으므로 이 저장소에는 비공개 저장소의 커밋 이력, 브랜치,
작업 트리의 untracked·ignored 파일이 들어 있지 않습니다. 공개 이력은 네 커밋으로 새로 시작합니다.

## 정제 범위

`SOURCE_SHA` 시점의 추적 파일은 이미 대부분 placeholder 상태였습니다. 이 스냅샷에서 실제로 바꾼 것은
아래가 전부입니다.

| 대상 | 조치 |
| --- | --- |
| 팀원 이름이 들어간 기본 `stack_id` | `reference-demo`로 치환 |
| 팀원 이름이 들어간 알림 계약용 `stack_id` | `reference-notification`으로 치환 |
| 팀원 이름이 들어간 `owner` 값 | `reference-demo`로 치환 |
| 팀원 이름이 들어간 operator ARN | `assumed-role/operator/reference-operator`로 치환 |
| 팀 전용 `AWS_PROFILE` 이름 | `your-aws-profile`로 치환 |
| 지난 날짜의 `expires_at` 예시 | 지정 방법 설명으로 교체 |
| 비공개 저장소 이슈 번호 참조 | 문장에서 제거 |
| 공개 앱 저장소 이슈·PR 참조 | 전체 URL 링크로 교체 |

`load-tests/k6/jiho`는 치환하지 않았습니다. 공개 앱 저장소
[bamsongi-club/albam-mate](https://github.com/bamsongi-club/albam-mate)의 `develop`에 실재하는
디렉터리라서, 바꾸면 러너가 없는 경로를 가리켜 배포 가능성이 깨지고 익명화 이득도 없기 때문입니다.

계정 ID `123456789012`·`000000000000`, `example.com`·`example.invalid` 이메일, `203.0.113.4`
(RFC 5737 TEST-NET-3)는 모두 예약된 문서용 값이라 그대로 두고 공개 경계 검사기의 allowlist에
넣었습니다.

## 갱신 방법

비공개 이력을 merge하거나 자동으로 미러링하지 않습니다. 갱신할 때마다 새 `SOURCE_SHA`를 고정하고,
공개 저장소 PR에서 정제 diff·상태표·검증 결과를 검토한 뒤 새 `vYYYY.MM.DD` 태그를 발행합니다.
이전 태그는 바꾸지 않습니다. 절차는 [docs/PUBLICATION_POLICY.md](docs/PUBLICATION_POLICY.md)를 따릅니다.

## 이어서 읽기

- [공개 정책](docs/PUBLICATION_POLICY.md): 정제 규칙과 allowlist
- [증거 상태](docs/EVIDENCE_STATUS.md): 배포 완주 검증이 미검증인 이유
- [저장소 홈](README.md): 배포 절차와 검증 범위
