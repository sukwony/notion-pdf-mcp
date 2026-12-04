# notion-pdf-mcp

Notion 검색은 첨부 파일(PDF·Word·PowerPoint·Excel)의 **파일 이름만** 찾고 본문은 찾지 못합니다. 이 도구는 내가 접근할 수 있는 Notion 페이지의 첨부 파일 본문을 주기적으로 로컬에 색인하고, MCP 서버로 검색 결과를 제공합니다. 용어는 [GLOSSARY.md](GLOSSARY.md)를 따릅니다.

- 색인 대상: 페이지 본문의 파일/PDF 블록(토글·목록 안에 중첩된 것 포함), 데이터베이스 "파일과 미디어" 속성에 **Notion으로 업로드한** PDF·docx·pptx·xlsx. 외부 링크 파일, 텍스트 레이어가 없는 스캔본(OCR), 구형 형식(.doc·.ppt·.xls)과 한글(.hwp)은 제외합니다. 색인하지 않는 형식의 첨부 파일도 목록에는 기록해 두므로, 나중에 형식을 추가할 때 페이지를 다시 스캔하지 않아도 됩니다.
  - pptx: 슬라이드 본문과 발표자 노트. docx: 본문·표·머리글·바닥글·각주. xlsx: 문자열 셀과 시트 이름(숫자·날짜 셀은 색인하지 않습니다).
  - 큰 Office 파일도 HTTP Range 요청으로 텍스트가 든 부분만 내려받습니다(예: 47MB pptx에서 0.25MB). PDF는 데이터 폴더의 임시 파일로 받아 처리한 뒤 지우며, `max_pdf_mb`(기본 300MB)까지만 색인합니다.
- 저장: 추출한 텍스트만 데이터 폴더의 `index.db`(SQLite)에 저장하고, 원본 파일은 저장하지 않습니다. 외부 전송은 Notion API 호출과 첨부 파일 다운로드뿐입니다.
  - 데이터 폴더: macOS `~/Library/Application Support/notion-pdf-mcp`, Windows `%LOCALAPPDATA%\notion-pdf-mcp`
- 검색: SQLite FTS5 trigram 키워드 검색. PDF 추출기마다 한국어 띄어쓰기가 다르게 복원되므로 **공백을 무시하고** 비교합니다. 3글자 미만 단어는 LIKE로 처리합니다.

## 설치

macOS와 Windows를 지원합니다. 저장소가 비공개이므로 GitHub 저장소 읽기 권한이 필요하고, git이 GitHub에 로그인된 상태여야 합니다(macOS: `gh auth setup-git`, Windows: Git for Windows가 첫 접근 때 브라우저 로그인 창을 표시합니다).

### 1. uv·git 설치

```sh
brew install uv gh && gh auth login && gh auth setup-git   # macOS (git 은 Xcode Command Line Tools 에 포함)
winget install astral-sh.uv; winget install Git.Git        # Windows PowerShell, 설치 후 터미널을 다시 엽니다
```

### 2. 도구 설치

```sh
uv tool install git+https://github.com/sukwony/notion-pdf-mcp
```

`notion-pdf`, `notion-pdf-mcp` 명령이 PATH에 등록됩니다. uv가 PATH에 없다고 경고하면 `uv tool update-shell`을 실행하고 터미널을 다시 엽니다. 파이썬이 없으면 uv가 자동으로 내려받습니다. 업데이트는 `uv tool upgrade notion-pdf-mcp`로 진행합니다. Windows에서는 실행 중인 프로그램 파일을 바꿀 수 없으므로, 업데이트 전에 `notion-pdf schedule uninstall`로 예약 작업을 해제하고 Claude 앱을 종료합니다. Claude에서 `reindex`로 시작한 색인은 앱을 종료해도 계속 실행되므로 `notion-pdf status`의 `running`이 `false`가 될 때까지 기다리거나 작업 관리자에서 `python.exe`를 종료합니다. 업데이트가 끝나면 `notion-pdf schedule install`을 다시 실행합니다.

### 3. Notion 토큰 등록

Notion developer portal에서 Personal Access Token을 만든 뒤 아래 명령을 실행하고 토큰을 붙여 넣습니다(입력 내용은 화면에 표시되지 않습니다). 토큰이 유효한지 확인한 뒤 macOS는 키체인, Windows는 자격 증명 관리자에 저장합니다.

```sh
notion-pdf auth
```

클립보드에서 바로 넘길 수도 있습니다: macOS `pbpaste | notion-pdf auth`, Windows PowerShell `Get-Clipboard | notion-pdf auth`

### 4. 주기 색인 등록

```sh
notion-pdf schedule install
```

macOS는 launchd, Windows는 작업 스케줄러(`notion-pdf-mcp-index`, 관리자 권한 불필요)에 등록하고 바로 첫 색인을 시작합니다.

