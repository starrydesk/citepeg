# -*- mode: python ; coding: utf-8 -*-
"""
CitePeg · 引锚 v1.0.0 — 正式单目录便携包配置（PyInstaller --onedir）
严格遵循 ARCHITECTURE_V1.md 打包与体积红线铁律（总包严格 < 120 MB）：
1. --onedir 单目录分发（CitePeg.exe + _internal），用户数据外置至 %LOCALAPPDATA%\\CitePeg；
2. 入口 backend/main.py 保留 multiprocessing.freeze_support() 与 sys.stdout.reconfigure(encoding="utf-8")；
3. 同源打包已构建的 frontend/dist 静态资源（含前端 citeproc-js 黑盒与 KaTeX 字体），后端零引用引擎依赖；
4. pymupdf<2 精准收集：仅通过 collect_dynamic_libs("pymupdf") 等效执行 --collect-binaries pymupdf，
   严禁收集 mupdf-devel 头文件/.lib 或引入 pymupdf>=2 的 onnxruntime/numpy/networkx；
5. jieba 精准裁剪：仅收集 dict.txt 与 finalseg 数据文件，显式剔除内置 hook 带入的 lac_small / posseg / analyse 冗余词典。
"""

import importlib.util
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

project_root = Path(SPECPATH).resolve()
frontend_dist = project_root / "frontend" / "dist"
if not (frontend_dist / "index.html").is_file():
    raise SystemExit(
        f"[CitePeg.spec] 未找到前端生产构建产物: {frontend_dist / 'index.html'}，请先执行 frontend `npm.cmd run build`。"
    )

jieba_spec = importlib.util.find_spec("jieba")
if jieba_spec is None or jieba_spec.origin is None:
    raise SystemExit("[CitePeg.spec] 未找到 jieba 模块，请先安装 backend/requirements.txt。")
jieba_dir = Path(jieba_spec.origin).resolve().parent

datas = [
    (str(frontend_dist), "frontend/dist"),
    # jieba 精准收集：仅保留主词典 dict.txt 与 HMM 新词识别所需的 finalseg 数据
    (str(jieba_dir / "dict.txt"), "jieba"),
]
datas += collect_data_files("jieba", subdir="finalseg")
# 收集 python-docx 创建空白母版所需的内置默认模板 (docx/templates/default.docx 等)
datas += collect_data_files("docx")

# pymupdf<2 精准二进制收集（等效于 CLI `--collect-binaries pymupdf`）
binaries = []
binaries += collect_dynamic_libs("pymupdf")

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.dialects.sqlite.pysqlite",
    "jieba.finalseg",
    "backend.ai_writer",
    "backend.pdf_worker",
    "backend.win32_primitives",
]

excludes = [
    "tkinter",
    "_tkinter",
    "turtle",
    "turtledemo",
    "idlelib",
    "test",
    "unittest",
    "pydoc",
    "doctest",
    "ensurepip",
    "venv",
    "pip",
    "setuptools",
    "wheel",
    "PyInstaller",
    # M2 体积门禁红线：严禁拖入重型科学计算/ONNX 依赖及 jieba 非必要子模块
    "numpy",
    "onnxruntime",
    "networkx",
    "pymupdf_layout",
    "scipy",
    "pandas",
    "matplotlib",
    "PIL",
    "jieba.lac_small",
    "jieba.posseg",
    "jieba.analyse",
]

a = Analysis(
    [str(project_root / "backend" / "main.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)


def _is_excluded_data_entry(dest_name: str, src_name: str) -> bool:
    """拦截 pyinstaller-hooks-contrib 默认 hook-jieba.py 收集的冗余模型/词典及任何开发头文件。"""
    norm = dest_name.replace("\\", "/").lower()
    src_norm = src_name.replace("\\", "/").lower()
    blocked_prefixes = (
        "jieba/lac_small/",
        "jieba/posseg/",
        "jieba/analyse/",
        "pymupdf/mupdf-devel/",
    )
    if any(norm.startswith(p) for p in blocked_prefixes):
        return True
    if norm.endswith((".onnx", ".lib", ".h")) or "/mupdf-devel/" in src_norm:
        return True
    return False


a.datas = [entry for entry in a.datas if not _is_excluded_data_entry(entry[0], entry[1])]
a.binaries = [
    entry
    for entry in a.binaries
    if not any(
        bad in entry[0].replace("\\", "/").lower()
        for bad in ("numpy", "onnxruntime", "networkx", "mupdf-devel")
    )
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CitePeg",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CitePeg",
)
