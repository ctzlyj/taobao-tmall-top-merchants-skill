"""Automated multi-lane phone collectors (pure parsers + async transport).

Each collector exposes:
- Pure deterministic parsers (`parse_*` / `derive_*` / `extract_*`) for fast
  100% offline unit testing.
- Async `fetch(...)` methods with injectable browser/HTTP clients, respecting
  SQLite WAL quotas, cross-process throttling intervals, blank-page circuit
  breakers, and human-gate enqueueing without burning quota on challenges.
"""

import asyncio
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

try:
    import httpx
except ImportError:  # pragma: no cover - graceful fallback when optional lib absent
    httpx = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover - graceful fallback when optional lib absent
    BeautifulSoup = None

try:
    from browser_contacts import riskbird_detail_url
    from cn_identity import (
        CITY_BY_PREFIX4,
        PROVINCE_BY_CODE,
        SPECIAL_ZONE_TO_REGION,
        classify_city_from_address,
        decode_uscc,
        entity_name_similarity,
        strip_former_name,
        validate_uscc,
    )
    from public_phone_hunt import PLATFORM_EMAIL_BLACKLIST, PLATFORM_PHONE_BLACKLIST, normalize_fragment
    from webcli_runtime import abrowser_eval, abrowser_open, arun_webcli
except ImportError:  # pragma: no cover
    from scripts.browser_contacts import riskbird_detail_url
    from scripts.cn_identity import (
        CITY_BY_PREFIX4,
        PROVINCE_BY_CODE,
        SPECIAL_ZONE_TO_REGION,
        classify_city_from_address,
        decode_uscc,
        entity_name_similarity,
        strip_former_name,
        validate_uscc,
    )
    from scripts.public_phone_hunt import PLATFORM_EMAIL_BLACKLIST, PLATFORM_PHONE_BLACKLIST, normalize_fragment
    from scripts.webcli_runtime import abrowser_eval, abrowser_open, arun_webcli


FREEMAIL_DOMAINS = frozenset({
    "qq.com",
    "163.com",
    "126.com",
    "139.com",
    "sina.com",
    "foxmail.com",
    "gmail.com",
    "aliyun.com",
    "sohu.com",
    "yeah.net",
    "outlook.com",
    "hotmail.com",
    "189.cn",
})

BLACKLISTED_EMAIL_DOMAINS = frozenset({"riskbird.com"})

MASK_CHARS = r"\*xX＊ｘＸ×"
PHONE_CANDIDATE_RE = re.compile(
    rf"(?<![\dA-Za-z{MASK_CHARS}])("
    rf"1[3-9]\d[\d{MASK_CHARS}]{{8}}"
    rf"|[{MASK_CHARS}]{{2,6}}\d{{4,8}}"
    rf"|0\d{{2,3}}[-\s]?[\d{MASK_CHARS}]{{7,8}}"
    rf"|400[-\s]?\d{{3}}[-\s]?\d{{4}}"
    rf")(?![\dA-Za-z{MASK_CHARS}])"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,12}")
URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]+(?::\d+)?(?:/[^\s<>\"'，。；、）)]*)?")
USCC_RE = re.compile(r"\b[0-9A-HJ-NPQRTUWXY]{18}\b")
SHARED_COUNT_RE = re.compile(r"同号企业\s*(\d+)\s*家")
ANNUAL_LABEL_RE = re.compile(r"(20\d{2}\s*年报)")
QCC_PREFIX_RE = re.compile(rf"(?:电话|手机|联系方式)?[:：\s]*(1[3-9]\d|0\d{{2,3}})[{MASK_CHARS}]{{3,}}")
EXPLICIT_CONTACT_LINE_RE = re.compile(
    r"(?:商务|招商|销售|业务)?联系人\s*[:：]?\s*([\u4e00-\u9fa5]{2,5}(?:经理|总监|老板|先生|女士|厂长)?)"
)
LEGAL_REP_ONLY_RE = re.compile(r"法定代表人|法人|股东")
EXPLICIT_CONTACT_ROLE_RE = re.compile(r"联系人|商务|业务|招商|销售")

AUTH_GATE_RE = re.compile(r"(?:请先登录|立即登录|账号登录|扫码登录|login|sso/login|auth_required)", re.I)
CHALLENGE_GATE_RE = re.compile(r"(?:安全验证|人机验证|滑动验证|验证码|captcha|verify\.qcc\.com|challenge_required)", re.I)
RATE_LIMIT_RE = re.compile(r"(?:今日查询额度已用完|额度已用完|访问限制|访问过于频繁|操作太频繁|rate_limited)", re.I)

STATIC_EMAIL_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
AGGREGATOR_FOOTER_RE = re.compile(r"(?:riskbird|qcc\.com|tianyancha|aiqicha|备案|ICP备|版权所有)", re.I)
CORP_SUFFIX_RE = re.compile(r"(?:股份)?有限(?:责任)?公司$|工厂$|厂$|商行$|经营部$|工作室$|中心$")

COMPANY_NAME_EXTRACT_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,22}(?:股份)?(?:有限(?:责任)?公司|制品厂|日用品厂|塑料厂|塑胶厂|电器厂|工艺品厂|实业厂))"
)
NOISE_COMPANY_RE = re.compile(
    r"阿里巴巴|淘宝|天猫|百度|企查查|风鸟|天眼查|爱企查|启信宝|京东|拼多多|抖音|小红书|腾讯|支付宝|蚂蚁|中国工商|国家企业信用"
)
COMMERCE_HINT_RE = re.compile(
    r"家居|日用|卫浴|沐浴|塑胶|塑料|木业|电器|科技|商贸|贸易|电子商务|电商|用品|实业|工贸|百货|个护|清洁|工艺"
)


