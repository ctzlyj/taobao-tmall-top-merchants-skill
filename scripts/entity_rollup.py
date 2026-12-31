"""Cross-platform evidence loader and merchant entity rollup engine (v2.0).

Unifies evidence across SQLite `MerchantCacheDB`, Riskbird `browser_cache.json`,
`phone_hunt_reconciled.json`, and legacy JSON outputs (`assortment_audit.json`,
`storefronts.json`, `platform_qualifications.json`, `company_enrichment.json`,
`company_trademarks.json`, `audit_errors.json`).

Hard rules:
- Merge Rule 1 (Strict): exact valid GB 32100-2015 18-digit USCC on `license_holder`.
- Merge Rule 2 (Brand Owner): exact valid 18-digit USCC on verified `brand_owner`.
- Merge Rule 3 (No Guessing): unverified shops stay individual with optional non-binding
  `suspected_brand_cluster` tag; never merge on brand name similarity alone.
- Never sum incompatible platform sales metrics together (Taobao/Tmall payment lower
  bound vs Douyin sold vs PDD cumulative).
"""

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

from cache_db import BLOCKED_STATUSES, MerchantCacheDB
from cn_identity import (
    classify_city_from_address,
    compare_phone_to_region,
    lookup_phone_geo,
    validate_uscc,
)
from common import load_job, parse_sales_lower_bound
from subject_identity import normalized_code, normalized_name, valid_qualification


LICENSE_ROLES = {
    "license_holder",
    "platform_license",
    "持证经营主体",
    "平台营业执照持证经营主体",
}
BRAND_OWNER_ROLES = {
    "brand_owner",
    "品牌方",
    "商标权利人",
    "品牌持有人",
    "商标权利主体",
}
FACTORY_ROLES = {
    "factory",
    "manufacturer",
    "生产工厂",
    "生产企业",
    "制造商",
}

ROLE_PRIORITY = {
    "license_holder": 0,
    "brand_owner": 1,
    "factory": 2,
    "candidate": 3,
    "other": 4,
}
GRADE_PRIORITY = {"A": 0, "B": 1, "C": 2, "D": 3}

PLATFORM_SALES_LABEL = {
    "天猫": "天猫付款下限",
    "淘宝": "淘宝付款下限",
    "抖音": "抖音已售",
    "拼多多": "拼多多累计已拼",
}

GEO_RELATION_LABEL = {
    "city_match": "同城匹配",
    "province_match": "同省匹配",
    "province_mismatch": "跨省异常",
    "unknown": "待确认",
}


def _load_optional(path, default):
    path = Path(path)
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _canonical_role(raw_role):
    text = str(raw_role or "").strip()
    low = text.lower()
    if text in LICENSE_ROLES or low in LICENSE_ROLES or "持证" in text or "营业执照" in text:
        return "license_holder"
    if text in BRAND_OWNER_ROLES or low in BRAND_OWNER_ROLES or "品牌方" in text or "商标" in text:
        return "brand_owner"
    if text in FACTORY_ROLES or low in FACTORY_ROLES or "工厂" in text or "生产" in text or "制造" in text:
        return "factory"
    if "候选" in text or low == "candidate":
        return "candidate"
    return "other"


def _role_display(role):
    return {
        "license_holder": "执照主体(L1)",
        "brand_owner": "品牌方(L2)",
        "factory": "生产工厂(L3)",
        "candidate": "候选主体",
        "other": "关联企业",
    }.get(_canonical_role(role), str(role or "关联企业"))


def _valid_uscc_or_empty(code):
    cleaned = normalized_code(code)
    return cleaned if validate_uscc(cleaned) else ""


def _entity_key_for(credit_code="", company_name="", fallback=""):
    valid_code = _valid_uscc_or_empty(credit_code)
    if valid_code:
        return f"USCC:{valid_code}"
    norm = normalized_name(company_name)
    if norm:
        return f"NAME:{hashlib.sha1(norm.encode('utf-8')).hexdigest()[:12].upper()}"
    return f"ENT:{hashlib.sha1(str(fallback).encode('utf-8')).hexdigest()[:12].upper()}"


def _normalize_brand_tag(brand):
    return re.sub(r"[\s（）()·•,，。_\-—–/]+", "", str(brand or "")).lower()


def _extract_brand_from_shop(shop):
    for field in ("brand", "brand_name"):
        value = str(shop.get(field) or "").strip()
        if value:
            return value
    metrics = shop.get("metrics") if isinstance(shop.get("metrics"), dict) else {}
    value = str(metrics.get("brand") or "").strip()
    if value:
        return value
    return ""


def _extract_phone_emails_from_contact(contact):
    info = contact.get("联系方式信息", {}) if isinstance(contact, dict) else {}
    phones = [str(item.get("电话号码", "")).strip() for item in info.get("电话", []) if item.get("电话号码")]
    emails = [str(item.get("邮箱", "")).strip() for item in info.get("邮箱", []) if item.get("邮箱")]
    return list(dict.fromkeys(phones)), list(dict.fromkeys(emails))


def _extract_sales_display(shop):
    """Return (numeric_value_or_none, unit_label) strictly scoped to this shop's platform."""
    platform = str(shop.get("platform") or "").strip() or "其他"
    default_unit = PLATFORM_SALES_LABEL.get(platform, f"{platform}展示销量")
    metrics = shop.get("metrics") if isinstance(shop.get("metrics"), dict) else {}

    explicit_val = shop.get("sales_display_value")
    if explicit_val is None:
        explicit_val = metrics.get("sales_display_value")
    explicit_unit = str(shop.get("sales_display_unit") or metrics.get("sales_display_unit") or "").strip()
    if explicit_val is not None and isinstance(explicit_val, (int, float)):
        return int(explicit_val) if float(explicit_val).is_integer() else float(explicit_val), (explicit_unit or default_unit)

    if platform == "抖音":
        for key in ("sold_count", "sales_lower_bound", "sales_value"):
            if isinstance(metrics.get(key), (int, float)):
                return int(metrics[key]), (explicit_unit or "抖音已售")
        if metrics.get("sales_text"):
            parsed = parse_sales_lower_bound(metrics.get("sales_text"))
            if parsed is not None:
                return parsed, (explicit_unit or "抖音已售")
    elif platform == "拼多多":
        for key in ("cumulative_sales", "sold_count", "sales_value"):
            if isinstance(metrics.get(key), (int, float)):
                return int(metrics[key]), (explicit_unit or "拼多多累计已拼")
        if metrics.get("sales_text"):
            parsed = parse_sales_lower_bound(metrics.get("sales_text"))
            if parsed is not None:
                return parsed, (explicit_unit or "拼多多累计已拼")

    if isinstance(shop.get("payment_lower_bound"), (int, float)):
        return int(shop["payment_lower_bound"]), (explicit_unit or default_unit)
    if isinstance(metrics.get("payment_lower_bound"), (int, float)):
        return int(metrics["payment_lower_bound"]), (explicit_unit or default_unit)
    if isinstance(metrics.get("sales_value"), (int, float)):
        return int(metrics["sales_value"]), (explicit_unit or default_unit)

    target_items = shop.get("target_items") or []
    if target_items:
        values = [parse_sales_lower_bound(item.get("sales")) for item in target_items if isinstance(item, dict)]
        values = [v for v in values if v is not None]
        if values:
            return sum(values), (explicit_unit or default_unit)

    if metrics.get("sales_text"):
        parsed = parse_sales_lower_bound(metrics.get("sales_text"))
        if parsed is not None:
            return parsed, (explicit_unit or default_unit)

    return None, (explicit_unit or default_unit)


def _format_sales_number(value):
    if value is None:
        return ""
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.1f}"
    return f"{int(value):,}"


