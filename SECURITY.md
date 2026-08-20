# 보안 제보

이 저장소는 공개 레퍼런스 스냅샷입니다. 실제로 운영 중인 서비스가 아니며, 여기에 있는 코드는 각자의
AWS 계정에 배포되는 것을 전제로 합니다.

## 제보 방법

취약점이나 공개 경계 위반(비밀값, 실제 계정 식별자, 개인정보 노출)을 발견하시면 공개 이슈를 열지
마시고 GitHub Security Advisory로 비공개 제보해 주시기 바랍니다.

- 저장소 상단 **Security** 탭 → **Report a vulnerability**

제보에는 재현 경로, 영향 범위, 확인하신 커밋 SHA를 함께 적어 주시면 감사하겠습니다. 공개 경계
위반이라면 해당 파일 경로와 줄 번호만으로 충분하며, 값 자체를 이슈 본문에 붙여 넣지 않으셔도 됩니다.

## 범위

- 이 저장소의 Terraform·Ansible·스크립트가 만드는 기본 구성의 보안 문제
- 스냅샷에 남은 비밀값·실제 식별자·개인정보
- 공개 경계 검사기가 놓친 패턴

범위 밖입니다.

- 배포자가 직접 바꾼 변수 값 때문에 생긴 노출 (예: `public_access_cidrs`를 넓게 연 경우)
- 공개 앱 저장소 [bamsongi-club/albam-mate](https://github.com/bamsongi-club/albam-mate)의 애플리케이션
  취약점

## 이 저장소가 지키는 경계

- 장기 Access Key를 만들지 않습니다. 접근은 짧은 수명의 SSO profile 또는 역할로 합니다.
- SSH 22를 열지 않습니다. 호스트 접근은 Systems Manager Session Manager로 합니다.
- 비밀값은 저장소에 두지 않고 SSM SecureString에 넣어 배포 시점에 복호화해 읽습니다.
- 인터넷 인바운드는 기본으로 닫혀 있습니다. 자세한 내용은
  [docs/DESIGN_DECISIONS.md](docs/DESIGN_DECISIONS.md)의 보안 경계 절을 따릅니다.

## 이어서 읽기

- [설계 판단과 한계](docs/DESIGN_DECISIONS.md): 보안 경계를 그렇게 그은 이유
- [공개 정책](docs/PUBLICATION_POLICY.md): 공개 경계 검사가 잡는 범위
- [저장소 홈](README.md): 배포 절차와 검증 범위
