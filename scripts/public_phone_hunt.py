"""Reconcile masked public phone fragments into a callable, verified number.

When one platform hides a company phone behind a member wall, the same
annual-report number is usually republished by other free public sources with
different masks (for example one hides the first four digits, another hides
the last four). This module cross-validates those fragments without touching
the restricted platform. It never turns an unverified mask into a number by
guessing; unresolved masks are preserved as-is.

v2 upgrades:
- Platform boilerplate phone/email blacklisting (e.g. Riskbird customer service).
- Order-independent, conflict-safe fragment clustering using Bron-Kerbosch
  maximal compatible cliques with ambiguous-mask isolation.
- Offline agency / shared-number suspect detection via `cn_identity`.
- Strict 2026-10-11 confidence grading (A/B/C/D) where 11-digit mobile email
  prefix + QCC 3-digit prefix NEVER upgrades to `cross_validated` or Grade A.
- Role-aware opening scripts that never address the legal representative by
  name unless explicit `contact_evidence` confirms the callee.
"""

import argparse
import json
import re
from pathlib import Path

try:
    from cn_identity import compare_phone_to_region
except ImportError:  # pragma: no cover - fallback when executed as package module
    from scripts.cn_identity import compare_phone_to_region


FULLWIDTH = {"＊": "*", "ｘ": "*", "Ｘ": "*", "×": "*"}
SEPARATORS = re.compile(r"[\s\-—–()（）]+")
VALID_FULL = re.compile(r"(?:1[3-9]\d{9}|0\d{9,11}|400\d{7})")
EMAIL_MOBILE = re.compile(r"^(1[3-9]\d{9})@")
EXPLICIT_CONTACT_ROLE_RE = re.compile(r"联系人|商务|业务|招商|销售")
LEGAL_REP_ONLY_RE = re.compile(r"法定代表人|法人|股东")

PLATFORM_PHONE_BLACKLIST = frozenset({"18911918041"})
PLATFORM_EMAIL_BLACKLIST = frozenset({"contact@riskbird.com"})

AGENCY_EMAIL_KEYWORDS = (
    "caishui",
    "kuaiji",
    "daili",
    "daizhang",
    "jizhang",
    "财税",
    "会计",
    "代账",
    "记账",
)

AUTHORITATIVE_DIRECT_SOURCES = frozenset({
    "riskbird_web",
    "riskbird",
    "official_website",
    "qcc_snapshot",
})

ROLE_LABELS = {
    "license_holder": "执照主体",
    "brand_owner": "品牌方",
    "factory": "生产工厂",
    "legal_rep_affiliate": "法人关联企业",
}

MAX_CLIQUE_RESULTS = 256


def normalize_fragment(value):
    """Return a pattern string: digits keep positions, masks become ``*``."""
    if not isinstance(value, str):
        raise ValueError("INVALID_FRAGMENT")
    for wide, narrow in FULLWIDTH.items():
        value = value.replace(wide, narrow)
    pattern = SEPARATORS.sub("", value.strip())
    pattern = re.sub(r"[xX*]", "*", pattern)
    return pattern


def _strip_cn_country_code(digits):
    if digits.startswith("+86"):
        return digits[3:]
    if digits.startswith("86") and len(digits) == 13:
        return digits[2:]
    return digits


def is_full(pattern):
    return "*" not in pattern and bool(VALID_FULL.fullmatch(pattern))


def valid_mask(pattern):
    return 7 <= len(pattern) <= 13 and "*" in pattern and len(re.sub(r"\*", "", pattern)) >= 3


def compatible(first, second):
    return len(first) == len(second) and all(
        a == "*" or b == "*" or a == b for a, b in zip(first, second))


def merged(patterns):
    union = list(patterns[0])
    for pattern in patterns[1:]:
        for index, char in enumerate(pattern):
            if char != "*":
                union[index] = char
    return "".join(union)


def _public_item(item):
    return {k: v for k, v in item.items() if k != "_pattern"}


