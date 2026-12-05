import test from 'node:test'
import assert from 'node:assert/strict'
import {ApprovalJobs} from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/approval-jobs.js'
import {approvalHarness} from '../fixtures/approval-harness.mjs'

function fixture() {
  const agent={id:'root'}, binding={state:'active',activationId:'activation',epoch:1,voiceSessionId:'voice',dshSessionId:'root',revision:0}
  let prompts=0, sequence=0
  const harness=approvalHarness(binding,()=>{++prompts;return null},ApprovalJobs)
  binding.authorization.update(['voice',1])
  return {...harness,binding,get prompts(){return prompts},
    exec:()=>({agent,name:'device_control',callId:'call-'+ ++sequence,signal:new AbortController().signal}),
    spec:(extra={})=>({toolName:'device_control',category:'window_control',deviceId:'client',operation:{action:'click'},
      reason:'点击所选客户端窗口',execute:async()=>({executed:true}),...extra})}
}

test('同设备同类租约跨工具直接准入，不建立新申请或自动批准往返',async()=>{
  const f=fixture();f.binding.authorization.grant('client','window_control')
  const exec=f.exec(), result=f.submit(exec,f.spec({toolName:'device_press_key'}))
  assert.equal(result.status,'running')
  assert.equal((await f.finish(result,exec)).executed,true)
  assert.equal(f.prompts,0);assert.equal(f.binding.pendingApprovals?.size??0,0)
  const other=f.submit(f.exec(),f.spec({deviceId:'other'}))
  const category=f.submit(f.exec(),f.spec({category:'process_control'}))
  await new Promise(r=>setImmediate(r))
  assert.equal(other.status,'waiting_approval');assert.equal(category.status,'waiting_approval')
  assert.equal(f.prompts,2);assert.equal(f.binding.pendingApprovals.size,2)
  f.jobs.cancel();await Promise.all([f.completion(other.job_id),f.completion(category.job_id)])
})

test('撤销分类租约阻止尚在资源队列中的作业，已开始的操作按真实结果结算',async()=>{
  const f=fixture();f.binding.authorization.grant('client','window_control')
  let release,started;const held=new Promise(r=>release=r), entered=new Promise(r=>started=r);let secondRuns=0
  const firstExec=f.exec(),first=f.submit(firstExec,f.spec({serialKey:'window:client:10',execute:async()=>{started();await held;return {executed:true}}}))
  await entered
  const second=f.submit(f.exec(),f.spec({serialKey:'window:client:10',execute:async()=>{++secondRuns;return {executed:true}}}))
  await new Promise(r=>setImmediate(r))
  f.binding.authorization.revoke('client','window_control');release()
  assert.equal((await f.finish(first,firstExec)).executed,true)
  assert.equal((await f.completion(second.job_id)).status,'killed')
  assert.equal(secondRuns,0);assert.equal(f.prompts,0)
})
