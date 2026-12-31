"""Offline Chinese corporate identity, USCC (GB 32100-2015), phone geo, and fuzzy matching.

Integrates vetted open-source libraries with graceful stdlib fallback:
- `phonenumbers` (Apache-2.0, Google libphonenumber): 0ms offline mobile & landline city/carrier lookup.
- `pypinyin` (MIT): Chinese homophone detection for license OCR typo rescue (e.g. 莺珞 vs 茑珞).
- `rapidfuzz` (MIT): Fast edit-distance similarity (falls back to `difflib.SequenceMatcher`).
- GB 32100-2015 USCC weighted mod-31 validation + MCA province/prefecture adcode table (no heavy deps).
"""

import difflib
import re

try:
    import phonenumbers
    from phonenumbers import carrier as _pn_carrier
    from phonenumbers import geocoder as _pn_geocoder
except ImportError:  # pragma: no cover - graceful fallback when optional lib absent
    phonenumbers = None
    _pn_carrier = None
    _pn_geocoder = None

try:
    from pypinyin import lazy_pinyin as _lazy_pinyin
except ImportError:  # pragma: no cover
    _lazy_pinyin = None

try:
    from rapidfuzz import fuzz as _rf_fuzz
except ImportError:  # pragma: no cover
    _rf_fuzz = None


USCC_ALPHABET = "0123456789ABCDEFGHJKLMNPQRTUWXY"
USCC_VALUE = {ch: idx for idx, ch in enumerate(USCC_ALPHABET)}
USCC_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)

USCC_CATEGORY_MAP = {
    "91": "enterprise",
    "92": "individual_business",
    "93": "cooperative",
    "11": "government",
    "12": "institution",
    "13": "institution",
    "51": "social_org",
    "52": "private_non_enterprise",
    "53": "foundation",
}

PROVINCE_BY_CODE = {
    "11": "北京市", "12": "天津市", "13": "河北省", "14": "山西省", "15": "内蒙古自治区",
    "21": "辽宁省", "22": "吉林省", "23": "黑龙江省",
    "31": "上海市", "32": "江苏省", "33": "浙江省", "34": "安徽省", "35": "福建省", "36": "江西省", "37": "山东省",
    "41": "河南省", "42": "湖北省", "43": "湖南省", "44": "广东省", "45": "广西壮族自治区", "46": "海南省",
    "50": "重庆市", "51": "四川省", "52": "贵州省", "53": "云南省", "54": "西藏自治区",
    "61": "陕西省", "62": "甘肃省", "63": "青海省", "64": "宁夏回族自治区", "65": "新疆维吾尔自治区",
}

DIRECT_MUNICIPALITIES = {"北京市", "天津市", "上海市", "重庆市"}