def _build_default_opening_script(brand, company_name, role, contact_person):
    salutation = f"{contact_person}" if contact_person and contact_person not in {"未披露/未确认", "待确认"} else "负责人"
    target = brand or company_name or "贵司"
    role_hint = "持证经营主体" if _canonical_role(role) == "license_holder" else (
        "品牌方" if _canonical_role(role) == "brand_owner" else "合作企业"
    )
    return (
        f"您好，请问是{company_name or target}（{role_hint}）的{salutation}吗？"
        f"我们是京东招商团队，看到{target}在相关类目表现很好，想对接京东入驻合作，方便加个微信发您类目政策吗？"
    )


def _has_confirmed_enrichment_evidence(candidate):
    if candidate.get("selected") not in {True, "是", "yes"}:
        return False
    if candidate.get("evidence_type") != "credit_code_match":
        return False
    registration = candidate.get("registration", {}) if isinstance(candidate.get("registration"), dict) else {}
    company = registration.get("企业名称") or candidate.get("company", "")
    credit_code = normalized_code(registration.get("统一社会信用代码") or candidate.get("credit_code", ""))
    matched_code = normalized_code(candidate.get("matched_credit_code", ""))
    evidence = candidate.get("evidence") or candidate.get("source_url", "")
    return bool(company and credit_code and matched_code == credit_code and evidence)


def _enrich_geo_comparison(phone, entity):
    address = entity.get("address", "")
    credit_code = entity.get("credit_code", "")
    comp = compare_phone_to_region(phone, address=address, credit_code=credit_code)
    geo = comp.get("phone_geo", {})
    ent_loc = comp.get("entity_region", {})
    relation = comp.get("relation", "unknown")
    label = GEO_RELATION_LABEL.get(relation, "待确认")
    phone_place = "".join(x for x in (geo.get("province", ""), geo.get("city", "")) if x and x != geo.get("province", ""))
    if geo.get("province") and not phone_place:
        phone_place = geo["province"]
    elif geo.get("province") and geo.get("city"):
        phone_place = f"{geo['province']}{geo['city']}" if geo["city"] != geo["province"] else geo["province"]
    ent_place = (
        f"{ent_loc['province']}{ent_loc['city']}"
        if ent_loc.get("province") and ent_loc.get("city") and ent_loc["city"] != ent_loc["province"]
        else ent_loc.get("province") or ent_loc.get("city") or ""
    )
    if phone_place or ent_place:
        return f"{label}（号:{phone_place or '未知'} / 企:{ent_place or '未知'}）", relation
    return label, relation


def _register_entity(entities_by_id, credit_code_index, name_index, entity_data):
    """Insert or merge an entity record cleanly, preserving highest-signal non-empty fields."""
    raw_id = str(entity_data.get("entity_id") or "").strip()
    company_name = str(entity_data.get("company_name") or "").strip()
    credit_code = normalized_code(entity_data.get("credit_code") or "")
    if not company_name and not credit_code:
        return None

    target_id = raw_id
    valid_code = _valid_uscc_or_empty(credit_code)
    if valid_code and valid_code in credit_code_index:
        target_id = credit_code_index[valid_code]
    elif not target_id:
        norm = normalized_name(company_name)
        if valid_code:
            target_id = f"USCC:{valid_code}"
        elif norm and norm in name_index:
            target_id = name_index[norm]
        else:
            target_id = _entity_key_for(credit_code, company_name, raw_id)

    existing = entities_by_id.get(target_id)
    if existing is None:
        loc = classify_city_from_address(entity_data.get("address", ""), credit_code)
        rec = {
            "entity_id": target_id,
            "credit_code": credit_code,
            "company_name": company_name,
            "former_names": list(entity_data.get("former_names") or []),
            "legal_name": str(entity_data.get("legal_name") or "").strip(),
            "address": str(entity_data.get("address") or "").strip(),
            "province": str(entity_data.get("province") or loc.get("province") or "").strip(),
            "city": str(entity_data.get("city") or loc.get("city") or "").strip(),
            "status": str(entity_data.get("status") or "ok").strip(),
            "trademarks": list(entity_data.get("trademarks") or []),
            "source": str(entity_data.get("source") or "").strip(),
            "source_url": str(entity_data.get("source_url") or "").strip(),
            "captured_at": str(entity_data.get("captured_at") or "").strip(),
            "sources": list(dict.fromkeys(x for x in (entity_data.get("sources") or ([entity_data.get("source")] if entity_data.get("source") else [])) if x)),
        }
        entities_by_id[target_id] = rec
    else:
        for field in ("company_name", "legal_name", "address", "province", "city", "source", "source_url", "captured_at"):
            val = str(entity_data.get(field) or "").strip()
            if val and not existing.get(field):
                existing[field] = val
        if valid_code and not _valid_uscc_or_empty(existing.get("credit_code", "")):
            existing["credit_code"] = valid_code
        elif credit_code and not existing.get("credit_code"):
            existing["credit_code"] = credit_code
        for list_field in ("former_names", "trademarks"):
            merged = list(existing.get(list_field) or [])
            for item in entity_data.get(list_field) or []:
                if item and item not in merged:
                    merged.append(item)
            existing[list_field] = merged
        new_sources = list(entity_data.get("sources") or [])
        if entity_data.get("source"):
            new_sources.append(entity_data["source"])
        existing["sources"] = list(dict.fromkeys(list(existing.get("sources") or []) + [s for s in new_sources if s]))

    rec = entities_by_id[target_id]
    if valid_code:
        credit_code_index[valid_code] = target_id
    norm = normalized_name(rec.get("company_name", ""))
    if norm and norm not in name_index:
        name_index[norm] = target_id
    return target_id


def _append_link(links_by_shop, shop_key, link):
    bucket = links_by_shop.setdefault(shop_key, [])
    sig = (link["entity_id"], _canonical_role(link.get("role")), link.get("evidence_type", ""))
    for existing in bucket:
        esig = (existing["entity_id"], _canonical_role(existing.get("role")), existing.get("evidence_type", ""))
        if esig == sig:
            if int(link.get("evidence_level", 9)) < int(existing.get("evidence_level", 9)):
                existing.update(link)
            elif not existing.get("source_url") and link.get("source_url"):
                existing["source_url"] = link["source_url"]
            if link.get("conflict_note") and not existing.get("conflict_note"):
                existing["conflict_note"] = link["conflict_note"]
            return
    bucket.append(link)


def _append_contact(contacts_by_entity, entity_id, contact):
    phone = str(contact.get("phone") or "").strip()
    if not phone:
        return
    bucket = contacts_by_entity.setdefault(entity_id, [])
    norm_phone = re.sub(r"[\s\-—–()（）]+", "", phone)
    for existing in bucket:
        enorm = re.sub(r"[\s\-—–()（）]+", "", str(existing.get("phone") or ""))
        if enorm == norm_phone:
            # Prefer better grade, non-agency, cross_validated, richer evidence
            old_rank = (
                GRADE_PRIORITY.get(str(existing.get("confidence_grade") or "C").upper(), 9),
                1 if existing.get("is_agency_suspect") else 0,
                0 if existing.get("status") == "cross_validated" else 1,
            )
            new_rank = (
                GRADE_PRIORITY.get(str(contact.get("confidence_grade") or "C").upper(), 9),
                1 if contact.get("is_agency_suspect") else 0,
                0 if contact.get("status") == "cross_validated" else 1,
            )
            if new_rank < old_rank:
                merged_sources = list(dict.fromkeys(
                    list(existing.get("sources") or []) + list(contact.get("sources") or [])
                ))
                existing.update(contact)
                if merged_sources:
                    existing["sources"] = merged_sources
            else:
                merged_sources = list(dict.fromkeys(
                    list(existing.get("sources") or []) + list(contact.get("sources") or [])
                ))
                if merged_sources:
                    existing["sources"] = merged_sources
                if not existing.get("source_url") and contact.get("source_url"):
                    existing["source_url"] = contact["source_url"]
                if not existing.get("captured_at") and contact.get("captured_at"):
                    existing["captured_at"] = contact["captured_at"]
            return
    bucket.append(dict(contact))


