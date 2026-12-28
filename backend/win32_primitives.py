"""
CitePeg · 引锚 v1.0.0 — Windows 平台单实例互斥锁与 Job Object 防孤儿进程原语（Milestone 2.1 稳定性加固）：
1. SingleInstanceGuard:
   - 基于规范化外置数据目录路径 SHA-256 哈希创建 Windows 命名互斥锁（CreateMutexW），
     天然兼容含中文与空格路径，且不影响自动化测试多数据目录并发隔离；
   - 显式清除互斥锁句柄的 HANDLE_FLAG_INHERIT，防止子进程意外继承锁句柄；
   - 配合原子写入的运行时端口记录文件（仅存 pid/host/port/url/started_at，严禁写入任何 Session Token），
     支持二次误双击启动时快速发现已有实例、拉起浏览器并干净退出。
2. WindowsJobObjectGuard:
   - 创建匿名 Windows Job Object 并设置 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE（显式清除句柄继承标志）；
   - 将所有 PDF 解析 worker 子进程绑定至该 Job Object，确保即便主进程 CitePeg.exe 被任务管理器或
     taskkill /F 强杀（不走 FastAPI lifespan），操作系统内核也会自动销毁全部 worker，零孤儿进程残留。
"""

from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time
from typing import Any, Optional
import uuid

IS_WINDOWS = sys.platform == "win32"

ERROR_ALREADY_EXISTS = 183
HANDLE_FLAG_INHERIT = 0x00000001
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

RUNTIME_ENDPOINT_FILENAME = "runtime_instance.json"


if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE

    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    _kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _kernel32.SetHandleInformation.restype = wintypes.BOOL

    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def compute_data_dir_mutex_name(data_dir: Path) -> str:
    """按外置数据目录规范化路径生成唯一哈希互斥锁名称，确保不同数据目录测试实例互不干扰。"""
    norm_path = os.path.normcase(os.path.abspath(str(data_dir.resolve())))
    digest = hashlib.sha256(norm_path.encode("utf-8")).hexdigest()[:24]
    return f"Local\\CitePeg_SingleInstance_{digest}"


def is_pid_alive(pid: int) -> bool:
    """检查指定操作系统进程 PID 是否仍然存活。"""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        h_proc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h_proc:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            if not _kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(h_proc)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, 0)
        return True
    return False


def is_local_port_listening(port: int, timeout_sec: float = 0.25) -> bool:
    """探测 127.0.0.1:<port> 是否处于活跃监听状态。"""
    if not (1 <= int(port) <= 65535):
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout_sec):
            return True
    except OSError:
        return False


