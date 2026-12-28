"""单元测试（v1.1.0 P0）：
1. 文献类型启发式识别（教材/图书 [M] vs 期刊 [J] vs 学位论文 [D]）与主编/版次/出版地/出版社/ISBN 提取；
2. 旧 SQLite 数据库幂等列迁移（自动补齐 editors_json / edition / isbn 且不丢旧数据）；
3. DOCX 导出严格按项目与章节隔离，过滤无关或示例参考文献条目；
4. AI 写作检索词留空时去套话自动提取核心词 & 证据不足提示明确区分 API Key/网络故障。
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from backend.ai_writer import _build_default_missing_guidance, derive_auto_retrieval_query
from backend.app import create_app
from backend.config import AppPaths
from backend.database import DatabaseManager
from backend.metadata_extractor import format_ref_type_label, infer_reference_metadata


def _make_temp_app_paths(tmp_dir: str) -> AppPaths:
    root = Path(tmp_dir)
    data_dir = root / "data"
    pdfs_dir = data_dir / "pdfs"
    exports_dir = data_dir / "exports"
    templates_dir = data_dir / "templates"
    byok_dir = data_dir / "byok"
    backups_dir = data_dir / "backups"
    for d in (data_dir, pdfs_dir, exports_dir, templates_dir, byok_dir, backups_dir):
        d.mkdir(parents=True, exist_ok=True)
    return AppPaths(
        data_dir=data_dir,
        db_path=data_dir / "citepeg.db",
        pdfs_dir=pdfs_dir,
        exports_dir=exports_dir,
        templates_dir=templates_dir,
        academic_zh_template=templates_dir / "academic_zh.docx",
        byok_dir=byok_dir,
        byok_config_path=byok_dir / "provider_config.json",
        backups_dir=backups_dir,
    )


class TestV110P0MetadataAndIsolation(unittest.TestCase):
    def test_infer_textbook_metadata_as_book(self) -> None:
        sample = (
            "内科学（第9版）\n"
            "葛均波 徐永健 主编\n"
            "北京：人民卫生出版社\n"
            "ISBN 978-7-117-26541-6\n"
            "全国高等学校五年制本科临床医学专业规划教材\n"
        )
        meta = infer_reference_metadata("内科学_第9版.pdf", sample)
        self.assertEqual(meta.ref_type, "book")
        self.assertEqual(meta.edition, "9版")
        self.assertEqual(meta.publisher_place, "北京")
        self.assertEqual(meta.publisher, "人民卫生出版社")
        self.assertEqual(meta.isbn, "978-7-117-26541-6")
        self.assertGreaterEqual(len(meta.editors), 1)
        self.assertEqual(format_ref_type_label(meta.ref_type), "图书/教材 [M]")

    def test_infer_journal_paper_as_article(self) -> None:
        sample = (
            "计算机学报 第46卷 第5期\n"
            "DOI: 10.1234/cjc.2023.0501\n"
            "ISSN 0254-4164 收稿日期：2022-10-01 基金项目：国家自然科学基金\n"
        )
        meta = infer_reference_metadata("cjc_2023_0501.pdf", sample)
        self.assertEqual(meta.ref_type, "article-journal")
        self.assertEqual(format_ref_type_label(meta.ref_type), "期刊论文 [J]")

    def test_infer_thesis_as_thesis(self) -> None:
        meta = infer_reference_metadata("基于深度学习的医学影像分割_硕士学位论文.pdf", "硕士学位论文")
        self.assertEqual(meta.ref_type, "thesis")
        self.assertEqual(format_ref_type_label(meta.ref_type), "学位论文 [D]")

    def test_idempotent_schema_migration_for_legacy_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE "references" (
                    pref_id VARCHAR(64) PRIMARY KEY,
                    project_id VARCHAR(64) NOT NULL,
                    global_ref_id VARCHAR(64),
                    ref_type VARCHAR(64) NOT NULL,
                    title TEXT NOT NULL,
                    authors_json TEXT NOT NULL,
                    year INTEGER,
                    container_title TEXT NOT NULL,
                    volume VARCHAR(64) NOT NULL,
                    issue VARCHAR(64) NOT NULL,
                    pages VARCHAR(64) NOT NULL,
                    publisher TEXT NOT NULL,
                    publisher_place VARCHAR(128) NOT NULL,
                    doi VARCHAR(256) NOT NULL,
                    url TEXT NOT NULL,
                    language VARCHAR(32) NOT NULL,
                    page_offset INTEGER,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO "references" VALUES (
                    'pref_old', 'proj_1', NULL, 'book', '旧版教材', '[]', 2020, '', '', '', '',
                    '科学出版社', '北京', '', '', 'zh-CN', NULL, 1.0, 1.0
                );
                """
            )
            conn.commit()
            conn.close()

            mgr = DatabaseManager(db_path)
            mgr.init_schema()
            mgr.init_schema()  # 二次执行幂等
            mgr.dispose()

            conn = sqlite3.connect(str(db_path))
            cols = {row[1] for row in conn.execute('PRAGMA table_info("references");').fetchall()}
            old_row = conn.execute(
                'SELECT title, edition, isbn, editors_json FROM "references" WHERE pref_id = ?',
                ("pref_old",),
            ).fetchone()
            conn.close()

            self.assertIn("editors_json", cols)
            self.assertIn("edition", cols)
            self.assertIn("isbn", cols)
            self.assertEqual(old_row, ("旧版教材", "", "", "[]"))

    def test_reference_metadata_crud_and_export_strict_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _make_temp_app_paths(tmp)
            app = create_app(paths=paths, session_token="tok-test-p0")
            headers = {"X-Session-Token": "tok-test-p0", "Host": "127.0.0.1:8000"}
            with TestClient(app) as client:
                proj = client.post(
                    "/api/projects",
                    headers=headers,
                    json={"title": "P0 测试项目", "csl_style": "gb7714-2025", "seed_demo": False},
                ).json()
                pid = proj["project_id"]
                sec1_id = proj["sections"][0]["section_id"]

                # 新增图书教材（含主编、版次、出版地、出版社、ISBN）
                r_book = client.post(
                    f"/api/projects/{pid}/references",
                    headers=headers,
                    json={
                        "ref_type": "book",
                        "title": "内科学",
                        "authors": [],
                        "editors": [{"family": "葛", "given": "均波"}],
                        "year": 2018,
                        "edition": "9版",
                        "publisher": "人民卫生出版社",
                        "publisher_place": "北京",
                        "isbn": "978-7-117-26541-6",
                        "language": "zh-CN",
                    },
                ).json()["reference"]
                self.assertEqual(r_book["ref_type"], "book")
                self.assertEqual(r_book["edition"], "9版")
                self.assertEqual(r_book["editors"][0]["family"], "葛")

                # 新增一篇未被当前章节引用的文献
                r_unused = client.post(
                    f"/api/projects/{pid}/references",
                    headers=headers,
                    json={
                        "ref_type": "article-journal",
                        "title": "无关论文示例",
                        "authors": [{"family": "王", "given": "五"}],
                        "year": 2024,
                        "language": "zh-CN",
                    },
                ).json()["reference"]

                # 仅在 sec1 中引用 r_book
                sec_upd = client.put(
                    f"/api/projects/{pid}/sections/{sec1_id}",
                    headers=headers,
                    json={
                        "title": "一、引言",
                        "content": f"高血压诊断标准参见教材 [@ref:{r_book['pref_id']}#o11111111]。",
                        "expected_version": 1,
                        "locators_upsert": [
                            {
                                "occ_id": "o11111111",
                                "pref_id": r_book["pref_id"],
                                "physical_page": 265,
                                "printed_page": "252",
                            }
                        ],
                    },
                ).json()

                # 新增 sec2 引用 r_unused
                sec2 = client.post(
                    f"/api/projects/{pid}/sections",
                    headers=headers,
                    json={
                        "title": "二、讨论",
                        "content": f"补充讨论 [@ref:{r_unused['pref_id']}#o22222222]。",
                    },
                ).json()
                rev = client.get(f"/api/projects/{pid}", headers=headers).json()["project_revision"]

                # 导出时故意混入 r_unused 和外部示例 pref_demo_leak，但只导出 sec1
                exp = client.post(
                    f"/api/projects/{pid}/export/docx",
                    headers=headers,
                    json={
                        "expected_project_revision": rev,
                        "csl_style": "gb7714-2025",
                        "section_ids": [sec1_id],
                        "citation_clusters": {"o11111111": [{"text": "[1]252", "superscript": True}]},
                        "bibliography": [
                            {"pref_id": r_book["pref_id"], "text": "[1] 葛均波. 内科学[M]. 9版. 北京: 人民卫生出版社, 2018.", "lang": "zh-CN"},
                            {"pref_id": r_unused["pref_id"], "text": "[2] 王五. 无关论文示例[J]. 2024.", "lang": "zh-CN"},
                            {"pref_id": "pref_demo_leak", "text": "[3] 示例泄漏条目[J]. 2023.", "lang": "zh-CN"},
                        ],
                    },
                ).json()

                self.assertEqual(exp["export_report"]["summary"]["bibliography_count"], 1)
                self.assertEqual(exp["export_report"]["summary"]["filtered_unreferenced_bib_count"], 2)
                self.assertIsNotNone(sec2["section_id"])
                self.assertIsNotNone(sec_upd["project_revision"])

    def test_auto_retrieval_query_and_guidance_distinction(self) -> None:
        q = derive_auto_retrieval_query(
            "请结合项目文献证据撰写或润色当前学术段落；若证据支持请标注对应证据引用。高血压分级标准",
            "收缩压≥140mmHg [@ref:pref_abc#o12345678]",
        )
        self.assertIn("高血压分级标准", q)
        self.assertIn("收缩压≥140mmHg", q)
        self.assertNotIn("请结合项目文献证据", q)
        self.assertNotIn("[@ref:", q)

        g_none = _build_default_missing_guidance("NONE", "高血压分级", query_was_auto_derived=True)
        g_weak = _build_default_missing_guidance("WEAK", "高血压分级", query_was_auto_derived=True)
        self.assertIn("并非 API Key 或网络故障", g_none)
        self.assertIn("并非 API Key 或网络故障", g_weak)
        self.assertIn("手动填写", g_none)
        self.assertIn("2～4 个核心术语", g_weak)


if __name__ == "__main__":
    unittest.main()
