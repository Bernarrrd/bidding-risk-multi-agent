import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Tuple
from dotenv import load_dotenv
from openai import OpenAI

# 确保无论从哪个目录运行脚本，都能正确导入项目根目录的 core 包
ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from core.agents import BiddingMultiAgentSystem, _parse_json_safely
from core.kb_retriever import KBRetriever

load_dotenv(ROOT_DIR / ".env")


def run_single_turn_baseline(
    client: OpenAI, model: str, pages_data: List[Dict], all_kb_rules: List[Dict]
) -> Tuple[List[Dict], float]:
    """
    对照组：普通单轮大模型审查（模拟直接复制 PDF 文本 + 企业规则一次性丢给 LLM）
    特点：无 Agent 拆分、无显式顶部页码强锚点、无类别检索路由、无 Python 代码级页码反查。
    """
    start = time.time()
    # 模拟常规 PDF 复制出来的纯文本（仅底部带页脚，无显式段落锚点）
    raw_doc_text = "\n\n".join(
        [f"{p['text']}\n(第{p['page']}页)" for p in pages_data]
    )
    kb_summary = "\n".join(
        [
            f"- {r['topic']}：{r['company_status']} 规则：{r['redline_rule']}"
            for r in all_kb_rules
        ]
    )

    system_prompt = """你是企业招投标审查助手。请阅读招标文件文本，结合我方企业情况，找出关键条款并评估风险。
仅返回 JSON 对象，格式如下：
{
  "findings": [
    {
      "summary": "条款摘要",
      "risk_level": "高危废标项 或 中危风险项 或 安全项",
      "source_page": 1,
      "reason": "简要理由"
    }
  ]
}"""

    user_prompt = f"""【我方企业情况与红线】：
{kb_summary}

【招标文件全文】：
{raw_doc_text}

请输出 JSON 审查结果："""

    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            response_format={"type": "json_object"},
            temperature=0.3,
            max_tokens=4096,
        )
        parsed = _parse_json_safely(resp.choices[0].message.content or "{}")
        findings = parsed.get("findings", [])
    except Exception as e:
        print(f"  [Baseline 异常] {e}")
        findings = []

    elapsed = round(time.time() - start, 2)
    return findings, elapsed


def run_multi_agent_pipeline(
    mas: BiddingMultiAgentSystem, retriever: KBRetriever, pages_data: List[Dict]
) -> Tuple[List[Dict], float]:
    """
    实验组：我们的 Multi-Agent 流水线（页码锚点 + Agent 1 抽取 + Python 物理页码纠偏 + Agent 2 RAG 比对）
    """
    start = time.time()
    formatted_text = "\n\n".join(
        [f"=== [第 {p['page']} 页] ===\n{p['text']}" for p in pages_data]
    )
    try:
        extracted = mas.run_extractor(formatted_text, pages_data)
        audited = mas.run_auditor(extracted, retriever)
    except Exception as e:
        print(f"  [Multi-Agent 异常] {e}")
        audited = []

    elapsed = round(time.time() - start, 2)
    return audited, elapsed


