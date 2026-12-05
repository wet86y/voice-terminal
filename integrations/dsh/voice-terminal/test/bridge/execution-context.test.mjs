import test from 'node:test'
import assert from 'node:assert/strict'
import { ExecutionContexts } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/execution-context.js'
import { RuntimeAuthorization } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/runtime-authorization.js'

const workspace = (id, scope = id) => ({workspace_id: id, path: `D:\\${id}`, default: true, scope_id: scope, temporary_path: 'D:\\tmp'})
const device = (id, generation = 1, scope = id) => ({device_id: id, connected: true, connection_generation: generation,
  executor_generation: generation, capabilities: ['execution_v1'], workspaces: [workspace(id, scope)]})
const snapshot = (active = 'client', rows = [device('client'), device('other')]) => ({active_device_id: active, devices: rows})

test('同路径核心子目录替换使隐式调用持续待确认，旧调用身份失效',()=>{
  const contexts=new ExecutionContexts(),agent={}
  contexts.setLocal('core','D:\\core','root-id');contexts.directoryChanged(agent,'D:\\core\\sub')
  contexts.directoryIdentity(agent,'D:\\core\\sub','sub-id-1');contexts.update({active_device_id:'local',devices:[]})
  const target=contexts.resolve(agent,'task')
  contexts.directoryIdentity(agent,'D:\\core\\sub','sub-id-2')
  assert.throws(()=>contexts.resolve(agent,'task'),/CONFIRMATION_REQUIRED/u)
  assert.throws(()=>contexts.validate(target,agent),/TARGET_STALE/u)
  contexts.select(agent,'task','local');assert.equal(contexts.resolve(agent,'task').cwd_scope_id,'sub-id-2')
})

test('核心重启使用既有实例身份接纳新快照，旧实例迟到结果不能恢复旧作用域或租约',()=>{
  const contexts=new ExecutionContexts(), agent={}, authorization=new RuntimeAuthorization()
  contexts.update({...snapshot(),core_session_id:'old-core',sequence:100})
  contexts.resolve(agent,'task')
  authorization.update(['voice',1],100,'old-core');authorization.grant('client','file_write')
  contexts.update({...snapshot('other'),core_session_id:'new-core',sequence:1})
  authorization.update(['voice',1],1,'new-core')
  assert.equal(contexts.view(agent,'task').device_id,'other')
  assert.equal(contexts.view(agent,'task').confirmation_required,true)
  assert.deepEqual(authorization.snapshot(),[])
  authorization.grant('other','window_control')
  contexts.update({...snapshot(),core_session_id:'old-core',sequence:101})
  authorization.update(null,101,'old-core')
  assert.equal(contexts.view(agent,'task').device_id,'other')
  assert.equal(authorization.snapshot()[0].device_id,'other')
})

test('可信初始设备、默认跟随拦截及单次覆盖分别持有状态', () => {
  const contexts = new ExecutionContexts(), agent = {}
  contexts.setLocal('host', 'D:\\host'); contexts.update(snapshot())
  assert.equal(contexts.resolve(agent, 'task').device_id, 'client')
  contexts.update(snapshot('other'))
  for (let n = 0; n < 2; ++n) assert.throws(() => contexts.resolve(agent, 'task'), /EXECUTION_CONTEXT_CONFIRMATION_REQUIRED/)
  assert.equal(contexts.view(agent, 'task').confirmation_required, true)
  assert.equal(contexts.resolve(agent, 'task', 'client').device_id, 'client')
  assert.equal(contexts.view(agent, 'task').device_id, 'other')
  assert.equal(contexts.view(agent, 'task').confirmation_required, true)
  contexts.select(agent, 'task', 'client'); contexts.update(snapshot('other'))
  assert.equal(contexts.resolve(agent, 'task').device_id, 'client')
  assert.equal(contexts.resolve(agent, 'new-task').device_id, 'other')
})