class SingleInstanceGuard:
    """
    同数据目录单实例门禁：
    - 主实例持有命名 Mutex 句柄并在绑定端口后原子写入 runtime_instance.json；
    - 重复启动实例检测到 ERROR_ALREADY_EXISTS 后轮询读取已有实例监听地址，供拉起浏览器后干净退出。
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.mutex_name = compute_data_dir_mutex_name(self.data_dir)
        self.runtime_file = self.data_dir / RUNTIME_ENDPOINT_FILENAME
        self._mutex_handle: Optional[int] = None
        self.already_running: bool = False

        if IS_WINDOWS:
            ctypes.set_last_error(0)
            handle = _kernel32.CreateMutexW(None, False, self.mutex_name)
            last_err = ctypes.get_last_error()
            if not handle:
                raise OSError(f"CreateMutexW 失败 (winerror={last_err}, name={self.mutex_name})")
            # 严禁子进程继承单实例互斥锁句柄
            _kernel32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0)
            self._mutex_handle = int(handle)
            self.already_running = last_err == ERROR_ALREADY_EXISTS

    def clear_stale_runtime_file(self) -> None:
        """仅由已获锁的主实例在绑定新端口前清理上次可能崩溃残留的旧端口记录。"""
        if self.already_running:
            return
        with contextlib.suppress(OSError):
            self.runtime_file.unlink(missing_ok=True)

    def write_runtime_endpoint(self, *, port: int, url: str) -> None:
        """原子写入当前实例端口与首页 URL（严禁写入任何 Session Token 或敏感凭据）。"""
        payload = {
            "pid": os.getpid(),
            "host": "127.0.0.1",
            "port": int(port),
            "url": str(url),
            "started_at": time.time(),
        }
        tmp_file = self.data_dir / f".{RUNTIME_ENDPOINT_FILENAME}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with tmp_file.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_file, self.runtime_file)
        finally:
            with contextlib.suppress(OSError):
                if tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)

    def wait_for_existing_endpoint(self, max_wait_sec: float = 8.0) -> Optional[dict[str, Any]]:
        """
        当检测到同一数据目录已有实例正在启动或运行时，等待其写入有效的运行时端口文件并确认监听就绪。
        """
        deadline = time.perf_counter() + max_wait_sec
        while time.perf_counter() < deadline:
            info = self._read_runtime_endpoint_once()
            if info is not None:
                pid = int(info.get("pid") or 0)
                port = int(info.get("port") or 0)
                if port > 0 and is_pid_alive(pid) and is_local_port_listening(port):
                    return info
            time.sleep(0.08)
        return self._read_runtime_endpoint_once()

    def _read_runtime_endpoint_once(self) -> Optional[dict[str, Any]]:
        if not self.runtime_file.is_file():
            return None
        with contextlib.suppress(OSError, ValueError, TypeError):
            raw = json.loads(self.runtime_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("port"), int) and isinstance(raw.get("url"), str):
                return raw
        return None

    def cleanup_own_runtime_file(self) -> None:
        """主实例正常退出时仅删除属于自身 PID 的运行时记录文件。"""
        if self.already_running:
            return
        info = self._read_runtime_endpoint_once()
        if info is not None and int(info.get("pid") or -1) == os.getpid():
            with contextlib.suppress(OSError):
                self.runtime_file.unlink(missing_ok=True)

    def close(self) -> None:
        self.cleanup_own_runtime_file()
        if IS_WINDOWS and self._mutex_handle:
            with contextlib.suppress(Exception):
                _kernel32.CloseHandle(wintypes.HANDLE(self._mutex_handle))
            self._mutex_handle = None


class WindowsJobObjectGuard:
    """
    Windows Job Object (KILL_ON_JOB_CLOSE) 守护器：
    - 仅主进程持有不可继承的 Job Object 句柄；
    - 仅将 PDF 解析 worker 子进程加入 Job Object（不绑定主进程自身，避免误杀 webbrowser 拉起的用户浏览器）；
    - 当主进程正常关闭或被任务管理器强杀时，内核关闭最后一个 Job 句柄，立即清场全部 worker 子进程。
    """

    def __init__(self) -> None:
        self._job_handle: Optional[int] = None
        if IS_WINDOWS:
            ctypes.set_last_error(0)
            h_job = _kernel32.CreateJobObjectW(None, None)
            if not h_job:
                err = ctypes.get_last_error()
                raise OSError(f"CreateJobObjectW 失败 (winerror={err})")

            # 严禁任何子进程继承该 Job Object 句柄，否则主进程被强杀后子进程仍持有句柄会导致 Job 不关闭！
            _kernel32.SetHandleInformation(h_job, HANDLE_FLAG_INHERIT, 0)

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _kernel32.SetInformationJobObject(
                h_job,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                _kernel32.CloseHandle(h_job)
                raise OSError(f"SetInformationJobObject(KILL_ON_JOB_CLOSE) 失败 (winerror={err})")

            self._job_handle = int(h_job)

    @property
    def active(self) -> bool:
        return self._job_handle is not None

    def assign_pid(self, pid: int) -> bool:
        """将指定的 worker 子进程 PID 绑定进当前 Job Object。"""
        if not IS_WINDOWS or not self._job_handle or pid <= 0:
            return False
        ctypes.set_last_error(0)
        h_proc = _kernel32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            int(pid),
        )
        if not h_proc:
            return False
        try:
            ok = _kernel32.AssignProcessToJobObject(wintypes.HANDLE(self._job_handle), h_proc)
            return bool(ok)
        finally:
            _kernel32.CloseHandle(h_proc)

    @staticmethod
    def terminate_pid_now(pid: int, exit_code: int = 1) -> bool:
        """通过 Win32 TerminateProcess 硬终止卡死的 worker 子进程。"""
        if not IS_WINDOWS or pid <= 0:
            return False
        h_proc = _kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not h_proc:
            return False
        try:
            return bool(_kernel32.TerminateProcess(h_proc, int(exit_code)))
        finally:
            _kernel32.CloseHandle(h_proc)

    def close(self) -> None:
        if IS_WINDOWS and self._job_handle:
            with contextlib.suppress(Exception):
                _kernel32.CloseHandle(wintypes.HANDLE(self._job_handle))
            self._job_handle = None
