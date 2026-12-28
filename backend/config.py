"""CitePeg · 引锚 数据目录与运行期配置（默认外置至 %LOCALAPPDATA%\\CitePeg）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_DIR_NAME = "CitePeg"


@dataclass(frozen=True)
class AppPaths:
    data_dir: Path
    db_path: Path
    byok_dir: Path
    byok_config_path: Path
    templates_dir: Path
    academic_zh_template: Path
    exports_dir: Path
    backups_dir: Path
    pdfs_dir: Path


def resolve_data_dir(explicit_dir: str | Path | None = None) -> Path:
    """解析用户数据目录：显式参数 > PAPERPILOT_DATA_DIR 环境变量 > %LOCALAPPDATA%\\CitePeg。"""
    if explicit_dir:
        base = Path(explicit_dir)
    elif os.environ.get("PAPERPILOT_DATA_DIR"):
        base = Path(os.environ["PAPERPILOT_DATA_DIR"])
    else:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            base = Path(local_app_data) / APP_DIR_NAME
        else:
            base = Path.home() / f".{APP_DIR_NAME.lower()}"
    return base.resolve()


def init_app_paths(explicit_dir: str | Path | None = None) -> AppPaths:
    """初始化并确保所有外置数据子目录存在。"""
    data_dir = resolve_data_dir(explicit_dir)
    byok_dir = data_dir / "byok"
    templates_dir = data_dir / "templates"
    exports_dir = data_dir / "exports"
    backups_dir = data_dir / "backups"
    pdfs_dir = data_dir / "pdfs"

    for folder in (data_dir, byok_dir, templates_dir, exports_dir, backups_dir, pdfs_dir):
        folder.mkdir(parents=True, exist_ok=True)

    return AppPaths(
        data_dir=data_dir,
        db_path=data_dir / "paperpilot.db",
        byok_dir=byok_dir,
        byok_config_path=byok_dir / "provider_config.json",
        templates_dir=templates_dir,
        academic_zh_template=templates_dir / "academic_zh.docx",
        exports_dir=exports_dir,
        backups_dir=backups_dir,
        pdfs_dir=pdfs_dir,
    )