GENERIC_COMPANY_ONLY_RE = re.compile(
    r"^(?:科技|电子|商务|电子商务|网络|网络科技|信息|信息技术|贸易|商贸|实业|家居|家居用品|日用|日用品|用品|"
    r"卫浴|沐浴|电器|机械|集团|企业|企业管理|管理|文化|文化传播|咨询|开发|制造|包装|塑料|塑胶|国际|发展|服务|运营|"
    r"生物|生物科技|健康|健康科技|医疗|智能|智能科技|品牌|品牌管理|供应链|物流|工贸|百货|服饰|服装|服饰贸易|服装贸易)?"
    r"(?:股份)?(?:有限(?:责任)?公司|制品厂|日用品厂|塑料厂|塑胶厂|电器厂|工艺品厂|实业厂)$"
)
PRE_COMPANY_SPLIT_RE = re.compile(r"(?:隶属于|归属于|属于|旗下|品牌方为|运营方为|生产商为|制造商为|主体为|前身为|是)")
UNRELATED_INDUSTRY_RE = re.compile(r"食品|酒业|火腿|餐饮|房地产|畜牧|矿业|钢铁|煤炭|农药|汽车销售|酒店管理|服饰|服装|五八同城")


def extract_company_candidates_from_text(text, brand_hint=""):
    """Extract plausible Chinese operating/brand company names from search snippets."""
    raw = str(text or "")
    hint = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(brand_hint or "")).lower()
    hint_cn = "".join(re.findall(r"[\u4e00-\u9fa5]+", hint))
    hint_ascii = "".join(re.findall(r"[a-z]{3,}", hint)) if not hint_cn else ""
    scores = {}
    for line in raw.splitlines() or [raw]:
        line_has_ascii = bool(hint_ascii and hint_ascii in line.lower())
        for segment in PRE_COMPANY_SPLIT_RE.split(line):
            for match in COMPANY_NAME_EXTRACT_RE.finditer(segment):
                name = match.group(1).strip()
                if len(name) < 7 or len(name) > 28 or NOISE_COMPANY_RE.search(name):
                    continue
                # Strip leading date-suffix or verb fragments from search snippets (e.g., "日辽宁老汤...")
                name = re.sub(r"^(?:[年月日号于]|关于|来自|位于|由|为|在|的|公司|企业|名称|主体|店铺|旗舰店|官方)+", "", name)
                if len(name) < 7 or GENERIC_COMPANY_ONLY_RE.fullmatch(name):
                    continue
                score = scores.get(name, 0) + 1
                if hint_cn and len(hint_cn) >= 2 and hint_cn in name:
                    score += 6
                if hint_ascii:
                    score += 4 if line_has_ascii else -6
                if COMMERCE_HINT_RE.search(name):
                    score += 3
                if UNRELATED_INDUSTRY_RE.search(name):
                    score -= 8
                scores[name] = score
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))
    return [name for name, score in ranked if score > -4][:5]


async def resolve_company_by_shop_or_brand(
    shop_name,
    brand="",
    session=None,
    db=None,
    job_id="",
    browser_open=None,
    browser_eval=None,
    wait_after_open=4.0,
    sleep_fn=None,
):
    """Discover candidate company full names for a shop/brand via Baidu public snippets.

    Strictly returns non-verified candidates (`role='candidate'`) for follow-up
    Riskbird/QCC/Baidu verification — never claims platform-license verification.
    """
    opener = browser_open or abrowser_open
    evaluator = browser_eval or abrowser_eval
    sleeper = sleep_fn or asyncio.sleep
    query = f'"{shop_name}" 有限公司' if shop_name else f'"{brand}" 有限公司'
    search_url = f"https://www.baidu.com/s?wd={quote(query)}"
    open_res = await opener(session, search_url)
    gate = detect_gate_reason(open_res)
    if gate:
        reason, msg = gate
        if db is not None:
            db.enqueue_gate(job_id, "baidu", "verify_or_wait", reason, target_ref=shop_name, source_url=search_url, message=msg)
        return {"status": reason.lower(), "candidates": [], "source_url": search_url}
    if wait_after_open > 0:
        await sleeper(wait_after_open)
    eval_res = await evaluator(session, BAIDU_EXTRACT_JS)
    gate = detect_gate_reason(eval_res)
    if gate:
        reason, msg = gate
        if db is not None:
            db.enqueue_gate(job_id, "baidu", "verify_or_wait", reason, target_ref=shop_name, source_url=search_url, message=msg)
        return {"status": reason.lower(), "candidates": [], "source_url": search_url}
    blocks = _extract_items(eval_res, ("blocks", "results", "items"))
    combined = "\n".join(f"{b.get('title', '')} {b.get('snippet', '')}" for b in blocks)
    candidates = extract_company_candidates_from_text(combined, brand_hint=brand or shop_name)
    # Fallback search by brand if shop_name quote returned nothing
    if not candidates and brand and brand != shop_name:
        q2 = f"{brand} 官方旗舰店 有限公司"
        url2 = f"https://www.baidu.com/s?wd={quote(q2)}"
        await opener(session, url2)
        if wait_after_open > 0:
            await sleeper(wait_after_open)
        eval2 = await evaluator(session, BAIDU_EXTRACT_JS)
        blocks2 = _extract_items(eval2, ("blocks", "results", "items"))
        combined2 = "\n".join(f"{b.get('title', '')} {b.get('snippet', '')}" for b in blocks2)
        candidates = extract_company_candidates_from_text(combined2, brand_hint=brand)
        search_url = url2
    return {"status": "ok", "candidates": candidates, "source_url": search_url}

