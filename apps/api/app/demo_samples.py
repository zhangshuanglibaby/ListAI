"""演示样例资料（任务 12）。

- 样例内容全部在代码里声明，不入库任何二进制夹具；
- 报价表用代码生成最小 XLSX 字节，与 ``mapping.parse_workbook`` 对齐：
  不给解析器加 CSV 分支（CSV 不支持多工作表、公式与类型，而表头指纹与
  歧义判定都按 XLSX 结构做）；
- A 款是五规格重量争议样例，B 款资料完整；两者都只是导入任务的输入样例，
  不包含任何已审批商品、刊登或价格结论；
- 图片只用于分组计数与归属，不做图片理解（那是任务 17 的范围）。
"""

from __future__ import annotations

import io
import struct
import zipfile
import zlib
from dataclasses import dataclass
from typing import Any

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

# 工作簿部件与工作表部件的内容类型；资料格式探测要求工作簿声明带 spreadsheetml。
WORKBOOK_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
WORKSHEET_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
)
RELS_CONTENT_TYPE = "application/vnd.openxmlformats-package.relationships+xml"
XML_CONTENT_TYPE = "application/xml"

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEXT_MIME = "text/plain"
PNG_MIME = "image/png"

# 样例文件名：与导入入口的 mime 分派对齐（报价表 / 说明 / 图片）。
# 文件名带货号：预检按货号把图片与说明归属到款式；不带货号的资料进入未匹配项。
SAMPLE_QUOTE_A = "supplier-quote-BG-2026-001.xlsx"
SAMPLE_NOTES_A = "product-notes-BG-2026-001.txt"
SAMPLE_IMAGE_A_MAIN = "BG-2026-001-main.png"
SAMPLE_IMAGE_A_DETAIL = "BG-2026-001-detail.png"
SAMPLE_IMAGE_A_SIZE = "BG-2026-001-size-chart.png"
# 故意不带货号的图片：预检应把它列入未匹配项，而不是猜配到某个款式。
SAMPLE_IMAGE_A_UNLABELED = "unlabeled-extra.png"
SAMPLE_QUOTE_B = "supplier-quote-BG-2026-002.xlsx"
SAMPLE_NOTES_B = "product-notes-BG-2026-002.txt"
SAMPLE_IMAGE_B_MAIN = "BG-2026-002-main.png"

SCENARIO_A = "A"
SCENARIO_B = "B"
VALID_SCENARIOS: tuple[str, ...] = (SCENARIO_A, SCENARIO_B)

SAMPLE_SUPPLIER_NAME = "演示供应商（本地样例）"

# 报价表表头：全部落在 #11 的规则字典里，映射阶段不产生歧义表头。
QUOTE_HEADERS: tuple[str, ...] = (
    "货品名称",
    "货号",
    "规格编码",
    "颜色",
    "尺码",
    "拿货价",
    "库存",
)

# A 款：五条实际 SKU（蓝色只有大号）。理论组合缺行只提示，不补建。
# 重量争议（650 g 不明范围 / 520 g 小号 / 680 g 大号）与蓝色大号缺售价
# 都写在说明里；本 issue 不负责图片理解与证据提取。
QUOTE_A_ROWS: tuple[tuple[Any, ...], ...] = (
    ("演示双肩背包 A", "BG-2026-001", "BG-BLK-S", "黑色", "小号", 58.00, 100),
    ("演示双肩背包 A", "BG-2026-001", "BG-BLK-L", "黑色", "大号", 72.50, 80),
    ("演示双肩背包 A", "BG-2026-001", "BG-GRY-S", "灰色", "小号", 58.00, 60),
    ("演示双肩背包 A", "BG-2026-001", "BG-GRY-L", "灰色", "大号", 72.50, 45),
    ("演示双肩背包 A", "BG-2026-001", "BG-BLU-L", "蓝色", "大号", 72.50, 30),
)

# B 款：资料完整，五条规格都带规格编码、售价与库存。
QUOTE_B_ROWS: tuple[tuple[Any, ...], ...] = (
    ("演示双肩背包 B", "BG-2026-002", "BG2-BLK-S", "黑色", "小号", 61.00, 120),
    ("演示双肩背包 B", "BG-2026-002", "BG2-BLK-L", "黑色", "大号", 75.00, 90),
    ("演示双肩背包 B", "BG-2026-002", "BG2-GRY-S", "灰色", "小号", 61.00, 70),
    ("演示双肩背包 B", "BG-2026-002", "BG2-GRY-L", "灰色", "大号", 75.00, 55),
    ("演示双肩背包 B", "BG-2026-002", "BG2-BLU-L", "蓝色", "大号", 75.00, 40),
)

