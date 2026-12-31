import argparse
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from common import load_job, parse_sales_lower_bound
from entity_rollup import load_job_evidence, rollup_merchants
from subject_identity import valid_qualification
from workbook_formulas import cache_generated_formulas, expected_formulas


V2_COMPACT_SHEET_NAMES = [
    "招商拨打清单",
    "核对与淘汰明细",
]

V2_SHEET_NAMES = [
    "全网招商概览",
    "主体招商作战表",
    "全平台店铺明细",
    "三级联系与证据链",
    "主体核验明细",
    "未确认与门禁待办",
    "淘汰与样本审计",
    "口径与规则复现",
]

COMPACT_TIER_LABEL = {
    "P0-头部全网": "S级-跨平台",
    "P1-高优": "A级-高优",
    "P2-常规": "B级-常规",
    "P3-待核验": "C级-待核验",
}

SOURCE_DISPLAY_CN = {
    "riskbird_web": "风鸟工商详情",
    "qcc_web": "企查查网页",
    "qcc_snapshot": "企查查快照",
    "tianyancha_card": "天眼查快照",
    "aiqicha_card": "爱企查卡",
    "baidu_card": "百度公开摘要",
    "baidu_baike": "百度百科",
    "baidu_poi": "百度地图",
    "official_website": "企业官网",
    "yellowurl": "企业黄页",
    "yellowpage": "企业黄页",
    "imported_license": "导入营业执照",
    "imported_brand_owner": "导入品牌方",
    "imported_factory": "导入工厂",
    "sqlite_cache": "历史核验缓存",
    "public_phone_hunt": "公开碎片验证",
}

ROLLUP_BASIS_LABEL = {
    "credit_code_exact": "统一社会信用代码精确一致",
    "brand_owner_uscc": "品牌方USCC归并（多持证主体）",
    "unverified_shop": "单店待核验（未归并）",
}

CONTACT_STATUS_LABEL = {
    "cross_validated": "多源交叉验证",
    "visible_records": "页面可见记录",
    "visible_records_partial": "页面部分可见",
    "single_source": "单源记录",
    "not_disclosed": "未披露",
    "masked": "掩码未解",
}

TIER_FILL = {
    "P0-头部全网": "D9F2E6",
    "P1-高优": "D9EAF7",
    "P2-常规": "FFF2CC",
    "P3-待核验": "F4CCCC",
}


NAVY = "17365D"
BLUE = "1F4E78"
LIGHT_BLUE = "D9EAF7"
GREEN = "E2F0D9"
YELLOW = "FFF2CC"
RED = "F4CCCC"
WHITE = "FFFFFF"
TEXT = "1F2937"
THIN = Side(style="thin", color="D6DCE4")