RISKBIRD_EXTRACT_JS = (
    "(() => { const cards = [...document.querySelectorAll('.company-container,.search-item,.company-item,[class*=searchItem],[class*=listItem]')]"
    ".slice(0,8).map(el => ({ title: (el.querySelector('a[href*=\"/ent/\"],a,h3,h4')?.innerText||'').trim(),"
    " url: el.querySelector('a[href*=\"/ent/\"]')?.href || '',"
    " text: (el.innerText||'').slice(0,1200) }));"
    " return { url: location.href, bodyLength: (document.body?.innerText||'').trim().length, cards, text: (document.body?.innerText||'').slice(0,2500) }; })()"
)
QCC_EXTRACT_JS = (
    "(() => { const rawNodes = [...document.querySelectorAll('table.ntable tr,.search-cell,.maininfo,tr')];"
    " const seen = new Set(); const rows = [];"
    " for (const el of rawNodes) {"
    "   const txt = (el.innerText||'').trim();"
    "   if (txt.length < 20 || txt.length > 3000) continue;"
    "   const link = el.querySelector('a[href*=\"/firm/\"],a.title');"
    "   if (!link && !txt.includes('统一社会信用代码')) continue;"
    "   const key = txt.slice(0, 80); if (seen.has(key)) continue; seen.add(key);"
    "   rows.push({ title: (link?.innerText||txt.split('\\n')[0]||'').trim(), url: link?.href || '', text: txt.slice(0,1200) });"
    "   if (rows.length >= 10) break;"
    " }"
    " return { url: location.href, bodyLength: (document.body?.innerText||'').trim().length, cards: rows, text: (document.body?.innerText||'').slice(0,2500) }; })()"
)
BAIDU_EXTRACT_JS = (
    "(() => { const blocks = [...document.querySelectorAll('#content_left .result,#content_left .c-container')]"
    ".slice(0,12).map(el => ({ title: (el.querySelector('h3')?.innerText||'').trim(),"
    " url: el.querySelector('h3 a,a')?.href || '',"
    " snippet: (el.innerText||'').slice(0,1000) }));"
    " return { url: location.href, bodyLength: (document.body?.innerText||'').trim().length, blocks }; })()"
)


def _extract_items(payload, keys):
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in keys:
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _norm_digits(value):
    digits = re.sub(r"[\s\-—–()（）]+", "", str(value or ""))
    if digits.startswith("+86"):
        digits = digits[3:]
    elif digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


EIGHT_DIGIT_AREA_CODES = {
    "010", "020", "021", "022", "023", "024", "025", "027", "028", "029",
    "0571", "0574", "0577", "0579", "0576", "0512", "0510", "0591", "0592", "0595",
    "0531", "0532", "0755", "0757", "0769", "0731", "0371", "0551",
}
REPEATED_DIGITS_RE = re.compile(r"(\d)\1{5,}")


def is_plausible_unmasked_phone(digits):
    """Reject obvious fake placeholders (e.g. 020-88888888) and truncated major-city landlines (e.g. 0571-8886666)."""
    d = _norm_digits(digits)
    if not d or not d.isdigit():
        return False
    if REPEATED_DIGITS_RE.search(d):
        return False
    if d.startswith("0"):
        for code in (d[:3], d[:4]):
            if code in EIGHT_DIGIT_AREA_CODES:
                local = d[len(code):]
                if len(local) != 8:
                    return False
                break
    return True


def extract_phone_candidates(text):
    """Extract full and masked phone fragments, skipping platform blacklists and fake placeholders."""
    raw_text = str(text or "")
    seen = set()
    results = []
    for match in PHONE_CANDIDATE_RE.finditer(raw_text):
        token = match.group(1).strip()
        pattern = normalize_fragment(token)
        if not pattern or pattern in seen:
            continue
        if "*" in pattern:
            if not (7 <= len(pattern) <= 13 and len(re.sub(r"\*", "", pattern)) >= 3):
                continue
        else:
            digits = _norm_digits(pattern)
            if digits in PLATFORM_PHONE_BLACKLIST or not is_plausible_unmasked_phone(digits):
                continue
        seen.add(pattern)
        results.append(token)
    return results


def extract_emails(text):
    """Extract valid corporate/personal emails, filtering platform blacklists."""
    raw_text = str(text or "")
    seen = set()
    out = []
    for match in EMAIL_RE.finditer(raw_text):
        email = match.group(0).strip().rstrip(".,;)")
        lowered = email.lower()
        if lowered in PLATFORM_EMAIL_BLACKLIST or lowered.endswith(STATIC_EMAIL_EXTS):
            continue
        if lowered in seen:
            continue
        seen.add(lowered)
        out.append(email)
    return out


def extract_shared_count(text):
    match = SHARED_COUNT_RE.search(str(text or ""))
    return int(match.group(1)) if match else None


def _extract_label(text):
    match = ANNUAL_LABEL_RE.search(str(text or ""))
    return re.sub(r"\s+", "", match.group(1)) if match else ""


def _extract_uscc(item):
    for key in ("credit_code", "uscc", "unified_social_credit_code"):
        val = str(item.get(key, "") or "").strip().upper()
        if val:
            return val
    blob = " ".join(str(item.get(k, "") or "") for k in ("text", "snippet", "title"))
    match = USCC_RE.search(blob.upper())
    return match.group(0) if match else ""


def detect_gate_reason(payload):
    """Detect login/challenge/rate-limit gates from browser open/eval payloads."""
    if isinstance(payload, dict):
        url = str(payload.get("url", "") or "")
        text = " ".join(str(payload.get(k, "") or "") for k in ("status", "reason", "error", "message", "text"))
        blob = f"{url} {text}"
    else:
        blob = str(payload or "")
    if not blob.strip():
        return None
    if RATE_LIMIT_RE.search(blob):
        return ("RATE_LIMITED", blob[:240].strip())
    if CHALLENGE_GATE_RE.search(blob):
        return ("CHALLENGE_REQUIRED", blob[:240].strip())
    if AUTH_GATE_RE.search(blob):
        return ("AUTH_REQUIRED", blob[:240].strip())
    return None