def drop_credit_code_substrings(fragments, credit_code):
    dropped = []
    kept = []
    code = re.sub(r"[^0-9a-z]", "", (credit_code or "").lower())
    for item in fragments:
        pattern = item["_pattern"]
        if "*" not in pattern and code and pattern.lower() in code:
            dropped.append(_public_item(item) | {"reason": "credit_code_substring"})
        else:
            kept.append(item)
    return kept, dropped


def drop_blacklisted_fragments(fragments, phone_blacklist=None):
    """Filter known platform boilerplate numbers into ``dropped``."""
    blacklist = PLATFORM_PHONE_BLACKLIST if phone_blacklist is None else frozenset(
        _strip_cn_country_code(normalize_fragment(str(p))) for p in phone_blacklist
    )
    dropped = []
    kept = []
    for item in fragments:
        pattern = _strip_cn_country_code(item["_pattern"])
        if "*" not in pattern and pattern in blacklist:
            dropped.append(_public_item(item) | {"reason": "platform_blacklist"})
        else:
            kept.append(item)
    return kept, dropped


def email_phone_hints(emails, email_blacklist=None):
    """Extract 11-digit mobile email local-parts as weak hints only."""
    blacklist = PLATFORM_EMAIL_BLACKLIST if email_blacklist is None else frozenset(
        str(e).strip().lower() for e in email_blacklist
    )
    hints = []
    for email in emails or []:
        cleaned = str(email or "").strip()
        if not cleaned or cleaned.lower() in blacklist:
            continue
        match = EMAIL_MOBILE.match(cleaned)
        if match:
            hints.append({
                "email": cleaned,
                "value": match.group(1),
                "status": "email_prefix_hint",
            })
    return hints


def _maximal_cliques(items):
    """Find deterministic maximal compatible cliques via pivoted Bron-Kerbosch."""
    n = len(items)
    if n == 0:
        return []
    adj = [set() for _ in range(n)]
    for i in range(n):
        pi = items[i]["_pattern"]
        for j in range(i + 1, n):
            if compatible(pi, items[j]["_pattern"]):
                adj[i].add(j)
                adj[j].add(i)

    # Order nodes deterministically by (pattern, source, value) for total order independence.
    order = sorted(
        range(n),
        key=lambda i: (items[i]["_pattern"], items[i].get("source", ""), items[i].get("value", ""), i),
    )
    rank = {node: pos for pos, node in enumerate(order)}
    cliques = []

    def bron_kerbosch(r_set, p_set, x_set):
        if len(cliques) >= MAX_CLIQUE_RESULTS:
            return
        if not p_set and not x_set:
            cliques.append(tuple(sorted(r_set)))
            return
        # Pivot maximizes neighbors in P to prune search space cleanly.
        union_px = p_set | x_set
        pivot = max(union_px, key=lambda v: (len(p_set & adj[v]), -rank[v]))
        candidates = sorted(p_set - adj[pivot], key=lambda v: rank[v])
        for v in candidates:
            bron_kerbosch(r_set | {v}, p_set & adj[v], x_set & adj[v])
            p_set.remove(v)
            x_set.add(v)
            if len(cliques) >= MAX_CLIQUE_RESULTS:
                return

    bron_kerbosch(set(), set(order), set())
    return cliques


