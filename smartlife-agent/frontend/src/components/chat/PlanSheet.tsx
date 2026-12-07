import { useState } from 'react'
import type { StreamEvent } from '../../api/client'
import { RouteMap } from './RouteMap'
import { TracePanel } from './TracePanel'

interface Props {
  plan: Record<string, any>
  markdown?: string
  events?: StreamEvent[]
}

const TRANSPORT_LABELS: Record<string, string> = {
  flight: '飞机',
  plane: '飞机',
  train: '高铁 / 火车',
  hsr: '高铁',
  drive: '自驾',
  car: '自驾',
  bus: '大巴',
  ferry: '轮渡',
  undecided: '未定（自行安排）',
}

const ISSUE_CODE_LABELS: Record<string, string> = {
  budget: '超出总预算',
  trip_cap: '行程超出分配额度',
  gear_budget: '装备超出额度',
  lead_time: '商品到货赶不上出发日',
  out_of_stock: '商品缺货',
  gear_unmatched: '商品库暂未匹配',
  gear_skipped: '可选装备已省略',
  spec_insufficient: '物理规格不达标',
  sleeping_bag_temp: '睡袋温标不够',
  day_overload: '单日行程超负荷',
  time_overlap: '日程时间冲突',
  days: '行程天数不符',
  self_pickup: '可到店自提提示',
  lead_unknown: '未指定出发日期',
  lodging_budget: '每晚住宿超预算',
}

function verdictStyle(state: string): { cls: string; label: string } {
  switch (state) {
    case 'feasible':
      return { cls: 'is-ok', label: 'feasible · 硬约束全部通过' }
    case 'repairable':
      return { cls: 'is-warn', label: 'repairable · 可按代价调整' }
    case 'needs_input':
      return { cls: 'is-warn', label: 'needs_input · 需要补充确认' }
    case 'infeasible':
      return { cls: 'is-danger', label: 'infeasible · 当前条件不可行（有硬约束冲突）' }
    default:
      return { cls: '', label: state || '已生成' }
  }
}

function splitConstraintText(c: any): { label: string; value: string } {
  if (c.label && c.value !== undefined) {
    return { label: String(c.label), value: String(c.value) }
  }
  const raw = String(c.text || '').trim()
  const idx = raw.indexOf('：') !== -1 ? raw.indexOf('：') : raw.indexOf(':')
  if (idx > 0) {
    return { label: raw.slice(0, idx).trim(), value: raw.slice(idx + 1).trim() }
  }
  return { label: String(c.key || '约束'), value: raw || '—' }
}

function normalizeProducts(rawProducts: any, gear: any[]): any[] {
  if (Array.isArray(rawProducts)) return rawProducts
  if (rawProducts && typeof rawProducts === 'object') {
    const qtyByName = new Map<string, number>()
    for (const g of gear) {
      if (g?.name) qtyByName.set(String(g.name), Number(g.qty || 1))
    }
    return Object.entries(rawProducts).map(([gearName, prod]: [string, any]) => {
      const p = prod && typeof prod === 'object' ? prod : {}
      const qty = Number(p.qty || p.quantity || qtyByName.get(gearName) || 1)
      const price = Number(p.price || 0)
      return {
        ...p,
        gear_name: gearName,
        product_name: p.name || p.product_name || gearName,
        quantity: qty,
        price,
        subtotal: Number(p.subtotal ?? price * qty),
      }
    })
  }
  return []
}