def _core_brand_token(company_name):
    cleaned = strip_former_name(company_name)
    cleaned = re.sub(r"[\s（）()·•,，。\-—–]", "", cleaned)
    cleaned = CORP_SUFFIX_RE.sub("", cleaned)
    for province in PROVINCE_BY_CODE.values():
        short = province.rstrip("省市自治区壮族回族维吾尔")
        if cleaned.startswith(province):
            cleaned = cleaned[len(province):]
            break
        if len(short) >= 2 and cleaned.startswith(short):
            cleaned = cleaned[len(short):]
            break
    for city_name in CITY_BY_PREFIX4.values():
        short = city_name.rstrip("市")
        if cleaned.startswith(city_name):
            cleaned = cleaned[len(city_name):]
            break
        if len(short) >= 2 and cleaned.startswith(short):
            cleaned = cleaned[len(short):]
            break
    return cleaned


def _find_mentioned_regions(text):
    """Find (provinces, cities) explicitly mentioned in text."""
    s = str(text or "")
    provs = set()
    cities = set()
    for kw, prov, city in SPECIAL_ZONE_TO_REGION:
        if kw in s:
            provs.add(prov)
            cities.add(city)
    for prov in PROVINCE_BY_CODE.values():
        short = prov.rstrip("省市自治区壮族回族维吾尔")
        if prov in s or (len(short) >= 2 and short in s):
            provs.add(prov)
    for code4, city_name in CITY_BY_PREFIX4.items():
        short = city_name.rstrip("市")
        if city_name in s or (len(short) >= 2 and short in s):
            cities.add(city_name)
            provs.add(PROVINCE_BY_CODE.get(code4[:2], ""))
    provs.discard("")
    return provs, cities


