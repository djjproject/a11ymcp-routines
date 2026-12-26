# A11yMCP Routine Store (`djjproject/a11ymcp-routines`)

A11yMCP 앱의 **루틴 스토어** 백엔드 저장소입니다.  
별도 서버 없이 **GitHub Pages + GitHub Issues + GitHub Actions**만으로 카탈로그 배포, 별점(1~5점) 집계, 댓글 캐싱, 루틴 제출·검수를 자동 처리합니다.

## 초기 설정 (1회)
1. GitHub 저장소 **Settings → Pages → Source**에서 **GitHub Actions**를 선택합니다.
2. **Actions** 탭에서 `Build & Deploy Routine Store` 워크플로를 1회 수동 실행(`Run workflow`)하면 `https://djjproject.github.io/a11ymcp-routines/index.json`이 생성됩니다.
3. 앱 내 원클릭 리다이렉트 로그인(댓글·별점·공유)을 위해 GitHub **Settings → Developer settings → OAuth Apps → New OAuth App**에서:
   - **Application name**: `A11yMCP Routine Store`
   - **Homepage URL**: `https://djjproject.github.io/a11ymcp/`
   - **Authorization callback URL**: `a11ymcp://oauth/callback`
   - 발급된 **Client ID**와 **Client Secret**(또는 토큰 교환 프록시 URL)을 `RoutineStoreHelper.java`에 내장하면, 사용자가 앱에서 **GitHub 로그인** 버튼 한 번으로 브라우저 승인 → 자동 앱 복귀 로그인을 할 수 있습니다.

## 루틴 승인 흐름
1. 사용자가 앱의 **스토어에 공유** 또는 GitHub Issue로 루틴을 제출하면 `routine-submission` 라벨이 붙습니다.
2. 관리자가 코드를 검토한 뒤 **`approved`** 라벨을 붙이면 GitHub Actions가 자동으로 `routines/<id>.json`에 반영하고 토론용 Issue(`routine-discussion`) 생성 후 카탈로그를 재배포합니다.
