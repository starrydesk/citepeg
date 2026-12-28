"""单元测试（v1.1.0 P2）：
1. DOCX 行内 `$...$` 与块级 `$$...$$` LaTeX 公式转 Word/WPS 原生 OMML `<m:oMath>` 与 Unicode 数学符号；
2. 复杂未知宏安全降级保留 LaTeX 源码，绝不静默丢失；
3. `AiGenerateRequest` 支持多小节分轮检索 `multi_section_outline` 与放宽 `top_k_evidences` 上限。
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from docx import Document

from backend.docx_exporter import (
    SectionSnapshot,
    convert_latex_to_unicode_math,
    export_project_to_docx,
)
from backend.schemas import AiAnchorPayload, AiGenerateRequest


class TestV110P2FormulaAndMultiSection(unittest.TestCase):
    def test_convert_latex_to_unicode_math_inline_and_block(self) -> None:
        uni_in, ok_in = convert_latex_to_unicode_math(r"$S(d) = \sum_i w_i / (k + r_i)$")
        self.assertTrue(ok_in)
        self.assertIn("∑", uni_in)
        self.assertIn("ᵢ", uni_in)

        uni_blk, ok_blk = convert_latex_to_unicode_math(
            r"$$ C_{\max} = \frac{a}{b} \ge 0.75 $$"
        )
        self.assertTrue(ok_blk)
        self.assertIn("(a)/(b)", uni_blk)
        self.assertIn("≥", uni_blk)

        # 含未知复杂宏时安全降级标记 fully_converted=False
        _, ok_complex = convert_latex_to_unicode_math(r"$\unknowncustommacro{x}$")
        self.assertFalse(ok_complex)

    def test_export_docx_emits_omml_math_elements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx_path = root / "math.docx"
            report_path = root / "report.json"
            tpl_path = root / "tpl.docx"
            report = export_project_to_docx(
                template_path=tpl_path,
                output_docx_path=docx_path,
                output_report_path=report_path,
                project_title="公式导出测试",
                project_revision=1,
                csl_style="gb7714-2025",
                sections=[
                    SectionSnapshot(
                        section_id="s1",
                        title="方法",
                        content=(
                            "得分定义为行内公式 $S(d) = \\sum_i w_i$，阈值为 $\\alpha \\ge 0.75$。\n\n"
                            "$$\n"
                            "\\mathrm{loss} = \\frac{1}{n} \\sum_i (y_i - \\hat{y}_i)^2\n"
                            "$$\n"
                        ),
                    )
                ],
                citation_clusters={},
                bibliography=[],
            )
            doc = Document(str(docx_path))
            xml_text = doc.element.xml
            self.assertIn("oMath", xml_text)
            self.assertIn("∑", xml_text)
            self.assertIn("≥", xml_text)
            # loss 公式中含 \hat 未知宏，安全降级保留源码，不丢信息
            actions = [it["action"] for it in report["items"] if it["element"].startswith("latex_")]
            self.assertIn("converted_omml", actions)
            self.assertIn("kept_source", actions)

    def test_ai_generate_request_multi_section_schema(self) -> None:
        req = AiGenerateRequest(
            request_id="req_p2_multi_01",
            section_id="sec_1",
            base_version=1,
            anchor=AiAnchorPayload(),
            prompt="生成综述",
            top_k_evidences=16,
            multi_section_outline=["发病机制", "诊断标准", "治疗进展"],
        )
        self.assertEqual(req.top_k_evidences, 16)
        self.assertEqual(len(req.multi_section_outline), 3)


if __name__ == "__main__":
    unittest.main()
