"""0-Key 全球地点定位与真实通勤估算（Photon / OSRM + 离线 Haversine 兜底）。

设计原则：
- 不写死任何本地城市或景点表，全球任意城市与地点都能查；
- 不死卡 60km 半径（八达岭长城 70km、四姑娘山 200km 都是正常远郊行程），
  只剔除跨国或明显搜错的离谱飘移（>350km）；
- 外部 0-Key 服务超时或限流时自动降级到球面距离估算，保证排程永不挂起。
"""
from __future__ import annotations

import asyncio
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

from app.reliability import TTLCache
from app.tools.providers import (
    OSRM_PUBLIC_FALLBACK_URL,
    OSRM_ROUTING_BASE_URL,
    PHOTON_SEARCH_URL,
)

# 仅过滤跨国或明显搜错的离谱飘移（如搜杭州西湖飘到 600km 外另一省），
# 不误杀远郊大景区（长城 70km、青城山 70km、四姑娘山 200km）。
MAX_SANITY_RADIUS_KM = 350.0
PHOTON_TIMEOUT_SEC = 4.5
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_TIMEOUT_SEC = 5.0
OSRM_TIMEOUT_SEC = 4.0

_LOCATE_CACHE: TTLCache[Optional["GeoPoint"]] = TTLCache(max_entries=512, ttl_seconds=3600)
_TRANSIT_CACHE: TTLCache["TransitEstimate"] = TTLCache(max_entries=1024, ttl_seconds=3600)
_NOMINATIM_LOCK = threading.Lock()
_NOMINATIM_LAST_TS = 0.0


@dataclass(frozen=True)
class GeoPoint:
    lat: float
    lng: float
    country_code: str = ""
    osm_type: str = ""
    label: str = ""


@dataclass(frozen=True)
class TransitEstimate:
    minutes: int
    distance_km: float
    source: str  # "osrm" | "haversine"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """两点球面直线距离（公里）。"""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(min(1.0, math.sqrt(a))), 2)


def haversine_transit(a: GeoPoint, b: GeoPoint) -> TransitEstimate:
    """离线 0ms 估算两地通勤时间：短途按步行，中长途按路网折算车程。"""
    direct_km = haversine_km(a.lat, a.lng, b.lat, b.lng)
    road_km = round(direct_km * 1.32, 2)
    if road_km <= 0.15:
        return TransitEstimate(minutes=3, distance_km=road_km, source="haversine")
    if road_km <= 1.2:
        # 步行约 4.5 km/h
        mins = max(5, int(round((road_km / 4.5) * 60)))
        return TransitEstimate(minutes=mins, distance_km=road_km, source="haversine")
    if road_km <= 25.0:
        # 市区打车/地铁综合约 24 km/h + 5min 等车/进出站
        mins = max(8, int(round((road_km / 24.0) * 60)) + 5)
        return TransitEstimate(minutes=mins, distance_km=road_km, source="haversine")
    # 远郊/高速约 55 km/h + 10min
    mins = max(25, int(round((road_km / 55.0) * 60)) + 10)
    return TransitEstimate(minutes=mins, distance_km=road_km, source="haversine")


def _resolve_city_anchor(city: str) -> Optional[GeoPoint]:
    """借助现有 geo.resolve_location 拿城市中心与国家码作为查询偏置。"""
    text = str(city or "").strip()
    if not text:
        return None
    try:
        from app.tools import geo

        loc = geo.resolve_location(text)
        return GeoPoint(
            lat=float(loc.latitude),
            lng=float(loc.longitude),
            country_code=str(loc.country_code or "").upper(),
            label=text,
        )
    except Exception:
        return None


def _clean_place_query(place: str) -> str:
    """防御性清洗地名：去除括号补充说明、冒号前缀，只留核心地名片段。"""
    import re

    text = str(place or "").strip()
    if not text:
        return ""
    text = re.sub(r"[（(][^）)]*[）)]", "", text)
    if "：" in text:
        text = text.split("：", 1)[-1]
    elif ":" in text:
        text = text.split(":", 1)[-1]
    # 取第一个主地名（如 "灵隐寺·飞来峰景区" → "灵隐寺"）
    parts = [p.strip() for p in re.split(r"[·•、,，/|]", text) if p.strip()]
    core = parts[0] if parts else text.strip()
    return core[:24].strip()


