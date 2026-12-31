"""Base classes, data contracts, and shared compliance helpers for platform providers."""

import abc
import csv
import io
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import cn_identity
from category_planner import normalize_platform
from common import clean_title, normalize


QUALIFICATION_FIELD_ALIASES = {
    "credit_code": ("统一社会信用代码", "企业注册号", "注册号"),
    "company_name": ("企业名称", "名称", "经营者名称", "主体名称"),
    "company_type": ("类型", "企业类型"),
    "address": ("住所", "注册地址", "经营场所"),
    "legal_person": ("法定代表人", "经营者", "负责人"),
    "established": ("成立时间", "成立日期"),
    "registered_capital": ("注册资本",),
    "business_term": ("营业期限",),
    "business_scope": ("经营范围",),
    "registration_authority": ("登记机关",),
}


def make_shop_key_tuple(platform: str, shop_id: str = "", shop_name: str = "") -> Tuple[str, str]:
    """Return normalized (platform, scoped_key) so shops never collide across platforms."""
    norm_platform = normalize_platform(platform) or "unknown"
    clean_id = re.sub(r"\s+", "", str(shop_id or ""))
    if clean_id:
        return (norm_platform, f"id:{clean_id}")
    clean_name = normalize(shop_name) or "unknown"
    return (norm_platform, f"name:{clean_name}")


def make_shop_key(platform: str, shop_id: str = "", shop_name: str = "") -> str:
    """Return canonical string key `f'{platform}:{key}'`."""
    norm_platform, key_part = make_shop_key_tuple(platform, shop_id=shop_id, shop_name=shop_name)
    return f"{norm_platform}:{key_part}"


def split_shop_key(shop_key: str) -> Tuple[str, str]:
    text = str(shop_key or "")
    if ":" in text:
        head, tail = text.split(":", 1)
        return head, tail
    return "unknown", text


