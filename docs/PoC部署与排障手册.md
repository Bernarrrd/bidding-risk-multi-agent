# 招投标与合同风险审查 Multi-Agent 系统 PoC 部署与排障手册

| 项目 | 说明 |
| --- | --- |
| 适用对象 | 客户 IT 运维、信息安全、现场交付工程师 |
| 适用系统 | 当前 V1 代码库：`app.py` + `core/` + `kb/` |
| 本次新增交付 | `scripts/batch_audit.py`、`docs/PoC部署与排障手册.md` |
| 本次未改动 | `app.py`、`core/` 下全部文件、`kb/company_redlines.json`、`tests/` |

**阅读约定**：除特别说明外，所有命令均在**项目根目录**执行；`python` 均指已激活的 `bidding-agent` 环境中的解释器。Windows PowerShell、Linux/macOS 终端均适用。若提示符前没有 `(bidding-agent)`，请先执行：

```bash
conda activate bidding-agent
```

> 本文只描述当前代码真实存在的接口、文件、参数和行为，不要求额外安装 OCR、数据库、Redis、Docker 或 Nginx 组件。

## 1. 系统架构与数据流简述

### 1.1 组件与职责

| 组件 | 职责 | 关键事实 |
| --- | --- | --- |
| `app.py` | Streamlit Web 交互看板 | 上传 PDF 或加载示例、调用 Agent 1/2/3、展示风险看板、流式展示文书、导出 Markdown 报告 |
| `core/pdf_parser.py` | 本地 PDF 解析 | `parse_pdf_with_pages(file_bytes)` 用 PyMuPDF 逐页提取文本，为每个有文本层的页面注入 `=== [第 X 页] ===` 物理页码锚点 |
| `core/agents.py` | Agent 1/2/3 与结构化校验 | 负责条款抽取、红线审核、文书生成；Pydantic Schema 校验；确定性页码/原文核验；模型漏审兜底 |
| `core/kb_retriever.py` | 本地规则检索 | 读取 `kb/company_redlines.json`，按“同类别路由 + 关键词子串命中”打分并截取 Top-K |
| `kb/company_redlines.json` | 企业私有红线库 | JSON 数组，当前仓库共 8 条规则；内容由客户授权人员维护 |
| `scripts/batch_audit.py` | 批量初筛 CLI（本次新增） | 复用 V1 的 PDF 解析与 Agent 1/2；跳过 Agent 3；逐文件容错；汇总为 CSV |
| `generate_sample_pdf.py`、`sample_bank_tender.pdf` | 演示样例 | Web 示例按钮使用；批量 `--dry_run` 也扫描项目目录下的 PDF |
| `tests/` | 离线回归测试 | 对 LLM 调用全部使用 mock，不访问真实 API；不属于运行依赖 |
| `eval/` | 研发评估资料 | 不属于 Web 或批量脚本的运行依赖 |

### 1.2 数据流

**PDF 解析（本地）**

```text
PDF 文件字节
  └─> core.pdf_parser.parse_pdf_with_pages(file_bytes)
        ├─> pages_data: [{"page": 物理页码, "text": 该页文本}, ...]
        │     注意：没有文本层的页面会被跳过，但后续页码不重新编号
        └─> formatted_text: "=== [第 X 页] ===\n该页文本" 以空行拼接
```

**Web 模式（app.py）**

```text
上传 PDF / 示例 PDF
  └─> parse_pdf_with_pages（本地）
        └─> run_extractor（Agent 1，调用 API）
              └─> verify_and_fix_citations（本地确定性页码核验）
                    └─> run_auditor（Agent 2，本地检索红线后调用 API）
                          └─> run_responder_stream（Agent 3，流式调用 API）
                                └─> 看板展示 + 导出 Markdown 报告
```

**批量模式（scripts/batch_audit.py）**

```text
递归扫描 --input_dir 下所有 .pdf
  └─> 逐个文件：读取字节 → parse_pdf_with_pages（本地）
        └─> run_extractor（Agent 1，API）
              └─> run_auditor（Agent 2，本地检索 KB + API）
                    └─> 统计高危/中危/安全、页码核验率、出具决策建议
                          └─> 写入 CSV 对应行并立即 flush
        × 不调用 run_responder_stream，不生成偏离表/澄清函
```

批量模式是**顺序处理**，每份正常文件至少产生 2 次 LLM 请求（条款提取 + 红线审核）；单份文件失败只影响该行，不影响其余文件。`--dry_run` 不进入 Agent 1/2/3，不发起 LLM 请求。

### 1.3 本地解析与 API 推理的边界

这是客户 IT 做网络与数据合规评审时最需要关注的边界：

| 环节 | 执行位置 | 是否出网 | 说明 |
| --- | --- | --- | --- |
| 读取 PDF、提取文本、注入页码锚点 | 本地 | 否 | 原始 PDF 字节不上传；但后续步骤会把提取出的文本放进提示词 |
| 加载红线库、类别/关键词检索 | 本地 | 否 | 被检索命中（最多 5 条）的规则会进入 Agent 2 请求体 |
| 页码/原文的确定性核验 | 本地 | 否 | 不依赖模型自证；核验结果写入 `citation_verified` |
| Agent 1 条款提取 | 远程 API | **是** | 发送带页码锚点的全文文本 |
| Agent 2 红线审核 | 远程 API | **是** | 发送提取条款 + 命中的企业红线规则（含 `company_status`、`redline_rule`） |
| Agent 3 文书生成 | 远程 API | **是** | 仅 Web 模式；发送审核结果，流式返回 Markdown |
| CSV / Markdown 报告 | 本地 | 否 | 由操作人员自行保管与清理 |

**出网结论**：

- 真实审核模式需要访问 `DEEPSEEK_BASE_URL` 指定的 API 端点，默认是 `https://api.deepseek.com:443`（HTTPS）。如客户改为内部网关/代理地址，需把对应主机与端口加入出口白名单。
- 项目代码显式发起的业务出网请求是 OpenAI SDK 对上述端点的请求；`--dry_run` 不发任何 LLM 请求。
- **发送范围包括招标文件正文以及命中的企业内部红线规则**。请信息安全与法务确认：拟发送的招标文件密级、红线库中是否包含不宜外发的内容、API 侧数据留存与使用条款是否满足客户要求。项目代码本身不控制 API 侧的数据留存策略。
- 批量脚本对异常信息做了脱敏：会遮蔽当前 API Key 及形如 `sk-...` 的片段，不向终端或 CSV 打印密钥。请勿在工单、截图或聊天记录中粘贴密钥。

