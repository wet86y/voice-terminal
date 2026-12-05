import test from 'node:test'
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {ResearchFiles} from '../../../../.local/build/dsh/bundles/voice-terminal-test/lib/presearch/files.js'
import {ResearchStore} from '../../../../.local/build/dsh/bundles/voice-terminal-test/lib/presearch/store.js'
import {DeviceExecution} from '../../../../.local/build/dsh/bundles/voice-terminal-test/lib/bridge/device-execution.js'

test('私有研究只读取已捕获附件，同内容上传缓存保留各设备来源',async()=>{
  const store=new ResearchStore(':memory:'),original=globalThis.fetch,bytes=Buffer.from('isolated client document')
  const attachment={attachmentId:'sha256:'+createHash('sha256').update(bytes).digest('hex'),name:'client.pdf',bytes:bytes.length}
  let uploads=0,reads=0
  globalThis.fetch=async()=>{++uploads;return new Response(JSON.stringify({id:'captured-file',created_at:Date.now()/1000}))}
  const service=new ResearchFiles(store,'https://example.invalid',async()=>'fixture-key',new AbortController().signal,
    {async *readFileStream(ref){assert.equal(ref.attachmentId,attachment.attachmentId);++reads;yield bytes}})
  const material={argument:'client.pdf',source_path:'D:\\client\\client.pdf',device_id:'first',workspace_id:'workspace',version:'v1',attachment}
  try {
    const [first]=await service.prepare(['client.pdf'],'MUST_NOT_READ_CORE_WORKSPACE',new AbortController().signal,[material])
    const [second]=await service.prepare(['client.pdf'],'MUST_NOT_READ_CORE_WORKSPACE',new AbortController().signal,[{...material,device_id:'second',version:'v2'}])
    assert.equal(uploads,1);assert.equal(reads,2)
    assert.equal(first.device_id,'first');assert.equal(second.device_id,'second');assert.equal(second.version,'v2')
    assert.equal(first.file_id,second.file_id);assert.equal(second.path,material.source_path)
    await assert.rejects(service.prepare(['other.pdf'],'MUST_NOT_READ_CORE_WORKSPACE',new AbortController().signal,[material]),/原授权/u)
  } finally {globalThis.fetch=original;await service.settled();store.close()}
})

test('捕获研究文档的缓存不能代替客户端本次来源访问授权',async()=>{
  let denied=false;const calls=[]
  const binding={transferFile:async args=>{calls.push(args);if(denied)throw Error('来源访问拒绝');return args.known_version
    ?{not_modified:true,source_version:'v1'}:{source_version:'v1',attachment:{attachmentId:'sha256:'+'a'.repeat(64),name:'client.pdf',bytes:3}}}}
  const execution=new DeviceExecution(binding,{})
  execution.prepare=async()=>({device_id:'client',workspace_id:'workspace',scope_id:'scope',path:'D:\\client',cwd:'D:\\client'})
  const exec={agent:{},signal:new AbortController().signal}
  const first=await execution.captureResearchFiles(['client.pdf'],exec)
  const second=await execution.captureResearchFiles(['client.pdf'],exec)
  assert.equal(first[0].device_id,'client');assert.equal(second[0].attachment.attachmentId,first[0].attachment.attachmentId)
  assert.equal(calls[1].known_version,'v1');denied=true
  await assert.rejects(execution.captureResearchFiles(['client.pdf'],exec),/来源访问拒绝/u)
  assert.equal(calls.length,3)
})