def _cluster_conflict_safe(items):
    """Cluster fragments safely without order dependence or cross-contamination.

    Any masked fragment participating in two or more maximal cliques whose
    unions conflict with one another is isolated as ``ambiguous`` so it cannot
    falsely cross-validate conflicting numbers or bridge partial masks into a
    guessed full number.
    """
    if not items:
        return [], []

    cliques = _maximal_cliques(items)
    clique_unions = [merged([items[i]["_pattern"] for i in clq]) for clq in cliques]

    node_cliques = [[] for _ in range(len(items))]
    for c_idx, clq in enumerate(cliques):
        for node in clq:
            node_cliques[node].append(c_idx)

    ambiguous_nodes = {}
    for node, c_indices in enumerate(node_cliques):
        if "*" not in items[node]["_pattern"]:
            continue
        distinct_unions = sorted({clique_unions[c] for c in c_indices})
        if len(distinct_unions) <= 1:
            continue
        # Conflict exists when any two clique unions containing this mask are incompatible.
        has_conflict = False
        for i in range(len(distinct_unions)):
            for j in range(i + 1, len(distinct_unions)):
                if not compatible(distinct_unions[i], distinct_unions[j]):
                    has_conflict = True
                    break
            if has_conflict:
                break
        if has_conflict:
            ambiguous_nodes[node] = distinct_unions

    # Re-cluster only non-ambiguous nodes so every remaining cluster is strictly conflict-free.
    clean_indices = [i for i in range(len(items)) if i not in ambiguous_nodes]
    clean_items = [items[i] for i in clean_indices]
    clean_cliques = _maximal_cliques(clean_items)

    # Deduplicate by resolved union pattern (a clean node can only belong to compatible unions).
    by_union = {}
    for clq in clean_cliques:
        union = merged([clean_items[i]["_pattern"] for i in clq])
        bucket = by_union.setdefault(union, set())
        bucket.update(clean_indices[i] for i in clq)

    phones = []
    unresolved = []

    # Emit non-ambiguous unresolved masks preserving deterministic first-appearance order
    unresolved_entries = []
    for union, idxs in by_union.items():
        if "*" not in union:
            continue
        first_idx = min(idxs)
        members = [items[i] for i in sorted(
            idxs,
            key=lambda idx: (items[idx].get("source", ""), items[idx].get("value", ""), items[idx].get("label", "")),
        )]
        sources = sorted({m["source"] for m in members})
        labels = sorted({m["label"] for m in members if m["label"]})
        public_frags = [_public_item(m) for m in members]
        unresolved_entries.append((first_idx, {
            "masked": sorted({m["value"] for m in members}),
            "sources": sources,
            "labels": labels,
            "fragments": public_frags,
        }))

    for union in sorted(by_union):
        if "*" in union:
            continue
        members = [items[i] for i in sorted(
            by_union[union],
            key=lambda idx: (items[idx].get("source", ""), items[idx].get("value", ""), items[idx].get("label", "")),
        )]
        sources = sorted({m["source"] for m in members})
        labels = sorted({m["label"] for m in members if m["label"]})
        public_frags = [_public_item(m) for m in members]
        compatible_ambiguous = sorted({
            items[node]["value"]
            for node in ambiguous_nodes
            if compatible(items[node]["_pattern"], union)
        })
        entry = {
            "number": union,
            "status": "cross_validated" if len(sources) > 1 else "single_source",
            "sources": sources,
            "labels": labels,
            "fragments": public_frags,
        }
        if compatible_ambiguous:
            entry["ambiguous_masks"] = compatible_ambiguous
        phones.append(entry)

    # Emit ambiguous masks grouped deterministically by normalized pattern.
    amb_by_pattern = {}
    for node, candidates in ambiguous_nodes.items():
        pat = items[node]["_pattern"]
        bucket = amb_by_pattern.setdefault(pat, {"nodes": [], "candidates": set()})
        bucket["nodes"].append(node)
        bucket["candidates"].update(candidates)

    for pat in sorted(amb_by_pattern):
        nodes = amb_by_pattern[pat]["nodes"]
        first_idx = min(nodes)
        members = [items[i] for i in sorted(
            nodes,
            key=lambda idx: (items[idx].get("source", ""), items[idx].get("value", ""), items[idx].get("label", "")),
        )]
        unresolved_entries.append((first_idx, {
            "masked": sorted({m["value"] for m in members}),
            "sources": sorted({m["source"] for m in members}),
            "labels": sorted({m["label"] for m in members if m["label"]}),
            "fragments": [_public_item(m) for m in members],
            "ambiguous": True,
            "compatible_candidates": sorted(amb_by_pattern[pat]["candidates"]),
        }))

    unresolved = [entry for _, entry in sorted(unresolved_entries, key=lambda pair: pair[0])]
    return phones, unresolved


