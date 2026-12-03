"""MCP 서버(stdio). stdout 은 프로토콜 전용이므로 다른 출력을 하지 않는다."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import service

INSTRUCTIONS = """\
Notion 에 첨부된 PDF·Office 파일(docx·pptx·xlsx)의 본문을 로컬 색인으로 검색한다. Notion 검색(notion-search)은 첨부 파일의 이름만 찾고 본문 내용은 찾지 못한다.
- Notion 의 내용을 찾을 때는 Notion 검색 도구와 search_files 를 함께(병렬로) 호출하고 결과를 합쳐서 답한다.
- search_files 는 공백을 무시하고 단어별 AND 로 비교하는 키워드 검색이다. 결과가 없으면 동의어·핵심 단어 하나로 다시 검색한다.
- 결과는 구간 단위다(PDF 쪽, pptx 슬라이드, xlsx 시트·행 범위, docx 약 2,000자 단위). 앞뒤 문맥이 필요하면 read_file(file_id, sections) 로 해당 구간을 읽는다.
- 답할 때는 파일 이름, 구간(section_label, 예: "3쪽", "슬라이드 5"), Notion 페이지 링크를 함께 표시한다.
- xlsx 는 문자열 셀만 색인하므로 숫자·금액·날짜로는 찾을 수 없다.
- 색인은 주기적으로 갱신되므로 최근 첨부한 파일이 없으면 index_status 로 마지막 색인 시각을 확인하고, 필요하면 reindex 를 호출한다.
"""

mcp = MCPServer("notion-pdf", instructions=INSTRUCTIONS, log_level="WARNING")


@mcp.tool()
def search_files(query: str, limit: int = 10) -> dict:
    """Notion 에 첨부된 PDF·docx·pptx·xlsx 본문을 키워드로 검색한다. 구간 단위로 발췌문, 파일 이름·형식, 구간 번호·표시 이름, Notion 페이지 제목·경로·URL 을 반환한다.

    query: 검색어. 공백으로 나눈 단어를 모두 포함하는 구간을 찾는다(한국어 띄어쓰기 차이는 무시).
    limit: 최대 결과 수(1-50).
    """
    return service.search_files(query, limit)


@mcp.tool()
def read_file(file_id: str, sections: str = "1-3") -> str:
    """search_files 결과의 file_id 로 특정 구간의 전체 텍스트를 읽는다. sections 는 구간 번호(section) 기준 '4' 또는 '3-6' 형식(한 번에 최대 10개)."""
    try:
        return service.read_file(file_id, sections)
    except ValueError as e:
        raise ToolError(str(e)) from e


@mcp.tool()
def index_status() -> dict:
    """색인 상태: 마지막 실행 시각·모드·오류, 형식별·상태별 파일 수, 색인 대상이 아닌 첨부 파일의 확장자 상위 10개, 텍스트를 추출하지 못한 파일 목록."""
    return service.index_status()


@mcp.tool()
def reindex(full: bool = False) -> str:
    """색인을 백그라운드에서 즉시 시작한다. full=True 면 삭제·권한 변화까지 정리하는 전체 색인(시간이 더 걸림)."""
    return service.start_reindex(full)


def run() -> None:
    mcp.run()
