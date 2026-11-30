/** 本机图片崩溃回收：以进程编号和真实创建时刻识别所有者，不凭旧PID（进程编号）猜测。 */
import { execFile } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { lstat, mkdir, readFile, readdir, realpath, rm, writeFile } from 'node:fs/promises'
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import { promisify } from 'node:util'

const execute = promisify(execFile)
const marker = '.observation-owner.json'
interface Owner {
  version: 1 // version（所有权记录格式）。
  pid: number // pid（创建图片目录的进程编号）。
  startedAt: string // startedAt（操作系统进程创建标识，避免编号复用）。
  nonce: string // nonce（本存储实例的随机身份）。
}

async function births(ids: readonly number[]): Promise<Map<number, string | null>> {
  if (process.platform !== 'win32') {
    const result = new Map<number, string | null>()
    for (const id of ids) {
      try {
        const value = await readFile(`/proc/${id}/stat`, 'utf8')
        result.set(id, value.slice(value.lastIndexOf(')') + 2).split(' ')[19]!)
      } catch (error) { if ((error as NodeJS.ErrnoException).code === 'ENOENT') result.set(id, null); else throw error }
    }
    return result
  }
  const result = new Map<number, string | null>()
  for (let offset = 0; offset < ids.length; offset += 128) {
    const batch = ids.slice(offset, offset + 128)
    const script = `$ProgressPreference='SilentlyContinue';$births=@{};foreach($candidateId in @(${batch.join(',')})){`
      + `try{$processInfo=[Diagnostics.Process]::GetProcessById($candidateId);$births["$candidateId"]=$processInfo.StartTime.ToUniversalTime().Ticks.ToString()}`
      + `catch{if($_.Exception.InnerException -is [ArgumentException]){$births["$candidateId"]=$null}else{throw}}};$births|ConvertTo-Json -Compress`
    const encoded = Buffer.from(script, 'utf16le').toString('base64')
    const { stdout } = await execute(join(process.env.SystemRoot ?? 'C:\\Windows', 'System32/WindowsPowerShell/v1.0/powershell.exe'),
      ['-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], { windowsHide: true, timeout: 10000, maxBuffer: 65536 })
    const values = JSON.parse(stdout.replace(/^\uFEFF/u, '').trim()) as Record<string, unknown>
    for (const id of batch) {
      const value = values[String(id)]
      if (value !== null && (typeof value !== 'string' || !/^\d+$/u.test(value))) throw new Error('无法核实观察图片进程归属')
      result.set(id, value as string | null)
    }
  }
  return result
}

export class ObservationOwnership {
  private owner: Promise<Owner> | undefined
  constructor(private readonly root: string) {}

  prepare(): Promise<Owner> { return this.owner ??= this.recover() }

  private async recover(): Promise<Owner> {
    const normalize = (value: string) => process.platform === 'win32' ? value.toLowerCase() : value
    // 先核对最近的已存在祖先，避免递归创建尚不存在的根目录时穿过父目录联接。
    let ancestor = resolve(this.root)
    while (true) {
      try {
        if ((await lstat(ancestor)).isSymbolicLink() || normalize(await realpath(ancestor)) !== normalize(ancestor)) {
          throw new Error('观察图片恢复根目录不能穿透链接')
        }
        break
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
        const parent = dirname(ancestor)
        if (parent === ancestor) throw error
        ancestor = parent
      }
    }
    await mkdir(this.root, { recursive: true })
    if ((await lstat(this.root)).isSymbolicLink() || normalize(await realpath(this.root)) !== normalize(resolve(this.root))) {
      throw new Error('观察图片恢复根目录不能穿透链接')
    }
    const candidates: Array<{ directory: string; owner: Owner }> = []
    for (const name of await readdir(this.root)) {
      if (!/^cycle-[A-Za-z0-9_-]+$/u.test(name)) continue
      const directory = join(this.root, name)
      const info = await lstat(directory)
      if (info.isSymbolicLink() || !info.isDirectory()) continue
      const path = join(directory, marker)
      try {
        const record = await lstat(path)
        if (record.isSymbolicLink() || !record.isFile() || record.size > 2048) continue
        const value = JSON.parse(await readFile(path, 'utf8')) as Owner
        if (value.version !== 1 || !Number.isSafeInteger(value.pid) || value.pid <= 0 || value.pid > 0x7fffffff
          || typeof value.startedAt !== 'string' || !/^\d+$/u.test(value.startedAt)
          || typeof value.nonce !== 'string' || !/^[a-f0-9]{32}$/u.test(value.nonce)) continue
        candidates.push({ directory, owner: value })
      } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT' && !(error instanceof SyntaxError)) throw error }
    }
    const processes = await births([...new Set([process.pid, ...candidates.map(row => row.owner.pid)])])
    const own = processes.get(process.pid)
    if (!own) throw new Error('无法核实当前观察存储进程')
    for (const candidate of candidates) {
      if (processes.get(candidate.owner.pid) === candidate.owner.startedAt) continue
      const actual = await realpath(candidate.directory)
      const path = relative(this.root, actual)
      if (!path || path === '..' || path.startsWith(`..${sep}`) || isAbsolute(path)
        || (await lstat(candidate.directory)).isSymbolicLink()) throw new Error('观察崩溃目录路径越界')
      await rm(candidate.directory, { recursive: true })
    }
    return { version: 1, pid: process.pid, startedAt: own, nonce: randomUUID().replaceAll('-', '') }
  }

  async mark(directory: string): Promise<void> {
    const owner = await this.prepare()
    const path = relative(this.root, directory)
    if (!path || path === '..' || path.startsWith(`..${sep}`) || isAbsolute(path)) throw new Error('观察目录所有权记录越界')
    await writeFile(join(directory, marker), JSON.stringify(owner), { flag: 'wx' })
  }
}
