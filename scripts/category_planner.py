"""Smart category planner & shop purity scorer for multi-platform merchant discovery.

Provides:
- Rich built-in `CATEGORY_CATALOG` for high-frequency recruitment categories.
- Heuristic `build_generic_plan(category)` expanding any Chinese category into
  multi-platform queries (taobao, tmall, douyin, pinduoduo), classification regexes,
  and Nice trademark classes.
- `plan_category(...)` returning a deterministic rule plan with SHA-256 `rule_fingerprint`.
- `score_shop_purity(...)` classifying items via `common.classify_item`, deduplicating
  by `item_id` (or normalized title fallback), and flagging price-hook lure listings.
"""

import hashlib
import json
import re

from common import classify_item, clean_title, normalize


DEFAULT_PLATFORMS = ("taobao", "tmall", "douyin", "pinduoduo")

PLATFORM_ALIASES = {
    "taobao": "taobao",
    "tb": "taobao",
    "淘宝": "taobao",
    "tmall": "tmall",
    "tm": "tmall",
    "天猫": "tmall",
    "taobao_tmall": "taobao_tmall",
    "tb_tm": "taobao_tmall",
    "淘宝天猫": "taobao_tmall",
    "douyin": "douyin",
    "dy": "douyin",
    "抖店": "douyin",
    "抖音": "douyin",
    "抖音小店": "douyin",
    "pinduoduo": "pinduoduo",
    "pdd": "pinduoduo",
    "拼多多": "pinduoduo",
    "1688": "1688",
    "alibaba": "1688",
    "alibaba1688": "1688",
    "阿里巴巴": "1688",
    "xiaohongshu": "xiaohongshu",
    "xhs": "xiaohongshu",
    "小红书": "xiaohongshu",
}

DEFAULT_EXCLUDE_PATTERNS = [
    "宠物|猫咪|狗狗|犬用",
    "假发|娃娃|手办|模型|玩具",
    "教程|维修|租赁|代拍|定金|补差价|邮费专拍",
]

DEFAULT_ACCESSORY_PATTERNS = [
    "配件|替换头|替换芯|替换件|备用|收纳袋|包装盒|说明书|保护套|底座|支架|充电线|连接线",
]

DEFAULT_ELECTRIC_PATTERNS = [
    "电动|充电|插电|USB|锂电|恒温|加热|红光|激光|震动|智能|射频|微电流|按摩仪|理疗仪",
]