def detect_agency_suspect(
    number,
    address="",
    credit_code="",
    emails=None,
    shared_entity_count=None,
    is_shared_400=False,
):
    """Detect bookkeeping-agency / shared-number risk signals offline."""
    reasons = []
    count_int = None
    if shared_entity_count is not None:
        try:
            count_int = int(shared_entity_count)
        except (TypeError, ValueError):
            count_int = None
    if count_int is not None and count_int >= 3:
        reasons.append(f"同号企业{count_int}家")

    geo_cmp = compare_phone_to_region(number, address=address, credit_code=credit_code)
    if geo_cmp["relation"] == "province_mismatch":
        p_prov = geo_cmp["phone_geo"].get("province") or "未知"
        e_prov = geo_cmp["entity_region"].get("province") or "未知"
        reasons.append(f"号码归属地跨省不一致({p_prov} vs {e_prov})")

    matched_keywords = []
    for email in emails or []:
        lowered = str(email or "").strip().lower()
        for kw in AGENCY_EMAIL_KEYWORDS:
            if kw in lowered and kw not in matched_keywords:
                matched_keywords.append(kw)
    if matched_keywords:
        reasons.append(f"邮箱含代账/财税关键词({','.join(matched_keywords[:3])})")

    digits = _strip_cn_country_code(re.sub(r"[\s\-—–()（）]+", "", str(number or "")))
    if re.fullmatch(r"400\d{7}", digits) and (
        is_shared_400 or (count_int is not None and count_int >= 2) or bool(matched_keywords)
    ):
        reasons.append("共享400号码")

    return {
        "is_agency_suspect": bool(reasons),
        "reasons": reasons,
        "geo_relation": geo_cmp["relation"],
        "phone_geo": geo_cmp["phone_geo"],
        "entity_region": geo_cmp["entity_region"],
    }


def _match_explicit_contact(phone, contact_evidence):
    """Return confirmed (person, role, matched_items) only on explicit non-legal-rep evidence."""
    if not contact_evidence:
        return "未披露/未确认", "未披露/未确认", []
    items = contact_evidence if isinstance(contact_evidence, list) else [contact_evidence]
    target_key = _strip_cn_country_code(re.sub(r"[\s\-—–()（）]+", "", str(phone or "")))
    matches = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_phone = _strip_cn_country_code(re.sub(r"[\s\-—–()（）]+", "", str(item.get("phone", ""))))
        if not item_phone or item_phone != target_key:
            continue
        if item.get("association") not in (None, "explicit"):
            continue
        person = str(item.get("person", "") or "").strip()
        contact_role = str(item.get("role", "") or "").strip()
        excerpt = str(item.get("excerpt", "") or "").strip()
        if not person or not excerpt or person not in excerpt:
            continue
        if LEGAL_REP_ONLY_RE.search(excerpt) and not EXPLICIT_CONTACT_ROLE_RE.search(excerpt):
            continue
        excerpt_digits = re.sub(r"[\s\-—–()（）]+", "", excerpt)
        if target_key not in excerpt_digits:
            continue
        matches.append({
            "phone": phone,
            "person": person,
            "role": contact_role,
            "excerpt": excerpt,
            "source_url": str(item.get("source_url", "") or ""),
        })
    if not matches:
        return "未披露/未确认", "未披露/未确认", []
    persons = {m["person"] for m in matches}
    if len(persons) > 1:
        return "未披露/未确认", "来源冲突，暂停认定", matches
    person = matches[0]["person"]
    roles = sorted({m["role"] for m in matches if m["role"]})
    return person, (roles[0] if len(roles) == 1 else "未披露/未确认"), matches


