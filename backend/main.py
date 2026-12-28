"""
CitePeg · 引锚 v1.0.0 本地后端启动入口（严格对齐 PoC #2 + PoC #6 实测基线 + Milestone 2.1 稳定性加固）：
1. 最早期执行 multiprocessing.freeze_support()；
2. 显式调用 sys.stdout.reconfigure(encoding="utf-8") 与 sys.stderr.reconfigure(encoding="utf-8")；
3. M2.1 单实例防双开：在导入重型业务模块前，基于外置数据目录哈希获取 Windows 命名互斥锁（CreateMutexW）；
   若同一数据目录已有实例在运行，直接读取运行时端口记录文件、拉起已有实例浏览器页面并干净退出；
4. 仅绑定 127.0.0.1:0（操作系统动态分配空闲端口），严禁将任何 Session Token 输出至日志或落盘；
5. M2.1 轻量启动耗时埋点：拆分记录 Python bootstrap、SQLite 初始化、jieba 预热提交、FastAPI lifespan 与 HTTP 监听就绪。
"""

from __future__ import annotations

import time

_T0_BOOTSTRAP = time.perf_counter()

import argparse
import asyncio
import contextlib
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import webbrowser

# 编码防乱码铁律（PoC #2 实测：PYTHONUTF8=1 对 PyInstaller frozen exe 无效，必须显式 reconfigure）
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def _bind_local_ephemeral_socket(preferred_port: int = 0) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", preferred_port))
    sock.listen(128)
    _, assigned_port = sock.getsockname()
    return sock, int(assigned_port)


def _resolve_frontend_dist_dir() -> Path | None:
    """兼容 PyInstaller --onedir frozen 模式（_MEIPASS / exe 目录）与源码开发态定位 frontend/dist。"""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "frontend" / "dist")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "frontend" / "dist")
        candidates.append(exe_dir / "_internal" / "frontend" / "dist")

    repo_root = Path(__file__).resolve().parent.parent
    candidates.append(repo_root / "frontend" / "dist")

    for cand in candidates:
        if (cand / "index.html").is_file():
            return cand
    return None


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CitePeg v1.1.1 Local Backend")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="覆盖默认数据目录（默认外置至 %%LOCALAPPDATA%%\\CitePeg 或 PAPERPILOT_DATA_DIR）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="绑定端口（默认 0 由操作系统在 127.0.0.1 上动态分配）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="禁止启动后自动拉起系统默认浏览器（供自动化冒烟与无头调用使用）",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="显式在系统默认浏览器打开本地工作台首页",
    )
    return parser