export function PlanSheet({ plan, markdown, events = [] }: Props) {
  const [tab, setTab] = useState<'itin' | 'shop' | 'verify' | 'trace'>('itin')
  const [dayFilter, setDayFilter] = useState<number | 'all'>('all')
  const [showMd, setShowMd] = useState(false)

  const facts = plan.facts || {}
  const itinerary = plan.itinerary || {}
  const days: any[] = Array.isArray(itinerary.days) ? itinerary.days : []
  const constraints: any[] = Array.isArray(plan.constraints) ? plan.constraints : []
  const gear: any[] = Array.isArray(plan.gear) ? plan.gear : []
  const products = normalizeProducts(plan.products, gear)
  const issues: any[] = Array.isArray(plan.issues) ? plan.issues : []
  const verdict = plan.verdict || {}
  const alternatives: any[] = Array.isArray(verdict.alternatives) ? verdict.alternatives : []
  const traceCount = events.filter((e) => ['classify', 'tool_call', 'step', 'error'].includes(e.event)).length

  const intercityCost = Number(itinerary.intercity_cost || 0)
  const daysActivityAndLodging = days.reduce((sum, d) => {
    const itemsCost = (Array.isArray(d.items) ? d.items : []).reduce((s: number, it: any) => s + Number(it.cost || 0), 0)
    return sum + itemsCost + Number(d.lodging_cost || 0)
  }, 0)
  const tripCost = Number(itinerary.total_cost || 0) || intercityCost + daysActivityAndLodging
  const gearCost = products.reduce((acc, p) => acc + Number(p.subtotal ?? p.price ?? 0), 0)
  const totalCost = tripCost + gearCost

  const budget = Number(facts.budget || 0)
  const remain = budget > 0 ? budget - totalCost : null
  const tripPctOfBudget = budget > 0 ? Math.min(100, (tripCost / budget) * 100) : 0
  const gearPctOfBudget = budget > 0 ? Math.min(100 - tripPctOfBudget, (gearCost / budget) * 100) : 0
  const usedPct = budget > 0 ? ((totalCost / budget) * 100).toFixed(1) : null

  const weatherConstraints = constraints
    .filter((c) => c.key === 'weather' || String(c.text || c.label || '').startsWith('天气'))
    .map(splitConstraintText)

  const { cls: vCls, label: vLabel } = verdictStyle(String(verdict.state || ''))
  const origin = facts.origin || ''
  const dest = facts.destination || (Array.isArray(facts.cities) ? facts.cities.join(' / ') : '') || '目的地'
  const daysNum = facts.days || days.length || 0
  const peopleText = facts.people ? `${facts.people} 人同行` : '人数未指定（按 1 人计）'
  const transportText = facts.transport ? TRANSPORT_LABELS[String(facts.transport).toLowerCase()] || facts.transport : ''

  return (
    <div className="plan-sheet">
      <div className="sheet-head">
        <div>
          <div className="sheet-eyebrow">
            {origin ? `${origin} → ` : ''}
            {dest}
            {facts.start_date ? ` · ${facts.start_date}` : ''}
            {daysNum ? ` · ${daysNum} DAYS` : ''}
          </div>
          <div className="sheet-title">
            {dest} {daysNum ? `${daysNum} 天` : ''}
            {plan.with_gear === false ? '出行方案' : '出行与装备方案'}
          </div>
          <div className="sheet-sub">
            {peopleText}
            {transportText ? ` · 交通：${transportText}` : ''}
            {facts.lodging_budget ? ` · 住宿每晚 ≤¥${facts.lodging_budget}` : ''}
          </div>
        </div>
        <span className={`status-pill ${vCls}`}>
          <span className="s-dot" />
          {vLabel}
        </span>
      </div>

      {/* 4 列等宽数字指标带 */}
      <div className="metric-band">
        <div className="metric-cell">
          <div className="metric-k">总费用占用</div>
          <div className="metric-v">¥{Math.round(totalCost).toLocaleString()}</div>
          <div className="metric-s">
            {budget > 0 ? `预算 ¥${budget.toLocaleString()} · 已用 ${usedPct}%` : '未设总预算'}
          </div>
        </div>
        <div className="metric-cell">
          <div className="metric-k">行程端花费</div>
          <div className="metric-v">¥{Math.round(tripCost).toLocaleString()}</div>
          <div className="metric-s">
            {facts.trip_cap
              ? `额度 ¥${Number(facts.trip_cap).toLocaleString()}`
              : intercityCost > 0
                ? `含城际估算 ¥${Math.round(intercityCost)}`
                : '含大交通与住宿估算'}
          </div>
        </div>
        <div className="metric-cell">
          <div className="metric-k">商品 / 装备端</div>
          <div className="metric-v">¥{Math.round(gearCost).toLocaleString()}</div>
          <div className="metric-s">
            {products.length > 0 ? `${products.length} 件待购商品` : gear.length > 0 ? `${gear.length} 项装备` : '无装备采购'}
          </div>
        </div>
        <div className="metric-cell">
          <div className="metric-k">{remain !== null && remain < 0 ? '预算缺口' : '可用结余'}</div>
          <div
            className="metric-v"
            style={{
              color: remain !== null && remain < 0 ? 'var(--danger-text)' : 'var(--text-primary)',
            }}
          >
            {remain === null ? '—' : `${remain < 0 ? '-' : ''}¥${Math.abs(Math.round(remain)).toLocaleString()}`}
          </div>
          <div className="metric-s">{issues.length > 0 ? `发现 ${issues.length} 条硬/软冲突` : '0 条硬约束违反'}</div>
        </div>
      </div>

      {/* 预算双段细条 + 实时天气摘要 */}
      {(budget > 0 || weatherConstraints.length > 0) && (
        <div className="meta-strip">
          <div className="meta-left">
            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 'var(--text-2xs)', color: 'var(--text-secondary)' }}>
              <span>
                预算结构：行程 {tripPctOfBudget.toFixed(0)}% + 商品 {gearPctOfBudget.toFixed(0)}%
              </span>
              <span className="mono">{usedPct ? `已用 ${usedPct}%` : ''}</span>
            </div>
            <div className="thin-bar">
              <div className="thin-bar-a" style={{ width: `${tripPctOfBudget}%` }} />
              <div className="thin-bar-b" style={{ width: `${gearPctOfBudget}%` }} />
            </div>
          </div>
          <div className="meta-right">
            {weatherConstraints.slice(0, 3).map((wc, i) => (
              <div className="wx-cell" key={i}>
                <span style={{ color: 'var(--text-muted)' }}>{wc.label.replace(/^天气[（(]?|[）)]$/g, '')}</span>
                <strong>{wc.value}</strong>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 分区 Tab（含第 4 个主 Tab：全链路留痕） */}
      <div className="sheet-tabs">
        <div className="tab-group">
          <button type="button" className={`tab-btn ${tab === 'itin' ? 'is-active' : ''}`} onClick={() => setTab('itin')}>
            逐日行程 <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>{days.length}</span>
          </button>
          <button type="button" className={`tab-btn ${tab === 'shop' ? 'is-active' : ''}`} onClick={() => setTab('shop')}>
            装备与选品 <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>{products.length || gear.length}</span>
          </button>
          <button type="button" className={`tab-btn ${tab === 'verify' ? 'is-active' : ''}`} onClick={() => setTab('verify')}>
            约束与校验 <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>{constraints.length}</span>
          </button>
          <button type="button" className={`tab-btn ${tab === 'trace' ? 'is-active' : ''}`} onClick={() => setTab('trace')}>
            全链路留痕 <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>{traceCount}</span>
          </button>
        </div>

        {markdown && (
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setShowMd((v) => !v)}>
            {showMd ? '收起原文' : 'Markdown 原文'}
          </button>
        )}
      </div>

      {/* Tab 1: 逐日行程 */}
      {tab === 'itin' && (
        <div className="sheet-body">
          {days.length > 1 && (
            <div style={{ display: 'flex', gap: 6, marginBottom: 'var(--sp-4)', flexWrap: 'wrap' }}>
              <button
                type="button"
                className={`btn btn-sm ${dayFilter === 'all' ? 'btn-primary' : 'btn-ghost'}`}
                onClick={() => setDayFilter('all')}
              >
                全部 {days.length} 天
              </button>
              {days.map((d, idx) => (
                <button
                  type="button"
                  key={idx}
                  className={`btn btn-sm ${dayFilter === idx ? 'btn-primary' : 'btn-ghost'}`}
                  onClick={() => setDayFilter(idx)}
                >
                  Day {String(d.day || idx + 1).padStart(2, '0')}
                  {d.city ? ` · ${d.city}` : ''}
                </button>
              ))}
            </div>
          )}

          <RouteMap days={days} dayFilter={dayFilter} metrics={itinerary.schedule_metrics} />

          {intercityCost > 0 && (
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                padding: '8px 12px',
                marginBottom: 'var(--sp-4)',
                borderRadius: 'var(--r-sm)',
                background: 'var(--bg-subtle)',
                fontSize: 'var(--text-xs)',
              }}
            >
              <span>城际往返大交通（{transportText || '估算'}）</span>
              <span className="mono" style={{ fontWeight: 600 }}>¥{Math.round(intercityCost).toLocaleString()}</span>
            </div>
          )}

          {days.length === 0 ? (
            <div style={{ fontSize: 'var(--text-sm)', color: 'var(--text-muted)' }}>本方案不含逐日行程条目。</div>
          ) : (
            days.map((d, idx) => {
              if (dayFilter !== 'all' && dayFilter !== idx) return null
              const items: any[] = Array.isArray(d.items) ? d.items : []
              const daySubtotal =
                items.reduce((acc, it) => acc + Number(it.cost || 0), 0) + Number(d.lodging_cost || 0)
              return (
                <div className="day-block" key={idx}>
                  <div className="day-hd">
                    <div>
                      <span className="day-code">DAY {String(d.day || idx + 1).padStart(2, '0')}</span>
                      <strong style={{ fontSize: 'var(--text-sm)' }}>
                        {d.city ? `${d.city} · ` : ''}
                        {d.theme || d.title || `第 ${d.day || idx + 1} 天`}
                      </strong>
                    </div>
                    <span className="mono" style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
                      当日小计 ¥{Math.round(daySubtotal).toLocaleString()}
                    </span>
                  </div>
                  {items.map((it, i) => (
                    <div key={i}>
                      {Number(it.transit_min || 0) > 0 && (
                        <div
                          style={{
                            padding: '2px 0 2px 68px',
                            fontSize: 'var(--text-2xs)',
                            color: 'var(--text-muted)',
                          }}
                        >
                          ↓ 通勤约 {it.transit_min} 分钟
                          {Number(it.transit_km || 0) > 0 ? ` · ${it.transit_km} km` : ''}
                          {it.transit_source ? `（${it.transit_source === 'osrm' ? 'OSRM路网' : '距离估算'}）` : ''}
                        </div>
                      )}
                      <div className="sched-line">
                        <span className="sched-t">{it.time || it.start || '全天'}</span>
                        <span>
                          {it.activity || it.title || it.name}
                          {it.indoor === true && (
                            <span className="mono" style={{ marginLeft: 6, fontSize: 11, color: 'var(--text-muted)' }}>
                              [室内]
                            </span>
                          )}
                          {it.indoor === false && (
                            <span className="mono" style={{ marginLeft: 6, fontSize: 11, color: 'var(--text-muted)' }}>
                              [室外]
                            </span>
                          )}
                          {it.duration_min ? (
                            <span style={{ color: 'var(--text-muted)', marginLeft: 8, fontSize: 'var(--text-xs)' }}>
                              约 {it.duration_min} 分钟
                            </span>
                          ) : null}
                        </span>
                        <span className="sched-p">¥{Math.round(Number(it.cost || 0))}</span>
                      </div>
                    </div>
                  ))}
                  {Number(d.lodging_cost || 0) > 0 && (
                    <div className="sched-line">
                      <span className="sched-t">晚间</span>
                      <span>{d.lodging || '酒店住宿（估算）'}</span>
                      <span className="sched-p">¥{Math.round(Number(d.lodging_cost))}</span>
                    </div>
                  )}
                </div>
              )
            })
          )}
        </div>
      )}

      {/* Tab 2: 装备与三态选品 */}
      {tab === 'shop' && (
        <div className="sheet-body">
          {products.length === 0 && gear.length === 0 ? (
            <div style={{ fontSize: 'var(--text-sm)', color: 'var(--text-muted)' }}>本次规划未包含商品采购项。</div>
          ) : (
            (products.length > 0 ? products : gear).map((item, idx) => {
              const status = String(item.match_status || item.status || 'exact')
              const cls = status === 'exact' ? 'is-ok' : status === 'substitute' ? 'is-warn' : ''
              const label =
                status === 'exact'
                  ? 'exact · 精准命中'
                  : status === 'substitute'
                    ? 'substitute · 近似替代'
                    : status === 'no_match'
                      ? 'no_match · 本店暂无'
                      : status
              return (
                <div className="fulfill-item" key={idx}>
                  <div className="fulfill-top">
                    <div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
                        <span className={`status-pill ${cls}`}>
                          <span className="s-dot" />
                          {label}
                        </span>
                        <span style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>
                          {item.product_name || item.name || item.gear_name || '装备项'}
                          {item.quantity && item.quantity > 1 ? ` ×${item.quantity}` : ''}
                        </span>
                      </div>
                      <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
                        {item.reason || item.note || (item.lead_time_days ? `预计 ${item.lead_time_days} 天达` : '')}
                      </div>
                    </div>
                    <span className="mono" style={{ fontSize: 'var(--text-md)', fontWeight: 600 }}>
                      {item.subtotal || item.price ? `¥${Math.round(Number(item.subtotal || item.price))}` : '—'}
                    </span>
                  </div>
                  {item.difference_note && <div className="fulfill-note is-warn">客观差异：{item.difference_note}</div>}
                  {item.external_advice && <div className="fulfill-note">站外建议：{item.external_advice}</div>}
                </div>
              )
            })
          )}
        </div>
      )}

      {/* Tab 3: 约束与校验（清晰解释每条冲突 + 硬约束 vs 软约束） */}
      {tab === 'verify' && (
        <div className="sheet-body" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-4)' }}>
          <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-secondary)', lineHeight: 1.6 }}>
            本页展示确定性规则引擎对当前方案的逐项核验结果：
            <strong style={{ color: 'var(--text-primary)' }}>蓝点为硬约束</strong>（预算、出发日、交期、物理规格，任一条不满足即判不可行），
            <strong style={{ color: 'var(--text-primary)' }}>灰点为软约束</strong>（天气、AQI、汇率等参考事实）。
          </div>

          {issues.length > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--text-primary)' }}>
                校验发现的冲突与提示（{issues.length}）
              </div>
              {issues.map((iss, idx) => {
                const codeLabel = ISSUE_CODE_LABELS[String(iss.code || '')] || String(iss.code || '约束冲突')
                const detailText = String(iss.constraint || iss.message || iss.description || '')
                const actualLimit =
                  iss.actual != null || iss.limit != null
                    ? `（实际：${iss.actual ?? '—'} / 要求：${iss.limit ?? '—'}）`
                    : ''
                return (
                  <div
                    key={idx}
                    className={`fulfill-note ${iss.severity === 'critical' ? 'is-warn' : ''}`}
                    style={{ marginTop: 0 }}
                  >
                    <div>
                      <strong>
                        [{iss.severity === 'critical' ? '阻断' : '提示'}] {codeLabel}
                      </strong>
                      {detailText ? `：${detailText}` : ''}
                      {actualLimit}
                    </div>
                    {iss.hint && (
                      <div style={{ marginTop: 4, color: 'var(--text-secondary)' }}>建议出路：{String(iss.hint)}</div>
                    )}
                  </div>
                )
              })}
            </div>
          )}

          {alternatives.length > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <div style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--text-primary)' }}>
                可执行替代方案
              </div>
              {alternatives.map((alt, i) => (
                <div className="fulfill-note" key={i} style={{ marginTop: 0 }}>
                  {typeof alt === 'string' ? alt : String(alt.label || alt.title || alt.description || JSON.stringify(alt))}
                </div>
              ))}
            </div>
          )}

          <div className="rule-table">
            {constraints.map((c, idx) => {
              const { label, value } = splitConstraintText(c)
              return (
                <div className="rule-row" key={idx}>
                  <div style={{ minWidth: 0 }}>
                    <div style={{ fontSize: 'var(--text-sm)', fontWeight: 500 }}>{label}</div>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>{value}</div>
                  </div>
                  <span className={`status-pill ${c.hard ? 'is-ok' : ''}`}>
                    <span className="s-dot" />
                    {c.hard ? '硬约束' : '软约束'} · {c.source || '规则'}
                  </span>
                </div>
              )
            })}
          </div>
        </div>
      )}

      {/* Tab 4: 全链路留痕（选品拆词 / 双路召回 / RRF 加权 / Rerank / RAG / SQL 完整呈现） */}
      {tab === 'trace' && (
        <div className="sheet-body">
          <TracePanel events={events} />
        </div>
      )}

      {showMd && markdown && (
        <div
          style={{
            borderTop: '1px solid var(--border-hairline)',
            padding: 'var(--sp-4) var(--sp-6)',
            background: 'var(--bg-code)',
            fontFamily: 'var(--font-mono)',
            fontSize: 'var(--text-xs)',
            whiteSpace: 'pre-wrap',
            color: 'var(--text-secondary)',
          }}
        >
          {markdown}
        </div>
      )}
    </div>
  )
}