def _build_opening_script(company, role, is_agency_suspect, contact_person="未披露/未确认", legal_name=""):
    """Build role-aware opening script; never greet by legal_name without explicit evidence."""
    role_label = ROLE_LABELS.get(role, ROLE_LABELS["license_holder"])
    safe_person = contact_person if contact_person and contact_person != "未披露/未确认" else ""
    if legal_name and safe_person == legal_name:
        # Caller can only address legal_name when explicit contact_evidence matched above.
        pass
    if is_agency_suspect:
        return (
            f"您好，请问是{company}（{role_label}）的商务联系电话吗？"
            "【风险提示】该号码存在代账/共用号嫌疑，拨打前请先核实是否直达本企业负责人，切勿按法人姓名称呼。"
        )
    if safe_person:
        return f"您好，请问是页面上标注的{role_label}{company}联系人{safe_person}吗？想确认您是否负责这项合作。"
    templates = {
        "license_holder": f"您好，请问是{company}（执照主体）的商务联系电话吗？请问怎么称呼您、是否负责店铺入驻/合作？",
        "brand_owner": f"您好，请问是{company}（品牌方）的品牌合作联系电话吗？请问怎么称呼您、是否负责电商渠道合作？",
        "factory": f"您好，请问是{company}（生产工厂）的工厂业务联系电话吗？请问怎么称呼您、是否负责供应链合作？",
        "legal_rep_affiliate": f"您好，请问是{company}（法人关联企业）的商务联系电话吗？想跟您核实与目标店铺的合作联系窗口，请问怎么称呼您？",
    }
    return templates.get(role, templates["license_holder"])


def enrich_reconciled_contacts(
    result,
    address="",
    emails=None,
    role="license_holder",
    contact_evidence=None,
    shared_entity_count=None,
    legal_name="",
    qcc_prefixes=None,
):
    """Attach agency checks, confidence grades (A/B/C/D), and role-aware scripts.

    Enforces 2026-10-11 rule: an 11-digit mobile email local-part paired with a
    QCC 3-digit prefix NEVER upgrades to ``cross_validated`` or Grade A. It
    remains ``email_prefix_hint`` with Grade C.
    """
    enriched = dict(result)
    company = enriched.get("company", "")
    credit_code = enriched.get("credit_code", "")
    role_key = role if role in ROLE_LABELS else "license_holder"
    role_label = ROLE_LABELS[role_key]

    prefixes = {
        str(p).strip()[:3]
        for p in (qcc_prefixes or [])
        if str(p).strip() and len(str(p).strip()) >= 3
    }

    phones_out = []
    for raw_phone in enriched.get("phones", []):
        phone = dict(raw_phone)
        number = phone["number"]
        frag_counts = [
            int(f["shared_entity_count"])
            for f in phone.get("fragments", [])
            if isinstance(f.get("shared_entity_count"), (int, float))
            or (isinstance(f.get("shared_entity_count"), str) and f["shared_entity_count"].isdigit())
        ]
        if shared_entity_count is not None:
            try:
                frag_counts.append(int(shared_entity_count))
            except (TypeError, ValueError):
                pass
        effective_shared = max(frag_counts) if frag_counts else None

        agency = detect_agency_suspect(
            number,
            address=address,
            credit_code=credit_code,
            emails=emails,
            shared_entity_count=effective_shared,
        )
        sources = phone.get("sources", [])
        if agency["is_agency_suspect"]:
            grade = "D"
        elif phone.get("status") == "cross_validated" and len(sources) >= 2:
            grade = "A"
        elif phone.get("status") == "single_source" and any(s in AUTHORITATIVE_DIRECT_SOURCES for s in sources):
            grade = "B"
        else:
            grade = "C"

        person, title, matched_ev = _match_explicit_contact(number, contact_evidence)
        script = _build_opening_script(
            company,
            role_key,
            agency["is_agency_suspect"],
            contact_person=person if title != "来源冲突，暂停认定" else "未披露/未确认",
            legal_name=legal_name,
        )

        phone.update({
            "role": role_key,
            "role_label": role_label,
            "confidence_grade": grade,
            "is_agency_suspect": agency["is_agency_suspect"],
            "agency_reasons": agency["reasons"],
            "geo_relation": agency["geo_relation"],
            "phone_geo": agency["phone_geo"],
            "entity_region": agency["entity_region"],
            "contact_person": person,
            "contact_title": title,
            "opening_script": script,
            "matched_contact_evidence": matched_ev,
        })
        if effective_shared is not None:
            phone["shared_entity_count"] = effective_shared
        phones_out.append(phone)

    hints_out = []
    for raw_hint in enriched.get("email_hints", []):
        hint = dict(raw_hint)
        hint["status"] = "email_prefix_hint"
        hint["confidence_grade"] = "C"
        val = str(hint.get("value", ""))
        if len(val) >= 3 and val[:3] in prefixes:
            hint["prefix_match_note"] = "与企查查前3位一致（弱旁证，不升级为已核验）"
        hints_out.append(hint)

    enriched["phones"] = phones_out
    enriched["email_hints"] = hints_out
    enriched["role"] = role_key
    enriched["role_label"] = role_label
    return enriched


