import { useState } from 'react'

interface QuestionOption {
  label: string
  value: string
}

interface ClarifyQuestion {
  key: string
  title: string
  answer_prefix?: string
  options?: QuestionOption[]
  allow_custom?: boolean
  multi?: boolean
  hint?: string
  kind?: string
  budget?: number
  estimate?: number
  min?: number
  max?: number
  step?: number
  default?: number
}

interface Props {
  payload: Record<string, any>
  disabled?: boolean
  onSubmit: (answer: string | number) => void
}

export function ClarifyPanel({ payload, disabled, onSubmit }: Props) {
  const questions: ClarifyQuestion[] = Array.isArray(payload.questions) ? payload.questions : []
  const isBudgetSplit =
    payload.type === 'budget_split' ||
    questions.some((q) => q.kind === 'budget_split' || q.key === 'budget_split')

  // 预算切分滑块独立交互
  const splitQ = questions.find((q) => q.kind === 'budget_split' || q.key === 'budget_split')
  const totalBudget = Number(payload.budget ?? splitQ?.budget ?? 4000)
  const minPct = Number(payload.min ?? splitQ?.min ?? 0)
  const maxPct = Number(payload.max ?? splitQ?.max ?? 100)
  const stepPct = Number(payload.step ?? splitQ?.step ?? 10)
  const defaultPct = Math.max(minPct, Math.min(maxPct, Number(payload.default ?? splitQ?.default ?? 70)))

  const [tripPct, setTripPct] = useState<number>(defaultPct)
  const [selected, setSelected] = useState<Record<string, string[]>>({})
  const [customText, setCustomText] = useState<Record<string, string>>({})
  const [freeText, setFreeText] = useState('')

  const toggleOption = (q: ClarifyQuestion, val: string) => {
    setSelected((prev) => {
      const cur = prev[q.key] || []
      if (q.multi) {
        return { ...prev, [q.key]: cur.includes(val) ? cur.filter((x) => x !== val) : [...cur, val] }
      }
      return { ...prev, [q.key]: [val] }
    })
  }

  const handleConfirm = () => {
    if (isBudgetSplit && questions.length <= 1) {
      onSubmit(tripPct)
      return
    }
    if (questions.length === 0) {
      if (freeText.trim()) onSubmit(freeText.trim())
      return
    }
    const parts: string[] = []
    for (const q of questions) {
      if (q.kind === 'budget_split' || q.key === 'budget_split') {
        parts.push(`预算分配：${tripPct}`)
        continue
      }
      const picks = [...(selected[q.key] || [])]
      const extra = (customText[q.key] || '').trim()
      if (extra) {
        if (q.multi) picks.push(extra)
        else {
          picks.length = 0
          picks.push(extra)
        }
      }
      if (picks.length > 0) {
        const joined = picks.join('、')
        parts.push(q.answer_prefix ? `${q.answer_prefix}：${joined}` : joined)
      }
    }
    if (parts.length > 0) {
      onSubmit(parts.join('；'))
    } else if (freeText.trim()) {
      onSubmit(freeText.trim())
    }
  }

  const tripAmt = Math.round((totalBudget * tripPct) / 100)
  const gearAmt = Math.max(0, totalBudget - tripAmt)

  return (
    <div className="clarify-sheet">
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12 }}>
        <div>
          <div style={{ fontSize: 'var(--text-md)', fontWeight: 600 }}>
            {payload.title || (isBudgetSplit ? '分配行程与装备预算比例' : '先对齐几个关键条件')}
          </div>
          {payload.question && (
            <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginTop: 2 }}>
              {String(payload.question)}
            </div>
          )}
        </div>
        <span className="status-pill is-warn">
          <span className="s-dot" />
          等待确认
        </span>
      </div>

      {isBudgetSplit && questions.length <= 1 ? (
        <div
          style={{
            padding: 'var(--sp-4)',
            borderRadius: 'var(--r-md)',
            background: 'var(--bg-sidebar)',
            border: '1px solid var(--border-hairline)',
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
            <div>
              <div style={{ fontSize: 'var(--text-2xs)', color: 'var(--text-muted)' }}>
                行程额度（大交通 + 住宿 + 地面）
              </div>
              <div className="num" style={{ fontSize: 'var(--text-lg)', fontWeight: 600 }}>
                {tripPct}% · ¥{tripAmt.toLocaleString()}
              </div>
            </div>
            <div style={{ textAlign: 'right' }}>
              <div style={{ fontSize: 'var(--text-2xs)', color: 'var(--text-muted)' }}>商品 / 装备额度</div>
              <div className="num" style={{ fontSize: 'var(--text-lg)', fontWeight: 600 }}>
                {100 - tripPct}% · ¥{gearAmt.toLocaleString()}
              </div>
            </div>
          </div>
          <div className="slider-track">
            <div className="slider-fill" style={{ width: `${tripPct}%` }} />
            <div className="slider-thumb" style={{ left: `${tripPct}%` }} />
            <input
              className="slider-input"
              type="range"
              min={minPct}
              max={maxPct}
              step={stepPct}
              value={tripPct}
              disabled={disabled}
              onChange={(e) => setTripPct(Number(e.target.value))}
            />
          </div>
          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 'var(--text-2xs)', color: 'var(--text-muted)' }}>
            <span>
              {minPct > 0 ? `已按大交通与住宿估算锁定下限 ${minPct}%` : '0% 仅选品，100% 仅排行程'}
            </span>
            <span>{tripPct === 100 ? '100% 跳过装备段' : tripPct === 0 ? '0% 仅配装备' : '行程与装备协同'}</span>
          </div>
        </div>
      ) : questions.length > 0 ? (
        questions.map((q, idx) => (
          <div key={q.key || idx}>
            <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-secondary)', fontWeight: 500 }}>
              {idx + 1}. {q.title} {q.multi ? '（可多选）' : ''}
            </div>
            {q.options && q.options.length > 0 && (
              <div className="opt-group">
                {q.options.map((opt) => {
                  const active = (selected[q.key] || []).includes(opt.value)
                  return (
                    <button
                      type="button"
                      key={opt.value}
                      className={`opt-btn ${active ? 'is-selected' : ''}`}
                      disabled={disabled}
                      onClick={() => toggleOption(q, opt.value)}
                    >
                      {opt.label}
                    </button>
                  )
                })}
              </div>
            )}
            {q.allow_custom !== false && (
              <input
                className="input-ctrl"
                style={{ width: '100%', marginTop: 8, height: 'var(--h-sm)' }}
                placeholder={q.hint || '或自己填写…'}
                value={customText[q.key] || ''}
                disabled={disabled}
                onChange={(e) => setCustomText((prev) => ({ ...prev, [q.key]: e.target.value }))}
              />
            )}
          </div>
        ))
      ) : (
        <input
          className="input-ctrl"
          style={{ width: '100%' }}
          placeholder="请输入补充信息…"
          value={freeText}
          disabled={disabled}
          onChange={(e) => setFreeText(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && handleConfirm()}
        />
      )}

      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 'var(--sp-2)' }}>
        {isBudgetSplit && (
          <button type="button" className="btn btn-sm" disabled={disabled} onClick={() => onSubmit(100)}>
            仅排行程（100%）
          </button>
        )}
        <button type="button" className="btn btn-sm btn-primary" disabled={disabled} onClick={handleConfirm}>
          确认并继续
        </button>
      </div>
    </div>
  )
}
