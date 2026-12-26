import json
import re
from datetime import datetime
from difflib import SequenceMatcher
from typing import List, Dict, Generator, Literal, Tuple
from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError
from core.kb_retriever import KBRetriever


# ==================== Pydantic 强类型 Schema ====================
class ExtractedClause(BaseModel):
    clause_id: str
    category: Literal["硬性资质门槛", "付款与账期条款", "违约与赔偿责任", "交付时间与验收死线"]
    is_mandatory_star: bool = False
    summary: str
    original_quote: str
    source_page: int = Field(ge=1)


class AuditDecision(BaseModel):
    clause_id: str
    risk_level: Literal["高危废标项", "中危风险项", "安全项"]
    matched_kb_id: str = "GENERAL-CHECK"
    audit_reason: str
    negotiation_point: str


def _normalize_text(text: str) -> str:
    """去除所有空白字符，消除 PDF 换行断句对原文比对的干扰"""
    return re.sub(r"\s+", "", text)


def _parse_json_safely(raw_content: str) -> Dict:
    """兼容 JSON Mode 裸 JSON 以及 Reasoner 模型可能附带的 ```json 代码块"""
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"模型未返回合法 JSON：{e}\n原始片段：{cleaned[:200]}")


def verify_and_fix_citations(clauses: List[Dict], pages_data: List[Dict]) -> List[Dict]:
    """
    代码级确定性防幻觉校验器：
    1. 校验 original_quote 是否真实存在于声明的 source_page；
    2. 若模型串页，扫描全文档自动纠偏；
    3. 若全文均找不到高度匹配原文，标记 citation_verified=False 提醒人工复核。
    """
    norm_pages = {p["page"]: _normalize_text(p["text"]) for p in pages_data}
    verified_clauses = []

    for clause in clauses:
        quote_norm = _normalize_text(clause.get("original_quote", ""))
        declared_page = clause.get("source_page", 1)
        verified = False
        fixed_page = declared_page

        snippet = quote_norm[:18]
        page_text = norm_pages.get(declared_page, "")

        # 1. 优先检查声明页
        if quote_norm and (quote_norm in page_text or (len(snippet) >= 8 and snippet in page_text)):
            verified = True
        else:
            # 2. 全文档反查纠偏
            best_page, best_ratio = declared_page, 0.0
            probe = quote_norm[:40]
            for p_num, p_text in norm_pages.items():
                if quote_norm and (quote_norm in p_text or (len(snippet) >= 8 and snippet in p_text)):
                    fixed_page = p_num
                    verified = True
                    break
                if probe and p_text:
                    match_size = SequenceMatcher(None, probe, p_text).find_longest_match(
                        0, len(probe), 0, len(p_text)
                    ).size
                    ratio = match_size / len(probe)
                    if ratio > best_ratio:
                        best_ratio = ratio
                        best_page = p_num

            if not verified and best_ratio >= 0.7:
                fixed_page = best_page
                verified = True

        clause["source_page"] = fixed_page
        clause["citation_verified"] = verified
        clause["page_corrected"] = (fixed_page != declared_page)
        verified_clauses.append(clause)

    return verified_clauses


