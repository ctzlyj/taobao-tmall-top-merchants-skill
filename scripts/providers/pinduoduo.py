"""Pinduoduo dual-track compliant provider.

Strict compliance invariants:
- NEVER forge `anti-content` signatures or private API request tokens.
- NEVER read, inspect, or export browser cookies.
- Track 1 performs passive read-only observation of visible DOM in a user-logged-in
  browser session and emits `GateEvent(site='pinduoduo')` on login/verify gates.
- Track 2 imports user-supplied/exported rows, JSON, CSV, or share links.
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


SALES_METRIC_LABEL = "拼多多已拼件数（累计展示口径）"

PDD_GATE_TERMS = ("登录验证", "安全验证", "请登录", "验证码", "滑动验证", "login.html", "verify")

PDD_VISIBLE_EXTRACT = (
    "(()=>{const text=document.body?document.body.innerText:'';"
    "const gate=/验证码|安全验证|滑动验证|请登录|登录验证/.test(text)||location.href.includes('login.html');"
    "if(gate){return {blocked:true,gate_reason:'login_or_verify',url:location.href,items:[]}};"
    "const cards=Array.from(document.querySelectorAll('[class*=goods-item],[class*=search-result],a[href*=\"goods_id=\"]')).slice(0,80);"
    "const items=cards.map(function(el){const raw=(el.innerText||'').trim();"
    "const href=el.href||(el.querySelector('a')?el.querySelector('a').href:'')||'';"
    "const salesMatch=raw.match(/(?:已拼|总售)\\s*[0-9.]+\\s*万?\\+?件?/);"
    "const priceMatch=raw.match(/[¥￥]\\s*[0-9]+(?:\\.[0-9]+)?/);"
    "const goodsMatch=href.match(/goods_id=([0-9]+)/);"
    "const mallMatch=href.match(/mall_id=([0-9]+)/);"
    "return {goods_id:goodsMatch?goodsMatch[1]:'',mall_id:mallMatch?mallMatch[1]:'',url:href,title:raw.split('\\n')[0]||'',price:priceMatch?priceMatch[0]:'',sales:salesMatch?salesMatch[0]:''}}).filter(function(x){return x.title});"
    "return {blocked:false,url:location.href,items:items}})()"
)


def parse_pdd_sales(text: Any) -> Optional[int]:
    """Parse Pinduoduo cumulative display sales such as '已拼10万+件' -> 100000."""
    return parse_cn_sales(text)


def parse_pdd_share_link(url: str) -> Dict[str, str]:
    parsed = urlparse(str(url or "").strip())
    qs = parse_qs(parsed.query)
    return {
        "url": str(url or "").strip(),
        "goods_id": str(qs.get("goods_id", [""])[0]).strip(),
        "mall_id": str(qs.get("mall_id", [""])[0]).strip(),
        "shop_name": str(qs.get("mall_name", [""])[0]).strip(),
    }


def detect_pdd_gate(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        if payload.get("blocked"):
            return str(payload.get("gate_reason") or "blocked")
        text = " ".join(str(payload.get(k) or "") for k in ("url", "title", "text", "error"))
    else:
        text = str(payload or "")
    low = text.lower()
    for term in PDD_GATE_TERMS:
        if term.lower() in low:
            return term
    return None


class PinduoduoProvider(PlatformProvider):
    """Dual-track compliant Pinduoduo provider (zero anti-content forging, zero cookie access)."""

    def __init__(
        self,
        open_fn: Optional[Callable[..., Any]] = None,
        eval_fn: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], Any]] = None,
        interval_seconds: float = 0.0,
    ):
        self.capability = PlatformCapability(
            platform="pinduoduo",
            display_name="拼多多",
            implemented=True,
            supports_discovery=True,
            supports_audit=True,
            supports_qualification=True,
            supports_import=True,
            sales_metric_label=SALES_METRIC_LABEL,
            notes="双轨合规：绝不伪造 anti-content、绝不读取 Cookie；轨道1仅观察用户已登录页面的可见DOM，轨道2支持导入导出表与分享链接。",
        )
        self._open_fn = open_fn or webcli_runtime.abrowser_open
        self._eval_fn = eval_fn or webcli_runtime.abrowser_eval
        self._sleep_fn = sleep_fn or asyncio.sleep
        self.interval_seconds = max(0.0, float(interval_seconds))

    def _session(self, session: Optional[str], job_id: str) -> str:
        return session or webcli_runtime.domain_session(job_id or "default", "pinduoduo")

    def _raise_gate(self, db: Any, job_id: str, reason: str, target_ref: str = "", source_url: str = "", message: str = ""):
        event = GateEvent(
            site="pinduoduo",
            reason=reason,
            action="manual_verify",
            job_id=job_id,
            target_ref=target_ref,
            source_url=source_url,
            message=message or f"拼多多页面需要登录或验证（{reason}），已停止自动读取，请人工登录或改用导出数据导入。",
        )
        record_gate_if_db(db, event)
        raise ProviderGateError(event)

    def _select_queries(self, plan: Dict[str, Any]) -> List[str]:
        pq = plan.get("platform_queries") or {}
        if pq.get("pinduoduo"):
            return list(pq["pinduoduo"])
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
            search_url = f"https://mobile.yangkeduo.com/search_result.html?search_key={quote(query)}"
            try:
                await self._open_fn(sess, search_url)
                if self.interval_seconds > 0:
                    await self._sleep_fn(self.interval_seconds)
                payload = await self._eval_fn(sess, PDD_VISIBLE_EXTRACT)
            except ProviderGateError:
                raise
            except Exception as exc:
                gate = detect_pdd_gate(str(exc))
                if gate:
                    self._raise_gate(db, job_id, gate, target_ref=query, source_url=search_url, message=str(exc))
                raise

            gate = detect_pdd_gate(payload)
            if gate:
                src = str(payload.get("url") or search_url) if isinstance(payload, dict) else search_url
                self._raise_gate(db, job_id, gate, target_ref=query, source_url=src)

            items = payload.get("items") or [] if isinstance(payload, dict) else []
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                title = clean_title(raw_item.get("title") or "")
                mall_id = str(raw_item.get("mall_id") or "").strip()
                shop_name = clean_title(raw_item.get("shop_name") or (f"拼多多店铺_{mall_id}" if mall_id else ""))
                if not title or not shop_name:
                    continue
                if not classify_item(title, plan)["relevant"]:
                    continue
                shop_key = make_shop_key("pinduoduo", shop_id=mall_id, shop_name=shop_name)
                bucket = buckets[shop_key]
                bucket["shop_name"] = shop_name
                bucket["shop_id"] = bucket["shop_id"] or mall_id
                bucket["shop_url"] = bucket["shop_url"] or str(raw_item.get("shop_url") or raw_item.get("url") or "")
                bucket["queries"].add(query)
                item_id = str(raw_item.get("goods_id") or raw_item.get("item_id") or f"{normalize(title)}::{shop_key}")
                sales_text = str(raw_item.get("sales") or raw_item.get("已拼") or "")
                bucket["items"].setdefault(
                    item_id,
                    {
                        **raw_item,
                        "item_id": item_id,
                        "title": title,
                        "price": parse_price(raw_item.get("price")),
                        "sales_text": sales_text,
                        "sales_value": parse_pdd_sales(sales_text),
                    },
                )

        rule_fp = plan.get("rule_fingerprint", "")
        candidates: List[ShopCandidate] = []
        for shop_key, bucket in buckets.items():
            items = list(bucket["items"].values())
            sales_sum = sum(x.get("sales_value") or 0 for x in items)
            cand = ShopCandidate(
                platform="pinduoduo",
                shop_key=shop_key,
                shop_name=bucket["shop_name"],
                shop_id=bucket["shop_id"],
                shop_url=bucket["shop_url"],
                shop_type="拼多多店",
                sales_metric_label=SALES_METRIC_LABEL,
                sales_lower_bound=sales_sum if sales_sum > 0 else None,
                discovered_target_spu=len(items),
                queries=sorted(bucket["queries"]),
                items=items,
                source="pdd_visible_dom",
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

        purity = score_shop_purity(candidate.items, plan, sales_metric_label=SALES_METRIC_LABEL)
        purity["shop_name"] = candidate.shop_name
        purity["shop_key"] = candidate.shop_key
        purity["platform"] = "pinduoduo"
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
        company = str(candidate.raw.get("license_entity") or candidate.raw.get("company_name") or "").strip()
        code = str(candidate.raw.get("credit_code") or "").strip()
        if company or code:
            qual = QualificationRecord(
                platform="pinduoduo",
                shop_key=candidate.shop_key,
                shop_name=candidate.shop_name,
                status="verified" if (company and code) else "incomplete",
                evidence_type="pdd_import",
                source_url=candidate.shop_url,
                company_name=company,
                credit_code=code,
                legal_person=str(candidate.raw.get("legal_person") or candidate.raw.get("legal") or ""),
                brand=candidate.brand,
                raw=dict(candidate.raw),
            )
            validate_and_enrich_qualification(qual)
            cache_qualification_if_db(db, qual)
            return qual

        raw_text = str(candidate.raw.get("qualification_text") or "").strip()
        if raw_text:
            parsed = parse_license_text(raw_text, source_url=candidate.shop_url, evidence_type="pdd_license")
            qual = QualificationRecord(
                platform="pinduoduo",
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

        return QualificationRecord(
            platform="pinduoduo",
            shop_key=candidate.shop_key,
            shop_name=candidate.shop_name,
            status="manual_required",
            evidence_type="pdd_license",
            source_url=candidate.shop_url,
            brand=candidate.brand,
        )

    def import_records(self, rows: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
        candidates_by_key: Dict[str, ShopCandidate] = {}
        qualifications: List[QualificationRecord] = []

        for entry in coerce_input_rows(rows):
            if isinstance(entry, str):
                text = entry.strip()
                if not text:
                    continue
                if text.startswith("http://") or text.startswith("https://"):
                    link_info = parse_pdd_share_link(text)
                    mall_id = link_info["mall_id"]
                    shop_name = link_info["shop_name"] or (f"拼多多店铺_{mall_id}" if mall_id else f"拼多多链接_{link_info['goods_id']}")
                    shop_key = make_shop_key("pinduoduo", shop_id=mall_id or link_info["goods_id"], shop_name=shop_name)
                    cand = candidates_by_key.setdefault(
                        shop_key,
                        ShopCandidate(
                            platform="pinduoduo",
                            shop_key=shop_key,
                            shop_name=shop_name,
                            shop_id=mall_id,
                            shop_url=link_info["url"],
                            shop_type="拼多多店",
                            sales_metric_label=SALES_METRIC_LABEL,
                            source="pdd_share_link",
                            raw=link_info,
                        ),
                    )
                    if link_info["goods_id"]:
                        cand.items.append({"item_id": link_info["goods_id"], "title": shop_name, "price": None})
                else:
                    shop_key = make_shop_key("pinduoduo", shop_name=text)
                    candidates_by_key.setdefault(
                        shop_key,
                        ShopCandidate(
                            platform="pinduoduo",
                            shop_key=shop_key,
                            shop_name=text,
                            shop_type="拼多多店",
                            sales_metric_label=SALES_METRIC_LABEL,
                            source="pdd_import_text",
                        ),
                    )
                continue

            if not isinstance(entry, dict):
                continue
            mall_id = str(entry.get("mall_id") or entry.get("shop_id") or "").strip()
            shop_name = clean_title(entry.get("shop_name") or entry.get("shop") or (f"拼多多店铺_{mall_id}" if mall_id else ""))
            if not shop_name:
                continue
            shop_key = make_shop_key("pinduoduo", shop_id=mall_id, shop_name=shop_name)
            sales_text = str(entry.get("sales") or entry.get("sales_text") or entry.get("已拼") or "")
            sales_val = parse_pdd_sales(sales_text)
            cand = candidates_by_key.get(shop_key)
            if cand is None:
                cand = ShopCandidate(
                    platform="pinduoduo",
                    shop_key=shop_key,
                    shop_name=shop_name,
                    shop_id=mall_id,
                    shop_url=str(entry.get("shop_url") or entry.get("url") or ""),
                    brand=str(entry.get("brand") or "").strip(),
                    shop_type=str(entry.get("shop_type") or "拼多多店"),
                    sales_metric_label=SALES_METRIC_LABEL,
                    sales_lower_bound=sales_val,
                    source="pdd_import",
                    raw=dict(entry),
                )
                candidates_by_key[shop_key] = cand
            elif sales_val is not None:
                cand.sales_lower_bound = (cand.sales_lower_bound or 0) + sales_val

            title = clean_title(entry.get("title") or "")
            goods_id = str(entry.get("goods_id") or entry.get("item_id") or "").strip()
            if title or goods_id:
                cand.items.append(
                    {
                        "item_id": goods_id,
                        "title": title,
                        "price": parse_price(entry.get("price")),
                        "sales_text": sales_text,
                        "sales_value": sales_val,
                    }
                )
                if title and classify_item(title, plan)["relevant"]:
                    cand.discovered_target_spu += 1

            company = str(entry.get("license_entity") or entry.get("company_name") or "").strip()
            code = str(entry.get("credit_code") or "").strip()
            if company or code:
                qual = QualificationRecord(
                    platform="pinduoduo",
                    shop_key=shop_key,
                    shop_name=shop_name,
                    status="verified" if (company and code) else "incomplete",
                    evidence_type=str(entry.get("evidence_type") or "pdd_import"),
                    source_url=cand.shop_url,
                    company_name=company,
                    credit_code=code,
                    legal_person=str(entry.get("legal_person") or entry.get("legal") or "").strip(),
                    address=str(entry.get("address") or "").strip(),
                    brand=cand.brand,
                    raw=dict(entry),
                )
                validate_and_enrich_qualification(qual)
                qualifications.append(qual)

        return {"candidates": list(candidates_by_key.values()), "qualifications": qualifications}
