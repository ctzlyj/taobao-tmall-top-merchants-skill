import argparse
import json
import re
import math
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

from common import load_job
from entity_rollup import load_job_evidence, rollup_merchants
from subject_identity import normalized_code, normalized_name, valid_qualification
from workbook_formulas import expected_formulas, resolve_formula_columns
from build_workbook import V2_COMPACT_SHEET_NAMES, V2_SHEET_NAMES, selected_company, candidate_identity, extract_contacts


SECRET_PATTERN = re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}|Authorization\s*[=:]", re.I)


def normalize_identity(value):
    return re.sub(r"[\s（）()·•,，。]", "", str(value or "")).lower()


def verify(job_dir, workbook_path=None):
    job_dir = Path(job_dir).resolve()
    job = load_job(job_dir)
    audit = json.loads((job_dir / "assortment_audit.json").read_text(encoding="utf-8"))
    formal_records = [row for row in audit.values() if row.get("passes_minimum")]
    for row in formal_records:
        assert row["target_spu"] >= job["min_spu"], row["shop_name"]
        assert row["target_share"] >= job["min_share"], row["shop_name"]
    workbook_path = Path(workbook_path) if workbook_path else job_dir / "outputs" / f'{job["category"]}_淘宝天猫TOP商家招商表.xlsx'
    with ZipFile(workbook_path) as archive:
        bad = archive.testzip()
        assert bad is None, bad
    formula_book = load_workbook(workbook_path, data_only=False)
    value_book = load_workbook(workbook_path, data_only=True)
    required = ["概览", "正式招商商家", "主体核验", "未确认字段", "淘汰商家", "口径与复用"]
    assert formula_book.sheetnames == required, formula_book.sheetnames
    formal_sheet = value_book["正式招商商家"]
    headers = {cell.value: cell.column for cell in formal_sheet[3]}
    needed = {"店铺名", "类目", "目标SPU", "精确店铺SPU", "相关占比", "匹配等级", "公司名称", "统一社会信用代码", "主体一致性"}
    assert needed.issubset(headers), "正式招商商家缺少必要字段"
    actual_rows = [row for row in range(4, formal_sheet.max_row + 1)
                   if any(formal_sheet.cell(row, column).value is not None for column in headers.values())]
    actual_keys = Counter((formal_sheet.cell(row, headers["类目"]).value,
                           formal_sheet.cell(row, headers["店铺名"]).value) for row in actual_rows)
    expected_keys = Counter((record.get("category") or job["category"], record["shop_name"]) for record in formal_records)
    assert actual_keys == expected_keys, "正式商家集合与审计证据不一致：漏行、多行或串店"
    assert all(count == 1 for count in actual_keys.values()), "正式商家重复"
    expected_records = {(record.get("category") or job["category"], record["shop_name"]): record for record in formal_records}
    for row in actual_rows:
        key = (formal_sheet.cell(row, headers["类目"]).value, formal_sheet.cell(row, headers["店铺名"]).value)
        record = expected_records[key]
        target = formal_sheet.cell(row, headers["目标SPU"]).value
        total = formal_sheet.cell(row, headers["精确店铺SPU"]).value
        assert target == record["target_spu"] and total == record["exact_shop_spu_seen"], f"{key}: SPU与来源不一致"
        assert isinstance(total, (int, float)) and total > 0 and 0 <= target <= total, f"{key}: SPU范围无效"
        share = formal_sheet.cell(row, headers["相关占比"]).value
        assert isinstance(share, (int, float)) and math.isclose(share, target / total, abs_tol=1e-10), f"{key}: 公式未计算或结果不正确"
        grade = "高匹配" if target >= job["min_spu"] and share >= job["high_match_share"] else "达标" if target >= job["min_spu"] and share >= job["min_share"] else "不达标"
        assert formal_sheet.cell(row, headers["匹配等级"]).value == grade, f"{key}: 匹配等级公式未计算或结果错误"
        formula_sheet = formula_book["正式招商商家"]
        assert (formula_sheet.cell(row, headers["相关占比"]).value, formula_sheet.cell(row, headers["匹配等级"]).value) == expected_formulas(row, job), f"{key}: 关键公式被替换"
    errors = []
    for sheet in value_book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    assert not SECRET_PATTERN.search(cell.value), f"possible secret in {sheet.title}!{cell.coordinate}"
                if isinstance(cell.value, str) and cell.value in {"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A"}:
                    errors.append((sheet.title, cell.coordinate, cell.value))
    assert not errors, errors
    for sheet in formula_book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    assert value_book[sheet.title][cell.coordinate].value is not None, f"uncomputed formula: {sheet.title}!{cell.coordinate}"
    qualifications_path = job_dir / "platform_qualifications.json"
    if qualifications_path.exists():
        qualifications = json.loads(qualifications_path.read_text(encoding="utf-8"))
        formal_sheet = value_book["正式招商商家"]
        headers = {cell.value: cell.column for cell in formal_sheet[3]}
        required_subject_columns = {"店铺名", "公司名称", "统一社会信用代码", "主体一致性"}
        assert required_subject_columns.issubset(headers), "正式招商商家缺少平台主体核验列"
        rows = {formal_sheet.cell(row, headers["店铺名"]).value: row for row in range(4, formal_sheet.max_row + 1)}
        for shop, qualification in qualifications.items():
            if shop not in {record["shop_name"] for record in formal_records}:
                continue
            if qualification.get("status") != "verified":
                continue
            assert valid_qualification(qualification), f"{shop}: 平台资质缺少完整主体或来源"
            assert shop in rows, f"{shop}: 正式表缺失"
            row = rows[shop]
            actual_company = formal_sheet.cell(row, headers["公司名称"]).value
            actual_code = formal_sheet.cell(row, headers["统一社会信用代码"]).value
            assert normalize_identity(actual_company) == normalize_identity(qualification.get("company_name")), f"{shop}: 正式主体与平台营业执照不一致"
            assert str(actual_code or "").strip().upper() == str(qualification.get("credit_code") or "").strip().upper(), f"{shop}: 信用代码与平台营业执照不一致"
            assert formal_sheet.cell(row, headers["主体一致性"]).value == "平台营业执照已确认", f"{shop}: 主体一致性状态错误"
    qualifications = json.loads(qualifications_path.read_text(encoding="utf-8")) if qualifications_path.exists() else {}
    enrichment_path = job_dir / "company_enrichment.json"
    enrichment = json.loads(enrichment_path.read_text(encoding="utf-8")) if enrichment_path.exists() else {}
    for row in actual_rows:
        shop = formal_sheet.cell(row, headers["店铺名"]).value
        qualification = qualifications.get(shop, {})
        actual_company = formal_sheet.cell(row, headers["公司名称"]).value or ""
        actual_code = formal_sheet.cell(row, headers["统一社会信用代码"]).value or ""
        if not valid_qualification(qualification):
            confirmed = selected_company(enrichment, shop) if not qualification else {}
            expected_company, expected_code = candidate_identity(confirmed)
            assert normalize_identity(actual_company) == normalize_identity(expected_company), f"{shop}: 主体缺少独立闭环证据"
            assert str(actual_code).strip().upper() == expected_code, f"{shop}: 信用代码缺少闭环证据"
            assert formal_sheet.cell(row, headers["主体一致性"]).value != "平台营业执照已确认", f"{shop}: 伪平台资质状态"
            if not expected_company:
                for field in ("法人", "注册地址", "成立日期", "公司电话", "邮箱"):
                    assert not formal_sheet.cell(row, headers[field]).value, f"{shop}: 未确认主体不能携带正式字段"
        for candidate in enrichment.get(shop, []):
            phones, emails = extract_contacts(candidate.get("contact", {}))
            for field, values in (("候选电话（待核验）", phones), ("候选邮箱（待核验）", emails)):
                rendered = str(formal_sheet.cell(row, headers[field]).value or "")
                assert all(value in rendered for value in values.split("；") if value), f"{shop}: 已取得候选联系方式未完整保留"
    for path in job_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in {".json", ".txt", ".log", ".md", ".py"}:
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert not SECRET_PATTERN.search(text), f"possible secret in {path}"
    result = {"ok": True, "category": job["category"], "formal_records": len(actual_rows), "platforms": sorted({row["platform"] for row in formal_records}), "workbook": str(workbook_path), "formula_errors": 0}
    formula_book.close()
    value_book.close()
    return result


