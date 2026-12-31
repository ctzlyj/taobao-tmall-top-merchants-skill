"""Stub providers for future live-collection platforms with full import support.

- `Alibaba1688Provider`: `implemented=False` for live discovery, supports `import_records` for factory leads.
- `XiaohongshuProvider`: `implemented=False` for live discovery, supports `import_records` for brand leads.
"""

from typing import Any, Dict, List, Optional

from common import clean_title

from .base import (
    PlatformCapability,
    PlatformProvider,
    QualificationRecord,
    ShopCandidate,
    coerce_input_rows,
    make_shop_key,
    parse_cn_sales,
    validate_and_enrich_qualification,
)


class Alibaba1688Provider(PlatformProvider):
    """1688 stub provider: live scraping unimplemented, factory-lead import supported."""

    def __init__(self):
        self.capability = PlatformCapability(
            platform="1688",
            display_name="1688（源头工厂线索）",
            implemented=False,
            supports_discovery=False,
            supports_audit=False,
            supports_qualification=False,
            supports_import=True,
            sales_metric_label="1688累计已售（非月销）",
            notes="实时抓取未实现；可通过 import_records 导入源头工厂线索表。",
        )

    async def discover(
        self,
        plan: Dict[str, Any],
        max_shops: int = 30,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> List[ShopCandidate]:
        raise NotImplementedError("1688 live discovery is not implemented yet; use import_records() for factory leads.")

    async def audit_shop(
        self,
        candidate: ShopCandidate,
        plan: Dict[str, Any],
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> Dict[str, Any]:
        raise NotImplementedError("1688 live shop audit is not implemented yet.")

    async def fetch_qualification(
        self,
        candidate: ShopCandidate,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> QualificationRecord:
        raise NotImplementedError("1688 live qualification lookup is not implemented yet.")

    def import_records(self, rows: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
        candidates: List[ShopCandidate] = []
        qualifications: List[QualificationRecord] = []
        for entry in coerce_input_rows(rows):
            if isinstance(entry, str):
                text = entry.strip()
                if not text:
                    continue
                shop_key = make_shop_key("1688", shop_name=text)
                candidates.append(
                    ShopCandidate(
                        platform="1688",
                        shop_key=shop_key,
                        shop_name=text,
                        shop_url=text if text.startswith("http") else "",
                        shop_type="1688工厂",
                        sales_metric_label=self.capability.sales_metric_label,
                        source="1688_import",
                    )
                )
                continue
            if not isinstance(entry, dict):
                continue
            factory = str(entry.get("factory") or entry.get("company_name") or entry.get("license_entity") or "").strip()
            shop_name = clean_title(entry.get("shop_name") or entry.get("shop") or factory)
            if not shop_name:
                continue
            shop_id = str(entry.get("shop_id") or entry.get("member_id") or "").strip()
            shop_key = make_shop_key("1688", shop_id=shop_id, shop_name=shop_name)
            sales_val = parse_cn_sales(entry.get("sales") or entry.get("已售"))
            cand = ShopCandidate(
                platform="1688",
                shop_key=shop_key,
                shop_name=shop_name,
                shop_id=shop_id,
                shop_url=str(entry.get("shop_url") or entry.get("url") or ""),
                brand=str(entry.get("brand") or "").strip(),
                shop_type="1688工厂",
                sales_metric_label=self.capability.sales_metric_label,
                sales_lower_bound=sales_val,
                source="1688_import",
                raw=dict(entry),
            )
            if entry.get("title"):
                cand.items.append({"item_id": str(entry.get("item_id") or ""), "title": clean_title(entry["title"])})
            candidates.append(cand)
            code = str(entry.get("credit_code") or "").strip()
            if factory or code:
                qual = QualificationRecord(
                    platform="1688",
                    shop_key=shop_key,
                    shop_name=shop_name,
                    status="verified" if (factory and code) else "incomplete",
                    evidence_type="1688_factory_lead",
                    source_url=cand.shop_url,
                    company_name=factory,
                    credit_code=code,
                    legal_person=str(entry.get("legal_person") or entry.get("legal") or "").strip(),
                    address=str(entry.get("address") or entry.get("city") or "").strip(),
                    factory=factory,
                    factory_phone=str(entry.get("factory_phone") or entry.get("contact_phone") or "").strip(),
                    factory_email=str(entry.get("factory_email") or "").strip(),
                    factory_evidence=str(entry.get("factory_evidence") or "1688导入线索").strip(),
                    raw=dict(entry),
                )
                validate_and_enrich_qualification(qual)
                qualifications.append(qual)
        return {"candidates": candidates, "qualifications": qualifications}


class XiaohongshuProvider(PlatformProvider):
    """Xiaohongshu stub provider: live scraping unimplemented, brand-lead import supported."""

    def __init__(self):
        self.capability = PlatformCapability(
            platform="xiaohongshu",
            display_name="小红书（品牌线索）",
            implemented=False,
            supports_discovery=False,
            supports_audit=False,
            supports_qualification=False,
            supports_import=True,
            sales_metric_label="小红书商品已售（展示口径）",
            notes="实时抓取未实现；可通过 import_records 导入品牌与种草线索。",
        )

    async def discover(
        self,
        plan: Dict[str, Any],
        max_shops: int = 30,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> List[ShopCandidate]:
        raise NotImplementedError("Xiaohongshu live discovery is not implemented yet; use import_records() for brand leads.")

    async def audit_shop(
        self,
        candidate: ShopCandidate,
        plan: Dict[str, Any],
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> Dict[str, Any]:
        raise NotImplementedError("Xiaohongshu live shop audit is not implemented yet.")

    async def fetch_qualification(
        self,
        candidate: ShopCandidate,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> QualificationRecord:
        raise NotImplementedError("Xiaohongshu live qualification lookup is not implemented yet.")

    def import_records(self, rows: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
        candidates: List[ShopCandidate] = []
        qualifications: List[QualificationRecord] = []
        for entry in coerce_input_rows(rows):
            if isinstance(entry, str):
                text = entry.strip()
                if not text:
                    continue
                shop_key = make_shop_key("xiaohongshu", shop_name=text)
                candidates.append(
                    ShopCandidate(
                        platform="xiaohongshu",
                        shop_key=shop_key,
                        shop_name=text,
                        shop_url=text if text.startswith("http") else "",
                        shop_type="小红书品牌店",
                        sales_metric_label=self.capability.sales_metric_label,
                        source="xhs_import",
                    )
                )
                continue
            if not isinstance(entry, dict):
                continue
            brand = str(entry.get("brand") or "").strip()
            shop_name = clean_title(entry.get("shop_name") or entry.get("shop") or brand)
            if not shop_name:
                continue
            shop_id = str(entry.get("shop_id") or "").strip()
            shop_key = make_shop_key("xiaohongshu", shop_id=shop_id, shop_name=shop_name)
            cand = ShopCandidate(
                platform="xiaohongshu",
                shop_key=shop_key,
                shop_name=shop_name,
                shop_id=shop_id,
                shop_url=str(entry.get("shop_url") or entry.get("note_url") or entry.get("url") or ""),
                brand=brand,
                shop_type="小红书品牌店",
                sales_metric_label=self.capability.sales_metric_label,
                sales_lower_bound=parse_cn_sales(entry.get("sales")),
                source="xhs_import",
                raw=dict(entry),
            )
            if entry.get("title"):
                cand.items.append({"item_id": str(entry.get("item_id") or ""), "title": clean_title(entry["title"])})
            candidates.append(cand)
            company = str(entry.get("license_entity") or entry.get("company_name") or "").strip()
            code = str(entry.get("credit_code") or "").strip()
            if company or code or brand:
                if company or code:
                    qual = QualificationRecord(
                        platform="xiaohongshu",
                        shop_key=shop_key,
                        shop_name=shop_name,
                        status="verified" if (company and code) else "incomplete",
                        evidence_type="xhs_brand_lead",
                        source_url=cand.shop_url,
                        company_name=company,
                        credit_code=code,
                        legal_person=str(entry.get("legal_person") or entry.get("legal") or "").strip(),
                        address=str(entry.get("address") or "").strip(),
                        brand=brand,
                        brand_owner=str(entry.get("brand_owner") or company).strip(),
                        raw=dict(entry),
                    )
                    validate_and_enrich_qualification(qual)
                    qualifications.append(qual)
        return {"candidates": candidates, "qualifications": qualifications}
