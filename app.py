import os
import time
from pathlib import Path
import streamlit as st
from dotenv import load_dotenv

from core.pdf_parser import parse_pdf_with_pages
from core.kb_retriever import KBRetriever
from core.agents import BiddingMultiAgentSystem
from generate_sample_pdf import create_mock_tender_pdf

load_dotenv()

st.set_page_config(
    page_title="企业级招投标与合同风控 Multi-Agent 助手",
    page_icon="🛡️",
    layout="wide",
)

for key in [
    "extracted_clauses",
    "audit_results",
    "responder_md",
    "responder_reasoning",
    "elapsed_time",
    "doc_name",
]:
    if key not in st.session_state:
        st.session_state[key] = None

# ==================== 侧边栏配置 ====================
with st.sidebar:
    st.header("⚙️ 系统配置与知识库底座")
    api_key = st.text_input(
        "DeepSeek API Key",
        value=os.getenv("DEEPSEEK_API_KEY", ""),
        type="password",
    )
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    model_choice = st.selectbox(
        "推理模型选择",
        options=["deepseek-chat", "deepseek-reasoner"],
        index=0,
        help="deepseek-chat 响应极快适合现场演示；deepseek-reasoner 带深度思维链",
    )

    st.divider()
    st.subheader("📚 预置企业能力与法务红线库")
    retriever = KBRetriever("kb/company_redlines.json")
    st.caption(f"已加载 {len(retriever.rules)} 条风控规则（类别路由 + 关键词检索）")
    with st.expander("点击查看企业红线知识库明细", expanded=False):
        for rule in retriever.rules:
            st.markdown(f"**`{rule['kb_id']}` | {rule['topic']}**")
            st.caption(f"我方现状：{rule['company_status']}")
            st.caption(f"风控红线：{rule['redline_rule']}")
            st.markdown("---")

# ==================== 主界面标题与操作区 ====================
st.title("🛡️ 企业级招投标与合同风险审查 Multi-Agent 助手")
st.markdown(
    "**核心流水线**：`PDF 页码锚点解析` ➔ `Agent 1 结构化抽取 + 代码级页码核验` ➔ `Agent 2 知识库风控比对` ➔ `Agent 3 偏离表与澄清函生成`"
)

col_upload, col_actions = st.columns([2, 1])
with col_upload:
    uploaded_file = st.file_uploader("上传招标文件或采购合同 (PDF 格式)", type=["pdf"])

with col_actions:
    st.write("")
    run_upload = st.button(
        "🔍 开始审查已上传 PDF",
        type="primary",
        disabled=(uploaded_file is None),
        use_container_width=True,
    )
    run_sample = st.button(
        "🚀 一键加载《XX银行招标书》并审查",
        use_container_width=True,
    )

# 仅在显式点击执行按钮时触发，彻底避免点击下载按钮触发重跑
pdf_bytes = None
current_filename = None

if run_upload and uploaded_file is not None:
    pdf_bytes = uploaded_file.getvalue()
    current_filename = uploaded_file.name
elif run_sample:
    sample_path = Path("sample_bank_tender.pdf")
    if not sample_path.exists():
        create_mock_tender_pdf(str(sample_path))
    pdf_bytes = sample_path.read_bytes()
    current_filename = "XX银行智能客服系统采购招标文件（节选）.pdf"

need_stream_responder = False
mas = None
start_time = None