def _prepare_audit_failures(job_dir, job):
    errors = _load_optional(job_dir / "audit_errors.json", {})
    labels = {
        "risk_control": "淘宝风控挑战（需人工验证）",
        "browser_transient_error": "Browser Bridge/MTop瞬时超时",
        "browser_error": "浏览器错误",
        "skipped_by_operator": "持续异常后显式跳过",
        "search_no_exact_shop_items": "搜索反查未命中精确店铺商品（审计未完成）",
    }
    actions = {
        "risk_control": "用户完成滑块/验证码后从断点续跑",
        "browser_transient_error": "恢复Bridge后换新会话低频补跑；出现风控立即停止",
        "browser_error": "先运行webcli doctor诊断，再按错误类型补跑",
        "skipped_by_operator": "恢复后移除--skip-shop并定向补跑",
        "search_no_exact_shop_items": "仅在用户再次验证后低频定向补查；当前不判为淘汰",
    }
    failures = []
    for shop_name, record in errors.items():
        if not isinstance(record, dict):
            continue
        target = record.get("target", {}) if isinstance(record.get("target"), dict) else {}
        status = record.get("status", "browser_error")
        first_line = str(record.get("reason", "")).splitlines()[0] if record.get("reason") else ""
        reason = labels.get(status, status)
        if first_line and first_line not in reason:
            reason = f"{reason}；{first_line}"
        failures.append({
            "category": target.get("category") or job.get("category", ""),
            "platform": target.get("platform", ""),
            "shop_name": shop_name,
            "company": "",
            "missing_fields": "店铺商品结构审计",
            "reason": reason,
            "next_step": actions.get(status, "核对错误账本后定向补跑"),
            "store_url": target.get("shop_url", ""),
        })
    return failures


def _load_sqlite_evidence(db_path, shops_by_key, rejected_by_key, entities_by_id,
                          credit_code_index, name_index, links_by_shop,
                          contacts_by_entity, pending_gates, cache_stats):
    db_file = Path(db_path)
    if not db_file.is_file():
        return
    cache_stats["db_present"] = True
    cache_stats["db_path"] = str(db_file)
    db = MerchantCacheDB(db_file)
    try:
        # Shops (skip raw un-audited discovery candidates; normalize platform & prefer status='ok')
        plat_display = {"tmall": "天猫", "taobao": "淘宝", "douyin": "抖音", "pinduoduo": "拼多多", "pdd": "拼多多"}
        shop_rows = db.conn.execute(
            "SELECT * FROM shops ORDER BY CASE WHEN status='ok' THEN 0 ELSE 1 END, captured_at DESC"
        ).fetchall()
        for row in shop_rows:
            st = str(row["status"] or "").lower()
            if st in BLOCKED_STATUSES or st == "discovered":
                continue
            metrics = json.loads(row["metrics_json"] or "{}")
            # Unwrap nested `purity` dict if written by provider's audit_shop()
            if isinstance(metrics.get("purity"), dict) and "target_spu" not in metrics:
                metrics = {**metrics, **metrics["purity"]}
            raw_plat = str(row["platform"] or "其他")
            platform = plat_display.get(raw_plat.lower(), raw_plat)
            shop_key = str(row["shop_key"] or row["shop_name"])
            shop_name = str(row["shop_name"] or shop_key)
            target_spu = metrics.get("target_spu", 0)
            total_spu = metrics.get("exact_shop_spu_seen", metrics.get("total_spu", 0))
            share = metrics.get("target_share", (target_spu / total_spu if total_spu else 0))
            passes = metrics.get("passes_minimum", True)
            rec = {
                "platform": platform,
                "shop_key": shop_key,
                "shop_name": shop_name,
                "shop_url": str(row["shop_url"] or ""),
                "brand": str(row["brand"] or metrics.get("brand") or ""),
                "shop_type": str(row["shop_type"] or ""),
                "target_spu": target_spu,
                "exact_shop_spu_seen": total_spu,
                "target_share": share,
                "match_grade": str(metrics.get("match_grade") or ""),
                "electric_spu": metrics.get("electric_spu", 0),
                "accessory_spu": metrics.get("accessory_spu", 0),
                "unrelated_spu": metrics.get("unrelated_spu", 0),
                "passes_minimum": bool(passes),
                "metrics": metrics,
                "captured_at": str(row["captured_at"] or ""),
                "source": "sqlite_cache",
            }
            key = (platform, shop_name)
            if passes:
                shops_by_key.setdefault(key, rec)
            else:
                rejected_by_key.setdefault(key, rec)
            cache_stats["shop_count"] += 1

        # Entities
        ent_rows = db.conn.execute("SELECT * FROM entities").fetchall()
        id_remap = {}
        for row in ent_rows:
            if str(row["status"]).lower() in BLOCKED_STATUSES:
                continue
            eid = _register_entity(entities_by_id, credit_code_index, name_index, {
                "entity_id": row["entity_id"],
                "credit_code": row["credit_code"],
                "company_name": row["company_name"],
                "former_names": json.loads(row["former_names_json"] or "[]"),
                "legal_name": row["legal_name"],
                "address": row["address"],
                "province": row["province"],
                "city": row["city"],
                "status": row["status"],
                "trademarks": json.loads(row["trademarks_json"] or "[]"),
                "source": row["source"] or "sqlite_cache",
                "captured_at": row["captured_at"],
            })
            if eid:
                id_remap[row["entity_id"]] = eid
                cache_stats["entity_count"] += 1

        # Shop-entity links
        link_rows = db.conn.execute("SELECT * FROM shop_entity_links").fetchall()
        for row in link_rows:
            mapped_eid = id_remap.get(row["entity_id"], row["entity_id"])
            if mapped_eid not in entities_by_id:
                continue
            raw_link_plat = str(row["platform"] or "")
            norm_plat = plat_display.get(raw_link_plat.lower(), raw_link_plat)
            key = (norm_plat, str(row["shop_key"]))
            _append_link(links_by_shop, key, {
                "platform": norm_plat,
                "shop_key": str(row["shop_key"]),
                "entity_id": mapped_eid,
                "role": _canonical_role(row["role"]),
                "evidence_type": str(row["evidence_type"] or ""),
                "evidence_level": int(row["evidence_level"]),
                "confidence": str(row["confidence"] or ""),
                "conflict_note": str(row["conflict_note"] or ""),
                "source_url": str(row["source_url"] or ""),
                "captured_at": str(row["captured_at"] or ""),
            })
            cache_stats["link_count"] += 1

        # Resolved contacts
        contact_rows = db.conn.execute("SELECT * FROM resolved_contacts").fetchall()
        for row in contact_rows:
            mapped_eid = id_remap.get(row["entity_id"], row["entity_id"])
            ev = json.loads(row["evidence_json"] or "{}")
            sources = ev.get("sources") if isinstance(ev, dict) and isinstance(ev.get("sources"), list) else []
            if isinstance(ev, dict) and ev.get("source") and ev["source"] not in sources:
                sources.append(ev["source"])
            _append_contact(contacts_by_entity, mapped_eid, {
                "entity_id": mapped_eid,
                "phone": str(row["phone"]),
                "role": _canonical_role(row["role"]),
                "status": str(row["status"] or "single_source"),
                "confidence_grade": str(row["confidence_grade"] or "C").upper(),
                "is_agency_suspect": bool(row["is_agency_suspect"]),
                "agency_reasons": json.loads(row["agency_reasons_json"] or "[]"),
                "shared_entity_count": ev.get("shared_entity_count") if isinstance(ev, dict) else None,
                "contact_person": str(row["contact_person"] or "未披露/未确认"),
                "contact_title": str(row["contact_title"] or "未披露/未确认"),
                "opening_script": str(row["opening_script"] or ""),
                "evidence": ev,
                "sources": sources or ["sqlite_cache"],
                "source_url": str(ev.get("source_url") or "") if isinstance(ev, dict) else "",
                "captured_at": str(row["updated_at"] or ""),
            })
            cache_stats["resolved_contact_count"] += 1

        # Pending gates
        gate_rows = db.conn.execute("SELECT * FROM pending_gates WHERE status='pending' ORDER BY gate_id ASC").fetchall()
        for row in gate_rows:
            pending_gates.append({
                "gate_id": row["gate_id"],
                "job_id": row["job_id"],
                "site": row["site"],
                "action": row["action"],
                "reason": row["reason"],
                "target_ref": row["target_ref"],
                "source_url": row["source_url"],
                "message": row["message"],
                "status": row["status"],
                "created_at": row["created_at"],
            })
            cache_stats["pending_gate_count"] += 1
    finally:
        db.close()