class RiskbirdLaneCollector:
    """Riskbird web collector with quota reservation, interval guard, and gate safety."""

    SITE = "riskbird"

    def __init__(
        self,
        min_interval=20.0,
        daily_limit=50,
        reserved_quota=5,
        browser_open=None,
        browser_eval=None,
        sleep_fn=None,
        clock_fn=None,
        wait_after_open=0.0,
        fetch_detail=False,
        detail_runner=None,
    ):
        self.min_interval = float(min_interval)
        self.daily_limit = int(daily_limit)
        self.reserved_quota = int(reserved_quota)
        self._browser_open = browser_open or abrowser_open
        self._browser_eval = browser_eval or abrowser_eval
        self._sleep = sleep_fn or asyncio.sleep
        self._clock = clock_fn or (lambda: datetime.now(timezone.utc).timestamp())
        self.wait_after_open = max(0.0, float(wait_after_open))
        self.fetch_detail = bool(fetch_detail)
        self._detail_runner = detail_runner or arun_webcli

    def parse_riskbird_search_cards(self, payload, company_name, credit_code=""):
        cards = _extract_items(payload, ("cards", "results", "items", "data"))
        target_name = strip_former_name(company_name)
        target_code = str(credit_code or "").strip().upper()
        best = None
        best_rank = (-1, 0.0)
        candidates = []

        for card in cards:
            raw_title = str(card.get("title") or card.get("company_name") or card.get("name") or "")
            cleaned_title = strip_former_name(raw_title)
            card_code = _extract_uscc(card)
            raw_url = str(card.get("url") or card.get("detail_url") or "")
            clean_url = ""
            if raw_url:
                try:
                    clean_url = riskbird_detail_url(raw_url)
                except ValueError:
                    clean_url = ""

            sim = entity_name_similarity(target_name, cleaned_title)
            match_type = ""
            score = (0, sim["char_ratio"])
            if target_code and card_code and target_code == card_code:
                match_type = "credit_code_exact"
                score = (3, 1.0)
            elif target_name and cleaned_title == target_name:
                match_type = "name_exact"
                score = (2, 1.0)
            elif sim["likely_typo_match"] or sim["char_ratio"] >= 0.85:
                match_type = "homophone_or_typo"
                score = (1, sim["pinyin_ratio"])

            entry = {
                "title": cleaned_title,
                "credit_code": card_code,
                "detail_url": clean_url,
                "match_type": match_type,
                "similarity": sim,
                "text": str(card.get("text") or card.get("snippet") or ""),
            }
            candidates.append(entry)
            if score[0] > 0 and score > best_rank:
                best = entry
                best_rank = score

        if best is None:
            return {
                "matched": None,
                "match_type": "",
                "detail_url": "",
                "fragments": [],
                "emails": [],
                "trademarks": [],
                "candidates": candidates,
            }

        blob = f"{best['title']} {best['text']}"
        shared_cnt = extract_shared_count(blob)
        label = _extract_label(blob)
        fragments = []
        for val in extract_phone_candidates(blob):
            frag = {"value": val, "source": "riskbird_web", "label": label}
            if best["detail_url"]:
                frag["source_url"] = best["detail_url"]
            if shared_cnt is not None:
                frag["shared_entity_count"] = shared_cnt
            fragments.append(frag)

        ip_info = self.parse_riskbird_ip_text(blob)
        return {
            "matched": best,
            "match_type": best["match_type"],
            "detail_url": best["detail_url"],
            "fragments": fragments,
            "emails": extract_emails(blob),
            "shared_entity_count": shared_cnt,
            "trademarks": ip_info["trademarks"],
            "trademark_count": ip_info["trademark_count"],
            "candidates": candidates,
        }

    def parse_riskbird_ip_text(self, raw_text):
        text = str(raw_text or "")
        count = 0
        m_cnt = re.search(r"(?:商标信息|商标)\s*[（(]?\s*(\d+)\s*[）)]?(?:条|个)?", text)
        if m_cnt:
            count = int(m_cnt.group(1))
        else:
            m_cnt2 = re.search(r"共\s*(\d+)\s*个商标", text)
            if m_cnt2:
                count = int(m_cnt2.group(1))

        trademarks = []
        for m in re.finditer(r"已注册商标\s*[:：]\s*([^\n\r]+)", text):
            raw_list = m.group(1)
            for item in re.split(r"[、，,;/；|]+", raw_list):
                name = item.strip()
                if name and len(name) <= 40 and name not in trademarks:
                    trademarks.append(name)
        return {
            "trademark_count": max(count, len(trademarks)),
            "trademarks": trademarks,
            "raw_length": len(text),
        }

    async def fetch(self, entity, session, db, job_id, priority=3):
        company_name = entity.get("company_name") or entity.get("company") or ""
        credit_code = entity.get("credit_code", "")
        remaining = db.quota_remaining(self.SITE, self.daily_limit)
        if remaining <= 0 or (priority > 2 and remaining <= self.reserved_quota):
            return {
                "status": "quota_skipped",
                "quota_remaining": remaining,
                "fragments": [],
                "emails": [],
                "trademarks": [],
                "gate_enqueued": False,
            }

        now = self._clock()
        last = db.get_last_call(self.SITE)
        if self.min_interval > 0 and last > 0 and (now - last) < self.min_interval:
            await self._sleep(self.min_interval - (now - last))

        search_url = f"https://www.riskbird.com/search/company?keyword={quote(company_name)}"
        open_res = await self._browser_open(session, search_url)
        gate = detect_gate_reason(open_res)
        if gate:
            reason, msg = gate
            gate_id = db.enqueue_gate(
                job_id, self.SITE, "verify_or_login", reason,
                target_ref=company_name, source_url=search_url, message=msg,
            )
            return {
                "status": reason.lower(),
                "gate_id": gate_id,
                "gate_enqueued": True,
                "fragments": [],
                "emails": [],
                "trademarks": [],
            }

        if self.wait_after_open > 0:
            await self._sleep(self.wait_after_open)

        eval_res = await self._browser_eval(session, RISKBIRD_EXTRACT_JS)
        gate = detect_gate_reason(eval_res)
        if gate:
            reason, msg = gate
            gate_id = db.enqueue_gate(
                job_id, self.SITE, "verify_or_login", reason,
                target_ref=company_name, source_url=search_url, message=msg,
            )
            return {
                "status": reason.lower(),
                "gate_id": gate_id,
                "gate_enqueued": True,
                "fragments": [],
                "emails": [],
                "trademarks": [],
            }

        db.try_consume_quota(self.SITE, self.daily_limit, count=1)
        db.record_last_call(self.SITE, timestamp=self._clock())
        parsed = self.parse_riskbird_search_cards(eval_res, company_name, credit_code=credit_code)

        # Optionally follow up with verified `webcli riskbird company` detail adapter
        if self.fetch_detail and parsed.get("detail_url"):
            resolved_code = (parsed.get("matched") or {}).get("credit_code") or credit_code
            resolved_name = (parsed.get("matched") or {}).get("title") or company_name
            if resolved_code and resolved_name:
                if self.min_interval > 0:
                    await self._sleep(self.min_interval)
                try:
                    detail_args = [
                        "riskbird", "company", parsed["detail_url"],
                        "--company", resolved_name,
                        "--credit-code", resolved_code,
                        "-f", "json",
                    ]
                    detail_raw = await self._detail_runner(detail_args, timeout=130)
                    detail_obj = (
                        detail_raw[0]
                        if isinstance(detail_raw, list) and len(detail_raw) == 1
                        else detail_raw
                    )
                    if isinstance(detail_obj, dict):
                        for ph in detail_obj.get("phones") or []:
                            if str(ph or "").strip():
                                parsed["fragments"].append({
                                    "value": str(ph).strip(),
                                    "source": "riskbird_web",
                                    "source_url": parsed["detail_url"],
                                    "label": "风鸟详情页公示",
                                })
                        for em in detail_obj.get("emails") or []:
                            if str(em or "").strip() and em not in parsed["emails"]:
                                parsed["emails"].append(str(em).strip())
                        parsed["detail"] = detail_obj
                        db.record_last_call(self.SITE, timestamp=self._clock())
                except Exception as exc:
                    gate = detect_gate_reason(str(exc))
                    if gate:
                        reason, msg = gate
                        db.enqueue_gate(
                            job_id, self.SITE, "verify_or_login", reason,
                            target_ref=resolved_name, source_url=parsed["detail_url"], message=msg,
                        )
                        parsed["detail_gate"] = reason

        return {
            "status": "ok",
            "gate_enqueued": False,
            **parsed,
        }


