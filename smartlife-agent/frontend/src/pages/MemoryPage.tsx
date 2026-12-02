import { useEffect, useState } from 'react'
import { apiFetch } from '../api/client'

interface MemoryItem {
  id: string
  type: 'preference' | 'event' | string
  content: string
  category?: string
  created_at?: string
  vector_synced?: boolean
}

type MemTab = 'all' | 'preference' | 'event' | 'pref_md' | 'event_md'

export function MemoryPage({ onToast }: { onToast: (msg: string) => void }) {
  const [memories, setMemories] = useState<MemoryItem[]>([])
  const [prefMd, setPrefMd] = useState('')
  const [eventMd, setEventMd] = useState('')
  const [tab, setTab] = useState<MemTab>('all')
  const [q, setQ] = useState('')
  const [loading, setLoading] = useState(false)

  const load = () => {
    setLoading(true)
    apiFetch('/v1/memories')
      .then((res) => {
        setMemories(res.memories || [])
        setPrefMd(String(res.preferences_md || ''))
        setEventMd(String(res.events_md || ''))
      })
      .catch((e) => onToast(e?.message || '加载记忆失败'))
      .finally(() => setLoading(false))
  }

  useEffect(load, [onToast])

  const handleDelete = async (id: string) => {
    try {
      await apiFetch(`/v1/memories/${encodeURIComponent(id)}`, { method: 'DELETE' })
      setMemories((prev) => prev.filter((m) => m.id !== id))
      onToast('已从 MD 与向量库删除')
    } catch (e: any) {
      onToast(e?.message || '删除失败')
    }
  }

  const prefCount = memories.filter((m) => m.type === 'preference').length
  const eventCount = memories.filter((m) => m.type === 'event').length

  const filtered = memories.filter((m) => {
    if (tab === 'preference' && m.type !== 'preference') return false
    if (tab === 'event' && m.type !== 'event') return false
    if (!q.trim()) return true
    return m.content.includes(q.trim()) || String(m.category || '').includes(q.trim())
  })

  return (
    <section className="viewport">
      <div className="page-wrap" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-4)' }}>
        {/* 顶部分类统计与视图切换 */}
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <div className="seg">
            <button type="button" className={`seg-btn ${tab === 'all' ? 'is-active' : ''}`} onClick={() => setTab('all')}>
              全部 ({memories.length})
            </button>
            <button
              type="button"
              className={`seg-btn ${tab === 'preference' ? 'is-active' : ''}`}
              onClick={() => setTab('preference')}
            >
              个人偏好 ({prefCount})
            </button>
            <button
              type="button"
              className={`seg-btn ${tab === 'event' ? 'is-active' : ''}`}
              onClick={() => setTab('event')}
            >
              历史事件 ({eventCount})
            </button>
            <button
              type="button"
              className={`seg-btn ${tab === 'pref_md' ? 'is-active' : ''}`}
              onClick={() => setTab('pref_md')}
            >
              偏好 MD 原文
            </button>
            <button
              type="button"
              className={`seg-btn ${tab === 'event_md' ? 'is-active' : ''}`}
              onClick={() => setTab('event_md')}
            >
              事件 MD 原文
            </button>
          </div>

          {tab !== 'pref_md' && tab !== 'event_md' && (
            <input
              className="input-ctrl"
              style={{ height: 'var(--h-sm)', width: 220, fontSize: 12 }}
              placeholder="搜索记忆内容或分类…"
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
          )}
        </div>

        {/* 列表视图或 MD 原文视图 */}
        {tab === 'pref_md' || tab === 'event_md' ? (
          <div className="panel-box">
            <div className="panel-hd">
              <span>{tab === 'pref_md' ? 'preferences.md（个人偏好原文）' : 'events.md（历史事件原文）'}</span>
              <span className="mono" style={{ color: 'var(--text-muted)' }}>
                只读预览
              </span>
            </div>
            <pre
              style={{
                padding: 'var(--sp-5)',
                fontFamily: 'var(--font-mono)',
                fontSize: 'var(--text-xs)',
                color: 'var(--text-secondary)',
                whiteSpace: 'pre-wrap',
                lineHeight: 1.7,
              }}
            >
              {(tab === 'pref_md' ? prefMd : eventMd) || '当前文档为空。'}
            </pre>
          </div>
        ) : (
          <div className="panel-box">
            <div className="panel-hd">
              <span>
                {tab === 'all' ? '全部长期记忆' : tab === 'preference' ? '个人偏好（Preferences）' : '历史事件（Events）'}
              </span>
              <span className="mono" style={{ color: 'var(--text-muted)' }}>
                MD + 向量双存
              </span>
            </div>

            {loading ? (
              <div style={{ padding: 28, textAlign: 'center', color: 'var(--text-muted)', fontSize: 'var(--text-sm)' }}>
                正在读取记忆库…
              </div>
            ) : filtered.length === 0 ? (
              <div style={{ padding: 28, textAlign: 'center', color: 'var(--text-muted)', fontSize: 'var(--text-sm)' }}>
                当前分类下暂无长期记忆。在对话结束后点击「提取记忆」即可按需确认写入。
              </div>
            ) : (
              filtered.map((m) => (
                <div className="list-row" key={m.id}>
                  <div style={{ minWidth: 0 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span className={`status-pill ${m.type === 'preference' ? 'is-ok' : ''}`}>
                        <span className="s-dot" />
                        {m.type === 'preference' ? '偏好' : '事件'}
                      </span>
                      <span style={{ fontSize: 'var(--text-sm)' }}>{m.content}</span>
                    </div>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)', marginTop: 4 }}>
                      分类：{m.category || 'general'} {m.created_at ? `· ${m.created_at}` : ''}
                    </div>
                  </div>
                  <button type="button" className="btn btn-sm btn-ghost" onClick={() => handleDelete(m.id)}>
                    删除
                  </button>
                </div>
              ))
            )}
          </div>
        )}
      </div>
    </section>
  )
}
