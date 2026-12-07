"""旅游工具契约：完全基于 0-Key 实时外部数据源（OSM / Photon），不依赖任何写死的本地城市或活动表。"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from langchain_core.tools import tool
from pydantic import BaseModel, Field, field_validator

from app.tools.tool_bundle import ToolBundle


class GetLocalActivitiesInput(BaseModel):
    city: str = Field(min_length=1, description="城市名称")
    date: str = Field(description="日期，格式：YYYY-MM-DD")
    interests: Optional[List[str]] = Field(default=None, description="兴趣标签，如：美食、文化、运动")

    @field_validator("date")
    @classmethod
    def _validate_date(cls, value: str) -> str:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("date 必须使用 YYYY-MM-DD 格式")
        return value


class TravelToolProvider(ToolBundle):
    """提供 0-Key 实时外部场所查询的旅行辅助工具。"""

    def __init__(self, activities_dir: Optional[Any] = None):
        # 保留可选参数位以兼容历史调用，不再读取任何本地写死活动文件。
        self._unused_activities_dir = activities_dir
        super().__init__(
            name="travel-agent",
            description="旅游服务：基于 0-Key OSM/Photon 的全球实时场所与活动查询",
        )

    def _initialize_tools(self):
        @tool("get_local_activities", args_schema=GetLocalActivitiesInput)
        def get_local_activities(
            city: str,
            date: str,
            interests: Optional[List[str]] = None,
        ) -> List[Dict[str, Any]]:
            """查询指定城市当天的可去之处与真实场所（全球任意城市，0-Key OSM/Photon）。

            数据来自 OpenStreetMap 实时场所清单：不依赖本地写死文件，
            也不编造场次与票价；拿不到时返回 ``available: False`` 并说明原因。
            """
            from app.tools import geo
            from app.tools.providers import get_activities_provider

            warnings: List[str] = []
            items: List[Dict[str, Any]] = []
            source = ""
            kind = ""
            note = ""
            uncertain_city = False

            try:
                location = geo.resolve_location(city)
                english = geo.resolve_city_english(city)
                uncertain_city = location.uncertain
                provider = get_activities_provider()
                response = provider.fetch_with_meta({
                    "city": city,
                    "english": english,
                    "date": date,
                    "latitude": location.latitude,
                    "longitude": location.longitude,
                    "country_code": location.country_code,
                })
                payload = response.payload
                items = list(payload.get("items") or [])
                source = str(payload.get("source") or provider.name)
                kind = str(payload.get("kind") or "")
                note = str(payload.get("note") or "")
                if response.stale:
                    warnings.append(f"活动数据来自过期缓存（{response.cache_status}）")
                warnings.extend(payload.get("warnings") or [])
            except Exception as exc:
                warnings.append(f"活动 provider 不可用: {type(exc).__name__}: {str(exc)[:160]}")

            if interests and items:
                keywords = [str(tag).strip().lower() for tag in interests if str(tag).strip()]
                if keywords:
                    matched = [
                        item for item in items
                        if any(
                            keyword in f"{item.get('title', '')}{item.get('kind', '')}".lower()
                            for keyword in keywords
                        )
                    ]
                    items = matched or items

            if uncertain_city:
                warnings.append(f"{city} 不在已知城市表中，按最接近候选定位，结果可能不准")

            return [{
                "city": city,
                "date": date,
                "activities": items,
                "source": source or "unavailable",
                "kind": kind,
                "available": bool(items),
                "note": note,
                "warnings": list(dict.fromkeys(warnings)),
            }]

        self.tools = [
            get_local_activities,
        ]