### 1.4 关键运行参数

| 参数/行为 | 当前真实值 | 来源 |
| --- | --- | --- |
| OpenAI 兼容客户端超时 | `120.0` 秒 | `BiddingMultiAgentSystem.__init__` |
| Agent 1/2 结构化调用的 `max_tokens` | `8192` | `_call_json_llm` |
| 输出被截断的判定 | `finish_reason == "length"` 时抛出 `RuntimeError`，提示拆分超长文档 | `_call_json_llm` |
| JSON Mode 与低温 | 仅当模型名恰为 `deepseek-chat` 时，启用 `response_format={"type": "json_object"}` 与 `temperature=0.1` | `_call_json_llm` |
| Agent 3 流式输出 | `stream=True`；`deepseek-chat` 时 `temperature=0.3`；兼容 `reasoning_content` | `run_responder_stream` |
| Agent 2 检索召回数 | 对每条条款调用 `retrieve_for_clause(clause, top_k=5)` | `run_auditor` |
| 批量模式并发 | 无并发，逐份顺序处理 | `scripts/batch_audit.py` |

### 1.5 核心接口契约（排障与二次开发参考）

```python
parse_pdf_with_pages(file_bytes: bytes) -> Tuple[List[Dict], str]

BiddingMultiAgentSystem(
    api_key: str,
    base_url: str = "https://api.deepseek.com",
    model: str = "deepseek-chat",
)

run_extractor(formatted_pages_text: str, pages_data: List[Dict]) -> List[Dict]
run_auditor(extracted_clauses: List[Dict], retriever: KBRetriever) -> List[Dict]
run_responder_stream(audit_results: List[Dict]) -> Generator[Tuple[str, str], None, None]

KBRetriever.retrieve_for_clause(clause: Dict, top_k: int = 5) -> List[Dict]
```

**返回值要点**

- `run_extractor` 每条返回：`clause_id`、`category`、`is_mandatory_star`、`summary`、`original_quote`、`source_page`，以及本地校验追加的 `citation_verified`、`page_corrected`。
- `run_auditor` 每条返回：原始条款字段 + `risk_level`（`高危废标项` / `中危风险项` / `安全项`）、`matched_kb_id`（Pydantic 默认 `GENERAL-CHECK`）、`audit_reason`、`negotiation_point`。
- **`run_auditor` 的结果不回写 `retrieved_kb_rules`**：检索出的规则只在内部组装提示词时使用，返回结果中不包含该字段。批量脚本与二次开发代码不应读取审核结果里的 `retrieved_kb_rules`。
- 模型漏审某条款时，`run_auditor` 会补齐一条兜底结果：`risk_level="中危风险项"`、`matched_kb_id="FALLBACK-CHECK"`，并在理由中提示人工复核。批量 CSV 的“中危风险数”包含这类兜底项，并在“异常说明”中提示数量。
- `run_responder_stream` 产出 `("reasoning", 文本)` 与 `("content", 文本)` 两种二元组；批量脚本不调用它。

## 2. 环境准备

### 2.1 前置条件

- Python **3.10 及以上**（建议使用 3.11，本手册命令以 3.11 为例）。
- 已安装 Conda（Miniconda / Anaconda / Miniforge 均可），或由客户 IT 提供的等价 Conda 发行版。
- 可访问官方 PyPI 完成依赖安装；真实审核模式还需可访问 `DEEPSEEK_BASE_URL`。
- 具备项目目录读写权限；网页模式需要本机可用浏览器。
- 无需安装数据库、OCR、消息队列或容器组件。

### 2.2 创建并激活 Conda 虚拟环境

在终端依次执行（Windows 推荐使用 Anaconda Prompt，PowerShell 激活问题见第 6.1 节）：

```bash
conda create -n bidding-agent python=3.11 -y
conda activate bidding-agent
python --version
```

确认 `python --version` 输出为 3.10 以上，且提示符带有 `(bidding-agent)`。若环境中已有同名环境，可直接激活，不必重复创建。

### 2.3 安装项目依赖（官方 PyPI）

进入项目根目录后执行：

```bash
python -m pip install -r requirements.txt
```

`requirements.txt` 的真实内容为：

```text
openai>=1.50.0
pymupdf>=1.24.0
streamlit>=1.39.0
pydantic>=2.9.0
python-dotenv>=1.0.1
```

> **安装源说明**：请直接使用官方 PyPI 源安装，不要为本项目添加任何第三方/国内镜像源参数。若客户网络需要通过受控代理访问公网，请按客户 IT 的规范配置代理与证书信任，不要使用来源不明的镜像。

批量脚本只使用 Python 标准库（`csv`、`argparse`、`pathlib`、`time` 等）和上表已安装的依赖（PyMuPDF、python-dotenv 以及 `core/` 已依赖的 openai、pydantic），**不需要补装任何额外包**。

### 2.4 安装结果自检

```bash
python -m pip check
python -c "from core.pdf_parser import parse_pdf_with_pages; from core.agents import BiddingMultiAgentSystem; from core.kb_retriever import KBRetriever; from dotenv import load_dotenv; import streamlit; print('dependencies OK')"
```

预期输出包含 `dependencies OK`。执行第二条命令时，部分 PyMuPDF 版本可能向 stderr 打印 `fitz` API 的 `FutureWarning` 弃用提示；这是第三方库提示，不影响核心功能，批量脚本已对该条提示做了抑制。若出现 `ModuleNotFoundError`，请先核对当前 `python` 是否属于 `bidding-agent` 环境。

### 2.5 目录结构与工作目录约定

```text
bidding-risk-multi-agent/
├─ app.py                          Streamlit Web 入口
├─ generate_sample_pdf.py          示例 PDF 生成脚本
├─ sample_bank_tender.pdf          示例招标文件
├─ requirements.txt                运行依赖
├─ .env.example                    环境变量示例（当前为空占位文件）
├─ core/
│  ├─ __init__.py
│  ├─ pdf_parser.py                PDF 解析与页码锚点
│  ├─ agents.py                    Agent 1/2/3 与校验
│  └─ kb_retriever.py              本地红线检索
├─ kb/
│  └─ company_redlines.json        企业红线库（当前 8 条规则）
├─ scripts/
│  └─ batch_audit.py               批量审标脚本（本次新增）
├─ docs/
│  └─ PoC部署与排障手册.md          本手册（本次新增）
├─ tests/                          离线测试（不依赖真实 API）
└─ eval/                           研发评估资料（非运行依赖）
```

工作目录约定：

