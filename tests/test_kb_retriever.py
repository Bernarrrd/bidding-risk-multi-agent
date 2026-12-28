"""Offline tests for the real company redline knowledge base retriever."""

import json
from pathlib import Path

import pytest

from core.kb_retriever import KBRetriever

ROOT = Path(__file__).resolve().parents[1]
REAL_KB_PATH = ROOT / "kb" / "company_redlines.json"


@pytest.fixture(scope="module")
def retriever() -> KBRetriever:
    return KBRetriever(str(REAL_KB_PATH))


@pytest.fixture(scope="module")
def kb_rules() -> list[dict]:
    return json.loads(REAL_KB_PATH.read_text(encoding="utf-8"))


def test_retriever_loads_the_real_kb_file(retriever, kb_rules):
    assert REAL_KB_PATH.is_file()
    assert len(kb_rules) == 8
    assert [rule["kb_id"] for rule in retriever.rules] == [
        rule["kb_id"] for rule in kb_rules
    ]
    assert {rule["kb_id"] for rule in retriever.rules} == {
        "KB-QUAL-01",
        "KB-QUAL-02",
        "KB-QUAL-03",
        "KB-PAY-01",
        "KB-PAY-02",
        "KB-LAW-01",
        "KB-LAW-02",
        "KB-DEL-01",
    }


@pytest.mark.parametrize(
    ("clause", "expected_top_id"),
    [
        pytest.param(
            {
                "category": "硬性资质门槛",
                "summary": "要求具备CMMI 5级认证",
                "original_quote": "投标人须具备CMMI 5级认证。",
            },
            "KB-QUAL-01",
            id="cmmi-level-5",
        ),
        pytest.param(
            {
                "category": "硬性资质门槛",
                "summary": "要求涉密信息系统集成资质甲级且不接受联合体",
                "original_quote": "须具备涉密信息系统集成资质（甲级），不接受联合体投标。",
            },
            "KB-QUAL-02",
            id="classified-integration-grade-a",
        ),
        pytest.param(
            {
                "category": "付款与账期条款",
                "summary": "项目预付款为0%，质保金10%，且背靠背付款",
                "original_quote": "合同签订后不支付预付款，质保金10%，以收到总行款项为付款前提。",
            },
            "KB-PAY-01",
            id="payment-back-to-back",
        ),
        pytest.param(
            {
                "category": "违约与赔偿责任",
                "summary": "逾期违约金每日1%，无上限，并赔偿间接损失",
                "original_quote": "逾期每日按合同总额1%支付违约金且无上限，并赔偿间接损失。",
            },
            "KB-LAW-01",
            id="liquidated-damages",
        ),
        pytest.param(
            {
                "category": "违约与赔偿责任",
                "summary": "通用底层算法框架知识产权归甲方独家所有",
                "original_quote": "我方通用底层算法框架的知识产权归甲方独家所有。",
            },
            "KB-LAW-02",
            id="ip-general-platform",
        ),
        pytest.param(
            {
                "category": "交付时间与验收死线",
                "summary": "要求45个自然日内完成私有化部署上线，逾期没收履约保证金",
                "original_quote": "须在45个自然日内完成全行私有化部署上线，逾期没收履约保证金。",
            },
            "KB-DEL-01",
            id="delivery-deadline",
        ),
    ],
)
def test_category_routing_and_keyword_accuracy(retriever, clause, expected_top_id):
    results = retriever.retrieve_for_clause(clause, top_k=5)

    assert results, f"应有同类规则保底召回，实际为空：{clause}"
    assert results[0]["kb_id"] == expected_top_id
    assert results[0]["category"] == clause["category"]
    assert len(results) <= 5
    assert {
        "kb_id",
        "category",
        "topic",
        "company_status",
        "redline_rule",
        "keywords",
    } <= results[0].keys()


def test_same_category_base_score_outranks_cross_category_keyword_only_hit(
    retriever,
):
    # “验收”会命中交付类关键词（跨类别 +3），但付款类同类别规则应优先召回（+10）。
    clause = {
        "category": "付款与账期条款",
        "summary": "甲方在验收后安排款项",
        "original_quote": "",
    }

    results = retriever.retrieve_for_clause(clause, top_k=2)

    assert {rule["kb_id"] for rule in results} == {"KB-PAY-01", "KB-PAY-02"}
    assert all(rule["category"] == "付款与账期条款" for rule in results)


@pytest.mark.parametrize(
    ("clause", "expected_id"),
    [
        pytest.param(
            {
                "category": "尚未登记的新类别",
                "summary": "须取得CMMI 5级认证",
                "original_quote": "",
            },
            "KB-QUAL-01",
            id="cmmi-keyword",
        ),
        pytest.param(
            {
                "category": "尚未登记的新类别",
                "summary": "知识产权归甲方独家所有",
                "original_quote": "",
            },
            "KB-LAW-02",
            id="ip-keyword",
        ),
        pytest.param(
            {
                "category": "尚未登记的新类别",
                "summary": "包含背靠背付款前提",
                "original_quote": "",
            },
            "KB-PAY-01",
            id="back-to-back-keyword",
        ),
    ],
)
def test_keywords_enable_cross_category_retrieval(retriever, clause, expected_id):
    results = retriever.retrieve_for_clause(clause, top_k=5)

    assert results
    assert results[0]["kb_id"] == expected_id
    assert all(rule["category"] != clause["category"] for rule in results)


def test_keyword_matching_is_case_insensitive(retriever):
    clause = {
        "category": "尚未登记的新类别",
        "summary": "投标人须取得 cmmi 5 级认证",
        "original_quote": "",
    }

    results = retriever.retrieve_for_clause(clause)

    assert results
    assert results[0]["kb_id"] == "KB-QUAL-01"


@pytest.mark.parametrize(
    "clause",
    [
        pytest.param(
            {
                "category": "完全未知类别",
                "summary": "今天天气晴朗",
                "original_quote": "与招投标无关的闲聊内容",
            },
            id="unrelated-content",
        ),
        pytest.param({}, id="empty-clause"),
        pytest.param(
            {"category": "", "summary": "", "original_quote": ""},
            id="empty-fields",
        ),
    ],
)
def test_no_matching_rule_returns_empty_list(retriever, clause):
    assert retriever.retrieve_for_clause(clause, top_k=5) == []


def test_top_k_limits_scores_without_padding_results(retriever):
    clause = {
        "category": "硬性资质门槛",
        "summary": "CMMI 5级认证、涉密甲级、银行案例、PMP、昇腾国产化",
        "original_quote": "",
    }

    assert len(retriever.retrieve_for_clause(clause, top_k=1)) == 1
    assert len(retriever.retrieve_for_clause(clause, top_k=2)) == 2
    assert retriever.retrieve_for_clause(clause, top_k=0) == []

    all_hits = retriever.retrieve_for_clause(clause, top_k=10)
    # 仅 3 条硬性资质规则同类命中；top_k 再大也不得填充无关规则。
    assert len(all_hits) == 3
    assert all(rule["category"] == "硬性资质门槛" for rule in all_hits)


def test_missing_kb_file_degrades_to_empty_rule_base(tmp_path):
    retriever = KBRetriever(str(tmp_path / "does_not_exist.json"))

    assert retriever.rules == []
    assert (
        retriever.retrieve_for_clause(
            {"category": "硬性资质门槛", "summary": "CMMI", "original_quote": ""}
        )
        == []
    )
