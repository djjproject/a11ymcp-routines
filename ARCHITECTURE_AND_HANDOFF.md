# A11yMCP Routine Store — Architecture & Handoff (`djjproject/a11ymcp-routines`)

> 이 문서는 다른 AI 에이전트나 개발자가 `djjproject/a11ymcp-routines` 백엔드 저장소를 즉시 이해하고 이어서 작업할 수 있도록 작성된 아키텍처·운영 핸드오프 문서입니다.

## 1. 시스템 개요 (100% 서버리스)
별도 백엔드 서버/DB 없이 **GitHub Pages + GitHub Issues + GitHub Actions**만으로 A11yMCP 앱의 커뮤니티 루틴 스토어를 운영합니다.

- **공개 정적 사이트 (GitHub Pages)**: `https://djjproject.github.io/a11ymcp-routines/`
  - `index.json` — 전체 루틴 카탈로그 (메타데이터, `used_tools`, `risk_flags`, `sha256`, 평균 별점, 댓글 수)
  - `routines/<id>.json` — 개별 루틴 본문 (`code` 포함; 앱에서 원본 바이트 SHA-256 검증 후 설치)
  - `comments/<id>.json` — 루틴별 별점·댓글 캐시 (비로그인 사용자도 API rate limit 없이 열람)
  - `r/<id>/index.html` — 카카오톡/메신저 공유용 HTTPS 랜딩 페이지 (OpenGraph 메타 + `a11ymcp://store/routine/<id>` 자동 리다이렉트)
  - `r/<id>/og.png` — Pillow + `fonts-nanum`으로 자동 생성되는 1200×630 다크 글래스 OG 썸네일 카드
- **클라이언트 앱**: `djjproject/a11ymcp` (`RoutineStoreHelper.java`, `RoutineStoreUiHelper.java`, `RoutineStoreOAuthActivity.java`)

---

## 2. 디렉토리 및 핵심 파일

| 경로 | 역할 |
|---|---|
| `routines/<id>.json` | 스토어에 게시된 루틴 원본 JSON 파일 (Single Source of Truth) |
| `scripts/build_store.py` | 이슈 처리(`--approve-issue`, `--delete-issue`, `--category-issue`) 및 정적 사이트/OG 썸네일 빌드(`--build-site site`) |
| `.github/workflows/build_store.yml` | `push`, `issues` (`opened`/`labeled`/`edited`), `issue_comment`, `workflow_dispatch` 트리거로 자동 실행 및 GitHub Pages 배포 |
| `.github/ISSUE_TEMPLATE/submit_routine.yml` | 웹 브라우저 수동 루틴 제출용 이슈 템플릿 |

---

## 3. GitHub Issues 기반 프로토콜 (자동화 워크플로)

GitHub 정책상 비-콜라보레이터(일반 사용자)가 `POST /issues` 시 지정한 `labels`는 무시되므로, 모든 자동 트리거는 **이슈 제목 접두사(`startsWith`)** 기준으로 동작합니다.

| 이슈 제목 형식 | 트리거 | 처리 내용 (`build_store.py`) | 권한 검증 |
|---|---|---|---|
| `[Submit] <루틴명>` | `issues.opened` (`--process-pending` 일괄 처리) | 본문 ` ```json ... ``` ` 파싱 → `routines/<id>.json` 생성/업데이트 (`store_version` 자동 `+1`, 선택적 `scheduled_tasks`/`notification_triggers`/`forked_from`/`forked_from_author` 포함) → 이슈 코멘트 후 자동 `closed` | `author`는 JSON 값을 신뢰하지 않고 GitHub 인증 `issue.user.login`으로 강제 설정(업데이트 시 원작성자 유지) |
| `[Delete] <id>` | `issues.opened` (`--process-pending` 일괄 처리) | `routines/<id>.json` 삭제 + `[Store] <id>` 토론 이슈 종료 + 요청 이슈 `closed` | **`issue.user.login == routine.author` 또는 저장소 소유자(`djjproject`)**만 통과, 불일치 시 자동 거부 |
| `[Category] <id> <cat>` | `issues.opened` (`--process-pending` 일괄 처리) | `routines/<id>.json`의 `category` 필드만 갱신 (`store_version` 유지) + 요청 이슈 `closed` | **`issue.user.login == routine.author` 또는 저장소 소유자(`djjproject`)**만 통과, 불일치 시 자동 거부 |
| `[Store] <id> — <이름>` | 자동 생성 (`routine-discussion` 라벨) | 루틴별 별점·댓글 전용 스레드. 댓글 내 `[rating:1]`~`[rating:5]` 태그를 사용자별 최신 1건 기준으로 집계 | 모든 GitHub 로그인 사용자가 댓글/별점 작성 가능 |

---

## 4. 카테고리 및 위험 도구 스캔 규격

- **허용 카테고리 (`VALID_CATEGORIES` / 앱 `RoutineStoreHelper.STORE_CATEGORIES`와 1:1 동기화 필수)**:
  - `general` (기타, 기본값)
  - `finance` (금융·결제)
  - `shopping` (쇼핑·혜택)
  - `voucher` (상품권·쿠폰)
  - `utility` (도구·유틸)
  - `notification` (알림·소통)
  - `system` (시스템·보안)
  - `tutorial` (예제·튜토리얼)
- **자동 보안 분석 (`analyze_code`)**:
  - `call("a11y_...")` / `call("shizuku_...")` 호출 도구 목록을 `used_tools`로 추출.
  - 민감 기능(`shizuku_exec`, `a11y_send_sms`, `a11y_http_request`, `a11y_write_file`, `a11y_delete_file`, `a11y_answer_call` 등)을 `risk_flags`로 표기해 앱에서 경고 배지 표시.
- **무결성 검증 (`sha256`)**:
  - `routines/<id>.json`의 **UTF-8 원본 바이트(개행 포함)** SHA-256을 `index.json`에 기록.
  - 앱의 `RoutineStoreHelper.readHttpResponse()`는 반드시 `ByteArrayOutputStream`으로 원본 바이트를 그대로 읽어야 함(`BufferedReader.readLine()` 사용 시 개행 불일치로 검증 실패).

---

## 5. 보안 및 운영 주의사항
- 이 저장소에는 **어떠한 개인 비밀번호·API 키·PAT·OAuth Secret도 저장하지 않습니다.**
- GitHub Actions는 내장 임시 `secrets.GITHUB_TOKEN`만 사용하며, 연속 요청 충돌 방지를 위해 커밋 직전 `git pull --rebase origin main`을 수행합니다.
- 권장 저장소 보호 설정: **Settings → Rules / Branches**에서 `main` 브랜치의 **Block force pushes** 활성화.
- **로컬 빌드 테스트 명령**:
  ```bash
  python3 scripts/build_store.py --build-site /tmp/test_store_site
  ```
