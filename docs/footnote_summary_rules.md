# Form 4 각주 요약 규칙 문서 (`docs/footnote_summary_rules.md`)

## 1. 목적 및 150자 절단 폐기 원칙
- 기존 150자 절단 방식은 이니셜(`J.`, `C.`)·법인 약어(`L.P.`, `Inc.`)에서 문장이 끊기거나 핵심 내용이 잘리는 한계가 있어 **완전히 폐기**했습니다.
- LLM 의역 없이 100% 코드 기반 규칙 분류(`FastAlertBuilder._summarize_footnote_one_line`)로 한국어 라벨과 원문 검증된 숫자·주체명을 추출하고, `<details>` 접기 영역에 영문 원문 전체를 보존합니다.

## 2. 규칙 기반 분류 및 원문 검증 추출
1. **가중평균 / 단일 체결 단가 안내**: `weighted average` 또는 `prices ranging` / `single transaction at a price of` 포함 시 `$XX.XXXX` 단가/범위를 추출하고 원문 존재 여부를 코드로 검증합니다.
2. **증여 설명**: `charitable gift` / `gift` 포함 시 증여 수량을 추출해 표시합니다.
3. **자회사·연금·펀드 보유분**: `owned by`, `held directly by`, `held for the benefit of`, `pension plan`, `subsidiary` 포함 시 원문에 존재하는 주체명과 보유 수량을 추출합니다.
4. **소유권 부인 조항**: 원문 전체에 `disclaim`이 **실제로 존재할 때만** `[소유권 부인 조항 포함]` 라벨을 붙입니다.
5. **미분류 각주**: 위 규칙에 해당하지 않는 각주는 **`[분류 못 함 (원문 참조)]`**로 표시하여 잘못된 요약이나 환각을 원천 차단합니다.
6. **문장 경계 안전 분리 (`split_sentences_safe`)**: 문장 분리가 필요할 때도 `J.`, `C.`, `L.P.`, `Inc.`, `Corp.`, `LLC.` 등의 마침표를 보호해 중간 절단을 방지합니다.