def _nominatim_search_sync(
    cleaned: str,
    city: str,
    anchor: Optional[GeoPoint] = None,
) -> Optional[GeoPoint]:
    """0-Key OSM Nominatim 补查：仅在 Photon 0 命中时触发，对官方全称命中率高，自带 1.05s 限速防封。"""
    global _NOMINATIM_LAST_TS
    query = f"{city} {cleaned}".strip() if city and city not in cleaned else cleaned
    if not query:
        return None
    with _NOMINATIM_LOCK:
        wait = 1.05 - (time.monotonic() - _NOMINATIM_LAST_TS)
        if wait > 0:
            time.sleep(wait)
        _NOMINATIM_LAST_TS = time.monotonic()
        try:
            resp = requests.get(
                NOMINATIM_SEARCH_URL,
                params={"q": query, "format": "json", "limit": 3, "addressdetails": 1},
                headers={"User-Agent": "ForYourTrip/2.0 (travel-agent-thesis)"},
                timeout=NOMINATIM_TIMEOUT_SEC,
            )
            resp.raise_for_status()
            rows = resp.json() or []
        except Exception:
            return None

    best: Optional[Tuple[float, GeoPoint]] = None
    for row in rows:
        try:
            lat = float(row["lat"])
            lng = float(row["lon"])
        except (KeyError, ValueError, TypeError):
            continue
        addr = row.get("address") or {}
        cc = str(addr.get("country_code") or "").upper()
        if anchor and anchor.country_code and cc and cc != anchor.country_code:
            continue
        dist = haversine_km(anchor.lat, anchor.lng, lat, lng) if anchor else 0.0
        if anchor and dist > MAX_SANITY_RADIUS_KM:
            continue
        cand = GeoPoint(
            lat=lat,
            lng=lng,
            country_code=cc,
            osm_type=str(row.get("type") or ""),
            label=str(row.get("name") or cleaned),
        )
        if best is None or dist < best[0]:
            best = (dist, cand)
    return best[1] if best is not None else None


def _photon_search_sync(
    place: str,
    city: str,
    anchor: Optional[GeoPoint] = None,
) -> Optional[GeoPoint]:
    """单次 0-Key Photon 地点查询，0 命中时自动走 Nominatim 补查，带城市偏置与离谱飘移过滤。"""
    cleaned = _clean_place_query(place)
    if not cleaned:
        return None
    query = f"{city} {cleaned}".strip() if city and city not in cleaned else cleaned
    cache_key = f"{city.strip().lower()}::{cleaned.lower()}"
    cached = _LOCATE_CACHE.get(cache_key)
    if cached is not None:
        return cached.value

    params: Dict[str, Any] = {"q": query, "limit": 5}
    if anchor is not None:
        params["lat"] = anchor.lat
        params["lon"] = anchor.lng

    point: Optional[GeoPoint] = None
    try:
        resp = requests.get(
            PHOTON_SEARCH_URL,
            params=params,
            headers={"User-Agent": "ForYourTrip/2.0"},
            timeout=PHOTON_TIMEOUT_SEC,
        )
        resp.raise_for_status()
        features = (resp.json() or {}).get("features") or []
        best: Optional[Tuple[float, GeoPoint]] = None
        for feat in features:
            coords = ((feat.get("geometry") or {}).get("coordinates")) or []
            if len(coords) < 2:
                continue
            lng, lat = float(coords[0]), float(coords[1])
            props = feat.get("properties") or {}
            cc = str(props.get("countrycode") or "").upper()
            # 国家码明显冲突则跳过（防止中文地名飘到国外或国外地名飘回国内）
            if anchor and anchor.country_code and cc and cc != anchor.country_code:
                continue
            dist = haversine_km(anchor.lat, anchor.lng, lat, lng) if anchor else 0.0
            if anchor and dist > MAX_SANITY_RADIUS_KM:
                continue
            candidate = GeoPoint(
                lat=lat,
                lng=lng,
                country_code=cc,
                osm_type=str(props.get("osm_value") or props.get("type") or ""),
                label=str(props.get("name") or place),
            )
            if best is None or dist < best[0]:
                best = (dist, candidate)
        if best is not None:
            point = best[1]
    except Exception:
        point = None

    if point is None:
        point = _nominatim_search_sync(cleaned, city, anchor)

    _LOCATE_CACHE.put(cache_key, point)
    return point


