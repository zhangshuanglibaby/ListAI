"""报价表解析与字段映射的纯逻辑（任务 11）。

本模块只依赖标准库，不触碰数据库、文件路径或网络：

- XLSX 解析只读取单元格原始值与公式文本，不执行公式、宏或外链；
- 表头指纹只由工作表名与原始表头决定，改单元格数据不会改变指纹；
- 规则命中、模板复用、歧义、未识别与人工决定分别标注，互不冒充；
- 映射阶段的校验（采购价来源列、重复映射、未知表头）在纯函数里完成，
  便于接口层与测试复用。
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

HEADER_ROW = 1
MAX_SAMPLE_ROWS = 5
MAX_COLUMNS = 512
# 分组阶段读取全部数据行；超过上限时拒绝解析，不做静默截断。
MAX_DATA_ROWS = 20000

# 规则字典钉死：只有这些原始表头才会被自动映射。
RULE_DICTIONARY: dict[str, str] = {
    "货品名称": "product_name",
    "货号": "supplier_sku_code",
    "规格编码": "spec_code",
    "颜色": "option_color",
    "尺码": "option_size",
    "拿货价": "supplier_purchase_price",
    "建议零售价": "retail_price_usd",
    "库存": "stock_quantity",
}

# 歧义表头：必须由人工决定，规则字典不得自动映射。
AMBIGUOUS_HEADERS: tuple[str, ...] = ("价格",)

STANDARD_FIELDS: tuple[str, ...] = (
    "product_name",
    "supplier_sku_code",
    "spec_code",
    "option_color",
    "option_size",
    "supplier_purchase_price",
    "retail_price_usd",
    "stock_quantity",
)

KEY_FIELDS: tuple[str, ...] = ("supplier_sku_code", "supplier_purchase_price")
PRICE_SOURCE_HEADER = "拿货价"
PRICE_TARGET_FIELD = "supplier_purchase_price"

DECISION_RULE = "rule"
DECISION_TEMPLATE = "template"
DECISION_UNRECOGNIZED = "unrecognized"
DECISION_AMBIGUOUS = "ambiguous"
DECISION_MANUAL = "manual"

VALID_DECISIONS: tuple[str, ...] = (
    DECISION_RULE,
    DECISION_TEMPLATE,
    DECISION_UNRECOGNIZED,
    DECISION_AMBIGUOUS,
    DECISION_MANUAL,
)

AMBIGUOUS_HEADER_CODE = "AMBIGUOUS_HEADER"
MISSING_KEY_COLUMN_CODE = "MISSING_KEY_COLUMN"
INVALID_PRICE_MAPPING_CODE = "INVALID_PRICE_MAPPING"
DUPLICATE_MAPPING_CODE = "DUPLICATE_MAPPING"
UNKNOWN_HEADER_CODE = "UNKNOWN_HEADER"
INVALID_TARGET_FIELD_CODE = "INVALID_TARGET_FIELD"
INVALID_WORKBOOK_CODE = "INVALID_WORKBOOK"


class WorkbookError(ValueError):
    """工作簿无法解析；调用方应返回参数错误而不是内部错误。"""


class MappingError(ValueError):
    """映射校验失败；code 与 field_errors 由接口层直接返回。"""

    def __init__(
        self, code: str, message: str, field_errors: list[dict[str, Any]] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field_errors = field_errors or []


@dataclass(frozen=True)
class Cell:
    """一个单元格的原始值；公式单元格保留以 = 开头的原始公式文本。"""

    column: int
    coordinate: str
    raw_value: Any

    def to_payload(self) -> dict[str, Any]:
        return {
            "coordinate": self.coordinate,
            "column": self.column,
            "raw_value": self.raw_value,
        }


@dataclass(frozen=True)
class SheetData:
    """一个工作表的表头、样例行与全部数据行；工作表名、行号与列号原样保留。"""

    name: str
    headers: tuple[str, ...]
    columns: tuple[int, ...]
    sample_rows: tuple[tuple[int, tuple[Cell, ...]], ...]
    # 全部数据行（不含表头行）；预检分组按货号遍历这里，不只看样例行。
    data_rows: tuple[tuple[int, tuple[Cell, ...]], ...] = ()

    def header_payload(self, decision: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for column, raw_header in zip(self.columns, self.headers):
            entry = decision.get(column, {})
            items.append(
                {
                    "column": column,
                    "raw_header": raw_header,
                    "target_field": entry.get("target_field"),
                    "decision": entry.get("decision", DECISION_UNRECOGNIZED),
                    "confirmed": bool(entry.get("confirmed", False)),
                }
            )
        return items

    def sample_payload(self) -> list[dict[str, Any]]:
        return [
            {"row": row, "cells": [cell.to_payload() for cell in cells]}
            for row, cells in self.sample_rows
        ]

    def all_rows(self) -> tuple[tuple[int, tuple[Cell, ...]], ...]:
        """全部数据行；旧记录没有保存时退回样例行（向后兼容）。"""
        return self.data_rows or self.sample_rows


@dataclass(frozen=True)
class Workbook:
    """解析后的工作簿：按工作簿中的工作表顺序排列。"""

    sheets: tuple[SheetData, ...]

    def columns(self) -> list[dict[str, Any]]:
        """全部表头列，按工作表顺序与列顺序排列。"""
        items: list[dict[str, Any]] = []
        for index, sheet in enumerate(self.sheets):
            for column, raw_header in zip(sheet.columns, sheet.headers):
                items.append(
                    {
                        "sheet_index": index,
                        "sheet": sheet.name,
                        "column": column,
                        "raw_header": raw_header,
                    }
                )
        return items


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def column_index_from_ref(ref: str) -> int:
    """从单元格坐标取出从 1 开始的列号。"""
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    if not letters:
        return 0
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - 64)
    return index


def column_letter(index: int) -> str:
    """把从 1 开始的列号换算成列字母。"""
    letters = ""
    remaining = int(index)
    while remaining > 0:
        remaining, offset = divmod(remaining - 1, 26)
        letters = chr(65 + offset) + letters
    return letters


def _parse_number(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        number = float(stripped)
    except ValueError:
        return text
    if number.is_integer() and "." not in stripped and "e" not in stripped.lower():
        return int(stripped)
    return number


def _read_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        payload = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError as exc:
        raise WorkbookError("shared strings 无法解析") from exc
    values: list[str] = []
    for item in root:
        if _local(item.tag) != "si":
            continue
        parts = [node.text or "" for node in item.iter() if _local(node.tag) == "t"]
        values.append("".join(parts))
    return values


def _sheet_targets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    """按工作簿中的工作表顺序返回（工作表名, 部件路径）。"""
    try:
        workbook_xml = archive.read("xl/workbook.xml")
    except KeyError as exc:
        raise WorkbookError("缺少 xl/workbook.xml") from exc
    try:
        root = ElementTree.fromstring(workbook_xml)
    except ElementTree.ParseError as exc:
        raise WorkbookError("xl/workbook.xml 无法解析") from exc

    relations: dict[str, str] = {}
    try:
        rels_xml = archive.read("xl/_rels/workbook.xml.rels")
        rels_root = ElementTree.fromstring(rels_xml)
    except (KeyError, ElementTree.ParseError):
        rels_root = None
    if rels_root is not None:
        for node in rels_root:
            if _local(node.tag) != "Relationship":
                continue
            identifier = node.get("Id") or ""
            target = node.get("Target") or ""
            if not identifier or not target:
                continue
            normalized = target[1:] if target.startswith("/") else f"xl/{target}"
            relations[identifier] = normalized.replace("xl/xl/", "xl/")

    sheets: list[tuple[str, str]] = []
    for node in root.iter():
        if _local(node.tag) != "sheet":
            continue
        name = node.get("name") or ""
        relation_id = ""
        for key, value in node.attrib.items():
            if _local(key) == "id":
                relation_id = value
                break
        sheets.append((name, relations.get(relation_id, "")))
    if not sheets:
        raise WorkbookError("工作簿没有工作表")
    return sheets


def _cell_value(cell: Any, shared: list[str]) -> Any:
    """返回单元格原始值；公式单元格返回以 = 开头的原始公式文本。"""
    formula = ""
    value_text: str | None = None
    inline_parts: list[str] = []
    for child in cell:
        tag = _local(child.tag)
        if tag == "f":
            formula = child.text or ""
        elif tag == "v":
            value_text = child.text or ""
        elif tag == "is":
            inline_parts = [
                node.text or "" for node in child.iter() if _local(node.tag) == "t"
            ]
    if formula:
        # 不执行公式、宏或外链：原样返回公式文本。
        return formula if formula.startswith("=") else f"={formula}"

    cell_type = cell.get("t") or "n"
    if cell_type == "inlineStr":
        text = "".join(inline_parts)
        return text if text != "" else None
    if cell_type == "s":
        if value_text is None:
            return None
        try:
            index = int(value_text.strip())
        except ValueError as exc:
            raise WorkbookError("共享字符串索引非法") from exc
        if index < 0 or index >= len(shared):
            raise WorkbookError("共享字符串索引越界")
        # 空字符串单元格按空单元格处理：对外只能是 null，不能是空字符串。
        return shared[index] if shared[index] != "" else None
    if value_text is None:
        return None
    if cell_type in ("str", "b", "e"):
        return value_text if value_text != "" else None
    return _parse_number(value_text)


def _parse_sheet(
    payload: bytes, name: str, shared: list[str]
) -> SheetData:
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError as exc:
        raise WorkbookError(f"工作表 {name} 无法解析") from exc

    rows: list[tuple[int, dict[int, Any]]] = []
    for row_node in root.iter():
        if _local(row_node.tag) != "row":
            continue
        raw_row = row_node.get("r")
        try:
            row_number = int(raw_row) if raw_row else 0
        except ValueError as exc:
            raise WorkbookError("行号非法") from exc
        cells: dict[int, Any] = {}
        position = 0
        for cell_node in row_node:
            if _local(cell_node.tag) != "c":
                continue
            position += 1
            ref = cell_node.get("r") or ""
            column = column_index_from_ref(ref) if ref else position
            if column <= 0:
                column = position
            if column > MAX_COLUMNS:
                raise WorkbookError("列数超过上限")
            coordinate = ref or f"{column_letter(column)}{row_number or position}"
            cells[column] = (coordinate, _cell_value(cell_node, shared))
        if row_number <= 0:
            row_number = len(rows) + 1
        rows.append((row_number, cells))

    rows.sort(key=lambda item: item[0])
    header_cells: dict[int, Any] = {}
    data_rows: list[tuple[int, dict[int, Any]]] = []
    for row_number, cells in rows:
        if row_number == HEADER_ROW:
            header_cells = cells
        elif row_number > HEADER_ROW:
            data_rows.append((row_number, cells))
    if len(data_rows) > MAX_DATA_ROWS:
        raise WorkbookError("数据行数超过上限")

    max_column = max(header_cells) if header_cells else 0
    columns = tuple(range(1, max_column + 1))
    headers_list: list[str] = []
    for column in columns:
        raw_value = header_cells.get(column, ("", None))[1]
        headers_list.append("" if raw_value is None else str(raw_value))
    headers = tuple(headers_list)

    def build(row_number: int, cells: dict[int, Any]) -> tuple[int, tuple[Cell, ...]]:
        items: list[Cell] = []
        for column in columns:
            coordinate, raw_value = cells.get(column, ("", None))
            items.append(
                Cell(
                    column=column,
                    coordinate=coordinate or f"{column_letter(column)}{row_number}",
                    raw_value=raw_value,
                )
            )
        return row_number, tuple(items)

    samples = [build(row_number, cells) for row_number, cells in data_rows[:MAX_SAMPLE_ROWS]]
    every_row = [build(row_number, cells) for row_number, cells in data_rows]

    return SheetData(
        name=name,
        headers=headers,
        columns=columns,
        sample_rows=tuple(samples),
        data_rows=tuple(every_row),
    )


def parse_workbook(data: bytes) -> Workbook:
    """解析 XLSX 字节；只读取原始值与公式文本，不执行任何公式、宏或外链。"""
    if not data:
        raise WorkbookError("工作簿内容为空")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        raise WorkbookError("不是可解析的 XLSX 文件") from exc
    with archive:
        shared = _read_shared_strings(archive)
        sheets: list[SheetData] = []
        for name, target in _sheet_targets(archive):
            if not target:
                sheets.append(
                    SheetData(
                        name=name, headers=(), columns=(), sample_rows=(), data_rows=()
                    )
                )
                continue
            try:
                payload = archive.read(target)
            except KeyError as exc:
                raise WorkbookError(f"工作表 {name} 缺失") from exc
            sheets.append(_parse_sheet(payload, name, shared))
    return Workbook(sheets=tuple(sheets))


def header_fingerprint(workbook: Workbook) -> str:
    """表头指纹：工作表名与按列顺序的原始表头（去首尾空白），sha256 小写十六进制。"""
    lines: list[str] = []
    for sheet in workbook.sheets:
        header_text = "\t".join(header.strip() for header in sheet.headers)
        lines.append(f"{sheet.name}\t{header_text}")
    payload = "\n".join(lines)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalized(header: str) -> str:
    return (header or "").strip()


def rule_target(raw_header: str) -> str | None:
    """规则字典命中时返回标准字段代码，否则返回 None。"""
    return RULE_DICTIONARY.get(_normalized(raw_header))


def is_ambiguous(raw_header: str) -> bool:
    return _normalized(raw_header) in AMBIGUOUS_HEADERS


def resolve_mapping_keys(
    mapping: dict[str, Any], columns: list[dict[str, Any]]
) -> dict[tuple[int, int], Any]:
    """把请求里的映射键解析到具体列。

    键是原始表头；同一原始表头出现在多个工作表时用「工作表名!原始表头」定位。
    一个键可能命中同一工作表内的多个同名列，此时每一列都算一次独立的人工决定，
    后续的重复映射校验按列计数，不会因为键相同而漏检。
    """
    if not isinstance(mapping, dict):
        raise MappingError(UNKNOWN_HEADER_CODE, "映射必须是对象")

    sheet_names = {column["sheet"] for column in columns}
    resolved: dict[tuple[int, int], Any] = {}
    for key, target in mapping.items():
        if not isinstance(key, str):
            raise MappingError(UNKNOWN_HEADER_CODE, "映射键必须是原始表头字符串")
        if target is not None and not isinstance(target, str):
            raise MappingError(INVALID_TARGET_FIELD_CODE, "标准字段代码必须是字符串或 null")
        if isinstance(target, str) and target not in STANDARD_FIELDS:
            raise MappingError(
                INVALID_TARGET_FIELD_CODE,
                f"未知标准字段代码：{target}",
                [{"key": key, "target_field": target}],
            )

        matches: list[dict[str, Any]] = []
        if "!" in key:
            sheet_name, _, raw_header = key.partition("!")
            if sheet_name in sheet_names:
                matches = [
                    column
                    for column in columns
                    if column["sheet"] == sheet_name
                    and column["raw_header"] == raw_header
                ]
        if not matches:
            matches = [
                column for column in columns if column["raw_header"] == key
            ]
        if not matches:
            raise MappingError(
                UNKNOWN_HEADER_CODE,
                f"工作簿中不存在原始表头：{key}",
                [{"key": key}],
            )
        for column in matches:
            resolved[(column["sheet_index"], column["column"])] = target
    return resolved


def validate_price_mapping(
    columns: list[dict[str, Any]], targets: dict[tuple[int, int], Any]
) -> None:
    """采购价来源列只能映射到采购价字段，其他列不得映射到采购价字段。"""
    has_price_source_column = any(
        _normalized(column["raw_header"]) == PRICE_SOURCE_HEADER for column in columns
    )
    errors: list[dict[str, Any]] = []
    for column in columns:
        target = targets.get((column["sheet_index"], column["column"]))
        if target is None:
            continue
        is_price_source = _normalized(column["raw_header"]) == PRICE_SOURCE_HEADER
        if is_price_source and target != PRICE_TARGET_FIELD:
            errors.append(
                {
                    "sheet": column["sheet"],
                    "column": column["column"],
                    "raw_header": column["raw_header"],
                    "target_field": target,
                    "message": "采购价来源列只能映射到 supplier_purchase_price",
                }
            )
        elif (
            not is_price_source
            and target == PRICE_TARGET_FIELD
            and has_price_source_column
        ):
            # 工作簿里存在「拿货价」时，采购价只能来自该列；
            # 不存在时允许人工指定唯一一列作为采购价来源，非标准表头才能保存模板。
            errors.append(
                {
                    "sheet": column["sheet"],
                    "column": column["column"],
                    "raw_header": column["raw_header"],
                    "target_field": target,
                    "message": "只有采购价来源列才能映射到 supplier_purchase_price",
                }
            )
    if errors:
        raise MappingError(
            INVALID_PRICE_MAPPING_CODE, "采购价字段映射不合法", errors
        )


def validate_duplicate_targets(
    columns: list[dict[str, Any]],
    targets: dict[tuple[int, int], Any],
    decided: set[tuple[int, int]],
) -> None:
    """按列检查重复映射：两个不同列映射到同一标准字段时拒绝。

    只有当冲突列里至少有一列来自人工决定或模板复用时才拒绝；
    多个工作表各自命中同一条规则字典时不算人工冲突。
    """
    by_target: dict[str, list[dict[str, Any]]] = {}
    for column in columns:
        key = (column["sheet_index"], column["column"])
        target = targets.get(key)
        if target is None:
            continue
        by_target.setdefault(str(target), []).append(column)

    errors: list[dict[str, Any]] = []
    for target, items in by_target.items():
        if len(items) < 2:
            continue
        if not any(
            (item["sheet_index"], item["column"]) in decided for item in items
        ):
            continue
        for item in items:
            errors.append(
                {
                    "sheet": item["sheet"],
                    "column": item["column"],
                    "raw_header": item["raw_header"],
                    "target_field": target,
                    "message": f"标准字段 {target} 被多列重复映射",
                }
            )
    if errors:
        raise MappingError(DUPLICATE_MAPPING_CODE, "同一标准字段被重复映射", errors)


def build_decisions(
    columns: list[dict[str, Any]],
    manual: dict[tuple[int, int], Any],
    template_targets: dict[tuple[int, int], Any] | None,
) -> dict[tuple[int, int], dict[str, Any]]:
    """逐列给出判定方式、目标字段与确认状态。

    人工决定优先于模板，模板优先于规则；规则命中不得标成人工决定，
    模板复用也不得标成人工确认。
    """
    decisions: dict[tuple[int, int], dict[str, Any]] = {}
    for column in columns:
        key = (column["sheet_index"], column["column"])
        raw_header = column["raw_header"]
        if key in manual:
            decisions[key] = {
                "target_field": manual[key],
                "decision": DECISION_MANUAL,
                "confirmed": True,
            }
            continue
        if template_targets is not None and key in template_targets:
            decisions[key] = {
                "target_field": template_targets[key],
                "decision": DECISION_TEMPLATE,
                "confirmed": True,
            }
            continue
        target = rule_target(raw_header)
        if target is not None:
            decisions[key] = {
                "target_field": target,
                "decision": DECISION_RULE,
                "confirmed": False,
            }
        elif is_ambiguous(raw_header):
            decisions[key] = {
                "target_field": None,
                "decision": DECISION_AMBIGUOUS,
                "confirmed": False,
            }
        else:
            decisions[key] = {
                "target_field": None,
                "decision": DECISION_UNRECOGNIZED,
                "confirmed": False,
            }
    return decisions


def stored_decisions(
    columns: list[dict[str, Any]],
) -> dict[tuple[int, int], dict[str, Any]] | None:
    """从预览记录里取出保存下来的逐列判定；记录里没有判定时返回 None。

    预览把判定随列一起保存，后续读取按同一次预览的判定为准，
    不会因为重算而把人工决定或已确认模板的列当成未识别列。
    """
    decisions: dict[tuple[int, int], dict[str, Any]] = {}
    for column in columns:
        if "decision" not in column:
            return None
        key = (column["sheet_index"], column["column"])
        decisions[key] = {
            "target_field": column.get("target_field"),
            "decision": column.get("decision", DECISION_UNRECOGNIZED),
            "confirmed": bool(column.get("confirmed", False)),
        }
    return decisions


def pending_items(
    columns: list[dict[str, Any]], decisions: dict[tuple[int, int], dict[str, Any]]
) -> list[dict[str, Any]]:
    """歧义表头与缺失关键列的待处理项。"""
    items: list[dict[str, Any]] = []
    for column in columns:
        key = (column["sheet_index"], column["column"])
        decision = decisions.get(key, {})
        if decision.get("decision") == DECISION_AMBIGUOUS:
            items.append(
                {
                    "code": AMBIGUOUS_HEADER_CODE,
                    "column": column["column"],
                    "message": f"表头「{column['raw_header']}」含义不明确，需要人工决定",
                }
            )
    covered = {
        str(decision.get("target_field"))
        for decision in decisions.values()
        if decision.get("target_field")
    }
    for field_code in KEY_FIELDS:
        if field_code not in covered:
            items.append(
                {
                    "code": MISSING_KEY_COLUMN_CODE,
                    "message": f"缺少关键列：{field_code}",
                }
            )
    return items


def mapping_suggestions(
    columns: list[dict[str, Any]], decisions: dict[tuple[int, int], dict[str, Any]]
) -> list[dict[str, Any]]:
    """每个规则命中的列给出一条建议；映射阶段不产生 AI 建议。"""
    items: list[dict[str, Any]] = []
    for column in columns:
        key = (column["sheet_index"], column["column"])
        decision = decisions.get(key, {})
        if decision.get("decision") != DECISION_RULE:
            continue
        items.append(
            {
                "column": column["column"],
                "raw_header": column["raw_header"],
                "target_field": decision.get("target_field"),
            }
        )
    return items


def template_columns_diff(
    template_columns: list[dict[str, Any]], current_columns: list[dict[str, Any]]
) -> dict[str, list[Any]]:
    """比较模板表头与本次表头，给出缺列、新增列与同位置改名列。"""
    template_positions = {
        (item["sheet"], item["column"]): item["raw_header"]
        for item in template_columns
    }
    current_positions = {
        (item["sheet"], item["column"]): item["raw_header"]
        for item in current_columns
    }

    template_headers = [item["raw_header"] for item in template_columns]
    current_headers = [item["raw_header"] for item in current_columns]
    current_set = set(current_headers)
    template_set = set(template_headers)

    renamed: list[dict[str, str]] = []
    for position, template_header in template_positions.items():
        if position not in current_positions:
            continue
        current_header = current_positions[position]
        if current_header == template_header:
            continue
        # 只有模板表头在本次整体消失、且本次表头在模板中整体不存在时才算同位置改名；
        # 缺列或增列造成的整体错位不是改名，必须落到 missing_columns 与 added_columns。
        if template_header in current_set or current_header in template_set:
            continue
        renamed.append({"from": template_header, "to": current_header})

    renamed_from = {item["from"] for item in renamed}
    renamed_to = {item["to"] for item in renamed}

    missing: list[str] = []
    for header in template_headers:
        if header in current_set or header in renamed_from or header in missing:
            continue
        missing.append(header)

    added: list[str] = []
    for header in current_headers:
        if header in template_set or header in renamed_to or header in added:
            continue
        added.append(header)

    return {"missing_columns": missing, "added_columns": added, "renamed_columns": renamed}


def template_targets_for_columns(
    template_resolved: list[dict[str, Any]],
    current_columns: list[dict[str, Any]],
) -> dict[tuple[int, int], Any]:
    """把模板里按（工作表名, 列号, 原始表头）记录的映射套到本次列上。

    只有工作表名、列号与原始表头都相同的列才会被模板覆盖；
    改名、增列或缺列都不会命中，调用方据此重新提示。
    """
    by_position = {
        (item["sheet"], item["column"], item["raw_header"]): item.get("target_field")
        for item in template_resolved
    }
    targets: dict[tuple[int, int], Any] = {}
    for column in current_columns:
        position = (column["sheet"], column["column"], column["raw_header"])
        if position not in by_position:
            continue
        targets[(column["sheet_index"], column["column"])] = by_position[position]
    return targets
