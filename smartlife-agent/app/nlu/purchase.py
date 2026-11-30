"""开放集"点名购买"抽取：按句式找商品，不按商品词表。

为什么不用词表：词表是开放集，"毛衣/牛仔裙/燕尾服/唐装"永远补不完；
每漏一个词，整条链路就会掉进没有装备段的 travel，用户看到"装备 0 项"。
这里只认结构：

- 强动词（买/购买/入手/添置…）后面跟的名词短语，量词可省；
- 弱动词（想要/需要/要/缺/推荐/准备…）必须带量词（一件/一条/两双…），
  否则"我要去上海""推荐去哪"会被当成买东西；
- 量词与名词之间允许价格、颜色、"XX的"修饰（"一件 300 块以内的黑色毛衣"）；
- 一句里用"和/以及/还有/、"连起来的后续名词短语，继承前面的动词。

过滤的是"不是商品"的东西：票、饭、攻略、酒店、导游、地名、纯数字、被否定的。
本模块只依赖 ``lexicon``，供 signals / slots / trip_gear 共用，保证同一句话只有一个解读。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List

from app.nlu import lexicon

_STRONG_VERBS = (
    "购买", "选购", "下单", "订购", "采购", "入手", "添置", "置办", "买",
)
# 弱动词：必须带量词才算购买（"我要去上海"不是买东西）
_WEAK_VERBS = (
    "想要", "需要", "还要", "推荐", "准备", "要", "缺", "挑", "配", "找",
)
_QTY = r"(?:[一两二三四五六七八九十几\d]+\s*[条件双套个顶副只块盒瓶把张份支款]|[条件双套个顶副只块盒瓶把张份支款])"
_PRICE_MOD = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:元|块钱|块)?\s*(?:以内|以下|左右|上下)?\s*的?"
_COLOR_CHARS = "黑白红蓝绿黄灰紫粉棕咖卡其米藏青驼橙金银"
_COLOR_MOD = rf"[{_COLOR_CHARS}]{{1,3}}色的?|[{_COLOR_CHARS}]{{1,3}}的"
_ADJ_MOD = r"[\u4e00-\u9fa5]{1,6}?的"
_MOD = rf"(?:{_PRICE_MOD}|{_COLOR_MOD}|{_ADJ_MOD})"
_ITEM = r"(?P<item>[\u4e00-\u9fa5A-Za-z0-9]{1,12})"

_STRONG_RE = re.compile(
    rf"(?P<verb>{'|'.join(_STRONG_VERBS)})\s*(?:{_QTY})?\s*(?P<mods>(?:{_MOD}\s*){{0,3}}){_ITEM}"
)
_WEAK_RE = re.compile(
    rf"(?P<verb>{'|'.join(_WEAK_VERBS)})\s*(?:{_QTY})\s*(?P<mods>(?:{_MOD}\s*){{0,3}}){_ITEM}"
)
# 连词后面的名词短语：必须以量词开头才继承动词（"和一条牛仔裤"）
_CONJ_RE = re.compile(rf"^\s*(?:{_QTY})\s*(?P<mods>(?:{_MOD}\s*){{0,3}}){_ITEM}")

_CLAUSE_SPLIT = re.compile(r"[，,。；;！!？?\n]")
_CONJ_SPLIT = re.compile(r"(和|以及|还有|外加|再加|顺便再|顺便|、|跟)")

# 名词后面接这些说明"名词已经结束、开始说用途/去向"
_TAIL_MARKERS = (
    "带去", "带到", "带上", "带回", "带走", "穿去", "穿着", "去", "到", "给", "送", "用来", "用于",
    "回", "吧", "呢", "啊", "呀", "了", "就", "和", "跟", "或", "以及", "还有", "顺便",
    "在", "比较", "怎么", "多少", "哪", "吗",
)
# 允许单字成立的商品名（其余单字多半是半截词）
_SINGLE_OK = set("鞋包伞表帽裙裤袜")

# 不是商品：票据、餐饮、服务、行程元素、泛指
STOPWORDS = {
    "衣服", "穿搭", "东西", "装备", "物品", "商品", "礼物", "纪念品", "特产", "手信",
    "门票", "车票", "机票", "高铁票", "船票", "票", "保险", "单",
    "早饭", "早餐", "午饭", "午餐", "晚饭", "晚餐", "夜宵", "饭", "菜", "水", "零食",
    "攻略", "路线", "景点", "酒店", "民宿", "房间", "房", "座位", "位置", "床位",
    "导游", "司机", "向导", "包车", "车", "接送", "行程", "方案", "计划", "清单",
    "什么", "啥", "哪些", "哪个", "哪件", "哪双", "哪条", "多少",
}
_STOP_SUFFIXES = (
    "票", "饭", "餐", "菜", "特产", "手信", "纪念品", "攻略", "路线", "景点", "酒店",
    "座位", "位置", "房间", "床位", "导游", "司机",
)
_NUM_START = re.compile(r"^[一两二三四五六七八九十几\d]")
_COLOR_PREFIX = re.compile(rf"^(?P<color>[{_COLOR_CHARS}]{{1,3}}色)的?")


@dataclass(frozen=True)
class PurchaseTarget:
    """一件点名要买的东西。``name`` 是商品名（含颜色前缀，便于展示），``core`` 去掉颜色。"""

    name: str
    core: str
    color: str
    clause: str


def _trim(item: str) -> str:
    cut = len(item)
    for marker in _TAIL_MARKERS:
        index = item.find(marker)
        if 0 <= index < cut:
            cut = index
    return item[:cut].strip()


def _valid(text: str, item: str) -> bool:
    if not item:
        return False
    if len(item) == 1 and item not in _SINGLE_OK:
        return False
    if _NUM_START.match(item) or re.fullmatch(r"[\d.,]+", item):
        return False
    if item in STOPWORDS or any(item.endswith(suffix) for suffix in _STOP_SUFFIXES):
        return False
    if any(item.startswith(word) for word in ("衣服", "穿搭", "东西", "装备", "物品", "商品")):
        return False
    if item in lexicon.PLACES or item in lexicon.PROVINCES:
        return False
    if lexicon.is_negated(text, item):
        return False
    return True


def _target(text: str, mods: str, raw_item: str, clause: str):
    item = _trim(raw_item)
    if not _valid(text, item):
        return None
    color = ""
    match = _COLOR_PREFIX.search(mods.replace(" ", "")) if mods else None
    if match:
        color = match.group("color")
    inner = _COLOR_PREFIX.match(item)
    if inner:
        color = color or inner.group("color")
        item = item[inner.end():]
        if not _valid(text, item):
            return None
    name = f"{color}{item}" if color else item
    return PurchaseTarget(name=name, core=item, color=color, clause=clause.strip())


def extract_purchase_targets(text: str) -> List[PurchaseTarget]:
    """抽出句中所有点名要买的商品（按出现顺序去重）。"""
    raw = str(text or "")
    found: List[PurchaseTarget] = []
    seen = set()

    def push(target):
        if target and target.core not in seen:
            seen.add(target.core)
            found.append(target)

    for sentence in _CLAUSE_SPLIT.split(raw):
        if not sentence.strip():
            continue
        parts = _CONJ_SPLIT.split(sentence)
        verb = ""
        lead = ""  # 动词前的主语/情态（"我想"），拼进后续条目的原话片段
        for part in parts:
            if not part or _CONJ_SPLIT.fullmatch(part):
                continue
            matched = False
            for pattern in (_STRONG_RE, _WEAK_RE):
                for match in pattern.finditer(part):
                    if lexicon.is_negated(part, match.group("verb")):
                        continue
                    target = _target(raw, match.group("mods") or "", match.group("item"), part)
                    if target:
                        verb = match.group("verb")
                        lead = part[:match.start("verb")]
                        push(target)
                        matched = True
                if matched:
                    break
            if matched or not verb:
                continue
            conj = _CONJ_RE.search(part)
            if conj:
                clause = f"{lead}{verb}{part.strip()}"
                push(_target(raw, conj.group("mods") or "", conj.group("item"), clause))
    return found


def has_purchase_target(text: str) -> bool:
    return bool(extract_purchase_targets(text))


def mask_purchase_targets(text: str) -> str:
    """遮掉商品名（词表内 + 句式抽出的），地名扫描前调用。"""
    masked = lexicon.mask_non_place_terms(text)
    for target in extract_purchase_targets(text):
        for token in {target.core, target.name}:
            if len(token) < 2:
                continue
            start = 0
            while True:
                index = masked.find(token, start)
                if index < 0:
                    break
                masked = masked[:index] + " " * len(token) + masked[index + len(token):]
                start = index + len(token)
    return masked