class QccLaneCollector:
    """QCC search collector with institution-USCC filtering and blank-page breaker."""

    SITE = "qcc"

    def __init__(
        self,
        round_budget=18,
        blank_trip=3,
        browser_open=None,
        browser_eval=None,
        cooldown_seconds=3600,
        wait_after_open=0.0,
        sleep_fn=None,
    ):
        self.round_budget = int(round_budget)
        self.blank_trip = int(blank_trip)
        self.cooldown_seconds = int(cooldown_seconds)
        self._browser_open = browser_open or abrowser_open
        self._browser_eval = browser_eval or abrowser_eval
        self.wait_after_open = max(0.0, float(wait_after_open))
        self._sleep = sleep_fn or asyncio.sleep
        self.requests_used = 0
        self.consecutive_blanks = 0

    def parse_qcc_search_cards(self, payload, company_name, credit_code=""):
        cards = _extract_items(payload, ("cards", "results", "items", "data"))
        target_name = strip_former_name(company_name)
        target_code = str(credit_code or "").strip().upper()
        filtered_institutions = []
        best = None
        best_rank = (-1, 0.0)

        for card in cards:
            card_code = _extract_uscc(card)
            if card_code:
                info = decode_uscc(card_code)
                if info["is_institution"]:
                    filtered_institutions.append({
                        "title": str(card.get("title", "") or ""),
                        "credit_code": card_code,
                        "category": info["category"],
                        "reason": "institution_uscc_filtered",
                    })
                    continue

            raw_title = str(card.get("title") or card.get("company_name") or "")
            cleaned_title = strip_former_name(raw_title)
            sim = entity_name_similarity(target_name, cleaned_title)
            score = (0, sim["char_ratio"])
            if target_code and card_code and target_code == card_code:
                score = (3, 1.0)
            elif target_name and cleaned_title == target_name:
                score = (2, 1.0)
            elif sim["likely_typo_match"] or sim["char_ratio"] >= 0.85:
                score = (1, sim["pinyin_ratio"])
            if score[0] > 0 and score > best_rank:
                best = {**card, "_title": cleaned_title, "_code": card_code}
                best_rank = score

        if best is None:
            return {
                "matched": None,
                "phone_prefixes": [],
                "fragments": [],
                "emails": [],
                "websites": [],
                "shared_entity_count": None,
                "filtered_institutions": filtered_institutions,
            }

        blob = f"{best['_title']} {best.get('text', '')} {best.get('snippet', '')}"
        prefixes = sorted({m.group(1) for m in QCC_PREFIX_RE.finditer(blob)})
        if isinstance(best.get("phone_prefix"), str) and best["phone_prefix"].strip():
            prefixes = sorted(set(prefixes) | {best["phone_prefix"].strip()})

        shared_cnt = extract_shared_count(blob)
        source_url = str(best.get("url", "") or "")
        label = _extract_label(blob)
        fragments = []
        for val in extract_phone_candidates(blob):
            frag = {"value": val, "source": "qcc_web", "label": label}
            if source_url:
                frag["source_url"] = source_url
            if shared_cnt is not None:
                frag["shared_entity_count"] = shared_cnt
            fragments.append(frag)

        websites = []
        for m in URL_RE.finditer(blob):
            u = m.group(0).rstrip(".,;)")
            host = (urlsplit(u).hostname or "").lower()
            if host and "qcc.com" not in host and u not in websites:
                websites.append(u)

        return {
            "matched": {"title": best["_title"], "credit_code": best["_code"], "url": source_url},
            "phone_prefixes": prefixes,
            "fragments": fragments,
            "emails": extract_emails(blob),
            "websites": websites,
            "shared_entity_count": shared_cnt,
            "filtered_institutions": filtered_institutions,
        }

    async def fetch(self, entity, session, db, job_id):
        company_name = entity.get("company_name") or entity.get("company") or ""
        credit_code = entity.get("credit_code", "")
        if db.is_circuit_open(self.SITE):
            return {
                "status": "circuit_open",
                "phone_prefixes": [],
                "fragments": [],
                "emails": [],
                "websites": [],
                "filtered_institutions": [],
            }
        if self.requests_used >= self.round_budget:
            return {
                "status": "round_budget_exhausted",
                "phone_prefixes": [],
                "fragments": [],
                "emails": [],
                "websites": [],
                "filtered_institutions": [],
            }

        self.requests_used += 1
        search_url = f"https://www.qcc.com/web/search?key={quote(company_name)}"
        open_res = await self._browser_open(session, search_url)
        gate = detect_gate_reason(open_res)
        if gate:
            reason, msg = gate
            if reason == "RATE_LIMITED":
                db.trip_circuit_breaker(self.SITE, "rate_limited", self.cooldown_seconds)
            gate_id = db.enqueue_gate(
                job_id, self.SITE, "verify_or_wait", reason,
                target_ref=company_name, source_url=search_url, message=msg,
            )
            return {"status": reason.lower(), "gate_id": gate_id, "gate_enqueued": True,
                    "phone_prefixes": [], "fragments": [], "emails": [], "websites": []}

        if self.wait_after_open > 0:
            await self._sleep(self.wait_after_open)

        eval_res = await self._browser_eval(session, QCC_EXTRACT_JS)
        gate = detect_gate_reason(eval_res)
        if gate:
            reason, msg = gate
            if reason == "RATE_LIMITED":
                db.trip_circuit_breaker(self.SITE, "rate_limited", self.cooldown_seconds)
            gate_id = db.enqueue_gate(
                job_id, self.SITE, "verify_or_wait", reason,
                target_ref=company_name, source_url=search_url, message=msg,
            )
            return {"status": reason.lower(), "gate_id": gate_id, "gate_enqueued": True,
                    "phone_prefixes": [], "fragments": [], "emails": [], "websites": []}

        body_len = eval_res.get("bodyLength") if isinstance(eval_res, dict) else None
        if body_len == 0:
            self.consecutive_blanks += 1
            if self.consecutive_blanks >= self.blank_trip:
                db.trip_circuit_breaker(self.SITE, "blank_pages_x3", self.cooldown_seconds)
                db.enqueue_gate(
                    job_id, self.SITE, "check_qcc_session", "CIRCUIT_TRIPPED",
                    target_ref=company_name, source_url=search_url,
                    message=f"QCC returned {self.consecutive_blanks} consecutive blank pages",
                )
                return {"status": "circuit_tripped", "phone_prefixes": [], "fragments": [],
                        "emails": [], "websites": [], "filtered_institutions": []}
            return {"status": "blank_page", "phone_prefixes": [], "fragments": [],
                    "emails": [], "websites": [], "filtered_institutions": []}

        self.consecutive_blanks = 0
        db.record_last_call(self.SITE)
        parsed = self.parse_qcc_search_cards(eval_res, company_name, credit_code=credit_code)
        return {"status": "ok", "gate_enqueued": False, **parsed}


