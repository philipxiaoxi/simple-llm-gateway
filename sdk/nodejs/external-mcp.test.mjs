import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { Worker } from './external-mcp.mjs'

test('registers, executes and reports, then re-registers after removal', async () => {
  const stop = new AbortController()
  let registrations = 0
  let claimed = false
  let reported = false
  let released = false
  let instanceId
  const errors = []
  const server = createServer(async (req, res) => {
    const send = (status, payload) => {
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.end(payload ? JSON.stringify(payload) : '')
    }
    try {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : null
      if (req.url.endsWith('/instances')) {
        assert.equal(req.headers.authorization, 'Bearer fake-registration')
        if (instanceId) assert.equal(body.instance_id, instanceId)
        instanceId = body.instance_id
        assert.equal(body.tools[0].name, 'echo')
        registrations++
        send(201, { lease_token: `lease-${registrations}`, heartbeat_seconds: 0.05 })
      } else if (req.method === 'DELETE') {
        released = true
        send(204)
      } else if (req.url.endsWith('/claims') && !claimed) {
        claimed = true
        assert.equal(req.headers.authorization, 'Bearer lease-1')
        send(200, { operation: 'echo', arguments: { text: 'test' }, dispatch_id: 'dispatch', call_id: 'call', deadline_at: new Date(Date.now() + 3000).toISOString() })
      } else if (req.url.endsWith('/result')) {
        assert.deepEqual(body, { dispatch_id: 'dispatch', ok: true, result: { text: 'test' } })
        reported = true
        send(204)
      } else if (req.headers.authorization === 'Bearer lease-1' && reported) {
        send(410, { detail: { error: { type: 'registration_missing' } } })
      } else {
        send(204)
        if (registrations === 2) stop.abort()
      }
    } catch (error) {
      errors.push(error)
      send(500)
      stop.abort()
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    const worker = new Worker(`http://127.0.0.1:${server.address().port}`, 'fake-registration')
    worker.tool({ name: 'echo', description: 'Echo', input_schema: { type: 'object' } }, async ({ text }) => ({ text }))
    await worker.run({ signal: AbortSignal.any([stop.signal, AbortSignal.timeout(7000)]) })
    assert.deepEqual(errors, [])
    assert.equal(registrations, 2)
    assert(reported)
    assert(released)
  } finally {
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
  }
})

test('streams binary inputs to temp file and cleans up after execution', async () => {
  const stop = new AbortController()
  const payloadBytes = Buffer.from([0x00, 0x01, 0x02, 0xff, 0x6d, 0x70, 0x34])
  let claimed = false
  let reportedBody = null
  let tempPath = null
  const errors = []
  const server = createServer(async (req, res) => {
    const send = (status, payload) => {
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.end(payload ? JSON.stringify(payload) : '')
    }
    try {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      if (req.url.endsWith('/instances')) {
        send(201, { lease_token: 'lease-bin', heartbeat_seconds: 10 })
      } else if (req.method === 'DELETE') {
        send(204)
      } else if (req.url.endsWith('/claims') && !claimed) {
        claimed = true
        send(200, {
          operation: 'inspect_media',
          arguments: { language: 'zh' },
          inputs: [{
            field: 'media',
            file_id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            filename: 'clip.mp4',
            content_type: 'video/mp4',
            size_bytes: payloadBytes.length,
            download_path: '/instances/inst/calls/call/inputs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            expires_at: new Date(Date.now() + 60_000).toISOString(),
          }],
          dispatch_id: 'dispatch-bin',
          call_id: 'call',
          deadline_at: new Date(Date.now() + 5000).toISOString(),
        })
      } else if (req.method === 'GET' && req.url.endsWith('/inputs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')) {
        assert.equal(req.headers.authorization, 'Bearer lease-bin')
        assert.equal(req.headers['x-dispatch-id'], 'dispatch-bin')
        res.writeHead(200, { 'Content-Type': 'video/mp4' })
        res.end(payloadBytes)
      } else if (req.url.endsWith('/result')) {
        reportedBody = JSON.parse(Buffer.concat(chunks))
        send(204)
        stop.abort()
      } else {
        send(204)
      }
    } catch (error) {
      errors.push(error)
      send(500)
      stop.abort()
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    const worker = new Worker(`http://127.0.0.1:${server.address().port}`, 'fake-registration')
    worker.tool({
      name: 'inspect_media',
      description: 'Inspect media',
      input_schema: { type: 'object', properties: { language: { type: 'string' } } },
      input_files: [{ field: 'media', required: true, accept: ['video/*'] }],
    }, async ({ language }, { inputFile, downloadInputToFile }) => {
      const media = inputFile('media')
      assert.equal(media.filename, 'clip.mp4')
      tempPath = await downloadInputToFile(media)
      const content = await readFile(tempPath)
      assert.deepEqual(content, payloadBytes)
      return { language, size: content.length }
    })
    await worker.run({ signal: AbortSignal.any([stop.signal, AbortSignal.timeout(7000)]) })
    assert.deepEqual(errors, [])
    assert.deepEqual(reportedBody, { dispatch_id: 'dispatch-bin', ok: true, result: { language: 'zh', size: payloadBytes.length } })
    assert(tempPath && !existsSync(tempPath), 'auto-created temp file should be cleaned up')
  } finally {
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
  }
})

test('supports multiple inputs, downloadInput stream, explicit dest persistence, and uploadFile output', async () => {
  const stop = new AbortController()
  const outDir = await mkdtemp(join(tmpdir(), 'ext-mcp-test-keep-'))
  const persistedPath = join(outDir, 'nested', 'track1.mp3')
  const track1 = Buffer.from('ID3-track-1')
  const track2 = Buffer.from('ID3-track-2-longer')
  let uploadedOutput = null
  let reportedBody = null
  let claimed = false
  const errors = []
  const server = createServer(async (req, res) => {
    const send = (status, payload) => {
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.end(payload ? JSON.stringify(payload) : '')
    }
    try {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      const base = `http://127.0.0.1:${server.address().port}`
      if (req.url.endsWith('/instances')) {
        send(201, { lease_token: 'lease-multi', heartbeat_seconds: 10 })
      } else if (req.method === 'DELETE') {
        send(204)
      } else if (req.url.endsWith('/claims') && !claimed) {
        claimed = true
        send(200, {
          operation: 'mix',
          arguments: { title: 'podcast' },
          inputs: [
            {
              field: 'tracks',
              file_id: '11111111111111111111111111111111',
              filename: 't1.mp3',
              content_type: 'audio/mpeg',
              size_bytes: track1.length,
              download_path: '/instances/inst/calls/call/inputs/11111111111111111111111111111111',
              expires_at: new Date(Date.now() + 60_000).toISOString(),
            },
            {
              field: 'tracks',
              file_id: '22222222222222222222222222222222',
              filename: 't2.mp3',
              content_type: 'audio/mpeg',
              size_bytes: track2.length,
              download_path: '/instances/inst/calls/call/inputs/22222222222222222222222222222222',
              expires_at: new Date(Date.now() + 60_000).toISOString(),
            },
          ],
          dispatch_id: 'dispatch-multi',
          call_id: 'call',
          deadline_at: new Date(Date.now() + 5000).toISOString(),
        })
      } else if (req.method === 'GET' && req.url.endsWith('/inputs/11111111111111111111111111111111')) {
        res.writeHead(200, { 'Content-Type': 'audio/mpeg' })
        res.end(track1)
      } else if (req.method === 'GET' && req.url.endsWith('/inputs/22222222222222222222222222222222')) {
        res.writeHead(200, { 'Content-Type': 'audio/mpeg' })
        res.end(track2)
      } else if (req.method === 'POST' && req.url.endsWith('/artifacts')) {
        send(201, {
          artifact_id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          upload_url: `${base}/v1/external-mcp/artifacts/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/upload`,
          upload_token: 'up-tok',
          expires_at: new Date(Date.now() + 60_000).toISOString(),
        })
      } else if (req.method === 'PUT' && req.url.endsWith('/upload')) {
        assert.equal(req.headers.authorization, 'Bearer up-tok')
        uploadedOutput = Buffer.concat(chunks)
        send(204)
      } else if (req.url.endsWith('/result')) {
        reportedBody = JSON.parse(Buffer.concat(chunks))
        send(204)
        stop.abort()
      } else {
        send(204)
      }
    } catch (error) {
      errors.push(error)
      send(500)
      stop.abort()
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    const worker = new Worker(`http://127.0.0.1:${server.address().port}`, 'fake-registration')
    worker.tool({
      name: 'mix',
      description: 'Mix audio tracks',
      input_schema: { type: 'object', properties: { title: { type: 'string' } } },
      input_files: [{ field: 'tracks', required: true, multiple: true, accept: ['audio/*'] }],
    }, async ({ title }, { inputFiles, downloadInput, downloadInputToFile, uploadFile }) => {
      const tracks = inputFiles('tracks')
      assert.equal(tracks.length, 2)
      const saved = await downloadInputToFile(tracks[0], persistedPath)
      assert.equal(saved, persistedPath)
      const secondResp = await downloadInput(tracks[1].fileId)
      const secondBytes = Buffer.from(await secondResp.arrayBuffer())
      const merged = Buffer.concat([await readFile(saved), secondBytes])
      await uploadFile(merged, { filename: `${title}.mp3`, contentType: 'audio/mpeg' })
      return { title, totalBytes: merged.length }
    })
    await worker.run({ signal: AbortSignal.any([stop.signal, AbortSignal.timeout(7000)]) })
    assert.deepEqual(errors, [])
    assert.deepEqual(reportedBody, {
      dispatch_id: 'dispatch-multi',
      ok: true,
      result: { title: 'podcast', totalBytes: track1.length + track2.length },
      artifact_ids: ['aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'],
    })
    assert.deepEqual(uploadedOutput, Buffer.concat([track1, track2]))
    assert.equal(existsSync(persistedPath), true, 'explicit destination path should persist after execution')
    assert.deepEqual(await readFile(persistedPath), track1)
  } finally {
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
    await rm(outDir, { recursive: true, force: true })
  }
})

test('survives transient heartbeat 502, skips PUT on sha256 artifact reuse, and reports progress', async () => {
  const stop = new AbortController()
  let claimed = false
  let heartbeatErrors = 0
  let putUploads = 0
  let progressUpdates = []
  let reportedBody = null
  const errors = []
  const server = createServer(async (req, res) => {
    const send = (status, payload) => {
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.end(payload ? JSON.stringify(payload) : '')
    }
    try {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      if (req.url.endsWith('/instances')) {
        send(201, { lease_token: 'lease-resilient', heartbeat_seconds: 0.04 })
      } else if (req.method === 'PUT' && req.url.endsWith('/lease')) {
        if (heartbeatErrors < 1) {
          heartbeatErrors++
          send(502, { detail: { error: { type: 'bad_gateway' } } })
        } else {
          send(200, { lease_token: 'lease-resilient', heartbeat_seconds: 0.04 })
        }
      } else if (req.method === 'DELETE') {
        send(204)
      } else if (req.url.endsWith('/claims') && !claimed) {
        claimed = true
        send(200, {
          operation: 'gpu_job',
          arguments: {},
          dispatch_id: 'dispatch-resilient',
          call_id: 'call-resilient',
          deadline_at: new Date(Date.now() + 5000).toISOString(),
        })
      } else if (req.method === 'POST' && req.url.endsWith('/progress')) {
        progressUpdates.push(JSON.parse(Buffer.concat(chunks)))
        send(204)
      } else if (req.method === 'POST' && req.url.endsWith('/artifacts')) {
        const spec = JSON.parse(Buffer.concat(chunks))
        assert.equal(spec.sha256.length, 64)
        send(201, { artifact_id: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', reused: true, upload_url: null, upload_token: null })
      } else if (req.method === 'PUT' && req.url.endsWith('/upload')) {
        putUploads++
        send(204)
      } else if (req.url.endsWith('/result')) {
        reportedBody = JSON.parse(Buffer.concat(chunks))
        send(204)
        stop.abort()
      } else {
        send(204)
      }
    } catch (error) {
      errors.push(error)
      send(500)
      stop.abort()
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    const worker = new Worker(`http://127.0.0.1:${server.address().port}`, 'fake-registration')
    worker.tool({ name: 'gpu_job', description: 'GPU', input_schema: { type: 'object' } }, async (_args, { reportProgress, uploadFile }) => {
      await reportProgress(0.5, { total: 1, message: 'halfway' })
      await new Promise(resolve => setTimeout(resolve, 120))
      await uploadFile(Buffer.from('cached-stem'), { filename: 'vocals.wav', contentType: 'audio/wav' })
      return { done: true }
    })
    await worker.run({ signal: AbortSignal.any([stop.signal, AbortSignal.timeout(7000)]) })
    assert.deepEqual(errors, [])
    assert.equal(heartbeatErrors, 1)
    assert.equal(putUploads, 0, 'reused artifact should skip PUT upload')
    assert.equal(progressUpdates.length, 1)
    assert.equal(progressUpdates[0].message, 'halfway')
    assert.deepEqual(reportedBody, {
      dispatch_id: 'dispatch-resilient',
      ok: true,
      result: { done: true },
      artifact_ids: ['bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'],
    })
  } finally {
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
  }
})