# ==================== 执行 Agent 1 & Agent 2 ====================
if pdf_bytes is not None:
    if not api_key:
        st.error("请先在左侧边栏输入有效的 DeepSeek API Key！")
        st.stop()

    pages_data, formatted_text = parse_pdf_with_pages(pdf_bytes)
    if not pages_data:
        st.error("❌ 未能从 PDF 中提取到有效文本！该文件可能是纯图片扫描件，当前 MVP 仅支持可复制文本型 PDF（后续可扩展 OCR 节点）。")
        st.stop()

    start_time = time.time()
    st.session_state.doc_name = current_filename
    st.session_state.responder_md = None
    st.session_state.responder_reasoning = None
    mas = BiddingMultiAgentSystem(api_key=api_key, base_url=base_url, model=model_choice)

    st.info(f"📄 已加载文档：**{current_filename}**（共 {len(pages_data)} 页有效文本，已注入页码锚点）")

    try:
        with st.status("🤖 Agent 1（条款结构化提取专家）正在扫描全文并反查物理页码...", expanded=True) as s1:
            st.write("正在按 4 大核心风控维度抽取结构化 JSON，并执行 Python 原文页码核验...")
            extracted_clauses = mas.run_extractor(formatted_text, pages_data)
            st.session_state.extracted_clauses = extracted_clauses
            verified_cnt = sum(1 for c in extracted_clauses if c.get("citation_verified"))
            st.write(f"✅ 成功抽取 **{len(extracted_clauses)}** 条核心条款（物理页码核验通过 **{verified_cnt}/{len(extracted_clauses)}**）")
            with st.expander("查看 Agent 1 结构化输出 (JSON)"):
                st.json(extracted_clauses)
            s1.update(label=f"✅ Agent 1 完成：抽取 {len(extracted_clauses)} 条条款", state="complete", expanded=False)

        with st.status("⚖️ Agent 2（知识库风控比对专家）正在检索企业红线并逐条裁决...", expanded=True) as s2:
            st.write("正在匹配企业资质与法务底线（原文与页码由代码层不可变透传）...")
            audit_results = mas.run_auditor(extracted_clauses, retriever)
            st.session_state.audit_results = audit_results
            high_cnt = sum(1 for x in audit_results if x.get("risk_level") == "高危废标项")
            med_cnt = sum(1 for x in audit_results if x.get("risk_level") == "中危风险项")
            st.write(f"✅ 比对完成：检出 **{high_cnt}** 个高危废标项，**{med_cnt}** 个中危风险项！")
            s2.update(label=f"✅ Agent 2 完成：检出 {high_cnt} 高危 / {med_cnt} 中危风险", state="complete", expanded=False)

        need_stream_responder = True

    except Exception as e:
        st.error(f"❌ 流水线执行异常：{e}")
        st.stop()