def load_optional(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def extract_contacts(contact):
    info = contact.get("联系方式信息", {}) if isinstance(contact, dict) else {}
    phones = [item.get("电话号码", "") for item in info.get("电话", []) if item.get("电话号码")]
    emails = [item.get("邮箱", "") for item in info.get("邮箱", []) if item.get("邮箱")]
    return "；".join(dict.fromkeys(phones)), "；".join(dict.fromkeys(emails))


def contact_row_height(phones, emails, minimum):
    phone_lines = len(phones.split("；")) if phones else 0
    email_lines = len(emails.split("；")) if emails else 0
    return max(minimum, 16 * max(phone_lines, email_lines) + 8)


def render_evidence(*records):
    values = []
    for record in records:
        for field in ("evidence", "source_url"):
            value = record.get(field)
            if isinstance(value, str) and value.strip():
                values.append(value.strip())
        for source in record.get("sources") or []:
            if isinstance(source, dict) and source.get("url"):
                values.append(str(source["url"]).strip())
    return "\n".join(dict.fromkeys(values))


def sales_summary(audit):
    values = [parse_sales_lower_bound(item.get("sales")) for item in audit.get("target_items", [])]
    values = [value for value in values if value is not None]
    return sum(values), len(values)


def has_confirmed_identity_evidence(candidate):
    if candidate.get("selected") not in {True, "是", "yes"}:
        return False
    if candidate.get("evidence_type") != "credit_code_match":
        return False
    registration = candidate.get("registration", {}) if isinstance(candidate.get("registration"), dict) else {}
    company = registration.get("企业名称") or candidate.get("company", "")
    credit_code = re.sub(r"\s+", "", str(registration.get("统一社会信用代码") or candidate.get("credit_code", ""))).upper()
    matched_credit_code = re.sub(r"\s+", "", str(candidate.get("matched_credit_code", ""))).upper()
    evidence = candidate.get("evidence") or candidate.get("source_url", "")
    return bool(company and credit_code and matched_credit_code == credit_code and evidence)


def selected_company(enrichment, shop):
    return next((row for row in enrichment.get(shop, []) if has_confirmed_identity_evidence(row)), {})


def normalize_legal_identity(value):
    return re.sub(r"[\s（）()·•,，。]", "", str(value or "")).lower()


def candidate_identity(candidate):
    registration = candidate.get("registration", {}) if isinstance(candidate.get("registration"), dict) else {}
    return (
        registration.get("企业名称") or candidate.get("company", ""),
        re.sub(r"\s+", "", str(registration.get("统一社会信用代码") or candidate.get("credit_code", ""))).upper(),
    )


def qualification_matches(candidate, qualification):
    company, credit_code = candidate_identity(candidate)
    qualification_company = qualification.get("company_name", "")
    qualification_code = re.sub(r"\s+", "", str(qualification.get("credit_code", ""))).upper()
    if qualification_code and credit_code:
        return qualification_code == credit_code
    return bool(qualification_company and normalize_legal_identity(company) == normalize_legal_identity(qualification_company))


def qualification_subject(qualification, matched_candidate=None):
    registration = dict((matched_candidate or {}).get("registration", {}))
    qualification_registration = {
        "企业名称": qualification.get("company_name", ""),
        "统一社会信用代码": qualification.get("credit_code", ""),
        "法定代表人": qualification.get("legal_person", ""),
        "注册地址": qualification.get("address", ""),
        "成立日期": qualification.get("established", ""),
    }
    registration.update({key: value for key, value in qualification_registration.items() if value})
    return {
        **(matched_candidate or {}),
        "company": qualification.get("company_name", ""),
        "selected": True,
        "evidence_type": "platform_qualification",
        "subject_role": "平台营业执照持证经营主体",
        "subject_confidence": "已由平台营业执照确认",
        "evidence": qualification.get("source_url", ""),
        "registration": registration,
    }


def resolve_confirmed_subject(enrichment, shop, qualification=None):
    qualification = qualification or {}
    candidates = enrichment.get(shop, [])
    if valid_qualification(qualification):
        matched = next((candidate for candidate in candidates if qualification_matches(candidate, qualification)), None)
        return qualification_subject(qualification, matched)
    if qualification:
        return {}
    return selected_company(enrichment, shop)


def candidate_outreach(enrichment, shop, qualification=None):
    candidates = enrichment.get(shop, [])
    company_lines = []
    phone_lines = []
    email_lines = []
    address_lines = []
    for index, candidate in enumerate(candidates, 1):
        registration = candidate.get("registration", {}) if isinstance(candidate.get("registration"), dict) else {}
        if registration.get("error"):
            registration = {}
        company = registration.get("企业名称") or candidate.get("company", "")
        if not company:
            continue
        role = candidate.get("role") or candidate.get("subject_role") or "候选企业"
        if valid_qualification(qualification):
            relationship = "与平台营业执照一致" if qualification_matches(candidate, qualification) else "与平台营业执照不一致，仅供建联线索"
        else:
            relationship = "有闭环证据" if has_confirmed_identity_evidence(candidate) else "待核验店铺关系，不是已确认主体"
        company_lines.append(f"{index}. {company}（{role}，{relationship}）")
        phones, emails = extract_contacts(candidate.get("contact", {}))
        if phones:
            phone_lines.append(f"{company}：{phones}")
        if emails:
            email_lines.append(f"{company}：{emails}")
        address = registration.get("注册地址", "")
        if address:
            address_lines.append(f"{company}：{address}")
    if not company_lines:
        note = "未取得公开企业候选联系方式；优先使用店铺客服/旺旺建联并索取营业执照主体。"
    elif valid_qualification(qualification):
        note = f'平台营业执照主体为“{qualification.get("company_name", "")}”；其他公司仅作建联线索，不得写入已确认主体。'
    elif len(company_lines) == 1:
        note = "仅有1个企业候选，但不等于当前店铺主体；联系时先核验店铺名称、营业执照和授权关系。"
    else:
        note = f"存在{len(company_lines)}个企业候选；电话、邮箱和地址仅用于初步建联，联系时先核验与店铺的关系，不能按第一名认定主体。"
    return {
        "candidate_companies": "\n".join(company_lines),
        "candidate_phones": "\n".join(phone_lines),
        "candidate_emails": "\n".join(email_lines),
        "candidate_addresses": "\n".join(address_lines),
        "outreach_note": note,
    }


def outreach_row_height(row, minimum=68):
    values = [row.get("candidate_companies", ""), row.get("candidate_phones", ""), row.get("candidate_emails", ""), row.get("candidate_addresses", "")]
    estimated_lines = []
    for value in values:
        lines = str(value or "").splitlines()
        estimated_lines.append(sum(max(1, (len(line) + 39) // 40) for line in lines) if lines else 0)
    return max(minimum, contact_row_height(row.get("candidate_phones", ""), row.get("candidate_emails", ""), minimum), 16 * max(estimated_lines, default=0) + 8)


def prepare_audit_failures(job_dir, job):
    errors = load_optional(job_dir / "audit_errors.json", {})
    labels = {
        "risk_control": "淘宝风控挑战（需人工验证）",
        "browser_transient_error": "Browser Bridge/MTop瞬时超时",
        "browser_error": "浏览器错误",
        "skipped_by_operator": "持续异常后显式跳过",
        "search_no_exact_shop_items": "搜索反查未命中精确店铺商品（审计未完成）",
    }
    actions = {
        "risk_control": "用户完成淘宝滑块/验证码后从断点续跑",
        "browser_transient_error": "恢复Bridge后换新会话低频补跑；出现风控立即停止",
        "browser_error": "先运行webcli doctor诊断，再按错误类型补跑",
        "skipped_by_operator": "恢复后移除--skip-shop并定向补跑",
        "search_no_exact_shop_items": "仅在用户再次验证后低频定向补查；当前不判为淘汰",
    }
    failures = []
    for shop_name, record in errors.items():
        target = record.get("target", {})
        status = record.get("status", "browser_error")
        first_line = str(record.get("reason", "")).splitlines()[0]
        reason = labels.get(status, status)
        if first_line and first_line not in reason:
            reason = f"{reason}；{first_line}"
        failures.append({
            "category": target.get("category") or job["category"],
            "platform": target.get("platform", ""),
            "shop_name": shop_name,
            "company": "",
            "missing_fields": "店铺商品结构审计",
            "reason": reason,
            "next_step": actions.get(status, "核对错误账本后定向补跑"),
            "store_url": target.get("shop_url", ""),
        })
    return failures


def prepare_rows(job_dir):
    job = load_job(job_dir)
    audit = load_optional(job_dir / "assortment_audit.json", {})
    storefronts = load_optional(job_dir / "storefronts.json", {})
    qualifications = load_optional(job_dir / "platform_qualifications.json", {})
    enrichment = load_optional(job_dir / "company_enrichment.json", {})
    formal, rejected = [], []
    for record in audit.values():
        store = storefronts.get(record["shop_name"], {})
        qualification = qualifications.get(record["shop_name"], {})
        if not record.get("passes_minimum"):
            reasons = []
            if record.get("target_spu", 0) < job["min_spu"]:
                reasons.append(f'目标SPU<{job["min_spu"]}')
            if record.get("target_share", 0) < job["min_share"]:
                reasons.append(f'目标占比<{job["min_share"]:.0%}')
            rejected.append({**record, "reason": "；".join(reasons), "store_url": store.get("official_url") or record.get("shop_url", "")})
            continue
        company_record = resolve_confirmed_subject(enrichment, record["shop_name"], qualification)
        registration = company_record.get("registration", {}) if isinstance(company_record, dict) else {}
        if not isinstance(registration, dict) or registration.get("error"):
            registration = {}
        phone, email = extract_contacts(company_record.get("contact", {})) if company_record else ("", "")
        outreach = candidate_outreach(enrichment, record["shop_name"], qualification)
        payment, sales_count = sales_summary(record)
        company = registration.get("企业名称") or company_record.get("company", "")
        mismatched_candidates = [candidate for candidate in enrichment.get(record["shop_name"], []) if valid_qualification(qualification) and not qualification_matches(candidate, qualification)]
        subject_consistency = "平台营业执照已确认" if valid_qualification(qualification) else ("强证据已确认" if company else "未确认")
        pending = company_record.get("pending", "") if company_record else ""
        if mismatched_candidates:
            pending = "企业搜索候选与平台营业执照不一致，已禁止写入正式主体；联系方式如需使用，必须先核验授权或关联关系。"
        elif not company:
            pending = "主体待店铺资质页确认；企业搜索结果只能作为待核验建联候选"
        formal.append({
            **record,
            "shop_type": store.get("shop_type") or ("天猫店" if record["platform"] == "天猫" else "淘宝店（企业/个人待核验）"),
            "store_url": store.get("official_url") or record.get("shop_url", ""),
            "shop_id": store.get("shop_id", ""),
            "seller_id": store.get("seller_id", ""),
            "license_company": qualification.get("company_name", ""),
            "license_credit_code": qualification.get("credit_code", ""),
            "subject_consistency": subject_consistency,
            **outreach,
            "payment_lower_bound": payment,
            "sales_item_count": sales_count,
            "company": company,
            "legal_person": registration.get("法定代表人", ""),
            "phone": phone,
            "email": email,
            "address": registration.get("注册地址", ""),
            "established": registration.get("成立日期", ""),
            "credit_code": registration.get("统一社会信用代码", ""),
            "status": registration.get("登记状态", ""),
            "subject_role": (company_record.get("role") or company_record.get("subject_role", "")) if company_record else "",
            "subject_confidence": (company_record.get("confidence") or company_record.get("subject_confidence") or "未确认") if company_record else "未确认",
            "evidence": render_evidence(company_record, *enrichment.get(record["shop_name"], [])),
            "pending": pending,
        })
    formal.sort(key=lambda row: (0 if row["match_grade"] == "高匹配" else 1, -row["payment_lower_bound"], row["shop_name"]))
    rejected.sort(key=lambda row: (-row.get("target_spu", 0), row["shop_name"]))
    missing = []
    fields = [("公司名称", "company"), ("法人", "legal_person"), ("公司电话", "phone"), ("邮箱", "email"), ("注册地址", "address"), ("成立日期", "established"), ("统一社会信用代码", "credit_code")]
    for row in formal:
        absent = [label for label, key in fields if not row.get(key)]
        if absent:
            missing.append({"category": row.get("category") or job["category"], "platform": row["platform"], "shop_name": row["shop_name"], "company": row["company"], "missing_fields": "、".join(absent), "reason": "主体未唯一确认" if not row["company"] else "公开渠道未披露或本次MCP未返回", "next_step": row["pending"], "store_url": row["store_url"]})
    return job, formal, rejected, missing, prepare_audit_failures(job_dir, job)


def style_title(sheet, title, subtitle, end_column):
    end_letter = get_column_letter(end_column)
    sheet.merge_cells(f"A1:{end_letter}1")
    sheet["A1"] = title
    sheet["A1"].fill = PatternFill("solid", fgColor=NAVY)
    sheet["A1"].font = Font(name="Microsoft YaHei", size=16, bold=True, color=WHITE)
    sheet["A1"].alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 34
    sheet.merge_cells(f"A2:{end_letter}2")
    sheet["A2"] = subtitle
    sheet["A2"].fill = PatternFill("solid", fgColor=LIGHT_BLUE)
    sheet["A2"].font = Font(name="Microsoft YaHei", size=10, color=TEXT)
    sheet["A2"].alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[2].height = 42


def style_table(sheet, header_row, widths, row_height=48):
    border = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    for cell in sheet[header_row]:
        cell.fill = PatternFill("solid", fgColor=BLUE)
        cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color=WHITE)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for row in sheet.iter_rows(min_row=header_row + 1, max_row=sheet.max_row):
        for cell in row:
            cell.font = Font(name="Microsoft YaHei", size=9, color=TEXT)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border
        sheet.row_dimensions[row[0].row].height = row_height
    sheet.freeze_panes = f"A{header_row + 1}"
    sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(sheet.max_column)}{sheet.max_row}"
    sheet.sheet_view.showGridLines = False


def add_overview(workbook, job, formal, rejected, missing, audit_failures):
    sheet = workbook.active
    sheet.title = "概览"
    style_title(sheet, f'{job["category"]}｜淘宝 + 天猫TOP商家招商概览', f'搜索样本初筛：目标SPU≥{job["min_spu"]}、样本目标占比≥{job["min_share"]:.0%}；不代表全店主营占比或全市场Top排名。淘宝/C店不是淘汰条件。', 8)
    sheet.append(["指标", "总计", "天猫", "淘宝", "高匹配", "达标", "主体已补", "存在未确认字段"])
    sheet.append(["正式招商记录", len(formal), sum(row["platform"] == "天猫" for row in formal), sum(row["platform"] == "淘宝" for row in formal), sum(row["match_grade"] == "高匹配" for row in formal), sum(row["match_grade"] == "达标" for row in formal), sum(bool(row["company"]) for row in formal), len(missing)])
    sheet.append(["淘汰记录", len(rejected), "", "", "", "", "", ""])
    sheet.append(["未完成审计", len(audit_failures), sum(row["platform"] == "天猫" for row in audit_failures), sum(row["platform"] == "淘宝" for row in audit_failures), "", "", "", "详见未确认字段"])
    sheet.append([])
    sheet.append(["口径", "说明", "", "", "", "", "", ""])
    notes = [("类目范围", job.get("scope_note", "")), ("精准命中", "按精确店铺名反聚合搜索样本，以唯一商品ID计SPU；未证明全店分页完整，不代表全店主营占比。"), ("销量", "付款人数展示下限用于相对排序，不等同近30天月销。"), ("主体", "公司可能是品牌/生产/运营候选，最终以店铺资质页为准；多候选不自动取第一名。")]
    for label, text in notes:
        sheet.append([label, text, "", "", "", "", "", ""])
        sheet.merge_cells(start_row=sheet.max_row, start_column=2, end_row=sheet.max_row, end_column=8)
    style_table(sheet, 3, [22, 16, 14, 14, 14, 14, 16, 20], 38)


def add_formal(workbook, job, rows):
    sheet = workbook.create_sheet("正式招商商家")
    headers = ["序号", "类目", "平台/店铺类型", "店铺名", "目标SPU", "精确店铺SPU", "相关占比", "匹配等级", "付款人数展示下限", "有销量展示商品数", "店铺链接", "shopId", "sellerId", "建联候选公司（非店铺主体，待核验）", "候选电话（待核验）", "候选邮箱（待核验）", "候选地址（待核验）", "建联提示", "平台营业执照公司名称", "平台营业执照信用代码", "主体一致性", "主体角色", "主体置信度", "公司名称", "法人", "公司电话", "邮箱", "注册地址", "成立日期", "统一社会信用代码", "登记状态", "数据来源/证据", "待确认项"]
    style_title(sheet, f'{job["category"]}｜正式招商商家｜淘宝 + 天猫', f'搜索样本初筛：目标SPU≥{job["min_spu"]}、样本占比≥{job["min_share"]:.0%}；精确店铺SPU仅指店名精确匹配的已见样本，不代表全店。候选联系方式不证明店铺主体。', len(headers))
    sheet.append(headers)
    for index, row in enumerate(rows, 1):
        excel_row = sheet.max_row + 1
        sheet.append([index, row.get("category") or job["category"], f'{row["platform"]}｜{row["shop_type"]}', row["shop_name"], row["target_spu"], row["exact_shop_spu_seen"], f"=IFERROR(E{excel_row}/F{excel_row},0)", f'=IF(AND(E{excel_row}>={job["min_spu"]},G{excel_row}>={job["high_match_share"]}),"高匹配",IF(AND(E{excel_row}>={job["min_spu"]},G{excel_row}>={job["min_share"]}),"达标","不达标"))', row["payment_lower_bound"], row["sales_item_count"], row["store_url"], row["shop_id"], row["seller_id"], row["candidate_companies"], row["candidate_phones"], row["candidate_emails"], row["candidate_addresses"], row["outreach_note"], row["license_company"], row["license_credit_code"], row["subject_consistency"], row["subject_role"], row["subject_confidence"], row["company"], row["legal_person"], row["phone"], row["email"], row["address"], row["established"], row["credit_code"], row["status"], row["evidence"], row["pending"]])
        sheet.cell(excel_row, 7).number_format = "0.0%"
    style_table(sheet, 3, [7, 12, 24, 25, 11, 13, 11, 11, 16, 16, 40, 14, 16, 48, 48, 48, 56, 42, 34, 24, 22, 24, 28, 34, 12, 26, 28, 44, 13, 24, 20, 42, 44], 68)
    for row_number, row in enumerate(rows, 4):
        sheet.row_dimensions[row_number].height = max(contact_row_height(row["phone"], row["email"], 68), outreach_row_height(row))
    if rows:
        sheet.conditional_formatting.add(f"G4:G{sheet.max_row}", CellIsRule(operator="greaterThanOrEqual", formula=[str(job["high_match_share"])], fill=PatternFill("solid", fgColor=GREEN)))
        sheet.conditional_formatting.add(f"G4:G{sheet.max_row}", CellIsRule(operator="between", formula=[str(job["min_share"]), str(job["high_match_share"] - 0.000001)], fill=PatternFill("solid", fgColor=YELLOW)))
        for row_number in range(4, sheet.max_row + 1):
            confirmed_company_column = headers.index("公司名称") + 1
            if not sheet.cell(row_number, confirmed_company_column).value:
                sheet.cell(row_number, confirmed_company_column).fill = PatternFill("solid", fgColor=RED)


def add_subjects(workbook, job_dir, formal):
    sheet = workbook.create_sheet("主体核验")
    headers = ["店铺名", "平台", "候选类型", "公司/主体", "状态", "成立日期", "统一社会信用代码", "法人", "电话", "邮箱", "关联证据", "核验结论"]
    style_title(sheet, "主体核验｜企业候选与工商补全", "企查查与风鸟双源核验企业，保留所有候选；企业一致不等于店铺关系已确认。", len(headers))
    sheet.append(headers)
    platform = {row["shop_name"]: row["platform"] for row in formal}
    candidates = load_optional(job_dir / "company_candidates.json", {})
    enrichment = load_optional(job_dir / "company_enrichment.json", {})
    qualifications = load_optional(job_dir / "platform_qualifications.json", {})
    for shop, qualification in qualifications.items():
        if not valid_qualification(qualification):
            continue
        sheet.append([
            shop,
            platform.get(shop, ""),
            "平台营业执照主体",
            qualification.get("company_name", ""),
            "",
            qualification.get("established", ""),
            qualification.get("credit_code", ""),
            qualification.get("legal_person", ""),
            "",
            "",
            qualification.get("source_url", ""),
            "已确认当前持证经营主体",
        ])
    for shop, record in candidates.items():
        result = record.get("result", {})
        companies = result.get("企业信息", [])
        if record.get("source") == "fengniao" and isinstance(result.get("data"), list):
            companies = [{"企业名称": item.get("entName") or item.get("ENTNAME"),
                          "状态": item.get("entStatus") or item.get("ENTSTATUS", "")} for item in result["data"]]
        for company in companies:
            legal = company.get("法定代表人名称", [])
            sheet.append([shop, platform.get(shop, ""), "实体识别候选", company.get("企业名称", ""), company.get("状态", ""), company.get("成立日期", ""), company.get("统一社会信用代码", ""), "；".join(legal) if isinstance(legal, list) else legal, "", "", f'检索词：{record.get("query", "")}', "多候选，仅供人工核对"])
    for shop, records in enrichment.items():
        for record in records:
            registration = record.get("registration", {}) if isinstance(record.get("registration"), dict) else {}
            phone, email = extract_contacts(record.get("contact", {}))
            qualification = qualifications.get(shop, {})
            if valid_qualification(qualification):
                conclusion = "与平台营业执照一致" if qualification_matches(record, qualification) else "与平台营业执照不一致，仅作建联候选"
            elif has_confirmed_identity_evidence(record):
                conclusion = "强证据已闭环"
            else:
                conclusion = "候选主体，未确认店铺关系"
            sheet.append([shop, platform.get(shop, ""), "已查工商候选", registration.get("企业名称") or record.get("company", ""), registration.get("登记状态", ""), registration.get("成立日期", ""), registration.get("统一社会信用代码", ""), registration.get("法定代表人", ""), phone, email, render_evidence(record), conclusion])
    style_table(sheet, 3, [26, 10, 20, 32, 18, 13, 24, 12, 26, 28, 42, 34], 58)
    for row_number in range(4, sheet.max_row + 1):
        sheet.row_dimensions[row_number].height = contact_row_height(
            sheet.cell(row_number, 9).value,
            sheet.cell(row_number, 10).value,
            58,
        )


def add_missing(workbook, formal, missing, audit_failures):
    sheet = workbook.create_sheet("未确认字段")
    style_title(sheet, "未确认字段汇总｜查不到的数据与下一步方案", "空白不是没有数据，而是本轮没有足够证据安全归属到店铺。优先取得店铺资质页主体全称或信用代码。", 8)
    sheet.append(["字段", "正式记录数", "已取得数", "缺失数", "建议动作", "", "", ""])
    fields = [("公司名称", "company"), ("法人", "legal_person"), ("公司电话", "phone"), ("邮箱", "email"), ("注册地址", "address"), ("成立日期", "established"), ("统一社会信用代码", "credit_code")]
    for label, key in fields:
        obtained = sum(bool(row.get(key)) for row in formal)
        sheet.append([label, len(formal), obtained, len(formal) - obtained, "平台资质页确认主体后再用企业MCP精确补查", "", "", ""])
        sheet.merge_cells(start_row=sheet.max_row, start_column=5, end_row=sheet.max_row, end_column=8)
    detail_header = sheet.max_row + 2
    for column, value in enumerate(["类目", "平台", "店铺名", "当前候选公司", "未确认字段", "原因", "建议动作", "店铺链接"], 1):
        sheet.cell(detail_header, column, value)
    for row in missing + audit_failures:
        sheet.append([row[key] for key in ["category", "platform", "shop_name", "company", "missing_fields", "reason", "next_step", "store_url"]])
    style_table(sheet, 3, [12, 10, 26, 30, 34, 42, 44, 42], 52)
    for cell in sheet[detail_header]:
        cell.fill = PatternFill("solid", fgColor=BLUE)
        cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color=WHITE)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    sheet.auto_filter.ref = f"A{detail_header}:H{sheet.max_row}"
    sheet.freeze_panes = f"A{detail_header + 1}"


def add_rejected(workbook, job, rows):
    sheet = workbook.create_sheet("淘汰商家")
    headers = ["类目", "平台", "店铺名", "目标SPU", "精确店铺SPU", "相关占比", "带电SPU", "配件SPU", "无关SPU", "淘汰原因", "店铺链接", "采集时间"]
    style_title(sheet, "淘汰商家｜低于门槛", "仅表示本轮搜索样本未达初筛门槛，不代表全店不达标；淘宝/C店不会因店铺类型被淘汰。", len(headers))
    sheet.append(headers)
    for row in rows:
        sheet.append([row.get("category") or job["category"], row["platform"], row["shop_name"], row["target_spu"], row["exact_shop_spu_seen"], row["target_share"], row["electric_spu"], row["accessory_spu"], row["unrelated_spu"], row["reason"], row["store_url"], row.get("captured_at", "")])
        sheet.cell(sheet.max_row, 6).number_format = "0.0%"
    style_table(sheet, 3, [12, 10, 26, 11, 13, 12, 11, 11, 11, 28, 42, 24], 48)


def add_method(workbook, job):
    sheet = workbook.create_sheet("口径与复用")
    style_title(sheet, "口径与复用方法｜换其他二级类目也可执行", "先采集店名精确匹配的搜索样本，再做样本初筛，最后锚定工商主体；全店覆盖仍待核验。", 6)
    sheet.append(["步骤", "目的", "输入", "处理规则", "输出", "质量控制"])
    rows = [(1, "类目发现", "类目核心词+同义词", "淘宝全平台搜索，淘宝与天猫都保留", "候选店铺池", "低频访问"), (2, "店铺反聚合", "候选店铺名", "精确店铺名+唯一商品ID", "精确店铺SPU", "排除其他店铺"), (3, "目标识别", "商品标题", "目标词与排除词", "目标SPU", "抽查误判"), (4, "结构门槛", "目标SPU/店铺SPU", f'SPU≥{job["min_spu"]}且占比≥{job["min_share"]:.0%}', "正式/淘汰", "两平台同规则"), (5, "主体锚定", "资质/公司全称或品牌", "精确主体先企查查；模糊主体先风鸟", "公司和联系方式", "另一数据源复核补缺"), (6, "人工终审", "店铺资质页", "核对当前持证主体", "最终招商主体", "验证码由用户完成")]
    for row in rows:
        sheet.append(row)
    sheet.append([])
    sheet.append(["参数", "当前值", "说明", "", "", ""])
    params = [("类目", job["category"], job.get("scope_note", "")), ("查询词", "、".join(job["queries"]), "发现词可扩展"), ("目标词", "、".join(job["include_patterns"]), "标题至少命中一个"), ("排除词", "、".join(job["exclude_patterns"] + job["accessory_patterns"]), "配件和无关商品"), ("带电商品", "排除" if job.get("exclude_electric") else "保留", "按类目任务配置")]
    for label, value, note in params:
        sheet.append([label, value, note, "", "", ""])
        sheet.merge_cells(start_row=sheet.max_row, start_column=3, end_row=sheet.max_row, end_column=6)
    style_table(sheet, 3, [10, 22, 30, 48, 28, 34], 54)


def build(job_dir, output=None):
    job_dir = Path(job_dir).resolve()
    job, formal, rejected, missing, audit_failures = prepare_rows(job_dir)
    workbook = Workbook()
    workbook.properties.creator = "taobao-tmall-top-merchants"
    add_overview(workbook, job, formal, rejected, missing, audit_failures)
    add_formal(workbook, job, formal)
    add_subjects(workbook, job_dir, formal)
    add_missing(workbook, formal, missing, audit_failures)
    add_rejected(workbook, job, rejected)
    add_method(workbook, job)
    for sheet in workbook.worksheets:
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
        sheet.page_setup.fitToWidth = 2 if sheet.max_column >= 15 else 1
        sheet.page_setup.fitToHeight = 0
        sheet.print_title_rows = "1:3"
    output_path = Path(output) if output else job_dir / "outputs" / f'{job["category"]}_淘宝天猫TOP商家招商表.xlsx'
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    cache_generated_formulas(output_path, job)
    return output_path




def _set_text_cell(sheet, row, col, value):
    cell = sheet.cell(row, col)
    cell.value = "" if value is None else str(value)
    cell.number_format = "@"
    return cell


def _estimate_row_height(values, minimum=42, chars_per_line=28, line_height=15):
    max_lines = 1
    for value in values:
        if value is None:
            continue
        lines = str(value).splitlines() or [""]
        total = sum(max(1, (len(line) + chars_per_line - 1) // chars_per_line) for line in lines)
        if total > max_lines:
            max_lines = total
    return max(minimum, max_lines * line_height + 10)


def _add_v2_overview(workbook, job, formal_shops, rejected_shops, groups, evidence):
    sheet = workbook.active
    sheet.title = "全网招商概览"
    cache_stats = evidence.get("cache_stats") or {}
    pending_gates = evidence.get("pending_gates") or []
    subtitle = (
        f"全网多平台招商作战表（v2.0）：目标SPU≥{job['min_spu']}、样本占比≥{job['min_share']:.0%}；"
        "按18位有效USCC与已核验品牌方严格归并，绝不跨平台混加不同口径销量。"
    )
    style_title(sheet, f"{job['category']}｜全网TOP商家招商概览（v2.0）", subtitle, 8)

    platform_keys = ["天猫", "淘宝", "抖音", "拼多多"]
    plat_counts = {p: sum(s["platform"] == p for s in formal_shops) for p in platform_keys}
    other_count = sum(s["platform"] not in platform_keys for s in formal_shops)

    groups_with_ab = sum(
        1 for g in groups
        if any(not c.get("is_agency_suspect") and c.get("confidence_grade") in {"A", "B"} for c in g["best_contacts"])
    )
    ab_coverage = (groups_with_ab / len(groups)) if groups else 0.0
    agency_contacts = sum(
        1 for g in groups for c in g["best_contacts"] if c.get("is_agency_suspect")
    )

    sheet.append(["核心指标", "总计", "天猫", "淘宝", "抖音", "拼多多", "其他", "说明"])
    sheet.append([
        "正式达标店铺数", len(formal_shops),
        plat_counts["天猫"], plat_counts["淘宝"], plat_counts["抖音"], plat_counts["拼多多"], other_count,
        "按(平台, 店铺名)唯一计数",
    ])
    sheet.append([
        "归并独立商家主体组", len(groups),
        sum(1 for g in groups if "天猫" in g["platforms"]),
        sum(1 for g in groups if "淘宝" in g["platforms"]),
        sum(1 for g in groups if "抖音" in g["platforms"]),
        sum(1 for g in groups if "拼多多" in g["platforms"]),
        sum(1 for g in groups if any(p not in platform_keys for p in g["platforms"])),
        "USCC精确/品牌方USCC归并",
    ])
    sheet.append([
        "A/B级可拨电话覆盖率", ab_coverage,
        "", "", "", "", "",
        f"{groups_with_ab}/{len(groups)} 组拥有非代记账A/B级电话",
    ])
    sheet.cell(sheet.max_row, 2).number_format = "0.0%"
    sheet.append([
        "疑似代记账号码数", agency_contacts, "", "", "", "", "",
        "已标记预警，排在同级非代记账号码之后",
    ])
    sheet.append([
        "待人工处理门禁数", len(pending_gates), "", "", "", "", "",
        "详见「未确认与门禁待办」页签",
    ])
    sheet.append([
        "淘汰店铺记录数", len(rejected_shops),
        sum(s["platform"] == "天猫" for s in rejected_shops),
        sum(s["platform"] == "淘宝" for s in rejected_shops),
        sum(s["platform"] == "抖音" for s in rejected_shops),
        sum(s["platform"] == "拼多多" for s in rejected_shops),
        sum(s["platform"] not in platform_keys for s in rejected_shops),
        "详见「淘汰与样本审计」页签",
    ])
    sheet.append([
        "未完成审计店铺数", len(evidence.get("audit_failures") or []),
        "", "", "", "", "",
        "风控/超时中断，不计入淘汰",
    ])

    sheet.append([])
    tier_header = sheet.max_row + 1
    sheet.append(["优先级分层", "主体组数", "占比", "代表特征", "", "", "", ""])
    sheet.merge_cells(start_row=tier_header, start_column=4, end_row=tier_header, end_column=8)
    tier_notes = [
        ("P0-头部全网", "跨2+平台覆盖，且具备核验主体或A/B级可拨电话"),
        ("P1-高优", "评分≥55，或已核验USCC+A/B级非代记账电话"),
        ("P2-常规", "已核验主体或具备公开线索电话，常规跟进"),
        ("P3-待核验", "未完成USCC核验或暂无A/B级电话，先核实主体"),
    ]
    for tier, desc in tier_notes:
        cnt = sum(1 for g in groups if g["priority_tier"] == tier)
        pct = (cnt / len(groups)) if groups else 0.0
        r = sheet.max_row + 1
        sheet.append([tier, cnt, pct, desc, "", "", "", ""])
        sheet.cell(r, 3).number_format = "0.0%"
        sheet.merge_cells(start_row=r, start_column=4, end_row=r, end_column=8)
        sheet.cell(r, 1).fill = PatternFill("solid", fgColor=TIER_FILL[tier])

    sheet.append([])
    cache_header = sheet.max_row + 1
    sheet.append(["缓存与数据来源汇总", "数量/状态", "说明", "", "", "", "", ""])
    sheet.merge_cells(start_row=cache_header, start_column=3, end_row=cache_header, end_column=8)
    cache_rows = [
        ("SQLite缓存库", "已启用" if cache_stats.get("db_present") else "未启用", cache_stats.get("db_path") or "仅使用任务目录JSON证据"),
        ("缓存店铺/主体/关系", f"{cache_stats.get('shop_count', 0)} / {cache_stats.get('entity_count', 0)} / {cache_stats.get('link_count', 0)}", "shops / entities / shop_entity_links"),
        ("缓存已解析联系人", cache_stats.get("resolved_contact_count", 0), "resolved_contacts 表命中记录"),
        ("风鸟网页缓存(browser_cache)", cache_stats.get("browser_cache_count", 0), "已桥接写入实体与联系证据链"),
        ("多源掩码交叉验证(phone_hunt)", cache_stats.get("phone_hunt_count", 0), "来自 phone_hunt_reconciled.json"),
    ]
    for label, val, desc in cache_rows:
        r = sheet.max_row + 1
        sheet.append([label, val, desc, "", "", "", "", ""])
        sheet.merge_cells(start_row=r, start_column=3, end_row=r, end_column=8)

    style_table(sheet, 3, [26, 14, 10, 10, 10, 10, 10, 36], 30)
    border = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    for hrow in (tier_header, cache_header):
        for cell in sheet[hrow]:
            cell.fill = PatternFill("solid", fgColor=BLUE)
            cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color=WHITE)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
    sheet.auto_filter.ref = "A3:H10"


def _add_v2_warbook(workbook, job, groups):
    sheet = workbook.create_sheet("主体招商作战表")
    headers = [
        "优先级", "主体组ID", "品牌", "全网覆盖平台", "关联店铺数", "关联店铺与链接",
        "归并依据", "执照主体（L1）", "统一社会信用代码", "品牌方（L2）", "生产工厂（L3）",
        "首选可拨电话", "备选电话", "联系人/建议称呼", "号码置信度", "代记账预警",
        "建议开场话术", "各平台销量口径摘要", "待确认/门禁提示",
    ]
    subtitle = (
        "1行=1个归并后的独立商家主体组。优先拨打非代记账A/B级电话；"
        "多持证主体（品牌方归并）已逐店列出全部执照主体；USCC与电话均为文本格式防失真。"
    )
    style_title(sheet, f"{job['category']}｜主体招商作战表（v2.0）", subtitle, len(headers))
    sheet.append(headers)

    for g in groups:
        r = sheet.max_row + 1
        shop_lines = [
            f"[{s['platform']}] {s['shop_name']}" + (f" | {s.get('store_url') or s.get('shop_url')}" if (s.get("store_url") or s.get("shop_url")) else "")
            for s in g["shops"]
        ]
        if g["license_entities"]:
            if len(g["license_entities"]) == 1:
                lic_ent = g["license_entities"][0]
                l1_text = lic_ent.get("company_name", "")
                l1_uscc = lic_ent.get("credit_code", "")
            else:
                l1_text = "\n".join(
                    f"{e.get('company_name', '')}（{'、'.join(e.get('shop_names') or [])}）"
                    for e in g["license_entities"]
                )
                l1_uscc = "\n".join(
                    e.get("credit_code", "") for e in g["license_entities"] if e.get("credit_code")
                )
        else:
            l1_text = ""
            l1_uscc = ""

        bo = g.get("brand_owner_entity") or {}
        bo_text = (
            f"{bo.get('company_name', '')}" + (f"（{bo['credit_code']}）" if bo.get("credit_code") else "")
            if bo.get("company_name") else ""
        )
        fac = g.get("factory_entity") or {}
        fac_text = (
            f"{fac.get('company_name', '')}" + (f"（{fac['credit_code']}）" if fac.get("credit_code") else "")
            if fac.get("company_name") else ""
        )

        contacts = g["best_contacts"]
        primary = contacts[0] if contacts else None
        backups = [c["phone"] for c in contacts[1:4] if c.get("phone")]
        primary_phone = primary["phone"] if primary else ""
        backup_phones = "；".join(backups)
        if primary:
            person_text = primary.get("contact_person", "未披露/未确认")
            if primary.get("contact_title") and primary["contact_title"] not in {"未披露/未确认", ""}:
                person_text = f"{person_text}（{primary['contact_title']}）"
            grade_text = primary.get("confidence_grade", "C")
            agency_text = "是：" + "；".join(primary.get("agency_reasons") or ["高风险代记账特征"]) if primary.get("is_agency_suspect") else "否"
            script_text = primary.get("opening_script", "")
        else:
            person_text = "未披露/未确认"
            grade_text = ""
            agency_text = ""
            script_text = ""

        row_values = [
            g["priority_tier"],
            g["group_id"],
            g["brand"],
            " / ".join(g["platforms"]),
            g["shop_count"],
            "\n".join(shop_lines),
            ROLLUP_BASIS_LABEL.get(g["rollup_basis"], g["rollup_basis"]),
            l1_text,
            l1_uscc,
            bo_text,
            fac_text,
            primary_phone,
            backup_phones,
            person_text,
            grade_text,
            agency_text,
            script_text,
            g["sales_by_platform_summary"],
            g["pending_summary"],
        ]
        sheet.append(row_values)

        _set_text_cell(sheet, r, 9, l1_uscc)
        _set_text_cell(sheet, r, 12, primary_phone)
        _set_text_cell(sheet, r, 13, backup_phones)

        tier_color = TIER_FILL.get(g["priority_tier"])
        if tier_color:
            sheet.cell(r, 1).fill = PatternFill("solid", fgColor=tier_color)
        if primary and primary.get("is_agency_suspect"):
            sheet.cell(r, 16).fill = PatternFill("solid", fgColor=RED)
        sheet.row_dimensions[r].height = _estimate_row_height(row_values, minimum=56, chars_per_line=26, line_height=15)

    widths = [14, 24, 14, 18, 11, 44, 22, 34, 24, 30, 30, 18, 28, 20, 11, 20, 44, 32, 36]
    style_table(sheet, 3, widths, 56)
    for r in range(4, sheet.max_row + 1):
        sheet.row_dimensions[r].height = max(56, sheet.row_dimensions[r].height or 56)


def _add_v2_shop_details(workbook, job, groups, evidence):
    sheet = workbook.create_sheet("全平台店铺明细")
    headers = [
        "平台", "店铺类型", "品牌", "主体组ID", "店铺名", "目标SPU", "精确店铺SPU",
        "相关占比", "匹配等级", "销量展示数值", "销量展示口径", "店铺链接",
        "平台营业执照公司名称", "平台营业执照信用代码", "主体一致性", "待确认项",
    ]
    subtitle = (
        f"1行=1家正式达标店铺。目标SPU≥{job['min_spu']}、样本占比≥{job['min_share']:.0%}；"
        "「相关占比」与「匹配等级」为动态Excel公式并已预计算缓存。不同平台销量口径严禁混加。"
    )
    style_title(sheet, f"{job['category']}｜全平台店铺明细（v2.0）", subtitle, len(headers))
    sheet.append(headers)

    qualifications = evidence.get("qualifications") or {}
    all_shops = []
    for g in groups:
        for s in g["shops"]:
            all_shops.append((g, s))
    all_shops.sort(key=lambda pair: (pair[1]["platform"], pair[1]["shop_name"]))

    for g, s in all_shops:
        r = sheet.max_row + 1
        share_formula, grade_formula = expected_formulas(r, job, target_col="F", total_col="G", share_col="H")
        qual = qualifications.get(s["shop_name"], {})
        qual_ok = valid_qualification(qual)
        lic_company = qual.get("company_name", "") if qual_ok else s.get("license_company", "")
        lic_code = (qual.get("credit_code", "") if qual_ok else s.get("license_credit_code", "")) or ""
        if qual_ok:
            consistency = "平台营业执照已确认"
        elif g["rollup_basis"] == "credit_code_exact":
            consistency = "强证据已确认"
        elif g["rollup_basis"] == "brand_owner_uscc":
            consistency = "品牌方USCC归并"
        else:
            consistency = "未确认"

        pending_bits = []
        if not qual_ok:
            pending_bits.append("平台营业执照待核验")
        if g.get("suspected_brand_cluster"):
            pending_bits.append(f"疑似同品牌未归并:{g['suspected_brand_cluster']}")

        target_spu = s.get("target_spu", 0)
        total_spu = s.get("exact_shop_spu_seen", 0)
        sales_val = s.get("sales_display_value")
        row_values = [
            s["platform"],
            s.get("shop_type") or "",
            s.get("brand") or g.get("brand", ""),
            g["group_id"],
            s["shop_name"],
            target_spu,
            total_spu,
            share_formula,
            grade_formula,
            "" if sales_val is None else sales_val,
            s.get("sales_display_unit") or "",
            s.get("store_url") or s.get("shop_url", ""),
            lic_company,
            lic_code,
            consistency,
            "；".join(pending_bits),
        ]
        sheet.append(row_values)
        sheet.cell(r, 8).number_format = "0.0%"
        _set_text_cell(sheet, r, 14, lic_code)

    widths = [10, 20, 14, 24, 26, 11, 13, 11, 11, 14, 18, 40, 34, 24, 20, 32]
    style_table(sheet, 3, widths, 44)
    if all_shops:
        sheet.conditional_formatting.add(
            f"H4:H{sheet.max_row}",
            CellIsRule(operator="greaterThanOrEqual", formula=[str(job["high_match_share"])], fill=PatternFill("solid", fgColor=GREEN)),
        )
        sheet.conditional_formatting.add(
            f"H4:H{sheet.max_row}",
            CellIsRule(operator="between", formula=[str(job["min_share"]), str(job["high_match_share"] - 0.000001)], fill=PatternFill("solid", fgColor=YELLOW)),
        )


def _add_v2_contacts(workbook, job, groups):
    sheet = workbook.create_sheet("三级联系与证据链")
    headers = [
        "主体组ID", "企业名称", "统一社会信用代码", "归属角色", "电话号码",
        "验证状态", "置信度", "代记账预警", "归属地/注册地比对", "同号企业数",
        "联系人/建议称呼", "职务", "来源与证据链", "建议开场话术", "采集时间",
    ]
    subtitle = (
        "1行=1条电话记录，覆盖执照主体(L1)/品牌方(L2)/生产工厂(L3)及候选企业。"
        "保留来源URL、归属地比对、同号共享企业数与代记账预警，电话与USCC均为文本格式。"
    )
    style_title(sheet, f"{job['category']}｜三级联系与证据链（v2.0）", subtitle, len(headers))
    sheet.append(headers)

    seen = set()
    for g in groups:
        for c in g["best_contacts"]:
            sig = (g["group_id"], c.get("entity_id", ""), c.get("phone", ""))
            if sig in seen:
                continue
            seen.add(sig)
            r = sheet.max_row + 1
            sources = "、".join(c.get("sources") or [])
            src_url = c.get("source_url", "")
            evidence_text = "\n".join(x for x in (f"来源:{sources}" if sources else "", src_url) if x)
            agency_text = "是：" + "；".join(c.get("agency_reasons") or ["高风险代记账特征"]) if c.get("is_agency_suspect") else "否"
            shared = c.get("shared_entity_count")
            row_values = [
                g["group_id"],
                c.get("company_name", ""),
                c.get("credit_code", ""),
                c.get("role_display", c.get("role", "")),
                c.get("phone", ""),
                CONTACT_STATUS_LABEL.get(c.get("status", ""), c.get("status", "")),
                c.get("confidence_grade", ""),
                agency_text,
                c.get("geo_comparison", ""),
                "" if shared is None else shared,
                c.get("contact_person", "未披露/未确认"),
                c.get("contact_title", "未披露/未确认"),
                evidence_text,
                c.get("opening_script", ""),
                c.get("captured_at", ""),
            ]
            sheet.append(row_values)
            _set_text_cell(sheet, r, 3, c.get("credit_code", ""))
            _set_text_cell(sheet, r, 5, c.get("phone", ""))
            if c.get("is_agency_suspect"):
                sheet.cell(r, 8).fill = PatternFill("solid", fgColor=RED)
            elif c.get("confidence_grade") == "A":
                sheet.cell(r, 7).fill = PatternFill("solid", fgColor=GREEN)
            sheet.row_dimensions[r].height = _estimate_row_height(row_values, minimum=42, chars_per_line=28, line_height=15)

    widths = [24, 32, 24, 16, 18, 16, 10, 20, 30, 12, 18, 16, 40, 44, 22]
    style_table(sheet, 3, widths, 42)
    for r in range(4, sheet.max_row + 1):
        sheet.row_dimensions[r].height = max(42, sheet.row_dimensions[r].height or 42)


def _add_v2_entity_verification(workbook, job, groups):
    sheet = workbook.create_sheet("主体核验明细")
    headers = [
        "主体组ID", "关联店铺", "企业名称", "统一社会信用代码", "归属角色",
        "证据来源", "证据等级", "置信度", "法定代表人", "注册地址", "冲突状态", "核验结论",
    ]
    subtitle = (
        "记录所有候选及已核验企业主体。证据等级1=平台营业执照，2=USCC闭环，3=已核验品牌方/商标，4=候选线索。"
    )
    style_title(sheet, f"{job['category']}｜主体核验明细（v2.0）", subtitle, len(headers))
    sheet.append(headers)

    for g in groups:
        for ent in g.get("all_entities") or []:
            r = sheet.max_row + 1
            conflict = ent.get("conflict_note", "")
            level = ent.get("evidence_level", 5)
            conclusion = (
                "冲突：仅供参考，禁作正式主体" if conflict else
                "已核验平台持证主体" if level == 1 else
                "强证据闭环主体" if level == 2 else
                "已核验品牌方/工厂" if level == 3 else
                "候选线索（待核验）"
            )
            sources = "、".join(ent.get("sources") or ([ent.get("source")] if ent.get("source") else []))
            src_url = ent.get("link_source_url") or ent.get("source_url") or ""
            ev_text = "\n".join(x for x in (sources, src_url) if x)
            row_values = [
                g["group_id"],
                ent.get("linked_shop", ""),
                ent.get("company_name", ""),
                ent.get("credit_code", ""),
                ent.get("role_display", ent.get("role", "")),
                ev_text,
                f"L{level}",
                ent.get("confidence", ""),
                ent.get("legal_name", ""),
                ent.get("address", ""),
                "存在冲突" if conflict else "无冲突",
                f"{conclusion}" + (f"（{conflict}）" if conflict else ""),
            ]
            sheet.append(row_values)
            _set_text_cell(sheet, r, 4, ent.get("credit_code", ""))
            if conflict:
                sheet.cell(r, 11).fill = PatternFill("solid", fgColor=RED)
            elif level <= 2:
                sheet.cell(r, 11).fill = PatternFill("solid", fgColor=GREEN)
            sheet.row_dimensions[r].height = _estimate_row_height(row_values, minimum=42, chars_per_line=28, line_height=15)

    widths = [24, 24, 32, 24, 16, 40, 10, 22, 12, 38, 12, 36]
    style_table(sheet, 3, widths, 42)
    for r in range(4, sheet.max_row + 1):
        sheet.row_dimensions[r].height = max(42, sheet.row_dimensions[r].height or 42)


def _add_v2_pending_and_gates(workbook, job, groups, evidence):
    sheet = workbook.create_sheet("未确认与门禁待办")
    subtitle = (
        "上方为集中式「待人工处理门禁清单」（登录/验证码/限流/会员墙），处理后从断点续跑；"
        "下方为字段缺失与审计中断明细。"
    )
    style_title(sheet, f"{job['category']}｜未确认与门禁待办（v2.0）", subtitle, 8)

    sheet.append(["站点", "动作", "原因", "涉及对象", "指引", "", "", ""])
    sheet.merge_cells(start_row=3, start_column=5, end_row=3, end_column=8)
    gates = evidence.get("pending_gates") or []
    if gates:
        for gate in gates:
            r = sheet.max_row + 1
            guide = gate.get("message") or "请在任务浏览器完成人工验证后回复继续；已完成企业不会重查。"
            if gate.get("source_url"):
                guide = f"{guide}\n{gate['source_url']}"
            sheet.append([
                gate.get("site", ""),
                gate.get("action", ""),
                gate.get("reason", ""),
                gate.get("target_ref", ""),
                guide, "", "", "",
            ])
            sheet.merge_cells(start_row=r, start_column=5, end_row=r, end_column=8)
            sheet.cell(r, 2).fill = PatternFill("solid", fgColor=YELLOW)
            sheet.row_dimensions[r].height = _estimate_row_height([guide, gate.get("reason", "")], minimum=36, chars_per_line=44)
    else:
        r = sheet.max_row + 1
        sheet.append(["无", "-", "当前无待人工处理门禁", "-", "可继续执行自动采数与核验", "", "", ""])
        sheet.merge_cells(start_row=r, start_column=5, end_row=r, end_column=8)

    sheet.append([])
    detail_header = sheet.max_row + 1
    bottom_headers = ["类型", "平台", "主体组ID/店铺名", "当前主体", "缺失/失败项", "原因", "建议动作", "来源链接"]
    for col, val in enumerate(bottom_headers, 1):
        sheet.cell(detail_header, col, val)

    for g in groups:
        missing_items = []
        if g["rollup_basis"] == "unverified_shop":
            missing_items.append("18位USCC持证主体")
        if not g["best_contacts"]:
            missing_items.append("公开可拨电话")
        elif all(c.get("is_agency_suspect") for c in g["best_contacts"]):
            missing_items.append("非代记账直连电话")
        if missing_items:
            l1 = g["license_entities"][0]["company_name"] if g["license_entities"] else ""
            shop_url = g["shops"][0].get("store_url") or g["shops"][0].get("shop_url", "") if g["shops"] else ""
            sheet.append([
                "字段缺失",
                " / ".join(g["platforms"]),
                g["group_id"],
                l1,
                "、".join(missing_items),
                "未取得闭环证照或非代记账电话",
                "优先核查平台营业执照与多源公开年报",
                shop_url,
            ])

    for unres in evidence.get("phone_hunt_unresolved") or []:
        sheet.append([
            "掩码未解",
            "",
            unres.get("company", ""),
            unres.get("company", ""),
            "、".join(unres.get("masked") or []),
            "多源掩码片段不足以唯一还原",
            "保留原掩码，禁止猜测补全；补充其他公开来源",
            "、".join(unres.get("sources") or []),
        ])

    for fail in evidence.get("audit_failures") or []:
        sheet.append([
            "审计未完成",
            fail.get("platform", ""),
            fail.get("shop_name", ""),
            fail.get("company", ""),
            fail.get("missing_fields", ""),
            fail.get("reason", ""),
            fail.get("next_step", ""),
            fail.get("store_url", ""),
        ])

    widths = [14, 14, 24, 28, 30, 34, 38, 40]
    style_table(sheet, 3, widths, 38)
    border = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    for cell in sheet[detail_header]:
        cell.fill = PatternFill("solid", fgColor=BLUE)
        cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color=WHITE)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    sheet.auto_filter.ref = f"A{detail_header}:H{sheet.max_row}"
    sheet.freeze_panes = f"A{detail_header + 1}"


def _add_v2_rejected(workbook, job, rejected_shops):
    sheet = workbook.create_sheet("淘汰与样本审计")
    headers = [
        "平台", "类目", "店铺名", "目标SPU", "精确店铺SPU", "相关占比",
        "带电SPU", "配件SPU", "无关SPU", "淘汰原因", "店铺链接", "采集时间",
    ]
    subtitle = "仅表示本轮搜索/采集样本未达初筛门槛，不代表全店不达标；风控或超时失败不进入淘汰。"
    style_title(sheet, f"{job['category']}｜淘汰与样本审计（v2.0）", subtitle, len(headers))
    sheet.append(headers)
    for s in rejected_shops:
        r = sheet.max_row + 1
        sheet.append([
            s.get("platform", ""),
            s.get("category") or job.get("category", ""),
            s.get("shop_name", ""),
            s.get("target_spu", 0),
            s.get("exact_shop_spu_seen", 0),
            s.get("target_share", 0),
            s.get("electric_spu", 0),
            s.get("accessory_spu", 0),
            s.get("unrelated_spu", 0),
            s.get("reason", ""),
            s.get("store_url") or s.get("shop_url", ""),
            s.get("captured_at", ""),
        ])
        sheet.cell(r, 6).number_format = "0.0%"
    widths = [10, 14, 26, 11, 13, 12, 11, 11, 11, 28, 42, 24]
    style_table(sheet, 3, widths, 40)


def _add_v2_method(workbook, job, evidence):
    sheet = workbook.create_sheet("口径与规则复现")
    subtitle = "保留本轮类目规则、各平台销量口径声明与SQLite缓存状态，确保任何下游团队可独立复现。"
    style_title(sheet, f"{job['category']}｜口径与规则复现（v2.0）", subtitle, 6)
    sheet.append(["模块", "项", "当前值/声明", "风险提示与边界", "", ""])
    sheet.merge_cells(start_row=3, start_column=4, end_row=3, end_column=6)

    cache_stats = evidence.get("cache_stats") or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = [
        ("类目规则", "目标类目", job.get("category", ""), job.get("scope_note", "")),
        ("类目规则", "准入门槛", f"目标SPU≥{job['min_spu']} 且 占比≥{job['min_share']:.0%}（高匹配≥{job['high_match_share']:.0%}）", "跨平台采用同一商品结构门槛"),
        ("类目规则", "查询词", "、".join(job.get("queries") or []), "发现词可扩展"),
        ("类目规则", "目标词", "、".join(job.get("include_patterns") or []), "标题至少命中一个"),
        ("类目规则", "排除词", "、".join((job.get("exclude_patterns") or []) + (job.get("accessory_patterns") or [])), "排除配件和无关商品"),
        ("类目规则", "带电商品", "排除" if job.get("exclude_electric") else "保留", "按类目配置"),
        ("销量口径", "淘宝/天猫", "付款人数展示下限（如1万+人付款→10,000）", "严禁与抖音已售或拼多多累计已拼直接相加"),
        ("销量口径", "抖音", "商品展示已售（店铺/商品维度）", "严禁与淘宝/天猫付款人数下限混加"),
        ("销量口径", "拼多多", "累计已拼展示值", "历史累计口径，严禁与近30天或付款下限混加"),
        ("归并规则", "Rule 1 严格归并", "license_holder 18位有效USCC精确一致", "生成 credit_code_exact 主体组"),
        ("归并规则", "Rule 2 品牌方归并", "已核验 brand_owner 18位有效USCC一致", "生成 brand_owner_uscc 主体组并保留全部持证主体"),
        ("归并规则", "Rule 3 禁止猜测", "无匹配USCC的单店独立成组", "仅可标记非绑定 suspected_brand_cluster"),
        ("运行信息", "SQLite缓存", f"启用={cache_stats.get('db_present', False)}, shops={cache_stats.get('shop_count', 0)}, entities={cache_stats.get('entity_count', 0)}", cache_stats.get("db_path") or ""),
        ("运行信息", "生成时间戳(UTC)", now_iso, "v2.0 8表作战表自动构建并预缓存公式"),
    ]
    for mod, item, val, note in rows:
        r = sheet.max_row + 1
        sheet.append([mod, item, val, note, "", ""])
        sheet.merge_cells(start_row=r, start_column=4, end_row=r, end_column=6)

    style_table(sheet, 3, [14, 22, 46, 22, 22, 22], 38)


def _clean_url_text(url):
    u = str(url or "").strip()
    if not u or u.lower().startswith("javascript:"):
        return ""
    if u.startswith("//"):
        return "https:" + u
    return u


def _format_sources_cn(sources):
    out = []
    for s in sources or []:
        label = SOURCE_DISPLAY_CN.get(str(s or "").strip(), str(s or "").strip())
        if label and label not in out:
            out.append(label)
    return "、".join(out)


def _compact_phone_reliability(contact):
    if not contact:
        return "暂无", ""
    if contact.get("is_agency_suspect"):
        reasons = "；".join(contact.get("agency_reasons") or ["疑似代记账"])
        return f"⚠ 慎拨（{reasons}）", RED
    grade = str(contact.get("confidence_grade") or "C").upper()
    if grade == "A":
        return "高（多源交叉一致）", GREEN
    if grade == "B":
        return "中（工商详情单源）", LIGHT_BLUE
    return "低（公开摘要单源）", YELLOW


def _compact_shop_purity_text(shops):
    parts = []
    for s in shops:
        m = s.get("metrics") if isinstance(s.get("metrics"), dict) else {}
        scope = str(m.get("measurement_scope") or "")
        mg = str(s.get("match_grade") or m.get("match_grade") or "")
        t_spu = s.get("target_spu", 0)
        tot = s.get("exact_shop_spu_seen", 0)
        if "discovery_pool" in scope or "待补精确审计" in mg:
            parts.append("发现池高销入池（待补精确审计）")
        elif tot:
            pct = (t_spu / tot) if tot else 0.0
            label = mg or ("高匹配" if pct >= 0.5 else "达标")
            parts.append(f"{label}（{t_spu}/{tot}，{pct:.0%}）")
        else:
            parts.append(mg or "待审计")
    return "\n".join(parts)


def _compact_group_sales_max(group):
    vals = [s.get("sales_display_value") for s in group.get("shops") or [] if isinstance(s.get("sales_display_value"), (int, float))]
    return max(vals) if vals else 0


def _build_compact_opening_script(brand, shop_names, company_name, is_verified_license):
    shop_label = shop_names[0] if shop_names else (brand or "贵店")
    if company_name and is_verified_license:
        return f"您好，请问是{company_name}负责“{shop_label}”的老师吗？我们是京东招商团队，看到贵店在相关类目销量很靠前，想对接京东入驻扶持政策，方便加个微信发您吗？"
    if company_name:
        return f"您好，请问是{company_name}吗？我们想联系“{shop_label}”的运营负责人对接京东招商入驻合作，请问方便转接或加微信沟通吗？"
    return f"您好，我们是京东招商团队，想对接“{shop_label}”的品牌/运营负责人聊京东入驻合作，方便联系吗？"


def _add_v2_compact_call_sheet(workbook, job, formal_shops, groups):
    sheet = workbook.active
    sheet.title = "招商拨打清单"
    headers = [
        "优先级", "店铺名称", "品牌", "销量参考", "主营度",
        "对应企业名称", "主体核验状态", "统一社会信用代码",
        "首选电话", "备选电话", "电话靠谱度", "电话来源",
        "开场核实话术", "店铺链接",
    ]
    groups_with_ab = sum(
        1 for g in groups
        if any(not c.get("is_agency_suspect") and c.get("confidence_grade") in {"A", "B"} for c in g["best_contacts"])
    )
    pct = (groups_with_ab / len(groups)) if groups else 0.0
    subtitle = (
        f"共 {len(formal_shops)} 家店铺（{len(groups)} 个主体）｜高/中可信非代记账电话 {groups_with_ab}/{len(groups)}（{pct:.0%}）｜"
        "直接按「首选电话」拨打；标注「公开候选（待核执照）」的商家请按开场话术首句核实店铺归属。"
    )
    style_title(sheet, f"{job['category']}｜招商拨打清单", subtitle, len(headers))
    sheet.append(headers)

    tier_order = {"P0-头部全网": 0, "P1-高优": 1, "P2-常规": 2, "P3-待核验": 3}
    ordered_groups = sorted(
        groups,
        key=lambda g: (
            tier_order.get(g["priority_tier"], 9),
            0 if any(not c.get("is_agency_suspect") and c.get("confidence_grade") in {"A", "B"} for c in g["best_contacts"]) else 1,
            -_compact_group_sales_max(g),
            g["group_id"],
        ),
    )

    for g in ordered_groups:
        r = sheet.max_row + 1
        shop_names = [s.get("shop_name", "") for s in g["shops"] if s.get("shop_name")]
        shop_display = "\n".join(f"[{s['platform']}] {s['shop_name']}" for s in g["shops"])
        urls = [_clean_url_text(s.get("store_url") or s.get("shop_url")) for s in g["shops"]]
        url_display = "\n".join(u for u in urls if u)

        # Resolve company display honestly: L1 verified > L2 brand_owner > L4 candidate
        if g["license_entities"]:
            if len(g["license_entities"]) == 1:
                ent = g["license_entities"][0]
                company_name = ent.get("company_name", "")
                uscc = ent.get("credit_code", "")
            else:
                company_name = "\n".join(
                    f"{e.get('company_name', '')}（{'、'.join(e.get('shop_names') or [])}）"
                    for e in g["license_entities"]
                )
                uscc = "\n".join(e.get("credit_code", "") for e in g["license_entities"] if e.get("credit_code"))
            verify_status = "已核验营业执照"
            is_verified = True
        elif g.get("brand_owner_entity") and g["brand_owner_entity"].get("company_name"):
            ent = g["brand_owner_entity"]
            company_name = ent.get("company_name", "")
            uscc = ent.get("credit_code", "")
            verify_status = "品牌方已核验（执照待补）"
            is_verified = True
        elif g.get("all_entities"):
            ent = g["all_entities"][0]
            company_name = ent.get("company_name", "")
            uscc = ent.get("credit_code", "")
            verify_status = "公开候选（待核执照）"
            is_verified = False
        else:
            company_name = ""
            uscc = ""
            is_c_store = any("个人C店" in str(s.get("shop_type") or "") for s in g["shops"])
            verify_status = "淘宝个人C店（无企业亮照）" if is_c_store else "待核验"
            is_verified = False

        # Prefer non-agency contacts; keep up to 3 non-agency backups
        non_agency = [c for c in g["best_contacts"] if not c.get("is_agency_suspect")]
        ordered_contacts = non_agency + [c for c in g["best_contacts"] if c.get("is_agency_suspect")]
        primary = ordered_contacts[0] if ordered_contacts else None
        backups = [c["phone"] for c in non_agency[1:4] if c.get("phone")]
        primary_phone = primary["phone"] if primary else ""
        backup_phones = "；".join(backups)
        rel_text, rel_fill = _compact_phone_reliability(primary)
        src_text = _format_sources_cn(primary.get("sources")) if primary else ""
        script_text = _build_compact_opening_script(g["brand"], shop_names, company_name.splitlines()[0] if company_name else "", is_verified)

        tier_label = COMPACT_TIER_LABEL.get(g["priority_tier"], g["priority_tier"])
        row_values = [
            tier_label,
            shop_display,
            g["brand"],
            g["sales_by_platform_summary"],
            _compact_shop_purity_text(g["shops"]),
            company_name,
            verify_status,
            uscc,
            primary_phone,
            backup_phones,
            rel_text,
            src_text,
            script_text,
            url_display,
        ]
        sheet.append(row_values)

        _set_text_cell(sheet, r, 8, uscc)
        _set_text_cell(sheet, r, 9, primary_phone)
        _set_text_cell(sheet, r, 10, backup_phones)

        tier_color = TIER_FILL.get(g["priority_tier"])
        if tier_color:
            sheet.cell(r, 1).fill = PatternFill("solid", fgColor=tier_color)
        if rel_fill:
            sheet.cell(r, 11).fill = PatternFill("solid", fgColor=rel_fill)
        if not is_verified and company_name:
            sheet.cell(r, 7).fill = PatternFill("solid", fgColor=YELLOW)
        elif is_verified:
            sheet.cell(r, 7).fill = PatternFill("solid", fgColor=GREEN)
        sheet.row_dimensions[r].height = _estimate_row_height(row_values, minimum=52, chars_per_line=26, line_height=15)

    widths = [12, 26, 14, 24, 24, 28, 18, 22, 16, 28, 18, 24, 42, 34]
    style_table(sheet, 3, widths, 52)
    for r in range(4, sheet.max_row + 1):
        sheet.row_dimensions[r].height = max(52, sheet.row_dimensions[r].height or 52)


def _add_v2_compact_audit_sheet(workbook, job, formal_shops, rejected_shops, groups, evidence):
    sheet = workbook.create_sheet("核对与淘汰明细")
    subtitle = "用于查证电话原始出处、查看代记账拦截预警、复核风控待办与已过滤的淘汰店铺。"
    style_title(sheet, f"{job['category']}｜核对与淘汰明细", subtitle, 8)

    border = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    header_fill = PatternFill("solid", fgColor=BLUE)
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color=WHITE)

    def _style_section_header(row_idx):
        for col_idx in range(1, 9):
            c = sheet.cell(row_idx, col_idx)
            c.fill = header_fill
            c.font = header_font
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = border
        sheet.row_dimensions[row_idx].height = 28

    # Section 1: Summary & Risk Gates
    sheet.append(["一、汇总指标与风控待办", "数值/对象", "详细说明", "", "", "", "", ""])
    sheet.merge_cells(start_row=3, start_column=3, end_row=3, end_column=8)

    groups_with_ab = sum(
        1 for g in groups
        if any(not c.get("is_agency_suspect") and c.get("confidence_grade") in {"A", "B"} for c in g["best_contacts"])
    )
    agency_count = sum(1 for g in groups for c in g["best_contacts"] if c.get("is_agency_suspect"))
    pending_gates = evidence.get("pending_gates") or []
    summary_rows = [
        ("正式入池店铺 / 独立主体", f"{len(formal_shops)} 家 / {len(groups)} 组", f"目标门槛：SPU≥{job['min_spu']}、占比≥{job['min_share']:.0%}；跨平台按18位有效USCC归并，绝不混加不同平台销量"),
        ("高/中可信电话覆盖率", f"{groups_with_ab}/{len(groups)} ({(groups_with_ab/len(groups) if groups else 0):.0%})", "高=多源公开交叉一致；中=风鸟等工商详情单源；疑似代记账号已拦截排后"),
        ("已拦截代记账/异常号", f"{agency_count} 条", "跨省异常或多企共用号均已标记预警，不排入首选电话"),
        ("本轮过滤淘汰店铺", f"{len(rejected_shops)} 家", "精确样本未达类目主营门槛，详见下方「三、已过滤淘汰店铺」"),
    ]
    for k, v, note in summary_rows:
        r = sheet.max_row + 1
        sheet.append([k, v, note, "", "", "", "", ""])
        sheet.merge_cells(start_row=r, start_column=3, end_row=r, end_column=8)
    for gate in pending_gates:
        r = sheet.max_row + 1
        sheet.append([
            f"风控/待办（{gate.get('site', '')}）",
            str(gate.get("target_ref") or gate.get("reason") or ""),
            str(gate.get("message") or gate.get("reason") or "").splitlines()[0][:180],
            "", "", "", "", "",
        ])
        sheet.merge_cells(start_row=r, start_column=3, end_row=r, end_column=8)

    # Section 2: Full Phone Provenance
    sheet.append([])
    phone_hdr = sheet.max_row + 1
    sheet.append(["二、全部电话溯源明细｜店铺名称", "对应企业名称", "电话号码", "靠谱度", "是否疑似代记账", "归属地与注册地比对", "来源渠道", "原始来源链接"])
    for g in groups:
        shop_label = " / ".join(s.get("shop_name", "") for s in g["shops"])
        for c in g["best_contacts"]:
            r = sheet.max_row + 1
            rel_text, rel_fill = _compact_phone_reliability(c)
            agency_text = "是：" + "；".join(c.get("agency_reasons") or ["代记账特征"]) if c.get("is_agency_suspect") else "否"
            sheet.append([
                shop_label,
                c.get("company_name", ""),
                c.get("phone", ""),
                rel_text,
                agency_text,
                c.get("geo_comparison", ""),
                _format_sources_cn(c.get("sources")),
                _clean_url_text(c.get("source_url", "")),
            ])
            _set_text_cell(sheet, r, 3, c.get("phone", ""))
            if rel_fill:
                sheet.cell(r, 4).fill = PatternFill("solid", fgColor=rel_fill)
            if c.get("is_agency_suspect"):
                sheet.cell(r, 5).fill = PatternFill("solid", fgColor=RED)

    # Section 3: Rejected Shops
    sheet.append([])
    rej_hdr = sheet.max_row + 1
    sheet.append(["三、已过滤淘汰店铺｜平台", "店铺名称", "命中/抽样SPU", "命中占比", "淘汰原因", "店铺链接", "", ""])
    sheet.merge_cells(start_row=rej_hdr, start_column=6, end_row=rej_hdr, end_column=8)
    for s in rejected_shops:
        r = sheet.max_row + 1
        t_spu = s.get("target_spu", 0)
        tot = s.get("exact_shop_spu_seen", 0)
        sheet.append([
            s.get("platform", ""),
            s.get("shop_name", ""),
            f"{t_spu}/{tot}",
            s.get("target_share", 0),
            s.get("reason", ""),
            _clean_url_text(s.get("store_url") or s.get("shop_url", "")),
            "", "",
        ])
        sheet.cell(r, 4).number_format = "0.0%"
        sheet.merge_cells(start_row=r, start_column=6, end_row=r, end_column=8)

    style_table(sheet, 3, [26, 28, 18, 18, 22, 28, 24, 34], 34)
    _style_section_header(3)
    _style_section_header(phone_hdr)
    _style_section_header(rej_hdr)
    sheet.auto_filter.ref = f"A{phone_hdr}:H{rej_hdr - 2}" if rej_hdr - 2 > phone_hdr else "A3:H3"
    sheet.freeze_panes = "A4"


