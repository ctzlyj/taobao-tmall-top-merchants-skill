import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from public_phone_hunt import (
    PLATFORM_EMAIL_BLACKLIST,
    PLATFORM_PHONE_BLACKLIST,
    detect_agency_suspect,
    email_phone_hints,
    enrich_reconciled_contacts,
    reconcile,
    reconcile_document,
)


class PublicPhoneHuntContractTests(unittest.TestCase):
    def test_skill_and_references_route_to_public_phone_hunt(self):
        skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("references/public-phone-hunt.md", skill)
        reference = (ROOT / "references" / "public-phone-hunt.md").read_text(encoding="utf-8")
        for marker in ("会员墙", "受限不等于未披露", "public_phone_hunt.py",
                       "不绕过", "信用代码", "gsxt"):
            self.assertIn(marker, reference)
        belt = (ROOT / "references" / "local-belt-visit.md").read_text(encoding="utf-8")
        self.assertIn("public-phone-hunt.md", belt)
        aiqicha = (ROOT / "references" / "aiqicha-web.md").read_text(encoding="utf-8")
        self.assertIn("public-phone-hunt.md", aiqicha)

    def test_reference_keeps_restricted_platform_gate(self):
        reference = (ROOT / "references" / "public-phone-hunt.md").read_text(encoding="utf-8")
        for marker in ("验证码", "单源", "不新增可拨电话", "2026-10-04", "徐州瑞利木业"):
            self.assertIn(marker, reference)


class FragmentReconcileTests(unittest.TestCase):
    def setUp(self):
        self.company = "徐州瑞利木业有限公司"
        self.credit_code = "9132032159558848XL"

    def fragment(self, value, source, label="", url="https://example.com/"):
        return {"value": value, "source": source, "source_url": url, "label": label}

    def test_three_sources_cross_validate_the_annual_report_phone(self):
        result = reconcile(self.company, [
            self.fragment("1586219****", "aiqicha_web", "2025年报"),
            self.fragment("****2198552", "yellowurl"),
            self.fragment("15862198552", "baidu_baike"),
        ], self.credit_code)
        self.assertEqual(result["phones"][0]["number"], "15862198552")
        self.assertEqual(result["phones"][0]["status"], "cross_validated")
        self.assertEqual(len(result["phones"][0]["sources"]), 3)

    def test_complementary_masks_determine_number_without_any_full_source(self):
        result = reconcile(self.company, [
            self.fragment("1586219****", "aiqicha_web", "2025年报"),
            self.fragment("****2198552", "yellowurl"),
        ], self.credit_code)
        self.assertEqual(result["phones"][0]["number"], "15862198552")
        self.assertEqual(result["phones"][0]["status"], "cross_validated")

    def test_single_full_number_stays_single_source(self):
        result = reconcile(self.company, [self.fragment("15862198552", "baidu_baike")])
        self.assertEqual(result["phones"][0]["status"], "single_source")

    def test_credit_code_substring_is_dropped_as_false_positive(self):
        result = reconcile(self.company, [
            self.fragment("13203215955", "page_html"),
            self.fragment("1586219****", "aiqicha_web", "2025年报"),
            self.fragment("****2198552", "yellowurl"),
        ], self.credit_code)
        numbers = [phone["number"] for phone in result["phones"]]
        self.assertNotIn("13203215955", numbers)
        self.assertEqual(result["dropped"][0]["reason"], "credit_code_substring")

    def test_unmatched_masks_stay_masked_instead_of_being_guessed(self):
        result = reconcile(self.company, [
            self.fragment("1586219****", "aiqicha_web", "2025年报"),
            self.fragment("1381536****", "aiqicha_web", "2022年报"),
        ], self.credit_code)
        self.assertEqual([phone["number"] for phone in result["phones"]], [])
        self.assertEqual([entry["masked"] for entry in result["unresolved"]],
                         [["1586219****"], ["1381536****"]])
        self.assertEqual([entry["labels"] for entry in result["unresolved"]],
                         [["2025年报"], ["2022年报"]])

    def test_fullwidth_and_x_masks_normalize(self):
        result = reconcile(self.company, [
            self.fragment("1586219＊＊＊＊", "aiqicha_web", "2025年报"),
            self.fragment("****2198552", "yellowurl"),
        ], self.credit_code)
        self.assertEqual(result["phones"][0]["number"], "15862198552")

    def test_email_local_part_mobile_becomes_hint_only(self):
        hints = email_phone_hints(["15252112888@qq.com", "office@example.com"])
        self.assertEqual(hints, [{"email": "15252112888@qq.com", "value": "15252112888",
                                  "status": "email_prefix_hint"}])

    def test_cli_reconciles_document(self):
        document = {"companies": [{
            "company": self.company, "credit_code": self.credit_code,
            "fragments": [
                self.fragment("1586219****", "aiqicha_web", "2025年报"),
                self.fragment("****2198552", "yellowurl"),
                self.fragment("15862198552", "baidu_baike")],
            "emails": ["15252112888@qq.com"]}]}
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "hunt.json"
            target = Path(folder) / "reconciled.json"
            source.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            subprocess.run([sys.executable, str(ROOT / "scripts" / "public_phone_hunt.py"),
                            "--input", str(source), "--output", str(target)],
                           check=True, capture_output=True)
            result = json.loads(target.read_text(encoding="utf-8"))
            record = result["companies"][0]
            self.assertEqual(record["phones"][0]["number"], "15862198552")
            self.assertEqual(record["email_hints"][0]["value"], "15252112888")


