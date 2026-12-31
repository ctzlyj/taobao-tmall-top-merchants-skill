"""Taobao & Tmall discovery, purity audit, and liangzhao.htm license provider.

Uses `webcli_runtime.abrowser_open` / `abrowser_eval` (injectable for offline tests),
reuses `common.make_search_script`, emits `GateEvent` on risk control / login gates
without bypassing, and caches shop & entity records in `MerchantCacheDB`.
"""

import asyncio
import random
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote, urljoin

import webcli_runtime
from category_planner import normalize_platform, score_shop_purity
from common import (
    RISK_TERMS,
    classify_item,
    clean_title,
    is_tmall_item,
    make_search_script,
    normalize,
    parse_sales_lower_bound,
)

from .base import (
    GateEvent,
    PlatformCapability,
    PlatformProvider,
    ProviderGateError,
    QualificationRecord,
    ShopCandidate,
    cache_qualification_if_db,
    coerce_input_rows,
    make_shop_key,
    parse_license_text,
    record_gate_if_db,
    split_shop_key,
    validate_and_enrich_qualification,
)


SALES_METRIC_LABEL = "淘宝/天猫付款人数展示下限（非月销）"

RISK_MARKERS = (
    "TAOBAO_RISK_CONTROL",
    "_____tmd__",
    "login.taobao.com",
    "请登录",
    "扫码登录",
    *RISK_TERMS,
)


GOV_BUSINESS_ENTITIES_URL = (
    "https://huodong.taobao.com/wow/tbiz/pegasus-project/gov-business-entities/home?sellerId={seller_id}"
)


def _qualification_link_script() -> str:
    return (
        "(async()=>{const riskText=document.body?document.body.innerText:'';"
        "const hiddenChallenge=Boolean(document.querySelector('iframe[src*=\"_____tmd__\"]'));"
        "if(hiddenChallenge||/验证码|访问被拒绝|滑动验证/.test(riskText)){return {blocked:true,url:'',sellerId:''}};"
        "const cfg=window.shop_config||{};"
        "let sellerId=String(cfg.userId||cfg.sellerId||'').replace(/\\D+/g,'');"
        "if(!sellerId){const hm=(document.documentElement?document.documentElement.innerHTML:'').match(/(?:sellerId|userId|seller_id|user_id)[\"'\\s:=]+(\\d{6,16})/);if(hm){sellerId=hm[1]}};"
        "if(!sellerId){const rUrls=(performance.getEntriesByType?performance.getEntriesByType('resource'):[]).map(function(e){return e.name||''});"
        "for(let i=rUrls.length-1;i>=0;i--){const rm=rUrls[i].match(/(?:sellerId|userId)=(\\d{6,16})/);if(rm){sellerId=rm[1];break}}};"
        "const exactTriggers=Array.from(document.querySelectorAll('a,button,span,div'))"
        ".filter(function(node){return (node.textContent||'').trim()==='查看资质'});"
        "const trigger=exactTriggers.length?exactTriggers[exactTriggers.length-1]"
        ":Array.from(document.querySelectorAll('a,button,span,div')).find(function(node){return (node.textContent||'').trim().includes('查看资质')});"
        "if(trigger){['pointerenter','mouseover','mouseenter'].forEach(function(name){trigger.dispatchEvent(new MouseEvent(name,{bubbles:true}))});"
        "await new Promise(function(resolve){setTimeout(resolve,800)})};"
        "const links=Array.from(document.querySelectorAll('a'));"
        "const aTarget=links.find(function(link){const text=(link.textContent||'').trim();const href=link.href||'';"
        "return text.includes('查看商家公示信息')||href.includes('gov-business-entities')||href.includes('liangzhao.htm')});"
        "if(aTarget&&(aTarget.href||aTarget.getAttribute('href'))){return {blocked:false,url:aTarget.href||aTarget.getAttribute('href')||'',sellerId:sellerId}};"
        "const divTargets=Array.from(document.querySelectorAll('div,span,button,a'))"
        ".filter(function(el){return (el.textContent||'').trim()==='查看商家公示信息'});"
        "const divTarget=divTargets.length?divTargets[divTargets.length-1]:null;"
        "let opened='';"
        "if(divTarget){const origOpen=window.open;window.open=function(u){opened=String(u||'');return null};"
        "try{divTarget.click()}finally{window.open=origOpen}};"
        "return {blocked:false,url:opened,sellerId:sellerId}})()"
    )