class BaiduPublicHuntCollector:
    """Baidu public search collector with source tagging and cross-city guard."""

    SOURCE_TAGS = (
        "aiqicha_card",
        "tianyancha_card",
        "qcc_snapshot",
        "yellowurl",
        "baidu_baike",
        "baidu_poi",
        "baidu_card",
    )

    def __init__(self, browser_open=None, browser_eval=None, wait_after_open=0.0, sleep_fn=None):
        self._browser_open = browser_open or abrowser_open
        self._browser_eval = browser_eval or abrowser_eval
        self.wait_after_open = max(0.0, float(wait_after_open))
        self._sleep = sleep_fn or asyncio.sleep

    @staticmethod
    def _tag_source(url, title, snippet):
        u = str(url or "").lower()
        txt = f"{title} {snippet}"
        if "aiqicha.baidu.com" in u or "爱企查" in txt:
            return "aiqicha_card"
        if "tianyancha.com" in u or "天眼查" in txt:
            return "tianyancha_card"
        if "qcc.com" in u or "企查查" in txt:
            return "qcc_snapshot"
        if "yellowurl.cn" in u:
            return "yellowurl"
        if "baike.baidu.com" in u or "百度百科" in txt:
            return "baidu_baike"
        if "map.baidu.com" in u or "百度地图" in txt:
            return "baidu_poi"
        if any(k in u for k in ("shunqi", "11467", "huyi")):
            return "yellowpage"
        return "baidu_card"

    def parse_baidu_blocks(self, payload, company_name, address="", credit_code=""):
        blocks = _extract_items(payload, ("blocks", "results", "items", "data"))
        target_loc = classify_city_from_address(address or company_name, credit_code)
        target_prov = target_loc["province"]
        target_city = target_loc["city"]
        target_code = str(credit_code or "").strip().upper()
        core_token = _core_brand_token(company_name)

        fragments = []
        emails = []
        shared_counts = []
        accepted = []
        rejected = []

        for block in blocks:
            title = str(block.get("title") or "")
            url = str(block.get("url") or "")
            snippet = str(block.get("snippet") or block.get("text") or "")
            blob = f"{title} {snippet}"

            if target_code and target_code in blob.upper():
                is_cross_city = False
            else:
                title_provs, title_cities = _find_mentioned_regions(title)
                blob_provs, blob_cities = _find_mentioned_regions(blob)
                is_cross_city = False
                if target_prov and title_provs and target_prov not in title_provs:
                    is_cross_city = True
                elif target_city and title_cities and target_city not in title_cities:
                    is_cross_city = True
                elif (target_prov or target_city) and not (title_provs or title_cities) and (blob_provs or blob_cities):
                    if target_prov and target_prov not in blob_provs:
                        is_cross_city = True
                    elif target_city and blob_cities and target_city not in blob_cities:
                        is_cross_city = True
                # Extra explicit `<region><core_token>` cross-check against snippet
                if not is_cross_city and core_token and len(core_token) >= 2:
                    if target_prov and target_prov not in blob_provs and blob_provs and core_token in blob:
                        is_cross_city = True

            if is_cross_city:
                rejected.append({
                    "title": title,
                    "url": url,
                    "reason": "cross_city_contamination",
                })
                continue

            source_tag = self._tag_source(url, title, snippet)
            label = str(block.get("label") or _extract_label(blob) or "")
            shared_cnt = extract_shared_count(blob)
            if shared_cnt is not None:
                shared_counts.append(shared_cnt)

            block_frags = extract_phone_candidates(blob)
            for val in block_frags:
                frag = {"value": val, "source": source_tag, "label": label}
                if url:
                    frag["source_url"] = url
                if shared_cnt is not None:
                    frag["shared_entity_count"] = shared_cnt
                fragments.append(frag)

            for em in extract_emails(blob):
                if em not in emails:
                    emails.append(em)

            accepted.append({
                "title": title,
                "url": url,
                "source": source_tag,
                "phones": block_frags,
            })

        return {
            "fragments": fragments,
            "emails": emails,
            "shared_entity_count": max(shared_counts) if shared_counts else None,
            "accepted_blocks": accepted,
            "rejected_blocks": rejected,
        }

    async def fetch(self, entity, session, db, job_id):
        company_name = entity.get("company_name") or entity.get("company") or ""
        address = entity.get("address", "")
        credit_code = entity.get("credit_code", "")
        search_url = f"https://www.baidu.com/s?wd={quote(f'{company_name} 电话')}"
        open_res = await self._browser_open(session, search_url)
        gate = detect_gate_reason(open_res)
        if gate:
            reason, msg = gate
            gate_id = db.enqueue_gate(
                job_id, "baidu", "verify_or_wait", reason,
                target_ref=company_name, source_url=search_url, message=msg,
            )
            return {"status": reason.lower(), "gate_id": gate_id, "gate_enqueued": True,
                    "fragments": [], "emails": [], "accepted_blocks": [], "rejected_blocks": []}

        if self.wait_after_open > 0:
            await self._sleep(self.wait_after_open)

        eval_res = await self._browser_eval(session, BAIDU_EXTRACT_JS)
        gate = detect_gate_reason(eval_res)
        if gate:
            reason, msg = gate
            gate_id = db.enqueue_gate(
                job_id, "baidu", "verify_or_wait", reason,
                target_ref=company_name, source_url=search_url, message=msg,
            )
            return {"status": reason.lower(), "gate_id": gate_id, "gate_enqueued": True,
                    "fragments": [], "emails": [], "accepted_blocks": [], "rejected_blocks": []}

        db.record_last_call("baidu")
        parsed = self.parse_baidu_blocks(eval_res, company_name, address=address, credit_code=credit_code)
        return {"status": "ok", "gate_enqueued": False, **parsed}


