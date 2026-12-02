import { useEffect, useState } from 'react'
import { apiFetch } from '../api/client'

interface AgentItem {
  agent_id: string
  display_name: string
  description: string
  enabled: boolean
  tools: string[]
}

export function AgentsPage({ onToast }: { onToast: (msg: string) => void }) {
  const [agents, setAgents] = useState<AgentItem[]>([])
  const [allTools, setAllTools] = useState<string[]>([])
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    setLoading(true)
    apiFetch('/v1/admin/agents')
      .then((res) => {
        setAgents(res.agents || [])
        setAllTools(res.available_tools || [])
      })
      .catch((e) => onToast(e?.message || '读取 Agent 配置失败'))
      .finally(() => setLoading(false))
  }, [onToast])

  const saveAgent = async (agent: AgentItem) => {
    try {
      await apiFetch(`/v1/admin/agents/${encodeURIComponent(agent.agent_id)}`, {
        method: 'PUT',
        body: JSON.stringify({ enabled: agent.enabled, tools: agent.tools }),
      })
      onToast(`${agent.agent_id} 配置已生效`)
    } catch (e: any) {
      onToast(e?.message || '保存失败')
    }
  }

  const toggleEnabled = (idx: number) => {
    setAgents((prev) => {
      const next = prev.map((a, i) => (i === idx ? { ...a, enabled: !a.enabled } : a))
      saveAgent(next[idx])
      return next
    })
  }

  const toggleTool = (idx: number, tool: string) => {
    setAgents((prev) => {
      const next = prev.map((a, i) => {
        if (i !== idx) return a
        const has = a.tools.includes(tool)
        return { ...a, tools: has ? a.tools.filter((t) => t !== tool) : [...a.tools, tool] }
      })
      saveAgent(next[idx])
      return next
    })
  }

  return (
    <section className="viewport">
      <div className="page-wrap">
        <div style={{ marginBottom: 'var(--sp-4)' }}>
          <div style={{ fontSize: 'var(--text-md)', fontWeight: 600 }}>Agent 路由与工具白名单</div>
          <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
            停用的节点在条件边自动回退至 general；点击工具芯片即时更新白名单。
          </div>
        </div>

        {loading ? (
          <div style={{ padding: 28, textAlign: 'center', color: 'var(--text-muted)' }}>正在加载…</div>
        ) : (
          <div className="agent-list">
            {agents.map((a, idx) => (
              <div className={`agent-row ${a.enabled ? '' : 'is-off'}`} key={a.agent_id}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <div>
                    <span className="mono" style={{ fontWeight: 600, fontSize: 'var(--text-sm)' }}>
                      {a.agent_id}
                    </span>
                    <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginLeft: 8 }}>
                      {a.display_name} · {a.description}
                    </span>
                  </div>
                  <button
                    type="button"
                    className={`switch ${a.enabled ? 'is-on' : ''}`}
                    onClick={() => toggleEnabled(idx)}
                  />
                </div>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                  {allTools.map((t) => {
                    const bound = a.tools.includes(t)
                    return (
                      <button
                        type="button"
                        key={t}
                        className={`tool-tag ${bound ? 'is-on' : ''}`}
                        onClick={() => toggleTool(idx, t)}
                      >
                        {t}
                      </button>
                    )
                  })}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  )
}
