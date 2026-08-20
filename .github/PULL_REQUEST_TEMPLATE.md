## 변경 내용
-

## 변경 이유
-

## 검증

자격증명 없이 재현한 결과만 적어 주세요. 실제 AWS 배포 결과나 계정 식별자는 넣지 않습니다.

- [ ] `bash -n run.sh` / `bash -n run-auth-notification.sh`
- [ ] `scripts/test-*.py`와 `scripts/test_*.py` 전체 통과
- [ ] `terraform fmt -check -recursive`, bootstrap·P1 `validate`, bootstrap·P1 `test` 통과
- [ ] `python3 scripts/check-public-boundary.py` 통과
- [ ] `python3 scripts/check-markdown-links.py` 통과

## 상태 주장 확인

- [ ] `implemented`·`verified`를 `deployed`·`measured`처럼 쓰지 않았습니다
- [ ] 실측하지 않은 값을 임계값이나 SLA로 쓰지 않았습니다

## 공개 경계 확인

- [ ] state·plan·실제 설정·키·`.run/` 산출물을 넣지 않았습니다
- [ ] 실제 AWS 계정 ID, 실제 이메일, 사용자 절대경로, 비공개 저장소 URL을 넣지 않았습니다