- **Web 模式必须在项目根目录启动**：`app.py` 使用相对路径读取 `kb/company_redlines.json`，示例按钮还会读取/生成 `sample_bank_tender.pdf`。
- 批量脚本内部按“脚本所在位置”定位项目根、`core` 包、`.env` 与 `kb/company_redlines.json`，因此可在其他工作目录调用；但 `--input_dir` 与 `--output` 的相对路径仍按**当前工作目录**解析。为避免混淆，建议统一在项目根目录执行。
- `.env` 为本地私有文件，不应提交到 Git；仓库根目录的 `.gitignore` 已包含 `.env`。

### 2.6 可选：运行现有离线测试

如果验收环境已安装 `pytest`（它不是 `requirements.txt` 中的运行依赖），可在项目根目录执行：

```bash
python -m pytest tests -q
```

现有测试对 LLM 调用做了 mock，不消耗 Token。注意：`tests/test_kb_retriever.py` 对当前 8 条规则及 `kb_id` 集合有硬编码断言；后续如按第 5 节新增红线规则，需由研发在测试维护窗口同步更新测试基线，否则该测试会失败。本次交付未改动 `tests/`。

## 3. 环境变量与密钥安全规范

### 3.1 实际使用的变量

| 变量名 | 是否必需 | 默认值/说明 | 使用位置 |
| --- | --- | --- | --- |
| `DEEPSEEK_API_KEY` | 真实审标必需 | 无默认值；缺失时 Web 报错、批量真实模式以退出码 2 结束 | `app.py`、`scripts/batch_audit.py` |
| `DEEPSEEK_BASE_URL` | 可选 | 未设置时使用 `https://api.deepseek.com`；批量脚本对空值也回退默认，Web 模式仅在未设置时取默认，因此请填写合法 URL 或删除该变量，不要留空 | `app.py`、`scripts/batch_audit.py` |

**加载顺序**：

- `app.py` 调用 `load_dotenv()`；`scripts/batch_audit.py` 显式加载项目根目录下的 `.env`。两者都不覆盖当前进程中已经存在的同名环境变量（进程环境变量优先）。
- `DEEPSEEK_API_KEY` 为空字符串时按未配置处理；真实模式会明确报错，不会带着空 Key 调用 API。
- `--dry_run` 不读取/不要求 `DEEPSEEK_API_KEY`，适合无 Token 的验收环境。

### 3.2 `.env.example` 现状与建议模板

> **现状说明**：仓库当前 `.env.example` 是空文件（没有可照抄的变量名）。经核对 `app.py` 与 `scripts/batch_audit.py`，运行期真实使用的变量就是上表的 `DEEPSEEK_API_KEY` 与 `DEEPSEEK_BASE_URL`。本次交付受约束未修改项目根目录文件；建议客户 IT 在版本库中将 `.env.example` 补充为仅含占位符的模板，真实密钥只写入不入库的 `.env`。

在项目根目录创建 `.env`（仅本机/本服务器保留）：

```dotenv
DEEPSEEK_API_KEY=<YOUR_DEEPSEEK_API_KEY>
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

说明：

- 尖括号内容必须替换为真实密钥/地址，不要把 `<YOUR_DEEPSEEK_API_KEY>` 原样留在生产环境。
- `.env` 建议保存为 UTF-8；不要在变量值前后加入多余空格或引号。
- 若使用客户内部网关，改为经信息安全批准的 HTTPS 地址；不要配置来路不明的代理地址。
- `.env.example` 中只能放占位符，严禁放真实 Key。

### 3.3 Git 与密钥安全规范

1. **严禁将真实 `.env` 或密钥提交至 Git**。现有 `.gitignore` 已包含 `.env`，交付前仍应人工确认：

   ```bash
   git status --short
   git ls-files .env
   ```

   `git ls-files .env` 正常应无任何输出。提交前请确认 `git status --short` 中只有客户批准的变更，不要误提交 `.env`、业务 CSV 或含敏感信息的日志。

2. **不要把密钥写进**源码、`requirements.txt`、`kb/company_redlines.json`、测试夹具、部署文档、工单、截图、聊天记录或 CSV 输出。
3. 如果不慎把 `.env` 提交到 Git，即使之后删除文件，历史提交中仍可能保留密钥。正确处置顺序是：立即在服务商控制台吊销并轮换密钥 → 按客户流程清理仓库历史 → 排查异常调用与额度 → 复盘。只做 `git rm --cached .env` 并不能使已泄露密钥失效。
4. 建议为 PoC、测试、生产分别使用独立的项目专用 Key，避免多人共用个人 Key；按服务商实际控制台能力设置额度告警和最小权限。
5. **轮换建议**：常规建议每 90 天轮换一次；出现人员离职/外包结束、共享电脑演示、疑似泄露、Key 被误贴到日志或聊天工具、权限范围变化时，应立即轮换。轮换后同步更新部署环境中的 `.env` 并重启 Web/批量任务。
6. **运行环境最小暴露**：`.env` 只授予运行账号读取权限。Web 侧边栏的 Key 输入框会用 `DEEPSEEK_API_KEY` 作为默认值，该值会随 Streamlit 控件数据下发到浏览器端（以密码框显示），因此请只在受控终端与可信网络演示，避免投屏、录屏、共享会话或浏览器开发者工具泄露 Key。
7. **数据最小化与留痕**：批量输出 CSV 与 Web 导出的 Markdown 可能包含招标文件原文摘录和企业红线规则，应按客户数据分类分级管理；到期按客户制度清理。API 请求体包含标书文本与命中的红线规则，外发前需按第 1.3 节完成合规确认。
8. **人工复核边界**：模型输出与红线判断用于辅助初筛，不替代商务、法务与业务负责人决策。投标文件的原文与页码由 Python 做确定性核验，但核验不通过或触发 `FALLBACK-CHECK` 的条款必须人工复核。

## 4. 两种运行模式说明

### 4.1 Web 交互看板

在项目根目录、已激活 `bidding-agent` 环境的终端执行：

```bash
streamlit run app.py
```

终端会打印本地访问地址（Streamlit 默认端口为 8501，以终端实际输出为准）。在浏览器打开后：

1. 侧边栏配置 `DeepSeek API Key`（默认回填 `DEEPSEEK_API_KEY`，可现场输入），并从 `deepseek-chat` / `deepseek-reasoner` 中选择模型；API 地址由 `DEEPSEEK_BASE_URL` 决定，不在页面中修改。
2. 上传可复制文本的 PDF，或点击示例按钮加载 `sample_bank_tender.pdf`（文件不存在时会调用 `generate_sample_pdf.py` 在工作目录生成）。
3. 点击审查后，系统依次执行 PDF 页码锚点解析、Agent 1 条款提取与页码核验、Agent 2 红线审核、Agent 3 流式文书生成，展示风险看板并提供 Markdown 报告下载。
4. 纯图片扫描件没有可用文本层时，页面会明确拦截并报错，当前版本不支持 OCR。

注意：

- Web 模式完整执行 Agent 1/2/3，会生成《技术与商务偏离表》和《投标澄清与法务修改建议函（初稿）》；批量模式只做 Agent 1/2，以换取更高吞吐。
- 修改 `kb/company_redlines.json` 后，建议重启 Streamlit 并刷新页面，确保规则重新加载。
- 页面状态保存在 Streamlit 会话中，不写入数据库；刷新/重启会话后需重新上传文件（导出文件除外）。

### 4.2 批量初筛工具（scripts/batch_audit.py）

#### 4.2.1 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--input_dir` | `.`（当前目录） | 递归扫描该目录下所有扩展名为 `.pdf` 的文件（不区分大小写），按相对路径排序后逐个处理 |
| `--output` | `batch_risk_summary.csv` | 汇总 CSV 路径；以 `utf-8-sig` 编码写入，Windows Excel 可直接双击打开；不得指向待审 PDF 文件 |
| `--model` | `deepseek-chat` | 传给 `BiddingMultiAgentSystem` 的模型名；可使用 `deepseek-reasoner`，但耗时与 Token 消耗通常更高 |
| `--dry_run` | 关闭 | 离线冒烟：只执行真实 PDF 解析、页码锚点提取/结构校验与红线库加载校验，不调用 LLM API，不需要 API Key |