CATEGORY_CATALOG = {
    "按摩梳": {
        "queries": [
            "按摩梳",
            "头皮按摩梳",
            "头部按摩梳",
            "气垫按摩梳",
            "经络按摩梳",
            "木质按摩梳",
            "檀木按摩梳",
            "洗头按摩梳",
            "头皮清洁按摩梳",
        ],
        "platform_extras": {
            "douyin": ["经络梳头皮按摩", "檀木五指按摩梳"],
            "pinduoduo": ["气垫梳按摩梳家用", "洗头刷头皮按摩梳"],
        },
        "include_patterns": [
            "按摩梳",
            "头皮梳",
            "经络梳",
            "气垫梳",
            "头疗梳",
            "洗头梳",
            "头皮按摩",
        ],
        "exclude_patterns": ["宠物|猫咪|狗狗|犬用", "假发|娃娃|模型", "教程|维修|租赁"],
        "accessory_patterns": ["替换头|替换齿|配件|收纳袋|包装盒|充电线|底座|保护套|梳套"],
        "electric_patterns": ["电动|充电|插电|红光|激光|震动|智能|射频|微电流"],
        "merchant_hint_patterns": ["梳|头疗|养生|个护|美发"],
        "relevant_trademark_classes": ["21", "10", "08"],
        "price_outlier_floor": 3.9,
        "exclude_electric": False,
        "scope_note": "按摩梳类目默认同时保留手动与电动按摩梳；排除宠物梳、假发梳、配件和非商品。",
    },
    "泡脚桶": {
        "queries": [
            "泡脚桶",
            "折叠泡脚桶",
            "足浴盆",
            "保温泡脚桶",
            "高深泡脚桶",
            "木质泡脚桶",
            "电动足浴盆",
            "过小腿泡脚桶",
            "便携泡脚袋",
        ],
        "platform_extras": {
            "douyin": ["折叠足浴盆家用", "恒温泡脚桶工厂"],
            "pinduoduo": ["过膝盖泡脚桶", "加厚折叠泡脚桶"],
        },
        "include_patterns": ["泡脚桶", "足浴盆", "足浴桶", "泡脚盆", "泡脚袋", "浴足盆", "足疗桶"],
        "exclude_patterns": ["足浴粉|泡脚药包|艾草包|浴盐", "宠物|洗脚布|毛巾", "教程|维修|租赁"],
        "accessory_patterns": ["盖子|电源线|遥控器|滚轮配件|收纳袋|过滤器|加热管|插头|药包盒"],
        "electric_patterns": ["电动|恒温|加热|熏蒸|气泡|冲浪|插电|遥控|杀菌|红光"],
        "merchant_hint_patterns": ["足浴|养生|泡脚|电器|家居|木桶"],
        "relevant_trademark_classes": ["11", "21", "10", "20"],
        "price_outlier_floor": 9.9,
        "exclude_electric": False,
        "scope_note": "泡脚桶类目覆盖手动折叠/木质桶及电动恒温足浴盆；排除纯泡脚药包/浴盐和单卖配件。",
    },
    "泡澡桶": {
        "queries": [
            "泡澡桶",
            "折叠泡澡桶",
            "成人泡澡桶",
            "折叠浴缸",
            "家用洗澡桶",
            "大人沐浴桶",
            "加厚保温泡澡桶",
            "便携泡澡桶",
            "实木泡澡桶",
        ],
        "platform_extras": {
            "tmall": ["泡澡桶旗舰店", "折叠浴缸成人家用"],
            "douyin": ["折叠泡澡桶大人全身", "家用便携浴缸源头工厂"],
            "pinduoduo": ["成人折叠泡澡桶加厚", "大人洗澡桶全身家用"],
        },
        "include_patterns": [
            "泡澡桶",
            "洗澡桶",
            "沐浴桶",
            "折叠浴缸",
            "泡澡缸",
            "成人浴桶",
            "大人浴桶",
            "浴桶",
            "充气浴缸",
            "便携浴缸",
        ],
        "exclude_patterns": [
            "泡脚桶|足浴盆|足浴桶|泡脚盆|洗脚桶",
            "宠物|猫咪|狗狗|犬用",
            "婴儿浴盆|宝宝浴盆|新生儿洗澡盆|儿童戏水池|游泳池",
            "一次性泡澡袋|泡澡袋|浴袋|浴缸套|浴缸膜|泡澡球|浴盐|沐浴露|搓澡巾",
            "教程|维修|租赁|代拍|定金|补差价",
        ],
        "accessory_patterns": [
            "浴桶盖|保温盖|浴缸盖|支架|支撑杆|排水管|充气泵|收纳袋|坐垫|靠垫|头枕|配件|替换|滤芯|托盘|置物架",
        ],
        "electric_patterns": ["电动|恒温|加热|熏蒸|桑拿|蒸箱|插电|智能|冲浪|按摩浴缸"],
        "merchant_hint_patterns": ["卫浴|沐浴|泡澡|浴桶|浴缸|家居|塑胶|木桶|日用"],
        "relevant_trademark_classes": ["11", "21", "20"],
        "price_outlier_floor": 39.0,
        "exclude_electric": False,
        "scope_note": "泡澡桶类目覆盖成人折叠泡澡桶、便携/充气浴缸与实木浴桶；排除泡脚桶、婴儿浴盆、一次性浴袋/浴盐及单卖盖板支架配件。",
    },
    "沐浴洗漱及按摩工具全量": {
        "queries": [
            "搓澡巾",
            "浴刷",
            "沐浴球",
            "洗漱杯",
            "肥皂盒",
            "分装瓶",
            "一次性泡澡袋",
            "泡脚桶",
            "按摩梳",
            "刮痧板",
            "洗头刷",
            "皂液器",
        ],
        "platform_extras": {
            "tmall": ["搓澡巾旗舰店", "泡脚桶旗舰店", "按摩梳旗舰店"],
            "douyin": ["搓澡神器源头工厂", "折叠泡脚桶家用", "经络按摩梳"],
            "pinduoduo": ["搓澡巾加厚", "旅行分装瓶套装", "泡脚桶过小腿"],
        },
        "include_patterns": [
            "漱口杯|洗漱杯|刷牙杯",
            "沐浴球|沐浴花|浴球|浴花",
            "搓澡巾|搓澡海绵|搓澡手套|洗澡巾|澡巾|搓泥",
            "肥皂盒|肥皂垫|肥皂托|香皂盒|香皂架|皂托|皂盒",
            "搓澡刷|洗澡刷|浴刷|沐浴刷|长柄刷|干刷",
            "浴帽|洗澡帽",
            "磨脚石|搓脚板|搓脚垫|搓脚石|修脚磨脚",
            "皂液器|起泡器|起泡网|打泡网|洗手机|按压瓶",
            "泡脚桶|泡脚袋|泡脚盆|足浴桶|足浴盆",
            "洗澡盆|泡澡桶|折叠浴缸|宠物浴盆|沐浴桶|洗澡桶|泡澡盆",
            "痒痒挠|不求人|挠痒",
            "汗蒸箱|汗蒸袋|汗蒸毯|桑拿箱",
            "洗头刷|洁面刷|洗脸刷|洗脸扑|洁面海绵|洗头梳",
            "坐浴盆|坐浴器|坐洗盆|坐便盆",
            "一次性擦脚布|一次性泡澡袋|一次性耳罩|一次性防水耳套|一次性地漏贴纸|一次性干发帽|一次性浴缸套|一次性修脚刀|泡澡袋|浴缸套|浴缸膜",
            "分装瓶|分装喷壶|喷雾瓶|旅行分装",
            "洗脸手腕带|挤牙膏器|身体乳手套|束发带|洗脸发带",
            "按摩梳|头皮梳|经络梳|刮痧梳|穴位梳|圆齿梳|气垫梳",
            "刮痧板|拨筋棒|按摩锤|经络锤|艾草锤|甩袋|拍打棒",
            "筋膜球|按摩走垫|指压板|花生球|按摩球",
        ],
        "exclude_patterns": [
            "教程|维修|租赁|代拍|定金|补差价|邮费专拍",
            "假发|手办|模型|盲盒",
        ],
        "accessory_patterns": [
            "包装盒|说明书|邮费链接|差价专拍",
        ],
        "electric_patterns": ["电动|充电|插电|恒温|加热|熏蒸|气泡|智能|射频|微电流"],
        "merchant_hint_patterns": ["卫浴|沐浴|洗漱|搓澡|家居|日用|个护|养生|梳|塑胶|足浴|分装"],
        "relevant_trademark_classes": ["21", "10", "11", "20", "08", "03", "35"],
        "excluded_shop_patterns": [
            "阿里健康大药房|天猫超市|苏宁易购|百亿补贴品牌优选|天猫国际|屈臣氏|名创优品|盒马|山姆|胖东来|沃尔玛|大润发|天天特卖工厂",
        ],
        "price_outlier_floor": 1.0,
        "exclude_electric": False,
        "scope_note": "覆盖用户全量 20 个沐浴洗漱与按摩工具四级类目（不均分，按店铺销量优先排序取头部 15-20 家），已排除平台自营超市及综合大卖场。",
    },
    "磁吸充电宝": {
        "queries": [
            "磁吸充电宝",
            "磁吸无线充电宝",
            "magsafe充电宝",
            "自带线磁吸充电宝",
            "超薄磁吸充电宝",
            "苹果磁吸充电宝",
            "10000毫安磁吸充电宝",
            "支架磁吸充电宝",
        ],
        "platform_extras": {
            "douyin": ["3C认证磁吸充电宝", "超薄磁吸移动电源"],
            "pinduoduo": ["磁吸无线快充充电宝", "自带线磁吸移动电源"],
        },
        "include_patterns": ["磁吸.{0,6}充电宝", "磁吸.{0,6}移动电源", "magsafe.{0,8}(?:充电宝|移动电源|背夹电池)"],
        "exclude_patterns": ["手机壳|引磁环|引磁片|保护膜|支架底座", "玩具|模型|租赁|共享"],
        "accessory_patterns": ["保护套|收纳包|数据线|充电线|引磁片|磁吸环|挂绳|包装盒"],
        "electric_patterns": ["快充|无线|PD|20W|30W|锂电|3C|移动电源|充电宝"],
        "merchant_hint_patterns": ["数码|3C|电子|充电|配件|科技"],
        "relevant_trademark_classes": ["09"],
        "price_outlier_floor": 19.9,
        "exclude_electric": False,
        "scope_note": "磁吸充电宝需含充电宝/移动电源核心语义，排除单纯引磁环、磁吸手机壳、保护套和数据线。",
    },
    "刮痧板": {
        "queries": [
            "刮痧板",
            "面部刮痧板",
            "牛角刮痧板",
            "玉石刮痧板",
            "蜜蜡刮痧板",
            "全身刮痧板",
            "经络刮痧板",
            "电动刮痧仪",
            "砭石刮痧板",
        ],
        "platform_extras": {
            "douyin": ["拨筋刮痧板套装", "天然牛角刮痧板"],
            "pinduoduo": ["面部拨筋刮痧板", "砭石刮痧板家用"],
        },
        "include_patterns": ["刮痧板", "刮痧片", "刮痧仪", "拨筋棒", "拨筋板", "刮疗板"],
        "exclude_patterns": ["精油|刮痧油|膏体|艾条", "宠物|猫咪|狗狗", "教程|挂图|穴位图|模型"],
        "accessory_patterns": ["收纳袋|布袋|包装盒|绒布袋|替换头|底座|礼盒空盒"],
        "electric_patterns": ["电动|加热|恒温|震动|微电流|红光|充电|智能|刮痧仪"],
        "merchant_hint_patterns": ["刮痧|养生|经络|牛角|玉石|砭石|个护"],
        "relevant_trademark_classes": ["10", "21", "08"],
        "price_outlier_floor": 2.9,
        "exclude_electric": False,
        "scope_note": "刮痧板覆盖手动材质（牛角/砭石/玉石/树脂）与电动刮痧仪；排除精油耗材、穴位挂图和空包装。",
    },
    "筋膜球": {
        "queries": [
            "筋膜球",
            "花生球按摩",
            "硅胶筋膜球",
            "足底按摩球",
            "肩颈筋膜球",
            "瑜伽筋膜球",
            "刺猬按摩球",
            "筋膜按摩球",
        ],
        "platform_extras": {
            "douyin": ["花生球肩颈放松", "瑜伽筋膜球套装"],
            "pinduoduo": ["加硬硅胶筋膜球", "足底刺球按摩球"],
        },
        "include_patterns": ["筋膜球", "花生球", "按摩球", "放松球", "足底球", "刺球按摩", "经络球"],
        "exclude_patterns": ["筋膜枪|乒乓球|网球玩具|羽毛球|宠物球|咬胶", "教程|课程|维修"],
        "accessory_patterns": ["收纳袋|网袋|打气筒|气针|绑带|包装盒"],
        "electric_patterns": ["电动|震动|充电|加热|热敷|智能|USB"],
        "merchant_hint_patterns": ["瑜伽|健身|运动|康复|理疗|按摩"],
        "relevant_trademark_classes": ["28", "10", "21"],
        "price_outlier_floor": 2.5,
        "exclude_electric": False,
        "scope_note": "筋膜球包含硅胶/TPE/软木单球、花生球和刺猬球；排除宠物玩具球和筋膜枪。",
    },
    "沐浴刷": {
        "queries": [
            "沐浴刷",
            "搓背刷",
            "长柄洗澡刷",
            "硅胶沐浴刷",
            "软毛洗澡刷",
            "猪鬃沐浴刷",
            "电动洗澡刷",
            "干刷身体刷",
        ],
        "platform_extras": {
            "douyin": ["长柄软毛搓澡刷", "猪鬃干刷身体刷"],
            "pinduoduo": ["硅胶长柄搓背刷", "双面洗澡刷家用"],
        },
        "include_patterns": ["沐浴刷", "洗澡刷", "搓背刷", "搓澡刷", "身体刷", "干刷", "浴刷"],
        "exclude_patterns": ["宠物|猫咪|狗狗|洗狗", "马桶刷|鞋刷|刷锅|清洁刷|牙刷|化妆刷", "教程|维修"],
        "accessory_patterns": ["替换刷头|挂钩|挂绳|收纳架|充电线|底座|单独刷头"],
        "electric_patterns": ["电动|旋转|充电|防水电机|智能|震动|自动"],
        "merchant_hint_patterns": ["沐浴|洗浴|卫浴|个护|刷具|家居"],
        "relevant_trademark_classes": ["21", "10"],
        "price_outlier_floor": 2.9,
        "exclude_electric": False,
        "scope_note": "沐浴刷限人体洗澡/搓背/干刷用途；严格排除宠物刷、马桶刷、鞋刷、锅刷和化妆刷。",
    },
    "采耳工具": {
        "queries": [
            "采耳工具",
            "掏耳勺",
            "可视采耳棒",
            "采耳套装",
            "发光掏耳勺",
            "不锈钢挖耳勺",
            "耳勺套装",
            "专业采耳工具",
            "硅胶掏耳勺",
        ],
        "platform_extras": {
            "douyin": ["高清可视采耳仪", "专业采耳全套工具"],
            "pinduoduo": ["不锈钢挖耳勺套装", "发光掏耳勺儿童"],
        },
        "include_patterns": ["采耳", "掏耳勺", "挖耳勺", "耳扒", "洗耳球", "鹅毛棒", "耳道清洁", "耳勺套装"],
        "exclude_patterns": ["棉签|耳塞|助听器|耳机|耳钉|耳环", "宠物|猫咪|狗狗洗耳", "教程|培训|加盟"],
        "accessory_patterns": ["替换耳勺头|耳勺套|镜头保护帽|充电线|收纳盒空盒|消毒棉片"],
        "electric_patterns": ["可视|wifi|高清|镜头|发光|充电|电动|LED|摄像头|智能"],
        "merchant_hint_patterns": ["采耳|耳勺|五金|个护|护理|养生"],
        "relevant_trademark_classes": ["08", "10", "21"],
        "price_outlier_floor": 2.0,
        "exclude_electric": False,
        "scope_note": "采耳工具含手动不锈钢/竹木套装与可视采耳棒；排除宠物洗耳、棉签、耳机和培训课程。",
    },
    "地漏": {
        "queries": [
            "地漏",
            "防臭地漏",
            "卫生间地漏",
            "全铜地漏",
            "不锈钢地漏",
            "长条地漏",
            "洗衣机地漏",
            "隐形地漏",
            "浴室地漏",
        ],
        "platform_extras": {
            "douyin": ["304不锈钢防臭地漏", "隐形长条淋浴地漏"],
            "pinduoduo": ["卫生间防反味地漏", "洗衣机专用地漏"],
        },
        "include_patterns": ["地漏", "排水漏", "下水漏", "防臭地漏", "隐形地漏", "条形地漏"],
        "exclude_patterns": ["疏通剂|管道疏通|除臭剂|除味剂", "地垫|脚垫|毛发过滤贴|一次性贴纸", "安装服务|维修"],
        "accessory_patterns": ["地漏芯|密封圈|防虫芯|盖板|提钩|变径接头|转换头|滤网"],
        "electric_patterns": ["电动|智能|充电|感应"],
        "merchant_hint_patterns": ["卫浴|五金|地漏|厨卫|建材|洁具"],
        "relevant_trademark_classes": ["11", "06", "19"],
        "price_outlier_floor": 4.9,
        "exclude_electric": False,
        "scope_note": "地漏以整套金属/隐形/长条/洗衣机地漏为主；单卖地漏芯/过滤贴/密封圈归为配件。",
    },
    "浴帘": {
        "queries": [
            "浴帘",
            "防水浴帘",
            "卫生间浴帘",
            "浴帘套装",
            "免打孔浴帘",
            "防霉浴帘",
            "磁性浴帘",
            "加厚浴帘",
            "折叠浴帘",
        ],
        "platform_extras": {
            "douyin": ["隐形折叠防水浴帘", "加厚防霉浴帘套装"],
            "pinduoduo": ["免打孔卫生间浴帘", "干湿分离防水浴帘"],
        },
        "include_patterns": ["浴帘", "淋浴帘", "干湿分离帘", "浴室隔断帘", "浴室门帘"],
        "exclude_patterns": ["窗帘|遮光帘|门帘空调|蚊帐|桌布", "清洗剂|除霉剂", "定制定金|补差价"],
        "accessory_patterns": ["浴帘杆|挂环|挂钩|挡水条|罗马圈|卡扣|配重铅块|支架"],
        "electric_patterns": ["电动|自动|智能|遥控"],
        "merchant_hint_patterns": ["浴帘|卫浴|家纺|家居|布艺|软装"],
        "relevant_trademark_classes": ["24", "20", "19"],
        "price_outlier_floor": 5.9,
        "exclude_electric": False,
        "scope_note": "浴帘涵盖防水布艺/PEVA/磁吸/折叠浴帘及套装；单独卖杆、挂环、挡水条归为配件。",
    },
    "晾衣架": {
        "queries": [
            "晾衣架",
            "落地晾衣架",
            "折叠晾衣架",
            "阳台晾衣架",
            "不锈钢晾衣架",
            "晾衣杆",
            "室内晾衣架",
            "伸缩晾衣架",
            "电动晾衣架",
        ],
        "platform_extras": {
            "douyin": ["折叠落地晾衣架加厚", "阳台电动晾衣架"],
            "pinduoduo": ["不锈钢落地晒衣架", "室外折叠晾衣架"],
        },
        "include_patterns": ["晾衣架", "晒衣架", "晾衣杆", "晒被架", "晾鞋架", "凉衣架"],
        "exclude_patterns": ["衣架子防滑|无痕衣架|裤架|衣夹|晾衣绳", "娃娃|玩具|模型|安装费|维修"],
        "accessory_patterns": ["钢丝绳|手摇器|顶座|滑轮|万向轮|膨胀螺丝|遥控器|LED灯板|母衣夹|配件包"],
        "electric_patterns": ["电动|智能|遥控|烘干|消毒|语音|升降机|照明|风干"],
        "merchant_hint_patterns": ["晾衣|晒衣|家居|五金|阳台|收纳"],
        "relevant_trademark_classes": ["21", "06", "11", "20"],
        "price_outlier_floor": 9.9,
        "exclude_electric": False,
        "scope_note": "晾衣架聚焦落地/折叠/阳台/电动整机；排除普通小衣架、衣夹及钢丝绳/手摇器等维修件。",
    },
}


