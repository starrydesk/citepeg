"""
中文学术 DOCX 母版生成器（academic_zh.docx）—— 严格落实 PoC #4 WPS 双端兼容修复：
- 修复 2（母版 XML 字体声明）：显式清理 docDefaults 与各样式上的悬空主题字体属性（asciiTheme / eastAsiaTheme / hAnsiTheme / cstheme），
  统一显式绑定 ascii / hAnsi / cs / eastAsia 四向字体，彻底消除 WPS 打开时的“缺失字体”告警。
- 内置学术三线表基础样式（配合导出器显式写入表头单元格底边框 XML）。
"""

from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

ZH_BODY = "宋体"
ZH_HEAD = "黑体"
EN_SERIF = "Times New Roman"
EN_MONO = "Consolas"


def _bind_explicit_rfonts(rpr, zh_font: str, en_font: str) -> None:
    """清除所有可能引发 WPS 缺失字体告警的 Theme 字体属性，显式写入四向字体名。"""
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.insert(0, rf)
    for attr in list(rf.attrib):
        del rf.attrib[attr]
    for slot, val in (
        ("ascii", en_font),
        ("hAnsi", en_font),
        ("cs", en_font),
        ("eastAsia", zh_font),
    ):
        rf.set(qn(f"w:{slot}"), val)


def _configure_style_font(style, zh_font: str, size_pt: float, bold: bool = False, en_font: str = EN_SERIF) -> None:
    font = style.font
    font.name = en_font
    font.size = Pt(size_pt)
    font.bold = bold
    font.italic = False
    font.color.rgb = RGBColor(0, 0, 0)
    rpr = style.element.get_or_add_rPr()
    _bind_explicit_rfonts(rpr, zh_font=zh_font, en_font=en_font)


def _add_page_number_field(run, instr: str = " PAGE ") -> None:
    for fld_type, text in (("begin", None), (None, instr), ("end", None)):
        if fld_type:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), fld_type)
        else:
            el = OxmlElement("w:instrText")
            el.set(qn("xml:space"), "preserve")
            el.text = text
        run._r.append(el)