class PublicPhoneHuntV2Tests(unittest.TestCase):
    def frag(self, value, source, label="", url="https://example.com/", shared_entity_count=None):
        item = {"value": value, "source": source, "source_url": url, "label": label}
        if shared_entity_count is not None:
            item["shared_entity_count"] = shared_entity_count
        return item

    def test_platform_blacklist_filters_phone_and_email(self):
        self.assertIn("18911918041", PLATFORM_PHONE_BLACKLIST)
        self.assertIn("contact@riskbird.com", PLATFORM_EMAIL_BLACKLIST)
        result = reconcile(
            "徐州测试木业有限公司",
            [
                self.frag("18911918041", "riskbird_web"),
                self.frag("15862198552", "riskbird_web"),
            ],
            "9132032159558848XL",
        )
        self.assertEqual([p["number"] for p in result["phones"]], ["15862198552"])
        blacklisted = [d for d in result["dropped"] if d.get("reason") == "platform_blacklist"]
        self.assertEqual(len(blacklisted), 1)
        self.assertEqual(blacklisted[0]["value"], "18911918041")

        doc = reconcile_document({
            "companies": [{
                "company": "徐州测试木业有限公司",
                "credit_code": "9132032159558848XL",
                "fragments": [self.frag("18911918041", "riskbird_web")],
                "emails": ["contact@riskbird.com", "15252112888@qq.com"],
            }]
        })
        rec = doc["companies"][0]
        self.assertEqual([h["email"] for h in rec["email_hints"]], ["15252112888@qq.com"])
        self.assertTrue(any(d.get("value") == "contact@riskbird.com" and d.get("reason") == "platform_blacklist"
                            for d in rec["dropped"]))

    def test_conflict_safe_clustering_is_order_independent_and_no_cross_contamination(self):
        m = self.frag("138****5678", "aiqicha_card")
        a = self.frag("13811115678", "baidu_card")
        b = self.frag("13822225678", "yellowurl")
        orders = [[m, a, b], [a, b, m], [b, m, a]]
        snapshots = []
        for frags in orders:
            res = reconcile("测试有限公司", frags, "91330300MA2XXXXX11")
            numbers = sorted(p["number"] for p in res["phones"])
            self.assertEqual(numbers, ["13811115678", "13822225678"])
            # Ambiguous mask MUST NOT upgrade either conflicting full number to cross_validated
            for phone in res["phones"]:
                self.assertEqual(phone["status"], "single_source")
                self.assertEqual(len(phone["fragments"]), 1)
            self.assertTrue(any(u.get("ambiguous") and "138****5678" in u["masked"] for u in res["unresolved"]))
            snapshots.append([(p["number"], p["status"], p["sources"]) for p in res["phones"]])
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])

    def test_conflict_safe_partial_bridge_mask_emits_no_guessed_full_number(self):
        res = reconcile("测试有限公司", [
            self.frag("1381111****", "aiqicha_card"),
            self.frag("138****5678", "baidu_card"),
            self.frag("****2225678", "yellowurl"),
        ], "91330300MA2XXXXX11")
        self.assertEqual(res["phones"], [])
        self.assertTrue(any(u.get("ambiguous") and "138****5678" in u["masked"] for u in res["unresolved"]))

    def test_detect_agency_suspect_signals(self):
        # 1. shared_entity_count >= 3
        s1 = detect_agency_suspect("13811115678", address="浙江省温州市", shared_entity_count=5)
        self.assertTrue(s1["is_agency_suspect"])
        self.assertTrue(any("同号企业" in r for r in s1["reasons"]))

        # 2. cross-province mismatch (Taizhou/Zhejiang address vs Sichuan Chengdu 028 landline)
        s2 = detect_agency_suspect("02888881234", address="浙江省台州市路桥区", credit_code="91331004MA2XXXXX11")
        self.assertTrue(s2["is_agency_suspect"])
        self.assertTrue(any("跨省" in r for r in s2["reasons"]))

        # 3. agency email keyword
        s3 = detect_agency_suspect("057786771234", address="浙江省温州市", emails=["service@haocaishui.com"])
        self.assertTrue(s3["is_agency_suspect"])
        self.assertTrue(any("代账" in r or "财税" in r for r in s3["reasons"]))

        # 4. shared 400 number
        s4 = detect_agency_suspect("4008881234", address="浙江省温州市", shared_entity_count=2)
        self.assertTrue(s4["is_agency_suspect"])
        self.assertTrue(any("400" in r for r in s4["reasons"]))

        # 5. clean local landline
        s5 = detect_agency_suspect("057786771234", address="浙江省温州市", emails=["sales@acme-brush.com"], shared_entity_count=1)
        self.assertFalse(s5["is_agency_suspect"])
        self.assertEqual(s5["reasons"], [])

    def test_email_prefix_plus_qcc_3digit_never_upgrades_to_grade_a(self):
        reconciled = reconcile("金华双友有限公司", [], "91330702MA2XXXXX11")
        reconciled["email_hints"] = email_phone_hints(["15957960999@139.com"])
        enriched = enrich_reconciled_contacts(
            reconciled,
            address="浙江省金华市",
            emails=["15957960999@139.com"],
            qcc_prefixes=["159"],
        )
        self.assertEqual(enriched["phones"], [])
        self.assertEqual(enriched["email_hints"][0]["status"], "email_prefix_hint")
        self.assertEqual(enriched["email_hints"][0]["confidence_grade"], "C")
        self.assertIn("弱旁证", enriched["email_hints"][0]["prefix_match_note"])

    def test_confidence_grades_and_role_aware_scripts_never_name_legal_rep(self):
        reconciled = reconcile(
            "徐州瑞利木业有限公司",
            [
                self.frag("1586219****", "aiqicha_card", "2025年报"),
                self.frag("****2198552", "yellowurl"),
                self.frag("051688881234", "official_website"),
                self.frag("051688885678", "baidu_poi"),
                self.frag("051688889999", "riskbird_web", shared_entity_count=4),
            ],
            "9132032159558848XL",
        )
        enriched = enrich_reconciled_contacts(
            reconciled,
            address="江苏省徐州市邳州市",
            role="factory",
            legal_name="张大明",
        )
        by_num = {p["number"]: p for p in enriched["phones"]}
        self.assertEqual(by_num["15862198552"]["confidence_grade"], "A")
        self.assertEqual(by_num["051688881234"]["confidence_grade"], "B")
        self.assertEqual(by_num["051688885678"]["confidence_grade"], "C")
        self.assertEqual(by_num["051688889999"]["confidence_grade"], "D")
        for phone in enriched["phones"]:
            self.assertEqual(phone["role_label"], "生产工厂")
            self.assertNotIn("张大明", phone["opening_script"])
            self.assertIn("生产工厂", phone["opening_script"])
        self.assertIn("核实", by_num["051688889999"]["opening_script"])

        # Explicit contact_evidence MAY address the labeled contact person
        reconciled2 = reconcile(
            "徐州瑞利木业有限公司",
            [self.frag("15862198552", "official_website")],
            "9132032159558848XL",
        )
        enriched2 = enrich_reconciled_contacts(
            reconciled2,
            address="江苏省徐州市",
            role="brand_owner",
            legal_name="张大明",
            contact_evidence=[{
                "phone": "15862198552",
                "person": "李经理",
                "role": "商务联系人",
                "association": "explicit",
                "excerpt": "商务联系人：李经理 15862198552",
            }],
        )
        self.assertIn("李经理", enriched2["phones"][0]["opening_script"])
        self.assertIn("品牌方", enriched2["phones"][0]["opening_script"])
        self.assertNotIn("张大明", enriched2["phones"][0]["opening_script"])


if __name__ == "__main__":
    unittest.main()
