import { useEffect, useRef, useState } from 'react'
import { apiFetch } from '../api/client'

export function DataPage({ onToast }: { onToast: (msg: string) => void }) {
  const [stats, setStats] = useState({
    products_count: 0,
    fts_count: 0,
    vector_count: 0,
    vector_status: 'loading',
  })
  const [uploading, setUploading] = useState(false)
  const fileRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    apiFetch('/v1/admin/data/status')
      .then((res) => setStats(res))
      .catch((e) => onToast(e?.message || '读取索引状态失败'))
  }, [onToast])

  const handleFile = async (file: File) => {
    setUploading(true)
    try {
      const fd = new FormData()
      fd.append('file', file)
      const res = await apiFetch('/v1/admin/data/upload', { method: 'POST', body: fd })
      onToast(`已上传 ${res.filename}（${Math.round(res.size / 1024)} KB）`)
    } catch (e: any) {
      onToast(e?.message || '上传失败')
    } finally {
      setUploading(false)
    }
  }

  return (
    <section className="viewport">
      <div className="page-wrap">
        <div className="stat-3">
          <div className="stat-box">
            <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>商品主库（SQLite）</div>
            <div className="num" style={{ fontSize: 'var(--text-xl)', fontWeight: 600, margin: '4px 0' }}>
              {stats.products_count.toLocaleString()} SKUs
            </div>
            <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>0 LLM Token 客观属性入库</div>
          </div>

          <div className="stat-box">
            <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>向量索引（ChromaDB）</div>
            <div className="num" style={{ fontSize: 'var(--text-xl)', fontWeight: 600, margin: '4px 0' }}>
              {stats.vector_count.toLocaleString()} 条
            </div>
            <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
              products_v1 · 状态：{stats.vector_status}
            </div>
          </div>

          <div className="stat-box">
            <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>字面索引（FTS5 2-gram）</div>
            <div className="num" style={{ fontSize: 'var(--text-xl)', fontWeight: 600, margin: '4px 0' }}>
              {stats.fts_count.toLocaleString()} 条
            </div>
            <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>与主库并联兜底精确词</div>
          </div>
        </div>

        <input
          ref={fileRef}
          type="file"
          style={{ display: 'none' }}
          accept=".md,.txt,.pdf,.docx,.csv"
          onChange={(e) => {
            const f = e.target.files?.[0]
            if (f) handleFile(f)
          }}
        />
        <div
          className="drop-area"
          onClick={() => fileRef.current?.click()}
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault()
            const f = e.dataTransfer.files?.[0]
            if (f) handleFile(f)
          }}
        >
          <div style={{ fontSize: 'var(--text-sm)', fontWeight: 600, marginBottom: 4 }}>
            {uploading ? '正在上传…' : '点击或拖拽导入攻略文档 / FAQ / 商品表'}
          </div>
          <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>
            支持 .md / .txt / .pdf / .docx / .csv
          </div>
        </div>
      </div>
    </section>
  )
}
