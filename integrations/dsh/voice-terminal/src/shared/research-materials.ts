import { extname } from 'node:path'
import type { FileAttachmentRef } from '@deepseek-ai/dsh-attachment'

/** 仅由桥接注入的已授权材料，不属于模型参数；私有研究只消费服务端附件。 */
export interface ResearchMaterial {
  argument: string
  source_path: string
  device_id: string
  workspace_id: string
  version: string
  attachment: FileAttachmentRef
}
export function researchFileProfile(path: string) {
  const extension = extname(path)
  const parsed = /\.(pdf|docx?|pptx?|png|jpe?g|webp|gif|bmp|tiff?)$/iu.test(extension)
  const maximum = /\.(png|jpe?g|webp|gif|bmp|tiff?)$/iu.test(extension) ? 64 : parsed ? 100 : 32
  return {maximumBytes: maximum * 1024 * 1024, purpose: parsed ? 'rich_layout_recognition' : 'user_data'}
}