# ==================== 固定布局：审核看板 -> Agent 3 文书 -> 导出 ====================
if st.session_state.audit_results:
    results = st.session_state.audit_results
    st.divider()
    st.header("📊 招投标风险审查总览看板")

    total_cnt = len(results)
    high_items = [r for r in results if r.get("risk_level") == "高危废标项"]
    med_items = [r for r in results if r.get("risk_level") == "中危风险项"]
    safe_items = [r for r in results if r.get("risk_level") == "安全项"]
    verified_items = [r for r in results if r.get("citation_verified")]

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("审查关键条款", f"{total_cnt} 条")
    m2.metric("🔴 高危废标项", f"{len(high_items)} 条")
    m3.metric("🟠 中危风险项", f"{len(med_items)} 条")
    m4.metric("✅ 原文页码核验率", f"{len(verified_items)}/{total_cnt}")
    time_metric_slot = m5.empty()
    if need_stream_responder:
        time_metric_slot.metric("端到端总耗时", "文书生成中...")
    else:
        time_metric_slot.metric("端到端总耗时", f"{st.session_state.elapsed_time} 秒")

    st.subheader("🔍 条款级风险穿透与原文页码溯源")
    for item in results:
        level = item.get("risk_level", "安全项")
        page = item.get("source_page", "?")
        cat = item.get("category", "")
        summary = item.get("summary", "")
        kb_id = item.get("matched_kb_id", "")

        if item.get("page_corrected"):
            verify_badge = "🔄 页码已自动纠偏"
        elif item.get("citation_verified"):
            verify_badge = "✓ 原文已核验"
        else:
            verify_badge = "⚠️ 疑似转述/请复核"

        header_text = f"**【{level}】`第 {page} 页` `{verify_badge}` | [{cat}] {summary}**（规则：`{kb_id}`）"
        if level == "高危废标项":
            st.error(f"🔴 {header_text}")
        elif level == "中危风险项":
            st.warning(f"🟠 {header_text}")
        else:
            st.success(f"🟢 {header_text}")

        with st.expander(f"查看条款 {item.get('clause_id')} 判定依据与第 {page} 页原文引用"):
            st.markdown(f"- **风控判定理由**：{item.get('audit_reason')}")
            st.markdown(f"- **应对策略建议**：{item.get('negotiation_point')}")
            st.markdown(f"- **招标书第 {page} 页原文摘录**：\n> {item.get('original_quote')}")

    # ==================== Agent 3 文书输出区 ====================
    st.divider()
    st.subheader("📝 Agent 3：《技术/商务偏离表》与《投标澄清/法务修改建议函》")

    if need_stream_responder and mas is not None:
        reasoning_box = st.expander("🧠 查看深度推理思维链（仅 Reasoner 模式可见）", expanded=False)
        reasoning_placeholder = reasoning_box.empty()
        response_placeholder = st.empty()

        full_reasoning = ""
        full_response_md = ""
        try:
            for chunk_type, text in mas.run_responder_stream(results):
                if chunk_type == "reasoning":
                    full_reasoning += text
                    reasoning_placeholder.markdown(full_reasoning)
                else:
                    full_response_md += text
                    response_placeholder.markdown(full_response_md + "▌")
            response_placeholder.markdown(full_response_md)
        except Exception as e:
            st.error(f"❌ Agent 3 生成文书时发生异常：{e}")
            st.stop()

        st.session_state.responder_reasoning = full_reasoning
        st.session_state.responder_md = full_response_md
        st.session_state.elapsed_time = round(time.time() - start_time, 2)
        time_metric_slot.metric("端到端总耗时", f"{st.session_state.elapsed_time} 秒")
    else:
        if st.session_state.responder_reasoning:
            with st.expander("🧠 查看深度推理思维链", expanded=False):
                st.markdown(st.session_state.responder_reasoning)
        if st.session_state.responder_md:
            st.markdown(st.session_state.responder_md)

    # ==================== 一键导出完整报告 ====================
    export_lines = [
        "# 企业级招投标与合同风险审查报告",
        f"- **审查文档**：{st.session_state.doc_name}",
        f"- **审查统计**：共 {total_cnt} 条核心条款（高危 {len(high_items)} / 中危 {len(med_items)} / 安全 {len(safe_items)}）",
        f"- **原文核验率**：{len(verified_items)}/{total_cnt} | **耗时**：{st.session_state.elapsed_time} 秒\n",
        "## 一、 逐条风险审查与原文页码溯源明细\n",
    ]
    for item in results:
        export_lines.append(
            f"### [{item.get('risk_level')}] {item.get('summary')}（原文第 {item.get('source_page')} 页）"
        )
        export_lines.append(f"- **条款类别**：{item.get('category')} | **关联规则**：`{item.get('matched_kb_id')}`")
        export_lines.append(f"- **判定理由**：{item.get('audit_reason')}")
        export_lines.append(f"- **应对策略**：{item.get('negotiation_point')}")
        export_lines.append(f"- **原文引用**：> {item.get('original_quote')}\n")

    export_lines.append("---\n")
    export_lines.append(st.session_state.responder_md or "")
    final_report_md = "\n".join(export_lines)

    st.download_button(
        label="📥 一键导出完整《招投标风控审查与应答报告 (.md)》",
        data=final_report_md.encode("utf-8"),
        file_name="招投标风控审查与应答报告.md",
        mime="text/markdown",
        type="primary",
        use_container_width=True,
    )
