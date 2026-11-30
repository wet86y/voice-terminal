/** Execute one real native batch while keeping assertions focused on its correlated result. */
export async function executeTool(tools, { name, arguments: args, agent, callId, signal }) {
  const toolSet = agent ? await tools.resolve({ agent, modelSelection: agent.model.current(), signal }) : undefined
  try {
    const batch = await tools.execute({ calls: [{ type: 'tool-call', id: callId, name, arguments: JSON.stringify(args) }],
      ...(agent ? { agent } : {}), signal, ...(toolSet ? { toolSet } : {}) })
    const result = batch.results.find(item => item.callId === callId)
    if (!result) throw new Error('Real executor did not settle the requested call')
    return { ...result.result, additionalContexts: batch.additionalContexts }
  } finally { toolSet?.dispose() }
}
