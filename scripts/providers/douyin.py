"""Douyin (抖店) dual-track compliant discovery & import provider.

Track 1 (WebCLI background read-only): extracts visible DOM from `mall.douyin.com`
and `haohuo.jinritemai.com` pages via injectable `webcli_runtime` transport.
Never bypasses captcha, slider, or login gates; emits `GateEvent(site='douyin')`.

Track 2 (`import_records`): normalizes Douyin shop JSON/CSV/URLs and enterprise
contact schemas (including `shop`, `brand`, `license_entity`, `credit_code`,
`legal`, `brand_owner`, `factory`) into standard `ShopCandidate` + `QualificationRecord`.
"""

import asyncio
import re
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, quote, urlparse

import webcli_runtime
from category_planner import score_shop_purity
from common import classify_item, clean_title, normalize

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
    parse_cn_sales,
    parse_license_text,
    parse_price,
    record_gate_if_db,
    split_shop_key,
    validate_and_enrich_qualification,
)


SALES_METRIC_LABEL = "抖店展示已售（非淘宝付款下限）"

DOUYIN_GATE_TERMS = ("验证码", "滑动验证", "安全验证", "登录后查看", "请登录", "captcha", "verify", "baxia")

DOUYIN_SEARCH_EXTRACT = (
    "(()=>{const text=document.body?document.body.innerText:'';"
    "const gate=/验证码|滑动验证|安全验证|登录后查看|请登录/.test(text)||location.href.includes('verify');"
    "if(gate){return {blocked:true,gate_reason:'login_or_captcha',url:location.href,items:[]}};"
    "const host=location.hostname||'mall.douyin.com';"
    "const cards=Array.from(document.querySelectorAll('[data-e2e*=product], [class*=product-card], [class*=goods-item], a[href*=\"haohuo.jinritemai.com\"], a[href*=\"mall.douyin.com\"]')).slice(0,80);"
    "const items=cards.map(function(el){const raw=(el.innerText||'').trim();"
    "const href=el.href||(el.querySelector('a')?el.querySelector('a').href:'')||'';"
    "const salesMatch=raw.match(/(?:已售|销量)\\s*[0-9.]+\\s*万?\\+?/);"
    "const priceMatch=raw.match(/[¥￥]\\s*[0-9]+(?:\\.[0-9]+)?/);"
    "return {url:href,host:host,title:raw.split('\\n')[0]||'',price:priceMatch?priceMatch[0]:'',sales_text:salesMatch?salesMatch[0]:''}}).filter(function(x){return x.title});"
    "return {blocked:false,url:location.href,items:items}})()"
)

DOUYIN_SHOP_EXTRACT = (
    "(()=>{const text=document.body?document.body.innerText:'';"
    "const gate=/验证码|滑动验证|安全验证|登录后查看|请登录/.test(text);"
    "if(gate){return {blocked:true,gate_reason:'login_or_captcha',url:location.href,items:[]}};"
    "const shopName=(document.querySelector('h1,[class*=shop-name]')||{}).textContent||document.title||'';"
    "const cards=Array.from(document.querySelectorAll('[data-e2e*=product],[class*=goods-item],[class*=product-card]')).slice(0,120);"
    "const items=cards.map(function(el){const raw=(el.innerText||'').trim();"
    "const salesMatch=raw.match(/(?:已售|销量)\\s*[0-9.]+\\s*万?\\+?/);"
    "const priceMatch=raw.match(/[¥￥]\\s*[0-9]+(?:\\.[0-9]+)?/);"
    "return {title:raw.split('\\n')[0]||'',price:priceMatch?priceMatch[0]:'',sales_text:salesMatch?salesMatch[0]:''}}).filter(function(x){return x.title});"
    "return {blocked:false,url:location.href,shop_name:shopName.trim(),items:items}})()"
)

DOUYIN_LICENSE_EXTRACT = (
    "(()=>{const text=document.body?document.body.innerText:'';"
    "const gate=/验证码|滑动验证|安全验证|登录后查看|请登录/.test(text);"
    "if(gate){return {blocked:true,gate_reason:'login_or_captcha',url:location.href,text:''}};"
    "const relevant=/营业执照|统一社会信用代码|企业名称|经营者|法定代表人/.test(text);"
    "return {blocked:false,url:location.href,relevant:relevant,text:text}})()"
)


def parse_douyin_sales(text: Any) -> Optional[int]:
    """Parse Douyin display sales text such as '已售1.2万+' -> 12000, '已售 358' -> 358."""
    return parse_cn_sales(text)


def parse_douyin_license_text(text: str, source_url: str = "") -> Dict[str, Any]:
    return parse_license_text(text, source_url=source_url, evidence_type="douyin_license")


