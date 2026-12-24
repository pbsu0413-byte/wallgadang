# 월가당 (Wallgadang) — SEC 13F · Form 4 공시 팩트 브리핑

> **유나·세라·루아·하나가 전하는 미국 기관·내부자 지분 변동 소식**  
> Live Site: https://wallgadang.pages.dev/

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![Cloudflare Pages](https://img.shields.io/badge/Cloudflare%20Pages-F38020?style=flat-square&logo=cloudflarepages&logoColor=white)
![Pytest](https://img.shields.io/badge/Pytest-0A9EDC?style=flat-square&logo=pytest&logoColor=white)

## 프로젝트 개요
SEC EDGAR에 공시되는 공식 서류를 결정론적으로 수집·정제하여, 투자 권유나 주가 예측 없이 **객관적 지분 변화 사실(Fact)**만을 전달하는 2-Track 파이프라인입니다.

- **Track 1 (대량 보유 지분 변동 속보 — Form 4)**: 임원·이사·10% 초과 보유자의 Form 4 공시(법정 기한 2영업일)를 수집·해설합니다.
  > **범위 안내**: 임원·이사·10% 초과 보유자의 Form 4만 해당하며, 대부분의 13F 보유 종목 변화는 여기에 나타나지 않습니다. 속보가 없는 주가 자주 있을 수 있습니다.
  > **13D/13G 수집 보류**: 현재 Track 1의 구현 범위는 **Form 4**에 한정되며, Schedule 13D/13G 수집은 구현하지 않았습니다(보류).
- **Track 2 (분기 기관투자자 포트폴리오 변화 — 13F)**: 20개 기관 풀의 연속 두 분기 간 13F-HR 보유 변화(신규 편입, 이번 보고서 미포함, 주식 수 증가/감소/유지)를 집계합니다(분기 말 기준 최대 45일 시차).

---

## 1. 파일럿 예측 단계 결론 및 방향 전환 내역 (`archive/`)

### 1.1 파일럿 예측 모델링 결과 요약
- **목표**: 13F 공시 지표(`run-up`, `weight`, `holder_count`)를 활용한 3개월 초과수익 예측(XGBoost, Logistic Regression).
- **최종 판정**: **게이트 탈락 (PILOT 격리 및 검증 보류)**
  - 실질 금액 커버리지: 87.18% (< 90% 게이트 미달)
  - 가격 데이터 누락률: 5.27% ~ 6.49% (> 5% 게이트 초과)
  - 분석 분기 수: 10개 분기 (< 20개 분기 미달)
- **핵심 원인**:
  - 무료 Yahoo Finance 소스를 사용할 경우 분석 기간 중 과거 상장폐지된 비우량 종목이 유니버스에서 원천 누락되는 **생존편향(Survivorship Bias)**이 발생하며, 이는 코드로는 해결할 수 없는 데이터 소스의 구조적 한계임을 확인했습니다.
  - 이에 따라 통계적 초과수익 예측 및 매매 신호 생성 시도는 공식 보류되었습니다.

### 1.2 아카이브 이동 내역 (`archive/pilot_prediction/`)
예측 모델링, 가격 데이터, 주문 연동과 관련된 모든 레거시 코드는 삭제하지 않고 재현성 근거로 보관되었습니다:
- `features.py`, `models.py`, `prices.py`, `risk_engine.py`, `quality_gate.py`
- `audit_and_fix_pipeline.py`, `run_pilot_v3.py`, `run_pipeline_v2.py`

---

## 2. 현재 시스템 아키텍처 (Track 1 + Track 2)

```
[Track 1: SEC EDGAR Form 4 (2영업일 기한)]        [Track 2: SEC EDGAR 13F-HR (45일 시차)]
       │ (fast_filings.py)                              │ (sec_downloader.py / holdings.py)
       ▼                                                ▼
[거래코드(P/S vs A/D/M/F/G) 분리, 영업일 시차,     [정정본 정책 반영 + 요약 합계 대조 +
 직접/간접 행별 보유, 서류 각주 파싱]               분할(0.5%·80%) / CUSIP 이동 보호]
       │                                                │
       └────────────────────────┬───────────────────────┘
                                ▼
             [출력 검증 게이트 (output_validator.py)]
             (금지 어휘·환각 숫자·역할명·출처 승인 검사)
                                │
                                ▼
       [오리지널 여성 4인 크루 브리핑 (유나, 세라, 루아, 하나)]
```

### 2.1 핵심 원칙
1. **단정적 어휘 배제**: 13F에서 사라진 항목은 '청산'이나 '매도'가 아닌 `NOT_IN_LATEST_REPORT`로 중립 표기합니다. Form 4에서도 코드 `P`와 `S`만 "공개시장 등 매수/매도"로 표기하며, `A`, `D`, `G`, `M`, `F` 등은 SEC 코드 설명 그대로 표기합니다.
2. **거래 후 보유 수량 비합산 원칙**: Form 4 거래 후 보유 수량은 소유 형태(직접/간접)별·행별로 기재되며 임의로 합산하지 않습니다.
3. **기업 이벤트 보호 (13F)**: 다수 기관(보유 기관의 80% 이상)에서 동일 CUSIP이 0.5% 이내 정수비로 급증할 경우 `SPLIT_SUSPECTED`로 플래그합니다.
4. **출처 칸 사람 승인 필수**: 외부 공개 사실 출처(`config/sources.yaml`)는 사람이 검토하여 `status: approved` 및 확인자·URL·확인일을 기록한 경우에만 렌더링됩니다.
5. **투자 권유/매매 금지**: 주가 전망, 적정가 산정, 매매 추천, 증권사 API 연동 기능은 포함하지 않습니다.