# Keyword heuristics for inferring Nice trademark classes & outlier price floors
_CLASS_HEURISTICS = [
    (("充电", "电源", "数据线", "数码", "耳机", "音响", "蓝牙", "手机", "平板", "电脑", "电池", "磁吸"), ["09"]),
    (("按摩", "理疗", "筋膜", "刮痧", "拔罐", "艾灸", "采耳", "护膝", "护腰", "足疗", "热敷"), ["10", "21"]),
    (("灯", "照明", "吹风", "泡脚", "足浴", "净水", "地漏", "花洒", "水龙头", "加热", "暖风", "风扇"), ["11"]),
    (("五金", "锁", "钩", "挂钩", "合页", "不锈钢", "铝合金", "水管", "晾衣杆"), ["06", "21"]),
    (("家具", "椅", "桌", "凳", "架", "柜", "枕", "床垫", "收纳"), ["20"]),
    (("梳", "刷", "杯", "壶", "锅", "铲", "碗", "盒", "桶", "盆", "拖把", "抹布", "晾衣"), ["21"]),
    (("帘", "毛巾", "浴巾", "床单", "被", "毯", "布艺", "枕套"), ["24"]),
    (("瑜伽", "健身", "球", "露营", "帐篷", "钓", "跳绳", "护具"), ["28"]),
    (("刀", "剪", "钳", "耳勺", "指甲", "工具"), ["08"]),
    (("箱", "包", "袋", "背", "旅行"), ["18"]),
]


