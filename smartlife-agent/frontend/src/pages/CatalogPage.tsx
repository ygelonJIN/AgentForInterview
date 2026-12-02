import { useEffect, useState } from 'react'
import { apiFetch } from '../api/client'

interface Product {
  id: number
  name: string
  brand?: string
  category: string
  subcategory?: string
  price: number
  stock: number
  lead_time_days?: number
  specs?: Record<string, any>
  description?: string
  audience: 'adult' | 'kids'
}

interface Props {
  onBringToChat: (prompt: string) => void
  onToast: (msg: string) => void
}

function CategoryIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6">
      <path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z" />
      <line x1="3" y1="6" x2="21" y2="6" />
    </svg>
  )
}

export function CatalogPage({ onBringToChat, onToast }: Props) {
  const [totalAll, setTotalAll] = useState(0)
  const [categories, setCategories] = useState<{ name: string; count: number }[]>([])
  const [activeCat, setActiveCat] = useState('all')
  const [audience, setAudience] = useState<'all' | 'adult' | 'kids'>('all')
  const [query, setQuery] = useState('')
  const [viewMode, setViewMode] = useState<'table' | 'gallery'>('table')
  const [page, setPage] = useState(1)
  const [items, setItems] = useState<Product[]>([])
  const [totalFiltered, setTotalFiltered] = useState(0)
  const [loading, setLoading] = useState(false)
  const [selected, setSelected] = useState<Product | null>(null)

  useEffect(() => {
    apiFetch('/v1/catalog/stats')
      .then((res) => {
        setTotalAll(Number(res.total || 0))
        setCategories(res.categories || [])
      })
      .catch((e) => onToast(e?.message || '加载类目统计失败'))
  }, [onToast])

  useEffect(() => {
    let alive = true
    setLoading(true)
    const params = new URLSearchParams({
      page: String(page),
      page_size: '24',
      audience,
    })
    if (activeCat !== 'all') params.set('category', activeCat)
    if (query.trim()) params.set('q', query.trim())

    apiFetch(`/v1/catalog/products?${params.toString()}`)
      .then((res) => {
        if (!alive) return
        setItems(res.items || [])
        setTotalFiltered(Number(res.total || 0))
      })
      .catch((e) => alive && onToast(e?.message || '加载商品目录失败'))
      .finally(() => alive && setLoading(false))

    return () => {
      alive = false
    }
  }, [activeCat, audience, query, page, onToast])

  const totalPages = Math.max(1, Math.ceil(totalFiltered / 24))

  return (
    <section className="viewport">
      <div className="page-wrap">
        <div className="cat-main">
          {/* 顶部一行：搜索 + 人群 + 视图切换 */}
          <div className="cat-toolbar">
            <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--sp-2)', flexWrap: 'wrap' }}>
              <input
                className="input-ctrl"
                style={{ width: 280 }}
                placeholder="按品名、品牌、物理规格检索…"
                value={query}
                onChange={(e) => {
                  setQuery(e.target.value)
                  setPage(1)
                }}
              />
              <div className="seg">
                {(['all', 'adult', 'kids'] as const).map((a) => (
                  <button
                    type="button"
                    key={a}
                    className={`seg-btn ${audience === a ? 'is-active' : ''}`}
                    onClick={() => {
                      setAudience(a)
                      setPage(1)
                    }}
                  >
                    {a === 'all' ? '全部人群' : a === 'adult' ? '仅成人' : '仅童装'}
                  </button>
                ))}
              </div>
            </div>

            <div className="seg">
              <button
                type="button"
                className={`seg-btn ${viewMode === 'table' ? 'is-active' : ''}`}
                onClick={() => setViewMode('table')}
              >
                列表
              </button>
              <button
                type="button"
                className={`seg-btn ${viewMode === 'gallery' ? 'is-active' : ''}`}
                onClick={() => setViewMode('gallery')}
              >
                画廊
              </button>
            </div>
          </div>

          {/* 顶部紧凑类目胶囊条（不再单独占一列） */}
          <div className="cat-pills-bar">
            <button
              type="button"
              className={`cat-pill ${activeCat === 'all' ? 'is-active' : ''}`}
              onClick={() => {
                setActiveCat('all')
                setPage(1)
              }}
            >
              <span>全部</span>
              <span className="cat-pill-cnt">{totalAll.toLocaleString()}</span>
            </button>
            {categories.map((c) => (
              <button
                type="button"
                key={c.name}
                className={`cat-pill ${activeCat === c.name ? 'is-active' : ''}`}
                onClick={() => {
                  setActiveCat(c.name)
                  setPage(1)
                }}
              >
                <span>{c.name}</span>
                <span className="cat-pill-cnt">{c.count.toLocaleString()}</span>
              </button>
            ))}
          </div>

            {viewMode === 'table' ? (
              <div className="sku-table-wrap">
                <div className="sku-table-hd">
                  <span>商品与品牌</span>
                  <span>类目 / 人群</span>
                  <span>客观物理规格（specs）</span>
                  <span>库存与交期</span>
                  <span style={{ textAlign: 'right' }}>单价</span>
                </div>
                {loading ? (
                  <div style={{ padding: 32, textAlign: 'center', color: 'var(--text-muted)', fontSize: 'var(--text-sm)' }}>
                    正在读取商品库…
                  </div>
                ) : items.length === 0 ? (
                  <div style={{ padding: 32, textAlign: 'center', color: 'var(--text-muted)', fontSize: 'var(--text-sm)' }}>
                    当前筛选条件下暂无匹配商品
                  </div>
                ) : (
                  items.map((s) => {
                    const entries = Object.entries(s.specs || {})
                    const specPreview =
                      entries.length > 0
                        ? entries
                            .slice(0, 2)
                            .map(([k, v]) => `${k}:${v}`)
                            .join(' · ')
                        : '—'
                    return (
                      <div
                        key={s.id}
                        className={`sku-table-row ${selected?.id === s.id ? 'is-selected' : ''}`}
                        onClick={() => setSelected(s)}
                      >
                        <div className="sku-cell-main">
                          <div className="sku-thumb">
                            <CategoryIcon />
                          </div>
                          <div style={{ minWidth: 0 }}>
                            <div className="sku-title">{s.name}</div>
                            <div className="sku-brand">
                              {s.brand || '自营'} · <span className="mono">#{s.id}</span>
                            </div>
                          </div>
                        </div>
                        <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-secondary)' }}>
                          {s.category} / {s.audience === 'kids' ? '童装' : '成人'}
                        </div>
                        <div className="spec-inline">{specPreview}</div>
                        <div>
                          <span className={`status-pill ${s.stock > 0 ? 'is-ok' : 'is-danger'}`}>
                            <span className="s-dot" />
                            {s.stock > 0 ? `现货 ${s.stock}` : '无货'}
                            {s.lead_time_days ? ` · ${s.lead_time_days}天达` : ''}
                          </span>
                        </div>
                        <div className="mono" style={{ textAlign: 'right', fontWeight: 600, fontSize: 'var(--text-sm)' }}>
                          ¥{Math.round(s.price)}
                        </div>
                      </div>
                    )
                  })
                )}
              </div>
            ) : (
              <div className="sku-gallery">
                {items.map((s) => {
                  const entries = Object.entries(s.specs || {})
                  const specPreview =
                    entries.length > 0
                      ? entries
                          .slice(0, 2)
                          .map(([k, v]) => `${k}: ${v}`)
                          .join(' / ')
                      : s.subcategory || '标准规格'
                  return (
                    <div className="gal-card" key={s.id} onClick={() => setSelected(s)}>
                      <div className="gal-media">
                        <CategoryIcon />
                        <span className="mono" style={{ position: 'absolute', top: 10, left: 12, fontSize: 10 }}>
                          #{s.id}
                        </span>
                        {s.lead_time_days && (
                          <span style={{ position: 'absolute', top: 10, right: 12, fontSize: 11 }}>
                            {s.lead_time_days}天达
                          </span>
                        )}
                      </div>
                      <div className="gal-body">
                        <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                          {s.brand || '自营'} · {s.subcategory || s.category}
                        </div>
                        <div
                          style={{
                            fontSize: 'var(--text-sm)',
                            fontWeight: 600,
                            whiteSpace: 'nowrap',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                          }}
                        >
                          {s.name}
                        </div>
                        <div className="spec-inline">{specPreview}</div>
                        <div
                          style={{
                            display: 'flex',
                            justifyContent: 'space-between',
                            alignItems: 'baseline',
                            marginTop: 6,
                            paddingTop: 8,
                            borderTop: '1px solid var(--border-hairline)',
                          }}
                        >
                          <span className="mono" style={{ fontSize: 'var(--text-md)', fontWeight: 600 }}>
                            ¥{Math.round(s.price)}
                          </span>
                          <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>现货 {s.stock}</span>
                        </div>
                      </div>
                    </div>
                  )
                })}
              </div>
            )}

            {/* 分页条 */}
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
              <span>共 {totalFiltered.toLocaleString()} 件商品 · 第 {page} / {totalPages} 页</span>
              <div style={{ display: 'flex', gap: 6 }}>
                <button type="button" className="btn btn-sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
                  上一页
                </button>
                <button type="button" className="btn btn-sm" disabled={page >= totalPages} onClick={() => setPage((p) => p + 1)}>
                  下一页
                </button>
              </div>
            </div>
          </div>
        </div>

      {/* 右侧滑出：商品客观规格档案抽屉 */}
      {selected && (
        <div className="drawer-backdrop" onClick={(e) => e.target === e.currentTarget && setSelected(null)}>
          <div className="drawer-panel">
            <div className="drawer-hd">
              <span style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>商品客观规格档案</span>
              <button type="button" className="btn btn-ghost btn-icon" onClick={() => setSelected(null)}>
                ✕
              </button>
            </div>
            <div className="drawer-bd">
              <div>
                <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>
                  {selected.brand || '自营'} · {selected.category}
                  {selected.subcategory ? ` / ${selected.subcategory}` : ''}
                </div>
                <div style={{ fontSize: 'var(--text-lg)', fontWeight: 600, lineHeight: 1.35 }}>{selected.name}</div>
                <div style={{ display: 'flex', alignItems: 'baseline', gap: 12, marginTop: 10 }}>
                  <span className="mono" style={{ fontSize: 'var(--text-xl)', fontWeight: 600 }}>
                    ¥{Math.round(selected.price)}
                  </span>
                  <span className={`status-pill ${selected.stock > 0 ? 'is-ok' : 'is-danger'}`}>
                    <span className="s-dot" />
                    {selected.stock > 0 ? `现货 ${selected.stock} 件` : '无货'}
                    {selected.lead_time_days ? ` · ${selected.lead_time_days} 天达` : ''}
                  </span>
                </div>
              </div>

              {selected.description && (
                <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-secondary)', lineHeight: 1.6 }}>
                  {selected.description}
                </div>
              )}

              <div>
                <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 8 }}>
                  客观物理规格（用于确定性硬约束校验）
                </div>
                <div className="kv-list">
                  {Object.entries(selected.specs || {}).length > 0 ? (
                    Object.entries(selected.specs || {}).map(([k, v]) => (
                      <div className="kv-item" key={k}>
                        <span className="mono" style={{ color: 'var(--text-muted)' }}>
                          {k}
                        </span>
                        <span className="mono" style={{ fontWeight: 600 }}>
                          {String(v)}
                        </span>
                      </div>
                    ))
                  ) : (
                    <div className="kv-item">
                      <span style={{ color: 'var(--text-muted)' }}>暂无结构化规格字段</span>
                    </div>
                  )}
                </div>
              </div>

              <div>
                <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 8 }}>
                  门禁与索引状态
                </div>
                <div className="kv-list">
                  <div className="kv-item">
                    <span>人群门禁</span>
                    <span>{selected.audience === 'kids' ? '童装（仅 with_kids=True 放行）' : '成人通用'}</span>
                  </div>
                  <div className="kv-item">
                    <span>ChromaDB products_v1</span>
                    <span className="mono">indexed · cosine</span>
                  </div>
                  <div className="kv-item">
                    <span>SQLite FTS5 2-gram</span>
                    <span className="mono">synced</span>
                  </div>
                </div>
              </div>
            </div>
            <div className="drawer-ft">
              <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                SKU #{selected.id}
              </span>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={() => {
                  onBringToChat(`帮我看看这件商品是否适合我的行程：${selected.name}（¥${Math.round(selected.price)}）`)
                  setSelected(null)
                }}
              >
                带入行程讨论
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
