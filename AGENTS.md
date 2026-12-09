## Agent skills

### Issue tracker

이슈는 GitHub Issues(sukwony/notion-pdf-mcp)에서 `gh` CLI로 관리합니다. See `docs/agents/issue-tracker.md`.

### Triage labels

기본 라벨 5개(needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix)를 그대로 씁니다. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context 구성입니다(루트의 `GLOSSARY.md`와 `docs/adr/`). See `docs/agents/domain.md`.

## 커밋 규칙

- 이 저장소의 커밋 이메일은 `sukwony@gmail.com`입니다(`git config user.email`, 저장소 설정).
- PR은 `gh pr merge --squash --author-email sukwony@gmail.com`으로 병합합니다. 웹에서 병합할 때는 「Commit email」에서 `sukwony@gmail.com`을 선택합니다.
- 테스트 데이터와 예시는 가상의 값으로 만듭니다.
- `.github/workflows/forbidden-words.yml`이 커밋 이메일·커밋 메시지·파일 내용을 검사합니다.
