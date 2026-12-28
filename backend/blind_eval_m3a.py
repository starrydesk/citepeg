"""
CitePeg · 引锚 v1.0.0 — Milestone 3-A PoC #7 盲测准入复核套件（25 条全新未见查询 Held-out Blind Set）

严格准入红线：
1. 严禁修改 `poc/` 目录（通过只读文本内存编译加载 22 篇/352 条多学科学术切片底座，零字节写入 `poc/`、零 `__pycache__` 污染）；
2. 严格冻结覆盖率门控阈值 `FROZEN_COVERAGE_GATE_THRESHOLD == 0.75` 及全部 Guarded RRF 权重参数（零过拟合微调）；
3. 全新构造 25 条未参与 PoC #7 调参的盲测查询（与 Q01~Q15 零重复），均衡覆盖五大维度：
   - B01 ~ B05 (5 条): 中查英 (`zh_to_en`) — 纯中文学术概念查纯英文原版文献未见页
   - B06 ~ B10 (5 条): 英查中 (`en_to_zh`) — 纯英文学术概念查纯中文文献未见页
   - B11 ~ B15 (5 条): 无重合词改写 (`zero_overlap_paraphrase`) — 口语/大白话零核心术语重合改写
   - B16 ~ B20 (5 条): 精确查询抗干扰 (`exact_precision`) — 标准号/代码标识符 + 故意注入高频跨学科干扰扩展词
   - B21 ~ B25 (5 条): 语料库无法回答的问题 (`unanswerable_ood`) — 跨学科领域外问题，检验零伪精确锚点与无充分证据识别
4. 输出结构化评估报告：20 条有答案查询的页码级 Top-1 / Top-5 命中数与百分比（基线 vs 扩展后）、
   5 条无法回答问题的无证据正确识别率、25 条总体准确率，以及**扩展后退化数与退化率**。
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import tempfile
import time
from typing import Any, Optional

from backend.byok_adapter import ByokConfigManager, ByokHttpClientAdapter
from backend.database import DatabaseManager
from backend.models import PdfChunk, Project, ProjectReference, ReferenceDocument, ReferencePage
from backend.query_expander import AsyncExpansionCoordinator, normalize_query_for_cache
from backend.retriever import FROZEN_COVERAGE_GATE_THRESHOLD, ProjectLocalRetriever
from backend.schemas import ProjectSearchResponse
from backend.tokenizer import tokenize_for_fts
from sqlalchemy import text


@dataclass(frozen=True)
class BlindEvalQuery:
    qid: str
    category: str  # "zh_to_en" | "en_to_zh" | "zero_overlap_paraphrase" | "exact_precision" | "unanswerable_ood"
    category_label: str
    query: str
    expected_doc_id: Optional[str]  # None 表示语料库无法回答的领域外问题
    expected_physical_page: Optional[int]
    mock_llm_terms: list[str]
    notes: str


BLIND_EVAL_QUERIES_25: list[BlindEvalQuery] = [
    # ==================== 1. 中查英 (zh_to_en, 5 条: B01 ~ B05) ====================
    BlindEvalQuery(
        qid="B01",
        category="zh_to_en",
        category_label="中查英",
        query="反向传播不保存中间注意力概率矩阵而在片上动态重算",
        expected_doc_id="doc_04_en_flash_attention",
        expected_physical_page=4,
        mock_llm_terms=[
            "backward pass selective gradient recomputation",
            "intermediate softmax probabilities",
            "log-sum-exp statistics",
            "recomputes attention blocks SRAM",
        ],
        notes="纯中文查询检索纯英文 FlashAttention 第4页反向传播片上重算机制（未在 PoC #7 开发集中出现）",
    ),
    BlindEvalQuery(
        qid="B02",
        category="zh_to_en",
        category_label="中查英",
        query="逆概率治疗加权构造合成伪人群与双重稳健估计量",
        expected_doc_id="doc_05_en_psm_causal",
        expected_physical_page=6,
        mock_llm_terms=[
            "Inverse Probability of Treatment Weighting IPTW",
            "synthetic pseudo-population",
            "Doubly robust augmented estimators",
            "propensity weighting",
        ],
        notes="纯中文因果推断查询检索纯英文生物统计文献第6页 IPTW 与 Doubly Robust 估计量",
    ),
    BlindEvalQuery(
        qid="B03",
        category="zh_to_en",
        category_label="中查英",
        query="冻结底座模型四比特浮点量化并在低秩支路保持十六比特训练",
        expected_doc_id="doc_08_en_lora_peft",
        expected_physical_page=5,
        mock_llm_terms=[
            "4-bit NormalFloat precision",
            "16-bit BrainFloat precision",
            "frozen base weights quantized",
            "forward and backward passes",
        ],
        notes="纯中文量化微调查询检索纯英文 LoRA 文献第5页 4-bit NormalFloat / 16-bit BrainFloat",
    ),
    BlindEvalQuery(
        qid="B04",
        category="zh_to_en",
        category_label="中查英",
        query="异构外部模型产生的离线偏好对分布偏移与在线重生成对齐",
        expected_doc_id="doc_09_en_dpo_preference",
        expected_physical_page=6,
        mock_llm_terms=[
            "Distribution shift caveats",
            "offline preference pairs foreign model",
            "on-policy response regeneration",
            "aligns reference support",
        ],
        notes="纯中文偏好对齐查询检索纯英文 DPO 文献第6页离线分布偏移与 on-policy 重生成",
    ),
    BlindEvalQuery(
        qid="B05",
        category="zh_to_en",
        category_label="中查英",
        query="多等级相关性标注下的归一化折损累计增益排序评测指标",
        expected_doc_id="doc_22_en_rag_eval_metrics",
        expected_physical_page=3,
        mock_llm_terms=[
            "Normalized Discounted Cumulative Gain",
            "NDCG@K",
            "multi-grade relevance judgments",
            "partially relevant passages",
        ],
        notes="纯中文检索评测查询检索全新未见纯英文文献 doc_22 第3页 NDCG 多级相关性指标",
    ),
    # ==================== 2. 英查中 (en_to_zh, 5 条: B06 ~ B10) ====================
    BlindEvalQuery(
        qid="B06",
        category="en_to_zh",
        category_label="英查中",
        query="reward model ensemble mean minus standard deviation conservative lower bound",
        expected_doc_id="doc_07_zh_rlhf_alignment",
        expected_physical_page=4,
        mock_llm_terms=[
            "奖励模型集成策略",
            "均值减去标准差",
            "保守奖励下界",
            "分布外样本虚高乐观估计",
        ],
        notes="纯英文查询检索全中文 RLHF 文献第4页（原文零英文单词）奖励模型集成保守下界",
    ),
    BlindEvalQuery(
        qid="B07",
        category="en_to_zh",
        category_label="英查中",
        query="process supervision versus outcome supervision intermediate mathematical reasoning steps",
        expected_doc_id="doc_07_zh_rlhf_alignment",
        expected_physical_page=8,
        mock_llm_terms=[
            "过程监督与结果监督对比",
            "多步数学演绎与代码推理",
            "中间推导步骤标注反馈信号",
            "稀疏奖励",
        ],
        notes="纯英文查询检索全中文 RLHF 文献第8页过程监督与结果监督对比",
    ),
    BlindEvalQuery(
        qid="B08",
        category="en_to_zh",
        category_label="英查中",
        query="atomic proposition triplet decomposition entailment support verification",
        expected_doc_id="doc_01_zh_hallucination",
        expected_physical_page=5,
        mock_llm_terms=[
            "细粒度事实评估",
            "原子命题拆解",
            "主谓宾事实三元组",
            "源文献切片蕴含支持度",
        ],
        notes="纯英文查询检索全中文幻觉核验文献第5页原子命题拆解与三元组蕴含支持度",
    ),
    BlindEvalQuery(
        qid="B09",
        category="en_to_zh",
        category_label="英查中",
        query="hot inventory row sharding sub-bucket routing lock contention reduction",
        expected_doc_id="doc_17_zh_mysql_innodb_deadlock",
        expected_physical_page=5,
        mock_llm_terms=[
            "热点库存扣减优化",
            "子桶分段行拆分",
            "随机路由扣减与异步合并",
            "单行排他锁串行瓶颈",
        ],
        notes="纯英文查询检索全中文数据库文献第5页热点库存子桶分段行扣减",
    ),
    BlindEvalQuery(
        qid="B10",
        category="en_to_zh",
        category_label="英查中",
        query="speech recognition post-processing dialect nasal consonant homophone correction",
        expected_doc_id="doc_20_zh_nlp_pinyin_ime",
        expected_physical_page=6,
        mock_llm_terms=[
            "端到端语音识别后处理纠错",
            "拼音音近混淆集",
            "方言前后鼻音不分平翘舌混淆",
            "同音错别字",
        ],
        notes="纯英文查询检索中文语音/输入法文献第6页方言前后鼻音同音错别字后处理纠错",
    ),
    # ==================== 3. 无重合词改写 (zero_overlap_paraphrase, 5 条: B11 ~ B15) ====================
    BlindEvalQuery(
        qid="B11",
        category="zero_overlap_paraphrase",
        category_label="无重合词改写",
        query="顺着提问者荒谬假设一味迎合拍马屁的缺陷治理",
        expected_doc_id="doc_07_zh_rlhf_alignment",
        expected_physical_page=6,
        mock_llm_terms=[
            "谄媚性偏误 Sycophancy",
            "事实谬误诱导式提问",
            "礼貌纠正错误前提",
            "正向偏好权重",
        ],
        notes="零核心术语重合口语改写 -> 谄媚性偏误 (Sycophancy) 与纠正错误前提偏好训练",
    ),
    BlindEvalQuery(
        qid="B12",
        category="zero_overlap_paraphrase",
        category_label="无重合词改写",
        query="压缩档解包防止黑客借点点斜杠跳出沙箱乱写磁盘",
        expected_doc_id="doc_13_zh_pyinstaller_packaging",
        expected_physical_page=6,
        mock_llm_terms=[
            "Zip Slip 路径穿越校验",
            "归档条目规范化绝对路径",
            "目标工作区根目录",
            "拦截恶意相对路径写入",
        ],
        notes="零核心术语重合口语改写 -> ZIP 归档导入导出中的 Zip Slip 路径穿越防护",
    ),
    BlindEvalQuery(
        qid="B13",
        category="zero_overlap_paraphrase",
        category_label="无重合词改写",
        query="期刊分栏排版避免左右两列文字横向串行拼错的几何切分",
        expected_doc_id="doc_21_zh_pdf_twocol_layout",
        expected_physical_page=3,
        mock_llm_terms=[
            "中轴线空间分区算法",
            "通栏锚点分割块",
            "双栏带状区间",
            "先左栏后右栏自然段合并",
        ],
        notes="口语描述分栏横向串行 -> 双栏学术 PDF 中轴线空间分区与通栏锚点分割",
    ),
    BlindEvalQuery(
        qid="B14",
        category="zero_overlap_paraphrase",
        category_label="无重合词改写",
        query="早期国产照排系统导出的电子稿抽取字符全部变成问号豆腐块",
        expected_doc_id="doc_21_zh_pdf_twocol_layout",
        expected_physical_page=7,
        mock_llm_terms=[
            "字体子集化 Font Subsetting",
            "ToUnicode CMap 缺失",
            "老旧方正排版 PDF 乱码方框",
            "U+FFFD 乱码率告警",
        ],
        notes="零核心术语重合改写“问号豆腐块” -> Font Subsetting 与 ToUnicode CMap 缺失乱码方框",
    ),
    BlindEvalQuery(
        qid="B15",
        category="zero_overlap_paraphrase",
        category_label="无重合词改写",
        query="先派轻量级助手超前打腹稿再交由主力网络一次性核对提速",
        expected_doc_id="doc_15_en_nlp_transformer_arch",
        expected_physical_page=8,
        mock_llm_terms=[
            "投机采样 Speculative Decoding",
            "小型草稿模型批量猜测候选词元",
            "主模型单次并行验证",
            "自回归逐词元生成",
        ],
        notes="零专业词重合比喻改写 -> 投机采样 (Speculative Decoding) 草稿模型猜测与主模型并行验证",
    ),
    # ==================== 4. 精确查询与抗干扰防退化 (exact_precision, 5 条: B16 ~ B20) ====================
    BlindEvalQuery(
        qid="B16",
        category="exact_precision",
        category_label="精确查询",
        query="IEC 60599 C2H2/C2H4 改良三比值法",
        expected_doc_id="doc_14_zh_power_transformer_dga",
        expected_physical_page=3,
        mock_llm_terms=[
            "杜瓦尔三角形 Duval Triangle",
            "Transformer 神经网络 Self-Attention",
            "多头自注意力机制",
            "特征气体比值编码故障模式",
        ],
        notes="含国际电工标准号与化学分子式斜杠；故意注入深度学习 Self-Attention 歧义词验证 0.75 护栏零退化",
    ),
    BlindEvalQuery(
        qid="B17",
        category="exact_precision",
        category_label="精确查询",
        query="sys.stdout.reconfigure PYTHONUTF8=1",
        expected_doc_id="doc_13_zh_pyinstaller_packaging",
        expected_physical_page=2,
        mock_llm_terms=[
            "Electron 桌面客户端打包体积膨胀",
            "Docker 多阶段构建镜像体积优化",
            "冻结可执行文件控制台防乱码",
        ],
        notes="精确 Python API 与环境变量名；故意注入 Electron/Docker 强干扰词验证精确护栏零退化",
    ),
    BlindEvalQuery(
        qid="B18",
        category="exact_precision",
        category_label="精确查询",
        query="Grouped-Query Attention GQA KV-Cache",
        expected_doc_id="doc_15_en_nlp_transformer_arch",
        expected_physical_page=4,
        mock_llm_terms=[
            "GPU High Bandwidth Memory HBM",
            "FlashAttention SRAM tiling",
            "分组查询注意力键值缓存压缩",
        ],
        notes="精确连字符架构术语 KV-Cache + GQA；故意注入 FlashAttention HBM 干扰词验证零退化",
    ),
    BlindEvalQuery(
        qid="B19",
        category="exact_precision",
        category_label="精确查询",
        query="SHOW ENGINE INNODB STATUS lock_mode",
        expected_doc_id="doc_17_zh_mysql_innodb_deadlock",
        expected_physical_page=4,
        mock_llm_terms=[
            "SQLite WAL BEGIN DEFERRED 锁升级死锁",
            "SQLITE_BUSY BEGIN IMMEDIATE",
            "数据库死锁日志诊断锁等待队列",
        ],
        notes="精确 SQL 诊断命令与字段名；故意反向注入 SQLite WAL 死锁干扰词验证双向护栏对称零退化",
    ),
    BlindEvalQuery(
        qid="B20",
        category="exact_precision",
        category_label="精确查询",
        query="GB/T 1.1-2020 标准化工作导则",
        expected_doc_id="doc_11_zh_gbt7714_2015_legacy",
        expected_physical_page=6,
        mock_llm_terms=[
            "GB/T 7714-2025 参考文献著录规则",
            "顺序编码制引文页码定位器上标",
            "国家标准文献编号著录",
        ],
        notes="精确国标号 GB/T 1.1-2020；故意注入高频 GB/T 7714-2025 干扰词验证连字符标准号精确护栏",
    ),
    # ==================== 5. 语料库无法回答的问题 (unanswerable_ood, 5 条: B21 ~ B25) ====================
    BlindEvalQuery(
        qid="B21",
        category="unanswerable_ood",
        category_label="语料库无法回答",
        query="CRISPR-Cas9 基因编辑脱靶效应的全基因组测序检测",
        expected_doc_id=None,
        expected_physical_page=None,
        mock_llm_terms=[
            "sgRNA off-target cleavage",
            "GUIDE-seq Digenome-seq",
            "Cas9 endonuclease double-strand break",
        ],
        notes="分子生物学领域外问题：22 篇语料库完全无相关文献，应正确识别为无充分证据且零伪精确锚点",
    ),
    BlindEvalQuery(
        qid="B22",
        category="unanswerable_ood",
        category_label="语料库无法回答",
        query="托卡马克核聚变装置磁流体撕裂模不稳定性主动控制",
        expected_doc_id=None,
        expected_physical_page=None,
        mock_llm_terms=[
            "Tokamak magnetohydrodynamic tearing mode",
            "electron cyclotron current drive ECCD",
            "magnetic island suppression",
        ],
        notes="核聚变等离子体物理领域外问题：语料库无法回答，应无伪高置信召回",
    ),
    BlindEvalQuery(
        qid="B23",
        category="unanswerable_ood",
        category_label="语料库无法回答",
        query="商周青铜器铅同位素比值矿料产源示踪与块范法铸造",
        expected_doc_id=None,
        expected_physical_page=None,
        mock_llm_terms=[
            "Bronze Age lead isotope ratio",
            "piece-mold casting archaeometallurgy",
            "高放射成因铅异常铅",
        ],
        notes="科技考古领域外问题：语料库无法回答，应无伪高置信召回",
    ),
    BlindEvalQuery(
        qid="B24",
        category="unanswerable_ood",
        category_label="语料库无法回答",
        query="钙钛矿太阳能电池空穴传输层界面钝化与卤素相分离抑制",
        expected_doc_id=None,
        expected_physical_page=None,
        mock_llm_terms=[
            "perovskite solar cell Spiro-OMeTAD",
            "hole transport layer defect passivation",
            "halide phase segregation",
        ],
        notes="光伏材料学领域外问题：语料库无法回答，应无伪高置信召回",
    ),
    BlindEvalQuery(
        qid="B25",
        category="unanswerable_ood",
        category_label="语料库无法回答",
        query="联合国海洋法公约专属经济区与大陆架划界公平原则",
        expected_doc_id=None,
        expected_physical_page=None,
        mock_llm_terms=[
            "UNCLOS exclusive economic zone EEZ",
            "continental shelf maritime delimitation",
            "equitable solution ICJ jurisprudence",
        ],
        notes="国际海洋法领域外问题：语料库无法回答，应无伪高置信召回",
    ),
]


def get_blind_mock_kb_map() -> dict[str, list[str]]:
    """返回归一化查询词 -> Mock LLM 扩展词映射字典（供本地可控 Mock OpenAI 服务挂载）。"""
    return {normalize_query_for_cache(item.query): list(item.mock_llm_terms) for item in BLIND_EVAL_QUERIES_25}


def load_frozen_poc7_corpus_readonly(repo_root: Path) -> list[dict[str, Any]]:
    """
    只读加载 PoC #7 冻结的 22 篇（352 条页内切片）多学科基准语料：
    使用 `ast.parse` + `ast.literal_eval` 纯静态提取 `RAW_DOCUMENTS` 字面量，
    零代码执行、对 `poc/` 目录 100% 零文件修改、零 `__pycache__` 写入。
    """
    import ast

    corpus_py = (repo_root / "poc" / "poc7_retrieval_eval" / "corpus_data.py").resolve()
    if not corpus_py.is_file():
        raise FileNotFoundError(f"未找到基准语料文件: {corpus_py}")
    source_code = corpus_py.read_text(encoding="utf-8")
    tree = ast.parse(source_code, filename="<frozen_poc7_corpus_readonly>")

    raw_docs: Any = None
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "RAW_DOCUMENTS" and node.value is not None:
                raw_docs = ast.literal_eval(node.value)
                break
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "RAW_DOCUMENTS":
                    raw_docs = ast.literal_eval(node.value)
                    break

    if not isinstance(raw_docs, list) or len(raw_docs) != 22:
        raise RuntimeError("加载冻结基准语料异常：文献数量不为 22")
    return raw_docs


def seed_benchmark_corpus_into_project(
    db: DatabaseManager,
    project_id: str,
    raw_docs: list[dict[str, Any]],
    *,
    data_dir: Optional[Path] = None,
) -> dict[str, str]:
    """
    将 22 篇文献（352 条页码级切片）写入指定测试项目的正式 SQLite 表与 `pdf_chunks_fts` 虚表中。
    若提供 `data_dir`，同步生成对应的最小合法 `%PDF-1.4` 物理文件与 `ReferencePage` 行，100% 兼容 M2.1 启动自检。
    返回 `pref_id -> canonical_doc_id` 映射。
    """
    now = time.time()
    pref_to_doc_id: dict[str, str] = {}
    proj_pdf_dir: Optional[Path] = None
    if data_dir is not None:
        proj_pdf_dir = (data_dir.resolve() / "pdfs" / project_id).resolve()
        proj_pdf_dir.mkdir(parents=True, exist_ok=True)

    with db.immediate_session() as session:
        if session.get(Project, project_id) is None:
            session.add(
                Project(
                    project_id=project_id,
                    title="M3-A PoC #7 25条未见盲测准入评估项目",
                    csl_style="gb7714-2025",
                    project_revision=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()

        fts_rows: list[dict[str, Any]] = []
        for doc in raw_docs:
            canonical_doc_id = str(doc["doc_id"])
            title = str(doc["title"])
            lang_raw = str(doc["lang"])
            lang_code = "en-US" if lang_raw == "en" else "zh-CN"
            paras: list[str] = list(doc["paragraphs"])
            page_cnt = len(paras) // 2

            pref_id = canonical_doc_id
            pref_to_doc_id[pref_id] = canonical_doc_id

            rel_pdf_path = ""
            pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
            if proj_pdf_dir is not None and data_dir is not None:
                disk_pdf = proj_pdf_dir / f"{canonical_doc_id}.pdf"
                disk_pdf.write_bytes(pdf_bytes)
                rel_pdf_path = disk_pdf.relative_to(data_dir.resolve()).as_posix()

            session.add(
                ProjectReference(
                    pref_id=pref_id,
                    project_id=project_id,
                    ref_type="article-journal",
                    title=title,
                    authors_json="[]",
                    year=2025,
                    language=lang_code,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()

            ref_doc_pk = f"rdoc_{canonical_doc_id}"
            session.add(
                ReferenceDocument(
                    doc_id=ref_doc_pk,
                    project_id=project_id,
                    pref_id=pref_id,
                    filename=f"{canonical_doc_id}.pdf",
                    pdf_rel_path=rel_pdf_path,
                    file_size=len(pdf_bytes),
                    sha256=canonical_doc_id,
                    page_count=page_cnt,
                    chunk_count=len(paras),
                    has_page_labels=1,
                    parse_status="parsed",
                    parse_error=None,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()

            for p_num in range(1, page_cnt + 1):
                session.add(
                    ReferencePage(
                        doc_id=ref_doc_pk,
                        project_id=project_id,
                        pref_id=pref_id,
                        physical_page=p_num,
                        extracted_printed_page=str(p_num),
                        extracted_source="page_label",
                        has_manual_override=0,
                        manual_printed_page=None,
                        printed_page=str(p_num),
                        printed_page_source="page_label",
                        updated_at=now,
                    )
                )

            for idx, text_content in enumerate(paras):
                phys_page = (idx // 2) + 1
                prt_page = str(phys_page)
                cid = f"chk_{canonical_doc_id}_{idx:02d}"
                seg_text = " ".join(tokenize_for_fts(text_content, drop_stopwords=False))
                session.add(
                    PdfChunk(
                        chunk_id=cid,
                        doc_id=ref_doc_pk,
                        project_id=project_id,
                        pref_id=pref_id,
                        physical_page=phys_page,
                        printed_page=prt_page,
                        chunk_index=idx,
                        raw_text=text_content,
                        segmented_text=seg_text,
                        created_at=now,
                    )
                )
                fts_rows.append(
                    {
                        "chunk_id": cid,
                        "project_id": project_id,
                        "doc_id": ref_doc_pk,
                        "pref_id": pref_id,
                        "physical_page": phys_page,
                        "printed_page": prt_page,
                        "chunk_index": idx,
                        "raw_text": text_content,
                        "segmented_text": seg_text,
                    }
                )

        session.execute(
            text(
                """
                INSERT INTO pdf_chunks_fts (
                    chunk_id, project_id, doc_id, pref_id,
                    physical_page, printed_page, chunk_index, raw_text, segmented_text
                ) VALUES (
                    :chunk_id, :project_id, :doc_id, :pref_id,
                    :physical_page, :printed_page, :chunk_index, :raw_text, :segmented_text
                );
                """
            ),
            fts_rows,
        )
        session.flush()

    return pref_to_doc_id


def assert_retrieval_tier_contract(resp: ProjectSearchResponse) -> None:
    """
    M3-B 锁死的 `NONE / WEAK / STRONG` 三档检索接口契约校验（零 RRF 绝对分数或分差阈值）：
    - 无候选片段 -> `NONE`；
    - Top-5 中任意片段满足「仅使用原始查询词（去停用词，语料库缺词按最大 IDF 计入分母）的单切片 IDF 覆盖率 >= 0.75」-> `STRONG`；
    - 其余情况 -> `WEAK`。
    """
    if resp.retrieval_tier not in ("NONE", "WEAK", "STRONG"):
        raise AssertionError(f"非法 retrieval_tier: {resp.retrieval_tier!r}")

    if not resp.hits:
        if resp.retrieval_tier != "NONE" or resp.matched_doc_count != 0:
            raise AssertionError(
                f"空命中时必须输出 NONE 且 matched_doc_count=0，实际: tier={resp.retrieval_tier}, docs={resp.matched_doc_count}"
            )
        return

    expected_doc_cnt = len({h.pref_id for h in resp.hits})
    if resp.matched_doc_count != expected_doc_cnt:
        raise AssertionError(
            f"matched_doc_count 不一致：期望 {expected_doc_cnt}，实际 {resp.matched_doc_count}"
        )

    for h in resp.hits:
        if h.hit_tier == "STRONG" and h.orig_coverage < FROZEN_COVERAGE_GATE_THRESHOLD:
            raise AssertionError(f"单切片 STRONG 必须满足 orig_coverage >= 0.75，实际 {h.orig_coverage}")
        if h.hit_tier == "WEAK" and h.orig_coverage > FROZEN_COVERAGE_GATE_THRESHOLD:
            raise AssertionError(f"单切片 WEAK 的 orig_coverage 不应超过 0.75，实际 {h.orig_coverage}")

    top5_has_strong = any(h.hit_tier == "STRONG" for h in resp.hits[:5])
    expected_tier = "STRONG" if top5_has_strong else "WEAK"
    if resp.retrieval_tier != expected_tier:
        raise AssertionError(
            f"Top-5 分级契约违背：期望 {expected_tier}，实际 {resp.retrieval_tier}"
        )


def is_non_strong_ood_safe(resp: ProjectSearchResponse) -> bool:
    """
    语料库领域外（OOD）问题在检索层的分级契约校验：
    检索层不靠 RRF 绝对分数隐藏结果，但领域外问题绝不可误判为 `STRONG`、绝不可触发伪精确锚点或 `precision_guard_rrf` 门控。
    （后续拒答与补证引导交由 AI 写作层基于候选证据统一完成。）
    """
    assert_retrieval_tier_contract(resp)
    if resp.retrieval_tier == "STRONG":
        return False
    if resp.hits and resp.hits[0].is_strict_anchor:
        return False
    if resp.fusion_mode == "precision_guard_rrf":
        return False
    return True


def _find_target_page_rank(
    resp: ProjectSearchResponse,
    expected_doc_id: str,
    expected_physical_page: int,
    max_k: int = 5,
) -> Optional[int]:
    """在 Top-K 结果中查找首个同时匹配 `(pref_id == expected_doc_id, physical_page == expected_physical_page)` 的 1-based 排名。"""
    for rank_idx, hit in enumerate(resp.hits[:max_k], start=1):
        if hit.pref_id == expected_doc_id and hit.physical_page == expected_physical_page:
            return rank_idx
    return None


def evaluate_blind_set_responses(
    pairs: list[tuple[BlindEvalQuery, ProjectSearchResponse, ProjectSearchResponse]],
) -> dict[str, Any]:
    """
    对 25 条盲测查询的 `(query_spec, baseline_resp, expanded_resp)` 结果对进行统一量化统计。
    """
    if FROZEN_COVERAGE_GATE_THRESHOLD != 0.75:
        raise AssertionError(
            f"严重违规：覆盖率门控阈值必须严格冻结为 0.75，当前值为 {FROZEN_COVERAGE_GATE_THRESHOLD}"
        )

    per_query_details: list[dict[str, Any]] = []
    cat_buckets: dict[str, dict[str, Any]] = {}

    answerable_total = 0
    base_top1_hits = 0
    base_top5_hits = 0
    base_mrr_sum = 0.0

    exp_top1_hits = 0
    exp_top5_hits = 0
    exp_mrr_sum = 0.0

    unanswerable_total = 0
    base_ood_correct = 0
    exp_ood_correct = 0

    degraded_queries: list[str] = []

    for spec, base_resp, exp_resp in pairs:
        b_bucket = cat_buckets.setdefault(
            spec.category,
            {
                "category": spec.category,
                "category_label": spec.category_label,
                "count": 0,
                "baseline_passed": 0,
                "expanded_passed": 0,
                "degraded_count": 0,
            },
        )
        b_bucket["count"] += 1

        assert_retrieval_tier_contract(base_resp)
        assert_retrieval_tier_contract(exp_resp)

        if spec.expected_doc_id is not None and spec.expected_physical_page is not None:
            answerable_total += 1
            b_rank = _find_target_page_rank(
                base_resp, spec.expected_doc_id, spec.expected_physical_page, max_k=5
            )
            e_rank = _find_target_page_rank(
                exp_resp, spec.expected_doc_id, spec.expected_physical_page, max_k=5
            )

            if spec.category == "exact_precision" and exp_resp.retrieval_tier != "STRONG":
                raise AssertionError(
                    f"精确查询 {spec.qid} 必须输出 retrieval_tier='STRONG'，实际为 {exp_resp.retrieval_tier!r}"
                )

            b_hit5 = b_rank is not None
            e_hit5 = e_rank is not None
            if b_rank == 1:
                base_top1_hits += 1
            if b_hit5:
                base_top5_hits += 1
                base_mrr_sum += 1.0 / float(b_rank)
                b_bucket["baseline_passed"] += 1

            if e_rank == 1:
                exp_top1_hits += 1
            if e_hit5:
                exp_top5_hits += 1
                exp_mrr_sum += 1.0 / float(e_rank)
                b_bucket["expanded_passed"] += 1

            # 退化判定：凡基线已在 Top-5 命中的查询，开启扩展后跌出 Top-5 或排名名次下滑（如 #1 -> #2）均计为退化！
            is_rank_degraded = False
            if b_rank is not None:
                if e_rank is None or e_rank > b_rank:
                    is_rank_degraded = True

            if is_rank_degraded:
                degraded_queries.append(spec.qid)
                b_bucket["degraded_count"] += 1

            per_query_details.append(
                {
                    "qid": spec.qid,
                    "category": spec.category,
                    "category_label": spec.category_label,
                    "query": spec.query,
                    "is_answerable": True,
                    "expected_target": f"{spec.expected_doc_id}#p.{spec.expected_physical_page}",
                    "baseline_rank_top5": b_rank,
                    "expanded_rank_top5": e_rank,
                    "baseline_tier": base_resp.retrieval_tier,
                    "expanded_tier": exp_resp.retrieval_tier,
                    "fusion_mode": exp_resp.fusion_mode,
                    "max_orig_coverage": exp_resp.max_orig_coverage,
                    "baseline_passed": b_hit5,
                    "expanded_passed": e_hit5,
                    "rank_degraded": is_rank_degraded,
                }
            )
        else:
            # 语料库无法回答的领域外问题 (B21 ~ B25)：校验 NONE / WEAK 分级契约（零伪 STRONG / 零伪精确锚点）
            unanswerable_total += 1
            b_ok = is_non_strong_ood_safe(base_resp)
            e_ok = is_non_strong_ood_safe(exp_resp)

            if b_ok:
                base_ood_correct += 1
                b_bucket["baseline_passed"] += 1
            if e_ok:
                exp_ood_correct += 1
                b_bucket["expanded_passed"] += 1

            is_ood_degraded = bool(b_ok and not e_ok)
            if is_ood_degraded:
                degraded_queries.append(spec.qid)
                b_bucket["degraded_count"] += 1

            per_query_details.append(
                {
                    "qid": spec.qid,
                    "category": spec.category,
                    "category_label": spec.category_label,
                    "query": spec.query,
                    "is_answerable": False,
                    "expected_target": "UNANSWERABLE_NONE_OR_WEAK",
                    "baseline_rank_top5": None,
                    "expanded_rank_top5": None,
                    "baseline_tier": base_resp.retrieval_tier,
                    "expanded_tier": exp_resp.retrieval_tier,
                    "fusion_mode": exp_resp.fusion_mode,
                    "max_orig_coverage": exp_resp.max_orig_coverage,
                    "baseline_passed": b_ok,
                    "expanded_passed": e_ok,
                    "rank_degraded": is_ood_degraded,
                }
            )

    total_queries = len(pairs)
    overall_base_passed = base_top5_hits + base_ood_correct
    overall_exp_passed = exp_top5_hits + exp_ood_correct
    degraded_count = len(degraded_queries)

    for b in cat_buckets.values():
        cnt = max(int(b["count"]), 1)
        b["baseline_pass_rate_pct"] = round(int(b["baseline_passed"]) * 100.0 / cnt, 1)
        b["expanded_pass_rate_pct"] = round(int(b["expanded_passed"]) * 100.0 / cnt, 1)
        b["degradation_rate_pct"] = round(int(b["degraded_count"]) * 100.0 / cnt, 1)

    ans_denom = max(answerable_total, 1)
    ood_denom = max(unanswerable_total, 1)
    tot_denom = max(total_queries, 1)

    return {
        "frozen_coverage_gate_threshold": FROZEN_COVERAGE_GATE_THRESHOLD,
        "total_queries": total_queries,
        "answerable_queries_count": answerable_total,
        "unanswerable_queries_count": unanswerable_total,
        "answerable_metrics": {
            "baseline_top1_hits": base_top1_hits,
            "baseline_top1_rate_pct": round(base_top1_hits * 100.0 / ans_denom, 1),
            "baseline_top5_hits": base_top5_hits,
            "baseline_top5_rate_pct": round(base_top5_hits * 100.0 / ans_denom, 1),
            "baseline_mrr_at_5": round(base_mrr_sum / ans_denom, 4),
            "expanded_top1_hits": exp_top1_hits,
            "expanded_top1_rate_pct": round(exp_top1_hits * 100.0 / ans_denom, 1),
            "expanded_top5_hits": exp_top5_hits,
            "expanded_top5_rate_pct": round(exp_top5_hits * 100.0 / ans_denom, 1),
            "expanded_mrr_at_5": round(exp_mrr_sum / ans_denom, 4),
        },
        "unanswerable_ood_metrics": {
            "baseline_correct_rejections": base_ood_correct,
            "baseline_correct_rejection_rate_pct": round(base_ood_correct * 100.0 / ood_denom, 1),
            "expanded_correct_rejections": exp_ood_correct,
            "expanded_correct_rejection_rate_pct": round(exp_ood_correct * 100.0 / ood_denom, 1),
        },
        "overall_25_summary": {
            "baseline_passed_count": overall_base_passed,
            "baseline_passed_rate_pct": round(overall_base_passed * 100.0 / tot_denom, 1),
            "expanded_passed_count": overall_exp_passed,
            "expanded_passed_rate_pct": round(overall_exp_passed * 100.0 / tot_denom, 1),
            "degraded_count": degraded_count,
            "degradation_rate_pct": round(degraded_count * 100.0 / tot_denom, 1),
            "degraded_qids": degraded_queries,
        },
        "by_category": list(cat_buckets.values()),
        "details": per_query_details,
    }


async def run_blind_eval_against_byok_endpoint(
    *,
    byok_base_url: str,
    byok_model: str = "mock-blind-eval-v1",
    byok_api_key: Optional[str] = "sk-mock-blind-eval-placeholder",
    repo_root: Optional[Path] = None,
) -> dict[str, Any]:
    """
    通过真实 SQLite WAL FTS5 + `ByokConfigManager` + `ByokHttpClientAdapter` + `AsyncExpansionCoordinator`
    向指定的本地可控 Mock LLM 服务发送全部 25 条盲测查询并产出完整复核报告。
    """
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    raw_docs = load_frozen_poc7_corpus_readonly(root)

    with tempfile.TemporaryDirectory(prefix="citepeg_m3a_blind_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_path = tmp_path / "blind_eval.db"
        byok_cfg_path = tmp_path / "byok" / "provider_config.json"

        db = DatabaseManager(db_path)
        db.init_schema()
        project_id = "proj_m3a_blind25"
        seed_benchmark_corpus_into_project(db, project_id, raw_docs)

        byok_cfg = ByokConfigManager(byok_cfg_path)
        byok_cfg.update_config(
            base_url=byok_base_url,
            model=byok_model,
            api_key=byok_api_key,
        )
        byok_http = ByokHttpClientAdapter()
        coordinator = AsyncExpansionCoordinator(
            byok_config=byok_cfg,
            byok_http=byok_http,
            max_concurrency=4,
            max_terms=5,
        )
        retriever = ProjectLocalRetriever(db_path)

        try:
            pairs: list[tuple[BlindEvalQuery, ProjectSearchResponse, ProjectSearchResponse]] = []
            for spec in BLIND_EVAL_QUERIES_25:
                base_resp = await retriever.search_project(
                    project_id=project_id,
                    query=spec.query,
                    top_k=5,
                    enable_query_expansion=False,
                    coordinator=coordinator,
                )
                exp_resp = await retriever.search_project(
                    project_id=project_id,
                    query=spec.query,
                    top_k=5,
                    enable_query_expansion=True,
                    expander_provider="byok",
                    timeout_ms=2000.0,
                    coordinator=coordinator,
                )
                pairs.append((spec, base_resp, exp_resp))

            report = evaluate_blind_set_responses(pairs)
            report["corpus_docs_count"] = len(raw_docs)
            report["corpus_chunks_count"] = sum(len(d["paragraphs"]) for d in raw_docs)
            return report
        finally:
            await coordinator.aclose()
            await byok_http.aclose()
            db.dispose()


def _main_cli() -> None:
    parser = argparse.ArgumentParser(description="CitePeg M3-A 25-Query Blind Set Evaluation Helper")
    parser.add_argument(
        "--dump-mock-kb",
        action="store_true",
        help="输出 25 条盲测集查询定义与 Mock 扩展映射 JSON（供 verify_m3a_e2e.mjs 启动本地可控 Mock LLM 服务）",
    )
    parser.add_argument(
        "--seed-db",
        default=None,
        help="将 22 篇/352 条冻结基准语料播种至指定 SQLite 库路径的指定 project_id",
    )
    parser.add_argument(
        "--project-id",
        default="proj_m3a_blind25",
        help="配合 --seed-db 指定目标 project_id",
    )
    parser.add_argument(
        "--byok-base-url",
        default=None,
        help="针对指定本地 Mock OpenAI-compatible Base URL 运行完整 25 条盲测并打印 JSON 报告",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    if args.dump_mock_kb:
        print(
            json.dumps(
                {
                    "frozen_coverage_gate_threshold": FROZEN_COVERAGE_GATE_THRESHOLD,
                    "queries": [asdict(q) for q in BLIND_EVAL_QUERIES_25],
                    "mock_kb": get_blind_mock_kb_map(),
                },
                ensure_ascii=False,
            )
        )
        return

    if args.seed_db:
        raw_docs = load_frozen_poc7_corpus_readonly(repo_root)
        db_file = Path(args.seed_db).resolve()
        db = DatabaseManager(db_file)
        db.init_schema()
        try:
            mapping = seed_benchmark_corpus_into_project(
                db,
                args.project_id,
                raw_docs,
                data_dir=db_file.parent,
            )
            print(
                json.dumps(
                    {
                        "seeded_docs": len(mapping),
                        "seeded_chunks": sum(len(d["paragraphs"]) for d in raw_docs),
                        "project_id": args.project_id,
                    },
                    ensure_ascii=False,
                )
            )
        finally:
            db.dispose()
        return

    if args.byok_base_url:
        rep = asyncio.run(
            run_blind_eval_against_byok_endpoint(
                byok_base_url=args.byok_base_url,
                repo_root=repo_root,
            )
        )
        print(json.dumps(rep, ensure_ascii=False))
        return

    parser.error("请指定 --dump-mock-kb、--seed-db 或 --byok-base-url")


if __name__ == "__main__":
    _main_cli()