# MCA 4-digit prefecture codes covering major e-commerce & manufacturing belts nationwide
CITY_BY_PREFIX4 = {
    "1101": "北京市", "1201": "天津市", "3101": "上海市", "5001": "重庆市", "5002": "重庆市",
    # 河北
    "1301": "石家庄市", "1302": "唐山市", "1304": "邯郸市", "1305": "邢台市", "1306": "保定市", "1309": "沧州市", "1310": "廊坊市",
    # 辽宁
    "2101": "沈阳市", "2102": "大连市",
    # 江苏
    "3201": "南京市", "3202": "无锡市", "3203": "徐州市", "3204": "常州市", "3205": "苏州市",
    "3206": "南通市", "3207": "连云港市", "3208": "淮安市", "3209": "盐城市", "3210": "扬州市",
    "3211": "镇江市", "3212": "泰州市", "3213": "宿迁市",
    # 浙江
    "3301": "杭州市", "3302": "宁波市", "3303": "温州市", "3304": "嘉兴市", "3305": "湖州市",
    "3306": "绍兴市", "3307": "金华市", "3308": "衢州市", "3309": "舟山市", "3310": "台州市", "3311": "丽水市",
    # 安徽
    "3401": "合肥市", "3402": "芜湖市", "3403": "蚌埠市", "3408": "安庆市", "3411": "滁州市", "3412": "阜阳市", "3418": "宣城市",
    # 福建
    "3501": "福州市", "3502": "厦门市", "3503": "莆田市", "3505": "泉州市", "3506": "漳州市", "3509": "宁德市",
    # 江西
    "3601": "南昌市", "3604": "九江市", "3607": "赣州市", "3609": "宜春市", "3611": "上饶市",
    # 山东
    "3701": "济南市", "3702": "青岛市", "3703": "淄博市", "3704": "枣庄市", "3706": "烟台市",
    "3707": "潍坊市", "3708": "济宁市", "3710": "威海市", "3713": "临沂市", "3714": "德州市", "3715": "聊城市", "3716": "滨州市", "3717": "菏泽市",
    # 河南
    "4101": "郑州市", "4103": "洛阳市", "4107": "新乡市", "4110": "许昌市", "4113": "南阳市", "4114": "商丘市",
    # 湖北/湖南
    "4201": "武汉市", "4205": "宜昌市", "4206": "襄阳市", "4210": "荆州市",
    "4301": "长沙市", "4302": "株洲市", "4304": "衡阳市", "4305": "邵阳市", "4306": "岳阳市",
    # 广东
    "4401": "广州市", "4403": "深圳市", "4404": "珠海市", "4405": "汕头市", "4406": "佛山市",
    "4407": "江门市", "4412": "肇庆市", "4413": "惠州市", "4414": "梅州市", "4417": "阳江市",
    "4418": "清远市", "4419": "东莞市", "4420": "中山市", "4451": "潮州市", "4452": "揭阳市",
    # 西南/西北
    "4501": "南宁市", "4503": "桂林市", "4601": "海口市",
    "5101": "成都市", "5106": "德阳市", "5107": "绵阳市", "5201": "贵阳市", "5301": "昆明市",
    "6101": "西安市", "6104": "咸阳市",
}

# 易错园区/县级市 → 精准归属地级市（解决“杭州湾新区误判为杭州”等真实踩坑）
SPECIAL_ZONE_TO_REGION = [
    ("杭州湾新区", "浙江省", "宁波市"),
    ("前湾新区", "浙江省", "宁波市"),
    ("慈溪", "浙江省", "宁波市"),
    ("余姚", "浙江省", "宁波市"),
    ("义乌", "浙江省", "金华市"),
    ("永康", "浙江省", "金华市"),
    ("东阳", "浙江省", "金华市"),
    ("瑞安", "浙江省", "温州市"),
    ("乐清", "浙江省", "温州市"),
    ("平阳", "浙江省", "温州市"),
    ("海宁", "浙江省", "嘉兴市"),
    ("桐乡", "浙江省", "嘉兴市"),
    ("诸暨", "浙江省", "绍兴市"),
    ("玉环", "浙江省", "台州市"),
    ("温岭", "浙江省", "台州市"),
    ("临海", "浙江省", "台州市"),
    ("昆山", "江苏省", "苏州市"),
    ("常熟", "江苏省", "苏州市"),
    ("张家港", "江苏省", "苏州市"),
    ("太仓", "江苏省", "苏州市"),
    ("邳州", "江苏省", "徐州市"),
    ("江阴", "江苏省", "无锡市"),
    ("宜兴", "江苏省", "无锡市"),
    ("丹阳", "江苏省", "镇江市"),
    ("晋江", "福建省", "泉州市"),
    ("石狮", "福建省", "泉州市"),
    ("南安", "福建省", "泉州市"),
    ("顺德", "广东省", "佛山市"),
    ("南海", "广东省", "佛山市"),
    ("澄海", "广东省", "汕头市"),
    ("普宁", "广东省", "揭阳市"),
    ("曹县", "山东省", "菏泽市"),
    ("临清", "山东省", "聊城市"),
]

