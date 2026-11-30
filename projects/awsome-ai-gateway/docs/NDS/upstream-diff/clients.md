# 클라이언트, 직원 배포와 관리 정책

**한국어** · [English](clients.en.md) · [비교 목차](README.md)

운영자는 사용 환경과 배포 프로필을 선택하고, 개발자는 인증 캐시·설치·관리 설정의 경계를 확인할 수 있습니다. 플랫폼별 절차는 직원용 가이드에 있습니다. [직원 설정](../guides/clients/client-setup.md)

## Windows·Linux·macOS 설치와 원복

- **기존** — 기준에는 gateway CLI와 컨테이너 실행 예제가 있었습니다.
- **문제점** — OS별 설치 및 업데이트가 수동이면 조직 설정 편차가 크고, 제거 시 사용자의 기존 설정이 사라질 수 있습니다. 외부 네트워크가 제한된 Windows 환경도 필요했습니다.
- **해결** — Windows Inno Setup과 선택 오프라인 wheel, Linux deb 패키징 및 플랫폼별 관리 배포 가이드를 추가합니다. site 설정과 생성된 관리 drop-in을 사용하고 배포 파일의 버전, 설치·재설치·제거 이후 복구 상태를 확인합니다.

변경 근거 `2bcdab15` · `d0a8e080` · [installer source](../../../installer)

## CLI 로그인, 캐시와 기기 자격 증명

- **기존** — CLI와 API 키 helper가 기본 OIDC/STS 로그인 및 VK 획득을 처리했습니다.
- **문제점** — 잘못된 issuer·admin URL의 캐시나 만료 경계의 자격을 재사용하면 다시 로그인해도 401이 반복될 수 있습니다. 공유 설정 경로에 bearer나 VK를 기록하면 다른 사용자가 볼 수 있습니다.
- **해결** — helper는 issuer와 admin URL이 일치하고 유효 시간이 남은 캐시를 재사용합니다. 만료 전 갱신과 실패 처리를 강화하고, 사용자 비밀 파일에는 쓰기 권한 제한·원자적 교체를 적용합니다. OTEL 자격은 사용자별 환경으로 전달합니다. 직원 설치값은 `./deploy client-values`로 생성하고 키와 배포 URL의 범위를 함께 확인합니다.

변경 근거 `1ca215d5` · `4961c7f3` · `cc4ffed1` · [VK helper](../../../gateway-cli/src/api_key_helper) · [helper tests](../../../gateway-cli/tests/unit/test_api_key_helper_main.py)

## Claude Code·Cowork·Codex 라우팅과 앱 구분

- **기존** — 기준의 CLI, Claude·Codex용 컨테이너 경로와 호환 요청이 있었습니다.
- **문제점** — 한 환경의 URL·모델 별칭·정책을 다른 앱에 복사하면 맞지 않는 API 형태나 앱 그룹으로 요청이 분류될 수 있습니다.
- **해결** — Claude Code의 Anthropic 호환 경로, Cowork의 HTTPS inference gateway와 관리 프로필, Codex의 OpenAI 호환 `/v1` 설정을 구분합니다. 앱 식별에 따라 유효 모델 권한, 기본 모델, 앱 예산과 사용량이 달라집니다. 첫 inference 요청에서 응답뿐 아니라 표시된 앱과 모델 별칭도 확인합니다.

변경 근거 `2bcdab15` · `d77db5a0` · `8ad2016f` · [client profiles](../../../gateway-clients) · [client admin guide (KO)](../guides/clients/client-admin.md) · [client admin guide (EN)](../guides/clients/client-admin.en.md)

## Cowork 관리 배포와 설정 보존

- **기존** — 기준의 일반 CLI 경로만으로는 데스크톱의 설치·프로필 수명주기를 다루기 어려웠습니다.
- **문제점** — 직원마다 inference gateway와 인증 설정을 편집하면 사용자별 접속 상태 차이와 수동 복구 작업이 생깁니다.
- **해결** — Cowork 설치기와 관리 프로필을 추가하고 설치·제거·기존 설정 복원 절차를 제공합니다. Windows와 macOS 가이드에 환경별 설정과 검증점을 둡니다. HTTPS 연결, 실제 관리 프로필, 로그인과 첫 사용을 같은 환경에서 확인합니다.

변경 근거 `a11b7073` · [Cowork installer](../../../cowork-installer) · [Cowork guides](../cowork/README.md)

## 동적 Claude Code 정책

- **기존** — 관리 기본값은 주로 설치한 설정에 담겼습니다.
- **문제점** — 배포 이후 중앙 정책이 바뀌어도 기기가 다시 설치되기 전에는 설정이 달라질 수 있습니다. 정책 공급 경로 장애 때도 어떤 관리값이 적용되는지 알아야 합니다.
- **해결** — 선택 `policy-helper`가 VK로 `GET /v1/policy`를 읽고 로컬 기본 정책에 허용된 조각을 병합합니다. macOS 설치·점검·원복 도구를 포함합니다. 정책 helper 설치 여부와 VK, 서버 정책 응답, 로컬 유효값을 순서대로 확인합니다.

변경 근거 `73f78dc5` · `0bf98c9f` · `3349c975` · [policy helper source](../../../policy-helper)