查看帮助：

```bash
python scripts/batch_audit.py --help
```

#### 4.2.2 离线冒烟（无 Token 验收）

```bash
python scripts/batch_audit.py --input_dir . --output scripts/dry_run_check.csv --dry_run
```

该模式逐份完成：

- 真实读取 PDF 字节并用 `core.pdf_parser.parse_pdf_with_pages` 解析；
- 用 PyMuPDF 统计物理总页数，校验 `pages_data` 与 `formatted_text` 的页码锚点逐页一致；
- 加载 `kb/company_redlines.json` 并按第 5 节的字段规则做结构校验；
- 为每份 PDF 输出一行结构校验结果：通过为 `DRY_RUN通过`，失败为 `DRY_RUN失败` 并写明原因。

`--dry_run` **不验证** API Key、模型可用性、网络连通性或真实抽取质量，因此该模式下的条款数量/高危数量/页码核验率列留空，“建议投标决策”为 `未评估（dry-run）`。当前仓库仅有一份示例 PDF `sample_bank_tender.pdf` 时，正常应输出 1 行 `DRY_RUN通过` 且命令退出码为 0。

#### 4.2.3 真实批量审核

先按第 3 节配置 `.env`（或由部署环境注入进程环境变量），然后执行：

```bash
python scripts/batch_audit.py --input_dir "./tenders" --output "./reports/batch_risk_summary.csv"
```

指定模型：

```bash
python scripts/batch_audit.py --input_dir "./tenders" --output "./reports/batch_risk_summary.csv" --model deepseek-reasoner
```

行为说明：

- 仅运行 Agent 1（条款提取）与 Agent 2（红线审核），跳过 Agent 3 文书生成。
- 每份 PDF 依次顺序处理，不提供并发参数；每次运行会**覆盖** `--output` 指定文件。请为不同批次/日期使用不同输出文件名或自行归档。
- CSV 表头在开始处理前写入；每处理完一份 PDF 即写入并刷新该行。因此即使中途按 `Ctrl+C` 或进程异常终止，已完成的记录仍保留在 CSV 中，但该 CSV 不是完整批次结果，需补跑。
- 损坏 PDF、无文本层扫描件、单次提取/审核 API 异常、空提取结果等都会被捕获并写入对应行的“异常说明”，批处理继续处理下一份。
- 单份文件从读取到审核结束的耗时记录在“处理耗时(秒)”列，保留两位小数；不包含启动时的 KB 校验和批量启动时间。

#### 4.2.4 输出 CSV 字段

编码固定为 `utf-8-sig`（文件头含 UTF-8 BOM）。字段如下：

| 字段 | 含义 |
| --- | --- |
| `文件名` | 相对 `--input_dir` 的路径（递归子目录时会包含子目录，如 `子目录/标书.pdf`） |
| `总页数` | PDF 物理总页数（PyMuPDF 读取的文档页数） |
| `有效文本页数` | 含非空文本层的页数，即 `pages_data` 条数；无文本层页面被跳过但物理页码保留 |
| `提取条款总数` | Agent 1 返回并通过 Pydantic 校验的条款数；审核失败前未提取时为 `0` |
| `高危废标数` | `risk_level == "高危废标项"` 的条数 |
| `中危风险数` | `risk_level == "中危风险项"` 的条数；**包含** `FALLBACK-CHECK` 兜底项 |
| `安全项数` | `risk_level == "安全项"` 的条数 |
| `页码核验率` | `citation_verified is True` 的条数 ÷ 审核结果条数，保留一位小数；审核阶段失败时按已提取条款计算，未提取/未执行时为 `0.0%`，`dry_run` 留空 |
| `核心高危红线摘要` | 高危条款前 3 条，格式为 `第N页[matched_kb_id] summary`，超过 3 条追加“等共 N 项”；无高危时为 `无` |
| `中危风险摘要` | 中危条款前 3 条，格式同上；无中危时为 `无` |
| `建议投标决策` | 批量脚本的初筛建议，取值见 4.2.5 |
| `处理耗时(秒)` | 该文件处理耗时（秒） |
| `执行状态` | 真实模式：`成功` / `失败`；冒烟模式：`DRY_RUN通过` / `DRY_RUN失败` |
| `异常说明` | 正常成功且无兜底时为 `无`；失败时写明原因；触发模型漏审兜底时提示 `FALLBACK-CHECK` 数量；文本压缩为单行并截断到 600 字符以内 |
| `运行模式` | `real` 或 `dry_run` |
| `红线库规则数` | 本次启动时加载并通过结构校验的红线规则条数 |

提示：`matched_kb_id` 是模型裁决输出字段（缺省为 `GENERAL-CHECK`），不是 Python 对规则 ID 的强一致校验；它只作为排查线索，不能替代人工规则核对。

