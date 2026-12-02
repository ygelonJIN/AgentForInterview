import { useEffect, useRef, useState } from 'react'
import { apiFetch, streamSSE, type StreamEvent } from '../../api/client'
import { AnswerBlocks } from './AnswerBlocks'
import { ClarifyPanel } from './ClarifyPanel'
import { PlanSheet } from './PlanSheet'
import { TrajectoryBar } from './TrajectoryBar'

export interface ChatTurn {
  id: string
  role: 'user' | 'assistant'
  content: string
  events?: StreamEvent[]
  planResult?: Record<string, any> | null
  answerBlocks?: any[]
  interrupt?: Record<string, any> | null
  streaming?: boolean
}

interface Props {
  sessionId: string
  onSessionUpdated: () => void
  onToast: (msg: string) => void
  draftPrompt?: string
  onConsumeDraft?: () => void
}

function parseStoredTurn(msg: any): ChatTurn {
  const events: StreamEvent[] = Array.isArray(msg?.metadata?.process_events)
    ? msg.metadata.process_events
    : []
  const planEv = [...events].reverse().find((e) => e.event === 'plan_result')
  const blocksEv = [...events].reverse().find((e) => e.event === 'answer_blocks')
  return {
    id: String(msg.id || Math.random()),
    role: msg.role === 'user' ? 'user' : 'assistant',
    content: String(msg.content || ''),
    events,
    planResult: planEv ? planEv.data : null,
    answerBlocks: blocksEv && Array.isArray(blocksEv.data?.blocks) ? blocksEv.data.blocks : [],
    interrupt: null,
  }
}