# 离线固话区号兜底（当可选 phonenumbers 未安装时生效）
LANDLINE_AREA_FALLBACK = {
    "010": ("北京市", "北京市"), "021": ("上海市", "上海市"), "022": ("天津市", "天津市"), "023": ("重庆市", "重庆市"),
    "020": ("广东省", "广州市"), "0755": ("广东省", "深圳市"), "0769": ("广东省", "东莞市"), "0757": ("广东省", "佛山市"),
    "0760": ("广东省", "中山市"), "0754": ("广东省", "汕头市"), "0768": ("广东省", "潮州市"), "0663": ("广东省", "揭阳市"),
    "0571": ("浙江省", "杭州市"), "0574": ("浙江省", "宁波市"), "0577": ("浙江省", "温州市"), "0579": ("浙江省", "金华市"),
    "0576": ("浙江省", "台州市"), "0575": ("浙江省", "绍兴市"), "0573": ("浙江省", "嘉兴市"), "0572": ("浙江省", "湖州市"),
    "025": ("江苏省", "南京市"), "0512": ("江苏省", "苏州市"), "0510": ("江苏省", "无锡市"), "0516": ("江苏省", "徐州市"),
    "0514": ("江苏省", "扬州市"), "0519": ("江苏省", "常州市"), "0513": ("江苏省", "南通市"),
    "0591": ("福建省", "福州市"), "0592": ("福建省", "厦门市"), "0595": ("福建省", "泉州市"),
    "0531": ("山东省", "济南市"), "0532": ("山东省", "青岛市"), "0539": ("山东省", "临沂市"),
    "028": ("四川省", "成都市"), "027": ("湖北省", "武汉市"), "0731": ("湖南省", "长沙市"), "0371": ("河南省", "郑州市"),
    "0551": ("安徽省", "合肥市"), "029": ("陕西省", "西安市"),
}

MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")
LANDLINE_RE = re.compile(r"^0\d{2,3}\d{7,8}$")
TOLLFREE_RE = re.compile(r"^400\d{7}$")
FORMER_NAME_RE = re.compile(r"(?:[（(]\s*曾用名\s*[:：][^）)]*[）)]|曾用名\s*[:：].*$)")
CORP_SUFFIX_RE = re.compile(r"(?:股份)?有限(?:责任)?公司$|工厂$|厂$|商行$|经营部$|工作室$|中心$")


def compute_uscc_with_check_digit(prefix17):
    """Given the first 17 characters of a GB 32100-2015 USCC, return the 18-char code."""
    prefix = re.sub(r"\s+", "", str(prefix17 or "")).upper()
    if len(prefix) != 17 or any(ch not in USCC_VALUE for ch in prefix):
        raise ValueError("INVALID_USCC_PREFIX")
    total = sum(USCC_VALUE[ch] * weight for ch, weight in zip(prefix, USCC_WEIGHTS))
    check_idx = (31 - (total % 31)) % 31
    return prefix + USCC_ALPHABET[check_idx]


def validate_uscc(code):
    """Validate an 18-character Unified Social Credit Code using GB 32100-2015."""
    cleaned = re.sub(r"\s+", "", str(code or "")).upper()
    if len(cleaned) != 18 or any(ch not in USCC_VALUE for ch in cleaned):
        return False
    return compute_uscc_with_check_digit(cleaned[:17]) == cleaned


def decode_uscc(code):
    """Decode registration category, institution flag, and province/city from USCC."""
    cleaned = re.sub(r"\s+", "", str(code or "")).upper()
    valid = validate_uscc(cleaned)
    if len(cleaned) != 18:
        return {
            "code": cleaned, "valid": False, "category": "unknown",
            "is_institution": False, "province": "", "city": "", "adcode": "",
        }
    cat_code = cleaned[:2]
    adcode = cleaned[2:8]
    province = PROVINCE_BY_CODE.get(adcode[:2], "")
    city = CITY_BY_PREFIX4.get(adcode[:4], province if province in DIRECT_MUNICIPALITIES else "")
    category = USCC_CATEGORY_MAP.get(cat_code, "other")
    return {
        "code": cleaned,
        "valid": valid,
        "category": category,
        "is_institution": cat_code in {"11", "12", "13"},
        "province": province,
        "city": city,
        "adcode": adcode,
    }


def _split_zh_geo(desc):
    text = str(desc or "").strip().replace(" ", "").replace(",", "")
    if not text:
        return "", ""
    for province in PROVINCE_BY_CODE.values():
        short = province.rstrip("省市自治区壮族回族维吾尔")
        if text.startswith(province):
            rest = text[len(province):]
            city = province if province in DIRECT_MUNICIPALITIES else (rest if rest else "")
            if city and not city.endswith(("市", "州", "盟", "地区")):
                city += "市"
            return province, city
        if text.startswith(short):
            rest = text[len(short):].lstrip("省市")
            city = province if province in DIRECT_MUNICIPALITIES else rest
            if city and not city.endswith(("市", "州", "盟", "地区")):
                city += "市"
            return province, city
    # Single city description (e.g., "温州市")
    for code4, city_name in CITY_BY_PREFIX4.items():
        if text == city_name or text == city_name.rstrip("市"):
            return PROVINCE_BY_CODE.get(code4[:2], ""), city_name
    return "", text


