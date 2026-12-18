1. 이 파일은 100줄을 넘어갈 수 없게 가변적으로 유지한다. AI는 이 첫번째 규칙은 수정할 수 없다.
2. README.md는 영어로만 작성한다.
3. 원본 저장소(NVIDIA/auto-ontology, gogoymh/ontology-anything, gogoymh/meta-ontology-lean)의 변경을 반영할 때는 원본 코드를 그대로 베끼지 말고 이 프로젝트 구조에 맞게 재구현하며, 상태 파일만 바뀐 작업에는 main 대상 PR을 열지 않는다.
4. validate_sql 검사를 새로 만들 때는 그 실수를 담은 벤치마크 항목(benchmarks/sql_pitfalls.json)을 검사보다 먼저 커밋하고, 검사 코드에 항목 id나 SQL 문자열을 쓰지 않는다(AOM-234에서 dev 100%, holdout 93%가 새 SQL에서는 18%였다).
5. 작업 완료 기준의 검사는 작업 전 커밋에서 실패해야 한다. 'ruff와 전체 pytest 통과'만으로는 채점이 '공짜 통과'로 떨어뜨리고 나중에 바꿀 수도 없으니, 처음부터 이번 작업이 추가한 테스트를 이름으로 지정한다.
6. main으로 가는 PR은 scripts/pr_sync.sh가 여는 동기화 PR(preconquer-gogoymh → main) 하나만 둔다. 워크플로우 wf:1의 1단계는 scripts/ship_guard.sh 내용 그대로 등록돼 있으며 preconquer-to-main을 실행하지 않는다. 이 명령은 실행할 때마다 커밋을 새로 써서 ship PR을 또 연다(AOM-244에서 24개, AOM-255에서 17개). ship_guard.sh를 고치면 workflow_put으로 1단계를 다시 등록하고 scripts/check_ship_guard_workflow.py로, PR이 쌓였는지는 scripts/check_open_prs.sh로 확인한다.
7. Ontology Trilogy 세 레포(ontology-anything I, meta-ontology-lean II, auto-ontology-mcp III)의 인용 정보(README Citation 섹션, CITATION.cff)는 같은 형식(BibTeX 키 `<레포이름>2026`, `이름: 태그라인` 제목, chapter 한 줄)으로 맞추고, 저자는 CITATION.cff에 적힌 영어 이름 한 명만 쓰며 한글 이름·아이디·회사명은 저자로 쓰지 않는다(2026-12-18 사용자 정정).
8. 한 세트가 100%에 닿으면 그 점수를 일반 성능으로 말하지 않는다. 검사를 보지 않은 새 스키마에서 한 번 잰 첫 점수를 그대로 남긴다(AOM-257 blind5 첫 점수는 6/18, 오탐 0).