export function ChatPage({
  sessionId,
  onSessionUpdated,
  onToast,
  draftPrompt,
  onConsumeDraft,
}: Props) {
  const [turns, setTurns] = useState<ChatTurn[]>([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [pendingMemCount, setPendingMemCount] = useState(0)
  const [memModalOpen, setMemModalOpen] = useState(false)
  const [memCandidates, setMemCandidates] = useState<any[]>([])
  const [savedIds, setSavedIds] = useState<Record<number, string>>({})
  const [extracting, setExtracting] = useState(false)
  const scrollRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (draftPrompt) {
      setInput(draftPrompt)
      onConsumeDraft?.()
    }
  }, [draftPrompt, onConsumeDraft])

  useEffect(() => {
    let active = true
    apiFetch(`/v1/conversations/${encodeURIComponent(sessionId)}/messages`)
      .then((res) => {
        if (!active) return
        setTurns((res.messages || []).map(parseStoredTurn))
        setPendingMemCount(Number(res.pending_memory_messages || 0))
      })
      .catch(() => {
        if (active) setTurns([])
      })
    return () => {
      active = false
    }
  }, [sessionId])

  useEffect(() => {
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [turns])

  const runStream = async (endpoint: string, payload: Record<string, any>, seedEvents: StreamEvent[] = []) => {
    setBusy(true)
    const assistantId = `a-${Date.now()}`
    setTurns((prev) => [
      ...prev,
      {
        id: assistantId,
        role: 'assistant',
        content: '',
        events: [...seedEvents],
        planResult: null,
        answerBlocks: [],
        interrupt: null,
        streaming: true,
      },
    ])

    try {
      await streamSSE(endpoint, payload, (ev) => {
        setTurns((prev) =>
          prev.map((t) => {
            if (t.id !== assistantId) return t
            const nextEvents = [...(t.events || []), ev]
            let content = t.content
            let planResult = t.planResult
            let answerBlocks = t.answerBlocks || []
            let interrupt = t.interrupt

            if (ev.event === 'token' && ev.data?.token) {
              content += String(ev.data.token)
            } else if (ev.event === 'plan_result') {
              planResult = ev.data
            } else if (ev.event === 'answer_blocks' && Array.isArray(ev.data?.blocks)) {
              answerBlocks = ev.data.blocks
            } else if (ev.event === 'clarify' || ev.event === 'interrupt') {
              interrupt = ev.data
              return { ...t, content, events: nextEvents, planResult, answerBlocks, interrupt, streaming: false }
            } else if (ev.event === 'done') {
              if (ev.data?.response && !content) content = String(ev.data.response)
              return { ...t, content, events: nextEvents, planResult, answerBlocks, interrupt, streaming: false }
            }
            return { ...t, content, events: nextEvents, planResult, answerBlocks, interrupt }
          }),
        )
      })
    } catch (err: any) {
      onToast(err?.message || '流式对话请求失败')
    } finally {
      setTurns((prev) => prev.map((t) => (t.id === assistantId ? { ...t, streaming: false } : t)))
      setBusy(false)
      setPendingMemCount((c) => c + 1)
      onSessionUpdated()
    }
  }

  const handleSend = async (textOverride?: string) => {
    const text = (textOverride ?? input).trim()
    if (!text || busy) return
    setInput('')
    setTurns((prev) => [...prev, { id: `u-${Date.now()}`, role: 'user', content: text }])
    await runStream('/v1/chat/stream', { message: text, session_id: sessionId, scene: 'general' })
  }

  const handleResume = async (turnId: string, answer: string | number) => {
    if (busy) return
    const target = turns.find((t) => t.id === turnId)
    const prevEvents = target?.events || []
    setTurns((prev) => prev.map((t) => (t.id === turnId ? { ...t, interrupt: null } : t)))
    if (typeof answer === 'string' && answer.trim()) {
      setTurns((prev) => [...prev, { id: `u-${Date.now()}`, role: 'user', content: answer }])
    }
    await runStream('/v1/chat/resume', { answer, session_id: sessionId, scene: 'general' }, prevEvents)
  }

  const handleExtractMemory = async () => {
    setExtracting(true)
    setMemModalOpen(true)
    setMemCandidates([])
    setSavedIds({})
    try {
      const res = await apiFetch('/v1/memories/extract', {
        method: 'POST',
        body: JSON.stringify({ session_id: sessionId, scene: 'general' }),
      })
      setMemCandidates(res.candidates || [])
      setPendingMemCount(Number(res.remaining || 0))
      if (!res.candidates || res.candidates.length === 0) {
        onToast(res.status === 'no_new' ? '没有可提取的新消息' : '未发现需要长期保存的记忆')
      }
    } catch (err: any) {
      onToast(err?.message || '记忆提取失败')
    } finally {
      setExtracting(false)
    }
  }

  const toggleSaveCandidate = async (idx: number) => {
    const existingId = savedIds[idx]
    if (existingId) {
      await apiFetch(`/v1/memories/${encodeURIComponent(existingId)}`, { method: 'DELETE' })
      setSavedIds((prev) => {
        const next = { ...prev }
        delete next[idx]
        return next
      })
      onToast('已撤销写入')
      return
    }
    const res = await apiFetch('/v1/memories/save', {
      method: 'POST',
      body: JSON.stringify({ candidates: memCandidates, selected_indices: [idx] }),
    })
    const saved = Array.isArray(res.saved) ? res.saved[0] : null
    const memId = typeof saved === 'string' ? saved : saved?.id || `saved-${idx}`
    setSavedIds((prev) => ({ ...prev, [idx]: memId }))
    onToast('已写入长期记忆')
  }

  return (
    <section className="chat-shell">
      <div className="chat-scroll" ref={scrollRef}>
        <div className="chat-wrap">
          {turns.length === 0 ? (
            <div className="welcome">
              <h1>ForYourTrip</h1>
              <p>
                一句出行或穿搭需求，自动核对实时天气、预算边界、6,000 件全品类三态选品与确定性硬约束。
              </p>
              <div className="starter-row">
                <div
                  className="starter-item"
                  onClick={() =>
                    handleSend(
                      '我在上海，下周末 2 人去杭州参加户外音乐节玩 3 天，高铁往返，酒店每晚 500 左右，总预算 4000 元，顺便配防雨外套和便携折叠凳。',
                    )
                  }
                >
                  <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginBottom: 4 }}>
                    行程 + 装备
                  </div>
                  <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>杭州 3 天音乐节与防雨装备</div>
                </div>
                <div
                  className="starter-item"
                  onClick={() => handleSend('我在北京，想下个月去成都玩 4 天，帮我规划一下行程和预算。')}
                >
                  <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginBottom: 4 }}>
                    多轮追问
                  </div>
                  <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>北京出发 · 成都 4 天规划</div>
                </div>
                <div
                  className="starter-item"
                  onClick={() => handleSend('帮我配一套法式小香风通勤穿搭，预算 1000 元以内。')}
                >
                  <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginBottom: 4 }}>
                    开放域选品
                  </div>
                  <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>法式小香风通勤穿搭</div>
                </div>
              </div>
            </div>
          ) : (
            turns.map((turn) =>
              turn.role === 'user' ? (
                <div className="user-bubble" key={turn.id}>
                  {turn.content}
                </div>
              ) : (
                <div key={turn.id} style={{ display: 'flex', flexDirection: 'column', gap: 'var(--sp-4)' }}>
                  <TrajectoryBar
                    events={turn.events || []}
                    defaultOpen={Boolean(turn.streaming || turn.interrupt)}
                    status={turn.interrupt ? 'waiting' : turn.streaming ? 'running' : 'done'}
                  />

                  {turn.interrupt && (
                    <ClarifyPanel
                      payload={turn.interrupt}
                      disabled={busy}
                      onSubmit={(ans) => handleResume(turn.id, ans)}
                    />
                  )}

                  {turn.planResult && (
                    <PlanSheet plan={turn.planResult} markdown={turn.content} events={turn.events || []} />
                  )}

                  {!turn.planResult && turn.answerBlocks && turn.answerBlocks.length > 0 && (
                    <AnswerBlocks blocks={turn.answerBlocks} />
                  )}

                  {!turn.planResult &&
                    (!turn.answerBlocks || turn.answerBlocks.length === 0) &&
                    turn.content && (
                      <div style={{ fontSize: 'var(--text-base)', whiteSpace: 'pre-wrap' }}>{turn.content}</div>
                    )}

                  {!turn.streaming && !turn.interrupt && (
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', paddingTop: 2 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                        <button type="button" className="btn btn-sm" onClick={handleExtractMemory}>
                          提取记忆{pendingMemCount > 0 ? ` (${pendingMemCount})` : ''}
                        </button>
                        <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                          {pendingMemCount > 0 ? `自上次提取后有 ${pendingMemCount} 条新消息` : '可按需从本轮对话提取长期记忆'}
                        </span>
                      </div>
                    </div>
                  )}
                </div>
              ),
            )
          )}
        </div>
      </div>

      <div className="composer-dock">
        <div className="composer">
          <textarea
            rows={2}
            placeholder="输入出行想法、预算调整或商品需求…（Enter 发送，Shift+Enter 换行）"
            value={input}
            disabled={busy}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                handleSend()
              }
            }}
          />
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 8 }}>
            <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
              ForYourTrip · 自动语义分诊与全链路校验
            </span>
            <button
              type="button"
              className="btn btn-sm btn-primary btn-pill"
              disabled={busy || !input.trim()}
              onClick={() => handleSend()}
            >
              {busy ? '处理中…' : '发送'}
            </button>
          </div>
        </div>
      </div>

      {/* 三段式固定骨架记忆提取弹窗 */}
      {memModalOpen && (
        <div className="modal-bg" onClick={(e) => e.target === e.currentTarget && setMemModalOpen(false)}>
          <div className="modal-box">
            <div className="modal-hd">
              <div>
                <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>提取本轮记忆候选</div>
                <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>默认不自动写入，逐条确认或撤销</div>
              </div>
              <button type="button" className="btn btn-ghost btn-icon" onClick={() => setMemModalOpen(false)}>
                ✕
              </button>
            </div>
            <div className="modal-bd">
              {extracting ? (
                <div style={{ padding: '24px 0', textAlign: 'center', fontSize: 'var(--text-sm)', color: 'var(--text-muted)' }}>
                  正在分析游标之后的新消息…
                </div>
              ) : memCandidates.length === 0 ? (
                <div style={{ padding: '24px 0', textAlign: 'center', fontSize: 'var(--text-sm)', color: 'var(--text-muted)' }}>
                  暂无新的候选记忆
                </div>
              ) : (
                memCandidates.map((c, idx) => (
                  <div className="list-row" key={idx}>
                    <div>
                      <div style={{ fontSize: 'var(--text-sm)' }}>{c.content || c.text || String(c)}</div>
                      <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>{c.category || c.memory_type || '偏好'}</div>
                    </div>
                    <button
                      type="button"
                      className={`btn btn-sm ${savedIds[idx] ? 'btn-primary' : ''}`}
                      onClick={() => toggleSaveCandidate(idx)}
                    >
                      {savedIds[idx] ? '已写入 · 撤销' : '写入'}
                    </button>
                  </div>
                ))
              )}
            </div>
            <div className="modal-ft">
              <button type="button" className="btn btn-sm btn-ghost" onClick={() => setMemModalOpen(false)}>
                收起
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={memCandidates.length === 0}
                onClick={async () => {
                  for (let i = 0; i < memCandidates.length; i++) {
                    if (!savedIds[i]) await toggleSaveCandidate(i)
                  }
                }}
              >
                全部写入
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