**첫 색인은 오래 걸립니다.** Notion API 요청 제한(초당 약 3회) 때문에 접근 가능한 페이지가 수십만 개이면 며칠이 걸리고, PC가 켜져 있고 잠자기 상태가 아닐 때만 진행됩니다. 중간에 PC를 꺼도 다음 실행 때 이미 처리한 페이지와 파일은 건너뜁니다. 필요 없는 큰 영역은 [설정](#설정-선택)의 `exclude_page_ids`로 제외하면 시간을 줄일 수 있습니다. 진행 상황은 `notion-pdf status`로 확인합니다.

### 5. MCP 클라이언트 등록

```sh
# Claude Code (macOS·Windows 공통)
claude mcp add --scope user notion-pdf -- notion-pdf-mcp
```

Claude Desktop: 설정 파일의 `mcpServers`에 추가하고 앱을 재시작합니다. 실행 파일의 절대 경로는 macOS `which notion-pdf-mcp`, Windows `where.exe notion-pdf-mcp`로 확인합니다.

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
"notion-pdf": { "command": "/절대/경로/notion-pdf-mcp", "args": [] }
```

Windows 경로는 JSON에서 역슬래시를 두 번 씁니다(예: `"C:\\Users\\me\\.local\\bin\\notion-pdf-mcp.exe"`).

## MCP 도구

| 도구 | 설명 |
|---|---|
| `search_files(query, limit=10)` | 구간 단위 검색. 발췌문, 파일 이름·형식, 구간(PDF 쪽, pptx 슬라이드, xlsx 시트·행 범위, docx 약 2,000자 단위), Notion 페이지 제목·경로·URL |
| `read_file(file_id, sections="1-3")` | 특정 구간 전체 텍스트(최대 10개 구간) |
| `index_status()` | 마지막 실행 시각·오류, 형식별·상태별 파일 수, 색인하지 않는 첨부 파일의 확장자 상위 10개, 텍스트 추출 실패 목록 |
| `reindex(full=False)` | 백그라운드 색인 즉시 시작 |

서버 안내문(instructions)에 "Notion 검색과 search_files 를 함께 호출"하도록 적어 두었습니다.

이전 버전(PDF만 색인)에서 업그레이드하는 경우:
- 도구 이름이 `search_pdfs`→`search_files`, `read_pdf`→`read_file`로, `read_file`의 인자가 `pages`→`sections`로 바뀌었습니다. 권한 허용 목록(`mcp__notion-pdf__search_pdfs` 등)이나 프롬프트에 이전 이름을 적었다면 함께 바꾸고 MCP 클라이언트를 재시작하세요.
- CLI `search`·`status`의 JSON 키도 바뀌었습니다: `pdf_page`→`section`, `pdf_page_count`→`section_count`, `pdf_files`→`files`, `pdf_pages_indexed`→`sections_indexed`.
- 업그레이드 후 첫 색인에서는 Office 파일을 찾기 위해 이미 스캔한 페이지를 한 번 다시 스캔합니다. 이미 색인한 PDF는 다시 내려받지 않습니다.

## 색인 주기

- launchd(macOS) 또는 작업 스케줄러(Windows)가 3시간마다 `notion-pdf index` 를 실행합니다(잠자기 중이었다면 깨어난 뒤 실행). 실패하면 10분 뒤 다시 실행합니다.
- 마지막 전체 색인 후 7일이 지났으면 전체 색인, 아니면 증분 색인을 실행합니다.
  - 증분: 최근 수정 순으로 페이지 목록을 받다가 지난 실행 시각(1시간 여유)보다 오래된 페이지가 나오면 멈춥니다.
  - 전체: 모든 페이지 목록을 받고, 목록에 없는 페이지(삭제·권한 상실)의 첨부 파일을 색인에서 지웁니다(동기화 블록 사본처럼 다른 페이지에도 있는 파일은 유지합니다).
  - 두 방식 모두 마지막 스캔 이후 수정되지 않은 페이지는 블록을 다시 읽지 않고, 이미 색인한 파일은 다시 내려받지 않습니다.
- 첨부 파일을 찾는 방식이 바뀐 버전으로 업데이트하면(예: Office 파일 지원), 다음 실행은 전체 색인이 되고 이전 버전으로 스캔한 페이지를 수정 여부와 관계없이 다시 스캔합니다. 이미 색인한 PDF는 다시 내려받지 않습니다.
- 첫 전체 색인은 모든 페이지의 블록을 읽어야 하므로(Notion API 초당 약 3회 제한) 페이지가 수십만 개이면 며칠이 걸립니다.

## CLI

```sh
notion-pdf index [--full|--incremental] [--rescan] [-v]
notion-pdf search 대출 운영규정
notion-pdf read <file_id> 2-4
notion-pdf status
notion-pdf schedule install|uninstall|run
```

로그: 데이터 폴더의 `index.log`

## 설정 (선택)

데이터 폴더의 `config.toml`(UTF-8)

```toml
exclude_page_ids = ["https://www.notion.so/...페이지-URL", "0123456789abcdef0123456789abcdef"]  # 하위 페이지 포함 제외
max_pdf_mb = 300      # 올리면 크기 초과로 건너뛴 PDF 중 새 상한 이하인 파일을 다음 증분 색인에서 처리
incremental_hours = 3   # 변경 후 `notion-pdf schedule install` 다시 실행
full_days = 7
```

제외 목록을 바꾼 뒤에는 `notion-pdf index --full --rescan` 을 한 번 실행합니다.

## 개발

```sh
git clone https://github.com/sukwony/notion-pdf-mcp && cd notion-pdf-mcp
uv sync
uv run pytest
uv run ruff check src tests
```

clone한 환경에서 바로 쓰려면 위 명령 앞에 `uv run`을 붙입니다(예: `uv run notion-pdf schedule install`). 주기 실행에는 `schedule install`을 실행한 파이썬 환경이 등록되므로, `uv tool` 설치와 clone 환경을 바꿀 때는 `schedule install`을 다시 실행합니다. CI(GitHub Actions)는 macOS와 Windows에서 테스트를 실행하고, `ruff check`로 코드를 검사합니다. ruff 버전은 dev 의존성으로 고정되어 있습니다.

테스트는 합성 데이터와 테스트에서 생성한 PDF·Office 파일만 사용합니다. 실제 Notion 응답이나 첨부 파일을 저장소에 넣지 마세요.
