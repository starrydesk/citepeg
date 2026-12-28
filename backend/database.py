"""
SQLAlchemy 2.0 + SQLite WAL 并发安全事务底座（严格遵循 PoC #6 锁定铁律）：
1. 数据库初始化开启 PRAGMA journal_mode=WAL 与 PRAGMA foreign_keys=ON；
2. 连接事件钩子设置 dbapi_conn.isolation_level = None + PRAGMA busy_timeout=15000；
3. 事务开始钩子强制执行 BEGIN IMMEDIATE，根治 SQLAlchemy 默认 BEGIN DEFERRED 锁升级死锁；
4. 提供基于 SQLite Online Backup API 的 WAL 安全在线备份函数（严禁直接复制 .db 文件）。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

CURRENT_SCHEMA_VERSION = 1


class Base(DeclarativeBase):
    pass


def create_sqlite_engine(db_path: Path) -> Engine:
    """创建符合 PoC #6 并发铁律的 SQLAlchemy 2.0 SQLite Engine。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # 先用独立原生连接执行一次性 WAL 模式初始化（不在显式事务内执行）
    init_conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    try:
        init_conn.execute("PRAGMA journal_mode=WAL;")
        init_conn.execute("PRAGMA synchronous=NORMAL;")
        init_conn.execute("PRAGMA foreign_keys=ON;")
        init_conn.execute("PRAGMA busy_timeout=15000;")
    finally:
        init_conn.close()

    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"timeout": 15.0, "check_same_thread": False},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        # 必须设为 None 以禁用 pysqlite 隐式 DEFERRED 事务，由 begin 事件统一发 BEGIN IMMEDIATE
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=15000;")
            cursor.execute("PRAGMA foreign_keys=ON;")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _do_begin_immediate(conn) -> None:
        # 强制立即获取 RESERVED 写锁（遇并发写时正常走 15000ms busy_timeout 排队，零锁升级死锁）
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def backup_sqlite_online(src_db_path: Path, dst_db_path: Path) -> Path:
    """
    WAL 模式下安全在线备份：使用 SQLite Online Backup API 生成一致性单文件快照。
    严禁使用 shutil.copy 直接拷贝活跃的 WAL .db 文件。
    先写入临时文件并校验完整性，再原子替换目标文件，避免半成品备份。
    """
    dst_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_db_path.parent / f".{dst_db_path.name}.{uuid.uuid4().hex[:8]}.tmp"

    src_conn = sqlite3.connect(str(src_db_path), timeout=15.0)
    dst_conn = sqlite3.connect(str(tmp_dst), timeout=15.0)
    try:
        src_conn.execute("PRAGMA busy_timeout=15000;")
        dst_conn.execute("PRAGMA busy_timeout=15000;")
        with dst_conn:
            src_conn.backup(dst_conn)
        # 确保快照为独立单文件（不附带 -wal/-shm），并执行基础完整性校验
        dst_conn.execute("PRAGMA journal_mode=DELETE;")
        row = dst_conn.execute("PRAGMA integrity_check;").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise RuntimeError(f"SQLite 备份完整性校验失败: {row}")
    except Exception:
        dst_conn.close()
        src_conn.close()
        with contextlib.suppress(OSError):
            if tmp_dst.exists():
                tmp_dst.unlink()
        raise
    else:
        dst_conn.close()
        src_conn.close()

    os.replace(tmp_dst, dst_db_path)
    return dst_db_path


