import http from 'node:http'
import { createReadStream } from 'node:fs'
import { stat } from 'node:fs/promises'
import { extname, join, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT_DIR = resolve(fileURLToPath(new URL('.', import.meta.url)))
const DIST_DIR = join(ROOT_DIR, 'dist')
const HOST = process.env.HOST || '0.0.0.0'
const PORT = Number(process.env.PORT || '5173')
const API_UPSTREAM = new URL(process.env.API_UPSTREAM || 'http://api:8000')

const MIME_TYPES = new Map([
  ['.html', 'text/html; charset=utf-8'],
  ['.js', 'text/javascript; charset=utf-8'],
  ['.mjs', 'text/javascript; charset=utf-8'],
  ['.css', 'text/css; charset=utf-8'],
  ['.json', 'application/json; charset=utf-8'],
  ['.svg', 'image/svg+xml'],
  ['.ico', 'image/x-icon'],
  ['.txt', 'text/plain; charset=utf-8'],
])

function proxyToApi(req, res) {
  let completed = false
  const finishWithError = () => {
    if (completed) return
    completed = true
    if (!res.headersSent) {
      res.writeHead(502, {
        'content-type': 'application/json; charset=utf-8',
        'cache-control': 'no-store',
      })
      res.end('{"status":"unavailable"}')
      return
    }
    res.end()
  }

  const upstreamRequest = http.request(
    {
      protocol: API_UPSTREAM.protocol,
      hostname: API_UPSTREAM.hostname,
      port: API_UPSTREAM.port || 80,
      method: req.method,
      path: req.url || '/',
      headers: {
        ...req.headers,
        host: API_UPSTREAM.host,
      },
      timeout: 5000,
    },
    (upstreamResponse) => {
      completed = true
      res.writeHead(upstreamResponse.statusCode || 502, upstreamResponse.headers)
      upstreamResponse.pipe(res)
    },
  )

  upstreamRequest.on('timeout', () => {
    upstreamRequest.destroy(new Error('upstream timeout'))
  })
  upstreamRequest.on('error', finishWithError)
  req.pipe(upstreamRequest)
}

async function serveStatic(req, res) {
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.writeHead(405, {
      'content-type': 'text/plain; charset=utf-8',
      allow: 'GET, HEAD',
    })
    res.end('Method Not Allowed')
    return
  }

  let pathname = '/'
  try {
    pathname = decodeURIComponent(new URL(req.url || '/', 'http://localhost').pathname)
  } catch {
    pathname = '/'
  }

  const candidate = resolve(DIST_DIR, `.${pathname}`)
  let filePath = null
  if (candidate === DIST_DIR || candidate.startsWith(DIST_DIR + sep)) {
    try {
      const info = await stat(candidate)
      if (info.isFile()) filePath = candidate
    } catch {
      // 未找到对应文件时回退到单页入口
    }
  }
  if (!filePath) {
    filePath = join(DIST_DIR, 'index.html')
  }

  try {
    const info = await stat(filePath)
    if (!info.isFile()) throw new Error('not a file')
    res.writeHead(200, {
      'content-type': MIME_TYPES.get(extname(filePath).toLowerCase()) || 'application/octet-stream',
      'content-length': String(info.size),
      'cache-control': 'no-store',
    })
    if (req.method === 'HEAD') {
      res.end()
      return
    }
    createReadStream(filePath).pipe(res)
  } catch {
    res.writeHead(404, { 'content-type': 'text/plain; charset=utf-8' })
    res.end('Not Found')
  }
}

const server = http.createServer((req, res) => {
  const url = req.url || '/'
  if (url === '/api' || url.startsWith('/api/') || url.startsWith('/api?')) {
    proxyToApi(req, res)
    return
  }
  serveStatic(req, res).catch(() => {
    if (!res.headersSent) {
      res.writeHead(500, { 'content-type': 'text/plain; charset=utf-8' })
    }
    res.end('Internal Server Error')
  })
})

server.listen(PORT, HOST, () => {
  console.log(`ListAI web listening on http://${HOST}:${PORT}`)
})