def main() -> None:
    args = _build_arg_parser().parse_args()
    is_frozen = bool(getattr(sys, "frozen", False))

    # 1. 最早期单实例防双开拦截（尚未导入 uvicorn / FastAPI / SQLAlchemy / jieba，二次误双击毫秒级退出）
    from backend.config import init_app_paths, resolve_data_dir
    from backend.win32_primitives import SingleInstanceGuard

    resolved_data_dir = resolve_data_dir(args.data_dir)
    instance_guard = SingleInstanceGuard(resolved_data_dir)

    if instance_guard.already_running:
        try:
            existing = instance_guard.wait_for_existing_endpoint(max_wait_sec=8.0)
            existing_url = str(existing["url"]) if existing and existing.get("url") else None
            existing_port = int(existing["port"]) if existing and existing.get("port") else None
            existing_pid = int(existing["pid"]) if existing and existing.get("pid") else None

            opened_browser = False
            if existing_url and (args.open_browser or not args.no_browser):
                with contextlib.suppress(Exception):
                    webbrowser.open(existing_url, new=2)
                    opened_browser = True

            print(
                json.dumps(
                    {
                        "event": "already_running",
                        "existing_pid": existing_pid,
                        "existing_port": existing_port,
                        "url": existing_url,
                        "data_dir": str(resolved_data_dir),
                        "browser_opened": opened_browser,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        finally:
            instance_guard.close()
        return

    instance_guard.clear_stale_runtime_file()

    # 2. Python Bootstrap & 框架模块加载计时
    t_imports0 = time.perf_counter()
    import uvicorn

    from backend.app import create_app

    framework_imports_ms = round((time.perf_counter() - t_imports0) * 1000.0, 2)

    should_open_browser = bool(args.open_browser or (is_frozen and not args.no_browser))
    paths = init_app_paths(resolved_data_dir)
    session_token = os.environ.get("PAPERPILOT_SESSION_TOKEN") or secrets.token_urlsafe(32)
    sock, port = _bind_local_ephemeral_socket(args.port)
    dist_dir = _resolve_frontend_dist_dir()
    app_url = f"http://127.0.0.1:{port}/"

    # 端口已 listen(128)，立即原子写入运行时端口记录文件（严禁写入任何 Session Token）
    instance_guard.write_runtime_endpoint(port=port, url=app_url)

    python_bootstrap_ms = round((time.perf_counter() - _T0_BOOTSTRAP) * 1000.0, 2)
    startup_timings: dict[str, float] = {
        "python_bootstrap_ms": python_bootstrap_ms,
        "framework_imports_ms": framework_imports_ms,
        "sqlite_init_ms": 0.0,
        "jieba_warmup_submit_ms": 0.0,
        "fastapi_lifespan_ms": 0.0,
        "http_listen_ready_ms": 0.0,
        "total_internal_ready_ms": 0.0,
    }

    app = create_app(
        paths=paths,
        session_token=session_token,
        allowed_port=port,
        frontend_dist_dir=dist_dir,
        startup_timings=startup_timings,
    )

    config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )

    class _InstrumentedServer(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            t_srv0 = time.perf_counter()
            await super().startup(sockets=sockets)
            if not self.started:
                return
            srv_total_ms = (time.perf_counter() - t_srv0) * 1000.0
            lifespan_ms = float(startup_timings.get("fastapi_lifespan_ms", 0.0))
            startup_timings["http_listen_ready_ms"] = round(max(0.0, srv_total_ms - lifespan_ms), 2)
            startup_timings["total_internal_ready_ms"] = round(
                (time.perf_counter() - _T0_BOOTSTRAP) * 1000.0, 2
            )

            print(
                json.dumps(
                    {
                        "event": "startup_timings",
                        "timings_ms": startup_timings,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

            # 严格遵守全局安全规则：仅输出监听地址、端口、外置数据目录与耗时统计，绝不打印任何 Token
            print(
                json.dumps(
                    {
                        "event": "ready",
                        "host": "127.0.0.1",
                        "port": port,
                        "url": app_url,
                        "data_dir": str(paths.data_dir),
                        "frozen": is_frozen,
                        "static_hosted": dist_dir is not None,
                        "startup_timings_ms": startup_timings,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

            if should_open_browser and dist_dir is not None:
                print(
                    f"[CitePeg] 本地工作台已启动: {app_url} （正在打开默认浏览器，关闭此窗口即可停止服务）",
                    flush=True,
                )
                threading.Thread(
                    target=lambda: webbrowser.open(app_url, new=2),
                    daemon=True,
                ).start()

    server = _InstrumentedServer(config=config)
    t_loop0 = time.perf_counter()
    startup_timings["pre_loop_overhead_ms"] = round(
        max(
            0.0,
            (t_loop0 - _T0_BOOTSTRAP) * 1000.0
            - startup_timings["python_bootstrap_ms"]
            - startup_timings["sqlite_init_ms"]
            - startup_timings["jieba_warmup_submit_ms"]
            - startup_timings.get("expander_init_ms", 0.0)
            - startup_timings.get("fastapi_app_mount_ms", 0.0),
        ),
        2,
    )

    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        with contextlib.suppress(Exception):
            sock.close()
        instance_guard.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