def detect_douyin_gate(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        if payload.get("blocked"):
            return str(payload.get("gate_reason") or "blocked")
        text = " ".join(str(payload.get(k) or "") for k in ("url", "title", "text", "error"))
    else:
        text = str(payload or "")
    low = text.lower()
    for term in DOUYIN_GATE_TERMS:
        if term.lower() in low:
            return term
    return None


def _extract_shop_id_from_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for key in ("id", "shop_id", "sec_shop_id"):
        if qs.get(key):
            return str(qs[key][0]).strip()
    match = re.search(r"/shop/([A-Za-z0-9_-]+)", parsed.path)
    return match.group(1) if match else ""


class DouyinProvider(PlatformProvider):
    """Dual-track compliant Douyin (抖店) provider."""

    def __init__(
        self,
        open_fn: Optional[Callable[..., Any]] = None,
        eval_fn: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], Any]] = None,
        interval_seconds: float = 0.0,
    ):
        self.capability = PlatformCapability(
            platform="douyin",
            display_name="抖音小店/抖店",
            implemented=True,
            supports_discovery=True,
            supports_audit=True,
            supports_qualification=True,
            supports_import=True,
            sales_metric_label=SALES_METRIC_LABEL,
            notes="双轨合规：轨道1仅只读提取已登录可见DOM并遇风控停机；轨道2支持导入JSON/CSV/URL及资质线索表。",
        )
        self._open_fn = open_fn or webcli_runtime.abrowser_open
        self._eval_fn = eval_fn or webcli_runtime.abrowser_eval
        self._sleep_fn = sleep_fn or asyncio.sleep
        self.interval_seconds = max(0.0, float(interval_seconds))

    def _session(self, session: Optional[str], job_id: str) -> str:
        return session or webcli_runtime.domain_session(job_id or "default", "douyin")

    def _raise_gate(self, db: Any, job_id: str, reason: str, target_ref: str = "", source_url: str = "", message: str = ""):
        event = GateEvent(
            site="douyin",
            reason=reason,
            action="manual_verify",
            job_id=job_id,
            target_ref=target_ref,
            source_url=source_url,
            message=message or f"抖店遇到登录/验证码/滑块拦截（{reason}），已停止自动操作，请人工完成验证或改用导入轨道。",
        )
        record_gate_if_db(db, event)
        raise ProviderGateError(event)

    def _select_queries(self, plan: Dict[str, Any]) -> List[str]:
        pq = plan.get("platform_queries") or {}
        if pq.get("douyin"):
            return list(pq["douyin"])
        return list(plan.get("queries") or [plan.get("category", "")])

    async def discover(
        self,
        plan: Dict[str, Any],
        max_shops: int = 30,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> List[ShopCandidate]:
        sess = self._session(session, job_id)
        buckets: Dict[str, Dict[str, Any]] = defaultdict(
            lambda: {
                "shop_name": "",
                "shop_id": "",
                "shop_url": "",
                "items": {},
                "queries": set(),
            }
        )
        for query in self._select_queries(plan):
            search_url = f"https://mall.douyin.com/search?keyword={quote(query)}"
            try:
                await self._open_fn(sess, search_url)
                if self.interval_seconds > 0:
                    await self._sleep_fn(self.interval_seconds)
                payload = await self._eval_fn(sess, DOUYIN_SEARCH_EXTRACT)
            except ProviderGateError:
                raise
            except Exception as exc:
                gate = detect_douyin_gate(str(exc))
                if gate:
                    self._raise_gate(db, job_id, gate, target_ref=query, source_url=search_url, message=str(exc))
                raise

            gate = detect_douyin_gate(payload)
            if gate:
                src = str(payload.get("url") or search_url) if isinstance(payload, dict) else search_url
                self._raise_gate(db, job_id, gate, target_ref=query, source_url=src)

            items = payload.get("items") or [] if isinstance(payload, dict) else []
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                title = clean_title(raw_item.get("title") or "")
                shop_name = clean_title(raw_item.get("shop_name") or raw_item.get("shop") or "")
                if not title or not shop_name:
                    continue
                if not classify_item(title, plan)["relevant"]:
                    continue
                shop_url = str(raw_item.get("shop_url") or raw_item.get("url") or "")
                shop_id = str(raw_item.get("shop_id") or _extract_shop_id_from_url(shop_url)).strip()
                shop_key = make_shop_key("douyin", shop_id=shop_id, shop_name=shop_name)
                bucket = buckets[shop_key]
                bucket["shop_name"] = shop_name
                bucket["shop_id"] = bucket["shop_id"] or shop_id
                bucket["shop_url"] = bucket["shop_url"] or shop_url
                bucket["queries"].add(query)
                item_id = str(raw_item.get("item_id") or f"{normalize(title)}::{shop_key}")
                sales_text = str(raw_item.get("sales_text") or raw_item.get("sales") or "")
                bucket["items"].setdefault(
                    item_id,
                    {
                        **raw_item,
                        "item_id": item_id,
                        "title": title,
                        "price": parse_price(raw_item.get("price")),
                        "sales_text": sales_text,
                        "sales_value": parse_douyin_sales(sales_text),
                    },
                )

        rule_fp = plan.get("rule_fingerprint", "")
        candidates: List[ShopCandidate] = []
        for shop_key, bucket in buckets.items():
            items = list(bucket["items"].values())
            sales_sum = sum(x.get("sales_value") or 0 for x in items)
            cand = ShopCandidate(
                platform="douyin",
                shop_key=shop_key,
                shop_name=bucket["shop_name"],
                shop_id=bucket["shop_id"],
                shop_url=bucket["shop_url"],
                shop_type="抖店",
                sales_metric_label=SALES_METRIC_LABEL,
                sales_lower_bound=sales_sum if sales_sum > 0 else None,
                discovered_target_spu=len(items),
                queries=sorted(bucket["queries"]),
                items=items,
                source="douyin_dom",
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

        candidates.sort(key=lambda c: (-(c.sales_lower_bound or 0), -c.discovered_target_spu, c.shop_name))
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

        items = list(candidate.items)
        if not items and candidate.shop_url:
            sess = self._session(session, job_id)
            try:
                await self._open_fn(sess, candidate.shop_url)
                payload = await self._eval_fn(sess, DOUYIN_SHOP_EXTRACT)
            except ProviderGateError:
                raise
            except Exception as exc:
                gate = detect_douyin_gate(str(exc))
                if gate:
                    self._raise_gate(db, job_id, gate, target_ref=candidate.shop_name, source_url=candidate.shop_url, message=str(exc))
                raise
            gate = detect_douyin_gate(payload)
            if gate:
                self._raise_gate(db, job_id, gate, target_ref=candidate.shop_name, source_url=candidate.shop_url)
            items = list(payload.get("items") or []) if isinstance(payload, dict) else []

        purity = score_shop_purity(items, plan, sales_metric_label=SALES_METRIC_LABEL)
        purity["shop_name"] = candidate.shop_name
        purity["shop_key"] = candidate.shop_key
        purity["platform"] = "douyin"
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
        if candidate.raw.get("credit_code") or candidate.raw.get("license_entity") or candidate.raw.get("company_name"):
            qual = self._build_qualification_from_dict(candidate.shop_key, candidate.shop_name, candidate.raw, candidate.shop_url)
            cache_qualification_if_db(db, qual)
            return qual

        if not candidate.shop_url:
            return QualificationRecord(
                platform="douyin",
                shop_key=candidate.shop_key,
                shop_name=candidate.shop_name,
                status="missing_shop_url",
                evidence_type="douyin_license",
            )
        sess = self._session(session, job_id)
        try:
            await self._open_fn(sess, candidate.shop_url)
            payload = await self._eval_fn(sess, DOUYIN_LICENSE_EXTRACT)
        except ProviderGateError:
            raise
        except Exception as exc:
            gate = detect_douyin_gate(str(exc))
            if gate:
                self._raise_gate(db, job_id, gate, target_ref=candidate.shop_name, source_url=candidate.shop_url, message=str(exc))
            raise
        gate = detect_douyin_gate(payload)
        if gate:
            self._raise_gate(db, job_id, gate, target_ref=candidate.shop_name, source_url=candidate.shop_url)
        text = str(payload.get("text") or "") if isinstance(payload, dict) else ""
        src_url = str(payload.get("url") or candidate.shop_url) if isinstance(payload, dict) else candidate.shop_url
        parsed = parse_douyin_license_text(text, source_url=src_url)
        qual = QualificationRecord(
            platform="douyin",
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
        validate_and_enrich_qualification(qual)
        cache_qualification_if_db(db, qual)
        return qual

    def _build_qualification_from_dict(
        self, shop_key: str, shop_name: str, entry: Dict[str, Any], shop_url: str = ""
    ) -> QualificationRecord:
        company = str(entry.get("license_entity") or entry.get("company_name") or "").strip()
        code = str(entry.get("credit_code") or "").strip()
        phones_raw = entry.get("brand_owner_phones") or []
        if isinstance(phones_raw, str):
            phones = [p.strip() for p in re.split(r"[,;/，；\s]+", phones_raw) if p.strip()]
        else:
            phones = [str(p).strip() for p in phones_raw if str(p).strip()]
        qual = QualificationRecord(
            platform="douyin",
            shop_key=shop_key,
            shop_name=shop_name,
            status="verified" if (company and code) else "incomplete",
            evidence_type=str(entry.get("evidence_type") or "douyin_import"),
            source_url=str(entry.get("source_url") or shop_url),
            company_name=company,
            credit_code=code,
            legal_person=str(entry.get("legal") or entry.get("legal_person") or "").strip(),
            address=str(entry.get("address") or "").strip(),
            brand=str(entry.get("brand") or "").strip(),
            brand_owner=str(entry.get("brand_owner") or "").strip(),
            brand_owner_credit=str(entry.get("brand_owner_credit") or "").strip(),
            brand_owner_legal=str(entry.get("brand_owner_legal") or "").strip(),
            brand_owner_phones=phones,
            brand_owner_phone_evidence=str(entry.get("brand_owner_phone_evidence") or "").strip(),
            license_entity_phone=str(entry.get("license_entity_phone") or "").strip(),
            factory=str(entry.get("factory") or "").strip(),
            factory_phone=str(entry.get("factory_phone") or "").strip(),
            factory_email=str(entry.get("factory_email") or "").strip(),
            factory_evidence=str(entry.get("factory_evidence") or "").strip(),
            raw=dict(entry),
        )
        return validate_and_enrich_qualification(qual)

    def import_records(self, rows: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
        candidates_by_key: Dict[str, ShopCandidate] = {}
        qualifications: List[QualificationRecord] = []

        for entry in coerce_input_rows(rows):
            if isinstance(entry, str):
                text = entry.strip()
                if not text:
                    continue
                is_url = text.startswith("http://") or text.startswith("https://")
                shop_id = _extract_shop_id_from_url(text) if is_url else ""
                shop_name = f"抖店_{shop_id}" if shop_id else text
                shop_key = make_shop_key("douyin", shop_id=shop_id, shop_name=shop_name)
                candidates_by_key.setdefault(
                    shop_key,
                    ShopCandidate(
                        platform="douyin",
                        shop_key=shop_key,
                        shop_name=shop_name,
                        shop_id=shop_id,
                        shop_url=text if is_url else "",
                        shop_type="抖店",
                        sales_metric_label=SALES_METRIC_LABEL,
                        source="douyin_import_url" if is_url else "douyin_import_text",
                    ),
                )
                continue

            if not isinstance(entry, dict):
                continue
            shop_url = str(entry.get("shop_url") or entry.get("url") or "").strip()
            shop_id = str(entry.get("shop_id") or _extract_shop_id_from_url(shop_url)).strip()
            shop_name = clean_title(entry.get("shop") or entry.get("shop_name") or entry.get("brand") or shop_id)
            if not shop_name:
                continue
            shop_key = make_shop_key("douyin", shop_id=shop_id, shop_name=shop_name)
            sales_text = str(entry.get("sales_text") or entry.get("sales") or entry.get("已售") or "")
            sales_val = parse_douyin_sales(sales_text)
            cand = candidates_by_key.get(shop_key)
            if cand is None:
                cand = ShopCandidate(
                    platform="douyin",
                    shop_key=shop_key,
                    shop_name=shop_name,
                    shop_id=shop_id,
                    shop_url=shop_url,
                    brand=str(entry.get("brand") or "").strip(),
                    shop_type=str(entry.get("shop_type") or "抖店"),
                    sales_metric_label=SALES_METRIC_LABEL,
                    sales_lower_bound=sales_val,
                    source="douyin_import",
                    raw=dict(entry),
                )
                candidates_by_key[shop_key] = cand
            elif sales_val is not None:
                cand.sales_lower_bound = (cand.sales_lower_bound or 0) + sales_val

            title = clean_title(entry.get("title") or "")
            if title:
                cand.items.append(
                    {
                        "item_id": str(entry.get("item_id") or entry.get("goods_id") or ""),
                        "title": title,
                        "price": parse_price(entry.get("price")),
                        "sales_text": sales_text,
                        "sales_value": sales_val,
                    }
                )
                if classify_item(title, plan)["relevant"]:
                    cand.discovered_target_spu += 1

            has_qual = any(
                entry.get(k)
                for k in ("license_entity", "company_name", "credit_code", "brand_owner", "factory")
            )
            if has_qual:
                qualifications.append(self._build_qualification_from_dict(shop_key, shop_name, entry, shop_url))

        return {"candidates": list(candidates_by_key.values()), "qualifications": qualifications}