class BiddingMultiAgentSystem:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
    ):
        self.client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0)
        self.model = model

    def _call_json_llm(self, system_prompt: str, user_prompt: str) -> Dict:
        """统一封装结构化 LLM 调用，处理空包、截断与模型参数差异"""
        kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": 8192,
        }
        # deepseek-chat 启用严格 JSON Mode 与低温；reasoner 模型依赖 Prompt 约束+安全剥离
        if self.model == "deepseek-chat":
            kwargs["response_format"] = {"type": "json_object"}
            kwargs["temperature"] = 0.1

        response = self.client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        raw_content = (choice.message.content or "").strip()

        if choice.finish_reason == "length":
            raise RuntimeError("模型输出超出 max_tokens 被截断，建议拆分超长文档后再审查。")
        if not raw_content:
            raise RuntimeError("DeepSeek API 返回空响应，请稍后重试或检查 Key 额度。")

        return _parse_json_safely(raw_content)

    def run_extractor(self, formatted_pages_text: str, pages_data: List[Dict]) -> List[Dict]:
        """Agent 1: 条款结构化提取 + Pydantic 校验 + 物理页码反查"""
        system_prompt = """你是一名资深的企业招投标文件结构化提取专家（Extractor Agent）。
请从带有页码标记（=== [第 X 页] ===）的招标文件或合同文本中，精准提取所有关键商业与技术风险条款。

每条必须严格归类到以下 4 个类别之一：
1. "硬性资质门槛"（含公司认证、案例业绩、人员证书、涉密/安全资质、核心硬性技术底座与性能指标要求）
2. "付款与账期条款"（含最高限价、税率、预付款比例、验收付款节点、质保金比例与期限、背靠背付款前提）
3. "违约与赔偿责任"（含逾期违约金比例与上限、间接损失赔偿、知识产权归属）
4. "交付时间与验收死线"（含明确交付天数/日期死线、多条线部署范围、验收失败解约条款）

防幻觉铁律：
- 绝不允许遗漏任何带有“★”标记的实质性条款，以及隐藏在技术章节里的资质/合规/性能门槛！
- `source_page` 必须是整数（对应原文所在的 `=== [第 X 页] ===` 中的 X）。
- `original_quote` 必须是原文中的原话连续摘录（15-80字），严禁改写或自行拼凑。
- 必须仅输出合法的 JSON 对象，不要包含任何额外解释文字，格式如下：
{
  "clauses": [
    {
      "clause_id": "C-01",
      "category": "硬性资质门槛",
      "is_mandatory_star": true,
      "summary": "要求投标人具备CMMI 5级认证",
      "original_quote": "原文原句连续摘录...",
      "source_page": 1
    }
  ]
}"""

        user_prompt = f"请解析以下招标/合同文本，按 JSON 格式输出所有核心风险条款：\n\n{formatted_pages_text}"
        parsed = self._call_json_llm(system_prompt, user_prompt)
        raw_clauses = parsed.get("clauses", [])

        validated = []
        for item in raw_clauses:
            try:
                validated.append(ExtractedClause(**item).model_dump())
            except ValidationError:
                continue

        return verify_and_fix_citations(validated, pages_data)

    def run_auditor(self, extracted_clauses: List[Dict], retriever: KBRetriever) -> List[Dict]:
        """
        Agent 2: 知识库风控比对专家 (RAG)
        特点：只让模型输出裁决字段，原文与页码由 Python 按 clause_id 不可变透传；
        若模型漏审某条款，自动补齐兜底人工复核项。
        """
        clause_map = {c["clause_id"]: c for c in extracted_clauses}
        enriched_items = []
        for clause in extracted_clauses:
            matched_rules = retriever.retrieve_for_clause(clause, top_k=5)
            enriched_items.append(
                {
                    "clause_id": clause["clause_id"],
                    "category": clause["category"],
                    "is_mandatory_star": clause["is_mandatory_star"],
                    "summary": clause["summary"],
                    "original_quote": clause["original_quote"],
                    "retrieved_kb_rules": matched_rules,
                }
            )

        system_prompt = """你是一名严苛的企业法务与投标风控比对专家（Auditor Agent）。
你将收到若干条【招标/合同提取条款】以及检索出的【我方企业能力画像与法务红线清单】。

请对每一条 `clause_id` 逐一比对裁决，风险等级（`risk_level`）只能从以下三个值中严格择一：
1. "高危废标项"：我方硬性资质、证书或实质性条件明确不满足，投标极大概率被直接废标。
2. "中危风险项"：属于账期过长、0预付款、背靠背付款、违约金无上限、通用底层知识产权归甲方、交付周期过短、限价跌破成本等商务/法务霸王条款，必须提出偏离或澄清谈判。
3. "安全项"：我方资质、能力、成本与交付周期完全满足招标要求，无明显风险。

要求：
- 必须覆盖输入中的所有 `clause_id`，严禁漏审！
- 必须仅输出合法的 JSON 对象（不要复述原文和页码），格式如下：
{
  "audit_decisions": [
    {
      "clause_id": "C-01",
      "risk_level": "高危废标项",
      "matched_kb_id": "KB-QUAL-01",
      "audit_reason": "结合我方实际情况与红线规则的详细判定理由",
      "negotiation_point": "一句话核心应对策略（安全项填'正常响应，无需偏离'）"
    }
  ]
}"""

        user_prompt = (
            "请对以下提取条款与企业知识库规则进行逐条风控比对，输出 JSON 裁决：\n\n"
            + json.dumps(enriched_items, ensure_ascii=False, indent=2)
        )

        parsed = self._call_json_llm(system_prompt, user_prompt)
        decisions = parsed.get("audit_decisions", [])

        merged_results = []
        audited_ids = set()

        for dec in decisions:
            try:
                valid_dec = AuditDecision(**dec).model_dump()
            except ValidationError:
                continue
            cid = valid_dec["clause_id"]
            orig = clause_map.get(cid)
            if orig and cid not in audited_ids:
                merged_results.append({**orig, **valid_dec})
                audited_ids.add(cid)

        # 兜底机制：防止 LLM 漏审任意一条已提取条款
        for orig in extracted_clauses:
            if orig["clause_id"] not in audited_ids:
                merged_results.append(
                    {
                        **orig,
                        "risk_level": "中危风险项",
                        "matched_kb_id": "FALLBACK-CHECK",
                        "audit_reason": "模型未返回该条款的自动裁决，系统已自动拦截并降级为中危，请人工复核。",
                        "negotiation_point": "请售前与法务对照原文进行人工确认。",
                    }
                )

        return merged_results

    def run_responder_stream(
        self, audit_results: List[Dict]
    ) -> Generator[Tuple[str, str], None, None]:
        """
        Agent 3: 技术应答与法务文书生成专家（流式输出，原生兼容 Reasoner 思维链）
        """
        today_str = datetime.now().strftime("%Y年%m月%d日")

        system_prompt = f"""你是一名顶尖的 B2B 解决方案售前总监兼企业法务顾问（Responder Agent）。
请根据前置风控审核结果（JSON），为我方投标团队直接生成两份可直接用于实战的正式交付文档（规范 Markdown 格式）：

### 通用格式铁律
- 所有文书中的编制日期、发函日期、落款日期必须严格填写为：{today_str}，严禁编造其他日期。
- 投标人/发件人公司名称统一保留通用占位符“（我方公司名称）”，不要自行编造具体企业名。

### 文档一：《技术与商务偏离表》
- 必须使用标准 Markdown 表格输出。
- 列名固定为：`| 序号 | 原文页码 | 条款类别 | 招标文件核心要求摘要 | 风险等级 | 偏离情况（无偏离/负偏离/正偏离） | 我方应答与偏离说明 |`
- 每一行都必须准确标注 `第 X 页`。

### 文档二：《投标澄清与法务修改建议函（初稿）》
- 仅针对审核结果中的【高危废标项】和【中危风险项】撰写正式致函（若全为安全项，则说明无需澄清）。
- 语气专业、不卑不亢、有理有据，给出可直接落地的书面修改替换建议条款。
- 每一条建议都必须明确引用招标文件页码。"""

        user_prompt = (
            "以下是本次招标文件的全量风控审核结果，请生成《技术与商务偏离表》与《投标澄清与法务修改建议函》：\n\n"
            + json.dumps(audit_results, ensure_ascii=False, indent=2)
        )

        kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": True,
        }
        if self.model == "deepseek-chat":
            kwargs["temperature"] = 0.3

        stream = self.client.chat.completions.create(**kwargs)

        for chunk in stream:
            delta = chunk.choices[0].delta
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                yield ("reasoning", reasoning)
            if delta.content:
                yield ("content", delta.content)