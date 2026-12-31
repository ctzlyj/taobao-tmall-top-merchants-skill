"""3-Tier Async Contact Waterfall Engine with SQLite WAL caching.

Runs Riskbird, QCC, Baidu Public Hunt, and StaticWeb lanes concurrently per
entity with graceful per-lane degradation (quota exhausted, circuit open, or
human gate queued never blocks the remaining lanes). Reconciles all gathered
fragments via `public_phone_hunt` v2, persists observations & resolved contacts
into `MerchantCacheDB`, and escalates across:
  Tier 1: `license_holder`
  Tier 2: `brand_owner`
  Tier 3: `factory` / `legal_rep_affiliate`
"""

import asyncio
import hashlib
from datetime import datetime, timezone

try:
    from cn_identity import lookup_phone_geo
    from public_phone_hunt import (
        email_phone_hints,
        enrich_reconciled_contacts,
        normalize_fragment,
        reconcile,
    )
    from webcli_runtime import domain_session
except ImportError:  # pragma: no cover
    from scripts.cn_identity import lookup_phone_geo
    from scripts.public_phone_hunt import (
        email_phone_hints,
        enrich_reconciled_contacts,
        normalize_fragment,
        reconcile,
    )
    from scripts.webcli_runtime import domain_session


GRADE_RANK = {"A": 0, "B": 1, "C": 2, "D": 3}


def _entity_id(entity):
    explicit = str(entity.get("entity_id") or "").strip()
    if explicit:
        return explicit
    code = str(entity.get("credit_code") or "").strip().upper()
    if code:
        return code
    name = str(entity.get("company_name") or entity.get("company") or "").strip()
    return "ENT_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:16].upper()


def _has_callable_ab(contacts):
    return any(
        c.get("confidence_grade") in {"A", "B"} and not c.get("is_agency_suspect")
        for c in (contacts or [])
    )


def _best_grade(contacts):
    grades = [c.get("confidence_grade") for c in (contacts or []) if c.get("confidence_grade") in GRADE_RANK]
    if not grades:
        return ""
    return min(grades, key=lambda g: GRADE_RANK[g])


def _is_likely_shell(entity):
    if entity.get("is_shell"):
        return True
    year = entity.get("established_year")
    if year is None:
        raw_date = str(entity.get("established_date") or "").strip()
        if len(raw_date) >= 4 and raw_date[:4].isdigit():
            year = int(raw_date[:4])
    if isinstance(year, int):
        return (datetime.now(timezone.utc).year - year) <= 1
    return False


def _merge_unique(target, incoming):
    seen = {x.lower() for x in target}
    for item in incoming or []:
        cleaned = str(item or "").strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            target.append(cleaned)