def _dedupe_preserve(items):
    seen = set()
    out = []
    for item in items or []:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def normalize_platform(name):
    raw = str(name or "").strip().lower()
    return PLATFORM_ALIASES.get(raw, raw)


def _infer_trademark_classes(category):
    classes = []
    for keywords, mapped in _CLASS_HEURISTICS:
        if any(kw in category for kw in keywords):
            classes.extend(mapped)
    if not classes:
        classes = ["21", "35"]
    return _dedupe_preserve(classes)


def _infer_price_floor(category):
    if any(k in category for k in ("充电宝", "电机", "电动", "投影", "吸尘器", "加湿器", "筋膜枪", "电饭煲")):
        return 15.0
    if any(k in category for k in ("架", "桶", "椅", "桌", "柜", "箱", "锅")):
        return 9.9
    return 3.9


def _expand_generic_queries(category):
    base = [
        category,
        f"家用{category}",
        f"便携{category}",
        f"加厚{category}",
        f"新款{category}",
        f"{category}套装",
    ]
    # Include core synonym when category ends with common suffixes
    if len(category) >= 3 and any(category.endswith(sfx) for sfx in ("工具", "用品", "套装", "器具", "设备")):
        stem = category[:-2]
        if len(stem) >= 2:
            base.append(stem)
            base.append(f"{stem}套装")
    return _dedupe_preserve(base)