def ensure_academic_zh_template(target_path: Path) -> Path:
    """确保外置模板目录下存在干净的 academic_zh.docx 母版。"""
    if target_path.exists() and target_path.stat().st_size > 1024:
        return target_path

    target_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    styles = doc.styles

    # 1. 修复 docDefaults 中的默认 rFonts（消除悬空 minorHAnsi / minorEastAsia 主题字体引用）
    doc_defaults = styles.element.find(qn("w:docDefaults"))
    if doc_defaults is not None:
        rpr_default = doc_defaults.find(qn("w:rPrDefault"))
        if rpr_default is not None:
            rpr = rpr_default.find(qn("w:rPr"))
            if rpr is None:
                rpr = OxmlElement("w:rPr")
                rpr_default.append(rpr)
            _bind_explicit_rfonts(rpr, zh_font=ZH_BODY, en_font=EN_SERIF)

    # 2. Normal 与其他内置基础样式字体清理
    normal = styles["Normal"]
    _configure_style_font(normal, ZH_BODY, 12)
    normal.paragraph_format.line_spacing = 1.5
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.space_after = Pt(0)

    for builtin_name in ("Header", "Footer", "No Spacing"):
        if builtin_name in styles:
            st_obj = styles[builtin_name]
            if hasattr(st_obj, "font"):
                _configure_style_font(st_obj, ZH_BODY, 10.5)

    # 3. 正文样式（首行缩进 2 字符）
    body_style = styles.add_style("正文", WD_STYLE_TYPE.PARAGRAPH)
    body_style.base_style = normal
    _configure_style_font(body_style, ZH_BODY, 12)
    body_style.paragraph_format.line_spacing = 1.5
    body_style.paragraph_format.first_line_indent = Cm(0.74)
    ind = body_style.element.get_or_add_pPr().find(qn("w:ind"))
    if ind is not None:
        ind.set(qn("w:firstLineChars"), "200")

    # 4. 各级标题样式（1~3 级）
    for level, size in ((1, 16), (2, 14), (3, 12)):
        heading = styles[f"Heading {level}"]
        _configure_style_font(heading, ZH_HEAD, size, bold=False)
        heading.paragraph_format.space_before = Pt(12)
        heading.paragraph_format.space_after = Pt(6)
        heading.paragraph_format.line_spacing = 1.5
        heading.paragraph_format.keep_with_next = True
        heading.paragraph_format.alignment = (
            WD_ALIGN_PARAGRAPH.CENTER if level == 1 else WD_ALIGN_PARAGRAPH.LEFT
        )

    # 5. LaTeX 块级源码样式与行内字符样式（等宽灰底）
    latex_block = styles.add_style("LaTeX源码", WD_STYLE_TYPE.PARAGRAPH)
    latex_block.base_style = normal
    _configure_style_font(latex_block, ZH_BODY, 10.5, en_font=EN_MONO)
    latex_block.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
    latex_block.paragraph_format.line_spacing = 1.2
    latex_block.element.get_or_add_pPr().append(
        parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="E7E6E6"/>')
    )

    latex_inline = styles.add_style("LaTeX行内", WD_STYLE_TYPE.CHARACTER)
    _configure_style_font(latex_inline, ZH_BODY, 10.5, en_font=EN_MONO)
    latex_inline.element.get_or_add_rPr().append(
        parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="E7E6E6"/>')
    )

    # 6. 参考文献样式（五号宋体 + 悬挂缩进）
    ref_style = styles.add_style("参考文献", WD_STYLE_TYPE.PARAGRAPH)
    ref_style.base_style = normal
    _configure_style_font(ref_style, ZH_BODY, 10.5)
    ref_style.paragraph_format.line_spacing = 1.25
    ref_style.paragraph_format.left_indent = Cm(0.74)
    ref_style.paragraph_format.first_line_indent = Cm(-0.74)

    # 7. 降级内容段落样式（无首行 2 字符缩进，供列表/引用块精确控制缩进）
    degraded_style = styles.add_style("降级内容", WD_STYLE_TYPE.PARAGRAPH)
    degraded_style.base_style = normal
    _configure_style_font(degraded_style, ZH_BODY, 11)
    degraded_style.paragraph_format.left_indent = Cm(0.74)

    # 8. 学术三线表样式
    table_style_xml = parse_xml(
        f'<w:style {nsdecls("w")} w:type="table" w:customStyle="1" w:styleId="AcademicThreeLine">'
        '<w:name w:val="Academic Three Line"/>'
        '<w:basedOn w:val="TableNormal"/>'
        '<w:uiPriority w:val="59"/>'
        '<w:pPr><w:spacing w:line="360" w:lineRule="auto"/><w:jc w:val="center"/></w:pPr>'
        '<w:tblPr><w:jc w:val="center"/><w:tblBorders>'
        '<w:top w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:bottom w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '</w:tblBorders></w:tblPr>'
        '<w:tblStylePr w:type="firstRow"><w:tcPr><w:tcBorders>'
        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
        '</w:tcBorders></w:tcPr></w:tblStylePr>'
        '</w:style>'
    )
    styles.element.append(table_style_xml)

    # 9. 页面设置（A4 标准学术页边距）与页脚页码
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(3.17)
    section.right_margin = Cm(3.17)
    section.top_margin = Cm(2.54)
    section.bottom_margin = Cm(2.54)

    footer_p = section.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer_run = footer_p.add_run()
    footer_run.font.name = EN_SERIF
    footer_run.font.size = Pt(10.5)
    _bind_explicit_rfonts(footer_run._r.get_or_add_rPr(), zh_font=ZH_BODY, en_font=EN_SERIF)
    _add_page_number_field(footer_run, " PAGE ")

    # 移除默认空白段落，使母版开篇即干净写入
    body_el = doc.element.body
    for child in list(body_el):
        if child.tag != qn("w:sectPr"):
            body_el.remove(child)

    doc.save(str(target_path))
    return target_path
