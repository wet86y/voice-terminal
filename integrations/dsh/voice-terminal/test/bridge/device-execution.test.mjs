import test from 'node:test'
import assert from 'node:assert/strict'
import {DeviceExecution} from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/device-execution.js'

test('命令准备超时后失去原终态时保留未知错误，不合成已停止的成功回执',async()=>{
  let task,killCount=0,removeCount=0
  const registry={
    start(spec){task=spec.run({append(){},updateProgress(){}});return 'owned-command'},
    async wait(){return {status:'running'}},
    kill(){++killCount;task.cancel()},
    remove(){++removeCount},
  }
  const ctx={get:name=>name==='jobs'?registry:name==='shell'?{resolve:()=>({timeoutMs:1})}:undefined}
  const execution=new DeviceExecution({},ctx)
  const target={device_id:'client',workspace_id:'workspace',path:'D:\\workspace',cwd:'D:\\workspace',scope_id:'scope',
    connection_generation:1,executor_generation:1,capabilities:['execution_v1']}
  execution.prepare=async()=>target
  execution.contexts.validate=()=>{}
  execution.dispatch=async(_exec,frozen,_args,signal)=>{
    assert.equal(frozen,target)
    return new Promise((_resolve,reject)=>signal.addEventListener('abort',()=>reject(new Error('UNKNOWN_RESULT: 原命令终态未确认')),{once:true}))
  }
  const agent={id:'agent',session:{},ctx:{get:()=>({resolve:()=>({mode:'workspace-write'})})}}
  await assert.rejects(execution.invoke({agent,name:'pwsh',callId:'original-call',signal:new AbortController().signal},
    {command:'Write-Output value',description:'终态未知回归'}),/UNKNOWN_RESULT/u)
  assert.equal(killCount,1)
  assert.equal(removeCount,0,'未知操作保留原生作业，不能假装已结算后清除')
})