def verify_sqlite_integrity(db_path: Path) -> bool:
    """对 SQLite 数据库文件执行只读 integrity_check 校验。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=15.0)
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        return bool(row and str(row[0]).lower() == "ok")
    finally:
        conn.close()


class DatabaseManager:
    """轻量短事务会话管理器（严禁跨网络 I/O 或重度文件渲染持有 session）。"""

    def __init__(self, db_path: Path, backups_dir: Path | None = None) -> None:
        self.db_path = db_path
        self.backups_dir = backups_dir
        self.engine = create_sqlite_engine(db_path)
        self._session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
            future=True,
        )

    def init_schema(self) -> None:
        from backend.models import SchemaMeta

        # 若库已存在且需检查版本升级，先用 Online Backup API 自动留存迁移前备份
        existing_version = self._read_existing_schema_version()
        if existing_version is not None and existing_version < CURRENT_SCHEMA_VERSION:
            target_backup_dir = self.backups_dir or (self.db_path.parent / "backups")
            ts = int(time.time() * 1000)
            backup_path = (
                target_backup_dir
                / f"citepeg_pre_v{existing_version}_to_v{CURRENT_SCHEMA_VERSION}_{ts}.db"
            )
            backup_sqlite_online(self.db_path, backup_path)

        Base.metadata.create_all(self.engine)

        with self.immediate_session() as session:
            # v1.1.0 幂等列迁移：兼容已有 v1.0.x SQLite 数据库，安全补充书目元数据扩展列
            for tbl_name in ("global_references", "references"):
                existing_cols = {
                    str(row[1])
                    for row in session.execute(text(f'PRAGMA table_info("{tbl_name}");')).fetchall()
                }
                if existing_cols:
                    if "editors_json" not in existing_cols:
                        session.execute(
                            text(
                                f'ALTER TABLE "{tbl_name}" ADD COLUMN editors_json TEXT NOT NULL DEFAULT \'[]\';'
                            )
                        )
                    if "edition" not in existing_cols:
                        session.execute(
                            text(
                                f'ALTER TABLE "{tbl_name}" ADD COLUMN edition VARCHAR(64) NOT NULL DEFAULT \'\';'
                            )
                        )
                    if "isbn" not in existing_cols:
                        session.execute(
                            text(
                                f'ALTER TABLE "{tbl_name}" ADD COLUMN isbn VARCHAR(64) NOT NULL DEFAULT \'\';'
                            )
                        )

            # 初始化 SQLite FTS5 本地全文检索虚表（unicode61 tokenchars '-/.' 完整保留 GB/T、7714-2025 等复合学术标识）
            session.execute(
                text(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS pdf_chunks_fts USING fts5(
                        chunk_id UNINDEXED,
                        project_id UNINDEXED,
                        doc_id UNINDEXED,
                        pref_id UNINDEXED,
                        physical_page UNINDEXED,
                        printed_page UNINDEXED,
                        chunk_index UNINDEXED,
                        raw_text UNINDEXED,
                        segmented_text,
                        tokenize = "unicode61 tokenchars '-/.'"
                    );
                    """
                )
            )
            meta = session.get(SchemaMeta, 1)
            now = time.time()
            if meta is None:
                session.add(SchemaMeta(id=1, schema_version=CURRENT_SCHEMA_VERSION, updated_at=now))
            elif meta.schema_version != CURRENT_SCHEMA_VERSION:
                meta.schema_version = CURRENT_SCHEMA_VERSION
                meta.updated_at = now

    def _read_existing_schema_version(self) -> int | None:
        if not self.db_path.exists():
            return None
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        try:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_meta';"
            ).fetchone()
            if not row:
                return None
            ver = conn.execute("SELECT schema_version FROM schema_meta WHERE id = 1;").fetchone()
            return int(ver[0]) if ver else None
        finally:
            conn.close()

    @contextlib.contextmanager
    def immediate_session(self) -> Iterator[Session]:
        """开启一个显式 BEGIN IMMEDIATE 短事务，退出时自动 COMMIT，异常自动 ROLLBACK。"""
        session = self._session_factory()
        try:
            with session.begin():
                yield session
        finally:
            session.close()

    def create_backup(self, label: str = "manual") -> Path:
        """创建带时间戳的一致性单文件 WAL 在线备份快照。"""
        safe_label = "".join(ch for ch in (label or "manual") if ch.isalnum() or ch in ("-", "_"))[:32] or "manual"
        target_backup_dir = self.backups_dir or (self.db_path.parent / "backups")
        ts = int(time.time() * 1000)
        backup_path = target_backup_dir / f"citepeg_{safe_label}_v{CURRENT_SCHEMA_VERSION}_{ts}.db"
        return backup_sqlite_online(self.db_path, backup_path)

    def checkpoint_wal(self, mode: str = "TRUNCATE") -> tuple[int, int, int] | None:
        """执行 SQLite WAL checkpoint，确保 -wal 中已提交数据刷入主数据库文件。"""
        allowed_modes = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}
        safe_mode = mode.upper() if mode else "TRUNCATE"
        if safe_mode not in allowed_modes:
            raise ValueError(f"不支持的 checkpoint 模式: {mode}")
        if not self.db_path.exists():
            return None
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            row = conn.execute(f"PRAGMA wal_checkpoint({safe_mode});").fetchone()
            if row and len(row) >= 3:
                return (int(row[0]), int(row[1]), int(row[2]))
            return None
        finally:
            conn.close()

    def dispose(self) -> None:
        with contextlib.suppress(Exception):
            self.checkpoint_wal("TRUNCATE")
        self.engine.dispose()