def build_generic_plan(category):
    """Heuristically expand any arbitrary Chinese category into a structured plan."""
    clean_cat = clean_title(category)
    if not clean_cat:
        raise ValueError("category must not be empty")

    queries = _expand_generic_queries(clean_cat)
    include_patterns = [re.escape(clean_cat)]
    if len(clean_cat) >= 4:
        # Add relaxed pattern allowing short modifier between 2-char prefix & suffix
        prefix, suffix = clean_cat[:2], clean_cat[-2:]
        include_patterns.append(f"{re.escape(prefix)}.{{0,4}}{re.escape(suffix)}")

    trademark_classes = _infer_trademark_classes(clean_cat)
    hint_terms = [clean_cat[:2]] if len(clean_cat) >= 2 else [clean_cat]
    if len(clean_cat) >= 3:
        hint_terms.append(clean_cat[-2:])

    return {
        "queries": queries,
        "platform_extras": {
            "tmall": [f"{clean_cat}官方旗舰", f"品牌{clean_cat}"],
            "douyin": [f"{clean_cat}源头工厂", f"爆款{clean_cat}"],
            "pinduoduo": [f"{clean_cat}厂家直销", f"高性价比{clean_cat}"],
        },
        "include_patterns": _dedupe_preserve(include_patterns),
        "exclude_patterns": list(DEFAULT_EXCLUDE_PATTERNS),
        "accessory_patterns": list(DEFAULT_ACCESSORY_PATTERNS),
        "electric_patterns": list(DEFAULT_ELECTRIC_PATTERNS),
        "merchant_hint_patterns": _dedupe_preserve(hint_terms),
        "relevant_trademark_classes": trademark_classes,
        "price_outlier_floor": _infer_price_floor(clean_cat),
        "exclude_electric": False,
        "scope_note": f"自动启发式生成的「{clean_cat}」类目规则：默认保留命中类目语义的成品，排除配件、宠物用品和非商品；请结合首批抽样复核同义词。",
    }


