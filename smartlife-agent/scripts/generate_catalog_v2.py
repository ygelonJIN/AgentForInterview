#!/usr/bin/env python3
"""确定性生成 6000 件全品类客观属性商品库（v2.0 架构，0 LLM Token）。

设计原则（见 docs/开放域选品与触发机制重构设计.md 3.3 节）：
1. 0 LLM Token，100% 确定性生成，保证可复现；
2. 不打作弊流行风格标签（绝不出现“小香风/老钱风/美拉德/巴恩风/音乐节风”等词），
   只写真实客观物理属性（材质、颜色、领型、版型、季节、人群、数值 specs）；
3. 故意留白 3 个小众品类（汉服/马面裙、哥特洛丽塔裙、单板滑雪护具）用于评测 no_match；
4. 户外露营/登山/水上严格保留温标、防水指数、人数、R 值、流明、容量、UPF 等硬规格 specs；
5. 童装明确标记 is_kids=True 与 audience="kids"，便于成人行程硬门禁验证；
6. 改库前自动备份为 data/products.db.backup-v2-<timestamp>，不影响 data/accounts.db。

用法::

    python scripts/generate_catalog_v2.py --dry-run --sample 15
    python scripts/generate_catalog_v2.py
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "products.db"

FORBIDDEN_BUZZWORDS = (
    "小香风",
    "老钱风",
    "美拉德",
    "巴恩风",
    "格雷系",
    "音乐节风",
    "汉服",
    "马面裙",
    "洛丽塔",
    "单板滑雪护具",
)

SEED_USERS = [
    ("user_001", "张三", 28, "户外运动爱好者，喜欢露营和登山", 5000.0),
    ("user_002", "李四", 25, "时尚达人，关注新品和潮流", 3000.0),
    ("user_003", "王五", 35, "科技发烧友，喜欢尝鲜数码产品", 15000.0),
    ("user_004", "赵六", 30, "健身爱好者，注重运动装备品质", 4000.0),
    ("user_005", "钱七", 22, "大学生，预算有限追求性价比", 1500.0),
    ("user_006", "孙八", 40, "家庭主妇，注重家庭出游和亲子活动", 8000.0),
    ("user_007", "周九", 27, "旅行博主，经常全国各地打卡", 10000.0),
    ("user_008", "吴十", 33, "程序员，偏好电子产品和极简生活", 6000.0),
    ("user_009", "郑十一", 29, "瑜伽教练，关注运动服饰和健康生活", 3000.0),
    ("user_010", "陈十二", 45, "企业高管，注重品质和效率", 20000.0),
]


def _pick_price(base: float, rng: random.Random) -> float:
    factor = rng.uniform(0.82, 1.32)
    raw = max(15.0, base * factor)
    # 归整到 x9 或 x0
    rounded = int(round(raw / 10.0) * 10)
    if rounded >= 30 and rng.random() < 0.7:
        rounded = max(19, rounded - 1)
    return float(rounded)


def _pick_stock(rng: random.Random) -> int:
    # 约 2% 缺货，用于验证 stock > 0 硬过滤
    if rng.random() < 0.02:
        return 0
    return rng.randint(15, 280)


def _pick_rating(rng: random.Random) -> float:
    return round(min(5.0, max(3.6, rng.gauss(4.6, 0.25))), 1)


def _make_record(
    *,
    name: str,
    category: str,
    subcategory: str,
    price: float,
    waterproof: int,
    brand: str,
    stock: int,
    description: str,
    rating: float,
    specs: Dict[str, Any],
    lead_time_days: int,
) -> Dict[str, Any]:
    return {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "price": price,
        "waterproof": waterproof,
        "brand": brand,
        "stock": stock,
        "description": description,
        "rating": rating,
        "specs": specs,
        "lead_time_days": lead_time_days,
    }


def _gen_womenswear(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    brands = [
        "ZARA", "UR", "COS", "Massimo Dutti", "优衣库", "鄂尔多斯",
        "Edition", "JNBY", "Mo&Co", "播broadcast", "朗姿", "伊芙丽",
    ]
    colors = ["黑色", "米白色", "象牙白", "卡其色", "藏青色", "燕麦色", "酒红色", "浅灰色", "焦糖色", "奶杏色"]
    seasons = ["春季", "秋季", "秋冬", "四季", "夏季"]

    # 7 类女装细分子类及客观物理特征矩阵
    templates = [
        {
            "item": "外套大衣",
            "names": ["粗花呢短外套", "编织毛呢短外套", "羊毛双面呢大衣", "双排扣呢子外套", "精纺毛呢短夹克"],
            "materials": ["粗花呢", "羊毛混纺", "100%绵羊毛", "编织斜纹呢", "羊绒混纺"],
            "collars": ["圆领", "无领", "翻领", "V领", "立领"],
            "fits": ["短款修身", "短款直筒", "中长宽松", "修身收腰"],
            "details": ["金属珍珠扣", "编织滚边", "双排扣", "明线贴袋", "暗扣简约"],
            "base_price": 460.0,
            "waterproof": 0,
        },
        {
            "item": "风衣",
            "names": ["立领防风长款风衣", "翻领双排扣风衣", "中长款防泼水风衣", "收腰系带长风衣", "立领中长风衣"],
            "materials": ["防风斜纹棉", "防泼水涤棉混纺", "高密府绸", "垂感精纺棉"],
            "collars": ["立领", "翻领", "枪驳领", "立翻两用领"],
            "fits": ["中长宽松", "长款直筒", "长款收腰", "中长A字"],
            "details": ["腰带收腰", "双排扣", "防风挡片", "插肩袖"],
            "base_price": 520.0,
            "waterproof": 1,
        },
        {
            "item": "针织毛衣",
            "names": ["纯羊毛套头毛衣", "高领羊绒打底毛衣", "V领针织开衫", "绞花圆领毛衣", "坑条修身针织衫"],
            "materials": ["美利奴羊毛", "山羊绒混纺", "精梳纯棉针织", "绵羊毛", "马海毛混纺"],
            "collars": ["圆领", "高领", "半高领", "V领", "翻领"],
            "fits": ["修身", "微宽松", "合身短款", "宽松落肩"],
            "details": ["罗纹收口", "金属纽扣", "细针平纹", "绞花织纹"],
            "base_price": 290.0,
            "waterproof": 0,
        },
        {
            "item": "连衣裙",
            "names": ["粗花呢收腰连衣裙", "碎花雪纺连衣裙", "缎面中长连衣裙", "亚麻衬衫连衣裙", "针织收腰连衣裙"],
            "materials": ["粗花呢", "雪纺", "三醋酸缎面", "亚麻棉混纺", "精纺羊毛针织"],
            "collars": ["圆领", "方领", "V领", "翻领", "无领"],
            "fits": ["A字收腰", "修身中长", "高腰伞裙", "直筒中长"],
            "details": ["珍珠纽扣", "编织滚边", "隐形拉链", "百褶裙摆"],
            "base_price": 360.0,
            "waterproof": 0,
        },
        {
            "item": "半身裙",
            "names": ["粗花呢高腰半身裙", "高腰A字半身裙", "百褶中长半身裙", "水洗牛仔半身裙", "毛呢直筒半裙"],
            "materials": ["粗花呢", "羊毛呢", "全棉牛仔", "抗皱西装面料", "雪纺压褶"],
            "collars": ["无"],
            "fits": ["高腰A字", "高腰直筒", "高腰包臀", "中长伞摆"],
            "details": ["金属扣装饰", "编织滚边", "后开衩", "斜插口袋"],
            "base_price": 240.0,
            "waterproof": 0,
        },
        {
            "item": "裤装",
            "names": ["垂感高腰阔腿长裤", "直筒水洗牛仔裤", "精纺羊毛西装裤", "微喇修身长裤", "亚麻休闲九分裤"],
            "materials": ["抗皱西装面料", "全棉牛仔", "羊毛混纺", "亚麻棉", "弹力斜纹棉"],
            "collars": ["无"],
            "fits": ["高腰阔腿", "高腰直筒", "修身九分", "宽松拖地"],
            "details": ["前片压褶", "松紧腰头", "金属拉链", "立体剪裁"],
            "base_price": 260.0,
            "waterproof": 0,
        },
        {
            "item": "衬衫上衣",
            "names": ["真丝垂感衬衫", "纯棉条纹长袖衬衫", "亚麻透气衬衣", "荷叶边雪纺上衣", "法式方领棉质上衣"],
            "materials": ["桑蚕丝", "长绒棉", "亚麻", "雪纺", "天丝莱赛尔"],
            "collars": ["翻领", "立领", "V领", "方领", "圆领"],
            "fits": ["宽松", "修身", "合身短款", "直筒"],
            "details": ["贝壳扣", "褶皱袖口", "飘带领结", "单排暗扣"],
            "base_price": 220.0,
            "waterproof": 0,
        },
    ]

    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        tpl = templates[idx % len(templates)]
        brand = brands[(idx // len(templates) + rng.randint(0, len(brands) - 1)) % len(brands)]
        color = colors[(idx * 3 + rng.randint(0, len(colors) - 1)) % len(colors)]
        base_name = tpl["names"][(idx // 3) % len(tpl["names"])]
        material = tpl["materials"][(idx // 2) % len(tpl["materials"])]
        collar = tpl["collars"][idx % len(tpl["collars"])]
        fit = tpl["fits"][(idx // 5) % len(tpl["fits"])]
        detail = tpl["details"][(idx // 7) % len(tpl["details"])]
        season = seasons[idx % len(seasons)]

        # 保证名称自然且唯一：商品名已含领型词时不再叠加第二个领型
        collar_prefix = f"{collar}" if collar != "无" and "领" not in base_name else ""
        candidate = f"{brand} {color}{collar_prefix}{base_name}"
        if candidate in used_names:
            candidate = f"{brand} {color}{fit}{collar_prefix}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{fit}{base_name}·{season}{suffix}款"
            suffix += 1
        used_names.add(candidate)

        specs: Dict[str, Any] = {
            "color": color,
            "material": material,
            "fit": fit,
            "detail": detail,
            "season": season,
            "audience": "adult_female",
            "is_kids": False,
            "item_type": tpl["item"],
        }
        if collar != "无":
            specs["collar"] = collar
        desc = (
            f"女装{tpl['item']}，{color}{material}面料，{fit}版型，"
            f"{(collar + '设计，') if collar != '无' else ''}{detail}细节，适合{season}日常与出行穿着。"
        )
        items.append(
            _make_record(
                name=candidate,
                category="服装",
                subcategory="女装",
                price=_pick_price(tpl["base_price"], rng),
                waterproof=tpl["waterproof"],
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([2, 3, 3, 4]),
            )
        )
    return items


def _gen_menswear(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    brands = [
        "优衣库", "海澜之家", "ZARA", "COS", "Massimo Dutti",
        "Levi's", "GAP", "波司登", "太平鸟", "鄂尔多斯", "九牧王", "Dickies",
    ]
    colors = ["黑色", "深灰", "藏青色", "卡其色", "军绿色", "白色", "燕麦色", "棕色", "浅蓝"]
    seasons = ["春季", "秋季", "秋冬", "四季", "夏季"]

    templates = [
        {
            "item": "外套夹克",
            "names": ["立领防风夹克", "翻领工装夹克", "轻薄羽绒外套", "棒球领休闲外套", "羊毛混纺短夹克"],
            "materials": ["防风锦纶", "重磅斜纹棉", "90%白鹅绒", "羊毛混纺", "麂皮绒面料"],
            "collars": ["立领", "翻领", "棒球领", "连帽"],
            "fits": ["合身直筒", "宽松落肩", "修身短款", "标准版型"],
            "base_price": 450.0,
            "waterproof": 1,
        },
        {
            "item": "风衣大衣",
            "names": ["立领防风长款风衣", "翻领中长款风衣", "羊毛双排扣大衣", "商务单排扣风衣", "防泼水立领大衣"],
            "materials": ["防风斜纹棉", "防泼水涤棉", "羊毛呢料", "精纺斜纹呢"],
            "collars": ["立领", "翻领", "枪驳领", "立翻两用领"],
            "fits": ["中长直筒", "长款宽松", "合身修身"],
            "base_price": 620.0,
            "waterproof": 1,
        },
        {
            "item": "毛衣针织",
            "names": ["纯羊毛套头毛衣", "高领羊绒毛衣", "半拉链针织衫", "圆领绞花毛衣", "V领羊毛开衫"],
            "materials": ["美利奴羊毛", "山羊绒混纺", "精梳纯棉", "绵羊毛"],
            "collars": ["圆领", "高领", "半高领", "V领", "立领"],
            "fits": ["标准合身", "微宽松", "修身打底"],
            "base_price": 320.0,
            "waterproof": 0,
        },
        {
            "item": "衬衫",
            "names": ["免烫商务长袖衬衫", "牛津纺纯棉衬衫", "立领亚麻休闲衬衫", "格子法兰绒衬衫"],
            "materials": ["长绒棉免烫", "牛津纺纯棉", "亚麻棉混纺", "纯棉法兰绒"],
            "collars": ["尖领", "扣领", "立领", "翻领"],
            "fits": ["修身", "标准合身", "宽松休闲"],
            "base_price": 210.0,
            "waterproof": 0,
        },
        {
            "item": "T恤卫衣",
            "names": ["重磅纯棉圆领T恤", "加绒连帽卫衣", "纯棉圆领套头卫衣", "透气Polo衫"],
            "materials": ["260g重磅纯棉", "纯棉毛圈", "珠地棉", "新疆长绒棉"],
            "collars": ["圆领", "连帽", "翻领"],
            "fits": ["宽松落肩", "标准合身", "修身"],
            "base_price": 160.0,
            "waterproof": 0,
        },
        {
            "item": "裤装",
            "names": ["弹力修身牛仔裤", "直筒卡其休闲裤", "抗皱商务西装裤", "多袋工装长裤", "束脚运动长裤"],
            "materials": ["弹力牛仔", "斜纹纯棉", "羊毛混纺", "耐磨帆布", "速干弹力面料"],
            "collars": ["无"],
            "fits": ["直筒", "修身", "宽松阔腿", "束脚"],
            "base_price": 260.0,
            "waterproof": 0,
        },
    ]

    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        tpl = templates[idx % len(templates)]
        brand = brands[(idx // len(templates) + rng.randint(0, len(brands) - 1)) % len(brands)]
        color = colors[(idx * 2 + rng.randint(0, len(colors) - 1)) % len(colors)]
        base_name = tpl["names"][(idx // 3) % len(tpl["names"])]
        material = tpl["materials"][(idx // 2) % len(tpl["materials"])]
        collar = tpl["collars"][idx % len(tpl["collars"])]
        fit = tpl["fits"][(idx // 4) % len(tpl["fits"])]
        season = seasons[idx % len(seasons)]

        collar_prefix = f"{collar}" if collar != "无" and "领" not in base_name else ""
        candidate = f"{brand} 男士{color}{collar_prefix}{base_name}"
        if candidate in used_names:
            candidate = f"{brand} 男士{color}{fit}{collar_prefix}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} 男士{color}{fit}{base_name}·{season}{suffix}款"
            suffix += 1
        used_names.add(candidate)

        specs: Dict[str, Any] = {
            "color": color,
            "material": material,
            "fit": fit,
            "season": season,
            "audience": "adult_male",
            "is_kids": False,
            "item_type": tpl["item"],
        }
        if collar != "无":
            specs["collar"] = collar
        desc = (
            f"男装{tpl['item']}，{color}{material}面料，{fit}版型，"
            f"{(collar + '设计，') if collar != '无' else ''}适合{season}通勤、休闲与出行。"
        )
        items.append(
            _make_record(
                name=candidate,
                category="服装",
                subcategory="男装",
                price=_pick_price(tpl["base_price"], rng),
                waterproof=tpl["waterproof"],
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([2, 3, 3, 4]),
            )
        )
    return items


def _gen_formal(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    brands = ["雅戈尔", "报喜鸟", "海澜之家", "G2000", "红都", "Massimo Dutti", "朗姿", "UR"]
    colors = ["黑色", "藏青色", "炭灰色", "酒红色", "香槟色", "米白色", "墨绿色"]
    templates = [
        ("西装套装", "商务修身两件套西装", "羊毛混纺挺括抗皱", "平驳领", "adult_male", 1180.0),
        ("西装套装", "防泼水羊毛西装套装", "防泼水精纺羊毛", "枪驳领", "adult_male", 1380.0),
        ("西装套装", "女士修身西装两件套", "精纺羊毛抗皱面料", "平驳领", "adult_female", 980.0),
        ("礼服裙", "丝绒收腰长款晚礼服", "丝绒垂坠面料", "V领", "adult_female", 890.0),
        ("礼服裙", "缎面简约轻礼服裙", "重磅真丝缎面", "方领", "adult_female", 690.0),
        ("中山装", "经典立领中山装套装", "精纺毛呢盘扣", "立领", "adult_male", 1080.0),
        ("衬衫领带", "商务免烫正装白衬衫", "高支长绒棉", "标准领", "adult_unisex", 260.0),
        ("衬衫领带", "桑蚕丝提花正装领带", "100%桑蚕丝", "无", "adult_male", 160.0),
    ]
    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        item_type, base_name, material, collar, audience, base_price = templates[idx % len(templates)]
        brand = brands[(idx // len(templates) + rng.randint(0, len(brands) - 1)) % len(brands)]
        color = colors[(idx * 3 + rng.randint(0, len(colors) - 1)) % len(colors)]
        fit = rng.choice(["修身", "标准合身", "立体剪裁"])
        candidate = f"{brand} {color}{base_name}"
        if candidate in used_names:
            candidate = f"{brand} {color}{fit}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{fit}{base_name}·S{suffix}"
            suffix += 1
        used_names.add(candidate)

        specs: Dict[str, Any] = {
            "color": color,
            "material": material,
            "fit": fit,
            "audience": audience,
            "is_kids": False,
            "item_type": item_type,
        }
        if collar != "无":
            specs["collar"] = collar
        desc = f"正装礼服{item_type}，{color}{material}，{fit}剪裁，适合商务汇报、婚礼与晚宴等正式场合。"
        items.append(
            _make_record(
                name=candidate,
                category="服装",
                subcategory="正装礼服",
                price=_pick_price(base_price, rng),
                waterproof=1 if "防泼水" in base_name else 0,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([2, 3, 4]),
            )
        )
    return items


def _gen_kids(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    brands = ["巴拉巴拉", "优衣库童装", "安踏儿童", "迷你巴拉", "Nike Kids", "Adidas Kids"]
    colors = ["藏青色", "米白色", "浅蓝色", "粉色", "黄色", "黑色", "浅灰色"]
    templates = [
        ("儿童外套", "儿童防风连帽外套", "纯棉防风混纺", 169.0, 1),
        ("儿童外套", "儿童轻薄羽绒服", "90%白鸭绒", 259.0, 0),
        ("儿童毛衣", "儿童纯棉针织毛衣", "100%精梳纯棉", 129.0, 0),
        ("儿童T恤", "儿童纯棉短袖T恤", "A类纯棉针织", 59.0, 0),
        ("儿童长裤", "儿童弹力防蚊长裤", "透气棉麻混纺", 99.0, 0),
        ("儿童鞋", "儿童防滑网面运动鞋", "透气网布+防滑橡胶底", 159.0, 0),
        ("亲子装", "亲子纯棉圆领卫衣套装", "重磅纯棉毛圈", 199.0, 0),
    ]
    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        item_type, base_name, material, base_price, wp = templates[idx % len(templates)]
        brand = brands[(idx // len(templates) + rng.randint(0, len(brands) - 1)) % len(brands)]
        color = colors[(idx * 2 + rng.randint(0, len(colors) - 1)) % len(colors)]
        size_range = rng.choice(["90-120cm", "110-140cm", "120-160cm"])
        candidate = f"{brand} {color}{base_name}({size_range})"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{base_name}({size_range})·{suffix}款"
            suffix += 1
        used_names.add(candidate)

        specs = {
            "color": color,
            "material": material,
            "size_range": size_range,
            "audience": "kids",
            "is_kids": True,
            "item_type": item_type,
        }
        desc = f"童装亲子{item_type}，{color}{material}，尺码{size_range}，A类亲肤安全标准，适合儿童日常与亲子出行。"
        items.append(
            _make_record(
                name=candidate,
                category="服装",
                subcategory="童装",
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([2, 3]),
            )
        )
    return items


def _gen_shoes_accessories(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    sub_specs = [
        ("运动鞋", ["Nike", "Adidas", "Asics", "New Balance", "李宁", "安踏"],
         ["缓震透气跑步鞋", "防水透气跑步鞋", "复古厚底休闲鞋", "轻量化健步鞋"],
         ["透气网面+缓震中底", "GORE-TEX防水网面", "翻毛皮+耐磨橡胶底"], 460.0, "adult_unisex"),
        ("登山鞋", ["Salomon", "凯乐石", "探路者", "Merrell", "迪卡侬"],
         ["中帮防水登山鞋", "高帮防滑徒步鞋", "轻量低帮越野鞋"],
         ["防水膜+防滑橡胶大底", "头层磨砂皮+Vibram大底"], 560.0, "adult_unisex"),
        ("皮鞋靴子", ["Clarks", "ECCO", "Dr.Martens", "百丽", "思加图"],
         ["头层牛皮商务皮鞋", "复古真皮乐福鞋", "八孔防水马丁靴", "粗跟切尔西短靴", "法式方头玛丽珍鞋"],
         ["头层牛皮", "漆皮牛皮", "磨砂绒面皮"], 480.0, "adult_unisex"),
        ("包袋", ["Coach", "Charles&Keith", "Fossil", "Herschel", "迪卡侬", "北面"],
         ["菱格链条斜挎包", "头层牛皮托特包", "轻量化通勤双肩包", "防泼水斜挎胸包", "帆布手提单肩包"],
         ["头层牛皮", "菱格羊皮纹理", "防泼水尼龙", "重磅帆布"], 360.0, "adult_unisex"),
        ("帽子", ["MLB", "New Era", "蕉下", "优衣库", "北面"],
         ["纯棉棒球鸭舌帽", "UPF50+空顶防晒帽", "羊毛贝雷帽", "宽檐渔夫遮阳帽"],
         ["纯棉斜纹", "防晒锦纶", "100%绵羊毛", "棉麻混纺"], 120.0, "adult_unisex"),
        ("墨镜", ["暴龙", "雷朋", "蕉下", "陌森", "帕森"],
         ["偏光防紫外线太阳镜", "折叠便携墨镜", "金属细框墨镜", "大框显瘦太阳镜"],
         ["UV400偏光镜片+钛合金框", "尼龙高清镜片+板材框"], 260.0, "adult_unisex"),
        ("围巾首饰", ["鄂尔多斯", "周大福", "APM", "施华洛世奇", "优衣库"],
         ["纯羊毛格子保暖围巾", "珍珠吊坠锁骨链", "金属链条耳钉套装", "桑蚕丝印花方巾", "头层牛皮自动扣皮带"],
         ["100%绵羊毛", "淡水珍珠+S925银", "100%桑蚕丝", "头层牛皮"], 220.0, "adult_unisex"),
    ]
    colors = ["黑色", "米白色", "棕色", "卡其色", "藏青色", "银色", "酒红色", "浅灰色"]
    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        subcat, brands, names, materials, base_price, audience = sub_specs[idx % len(sub_specs)]
        brand = brands[(idx // len(sub_specs) + rng.randint(0, len(brands) - 1)) % len(brands)]
        base_name = names[(idx // 2) % len(names)]
        material = materials[idx % len(materials)]
        color = colors[(idx * 3 + rng.randint(0, len(colors) - 1)) % len(colors)]

        if "玛丽珍" in base_name or "链条斜挎包" in base_name or "贝雷帽" in base_name or "锁骨链" in base_name:
            audience = "adult_female"
        elif "商务皮鞋" in base_name or "自动扣皮带" in base_name:
            audience = "adult_male"

        candidate = f"{brand} {color}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{base_name}·V{suffix}"
            suffix += 1
        used_names.add(candidate)

        wp = 1 if ("防水" in base_name or "防泼水" in base_name or "登山" in subcat) else 0
        specs: Dict[str, Any] = {
            "color": color,
            "material": material,
            "audience": audience,
            "is_kids": False,
            "item_type": subcat,
        }
        if subcat == "登山鞋":
            specs["waterproof_mm"] = rng.choice([10000, 15000, 20000])
        elif subcat == "运动鞋" and wp:
            specs["waterproof_mm"] = 10000
        elif subcat == "帽子" and "防晒" in base_name:
            specs["upf"] = 50
        desc = f"鞋靴配饰{subcat}，{color}{material}，兼顾日常穿搭与出行实用性。"
        items.append(
            _make_record(
                name=candidate,
                category="鞋靴配饰",
                subcategory=subcat,
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([2, 3, 3]),
            )
        )
    return items


def _gen_outdoor_camping(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    brands = ["牧高笛", "挪客", "黑冰", "黑鹿", "探路者", "火枫", "迪卡侬", "原始人", "凯乐石"]
    colors = ["军绿色", "沙色", "深灰", "黑色", "藏青色", "橙色", "米白色"]

    # 严格保留核心户外硬规格字段
    camping_specs = [
        ("帐篷", [
            ("单人轻量帐篷", 249.0, {"capacity_persons": 1, "waterproof_mm": 3000, "weight_g": 1450}),
            ("双人防水帐篷", 599.0, {"capacity_persons": 2, "waterproof_mm": 5000, "weight_g": 2100}),
            ("双人四季抗风帐篷", 1299.0, {"capacity_persons": 2, "waterproof_mm": 10000, "weight_g": 2400}),
            ("三人自动速开帐篷", 899.0, {"capacity_persons": 3, "waterproof_mm": 4000, "weight_g": 3200}),
            ("四人家庭大空间帐篷", 1699.0, {"capacity_persons": 4, "waterproof_mm": 5000, "weight_g": 4800}),
        ], 1),
        ("睡袋", [
            ("夏季15℃信封睡袋", 139.0, {"comfort_temp_c": 15, "weight_g": 750}),
            ("春秋5℃保暖睡袋", 219.0, {"comfort_temp_c": 5, "weight_g": 980}),
            ("四季-5℃鸭绒睡袋", 399.0, {"comfort_temp_c": -5, "weight_g": 1150}),
            ("高寒-10℃鹅绒睡袋", 899.0, {"comfort_temp_c": -10, "weight_g": 1250}),
            ("严冬-15℃羽绒睡袋", 1299.0, {"comfort_temp_c": -15, "weight_g": 1450}),
            ("极寒-25℃高山羽绒睡袋", 1899.0, {"comfort_temp_c": -25, "weight_g": 1700}),
        ], 1),
        ("防潮垫", [
            ("铝膜轻量防潮垫", 49.0, {"r_value": 1.2, "weight_g": 260}),
            ("折叠蛋巢防潮垫", 99.0, {"r_value": 2.2, "weight_g": 420}),
            ("加厚自动充气防潮垫", 189.0, {"r_value": 3.2, "weight_g": 780}),
            ("高R值冬季充气防潮垫", 369.0, {"r_value": 5.2, "weight_g": 650}),
        ], 1),
        ("炉具灯具", [
            ("防风便携卡式炉", 139.0, {"power_w": 3500, "weight_g": 1100}),
            ("轻量分体式户外气炉", 169.0, {"power_w": 3200, "weight_g": 240}),
            ("防水高亮户外头灯", 119.0, {"lumen": 450, "waterproof_mm": 3000}),
            ("专业长续航户外头灯", 269.0, {"lumen": 900, "waterproof_mm": 5000}),
            ("复古充电营地氛围灯", 159.0, {"lumen": 600}),
            ("大功率强光营地灯", 299.0, {"lumen": 1500}),
        ], 0),
        ("折叠桌椅", [
            ("铝合金折叠露营椅", 149.0, {"load_kg": 120, "weight_g": 1250}),
            ("轻量化月亮折叠椅", 189.0, {"load_kg": 130, "weight_g": 980}),
            ("蛋卷铝合金折叠桌", 259.0, {"load_kg": 50, "weight_g": 3400}),
            ("户外折叠桌椅套装", 399.0, {"load_kg": 120, "weight_g": 5200}),
        ], 0),
        ("天幕", [
            ("黑胶涂银防晒天幕", 299.0, {"waterproof_mm": 3000, "upf": 50}),
            ("大面积六角抗风天幕", 499.0, {"waterproof_mm": 5000, "upf": 50}),
            ("超轻涂硅防水天幕", 699.0, {"waterproof_mm": 8000, "upf": 50}),
        ], 1),
    ]

    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        item_type, tiers, wp = camping_specs[idx % len(camping_specs)]
        tier_name, base_price, base_specs = tiers[(idx // len(camping_specs)) % len(tiers)]
        brand = brands[(idx * 3 + rng.randint(0, len(brands) - 1)) % len(brands)]
        color = colors[(idx + rng.randint(0, len(colors) - 1)) % len(colors)]

        candidate = f"{brand} {color}{tier_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{tier_name}·Pro{suffix}"
            suffix += 1
        used_names.add(candidate)

        specs = dict(base_specs)
        specs.update({
            "color": color,
            "audience": "adult_unisex",
            "is_kids": False,
            "item_type": item_type,
        })
        spec_desc = "、".join(f"{k}:{v}" for k, v in base_specs.items())
        desc = f"户外露营{item_type}，{color}配色，关键参数（{spec_desc}），适合露营与野外过夜场景。"
        items.append(
            _make_record(
                name=candidate,
                category="户外",
                subcategory="露营",
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([3, 4, 5]),
            )
        )
    return items


def _gen_outdoor_hike_water(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    hike_count = int(count * 0.65)  # 390
    water_count = count - hike_count  # 210
    colors = ["黑色", "藏青色", "军绿色", "灰蓝色", "橙色", "卡其色", "白色"]

    hike_brands = ["始祖鸟", "凯乐石", "北面", "哥伦比亚", "探路者", "迪卡侬", "Osprey", "BlackDiamond"]
    hike_templates = [
        ("冲锋衣", "三合一防风冲锋衣", 599.0, 1, {"waterproof_mm": 12000}),
        ("冲锋衣", "硬壳全压胶冲锋衣", 1299.0, 1, {"waterproof_mm": 20000}),
        ("冲锋衣", "轻量单层防暴雨冲锋衣", 899.0, 1, {"waterproof_mm": 18000}),
        ("速干衣", "透气排汗速干短袖", 109.0, 0, {"upf": 40}),
        ("速干衣", "防晒长袖速干徒步衬衫", 189.0, 0, {"upf": 50}),
        ("速干裤", "弹力防泼水速干长裤", 229.0, 1, {"upf": 50}),
        ("登山杖", "碳纤维三节折叠登山杖", 219.0, 0, {"weight_g": 185}),
        ("登山杖", "铝合金外锁减震登山杖", 129.0, 0, {"weight_g": 245}),
        ("登山背包", "轻量徒步背包25L", 269.0, 1, {"volume_l": 25}),
        ("登山背包", "重装背负登山包40L", 459.0, 1, {"volume_l": 40}),
        ("登山背包", "长线穿越登山包60L", 799.0, 1, {"volume_l": 60}),
    ]

    water_brands = ["Speedo", "迪卡侬", "Arena", "范德安", "蕉下", "挪客"]
    water_templates = [
        ("泳衣", "女士防晒连体泳衣", 199.0, 1, {"upf": 50, "audience": "adult_female"}),
        ("泳衣", "女士分体显瘦长袖防晒泳衣", 249.0, 1, {"upf": 50, "audience": "adult_female"}),
        ("泳裤", "男士抗氯速干平角泳裤", 129.0, 1, {"upf": 50, "audience": "adult_male"}),
        ("防水袋", "高密封手机防水袋", 39.0, 1, {"waterproof_mm": 20000, "audience": "adult_unisex"}),
        ("防水袋", "漂流溯溪20L防水干包", 89.0, 1, {"volume_l": 20, "waterproof_mm": 20000, "audience": "adult_unisex"}),
        ("浮潜装备", "防雾全景浮潜三件套", 269.0, 1, {"audience": "adult_unisex"}),
        ("溯溪鞋", "涉水透气防滑溯溪鞋", 189.0, 1, {"audience": "adult_unisex"}),
    ]

    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(hike_count):
        item_type, base_name, base_price, wp, base_specs = hike_templates[idx % len(hike_templates)]
        brand = hike_brands[(idx * 3 + rng.randint(0, len(hike_brands) - 1)) % len(hike_brands)]
        color = colors[(idx + rng.randint(0, len(colors) - 1)) % len(colors)]
        candidate = f"{brand} {color}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{base_name}·S{suffix}"
            suffix += 1
        used_names.add(candidate)

        specs = dict(base_specs)
        specs.update({"color": color, "audience": "adult_unisex", "is_kids": False, "item_type": item_type})
        desc = f"户外登山{item_type}，{color}外观，适配徒步、登山与多变山地天气。"
        items.append(
            _make_record(
                name=candidate,
                category="户外",
                subcategory="登山",
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([3, 4, 5]),
            )
        )

    for idx in range(water_count):
        item_type, base_name, base_price, wp, base_specs = water_templates[idx % len(water_templates)]
        brand = water_brands[(idx * 2 + rng.randint(0, len(water_brands) - 1)) % len(water_brands)]
        color = colors[(idx + rng.randint(0, len(colors) - 1)) % len(colors)]
        candidate = f"{brand} {color}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{base_name}·W{suffix}"
            suffix += 1
        used_names.add(candidate)

        specs = dict(base_specs)
        specs.update({"color": color, "is_kids": False, "item_type": item_type})
        desc = f"水上运动{item_type}，{color}配色，适合海边度假、游泳、浮潜与溯溪活动。"
        items.append(
            _make_record(
                name=candidate,
                category="户外",
                subcategory="水上",
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([2, 3, 4]),
            )
        )
    return items


def _gen_event_gear(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    colors = ["黑色", "军绿色", "米白色", "浅蓝色", "深灰", "卡其色", "透明"]
    templates = [
        ("便携折叠凳", ["挪客", "原始人", "迪卡侬", "牧高笛"],
         ["迷你伸缩便携折叠凳", "口袋铝合金折叠马扎", "轻量帆布折叠小凳"],
         "铝合金支架+耐磨牛津布", 69.0, 0, {"weight_g": 420, "load_kg": 100}),
        ("野餐垫", ["牧高笛", "挪客", "迪卡侬", "蕉下"],
         ["加厚防潮便携野餐垫", "超声波防水草坪垫", "可机洗牛津布野餐垫"],
         "防水铝膜底+亲肤涤纶", 79.0, 1, {"waterproof_mm": 3000}),
        ("望远镜", ["博冠", "星特朗", "尼康", "熊猫光学"],
         ["高清双筒演出望远镜8x25", "便携折叠高清望远镜10x25", "低光防抖场馆望远镜"],
         "BAK4棱镜+多层镀膜", 239.0, 0, {"magnification": "10x"}),
        ("降噪耳塞", ["3M", "Loop", "安耳悠", "霍尼韦尔"],
         ["高保真现场降噪耳塞", "硅胶可水洗隔音耳塞", "慢回弹隔音防噪耳塞"],
         "医用级硅胶/慢回弹海绵", 59.0, 0, {"snr_db": 27}),
        ("应援照明", ["得力", "飞利浦", "品胜", "米家"],
         ["多色可调LED手灯", "便携USB充电氛围荧光棒", "轻量化迷你手电照明灯"],
         "ABS轻质外壳+LED灯珠", 49.0, 0, {"battery_hours": 12}),
        ("一次性雨衣", ["天堂", "迪卡侬", "骆驼", "蕉下"],
         ["加厚便携长款雨衣", "EVA透明防风连帽雨衣", "口袋压缩应急雨披"],
         "加厚EVA环保防水膜", 29.0, 1, {"waterproof_mm": 8000}),
        ("防晒冰袖", ["蕉下", "OHSUNNY", "迪卡侬", "优衣库"],
         ["UPF50+冰丝防晒袖套", "凉感透气露指防晒冰袖", "全包裹防紫外线防晒面罩"],
         "锦纶凉感防晒冰丝", 45.0, 0, {"upf": 50}),
    ]
    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        subcat, brands, names, material, base_price, wp, base_specs = templates[idx % len(templates)]
        brand = brands[(idx // len(templates) + rng.randint(0, len(brands) - 1)) % len(brands)]
        base_name = names[(idx // 2) % len(names)]
        color = colors[(idx + rng.randint(0, len(colors) - 1)) % len(colors)]
        candidate = f"{brand} {color}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{base_name}·E{suffix}"
            suffix += 1
        used_names.add(candidate)

        specs = dict(base_specs)
        specs.update({"color": color, "material": material, "audience": "adult_unisex", "is_kids": False, "item_type": subcat})
        desc = f"活动与演出周边{subcat}，{color}{material}，轻量便携，适合户外演出、场馆观演与日归活动。"
        items.append(
            _make_record(
                name=candidate,
                category="活动周边",
                subcategory=subcat,
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([1, 2, 2, 3]),
            )
        )
    return items


def _gen_travel_daily_digital(count: int, rng: random.Random) -> List[Dict[str, Any]]:
    colors = ["黑色", "银色", "深灰", "米白色", "藏青色", "浅蓝色", "抹茶绿"]
    templates = [
        ("行李箱", ["地平线8号", "新秀丽", "外交官", "小米", "90分"],
         ["20寸可登机PC万向轮行李箱", "24寸扩容托运拉杆箱", "28寸铝框静音旅行箱"],
         "德国拜耳PC材质+静音万向轮", 499.0, 1, {"cabin_size_inch": 20}),
        ("充电宝", ["Anker", "小米", "绿联", "罗马仕", "酷态科"],
         ["10000mAh磁吸快充充电宝", "20000mAh 65W双向快充移动电源", "自带线轻薄登机充电宝"],
         "高密度锂聚合物电芯", 139.0, 0, {"mah": 20000, "wh": 74}),
        ("转换插头", ["公牛", "绿联", "Anker", "摩米士"],
         ["全球通用多功能转换插头", "美标欧标英标快充转换器", "带双Type-C旅行转换插座"],
         "阻燃PC外壳+氮化镓快充", 89.0, 0, {"power_w": 35}),
        ("洗漱分装", ["无印良品", "名创优品", "网易严选", "小米"],
         ["硅胶防漏旅行分装瓶套装", "干湿分离挂式洗漱包", "压缩便携洗脸巾旅行装"],
         "食品级硅胶/防泼水牛津布", 49.0, 1, {}),
        ("颈枕眼罩", ["3M", "网易严选", "无印良品", "倍轻松"],
         ["记忆棉U型护颈枕", "慢回弹遮光眼罩耳塞套装", "充气便携长途飞行颈枕"],
         "慢回弹记忆棉+透气莫代尔", 69.0, 0, {}),
        ("相机配件", ["大疆", "斯莫格", "富图宝", "闪迪", "Insta360"],
         ["便携伸缩蓝牙自拍三脚架", "高速V30 256GB存储卡", "防震防泼水相机内胆包"],
         "铝合金/防水尼龙", 179.0, 0, {}),
        ("常备药品", ["999", "云南白药", "整肠生", "邦迪"],
         ["出行常备感冒退热药盒", "肠胃调理止泻常备药", "防水透气创可贴礼盒", "长途乘车晕车贴套装"],
         "独立密封便携装", 35.0, 0, {}),
        ("防晒护肤", ["安耐晒", "薇诺娜", "Mistine", "理肤泉"],
         ["高倍防水防晒霜SPF50+", "清爽便携防晒喷雾SPF50+", "晒后舒缓补水芦荟凝胶"],
         "高倍广谱防晒配方", 99.0, 1, {"spf": 50, "pa": "++++"}),
        ("晴雨伞", ["天堂", "蕉下", "左都", "网易严选"],
         ["黑胶防晒超轻折叠晴雨伞", "十骨抗风全自动折叠雨伞", "迷你口袋五折防晒伞"],
         "黑胶防晒布+玻纤抗风伞骨", 79.0, 1, {"upf": 50, "weight_g": 230}),
    ]
    items: List[Dict[str, Any]] = []
    used_names: set[str] = set()
    for idx in range(count):
        subcat, brands, names, material, base_price, wp, base_specs = templates[idx % len(templates)]
        brand = brands[(idx // len(templates) + rng.randint(0, len(brands) - 1)) % len(brands)]
        base_name = names[(idx // 2) % len(names)]
        color = colors[(idx + rng.randint(0, len(colors) - 1)) % len(colors)]
        candidate = f"{brand} {color}{base_name}"
        suffix = 2
        while candidate in used_names:
            candidate = f"{brand} {color}{base_name}·T{suffix}"
            suffix += 1
        used_names.add(candidate)

        specs = dict(base_specs)
        if subcat == "行李箱":
            if "24寸" in base_name:
                specs["cabin_size_inch"] = 24
            elif "28寸" in base_name:
                specs["cabin_size_inch"] = 28
            else:
                specs["cabin_size_inch"] = 20
        elif subcat == "充电宝" and "10000mAh" in base_name:
            specs["mah"] = 10000
            specs["wh"] = 37
        specs.update({"color": color, "material": material, "audience": "adult_unisex", "is_kids": False, "item_type": subcat})
        desc = f"旅行日用与数码{subcat}，{color}{material}，方便差旅、长途飞行与日常出行。"
        items.append(
            _make_record(
                name=candidate,
                category="旅行日用与数码",
                subcategory=subcat,
                price=_pick_price(base_price, rng),
                waterproof=wp,
                brand=brand,
                stock=_pick_stock(rng),
                description=desc,
                rating=_pick_rating(rng),
                specs=specs,
                lead_time_days=rng.choice([1, 2, 2, 3]),
            )
        )
    return items


def generate_all_products(seed: int = 20261202) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    products: List[Dict[str, Any]] = []
    products.extend(_gen_womenswear(1200, rng))
    products.extend(_gen_menswear(900, rng))
    products.extend(_gen_formal(300, rng))
    products.extend(_gen_kids(300, rng))
    products.extend(_gen_shoes_accessories(700, rng))
    products.extend(_gen_outdoor_camping(1000, rng))
    products.extend(_gen_outdoor_hike_water(600, rng))
    products.extend(_gen_event_gear(400, rng))
    products.extend(_gen_travel_daily_digital(600, rng))

    # 校验：绝不混入禁止作弊标签或故意留白品类
    for item in products:
        blob = f"{item['name']} {item['description']} {json.dumps(item['specs'], ensure_ascii=False)}"
        for bad in FORBIDDEN_BUZZWORDS:
            if bad in blob:
                raise AssertionError(f"发现禁止词 {bad!r} 出现在商品中: {item['name']}")
    assert len(products) == 6000, f"商品总数应为 6000，实际 {len(products)}"
    return products


def _build_reviews(
    product_rows: List[Tuple[int, Dict[str, Any]]],
    reviews_per_product: int,
    rng: random.Random,
) -> List[Tuple[int, str, str, int]]:
    user_ids = [u[0] for u in SEED_USERS]
    pos_templates = [
        "{brand}的做工很扎实，{color}实物无色差，{item_type}穿用体验超出预期。",
        "收到立刻试了一下，尺寸和描述一致，{material}手感不错，性价比很高。",
        "物流很快，包装完好，这次出行用起来很顺手，推荐给有同类需求的朋友。",
        "细节处理到位，整体质感在线，已经准备回购同品牌其他款。",
    ]
    mid_templates = [
        "整体还可以，{item_type}基本符合预期，就是细节上还有提升空间。",
        "价格适中，日常用没问题，{color}比较百搭。",
    ]
    reviews: List[Tuple[int, str, str, int]] = []
    for pid, item in product_rows:
        specs = item["specs"]
        ctx = {
            "brand": item["brand"],
            "color": specs.get("color", "经典"),
            "item_type": specs.get("item_type", item["subcategory"]),
            "material": specs.get("material", "面料"),
        }
        for r_idx in range(reviews_per_product):
            uid = user_ids[(pid + r_idx) % len(user_ids)]
            if item["rating"] >= 4.4 and rng.random() < 0.8:
                score = 5 if rng.random() < 0.7 else 4
                text = pos_templates[(pid + r_idx) % len(pos_templates)].format(**ctx)
            else:
                score = rng.choice([3, 4, 4])
                text = mid_templates[(pid + r_idx) % len(mid_templates)].format(**ctx)
            reviews.append((pid, uid, text, score))
    return reviews


def _build_seed_orders(
    product_rows: List[Tuple[int, Dict[str, Any]]],
    rng: random.Random,
) -> List[Tuple[str, int, int, str, float]]:
    statuses = ["completed", "delivered", "shipped", "paid"]
    orders: List[Tuple[str, int, int, str, float]] = []
    # 给每个种子用户建 2-4 条历史订单，便于订单查询和历史已有装备测试
    for u_idx, user in enumerate(SEED_USERS):
        uid = user[0]
        picks = rng.sample(product_rows, k=3)
        for p_idx, (pid, item) in enumerate(picks):
            qty = 1 if p_idx < 2 else 2
            status = statuses[(u_idx + p_idx) % len(statuses)]
            orders.append((uid, pid, qty, status, round(item["price"] * qty, 2)))
    return orders


def write_database(db_path: Path, products: List[Dict[str, Any]], reviews_per_product: int, seed: int) -> Path | None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if db_path.exists():
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = db_path.with_name(f"{db_path.name}.backup-v2-{ts}")
        shutil.copy2(db_path, backup_path)

    tmp_path = db_path.with_name(f"{db_path.name}.tmp-{os.getpid()}")
    if tmp_path.exists():
        tmp_path.unlink()

    rng = random.Random(seed + 1)
    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(
            """
            CREATE TABLE products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                subcategory TEXT,
                price REAL NOT NULL,
                waterproof BOOLEAN DEFAULT 0,
                brand TEXT,
                stock INTEGER DEFAULT 100,
                description TEXT,
                rating REAL DEFAULT 0,
                specs TEXT,
                lead_time_days INTEGER DEFAULT 3,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                content TEXT NOT NULL,
                rating INTEGER CHECK(rating >= 1 AND rating <= 5),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id) REFERENCES products(id)
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                product_id INTEGER NOT NULL,
                quantity INTEGER DEFAULT 1,
                status TEXT DEFAULT 'pending',
                total_price REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id) REFERENCES products(id)
            );
            CREATE TABLE users (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                age INTEGER,
                preferences TEXT,
                budget REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX idx_products_cat_sub ON products(category, subcategory);
            CREATE INDEX idx_products_stock ON products(stock);
            CREATE INDEX idx_orders_user ON orders(user_id);
            CREATE INDEX idx_reviews_product ON reviews(product_id);
            """
        )

        conn.executemany(
            "INSERT INTO users (id, name, age, preferences, budget) VALUES (?,?,?,?,?)",
            SEED_USERS,
        )

        conn.executemany(
            """
            INSERT INTO products (
                name, category, subcategory, price, waterproof, brand,
                stock, description, rating, specs, lead_time_days
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    p["name"],
                    p["category"],
                    p["subcategory"],
                    p["price"],
                    p["waterproof"],
                    p["brand"],
                    p["stock"],
                    p["description"],
                    p["rating"],
                    json.dumps(p["specs"], ensure_ascii=False, sort_keys=True),
                    p["lead_time_days"],
                )
                for p in products
            ],
        )

        id_rows = conn.execute("SELECT id, name FROM products ORDER BY id").fetchall()
        name_to_item = {p["name"]: p for p in products}
        product_rows = [(pid, name_to_item[name]) for pid, name in id_rows]

        if reviews_per_product > 0:
            reviews = _build_reviews(product_rows, reviews_per_product, rng)
            conn.executemany(
                "INSERT INTO reviews (product_id, user_id, content, rating) VALUES (?,?,?,?)",
                reviews,
            )

        orders = _build_seed_orders(product_rows, rng)
        conn.executemany(
            "INSERT INTO orders (user_id, product_id, quantity, status, total_price) VALUES (?,?,?,?,?)",
            orders,
        )
        conn.commit()
    finally:
        conn.close()

    tmp_path.replace(db_path)
    return backup_path


