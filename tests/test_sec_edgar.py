import pytest
import pandas as pd
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings

SAMPLE_13F_XML = """<?xml version="1.0" encoding="UTF-8"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
    <infoTable>
        <nameOfIssuer>APPLE INC</nameOfIssuer>
        <titleOfClass>COM</titleOfClass>
        <cusip>037833100</cusip>
        <value>150000000</value>
        <shrsOrPrnAmt>
            <sshPrnamt>800000</sshPrnamt>
            <sshPrnamtType>SH</sshPrnamtType>
        </shrsOrPrnAmt>
        <investmentDiscretion>SOLE</investmentDiscretion>
        <votingAuthority>
            <Sole>800000</Sole>
            <Shared>0</Shared>
            <None>0</None>
        </votingAuthority>
    </infoTable>
    <infoTable>
        <nameOfIssuer>MICROSOFT CORP</nameOfIssuer>
        <titleOfClass>COM</titleOfClass>
        <cusip>594918104</cusip>
        <value>95000000</value>
        <shrsOrPrnAmt>
            <sshPrnamt>250000</sshPrnamt>
            <sshPrnamtType>SH</sshPrnamtType>
        </shrsOrPrnAmt>
        <investmentDiscretion>SOLE</investmentDiscretion>
        <votingAuthority>
            <Sole>250000</Sole>
            <Shared>0</Shared>
            <None>0</None>
        </votingAuthority>
    </infoTable>
</informationTable>
"""

def test_parse_13f_xml_table():
    holdings = parse_13f_xml_table(SAMPLE_13F_XML)
    assert len(holdings) == 2
    
    aapl = holdings[0]
    assert aapl["name_of_issuer"] == "APPLE INC"
    assert aapl["cusip"] == "037833100"
    assert aapl["value"] == 150000000
    assert aapl["shares"] == 800000

def test_clean_13f_holdings_calculates_portfolio_weight():
    raw_holdings = [
        {"name_of_issuer": "APPLE INC", "cusip": "037833100", "value": 150000000, "shares": 800000},
        {"name_of_issuer": "MICROSOFT CORP", "cusip": "594918104", "value": 50000000, "shares": 150000},
    ]
    df = clean_13f_holdings(raw_holdings)
    assert len(df) == 2
    # 총액 200,000,000 -> 애플 75%, 마이크로소프트 25%
    assert df.loc[df["cusip"] == "037833100", "weight"].iloc[0] == pytest.approx(0.75, rel=1e-3)
    assert df.loc[df["cusip"] == "594918104", "weight"].iloc[0] == pytest.approx(0.25, rel=1e-3)
