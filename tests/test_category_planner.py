import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import category_planner as cp


REQUIRED_CATEGORIES = [
    "按摩梳",
    "泡脚桶",
    "磁吸充电宝",
    "刮痧板",
    "筋膜球",
    "沐浴刷",
    "采耳工具",
    "地漏",
    "浴帘",
    "晾衣架",
]

REQUIRED_PLAN_KEYS = {
    "category",
    "platforms",
    "rule_fingerprint",
    "queries",
    "platform_queries",
    "include_patterns",
    "exclude_patterns",
    "accessory_patterns",
    "electric_patterns",
    "exclude_electric",
    "merchant_hint_patterns",
    "relevant_trademark_classes",
    "price_outlier_floor",
    "min_spu",
    "min_share",
    "high_match_share",
    "scope_note",
}


class CategoryPlannerTests(unittest.TestCase):
    def test_builtin_catalog_covers_all_required_categories(self):
        for cat in REQUIRED_CATEGORIES:
            self.assertIn(cat, cp.CATEGORY_CATALOG, f"missing catalog entry for {cat}")
            entry = cp.CATEGORY_CATALOG[cat]
            self.assertGreaterEqual(len(entry["queries"]), 6, cat)
            self.assertTrue(entry["include_patterns"], cat)
            self.assertTrue(entry["exclude_patterns"], cat)
            self.assertTrue(entry["accessory_patterns"], cat)
            self.assertTrue(entry["relevant_trademark_classes"], cat)
            self.assertGreater(entry["price_outlier_floor"], 0, cat)

    def test_plan_category_contract_and_deterministic_fingerprint(self):
        plan_a = cp.plan_category("按摩梳", platforms=["taobao", "tmall", "douyin", "pinduoduo"])
        plan_b = cp.plan_category("按摩梳", platforms=["taobao", "tmall", "douyin", "pinduoduo"])
        self.assertTrue(REQUIRED_PLAN_KEYS.issubset(plan_a.keys()))
        self.assertEqual(plan_a["rule_fingerprint"], plan_b["rule_fingerprint"])
        self.assertEqual(len(plan_a["rule_fingerprint"]), 64)
        self.assertEqual(plan_a["min_spu"], 10)
        self.assertAlmostEqual(plan_a["min_share"], 0.30)
        self.assertAlmostEqual(plan_a["high_match_share"], 0.50)
        for p in ("taobao", "tmall", "douyin", "pinduoduo"):
            self.assertIn(p, plan_a["platform_queries"])
            self.assertTrue(plan_a["platform_queries"][p])

        plan_no_elec = cp.plan_category("按摩梳", exclude_electric=True)
        self.assertTrue(plan_no_elec["exclude_electric"])
        self.assertNotEqual(plan_a["rule_fingerprint"], plan_no_elec["rule_fingerprint"])

    def test_plan_category_merges_custom_queries_and_normalizes_platform_aliases(self):
        plan = cp.plan_category(
            "地漏",
            platforms=["淘宝", "抖音", "拼多多"],
            custom_queries=["防臭地漏芯工厂", "地漏"],
        )
        self.assertEqual(plan["platforms"], ["taobao", "douyin", "pinduoduo"])
        self.assertIn("防臭地漏芯工厂", plan["queries"])
        # Deduplicated
        self.assertEqual(len(plan["queries"]), len(set(plan["queries"])))
        for p in ("taobao", "douyin", "pinduoduo"):
            self.assertIn("防臭地漏芯工厂", plan["platform_queries"][p])

    def test_exclude_electric_filters_electric_default_queries(self):
        plan = cp.plan_category("泡脚桶", exclude_electric=True)
        self.assertTrue(plan["exclude_electric"])
        for q in plan["queries"]:
            self.assertNotIn("电动", q)
            self.assertNotIn("恒温", q)
        for plat_queries in plan["platform_queries"].values():
            for q in plat_queries:
                self.assertNotIn("电动", q)
                self.assertNotIn("恒温", q)

    def test_bath_tub_category_excludes_foot_tubs_baby_tubs_and_bath_bags(self):
        plan = cp.plan_category("泡澡桶")
        self.assertIn("折叠泡澡桶", plan["queries"])
        self.assertIn("折叠浴缸", plan["queries"])
        purity = cp.score_shop_purity([
            {"item_id": "1", "title": "加厚折叠浴缸 成人全身家用泡澡桶", "price": 189.0},
            {"item_id": "2", "title": "大人洗澡桶 便携保温沐浴桶", "price": 159.0},
            {"item_id": "3", "title": "家用电动泡脚桶 恒温足浴盆", "price": 299.0},
            {"item_id": "4", "title": "新生儿婴儿浴盆 宝宝洗澡盆", "price": 89.0},
            {"item_id": "5", "title": "一次性泡澡袋 浴缸套加厚", "price": 19.9},
            {"item_id": "6", "title": "泡澡桶保温盖子 折叠浴桶配件支架", "price": 29.0},
        ], plan)
        self.assertEqual(purity["target_spu"], 2)
        self.assertEqual(purity["exact_shop_spu_seen"], 6)

    def test_build_generic_plan_for_unknown_chinese_category(self):
        generic = cp.build_generic_plan("硅胶折叠水杯")
        self.assertIn("硅胶折叠水杯", generic["queries"])
        self.assertGreaterEqual(len(generic["queries"]), 4)
        self.assertTrue(generic["include_patterns"])
        self.assertTrue(generic["relevant_trademark_classes"])
        plan = cp.plan_category("露营折叠椅")
        self.assertTrue(REQUIRED_PLAN_KEYS.issubset(plan.keys()))
        self.assertGreaterEqual(len(plan["platform_queries"]["douyin"]), 2)
        self.assertGreaterEqual(len(plan["platform_queries"]["pinduoduo"]), 2)

    def test_generic_plan_infers_trademark_classes_by_domain(self):
        elec = cp.build_generic_plan("便携无线充电风扇")
        self.assertTrue(set(elec["relevant_trademark_classes"]) & {"09", "11"})
        health = cp.build_generic_plan("颈椎热敷按摩枕")
        self.assertTrue(set(health["relevant_trademark_classes"]) & {"10", "20", "21"})

    def test_score_shop_purity_high_match_dedup_and_price_outliers(self):
        plan = cp.plan_category("按摩梳")
        items = []
        for idx in range(12):
            items.append({
                "item_id": f"id-{idx}",
                "title": f"天然檀木气垫按摩梳 头皮经络梳 {idx}",
                "price": 39.9,
                "sales": "100+人付款",
            })
        # Duplicate item_id should not double count
        items.append({
            "item_id": "id-0",
            "title": "天然檀木气垫按摩梳 头皮经络梳 0",
            "price": 39.9,
        })
        # Fallback dedup by normalized title when item_id missing
        items.append({"title": "便携 气垫按摩梳 家用", "price": 29.0})
        items.append({"title": "便携气垫按摩梳家用", "price": 29.0})
        # Price-hook lure (< price_outlier_floor)
        items.append({"item_id": "lure-1", "title": "檀木按摩梳 专拍引流", "price": "￥0.01"})
        # Accessory item
        items.append({"item_id": "acc-1", "title": "按摩梳收纳袋 保护套 配件", "price": 9.9})
        # Excluded pet item
        items.append({"item_id": "pet-1", "title": "宠物猫咪狗狗按摩梳", "price": 19.9})
        # Unrelated item
        items.append({"item_id": "unrel-1", "title": "纯棉毛巾 浴室擦脸巾", "price": 15.0})

        result = cp.score_shop_purity(items, plan, sales_metric_label="测试销量口径")
        self.assertEqual(result["exact_shop_spu_seen"], 17)
        self.assertEqual(result["target_spu"], 13)
        self.assertEqual(result["price_outlier_spu"], 1)
        self.assertEqual(result["accessory_spu"], 1)
        self.assertEqual(result["excluded_spu"], 1)
        self.assertEqual(result["unrelated_spu"], 1)
        self.assertTrue(result["passes_minimum"])
        self.assertEqual(result["match_grade"], "高匹配")
        self.assertEqual(result["sales_metric_label"], "测试销量口径")
        self.assertLessEqual(len(result["kept_samples"]), 20)
        self.assertLessEqual(len(result["dropped_samples"]), 20)
        self.assertGreater(result["target_share"], 0.7)

    def test_score_shop_purity_exclude_electric_and_sample_caps(self):
        plan = cp.plan_category("按摩梳", exclude_electric=True)
        items = [{"item_id": f"m-{i}", "title": f"手工木质按摩梳 {i}", "price": 45.0} for i in range(10)]
        items += [{"item_id": f"e-{i}", "title": f"电动红光头皮按摩梳 充电款 {i}", "price": 129.0} for i in range(15)]
        items += [{"item_id": f"k-{i}", "title": f"牛角经络按摩梳 {i}", "price": 55.0} for i in range(15)]
        res = cp.score_shop_purity(items, plan)
        self.assertEqual(res["target_spu"], 25)
        self.assertEqual(res["electric_spu"], 15)
        self.assertEqual(res["exact_shop_spu_seen"], 40)
        self.assertEqual(len(res["kept_samples"]), 20)
        self.assertEqual(len(res["dropped_samples"]), 15)
        self.assertTrue(res["passes_minimum"])
        self.assertEqual(res["match_grade"], "高匹配")

    def test_score_shop_purity_pass_standard_vs_fail(self):
        plan = cp.plan_category("泡脚桶")
        items = [{"item_id": f"t-{i}", "title": f"折叠保温泡脚桶 足浴盆 {i}", "price": 59.0} for i in range(10)]
        items += [{"item_id": f"u-{i}", "title": f"家用收纳筐 脏衣篮 {i}", "price": 29.0} for i in range(15)]
        res = cp.score_shop_purity(items, plan)
        # 10 / 25 = 0.40 -> passes (>=10, >=0.30) but <0.50 -> 达标
        self.assertTrue(res["passes_minimum"])
        self.assertEqual(res["match_grade"], "达标")

        fail_res = cp.score_shop_purity(items[:5], plan)
        self.assertFalse(fail_res["passes_minimum"])
        self.assertEqual(fail_res["match_grade"], "不达标")

    def test_score_shop_purity_empty(self):
        plan = cp.plan_category("浴帘")
        res = cp.score_shop_purity([], plan)
        self.assertEqual(res["exact_shop_spu_seen"], 0)
        self.assertEqual(res["target_spu"], 0)
        self.assertEqual(res["target_share"], 0.0)
        self.assertFalse(res["passes_minimum"])
        self.assertEqual(res["match_grade"], "不达标")


if __name__ == "__main__":
    unittest.main()
