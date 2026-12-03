// 使用正式审批作业实现；夹具可以等待终态，产品调用仍立即返回待批编号。

export function approvalHarness(binding, approve, ApprovalJobs) {
  const pending = new Map(), tools = new Map()
  const policy = { config: {}, overrideOf() {} }
  const context = { get(name) { return name === 'approval' ? policy : name === 'jobs' ? registry : undefined } }
  const registry = { start(spec) {
    const id = 'approval-fixture-' + (pending.size + 1)
    const job = spec.run({ id, updateProgress() {} })
    pending.set(id, job.done)
    return id
  } }
  binding.actionQueue = Promise.resolve()
  binding.actionSeq = 0
  binding.callbacks = { signal: new AbortController().signal, async send(_url, payload) {
    const activity = payload.activity
    if (activity.phase === 'started') {
      const result = await approve({ toolName: activity.tool_name, reason: activity.text })
      if (result !== null) binding.pendingApprovals.get(activity.approval_id)?.settle(result === 'allowed-once' ? result : 'rejected')
    }
    return { result: 'accepted' }
  } }
  const jobs = new ApprovalJobs(context, binding)
  jobs.installResultTool({ tools: { register(tool) { tools.set(tool.name, tool) }, guard() {} } })
  const resultTool = tools.get('approval_job_result')
  return { submit: jobs.submit, jobs, resultTool, completion: id => pending.get(id),
    async finish(value, exec) {
      if (!value.job_id) return value
      await pending.get(value.job_id)
      const result = await resultTool.execute({ job_id: value.job_id }, exec)
      if (result.status !== 'completed') throw new Error(result.error ?? '设备操作未获授权；未获一次性批准')
      return result.outcome
    },
  }
}
