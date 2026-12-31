import os
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter


MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def replace_with_retry(source, destination, attempts=5, delay=0.05,
                       replace=os.replace, sleep=time.sleep):
    """os.replace with bounded retries for transient Windows file locks.

    Defender/indexing services can briefly lock a freshly written xlsx and make
    os.replace fail with PermissionError (WinError 5) even though no handle is
    open in this process. Persistent failures still raise after the last attempt.
    """
    for attempt in range(attempts):
        try:
            replace(source, destination)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            sleep(delay * (attempt + 1))


def expected_formulas(row, job, target_col="E", total_col="F", share_col="G"):
    return (
        f"=IFERROR({target_col}{row}/{total_col}{row},0)",
        f'=IF(AND({target_col}{row}>={job["min_spu"]},{share_col}{row}>={job["high_match_share"]}),"高匹配",IF(AND({target_col}{row}>={job["min_spu"]},{share_col}{row}>={job["min_share"]}),"达标","不达标"))',
    )


def calculated_values(target_spu, total_spu, job):
    share = target_spu / total_spu if total_spu else 0
    grade = "不达标"
    if target_spu >= job["min_spu"] and share >= job["min_share"]:
        grade = "高匹配" if share >= job["high_match_share"] else "达标"
    return share, grade


def resolve_formula_columns(sheet, header_row=3):
    """Resolve dynamic column indices from row-3 headers of a formal/detail sheet."""
    headers = {cell.value: cell.column for cell in sheet[header_row] if cell.value is not None}
    required = ("店铺名", "目标SPU", "精确店铺SPU", "相关占比", "匹配等级")
    missing = [name for name in required if name not in headers]
    if missing:
        raise ValueError(f"sheet '{sheet.title}' missing required formula headers: {', '.join(missing)}")
    return {
        "shop_col": headers["店铺名"],
        "target_col": headers["目标SPU"],
        "total_col": headers["精确店铺SPU"],
        "share_col": headers["相关占比"],
        "grade_col": headers["匹配等级"],
        "target_letter": get_column_letter(headers["目标SPU"]),
        "total_letter": get_column_letter(headers["精确店铺SPU"]),
        "share_letter": get_column_letter(headers["相关占比"]),
        "grade_letter": get_column_letter(headers["匹配等级"]),
    }


def cache_generated_formulas(path, job, sheet_name="正式招商商家"):
    path = Path(path).resolve()
    workbook = load_workbook(path, data_only=False)
    sheet = workbook[sheet_name]
    cols = resolve_formula_columns(sheet, header_row=3)
    values = {}
    for row in range(4, sheet.max_row + 1):
        if not sheet.cell(row, cols["shop_col"]).value:
            continue
        formulas = expected_formulas(
            row,
            job,
            target_col=cols["target_letter"],
            total_col=cols["total_letter"],
            share_col=cols["share_letter"],
        )
        if (sheet.cell(row, cols["share_col"]).value, sheet.cell(row, cols["grade_col"]).value) != formulas:
            raise ValueError("unsupported generated workbook formula")
        share, grade = calculated_values(
            sheet.cell(row, cols["target_col"]).value,
            sheet.cell(row, cols["total_col"]).value,
            job,
        )
        values[f"{cols['share_letter']}{row}"] = share
        values[f"{cols['grade_letter']}{row}"] = grade
    sheet_number = workbook.sheetnames.index(sheet.title) + 1
    workbook.close()
    target = f"xl/worksheets/sheet{sheet_number}.xml"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as handle:
            temporary = Path(handle.name)
        with ZipFile(path) as original, ZipFile(temporary, "w") as output:
            for entry in original.infolist():
                data = original.read(entry.filename)
                if entry.filename == target:
                    root = ElementTree.fromstring(data)
                    for cell in root.iter(f"{{{MAIN_NS}}}c"):
                        coordinate = cell.attrib.get("r")
                        if coordinate not in values:
                            continue
                        value = values[coordinate]
                        cell.set("t", "str" if isinstance(value, str) else "n")
                        cached = cell.find(f"{{{MAIN_NS}}}v")
                        if cached is None:
                            cached = ElementTree.SubElement(cell, f"{{{MAIN_NS}}}v")
                        cached.text = str(value)
                    data = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
                output.writestr(entry, data)
        replace_with_retry(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