class ContactWaterfallEngine:
    """Async multi-lane entity phone hunter and 3-tier shop waterfall orchestrator."""

    def __init__(
        self,
        db,
        riskbird_collector=None,
        qcc_collector=None,
        baidu_collector=None,
        web_collector=None,
        brand_tracer=None,
        factory_tracer=None,
    ):
        self.db = db
        self.riskbird_collector = riskbird_collector
        self.qcc_collector = qcc_collector
        self.baidu_collector = baidu_collector
        self.web_collector = web_collector
        self.brand_tracer = brand_tracer
        self.factory_tracer = factory_tracer

    async def hunt_entity(self, entity, job_id, role="license_holder", priority=3):
        entity_id = _entity_id(entity)
        company_name = str(entity.get("company_name") or entity.get("company") or "").strip()
        credit_code = str(entity.get("credit_code") or "").strip().upper()
        address = str(entity.get("address") or "").strip()
        legal_name = str(entity.get("legal_name") or "").strip()
        seed_emails = list(entity.get("emails") or [])

        # Check valid non-expired cache first
        cached_obs = self.db.get_phone_observations(entity_id)
        cached_contacts = self.db.get_resolved_contacts(entity_id)
        if cached_obs and cached_contacts:
            return {
                "entity_id": entity_id,
                "company_name": company_name,
                "credit_code": credit_code,
                "role": role,
                "cache_hit": True,
                "lane_calls": 0,
                "lane_statuses": {"cache": "hit"},
                "contacts": cached_contacts,
                "unresolved": [],
                "email_hints": [],
                "dropped": [],
                "trademarks": list(entity.get("trademarks") or []),
                "pending_gates": self.db.list_pending_gates(job_id),
            }

        # Launch all configured lanes concurrently
        lane_names = []
        coros = []
        if self.riskbird_collector is not None:
            lane_names.append("riskbird")
            coros.append(self.riskbird_collector.fetch(
                entity, domain_session(job_id, "riskbird"), self.db, job_id, priority=priority
            ))
        if self.qcc_collector is not None:
            lane_names.append("qcc")
            coros.append(self.qcc_collector.fetch(
                entity, domain_session(job_id, "qcc"), self.db, job_id
            ))
        if self.baidu_collector is not None:
            lane_names.append("baidu")
            coros.append(self.baidu_collector.fetch(
                entity, domain_session(job_id, "baidu"), self.db, job_id
            ))
        if self.web_collector is not None:
            lane_names.append("web")
            coros.append(self.web_collector.fetch(entity, emails=seed_emails))

        results = await asyncio.gather(*coros, return_exceptions=True) if coros else []

        lane_statuses = {}
        fragments = list(entity.get("fragments") or [])
        all_emails = list(seed_emails)
        qcc_prefixes = list(entity.get("qcc_prefixes") or [])
        contact_evidence = list(entity.get("contact_evidence") or [])
        trademarks = list(entity.get("trademarks") or [])
        shared_counts = []
        if entity.get("shared_entity_count") is not None:
            shared_counts.append(int(entity["shared_entity_count"]))

        for lane, res in zip(lane_names, results):
            if isinstance(res, Exception):
                lane_statuses[lane] = f"error:{type(res).__name__}"
                continue
            if not isinstance(res, dict):
                lane_statuses[lane] = "invalid_result"
                continue
            lane_statuses[lane] = str(res.get("status", "ok"))
            fragments.extend(res.get("fragments") or [])
            _merge_unique(all_emails, res.get("emails") or [])
            for pfx in res.get("phone_prefixes") or []:
                if pfx not in qcc_prefixes:
                    qcc_prefixes.append(pfx)
            contact_evidence.extend(res.get("contact_evidence") or [])
            for tm in res.get("trademarks") or []:
                if tm not in trademarks:
                    trademarks.append(tm)
            if res.get("shared_entity_count") is not None:
                shared_counts.append(int(res["shared_entity_count"]))
            # Enrich missing credit_code / legal_name / address from verified Riskbird detail or matched card
            detail = res.get("detail") if isinstance(res.get("detail"), dict) else {}
            matched = res.get("matched") if isinstance(res.get("matched"), dict) else {}
            if not credit_code and (detail.get("credit_code") or matched.get("credit_code")):
                credit_code = str(detail.get("credit_code") or matched.get("credit_code")).strip().upper()
            if not legal_name and detail.get("legal_name"):
                legal_name = str(detail["legal_name"]).strip()
            if not address and detail.get("address"):
                address = str(detail["address"]).strip()

        if company_name and (credit_code or legal_name or address):
            self.db.upsert_entity(
                entity_id=entity_id,
                credit_code=credit_code,
                company_name=company_name,
                legal_name=legal_name,
                address=address,
                trademarks=trademarks,
                source="waterfall_enriched",
            )

        # Follow-up StaticWeb pass if browser lanes discovered new corporate email domains
        new_emails = [em for em in all_emails if em.lower() not in {e.lower() for e in seed_emails}]
        if self.web_collector is not None and new_emails:
            new_domains = self.web_collector.derive_official_domains(new_emails)
            if new_domains:
                try:
                    followup = await self.web_collector.fetch(entity, emails=new_emails)
                    if isinstance(followup, dict):
                        fragments.extend(followup.get("fragments") or [])
                        _merge_unique(all_emails, followup.get("emails") or [])
                        contact_evidence.extend(followup.get("contact_evidence") or [])
                except Exception:
                    pass

        # Persist raw phone observations with offline geo metadata
        for frag in fragments:
            raw_val = str(frag.get("value", "") or "")
            if not raw_val:
                continue
            pattern = normalize_fragment(raw_val)
            geo = lookup_phone_geo(pattern) if "*" not in pattern else {"province": "", "city": "", "carrier": ""}
            self.db.record_phone_observation(
                entity_id=entity_id,
                raw_value=raw_val,
                normalized_pattern=pattern,
                source=str(frag.get("source") or "unknown"),
                source_url=str(frag.get("source_url") or ""),
                label=str(frag.get("label") or ""),
                shared_entity_count=frag.get("shared_entity_count"),
                geo_province=geo.get("province", ""),
                geo_city=geo.get("city", ""),
                carrier=geo.get("carrier", ""),
            )

        reconciled = reconcile(company_name, fragments, credit_code=credit_code)
        reconciled["email_hints"] = email_phone_hints(all_emails)
        enriched = enrich_reconciled_contacts(
            reconciled,
            address=address,
            emails=all_emails,
            role=role,
            contact_evidence=contact_evidence,
            shared_entity_count=max(shared_counts) if shared_counts else None,
            legal_name=legal_name,
            qcc_prefixes=qcc_prefixes,
        )

        # Persist resolved contacts
        saved_contacts = []
        for phone in enriched["phones"]:
            evidence_payload = {
                "sources": phone.get("sources", []),
                "labels": phone.get("labels", []),
                "fragments": phone.get("fragments", []),
                "geo_relation": phone.get("geo_relation", "unknown"),
                "phone_geo": phone.get("phone_geo", {}),
                "entity_region": phone.get("entity_region", {}),
                "matched_contact_evidence": phone.get("matched_contact_evidence", []),
            }
            self.db.save_resolved_contact(
                entity_id=entity_id,
                phone=phone["number"],
                role=role,
                status=phone["status"],
                confidence_grade=phone["confidence_grade"],
                is_agency_suspect=phone["is_agency_suspect"],
                agency_reasons=phone["agency_reasons"],
                contact_person=phone["contact_person"],
                contact_title=phone["contact_title"],
                opening_script=phone["opening_script"],
                evidence=evidence_payload,
            )
            saved_contacts.append({
                "entity_id": entity_id,
                "phone": phone["number"],
                "role": role,
                "role_label": phone["role_label"],
                "status": phone["status"],
                "confidence_grade": phone["confidence_grade"],
                "is_agency_suspect": phone["is_agency_suspect"],
                "agency_reasons": phone["agency_reasons"],
                "contact_person": phone["contact_person"],
                "contact_title": phone["contact_title"],
                "opening_script": phone["opening_script"],
                "evidence": evidence_payload,
            })

        return {
            "entity_id": entity_id,
            "company_name": company_name,
            "credit_code": credit_code,
            "role": role,
            "cache_hit": False,
            "lane_calls": len(lane_names),
            "lane_statuses": lane_statuses,
            "reconciled": enriched,
            "contacts": saved_contacts,
            "unresolved": enriched["unresolved"],
            "email_hints": enriched["email_hints"],
            "dropped": enriched["dropped"],
            "trademarks": trademarks,
            "pending_gates": self.db.list_pending_gates(job_id),
        }

    async def _resolve_candidate(self, explicit_entity, tracer, *args):
        if isinstance(explicit_entity, dict) and (
            explicit_entity.get("company_name") or explicit_entity.get("company")
        ):
            return explicit_entity
        if tracer is None:
            return None
        res = tracer(*args)
        if asyncio.iscoroutine(res):
            res = await res
        if isinstance(res, dict) and (res.get("company_name") or res.get("company")):
            return res
        return None

    async def run_three_tier_waterfall(self, shop_record, job_id):
        platform = str(shop_record.get("platform") or "unknown")
        shop_key = str(shop_record.get("shop_key") or "")
        priority = int(shop_record.get("priority", 3))
        license_entity = shop_record.get("license_entity") or shop_record.get("entity") or {}

        # Tier 1: license_holder
        tier1 = await self.hunt_entity(license_entity, job_id, role="license_holder", priority=priority)
        if shop_key:
            self.db.link_shop_entity(
                platform, shop_key, tier1["entity_id"], role="license_holder",
                evidence_type="license", evidence_level=1,
            )

        all_contacts = list(tier1["contacts"])
        tier2 = None
        tier3 = None

        # Tier 2: brand_owner (if no A/B callable phone, shell entity, or distinct brand candidate clues)
        need_tier2 = (
            not _has_callable_ab(all_contacts)
            or _is_likely_shell(license_entity)
            or bool(shop_record.get("brand_owner"))
            or bool(tier1.get("trademarks"))
        )
        if need_tier2:
            brand_entity = await self._resolve_candidate(
                shop_record.get("brand_owner"), self.brand_tracer, shop_record, tier1
            )
            if brand_entity and _entity_id(brand_entity) != tier1["entity_id"]:
                tier2 = await self.hunt_entity(brand_entity, job_id, role="brand_owner", priority=priority)
                if shop_key:
                    self.db.link_shop_entity(
                        platform, shop_key, tier2["entity_id"], role="brand_owner",
                        evidence_type="trademark_or_brand", evidence_level=2,
                    )
                all_contacts.extend(tier2["contacts"])

        # Tier 3: factory / legal_rep_affiliate (if Tier 1 + Tier 2 still yield no Grade A/B callable phone)
        if not _has_callable_ab(all_contacts):
            explicit_t3 = shop_record.get("factory") or shop_record.get("legal_rep_affiliate")
            t3_role = "factory" if shop_record.get("factory") else (
                "legal_rep_affiliate" if shop_record.get("legal_rep_affiliate") else "factory"
            )
            factory_entity = await self._resolve_candidate(
                explicit_t3, self.factory_tracer, shop_record, tier1, tier2
            )
            if factory_entity:
                t3_role = str(factory_entity.get("role") or t3_role)
                if t3_role not in {"factory", "legal_rep_affiliate"}:
                    t3_role = "factory"
                tier3_eid = _entity_id(factory_entity)
                seen_eids = {tier1["entity_id"]}
                if tier2:
                    seen_eids.add(tier2["entity_id"])
                if tier3_eid not in seen_eids:
                    tier3 = await self.hunt_entity(factory_entity, job_id, role=t3_role, priority=priority)
                    if shop_key:
                        self.db.link_shop_entity(
                            platform, shop_key, tier3["entity_id"], role=t3_role,
                            evidence_type="product_or_affiliate", evidence_level=3,
                        )
                    all_contacts.extend(tier3["contacts"])

        return {
            "platform": platform,
            "shop_key": shop_key,
            "job_id": job_id,
            "tiers": {
                "tier1_license_holder": tier1,
                "tier2_brand_owner": tier2,
                "tier3_factory_or_affiliate": tier3,
            },
            "has_callable_ab": _has_callable_ab(all_contacts),
            "best_grade": _best_grade(all_contacts),
            "all_contacts": all_contacts,
            "pending_gates": self.db.list_pending_gates(job_id),
        }
