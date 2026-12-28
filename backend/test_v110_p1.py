"""单元测试（v1.1.0 P1）：
1. AI 元话语拦截/过滤（剥离开场寒暄、前缀标签、结尾客套与备注，保留学术正文与引用标记）；
2. 上标 `[4]3` 规范拆分与 DOCX `<w:vertAlign w:val="superscript"/>` 角标 XML 校验；
3. 改写局部重合度（n-gram / 最长连续重合字数）与查重风险提示。
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from docx import Document
from docx.oxml.ns import qn

from backend.ai_writer import (
    build_grounded_writing_messages,
    compute_overlap_metrics,
    strip_meta_discourse,
)
from backend.docx_exporter import SectionSnapshot, _split_gb_superscript_runs, export_project_to_docx
from backend.schemas import AiAnchorPayload, RenderedRunInput


class TestV110P1QualityAndSuperscript(unittest.TestCase):
    def test_strip_meta_discourse_keeps_prose_and_refs(self) -> None:
        raw = (
            "好的，根据您提供的文献，以下是为您改写后的学术段落：\n\n"
            "研究表明早期干预显著降低并发症发生率 [@ev:E001]。\n\n"
            "如需进一步调整语气或补充文献，请随时告知。"
        )
        cleaned, removed = strip_meta_discourse(raw)
        self.assertEqual(cleaned, "研究表明早期干预显著降低并发症发生率 [@ev:E001]。")
        self.assertGreaterEqual(len(removed), 2)

    def test_strip_meta_discourse_inline_prefix(self) -> None:
        raw = "改写后：本地优先架构在断网场景下仍能保持稳定检索与引文溯源 [@ev:E002]。"
        cleaned, removed = strip_meta_discourse(raw)
        self.assertEqual(cleaned, "本地优先架构在断网场景下仍能保持稳定检索与引文溯源 [@ev:E002]。")
        self.assertTrue(any("改写后" in x for x in removed))

    def test_prompt_contains_paraphrase_and_no_meta_rules(self) -> None:
        msgs = build_grounded_writing_messages(
            prompt="总结主要结论",
            anchor=AiAnchorPayload(),
            retrieval_query="干预效果",
            retrieval_tier="STRONG",
            evidences=[
                {
                    "ev_id": "E001",
                    "ref_title": "示例研究",
                    "ref_year": 2024,
                    "physical_page": 2,
                    "printed_page": "15",
                    "hit_tier": "STRONG",
                    "quote_snippet": "样本量为120例。",
                }
            ],
        )
        sys_msg = msgs[0]["content"]
        self.assertIn("严禁输出任何元话语", sys_msg)
        self.assertIn("禁止连续 13 字及以上逐字照搬", sys_msg)

    def test_overlap_metrics_flags_verbatim_and_passes_paraphrase(self) -> None:
        ev = [
            {
                "ev_id": "E001",
                "quote_snippet": "基于覆盖率自适应门控机制的混合检索算法能够在保持精确匹配准确率的同时显著提升长尾语义召回效果。",
            }
        ]
        copy_draft = "实验表明，基于覆盖率自适应门控机制的混合检索算法能够在保持精确匹配准确率的同时显著提升长尾语义召回效果 [@ev:E001]。"
        res_high = compute_overlap_metrics(copy_draft, ev)
        self.assertGreaterEqual(res_high["max_contiguous_chars"], 13)
        self.assertIsNotNone(res_high["overlap_warning"])
        self.assertIn("查重风险提示", res_high["overlap_warning"])

        paraphrase_draft = "综合已有研究可见，引入动态覆盖率判定后，双通道融合策略既兼顾了专有标识的检索精度，又改善了复杂表述下的漏检问题 [@ev:E001]。"
        res_low = compute_overlap_metrics(paraphrase_draft, ev)
        self.assertLess(res_low["max_contiguous_chars"], 13)
        self.assertIsNone(res_low["overlap_warning"])

    def test_gb_superscript_split_and_docx_vertalign_xml(self) -> None:
        runs = _split_gb_superscript_runs([RenderedRunInput(text="[4]3", superscript=True)])
        self.assertEqual([r.text for r in runs], ["[4]", "3"])
        self.assertTrue(all(r.superscript for r in runs))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx_path = root / "out.docx"
            report_path = root / "report.json"
            tpl_path = root / "tpl.docx"
            export_project_to_docx(
                template_path=tpl_path,
                output_docx_path=docx_path,
                output_report_path=report_path,
                project_title="上标测试",
                project_revision=1,
                csl_style="gb7714-2025",
                sections=[
                    SectionSnapshot(
                        section_id="s1",
                        title="引言",
                        content="此处引用教材观点 [@ref:p1#o1]。",
                    )
                ],
                citation_clusters={"o1": [RenderedRunInput(text="[4]3", superscript=True)]},
                bibliography=[],
            )
            doc = Document(str(docx_path))
            sup_texts = []
            for p in doc.paragraphs:
                for r in p.runs:
                    r_pr = r._r.find(qn("w:rPr"))
                    if r_pr is not None:
                        va = r_pr.find(qn("w:vertAlign"))
                        if va is not None and va.get(qn("w:val")) == "superscript":
                            sup_texts.append(r.text)
            self.assertEqual(sup_texts, ["[4]", "3"])


if __name__ == "__main__":
    unittest.main()
