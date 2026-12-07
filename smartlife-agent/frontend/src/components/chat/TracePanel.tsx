import type { StreamEvent } from '../../api/client'

export function stripEmoji(text: string): string {
  return String(text || '')
    .replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}]/gu, '')
    .replace(/\s{2,}/g, ' ')
    .trim()
}

const STATUS_STYLE: Record<string, { label: string; cls: string }> = {
  active: { label: '进行中', cls: 'st-active' },
  running: { label: '进行中', cls: 'st-active' },
  waiting: { label: '待确认', cls: 'st-waiting' },
  completed: { label: '已完成', cls: 'st-done' },
  ok: { label: '已完成', cls: 'st-done' },
  error: { label: '异常', cls: 'st-error' },
  failed: { label: '异常', cls: 'st-error' },
}

export function statusMeta(raw?: string) {
  const k = String(raw || '').toLowerCase()
  return STATUS_STYLE[k] || { label: raw || '已记录', cls: 'st-done' }
}

const MATCH_CN: Record<string, string> = {
  exact: '精准命中',
  substitute: '近似替代',
  no_match: '本店暂无',
}

function renderTraceCard(ev: StreamEvent, idx: number) {
  const d = ev.data || {}
  const st = statusMeta(d.status || (ev.event === 'error' ? 'error' : 'completed'))

  if (ev.event === 'classify') {
    const hits = d.keyword_hits && typeof d.keyword_hits === 'object' ? Object.entries(d.keyword_hits) : []
    return (
      <div className="trace-card" key={`cl-${idx}`}>
        <div className="trace-card-hd">
          <span className="trace-card-title">意图分诊与检索策略</span>
          <span className={`trace-status ${st.cls}`}>{String(d.method || 'llm')}</span>
        </div>
        <div className="trace-card-body">
          <div>
            主意图：<strong>{String(d.primary_intent || d.intent || 'general')}</strong>
            {d.sub_intent ? ` · 子意图：${d.sub_intent}` : ''}
            {d.retrieval ? ` · 检索通路：${d.retrieval}` : ''}
            {typeof d.confidence === 'number' ? ` · 置信度：${d.confidence.toFixed(2)}` : ''}
          </div>
          {d.commerce_trigger && (
            <div>
              商品触发：<strong>{String(d.commerce_trigger)}</strong>
              {d.trigger_reason ? `（${stripEmoji(String(d.trigger_reason))}）` : ''}
            </div>
          )}
          {hits.length > 0 && (
            <div style={{ color: 'var(--text-muted)' }}>
              命中参考词：{hits.map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join('/') : String(v)}`).join('；')}
            </div>
          )}
        </div>
      </div>
    )
  }

  if (ev.event === 'tool_call') {
    const tn = String(d.tool || d.name || ev.step || 'tool')
    const out = stripEmoji(String(d.output || d.tool_output || d.summary || d.message || ''))
    const ms = d.duration_ms ? `${Math.round(Number(d.duration_ms))}ms` : ''

    if (tn === 'agent_negotiation' || tn === 'local_edit' || tn === 'explore_destinations') {
      const titleMap: Record<string, string> = {
        agent_negotiation: '双 Agent 统一代价协商（Travel × Commerce）',
        local_edit: '局部 Diff 修订（仅改目标天，锁定其余天）',
        explore_destinations: '探索模式 · 全球候选目的地推荐（0-Key 实时天气）',
      }
      const rows: any[] = Array.isArray(d.rows) ? d.rows : []
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">{titleMap[tn]}</span>
            <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
          </div>
          <div className="trace-card-body">
            {out && <div>{out}</div>}
            {rows.length > 0 && (
              <ul className="trace-ul">
                {rows.map((r, i) => (
                  <li key={i}>{stripEmoji(String(r))}</li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )
    }

    if (tn === 'agent_route') {
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">Agent 路由与数据通路决策</span>
            <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
          </div>
          <div className="trace-card-body">
            <div>分派目标：<strong>{String(d.target || '—')}</strong></div>
            <div>数据通路：{String(d.data_path || '—')}</div>
            {d.trigger && (
              <div>
                商品触发：{String(d.trigger)}
                {d.trigger_reason ? `（${stripEmoji(String(d.trigger_reason))}）` : ''}
              </div>
            )}
          </div>
        </div>
      )
    }

    if (tn === 'selection_planner') {
      const rows: any[] = Array.isArray(d.rows) ? d.rows : []
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">选品 ① · Query Planner 需求拆解与物理翻译</span>
            <span className={`trace-status ${st.cls}`}>{ms || `${rows.length} 项`}</span>
          </div>
          <div className="trace-card-body">
            {out && <div>{out}</div>}
            {rows.length > 0 && (
              <ul className="trace-ul">
                {rows.map((r, i) => {
                  const eq = Array.isArray(r.exact_queries) ? r.exact_queries.join(' / ') : ''
                  const rq = Array.isArray(r.relaxed_queries) ? r.relaxed_queries.join(' / ') : ''
                  const specs = r.must_specs && typeof r.must_specs === 'object' ? Object.entries(r.must_specs) : []
                  return (
                    <li key={i}>
                      <strong>{String(r.need_name || '')}</strong>
                      {r.audience ? `（人群：${r.audience}）` : ''}
                      <div className="trace-sub">
                        精确检索词：{eq || '—'}
                        {rq ? ` ｜ 放宽词：${rq}` : ''}
                        {' ｜ '}物理红线：
                        {specs.length > 0 ? specs.map(([k, v]) => `${k}=${v}`).join(', ') : '无'}
                      </div>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </div>
      )
    }

    if (tn === 'selection_recall') {
      const rows: any[] = Array.isArray(d.rows) ? d.rows : []
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">选品 ② · 双路混合召回（ChromaDB 向量 + SQLite FTS5 + SQL 硬过滤）</span>
            <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
          </div>
          <div className="trace-card-body">
            {out && <div>{out}</div>}
            {rows.length > 0 && (
              <ul className="trace-ul">
                {rows.map((r, i) => (
                  <li key={i}>
                    <strong>{String(r.need_name || '')}</strong>：向量召回{' '}
                    <span className="mono">{Number(r.vec_count || 0)}</span> 条 + SQLite FTS5 召回{' '}
                    <span className="mono">{Number(r.fts_count || 0)}</span> 条
                    {r.relaxed ? '（已触发放宽词补捞）' : ''}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )
    }

    if (tn === 'selection_rerank') {
      const rows: any[] = Array.isArray(d.rows) ? d.rows : []
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">选品 ③ · RRF 加权融合与 Cross-Encoder 精排</span>
            <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
          </div>
          <div className="trace-card-body">
            <div className="mono" style={{ fontSize: 11, color: 'var(--text-secondary)' }}>
              加权公式：{String(d.rrf_weights || 'RRF = 1/(60+rank_vec) + 1/(60+rank_fts)')}
            </div>
            {rows.length > 0 && (
              <ul className="trace-ul">
                {rows.map((r, i) => {
                  const cands: any[] = Array.isArray(r.top_candidates) ? r.top_candidates : []
                  return (
                    <li key={i}>
                      <strong>{String(r.need_name || '')}</strong>
                      {cands.map((c, j) => {
                        const bits: string[] = []
                        if (c.vector_score != null) bits.push(`向量 ${c.vector_score}`)
                        if (c.fts_rank != null) bits.push(`FTS #${c.fts_rank}`)
                        if (c.rrf_score != null) bits.push(`RRF ${c.rrf_score}`)
                        if (c.rerank_score != null) bits.push(`Rerank ${c.rerank_score}`)
                        return (
                          <div className="trace-sub" key={j}>
                            #{j + 1} {String(c.name || '')}
                            {bits.length > 0 ? `（${bits.join(' · ')}）` : ''}
                          </div>
                        )
                      })}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </div>
      )
    }

    if (tn === 'selection_judge') {
      const rows: any[] = Array.isArray(d.rows) ? d.rows : []
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">选品 ④ · 大模型三态终审</span>
            <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
          </div>
          <div className="trace-card-body">
            {out && <div>{out}</div>}
            {rows.length > 0 && (
              <ul className="trace-ul">
                {rows.map((r, i) => (
                  <li key={i}>
                    <strong>{String(r.need_name || '')}</strong> [{MATCH_CN[String(r.match_status || '')] || String(r.match_status || '')}] →{' '}
                    <strong>{String(r.selected_name || '无匹配')}</strong>
                    {r.reason && <div className="trace-sub">终审依据：{stripEmoji(String(r.reason))}</div>}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )
    }

    if (tn === 'external_facts' || tn === 'owned_audit' || tn === 'verify_audit' || tn === 'budget_optimize' || tn === 'plan_budget_control') {
      const TITLES: Record<string, string> = {
        external_facts: '外部实时事实拉取（天气 / AQI / 汇率 / 假日 / 时差）',
        owned_audit: '已有物品三源核对（对话 + 长期记忆 + 历史订单）',
        verify_audit: '确定性硬约束与槽位红线核验',
        budget_optimize: d.mode === 'upgrade' ? '预算余额自动升级' : '预算超支自动修复',
        plan_budget_control: '行程估算与预算 / 时长硬上限控制',
      }
      const listItems: any[] = Array.isArray(d.rows)
        ? d.rows
        : Array.isArray(d.items)
          ? d.items
          : Array.isArray(d.issues)
            ? d.issues
            : []
      return (
        <div className="trace-card" key={`tc-${idx}`}>
          <div className="trace-card-hd">
            <span className="trace-card-title">{TITLES[tn]}</span>
            <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
          </div>
          <div className="trace-card-body">
            {out && <div>{out}</div>}
            {tn === 'plan_budget_control' && (
              <div>
                城际估算 ¥{Math.round(Number(d.intercity || 0))} · 住宿估算 ¥{Math.round(Number(d.lodging || 0))} · 地面活动 ¥
                {Math.round(Number(d.ground || 0))}
                {d.trimmed
                  ? ` ｜ 硬上限裁减 ${Number(d.trimmed_count || 0)} 项（省 ¥${Math.round(Number(d.trimmed_saved || 0))}）`
                  : ' ｜ 未超硬上限，无需裁减'}
              </div>
            )}
            {Array.isArray(d.checked) && d.checked.length > 0 && (
              <div className="trace-sub">核验维度：{d.checked.join(' · ')}</div>
            )}
            {listItems.length > 0 && (
              <ul className="trace-ul">
                {listItems.map((item, i) => (
                  <li key={i}>{stripEmoji(typeof item === 'string' ? item : JSON.stringify(item))}</li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )
    }

    return (
      <div className="trace-card" key={`tc-${idx}`}>
        <div className="trace-card-hd">
          <span className="trace-card-title">工具调用：{tn}</span>
          <span className={`trace-status ${st.cls}`}>{ms || st.label}</span>
        </div>
        <div className="trace-card-body">
          {d.query && <div>查询：{stripEmoji(String(d.query))}</div>}
          {d.sql && <div className="mono" style={{ fontSize: 11 }}>SQL: {String(d.sql)}</div>}
          {out && <div>{out}</div>}
        </div>
      </div>
    )
  }

  if (ev.event === 'step') {
    return (
      <div className="trace-card" key={`st-${idx}`}>
        <div className="trace-card-hd">
          <span className="trace-card-title">阶段 · {String(ev.step || d.step || 'step')}</span>
          <span className={`trace-status ${st.cls}`}>{st.label}</span>
        </div>
        <div className="trace-card-body">{stripEmoji(String(d.description || d.title || d.name || ''))}</div>
      </div>
    )
  }

  if (ev.event === 'error') {
    return (
      <div className="trace-card" key={`er-${idx}`}>
        <div className="trace-card-hd">
          <span className="trace-card-title">执行异常</span>
          <span className="trace-status st-error">异常</span>
        </div>
        <div className="trace-card-body">{stripEmoji(String(d.message || '未知错误'))}</div>
      </div>
    )
  }

  return null
}

export function TracePanel({ events }: { events: StreamEvent[] }) {
  const list = events.filter((e) => ['classify', 'tool_call', 'step', 'error'].includes(e.event))
  if (list.length === 0) {
    return <div style={{ fontSize: 'var(--text-sm)', color: 'var(--text-muted)' }}>本轮暂无过程留痕记录。</div>
  }
  return <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}>{list.map(renderTraceCard)}</div>
}