def load_job_evidence(job_dir, db_path=None):
    """Load and unify all v2.0 + legacy evidence sources for a job directory."""
    job_dir = Path(job_dir).resolve()
    job = load_job(job_dir)

    shops_by_key = {}
    rejected_by_key = {}
    entities_by_id = {}
    credit_code_index = {}
    name_index = {}
    links_by_shop = {}
    contacts_by_entity = {}
    pending_gates = []
    phone_hunt_unresolved = []

    cache_stats = {
        "db_present": False,
        "db_path": "",
        "shop_count": 0,
        "entity_count": 0,
        "link_count": 0,
        "resolved_contact_count": 0,
        "pending_gate_count": 0,
        "browser_cache_count": 0,
        "phone_hunt_count": 0,
        "legacy_shop_count": 0,
    }

    # 1. SQLite MerchantCacheDB (explicit db_path or job_dir/merchants.db)
    resolved_db = Path(db_path) if db_path else (job_dir / "merchants.db")
    if resolved_db.is_file():
        _load_sqlite_evidence(
            resolved_db,
            shops_by_key, rejected_by_key, entities_by_id,
            credit_code_index, name_index, links_by_shop,
            contacts_by_entity, pending_gates, cache_stats,
        )

    # 2. Legacy assortment_audit.json & storefronts.json
    audit = _load_optional(job_dir / "assortment_audit.json", {})
    storefronts = _load_optional(job_dir / "storefronts.json", {})
    for record in audit.values():
        if not isinstance(record, dict) or not record.get("shop_name"):
            continue
        shop_name = str(record["shop_name"])
        platform = str(record.get("platform") or "其他")
        store = storefronts.get(shop_name, {}) if isinstance(storefronts, dict) else {}
        passes = bool(record.get("passes_minimum"))
        shop_type = store.get("shop_type") or (
            "天猫店" if platform == "天猫" else (
                "淘宝店（企业/个人待核验）" if platform == "淘宝" else ""
            )
        )
        key = (platform, shop_name)
        sales_val, sales_unit = _extract_sales_display(record)
        shop_rec = {
            **record,
            "platform": platform,
            "shop_key": str(record.get("shop_key") or store.get("shop_id") or shop_name),
            "shop_name": shop_name,
            "shop_type": shop_type,
            "store_url": store.get("official_url") or record.get("shop_url", ""),
            "shop_url": store.get("official_url") or record.get("shop_url", ""),
            "shop_id": store.get("shop_id", ""),
            "seller_id": store.get("seller_id", ""),
            "brand": _extract_brand_from_shop(record) or str(store.get("brand") or ""),
            "sales_display_value": sales_val,
            "sales_display_unit": sales_unit,
        }
        if not passes:
            reasons = []
            if record.get("target_spu", 0) < job.get("min_spu", 0):
                reasons.append(f'目标SPU<{job["min_spu"]}')
            if record.get("target_share", 0) < job.get("min_share", 0):
                reasons.append(f'目标占比<{job["min_share"]:.0%}')
            shop_rec["reason"] = "；".join(reasons)
            rejected_by_key[key] = shop_rec
        else:
            # Merge with SQLite shop record if already present (legacy audit supplies exact SPU)
            existing = shops_by_key.get(key, {})
            merged = {**existing, **shop_rec}
            if not merged.get("brand") and existing.get("brand"):
                merged["brand"] = existing["brand"]
            shops_by_key[key] = merged
        cache_stats["legacy_shop_count"] += 1

    # Ensure every shop has normalized sales_display_value / unit
    for shop_rec in shops_by_key.values():
        val, unit = _extract_sales_display(shop_rec)
        shop_rec["sales_display_value"] = val
        shop_rec["sales_display_unit"] = unit
        if not shop_rec.get("store_url"):
            shop_rec["store_url"] = shop_rec.get("shop_url", "")

    # Helper to find platforms for a given shop_name
    platforms_by_shop_name = defaultdict(list)
    for (plat, sname) in list(shops_by_key.keys()) + list(rejected_by_key.keys()):
        if plat not in platforms_by_shop_name[sname]:
            platforms_by_shop_name[sname].append(plat)

    # 3. platform_qualifications.json (evidence_level=1, authoritative license_holder)
    qualifications = _load_optional(job_dir / "platform_qualifications.json", {})
    for shop_name, qual in qualifications.items():
        if not valid_qualification(qual):
            continue
        eid = _register_entity(entities_by_id, credit_code_index, name_index, {
            "credit_code": qual.get("credit_code", ""),
            "company_name": qual.get("company_name", ""),
            "legal_name": qual.get("legal_person", ""),
            "address": qual.get("address", ""),
            "source": "platform_qualification",
            "source_url": qual.get("source_url", ""),
        })
        if not eid:
            continue
        shop_platforms = platforms_by_shop_name.get(shop_name, [""])
        for plat in shop_platforms:
            if plat:
                shops_by_key.get((plat, shop_name), {}).update({
                    "license_company": qual.get("company_name", ""),
                    "license_credit_code": normalized_code(qual.get("credit_code", "")),
                    "license_verified": True,
                })
                _append_link(links_by_shop, (plat, shop_name), {
                    "platform": plat,
                    "shop_key": shop_name,
                    "entity_id": eid,
                    "role": "license_holder",
                    "evidence_type": "platform_qualification",
                    "evidence_level": 1,
                    "confidence": "已由平台营业执照确认",
                    "conflict_note": "",
                    "source_url": qual.get("source_url", ""),
                    "captured_at": str(qual.get("captured_at") or ""),
                })
            else:
                _append_link(links_by_shop, shop_name, {
                    "platform": "",
                    "shop_key": shop_name,
                    "entity_id": eid,
                    "role": "license_holder",
                    "evidence_type": "platform_qualification",
                    "evidence_level": 1,
                    "confidence": "已由平台营业执照确认",
                    "conflict_note": "",
                    "source_url": qual.get("source_url", ""),
                    "captured_at": str(qual.get("captured_at") or ""),
                })

    # 4. company_enrichment.json
    enrichment = _load_optional(job_dir / "company_enrichment.json", {})
    for shop_name, candidates in enrichment.items():
        if not isinstance(candidates, list):
            continue
        qual = qualifications.get(shop_name, {})
        qual_valid = valid_qualification(qual)
        qual_code = normalized_code(qual.get("credit_code", "")) if qual_valid else ""
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            reg = cand.get("registration", {}) if isinstance(cand.get("registration"), dict) else {}
            if reg.get("error"):
                reg = {}
            company_name = reg.get("企业名称") or cand.get("company", "")
            credit_code = normalized_code(reg.get("统一社会信用代码") or cand.get("credit_code", ""))
            source_urls = []
            for field in ("evidence", "source_url"):
                val = cand.get(field)
                if isinstance(val, str) and val.strip():
                    source_urls.append(val.strip())
            for src in cand.get("sources") or []:
                if isinstance(src, dict) and src.get("url"):
                    source_urls.append(str(src["url"]).strip())
            eid = _register_entity(entities_by_id, credit_code_index, name_index, {
                "credit_code": credit_code,
                "company_name": company_name,
                "legal_name": reg.get("法定代表人", ""),
                "address": reg.get("注册地址", ""),
                "status": reg.get("登记状态", "") or "ok",
                "source": "company_enrichment",
                "source_url": source_urls[0] if source_urls else "",
            })
            if not eid:
                continue
            confirmed = _has_confirmed_enrichment_evidence(cand)
            role = _canonical_role(cand.get("role") or cand.get("subject_role") or ("license_holder" if confirmed else "candidate"))
            conflict_note = ""
            if qual_valid:
                cand_matches_qual = (qual_code and credit_code and qual_code == credit_code) or (
                    not credit_code and normalized_name(company_name) == normalized_name(qual.get("company_name", ""))
                )
                if not cand_matches_qual and role == "license_holder":
                    conflict_note = f"与平台营业执照({qual.get('company_name', '')})不一致，仅供建联线索"
                    role = "candidate"
            ev_level = 2 if confirmed else (3 if role == "brand_owner" else 4)
            ev_type = cand.get("evidence_type") or ("credit_code_match" if confirmed else "company_enrichment")
            confidence = cand.get("subject_confidence") or cand.get("confidence") or ("强证据已确认" if confirmed else "待核验候选")
            shop_platforms = platforms_by_shop_name.get(shop_name, [""])
            for plat in shop_platforms:
                target_key = (plat, shop_name) if plat else shop_name
                _append_link(links_by_shop, target_key, {
                    "platform": plat,
                    "shop_key": shop_name,
                    "entity_id": eid,
                    "role": role,
                    "evidence_type": ev_type,
                    "evidence_level": ev_level,
                    "confidence": confidence,
                    "conflict_note": conflict_note,
                    "source_url": "\n".join(dict.fromkeys(source_urls)),
                    "captured_at": str(cand.get("captured_at") or ""),
                })
            phones, emails = _extract_phone_emails_from_contact(cand.get("contact", {}))
            for phone in phones:
                _append_contact(contacts_by_entity, eid, {
                    "entity_id": eid,
                    "phone": phone,
                    "role": role,
                    "status": "single_source",
                    "confidence_grade": "B" if confirmed else "C",
                    "is_agency_suspect": False,
                    "agency_reasons": [],
                    "shared_entity_count": None,
                    "contact_person": "未披露/未确认",
                    "contact_title": "未披露/未确认",
                    "opening_script": "",
                    "sources": ["company_enrichment"],
                    "source_url": source_urls[0] if source_urls else "",
                    "captured_at": str(cand.get("captured_at") or ""),
                    "emails": emails,
                })

    # 5. company_trademarks.json (brand owner enrichment if present)
    trademarks = _load_optional(job_dir / "company_trademarks.json", {})
    if isinstance(trademarks, dict):
        for shop_name, tm_record in trademarks.items():
            records = tm_record if isinstance(tm_record, list) else [tm_record]
            for item in records:
                if not isinstance(item, dict):
                    continue
                company_name = item.get("company") or item.get("owner") or item.get("company_name") or ""
                credit_code = normalized_code(item.get("credit_code", ""))
                tm_list = item.get("matched_trademarks") or item.get("trademarks") or []
                eid = _register_entity(entities_by_id, credit_code_index, name_index, {
                    "credit_code": credit_code,
                    "company_name": company_name,
                    "trademarks": tm_list if isinstance(tm_list, list) else [],
                    "source": "company_trademarks",
                    "source_url": str(item.get("source_url") or ""),
                })
                if not eid:
                    continue
                verified_owner = bool(item.get("verified") or item.get("status") == "verified")
                role = "brand_owner" if (verified_owner or _valid_uscc_or_empty(credit_code)) else "candidate"
                for plat in platforms_by_shop_name.get(shop_name, [""]):
                    target_key = (plat, shop_name) if plat else shop_name
                    _append_link(links_by_shop, target_key, {
                        "platform": plat,
                        "shop_key": shop_name,
                        "entity_id": eid,
                        "role": role,
                        "evidence_type": "trademark_record",
                        "evidence_level": 3 if verified_owner else 4,
                        "confidence": "商标记录已核验" if verified_owner else "商标候选待核验",
                        "conflict_note": "",
                        "source_url": str(item.get("source_url") or ""),
                        "captured_at": str(item.get("captured_at") or ""),
                    })

    # 6. browser_cache.json (Riskbird web results — fixing v1.1.3 disconnect!)
    browser_cache = _load_optional(job_dir / "browser_cache.json", {})
    bc_records = []
    if isinstance(browser_cache, dict):
        if isinstance(browser_cache.get("records"), dict):
            bc_records = list(browser_cache["records"].values())
        elif isinstance(browser_cache.get("results"), list):
            bc_records = browser_cache["results"]
    elif isinstance(browser_cache, list):
        bc_records = browser_cache

    for rec in bc_records:
        if not isinstance(rec, dict):
            continue
        company_name = str(rec.get("company") or rec.get("company_name") or "").strip()
        credit_code = normalized_code(rec.get("credit_code") or "")
        shop_name = str(rec.get("shop_name") or company_name).strip()
        source_url = str(rec.get("source_url") or "").strip()
        captured_at = str(rec.get("captured_at") or "").strip()
        eid = _register_entity(entities_by_id, credit_code_index, name_index, {
            "credit_code": credit_code,
            "company_name": company_name,
            "legal_name": str(rec.get("legal_name") or "").strip(),
            "address": str(rec.get("address") or "").strip(),
            "source": str(rec.get("source") or "riskbird_web"),
            "source_url": source_url,
            "captured_at": captured_at,
        })
        if not eid:
            continue
        cache_stats["browser_cache_count"] += 1

        qual = qualifications.get(shop_name, {})
        qual_valid = valid_qualification(qual)
        matches_qual = qual_valid and _valid_uscc_or_empty(credit_code) and normalized_code(qual.get("credit_code")) == credit_code
        link_role = "license_holder" if matches_qual else "candidate"
        link_level = 2 if matches_qual else 4
        link_conf = "风鸟网页核验（与平台营业执照一致）" if matches_qual else "风鸟网页核验（待核验店铺关系）"
        for plat in platforms_by_shop_name.get(shop_name, [""]):
            target_key = (plat, shop_name) if plat else shop_name
            _append_link(links_by_shop, target_key, {
                "platform": plat,
                "shop_key": shop_name,
                "entity_id": eid,
                "role": link_role,
                "evidence_type": "riskbird_web",
                "evidence_level": link_level,
                "confidence": link_conf,
                "conflict_note": "",
                "source_url": source_url,
                "captured_at": captured_at,
            })

        # Structured contacts list first, then flat phones list
        seen_phones = set()
        for c_item in rec.get("contacts") or []:
            if not isinstance(c_item, dict):
                continue
            phone = str(c_item.get("phone") or c_item.get("电话号码") or "").strip()
            if not phone:
                continue
            seen_phones.add(re.sub(r"[\s\-—–()（）]+", "", phone))
            person = str(c_item.get("contact_person") or c_item.get("name") or "未披露/未确认")
            title = str(c_item.get("contact_title") or c_item.get("title") or "未披露/未确认")
            _append_contact(contacts_by_entity, eid, {
                "entity_id": eid,
                "phone": phone,
                "role": link_role,
                "status": str(c_item.get("status") or "visible_records"),
                "confidence_grade": str(c_item.get("confidence_grade") or "B").upper(),
                "is_agency_suspect": bool(c_item.get("is_agency_suspect", False)),
                "agency_reasons": list(c_item.get("agency_reasons") or []),
                "shared_entity_count": c_item.get("shared_entity_count"),
                "contact_person": person,
                "contact_title": title,
                "opening_script": str(c_item.get("opening_script") or ""),
                "sources": ["riskbird_web"],
                "source_url": str(c_item.get("source_url") or source_url),
                "captured_at": captured_at,
            })
        for phone in rec.get("phones") or []:
            phone = str(phone or "").strip()
            if not phone:
                continue
            norm_p = re.sub(r"[\s\-—–()（）]+", "", phone)
            if norm_p in seen_phones:
                continue
            _append_contact(contacts_by_entity, eid, {
                "entity_id": eid,
                "phone": phone,
                "role": link_role,
                "status": str(rec.get("contact_status") or "visible_records"),
                "confidence_grade": "B",
                "is_agency_suspect": False,
                "agency_reasons": [],
                "shared_entity_count": None,
                "contact_person": "未披露/未确认",
                "contact_title": "未披露/未确认",
                "opening_script": "",
                "sources": ["riskbird_web"],
                "source_url": source_url,
                "captured_at": captured_at,
            })

    # 7. public_phone_hunt output (phone_hunt_reconciled.json)
    phone_hunt = _load_optional(job_dir / "phone_hunt_reconciled.json", {})
    if isinstance(phone_hunt, dict):
        for comp in phone_hunt.get("companies") or []:
            if not isinstance(comp, dict):
                continue
            company_name = str(comp.get("company") or "").strip()
            credit_code = normalized_code(comp.get("credit_code") or "")
            eid = _register_entity(entities_by_id, credit_code_index, name_index, {
                "credit_code": credit_code,
                "company_name": company_name,
                "source": "public_phone_hunt",
            })
            if not eid:
                continue
            for p_item in comp.get("phones") or []:
                if not isinstance(p_item, dict) or not p_item.get("number"):
                    continue
                status = str(p_item.get("status") or "single_source")
                sources = list(p_item.get("sources") or ["public_phone_hunt"])
                fragments = p_item.get("fragments") or []
                src_url = next((f.get("source_url", "") for f in fragments if isinstance(f, dict) and f.get("source_url")), "")
                grade = "A" if status == "cross_validated" else "C"
                _append_contact(contacts_by_entity, eid, {
                    "entity_id": eid,
                    "phone": str(p_item["number"]).strip(),
                    "role": "license_holder",
                    "status": status,
                    "confidence_grade": grade,
                    "is_agency_suspect": False,
                    "agency_reasons": [],
                    "shared_entity_count": p_item.get("shared_entity_count"),
                    "contact_person": "未披露/未确认",
                    "contact_title": "未披露/未确认",
                    "opening_script": "",
                    "sources": sources,
                    "source_url": src_url,
                    "captured_at": str(p_item.get("captured_at") or ""),
                    "labels": list(p_item.get("labels") or []),
                })
                cache_stats["phone_hunt_count"] += 1
            for unres in comp.get("unresolved") or []:
                if isinstance(unres, dict):
                    phone_hunt_unresolved.append({
                        "company": company_name,
                        "credit_code": credit_code,
                        "masked": unres.get("masked", []),
                        "sources": unres.get("sources", []),
                    })

    # 8. Optional pending_gates.json fallback
    extra_gates = _load_optional(job_dir / "pending_gates.json", [])
    if isinstance(extra_gates, list):
        existing_sig = {(g.get("site"), g.get("action"), g.get("target_ref"), g.get("reason")) for g in pending_gates}
        for gate in extra_gates:
            if not isinstance(gate, dict):
                continue
            sig = (gate.get("site"), gate.get("action"), gate.get("target_ref"), gate.get("reason"))
            if sig not in existing_sig:
                pending_gates.append(gate)
                existing_sig.add(sig)
                cache_stats["pending_gate_count"] += 1

    shops = sorted(shops_by_key.values(), key=lambda s: (s["platform"], s["shop_name"]))
    rejected_shops = sorted(rejected_by_key.values(), key=lambda s: (-s.get("target_spu", 0), s["platform"], s["shop_name"]))
    audit_failures = _prepare_audit_failures(job_dir, job)

    return {
        "job": job,
        "shops": shops,
        "rejected_shops": rejected_shops,
        "entities_by_id": entities_by_id,
        "links_by_shop": links_by_shop,
        "contacts_by_entity": contacts_by_entity,
        "pending_gates": pending_gates,
        "audit_failures": audit_failures,
        "cache_stats": cache_stats,
        "phone_hunt_unresolved": phone_hunt_unresolved,
        "qualifications": qualifications,
    }


