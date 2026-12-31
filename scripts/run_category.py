#!/usr/bin/env python3
"""One-command v2.0 Omni-Channel Category Recruitment & Contact Waterfall Engine.

Usage:
    python -X utf8 scripts/run_category.py "按摩梳" --platforms taobao,tmall,douyin,pdd --top 15
    python -X utf8 scripts/run_category.py "泡脚桶" --exclude-electric --plan-only
    python -X utf8 scripts/run_category.py "按摩梳" --import-file douyin=shops.json --platforms douyin
    python -X utf8 scripts/run_category.py "按摩梳" --job-dir work/按摩梳 --resume
"""

import argparse
import asyncio
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from build_workbook import build as build_legacy_workbook
from build_workbook import build_v2_workbook
from cache_db import MerchantCacheDB, default_cache_db_path
from category_planner import normalize_platform, plan_category
from cn_identity import classify_city_from_address, decode_uscc, validate_uscc
from common import ensure_job_dir, write_json
from contact_waterfall import ContactWaterfallEngine
from entity_rollup import load_job_evidence, rollup_merchants
from phone_collectors import (
    BaiduPublicHuntCollector,
    QccLaneCollector,
    RiskbirdLaneCollector,
    StaticWebCollector,
    resolve_company_by_shop_or_brand,
)
from providers import ProviderGateError, get_provider
from providers.base import QualificationRecord, ShopCandidate, make_shop_key
from verify_job import verify as verify_legacy_workbook
from verify_job import verify_v2_workbook
from webcli_runtime import domain_session


DISPLAY_PLATFORM_MAP = {
    "taobao": "淘宝",
    "tmall": "天猫",
    "taobao_tmall": "淘宝",
    "douyin": "抖音",
    "pinduoduo": "拼多多",
    "1688": "1688",
    "xiaohongshu": "小红书",
    "淘宝": "淘宝",
    "天猫": "天猫",
    "抖音": "抖音",
    "拼多多": "拼多多",
}


SHOP_BRAND_SUFFIX_RE = re.compile(
    r"(?:官方)?(?:旗舰店|专卖店|专营店|工厂店|企业店|直销店|总店|个护店|家居店|日用店|生活馆|严选店|小店|店铺|店)$"
)


def _infer_brand_from_shop(shop_name, explicit_brand=""):
    if str(explicit_brand or "").strip():
        return str(explicit_brand).strip()
    cleaned = SHOP_BRAND_SUFFIX_RE.sub("", str(shop_name or "").strip()).strip()
    return cleaned[:20] if len(cleaned) >= 2 else ""


def _display_platform(value):
    text = str(value or "").strip()
    if text in DISPLAY_PLATFORM_MAP:
        return DISPLAY_PLATFORM_MAP[text]
    norm = normalize_platform(text)
    return DISPLAY_PLATFORM_MAP.get(norm, text or "其他")


def _collapse_provider_lanes(platforms):
    """Collapse taobao+tmall into one taobao_tmall browser lane to avoid double search."""
    normalized = [normalize_platform(p) for p in platforms if p]
    lanes = []
    if "taobao" in normalized and "tmall" in normalized:
        lanes.append("taobao_tmall")
    for p in normalized:
        if p in {"taobao", "tmall"} and "taobao_tmall" in lanes:
            continue
        if p not in lanes:
            lanes.append(p)
    return lanes


def _entity_id_for(credit_code="", company_name=""):
    code = re.sub(r"\s+", "", str(credit_code or "")).upper()
    if code and validate_uscc(code):
        return code
    if code:
        return code
    name = str(company_name or "").strip()
    if not name:
        return ""
    return "ENT_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:16].upper()