def _qualification_page_script() -> str:
    return (
        "(()=>{const text=document.body?document.body.innerText:'';"
        "const hiddenChallenge=Boolean(document.querySelector('iframe[src*=\"_____tmd__\"]'));"
        "const blocked=hiddenChallenge||/验证码|访问被拒绝|滑动验证/.test(text);"
        "const relevant=/企业名称|企业注册号|统一社会信用代码|店铺经营主体|营业执照信息公示/.test(text);"
        "return {url:location.href,blocked:blocked,relevant:relevant,text:text}})()"
    )


def _detect_gate_reason(text: Any) -> Optional[str]:
    blob = str(text or "")
    for marker in RISK_MARKERS:
        if marker in blob:
            return marker
    return None


def _item_platform(item: Dict[str, Any]) -> str:
    return "tmall" if is_tmall_item(item) else "taobao"


class TaobaoTmallProvider(PlatformProvider):
    """Provider supporting Taobao, Tmall, or unified Taobao/Tmall discovery."""

    def __init__(
        self,
        platform_filter: str = "taobao_tmall",
        open_fn: Optional[Callable[..., Any]] = None,
        eval_fn: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], Any]] = None,
        pages: int = 2,
        audit_pages: int = 1,
        interval_seconds: float = 0.0,
        open_wait_seconds: float = 0.0,
        sort_by: str = "",
        use_discovered_cache: bool = False,
    ):
        norm = normalize_platform(platform_filter) or "taobao_tmall"
        if norm not in {"taobao", "tmall", "taobao_tmall"}:
            norm = "taobao_tmall"
        self.platform_filter = norm
        display = {"taobao": "淘宝", "tmall": "天猫", "taobao_tmall": "淘宝/天猫"}[norm]
        self.capability = PlatformCapability(
            platform=norm,
            display_name=display,
            implemented=True,
            supports_discovery=True,
            supports_audit=True,
            supports_qualification=True,
            supports_import=True,
            sales_metric_label=SALES_METRIC_LABEL,
            notes="复用 common.make_search_script 与 liangzhao.htm 公示资质解析，遇风控立即停止并入队人工验证。",
        )
        self._open_fn = open_fn or webcli_runtime.abrowser_open
        self._eval_fn = eval_fn or webcli_runtime.abrowser_eval
        self._sleep_fn = sleep_fn or asyncio.sleep
        self.pages = max(1, int(pages))
        self.audit_pages = max(1, int(audit_pages))
        self.interval_seconds = max(0.0, float(interval_seconds))
        self.open_wait_seconds = max(0.0, float(open_wait_seconds))
        self.sort_by = str(sort_by or "").strip()
        self.use_discovered_cache = bool(use_discovered_cache)

    def _session(self, session: Optional[str], job_id: str) -> str:
        return session or webcli_runtime.domain_session(job_id or "default", "taobao")

    def _raise_gate(self, db: Any, job_id: str, reason: str, target_ref: str = "", source_url: str = "", message: str = ""):
        event = GateEvent(
            site="taobao",
            reason=reason,
            action="manual_verify",
            job_id=job_id,
            target_ref=target_ref,
            source_url=source_url,
            message=message or f"淘宝/天猫触发风控或登录拦截（{reason}），已停止自动操作，请人工完成验证后重试。",
        )
        record_gate_if_db(db, event)
        raise ProviderGateError(event)

    def _select_queries(self, plan: Dict[str, Any]) -> List[str]:
        pq = plan.get("platform_queries") or {}
        if self.platform_filter in pq and pq[self.platform_filter]:
            return list(pq[self.platform_filter])
        merged: List[str] = []
        seen = set()
        for key in ("taobao", "tmall", "taobao_tmall"):
            for q in pq.get(key) or []:
                if q not in seen:
                    seen.add(q)
                    merged.append(q)
        return merged or list(plan.get("queries") or [plan.get("category", "")])

    def _matches_filter(self, item_platform: str) -> bool:
        if self.platform_filter == "taobao_tmall":
            return True
        return item_platform == self.platform_filter

    async def _search_query(
        self, session: str, query: str, db: Any, job_id: str, sort_by: str = "", pages: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        search_url = f"https://s.taobao.com/search?q={quote(query)}"
        if sort_by:
            search_url += f"&sort={quote(sort_by)}"
        effective_pages = max(1, int(pages)) if pages is not None else self.pages
        try:
            await self._open_fn(session, search_url)
            wait_open = self.open_wait_seconds if self.open_wait_seconds > 0 else self.interval_seconds
            if wait_open > 0:
                await self._sleep_fn(wait_open)
            result = await self._eval_fn(session, make_search_script(query, effective_pages))
            if self.open_wait_seconds > 0 and self.interval_seconds > 0:
                jittered = self.interval_seconds * random.uniform(0.85, 1.25)
                await self._sleep_fn(jittered)
        except ProviderGateError:
            raise
        except Exception as exc:
            reason = _detect_gate_reason(str(exc))
            if reason:
                self._raise_gate(db, job_id, reason, target_ref=query, source_url=search_url, message=str(exc))
            raise
        if isinstance(result, dict) and result.get("blocked"):
            self._raise_gate(db, job_id, "blocked", target_ref=query, source_url=search_url)
        return list(result) if isinstance(result, list) else []

    async def discover(
        self,
        plan: Dict[str, Any],
        max_shops: int = 30,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> List[ShopCandidate]:
        rule_fp = plan.get("rule_fingerprint", "")
        if self.use_discovered_cache and db is not None and rule_fp:
            cached_rows = db.conn.execute(
                "SELECT platform, shop_key, shop_name, shop_url, shop_type, metrics_json, status FROM shops "
                "WHERE rule_fingerprint=? AND platform IN ('taobao','tmall','淘宝','天猫')",
                (rule_fp,),
            ).fetchall()
            if cached_rows:
                import json as _json
                import re as _re
                excluded_pats = [p for p in (plan.get("excluded_shop_patterns") or []) if p]
                excluded_re = _re.compile("|".join(f"(?:{p})" for p in excluded_pats), _re.I) if excluded_pats else None
                dedup = {}
                for row in cached_rows:
                    sname = row["shop_name"]
                    if excluded_re and excluded_re.search(sname):
                        continue
                    plat_norm = "tmall" if row["platform"] in {"tmall", "天猫"} else "taobao"
                    if not self._matches_filter(plat_norm):
                        continue
                    m = _json.loads(row["metrics_json"] or "{}")
                    sales_val = m.get("sales_lower_bound") or m.get("sales_value") or 0
                    spu_val = m.get("discovered_target_spu") or m.get("target_spu") or 0
                    uid = row["shop_key"].split("id:")[-1] if "id:" in str(row["shop_key"]) else ""
                    skey = make_shop_key(plat_norm, shop_id=uid, shop_name=sname)
                    prev = dedup.get(skey)
                    if prev is None or sales_val > (prev.sales_lower_bound or 0):
                        dedup[skey] = ShopCandidate(
                            platform=plat_norm,
                            shop_key=skey,
                            shop_name=sname,
                            shop_id=uid,
                            shop_url=row["shop_url"] or "",
                            shop_type=row["shop_type"] or ("天猫店" if plat_norm == "tmall" else "淘宝店"),
                            user_id=uid,
                            sales_metric_label=SALES_METRIC_LABEL,
                            sales_lower_bound=sales_val or None,
                            discovered_target_spu=spu_val,
                            source="sqlite_discovered_cache",
                        )
                cached_cands = sorted(
                    dedup.values(),
                    key=lambda c: (-(c.sales_lower_bound or 0), -c.discovered_target_spu, c.shop_name),
                )
                if cached_cands:
                    return cached_cands[:max_shops]

        sess = self._session(session, job_id)
        queries = self._select_queries(plan)
        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {
                "platform": "",
                "shop_name": "",
                "shop_url": "",
                "user_id": "",
                "items": {},
                "queries": set(),
            }
        )
        excluded_pats = [p for p in (plan.get("excluded_shop_patterns") or []) if p]
        import re as _re
        excluded_re = _re.compile("|".join(f"(?:{p})" for p in excluded_pats), _re.I) if excluded_pats else None
        for query in queries:
            rows = await self._search_query(sess, query, db, job_id, sort_by=self.sort_by)
            for raw_item in rows:
                if not isinstance(raw_item, dict):
                    continue
                shop_name = clean_title(raw_item.get("shop") or raw_item.get("shop_name") or "")
                title = clean_title(raw_item.get("title") or "")
                if not shop_name or not title:
                    continue
                if excluded_re and excluded_re.search(shop_name):
                    continue
                item_platform = _item_platform(raw_item)
                if not self._matches_filter(item_platform):
                    continue
                cls = classify_item(title, plan)
                if not cls["relevant"]:
                    continue
                user_id = str(raw_item.get("user_id") or "").strip()
                shop_key = make_shop_key(item_platform, shop_id=user_id, shop_name=shop_name)
                bucket = buckets[shop_key]
                bucket["platform"] = item_platform
                bucket["shop_name"] = shop_name
                bucket["shop_url"] = bucket["shop_url"] or str(raw_item.get("shop_url") or "")
                bucket["user_id"] = bucket["user_id"] or user_id
                bucket["queries"].add(query)
                item_id = str(raw_item.get("item_id") or f"{normalize(title)}::{shop_key}")
                bucket["items"].setdefault(item_id, {**raw_item, "title": title, "item_id": item_id})

        candidates: List[ShopCandidate] = []
        rule_fp = plan.get("rule_fingerprint", "")
        for shop_key, bucket in buckets.items():
            items = list(bucket["items"].values())
            sales_sum = sum(parse_sales_lower_bound(x.get("sales")) or 0 for x in items)
            cand = ShopCandidate(
                platform=bucket["platform"],
                shop_key=shop_key,
                shop_name=bucket["shop_name"],
                shop_id=bucket["user_id"],
                shop_url=bucket["shop_url"],
                shop_type="天猫店" if bucket["platform"] == "tmall" else "淘宝店",
                user_id=bucket["user_id"],
                sales_metric_label=SALES_METRIC_LABEL,
                sales_lower_bound=sales_sum if sales_sum > 0 else None,
                discovered_target_spu=len(items),
                queries=sorted(bucket["queries"]),
                items=items,
                source="taobao_search",
            )
            candidates.append(cand)
            if db is not None:
                platform, key_part = split_shop_key(shop_key)
                db.upsert_shop(
                    platform=platform,
                    shop_key=key_part,
                    shop_name=cand.shop_name,
                    shop_url=cand.shop_url,
                    shop_type=cand.shop_type,
                    metrics={
                        "discovered_target_spu": cand.discovered_target_spu,
                        "sales_lower_bound": cand.sales_lower_bound,
                        "sales_metric_label": SALES_METRIC_LABEL,
                    },
                    rule_fingerprint=rule_fp,
                    status="discovered",
                )

        candidates.sort(
            key=lambda c: (-(c.sales_lower_bound or 0), -c.discovered_target_spu, -len(c.queries), c.shop_name)
        )
        return candidates[:max_shops]

    async def audit_shop(
        self,
        candidate: ShopCandidate,
        plan: Dict[str, Any],
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> Dict[str, Any]:
        rule_fp = plan.get("rule_fingerprint", "")
        platform, key_part = split_shop_key(candidate.shop_key)
        if db is not None:
            cached = db.get_shop(platform, key_part, rule_fingerprint=rule_fp)
            if cached and cached.get("status") == "audited" and cached.get("metrics", {}).get("purity"):
                purity = dict(cached["metrics"]["purity"])
                purity["from_cache"] = True
                return purity

        sess = self._session(session, job_id)
        rows = await self._search_query(sess, candidate.shop_name, db, job_id, pages=self.audit_pages)
        norm_target = normalize(candidate.shop_name)
        matched = [
            row for row in rows
            if isinstance(row, dict) and normalize(row.get("shop") or row.get("shop_name") or "") == norm_target
        ]
        purity = score_shop_purity(matched, plan, sales_metric_label=SALES_METRIC_LABEL)
        audited_sales = sum(parse_sales_lower_bound(x.get("sales")) or 0 for x in matched)
        purity["sales_value"] = audited_sales or candidate.sales_lower_bound or 0
        purity["shop_name"] = candidate.shop_name
        purity["shop_key"] = candidate.shop_key
        purity["platform"] = candidate.platform
        purity["shop_url"] = candidate.shop_url
        purity["brand"] = candidate.brand
        purity["shop_type"] = candidate.shop_type
        purity["from_cache"] = False

        if db is not None:
            db.upsert_shop(
                platform=platform,
                shop_key=key_part,
                shop_name=candidate.shop_name,
                shop_url=candidate.shop_url,
                brand=candidate.brand,
                shop_type=candidate.shop_type,
                metrics={"purity": purity, "sales_metric_label": SALES_METRIC_LABEL},
                purity_grade=purity["match_grade"],
                rule_fingerprint=rule_fp,
                status="audited",
            )
        return purity

    async def fetch_qualification(
        self,
        candidate: ShopCandidate,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> QualificationRecord:
        # Allow offline pre-captured qualification text
        raw_text = str(candidate.raw.get("qualification_text") or "").strip()
        if raw_text:
            parsed = parse_license_text(
                raw_text,
                source_url=candidate.raw.get("qualification_url") or candidate.shop_url,
                evidence_type="platform_qualification",
            )
            record = QualificationRecord(
                platform=candidate.platform,
                shop_key=candidate.shop_key,
                shop_name=candidate.shop_name,
                status=parsed["status"],
                evidence_type=parsed["evidence_type"],
                source_url=parsed["source_url"],
                company_name=parsed.get("company_name", ""),
                credit_code=parsed.get("credit_code", ""),
                legal_person=parsed.get("legal_person", ""),
                address=parsed.get("address", ""),
                brand=candidate.brand,
                raw=parsed,
            )
            validate_and_enrich_qualification(record)
            cache_qualification_if_db(db, record)
            return record

        sess = self._session(session, job_id)
        store_url = (
            f"https://store.taobao.com/category.htm?appUid={candidate.user_id}"
            if candidate.user_id
            else candidate.shop_url
        )
        if not store_url:
            return QualificationRecord(
                platform=candidate.platform,
                shop_key=candidate.shop_key,
                shop_name=candidate.shop_name,
                status="missing_shop_url",
                evidence_type="platform_qualification",
            )

        try:
            await self._open_fn(sess, store_url)
            if self.open_wait_seconds > 0:
                await self._sleep_fn(self.open_wait_seconds)
            link_res = await self._eval_fn(sess, _qualification_link_script())
        except ProviderGateError:
            raise
        except Exception as exc:
            reason = _detect_gate_reason(str(exc))
            if reason:
                self._raise_gate(db, job_id, reason, target_ref=candidate.shop_name, source_url=store_url, message=str(exc))
            raise

        if isinstance(link_res, dict) and link_res.get("blocked"):
            self._raise_gate(db, job_id, "risk_control", target_ref=candidate.shop_name, source_url=store_url)

        raw_link_url = str((link_res or {}).get("url") or "").strip() if isinstance(link_res, dict) else ""
        seller_id = str((link_res or {}).get("sellerId") or "").strip() if isinstance(link_res, dict) else ""
        if not seller_id and candidate.user_id and str(candidate.user_id).isdigit():
            seller_id = str(candidate.user_id)

        # Priority 1: Taobao/Tmall 2026 official gov-business-entities disclosure (zero slider, works for both Tmall & Taobao)
        if "gov-business-entities" in raw_link_url:
            qual_url = urljoin(store_url, raw_link_url)
        elif seller_id and seller_id.isdigit():
            qual_url = GOV_BUSINESS_ENTITIES_URL.format(seller_id=seller_id)
        else:
            qual_url = urljoin(store_url, raw_link_url) if raw_link_url else ""

        if not qual_url or qual_url == store_url:
            return QualificationRecord(
                platform=candidate.platform,
                shop_key=candidate.shop_key,
                shop_name=candidate.shop_name,
                status="not_found",
                evidence_type="platform_qualification",
                source_url=store_url,
            )

        try:
            await self._open_fn(sess, qual_url)
            if self.open_wait_seconds > 0:
                await self._sleep_fn(min(3.5, self.open_wait_seconds))
            page_res = await self._eval_fn(sess, _qualification_page_script())
        except ProviderGateError:
            raise
        except Exception as exc:
            reason = _detect_gate_reason(str(exc))
            if reason:
                self._raise_gate(db, job_id, reason, target_ref=candidate.shop_name, source_url=qual_url, message=str(exc))
            raise

        if isinstance(page_res, dict) and page_res.get("blocked"):
            self._raise_gate(db, job_id, "risk_control", target_ref=candidate.shop_name, source_url=qual_url)

        page_text = str((page_res or {}).get("text") or "") if isinstance(page_res, dict) else ""
        final_url = str((page_res or {}).get("url") or qual_url) if isinstance(page_res, dict) else qual_url
        parsed = parse_license_text(page_text, source_url=final_url, evidence_type="platform_qualification")
        record = QualificationRecord(
            platform=candidate.platform,
            shop_key=candidate.shop_key,
            shop_name=candidate.shop_name,
            status=parsed["status"],
            evidence_type=parsed["evidence_type"],
            source_url=parsed["source_url"],
            company_name=parsed.get("company_name", ""),
            credit_code=parsed.get("credit_code", ""),
            legal_person=parsed.get("legal_person", ""),
            address=parsed.get("address", ""),
            brand=candidate.brand,
            raw=parsed,
        )
        validate_and_enrich_qualification(record)
        cache_qualification_if_db(db, record)
        return record

    def import_records(self, rows: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
        candidates: List[ShopCandidate] = []
        qualifications: List[QualificationRecord] = []
        for entry in coerce_input_rows(rows):
            if isinstance(entry, str):
                shop_name = entry
                item_platform = "tmall" if "tmall.com" in entry.lower() else (
                    self.platform_filter if self.platform_filter != "taobao_tmall" else "taobao"
                )
                shop_key = make_shop_key(item_platform, shop_name=shop_name)
                candidates.append(
                    ShopCandidate(
                        platform=item_platform,
                        shop_key=shop_key,
                        shop_name=shop_name,
                        shop_url=entry if entry.startswith("http") else "",
                        sales_metric_label=SALES_METRIC_LABEL,
                        source="manual_import",
                    )
                )
                continue
            if not isinstance(entry, dict):
                continue
            shop_name = clean_title(entry.get("shop_name") or entry.get("shop") or "")
            raw_plat = normalize_platform(entry.get("platform") or "")
            item_platform = raw_plat if raw_plat in {"taobao", "tmall"} else (
                "tmall" if is_tmall_item(entry) else (
                    self.platform_filter if self.platform_filter != "taobao_tmall" else "taobao"
                )
            )
            user_id = str(entry.get("user_id") or entry.get("seller_id") or "").strip()
            shop_key = make_shop_key(item_platform, shop_id=user_id, shop_name=shop_name)
            cand = ShopCandidate(
                platform=item_platform,
                shop_key=shop_key,
                shop_name=shop_name or user_id,
                shop_id=user_id,
                shop_url=str(entry.get("shop_url") or ""),
                brand=str(entry.get("brand") or ""),
                shop_type=str(entry.get("shop_type") or ("天猫店" if item_platform == "tmall" else "淘宝店")),
                user_id=user_id,
                sales_metric_label=SALES_METRIC_LABEL,
                sales_lower_bound=parse_sales_lower_bound(entry.get("sales")),
                source="manual_import",
                raw=dict(entry),
            )
            candidates.append(cand)
            company = str(entry.get("company_name") or entry.get("license_entity") or "").strip()
            code = str(entry.get("credit_code") or "").strip()
            if company or code:
                qual = QualificationRecord(
                    platform=item_platform,
                    shop_key=shop_key,
                    shop_name=cand.shop_name,
                    status="verified" if (company and code) else "incomplete",
                    evidence_type=str(entry.get("evidence_type") or "imported_qualification"),
                    source_url=cand.shop_url,
                    company_name=company,
                    credit_code=code,
                    legal_person=str(entry.get("legal_person") or entry.get("legal") or ""),
                    address=str(entry.get("address") or ""),
                    brand=cand.brand,
                    raw=dict(entry),
                )
                validate_and_enrich_qualification(qual)
                qualifications.append(qual)
        return {"candidates": candidates, "qualifications": qualifications}