def reconcile(company, fragments, credit_code=None, *, phone_blacklist=None):
    """Cluster fragments and emit only cross-validated or labeled numbers.

    Statuses: ``cross_validated`` (multiple distinct sources determine the
    number), ``single_source`` (one source only) and unresolved masks, which
    are returned unchanged instead of being guessed into full numbers.
    """
    items = []
    for item in fragments:
        raw_val = item.get("value", "")
        pattern = normalize_fragment(raw_val)
        if not (is_full(pattern) or valid_mask(pattern)):
            continue
        entry = {
            "value": raw_val,
            "source": item.get("source", "unknown"),
            "source_url": item.get("source_url", ""),
            "label": item.get("label", ""),
            "_pattern": pattern,
        }
        if not entry["source_url"]:
            entry.pop("source_url")
        if item.get("shared_entity_count") is not None:
            entry["shared_entity_count"] = item["shared_entity_count"]
        items.append(entry)

    items, dropped_credit = drop_credit_code_substrings(items, credit_code)
    items, dropped_black = drop_blacklisted_fragments(items, phone_blacklist=phone_blacklist)
    dropped = dropped_credit + dropped_black

    phones, unresolved = _cluster_conflict_safe(items)
    return {
        "company": company,
        "credit_code": credit_code or "",
        "phones": phones,
        "unresolved": unresolved,
        "email_hints": [],
        "dropped": dropped,
    }


def reconcile_document(document):
    results = []
    for company in document.get("companies", []):
        phone_blacklist = company.get("phone_blacklist")
        email_blacklist = company.get("email_blacklist")
        emails = company.get("emails") or []
        result = reconcile(
            company.get("company", ""),
            company.get("fragments", []),
            company.get("credit_code"),
            phone_blacklist=phone_blacklist,
        )
        blacklisted_emails = PLATFORM_EMAIL_BLACKLIST if email_blacklist is None else frozenset(
            str(e).strip().lower() for e in email_blacklist
        )
        for email in emails:
            cleaned = str(email or "").strip()
            if cleaned and cleaned.lower() in blacklisted_emails:
                result["dropped"].append({
                    "value": cleaned,
                    "source": "email",
                    "reason": "platform_blacklist",
                })
        result["email_hints"] = email_phone_hints(emails, email_blacklist=email_blacklist)
        result = enrich_reconciled_contacts(
            result,
            address=company.get("address", ""),
            emails=emails,
            role=company.get("role", "license_holder"),
            contact_evidence=company.get("contact_evidence"),
            shared_entity_count=company.get("shared_entity_count"),
            legal_name=company.get("legal_name", ""),
            qcc_prefixes=company.get("qcc_prefixes"),
        )
        results.append(result)
    return {"companies": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="JSON with companies/fragments")
    parser.add_argument("--output", required=True, help="reconciled JSON output path")
    args = parser.parse_args()
    document = json.loads(Path(args.input).read_text(encoding="utf-8"))
    result = reconcile_document(document)
    output = Path(args.output)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"reconciled {len(result['companies'])} companies -> {output}")


if __name__ == "__main__":
    main()
