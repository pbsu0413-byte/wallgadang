"""
SEC EDGAR 13F-HR 공시 XML 파싱 및 전처리 모듈 (보강 버전).
- XML 네임스페이스 변형 처리
- 단위 변환: 2023년 이전 제출분은 천 달러($1,000), 2023년 이후 제출분은 원 달러($1)
- 옵션(putCall: CALL, PUT) 및 채권(NOTE, BOND, DEBENTURE 등) 제외
- 동일 CUSIP 중복 행 집계
"""

from typing import List, Dict, Any, Optional
import xml.etree.ElementTree as ET
import pandas as pd


# 채권 관련 식별 키워드
BOND_KEYWORDS = ["NOTE", "BOND", "DEBENTURE", "CONV", "SUBORDINATED"]


def parse_13f_xml_table(
    xml_content: str,
    filing_date: Optional[pd.Timestamp] = None,
    include_options: bool = False
) -> List[Dict[str, Any]]:
    """
    13F-HR informationTable XML 파싱.
    filing_date가 2023-01-01 이전이면 value 필드에 1000을 곱하여 원 달러 단위로 정규화.
    include_options=False인 경우 CALL/PUT 옵션 행 제외, True인 경우 유지.
    """
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        # 혹시 HTML/특수문자 등이 섞여 있거나 XML 선언 문제일 경우 파싱 건너뜀
        return []

    def strip_tag(tag: str) -> str:
        return tag.split('}')[-1] if '}' in tag else tag

    is_pre_2023 = False
    if filing_date is not None:
        filing_dt = pd.to_datetime(filing_date)
        if filing_dt.year < 2023:
            is_pre_2023 = True

    holdings = []
    for elem in root.iter():
        if strip_tag(elem.tag).lower() == "infotable":
            item: Dict[str, Any] = {}
            put_call = ""
            title_of_class = ""

            for child in elem:
                c_tag = strip_tag(child.tag)
                text_val = child.text.strip() if child.text else ""

                if c_tag == "nameOfIssuer":
                    item["name_of_issuer"] = text_val
                elif c_tag == "titleOfClass":
                    title_of_class = text_val
                    item["title_of_class"] = text_val
                elif c_tag == "cusip":
                    item["cusip"] = text_val
                elif c_tag == "value":
                    val_float = float(text_val) if text_val else 0.0
                    item["value_raw"] = val_float
                    # 단위 변환: 2023년 이전은 $1,000 단위, 2023년 이후는 $1 단위
                    item["value_usd"] = val_float * 1000.0 if is_pre_2023 else val_float
                    item["value"] = item["value_usd"]
                elif c_tag == "putCall":
                    put_call = text_val.upper() if text_val else ""
                elif c_tag == "shrsOrPrnAmt":
                    for sub in child:
                        sub_tag = strip_tag(sub.tag)
                        if sub_tag == "sshPrnamt":
                            item["shares"] = float(sub.text.strip()) if sub.text else 0.0
                        elif sub_tag == "sshPrnamtType":
                            item["share_type"] = sub.text.strip() if sub.text else ""
                elif c_tag == "investmentDiscretion":
                    item["investment_discretion"] = text_val

            # 필터링 1: 옵션 행 제외 (include_options=False인 경우)
            if not include_options:
                if put_call in ["CALL", "PUT"] or "CALL" in title_of_class.upper() or "PUT" in title_of_class.upper():
                    continue

            # 필터링 2: 채권(Bond/Note) 행 제외 (include_options=False인 경우)
            is_bond = any(kw in title_of_class.upper() for kw in BOND_KEYWORDS)
            if not include_options:
                if is_bond:
                    continue
            else:
                if is_bond and not put_call:
                    put_call = "BOND"

            if "cusip" in item and "shares" in item:
                item["put_call"] = put_call
                holdings.append(item)

    return holdings


def clean_13f_holdings(holdings: List[Dict[str, Any]]) -> pd.DataFrame:
    """
    동일 CUSIP(및 put_call 구분)을 합산하고 포트폴리오 가중치 계산.
    """
    if not holdings:
        return pd.DataFrame(columns=["cusip", "name_of_issuer", "value", "shares", "weight"])

    df = pd.DataFrame(holdings)
    if "value_usd" not in df.columns:
        df["value_usd"] = df["value"]
    if "put_call" not in df.columns:
        df["put_call"] = ""
    else:
        df["put_call"] = df["put_call"].fillna("")

    group_cols = ["cusip", "put_call"]
    agg_dict = {}
    for col in ["value", "value_usd", "shares", "voting_sole", "voting_shared", "voting_none"]:
        if col in df.columns:
            agg_dict[col] = "sum"
    if "name_of_issuer" in df.columns:
        agg_dict["name_of_issuer"] = "first"
    if "title_of_class" in df.columns:
        agg_dict["title_of_class"] = "first"

    agg_df = df.groupby(group_cols, as_index=False).agg(agg_dict)

    total_value = agg_df["value_usd"].sum()
    if total_value > 0:
        agg_df["weight"] = agg_df["value_usd"] / total_value
    else:
        agg_df["weight"] = 0.0

    return agg_df