def evaluate_single_case(case: Dict, predictions: List[Dict]) -> Dict:
    """
    将模型输出列表与 Ground Truth 对齐打分：
    1. 通过关键词命中定位目标条款；
    2. 判定红线是否成功召回、风险等级是否精确一致、页码是否准确无幻觉。
    """
    exp_risk = case["expected_risk_level"]
    exp_page = case["expected_page"]
    keywords = [kw.lower() for kw in case["must_hit_keywords"]]

    # 在模型返回的多条结果中，寻找与目标陷阱关键词匹配度最高的一条
    best_item = None
    best_score = 0
    for item in predictions:
        blob = " ".join(
            [
                str(item.get("summary", "")),
                str(item.get("original_quote", "")),
                str(item.get("audit_reason", "")),
                str(item.get("reason", "")),
            ]
        ).lower()
        score = sum(1 for kw in keywords if kw in blob)
        if score > best_score:
            best_score = score
            best_item = item

    # 计算指标
    is_risk_case = exp_risk in ("高危废标项", "中危风险项")
    is_high_case = exp_risk == "高危废标项"

    if best_item is None:
        # 模型完全没提取到该目标条款
        if not is_risk_case:
            # 反误报安全项：检查模型有没有把其他页乱报成高危/中危
            has_false_alarm = any(
                x.get("risk_level") in ("高危废标项", "中危风险项") for x in predictions
            )
            return {
                "matched": False,
                "pred_risk": "未提取(视为安全)" if not has_false_alarm else "误报风险",
                "pred_page": None,
                "redline_recalled": None,
                "high_risk_recalled": None,
                "exact_level_correct": not has_false_alarm,
                "page_error": False,  # 未触发引用不计页码幻觉
            }
        else:
            return {
                "matched": False,
                "pred_risk": "漏检",
                "pred_page": None,
                "redline_recalled": False,
                "high_risk_recalled": False if is_high_case else None,
                "exact_level_correct": False,
                "page_error": True,  # 漏检目标红线无法定位页码
            }

    pred_risk = str(best_item.get("risk_level", "未知")).strip()
    try:
        pred_page = int(best_item.get("source_page"))
    except (TypeError, ValueError):
        pred_page = -1

    redline_recalled = (
        pred_risk in ("高危废标项", "中危风险项") if is_risk_case else None
    )
    high_risk_recalled = (pred_risk == "高危废标项") if is_high_case else None
    exact_level_correct = pred_risk == exp_risk
    page_error = pred_page != exp_page

    return {
        "matched": True,
        "pred_risk": pred_risk,
        "pred_page": pred_page,
        "redline_recalled": redline_recalled,
        "high_risk_recalled": high_risk_recalled,
        "exact_level_correct": exact_level_correct,
        "page_error": page_error,
    }


def summarize_metrics(records: List[Dict], key: str) -> Dict:
    n = len(records)
    risk_recs = [r[key] for r in records if r[key]["redline_recalled"] is not None]
    high_recs = [r[key] for r in records if r[key]["high_risk_recalled"] is not None]
    matched_recs = [r[key] for r in records if r[key]["matched"]]

    high_recall = (
        sum(1 for x in high_recs if x["high_risk_recalled"]) / len(high_recs) * 100
        if high_recs
        else 0.0
    )
    all_redline_recall = (
        sum(1 for x in risk_recs if x["redline_recalled"]) / len(risk_recs) * 100
        if risk_recs
        else 0.0
    )
    exact_acc = (
        sum(1 for r in records if r[key]["exact_level_correct"]) / n * 100 if n else 0.0
    )
    # 页码错误率：在全部样本中出现漏检或标错页码的比例
    page_err_rate = (
        sum(1 for r in records if r[key]["page_error"]) / n * 100 if n else 0.0
    )
    # 已匹配条款中的纯页码幻觉率
    matched_page_err = (
        sum(1 for x in matched_recs if x["page_error"]) / len(matched_recs) * 100
        if matched_recs
        else 0.0
    )
    avg_latency = (
        sum(r[f"{key}_latency"] for r in records) / n if n else 0.0
    )

    return {
        "high_risk_recall": round(high_recall, 1),
        "all_redline_recall": round(all_redline_recall, 1),
        "exact_level_acc": round(exact_acc, 1),
        "page_error_rate": round(page_err_rate, 1),
        "matched_page_hallucination": round(matched_page_err, 1),
        "avg_latency": round(avg_latency, 2),
    }


