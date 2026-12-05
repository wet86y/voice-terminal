/** Research store（研究资料库）：工作区共用，事务提交卡片、来源、任务及监控通知。 */
import { DatabaseSync } from 'node:sqlite'
import { mkdirSync } from 'node:fs'
import { dirname } from 'node:path'
import { randomUUID } from 'node:crypto'
import { digest } from '../shared/protocol.js'
import { legacySummary, requireSummary } from './result.js'
import type { ResearchErrorCode } from './result.js'

export type CardKind = 'temporary' | 'detailed' | 'wiki'
export interface Card {
  id: string // id（卡片编号）。
  workspace: string // workspace（工作区编号）。
  title: string // title（标题）。
  kind: CardKind // kind（临时、详细或百科）。
  summary: string // summary（必填自包含摘要）。
  body: string // body（正文）。
  sources: unknown[] // sources（可追溯来源）。
  revision: number // revision（乐观并发修订号）。
  archived: boolean // archived（是否归档）。
}
export interface ResearchJob {
  id: string // id（研究任务编号）。
  workspace: string // workspace（资料工作区）。
  root: string // root（任务所属持久根会话）。
  epoch: number // epoch（提交代次，防止迟到写入）。
  title: string // title（研究标题）。
  query: string // query（研究要求）。
  files: string[] // files（插件预读的指定本地文件）。
  materials?: import('../shared/research-materials.js').ResearchMaterial[] // 客户端来源已收纳为服务端附件，重试沿用原材料。
  kind: CardKind // kind（结果卡片类型）。
  deep: boolean // deep（兼容历史的思考开关记录；当前运行统一开启）。
  effort?: 'low' | 'high' | 'max' // effort（兼容历史强度记录；当前运行统一为低强度）。
  status: string // status（排队、准备、运行或终态）。
  session: string // session（内部持久工作会话，仅模块使用）。
  card: string // card（稳定卡片编号，首次成功前仅预留、不出现在资料目录）。
  base_revision?: number // base_revision（本次运行开始时的卡片修订号，首次发布为零）。
  action?: 'start' | 'continue' | 'upgrade' | 'retry' // action（首次、继续、升级或重试）。
  error: string // error（失败或中断说明）。
  error_code?: ResearchErrorCode // error_code（可选失败分类；旧任务保留原 error，不推断原因）。
  search_timed_out?: boolean // search_timed_out（已到联网总时限，结果只按已接收资料收尾）。
}
export interface CardBinding {
  version: 1 // version（私有绑定格式版本，不改变公开卡片格式）。
  root: string // root（绑定所属根会话）。
  epoch: number // epoch（绑定所属上下文代次）。
  session: string // session（卡片持有的持久研究会话）。
  active_since?: number // active_since（未提交运行之前的日志水位，恢复时清除该次模型表面）。
}
interface StagedMerge {
  request: string // request（合并请求幂等编号）。
  sources: Card[] // sources（合并时冻结的来源修订，成功提交前不归档）。
}
function decode<T>(row: unknown): T | undefined {
  if (!row || typeof row !== 'object' || !('data' in row) || typeof row.data !== 'string') return undefined
  return JSON.parse(row.data) as T
}
export class ResearchStore {
  readonly db: DatabaseSync
  constructor(path: string) {
    if (path !== ':memory:') mkdirSync(dirname(path), { recursive: true })
    this.db = new DatabaseSync(path)
    const version = Number(this.db.prepare('PRAGMA user_version').get()?.user_version ?? 0)
    if (version > 1) { this.db.close(); throw new Error('研究资料库版本过新，已保留原文件。') }
    this.db.exec(`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;
      CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY, workspace TEXT NOT NULL, data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS jobs(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL,workspace TEXT NOT NULL,root TEXT NOT NULL,data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,digest TEXT NOT NULL,data TEXT NOT NULL);
      PRAGMA user_version=1;`)
    this.transaction(() => {
      // 兼容添加 JSON 字段，不改变旧正文、修订号、幂等回执或数据库结构版本。
      for (const row of this.db.prepare('SELECT data FROM cards').all()) {
        const card = decode<Card>(row)!
        if (typeof card.summary !== 'string' || !card.summary.trim()) {
          this.db.prepare('UPDATE cards SET data=? WHERE id=?').run(JSON.stringify({ ...card, summary: legacySummary(card.body) }), card.id)
        }
      }
      for (const job of this.jobs()) {
        if (['running', 'preparing'].includes(job.status)) this.saveJob({ ...job, status: 'interrupted', error: '进程重启；由监控代理决定是否重试。' })
      }
    })
  }
  transaction<T>(fn: () => T): T {
    this.db.exec('BEGIN IMMEDIATE')
    try { const value = fn(); this.db.exec('COMMIT'); return value }
    catch (error) { this.db.exec('ROLLBACK'); throw error }
  }
  state<T>(key: string): T | undefined { return decode<T>(this.db.prepare('SELECT data FROM state WHERE key=?').get(key)) }
  put(key: string, value: unknown): void { this.db.prepare('INSERT OR REPLACE INTO state VALUES (?,?)').run(key, JSON.stringify(value)) }
  forgetUploads(ids: readonly string[]): void {
    for (const row of this.db.prepare("SELECT key,data FROM state WHERE key LIKE 'upload:%'").all()) {
      const ref = decode<{ file_id: string }>(row)
      if (ref && ids.includes(ref.file_id)) this.db.prepare('DELETE FROM state WHERE key=?').run(String(row.key))
    }
  }
  once<T>(request: string, input: unknown, fn: () => T): T {
    if (!request || request.length > 200) throw new Error('request_id（幂等编号）无效。')
    return this.transaction(() => {
      const hash = digest(input), old = this.db.prepare('SELECT digest,data FROM requests WHERE id=?').get(request)
      if (old) { if (old.digest !== hash) throw new Error('幂等请求正文冲突。'); return JSON.parse(String(old.data)) as T }
      const value = fn()
      this.db.prepare('INSERT INTO requests VALUES (?,?,?)').run(request, hash, JSON.stringify(value))
      return value
    })
  }
  cards(workspace: string, archived = false): Card[] {
    return this.db.prepare('SELECT data FROM cards WHERE workspace=? ORDER BY rowid DESC').all(workspace)
      .map(row => decode<Card>(row)!).filter(card => card.archived === archived)
  }
  card(id: string, workspace: string): Card {
    const card = this.findCard(id, workspace)
    if (!card) throw new Error('卡片不存在。')
    return card
  }
  findCard(id: string, workspace: string): Card | undefined {
    return decode<Card>(this.db.prepare('SELECT data FROM cards WHERE id=? AND workspace=?').get(id, workspace))
  }
  binding(card: string): CardBinding | undefined { return this.state<CardBinding>(`card-binding:${card}`) }
  bind(card: string, value: CardBinding): void { this.put(`card-binding:${card}`, value) }
  draft(job: ResearchJob): Card {
    const saved = this.state<Card>(`card-draft:${job.id}`) ?? this.findCard(job.card, job.workspace)
    if (saved) return { ...saved, summary: saved.summary ?? legacySummary(saved.body) }
    return { id: job.card, workspace: job.workspace, title: job.title, kind: job.kind, summary: '', body: '', sources: [], revision: 0, archived: false }
  }
  saveDraft(job: ResearchJob, card: Card, expected: number): Card {
    if (this.draft(job).revision !== expected) throw new Error('卡片修订冲突，请重新读取。')
    const next = { ...card, summary: requireSummary(card.summary), revision: expected + 1 }
    this.put(`card-draft:${job.id}`, next)
    return next
  }
  stageMerge(job: ResearchJob, request: string, sources: Card[]): void {
    const plans = this.state<StagedMerge[]>(`card-merges:${job.id}`) ?? []
    if (sources.some(card => plans.some(plan => plan.sources.some(source => source.id === card.id)))) throw new Error('来源已并入本次研究。')
    this.put(`card-merges:${job.id}`, [...plans, { request, sources }])
  }
  saveCard(card: Card, expected?: number): Card {
    const old = decode<Card>(this.db.prepare('SELECT data FROM cards WHERE id=?').get(card.id))
    if (expected !== undefined && (old?.revision ?? 0) !== expected) throw new Error('卡片修订冲突，请重新读取。')
    const next = { ...card, summary: requireSummary(card.summary), revision: (old?.revision ?? 0) + 1 }
    this.db.prepare('INSERT OR REPLACE INTO cards VALUES (?,?,?)').run(next.id, next.workspace, JSON.stringify(next))
    return next
  }
  createCard(workspace: string, title: string, summary: string, body: string, kind: CardKind, sources: unknown[] = []): Card {
    return this.saveCard({ id: randomUUID(), workspace, title, summary, body, kind, sources, revision: 0, archived: false })
  }
  archiveTemporary(workspace: string): void {
    for (const card of this.cards(workspace).filter(card => card.kind === 'temporary')) this.saveCard({ ...card, archived: true }, card.revision)
  }
  jobs(root?: string): ResearchJob[] {
    const rows = root ? this.db.prepare('SELECT data FROM jobs WHERE root=? ORDER BY seq').all(root)
      : this.db.prepare('SELECT data FROM jobs ORDER BY seq').all()
    return rows.map(row => decode<ResearchJob>(row)!)
  }
  job(id: string): ResearchJob {
    const job = this.findJob(id)
    if (!job) throw new Error('研究任务不存在。')
    return job
  }
  findJob(id: string): ResearchJob | undefined { return decode<ResearchJob>(this.db.prepare('SELECT data FROM jobs WHERE id=?').get(id)) }
  saveJob(job: ResearchJob): ResearchJob {
    this.db.prepare('INSERT INTO jobs(id,workspace,root,data) VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data')
      .run(job.id, job.workspace, job.root, JSON.stringify(job))
    return job
  }
  complete(job: ResearchJob, summary: string, body: string, sources: unknown[]): Card {
    return this.transaction(() => {
      job = this.job(job.id)
      if (job.status !== 'running') throw new Error('任务已取消或失效。')
      const current = job.card ? this.findCard(job.card, job.workspace) : undefined
      const draft = job.card ? this.draft(job) : undefined
      const merges = this.state<StagedMerge[]>(`card-merges:${job.id}`) ?? []
      for (const plan of merges) for (const source of plan.sources) {
        const latest = this.card(source.id, job.workspace)
        if (latest.archived || latest.revision !== source.revision) throw new Error('合并来源修订已变化，请重新核查后重试。')
      }
      const card = job.card ? this.saveCard({ id: job.card, workspace: job.workspace, title: job.title, summary, body, kind: job.kind,
        sources: [...(draft?.sources ?? current?.sources ?? []), ...sources], archived: current?.archived ?? false, revision: current?.revision ?? 0 },
        job.base_revision ?? current?.revision ?? 0) : this.createCard(job.workspace, job.title, summary, body, job.kind, sources)
      for (const plan of merges) {
        for (const source of plan.sources) {
          this.saveCard({ ...this.card(source.id, job.workspace), archived: true }, source.revision)
          this.requestArchive(source.id)
        }
        this.put(`merge:${plan.request}`, { target: card.id, revision: card.revision,
          sources: plan.sources.map(source => ({ id: source.id, revision: source.revision })), task: job.id,
          actor: 'worker', at: new Date().toISOString() })
      }
      this.saveJob({ ...job, status: 'completed', card: card.id })
      this.put(`pending:${job.root}`, true)
      return card
    })
  }
  pendingArchives(): Array<{ card: string; sessions: string[] }> {
    return this.db.prepare("SELECT data FROM state WHERE key LIKE 'card-archive:%'").all()
      .map(row => decode<{ card: string; sessions: string[] }>(row)!).filter(item => item.sessions.length > 0)
  }
  requestArchive(card: string): void {
    const sessions = new Set(this.jobs().filter(job => job.card === card && job.session).map(job => job.session))
    const binding = this.binding(card)
    if (binding?.session) sessions.add(binding.session)
    this.put(`card-archive:${card}`, { card, sessions: [...sessions] })
  }
  close(): void { this.db.exec('PRAGMA wal_checkpoint(TRUNCATE)'); this.db.close() }
}