import os  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 6000 件全品类客观属性商品库 v2")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="目标 SQLite 路径")
    parser.add_argument("--reviews", type=int, default=2, help="每件商品生成评价数（默认 2）")
    parser.add_argument("--seed", type=int, default=20261202, help="随机种子")
    parser.add_argument("--dry-run", action="store_true", help="仅预检统计与抽样，不写库")
    parser.add_argument("--sample", type=int, default=12, help="dry-run 抽样条数")
    args = parser.parse_args()

    products = generate_all_products(seed=args.seed)
    counts = Counter((p["category"], p["subcategory"]) for p in products)
    cat_counts = Counter(p["category"] for p in products)

    print(f"生成商品总数：{len(products)}")
    print("按一级类目分布：")
    for cat, cnt in sorted(cat_counts.items()):
        print(f"  - {cat}: {cnt}")
    print("按 (一级/二级) 分布：")
    for (cat, sub), cnt in sorted(counts.items()):
        print(f"  - {cat}/{sub}: {cnt}")

    if args.dry_run:
        rng = random.Random(args.seed)
        print(f"\n抽样 {args.sample} 条：")
        for p in rng.sample(products, k=min(args.sample, len(products))):
            print(f"  [{p['category']}/{p['subcategory']}] {p['name']} ¥{p['price']} stock={p['stock']} specs={p['specs']}")
        return 0

    db_path = Path(args.db)
    backup = write_database(db_path, products, args.reviews, args.seed)
    if backup:
        print(f"已备份旧库：{backup}")
    print(f"已写入新库：{db_path}（{db_path.stat().st_size / 1024 / 1024:.2f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
