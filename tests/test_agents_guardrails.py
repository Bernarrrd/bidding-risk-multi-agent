"""Offline guardrail tests for core.agents; every LLM call is mocked."""

import copy
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from core.agents import (
    AuditDecision,
    BiddingMultiAgentSystem,
    ExtractedClause,
    _parse_json_safely,
    verify_and_fix_citations,
)
from core.kb_retriever import KBRetriever

ROOT = Path(__file__).resolve().parents[1]
REAL_KB_PATH = ROOT / "kb" / "company_redlines.json"

PAGES = [
    {
        "page": 1,
        "text": "招标公告\n项目名称：智能客服系统\n投标人须具备独立法人资格。",
    },
    {
        "page": 2,
        "text": "付款条款\n合同签订后预付30%，验收后支付65%，质保金5%。\n质保期一年。",
    },
    {
        "page": 3,
        "text": "交付要求\n须在60个自然日内完成私有化部署并上线。",
    },
]


def _valid_extracted_payload() -> dict:
    return {
        "clause_id": "C-01",
        "category": "付款与账期条款",
        "is_mandatory_star": True,
        "summary": "预付款30%，验收后支付65%，质保金5%",
        "original_quote": "合同签订后预付30%，验收后支付65%，质保金5%。",
        "source_page": 2,
    }


def _valid_audit_payload() -> dict:
    return {
        "clause_id": "C-01",
        "risk_level": "安全项",
        "matched_kb_id": "KB-PAY-01",
        "audit_reason": "付款条件符合公司底线。",
        "negotiation_point": "正常响应，无需偏离",
    }


def _completion(raw_content: str, finish_reason: str = "stop") -> MagicMock:
    response = MagicMock()
    choice = MagicMock()
    choice.finish_reason = finish_reason
    choice.message.content = raw_content
    response.choices = [choice]
    return response


def _mock_raw_completion(system: BiddingMultiAgentSystem, raw_content: str) -> None:
    system.client.chat.completions.create.return_value = _completion(raw_content)


def _mock_json_completion(system: BiddingMultiAgentSystem, payload: dict) -> None:
    _mock_raw_completion(system, json.dumps(payload, ensure_ascii=False))


@pytest.fixture
def offline_system() -> BiddingMultiAgentSystem:
    """Build the system with the OpenAI SDK constructor patched out."""
    with patch("core.agents.OpenAI") as mock_openai:
        system = BiddingMultiAgentSystem(
            api_key="offline-test-key",
            base_url="http://offline.invalid",
            model="deepseek-chat",
        )
    mock_openai.assert_called_once()
    assert system.client is mock_openai.return_value
    return system


@pytest.fixture
def retriever() -> KBRetriever:
    return KBRetriever(str(REAL_KB_PATH))


@pytest.fixture
def extracted_clauses() -> list[dict]:
    return [
        {
            "clause_id": "C-01",
            "category": "付款与账期条款",
            "is_mandatory_star": True,
            "summary": "预付款为0%，质保金10%，并要求背靠背付款",
            "original_quote": (
                "合同签订后预付0%，验收后支付90%，质保金10%，"
                "并以收到总行款项为付款前提。"
            ),
            "source_page": 2,
            "citation_verified": True,
            "page_corrected": False,
        },
        {
            "clause_id": "C-02",
            "category": "交付时间与验收死线",
            "is_mandatory_star": True,
            "summary": "45个自然日内完成私有化部署上线",
            "original_quote": "须在45个自然日内完成全行私有化部署上线。",
            "source_page": 3,
            "citation_verified": True,
            "page_corrected": False,
        },
    ]


# ==================== JSON 容错解析 ====================