def build_v2_workbook(job_dir, output=None, db_path=None, layout="compact"):
    """Build the v2.0 Omni-Channel Recruitment Warbook.

    layout:
      - 'compact' (default): 2 business-ready sheets ('招商拨打清单', '核对与淘汰明细').
      - 'full': 8 deep-audit sheets (V2_SHEET_NAMES).
    """
    job_dir = Path(job_dir).resolve()
    evidence = load_job_evidence(job_dir, db_path=db_path)
    job = evidence["job"]
    formal_shops = evidence["shops"]
    rejected_shops = evidence["rejected_shops"]
    groups = rollup_merchants(
        formal_shops,
        evidence["entities_by_id"],
        evidence["links_by_shop"],
        evidence["contacts_by_entity"],
        pending_gates=evidence["pending_gates"],
    )

    workbook = Workbook()
    workbook.properties.creator = "taobao-tmall-top-merchants-v2"
    if layout == "full":
        _add_v2_overview(workbook, job, formal_shops, rejected_shops, groups, evidence)
        _add_v2_warbook(workbook, job, groups)
        _add_v2_shop_details(workbook, job, groups, evidence)
        _add_v2_contacts(workbook, job, groups)
        _add_v2_entity_verification(workbook, job, groups)
        _add_v2_pending_and_gates(workbook, job, groups, evidence)
        _add_v2_rejected(workbook, job, rejected_shops)
        _add_v2_method(workbook, job, evidence)
    else:
        _add_v2_compact_call_sheet(workbook, job, formal_shops, groups)
        _add_v2_compact_audit_sheet(workbook, job, formal_shops, rejected_shops, groups, evidence)

    for sheet in workbook.worksheets:
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
        sheet.page_setup.fitToWidth = 1 if layout != "full" else (2 if sheet.max_column >= 14 else 1)
        sheet.page_setup.fitToHeight = 0
        sheet.print_title_rows = "1:3"

    output_path = Path(output) if output else job_dir / "outputs" / f"{job['category']}_全网TOP商家招商作战表.xlsx"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    if layout == "full":
        cache_generated_formulas(output_path, job, sheet_name="全平台店铺明细")
    return output_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-dir", required=True)
    parser.add_argument("--output")
    parser.add_argument("--v2", action="store_true", help="Build v2.0 Omni-Channel workbook (default 2-sheet compact)")
    parser.add_argument("--full-workbook", action="store_true", help="Use 8-sheet full audit layout with --v2")
    parser.add_argument("--db", help="Optional path to merchants.db SQLite cache")
    parser.add_argument("--legacy-workbook", action="store_true", help="Build legacy 6-sheet workbook (default)")
    args = parser.parse_args()
    if args.v2 and not args.legacy_workbook:
        layout = "full" if args.full_workbook else "compact"
        out = build_v2_workbook(args.job_dir, args.output, db_path=args.db, layout=layout)
    else:
        out = build(args.job_dir, args.output)
    print(out.resolve())


if __name__ == "__main__":
    main()
