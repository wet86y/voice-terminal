import { digest, type Json } from '../shared/protocol.js'
import { AUTHORIZATION_CATEGORIES, type AuthorizationCategory } from '../shared/execution.js'

/** 仅存于插件进程；录音窗口变动使所有令牌失效，重启不恢复。 */
export class RuntimeAuthorization {
  private window: string | undefined
  private grants = new Map<string, { device_id: string; category: AuthorizationCategory; token: number }>()
  private revision = 0
  private sequence = -1
  private authority: string | undefined
  private retired = new Set<string>()
  update(window: unknown, sequence?: unknown, authority?: unknown): void {
    if (typeof authority === 'string' && authority && authority !== this.authority) {
      if (this.retired.has(authority)) return
      if (this.authority) this.retired.add(this.authority)
      this.authority = authority; this.sequence = -1; this.window = undefined; this.grants.clear(); ++this.revision
    }
    if (typeof sequence === 'number' && Number.isSafeInteger(sequence)) {
      if (sequence < this.sequence) return
      this.sequence = sequence
    }
    const next = Array.isArray(window) && window.length > 0 ? digest(window as Json) : undefined
    if (next !== this.window) { this.window = next; this.grants.clear(); ++this.revision }
  }
  token(device: string, category: AuthorizationCategory | undefined): number | undefined {
    return this.window && category ? this.grants.get(JSON.stringify([device, category]))?.token : undefined
  }
  valid(device: string, category: AuthorizationCategory, token: number): boolean { return this.token(device, category) === token }
  grant(device: string, category: AuthorizationCategory): number | undefined {
    if (!this.window || !AUTHORIZATION_CATEGORIES.includes(category)) return undefined
    const key = JSON.stringify([device, category]); const previous = this.grants.get(key)
    if (previous) return previous.token
    const token = ++this.revision
    this.grants.set(key, { device_id: device, category, token }); return token
  }
  revoke(device?: string, category?: AuthorizationCategory): void {
    for (const [key, row] of this.grants) if ((!device || row.device_id === device) && (!category || row.category === category)) this.grants.delete(key)
    ++this.revision
  }
  snapshot(): Record<string, Json>[] {
    return [...this.grants.values()].map(({ device_id, category }) => ({ device_id, category, window_id: this.window! }))
  }
}
