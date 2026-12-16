import { createHash } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { Worker } from './external-mcp.mjs'

const worker = new Worker(process.env.MCP_PLATFORM_URL, process.env.MCP_REGISTRATION_TOKEN, {
  description: 'Node.js 外部 MCP 音视频/文件处理示例',
})

worker.tool({
  name: 'inspect_media',
  description: '接收上传的视频或音频文件，计算摘要并生成 Markdown 报告',
  input_schema: {
    type: 'object',
    properties: {
      language: { type: 'string', description: '输出语言，默认 zh' },
    },
    additionalProperties: false,
  },
  input_files: [
    {
      field: 'media',
      description: '待处理的视频或音频文件（如 MP4 / MP3 / WAV）',
      required: true,
      accept: ['video/*', 'audio/*'],
    },
  ],
  example: { language: 'zh' },
  returns: '返回文件元信息、SHA-256 及 Markdown 报告下载链接。',
  timeout_seconds: 120,
  side_effects: false,
}, async ({ language = 'zh' }, { inputFile, downloadInputToFile, reportProgress, uploadFile }) => {
  const media = inputFile('media')
  await reportProgress(0.1, { total: 1, message: '正在下载输入文件' })
  // 流式落盘到临时目录（调用结束后自动清理；若用于异步长任务，可传自定义路径保留）
  const localPath = await downloadInputToFile(media)
  await reportProgress(0.6, { total: 1, message: '正在分析媒体内容' })
  const hash = createHash('sha256')
  for await (const chunk of createReadStream(localPath)) {
    hash.update(chunk)
  }
  const sha256 = hash.digest('hex')
  const report = Buffer.from(
    `# 媒体分析报告 (${language})\n\n` +
    `- 文件名：\`${media.filename}\`\n` +
    `- 类型：\`${media.contentType}\`\n` +
    `- 大小：\`${media.sizeBytes}\` bytes\n` +
    `- SHA-256：\`${sha256}\`\n`,
    'utf8',
  )
  await uploadFile(report, { filename: 'report.md', contentType: 'text/markdown' })
  await reportProgress(1, { total: 1, message: '处理完成' })
  return {
    language,
    filename: media.filename,
    content_type: media.contentType,
    size_bytes: media.sizeBytes,
    sha256,
  }
})

const stop = new AbortController()
process.once('SIGINT', () => stop.abort())
process.once('SIGTERM', () => stop.abort())
await worker.run({ signal: stop.signal })
