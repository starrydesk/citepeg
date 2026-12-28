"""
CitePeg · 引锚 v1.0.0 — 异步查询扩展器接口、生命周期解耦协调器与 7 要素版本化 LRU+TTL 缓存
（严格遵循 PoC #7 评审硬约束与 Milestone 3-A 加固规范）：

1. 生命周期解耦：
   - 底层 HTTP 传输与凭据读取复用 `ByokConfigManager` + `ByokHttpClientAdapter`（共享回环 `trust_env=False` / 远程 `HTTPS` `trust_env=True` / `follow_redirects=False` / 全局脱敏安全铁律）；
   - 查询扩展自身独立管理并发信号量（`asyncio.Semaphore`）、1.5–3s 端到端硬超时预算（默认 2000ms，上限 3000ms，默认零重试）、
     活跃扩展任务取消以及内存版本化缓存，与后续 M3-B 长生命周期 AI 写作完全隔离；
   - 网络等待期间零 SQLite 连接/事务占用。
2. 严格结构化输出校验：
   - 强制要求 JSON 对象包含 `terms` 字符串数组，拒绝非 JSON 自由文本；
   - 严格限制词数（`<= 5`）、词长（`2..48` 字符）、纯英文短语单词数（`<= 6`），执行大小写/空白折叠去重与高频泛化噪声词剔除；
   - 非法 JSON、Schema 不符或清洗后无有效扩展词一律触发显式非静默降级。
3. 7 要素版本化缓存键（`ExpansionCacheKey`）：
   - `cache_key` 严格包含：`normalized_query + base_url + provider_id + model_id + prompt_version + language + expansion_config_version`；
   - 错误响应、超时、重定向阻断、非法 JSON 或空词降级结果绝不写入缓存。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
import time
from typing import Any, Optional, Protocol
import uuid

from backend.byok_adapter import (
    ByokConfigManager,
    ByokError,
    ByokHttpClientAdapter,
    install_byok_log_redaction,
    redact_sensitive_text,
    register_secret_for_redaction,
    resolve_endpoint_security_policy,
)

install_byok_log_redaction()
logger = logging.getLogger("paperpilot.query_expander")

# 版本化常量：任何提示词或清洗门控参数调整递增此版本号，自动实现缓存无损隔离失效
EXPANSION_PROMPT_VERSION: str = "v1.0-m3a"
EXPANSION_CONFIG_VERSION: str = "v1.0-m3a-t5-c48-w6"

# 端到端查询扩展超时预算（默认 2.0s，标准上限 3.0s，零自动重试）
DEFAULT_EXPANSION_TIMEOUT_MS: float = 2000.0
MAX_EXPANSION_TIMEOUT_MS: float = 3000.0
MIN_EXPANSION_TIMEOUT_MS: float = 50.0
EXPANSION_MAX_TERMS: int = 5
EXPANSION_MIN_TERM_CHARS: int = 2
EXPANSION_MAX_TERM_CHARS: int = 48
EXPANSION_MAX_ASCII_WORDS: int = 6

EXPANSION_SYSTEM_PROMPT = (
    "你是一个严谨的学术文献检索查询扩展助手。"
    "请针对用户的检索输入，生成最多 5 个高区分度的学术同义术语、缩写/全称映射或中英学术互译短语。"
    "每个短语长度不超过 48 个字符，避免输出宽泛无区分度的通用词。"
    '严格仅输出合法 JSON 对象：{"terms": ["短语1", "短语2"]}，禁止输出任何额外解释文字。'
)

GENERIC_NOISE_TERMS: frozenset[str] = frozenset(
    {
        "研究",
        "分析",
        "方法",
        "问题",
        "论文",
        "文献",
        "系统",
        "技术",
        "怎么",
        "如何",
        "解决",
        "优化",
        "综述",
        "实验",
        "模型",
        "算法",
        "paper",
        "study",
        "method",
        "methods",
        "analysis",
        "system",
        "approach",
        "problem",
        "research",
        "literature",
        "review",
    }
)

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")


@dataclass(frozen=True)
class ExpansionCacheKey:
    """
    M3-A 强制 7 要素版本化缓存键：
    normalized_query + base_url + provider_id + model_id + prompt_version + language + expansion_config_version
    """

    normalized_query: str
    base_url: str
    provider_id: str
    model_id: str
    prompt_version: str
    language: str
    expansion_config_version: str

    def to_components_dict(self) -> dict[str, str]:
        return {
            "normalized_query": self.normalized_query,
            "base_url": self.base_url,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "prompt_version": self.prompt_version,
            "language": self.language,
            "expansion_config_version": self.expansion_config_version,
        }

    def fingerprint(self) -> str:
        canonical = json.dumps(
            [
                self.normalized_query,
                self.base_url,
                self.provider_id,
                self.model_id,
                self.prompt_version,
                self.language,
                self.expansion_config_version,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


@dataclass
class ExpansionResult:
    original_query: str
    expanded_terms: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    degraded: bool = False
    degrade_reason: Optional[str] = None
    provider: str = "local_academic"
    cache_hit: bool = False
    cache_key: Optional[ExpansionCacheKey] = None


def normalize_query_for_cache(query: str) -> str:
    return re.sub(r"\s+", " ", (query or "").strip()).lower()


def detect_query_language(norm_query: str, explicit_language: Optional[str] = None) -> str:
    """确定性识别检索查询语种标识（供版本化缓存键隔离使用）。"""
    if explicit_language and explicit_language.strip():
        return explicit_language.strip().lower()
    has_cjk = bool(_CJK_CHAR_RE.search(norm_query))
    has_latin = bool(_ASCII_LETTER_RE.search(norm_query))
    if has_cjk and has_latin:
        return "mixed"
    if has_cjk:
        return "zh"
    return "en"


def sanitize_expansion_terms(
    original_query: str,
    raw_terms: list[object],
    *,
    max_terms: int = EXPANSION_MAX_TERMS,
    min_term_chars: int = EXPANSION_MIN_TERM_CHARS,
    max_term_chars: int = EXPANSION_MAX_TERM_CHARS,
    max_ascii_words: int = EXPANSION_MAX_ASCII_WORDS,
) -> list[str]:
    """
    扩展词严格结构化清洗、去重与防漂移预处理：
    - 拒绝非字符串项、控制字符、空白串、单字符及超过 `max_term_chars` 的异常长句；
    - 纯 ASCII 英文短语限制单词数 `<= max_ascii_words`，阻断模型自由发挥的长句污染 FTS5；
    - 剔除与原查询归一化相同项及高频泛化噪声词；
    - 严格限制扩展词条数 `<= max_terms`。
    """
    orig_norm = normalize_query_for_cache(original_query)
    cleaned: list[str] = []
    seen = {orig_norm}

    for item in raw_terms:
        if not isinstance(item, str):
            continue
        term = re.sub(r"[\r\n\t\x00]+", " ", item).strip()
        term = re.sub(r"\s+", " ", term)
        if len(term) < min_term_chars or len(term) > max_term_chars:
            continue
        if term.isascii():
            word_count = len([w for w in term.split(" ") if w])
            if word_count > max_ascii_words:
                continue
        norm = term.lower()
        if norm in seen or norm in GENERIC_NOISE_TERMS:
            continue
        seen.add(norm)
        cleaned.append(term)
        if len(cleaned) >= max_terms:
            break

    return cleaned


def parse_structured_expansion_payload(raw_data: Any) -> list[object]:
    """
    严格结构化输出解析校验：
    - 仅接受顶层 `{"terms": [...]}` 或 OpenAI Chat Completions `choices[0].message.content` 中的 JSON 对象 `{"terms": [...]}`；
    - 若返回非 JSON、根类型不是 dict、`terms` 不是 list、或 `terms` 内包含嵌套 dict/list 等破坏 schema 的非法元素，
      一律抛出 ValueError 触发显式降级，绝不回退为自由文本切词。
    """
    if isinstance(raw_data, str):
        raw_data = json.loads(raw_data)
    if not isinstance(raw_data, dict):
        raise ValueError("Invalid expansion payload: root must be a JSON object")

    terms_candidate: Any = None
    if "terms" in raw_data:
        terms_candidate = raw_data["terms"]
    else:
        choices = raw_data.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                msg = first.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    content_str = msg["content"].strip()
                    content_str = re.sub(
                        r"^```(?:json)?\s*|\s*```$",
                        "",
                        content_str,
                        flags=re.IGNORECASE,
                    ).strip()
                    inner = json.loads(content_str)
                    if not isinstance(inner, dict) or "terms" not in inner:
                        raise ValueError("Invalid inner content JSON: missing 'terms' field")
                    terms_candidate = inner["terms"]

    if not isinstance(terms_candidate, list):
        raise ValueError("Invalid JSON schema: 'terms' must be a JSON array")

    for elem in terms_candidate:
        if isinstance(elem, (dict, list)):
            raise ValueError("Invalid JSON schema: 'terms' items cannot be nested objects or arrays")

    return terms_candidate


# ======================================================================
# 本地离线学术知识映射库（精确键 + 语义概念簇触发，零外部网络外发）
# ======================================================================

EXACT_ACADEMIC_KB: dict[str, list[str]] = {
    "大模型胡说八道乱编参考文献怎么解决": [
        "事实性幻觉抑制",
        "Factual Hallucination",
        "学术引文伪造",
        "Citation Fabrication",
        "句子级页码溯源核验",
    ],
    "不用显卡在普通电脑本地跑文献问答": [
        "无独立 GPU 专用加速硬件",
        "纯 CPU 嵌入式稀疏倒排索引",
        "离线私有文献库知识问答",
        "零服务进程轻量化检索增强",
    ],
    "系统高并发的时候最慢的那批请求卡顿怎么优化": [
        "尾延迟 Tail Latency",
        "P99 P999 响应时间劣化",
        "自适应对冲请求 Hedged Requests",
        "队头阻塞与精细化队列调度",
    ],
    "注意力机制显存读写瓶颈与片上分块精确计算": [
        "FlashAttention IO bottleneck",
        "GPU High Bandwidth Memory HBM",
        "SRAM tiling online softmax",
        "exact attention without materializing matrix",
    ],
    "观测性研究里用倾向得分消除样本选择偏差": [
        "Propensity Score Matching PSM",
        "sample selection bias confounding",
        "nearest-neighbor caliper matching",
        "observational studies covariate balance",
    ],
    "多路检索结果的倒数排名融合算法公式": [
        "Reciprocal Rank Fusion RRF",
        "1 / (k + rank)",
        "merges multiple ranked result lists",
        "zero score calibration",
    ],
    "rlhf": [
        "基于人类反馈的强化学习",
        "Reinforcement Learning from Human Feedback",
        "成对比较奖励模型",
        "近端策略优化散度惩罚",
    ],
    "低秩自适应矩阵分解微调": [
        "LoRA",
        "Low-Rank Adaptation",
        "trainable narrow matrices B and A",
        "freezes pre-trained dense weight matrix",
    ],
    "直接偏好优化跳过显式奖励模型": [
        "DPO",
        "Direct Preference Optimization",
        "Bradley-Terry pairwise preference",
        "bypassing explicit reward model fitting",
    ],
    "gb/t 7714-2025 页码上标": [
        "参考文献著录国家标准",
        "顺序编码制引文页码定位器",
        "APA 7th citation formatting",
        "引文页码标注格式规范",
    ],
    "sqlite fts5 unicode61 tokenchars": [
        "全文检索引擎倒排索引",
        "中文分词器词元切分调优",
        "BM25 相关性打分",
        "full-text search inverted index",
    ],
    "pyinstaller --onedir pymupdf 体积膨胀": [
        "桌面客户端打包体积膨胀",
        "安装包瘦身与依赖裁剪",
        "跨平台应用分发体积优化",
        "executable bundle size reduction",
    ],
    "transformer 油中溶解气体色谱故障诊断": [
        "Power Transformer DGA",
        "Self-Attention 多头自注意力机制",
        "Transformer 神经网络架构",
        "气相色谱仪乙炔乙烯过热放电",
    ],
    "sqlite wal begin deferred 锁升级死锁": [
        "数据库并发事务死锁 Deadlock",
        "读写锁冲突与事务隔离级别",
        "乐观锁版本号并发阻塞",
        "BEGIN IMMEDIATE SQLITE_BUSY",
    ],
    "citeproc-js 中文多音字拼音排序": [
        "中文拼音转换与多音字消歧排序",
        "汉语拼音候选词音序排列",
        "zh-Latn-pinyin 姓氏排序键",
        "APA 参考文献双语排序",
    ],
}

CONCEPT_CLUSTERS: list[tuple[tuple[str, ...], list[str]]] = [
    (
        ("胡说八道", "乱编", "编造引用", "假文献", "幻觉", "hallucination", "fabricated citation"),
        ["模型幻觉 Hallucination", "参考文献虚构", "精确页码溯源", "Retrieval-Augmented Generation RAG"],
    ),
    (
        ("不用显卡", "无显卡", "普通电脑", "离线桌面", "纯cpu", "offline usability"),
        ["纯 CPU 零外部服务进程", "轻量级本地 RAG 引擎", "SQLite FTS5", "桌面客户端"],
    ),
    (
        ("双栏", "左右串行", "串行错乱", "阅读顺序", "two-column"),
        ["双栏排版 Two-Column Layout", "中轴线空间分区", "blocks 几何提取", "跨栏通栏块"],
    ),
    (
        ("页眉页脚", "页码提取", "印刷页", "物理页", "page label"),
        ["Page Labels", "页眉页脚去噪", "精确页码溯源", "physical_page printed_page"],
    ),
    (
        ("rag", "检索增强"),
        ["检索增强生成", "Retrieval-Augmented Generation", "证据切块 Chunking", "BM25 倒排检索"],
    ),
    (
        ("lora", "低秩自适应"),
        ["LoRA", "Low-Rank Adaptation", "低秩矩阵分解微调", "parameter-efficient fine-tuning"],
    ),
    (
        ("dpo", "直接偏好优化"),
        ["DPO", "Direct Preference Optimization", "Bradley-Terry 偏好模型"],
    ),
    (
        ("rlhf", "人类反馈强化学习"),
        ["RLHF", "基于人类反馈的强化学习", "Reinforcement Learning from Human Feedback"],
    ),
    (
        ("倾向得分", "样本选择偏差", "propensity score"),
        ["Propensity Score Matching PSM", "倾向得分匹配", "observational studies covariate balance"],
    ),
    (
        ("显存读写瓶颈", "片上分块", "flashattention"),
        ["FlashAttention", "GPU HBM SRAM tiling", "exact attention IO bottleneck"],
    ),
    (
        ("倒数排名融合", "多路检索融合", "reciprocal rank fusion"),
        ["Reciprocal Rank Fusion RRF", "倒数排名融合", "1 / (k + rank)"],
    ),
]


class AsyncExpanderProvider(Protocol):
    provider_id: str

    def resolve_cache_target_identity(self) -> tuple[str, str]:
        """返回 `(normalized_base_url, model_id)` 用于构造 7 要素版本化缓存键。"""
        ...

    async def expand_terms(
        self,
        query: str,
        byok_http: ByokHttpClientAdapter,
        timeout_sec: float,
    ) -> list[object]:
        ...


class LocalAcademicExpanderProvider:
    """离线零外发的本地中英学术同义词与缩写映射扩展器。"""

    provider_id = "local_academic"

    def resolve_cache_target_identity(self) -> tuple[str, str]:
        return ("local://builtin_academic_kb", "local_academic_v1")

    async def expand_terms(
        self,
        query: str,
        byok_http: ByokHttpClientAdapter,  # noqa: ARG002
        timeout_sec: float,  # noqa: ARG002
    ) -> list[object]:
        norm = normalize_query_for_cache(query)
        if norm in EXACT_ACADEMIC_KB:
            return list(EXACT_ACADEMIC_KB[norm])

        matched: list[object] = []
        for triggers, expansions in CONCEPT_CLUSTERS:
            if any(trig in norm for trig in triggers):
                matched.extend(expansions)
        return matched


class ByokExpanderProvider:
    """
    M3-A 标准 BYOK 查询扩展 Provider：
    复用外置独立存储的 `ByokConfigManager` 与双池安全隔离的 `ByokHttpClientAdapter`。
    """

    provider_id = "byok"

    def __init__(self, byok_config: Optional[ByokConfigManager]) -> None:
        self._byok_config = byok_config

    def resolve_cache_target_identity(self) -> tuple[str, str]:
        if self._byok_config is None:
            raise LookupError("byok_not_configured")
        creds = self._byok_config.resolve_bound_credentials_for_call()
        return (creds.base_url, creds.model)

    async def expand_terms(
        self,
        query: str,
        byok_http: ByokHttpClientAdapter,
        timeout_sec: float,
    ) -> list[object]:
        if self._byok_config is None:
            raise LookupError("byok_not_configured")
        creds = self._byok_config.resolve_bound_credentials_for_call()

        payload = {
            "model": creds.model,
            "query": query,
            "messages": [
                {"role": "system", "content": EXPANSION_SYSTEM_PROMPT},
                {"role": "user", "content": query},
            ],
            "temperature": 0.0,
            "max_tokens": 160,
            "stream": False,
        }
        res = await byok_http.post_json(
            raw_url=creds.base_url,
            payload=payload,
            api_key=creds.api_key,
            timeout_sec=timeout_sec,
            append_chat_completions=True,
        )
        return parse_structured_expansion_payload(res.parsed_json)


@dataclass
class CustomHttpExpanderSettings:
    """向后兼容 M2 的会话级内存自定义 HTTP 扩展配置（严禁落入 SQLite 数据库或打印日志，同样遵守 URL 强绑定）。"""

    endpoint_url: str = ""
    model: str = "lightweight-expander"
    api_key: Optional[str] = None
    default_timeout_ms: float = DEFAULT_EXPANSION_TIMEOUT_MS

    def __repr__(self) -> str:
        return (
            f"<CustomHttpExpanderSettings endpoint_url={self.endpoint_url!r} "
            f"model={self.model!r} has_api_key={bool(self.api_key)}>"
        )


class CustomHttpExpanderProvider:
    """向后兼容 M2 的自定义完整端点 HTTP 扩展器（底层统一走 ByokHttpClientAdapter 安全通道）。"""

    provider_id = "custom_http"

    def __init__(self, settings: CustomHttpExpanderSettings) -> None:
        self.settings = settings

    def resolve_cache_target_identity(self) -> tuple[str, str]:
        endpoint = self.settings.endpoint_url.strip()
        if not endpoint:
            raise LookupError("custom_http_not_configured")
        pol = resolve_endpoint_security_policy(endpoint, append_chat_completions=False)
        return (pol.normalized_base_url, self.settings.model.strip() or "lightweight-expander")

    async def expand_terms(
        self,
        query: str,
        byok_http: ByokHttpClientAdapter,
        timeout_sec: float,
    ) -> list[object]:
        endpoint = self.settings.endpoint_url.strip()
        if not endpoint:
            raise LookupError("custom_http_not_configured")

        payload = {
            "model": self.settings.model,
            "query": query,
            "messages": [
                {"role": "system", "content": EXPANSION_SYSTEM_PROMPT},
                {"role": "user", "content": query},
            ],
            "temperature": 0.0,
            "max_tokens": 160,
        }
        res = await byok_http.post_json(
            raw_url=endpoint,
            payload=payload,
            api_key=self.settings.api_key,
            timeout_sec=timeout_sec,
            append_chat_completions=False,
        )
        return parse_structured_expansion_payload(res.parsed_json)


class _VersionedExpansionLruTtlCache:
    """基于 7 要素不可变 `ExpansionCacheKey` 的 LRU + TTL 成功扩展缓存（绝不缓存任何错误或空结果）。"""

    def __init__(self, max_size: int = 256, ttl_sec: float = 1800.0) -> None:
        self.max_size = max_size
        self.ttl_sec = ttl_sec
        self._store: OrderedDict[ExpansionCacheKey, tuple[float, list[str]]] = OrderedDict()

    def get(self, key: ExpansionCacheKey) -> Optional[list[str]]:
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, terms = entry
        if time.monotonic() > expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return list(terms)

    def set(self, key: ExpansionCacheKey, terms: list[str]) -> None:
        if not terms:
            return
        self._store[key] = (time.monotonic() + self.ttl_sec, list(terms))
        self._store.move_to_end(key)
        while len(self._store) > self.max_size:
            self._store.popitem(last=False)

    def clear_provider(self, provider_id: Optional[str] = None) -> None:
        if provider_id is None:
            self._store.clear()
            return
        keys = [k for k in self._store if k.provider_id == provider_id]
        for k in keys:
            self._store.pop(k, None)

    def __len__(self) -> int:
        return len(self._store)


class AsyncExpansionCoordinator:
    """
    检索查询扩展独立生命周期协调器：
    - 复用底层 `ByokHttpClientAdapter` 传输通道与 `ByokConfigManager` 凭据策略，
      但独立维护自身的 `asyncio.Semaphore`、1.5–3s 硬超时熔断、活跃扩展请求取消注册表与 7 要素版本化缓存；
    - 默认零自动重试（`max_retries=0`）；
    - 任何超时、重定向阻断、HTTP 错误、JSON 校验失败均显式降级且绝不写入缓存。
    """

    def __init__(
        self,
        *,
        byok_config: Optional[ByokConfigManager] = None,
        byok_http: Optional[ByokHttpClientAdapter] = None,
        max_concurrency: int = 4,
        max_terms: int = EXPANSION_MAX_TERMS,
        cache_max_size: int = 256,
        cache_ttl_sec: float = 1800.0,
        prompt_version: str = EXPANSION_PROMPT_VERSION,
        expansion_config_version: str = EXPANSION_CONFIG_VERSION,
    ) -> None:
        self.max_concurrency = max_concurrency
        self.max_terms = max_terms
        self.prompt_version = prompt_version
        self.expansion_config_version = expansion_config_version

        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._owns_http_adapter = byok_http is None
        self._byok_http = byok_http if byok_http is not None else ByokHttpClientAdapter()
        self._byok_config = byok_config

        self._cache = _VersionedExpansionLruTtlCache(max_size=cache_max_size, ttl_sec=cache_ttl_sec)
        self._inflight_tasks: dict[str, asyncio.Task[list[object]]] = {}
        self.http_settings = CustomHttpExpanderSettings()

        self._providers: dict[str, AsyncExpanderProvider] = {
            "local_academic": LocalAcademicExpanderProvider(),
            "byok": ByokExpanderProvider(self._byok_config),
            "custom_http": CustomHttpExpanderProvider(self.http_settings),
        }

    def update_custom_http_settings(
        self,
        *,
        endpoint_url: str,
        model: str = "lightweight-expander",
        api_key: Optional[str] = None,
        default_timeout_ms: float = DEFAULT_EXPANSION_TIMEOUT_MS,
    ) -> None:
        if api_key:
            register_secret_for_redaction(api_key)

        clean_endpoint = endpoint_url.strip()
        if clean_endpoint:
            pol = resolve_endpoint_security_policy(clean_endpoint, append_chat_completions=False)
            norm_endpoint = pol.normalized_base_url
        else:
            norm_endpoint = ""

        url_changed = bool(self.http_settings.endpoint_url and self.http_settings.endpoint_url != norm_endpoint)
        self.http_settings.endpoint_url = norm_endpoint
        self.http_settings.model = model.strip() or "lightweight-expander"
        if api_key is not None:
            self.http_settings.api_key = api_key.strip() or None
        elif url_changed:
            # 同样严格遵守 URL 变更防旧 Key 跨域名泄露铁律
            self.http_settings.api_key = None
        self.http_settings.default_timeout_ms = min(
            max(float(default_timeout_ms), MIN_EXPANSION_TIMEOUT_MS),
            MAX_EXPANSION_TIMEOUT_MS,
        )

    def clear_provider_cache(self, provider_id: Optional[str] = None) -> None:
        self._cache.clear_provider(provider_id)

    def cancel_inflight_expansion(self, request_id: str) -> bool:
        """独立取消单次进行中的查询扩展任务（不影响其他扩展请求或未来 M3-B AI 写作任务）。"""
        task = self._inflight_tasks.get(request_id)
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def active_inflight_count(self) -> int:
        return len(self._inflight_tasks)

    async def expand(
        self,
        query: str,
        *,
        provider_id: str = "local_academic",
        timeout_ms: float = DEFAULT_EXPANSION_TIMEOUT_MS,
        language: Optional[str] = None,
        prompt_version_override: Optional[str] = None,
        config_version_override: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> ExpansionResult:
        t0 = time.perf_counter()
        norm_q = normalize_query_for_cache(query)
        if not norm_q:
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=0.0,
                degraded=True,
                degrade_reason="empty_query",
                provider=provider_id,
            )

        provider = self._providers.get(provider_id)
        if provider is None:
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=0.0,
                degraded=True,
                degrade_reason=f"unknown_provider:{provider_id}",
                provider=provider_id,
            )

        # 解析当前目标 `(base_url, model_id)` 用于构造 7 要素版本化缓存键
        try:
            target_base_url, target_model_id = provider.resolve_cache_target_identity()
        except (LookupError, ByokError) as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            reason = exc.code if isinstance(exc, ByokError) else (str(exc) or "provider_not_configured")
            logger.warning(
                "query_expansion_degraded provider=%s reason=%s latency_ms=%.2f",
                provider_id,
                redact_sensitive_text(reason),
                elapsed,
            )
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=round(elapsed, 3),
                degraded=True,
                degrade_reason=redact_sensitive_text(reason),
                provider=provider_id,
            )

        resolved_lang = detect_query_language(norm_q, explicit_language=language)
        eff_prompt_ver = (prompt_version_override or self.prompt_version).strip() or EXPANSION_PROMPT_VERSION
        eff_cfg_ver = (
            (config_version_override or self.expansion_config_version).strip() or EXPANSION_CONFIG_VERSION
        )

        cache_key = ExpansionCacheKey(
            normalized_query=norm_q,
            base_url=target_base_url,
            provider_id=provider_id,
            model_id=target_model_id,
            prompt_version=eff_prompt_ver,
            language=resolved_lang,
            expansion_config_version=eff_cfg_ver,
        )

        # 1. 优先查询 7 要素版本化 LRU + TTL 缓存
        cached_terms = self._cache.get(cache_key)
        if cached_terms is not None:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return ExpansionResult(
                original_query=query,
                expanded_terms=cached_terms,
                latency_ms=round(elapsed, 3),
                degraded=False,
                degrade_reason=None,
                provider=provider_id,
                cache_hit=True,
                cache_key=cache_key,
            )

        # 2. 强制收敛端到端超时预算（上限 3000ms，下限 50ms，零自动重试）
        effective_timeout_ms = min(
            max(float(timeout_ms), MIN_EXPANSION_TIMEOUT_MS),
            MAX_EXPANSION_TIMEOUT_MS,
        )
        timeout_sec = effective_timeout_ms / 1000.0
        req_slot_id = request_id or f"qexp_{uuid.uuid4().hex[:12]}"

        async def _guarded_call() -> list[object]:
            async with self._semaphore:
                return await provider.expand_terms(query.strip(), self._byok_http, timeout_sec)

        task = asyncio.create_task(_guarded_call())
        self._inflight_tasks[req_slot_id] = task

        try:
            raw_terms = await asyncio.wait_for(task, timeout=timeout_sec)
            cleaned = sanitize_expansion_terms(
                original_query=query,
                raw_terms=raw_terms,
                max_terms=self.max_terms,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            if not cleaned:
                reason = "empty_expansion_terms"
                logger.warning(
                    "query_expansion_degraded provider=%s reason=%s latency_ms=%.2f",
                    provider_id,
                    reason,
                    elapsed,
                )
                return ExpansionResult(
                    original_query=query,
                    expanded_terms=[],
                    latency_ms=round(elapsed, 3),
                    degraded=True,
                    degrade_reason=reason,
                    provider=provider_id,
                    cache_hit=False,
                    cache_key=cache_key,
                )

            # 仅成功且结构化校验通过的非空扩展结果才允许写入版本化缓存
            self._cache.set(cache_key, cleaned)
            return ExpansionResult(
                original_query=query,
                expanded_terms=cleaned,
                latency_ms=round(elapsed, 3),
                degraded=False,
                degrade_reason=None,
                provider=provider_id,
                cache_hit=False,
                cache_key=cache_key,
            )
        except asyncio.TimeoutError:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            elapsed = (time.perf_counter() - t0) * 1000.0
            reason = f"timeout_exceeded_{int(effective_timeout_ms)}ms"
            logger.warning(
                "query_expansion_degraded provider=%s reason=%s latency_ms=%.2f",
                provider_id,
                reason,
                elapsed,
            )
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=round(elapsed, 3),
                degraded=True,
                degrade_reason=reason,
                provider=provider_id,
                cache_hit=False,
                cache_key=cache_key,
            )
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise
        except LookupError as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            reason = redact_sensitive_text(str(exc) or "provider_not_configured")
            logger.warning(
                "query_expansion_degraded provider=%s reason=%s latency_ms=%.2f",
                provider_id,
                reason,
                elapsed,
            )
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=round(elapsed, 3),
                degraded=True,
                degrade_reason=reason,
                provider=provider_id,
                cache_hit=False,
                cache_key=cache_key,
            )
        except ByokError as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            if exc.code == "upstream_timeout":
                reason = f"timeout_exceeded_{int(effective_timeout_ms)}ms"
            else:
                reason = redact_sensitive_text(exc.code)
            logger.warning(
                "query_expansion_degraded provider=%s reason=%s latency_ms=%.2f",
                provider_id,
                reason,
                elapsed,
            )
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=round(elapsed, 3),
                degraded=True,
                degrade_reason=reason,
                provider=provider_id,
                cache_hit=False,
                cache_key=cache_key,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            reason = f"parse_error:{type(exc).__name__}"
            logger.warning(
                "query_expansion_degraded provider=%s reason=%s latency_ms=%.2f",
                provider_id,
                reason,
                elapsed,
            )
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=round(elapsed, 3),
                degraded=True,
                degrade_reason=reason,
                provider=provider_id,
                cache_hit=False,
                cache_key=cache_key,
            )
        except Exception as exc:  # noqa: BLE001
            elapsed = (time.perf_counter() - t0) * 1000.0
            reason = f"upstream_error:{type(exc).__name__}"
            logger.warning(
                "query_expansion_degraded provider=%s reason=%s detail=%s latency_ms=%.2f",
                provider_id,
                reason,
                redact_sensitive_text(str(exc)),
                elapsed,
            )
            return ExpansionResult(
                original_query=query,
                expanded_terms=[],
                latency_ms=round(elapsed, 3),
                degraded=True,
                degrade_reason=reason,
                provider=provider_id,
                cache_hit=False,
                cache_key=cache_key,
            )
        finally:
            self._inflight_tasks.pop(req_slot_id, None)

    async def aclose(self) -> None:
        """仅清理查询扩展自身托管的进行中任务（若借用外部共享的 ByokHttpClientAdapter 则不越权关闭它）。"""
        pending = [t for t in self._inflight_tasks.values() if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._inflight_tasks.clear()
        if self._owns_http_adapter:
            await self._byok_http.aclose()
