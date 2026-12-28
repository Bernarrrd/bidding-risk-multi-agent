#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""企业现场交付用批量审标脚本（仅调用 V1 核心的条款提取与红线审核阶段）。

设计约束：
1. 不修改 V1 的 app.py、core/、kb/company_redlines.json 与 tests/；
2. 正常模式只调用 BiddingMultiAgentSystem.run_extractor() 与 run_auditor()，
   跳过耗时较长的 run_responder_stream()；
3. --dry_run 模式只做真实 PDF 解析、页码锚点结构校验与红线库加载校验，
   不调用真实 LLM API，无需 DEEPSEEK_API_KEY；
4. 单份 PDF 解析失败、无文本层或单次 API 异常只影响该行，批处理继续；
5. CSV 固定使用 utf-8-sig 编码，便于 Windows Excel 直接双击打开。
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

# 无论从哪个工作目录执行，都让脚本能定位项目根目录、core 包与 kb/。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    # core/pdf_parser.py 固定使用 import fitz；新版 PyMuPDF 会对此发出 FutureWarning。
    # 脚本层仅抑制该条第三方弃用提示，不改动 core 代码。
    warnings.filterwarnings(
        "ignore",
        category=FutureWarning,
        message=r"The `fitz` API is deprecated.*",
    )
    import fitz  # PyMuPDF
    from dotenv import load_dotenv

    from core.agents import BiddingMultiAgentSystem
    from core.kb_retriever import KBRetriever
    from core.pdf_parser import parse_pdf_with_pages
except ImportError as exc:
    print(
        f"启动失败：缺少 Python 依赖（{exc}）。\n"
        "请先激活 bidding-agent 环境，并在项目根目录执行："
        "python -m pip install -r requirements.txt",
        file=sys.stderr,
    )
    raise SystemExit(2)


KB_PATH = PROJECT_ROOT / "kb" / "company_redlines.json"
DEFAULT_BASE_URL = "https://api.deepseek.com"

# 与 core/agents.py 中 ExtractedClause.category 的 Literal 枚举保持一致。
CLAUSE_CATEGORIES = (
    "硬性资质门槛",
    "付款与账期条款",
    "违约与赔偿责任",
    "交付时间与验收死线",
)

RISK_HIGH = "高危废标项"
RISK_MEDIUM = "中危风险项"
RISK_SAFE = "安全项"

STATUS_SUCCESS = "成功"
STATUS_FAILED = "失败"
STATUS_DRY_OK = "DRY_RUN通过"
STATUS_DRY_FAILED = "DRY_RUN失败"

DECISION_HIGH = "高危建议放弃/需澄清"
DECISION_MEDIUM = "中危需商务谈判"
DECISION_SAFE = "可正常投标"
DECISION_REVIEW = "需人工复核"
DECISION_DRY_RUN = "未评估（dry-run）"

MODE_REAL = "real"
MODE_DRY_RUN = "dry_run"

