import { useEffect, useMemo, useRef } from 'react'

interface Props {
  days: any[]
  dayFilter: number | 'all'
  metrics?: Record<string, any>
}

const DAY_COLORS = ['#0f5c4d', '#c85a32', '#1e5aa8', '#7c3aed', '#b45309', '#0e7490']

declare global {
  interface Window {
    L?: any
  }
}

export function RouteMap({ days, dayFilter, metrics }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const mapRef = useRef<any>(null)
  const layersRef = useRef<any[]>([])

  const dayPoints = useMemo(() => {
    return days.map((d, idx) => {
      const items = Array.isArray(d.items) ? d.items : []
      const pts = items
        .filter((it: any) => typeof it.lat === 'number' && typeof it.lng === 'number')
        .map((it: any) => ({
          lat: Number(it.lat),
          lng: Number(it.lng),
          title: String(it.activity || it.title || it.name || ''),
          time: String(it.time || ''),
          indoor: it.indoor,
          cost: Number(it.cost || 0),
        }))
      return {
        dayIdx: idx,
        dayNum: Number(d.day || idx + 1),
        color: DAY_COLORS[idx % DAY_COLORS.length],
        pts,
      }
    })
  }, [days])

  const allPts = useMemo(() => dayPoints.flatMap((d) => d.pts), [dayPoints])
  const hasLeaflet = typeof window !== 'undefined' && Boolean(window.L)

  useEffect(() => {
    if (!hasLeaflet || !containerRef.current || allPts.length === 0) return
    const L = window.L
    if (!mapRef.current) {
      mapRef.current = L.map(containerRef.current, { zoomControl: false }).setView(
        [allPts[0].lat, allPts[0].lng],
        12,
      )
      L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 18,
        attribution: '© OpenStreetMap',
      }).addTo(mapRef.current)
    }

    layersRef.current.forEach((layer) => mapRef.current.removeLayer(layer))
    layersRef.current = []

    const bounds: [number, number][] = []
    for (const group of dayPoints) {
      if (group.pts.length === 0) continue
      const focused = dayFilter === 'all' || dayFilter === group.dayIdx
      const coords: [number, number][] = group.pts.map((p: { lat: number; lng: number }) => [p.lat, p.lng])
      if (focused) bounds.push(...coords)

      if (coords.length >= 2) {
        if (focused) {
          const halo = L.polyline(coords, {
            color: '#ffffff',
            weight: 7.5,
            opacity: 0.9,
          }).addTo(mapRef.current)
          layersRef.current.push(halo)
        }
        const line = L.polyline(coords, {
          color: group.color,
          weight: focused ? 4.5 : 2,
          opacity: focused ? 0.98 : 0.25,
        }).addTo(mapRef.current)
        layersRef.current.push(line)
      }

      group.pts.forEach((p: { lat: number; lng: number; title: string; time: string; indoor?: boolean; cost: number }, i: number) => {
        const marker = L.circleMarker([p.lat, p.lng], {
          radius: focused ? 6.5 : 4,
          fillColor: group.color,
          color: '#fff',
          weight: 2,
          fillOpacity: focused ? 1 : 0.35,
        })
          .bindPopup(
            `<strong>D${group.dayNum} #${i + 1} · ${p.time}</strong><br/>${p.title}<br/><small>${
              p.indoor === true ? '室内 · ' : p.indoor === false ? '室外 · ' : ''
            }${p.cost > 0 ? `¥${Math.round(p.cost)}` : '免费'}</small>`,
          )
          .addTo(mapRef.current)
        layersRef.current.push(marker)
      })
    }

    if (bounds.length > 0) {
      mapRef.current.fitBounds(bounds, { padding: [24, 24] })
    }
    setTimeout(() => mapRef.current?.invalidateSize(), 100)
  }, [hasLeaflet, dayPoints, dayFilter, allPts])

  if (allPts.length === 0) return null

  const totalKm = metrics?.total_transit_km
  const totalMin = metrics?.total_transit_min
  const savedMin = metrics?.saved_transit_min
  const activeGroup = dayFilter === 'all' ? null : dayPoints.find((g) => g.dayIdx === dayFilter) || null
  const activeHint =
    activeGroup && activeGroup.pts.length < 2
      ? ` · Day ${String(activeGroup.dayNum).padStart(2, '0')} 仅 ${activeGroup.pts.length} 个定位点（暂不连线）`
      : ''

  return (
    <div
      style={{
        marginBottom: 'var(--sp-4)',
        border: '1px solid var(--border)',
        borderRadius: 'var(--r-md)',
        overflow: 'hidden',
        background: 'var(--bg-subtle)',
      }}
    >
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          padding: '8px 12px',
          borderBottom: '1px solid var(--border)',
          fontSize: 'var(--text-xs)',
        }}
      >
        <strong style={{ color: 'var(--text-primary)' }}>空间顺路动线图（0-Key OSM）</strong>
        <span className="mono" style={{ color: 'var(--text-muted)' }}>
          已定位 {allPts.length} 点
          {totalKm ? ` · 总通勤 ${totalKm}km` : ''}
          {totalMin ? ` · ${totalMin}min` : ''}
          {savedMin > 0 ? `（顺路省 ${savedMin}min）` : ''}
          {activeHint}
        </span>
      </div>
      {hasLeaflet ? (
        <div ref={containerRef} style={{ width: '100%', height: 240 }} />
      ) : (
        <div style={{ padding: 12, fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
          离线模式：已按空间经纬度完成顺路排程（共 {allPts.length} 个定位点）。
        </div>
      )}
    </div>
  )
}
