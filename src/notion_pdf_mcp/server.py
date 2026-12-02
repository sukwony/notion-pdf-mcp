"""MCP 서버(stdio). stdout 은 프로토콜 전용이므로 다른 출력을 하지 않는다."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from . import service

INSTRUCTIONS = """\
Notion 에 첨부된 PDF 파일의 본문을 로컬 색인으로 검색한다. Notion 검색(notion-search)은 PDF 의 파일 이름만 찾고 본문 내용은 찾지 못한다.
- Notion 의 내용을 찾을 때는 Notion 검색 도구와 search_pdfs 를 함께(병렬로) 호출하고 결과를 합쳐서 답한다.
- search_pdfs 는 공백을 무시하고 단어별 AND 로 비교하는 키워드 검색이다. 결과가 없으면 동의어·핵심 단어 하나로 다시 검색한다.
- 결과의 앞뒤 문맥이 필요하면 read_pdf(file_id, pages) 로 해당 쪽을 읽는다.
- 답할 때는 PDF 파일 이름, 쪽 번호, Notion 페이지 링크를 함께 표시한다.
- 색인은 주기적으로 갱신되므로 최근 첨부한 PDF 가 없으면 index_status 로 마지막 색인 시각을 확인하고, 필요하면 reindex 를 호출한다.
"""

mcp = MCPServer("notion-pdf", instructions=INSTRUCTIONS, log_level="WARNING")


@mcp.tool()
def search_pdfs(query: str, limit: int = 10) -> dict:
    """Notion 에 첨부된 PDF 본문을 키워드로 검색한다. PDF 쪽 단위로 발췌문, 파일 이름, 쪽 번호, Notion 페이지 제목·경로·URL 을 반환한다.

    query: 검색어. 공백으로 나눈 단어를 모두 포함하는 쪽을 찾는다(한국어 띄어쓰기 차이는 무시).
    limit: 최대 결과 수(1-50).
    """
    return service.search_pdfs(query, limit)


@mcp.tool()
def read_pdf(file_id: str, pages: str = "1-3") -> str:
    """search_pdfs 결과의 file_id 로 PDF 의 특정 쪽 전체 텍스트를 읽는다. pages 는 '4' 또는 '3-6' 형식(한 번에 최대 10쪽)."""
    return service.read_pdf(file_id, pages)


@mcp.tool()
def index_status() -> dict:
    """색인 상태: 마지막 실행 시각·모드·오류, PDF 수, 텍스트를 추출하지 못한 PDF 목록."""
    return service.index_status()


@mcp.tool()
def reindex(full: bool = False) -> str:
    """색인을 백그라운드에서 즉시 시작한다. full=True 면 삭제·권한 변화까지 정리하는 전체 색인(시간이 더 걸림)."""
    return service.start_reindex(full)


def run() -> None:
    mcp.run()