def _build_platform_queries(base_queries, platform_extras, platforms, category, custom_queries=None):
    custom = list(custom_queries or [])
    platform_queries = {}
    for platform in platforms:
        if platform == "taobao":
            q_list = [*base_queries, *custom]
        elif platform == "tmall":
            extras = platform_extras.get("tmall") or [f"{category}旗舰"]
            q_list = [*base_queries, *extras, *custom]
        elif platform == "douyin":
            extras = platform_extras.get("douyin") or [f"{category}源头", f"爆款{category}"]
            q_list = [*base_queries[:6], *extras, *custom]
        elif platform == "pinduoduo":
            extras = platform_extras.get("pinduoduo") or [f"{category}批发", f"{category}直销"]
            q_list = [*base_queries[:6], *extras, *custom]
        elif platform == "taobao_tmall":
            extras = platform_extras.get("tmall") or []
            q_list = [*base_queries, *extras, *custom]
        else:
            q_list = [*base_queries[:5], *custom]
        platform_queries[platform] = _dedupe_preserve(q_list)
    return platform_queries


def compute_rule_fingerprint(plan):
    """Return deterministic SHA-256 hex digest of normalized classification rules."""
    canonical = {
        "category": clean_title(plan.get("category", "")),
        "include_patterns": sorted(set(plan.get("include_patterns") or [])),
        "exclude_patterns": sorted(set(plan.get("exclude_patterns") or [])),
        "accessory_patterns": sorted(set(plan.get("accessory_patterns") or [])),
        "electric_patterns": sorted(set(plan.get("electric_patterns") or [])),
        "exclude_electric": bool(plan.get("exclude_electric", False)),
        "price_outlier_floor": float(plan.get("price_outlier_floor") or 0.0),
        "min_spu": int(plan.get("min_spu", 10)),
        "min_share": round(float(plan.get("min_share", 0.30)), 4),
        "high_match_share": round(float(plan.get("high_match_share", 0.50)), 4),
    }
    blob = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def plan_category(category, platforms=None, exclude_electric=None, custom_queries=None):
    """Build a complete multi-platform discovery & purity-scoring plan."""
    clean_cat = clean_title(category)
    if not clean_cat:
        raise ValueError("category must not be empty")

    source = CATEGORY_CATALOG.get(clean_cat)
    if source is None:
        source = build_generic_plan(clean_cat)

    raw_platforms = platforms if platforms else list(DEFAULT_PLATFORMS)
    norm_platforms = _dedupe_preserve(normalize_platform(p) for p in raw_platforms)

    effective_exclude_electric = (
        bool(exclude_electric) if exclude_electric is not None else bool(source.get("exclude_electric", False))
    )
    electric_patterns = list(source.get("electric_patterns") or DEFAULT_ELECTRIC_PATTERNS)
    electric_re = (
        re.compile("|".join(f"(?:{p})" for p in electric_patterns if p), re.I)
        if effective_exclude_electric and electric_patterns
        else None
    )

    base_queries = list(source.get("queries") or [clean_cat])
    extras = dict(source.get("platform_extras") or {})
    if electric_re is not None:
        base_queries = [q for q in base_queries if not electric_re.search(q)] or [clean_cat]
        extras = {
            plat: [q for q in qs if not electric_re.search(q)]
            for plat, qs in extras.items()
        }
    clean_custom = _dedupe_preserve(custom_queries or [])
    platform_queries = _build_platform_queries(base_queries, extras, norm_platforms, clean_cat, custom_queries=clean_custom)
    merged_queries = _dedupe_preserve(
        [q for p in norm_platforms for q in platform_queries.get(p, [])] + base_queries + clean_custom
    )

    plan = {
        "category": clean_cat,
        "platforms": norm_platforms,
        "queries": merged_queries,
        "platform_queries": platform_queries,
        "include_patterns": list(source.get("include_patterns") or [re.escape(clean_cat)]),
        "exclude_patterns": list(source.get("exclude_patterns") or DEFAULT_EXCLUDE_PATTERNS),
        "accessory_patterns": list(source.get("accessory_patterns") or DEFAULT_ACCESSORY_PATTERNS),
        "electric_patterns": list(source.get("electric_patterns") or DEFAULT_ELECTRIC_PATTERNS),
        "exclude_electric": bool(source.get("exclude_electric", False)) if exclude_electric is None else bool(exclude_electric),
        "merchant_hint_patterns": list(source.get("merchant_hint_patterns") or []),
        "excluded_shop_patterns": list(
            source.get("excluded_shop_patterns")
            or ["阿里健康大药房|天猫超市|苏宁易购|百亿补贴品牌优选|天猫国际自营"]
        ),
        "relevant_trademark_classes": list(source.get("relevant_trademark_classes") or ["21", "35"]),
        "price_outlier_floor": float(source.get("price_outlier_floor", 3.9)),
        "min_spu": 10,
        "min_share": 0.30,
        "high_match_share": 0.50,
        "scope_note": str(source.get("scope_note") or ""),
    }
    plan["rule_fingerprint"] = compute_rule_fingerprint(plan)
    return plan