CSV_FIELDS = [
    "文件名",
    "总页数",
    "有效文本页数",
    "提取条款总数",
    "高危废标数",
    "中危风险数",
    "安全项数",
    "页码核验率",
    "核心高危红线摘要",
    "中危风险摘要",
    "建议投标决策",
    "处理耗时(秒)",
    "执行状态",
    "异常说明",
    "运行模式",
    "红线库规则数",
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/batch_audit.py",
        description=(
            "批量审标初筛工具：递归扫描指定目录下的 PDF，复用 V1 的 PDF 页码解析、"
            "Agent 1 条款提取与 Agent 2 红线审核，跳过文书生成，并导出 utf-8-sig 编码的 CSV 汇总。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "运行示例（建议在项目根目录执行）：\n"
            "  离线冒烟（不需要 API Key，不调用 LLM）：\n"
            "    python scripts/batch_audit.py --input_dir . --output scripts/dry_run_check.csv --dry_run\n"
            "  真实批量审核：\n"
            "    python scripts/batch_audit.py --input_dir ./tenders --output ./reports/batch_risk_summary.csv\n"
            "    python scripts/batch_audit.py --input_dir ./tenders --output ./reports/batch_risk_summary.csv --model deepseek-reasoner\n\n"
            "说明：\n"
            "  - 默认递归扫描 --input_dir 下所有扩展名为 .pdf 的文件（不区分大小写），按相对路径排序后逐个处理。\n"
            "  - 单份 PDF 的解析、扫描件或无文本层、单次 API 异常只写入该行，不会中断其余文件。\n"
            "  - 建议投标决策取值：高危建议放弃/需澄清、中危需商务谈判、可正常投标、需人工复核。\n"
            "  - --dry_run 模式不产生条款裁决，对应数量列留空，建议投标决策为“未评估（dry-run）”。\n"
            "  - 退出码：0=全部处理成功（或未发现 PDF）；1=存在单文件失败（CSV 仍已生成）；2=启动配置错误。"
        ),
    )
    parser.add_argument(
        "--input_dir",
        default=".",
        help="待扫描的 PDF 文件夹路径，默认当前目录 .（相对路径按当前工作目录解析）",
    )
    parser.add_argument(
        "--output",
        default="batch_risk_summary.csv",
        help="汇总导出 CSV 路径，默认 batch_risk_summary.csv（utf-8-sig 编码）",
    )
    parser.add_argument(
        "--model",
        default="deepseek-chat",
        help="指定 DeepSeek 模型名称，默认 deepseek-chat（可选 deepseek-reasoner）",
    )
    parser.add_argument(
        "--dry_run",
        action="store_true",
        help="离线冒烟模式：只执行真实 PDF 解析、页码锚点提取与红线库加载校验，不调用 LLM API",
    )
    return parser


def _one_line(value: Any, limit: Optional[int] = None) -> str:
    """压缩空白字符，避免长文本或换行破坏 CSV/终端可读性。"""
    text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
    if limit is not None and len(text) > limit:
        text = text[: max(limit - 1, 0)] + "…"
    return text