class StaticWebCollector:
    """Zero-browser async HTTP collector for official websites and yellowurl."""

    def __init__(self, max_concurrency=4, timeout=8.0, http_client=None):
        self.max_concurrency = int(max_concurrency)
        self.timeout = float(timeout)
        self._http_client = http_client

    def derive_official_domains(self, emails):
        seen = set()
        urls = []
        for email in emails or []:
            cleaned = str(email or "").strip().lower()
            if "@" not in cleaned:
                continue
            domain = cleaned.split("@", 1)[1].strip(".")
            if not domain or domain in FREEMAIL_DOMAINS or domain in BLACKLISTED_EMAIL_DOMAINS:
                continue
            if not re.fullmatch(r"[a-z0-9\-]+(?:\.[a-z0-9\-]+)+", domain):
                continue
            if domain not in seen:
                seen.add(domain)
                urls.append(f"https://{domain}")
        return urls

    def yellowurl_candidate(self, credit_code):
        code = str(credit_code or "").strip().upper()
        if not validate_uscc(code):
            return ""
        if decode_uscc(code)["is_institution"]:
            return ""
        return f"https://{code.lower()}.yellowurl.cn/"

    def extract_contacts_from_html(self, html_text, source_url, company_name):
        html = str(html_text or "")
        if BeautifulSoup is not None:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            for footer in soup.find_all("footer"):
                footer_txt = footer.get_text(" ", strip=True)
                has_black_phone = any(p in re.sub(r"[\s\-]", "", footer_txt) for p in PLATFORM_PHONE_BLACKLIST)
                has_black_email = any(e in footer_txt.lower() for e in PLATFORM_EMAIL_BLACKLIST)
                if has_black_phone or has_black_email or AGGREGATOR_FOOTER_RE.search(footer_txt):
                    footer.decompose()
            text = soup.get_text("\n", strip=True)
        else:
            no_scripts = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
            no_footer = re.sub(
                r"<footer[^>]*>.*?</footer>",
                lambda m: "" if (
                    AGGREGATOR_FOOTER_RE.search(m.group(0))
                    or any(e in m.group(0).lower() for e in PLATFORM_EMAIL_BLACKLIST)
                    or any(p in m.group(0) for p in PLATFORM_PHONE_BLACKLIST)
                ) else m.group(0),
                no_scripts,
                flags=re.S | re.I,
            )
            text = re.sub(r"<[^>]+>", "\n", no_footer)

        source_tag = "yellowurl" if "yellowurl.cn" in str(source_url or "").lower() else "official_website"
        fragments = [
            {"value": val, "source": source_tag, "source_url": source_url, "label": ""}
            for val in extract_phone_candidates(text)
        ]
        emails = extract_emails(text)

        contact_evidence = []
        now_iso = datetime.now(timezone.utc).isoformat()
        for line in text.splitlines():
            line_clean = line.strip()
            if not line_clean:
                continue
            if LEGAL_REP_ONLY_RE.search(line_clean) and not EXPLICIT_CONTACT_ROLE_RE.search(line_clean):
                continue
            m_person = EXPLICIT_CONTACT_LINE_RE.search(line_clean)
            if not m_person:
                continue
            person = m_person.group(1).strip()
            for val in extract_phone_candidates(line_clean):
                if "*" in normalize_fragment(val):
                    continue
                contact_evidence.append({
                    "phone": normalize_fragment(val),
                    "person": person,
                    "role": "商务联系人" if "商务" in line_clean else ("招商联系人" if "招商" in line_clean else "联系人"),
                    "company": company_name,
                    "source_url": source_url,
                    "association": "explicit",
                    "excerpt": line_clean[:240],
                    "captured_at": now_iso,
                })

        return {
            "source": source_tag,
            "source_url": source_url,
            "fragments": fragments,
            "emails": emails,
            "contact_evidence": contact_evidence,
        }

    async def _fetch_one(self, client, url, company_name, sem):
        async with sem:
            try:
                resp = await client.get(url)
            except Exception:
                return None
            if getattr(resp, "status_code", 0) != 200:
                return None
            body = getattr(resp, "text", "") or ""
            if not body.strip():
                return None
            return self.extract_contacts_from_html(body, url, company_name)

    async def fetch(self, entity, emails=None, http_client=None):
        company_name = entity.get("company_name") or entity.get("company") or ""
        credit_code = entity.get("credit_code", "")
        seed_emails = list(emails or entity.get("emails") or [])
        targets = []
        for base in self.derive_official_domains(seed_emails):
            for path in ("", "/contact", "/contact.html"):
                url = f"{base}{path}"
                if url not in targets:
                    targets.append(url)
        yurl = self.yellowurl_candidate(credit_code)
        if yurl and yurl not in targets:
            targets.append(yurl)

        if not targets:
            return {
                "status": "no_targets",
                "fragments": [],
                "emails": [],
                "contact_evidence": [],
                "visited": [],
            }

        client = http_client or self._http_client
        owns_client = False
        if client is None:
            if httpx is None:
                return {
                    "status": "httpx_unavailable",
                    "fragments": [],
                    "emails": [],
                    "contact_evidence": [],
                    "visited": [],
                }
            client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)
            owns_client = True

        sem = asyncio.Semaphore(max(1, self.max_concurrency))
        try:
            results = await asyncio.gather(
                *(self._fetch_one(client, url, company_name, sem) for url in targets),
                return_exceptions=True,
            )
        finally:
            if owns_client:
                await client.aclose()

        fragments = []
        found_emails = []
        evidence = []
        visited = []
        for url, res in zip(targets, results):
            if not isinstance(res, dict):
                continue
            visited.append(url)
            fragments.extend(res["fragments"])
            for em in res["emails"]:
                if em not in found_emails:
                    found_emails.append(em)
            evidence.extend(res["contact_evidence"])

        return {
            "status": "ok",
            "fragments": fragments,
            "emails": found_emails,
            "contact_evidence": evidence,
            "visited": visited,
        }