def _parse_item_price(value):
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


def score_shop_purity(items, plan, sales_metric_label=""):
    """Classify and score a shop's item sample against a category plan."""
    deduped = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        title = clean_title(item.get("title") or item.get("name") or "")
        item_id = str(item.get("item_id") or item.get("goods_id") or item.get("id") or "").strip()
        dedup_key = f"id:{item_id}" if item_id else f"title:{normalize(title)}"
        if not dedup_key or dedup_key == "title:":
            continue
        if dedup_key not in deduped:
            deduped[dedup_key] = {**item, "title": title, "item_id": item_id}

    price_floor = float(plan.get("price_outlier_floor") or 0.0)
    min_spu = int(plan.get("min_spu", 10))
    min_share = float(plan.get("min_share", 0.30))
    high_match_share = float(plan.get("high_match_share", 0.50))

    kept = []
    dropped = []
    electric_spu = 0
    accessory_spu = 0
    excluded_spu = 0
    unrelated_spu = 0
    price_outlier_spu = 0

    for item in deduped.values():
        cls = classify_item(item["title"], plan)
        price = _parse_item_price(item.get("price"))
        is_price_outlier = price is not None and price_floor > 0 and price < price_floor
        entry = {
            "item_id": item.get("item_id", ""),
            "title": item["title"],
            "price": price,
            "sales": item.get("sales") or item.get("sales_text") or "",
        }
        if is_price_outlier:
            price_outlier_spu += 1
            dropped.append({**entry, "drop_reason": "price_outlier"})
        elif cls["relevant"]:
            kept.append(entry)
        elif cls["excluded"]:
            excluded_spu += 1
            dropped.append({**entry, "drop_reason": "excluded"})
        elif cls["accessory"] and cls["category_match"]:
            accessory_spu += 1
            dropped.append({**entry, "drop_reason": "accessory"})
        elif cls["electric"] and cls["category_match"] and plan.get("exclude_electric"):
            electric_spu += 1
            dropped.append({**entry, "drop_reason": "electric_excluded"})
        else:
            unrelated_spu += 1
            dropped.append({**entry, "drop_reason": "unrelated"})

    total = len(deduped)
    target_spu = len(kept)
    share = (target_spu / total) if total else 0.0
    passes = target_spu >= min_spu and share >= min_share
    grade = "高匹配" if passes and share >= high_match_share else ("达标" if passes else "不达标")

    return {
        "category": plan.get("category", ""),
        "rule_fingerprint": plan.get("rule_fingerprint", ""),
        "exact_shop_spu_seen": total,
        "target_spu": target_spu,
        "electric_spu": electric_spu,
        "accessory_spu": accessory_spu,
        "excluded_spu": excluded_spu,
        "unrelated_spu": unrelated_spu,
        "price_outlier_spu": price_outlier_spu,
        "target_share": round(share, 4),
        "passes_minimum": passes,
        "match_grade": grade,
        "sales_metric_label": sales_metric_label,
        "kept_samples": kept[:20],
        "dropped_samples": dropped[:20],
    }