def parse_price(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = clean_title(value).replace(",", "")
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def parse_cn_sales(text: Any) -> Optional[int]:
    """Parse Chinese display sales text such as '已售1.2万+', '已拼10万+件', '已售 358'."""
    cleaned = clean_title(text).replace(",", "")
    if not cleaned:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*万", cleaned)
    if match:
        return int(round(float(match.group(1)) * 10000))
    match = re.search(r"(\d+(?:\.\d+)?)\s*千", cleaned)
    if match:
        return int(round(float(match.group(1)) * 1000))
    match = re.search(r"(\d+)\s*\+?", cleaned)
    return int(match.group(1)) if match else None


GOV_DISCLOSURE_MARKERS = ("店铺经营主体", "营业执照信息公示", "网络交易监督管理办法")
GOV_NOISE_LINES = {"店铺经营主体", "营业执照", "查看", "查看更多", "查看资质", "营业执照信息"}


def _parse_gov_business_entities_text(text: str, source_url: str = "") -> Optional[Dict[str, Any]]:
    """Parse Taobao/Tmall 2026 official gov-business-entities statutory disclosure page."""
    raw = str(text or "")
    if not any(m in raw for m in GOV_DISCLOSURE_MARKERS):
        return None
    lines = [line.strip() for line in re.split(r"[\r\n]+", raw) if line.strip()]
    entities: List[str] = []
    in_body = False
    for line in lines:
        if line.startswith("备注") or "如不一致则以您实际收到发票" in line:
            break
        if line in {"店铺经营主体", "营业执照"}:
            in_body = True
            continue
        if not in_body or line in GOV_NOISE_LINES:
            continue
        if line.startswith("根据国家市场监督"):
            continue
        cleaned = cn_identity.strip_former_name(line)
        if len(cleaned) >= 4 and cleaned not in entities:
            entities.append(cleaned)
    if entities:
        return {
            "status": "verified_platform_entity",
            "evidence_type": "platform_gov_business_entities",
            "source_url": source_url,
            "company_name": entities[0],
            "all_entities": entities,
            "credit_code": "",
        }
    return {
        "status": "individual_c_store",
        "evidence_type": "platform_gov_business_entities",
        "source_url": source_url,
        "company_name": "",
        "all_entities": [],
        "credit_code": "",
    }


def parse_license_text(text: str, source_url: str = "", evidence_type: str = "platform_qualification") -> Dict[str, Any]:
    """Parse Chinese business-license text extracted from a visible platform page."""
    normalized = re.sub(r"[\t\r]+", " ", str(text or ""))
    labels = [label for aliases in QUALIFICATION_FIELD_ALIASES.values() for label in aliases]
    label_pattern = "|".join(sorted((re.escape(label) for label in labels), key=len, reverse=True))
    matches = list(re.finditer(rf"(?:^|\n)\s*({label_pattern})\s*[：:]\s*", normalized))
    alias_to_field = {
        alias: field_name
        for field_name, aliases in QUALIFICATION_FIELD_ALIASES.items()
        for alias in aliases
    }
    values: Dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        value = normalized[match.end():end].strip()
        if value:
            field_name = alias_to_field[match.group(1)]
            if field_name not in values:
                values[field_name] = re.sub(r"\s*\n\s*", "", value)
    company_name = cn_identity.strip_former_name(values.get("company_name", ""))
    credit_code = re.sub(r"\s+", "", values.get("credit_code", "")).upper()
    if company_name and credit_code:
        return {
            "status": "verified",
            "evidence_type": evidence_type,
            "source_url": source_url,
            **values,
            "company_name": company_name,
            "credit_code": credit_code,
        }
    gov_parsed = _parse_gov_business_entities_text(text, source_url=source_url)
    if gov_parsed is not None:
        return gov_parsed
    return {
        "status": "incomplete",
        "evidence_type": evidence_type,
        "source_url": source_url,
        **values,
        "company_name": company_name,
        "credit_code": credit_code,
    }


def coerce_input_rows(rows: Any) -> List[Any]:
    """Normalize user-supplied rows (list, dict wrapper, JSON string, or CSV text)."""
    if rows is None:
        return []
    if isinstance(rows, str):
        text = rows.strip()
        if not text:
            return []
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
                return coerce_input_rows(parsed)
            except json.JSONDecodeError:
                pass
        if "," in text and "\n" in text:
            reader = csv.DictReader(io.StringIO(text))
            return [dict(row) for row in reader if any(str(v or "").strip() for v in row.values())]
        return [line.strip() for line in text.splitlines() if line.strip()]
    if isinstance(rows, dict):
        for list_key in ("shops", "records", "rows", "items", "data"):
            if isinstance(rows.get(list_key), list):
                return list(rows[list_key])
        return [rows]
    if isinstance(rows, (list, tuple)):
        return list(rows)
    return [rows]


@dataclass
class PlatformCapability:
    platform: str
    display_name: str
    implemented: bool
    supports_discovery: bool
    supports_audit: bool
    supports_qualification: bool
    supports_import: bool
    sales_metric_label: str
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiscoveredItem:
    platform: str
    item_id: str
    title: str
    shop_name: str
    shop_id: str = ""
    shop_url: str = ""
    price: Optional[float] = None
    sales_text: str = ""
    sales_value: Optional[int] = None
    sales_metric_label: str = ""
    query: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ShopCandidate:
    platform: str
    shop_key: str
    shop_name: str
    shop_id: str = ""
    shop_url: str = ""
    brand: str = ""
    shop_type: str = ""
    user_id: str = ""
    sales_metric_label: str = ""
    sales_lower_bound: Optional[int] = None
    discovered_target_spu: int = 0
    queries: List[str] = field(default_factory=list)
    items: List[Dict[str, Any]] = field(default_factory=list)
    source: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class QualificationRecord:
    platform: str
    shop_key: str
    shop_name: str
    status: str = "incomplete"
    evidence_type: str = "platform_qualification"
    source_url: str = ""
    company_name: str = ""
    credit_code: str = ""
    credit_code_valid: bool = False
    legal_person: str = ""
    address: str = ""
    province: str = ""
    city: str = ""
    brand: str = ""
    brand_owner: str = ""
    brand_owner_credit: str = ""
    brand_owner_legal: str = ""
    brand_owner_phones: List[str] = field(default_factory=list)
    brand_owner_phone_evidence: str = ""
    license_entity_phone: str = ""
    factory: str = ""
    factory_phone: str = ""
    factory_email: str = ""
    factory_evidence: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GateEvent:
    site: str
    reason: str
    action: str = "manual_verify"
    job_id: str = ""
    target_ref: str = ""
    source_url: str = ""
    message: str = ""
    status: str = "pending"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ProviderGateError(RuntimeError):
    """Raised when a platform hits a login, captcha, slider, or risk-control gate."""

    def __init__(self, event: GateEvent):
        self.event = event
        super().__init__(f"GATE_REQUIRED:{event.site}:{event.reason}:{event.message}")


def validate_and_enrich_qualification(record: QualificationRecord) -> QualificationRecord:
    """Normalize entity name and decode/validate GB 32100-2015 USCC offline."""
    record.company_name = cn_identity.strip_former_name(record.company_name)
    code = re.sub(r"\s+", "", str(record.credit_code or "")).upper()
    record.credit_code = code
    if code:
        decoded = cn_identity.decode_uscc(code)
        record.credit_code_valid = bool(decoded["valid"])
        if not record.province and decoded["province"]:
            record.province = decoded["province"]
        if not record.city and decoded["city"]:
            record.city = decoded["city"]
    if record.address and (not record.province or not record.city):
        region = cn_identity.classify_city_from_address(record.address, code)
        if not record.province and region["province"]:
            record.province = region["province"]
        if not record.city and region["city"]:
            record.city = region["city"]
    if record.brand_owner_credit:
        record.brand_owner_credit = re.sub(r"\s+", "", record.brand_owner_credit).upper()
    return record


def record_gate_if_db(db: Any, event: GateEvent) -> Optional[int]:
    if db is None:
        return None
    return db.enqueue_gate(
        job_id=event.job_id or "default",
        site=event.site,
        action=event.action,
        reason=event.reason,
        target_ref=event.target_ref,
        source_url=event.source_url,
        message=event.message,
    )


def cache_qualification_if_db(db: Any, record: QualificationRecord) -> None:
    if db is None or not record.company_name:
        return
    entity_id = record.credit_code or f"name:{normalize(record.company_name)}"
    is_official = record.status in {"verified", "verified_platform_entity"}
    db.upsert_entity(
        entity_id=entity_id,
        company_name=record.company_name,
        credit_code=record.credit_code,
        legal_name=record.legal_person,
        address=record.address,
        province=record.province,
        city=record.city,
        status="ok" if is_official else "partial",
        raw=record.to_dict(),
        source=record.evidence_type or record.platform,
    )
    platform, key_part = split_shop_key(record.shop_key)
    db.link_shop_entity(
        platform=platform,
        shop_key=key_part,
        entity_id=entity_id,
        role="license_holder",
        evidence_type=record.evidence_type,
        evidence_level=1 if is_official else 3,
        confidence="high" if (record.credit_code_valid or is_official) else "medium",
        source_url=record.source_url,
    )


class PlatformProvider(abc.ABC):
    """Abstract base class for multi-platform merchant discovery providers."""

    capability: PlatformCapability

    @abc.abstractmethod
    async def discover(
        self,
        plan: Dict[str, Any],
        max_shops: int = 30,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> List[ShopCandidate]:
        raise NotImplementedError

    @abc.abstractmethod
    async def audit_shop(
        self,
        candidate: ShopCandidate,
        plan: Dict[str, Any],
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> Dict[str, Any]:
        raise NotImplementedError

    @abc.abstractmethod
    async def fetch_qualification(
        self,
        candidate: ShopCandidate,
        session: Optional[str] = None,
        db: Any = None,
        job_id: str = "",
    ) -> QualificationRecord:
        raise NotImplementedError

    @abc.abstractmethod
    def import_records(self, rows: Any, plan: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError
