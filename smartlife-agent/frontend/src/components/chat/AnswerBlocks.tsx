interface Block {
  type: string
  title?: string
  content?: string
  text?: string
  items?: any[]
  rows?: any[]
  columns?: string[]
}

export function AnswerBlocks({ blocks }: { blocks: Block[] }) {
  if (!Array.isArray(blocks) || blocks.length === 0) return null

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-4)' }}>
      {blocks.map((block, idx) => {
        if (block.type === 'text' || block.type === 'lead') {
          const txt = block.content || block.text || ''
          if (!txt) return null
          return (
            <div
              key={idx}
              style={{
                fontSize: block.type === 'lead' ? 'var(--text-md)' : 'var(--text-base)',
                color: 'var(--text-primary)',
                whiteSpace: 'pre-wrap',
              }}
            >
              {txt}
            </div>
          )
        }

        if (block.type === 'stats' && Array.isArray(block.items)) {
          return (
            <div className="plan-sheet" key={idx}>
              <div className="metric-band" style={{ borderBottom: 'none' }}>
                {block.items.slice(0, 4).map((st: any, i: number) => (
                  <div className="metric-cell" key={i}>
                    <div className="metric-k">{st.label}</div>
                    <div className="metric-v">{st.value}</div>
                    {st.sub && <div className="metric-s">{st.sub}</div>}
                  </div>
                ))}
              </div>
            </div>
          )
        }

        if (block.type === 'cards' && Array.isArray(block.items)) {
          return (
            <div className="plan-sheet" key={idx}>
              {block.title && (
                <div className="panel-hd">
                  <span>{block.title}</span>
                  <span className="mono" style={{ color: 'var(--text-muted)' }}>
                    {block.items.length} 项
                  </span>
                </div>
              )}
              <div className="sheet-body">
                {block.items.map((item: any, i: number) => {
                  const status = String(item.match_status || item.status || '')
                  const pillCls = status === 'exact' ? 'is-ok' : status === 'substitute' ? 'is-warn' : ''
                  const pillLabel =
                    status === 'exact'
                      ? 'exact · 精准命中'
                      : status === 'substitute'
                        ? 'substitute · 近似替代'
                        : status === 'no_match'
                          ? 'no_match · 本店暂无'
                          : ''
                  return (
                    <div className="fulfill-item" key={i}>
                      <div className="fulfill-top">
                        <div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
                            {pillLabel && (
                              <span className={`status-pill ${pillCls}`}>
                                <span className="s-dot" />
                                {pillLabel}
                              </span>
                            )}
                            <span style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>
                              {item.title || item.name || item.need_name || '推荐项'}
                            </span>
                          </div>
                          {(item.subtitle || item.meta || item.reason) && (
                            <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
                              {item.subtitle || item.meta || item.reason}
                            </div>
                          )}
                        </div>
                        {item.price !== undefined && item.price !== null && (
                          <div className="mono" style={{ fontSize: 'var(--text-md)', fontWeight: 600 }}>
                            {typeof item.price === 'number' ? `¥${item.price}` : item.price}
                          </div>
                        )}
                      </div>
                      {item.difference_note && (
                        <div className="fulfill-note is-warn">客观差异：{item.difference_note}</div>
                      )}
                      {item.external_advice && (
                        <div className="fulfill-note">站外建议：{item.external_advice}</div>
                      )}
                    </div>
                  )
                })}
              </div>
            </div>
          )
        }

        if (block.type === 'table' && Array.isArray(block.rows)) {
          const cols = block.columns || (block.rows[0] ? Object.keys(block.rows[0]) : [])
          return (
            <div className="panel-box" key={idx}>
              {block.title && <div className="panel-hd">{block.title}</div>}
              <div style={{ overflowX: 'auto' }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 'var(--text-xs)' }}>
                  <thead>
                    <tr style={{ background: 'var(--bg-sidebar)', borderBottom: '1px solid var(--border-hairline)' }}>
                      {cols.map((c) => (
                        <th key={c} style={{ padding: '8px 12px', textAlign: 'left', color: 'var(--text-muted)', fontWeight: 600 }}>
                          {c}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {block.rows.map((r: any, rIdx: number) => (
                      <tr key={rIdx} style={{ borderBottom: '1px solid var(--border-hairline)' }}>
                        {cols.map((c) => (
                          <td key={c} style={{ padding: '8px 12px', color: 'var(--text-primary)' }}>
                            {Array.isArray(r) ? r[cols.indexOf(c)] : String(r[c] ?? '—')}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )
        }

        return null
      })}
    </div>
  )
}