def _check_text_cell_not_numeric_id(value, label):
    if value is None or value == "":
        return
    assert isinstance(value, str), f"{label}: must be stored as text string, got {type(value).__name__} ({value!r})"
    assert not re.search(r"^\d+(?:\.\d+)?E[+-]?\d+$", value.strip(), re.I), f"{label}: scientific notation corruption ({value!r})"


def verify_v2_workbook(job_dir, workbook_path=None, db_path=None):
    """Independently verify the 8-sheet v2.0 Omni-Channel Recruitment Workbook."""
    job_dir = Path(job_dir).resolve()
    evidence = load_job_evidence(job_dir, db_path=db_path)
    job = evidence["job"]
    formal_shops = evidence["shops"]
    groups = rollup_merchants(
        formal_shops,
        evidence["entities_by_id"],
        evidence["links_by_shop"],
        evidence["contacts_by_entity"],
        pending_gates=evidence["pending_gates"],
    )
    workbook_path = Path(workbook_path) if workbook_path else job_dir / "outputs" / f'{job["category"]}_全网TOP商家招商作战表.xlsx'
    with ZipFile(workbook_path) as archive:
        bad = archive.testzip()
        assert bad is None, bad

    formula_book = load_workbook(workbook_path, data_only=False)
    value_book = load_workbook(workbook_path, data_only=True)
    try:
        is_compact = formula_book.sheetnames == V2_COMPACT_SHEET_NAMES
        if not is_compact:
            assert formula_book.sheetnames == V2_SHEET_NAMES, f"v2 sheet mismatch: {formula_book.sheetnames}"

        # 1. Zero Excel formula errors, zero uncomputed formulas, zero secrets
        errors = []
        for sheet in value_book.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str):
                        assert not SECRET_PATTERN.search(cell.value), f"possible secret in {sheet.title}!{cell.coordinate}"
                        if cell.value in {"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A"}:
                            errors.append((sheet.title, cell.coordinate, cell.value))
        assert not errors, errors
        for sheet in formula_book.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.data_type == "f":
                        assert value_book[sheet.title][cell.coordinate].value is not None, f"uncomputed formula: {sheet.title}!{cell.coordinate}"

        if is_compact:
            call_sheet = value_book["招商拨打清单"]
            call_headers = {cell.value: cell.column for cell in call_sheet[3] if cell.value is not None}
            needed_call = {
                "优先级", "店铺名称", "对应企业名称", "主体核验状态",
                "统一社会信用代码", "首选电话", "备选电话", "电话靠谱度",
            }
            assert needed_call.issubset(call_headers), f"招商拨打清单缺少必要字段: {needed_call - set(call_headers)}"
            actual_rows = [
                row for row in range(4, call_sheet.max_row + 1)
                if call_sheet.cell(row, call_headers["店铺名称"]).value is not None
            ]
            assert len(actual_rows) == len(groups), f"招商拨打清单行数与主体组数不一致: {len(actual_rows)} != {len(groups)}"

            rendered_shop_keys = Counter()
            row_by_shop_name = {}
            for row in actual_rows:
                raw_shops = str(call_sheet.cell(row, call_headers["店铺名称"]).value or "")
                for line in raw_shops.splitlines():
                    m = re.match(r"^\[([^\]]+)\]\s*(.+)$", line.strip())
                    if m:
                        rendered_shop_keys[(m.group(1).strip(), m.group(2).strip())] += 1
                        row_by_shop_name[m.group(2).strip()] = row
                uscc_val = call_sheet.cell(row, call_headers["统一社会信用代码"]).value
                _check_text_cell_not_numeric_id(uscc_val, f"招商拨打清单!R{row}.统一社会信用代码")
                for pcol in ("首选电话", "备选电话"):
                    _check_text_cell_not_numeric_id(call_sheet.cell(row, call_headers[pcol]).value, f"招商拨打清单!R{row}.{pcol}")

            expected_keys = Counter((s["platform"], s["shop_name"]) for s in formal_shops)
            assert rendered_shop_keys == expected_keys, "招商拨打清单与证据店铺集合不一致：漏店、多店或串店"

            qualifications = evidence.get("qualifications") or {}
            for shop_name, qual in qualifications.items():
                if not valid_qualification(qual) or shop_name not in row_by_shop_name:
                    continue
                row = row_by_shop_name[shop_name]
                actual_company = str(call_sheet.cell(row, call_headers["对应企业名称"]).value or "")
                actual_code = str(call_sheet.cell(row, call_headers["统一社会信用代码"]).value or "")
                assert normalized_name(qual.get("company_name")) in normalized_name(actual_company), f"{shop_name}: 营业执照公司名称不一致"
                assert normalized_code(qual.get("credit_code")) in normalized_code(actual_code), f"{shop_name}: 营业执照信用代码不一致"
                assert call_sheet.cell(row, call_headers["主体核验状态"]).value == "已核验营业执照", f"{shop_name}: 主体核验状态错误"

            for path in job_dir.rglob("*"):
                if path.is_file() and path.suffix.lower() in {".json", ".txt", ".log", ".md", ".py"}:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                    assert not SECRET_PATTERN.search(text), f"possible secret in {path}"

            return {
                "ok": True,
                "version": "2.0",
                "layout": "compact_2sheet",
                "category": job["category"],
                "formal_shops": len(formal_shops),
                "merchant_groups": len(actual_rows),
                "platforms": sorted({s["platform"] for s in formal_shops}),
                "workbook": str(workbook_path),
                "formula_errors": 0,
            }

        # 2. Verify 全平台店铺明细 dynamically
        detail_val_sheet = value_book["全平台店铺明细"]
        detail_frm_sheet = formula_book["全平台店铺明细"]
        cols = resolve_formula_columns(detail_val_sheet, header_row=3)
        headers = {cell.value: cell.column for cell in detail_val_sheet[3] if cell.value is not None}
        needed_detail = {
            "平台", "主体组ID", "店铺名", "目标SPU", "精确店铺SPU", "相关占比", "匹配等级",
            "平台营业执照公司名称", "平台营业执照信用代码", "主体一致性",
        }
        assert needed_detail.issubset(headers), f"全平台店铺明细缺少必要字段: {needed_detail - set(headers)}"

        actual_rows = [
            row for row in range(4, detail_val_sheet.max_row + 1)
            if detail_val_sheet.cell(row, headers["店铺名"]).value is not None
        ]
        actual_keys = Counter(
            (detail_val_sheet.cell(row, headers["平台"]).value, detail_val_sheet.cell(row, headers["店铺名"]).value)
            for row in actual_rows
        )
        expected_keys = Counter((s["platform"], s["shop_name"]) for s in formal_shops)
        assert actual_keys == expected_keys, "全平台店铺明细与证据集合不一致：漏行、多行或串店"
        assert all(count == 1 for count in actual_keys.values()), "全平台店铺明细存在重复店铺"

        expected_shop_map = {(s["platform"], s["shop_name"]): s for s in formal_shops}
        shop_row_map = {}
        for row in actual_rows:
            key = (detail_val_sheet.cell(row, headers["平台"]).value, detail_val_sheet.cell(row, headers["店铺名"]).value)
            shop_row_map[key] = row
            record = expected_shop_map[key]
            target = detail_val_sheet.cell(row, cols["target_col"]).value
            total = detail_val_sheet.cell(row, cols["total_col"]).value
            assert target == record.get("target_spu", 0) and total == record.get("exact_shop_spu_seen", 0), f"{key}: SPU与来源不一致"
            if isinstance(total, (int, float)) and total > 0:
                assert 0 <= target <= total, f"{key}: SPU范围无效"
                expected_share = target / total
            else:
                expected_share = 0
            share = detail_val_sheet.cell(row, cols["share_col"]).value
            assert isinstance(share, (int, float)) and math.isclose(share, expected_share, abs_tol=1e-10), f"{key}: 相关占比公式未计算或结果不正确"
            grade = (
                "高匹配" if target >= job["min_spu"] and share >= job["high_match_share"]
                else "达标" if target >= job["min_spu"] and share >= job["min_share"]
                else "不达标"
            )
            assert detail_val_sheet.cell(row, cols["grade_col"]).value == grade, f"{key}: 匹配等级公式未计算或结果错误"
            expected_f = expected_formulas(
                row,
                job,
                target_col=cols["target_letter"],
                total_col=cols["total_letter"],
                share_col=cols["share_letter"],
            )
            actual_f = (
                detail_frm_sheet.cell(row, cols["share_col"]).value,
                detail_frm_sheet.cell(row, cols["grade_col"]).value,
            )
            assert actual_f == expected_f, f"{key}: 关键公式被替换 {actual_f} != {expected_f}"

            lic_code_val = detail_val_sheet.cell(row, headers["平台营业执照信用代码"]).value
            _check_text_cell_not_numeric_id(lic_code_val, f"全平台店铺明细!{key}.平台营业执照信用代码")

        # 3. Verify platform license integrity verbatim
        qualifications = evidence.get("qualifications") or {}
        for shop_name, qual in qualifications.items():
            if not valid_qualification(qual):
                continue
            matched_keys = [k for k in shop_row_map if k[1] == shop_name]
            for key in matched_keys:
                row = shop_row_map[key]
                actual_company = detail_val_sheet.cell(row, headers["平台营业执照公司名称"]).value
                actual_code = detail_val_sheet.cell(row, headers["平台营业执照信用代码"]).value
                assert normalized_name(actual_company) == normalized_name(qual.get("company_name")), f"{key}: 平台营业执照公司名称不一致"
                assert normalized_code(actual_code) == normalized_code(qual.get("credit_code")), f"{key}: 平台营业执照信用代码不一致"
                assert detail_val_sheet.cell(row, headers["主体一致性"]).value == "平台营业执照已确认", f"{key}: 主体一致性状态错误"

        # 4. Verify 主体招商作战表 group completeness & text-formatted USCC / phone cells
        war_sheet = value_book["主体招商作战表"]
        war_headers = {cell.value: cell.column for cell in war_sheet[3] if cell.value is not None}
        needed_war = {"主体组ID", "统一社会信用代码", "首选可拨电话", "备选电话", "归并依据", "关联店铺数"}
        assert needed_war.issubset(war_headers), f"主体招商作战表缺少必要字段: {needed_war - set(war_headers)}"

        actual_group_ids = [
            war_sheet.cell(row, war_headers["主体组ID"]).value
            for row in range(4, war_sheet.max_row + 1)
            if war_sheet.cell(row, war_headers["主体组ID"]).value is not None
        ]
        expected_group_ids = [g["group_id"] for g in groups]
        assert Counter(actual_group_ids) == Counter(expected_group_ids), "主体招商作战表主体组集合与归并结果不一致"

        for row in range(4, war_sheet.max_row + 1):
            gid = war_sheet.cell(row, war_headers["主体组ID"]).value
            if gid is None:
                continue
            uscc_val = war_sheet.cell(row, war_headers["统一社会信用代码"]).value
            _check_text_cell_not_numeric_id(uscc_val, f"主体招商作战表!{gid}.统一社会信用代码")
            for pcol in ("首选可拨电话", "备选电话"):
                pval = war_sheet.cell(row, war_headers[pcol]).value
                _check_text_cell_not_numeric_id(pval, f"主体招商作战表!{gid}.{pcol}")

        # 5. Verify no secrets in job directory text files
        for path in job_dir.rglob("*"):
            if path.is_file() and path.suffix.lower() in {".json", ".txt", ".log", ".md", ".py"}:
                text = path.read_text(encoding="utf-8", errors="ignore")
                assert not SECRET_PATTERN.search(text), f"possible secret in {path}"

        return {
            "ok": True,
            "version": "2.0",
            "category": job["category"],
            "formal_shops": len(actual_rows),
            "merchant_groups": len(actual_group_ids),
            "platforms": sorted({s["platform"] for s in formal_shops}),
            "workbook": str(workbook_path),
            "formula_errors": 0,
        }
    finally:
        formula_book.close()
        value_book.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-dir", required=True)
    parser.add_argument("--workbook")
    parser.add_argument("--v2", action="store_true", help="Verify 8-sheet v2.0 Omni-Channel workbook")
    parser.add_argument("--db", help="Optional path to merchants.db SQLite cache")
    parser.add_argument("--legacy-workbook", action="store_true", help="Verify legacy 6-sheet workbook (default)")
    args = parser.parse_args()
    if args.v2 and not args.legacy_workbook:
        result = verify_v2_workbook(args.job_dir, args.workbook, db_path=args.db)
    else:
        result = verify(args.job_dir, args.workbook)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
