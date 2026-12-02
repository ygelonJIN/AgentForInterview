import { useCallback, useEffect, useState } from 'react'
import {
  apiFetch,
  clearTokens,
  fetchCurrentAccount,
  getAccessToken,
  isAdminAccount,
  type Account,
} from './api/client'
import { ChatPage } from './components/chat/ChatPage'
import { AgentsPage } from './pages/AgentsPage'
import { AuthPage } from './pages/AuthPage'
import { CatalogPage } from './pages/CatalogPage'
import { DataPage } from './pages/DataPage'
import { MemoryPage } from './pages/MemoryPage'

type PageKey = 'chat' | 'catalog' | 'memory' | 'agents' | 'data'

interface ConversationItem {
  session_id: string
  title: string
  message_count: number
  updated_at: string
}

const PAGE_TITLES: Record<PageKey, [string, string]> = {
  chat: ['行程规划', 'ForYourTrip'],
  catalog: ['商品目录', '6,000 SKUs · 客观物理属性库'],
  memory: ['长期记忆', 'MD + 向量双存'],
  agents: ['Agent 配置', 'Admin'],
  data: ['数据与索引', 'Admin'],
}

function makeSessionId() {
  return `s-${Date.now().toString(36)}`
}

export function App() {
  const [account, setAccount] = useState<Account | null>(null)
  const [authChecked, setAuthChecked] = useState(false)
  const [page, setPage] = useState<PageKey>('chat')
  const [collapsed, setCollapsed] = useState(false)
  const [theme, setTheme] = useState<'light' | 'dark'>('light')
  const [sessionId, setSessionId] = useState<string>(makeSessionId)
  const [conversations, setConversations] = useState<ConversationItem[]>([])
  const [draftPrompt, setDraftPrompt] = useState('')
  const [toast, setToast] = useState('')

  const showToast = useCallback((msg: string) => {
    setToast(msg)
  }, [])

  useEffect(() => {
    if (!toast) return
    const t = setTimeout(() => setToast(''), 2200)
    return () => clearTimeout(t)
  }, [toast])

  useEffect(() => {
    document.documentElement.dataset.theme = theme
  }, [theme])

  useEffect(() => {
    if (!getAccessToken()) {
      setAuthChecked(true)
      return
    }
    fetchCurrentAccount()
      .then((acc) => setAccount(acc))
      .catch(() => clearTokens())
      .finally(() => setAuthChecked(true))
  }, [])

  const refreshConversations = useCallback(() => {
    if (!account) return
    apiFetch('/v1/conversations')
      .then((res) => setConversations(res.conversations || []))
      .catch(() => {})
  }, [account])

  useEffect(() => {
    refreshConversations()
  }, [refreshConversations])

  const handleLogout = async () => {
    try {
      await apiFetch('/v1/auth/logout', { method: 'POST' })
    } catch {
      /* ignore */
    }
    clearTokens()
    setAccount(null)
    setConversations([])
    setPage('chat')
  }

  const handleDeleteConv = async (sid: string, e: React.MouseEvent) => {
    e.stopPropagation()
    try {
      await apiFetch(`/v1/conversations/${encodeURIComponent(sid)}`, { method: 'DELETE' })
      if (sid === sessionId) setSessionId(makeSessionId())
      refreshConversations()
      showToast('已删除会话')
    } catch (err: any) {
      showToast(err?.message || '删除失败')
    }
  }

  if (!authChecked) {
    return (
      <div className="auth-center">
        <span style={{ fontSize: 'var(--text-sm)', color: 'var(--text-muted)' }}>正在校验登录态…</span>
      </div>
    )
  }

  if (!account) {
    return <AuthPage onSuccess={(acc) => setAccount(acc)} />
  }

  const isAdmin = isAdminAccount(account)
  const [title, subtitle] = PAGE_TITLES[page]

  return (
    <div className="app">
      {/* 左侧导航栏（已按要求去除 F 图标，仅保留干净的 ForYourTrip 文字标识） */}
      <aside className={`sidebar ${collapsed ? 'is-collapsed' : ''}`}>
        <div className="sidebar-hd">
          <span className="brand-wordmark">ForYourTrip</span>
          <button
            type="button"
            className="btn btn-ghost btn-icon"
            onClick={() => setCollapsed(true)}
            title="收起侧栏"
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
              <rect x="3" y="4" width="18" height="16" rx="2" />
              <line x1="9" y1="4" x2="9" y2="20" />
            </svg>
          </button>
        </div>

        <div className="sidebar-cta">
          <button
            type="button"
            className="btn btn-primary sidebar-new-btn"
            onClick={() => {
              setSessionId(makeSessionId())
              setPage('chat')
            }}
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2">
              <line x1="12" y1="5" x2="12" y2="19" />
              <line x1="5" y1="12" x2="19" y2="12" />
            </svg>
            新行程对话
          </button>
        </div>

        <div className="sidebar-body">
          <div className="nav-label" style={{ paddingTop: 4 }}>工作区</div>
          <button
            type="button"
            className={`nav-btn ${page === 'chat' ? 'is-active' : ''}`}
            onClick={() => setPage('chat')}
          >
            <span className="nav-btn-l">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
              </svg>
              <span>行程规划</span>
            </span>
          </button>

          <button
            type="button"
            className={`nav-btn ${page === 'catalog' ? 'is-active' : ''}`}
            onClick={() => setPage('catalog')}
          >
            <span className="nav-btn-l">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                <rect x="3" y="3" width="7" height="7" rx="1" />
                <rect x="14" y="3" width="7" height="7" rx="1" />
                <rect x="3" y="14" width="7" height="7" rx="1" />
                <rect x="14" y="14" width="7" height="7" rx="1" />
              </svg>
              <span>商品目录</span>
            </span>
          </button>

          <button
            type="button"
            className={`nav-btn ${page === 'memory' ? 'is-active' : ''}`}
            onClick={() => setPage('memory')}
          >
            <span className="nav-btn-l">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                <circle cx="12" cy="12" r="9" />
                <path d="M12 8v4l2.5 1.5" />
              </svg>
              <span>长期记忆</span>
            </span>
          </button>

          {isAdmin && (
            <>
              <div className="nav-label">管理</div>
              <button
                type="button"
                className={`nav-btn ${page === 'agents' ? 'is-active' : ''}`}
                onClick={() => setPage('agents')}
              >
                <span className="nav-btn-l">
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                    <polygon points="12 2 2 7 12 12 22 7 12 2" />
                    <polyline points="2 17 12 22 22 17" />
                    <polyline points="2 12 12 17 22 12" />
                  </svg>
                  <span>Agent 配置</span>
                </span>
              </button>
              <button
                type="button"
                className={`nav-btn ${page === 'data' ? 'is-active' : ''}`}
                onClick={() => setPage('data')}
              >
                <span className="nav-btn-l">
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                    <ellipse cx="12" cy="5" rx="9" ry="3" />
                    <path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3" />
                    <path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5" />
                  </svg>
                  <span>数据与索引</span>
                </span>
              </button>
            </>
          )}

          {conversations.length > 0 && (
            <>
              <div className="nav-label">最近会话</div>
              {conversations.map((c) => (
                <button
                  type="button"
                  key={c.session_id}
                  className={`nav-btn ${page === 'chat' && sessionId === c.session_id ? 'is-active' : ''}`}
                  onClick={() => {
                    setSessionId(c.session_id)
                    setPage('chat')
                  }}
                >
                  <span className="nav-btn-l">
                    <span>{c.title}</span>
                  </span>
                  <span
                    className="nav-count"
                    title="删除会话"
                    onClick={(e) => handleDeleteConv(c.session_id, e)}
                  >
                    ✕
                  </span>
                </button>
              ))}
            </>
          )}
        </div>

        <div className="sidebar-ft">
          <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-secondary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {account.display_name || account.username}
            {isAdmin ? ' · Admin' : ''}
          </span>
          <button type="button" className="btn btn-ghost btn-sm" onClick={handleLogout}>
            退出
          </button>
        </div>
      </aside>

      {/* 主区域 */}
      <div className="main">
        <header className="topbar">
          <div className="topbar-l">
            {collapsed && (
              <button
                type="button"
                className="btn btn-ghost btn-icon"
                onClick={() => setCollapsed(false)}
                title="展开侧栏"
              >
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                  <rect x="3" y="4" width="18" height="16" rx="2" />
                  <line x1="9" y1="4" x2="9" y2="20" />
                </svg>
              </button>
            )}
            <span style={{ fontSize: 'var(--text-sm)', fontWeight: 600 }}>{title}</span>
            <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>{subtitle}</span>
          </div>

          <div className="topbar-r">
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))}
            >
              {theme === 'dark' ? '浅色' : '深色'}
            </button>
          </div>
        </header>

        {page === 'chat' && (
          <ChatPage
            sessionId={sessionId}
            onSessionUpdated={refreshConversations}
            onToast={showToast}
            draftPrompt={draftPrompt}
            onConsumeDraft={() => setDraftPrompt('')}
          />
        )}
        {page === 'catalog' && (
          <CatalogPage
            onToast={showToast}
            onBringToChat={(prompt) => {
              setDraftPrompt(prompt)
              setPage('chat')
            }}
          />
        )}
        {page === 'memory' && <MemoryPage onToast={showToast} />}
        {page === 'agents' && isAdmin && <AgentsPage onToast={showToast} />}
        {page === 'data' && isAdmin && <DataPage onToast={showToast} />}
      </div>

      {toast && <div className="toast">{toast}</div>}
    </div>
  )
}