def _persist_qualification_entities(db, platform_display, shop_key, qual, shop_name=""):
    """Persist L1 license entity, L2 brand owner, and L3 factory into SQLite."""
    if qual is None:
        return {}
    if isinstance(qual, QualificationRecord):
        q = qual.to_dict()
    elif isinstance(qual, dict):
        q = dict(qual)
    else:
        return {}

    tier_payload = {}

    # Tier 1: License holder
    lic_name = str(q.get("company_name") or "").strip()
    lic_code = re.sub(r"\s+", "", str(q.get("credit_code") or "")).upper()
    if lic_name or lic_code:
        lic_id = _entity_id_for(lic_code, lic_name)
        loc = classify_city_from_address(q.get("address", ""), lic_code)
        db.upsert_entity(
            entity_id=lic_id,
            credit_code=lic_code,
            company_name=lic_name or lic_code,
            legal_name=str(q.get("legal_person") or "").strip(),
            address=str(q.get("address") or "").strip(),
            province=str(q.get("province") or loc.get("province") or "").strip(),
            city=str(q.get("city") or loc.get("city") or "").strip(),
            source=str(q.get("evidence_type") or "platform_qualification"),
            raw={"source_url": q.get("source_url", ""), "status": q.get("status", "")},
        )
        ev_level = 1 if q.get("status") in {"verified", "verified_platform_entity"} and lic_name else 4
        db.link_shop_entity(
            platform=platform_display,
            shop_key=shop_key,
            entity_id=lic_id,
            role="license_holder",
            evidence_type=str(q.get("evidence_type") or "platform_qualification"),
            evidence_level=ev_level,
            confidence="平台亮照主体已核" if ev_level == 1 else "待核验",
            source_url=str(q.get("source_url") or ""),
        )
        seed_fragments = []
        raw_phones = q.get("raw", {}).get("phones") if isinstance(q.get("raw"), dict) else None
        for ph in (raw_phones or []):
            if str(ph or "").strip():
                seed_fragments.append({
                    "value": str(ph).strip(),
                    "source": "imported_record",
                    "source_url": str(q.get("source_url") or ""),
                })
        tier_payload["license_entity"] = {
            "entity_id": lic_id,
            "company_name": lic_name,
            "credit_code": lic_code,
            "legal_name": str(q.get("legal_person") or "").strip(),
            "address": str(q.get("address") or "").strip(),
            "fragments": seed_fragments,
            "emails": [q["raw"]["email"]] if isinstance(q.get("raw"), dict) and q["raw"].get("email") else [],
        }

    # Tier 2: Brand owner (if supplied/known)
    bo_name = str(q.get("brand_owner") or "").strip()
    bo_code = re.sub(r"\s+", "", str(q.get("brand_owner_credit") or "")).upper()
    if bo_name or bo_code:
        bo_id = _entity_id_for(bo_code, bo_name)
        bo_loc = decode_uscc(bo_code) if bo_code else {"province": "", "city": ""}
        db.upsert_entity(
            entity_id=bo_id,
            credit_code=bo_code,
            company_name=bo_name or bo_code,
            legal_name=str(q.get("brand_owner_legal") or "").strip(),
            province=bo_loc.get("province", ""),
            city=bo_loc.get("city", ""),
            source="brand_owner_record",
        )
        db.link_shop_entity(
            platform=platform_display,
            shop_key=shop_key,
            entity_id=bo_id,
            role="brand_owner",
            evidence_type="trademark_or_brand",
            evidence_level=2,
            confidence="品牌方关联",
            source_url=str(q.get("source_url") or ""),
        )
        bo_frags = [
            {"value": str(p).strip(), "source": "imported_brand_owner"}
            for p in (q.get("brand_owner_phones") or [])
            if str(p or "").strip()
        ]
        tier_payload["brand_owner"] = {
            "entity_id": bo_id,
            "company_name": bo_name,
            "credit_code": bo_code,
            "legal_name": str(q.get("brand_owner_legal") or "").strip(),
            "fragments": bo_frags,
        }

    # Tier 3: Factory (if supplied/known)
    fac_name = str(q.get("factory") or "").strip()
    if fac_name:
        fac_id = _entity_id_for("", fac_name)
        db.upsert_entity(
            entity_id=fac_id,
            credit_code="",
            company_name=fac_name,
            source="factory_record",
        )
        db.link_shop_entity(
            platform=platform_display,
            shop_key=shop_key,
            entity_id=fac_id,
            role="factory",
            evidence_type="factory_clue",
            evidence_level=3,
            confidence="生产工厂线索",
            source_url=str(q.get("source_url") or ""),
        )
        fac_frags = (
            [{"value": str(q["factory_phone"]).strip(), "source": "imported_factory"}]
            if str(q.get("factory_phone") or "").strip()
            else []
        )
        tier_payload["factory"] = {
            "entity_id": fac_id,
            "company_name": fac_name,
            "credit_code": "",
            "fragments": fac_frags,
            "emails": [q["factory_email"]] if q.get("factory_email") else [],
        }

    return tier_payload


