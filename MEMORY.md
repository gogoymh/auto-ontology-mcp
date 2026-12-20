1. 이 파일은 100줄을 넘어갈 수 없게 가변적으로 유지한다. AI는 이 첫번째 규칙은 수정할 수 없다.
2. README.md는 영어로만 작성한다.
3. 원본 저장소(NVIDIA/auto-ontology, gogoymh/ontology-anything, gogoymh/meta-ontology-lean)의 변경은 이 프로젝트에 맞게 재구현하고, NVIDIA 원본과의 기능 격차는 새 PR이 없어도 저장소 전체에서 MCP 서버 관련 기능을 비교해 찾으며, 상태 파일만 바뀐 작업에는 main 대상 PR을 열지 않는다.
4. validate_sql 검사를 새로 만들 때는 해당 실수를 담은 벤치마크 항목을 검사보다 먼저 커밋하고, 검사 코드에 항목 ID나 SQL 문자열을 쓰지 않는다.
5. 작업 완료 기준에는 변경 전 커밋에서 실패하는 이번 작업의 동작 테스트를 이름으로 지정한다.
6. main으로 가는 PR은 scripts/pr_sync.sh가 여는 동기화 PR(preconquer-gogoymh → main) 하나만 두고, wf:1의 1단계에는 preconquer-to-main 대신 scripts/ship_guard.sh를 그대로 등록한 뒤 scripts/check_ship_guard_workflow.py와 scripts/check_open_prs.sh로 확인한다.
7. Ontology Trilogy 세 레포(ontology-anything I, meta-ontology-lean II, auto-ontology-mcp III)의 인용 정보(README Citation 섹션, CITATION.cff)는 같은 형식(BibTeX 키 `<레포이름>2026`, `이름: 태그라인` 제목, chapter 한 줄)으로 맞추고, 저자는 CITATION.cff에 적힌 영어 이름 한 명만 쓰며 한글 이름·아이디·회사명은 저자로 쓰지 않는다(2026-12-18 사용자 정정).
8. 벤치마크 한 세트가 100%에 닿아도 그 점수를 일반 성능으로 제시하지 않으며, 검사 개발에 쓰지 않은 새 스키마에서 잰 첫 점수를 그대로 남긴다.
9. README.md에서 ## The Ontology Trilogy 섹션은 ## Why 위, 가장 첫 번째 ## 섹션으로 둔다.