安全细节：为降低 Excel 公式注入风险，若文本单元格以 `=`、`+`、`-`、`@`、Tab 或回车开头，脚本写入 CSV 时会自动加一个单引号前缀；这属于输出防呆，不影响业务审核结论。若 `--output` 指向输入 PDF 或扩展名为 `.pdf`，脚本会在启动时拒绝并返回退出码 2，避免覆盖待审文件。

#### 4.2.5 建议投标决策与退出码

真实模式成功审核一行时，批量脚本按以下优先级给出建议：

1. 存在高危废标项 → `高危建议放弃/需澄清`；
2. 存在模型漏审兜底项（`FALLBACK-CHECK`）、无法识别的风险等级，或审核返回条数与提取条款数不一致 → `需人工复核`；
3. 仅存在中危风险项 → `中危需商务谈判`；
4. 全部为安全项 → `可正常投标`；
5. 其他情况 → `需人工复核`。

执行失败的行统一建议 `需人工复核`；`dry_run` 行建议为 `未评估（dry-run）`。该列是辅助初筛意见，不是自动放弃或自动投标的决策指令。

| 退出码 | 含义 |
| --- | --- |
| `0` | 所有发现的 PDF 均成功（`dry_run` 为全部通过）；或未发现 PDF（已生成仅含表头的 CSV） |
| `1` | 批处理完成，但至少一份 PDF 失败/未通过结构校验；CSV 仍已生成，请逐行查看“异常说明” |
| `2` | 启动配置错误：输入目录不存在或不是目录、启动时无法写 CSV、`--output` 指向 PDF、真实模式缺少 `DEEPSEEK_API_KEY`、红线库校验失败、引擎初始化失败等；输入目录错误或输出路径校验失败时不生成 CSV，其余已发现的 PDF 会写入失败行 |
| `130` | 操作员中断（`Ctrl+C`）；已完成的行已写入 CSV |

#### 4.2.6 Excel 打开与编码

脚本固定以 `utf-8-sig` 写入 CSV，Windows Excel 正常双击即可直接显示中文。若仍出现乱码，请确认打开的是本次生成的新文件，并通过“数据 → 从文本/CSV”手动选择 UTF-8 导入；不要用旧版本的 CSV 覆盖判断。CSV 为过程汇总，不包含 Agent 3 的偏离表与澄清函正文；需要正式文书时，对高风险文件在 Web 模式单独复核生成。

### 4.3 两种模式对比

| 能力 | Web 交互看板 | 批量初筛 CLI |
| --- | --- | --- |
| 入口 | `streamlit run app.py` | `python scripts/batch_audit.py` |
| PDF 解析/页码锚点 | 是 | 是 |
| Agent 1 条款提取 | 是 | 是 |
| Agent 2 红线审核 | 是 | 是 |
| Agent 3 偏离表/澄清函 | 是（流式） | **否**（有意跳过） |
| 结果载体 | 页面 + Markdown 下载 | CSV（`utf-8-sig`） |
| 离线冒烟（无 Token） | 不支持；解析后会因缺少 API Key 拦截 | 支持 `--dry_run` |
| 单文件异常 | 页面报错并停止本次流水线 | 记录该行并继续下一份 |
| 多文件处理 | 需逐份操作 | 递归扫描、顺序批处理 |

## 5. 企业私有红线库（kb/company_redlines.json）维护指南

### 5.1 文件位置与加载时机

- 路径：项目根目录下 `kb/company_redlines.json`。
- `core/kb_retriever.py` 的 `KBRetriever` 在初始化时读取该文件；`app.py` 每次 Streamlit 重跑会重新创建 `KBRetriever`，批量脚本每次启动时加载一次。修改后建议重启对应服务并刷新页面。
- 文件必须是合法 JSON，编码为 **UTF-8 且不带 BOM**（`KBRetriever` 使用 `encoding="utf-8"` 读取）。顶层为 JSON 数组，每个元素是一条规则对象。
- 当前仓库共 8 条规则：硬性资质门槛 3 条、付款与账期条款 2 条、违约与赔偿责任 2 条、交付时间与验收死线 1 条。规则数量由文件内容动态决定，代码不写死为 8；但现有测试 `tests/test_kb_retriever.py` 有“8 条 + 固定 `kb_id` 集合”的断言，新增/删除规则后要在测试维护窗口同步更新测试。

### 5.2 单条规则字段说明

```json
{
  "kb_id": "KB-QUAL-01",
  "category": "硬性资质门槛",
  "topic": "软件成熟度认证（CMMI）",
  "company_status": "我方目前仅持有 CMMI 3级认证，尚未取得 CMMI 4级或 5级认证。",
  "redline_rule": "凡招标文件将 CMMI 4级或 CMMI 5级列为实质性要求（★条款）且不接受偏离的，直接判定为【高危废标项】。",
  "keywords": ["CMMI", "软件能力成熟度", "资质", "认证"]
}
```

上例是仓库中真实存在的 `KB-QUAL-01`，用于说明结构。各字段要求：

| 字段 | 类型 | 作用与填写要求 |
| --- | --- | --- |
| `kb_id` | 字符串，必填 | 规则唯一标识，建议采用 `KB-<类别缩写>-<序号>`（如 `KB-QUAL-01`）；同一 JSON 内不可重复。批量冒烟校验会检查重复；它会被模型在 `matched_kb_id` 中引用 |
| `category` | 字符串，必填 | 必须严格等于以下 4 个值之一：`硬性资质门槛`、`付款与账期条款`、`违约与赔偿责任`、`交付时间与验收死线`。它与 `core/agents.py` 中 `ExtractedClause.category` 的枚举一致；写成其他值会导致同类别路由不命中，且批量冒烟校验会报错。**仅改 JSON 不能新增风控类别**，需要改动核心 Schema 与测试，属于研发变更 |
| `topic` | 字符串，必填 | 规则主题/短标题，用于 Web 侧边栏展示与人工识别，不参与关键词打分 |
| `company_status` | 字符串，必填 | 我方真实能力、资质、商务/法务底线；模型据此判断是否满足。应量化、可核验、由业务/法务确认，避免与 `redline_rule` 自相矛盾 |
| `redline_rule` | 字符串，必填 | 明确触发条件、例外情形与对应风险等级（高危废标项/中危风险项/安全项）。它是给模型的风控口径，不是本地确定性规则引擎；没有“写进 JSON 就由代码强制判级”的机制 |
| `keywords` | 字符串数组，必填 | 用于对 `summary + original_quote` 做小写子串命中；每命中一个关键词加 3 分（大小写不敏感）。建议使用具体、可区分的同义词/缩写/常见写法；避免过泛单字（如“的”“标”），否则容易跨类别误召回。空数组合法但只能依赖同类别 10 分保底命中，不推荐 |