def test_parse_json_safely_accepts_plain_json_with_surrounding_whitespace():
    raw = '  {"clauses": [{"clause_id": "C-01"}]}  '

    parsed = _parse_json_safely(raw)

    assert parsed == {"clauses": [{"clause_id": "C-01"}]}


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param('```json\n{"clauses": []}\n```', id="json-fence"),
        pytest.param('```\n{"clauses": []}\n```', id="plain-fence"),
        pytest.param(
            '  ```json\n{"clauses": [{"clause_id": "C-01"}]}\n```  ',
            id="fence-with-surrounding-whitespace",
        ),
    ],
)
def test_parse_json_safely_strips_markdown_code_fences(raw):
    parsed = _parse_json_safely(raw)

    assert isinstance(parsed, dict)
    assert "clauses" in parsed


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("这不是 JSON", id="plain-text"),
        pytest.param('{"clauses": [1, 2,}', id="malformed-json"),
        pytest.param('```json\n{"clauses": []\n```', id="malformed-fenced-json"),
        pytest.param("```json\nstill not json\n```", id="fenced-plain-text"),
        pytest.param("", id="empty-output"),
    ],
)
def test_parse_json_safely_rejects_dirty_output_with_context(raw):
    with pytest.raises(RuntimeError, match="模型未返回合法 JSON") as exc_info:
        _parse_json_safely(raw)

    assert "原始片段" in str(exc_info.value)


# ==================== Pydantic 结构化输出校验 ====================


def test_extracted_clause_accepts_valid_payload():
    clause = ExtractedClause(**_valid_extracted_payload())

    assert clause.model_dump() == _valid_extracted_payload()
    assert clause.source_page == 2
    assert clause.is_mandatory_star is True


@pytest.mark.parametrize(
    "missing_field",
    ["clause_id", "category", "summary", "original_quote", "source_page"],
)
def test_extracted_clause_rejects_missing_required_field(missing_field):
    payload = _valid_extracted_payload()
    payload.pop(missing_field)

    with pytest.raises(ValidationError):
        ExtractedClause(**payload)


@pytest.mark.parametrize(
    "override",
    [
        pytest.param({"category": "未知风险类别"}, id="invalid-category-enum"),
        pytest.param({"source_page": 0}, id="non-positive-source-page"),
    ],
)
def test_extracted_clause_rejects_invalid_enum_and_page_bounds(override):
    payload = _valid_extracted_payload()
    payload.update(override)

    with pytest.raises(ValidationError):
        ExtractedClause(**payload)


def test_audit_decision_accepts_valid_payload_and_defaults_kb_id():
    decision = AuditDecision(**_valid_audit_payload())
    assert decision.model_dump() == _valid_audit_payload()

    payload_without_kb = _valid_audit_payload()
    payload_without_kb.pop("matched_kb_id")
    decision_with_default = AuditDecision(**payload_without_kb)
    assert decision_with_default.matched_kb_id == "GENERAL-CHECK"


@pytest.mark.parametrize(
    "missing_field",
    ["clause_id", "risk_level", "audit_reason", "negotiation_point"],
)
def test_audit_decision_rejects_missing_required_field(missing_field):
    payload = _valid_audit_payload()
    payload.pop(missing_field)

    with pytest.raises(ValidationError):
        AuditDecision(**payload)


def test_audit_decision_rejects_invalid_risk_level_enum():
    payload = _valid_audit_payload()
    payload["risk_level"] = "低危风险项"

    with pytest.raises(ValidationError):
        AuditDecision(**payload)


# ==================== 物理页码反查与自动纠偏 ====================


def test_verify_citations_accepts_correct_page_and_quote():
    clause = {
        "clause_id": "C-01",
        "original_quote": "合同签订后预付30%，验收后支付65%，质保金5%。",
        "source_page": 2,
    }

    result = verify_and_fix_citations([clause], PAGES)

    assert len(result) == 1
    assert result[0]["citation_verified"] is True
    assert result[0]["page_corrected"] is False
    assert result[0]["source_page"] == 2


def test_verify_citations_corrects_quote_misattributed_to_wrong_page():
    clause = {
        "clause_id": "C-02",
        "original_quote": "须在60个自然日内完成私有化部署并上线。",
        "source_page": 1,
    }

    result = verify_and_fix_citations([clause], PAGES)

    assert result[0]["citation_verified"] is True
    assert result[0]["page_corrected"] is True
    assert result[0]["source_page"] == 3


def test_verify_citations_flags_fabricated_quote_as_unverified():
    clause = {
        "clause_id": "C-03",
        "original_quote": "投标人必须无偿提供十台量子超算设备并终身驻场运维",
        "source_page": 1,
    }

    result = verify_and_fix_citations([clause], PAGES)

    assert result[0]["citation_verified"] is False
    assert result[0]["page_corrected"] is False
    assert result[0]["source_page"] == 1


