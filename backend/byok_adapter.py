"""
CitePeg · 引锚 v1.0.0 — Milestone 3-A BYOK（Bring Your Own Key）统一安全适配层与外置独立凭据存储

核心安全与架构铁律：
1. 独立外置存储（零项目库落盘）：
   - 配置独立保存于外置数据目录 `data_dir/byok/provider_config.json`，严禁写入项目 SQLite 数据库（`paperpilot.db`），
     确保未来项目备份或 ZIP 导出 100% 零 API Key 泄露；
   - Windows 平台通过系统原生 `crypt32.dll` DPAPI（`CryptProtectData` / `CryptUnprotectData`，带 `CRYPTPROTECT_UI_FORBIDDEN`）
     并将规范化 `base_url` 作为密码学附加熵（`pOptionalEntropy`）加密存储 `api_key`，磁盘 JSON 文件零明文密钥。
2. 密钥与 Provider URL 强绑定：
   - `api_key` 在内存与加密层均与规范化后的 `base_url` 强绑定；
   - 修改 `base_url` 时若未同时提交新密钥，立即强制清空旧密钥（或按严格模式拒绝并要求重输），
     连通性测试在 URL 变更且未提供新密钥时同样严禁复用旧密钥，彻底杜绝将旧 Key 静默发送给新域名。
3. 网络与系统代理安全铁律：
   - 协议限制：仅本机回环地址（`localhost` / `127.0.0.1` / `::1`）允许 `HTTP`（兼容 Ollama / LM Studio）；远程主机强制 `HTTPS`；
   - 本机绕过系统代理：请求本机回环地址时使用独立 `httpx.AsyncClient(trust_env=False)` 绕过系统代理/VPN；
     请求远程主机时使用独立 `httpx.AsyncClient(trust_env=True)` 正常走系统代理；
   - 禁用重定向防泄漏：全部请求强制 `follow_redirects=False`，收到 3xx 重定向直接安全阻断，防止 `Authorization` 头跨站泄露；
   - 日志与异常堆栈严格脱敏：全局脱敏器 + `logging.Filter` + 截断原始异常链（`from None`），绝不在日志、堆栈或响应中打印 API Key。
4. 生命周期解耦：
   - 本适配层仅提供无状态单次调用通道与凭据策略，不绑定业务缓存、不自动重试（`max_retries=0`）；
   - 上层查询扩展（1.5–3s 短超时、LRU 版本化缓存）与后续 M3-B AI 流式写作长任务各自独立管理超时、取消与状态。
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
import traceback
from typing import Any, AsyncIterator, Iterable, Optional
from urllib.parse import urlsplit
import codecs
import uuid

import httpx

IS_WINDOWS = sys.platform == "win32"
CRYPTPROTECT_UI_FORBIDDEN = 0x01

# 严格限定允许明文 HTTP 且绕过系统代理的本机回环主机名白名单（精确匹配，阻断 localhost.evil.com / 127.0.0.1.evil.com）
LOOPBACK_HOST_WHITELIST: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


# ======================================================================
# 一、全局日志与异常堆栈脱敏器（严防任何日志、报错或响应回显 API Key）
# ======================================================================

_BEARER_HEADER_RE = re.compile(
    r"(Authorization\s*[:=]\s*['\"]?Bearer\s+)[^\s'\",;}\]\r\n]+",
    re.IGNORECASE,
)
_BEARER_INLINE_RE = re.compile(r"(\bBearer\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")
_KV_SECRET_RE = re.compile(
    r"((?:api[_-]?key|x-api-key|access[_-]?token|client[_-]?secret)\s*['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;}&\r\n]{4,})",
    re.IGNORECASE,
)
_URL_QUERY_KEY_RE = re.compile(
    r"([?&](?:api[_-]?key|key|token|access_token)=)([^&#\s'\"\r\n]+)",
    re.IGNORECASE,
)


class _SecretRedactionRegistry:
    """线程安全的活跃敏感凭据脱敏登记表（仅在进程内存维护，用于精确抹除任意非标准格式的用户自定义 Key）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._known_secrets: set[str] = set()

    def register(self, secret: Optional[str]) -> None:
        if not secret:
            return
        cleaned = secret.strip()
        if len(cleaned) < 4:
            return
        with self._lock:
            self._known_secrets.add(cleaned)
            # 控制集合上限，防止长期运行无限增长
            if len(self._known_secrets) > 128:
                oldest = next(iter(self._known_secrets))
                if oldest != cleaned:
                    self._known_secrets.discard(oldest)

    def redact(self, text: str, extra_secrets: Iterable[Optional[str]] = ()) -> str:
        if not text:
            return text
        out = text
        with self._lock:
            candidates = list(self._known_secrets)
        for item in extra_secrets:
            if item and len(item.strip()) >= 4:
                candidates.append(item.strip())

        # 按长度降序替换，防止短子串先替换留下长串尾巴
        for secret in sorted(set(candidates), key=len, reverse=True):
            if secret in out:
                out = out.replace(secret, "[REDACTED_API_KEY]")

        out = _BEARER_HEADER_RE.sub(r"\1[REDACTED_API_KEY]", out)
        out = _BEARER_INLINE_RE.sub(r"\1[REDACTED_API_KEY]", out)
        out = _SK_TOKEN_RE.sub("sk-[REDACTED]", out)
        out = _KV_SECRET_RE.sub(r"\1[REDACTED_API_KEY]", out)
        out = _URL_QUERY_KEY_RE.sub(r"\1[REDACTED_API_KEY]", out)
        return out


_REDACTOR = _SecretRedactionRegistry()


def register_secret_for_redaction(secret: Optional[str]) -> None:
    """将敏感凭据登记入全局脱敏器。"""
    _REDACTOR.register(secret)


def redact_sensitive_text(text: str, extra_secrets: Iterable[Optional[str]] = ()) -> str:
    """对任意日志文本、异常消息或堆栈字符串执行严格脱敏。"""
    return _REDACTOR.redact(text, extra_secrets=extra_secrets)