def lookup_phone_geo(phone):
    """Offline 0ms attribution for Chinese mobile, landline, and 400 numbers."""
    raw = str(phone or "").strip()
    digits = re.sub(r"[\s\-—–()（）]+", "", raw)
    if digits.startswith("+86"):
        digits = digits[3:]
    elif digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]

    if TOLLFREE_RE.fullmatch(digits):
        return {
            "raw": raw, "normalized": digits, "kind": "400", "valid": True,
            "province": "", "city": "", "carrier": "", "source": "pattern",
        }
    if MOBILE_RE.fullmatch(digits):
        kind = "mobile"
    elif LANDLINE_RE.fullmatch(digits):
        kind = "landline"
    else:
        return {
            "raw": raw, "normalized": digits, "kind": "unknown", "valid": False,
            "province": "", "city": "", "carrier": "", "source": "pattern",
        }

    province, city, carrier_name, source = "", "", "", "offline_fallback"
    if phonenumbers is not None:
        try:
            parsed = phonenumbers.parse(digits, "CN")
            desc = _pn_geocoder.description_for_number(parsed, "zh") or ""
            province, city = _split_zh_geo(desc)
            carrier_name = _pn_carrier.name_for_number(parsed, "zh") or "" if kind == "mobile" else ""
            source = "phonenumbers_offline"
        except Exception:
            pass

    if not province and kind == "landline":
        for area_len in (3, 4):
            hit = LANDLINE_AREA_FALLBACK.get(digits[:area_len])
            if hit:
                province, city = hit
                break

    return {
        "raw": raw,
        "normalized": digits,
        "kind": kind,
        "valid": True,
        "province": province,
        "city": city,
        "carrier": carrier_name,
        "source": source,
    }


def classify_city_from_address(address="", credit_code=""):
    """Extract (province, city) from address text, guarded against sub-zone traps and USCC fallback."""
    addr = str(address or "").strip()
    # 1. Explicit special-zone guard first (e.g., 杭州湾新区 -> 宁波市, NOT 杭州市)
    for keyword, province, city in SPECIAL_ZONE_TO_REGION:
        if keyword in addr:
            return {"province": province, "city": city, "source": "special_zone"}

    # 2. Match explicit province + city in address (full names first, earliest position wins)
    province_found = ""
    province_from_full = False
    city_found = ""
    full_hits = []
    short_hits = []
    for province in PROVINCE_BY_CODE.values():
        idx = addr.find(province)
        if idx >= 0:
            full_hits.append((idx, province))
        else:
            short = province.rstrip("省市自治区壮族回族维吾尔")
            if len(short) >= 2:
                sidx = addr.find(short)
                if sidx >= 0:
                    short_hits.append((sidx, province))
    if full_hits:
        full_hits.sort(key=lambda x: x[0])
        province_found = full_hits[0][1]
        province_from_full = True
    elif short_hits:
        short_hits.sort(key=lambda x: x[0])
        province_found = short_hits[0][1]

    if province_found in DIRECT_MUNICIPALITIES:
        city_found = province_found

    if not city_found:
        city_full_hits = []
        city_bare_hits = []
        for code4, city_name in CITY_BY_PREFIX4.items():
            short_city = city_name.rstrip("市")
            cidx = addr.find(city_name)
            if cidx >= 0:
                city_full_hits.append((cidx, code4, city_name))
            elif len(short_city) >= 2:
                cidx2 = addr.find(f"{short_city}市")
                if cidx2 >= 0:
                    city_full_hits.append((cidx2, code4, city_name))
                else:
                    bidx = addr.find(short_city)
                    if bidx >= 0:
                        city_bare_hits.append((bidx, code4, city_name))
        chosen_city = None
        if city_full_hits:
            city_full_hits.sort(key=lambda x: x[0])
            chosen_city = city_full_hits[0]
        elif city_bare_hits:
            city_bare_hits.sort(key=lambda x: x[0])
            chosen_city = city_bare_hits[0]
        if chosen_city:
            _, code4, city_found = chosen_city
            city_prov = PROVINCE_BY_CODE.get(code4[:2], "")
            if not province_found or (not province_from_full and city_prov and city_prov != province_found):
                province_found = city_prov

    # 3. USCC 3-6 digits fallback & guard against street/village substring false hits (e.g. 山西村 in 浙江省)
    if credit_code:
        uscc_info = decode_uscc(credit_code)
        if uscc_info["valid"] and uscc_info["province"]:
            if not province_found or (not province_from_full and province_found != uscc_info["province"]):
                province_found = uscc_info["province"]
            if not city_found and uscc_info["city"]:
                city_found = uscc_info["city"]
            if province_found or city_found:
                return {"province": province_found, "city": city_found, "source": "address_with_uscc_fallback"}
        elif not province_found or not city_found:
            if not province_found and uscc_info["province"]:
                province_found = uscc_info["province"]
            if not city_found and uscc_info["city"]:
                city_found = uscc_info["city"]
            if province_found or city_found:
                return {"province": province_found, "city": city_found, "source": "address_with_uscc_fallback"}

    return {
        "province": province_found,
        "city": city_found,
        "source": "address" if (province_found or city_found) else "unknown",
    }