def _configure_stdio() -> None:
    """管道/重定向输出统一为 UTF-8；交互式终端保留 Python 默认控制台行为。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure") and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _exception_text(exc: BaseException, secret: str = "") -> str:
    """将异常转为单行可读文本，并遮蔽可能的密钥片段。"""
    text = f"{type(exc).__name__}: {exc}"
    if secret:
        text = text.replace(secret, "***")
    text = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-***", text)
    return _one_line(text, 500)


def _format_rate(verified: int, total: int) -> str:
    if total <= 0:
        return "0.0%"
    return f"{verified / total * 100:.1f}%"


def _summarize_risks(items: List[Dict[str, Any]], limit: int = 3) -> str:
    if not items:
        return "无"
    parts = []
    for item in items[:limit]:
        page = item.get("source_page", "?")
        kb_id = _one_line(item.get("matched_kb_id", ""), 40) or "未标注"
        summary = _one_line(item.get("summary", ""), 120) or "未提供摘要"
        parts.append(f"第{page}页[{kb_id}] {summary}")
    text = "；".join(parts)
    if len(items) > limit:
        text += f"；等共 {len(items)} 项"
    return _one_line(text, 500)


def _base_row(display_name: str, mode: str, kb_rule_count: int) -> Dict[str, Any]:
    return {
        "文件名": display_name,
        "总页数": "",
        "有效文本页数": "",
        "提取条款总数": "",
        "高危废标数": "",
        "中危风险数": "",
        "安全项数": "",
        "页码核验率": "",
        "核心高危红线摘要": "",
        "中危风险摘要": "",
        "建议投标决策": "",
        "处理耗时(秒)": "",
        "执行状态": "",
        "异常说明": "",
        "运行模式": mode,
        "红线库规则数": kb_rule_count,
    }


def _finish_row(
    row: Dict[str, Any], status: str, note: str, started_at: float
) -> Dict[str, Any]:
    row["执行状态"] = status
    row["异常说明"] = _one_line(note, 600) if note else "无"
    row["处理耗时(秒)"] = round(max(time.perf_counter() - started_at, 0.0), 2)
    return row


def _fail_real(
    row: Dict[str, Any],
    started_at: float,
    note: str,
    *,
    extracted_total: int = 0,
    page_rate: str = "0.0%",
    high_summary: str = "未评估（未完成审核）",
    medium_summary: str = "未评估（未完成审核）",
) -> Dict[str, Any]:
    row["提取条款总数"] = extracted_total
    row["高危废标数"] = 0
    row["中危风险数"] = 0
    row["安全项数"] = 0
    row["页码核验率"] = page_rate
    row["核心高危红线摘要"] = high_summary
    row["中危风险摘要"] = medium_summary
    row["建议投标决策"] = DECISION_REVIEW
    return _finish_row(row, STATUS_FAILED, note, started_at)


def _load_environment() -> None:
    """读取项目根目录 .env；已存在的进程环境变量优先（override=False）。"""
    try:
        load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)
    except Exception as exc:  # .env 格式异常不应阻断 dry_run 或已注入环境变量的部署
        print(f"警告：加载 .env 失败（已继续使用现有环境变量）：{_exception_text(exc)}", file=sys.stderr)


def load_and_validate_kb(kb_path: Path) -> Tuple[Optional[KBRetriever], List[str]]:
    """真实加载红线库，并校验 KBRetriever 与 V1 核心依赖的字段结构。"""
    if not kb_path.is_file():
        return None, ["红线库文件不存在：kb/company_redlines.json"]
    try:
        retriever = KBRetriever(str(kb_path))
    except Exception as exc:
        return None, [f"红线库加载失败：{_exception_text(exc)}"]

    rules = retriever.rules
    if not isinstance(rules, list):
        return None, ["红线库顶层结构必须是 JSON 数组"]
    if not rules:
        return None, ["红线库为空（0 条规则）"]

    issues: List[str] = []
    seen_ids = set()
    for index, rule in enumerate(rules, start=1):
        label = f"第 {index} 条规则"
        if not isinstance(rule, dict):
            issues.append(f"{label} 不是 JSON 对象")
            continue

        raw_kb_id = rule.get("kb_id")
        if isinstance(raw_kb_id, str) and raw_kb_id.strip():
            label = f"规则 {_one_line(raw_kb_id, 80)}"
            normalized_id = raw_kb_id.strip()
            if normalized_id in seen_ids:
                issues.append(f"{label}：kb_id 重复")
            seen_ids.add(normalized_id)

        for field in ("kb_id", "category", "topic", "company_status", "redline_rule"):
            value = rule.get(field)
            if not isinstance(value, str) or not value.strip():
                issues.append(f"{label}：字段 {field} 缺失、为空或不是字符串")

        category = rule.get("category")
        if (
            isinstance(category, str)
            and category.strip()
            and category not in CLAUSE_CATEGORIES
        ):
            issues.append(
                f"{label}：category「{_one_line(category, 80)}」不在允许的 4 个类别中，"
                f"允许值：{'、'.join(CLAUSE_CATEGORIES)}"
            )

        keywords = rule.get("keywords")
        if not isinstance(keywords, list):
            issues.append(f"{label}：keywords 必须是字符串数组")
        else:
            for keyword_index, keyword in enumerate(keywords, start=1):
                if not isinstance(keyword, str) or not keyword.strip():
                    issues.append(
                        f"{label}：keywords 第 {keyword_index} 项为空或不是字符串"
                    )

    return retriever, issues


def discover_pdfs(input_dir: Path) -> List[Path]:
    """递归发现目录下所有 PDF（扩展名不区分大小写），按相对路径排序。"""
    candidates = [
        path
        for path in input_dir.rglob("*")
        if path.is_file() and path.suffix.lower() == ".pdf"
    ]
    return sorted(
        candidates,
        key=lambda item: item.relative_to(input_dir).as_posix().lower(),
    )


def _display_name(pdf_path: Path, input_dir: Path) -> str:
    return pdf_path.relative_to(input_dir).as_posix()


def _open_csv_writer(output_path: Path) -> Tuple[TextIO, csv.DictWriter]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    handle = output_path.open("w", encoding="utf-8-sig", newline="")
    try:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="raise")
        writer.writeheader()
        handle.flush()
    except Exception:
        handle.close()
        raise
    return handle, writer


def _csv_safe_value(value: Any) -> Any:
    """降低 Excel 公式注入风险：仅对以公式触发字符开头的文本单元格加单引号前缀。"""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _write_csv_row(
    handle: TextIO, writer: csv.DictWriter, row: Dict[str, Any]
) -> None:
    writer.writerow({key: _csv_safe_value(value) for key, value in row.items()})
    handle.flush()


def _count_total_pages(file_bytes: bytes) -> int:
    """返回 PDF 物理总页数；core.pdf_parser 只返回有文本层的有效页。"""
    doc = fitz.open(stream=file_bytes, filetype="pdf")
    try:
        return len(doc)
    finally:
        doc.close()


def _check_page_anchors(
    pages_data: List[Dict[str, Any]], formatted_text: str, total_pages: int
) -> Tuple[bool, str]:
    """确定性校验 core.pdf_parser 产出的物理页码锚点与文本是否逐页一致。"""
    if not pages_data:
        return False, "pages_data 为空"
    previous_page = 0
    for item in pages_data:
        page = item.get("page")
        text = item.get("text")
        if not isinstance(page, int) or page < 1 or page > total_pages:
            return False, f"存在非法物理页码：{page!r}"
        if page <= previous_page:
            return False, f"页码未严格递增：{previous_page} → {page}"
        if not isinstance(text, str) or not text.strip():
            return False, f"第 {page} 页文本为空"
        previous_page = page
    expected_text = "\n\n".join(
        f"=== [第 {item['page']} 页] ===\n{item['text']}" for item in pages_data
    )
    if formatted_text != expected_text:
        return False, "formatted_text 与 pages_data 的页码锚点/文本不一致"
    return True, f"{len(pages_data)} 个页码锚点逐页一致"


def _process_dry_run(
    pdf_path: Path, display_name: str, kb_rule_count: int
) -> Dict[str, Any]:
    started_at = time.perf_counter()
    row = _base_row(display_name, MODE_DRY_RUN, kb_rule_count)
    row["核心高危红线摘要"] = DECISION_DRY_RUN
    row["中危风险摘要"] = DECISION_DRY_RUN
    row["建议投标决策"] = DECISION_DRY_RUN

    try:
        file_bytes = pdf_path.read_bytes()
    except Exception as exc:
        return _finish_row(
            row,
            STATUS_DRY_FAILED,
            f"读取 PDF 失败：{_exception_text(exc)}",
            started_at,
        )

    try:
        total_pages = _count_total_pages(file_bytes)
        pages_data, formatted_text = parse_pdf_with_pages(file_bytes)
    except Exception as exc:
        return _finish_row(
            row,
            STATUS_DRY_FAILED,
            f"PDF 解析失败：{_exception_text(exc)}",
            started_at,
        )

    row["总页数"] = total_pages
    row["有效文本页数"] = len(pages_data)
    if not pages_data:
        return _finish_row(
            row,
            STATUS_DRY_FAILED,
            "未能提取到有效文本层（纯图片扫描件或空白 PDF）；当前版本不支持 OCR。",
            started_at,
        )

    anchors_ok, anchor_detail = _check_page_anchors(
        pages_data, formatted_text, total_pages
    )
    if not anchors_ok:
        return _finish_row(
            row,
            STATUS_DRY_FAILED,
            f"页码锚点结构校验失败：{anchor_detail}",
            started_at,
        )

    return _finish_row(
        row,
        STATUS_DRY_OK,
        (
            f"dry_run 结构校验通过：PDF 解析正常（有效文本页 {len(pages_data)}/{total_pages}，"
            f"{anchor_detail}），红线库加载校验通过（{kb_rule_count} 条规则）；"
            "未调用 LLM，未提取条款、未生成裁决。"
        ),
        started_at,
    )


def _process_real_pdf(
    pdf_path: Path,
    display_name: str,
    system: BiddingMultiAgentSystem,
    retriever: KBRetriever,
    kb_rule_count: int,
    api_key: str,
) -> Dict[str, Any]:
    started_at = time.perf_counter()
    row = _base_row(display_name, MODE_REAL, kb_rule_count)

    try:
        file_bytes = pdf_path.read_bytes()
    except Exception as exc:
        return _fail_real(
            row,
            started_at,
            f"读取 PDF 失败：{_exception_text(exc, api_key)}",
        )

    try:
        total_pages = _count_total_pages(file_bytes)
        pages_data, formatted_text = parse_pdf_with_pages(file_bytes)
    except Exception as exc:
        return _fail_real(
            row,
            started_at,
            f"PDF 解析失败：{_exception_text(exc, api_key)}",
        )

    row["总页数"] = total_pages
    row["有效文本页数"] = len(pages_data)
    if not pages_data:
        return _fail_real(
            row,
            started_at,
            "未能提取到有效文本层（纯图片扫描件或空白 PDF）；当前版本不支持 OCR，请人工处理或先完成 OCR。",
        )

    # 与 V1 core/agents.py 的真实签名保持一致：
    # run_extractor(formatted_pages_text: str, pages_data: List[Dict]) -> List[Dict]
    try:
        extracted_clauses = system.run_extractor(formatted_text, pages_data)
    except Exception as exc:
        return _fail_real(
            row,
            started_at,
            f"条款提取阶段失败：{_exception_text(exc, api_key)}",
        )

    if not isinstance(extracted_clauses, list):
        return _fail_real(
            row,
            started_at,
            (
                "条款提取阶段返回结构异常：期望 list，实际为 "
                f"{type(extracted_clauses).__name__}"
            ),
        )

    extracted_total = len(extracted_clauses)
    row["提取条款总数"] = extracted_total
    if extracted_total == 0:
        return _fail_real(
            row,
            started_at,
            "条款提取结果为空（0 条），无法形成有效风控结论；请人工复核 PDF 文本质量或模型输出。",
        )

    # run_auditor(extracted_clauses: List[Dict], retriever: KBRetriever) -> List[Dict]
    # 注意：V1 的 run_auditor 结果只透传原始条款与裁决字段，不回写 retrieved_kb_rules，
    # 因此本脚本不读取 audit_results 中的 retrieved_kb_rules。
    try:
        audit_results = system.run_auditor(extracted_clauses, retriever)
    except Exception as exc:
        verified_count = sum(
            1
            for clause in extracted_clauses
            if isinstance(clause, dict) and clause.get("citation_verified")
        )
        return _fail_real(
            row,
            started_at,
            f"红线审核阶段失败：{_exception_text(exc, api_key)}；已提取 {extracted_total} 条条款，但未获得风险裁决。",
            extracted_total=extracted_total,
            page_rate=_format_rate(verified_count, extracted_total),
            high_summary="未评估（红线审核失败）",
            medium_summary="未评估（红线审核失败）",
        )

    if not isinstance(audit_results, list) or not audit_results:
        verified_count = sum(
            1
            for clause in extracted_clauses
            if isinstance(clause, dict) and clause.get("citation_verified")
        )
        return _fail_real(
            row,
            started_at,
            "红线审核返回空结果或结构异常，无法形成风险裁决。",
            extracted_total=extracted_total,
            page_rate=_format_rate(verified_count, extracted_total),
            high_summary="未评估（红线审核无结果）",
            medium_summary="未评估（红线审核无结果）",
        )

    if any(not isinstance(item, dict) for item in audit_results):
        verified_count = sum(
            1
            for clause in extracted_clauses
            if isinstance(clause, dict) and clause.get("citation_verified")
        )
        return _fail_real(
            row,
            started_at,
            "红线审核返回结构异常：结果列表中包含非 JSON 对象元素。",
            extracted_total=extracted_total,
            page_rate=_format_rate(verified_count, extracted_total),
            high_summary="未评估（红线审核结构异常）",
            medium_summary="未评估（红线审核结构异常）",
        )

    high_items = [item for item in audit_results if item.get("risk_level") == RISK_HIGH]
    medium_items = [
        item for item in audit_results if item.get("risk_level") == RISK_MEDIUM
    ]
    safe_items = [item for item in audit_results if item.get("risk_level") == RISK_SAFE]
    other_count = len(audit_results) - len(high_items) - len(medium_items) - len(safe_items)
    fallback_count = sum(
        1 for item in audit_results if item.get("matched_kb_id") == "FALLBACK-CHECK"
    )
    verified_count = sum(
        1 for item in audit_results if item.get("citation_verified") is True
    )

    row["高危废标数"] = len(high_items)
    row["中危风险数"] = len(medium_items)
    row["安全项数"] = len(safe_items)
    row["页码核验率"] = _format_rate(verified_count, len(audit_results))
    row["核心高危红线摘要"] = _summarize_risks(high_items)
    row["中危风险摘要"] = _summarize_risks(medium_items)

    result_count_mismatch = len(audit_results) != extracted_total
    if high_items:
        decision = DECISION_HIGH
    elif fallback_count or other_count or result_count_mismatch:
        decision = DECISION_REVIEW
    elif medium_items:
        decision = DECISION_MEDIUM
    elif safe_items:
        decision = DECISION_SAFE
    else:
        decision = DECISION_REVIEW
    row["建议投标决策"] = decision

    notes: List[str] = []
    if fallback_count:
        notes.append(
            f"含 {fallback_count} 条模型漏审兜底项（FALLBACK-CHECK，已按中危计入），建议人工复核"
        )
    if other_count:
        notes.append(f"含 {other_count} 条无法识别的风险等级，建议人工复核")
    if result_count_mismatch:
        notes.append(
            f"审核返回 {len(audit_results)} 条，与提取条款数 {extracted_total} 不一致，建议人工复核"
        )
    return _finish_row(row, STATUS_SUCCESS, "；".join(notes), started_at)


def _write_blocked_rows(
    handle: TextIO,
    writer: csv.DictWriter,
    pdfs: List[Path],
    input_dir: Path,
    mode: str,
    kb_rule_count: int,
    reason: str,
) -> None:
    """启动配置错误时，仍为已发现的 PDF 写入带明确原因的失败行。"""
    for pdf_path in pdfs:
        row = _base_row(_display_name(pdf_path, input_dir), mode, kb_rule_count)
        row["处理耗时(秒)"] = 0.0
        if mode == MODE_DRY_RUN:
            row["核心高危红线摘要"] = DECISION_DRY_RUN
            row["中危风险摘要"] = DECISION_DRY_RUN
            row["建议投标决策"] = DECISION_DRY_RUN
            row["执行状态"] = STATUS_DRY_FAILED
        else:
            row["提取条款总数"] = 0
            row["高危废标数"] = 0
            row["中危风险数"] = 0
            row["安全项数"] = 0
            row["页码核验率"] = "0.0%"
            row["核心高危红线摘要"] = "未评估（未执行）"
            row["中危风险摘要"] = "未评估（未执行）"
            row["建议投标决策"] = DECISION_REVIEW
            row["执行状态"] = STATUS_FAILED
        row["异常说明"] = _one_line(reason, 600)
        _write_csv_row(handle, writer, row)


def _print_progress(row: Dict[str, Any]) -> None:
    status = row["执行状态"]
    name = row["文件名"]
    if status == STATUS_DRY_OK:
        print(
            f"[{status}] {name} | 总页数={row['总页数']} "
            f"有效文本页数={row['有效文本页数']} 耗时={row['处理耗时(秒)']}s"
        )
        return
    if status == STATUS_SUCCESS:
        print(
            f"[{status}] {name} | 条款={row['提取条款总数']} "
            f"高危={row['高危废标数']} 中危={row['中危风险数']} 安全={row['安全项数']} "
            f"核验率={row['页码核验率']} 决策={row['建议投标决策']} "
            f"耗时={row['处理耗时(秒)']}s"
        )
        if row["异常说明"] not in ("", "无"):
            print(f"    提示：{row['异常说明']}")
        return
    print(f"[{status}] {name} | {row['异常说明']}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    model = args.model.strip()
    if not model:
        print("启动失败：--model 不能为空。", file=sys.stderr)
        return 2

    input_dir = Path(args.input_dir).expanduser()
    try:
        input_dir = input_dir.resolve()
    except OSError as exc:
        print(f"启动失败：无法解析 --input_dir：{_exception_text(exc)}", file=sys.stderr)
        return 2
    if not input_dir.exists():
        print(f"启动失败：--input_dir 不存在：{input_dir}", file=sys.stderr)
        return 2
    if not input_dir.is_dir():
        print(f"启动失败：--input_dir 不是文件夹：{input_dir}", file=sys.stderr)
        return 2

    try:
        pdfs = discover_pdfs(input_dir)
    except Exception as exc:
        print(f"启动失败：扫描 PDF 目录失败：{_exception_text(exc)}", file=sys.stderr)
        return 2

    output_path = Path(args.output).expanduser()
    try:
        output_path = (
            output_path.resolve()
            if output_path.is_absolute()
            else (Path.cwd() / output_path).resolve()
        )
    except OSError as exc:
        print(f"启动失败：无法解析 --output：{_exception_text(exc)}", file=sys.stderr)
        return 2
    if output_path.suffix.lower() == ".pdf" or any(
        pdf_path.resolve() == output_path for pdf_path in pdfs
    ):
        print(
            "启动失败：--output 指向了 PDF 文件；请提供独立的 .csv 汇总路径，避免覆盖待审 PDF。",
            file=sys.stderr,
        )
        return 2

    try:
        handle, writer = _open_csv_writer(output_path)
    except Exception as exc:
        print(
            f"启动失败：无法写入 CSV（{output_path}）：{_exception_text(exc)}",
            file=sys.stderr,
        )
        return 2

    _load_environment()
    mode = MODE_DRY_RUN if args.dry_run else MODE_REAL
    print(
        f"批量审标启动 | 模式={'离线冒烟(dry_run)' if args.dry_run else '真实审核(real)'} "
        f"| 输入目录={input_dir} | 发现 PDF {len(pdfs)} 份 | 输出={output_path}"
    )
    if not args.dry_run:
        print(f"推理模型：{model}（API 地址与密钥从项目 .env 或当前进程环境变量读取）")

    retriever, kb_issues = load_and_validate_kb(KB_PATH)
    kb_rule_count = len(retriever.rules) if retriever is not None else 0
    success_count = 0
    failed_count = 0

    try:
        if kb_issues:
            reason = "红线库加载校验失败：" + "；".join(kb_issues)
            _write_blocked_rows(
                handle, writer, pdfs, input_dir, mode, kb_rule_count, reason
            )
            failed_count = len(pdfs)
            print(f"启动失败：{reason}", file=sys.stderr)
            return 2

        if args.dry_run:
            for pdf_path in pdfs:
                row = _process_dry_run(
                    pdf_path, _display_name(pdf_path, input_dir), kb_rule_count
                )
                _write_csv_row(handle, writer, row)
                if row["执行状态"] == STATUS_DRY_OK:
                    success_count += 1
                else:
                    failed_count += 1
                _print_progress(row)
        else:
            api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
            if not api_key:
                reason = (
                    "未配置 DEEPSEEK_API_KEY：请在项目根目录 .env 或当前进程环境变量中设置后重试"
                    "（离线验收可使用 --dry_run，无需密钥）。"
                )
                _write_blocked_rows(
                    handle, writer, pdfs, input_dir, mode, kb_rule_count, reason
                )
                failed_count = len(pdfs)
                print(f"启动失败：{reason}", file=sys.stderr)
                return 2

            base_url = (
                os.getenv("DEEPSEEK_BASE_URL", "").strip() or DEFAULT_BASE_URL
            )
            try:
                system = BiddingMultiAgentSystem(
                    api_key=api_key, base_url=base_url, model=model
                )
            except Exception as exc:
                reason = f"初始化审标引擎失败：{_exception_text(exc, api_key)}"
                _write_blocked_rows(
                    handle, writer, pdfs, input_dir, mode, kb_rule_count, reason
                )
                failed_count = len(pdfs)
                print(f"启动失败：{reason}", file=sys.stderr)
                return 2

            for pdf_path in pdfs:
                row = _process_real_pdf(
                    pdf_path,
                    _display_name(pdf_path, input_dir),
                    system,
                    retriever,
                    kb_rule_count,
                    api_key,
                )
                _write_csv_row(handle, writer, row)
                if row["执行状态"] == STATUS_SUCCESS:
                    success_count += 1
                else:
                    failed_count += 1
                _print_progress(row)

        if not pdfs:
            print("提示：输入目录下未发现 .pdf 文件，已生成仅含表头的 CSV。")
        print(
            f"批量审标完成 | 共 {len(pdfs)} 份 | 成功 {success_count} 份 | "
            f"失败 {failed_count} 份 | CSV={output_path}（utf-8-sig）"
        )
        return 0 if failed_count == 0 else 1
    except KeyboardInterrupt:
        print("\n已中断：已完成的记录均已写入 CSV。", file=sys.stderr)
        return 130
    except OSError as exc:
        print(f"写入 CSV 失败：{_exception_text(exc)}", file=sys.stderr)
        return 2
    finally:
        try:
            handle.close()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