NOTES_A = (
    "# 演示样例说明（A 款 · 五规格重量争议）\n\n"
    "本文件只是导入任务的输入样例，不包含任何已审批商品、刊登或价格结论。\n\n"
    "## 规格\n"
    "货号 BG-2026-001，共五条实际规格：黑色小号、黑色大号、灰色小号、"
    "灰色大号、蓝色大号。蓝色只有大号，没有蓝色小号。\n\n"
    "## 净重（存在争议，需人工核实）\n"
    "- 详情图标注 650 g，未说明适用范围。\n"
    "- 尺码表标注小号 520 g。\n"
    "- 尺码表标注大号 680 g。\n"
    "三条记录互相冲突，650 g 的适用范围不明，不能直接当作全款净重。\n\n"
    "## 售价\n"
    "蓝色大号在报价表中缺少建议零售价；导出前必须由运营确认美元售价。\n"
)

NOTES_B = (
    "# 演示样例说明（B 款 · 资料完整）\n\n"
    "本文件只是导入任务的输入样例，不包含任何已审批商品、刊登或价格结论。\n\n"
    "## 规格\n"
    "货号 BG-2026-002，共五条实际规格：黑色小号、黑色大号、灰色小号、"
    "灰色大号、蓝色大号。蓝色只有大号。\n\n"
    "## 净重\n"
    "尺码表标注小号 520 g、大号 680 g，适用范围明确。\n\n"
    "## 售价\n"
    "五条规格都带建议零售价与库存，资料完整。\n"
)

# 演示图片只用于分组计数与归属：固定尺寸，不做任何图片理解。
SAMPLE_IMAGE_WIDTH = 1200
SAMPLE_IMAGE_HEIGHT = 1200


@dataclass(frozen=True)
class DemoSampleFile:
    """一份演示样例资料：文件名、mime 与内容字节。"""

    file_name: str
    mime_type: str
    data: bytes
    role: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "file_name": self.file_name,
            "mime_type": self.mime_type,
            "role": self.role,
            "size_bytes": len(self.data),
        }