def compare_phone_to_region(phone, address="", credit_code=""):
    """Compare phone geo against entity registration address/USCC for agency/cross-region checks."""
    geo = lookup_phone_geo(phone)
    loc = classify_city_from_address(address, credit_code)
    if not geo["valid"] or geo["kind"] == "400" or not geo["province"] or not loc["province"]:
        return {"relation": "unknown", "phone_geo": geo, "entity_region": loc}
    if geo["city"] and loc["city"] and geo["city"] == loc["city"]:
        relation = "city_match"
    elif geo["province"] == loc["province"]:
        relation = "province_match"
    else:
        relation = "province_mismatch"
    return {"relation": relation, "phone_geo": geo, "entity_region": loc}


def strip_former_name(name):
    return FORMER_NAME_RE.sub("", str(name or "")).strip()


def _core_company_name(name):
    cleaned = strip_former_name(name)
    cleaned = re.sub(r"[\s（）()·•,，。\-—–]", "", cleaned)
    return CORP_SUFFIX_RE.sub("", cleaned)


def entity_name_similarity(first, second):
    """Compute character ratio, Chinese homophone match, and single-char OCR typo detection."""
    a = _core_company_name(first)
    b = _core_company_name(second)
    if not a or not b:
        return {
            "char_ratio": 0.0,
            "pinyin_ratio": 0.0,
            "homophone_match": False,
            "single_char_typo": False,
            "likely_typo_match": False,
        }
    if _rf_fuzz is not None:
        char_ratio = _rf_fuzz.ratio(a, b) / 100.0
    else:
        char_ratio = difflib.SequenceMatcher(None, a, b).ratio()

    same_len_diff = sum(1 for x, y in zip(a, b) if x != y) if len(a) == len(b) else 99
    # Equal-length core name (>=5 chars) differing in exactly 1 char, with matching city prefix (>=2 chars)
    single_char_typo = len(a) >= 5 and same_len_diff == 1 and a[:2] == b[:2]

    pinyin_ratio = char_ratio
    homophone_match = False
    if _lazy_pinyin is not None:
        pa = "".join(_lazy_pinyin(a))
        pb = "".join(_lazy_pinyin(b))
        if _rf_fuzz is not None:
            pinyin_ratio = _rf_fuzz.ratio(pa, pb) / 100.0
        else:
            pinyin_ratio = difflib.SequenceMatcher(None, pa, pb).ratio()
        homophone_match = (pa == pb and len(a) == len(b) and a[:2] == b[:2] and char_ratio >= 0.6) or (
            pinyin_ratio >= 0.96 and char_ratio >= 0.85 and a[:2] == b[:2]
        )
    else:
        homophone_match = a == b

    return {
        "char_ratio": round(char_ratio, 4),
        "pinyin_ratio": round(pinyin_ratio, 4),
        "homophone_match": homophone_match,
        "single_char_typo": single_char_typo,
        "likely_typo_match": homophone_match or single_char_typo,
    }