def test_verify_citations_ignores_whitespace_and_newline_differences():
    clause = {
        "clause_id": "C-04",
        "original_quote": "合同签订后预付30%，验收后支付65%，质保金5%。",
        "source_page": 2,
    }
    pages_with_line_break = copy.deepcopy(PAGES)
    pages_with_line_break[1]["text"] = pages_with_line_break[1]["text"].replace(
        "合同签订后预付30%", "合同签订后\n预付30%"
    )

    result = verify_and_fix_citations([clause], pages_with_line_break)

    assert result[0]["citation_verified"] is True
    assert result[0]["page_corrected"] is False
    assert result[0]["source_page"] == 2


# ==================== run_extractor 集成（Mock LLM） ====================


def test_run_extractor_skips_invalid_clauses_and_fixes_page_with_mocked_llm(
    offline_system, extracted_clauses
):
    payload = {
        "clauses": [
            {
                "clause_id": "C-01",
                "category": "付款与账期条款",
                "is_mandatory_star": True,
                "summary": "预付款30%，验收后支付65%，质保金5%",
                "original_quote": "合同签订后预付30%，验收后支付65%，质保金5%。",
                "source_page": 1,  # 模型标错页，代码应纠偏到第 2 页
            },
            {
                "clause_id": "C-02",
                "category": "不在Schema枚举中的类别",
                "is_mandatory_star": True,
                "summary": "非法类别应被拦截",
                "original_quote": "这是非法类别。",
                "source_page": 1,
            },
            {
                "clause_id": "C-03",
                "category": "违约与赔偿责任",
                "is_mandatory_star": False,
                "summary": "缺少原文应被拦截",
                "source_page": 1,
            },
        ]
    }
    raw = "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    _mock_raw_completion(offline_system, raw)

    result = offline_system.run_extractor("formatted text", PAGES)

    assert [clause["clause_id"] for clause in result] == ["C-01"]
    assert result[0]["source_page"] == 2
    assert result[0]["citation_verified"] is True
    assert result[0]["page_corrected"] is True
    offline_system.client.chat.completions.create.assert_called_once()


# ==================== run_auditor（Mock LLM / 元数据不可变 / 兜底） ====================


def test_run_auditor_freezes_original_metadata_against_llm_tampering(
    offline_system, retriever, extracted_clauses
):
    decisions = {
        "audit_decisions": [
            {
                "clause_id": "C-01",
                "risk_level": "中危风险项",
                "matched_kb_id": "KB-PAY-01",
                "audit_reason": "0%预付款且质保金超限，并含背靠背付款前提。",
                "negotiation_point": "要求预付比例不低于20%并删除背靠背条款。",
                # 以下均为 Agent 2 越权篡改字段，不得覆盖 Python 侧原始元数据。
                "original_quote": "被模型篡改的原文",
                "source_page": 99,
                "summary": "被模型篡改的摘要",
                "category": "交付时间与验收死线",
                "is_mandatory_star": False,
                "citation_verified": False,
                "retrieved_kb_rules": [],
            },
            {
                "clause_id": "C-02",
                "risk_level": "中危风险项",
                "matched_kb_id": "KB-DEL-01",
                "audit_reason": "45个自然日短于我方至少60个自然日的交付底线。",
                "negotiation_point": "申请将交付周期延长至60个自然日。",
                "original_quote": "同样被篡改的原文",
                "source_page": 1,
            },
        ]
    }
    _mock_json_completion(offline_system, decisions)
    original_clauses = copy.deepcopy(extracted_clauses)

    results = offline_system.run_auditor(extracted_clauses, retriever)

    by_id = {item["clause_id"]: item for item in results}
    assert set(by_id) == {"C-01", "C-02"}
    for original in original_clauses:
        audited = by_id[original["clause_id"]]
        for field in (
            "category",
            "is_mandatory_star",
            "summary",
            "original_quote",
            "source_page",
            "citation_verified",
            "page_corrected",
        ):
            assert audited[field] == original[field], f"原始字段被篡改：{field}"

    c01 = by_id["C-01"]
    assert c01["risk_level"] == "中危风险项"
    assert c01["matched_kb_id"] == "KB-PAY-01"
    assert c01["audit_reason"] == "0%预付款且质保金超限，并含背靠背付款前提。"
    assert "20%" in c01["negotiation_point"]

    offline_system.client.chat.completions.create.assert_called_once()
    call_kwargs = offline_system.client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "deepseek-chat"
    assert call_kwargs["response_format"] == {"type": "json_object"}
    user_prompt = call_kwargs["messages"][1]["content"]
    assert "C-01" in user_prompt and "C-02" in user_prompt
    assert "KB-PAY-01" in user_prompt
    assert "retrieved_kb_rules" in user_prompt


