/** 可选现场验收：真实 Loader、原工具管线、Python 路由和 Windows 原生执行器。 */
import assert from 'node:assert/strict'
import {readFile, writeFile, mkdir, rename} from 'node:fs/promises'
import {randomUUID} from 'node:crypto'
import {join, win32} from 'node:path'
import {executeTool} from './execute-tool.mjs'
import {execFile} from 'node:child_process'
import {promisify} from 'node:util'

export async function executionProbe({ctx, api, prefix, llm, temporary, received}) {
  const state = JSON.parse(await readFile(process.env.VOICE_EXECUTION_ACCEPTANCE, 'utf8'))
  const control = async (path, body) => {
    const r = await fetch(state.control_origin + '/__test__/' + path, {method: body ? 'POST' : 'GET',
      headers: {'content-type':'application/json'}, ...(body ? {body:JSON.stringify(body)}:{})})
    assert.ok(r.ok, await r.clone().text());return r.json()
  }
  let snapshot = await control('execution-snapshot')
  const device = snapshot.devices.find(d=>d.device_id==='execution-check-device')
  assert.equal(device?.connected,true,'真实 Windows 客户端已连接')
  const workspace=device.workspaces[0], remote=device.device_id
  snapshot={...snapshot, active_device_id:remote}
  const envelope = extra=>({protocol_version:'2.0',control_generation:0,request_id:randomUUID(),
    voice_session_id:'voice-execution-check', dsh_session_id:'dsh-execution-probe',epoch:1,
    execution_snapshot:snapshot,authorization_window:['voice-execution-check',1],authorization_sequence:1,...extra})
  await api(prefix+'session.open',envelope())
  const agent=ctx.agents.get('dsh-execution-probe')
  const activation={activation_id:'execution-probe-activation',context_revision:0}
  await control('execution-binding',{...envelope(),...activation})
  await api(prefix+'wake',envelope(activation))
  ctx.approval.setPolicy(agent,'ask')
  const timings=[]
  const invoke=async(name,args,signal=new AbortController().signal)=>{
    console.log('EXECUTION_PROBE_START '+name)
    const start=performance.now()
    const result=await executeTool(agent.ctx.tools,{name,arguments:args,agent,callId:llm.ToolCallId(randomUUID()),signal})
    timings.push({name,ms:performance.now()-start,error:result.isError})
    console.log('EXECUTION_PROBE_END '+name+' '+result.isError)
    return result
  }
  const call=async(name,args,signal)=>{
    const result=await invoke(name,args,signal)
    assert.equal(result.isError,false,`${name}: ${JSON.stringify(result)}`)
    return result.value
  }
  try {
    for (const name of ['read','read_image','write','edit','glob','grep','pwsh','office_render','office_convert','office_recalculate']) {
      const tool=agent.ctx.tools.get(name,agent)
      assert.equal(tool.parameters.properties.device_id.type,'string',`${name} 必须向模型提供单次设备字段`)
      assert.ok(!tool.parameters.required?.includes('device_id'),`${name} 的设备字段必须可省略`)
    }
    assert.equal(agent.ctx.tools.get('pwsh',agent).parameters.properties.run_in_background.type,'boolean')
    const initial=await call('execution_context',{})
    assert.match(JSON.stringify(initial),new RegExp(remote),'默认初始设备必须为当前客户端')
    assert.equal(ctx.tools.get('device_terminal',agent),undefined)
    assert.equal(ctx.tools.get('plugin_manager',agent),undefined)
    const created=await call('write',{file_path:'roundtrip.txt',content:'one\ntwo 中文\nthree\n'})
    assert.equal(created.execution_device,remote)
    const read=await call('read',{file_path:'roundtrip.txt',offset:2,limit:1})
    assert.match(JSON.stringify(read),/two 中文/u)
    await call('edit',{file_path:'roundtrip.txt',old_string:'two 中文',new_string:'changed 中文'})
    assert.match(JSON.stringify(await call('grep',{pattern:'changed',path:'.'})),/roundtrip\.txt/u)
    assert.match(JSON.stringify(await call('glob',{pattern:'**/*.txt'})),/roundtrip\.txt/u)
    const content='large 参数传输\n'.repeat(8000)
    await call('write',{file_path:'large.txt',content})
    assert.match(JSON.stringify(await call('read',{file_path:'large.txt',offset:7999,limit:2})),/large 参数传输/u)
    const output=await call('pwsh',{command:"Write-Output 'ORDINARY_REMOTE_OK'; Start-Sleep -Milliseconds 250; [Console]::Error.WriteLine('STDERR_REMOTE_OK')",description:'静默打印验收文本'})
    assert.equal(output.exitCode,0,JSON.stringify(output))
    assert.match(output.stdout.text,/ORDINARY_REMOTE_OK/u)
    assert.match(output.stderr.text,/STDERR_REMOTE_OK/u)
    assert.equal(output.account_scope,'ordinary-user-no-process-sandbox')
    assert.ok(received.findLast(row=>row.body.tool==='pwsh').events.some(event=>event.phase==='output' && event.text.includes('ORDINARY_REMOTE_OK')),'真实输出事件须通过原业务连接交付')
    const explicit=await call('pwsh',{command:'Start-Sleep -Seconds 2; Write-Output BACKGROUND_COMPLETED',description:'显式后台语义验收',run_in_background:true})
    assert.equal(explicit.kind,'background');assert.equal(typeof explicit.jobId,'string')
    assert.equal(ctx.jobs.get(explicit.jobId,agent.id).status,'running')
    await ctx.jobs.wait(explicit.jobId,6000,agent.id)
    assert.match(JSON.stringify(await call('job_output',{job_id:explicit.jobId})),/BACKGROUND_COMPLETED/u)
    const promoted=await call('pwsh',{command:'Write-Output FOREGROUND_STARTED; Start-Sleep -Seconds 3; Write-Output PROMOTED_COMPLETED',description:'前台超时转后台语义验收',timeoutMs:1000})
    assert.equal(promoted.kind,'promoted',JSON.stringify(promoted));assert.equal(promoted.timeoutMs,1000)
    await ctx.jobs.wait(promoted.jobId,6000,agent.id)
    assert.match(JSON.stringify(await call('job_output',{job_id:promoted.jobId})),/PROMOTED_COMPLETED/u)
    if(process.env.VOICE_EXECUTION_DOCUMENTS) {
      const files=['probe.docx','probe.xlsx','probe.png'], names=new Map(files.map(name=>[name,`fixture-${randomUUID()}-${name}`]))
      for(const name of files) {
        const bytes=await readFile(join(process.env.VOICE_EXECUTION_DOCUMENTS,name))
        const ref=await ctx.get('attachments').saveFile({name,data:bytes})
        const receipt=await call('device_file',{action:'write',device_id:remote,path:win32.join(workspace.path,names.get(name)),attachment:ref})
        for(let i=0; i<240 && ['running','stopping'].includes(ctx.jobs.get(receipt.job_id,agent.id)?.status); i++) await new Promise(r=>setTimeout(r,25))
        assert.equal((await call('approval_job_result',{job_id:receipt.job_id})).status,'completed')
      }
      const image=await invoke('read_image',{file_path:names.get('probe.png')})
      assert.equal(image.isError,false,JSON.stringify(image))
      assert.ok(image.content.some(block=>block.type==='image'),'原生图片投影必须保留')
      await call('skill',{name:'office'})
      const before=JSON.stringify(await call('execution_context',{}))
      const rendered=await invoke('office_render',{input:names.get('probe.docx'),pages:[1],dpi:72})
      assert.equal(rendered.isError,false,JSON.stringify(rendered))
      assert.ok(rendered.content.some(block=>block.type==='image'))
      const sourceCalls=()=>received.filter(row=>row.path.endsWith('/device.file') && row.body.action==='read' && row.body.path?.endsWith(names.get('probe.docx')))
      const converted=await call('office_convert',{input:names.get('probe.docx'),format:'txt'})
      assert.match(converted.file,/voice-output-/u)
      assert.match(JSON.stringify(await call('read',{file_path:converted.file})),/Client document round trip/u)
      assert.ok(sourceCalls().at(-1).body.known_version,'后续文档调用必须验证已知来源版本，缓存不取代访问授权')
      const recalculated=await call('office_recalculate',{input:names.get('probe.xlsx'),format:'xlsx'})
      assert.match(recalculated.file,/voice-output-/u)
      const inspected=await call('pwsh',{command:`$p='${recalculated.file.replaceAll("'","''")}'; if(Test-Path -LiteralPath $p){Write-Output CLIENT_ARTIFACT_AVAILABLE}else{exit 2}`,
        description:'核对客户端已交付的 Office 临时产物'})
      assert.equal(inspected.exitCode,0)
      assert.match(inspected.stdout.text,/CLIENT_ARTIFACT_AVAILABLE/u)
      assert.equal(JSON.stringify(await call('execution_context',{})),before,'内部转换与暂存不能改变默认上下文')
    }
    // 单次覆盖不改变默认；同名相对路径不得串用另一设备的 cwd。
    const localFile=join(temporary,'workspace','local-probe.txt')
    await writeFile(localFile,'CORE_LOCAL_ONLY')
    assert.match(JSON.stringify(await call('read',{device_id:'local',file_path:localFile})),/CORE_LOCAL_ONLY/u)
    assert.equal(JSON.stringify(await call('execution_context',{})),JSON.stringify(initial))
    const coreCwd=ctx.get('workingDirectory').get(agent.session), sub=join(coreCwd,'scope-subdirectory')
    await mkdir(sub);await ctx.get('workingDirectory').set(agent,sub)
    await call('execution_context',{device_id:'local'})
    await rename(sub,sub+'-before-replacement');await mkdir(sub)
    assert.equal((await invoke('write',{file_path:'MUST_NOT_EXIST_CORE.txt',content:'unsafe'})).isError,true)
    assert.equal((await call('execution_context',{})).confirmation_required,true)
    await call('execution_context',{device_id:'local'})
    await call('write',{file_path:'core-scope-confirmed.txt',content:'CORE_SCOPE_CONFIRMED'})
    await ctx.get('workingDirectory').set(agent,coreCwd)
    await call('execution_context',{device_id:remote})
    // 恢复默认跟随，以继续验证非 Agent 的交互设备变化。
    await api(prefix+'session.cancel',envelope())
    await agent.whenIdle();activation.activation_id='execution-probe-next'
    await control('execution-binding',{...envelope(),...activation})
    await api(prefix+'wake',envelope(activation))
    // 非 Agent 默认跟随变更必须持续截断，显式单次覆盖不能解除。
    snapshot={...snapshot,sequence:snapshot.sequence+1,active_device_id:'local'}
    await api(prefix+'approval.window',envelope())
    assert.equal((await invoke('write',{file_path:'MUST_NOT_EXIST.txt',content:'bad'})).isError,true)
    await call('execution_context',{})
    assert.equal((await invoke('glob',{pattern:'**/*'})).isError,true)
    await call('read',{device_id:remote,file_path:'roundtrip.txt'})
    assert.equal((await invoke('glob',{pattern:'**/*'})).isError,true)
    await call('execution_context',{device_id:remote})
    await call('glob',{pattern:'**/*'})
    // 取消后等待原操作真实终态；客户端不以请求已送出冒充停止。
    const cancellation=new AbortController()
    const command=invoke('pwsh',{command:'Start-Sleep -Seconds 30; Write-Output UNEXPECTED_LATE_OUTPUT',description:'验证静默命令取消'},cancellation.signal)
    setTimeout(()=>cancellation.abort(new Error('验收取消')),500)
    const interrupted=await command
    assert.equal(interrupted.isError,true)
    const original=received.findLast(row=>row.path.endsWith('/device.execution') && row.body.tool==='pwsh')
    assert.ok(original)
    for(let i=0; !original.response && i<240; i++) await new Promise(r=>setTimeout(r,25))
    assert.equal(original.response?.task?.status,'succeeded','原命令必须取得实际终态回执')
    const cancelled=original.response.task.result
    assert.equal(cancelled.aborted,true,JSON.stringify(cancelled))
    assert.doesNotMatch(cancelled.stdout.text,/UNEXPECTED_LATE_OUTPUT/u)
    const child=await ctx.subagents.startActivation({provider:'spawn',parent:agent,childId:'dsh-execution-probe-child',
      name:'execution-child',label:'设备执行继承验收',cwd:ctx.get('workingDirectory').get(agent.session),agentPreset:'standard',
      agentOptions:{provider:'mock',model:'local-test'},prompt:[{type:'text',text:'等待隔离验收结束。'}],signal:new AbortController().signal,delivery:'caller'})
    void child.result.catch(()=>undefined)
    const childAgent=ctx.agents.get(child.childId)
    try {
      await call('execution_context',{device_id:'local'})
      const result=await executeTool(childAgent.ctx.tools,{name:'read',arguments:{file_path:'roundtrip.txt'},agent:childAgent,
        callId:llm.ToolCallId(randomUUID()),signal:new AbortController().signal})
      assert.equal(result.isError,false,JSON.stringify(result));assert.equal(result.value.execution_device,remote)
    } finally {await child.dispose()}
    await call('execution_context',{device_id:remote})
    if(process.env.VOICE_EXECUTION_MUTATOR && process.env.VOICE_EXECUTION_PYTHON) {
      const mutate=action=>promisify(execFile)(process.env.VOICE_EXECUTION_PYTHON,['-B','-X','utf8',process.env.VOICE_EXECUTION_MUTATOR,action],{windowsHide:true,timeout:30000})
      const disconnected=invoke('pwsh',{command:"Write-Output ('DISCONNECT_PID='+$PID); Start-Sleep -Seconds 30; [IO.File]::WriteAllText((Join-Path (Get-Location) 'MUST_NOT_REPLAY.txt'),'late')",description:'断线不得重派原命令验收'})
      let original,pid
      for(let i=0;!pid && i<240;i++) {
        original=received.findLast(row=>row.body.tool==='pwsh')
        pid=original?.events?.map(event=>event.text??'').join('').match(/DISCONNECT_PID=(\d+)/u)?.[1]
        if(!pid) await new Promise(r=>setTimeout(r,25))
      }
      assert.ok(pid,'断线前必须取得真实进程的输出事实')
      await mutate('reconnect')
      const unknown=await disconnected
      assert.equal(unknown.isError,true);assert.match(JSON.stringify(unknown),/unknown|未确认|失效/u)
      snapshot=await control('execution-snapshot')
      await api(prefix+'approval.window',envelope())
      assert.equal((await call('execution_context',{})).confirmation_required,false,'同一物理工作区重连保留确认')
      await call('read',{file_path:'roundtrip.txt'})
      const stopped=await call('pwsh',{command:`if(Get-Process -Id ${pid} -ErrorAction SilentlyContinue){Write-Output OWNED_PROCESS_STILL_RUNNING;exit 2}else{Write-Output OWNED_PROCESS_STOPPED}`,description:'断线后核对受管进程清理'})
      assert.equal(stopped.exitCode,0);assert.match(stopped.stdout.text,/OWNED_PROCESS_STOPPED/u)
      assert.equal((await control('execution-task',{request_id:randomUUID(),operation:'file.stat',arguments:{path:win32.join(workspace.path,'MUST_NOT_REPLAY.txt')}})).status,'failed')
      await mutate('replace-workspace')
      assert.equal((await invoke('write',{file_path:'MUST_NOT_EXIST_AFTER_REPLACEMENT.txt',content:'unsafe'})).isError,true)
      assert.equal((await call('execution_context',{})).confirmation_required,true)
      assert.equal((await invoke('glob',{pattern:'**/*'})).isError,true)
      await call('execution_context',{device_id:remote})
      await call('write',{file_path:'restored-scope.txt',content:'SCOPE_CONFIRMED'})
    }
    const verified=await control('execution-task',{request_id:randomUUID(),operation:'file.stat',arguments:{path:win32.join(workspace.path,process.env.VOICE_EXECUTION_MUTATOR?'restored-scope.txt':'roundtrip.txt')}})
    assert.equal(verified.status,'succeeded')
    await writeFile(join(temporary,'execution-metrics.json'),JSON.stringify({timings,workspace,remote},null,2))
    const transfers=received.filter(row=>row.path.includes('/device.file') && row.ms!==undefined).map(row=>({action:row.body.action,ms:row.ms,bytes:row.bytes,version_check:row.body.known_version!==undefined}))
    await writeFile(process.env.VOICE_EXECUTION_ACCEPTANCE.replace(/state\.json$/u,'result.json'),JSON.stringify({passed:true,timings,transfers,remote,workspace},null,2))
    console.log('REAL_DEVICE_EXECUTION_PASSED '+JSON.stringify(timings))
  } finally {
    await api(prefix+'session.cancel',envelope())
    await agent.whenIdle()
    await api(prefix+'session.retire',envelope())
  }
}