def _xml_text(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _column_letter(index: int) -> str:
    letters = ""
    remaining = int(index)
    while remaining > 0:
        remaining, offset = divmod(remaining - 1, 26)
        letters = chr(65 + offset) + letters
    return letters


def _content_types_xml(sheet_count: int) -> str:
    """内容类型部件：资料格式探测按它判断这是不是一份可接受的 XLSX。"""
    overrides = [
        f'<Override PartName="/xl/workbook.xml" '
        f'ContentType="{WORKBOOK_CONTENT_TYPE}"/>'
    ]
    overrides.extend(
        f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
        f'ContentType="{WORKSHEET_CONTENT_TYPE}"/>'
        for index in range(1, int(sheet_count) + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{CONTENT_TYPES_NS}">'
        f'<Default Extension="rels" ContentType="{RELS_CONTENT_TYPE}"/>'
        f'<Default Extension="xml" ContentType="{XML_CONTENT_TYPE}"/>'
        + "".join(overrides)
        + "</Types>"
    )


def build_xlsx(sheets: list[tuple[str, list[list[Any]]]]) -> bytes:
    """生成最小 XLSX 字节；字符串写内联字符串，数字写数值单元格。

    结构与 ``mapping.parse_workbook`` 读取的部件一致：
    ``[Content_Types].xml``、``xl/workbook.xml``、``xl/_rels/workbook.xml.rels``
    与每张工作表一个部件。内容类型部件必须写出：资料上传的格式探测要求它存在，
    否则内置演示报价表过不了真实上传端点。
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _content_types_xml(len(sheets)))
        relations: list[str] = []
        parts: list[tuple[str, str]] = []
        for index, (name, rows) in enumerate(sheets, start=1):
            relations.append(
                f'<Relationship Id="rId{index}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                'relationships/worksheet" '
                f'Target="worksheets/sheet{index}.xml"/>'
            )
            row_xml: list[str] = []
            for row_number, row in enumerate(rows, start=1):
                cells: list[str] = []
                for column, value in enumerate(row, start=1):
                    if value is None:
                        continue
                    ref = f"{_column_letter(column)}{row_number}"
                    if isinstance(value, bool):
                        cells.append(f'<c r="{ref}"><v>{int(value)}</v></c>')
                    elif isinstance(value, (int, float)):
                        cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                    else:
                        cells.append(
                            f'<c r="{ref}" t="inlineStr"><is><t>'
                            f"{_xml_text(value)}</t></is></c>"
                        )
                row_xml.append(f'<row r="{row_number}">' + "".join(cells) + "</row>")
            parts.append(
                (
                    f"xl/worksheets/sheet{index}.xml",
                    f'<worksheet xmlns="{MAIN_NS}"><sheetData>'
                    + "".join(row_xml)
                    + "</sheetData></worksheet>",
                )
            )
        sheets_xml = "".join(
            f'<sheet name="{_xml_text(name)}" sheetId="{index}" r:id="rId{index}"/>'
            for index, (name, _) in enumerate(sheets, start=1)
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{MAIN_NS}" xmlns:r="{OFFICE_REL_NS}">'
            f"<sheets>{sheets_xml}</sheets></workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{PACKAGE_REL_NS}">'
            + "".join(relations)
            + "</Relationships>",
        )
        for path, xml in parts:
            archive.writestr(path, xml)
    return buffer.getvalue()


def build_png(width: int, height: int) -> bytes:
    """生成一张纯色 PNG；只用于演示分组计数，不含任何可读的商品信息。"""
    width = max(1, int(width))
    height = max(1, int(height))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # 每行前置过滤器字节 0；像素固定为中性灰。
    row = b"\x00" + b"\x80\x80\x80" * width
    body = zlib.compress(row * height, 6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", body)
        + chunk(b"IEND", b"")
    )


def quote_workbook(rows: tuple[tuple[Any, ...], ...]) -> bytes:
    """按固定表头与给定数据行生成报价表工作簿。"""
    return build_xlsx([("报价表", [list(QUOTE_HEADERS), *[list(row) for row in rows]])])


def scenario_files(scenario: str) -> tuple[DemoSampleFile, ...]:
    """按场景返回该场景的本地样例清单；场景未知时返回空元组。"""
    key = (scenario or "").strip().upper()
    if key == SCENARIO_A:
        return (
            DemoSampleFile(
                file_name=SAMPLE_QUOTE_A,
                mime_type=XLSX_MIME,
                data=quote_workbook(QUOTE_A_ROWS),
                role="quote",
            ),
            DemoSampleFile(
                file_name=SAMPLE_NOTES_A,
                mime_type=TEXT_MIME,
                data=NOTES_A.encode("utf-8"),
                role="notes",
            ),
            DemoSampleFile(
                file_name=SAMPLE_IMAGE_A_MAIN,
                mime_type=PNG_MIME,
                data=build_png(SAMPLE_IMAGE_WIDTH, SAMPLE_IMAGE_HEIGHT),
                role="image",
            ),
            DemoSampleFile(
                file_name=SAMPLE_IMAGE_A_DETAIL,
                mime_type=PNG_MIME,
                data=build_png(SAMPLE_IMAGE_WIDTH, SAMPLE_IMAGE_HEIGHT),
                role="image",
            ),
            DemoSampleFile(
                file_name=SAMPLE_IMAGE_A_SIZE,
                mime_type=PNG_MIME,
                data=build_png(SAMPLE_IMAGE_WIDTH, SAMPLE_IMAGE_HEIGHT),
                role="image",
            ),
            DemoSampleFile(
                file_name=SAMPLE_IMAGE_A_UNLABELED,
                mime_type=PNG_MIME,
                data=build_png(SAMPLE_IMAGE_WIDTH, SAMPLE_IMAGE_HEIGHT),
                role="image",
            ),
        )
    if key == SCENARIO_B:
        return (
            DemoSampleFile(
                file_name=SAMPLE_QUOTE_B,
                mime_type=XLSX_MIME,
                data=quote_workbook(QUOTE_B_ROWS),
                role="quote",
            ),
            DemoSampleFile(
                file_name=SAMPLE_NOTES_B,
                mime_type=TEXT_MIME,
                data=NOTES_B.encode("utf-8"),
                role="notes",
            ),
            DemoSampleFile(
                file_name=SAMPLE_IMAGE_B_MAIN,
                mime_type=PNG_MIME,
                data=build_png(SAMPLE_IMAGE_WIDTH, SAMPLE_IMAGE_HEIGHT),
                role="image",
            ),
        )
    return ()


def scenario_file_names(scenario: str) -> tuple[str, ...]:
    return tuple(item.file_name for item in scenario_files(scenario))


def scenario_summary(scenario: str) -> dict[str, Any]:
    """场景说明：只描述样例内容，不包含任何已审批结论。"""
    key = (scenario or "").strip().upper()
    if key == SCENARIO_A:
        return {
            "scenario": SCENARIO_A,
            "title": "A 款 · 五规格重量争议",
            "supplier_product_no": "BG-2026-001",
            "sku_count": len(QUOTE_A_ROWS),
            "expected_sku_options": [
                {"color": row[3], "size": row[4]} for row in QUOTE_A_ROWS
            ],
            "notes": "650 g 不明范围与 520 g 小号、680 g 大号冲突；蓝色大号缺售价。",
            "files": [item.to_payload() for item in scenario_files(SCENARIO_A)],
        }
    if key == SCENARIO_B:
        return {
            "scenario": SCENARIO_B,
            "title": "B 款 · 资料完整",
            "supplier_product_no": "BG-2026-002",
            "sku_count": len(QUOTE_B_ROWS),
            "expected_sku_options": [
                {"color": row[3], "size": row[4]} for row in QUOTE_B_ROWS
            ],
            "notes": "五条规格都带规格编码、售价与库存。",
            "files": [item.to_payload() for item in scenario_files(SCENARIO_B)],
        }
    return {}