def _links_for_shop(shop, links_by_shop):
    """Collect deduplicated entity links matching a shop across tuple/string key forms."""
    platform = str(shop.get("platform") or "")
    shop_key = str(shop.get("shop_key") or shop.get("shop_name") or "")
    shop_name = str(shop.get("shop_name") or shop_key)
    candidates = [
        (platform, shop_key),
        (platform, shop_name),
        f"{platform}::{shop_key}",
        f"{platform}::{shop_name}",
        shop_key,
        shop_name,
    ]
    seen_keys = set()
    seen_links = set()
    result = []
    for key in candidates:
        if key in seen_keys:
            continue
        seen_keys.add(key)
        for link in links_by_shop.get(key) or []:
            sig = (link.get("entity_id"), _canonical_role(link.get("role")), link.get("evidence_type", ""))
            if sig not in seen_links:
                seen_links.add(sig)
                result.append(link)
    result.sort(key=lambda lk: (int(lk.get("evidence_level", 9)), ROLE_PRIORITY.get(_canonical_role(lk.get("role")), 9)))
    return result


def _is_verified_brand_owner_link(link):
    if _canonical_role(link.get("role")) != "brand_owner":
        return False
    if str(link.get("conflict_note") or "").strip():
        return False
    ev_type = str(link.get("evidence_type") or "").lower()
    if ev_type in {"unverified_guess", "name_similarity"}:
        return False
    return int(link.get("evidence_level", 5)) <= 3 or link.get("verified") is True or ev_type in {
        "brand_owner_verified",
        "trademark_record",
        "trademark_verified",
        "official_authorization",
        "brand_authorization",
    }