class SensitiveDataLogFilter(logging.Filter):
    """挂载到 logging.Logger 的强制脱敏过滤器，同时清洗 msg、格式化参数与异常堆栈 exc_info。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = redact_sensitive_text(rendered)
            record.args = ()
            if record.exc_info:
                exc_lines = traceback.format_exception(*record.exc_info)
                record.exc_text = redact_sensitive_text("".join(exc_lines)).rstrip("\n")
                record.exc_info = None
            elif record.exc_text:
                record.exc_text = redact_sensitive_text(record.exc_text)
        except Exception:  # noqa: BLE001
            record.msg = "[LOG_REDACTED_ON_FORMAT_ERROR]"
            record.args = ()
            record.exc_info = None
        return True


_LOG_FILTER_INSTALLED = False
_LOG_FILTER_LOCK = threading.Lock()


def install_byok_log_redaction() -> None:
    """幂等挂载全局敏感信息日志脱敏过滤器，并压制 httpx/httpcore 低级别请求日志防止泄露头信息。"""
    global _LOG_FILTER_INSTALLED
    with _LOG_FILTER_LOCK:
        if _LOG_FILTER_INSTALLED:
            return
        flt = SensitiveDataLogFilter()
        for logger_name in (
            "paperpilot",
            "paperpilot.byok",
            "paperpilot.query_expander",
            "paperpilot.ai_writer",
            "httpx",
            "httpcore",
        ):
            lg = logging.getLogger(logger_name)
            lg.addFilter(flt)
        # 强制提升 httpx / httpcore 日志级别至 WARNING，禁止其 INFO/DEBUG 级别输出请求行
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        _LOG_FILTER_INSTALLED = True


install_byok_log_redaction()
logger = logging.getLogger("paperpilot.byok")


# ======================================================================
# 二、Windows 原生 DPAPI 加密原语（绑定 Base URL 作为密码学附加熵）
# ======================================================================

if IS_WINDOWS:
    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _dpapi_encrypt(plaintext: str, bound_base_url: str) -> Optional[str]:
    """使用 Windows DPAPI 加密 API Key，并以 bound_base_url 作为附加熵强绑定。"""
    if not IS_WINDOWS or not plaintext:
        return None
    raw_bytes = plaintext.encode("utf-8")
    entropy_bytes = f"PaperPilot::BYOK::v1::{bound_base_url}".encode("utf-8")

    in_buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
    ent_buf = ctypes.create_string_buffer(entropy_bytes, len(entropy_bytes))
    blob_in = _DATA_BLOB(len(raw_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_ent = _DATA_BLOB(len(entropy_bytes), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()

    ok = _crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "PaperPilot_BYOK_Credential",
        ctypes.byref(blob_ent),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        return None
    try:
        cipher_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return base64.b64encode(cipher_bytes).decode("ascii")
    finally:
        if blob_out.pbData:
            _kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _dpapi_decrypt(cipher_b64: str, expected_bound_base_url: str) -> Optional[str]:
    """使用 Windows DPAPI 解密 API Key；若 base_url 被篡改导致附加熵不匹配则直接解密失败返回 None。"""
    if not IS_WINDOWS or not cipher_b64:
        return None
    try:
        cipher_bytes = base64.b64decode(cipher_b64.encode("ascii"), validate=True)
    except Exception:  # noqa: BLE001
        return None
    if not cipher_bytes:
        return None

    entropy_bytes = f"PaperPilot::BYOK::v1::{expected_bound_base_url}".encode("utf-8")
    in_buf = ctypes.create_string_buffer(cipher_bytes, len(cipher_bytes))
    ent_buf = ctypes.create_string_buffer(entropy_bytes, len(entropy_bytes))
    blob_in = _DATA_BLOB(len(cipher_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_ent = _DATA_BLOB(len(entropy_bytes), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()

    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        ctypes.byref(blob_ent),
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        return None
    try:
        plain_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return plain_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    finally:
        if blob_out.pbData:
            _kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


# ======================================================================
# 三、URL 协议安全校验与回环/远程代理策略推导
# ======================================================================


class ByokError(Exception):
    """所有 BYOK 适配层异常基类（保证消息均已脱敏）。"""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        clean_msg = redact_sensitive_text(message)
        super().__init__(clean_msg)
        self.code = code
        self.message = clean_msg
        self.status_code = status_code


class ByokSecurityPolicyError(ByokError):
    """违反 URL 协议限制、内嵌凭据、密钥绑定或重定向防护策略。"""


def format_upstream_http_error_message(
    status_code: int,
    raw_body: str,
    *,
    api_key: Optional[str] = None,
) -> str:
    """
    从上游非 2xx HTTP 响应体中安全提取并脱敏关键错误信息。
    优先解析 JSON 中的 error.code、error.message、code、message；
    若非合法 JSON，则截取前 200 字符纯文本。
    """
    base = f"模型服务返回错误状态 (HTTP {status_code})"
    err_code = ""
    err_msg = ""

    stripped = (raw_body or "").strip()
    if stripped:
        parsed: Any = None
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None

        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                raw_code = err_obj.get("code")
                raw_msg = err_obj.get("message")
                if raw_code is not None and str(raw_code).strip():
                    err_code = str(raw_code).strip()
                if raw_msg is not None and str(raw_msg).strip():
                    err_msg = str(raw_msg).strip()
            if not err_code:
                raw_code = parsed.get("code")
                if raw_code is not None and str(raw_code).strip():
                    err_code = str(raw_code).strip()
            if not err_msg:
                raw_msg = parsed.get("message")
                if raw_msg is not None and str(raw_msg).strip():
                    err_msg = str(raw_msg).strip()
                elif isinstance(err_obj, str) and err_obj.strip():
                    err_msg = err_obj.strip()
        else:
            err_msg = stripped[:200]

    extra_secrets: tuple[Optional[str], ...] = (api_key,) if api_key else ()
    clean_code = (
        redact_sensitive_text(" ".join(err_code.split()), extra_secrets=extra_secrets)[:80]
        if err_code
        else ""
    )
    clean_msg = (
        redact_sensitive_text(" ".join(err_msg.split()), extra_secrets=extra_secrets)[:300]
        if err_msg
        else ""
    )

    if clean_code and clean_msg:
        result = f"{base} [{clean_code}]: {clean_msg}"
    elif clean_code:
        result = f"{base} [{clean_code}]"
    elif clean_msg:
        result = f"{base}: {clean_msg}"
    else:
        result = base

    # 针对 ModelNotOpen 或常见 404 模型未找到错误附加简短排查提示
    lower_code = clean_code.lower()
    lower_msg = clean_msg.lower()
    is_model_not_open = (
        "modelnotopen" in lower_code
        or "model_not_found" in lower_code
        or (
            status_code == 404
            and any(
                kw in lower_msg
                for kw in ("modelnotopen", "model not found", "does not exist", "not open")
            )
        )
    )
    if is_model_not_open:
        result = f"{result}\n请检查控制台是否已开通该模型或 Endpoint ID 是否正确。"

    return result


class ByokUpstreamError(ByokError):
    """上游模型服务连接失败、超时、重定向拦截或返回非 2xx HTTP 状态码。"""


@dataclass(frozen=True)
class EndpointSecurityPolicy:
    normalized_base_url: str
    target_url: str
    scheme: str
    hostname: str
    port: Optional[int]
    is_loopback: bool
    trust_env: bool
    follow_redirects: bool = False


def resolve_endpoint_security_policy(
    raw_url: str,
    *,
    append_chat_completions: bool = True,
) -> EndpointSecurityPolicy:
    """
    严格解析并校验模型服务 URL：
    1. 仅允许 http / https，严禁在 URL 中嵌入 username:password@ 或查询串；
    2. 仅精确匹配 `localhost` / `127.0.0.1` / `::1` 视为本机回环：允许 HTTP 或 HTTPS，且强制 `trust_env=False`；
    3. 任何非本机回环主机（含公网域名、局域网 IP、`localhost.evil.com`、`127.0.0.1.evil.com`）：
       强制要求 `HTTPS`，若为 `HTTP` 立即抛出 `REMOTE_HTTPS_REQUIRED`，且配置 `trust_env=True`；
    4. 统一 `follow_redirects=False`。
    """
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ByokSecurityPolicyError(
            code="EMPTY_BASE_URL",
            message="模型服务 Base URL 不能为空",
            status_code=422,
        )
    if any(ch in cleaned for ch in ("\r", "\n", "\t", "\x00")):
        raise ByokSecurityPolicyError(
            code="INVALID_URL_CONTROL_CHARS",
            message="URL 包含非法控制字符",
            status_code=422,
        )
    if "://" not in cleaned:
        raise ByokSecurityPolicyError(
            code="INVALID_URL_SCHEME",
            message="URL 必须显式包含协议头（如 https://... 或本机 http://127.0.0.1:...）",
            status_code=422,
        )

    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise ByokSecurityPolicyError(
            code="MALFORMED_URL",
            message=f"URL 格式不合法: {redact_sensitive_text(str(exc))}",
            status_code=422,
        ) from None

    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ByokSecurityPolicyError(
            code="UNSUPPORTED_URL_SCHEME",
            message=f"不支持的协议 '{scheme}'，仅允许 HTTPS（或本机回环 HTTP）",
            status_code=422,
        )

    if parts.username is not None or parts.password is not None:
        raise ByokSecurityPolicyError(
            code="URL_EMBEDDED_CREDENTIALS_FORBIDDEN",
            message="严禁在 Base URL 中内嵌用户名或密钥凭据",
            status_code=422,
        )

    if parts.query or parts.fragment:
        raise ByokSecurityPolicyError(
            code="URL_QUERY_OR_FRAGMENT_FORBIDDEN",
            message="Base URL 不得包含查询参数（?key=...）或锚点片段，请通过独立的 API Key 字段配置密钥",
            status_code=422,
        )

    try:
        port = parts.port
    except ValueError:
        raise ByokSecurityPolicyError(
            code="INVALID_URL_PORT",
            message="URL 端口号超出合法范围 (1..65535)",
            status_code=422,
        ) from None

    hostname = (parts.hostname or "").strip().lower()
    if not hostname:
        raise ByokSecurityPolicyError(
            code="MISSING_URL_HOST",
            message="URL 缺少有效的主机名",
            status_code=422,
        )

    is_loopback = hostname in LOOPBACK_HOST_WHITELIST
    if not is_loopback and scheme != "https":
        raise ByokSecurityPolicyError(
            code="REMOTE_HTTPS_REQUIRED",
            message=(
                f"安全策略拦截：远程主机 '{hostname}' 强制要求使用 HTTPS 加密协议；"
                "仅本机回环地址（localhost / 127.0.0.1 / ::1）允许使用 HTTP。"
            ),
            status_code=422,
        )

    # 归一化默认端口（http:80, https:443），保留非默认端口
    effective_port = port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        effective_port = None

    host_expr = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_expr}:{effective_port}" if effective_port is not None else host_expr

    raw_path = (parts.path or "").rstrip("/")
    if append_chat_completions:
        if raw_path.lower().endswith("/chat/completions"):
            base_path = raw_path[: -len("/chat/completions")].rstrip("/")
        else:
            base_path = raw_path
        normalized_base = f"{scheme}://{netloc}{base_path}"
        target_url = f"{normalized_base}/chat/completions"
    else:
        normalized_base = f"{scheme}://{netloc}{raw_path}"
        target_url = normalized_base

    return EndpointSecurityPolicy(
        normalized_base_url=normalized_base,
        target_url=target_url,
        scheme=scheme,
        hostname=hostname,
        port=effective_port,
        is_loopback=is_loopback,
        trust_env=(not is_loopback),
        follow_redirects=False,
    )


# ======================================================================
# 四、外置独立 BYOK 凭据管理器（零 SQLite 写入 + 强绑定防旧 Key 跨域名泄露）
# ======================================================================


@dataclass(frozen=True)
class ByokPublicStatus:
    configured: bool
    base_url: str
    model: str
    has_api_key: bool
    is_loopback: Optional[bool]
    trust_env: Optional[bool]
    follow_redirects: bool
    storage_backend: str
    config_file_path: str
    updated_at: Optional[float]
    api_key_cleared_on_url_change: bool = False
    api_key_decrypt_failed: bool = False
    api_key_needs_reentry: bool = False
    api_key_status_message: Optional[str] = None


@dataclass(frozen=True)
class BoundByokCredentials:
    base_url: str
    target_url: str
    model: str
    api_key: Optional[str]
    policy: EndpointSecurityPolicy


class ByokConfigManager:
    """
    外置独立目录 BYOK 配置管理器：
    - 存储路径：`paths.byok_config_path`（位于 `%LOCALAPPDATA%\\CitePeg\\byok\\provider_config.json` 或测试外置目录），
      与 `paperpilot.db` 彻底物理隔离；
    - `api_key` 与 `normalized_base_url` 强绑定：修改 `base_url` 时若未提供新密钥，强制清空旧密钥（或按严格标志报错拦截）。
    """

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path.resolve()
        self._lock = threading.RLock()
        self._base_url: str = ""
        self._model: str = ""
        self._api_key: Optional[str] = None
        self._bound_base_url: str = ""
        self._storage_backend: str = "win32_dpapi" if IS_WINDOWS else "memory_ephemeral"
        self._updated_at: Optional[float] = None
        self._api_key_decrypt_failed: bool = False
        self._api_key_status_message: Optional[str] = None
        self._load_from_disk_if_present()

    def __repr__(self) -> str:
        return (
            f"<ByokConfigManager base_url={self._base_url!r} model={self._model!r} "
            f"has_api_key={bool(self._api_key)}>"
        )

    def _load_from_disk_if_present(self) -> None:
        with self._lock:
            if not self.config_path.is_file():
                return
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return
                saved_url = str(raw.get("base_url") or "").strip()
                saved_model = str(raw.get("model") or "").strip()
                if not saved_url:
                    return
                policy = resolve_endpoint_security_policy(saved_url, append_chat_completions=True)
                norm_url = policy.normalized_base_url

                restored_key: Optional[str] = None
                decrypt_failed = False
                status_message: Optional[str] = None
                enc_b64 = raw.get("encrypted_api_key")
                has_enc_flag = bool(raw.get("has_encrypted_api_key"))
                if isinstance(enc_b64, str) and enc_b64.strip():
                    try:
                        restored_key = _dpapi_decrypt(
                            enc_b64.strip(), expected_bound_base_url=norm_url
                        )
                    except Exception as dec_exc:  # noqa: BLE001
                        restored_key = None
                        logger.warning(
                            "byok_dpapi_decrypt_exception reason=%s",
                            redact_sensitive_text(f"{type(dec_exc).__name__}: {dec_exc}"),
                        )
                    if restored_key:
                        register_secret_for_redaction(restored_key)
                    else:
                        decrypt_failed = True
                        status_message = (
                            "本地保存的 API Key 解密失败（可能是换机、重装系统、切换 Windows 账户或密文已损坏），"
                            "当前已降级为“密钥待重新填写”状态，现有项目与 PDF 数据可正常读取。"
                        )
                        logger.warning("byok_dpapi_decrypt_failed_fallback base_url=%s", norm_url)
                elif has_enc_flag:
                    decrypt_failed = True
                    status_message = (
                        "本地保存的 API Key 密文缺失或格式异常，"
                        "当前已降级为“密钥待重新填写”状态，现有项目与 PDF 数据可正常读取。"
                    )
                    logger.warning("byok_dpapi_ciphertext_missing_fallback base_url=%s", norm_url)

                self._base_url = norm_url
                self._model = saved_model or "gpt-4o-mini"
                self._api_key = restored_key
                self._bound_base_url = norm_url if restored_key else ""
                self._api_key_decrypt_failed = decrypt_failed
                self._api_key_status_message = status_message
                upd = raw.get("updated_at")
                self._updated_at = float(upd) if isinstance(upd, (int, float)) else None
            except Exception as exc:  # noqa: BLE001
                self._api_key = None
                self._bound_base_url = ""
                self._api_key_decrypt_failed = True
                self._api_key_status_message = (
                    "本地 BYOK 配置文件无法解析或已损坏，已降级为“密钥待重新填写”状态，"
                    "现有项目与 PDF 数据可正常读取。"
                )
                logger.warning(
                    "byok_config_load_skipped reason=%s",
                    redact_sensitive_text(f"{type(exc).__name__}: {exc}"),
                )

    def _persist_to_disk_locked(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        enc_b64: Optional[str] = None
        if self._api_key and self._bound_base_url == self._base_url and self._base_url:
            enc_b64 = _dpapi_encrypt(self._api_key, bound_base_url=self._base_url)

        # 铁律：磁盘 JSON 中永远不出现明文 `api_key` 键！仅允许写入 DPAPI 密文 `encrypted_api_key`
        disk_payload = {
            "schema": "paperpilot.byok.v1",
            "base_url": self._base_url,
            "model": self._model,
            "has_encrypted_api_key": bool(enc_b64),
            "encrypted_api_key": enc_b64,
            "storage_backend": "win32_dpapi" if enc_b64 is not None or IS_WINDOWS else "memory_ephemeral",
            "updated_at": self._updated_at,
        }
        tmp_path = self.config_path.parent / f".provider_config.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with tmp_path.open("w", encoding="utf-8") as f:
                json.dump(disk_payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.config_path)
        finally:
            with contextlib.suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

    def get_public_status(self, *, api_key_cleared_on_url_change: bool = False) -> ByokPublicStatus:
        with self._lock:
            configured = bool(self._base_url and self._model)
            is_loopback: Optional[bool] = None
            trust_env: Optional[bool] = None
            if self._base_url:
                with contextlib.suppress(ByokSecurityPolicyError):
                    pol = resolve_endpoint_security_policy(self._base_url, append_chat_completions=True)
                    is_loopback = pol.is_loopback
                    trust_env = pol.trust_env
            has_valid_key = bool(
                self._api_key and self._base_url and self._bound_base_url == self._base_url
            )
            return ByokPublicStatus(
                configured=configured,
                base_url=self._base_url,
                model=self._model,
                has_api_key=has_valid_key,
                is_loopback=is_loopback,
                trust_env=trust_env,
                follow_redirects=False,
                storage_backend=self._storage_backend,
                config_file_path=str(self.config_path),
                updated_at=self._updated_at,
                api_key_cleared_on_url_change=api_key_cleared_on_url_change,
                api_key_decrypt_failed=self._api_key_decrypt_failed,
                api_key_needs_reentry=self._api_key_decrypt_failed and not has_valid_key,
                api_key_status_message=self._api_key_status_message if not has_valid_key else None,
            )

    def update_config(
        self,
        *,
        base_url: str,
        model: str,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
        require_reconfirm_on_url_change: bool = False,
    ) -> ByokPublicStatus:
        """
        更新并持久化外置 BYOK 配置：
        - 先执行 URL 协议安全强校验（远程 HTTP 直接 422 拒绝）；
        - 若 `base_url` 发生改变且未提供新的非空 `api_key`：
          * 当 `require_reconfirm_on_url_change=True` 且存在旧密钥时，抛出 409 `API_KEY_RECONFIRM_REQUIRED`；
          * 默认立即彻底抹除旧密钥（内存 + 磁盘），返回 `api_key_cleared_on_url_change=True`，绝不让旧 Key 关联新 URL。
        """
        if api_key:
            register_secret_for_redaction(api_key)

        clean_model = (model or "").strip()
        if not clean_model:
            raise ByokSecurityPolicyError(
                code="EMPTY_MODEL_ID",
                message="模型名称 (model) 不能为空",
                status_code=422,
            )

        policy = resolve_endpoint_security_policy(base_url, append_chat_completions=True)
        new_norm_url = policy.normalized_base_url

        with self._lock:
            had_old_key = bool(self._api_key)
            url_changed = bool(self._base_url != new_norm_url)
            cleared_by_url_change = False

            if clear_api_key or (api_key is not None and api_key.strip() == ""):
                next_key = None
                next_bound_url = ""
                if url_changed and had_old_key:
                    cleared_by_url_change = True
            elif api_key is not None and api_key.strip() != "":
                next_key = api_key.strip()
                register_secret_for_redaction(next_key)
                next_bound_url = new_norm_url
            else:
                # 调用方未传新 api_key (api_key is None)
                if not url_changed and had_old_key and self._bound_base_url == new_norm_url:
                    next_key = self._api_key
                    next_bound_url = new_norm_url
                elif url_changed and had_old_key:
                    if require_reconfirm_on_url_change:
                        raise ByokSecurityPolicyError(
                            code="API_KEY_RECONFIRM_REQUIRED",
                            message=(
                                "检测到 Base URL 已变更：为防止旧 API Key 泄露至新域名，"
                                "请重新输入新服务的 API Key 或确认清空旧密钥。"
                            ),
                            status_code=409,
                        )
                    # 强制清空旧 Key，绝不静默继承给新 URL
                    next_key = None
                    next_bound_url = ""
                    cleared_by_url_change = True
                else:
                    next_key = None
                    next_bound_url = ""

            self._base_url = new_norm_url
            self._model = clean_model
            self._api_key = next_key
            self._bound_base_url = next_bound_url
            if clear_api_key or next_key is not None or cleared_by_url_change:
                self._api_key_decrypt_failed = False
                self._api_key_status_message = None
            self._updated_at = time.time()
            self._persist_to_disk_locked()
            return self.get_public_status(api_key_cleared_on_url_change=cleared_by_url_change)

    def clear_config(self) -> ByokPublicStatus:
        """彻底清空内存与外置磁盘中的 BYOK 配置及加密密钥。"""
        with self._lock:
            self._base_url = ""
            self._model = ""
            self._api_key = None
            self._bound_base_url = ""
            self._api_key_decrypt_failed = False
            self._api_key_status_message = None
            self._updated_at = time.time()
            with contextlib.suppress(OSError):
                if self.config_path.exists():
                    self.config_path.unlink(missing_ok=True)
            return self.get_public_status(api_key_cleared_on_url_change=False)

    def resolve_bound_credentials_for_call(self) -> BoundByokCredentials:
        """供运行期业务模块（如查询扩展）读取当前已校验且 URL 绑定一致的凭据快照。"""
        with self._lock:
            if not self._base_url or not self._model:
                raise ByokSecurityPolicyError(
                    code="byok_not_configured",
                    message="尚未配置 BYOK 模型服务（Base URL / Model）",
                    status_code=400,
                )
            policy = resolve_endpoint_security_policy(self._base_url, append_chat_completions=True)
            # 二次强绑定断言：只有 _bound_base_url 与当前规范化 URL 逐字符一致才允许取出 _api_key
            safe_key: Optional[str] = None
            if self._api_key and self._bound_base_url == policy.normalized_base_url:
                safe_key = self._api_key
            return BoundByokCredentials(
                base_url=policy.normalized_base_url,
                target_url=policy.target_url,
                model=self._model,
                api_key=safe_key,
                policy=policy,
            )

    def resolve_credentials_for_connectivity_test(
        self,
        *,
        test_base_url: Optional[str] = None,
        test_model: Optional[str] = None,
        test_api_key: Optional[str] = None,
    ) -> tuple[BoundByokCredentials, bool]:
        """
        供连通性测试解析凭据（防“弹窗修改 URL 后点测试泄露已存旧 Key”漏洞）：
        - 若未传 `test_base_url`，使用已保存的 `base_url`；
        - 若传入了 `test_api_key`（非空），使用该新 Key；
        - 若 `test_api_key` 为空/None：仅当规范化 `test_base_url` 与已保存的 `_bound_base_url` **完全一致**时，
          才允许复用已保存的 `_api_key`；一旦测试 URL 与已存 URL 不同，严禁携带旧 `_api_key`（返回 `used_saved_key=False`）！
        """
        if test_api_key:
            register_secret_for_redaction(test_api_key)

        with self._lock:
            raw_url = (test_base_url if test_base_url is not None else self._base_url).strip()
            raw_model = (test_model if test_model is not None else self._model).strip()
            if not raw_url:
                raise ByokSecurityPolicyError(
                    code="EMPTY_BASE_URL",
                    message="请填写待测试的模型服务 Base URL",
                    status_code=422,
                )
            if not raw_model:
                raise ByokSecurityPolicyError(
                    code="EMPTY_MODEL_ID",
                    message="请填写待测试的模型名称 (model)",
                    status_code=422,
                )

            policy = resolve_endpoint_security_policy(raw_url, append_chat_completions=True)

            used_saved_key = False
            effective_key: Optional[str] = None
            if test_api_key is not None and test_api_key.strip() != "":
                effective_key = test_api_key.strip()
                register_secret_for_redaction(effective_key)
            elif test_api_key is None:
                # 仅当测试 URL 与已保存且绑定的 URL 完全一致时，才允许复用已保存的密钥
                if (
                    self._api_key
                    and self._base_url
                    and self._bound_base_url == policy.normalized_base_url
                    and self._base_url == policy.normalized_base_url
                ):
                    effective_key = self._api_key
                    used_saved_key = True

            creds = BoundByokCredentials(
                base_url=policy.normalized_base_url,
                target_url=policy.target_url,
                model=raw_model,
                api_key=effective_key,
                policy=policy,
            )
            return creds, used_saved_key


# ======================================================================
# 五、双连接池隔离 OpenAI-compatible 异步 HTTP 适配层
# ======================================================================


@dataclass(frozen=True)
class ByokJsonCallResult:
    status_code: int
    raw_text: str
    parsed_json: Any
    latency_ms: float
    is_loopback: bool
    trust_env: bool
    normalized_base_url: str


class ByokHttpClientAdapter:
    """
    统一无状态 BYOK HTTP 传输适配器：
    - 维护两个物理隔离的长连接 `httpx.AsyncClient`：
      1) `_loopback_client`: `trust_env=False`, `follow_redirects=False`（专供 `localhost` / `127.0.0.1` / `::1` 直连，彻底绕过系统代理/VPN）；
      2) `_remote_client`:   `trust_env=True`,  `follow_redirects=False`（专供远程 `HTTPS` 服务，正常遵循系统代理）；
    - 默认零自动重试（由调用方传入独立 `timeout_sec` 与取消上下文）；
    - 任何 3xx 重定向响应均被拦截为 `ByokUpstreamError(code="upstream_redirect_blocked_3xx")`，严防凭据跨站泄露；
    - 全链路异常消息与日志 100% 脱敏。
    """

    def __init__(
        self,
        *,
        max_connections: int = 20,
        max_keepalive_connections: int = 10,
    ) -> None:
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
        )
        self._loopback_client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            limits=limits,
        )
        self._remote_client = httpx.AsyncClient(
            trust_env=True,
            follow_redirects=False,
            limits=limits,
        )

    def inspect_client_policies(self) -> dict[str, dict[str, bool]]:
        """供健康检查与安全验收直接核验双客户端底层 `trust_env` 与 `follow_redirects` 属性。"""
        return {
            "loopback_client": {
                "trust_env": bool(self._loopback_client._trust_env),  # noqa: SLF001
                "follow_redirects": bool(self._loopback_client.follow_redirects),
            },
            "remote_client": {
                "trust_env": bool(self._remote_client._trust_env),  # noqa: SLF001
                "follow_redirects": bool(self._remote_client.follow_redirects),
            },
        }

    def select_client_for_policy(self, policy: EndpointSecurityPolicy) -> httpx.AsyncClient:
        if policy.is_loopback:
            return self._loopback_client
        if policy.scheme != "https":
            raise ByokSecurityPolicyError(
                code="REMOTE_HTTPS_REQUIRED",
                message="远程主机必须使用 HTTPS 协议",
                status_code=422,
            )
        return self._remote_client

    async def post_json(
        self,
        *,
        raw_url: str,
        payload: dict[str, Any],
        api_key: Optional[str],
        timeout_sec: float,
        append_chat_completions: bool = True,
    ) -> ByokJsonCallResult:
        """
        向经过安全策略校验的端点发送单次 JSON POST 请求（零重试、零重定向、零密钥日志泄露）。
        """
        if api_key:
            register_secret_for_redaction(api_key)

        policy = resolve_endpoint_security_policy(
            raw_url,
            append_chat_completions=append_chat_completions,
        )
        client = self.select_client_for_policy(policy)

        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        safe_timeout = max(0.05, float(timeout_sec))
        t0 = time.perf_counter()

        try:
            resp = await client.post(
                policy.target_url,
                json=payload,
                headers=headers,
                timeout=safe_timeout,
            )
        except httpx.TimeoutException:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            raise ByokUpstreamError(
                code="upstream_timeout",
                message=f"请求模型服务超时 ({elapsed} ms)",
                status_code=504,
            ) from None
        except httpx.HTTPError as exc:
            clean_err = redact_sensitive_text(f"{type(exc).__name__}: {exc}", extra_secrets=(api_key,))
            raise ByokUpstreamError(
                code=f"upstream_network_error:{type(exc).__name__}",
                message=f"连接模型服务失败: {clean_err}",
                status_code=502,
            ) from None
        except Exception as exc:  # noqa: BLE001
            clean_err = redact_sensitive_text(f"{type(exc).__name__}: {exc}", extra_secrets=(api_key,))
            raise ByokUpstreamError(
                code=f"upstream_error:{type(exc).__name__}",
                message=f"请求模型服务异常: {clean_err}",
                status_code=502,
            ) from None

        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)

        # 严格拦截所有 3xx HTTP 重定向，绝不跟随跳转，防止 Authorization Bearer 头泄露到第三方域名
        if 300 <= resp.status_code < 400:
            logger.warning(
                "byok_redirect_blocked status=%d base_url=%s latency_ms=%.2f",
                resp.status_code,
                policy.normalized_base_url,
                elapsed,
            )
            raise ByokUpstreamError(
                code=f"upstream_redirect_blocked_{resp.status_code}",
                message=(
                    f"安全拦截：模型服务返回了 HTTP {resp.status_code} 重定向，"
                    "为防止 Authorization 密钥跨站泄露已阻断跳转，请直接填写最终 API 地址。"
                ),
                status_code=502,
            )

        if resp.status_code == 429:
            raise ByokUpstreamError(
                code="upstream_http_429",
                message="模型服务触发速率限制 (HTTP 429)",
                status_code=429,
            )

        if resp.status_code in (401, 403):
            raise ByokUpstreamError(
                code=f"upstream_http_{resp.status_code}",
                message=f"模型服务鉴权失败 (HTTP {resp.status_code})，请检查 API Key 是否有效",
                status_code=resp.status_code,
            )

        if resp.status_code >= 400:
            raise ByokUpstreamError(
                code=f"upstream_http_{resp.status_code}",
                message=format_upstream_http_error_message(
                    resp.status_code,
                    resp.text,
                    api_key=api_key,
                ),
                status_code=502 if resp.status_code >= 500 else resp.status_code,
            )

        body_text = resp.text
        try:
            parsed = json.loads(body_text)
        except json.JSONDecodeError:
            raise ByokUpstreamError(
                code="parse_error:JSONDecodeError",
                message="模型服务响应不是合法的 JSON 格式",
                status_code=502,
            ) from None

        return ByokJsonCallResult(
            status_code=resp.status_code,
            raw_text=body_text,
            parsed_json=parsed,
            latency_ms=elapsed,
            is_loopback=policy.is_loopback,
            trust_env=policy.trust_env,
            normalized_base_url=policy.normalized_base_url,
        )

    async def test_chat_connectivity(
        self,
        creds: BoundByokCredentials,
        *,
        timeout_sec: float = 5.0,
    ) -> dict[str, Any]:
        """发送最小化 OpenAI-compatible Chat Completions 探针请求校验连通性。"""
        payload = {
            "model": creds.model,
            "messages": [
                {"role": "user", "content": "Reply with OK."},
            ],
            "temperature": 0.0,
            "max_tokens": 8,
            "stream": False,
        }
        res = await self.post_json(
            raw_url=creds.base_url,
            payload=payload,
            api_key=creds.api_key,
            timeout_sec=timeout_sec,
            append_chat_completions=True,
        )
        reply_preview = ""
        if isinstance(res.parsed_json, dict):
            choices = res.parsed_json.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                msg = choices[0].get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    reply_preview = redact_sensitive_text(
                        msg["content"].strip()[:64],
                        extra_secrets=(creds.api_key,),
                    )
        return {
            "ok": True,
            "base_url": creds.base_url,
            "target_url": creds.target_url,
            "model": creds.model,
            "is_loopback": res.is_loopback,
            "trust_env": res.trust_env,
            "follow_redirects": False,
            "latency_ms": res.latency_ms,
            "reply_preview": reply_preview or "OK",
        }

    async def stream_chat_completions(
        self,
        *,
        creds: BoundByokCredentials,
        messages: list[dict[str, str]],
        temperature: float = 0.25,
        max_tokens: Optional[int] = None,
        timeout_sec: float = 30.0,
    ) -> AsyncIterator[tuple[str, Optional[str]]]:
        """
        向经过安全校验的 BYOK OpenAI-compatible 端点发起流式 Chat Completions 请求（stream=True）：
        - 严格遵守回环 trust_env=False / 远程 HTTPS trust_env=True / follow_redirects=False；
        - 使用 codecs.getincrementaldecoder("utf-8") 跨 TCP 分片安全解码多字节 UTF-8（防中文/数学符号/Emoji 截断乱码）；
        - 逐帧产出 `(delta_text, finish_reason)`；全程零自动重试、零密钥泄露。
        """
        if creds.api_key:
            register_secret_for_redaction(creds.api_key)

        policy = resolve_endpoint_security_policy(
            creds.base_url,
            append_chat_completions=True,
        )
        client = self.select_client_for_policy(policy)

        headers: dict[str, str] = {
            "Accept": "text/event-stream, application/json",
            "Content-Type": "application/json",
        }
        if creds.api_key:
            headers["Authorization"] = f"Bearer {creds.api_key}"

        payload: dict[str, Any] = {
            "model": creds.model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens is not None and max_tokens > 0:
            payload["max_tokens"] = int(max_tokens)

        safe_timeout = max(0.2, float(timeout_sec))
        t0 = time.perf_counter()

        try:
            async with client.stream(
                "POST",
                policy.target_url,
                json=payload,
                headers=headers,
                timeout=safe_timeout,
            ) as resp:
                elapsed = round((time.perf_counter() - t0) * 1000.0, 2)

                if 300 <= resp.status_code < 400:
                    logger.warning(
                        "byok_stream_redirect_blocked status=%d base_url=%s latency_ms=%.2f",
                        resp.status_code,
                        policy.normalized_base_url,
                        elapsed,
                    )
                    raise ByokUpstreamError(
                        code=f"upstream_redirect_blocked_{resp.status_code}",
                        message=(
                            f"安全拦截：模型服务返回了 HTTP {resp.status_code} 重定向，"
                            "为防止 Authorization 密钥跨站泄露已阻断跳转。"
                        ),
                        status_code=502,
                    )

                if resp.status_code == 429:
                    raise ByokUpstreamError(
                        code="upstream_http_429",
                        message="模型服务触发速率限制 (HTTP 429)",
                        status_code=429,
                    )

                if resp.status_code in (401, 403):
                    raise ByokUpstreamError(
                        code=f"upstream_http_{resp.status_code}",
                        message=f"模型服务鉴权失败 (HTTP {resp.status_code})，请检查 API Key 是否有效",
                        status_code=resp.status_code,
                    )

                if resp.status_code >= 400:
                    raw_err_bytes = await resp.aread()
                    raw_err_text = raw_err_bytes.decode("utf-8", errors="replace")
                    raise ByokUpstreamError(
                        code=f"upstream_http_{resp.status_code}",
                        message=format_upstream_http_error_message(
                            resp.status_code,
                            raw_err_text,
                            api_key=creds.api_key,
                        ),
                        status_code=502 if resp.status_code >= 500 else resp.status_code,
                    )

                ct = (resp.headers.get("content-type") or "").lower()
                if "application/json" in ct and "text/event-stream" not in ct:
                    raw_bytes = await resp.aread()
                    body_text = raw_bytes.decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(body_text)
                    except json.JSONDecodeError:
                        raise ByokUpstreamError(
                            code="parse_error:JSONDecodeError",
                            message="模型服务响应不是合法的 JSON 格式",
                            status_code=502,
                        ) from None
                    choices = parsed.get("choices") if isinstance(parsed, dict) else None
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        c0 = choices[0]
                        msg = c0.get("message") or c0.get("delta") or {}
                        txt = msg.get("content") if isinstance(msg, dict) else ""
                        f_reason = c0.get("finish_reason")
                        if isinstance(txt, str) and txt:
                            yield txt, (str(f_reason) if f_reason else "stop")
                    return

                utf8_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                line_buf = ""
                done_received = False

                def _extract_sse_line(raw_line: str) -> tuple[bool, Optional[tuple[str, Optional[str]]]]:
                    stripped = raw_line.strip()
                    if not stripped or stripped.startswith(":"):
                        return False, None
                    if not stripped.startswith("data:"):
                        return False, None
                    data_str = stripped[5:].strip()
                    if not data_str:
                        return False, None
                    if data_str == "[DONE]":
                        return True, None
                    try:
                        frame_obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        raise ByokUpstreamError(
                            code="upstream_invalid_sse_json",
                            message="模型流式响应包含损坏的 SSE JSON 分片",
                            status_code=502,
                        ) from None
                    if isinstance(frame_obj, dict) and frame_obj.get("error"):
                        err_info = redact_sensitive_text(
                            str(frame_obj.get("error")),
                            extra_secrets=(creds.api_key,),
                        )
                        raise ByokUpstreamError(
                            code="upstream_stream_error",
                            message=f"模型服务流式生成中断: {err_info[:180]}",
                            status_code=502,
                        )
                    choices = frame_obj.get("choices") if isinstance(frame_obj, dict) else None
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                        return False, None
                    c0 = choices[0]
                    delta_obj = c0.get("delta")
                    content_piece = ""
                    if isinstance(delta_obj, dict) and isinstance(delta_obj.get("content"), str):
                        content_piece = delta_obj["content"]
                    elif isinstance(c0.get("message"), dict) and isinstance(c0["message"].get("content"), str):
                        content_piece = c0["message"]["content"]
                    finish_r = c0.get("finish_reason")
                    finish_str = str(finish_r) if finish_r is not None else None
                    if content_piece or finish_str:
                        return False, (content_piece, finish_str)
                    return False, None

                async for byte_chunk in resp.aiter_bytes():
                    if not byte_chunk:
                        continue
                    line_buf += utf8_decoder.decode(byte_chunk, final=False)
                    while "\n" in line_buf:
                        one_line, line_buf = line_buf.split("\n", 1)
                        is_done, extracted = _extract_sse_line(one_line.rstrip("\r"))
                        if extracted is not None:
                            yield extracted
                        if is_done:
                            done_received = True
                            break
                    if done_received:
                        break

                if not done_received:
                    line_buf += utf8_decoder.decode(b"", final=True)
                    if line_buf.strip():
                        for rem_line in line_buf.splitlines():
                            is_done, extracted = _extract_sse_line(rem_line)
                            if extracted is not None:
                                yield extracted
                            if is_done:
                                break

        except ByokError:
            raise
        except httpx.TimeoutException:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            raise ByokUpstreamError(
                code="upstream_timeout",
                message=f"流式请求模型服务超时 ({elapsed} ms)",
                status_code=504,
            ) from None
        except httpx.HTTPError as exc:
            clean_err = redact_sensitive_text(f"{type(exc).__name__}: {exc}", extra_secrets=(creds.api_key,))
            raise ByokUpstreamError(
                code=f"upstream_network_error:{type(exc).__name__}",
                message=f"流式连接模型服务失败: {clean_err}",
                status_code=502,
            ) from None
        except Exception as exc:  # noqa: BLE001
            clean_err = redact_sensitive_text(f"{type(exc).__name__}: {exc}", extra_secrets=(creds.api_key,))
            raise ByokUpstreamError(
                code=f"upstream_error:{type(exc).__name__}",
                message=f"流式请求模型服务异常: {clean_err}",
                status_code=502,
            ) from None

    async def aclose(self) -> None:
        await self._loopback_client.aclose()
        await self._remote_client.aclose()
