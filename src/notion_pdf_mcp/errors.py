"""색인 대상 파일 추출 중의 영구 실패. extract.py 가 처리 상태(invalid·too_large)로 바꾼다."""


class InvalidFile(ValueError):
    """확장자와 실제 내용이 다른 파일(DRM·암호가 걸린 Office 파일 포함)."""


class TooLarge(ValueError):
    """크기 상한을 넘는 파일."""