def _osrm_transit_sync(a: GeoPoint, b: GeoPoint) -> Optional[TransitEstimate]:
    """单次 0-Key OSRM 路网耗时查询（短途步行，中长途驾车）。"""
    direct = haversine_km(a.lat, a.lng, b.lat, b.lng)
    profile = "foot" if direct <= 1.2 else "car"
    key = f"{profile}:{a.lat:.4f},{a.lng:.4f}->{b.lat:.4f},{b.lng:.4f}"
    cached = _TRANSIT_CACHE.get(key)
    if cached is not None:
        return cached.value

    urls = (
        f"{OSRM_ROUTING_BASE_URL}/routed-{profile}/route/v1/driving/{a.lng},{a.lat};{b.lng},{b.lat}",
        f"{OSRM_PUBLIC_FALLBACK_URL}/route/v1/{'foot' if profile == 'foot' else 'driving'}/{a.lng},{a.lat};{b.lng},{b.lat}",
    )
    for url in urls:
        try:
            resp = requests.get(
                url,
                params={"overview": "false"},
                headers={"User-Agent": "ForYourTrip/2.0"},
                timeout=OSRM_TIMEOUT_SEC,
            )
            resp.raise_for_status()
            routes = (resp.json() or {}).get("routes") or []
            if not routes:
                continue
            dist_km = round(float(routes[0].get("distance") or 0) / 1000.0, 2)
            mins = max(3, int(round(float(routes[0].get("duration") or 0) / 60.0)))
            est = TransitEstimate(minutes=mins, distance_km=dist_km, source="osrm")
            _TRANSIT_CACHE.put(key, est)
            return est
        except Exception:
            continue
    return None


LocatorFn = Callable[[str, str], Optional[GeoPoint] | Awaitable[Optional[GeoPoint]]]
TransitFn = Callable[[GeoPoint, GeoPoint], Optional[TransitEstimate] | Awaitable[Optional[TransitEstimate]]]


async def locate_places(
    pairs: Sequence[Tuple[str, str]],
    *,
    locator_fn: Optional[LocatorFn] = None,
    concurrency: int = 6,
) -> Dict[Tuple[str, str], Optional[GeoPoint]]:
    """并发定位一组 `(city, place_name)`；支持测试注入 `locator_fn`。"""
    unique_pairs = list(dict.fromkeys((str(c or "").strip(), str(p or "").strip()) for c, p in pairs if str(p or "").strip()))
    if not unique_pairs:
        return {}

    anchors: Dict[str, Optional[GeoPoint]] = {}
    if locator_fn is None:
        cities = {c for c, _ in unique_pairs if c}
        anchor_results = await asyncio.gather(
            *(asyncio.to_thread(_resolve_city_anchor, city) for city in cities)
        )
        anchors = dict(zip(cities, anchor_results))

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(city: str, place: str) -> Tuple[Tuple[str, str], Optional[GeoPoint]]:
        async with sem:
            if locator_fn is not None:
                res = locator_fn(city, place)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    res = await res  # type: ignore[misc]
                return (city, place), res  # type: ignore[return-value]
            pt = await asyncio.to_thread(_photon_search_sync, place, city, anchors.get(city))
            return (city, place), pt

    results = await asyncio.gather(*(_one(c, p) for c, p in unique_pairs))
    return dict(results)


async def estimate_transit(
    a: GeoPoint,
    b: GeoPoint,
    *,
    transit_fn: Optional[TransitFn] = None,
    use_osrm: bool = True,
) -> TransitEstimate:
    """估算两点真实通勤：优先注入函数 / 0-Key OSRM，失败自动回退离线 Haversine。"""
    if transit_fn is not None:
        try:
            res = transit_fn(a, b)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                res = await res  # type: ignore[misc]
            if res is not None:
                return res  # type: ignore[return-value]
        except Exception:
            pass
    elif use_osrm:
        osrm = await asyncio.to_thread(_osrm_transit_sync, a, b)
        if osrm is not None:
            return osrm
    return haversine_transit(a, b)