def _build_sales_summary(shops):
    """Build strictly per-platform formatted sales summary. Never mix incompatible metrics."""
    by_platform_unit = defaultdict(list)
    for shop in shops:
        platform = str(shop.get("platform") or "其他")
        val, unit = _extract_sales_display(shop)
        if val is None:
            continue
        by_platform_unit[(platform, unit)].append(val)
    if not by_platform_unit:
        return "待采集"
    parts = []
    for (platform, unit) in sorted(by_platform_unit.keys()):
        total = sum(by_platform_unit[(platform, unit)])
        label = unit if unit.startswith(platform) else f"{platform}{unit}"
        parts.append(f"{label}: {_format_sales_number(total)}")
    return " | ".join(parts)


def _priority_tier_and_score(group):
    """Deterministic scoring and tiering for MerchantGroup recruitment priority."""
    score = 0
    platform_count = len(group["platforms"])
    shop_count = group["shop_count"]

    if platform_count >= 2:
        score += 35 + min(15, (platform_count - 2) * 10)
    else:
        score += 10

    score += min(15, (shop_count - 1) * 5)

    # Verified entity basis
    if group["rollup_basis"] in {"credit_code_exact", "brand_owner_uscc"}:
        score += 20

    # Callable contact quality
    best_non_agency = [
        c for c in group["best_contacts"]
        if not c.get("is_agency_suspect") and c.get("confidence_grade") in {"A", "B"}
    ]
    if any(c.get("confidence_grade") == "A" for c in best_non_agency):
        score += 25
    elif best_non_agency:
        score += 18
    elif any(not c.get("is_agency_suspect") for c in group["best_contacts"]):
        score += 8

    # High-match assortment bonus
    if any(s.get("match_grade") == "高匹配" for s in group["shops"]):
        score += 10
    elif any(s.get("match_grade") == "达标" for s in group["shops"]):
        score += 5

    # Platform-scoped scale bonus (take max per-platform tier without summing across platforms)
    max_scale_bonus = 0
    for s in group["shops"]:
        val, _ = _extract_sales_display(s)
        if val is None:
            continue
        if val >= 50000:
            max_scale_bonus = max(max_scale_bonus, 10)
        elif val >= 10000:
            max_scale_bonus = max(max_scale_bonus, 6)
        elif val >= 1000:
            max_scale_bonus = max(max_scale_bonus, 3)
    score += max_scale_bonus

    has_ab_phone = bool(best_non_agency)
    has_verified = group["rollup_basis"] in {"credit_code_exact", "brand_owner_uscc"}

    if platform_count >= 2 and (has_verified or has_ab_phone) and score >= 70:
        tier = "P0-头部全网"
    elif score >= 55 or (has_verified and has_ab_phone):
        tier = "P1-高优"
    elif score >= 30 and (has_verified or group["best_contacts"]):
        tier = "P2-常规"
    else:
        tier = "P3-待核验"
    return score, tier