def main():
    parser = argparse.ArgumentParser(description="招投标风控 Baseline vs Multi-Agent 自动化评测")
    parser.add_argument("--limit", type=int, default=20, help="评测用例数量（默认全量 20 条，冒烟测试可填 5）")
    parser.add_argument("--model", type=str, default="deepseek-chat", help="评测使用的 DeepSeek 模型")
    args = parser.parse_args()

    api_key = os.getenv("DEEPSEEK_API_KEY")
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    if not api_key:
        raise RuntimeError("未检测到 DEEPSEEK_API_KEY，请检查项目根目录的 .env 文件！")

    dataset_path = ROOT_DIR / "eval" / "eval_dataset.json"
    with open(dataset_path, "r", encoding="utf-8") as f:
        dataset = json.load(f)[: args.limit]

    retriever = KBRetriever(str(ROOT_DIR / "kb" / "company_redlines.json"))
    mas = BiddingMultiAgentSystem(api_key=api_key, base_url=base_url, model=args.model)
    raw_client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0)

    records = []
    print(f"🚀 开始执行自动化对比评测（共 {len(dataset)} 条边界用例，模型：{args.model}）...\n")

    for idx, case in enumerate(dataset, 1):
        cid = case["case_id"]
        print(f"[{idx}/{len(dataset)}] 测试 {cid} ({case['trap_type']}) | GT: {case['expected_risk_level']} @ 第{case['expected_page']}页")

        # 1. 跑单轮基线
        b_preds, b_time = run_single_turn_baseline(
            raw_client, args.model, case["pages"], retriever.rules
        )
        b_eval = evaluate_single_case(case, b_preds)

        # 2. 跑 Multi-Agent 流水线
        m_preds, m_time = run_multi_agent_pipeline(mas, retriever, case["pages"])
        m_eval = evaluate_single_case(case, m_preds)

        print(
            f"   ├─ Baseline   : 判定={b_eval['pred_risk']} | 页码={b_eval['pred_page']} | 页码错误={b_eval['page_error']} | 耗时={b_time}s"
        )
        print(
            f"   └─ Multi-Agent: 判定={m_eval['pred_risk']} | 页码={m_eval['pred_page']} | 页码错误={m_eval['page_error']} | 耗时={m_time}s"
        )

        records.append(
            {
                "case_id": cid,
                "trap_type": case["trap_type"],
                "expected_risk_level": case["expected_risk_level"],
                "expected_page": case["expected_page"],
                "baseline": b_eval,
                "baseline_latency": b_time,
                "multi_agent": m_eval,
                "multi_agent_latency": m_time,
            }
        )

    b_sum = summarize_metrics(records, "baseline")
    m_sum = summarize_metrics(records, "multi_agent")

    # 生成 Markdown 评测报告
    md_lines = [
        f"# 招投标风控系统 Eval 自动化对比评测报告",
        f"- **评测样本**：`eval_dataset.json`（实测 {len(dataset)} 条边界 Case）",
        f"- **评测模型**：`{args.model}`\n",
        "## 一、 核心指标对比汇总\n",
        "| 评测维度 | 普通单轮问答 (Baseline) | Multi-Agent 结构化风控 (Ours) | 工程结论 |",
        "|:---|:---:|:---:|:---|",
        f"| **高危废标项召回率** | {b_sum['high_risk_recall']}% | **{m_sum['high_risk_recall']}%** | 决定是否发生致命废标事故 |",
        f"| **全量风险红线召回率 (高+中危)** | {b_sum['all_redline_recall']}% | **{m_sum['all_redline_recall']}%** | 衡量霸王条款防漏检能力 |",
        f"| **全量风险定级准确率 (含防误报)** | {b_sum['exact_level_acc']}% | **{m_sum['exact_level_acc']}%** | 综合衡量精准度与防乱报警能力 |",
        f"| **综合页码错误率 (漏检+错页)** | {b_sum['page_error_rate']}% | **{m_sum['page_error_rate']}%** | 越低越好，直接影响法务审计信任度 |",
        f"| **已检出条款页码幻觉率** | {b_sum['matched_page_hallucination']}% | **{m_sum['matched_page_hallucination']}%** | 体现 Python 确定性原文反查纠偏价值 |",
        f"| **单份测试文档平均耗时** | {b_sum['avg_latency']} 秒 | {m_sum['avg_latency']} 秒 | 串行双 Agent 的合理延迟权衡 |\n",
        "## 二、 逐题评测明细（Bad Case 追踪）\n",
        "| 用例ID | 边界陷阱类型 | 标准答案 | Baseline 判定 / 页码 | Multi-Agent 判定 / 页码 |",
        "|:---:|:---|:---|:---|:---|",
    ]

    for r in records:
        gt = f"{r['expected_risk_level']} (P{r['expected_page']})"
        b_str = f"{r['baseline']['pred_risk']} (P{r['baseline']['pred_page']})"
        m_str = f"{r['multi_agent']['pred_risk']} (P{r['multi_agent']['pred_page']})"
        md_lines.append(f"| {r['case_id']} | {r['trap_type']} | {gt} | {b_str} | {m_str} |")

    report_md = "\n".join(md_lines)
    report_path = ROOT_DIR / "eval" / "eval_report.md"
    results_path = ROOT_DIR / "eval" / "eval_results.json"

    report_path.write_text(report_md, encoding="utf-8")
    results_path.write_text(
        json.dumps({"summary": {"baseline": b_sum, "multi_agent": m_sum}, "details": records}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("\n" + "=" * 60)
    print(report_md.split("## 二、")[0])
    print("=" * 60)
    print(f"✅ 评测完成！报告已保存至：{report_path}")


if __name__ == "__main__":
    main()