def _default_waterfall_factory(db):
    return ContactWaterfallEngine(
        db=db,
        riskbird_collector=RiskbirdLaneCollector(wait_after_open=3.5, fetch_detail=True),
        qcc_collector=QccLaneCollector(wait_after_open=6.0),
        baidu_collector=BaiduPublicHuntCollector(wait_after_open=4.0),
        web_collector=StaticWebCollector(),
    )


def _load_import_file(path):
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    if p.suffix.lower() == ".json":
        return json.loads(text)
    return text


async def run_category_async(
    category,
    job_dir,
    platforms=None,
    top=15,
    target_formal=None,
    cache_db_path=None,
    exclude_electric=None,
    custom_queries=None,
    import_files=None,
    resume=False,
    use_discovered_cache=False,
    skip_license_open=False,
    allow_unverified_guess=False,
    skip_waterfall=False,
    legacy_workbook=False,
    full_workbook=False,
    output_workbook=None,
    providers_override=None,
    waterfall_factory=None,
):
    """Run the full async multi-platform streaming discovery -> waterfall -> rollup -> workbook pipeline."""
    job_path = ensure_job_dir(job_dir)
    selected_platforms = list(platforms or ["taobao", "tmall", "douyin", "pinduoduo"])
    plan = plan_category(
        category=category,
        platforms=selected_platforms,
        exclude_electric=exclude_electric,
        custom_queries=custom_queries,
    )
    job_id = f"{category}:{plan['rule_fingerprint'][:12]}"
    job_config = {
        **plan,
        "job_id": job_id,
        "max_candidate_shops": int(top),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    write_json(job_path / "job.json", job_config)

    db_file = Path(cache_db_path) if cache_db_path else (job_path / "merchants_cache.db")
    db = MerchantCacheDB(db_file)
    try:
        db.upsert_job(
            job_id=job_id,
            category=category,
            mode="category_discovery",
            rule_fingerprint=plan["rule_fingerprint"],
            config=job_config,
            status="running",
        )
        if resume:
            for gate in db.list_pending_gates(job_id):
                db.resolve_gate(gate["gate_id"])

        provider_lanes = _collapse_provider_lanes(selected_platforms)
        import_map = {normalize_platform(k): v for k, v in (import_files or {}).items()}
        waterfall_queue = asyncio.Queue()
        waterfall_engine = (waterfall_factory or _default_waterfall_factory)(db)
        stats = {"cache_hits": 0, "waterfall_runs": 0, "platform_statuses": {}}
        seen_shops = set()

        async def _enqueue_shop_for_waterfall(platform_display, shop_key, shop_name, audit_row, qual, priority=3):
            shop_uid = (platform_display, shop_key)
            if shop_uid in seen_shops:
                return
            seen_shops.add(shop_uid)

            qual_status = (
                qual.status if isinstance(qual, QualificationRecord)
                else (qual.get("status", "") if isinstance(qual, dict) else "")
            )
            eff_shop_type = str(audit_row.get("shop_type") or "")
            if qual_status == "individual_c_store":
                eff_shop_type = "淘宝个人C店（无企业亮照）"
                audit_row["shop_type"] = eff_shop_type

            db.upsert_shop(
                platform=platform_display,
                shop_key=shop_key,
                shop_name=shop_name,
                shop_url=str(audit_row.get("shop_url") or ""),
                brand=str(audit_row.get("brand") or ""),
                shop_type=eff_shop_type,
                metrics={
                    "target_spu": int(audit_row.get("target_spu", 0) or 0),
                    "exact_shop_spu_seen": int(audit_row.get("exact_shop_spu_seen", 0) or 0),
                    "target_share": float(audit_row.get("target_share", 0.0) or 0.0),
                    "passes_minimum": bool(audit_row.get("passes_minimum", True)),
                    "match_grade": str(audit_row.get("match_grade") or "达标"),
                    "sales_value": audit_row.get("sales_value"),
                    "sales_metric_label": str(audit_row.get("sales_metric_label") or ""),
                },
                purity_grade=str(audit_row.get("match_grade") or "达标"),
                rule_fingerprint=plan["rule_fingerprint"],
                status="ok",
            )
            tiers = _persist_qualification_entities(db, platform_display, shop_key, qual, shop_name=shop_name)
            if audit_row.get("passes_minimum", True) and not skip_waterfall:
                if tiers.get("license_entity"):
                    await waterfall_queue.put({
                        "platform": platform_display,
                        "shop_key": shop_key,
                        "shop_name": shop_name,
                        "brand": str(audit_row.get("brand") or ""),
                        "priority": priority,
                        **tiers,
                    })
                elif allow_unverified_guess and qual_status != "individual_c_store" and providers_override is None:
                    # Only when explicitly opted in via --allow-unverified-guess (never default, never for personal C-stores)
                    await waterfall_queue.put({
                        "platform": platform_display,
                        "shop_key": shop_key,
                        "shop_name": shop_name,
                        "brand": str(audit_row.get("brand") or ""),
                        "priority": priority,
                        "needs_candidate_discovery": True,
                    })

        async def _run_platform_lane(lane_name):
            if providers_override and lane_name in providers_override:
                provider = providers_override[lane_name]
            elif lane_name in {"taobao", "tmall", "taobao_tmall"}:
                provider = get_provider(
                    lane_name,
                    open_wait_seconds=5.5,
                    interval_seconds=12.0,
                    sort_by="sale-desc",
                    use_discovered_cache=bool(use_discovered_cache or resume),
                )
            else:
                provider = get_provider(lane_name)
            session = domain_session(job_id, lane_name)
            import_path = import_map.get(lane_name)

            # Track 2: Zero-risk local file import
            if import_path:
                raw_rows = _load_import_file(import_path)
                imported = provider.import_records(raw_rows, plan)
                if isinstance(imported, dict):
                    candidates = imported.get("candidates") or []
                    quals_list = imported.get("qualifications") or []
                elif isinstance(imported, tuple) and len(imported) == 2:
                    candidates, quals_list = imported
                else:
                    candidates, quals_list = imported, []
                qual_by_key = {
                    (q.shop_key if isinstance(q, QualificationRecord) else q.get("shop_key", "")): q
                    for q in (quals_list or [])
                }
                for idx, cand in enumerate(candidates[:top], 1):
                    plat_display = _display_platform(cand.platform or lane_name)
                    s_key = cand.shop_key or make_shop_key(lane_name, shop_id=cand.shop_id, shop_name=cand.shop_name)
                    inferred_brand = _infer_brand_from_shop(cand.shop_name, cand.brand)
                    print(
                        f"[{lane_name}] ({idx}/{min(len(candidates), top)}) auditing {cand.shop_name} "
                        f"sales>={cand.sales_lower_bound or 0}",
                        file=sys.stderr,
                        flush=True,
                    )
                    audit_row = {
                        "platform": plat_display,
                        "shop_key": s_key,
                        "shop_name": cand.shop_name,
                        "shop_url": cand.shop_url,
                        "brand": cand.brand,
                        "shop_type": cand.shop_type or f"{plat_display}店",
                        "target_spu": max(cand.discovered_target_spu or plan["min_spu"], plan["min_spu"]),
                        "exact_shop_spu_seen": max(len(cand.items) or plan["min_spu"], plan["min_spu"]),
                        "target_share": 1.0,
                        "passes_minimum": True,
                        "match_grade": "达标",
                        "sales_value": cand.sales_lower_bound,
                        "sales_metric_label": cand.sales_metric_label or provider.capability.sales_metric_label,
                    }
                    await _enqueue_shop_for_waterfall(
                        plat_display, s_key, cand.shop_name, audit_row, qual_by_key.get(s_key), priority=min(idx, 3)
                    )
                stats["platform_statuses"][lane_name] = f"imported:{len(candidates[:top])}"
                return

            if not provider.capability.implemented or not provider.capability.supports_discovery:
                stats["platform_statuses"][lane_name] = "stub_skipped"
                return

            try:
                candidates = await provider.discover(plan, max_shops=top, session=session, db=db, job_id=job_id)
                formal_found = 0
                qual_slider_tripped = bool(skip_license_open)
                if qual_slider_tripped:
                    db.enqueue_gate(
                        job_id=job_id,
                        site=f"{lane_name}_qualification",
                        action="captcha",
                        reason="QUALIFICATION_SLIDER_SKIPPED",
                        target_ref=category,
                        message="已启用防风控资质跳过策略（避免触发天猫 liangzhao.htm 滑块风控），主体与电话由四泳道公开候选通道补齐；正式主体待人工核验。",
                    )
                for idx, cand in enumerate(candidates[:top], 1):
                    if target_formal and formal_found >= int(target_formal):
                        print(f"[{lane_name}] reached target_formal={target_formal}, stopping audit loop", file=sys.stderr, flush=True)
                        break
                    plat_display = _display_platform(cand.platform or lane_name)
                    s_key = cand.shop_key or make_shop_key(lane_name, shop_id=cand.shop_id, shop_name=cand.shop_name)
                    inferred_brand = _infer_brand_from_shop(cand.shop_name, cand.brand)
                    print(
                        f"[{lane_name}] ({idx}/{min(len(candidates), top)}) auditing {cand.shop_name} "
                        f"sales>={cand.sales_lower_bound or 0}",
                        file=sys.stderr,
                        flush=True,
                    )

                    cached_shop = db.get_shop(plat_display, s_key, rule_fingerprint=plan["rule_fingerprint"])
                    if cached_shop is not None and cached_shop.get("status") == "ok":
                        stats["cache_hits"] += 1
                        audit_row = {
                            "platform": plat_display,
                            "shop_key": s_key,
                            "shop_name": cached_shop["shop_name"],
                            "shop_url": cached_shop["shop_url"],
                            "brand": cached_shop["brand"] or inferred_brand,
                            "shop_type": cached_shop["shop_type"],
                            **(cached_shop.get("metrics") or {}),
                        }
                        print(
                            f"  -> [cache hit] target_spu={audit_row.get('target_spu')}/{audit_row.get('exact_shop_spu_seen')} "
                            f"pass={audit_row.get('passes_minimum')}",
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        audit_row = await provider.audit_shop(cand, plan, session=session, db=db, job_id=job_id)
                        audit_row["platform"] = _display_platform(audit_row.get("platform") or plat_display)
                        audit_row["brand"] = _infer_brand_from_shop(cand.shop_name, audit_row.get("brand") or inferred_brand)
                        if not audit_row.get("sales_value") and cand.sales_lower_bound:
                            audit_row["sales_value"] = cand.sales_lower_bound
                        print(
                            f"  -> purity: target_spu={audit_row.get('target_spu')}/{audit_row.get('exact_shop_spu_seen')} "
                            f"grade={audit_row.get('match_grade')} pass={audit_row.get('passes_minimum')}",
                            file=sys.stderr,
                            flush=True,
                        )

                    qual = None
                    if audit_row.get("passes_minimum", True):
                        formal_found += 1
                        if qual_slider_tripped:
                            qual = QualificationRecord(
                                platform=cand.platform,
                                shop_key=s_key,
                                shop_name=cand.shop_name,
                                status="risk_control",
                                evidence_type="platform_qualification",
                                source_url=cand.shop_url,
                            )
                            print("  -> license: skipped (Tmall liangzhao slider circuit open, candidate waterfall queued)", file=sys.stderr, flush=True)
                        else:
                            try:
                                qual = await provider.fetch_qualification(cand, session=session, db=db, job_id=job_id)
                                print(
                                    f"  -> license: status={getattr(qual, 'status', '')} "
                                    f"company={getattr(qual, 'company_name', '') or '-'}",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            except ProviderGateError as q_exc:
                                q_gate = getattr(q_exc, "gate", None)
                                qual_slider_tripped = True
                                db.enqueue_gate(
                                    job_id=job_id,
                                    site=f"{lane_name}_qualification",
                                    action=getattr(q_gate, "action", "captcha"),
                                    reason=getattr(q_gate, "reason", "QUALIFICATION_GATE"),
                                    target_ref=cand.shop_name,
                                    source_url=getattr(q_gate, "source_url", cand.shop_url),
                                    message=f"天猫资质页触发滑块验证({cand.shop_name})，已自动开启资质熔断保护避免高频触碰风控，并转入四泳道候选主体查联；如需确认营业执照，请人工过滑块后核对。",
                                )
                                qual = QualificationRecord(
                                    platform=cand.platform,
                                    shop_key=s_key,
                                    shop_name=cand.shop_name,
                                    status="risk_control",
                                    evidence_type="platform_qualification",
                                    source_url=cand.shop_url,
                                )

                    await _enqueue_shop_for_waterfall(
                        audit_row["platform"], s_key, cand.shop_name, audit_row, qual, priority=min(formal_found or idx, 3)
                    )
                stats["platform_statuses"][lane_name] = f"ok:{formal_found}/{min(len(candidates), top)}"
            except ProviderGateError as exc:
                gate = getattr(exc, "gate", None)
                stats["platform_statuses"][lane_name] = f"gated:{getattr(gate, 'reason', str(exc))}"
                # Ensure gate is persisted if provider didn't already enqueue it
                existing_sites = {g["site"] for g in db.list_pending_gates(job_id)}
                site = getattr(gate, "site", lane_name)
                if site not in existing_sites:
                    db.enqueue_gate(
                        job_id=job_id,
                        site=site,
                        action=getattr(gate, "action", "login"),
                        reason=getattr(gate, "reason", "GATE_BLOCKED"),
                        target_ref=getattr(gate, "target_ref", ""),
                        source_url=getattr(gate, "source_url", ""),
                        message=getattr(gate, "message", str(exc)),
                    )

        async def _waterfall_consumer():
            while True:
                item = await waterfall_queue.get()
                if item is None:
                    waterfall_queue.task_done()
                    break
                try:
                    if item.get("needs_candidate_discovery"):
                        sname = item.get("shop_name", "")
                        brand = item.get("brand", "")
                        cand_sess = domain_session(job_id, "baidu-cand")
                        print(f"[candidate-resolve] resolving company for {sname} (brand={brand})", file=sys.stderr, flush=True)
                        res = await resolve_company_by_shop_or_brand(
                            sname, brand=brand, session=cand_sess, db=db, job_id=job_id
                        )
                        cand_names = res.get("candidates") or []
                        if not cand_names:
                            print(f"  -> no company candidate found via Baidu for {sname}", file=sys.stderr, flush=True)
                            continue
                        top_company = cand_names[0]
                        cand_eid = _entity_id_for("", top_company)
                        db.upsert_entity(
                            entity_id=cand_eid,
                            credit_code="",
                            company_name=top_company,
                            source="baidu_candidate_search",
                            raw={"all_candidates": cand_names, "source_url": res.get("source_url", "")},
                        )
                        db.link_shop_entity(
                            platform=item["platform"],
                            shop_key=item["shop_key"],
                            entity_id=cand_eid,
                            role="candidate",
                            evidence_type="public_search_candidate",
                            evidence_level=4,
                            confidence="待核验（公开检索候选，非平台执照）",
                            source_url=res.get("source_url", ""),
                        )
                        print(f"  -> candidate={top_company} (all={cand_names[:3]}), hunting 4 lanes...", file=sys.stderr, flush=True)
                        cand_entity = {"entity_id": cand_eid, "company_name": top_company, "credit_code": ""}
                        wf_single = await waterfall_engine.hunt_entity(
                            cand_entity, job_id, role="candidate", priority=item.get("priority", 3)
                        )
                        # Enrich entity record if Riskbird/QCC detail returned credit_code/legal/address
                        detail_obj = (wf_single.get("reconciled") or {})
                        stats["waterfall_runs"] += 1
                        if wf_single.get("cache_hit"):
                            stats["cache_hits"] += 1
                        print(
                            f"  -> candidate waterfall done: company={top_company} contacts={len(wf_single.get('contacts') or [])} "
                            f"lanes={wf_single.get('lane_statuses')}",
                            file=sys.stderr,
                            flush=True,
                        )
                        continue

                    print(f"[waterfall] hunting {item.get('shop_name')} ({(item.get('license_entity') or {}).get('company_name', '')})", file=sys.stderr, flush=True)
                    wf_res = await waterfall_engine.run_three_tier_waterfall(item, job_id)
                    stats["waterfall_runs"] += 1
                    print(
                        f"  -> waterfall done: contacts={len(wf_res.get('all_contacts') or [])} "
                        f"t1={wf_res.get('tier1', {}).get('lane_statuses')}",
                        file=sys.stderr,
                        flush=True,
                    )
                    for tier_key in ("tier1", "tier2", "tier3"):
                        tier_val = wf_res.get(tier_key)
                        if isinstance(tier_val, dict) and tier_val.get("cache_hit"):
                            stats["cache_hits"] += 1
                except Exception as exc:
                    print(f"[waterfall] error on {item.get('shop_name')}: {exc}", file=sys.stderr, flush=True)
                finally:
                    waterfall_queue.task_done()

        consumer_task = asyncio.create_task(_waterfall_consumer())
        lane_tasks = [asyncio.create_task(_run_platform_lane(lane)) for lane in provider_lanes]
        await asyncio.gather(*lane_tasks)
        await waterfall_queue.put(None)
        await waterfall_queue.join()
        await consumer_task

        # Rollup & Workbook Generation + Independent Verification
        evidence = load_job_evidence(job_path, db_path=db_file)
        groups = rollup_merchants(
            evidence["shops"],
            evidence["entities_by_id"],
            evidence["links_by_shop"],
            evidence["contacts_by_entity"],
            pending_gates=evidence["pending_gates"],
        )

        if legacy_workbook:
            wb_path = build_legacy_workbook(job_path, output=output_workbook)
            verify_res = verify_legacy_workbook(job_path, wb_path)
        else:
            wb_layout = "full" if full_workbook else "compact"
            wb_path = build_v2_workbook(job_path, output=output_workbook, db_path=db_file, layout=wb_layout)
            verify_res = verify_v2_workbook(job_path, wb_path, db_path=db_file)

        pending_gates = db.list_pending_gates(job_id)
        callable_ab = sum(
            1
            for g in groups
            if any(
                c.get("confidence_grade") in {"A", "B"} and not c.get("is_agency_suspect")
                for c in (g.get("best_contacts") or [])
            )
        )
        final_status = "completed_with_gates" if pending_gates else "completed"
        db.upsert_job(
            job_id=job_id,
            category=category,
            mode="category_discovery",
            rule_fingerprint=plan["rule_fingerprint"],
            config=job_config,
            status=final_status,
        )

        summary = {
            "ok": True,
            "mode": "v2_omni_channel" if not legacy_workbook else "legacy_6sheet",
            "status": final_status,
            "job_id": job_id,
            "category": category,
            "platforms": provider_lanes,
            "platform_statuses": stats["platform_statuses"],
            "formal_shops": len(evidence["shops"]),
            "merchant_groups": len(groups),
            "callable_ab_groups": callable_ab,
            "cache_hits": stats["cache_hits"],
            "waterfall_runs": stats["waterfall_runs"],
            "workbook": str(wb_path),
            "verified": bool(verify_res.get("ok")),
            "pending_gates": pending_gates,
            "resume_command": (
                f'python -X utf8 scripts/run_category.py "{category}" --job-dir "{job_path}" --resume'
                if pending_gates
                else ""
            ),
        }
        write_json(job_path / "run_summary.json", summary)
        return summary
    finally:
        db.close()


def _parse_import_args(items):
    mapping = {}
    for entry in items or []:
        if "=" not in entry:
            raise ValueError(f"INVALID_IMPORT_ARG: expected platform=path, got '{entry}'")
        plat, path = entry.split("=", 1)
        mapping[normalize_platform(plat)] = path.strip()
    return mapping


def main():
    parser = argparse.ArgumentParser(description="全网类目招商与 TOP 商家建联一键引擎 (v2.0)")
    parser.add_argument("category", help="类目关键词，例如：按摩梳、泡脚桶、磁吸充电宝")
    parser.add_argument(
        "--platforms",
        default="taobao,tmall,douyin,pinduoduo",
        help="逗号分隔的目标平台（支持 taobao,tmall,douyin,pdd,1688,xhs）",
    )
    parser.add_argument("--top", type=int, default=15, help="每个平台最多审计的候选商家数（默认 15）")
    parser.add_argument("--target-formal", type=int, default=None, help="达标正式商家满该数量即提前停止继续审计")
    parser.add_argument("--use-discovered-cache", action="store_true", help="直接复用 SQLite 内同规则指纹的已发现店铺池跳过重复搜索")
    parser.add_argument("--skip-license-open", action="store_true", help="（不推荐）跳过平台营业执照抓取；默认走 2026 gov-business-entities 官方无滑块亮照页")
    parser.add_argument("--allow-unverified-guess", action="store_true", help="（不推荐）无营业执照时允许按店名百度猜测候选公司，默认严禁猜测")
    parser.add_argument("--job-dir", help="任务输出目录（默认 work/<类目>）")
    parser.add_argument("--cache-db", help="本地 SQLite WAL 缓存库路径（默认任务目录内或 --shared-cache）")
    parser.add_argument("--shared-cache", action="store_true", help="使用跨任务共享缓存库 ~/.zhaoshang_cache/merchants.db")
    parser.add_argument("--query", action="append", dest="queries", help="附加自定义检索词（可重复）")
    parser.add_argument("--import-file", action="append", dest="import_files", help="平台本地导入文件，格式 platform=path")
    electric = parser.add_mutually_exclusive_group()
    electric.add_argument("--exclude-electric", action="store_true", help="排除电动/插电款")
    electric.add_argument("--include-electric", action="store_true", help="保留电动/插电款")
    parser.add_argument("--plan-only", action="store_true", help="仅生成类目规则计划并写入 job.json，不启动浏览器")
    parser.add_argument("--resume", action="store_true", help="人工处理门禁后断点续跑并复用 SQLite 缓存")
    parser.add_argument("--skip-waterfall", action="store_true", help="跳过联系瀑布流，仅做店铺发现与归并")
    parser.add_argument("--full-workbook", action="store_true", help="输出 8 表深度审计版 Excel（默认输出 2 表极简招商拨打版）")
    parser.add_argument("--legacy-workbook", action="store_true", help="输出旧版 6 表淘天招商表以保持兼容")
    parser.add_argument("--output", help="自定义输出 Excel 路径")
    args = parser.parse_args()

    safe_cat = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", args.category).strip("_") or "category"
    job_dir = Path(args.job_dir) if args.job_dir else (Path("work") / safe_cat)
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    exclude_electric = True if args.exclude_electric else (False if args.include_electric else None)

    if args.plan_only:
        job_path = ensure_job_dir(job_dir)
        plan = plan_category(
            category=args.category,
            platforms=platforms,
            exclude_electric=exclude_electric,
            custom_queries=args.queries,
        )
        job_config = {
            **plan,
            "max_candidate_shops": int(args.top),
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        write_json(job_path / "job.json", job_config)
        print(json.dumps({
            "ok": True,
            "mode": "plan_only",
            "category": args.category,
            "job_dir": str(job_path),
            "plan": plan,
        }, ensure_ascii=False, indent=2))
        return

    cache_db_path = (
        Path(args.cache_db)
        if args.cache_db
        else (default_cache_db_path() if args.shared_cache else (job_dir / "merchants_cache.db"))
    )
    import_files = _parse_import_args(args.import_files)
    summary = asyncio.run(
        run_category_async(
            category=args.category,
            job_dir=job_dir,
            platforms=platforms,
            top=args.top,
            target_formal=args.target_formal,
            cache_db_path=cache_db_path,
            exclude_electric=exclude_electric,
            custom_queries=args.queries,
            import_files=import_files,
            resume=args.resume,
            use_discovered_cache=args.use_discovered_cache,
            skip_license_open=args.skip_license_open,
            allow_unverified_guess=args.allow_unverified_guess,
            skip_waterfall=args.skip_waterfall,
            legacy_workbook=args.legacy_workbook,
            full_workbook=args.full_workbook,
            output_workbook=args.output,
        )
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