批量脚本的冒烟校验还会检查：顶层为非空数组、每条为对象、五个字符串字段非空、`category` 在允许集合内、`keywords` 为字符串数组且元素为非空字符串、`kb_id` 不重复。

### 5.3 检索与裁决逻辑（维护前必须理解）

`KBRetriever.retrieve_for_clause` 的真实逻辑：

1. 取出条款的 `category`，以及 `summary + original_quote` 的小写文本；
2. 遍历所有规则：类别完全相同加 **10 分**；`keywords` 中每个关键词若作为子串出现在查询文本中，加 **3 分**（重复关键词会重复加分，维护时避免重复）；
3. 仅保留得分大于 0 的规则，按分数降序排序；
4. 在 `run_auditor` 中每条条款取前 **5** 条（`top_k=5`）规则放入提示词。

因此：

- 它**不是**向量检索、语义检索或全文检索，只是类别路由 + 关键词子串匹配；没有同义词自动扩展，中文分词也不存在。策略必须靠经营者维护的 `keywords` 命中。
- 若新增规则的关键词过泛，可能挤占 Top-5 名额、引入误召回；过窄则可能漏召回。建议用脱敏的真实标书片段做召回验证。
- 规则是否被判定为高危/中危/安全，最终由模型结合 `company_status`、`redline_rule` 与条款文本给出；本地代码只做 Pydantic 枚举校验、原文页码核验与漏审兜底，不按 `redline_rule` 文本做规则引擎匹配。
- Agent 2 的返回结果**不含 `retrieved_kb_rules`**（这些规则只在内部发送给模型的提示词中）；不要在脚本或二次开发中依赖该字段。

### 5.4 新增/修改规则的标准流程

1. 由业务/法务/售前负责人提出规则变更，明确触发条件、例外、风险等级、关键词与生效日期。
2. 备份并编辑 `kb/company_redlines.json`：保持 UTF-8 无 BOM、合法 JSON（不能有注释、尾随逗号）；`kb_id` 唯一，`category` 使用 4 个枚举值之一。
3. 执行离线冒烟校验红线库结构：

   ```bash
   python scripts/batch_audit.py --input_dir . --output scripts/dry_run_check.csv --dry_run
   ```

   若红线库结构错误，命令会打印 `红线库加载校验失败`，退出码为 2，并为已发现的 PDF 写入失败行。
4. 启动 Web 页面，在侧边栏确认规则数量与明细已加载；规则数量应等于文件中的规则条数。
5. 准备包含新规则典型条款的脱敏测试 PDF，先跑 `--dry_run` 确认解析，再用真实模式小批量实跑，核对 `matched_kb_id`、`risk_level`、摘要与页码是否符合预期。
6. 经业务/法务确认后交付；将规则的修订记录纳入变更管理与版本控制（但不提交 `.env`、真实标书或 API Key）。
7. 如现有测试已随项目交付，按第 2.6 节提示同步维护 KB 测试基线。

规则模板（占位符仅用于说明结构，不代表当前企业真实资质；不要原样复制到生产库）：

```json
{
  "kb_id": "KB-QUAL-04",
  "category": "硬性资质门槛",
  "topic": "<规则主题>",
  "company_status": "<我方真实能力/资质缺口，尽量量化>",
  "redline_rule": "<触发条件、例外情形与对应风险等级：高危废标项/中危风险项/安全项>",
  "keywords": ["<关键词1>", "<关键词2>", "<关键词3>"]
}
```

### 5.5 维护注意事项

- **只允许授权人员修改**；建议走双人复核/变更单，记录修改原因与期望的风险等级。
- 不要在一个规则中塞入互相冲突的多个判定条件，避免模型判断不稳定；按 `topic` 拆分更利于审计。
- `company_status` 与 `redline_rule` 中的数字（比例、期限、限价、证书等级）必须与最新商务/法务底线一致；过期规则会直接误导模型。
- 新增规则后，检查同类别规则是否过多导致 Top-5 截断；必要时用更有区分度的关键词或由研发评估调整 `top_k`（属于核心变更，不在本次交付范围）。
- 不要把真实密钥、个人敏感信息或与风控无关的商业秘密写进规则库；命中的规则文本会随 Agent 2 请求发送到配置的 API 端点，见第 1.3 节。
- 批量脚本启动时若红线库缺失或结构异常，会拒绝真实审核（退出码 2），避免在没有企业红线基准的情况下给出误导性结论。Web 侧的 `KBRetriever` 在文件缺失时按核心现有逻辑会得到空规则列表，因此**上线/变更后务必通过侧边栏数量与 `--dry_run` 双重确认**。

## 6. 常见故障排障 FAQ

### 6.1 Windows PowerShell 激活 Conda 报错

**现象 A**：执行 `conda activate bidding-agent` 时提示无法加载 `conda.ps1`，因为系统禁止运行脚本。

**原因**：PowerShell 执行策略禁止加载 Conda 初始化脚本，或尚未执行 `conda init powershell`。

**处理**：

1. 优先使用开始菜单中的 **Anaconda Prompt**（命令提示符界面），在其中执行 `conda activate bidding-agent`；或用 CMD 终端激活。
2. 若坚持使用 PowerShell，经客户 IT 同意后执行（会写入当前用户的 PowerShell 配置）：

   ```powershell
   conda init powershell
   ```

   关闭并重新打开 PowerShell，再执行 `conda activate bidding-agent`。
3. 若确认是执行策略问题，由 IT 评估后为当前用户设置：

   ```powershell
   Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
   ```

   不建议用永久 `Bypass` 规避安全策略。
4. 非交互式任务可直接绕开激活步骤，由 Conda 启动环境中的 Python：

   ```powershell
   conda run -n bidding-agent python scripts/batch_audit.py --help
   ```

**验证**：`conda env list` 中能看到 `bidding-agent`；激活后提示符带 `(bidding-agent)`，`python --version` 输出 3.10+。若提示找不到 `conda` 命令，请使用 Anaconda Prompt 或由 IT 将 Conda 正确加入 PATH，不要手工拼接未知路径。

### 6.2 纯图片扫描件 PDF 被拦截

**现象**：批量 CSV 对应行 `执行状态=失败`（`dry_run` 为 `DRY_RUN失败`），异常说明为“未能提取到有效文本层（纯图片扫描件或空白 PDF）……”；Web 页面报“未能从 PDF 中提取到有效文本”。