test('同作用域重连保留确认，旧调用代次失效、掉线不改投及物理替换要求确认', () => {
  const contexts = new ExecutionContexts(), agent = {}
  contexts.update(snapshot()); const original = contexts.resolve(agent, 'task')
  contexts.update(snapshot('client', [device('client', 2)]))
  assert.equal(contexts.view(agent, 'task').confirmation_required, false)
  assert.throws(() => contexts.validate(original), /EXECUTION_TARGET_STALE/)
  contexts.update(snapshot('client', [{...device('client', 2), connected: false}]))
  assert.throws(() => contexts.resolve(agent, 'task'), /EXECUTION_TARGET_UNAVAILABLE/)
  assert.equal(contexts.view(agent, 'task').device_id, 'client')
  contexts.update(snapshot('client', [device('client', 3, 'replacement')]))
  assert.throws(() => contexts.resolve(agent, 'task'), /EXECUTION_CONTEXT_CONFIRMATION_REQUIRED/)
  assert.equal(contexts.resolve(agent, 'task', 'client').scope_id, 'replacement')
  assert.throws(() => contexts.resolve(agent, 'task', 'client', 'other'), /EXECUTION_TARGET_CONFLICT/)
})

test('普通子代理继承创建时作用域后独立选择；未知初始设备不猜测主机', () => {
  const contexts = new ExecutionContexts(), parent = {}, child = {}
  contexts.setLocal('host', 'D:\\host')
  assert.throws(() => contexts.resolve(parent, 'task'), /EXECUTION_CONTEXT_CONFIRMATION_REQUIRED/)
  contexts.update(snapshot()); contexts.select(parent, 'task', 'client')
  contexts.inherit(parent, child, 'task'); contexts.select(parent, 'task', 'other')
  assert.equal(contexts.resolve(child, 'task').device_id, 'client')
  assert.equal(contexts.resolve(parent, 'task').device_id, 'other')
})

test('根代理与子代理的本机目录独立，变化发生在第一次工具前也会截断', () => {
  const contexts = new ExecutionContexts(), parent = {}, child = {}
  contexts.setLocal('host', 'D:\\host')
  contexts.directoryChanged(parent, 'D:\\host'); contexts.directoryChanged(child, 'D:\\host')
  contexts.update({active_device_id: 'local', devices: []})
  contexts.view(parent, 'task'); contexts.inherit(parent, child, 'task')
  contexts.directoryChanged(child, 'D:\\host\\child')
  assert.equal(contexts.resolve(parent, 'task').cwd, 'D:\\host')
  assert.throws(() => contexts.resolve(child, 'task'), /EXECUTION_CONTEXT_CONFIRMATION_REQUIRED/)
  assert.equal(contexts.resolve(child, 'task', 'local').cwd, 'D:\\host\\child')
  contexts.select(child, 'task', 'local')
  assert.equal(contexts.resolve(child, 'task').cwd, 'D:\\host\\child')
  assert.equal(contexts.resolve(parent, 'task').cwd, 'D:\\host')
})

test('子代理冻结继承时的默认设备，不跟随根的新交互设备或新任务重置', () => {
  const contexts = new ExecutionContexts(), parent = {}, child = {}
  contexts.update(snapshot()); contexts.view(parent, 'task'); contexts.inherit(parent, child, 'task')
  contexts.update(snapshot('other'))
  assert.throws(() => contexts.resolve(parent, 'task'), /EXECUTION_CONTEXT_CONFIRMATION_REQUIRED/)
  assert.equal(contexts.resolve(child, 'task').device_id, 'client')
  assert.equal(contexts.resolve(child, 'next-parent-task').device_id, 'client')
  assert.equal(contexts.resolve(parent, 'next-parent-task').device_id, 'other')
})

test('四类租约只按设备、类别和录音窗口生效，撤销及重启不恢复', () => {
  const authorization = new RuntimeAuthorization()
  assert.equal(authorization.grant('client', 'file_write'), undefined)
  authorization.update(['voice', 1])
  const token = authorization.grant('client', 'file_write')
  const other = authorization.grant('client', 'window_control')
  assert.equal(authorization.token('other', 'file_write'), undefined)
  assert.equal(authorization.token('client', 'process_control'), undefined)
  authorization.revoke('client', 'file_write')
  assert.equal(authorization.valid('client', 'file_write', token), false)
  assert.equal(authorization.valid('client', 'window_control', other), true)
  authorization.update(['voice', 2]); assert.deepEqual(authorization.snapshot(), [])
  assert.deepEqual(new RuntimeAuthorization().snapshot(), [])
})