def _filter_gates_for_group(group, pending_gates):
    if not pending_gates:
        return []
    targets = {group["group_id"]}
    for s in group["shops"]:
        targets.add(s.get("shop_name", ""))
        targets.add(s.get("shop_key", ""))
    for ent in group.get("all_entities") or []:
        targets.add(ent.get("entity_id", ""))
        targets.add(ent.get("company_name", ""))
        if ent.get("credit_code"):
            targets.add(ent["credit_code"])
    targets.discard("")
    matched = []
    for gate in pending_gates:
        tref = str(gate.get("target_ref") or "").strip()
        if not tref:
            continue
        if tref in targets or any(t and (t in tref or tref in t) for t in targets if len(t) >= 3):
            matched.append(gate)
    return matched


def rollup_merchants(shops, entities_by_id, links_by_shop, contacts_by_entity, pending_gates=None):
    """Roll up cross-platform shops into normalized MerchantGroup records.

    Merge Rule 1 (Strict): exact valid 18-digit USCC on `license_holder` -> `credit_code_exact`.
    Merge Rule 2 (Brand Owner): exact valid 18-digit USCC on verified `brand_owner` -> `brand_owner_uscc`.
    Merge Rule 3 (No Guessing): unverified shops stay individual -> `unverified_shop`
        (with optional non-binding `suspected_brand_cluster` tag when normalized brand names match).
    """
    n = len(shops)
    if n == 0:
        return []

    shop_links = [_links_for_shop(shop, links_by_shop) for shop in shops]
    shop_license_uscc = [""] * n
    shop_brand_owner_uscc = [""] * n
    shop_license_entities = [[] for _ in range(n)]
    shop_brand_owner_entities = [[] for _ in range(n)]
    shop_factory_entities = [[] for _ in range(n)]

    for idx, links in enumerate(shop_links):
        for link in links:
            eid = link.get("entity_id")
            ent = entities_by_id.get(eid)
            if not ent:
                continue
            role = _canonical_role(link.get("role"))
            valid_code = _valid_uscc_or_empty(ent.get("credit_code", ""))
            if role == "license_holder" and not link.get("conflict_note"):
                shop_license_entities[idx].append((ent, link))
                if valid_code and not shop_license_uscc[idx]:
                    shop_license_uscc[idx] = valid_code
            elif role == "brand_owner":
                shop_brand_owner_entities[idx].append((ent, link))
                if valid_code and _is_verified_brand_owner_link(link) and not shop_brand_owner_uscc[idx]:
                    shop_brand_owner_uscc[idx] = valid_code
            elif role == "factory":
                shop_factory_entities[idx].append((ent, link))

    # Disjoint Set Union (Union-Find)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    # Pass 1: Merge Rule 1 — exact valid 18-digit USCC on license_holder
    by_license_uscc = defaultdict(list)
    for idx, code in enumerate(shop_license_uscc):
        if code:
            by_license_uscc[code].append(idx)
    for indices in by_license_uscc.values():
        for j in indices[1:]:
            union(indices[0], j)

    # Pass 2: Merge Rule 2 — exact valid 18-digit USCC on verified brand_owner
    by_brand_owner_uscc = defaultdict(list)
    for idx, code in enumerate(shop_brand_owner_uscc):
        if code:
            by_brand_owner_uscc[code].append(idx)
    for indices in by_brand_owner_uscc.values():
        for j in indices[1:]:
            union(indices[0], j)

    # Collect clusters
    clusters = defaultdict(list)
    for idx in range(n):
        clusters[find(idx)].append(idx)

    # Pre-compute brand frequencies across distinct groups for non-binding suspected_brand_cluster
    group_brand_tags = {}
    brand_tag_counts = defaultdict(int)
    for root, indices in clusters.items():
        brands = [_extract_brand_from_shop(shops[i]) for i in indices]
        brands = [b for b in brands if b]
        tag = _normalize_brand_tag(brands[0]) if brands else ""
        group_brand_tags[root] = (brands[0] if brands else "", tag)
        if tag:
            brand_tag_counts[tag] += 1

    groups = []
    for root, indices in clusters.items():
        group_shops = [dict(shops[i]) for i in indices]
        platforms = sorted({str(s.get("platform") or "其他") for s in group_shops})
        distinct_license_usccs = sorted({shop_license_uscc[i] for i in indices if shop_license_uscc[i]})
        distinct_bo_usccs = sorted({shop_brand_owner_uscc[i] for i in indices if shop_brand_owner_uscc[i]})

        # Determine rollup_basis & deterministic group_id
        if len(distinct_license_usccs) == 1 and not (len(distinct_bo_usccs) >= 1 and len(indices) > 1 and any(not shop_license_uscc[i] for i in indices)):
            rollup_basis = "credit_code_exact"
            group_id = f"MG-{distinct_license_usccs[0]}"
        elif distinct_bo_usccs:
            rollup_basis = "brand_owner_uscc"
            group_id = f"MG-BO-{distinct_bo_usccs[0]}"
        elif distinct_license_usccs:
            # Multiple license USCCs shouldn't happen without brand_owner, guard defensively
            rollup_basis = "credit_code_exact"
            group_id = f"MG-{distinct_license_usccs[0]}"
        else:
            rollup_basis = "unverified_shop"
            s0 = group_shops[0]
            digest = hashlib.sha1(
                f"{s0.get('platform', '')}|{s0.get('shop_key', '')}|{s0.get('shop_name', '')}".encode("utf-8")
            ).hexdigest()[:8].upper()
            group_id = f"MG-U-{digest}"

        # Annotate shops with group_id
        for s in group_shops:
            s["group_id"] = group_id

        # Aggregate distinct license_entities (preserving per-shop mapping!)
        license_map = {}
        bo_candidates = []
        factory_candidates = []
        all_entities_map = {}
        entity_role_map = {}

        for i in indices:
            sname = shops[i].get("shop_name", "")
            for ent, link in shop_license_entities[i]:
                eid = ent["entity_id"]
                if eid not in license_map:
                    license_map[eid] = {**ent, "shop_names": [], "evidence_level": int(link.get("evidence_level", 5))}
                if sname and sname not in license_map[eid]["shop_names"]:
                    license_map[eid]["shop_names"].append(sname)
                entity_role_map[eid] = "license_holder"
                all_entities_map[eid] = (ent, link, sname)
            for ent, link in shop_brand_owner_entities[i]:
                bo_candidates.append((ent, link, sname))
                eid = ent["entity_id"]
                if eid not in entity_role_map:
                    entity_role_map[eid] = "brand_owner"
                if eid not in all_entities_map:
                    all_entities_map[eid] = (ent, link, sname)
            for ent, link in shop_factory_entities[i]:
                factory_candidates.append((ent, link, sname))
                eid = ent["entity_id"]
                if eid not in entity_role_map:
                    entity_role_map[eid] = "factory"
                if eid not in all_entities_map:
                    all_entities_map[eid] = (ent, link, sname)
            for link in shop_links[i]:
                eid = link.get("entity_id")
                ent = entities_by_id.get(eid)
                if not ent:
                    continue
                if eid not in entity_role_map:
                    entity_role_map[eid] = _canonical_role(link.get("role"))
                if eid not in all_entities_map:
                    all_entities_map[eid] = (ent, link, sname)

        license_entities = list(license_map.values())
        license_entities.sort(key=lambda e: (e.get("evidence_level", 9), e.get("company_name", "")))

        bo_candidates.sort(key=lambda x: (0 if _valid_uscc_or_empty(x[0].get("credit_code", "")) else 1, int(x[1].get("evidence_level", 9))))
        brand_owner_entity = dict(bo_candidates[0][0]) if bo_candidates else {}

        factory_candidates.sort(key=lambda x: (0 if _valid_uscc_or_empty(x[0].get("credit_code", "")) else 1, int(x[1].get("evidence_level", 9))))
        factory_entity = dict(factory_candidates[0][0]) if factory_candidates else {}

        brand_display, brand_tag = group_brand_tags[root]
        suspected_brand_cluster = ""
        if rollup_basis == "unverified_shop" and brand_tag and brand_tag_counts[brand_tag] >= 2:
            suspected_brand_cluster = brand_display or brand_tag

        # Collect and sort contacts across ALL linked entities in this group
        raw_contacts = []
        seen_contact_sigs = set()
        for eid, (ent, link, _sname) in all_entities_map.items():
            eff_role = entity_role_map.get(eid, _canonical_role(link.get("role")))
            for c in contacts_by_entity.get(eid) or []:
                phone = str(c.get("phone") or "").strip()
                if not phone:
                    continue
                sig = (eid, re.sub(r"[\s\-—–()（）]+", "", phone))
                if sig in seen_contact_sigs:
                    continue
                seen_contact_sigs.add(sig)
                geo_text, geo_rel = _enrich_geo_comparison(phone, ent)
                grade = str(c.get("confidence_grade") or "C").upper()
                if grade not in GRADE_PRIORITY:
                    grade = "C"
                person = str(c.get("contact_person") or "未披露/未确认")
                title = str(c.get("contact_title") or "未披露/未确认")
                script = str(c.get("opening_script") or "").strip() or _build_default_opening_script(
                    brand_display, ent.get("company_name", ""), eff_role, person
                )
                sources = list(c.get("sources") or [])
                if not sources and c.get("source"):
                    sources = [c["source"]]
                raw_contacts.append({
                    **c,
                    "group_id": group_id,
                    "entity_id": eid,
                    "company_name": ent.get("company_name", ""),
                    "credit_code": ent.get("credit_code", ""),
                    "role": eff_role,
                    "role_display": _role_display(eff_role),
                    "phone": phone,
                    "status": str(c.get("status") or "single_source"),
                    "confidence_grade": grade,
                    "is_agency_suspect": bool(c.get("is_agency_suspect", False)),
                    "agency_reasons": list(c.get("agency_reasons") or []),
                    "geo_comparison": geo_text,
                    "geo_relation": geo_rel,
                    "shared_entity_count": c.get("shared_entity_count"),
                    "contact_person": person,
                    "contact_title": title,
                    "sources": sources,
                    "source_url": str(c.get("source_url") or ""),
                    "opening_script": script,
                    "captured_at": str(c.get("captured_at") or ""),
                })

        raw_contacts.sort(key=lambda c: (
            GRADE_PRIORITY.get(c["confidence_grade"], 9),
            1 if c["is_agency_suspect"] else 0,
            ROLE_PRIORITY.get(c["role"], 9),
            0 if c["status"] == "cross_validated" else 1,
            c["phone"],
        ))

        all_entities_list = []
        for eid, (ent, link, sname) in all_entities_map.items():
            all_entities_list.append({
                **ent,
                "role": entity_role_map.get(eid, _canonical_role(link.get("role"))),
                "role_display": _role_display(entity_role_map.get(eid, _canonical_role(link.get("role")))),
                "evidence_type": link.get("evidence_type", ""),
                "evidence_level": int(link.get("evidence_level", 5)),
                "confidence": link.get("confidence", ""),
                "conflict_note": link.get("conflict_note", ""),
                "link_source_url": link.get("source_url", ""),
                "linked_shop": sname,
            })
        all_entities_list.sort(key=lambda e: (e["evidence_level"], ROLE_PRIORITY.get(e["role"], 9), e.get("company_name", "")))

        group = {
            "group_id": group_id,
            "priority_score": 0,
            "priority_tier": "P3-待核验",
            "brand": brand_display,
            "platforms": platforms,
            "shop_count": len(group_shops),
            "shops": group_shops,
            "rollup_basis": rollup_basis,
            "suspected_brand_cluster": suspected_brand_cluster,
            "license_entities": license_entities,
            "brand_owner_entity": brand_owner_entity,
            "factory_entity": factory_entity,
            "all_entities": all_entities_list,
            "best_contacts": raw_contacts,
            "sales_by_platform_summary": _build_sales_summary(group_shops),
            "pending_gates": [],
            "pending_summary": "",
        }
        group["pending_gates"] = _filter_gates_for_group(group, pending_gates)

        notes = []
        if rollup_basis == "unverified_shop":
            if not license_entities and all_entities_list:
                top_cand = all_entities_list[0]
                cand_name = top_cand.get("company_name", "")
                cand_code = top_cand.get("credit_code", "")
                if cand_name:
                    cand_label = f"{cand_name}（{cand_code}）" if cand_code else cand_name
                    notes.append(f"候选主体(待执照核验): {cand_label}")
            notes.append("主体未通过18位USCC确认")
        if suspected_brand_cluster:
            notes.append(f"疑似同品牌未归并:{suspected_brand_cluster}")
        if not raw_contacts:
            notes.append("暂无公开电话")
        elif all(c["is_agency_suspect"] for c in raw_contacts):
            notes.append("现有电话均疑似代记账")
        for g in group["pending_gates"]:
            notes.append(f"[{g.get('site', '')}/{g.get('action', '')}] {g.get('reason', '')}")
        group["pending_summary"] = "；".join(notes)

        score, tier = _priority_tier_and_score(group)
        group["priority_score"] = score
        group["priority_tier"] = tier
        groups.append(group)

    tier_order = {"P0-头部全网": 0, "P1-高优": 1, "P2-常规": 2, "P3-待核验": 3}
    groups.sort(key=lambda g: (tier_order.get(g["priority_tier"], 9), -g["priority_score"], g["group_id"]))
    return groups