**原因**：`core/pdf_parser.py` 只调用 PyMuPDF `get_text("text")` 读取文本层，不包含 OCR。若 PDF 每页都没有可提取文本，`pages_data` 为空列表，`formatted_text` 为空字符串，调用方按现有契约拦截。

**确认方法**：

1. 用 PDF 阅读器打开文件，尝试选中或复制正文；无法选中复制通常说明是扫描图片。
2. 或执行诊断命令（将 `tenders/example.pdf` 替换为实际相对路径；路径含空格时请使用适合终端的引号）：

   ```bash
   python -c "import pymupdf; d = pymupdf.open('tenders/example.pdf'); print('total_pages=', len(d)); print([len(p.get_text('text').strip()) for p in d]); d.close()"
   ```

   若列表中出现大量 `0`，对应页面没有文本层。

**处理**：

- 先用客户授权的 OCR 工具把扫描件转换为**可搜索文本型 PDF**，人工抽查关键页文本与页码，再重新执行批量或 Web 审核。
- 批量模式对扫描件会记录为失败并继续其他文件，不会中断整批；不要因为一行失败而反复重跑整批。
- 混合型 PDF（部分页是文本、部分是扫描图）中，没有文本层的页会被 `parse_pdf_with_pages` 跳过，但物理页码不会重排；“总页数”与“有效文本页数”的差异可用于发现这种情况。被跳过页面上的风险条款不会被审查，重要文件建议先对空白/扫描页做 OCR。
- 不要通过改扩展名、手工拼造文本等方式绕过；这会破坏页码溯源。

### 6.3 超长标书触发 max_tokens 截断

**现象**：Web 页面或 CSV 行的“异常说明”出现 `模型输出超出 max_tokens 被截断，建议拆分超长文档后再审查。`，或出现 `条款提取阶段失败` / `红线审核阶段失败`；退出码可能为 1。

**原因**：`core/agents.py` 的 `_call_json_llm` 对 Agent 1/2 的结构化调用固定设置 `max_tokens=8192`。模型输出达到上限时 `finish_reason == "length"`，代码主动抛出上述 `RuntimeError`。这不是网络断开，而是模型**输出**额度被截断；条款数量多、条款描述长时更易发生。

**处理**：

1. 批量模式会把该文件计为失败行，其余文件继续；在“异常说明”中确认是 `条款提取阶段失败` 还是 `红线审核阶段失败`。
2. 在 PDF 工具中按章节或页码范围把标书拆成多个较小 PDF 分卷，分卷后分别放入输入目录重新批量处理。
3. **注意页码映射**：拆分后的 PDF 页码从新文件的第 1 页重新开始。请维护一份“分卷 → 原标书起始页”的对照表，最终回溯原文时按偏移量换算。
4. 若拆分后仍失败，可先缩小每卷页数/将无条款的附件、图片目录移除后再试；同时确认异常不是 `APITimeoutError`（见 6.4）。
5. 临时提高 `max_tokens`、改成分段抽取或让 Agent 2 按批审核，均需修改 `core/agents.py`，属于 V1 核心变更，不在本次交付范围；应由研发按变更评审、回归测试与客户批准后实施，不要在现场直接改核心文件。

### 6.4 API 网络超时或连接异常

**现象**：CSV 行 `执行状态=失败`，异常说明为 `条款提取阶段失败：APITimeoutError...` 或 `APIConnectionError...`；或 Web 页面报“流水线执行异常”。若为鉴权错误，则可能是 `AuthenticationError`/HTTP 401；若为限流，可能是 `RateLimitError`/HTTP 429。

**原因与排查顺序**：

1. **先确认是否为业务网络/出口问题**：默认端点为 `https://api.deepseek.com:443`；若设置了 `DEEPSEEK_BASE_URL`，则应按该地址的主机和端口检查。在 Windows PowerShell 中可执行（自定义地址时替换主机名/端口）：

   ```powershell
   Test-NetConnection api.deepseek.com -Port 443
   ```

   若 `TcpTestSucceeded` 为 False，请联系客户网络/安全团队放通出口、DNS 与 TLS 检查。
2. **检查代理与证书**：企业通过代理出网时，按 IT 规范配置代理与受信任证书链；不要在未确认的代理上传输标书与红线库内容。批量脚本与 Web 共用 OpenAI SDK 客户端，客户端超时固定为 120 秒。
3. **区分 Key 与额度问题**：401/403 多为 Key 错误、被吊销、与当前端点不匹配；429 多为限流/额度问题。不要在日志中打印 Key；需要核对时，在服务商控制台检查 Key 状态与额度。
4. **单文件失败不中断整批**：批处理会继续后续文件。网络恢复后，把失败文件单独复制到新目录重跑并换一个输出文件名，或重新跑整批；批量每次运行会覆盖同名 CSV。
5. **耗时评估**：每份 PDF 正常至少 2 次串行 LLM 请求，且客户端为 120 秒超时；大文件或网络拥塞时整批耗时较长。当前批量脚本没有超时参数、没有并发开关，请避免为追求速度而并发多开进程导致 429 或本机资源竞争。若需调整客户端超时或增加并发控制，应走核心代码变更流程。

### 6.5 PyCharm 直接裸跑 app.py 报 missing ScriptRunContext

**现象**：在 PyCharm 里对 `app.py` 直接点击 Run/Debug，控制台出现 `missing ScriptRunContext!` 或类似警告/报错，浏览器没有正常的 Streamlit 看板，控件不工作。

**原因**：`app.py` 是 Streamlit 应用，必须由 Streamlit 运行时托管；用普通 Python 解释器直接运行脚本不会启动 Streamlit 服务，`st.*` 调用缺少运行上下文。

**处理**：

1. 最简单的做法：在 PyCharm 的 Terminal 中，确认虚拟环境为 `bidding-agent`（提示符带 `(bidding-agent)`），在项目根目录执行：

   ```bash
   streamlit run app.py
   ```

2. 或配置 PyCharm 运行项（不要选择直接运行 `app.py` 的普通 Python 脚本配置）：
   - 类型：Python 配置中的 **Module name**（模块方式）；
   - Module name 填：`streamlit`；
   - Parameters 填：`run app.py`；
   - Working directory：项目根目录；
   - Python interpreter：选择 `bidding-agent` 对应的解释器。

   等价命令是 `python -m streamlit run app.py`。
3. 以终端打印的 Local URL 在浏览器打开；若端口被占用，按 Streamlit 提示处理或关闭占用端口的进程。
4. 该问题只针对 Web 的启动方式；`python scripts/batch_audit.py ...` 是普通命令行脚本，可以在 PyCharm 的 Terminal 或普通 Python 配置中直接运行。

