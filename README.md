# notion-pdf-mcp

Notion 검색은 첨부된 PDF의 **파일 이름만** 찾고 본문은 찾지 못합니다. 이 도구는 내가 접근할 수 있는 Notion 페이지의 PDF를 주기적으로 로컬에 색인하고, MCP 서버로 검색 결과를 제공합니다.

- 색인 대상: 페이지 본문의 파일/PDF 블록(토글·목록 안에 중첩된 것 포함), 데이터베이스 "파일과 미디어" 속성에 **Notion으로 업로드한** PDF. 외부 링크 PDF와 텍스트 레이어가 없는 스캔본(OCR)은 제외합니다.
- 저장: 추출한 텍스트만 `~/Library/Application Support/notion-pdf-mcp/index.db`(SQLite)에 저장하고, 원본 PDF는 저장하지 않습니다. 외부 전송은 Notion API 호출뿐입니다.
- 검색: SQLite FTS5 trigram 키워드 검색. PDF 추출기마다 한국어 띄어쓰기가 다르게 복원되므로 **공백을 무시하고** 비교합니다. 3글자 미만 단어는 LIKE로 처리합니다.

## 설치

```sh
uv sync
# Notion developer portal 에서 만든 Personal Access Token 을 클립보드에 복사한 뒤
pbpaste | uv run notion-pdf auth          # 유효성 확인 후 macOS 키체인에 저장
uv run notion-pdf schedule install        # launchd 등록(바로 첫 색인 시작)
```

MCP 클라이언트 등록:

```sh
# Claude Code
claude mcp add --scope user notion-pdf -- "$PWD/.venv/bin/notion-pdf-mcp"
```

Claude Desktop: `~/Library/Application Support/Claude/claude_desktop_config.json` 의 `mcpServers` 에 추가하고 앱을 재시작합니다.

```json
"notion-pdf": { "command": "/절대/경로/notion-pdf-mcp/.venv/bin/notion-pdf-mcp", "args": [] }
```

## MCP 도구

| 도구 | 설명 |
|---|---|
| `search_pdfs(query, limit=10)` | PDF 쪽 단위 검색. 발췌문, 파일 이름, 쪽 번호, Notion 페이지 제목·경로·URL |
| `read_pdf(file_id, pages="1-3")` | 특정 쪽 전체 텍스트(최대 10쪽) |
| `index_status()` | 마지막 실행 시각·오류, PDF 수, 텍스트 추출 실패 목록 |
| `reindex(full=False)` | 백그라운드 색인 즉시 시작 |

서버 안내문(instructions)에 "Notion 검색과 search_pdfs 를 함께 호출"하도록 적어 두었습니다.

## 색인 주기

- launchd 가 3시간마다 `notion-pdf index` 를 실행합니다(잠자기 중이었다면 깨어난 뒤 실행).
- 마지막 전체 색인 후 7일이 지났으면 전체 색인, 아니면 증분 색인을 실행합니다.
  - 증분: 최근 수정 순으로 페이지 목록을 받다가 지난 실행 시각(1시간 여유)보다 오래된 페이지가 나오면 멈춥니다.
  - 전체: 모든 페이지 목록을 받고, 목록에 없는 페이지(삭제·권한 상실)의 PDF를 색인에서 지웁니다.
  - 두 방식 모두 마지막 스캔 이후 수정되지 않은 페이지는 블록을 다시 읽지 않고, 이미 색인한 파일은 다시 내려받지 않습니다.
- 첫 전체 색인은 모든 페이지의 블록을 읽어야 하므로(Notion API 초당 약 3회 제한) 워크스페이스 규모에 따라 수 시간이 걸릴 수 있습니다.

## CLI

```sh
uv run notion-pdf index [--full|--incremental] [--rescan] [-v]
uv run notion-pdf search 대출 운영규정
uv run notion-pdf read <file_id> 2-4
uv run notion-pdf status
uv run notion-pdf schedule install|uninstall|run
```

로그: `~/Library/Application Support/notion-pdf-mcp/index.log`

## 설정 (선택)

`~/Library/Application Support/notion-pdf-mcp/config.toml`

```toml
exclude_page_ids = ["https://www.notion.so/...페이지-URL", "0123456789abcdef0123456789abcdef"]  # 하위 페이지 포함 제외
max_pdf_mb = 100
incremental_hours = 3   # 변경 후 `notion-pdf schedule install` 다시 실행
full_days = 7
```

제외 목록을 바꾼 뒤에는 `notion-pdf index --full --rescan` 을 한 번 실행합니다.

## 개발

```sh
uv run pytest
```

테스트는 합성 데이터와 생성한 PDF만 사용합니다. 실제 Notion 응답이나 PDF를 저장소에 넣지 마세요.
