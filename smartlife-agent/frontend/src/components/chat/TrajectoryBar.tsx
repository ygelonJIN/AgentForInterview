import { useEffect, useState } from 'react'
import type { StreamEvent } from '../../api/client'
import { statusMeta, stripEmoji } from './TracePanel'

interface Props {
  events: StreamEvent[]
  defaultOpen?: boolean
  status?: 'running' | 'waiting' | 'done'
}

interface MergedRow {
  key: string
  node: string
  summary: string
  rawStatus: string
}

const NODE_LABELS: Record<string, string> = {
  classify: '语义分诊',
  agent_route: '路由决策',
  derive: '槽位派生',
  clarify: '信息澄清',
  budget_split: '预算切分',
  plan: '行程规划',
  gear: '装备需求',
  owned: '已有核对',
  shop: '统一选品',
  verify: '硬约束校验',
  repair: '自动修复',
  finalize: '结果整理',
  external_facts: '外部事实',
  plan_budget_control: '行程预算',
  owned_audit: '已有核对',
  selection_planner: '选品 ① 拆词',
  selection_recall: '选品 ② 双路召回',
  selection_rerank: '选品 ③ RRF 精排',
  selection_judge: '选品 ④ 三态终审',
  verify_audit: '硬约束校验',
  budget_optimize: '预算优化',
  nl2sql: 'SQL 查询',
  rag: '文本 RAG',
}

function mergeTimeline(events: StreamEvent[], turnStatus: 'running' | 'waiting' | 'done'): MergedRow[] {
  const rows: MergedRow[] = []
  const stepIndex = new Map<string, number>()

  for (const ev of events) {
    const d = ev.data || {}
    if (ev.event === 'classify') {
      const intent = d.primary_intent || d.intent || 'general'
      const trigger = d.commerce_trigger ? ` · 商品触发=${d.commerce_trigger}` : ''
      const conf = typeof d.confidence === 'number' ? ` · 置信度 ${d.confidence.toFixed(2)}` : ''
      const row: MergedRow = {
        key: 'classify',
        node: '语义分诊',
        summary: stripEmoji(`意图 ${intent}${trigger}${conf}${d.trigger_reason ? `（${d.trigger_reason}）` : ''}`),
        rawStatus: 'completed',
      }
      if (stepIndex.has('step:classify')) {
        rows[stepIndex.get('step:classify')!] = row
      } else {
        stepIndex.set('step:classify', rows.length)
        rows.push(row)
      }
      continue
    }

    if (ev.event === 'step') {
      const rawStep = String(ev.step || d.step || 'step')
      const key = `step:${rawStep}`
      const row: MergedRow = {
        key,
        node: NODE_LABELS[rawStep] || rawStep,
        summary: stripEmoji(String(d.description || d.title || d.name || '阶段更新')),
        rawStatus: String(d.status || 'completed'),
      }
      // 同阶段事件原地更新（active -> completed / waiting），不重复堆叠
      if (stepIndex.has(key)) {
        rows[stepIndex.get(key)!] = row
      } else {
        stepIndex.set(key, rows.length)
        rows.push(row)
      }
      continue
    }

    if (ev.event === 'tool_call') {
      const name = String(d.tool || d.name || ev.step || 'tool')
      const label = NODE_LABELS[name] || name
      const detail = stripEmoji(String(d.summary || d.output || d.tool_output || d.message || d.query || ''))
      rows.push({
        key: `tool:${name}:${rows.length}`,
        node: label,
        summary: detail || `${label} 已完成`,
        rawStatus: String(d.status || 'completed'),
      })
      continue
    }

    if (ev.event === 'error') {
      rows.push({
        key: `err:${rows.length}`,
        node: '异常',
        summary: stripEmoji(String(d.message || '执行异常')),
        rawStatus: 'error',
      })
    }
  }

  // 非运行态时，把残留的早期 active 状态统一收口为 completed
  if (turnStatus !== 'running') {
    for (const r of rows) {
      if (r.rawStatus === 'active' || r.rawStatus === 'running') {
        r.rawStatus = 'completed'
      }
    }
  }

  return rows
}

function latestLiveAction(events: StreamEvent[]): string {
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i]
    const d = ev.data || {}
    if (ev.event === 'thinking' && (d.message || d.content || d.text)) {
      return stripEmoji(String(d.message || d.content || d.text))
    }
    if (ev.event === 'step' && (d.description || d.title)) {
      return stripEmoji(String(d.description || d.title))
    }
    if (ev.event === 'tool_call' && (d.summary || d.output || d.tool || d.name)) {
      const label = NODE_LABELS[String(d.tool || d.name || '')] || String(d.tool || d.name || '')
      return stripEmoji(String(d.summary || d.output || `正在执行 ${label}…`))
    }
  }
  return '正在分析意图并调度执行…'
}

export function TrajectoryBar({ events, defaultOpen = false, status = 'done' }: Props) {
  const [open, setOpen] = useState(defaultOpen)
  const [elapsed, setElapsed] = useState(0)

  useEffect(() => {
    if (status !== 'running') return
    const start = Date.now()
    const timer = setInterval(() => {
      setElapsed((Date.now() - start) / 1000)
    }, 100)
    return () => clearInterval(timer)
  }, [status])

  const rows = mergeTimeline(events, status)
  if (rows.length === 0 && status !== 'running') return null

  const liveText = status === 'running' ? latestLiveAction(events) : `运行过程 · ${rows.length} 个阶段留痕`
  const pillClass = status === 'waiting' ? 'is-warn' : status === 'done' ? 'is-ok' : ''
  const pillText = status === 'waiting' ? '待确认' : status === 'running' ? '运行中' : '已完成'

  return (
    <div className={`traj ${open ? 'is-open' : ''} ${status === 'running' ? 'is-running' : ''}`}>
      <button type="button" className="traj-hd" onClick={() => setOpen((v) => !v)}>
        <span style={{ display: 'flex', alignItems: 'center', gap: 8, textAlign: 'left', flex: 1 }}>
          {status === 'running' ? (
            <span className="status-pill is-ok">
              <span className="pulse-dot" />
              {pillText}
            </span>
          ) : (
            <span className={`status-pill ${pillClass}`}>
              <span className="s-dot" />
              {pillText}
            </span>
          )}
          <span
            style={{
              color: status === 'running' ? 'var(--text-primary)' : 'var(--text-secondary)',
              fontWeight: status === 'running' ? 500 : 400,
              lineHeight: 1.5,
            }}
          >
            {liveText}
          </span>
        </span>
        <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)', flexShrink: 0 }}>
          {status === 'running' ? `${elapsed.toFixed(1)}s · ` : ''}
          {open ? '收起' : '展开'}
        </span>
      </button>

      {open && rows.length > 0 && (
        <div className="traj-bd">
          {rows.map((r) => {
            const sm = statusMeta(r.rawStatus)
            return (
              <div className="traj-line" key={r.key}>
                <span className="traj-node">{r.node}</span>
                <span style={{ lineHeight: 1.5 }}>{r.summary}</span>
                <span className={`trace-status ${sm.cls}`} style={{ textAlign: 'right' }}>
                  {sm.label}
                </span>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
