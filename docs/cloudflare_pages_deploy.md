# Cloudflare Pages 무료 배포 가이드 (`wallgadang.pages.dev`, 0원)

> **장점**: 무료 HTTPS, 깔끔한 `*.pages.dev` 서브도메인, 무제한 대역폭, `_headers` 보안 헤더 6종 자동 적용, Azure 크레딧 소진과 무관하게 독립 운영 가능.

## 1. 로컬에서 Cloudflare Pages용 `site/` 빌드
```powershell
cd "C:\Users\campus4D052\Desktop\프로젝트\미쿠의 주식일기"
$env:SITE_BASE_URL = "https://wallgadang.pages.dev"
python -m src.build_static_site
```
- `site/` 폴더에 HTML 7종 + `13f/*.html` + `assets/` + `sitemap.xml` + `robots.txt` + **`_headers`**(보안 헤더 6종)가 생성됩니다.
- 현재 `config/site_config.yaml`은 `allow_indexing: false`이므로, 배포 직후에는 **`noindex` + `robots.txt Disallow: /`** 상태로 안전하게 화면·주소만 먼저 확인할 수 있습니다.

## 2. 배포 방법 (택 1)

### 방법 A: 대시보드 드래그 앤 드롭 (가장 빠름 · 1분)
1. [Cloudflare 대시보드](https://dash.cloudflare.com) 로그인(무료 계정)
2. 좌측 메뉴 **Workers & Pages → Create → Pages → Direct Upload** 선택
3. 프로젝트 이름에 **`wallgadang`** 입력 → **`site/` 폴더**를 통째로 드래그 앤 드롭 → **Deploy site**
4. 몇 초 뒤 **`https://wallgadang.pages.dev`** 로 접속해 화면과 보안 헤더 확인

### 방법 B: CLI 1줄 배포 (`wrangler`)
```powershell
npx wrangler pages deploy site --project-name wallgadang
```
(최초 1회 브라우저에서 Cloudflare 로그인 승인 필요)

## 3. 검색 공개 전환 (화면 확인 완료 후)
1. `config/site_config.yaml`에서 `allow_indexing: true`로 변경 (`base_url: "https://wallgadang.pages.dev"` 설정)
2. 재빌드(`python -m src.build_static_site`) 후 재배포하면 `<meta name="robots" content="noindex">`가 제거되고 `robots.txt`에 `Allow: /` + `Sitemap: https://wallgadang.pages.dev/sitemap.xml`이 자동 반영됩니다.