def test_run_auditor_falls_back_when_llm_omits_a_clause(
    offline_system, retriever, extracted_clauses
):
    decisions = {
        "audit_decisions": [
            {
                "clause_id": "C-01",
                "risk_level": "中危风险项",
                "matched_kb_id": "KB-PAY-01",
                "audit_reason": "含背靠背付款前提。",
                "negotiation_point": "删除背靠背条款。",
            }
            # 故意漏掉 C-02
        ]
    }
    _mock_json_completion(offline_system, decisions)

    results = offline_system.run_auditor(extracted_clauses, retriever)

    assert [item["clause_id"] for item in results] == ["C-01", "C-02"]
    fallback = results[1]
    assert fallback["risk_level"] == "中危风险项"
    assert fallback["matched_kb_id"] == "FALLBACK-CHECK"
    assert "模型未返回" in fallback["audit_reason"]
    assert "人工" in fallback["audit_reason"]
    assert "人工" in fallback["negotiation_point"]
    assert fallback["original_quote"] == extracted_clauses[1]["original_quote"]
    assert fallback["source_page"] == extracted_clauses[1]["source_page"]
    assert fallback["summary"] == extracted_clauses[1]["summary"]
    assert fallback["category"] == extracted_clauses[1]["category"]
    assert fallback["is_mandatory_star"] is True
    assert fallback["citation_verified"] is True
    offline_system.client.chat.completions.create.assert_called_once()


def test_run_auditor_discards_invalid_unknown_and_duplicate_decisions(
    offline_system, retriever, extracted_clauses
):
    decisions = {
        "audit_decisions": [
            {
                "clause_id": "C-01",
                "risk_level": "高危废标项",
                "matched_kb_id": "KB-QUAL-01",
                "audit_reason": "第一条有效裁决。",
                "negotiation_point": "第一条有效策略。",
            },
            {
                "clause_id": "C-01",
                "risk_level": "安全项",
                "matched_kb_id": "GENERAL-CHECK",
                "audit_reason": "重复裁决应被丢弃。",
                "negotiation_point": "无需处理。",
            },
            {
                "clause_id": "C-02",
                "risk_level": "不在枚举中的风险等级",
                "matched_kb_id": "KB-DEL-01",
                "audit_reason": "非法枚举应引发 ValidationError。",
                "negotiation_point": "无效策略。",
            },
            {
                "clause_id": "C-999",
                "risk_level": "中危风险项",
                "matched_kb_id": "GENERAL-CHECK",
                "audit_reason": "未知条款应被丢弃。",
                "negotiation_point": "无效策略。",
            },
        ]
    }
    _mock_json_completion(offline_system, decisions)

    results = offline_system.run_auditor(extracted_clauses, retriever)

    assert [item["clause_id"] for item in results] == ["C-01", "C-02"]
    c01 = results[0]
    assert c01["risk_level"] == "高危废标项"
    assert c01["audit_reason"] == "第一条有效裁决。"
    assert c01["matched_kb_id"] == "KB-QUAL-01"

    c02 = results[1]
    assert c02["risk_level"] == "中危风险项"
    assert c02["matched_kb_id"] == "FALLBACK-CHECK"
    assert "模型未返回" in c02["audit_reason"]
    assert c02["original_quote"] == extracted_clauses[1]["original_quote"]
    assert c02["source_page"] == extracted_clauses[1]["source_page"]
    offline_system.client.chat.completions.create.assert_called_once()
