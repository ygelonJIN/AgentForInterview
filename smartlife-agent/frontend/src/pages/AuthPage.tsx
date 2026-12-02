import { useState } from 'react'
import { login, register, type Account } from '../api/client'

interface Props {
  onSuccess: (acc: Account) => void
}

export function AuthPage({ onSuccess }: Props) {
  const [mode, setMode] = useState<'login' | 'register'>('login')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!username.trim() || !password) {
      setError('请输入账号与密码')
      return
    }
    setError('')
    setSubmitting(true)
    try {
      const acc =
        mode === 'login'
          ? await login(username.trim(), password)
          : await register(username.trim(), password, displayName.trim())
      onSuccess(acc)
    } catch (err: any) {
      setError(err?.message || '认证失败，请检查账号和密码')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="auth-center">
      <form className="auth-box" onSubmit={handleSubmit}>
        <div>
          <div style={{ fontSize: 'var(--text-lg)', fontWeight: 700, letterSpacing: '-0.02em' }}>
            ForYourTrip
          </div>
          <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginTop: 2 }}>
            {mode === 'login' ? '登录以进入你的行程与选品工作台' : '创建新账号，会话与记忆将严格隔离'}
          </div>
        </div>

        <div className="field">
          <label>账号</label>
          <input
            className="input-ctrl"
            placeholder="用户名"
            autoFocus
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </div>

        {mode === 'register' && (
          <div className="field">
            <label>昵称（可选）</label>
            <input
              className="input-ctrl"
              placeholder="怎么称呼你"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
            />
          </div>
        )}

        <div className="field">
          <label>密码</label>
          <input
            className="input-ctrl"
            type="password"
            placeholder="请输入密码"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>

        {error && (
          <div style={{ fontSize: 'var(--text-xs)', color: 'var(--danger-text)' }}>{error}</div>
        )}

        <button type="submit" className="btn btn-primary" style={{ width: '100%' }} disabled={submitting}>
          {submitting ? '请稍候…' : mode === 'login' ? '登录' : '注册并登录'}
        </button>

        <div style={{ textAlign: 'center' }}>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => {
              setMode(mode === 'login' ? 'register' : 'login')
              setError('')
            }}
          >
            {mode === 'login' ? '没有账号？注册一个' : '已有账号？返回登录'}
          </button>
        </div>
      </form>
    </div>
  )
}