### 6.6 其他现场速查

| 现象 | 排查/处理 |
| --- | --- |
| `ModuleNotFoundError: No module named 'streamlit'/'openai'/'fitz'` | 当前 `python` 不是 `bidding-agent` 环境中的解释器。重新 `conda activate bidding-agent`，或在 PyCharm 中切换解释器，再执行 `python -m pip install -r requirements.txt` |
| `启动失败：未配置 DEEPSEEK_API_KEY...`（批量，退出码 2） | 真实模式缺少 Key。检查项目根目录 `.env` 是否存在、变量名是否为 `DEEPSEEK_API_KEY`；或先用 `--dry_run` 完成无 Token 验收。不要回显或粘贴真实 Key |
| `启动失败：--input_dir 不存在/不是文件夹` | 检查 `--input_dir` 路径。相对路径按当前工作目录解析；建议在项目根目录或使用明确的目录路径执行 |
| `启动失败：红线库加载校验失败...` / 批量退出码 2 | 按第 5 节检查 JSON 语法、UTF-8 无 BOM、必填字段、`category` 枚举、`keywords` 数组与 `kb_id` 唯一性；修复后重跑 `--dry_run` |
| CSV 在 Excel 中乱码 | 确认是脚本新生成的 `utf-8-sig` 文件；如仍异常，用 Excel“数据 → 从文本/CSV”手动指定 UTF-8 导入。不要用记事本另存为 ANSI 后再双击 |
| 批量 CSV 被覆盖 | 每次运行都会覆盖同名 `--output`。为每批次指定不同文件名或先归档；部分中断的 CSV 只包含已完成行 |
| 批量某行失败但其他行成功 | 查看该行“异常说明”，按 6.2/6.3/6.4 处理；修复后仅对失败文件补跑即可 |
| 做了红线库修改但结果未变化 | 确认修改的是项目根目录 `kb/company_redlines.json`、文件为合法 UTF-8 JSON；重启 Streamlit 并刷新页面，或重新执行批量脚本；检查规则是否被类别/关键词命中进入 Top-5 |
| `fitz` 的 `FutureWarning` 弃用提示 | 来自第三方 PyMuPDF 的导入提示，不影响运行；批量脚本已抑制该提示。若核心自检时出现可忽略 |

## 附录 A 交付验收清单

### A.1 批量脚本离线验收

在项目根目录依次执行：

```bash
python scripts/batch_audit.py --help
python scripts/batch_audit.py --input_dir . --output scripts/dry_run_check.csv --dry_run
```

验收要点：

- 第 1 条命令退出码为 0，中文帮助可读，参数包含 `--input_dir`、`--output`、`--model`、`--dry_run`。
- 第 2 条命令无需 API Key；当前仓库只有 `sample_bank_tender.pdf` 一份 PDF 时，应看到它 `DRY_RUN通过`，命令退出码为 0。若项目目录中还存在损坏/扫描件/空白 PDF，可能出现 `DRY_RUN失败` 行且退出码为 1，这是逐文件容错的预期行为，按“异常说明”处理即可。
- 打开 `scripts/dry_run_check.csv`：应为 UTF-8 BOM（`utf-8-sig`），中文正常；`sample_bank_tender.pdf` 行显示 `运行模式=dry_run`、`红线库规则数=8`（以当前 KB 文件实际条数为准），条款/风险数量列留空、建议投标决策为 `未评估（dry-run）`。
- 验收中不应出现 Traceback、依赖缺失或 API 调用（`--dry_run` 无需 Token）。

> **关于测试 CSV**：`scripts/dry_run_check.csv` 是本次验收生成的临时验收产物，不是业务数据，也不是项目运行必需的配置。建议验收确认后删除，或由客户纳入本地忽略规则，**不要提交到 Git**（本次交付未修改 `.gitignore`，默认不会被忽略）。同样，真实模式生成的 `batch_risk_summary.csv` 及任何真实标书文件应按客户数据管理制度归档或清理，不要提交到代码仓库。

### A.2 真实模式小流量验收（可选）

完成 `.env` 配置且确认出口可达后，可在项目根目录用示例文件执行一次真实批量审核，并检查：

- 命令退出码为 0（若目录内只有可解析文件），CSV 出现 `执行状态=成功`；
- 条款数、风险计数、页码核验率、摘要符合预期；
- `.env` 未被 `git status` 纳入版本控制；终端和 CSV 中无 API Key 明文。

### A.3 Web 验收

```bash
streamlit run app.py
```

在浏览器中打开终端给出的地址，上传文本型 PDF 或点击示例按钮，确认 Agent 1/2 看板与 Agent 3 文书生成、Markdown 导出正常；纯图片扫描件被明确拦截。若只需验证页面安装，不设置 API Key 时点击示例/上传会被提示需要 Key，这是预期行为。

### A.4 安全检查

- [ ] `.env` 未被 Git 跟踪；`.env.example` 中只有占位符（如已补充）。
- [ ] API 出口白名单、代理与 TLS 策略已按第 1.3 节确认。
- [ ] 招标文件、红线库与导出报告的密级、留存和清理已由客户确认。
- [ ] 已向业务/法务说明：模型裁决是初筛建议，`FALLBACK-CHECK`、核验未通过及高危条款须人工复核。
- [ ] 现有测试如需运行，已在安装了 `pytest` 的环境中执行（不属于运行依赖）。

## 附录 B 交付文件与变更边界

| 路径 | 状态 | 说明 |
| --- | --- | --- |
| `scripts/batch_audit.py` | 新增 | 批量审标 CLI，含正常模式、`--dry_run`、逐文件容错与 CSV 汇总 |
| `docs/PoC部署与排障手册.md` | 新增 | 本手册 |
| `scripts/dry_run_check.csv` | 验收产物（可清理） | 由验收命令生成，不建议提交 Git 或作为长期业务文件 |
| `app.py` | 未改动 | V1 Web 看板 |
| `core/` | 未改动 | V1 解析、Agent、检索核心 |
| `kb/company_redlines.json` | 未改动 | 企业红线库 |
| `tests/` | 未改动 | 现有离线测试 |

客户 IT 现场排障时，建议先保存以下三份材料以便定位：`python --version` 与 `conda env list` 输出、失败行“异常说明”原文、以及（脱敏后的）`scripts/dry_run_check.csv` 对应行。**不要在工单或截图中包含 API Key 或未脱敏的招标文件正文。**
