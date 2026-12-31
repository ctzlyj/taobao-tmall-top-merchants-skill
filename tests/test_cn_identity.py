import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cn_identity


class UsccTests(unittest.TestCase):
    def test_validate_uscc_accepts_valid_codes_and_rejects_corrupted_checksum(self):
        # GB 32100-2015 标准官方示例与合法构造码
        valid_enterprise = cn_identity.compute_uscc_with_check_digit("91330782MA284E2D7")
        self.assertTrue(cn_identity.validate_uscc(valid_enterprise))
        corrupted = valid_enterprise[:-1] + ("0" if valid_enterprise[-1] != "0" else "1")
        self.assertFalse(cn_identity.validate_uscc(corrupted))
        self.assertFalse(cn_identity.validate_uscc("91330782MA284E2D7I"))  # 禁用字母 I
        self.assertFalse(cn_identity.validate_uscc("12345"))

    def test_decode_uscc_identifies_entity_type_institution_and_province(self):
        ent = cn_identity.compute_uscc_with_check_digit("91330303MAKLJH1RX")
        info = cn_identity.decode_uscc(ent)
        self.assertTrue(info["valid"])
        self.assertEqual(info["category"], "enterprise")
        self.assertFalse(info["is_institution"])
        self.assertEqual(info["province"], "浙江省")
        self.assertEqual(info["city"], "温州市")

        inst = cn_identity.compute_uscc_with_check_digit("12320000466006834")
        inst_info = cn_identity.decode_uscc(inst)
        self.assertTrue(inst_info["valid"])
        self.assertTrue(inst_info["is_institution"])
        self.assertEqual(inst_info["province"], "江苏省")


class PhoneGeoTests(unittest.TestCase):
    def test_lookup_phone_geo_mobile_landline_and_400(self):
        mobile = cn_identity.lookup_phone_geo("13958880000")
        self.assertEqual(mobile["kind"], "mobile")
        self.assertTrue(mobile["valid"])
        self.assertEqual(mobile["province"], "浙江省")
        self.assertEqual(mobile["city"], "温州市")

        landline = cn_identity.lookup_phone_geo("0769-27220000")
        self.assertEqual(landline["kind"], "landline")
        self.assertEqual(landline["province"], "广东省")
        self.assertEqual(landline["city"], "东莞市")

        toll = cn_identity.lookup_phone_geo("400-800-1234")
        self.assertEqual(toll["kind"], "400")

    def test_compare_phone_to_region_detects_city_match_and_cross_province_mismatch(self):
        matched = cn_identity.compare_phone_to_region(
            "13958880000", address="浙江省温州市龙湾区某某工业园"
        )
        self.assertEqual(matched["relation"], "city_match")

        mismatched = cn_identity.compare_phone_to_region(
            "13958880000", address="四川省成都市高新区天府大道100号"
        )
        self.assertEqual(mismatched["relation"], "province_mismatch")

    def test_classify_city_from_address_handles_hangzhou_bay_and_uscc_fallback(self):
        # 实战踩坑：杭州湾新区属于宁波市，不得误判为杭州市
        loc = cn_identity.classify_city_from_address("浙江省宁波市杭州湾新区滨海二路88号")
        self.assertEqual(loc["province"], "浙江省")
        self.assertEqual(loc["city"], "宁波市")

        # 无省市前缀时由信用代码 3-6 位兜底
        uscc = cn_identity.compute_uscc_with_check_digit("91330782MA284E2D7")
        fallback = cn_identity.classify_city_from_address("城西街道工业园区8号", credit_code=uscc)
        self.assertEqual(fallback["province"], "浙江省")
        self.assertEqual(fallback["city"], "金华市")

        # 实战踩坑：浙江省台州市地址含“山西村/山西路”不得误判为山西省台州市
        taizhou_uscc = cn_identity.compute_uscc_with_check_digit("91331023MA2K75JL3")
        tz_loc = cn_identity.classify_city_from_address("浙江省台州市天台县福溪街道山西村88号", credit_code=taizhou_uscc)
        self.assertEqual(tz_loc["province"], "浙江省")
        self.assertEqual(tz_loc["city"], "台州市")


class FuzzyEntityTests(unittest.TestCase):
    def test_strip_former_name_and_homophone_and_ocr_typo_match(self):
        self.assertEqual(
            cn_identity.strip_former_name("义乌市茑珞贸易有限公司曾用名：义乌旧名贸易有限公司"),
            "义乌市茑珞贸易有限公司",
        )
        # 实战踩坑：营业执照 OCR 形近字 莺珞 vs 茑珞
        ocr_sim = cn_identity.entity_name_similarity("义乌市莺珞贸易有限公司", "义乌市茑珞贸易有限公司")
        self.assertGreaterEqual(ocr_sim["char_ratio"], 0.85)
        self.assertTrue(ocr_sim["single_char_typo"])
        self.assertTrue(ocr_sim["likely_typo_match"])

        # 同音字匹配：盈洛 vs 营洛
        homo_sim = cn_identity.entity_name_similarity("义乌市盈洛贸易有限公司", "义乌市营洛贸易有限公司")
        self.assertTrue(homo_sim["homophone_match"])
        self.assertTrue(homo_sim["likely_typo_match"])

        # 异地相似名绝不误判为同一实体错字
        diff = cn_identity.entity_name_similarity("安徽亮鑫科技有限公司", "山东亮鑫科技有限公司")
        self.assertFalse(diff["likely_typo_match"])


if __name__ == "__main__":
    unittest.main()
