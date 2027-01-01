// ListAI 浏览器回归驱动：Playwright 驱动真实页面完成登录、导入、审核、英文生成与无图下载。
//
// 判定只依据**可见文本、交互与下载内容**；不读后端内部状态。
// 全部请求被拦截：只有本机页面来源放行，其余一律中止并计数，报告里必须为 0。
// 不落盘任何截图；报告里不含凭据明文；下载内容只在内存里读取。
import { chromium } from 'playwright'
import { createHash } from 'node:crypto'
import { join } from 'node:path'

const BASE_URL = (process.env.LISTAI_BROWSER_BASE_URL || '').replace(/\/+$/, '')
const ADMIN_USER = process.env.LISTAI_BROWSER_ADMIN_USER || ''
const ADMIN_PASSWORD = process.env.LISTAI_BROWSER_ADMIN_PASSWORD || ''
const MODE = process.env.LISTAI_BROWSER_MODE || 'flow'
const FIXTURE_DIR = process.env.LISTAI_BROWSER_FIXTURE_DIR || ''
const RUN_INDEX = Number(process.env.LISTAI_BROWSER_RUN_INDEX || '1')

const SAMPLE_COMPLETE = 'devflow-conflict-complete'
const PRODUCT_NO_A = 'BG-2026-001'
const PRODUCT_NO_B = 'BG-2026-002'
const PRICE = '39.90'
const PRICE_CHANGED = '41.50'

const assertions = []
const failedSteps = []
const steps = []
const artifacts = {}
let externalRequests = 0
let externalBlocked = 0
const externalTargets = []

function record(name, ok, detail = '') {
  assertions.push({ name, ok: Boolean(ok), detail: String(detail).slice(0, 400) })
  if (!ok) failedSteps.push({ name, detail: String(detail).slice(0, 400) })
  return Boolean(ok)
}

function note(step, detail = '') {
  steps.push({ step, detail: String(detail).slice(0, 1500) })
}

function isLocal(url) {
  try {
    const parsed = new URL(url)
    if (['data:', 'blob:', 'about:'].includes(parsed.protocol)) return true
    return parsed.origin === new URL(BASE_URL).origin
  } catch {
    return false
  }
}

async function readDownload(download) {
  const stream = await download.createReadStream()
  const chunks = []
  for await (const chunk of stream) chunks.push(chunk)
  return Buffer.concat(chunks).toString('utf8')
}

function parseCsv(text) {
  const rows = []
  let row = []
  let field = ''
  let quoted = false
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"'
          i += 1
        } else {
          quoted = false
        }
      } else {
        field += ch
      }
      continue
    }
    if (ch === '"') {
      quoted = true
    } else if (ch === ',') {
      row.push(field)
      field = ''
    } else if (ch === '\n') {
      row.push(field)
      rows.push(row)
      row = []
      field = ''
    } else if (ch !== '\r') {
      field += ch
    }
  }
  if (field.length || row.length) {
    row.push(field)
    rows.push(row)
  }
  return rows.filter((item) => item.length > 1 || item[0] !== '')
}

async function main() {
  if (!BASE_URL) throw new Error('缺少 LISTAI_BROWSER_BASE_URL')
  const browser = await chromium.launch()
  const context = await browser.newContext({ acceptDownloads: true })
  await context.route('**/*', async (route) => {
    const url = route.request().url()
    if (isLocal(url)) {
      await route.continue()
      return
    }
    externalBlocked += 1
    externalRequests += 1
    externalTargets.push(url.slice(0, 200))
    await route.abort()
  })
  const page = await context.newPage()
  page.setDefaultTimeout(30000)

  const t = async (selector) =>
    ((await page.textContent(selector).catch(() => '')) || '').replace(/\s+/g, ' ').trim()
  const shown = async (selector) =>
    page.locator(selector).first().isVisible().catch(() => false)
  const click = async (selector) => page.locator(selector).first().click()
  const exists = async (selector) => (await page.locator(selector).count()) > 0

  try {
    // ---- 登录 -------------------------------------------------------
    await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('[data-testid="login-card"]')
    await page.fill('[data-testid="login-username"]', ADMIN_USER)
    await page.fill('[data-testid="login-password"]', ADMIN_PASSWORD)
    await click('[data-testid="login-submit"]')
    await page.waitForSelector('[data-testid="session-card"]')
    record('登录后页面显示唯一 admin 会话', (await t('[data-testid="session-username"]')) === ADMIN_USER)

    if (MODE === 'recon') {
      const modules = await page.$$eval('[data-testid^="module-"]', (nodes) =>
        nodes.map((node) => node.getAttribute('data-testid')),
      )
      note('modules', JSON.stringify(modules))
      const testids = await page.$$eval('[data-testid]', (nodes) =>
        nodes.map((node) => node.getAttribute('data-testid')),
      )
      note('testids', JSON.stringify([...new Set(testids)].sort()))
    }

    // ---- 隔离范围：本次运行用的是全新数据库里的普通范围 ---------------
    // 演示实例范围会让 #21 理解工作流面板失效（面板把 scope_id 放在查询串，
    // 端点只读请求体），因此本回归统一使用普通范围；隔离由全新 Compose 项目 +
    // 一次性私有卷保证。
    const scopeText = await t('[data-testid="current-scope-id"]')
    note('scope', scopeText)
    record('当前范围是本次运行的普通范围', scopeText.includes('normal'), scopeText)

    // ---- 供应商（设置页） -------------------------------------------
    await click('[data-testid="module-settings"]')
    await page.waitForSelector('[data-testid="settings-panel"]')
    await page.fill('[data-testid="supplier-name"]', '演示供应商（本地样例）')
    await page.fill('[data-testid="supplier-description"]', '浏览器回归用本地样例供应商')
    await click('[data-testid="supplier-create"]')
    await page.waitForSelector('[data-testid="supplier-message"]')
    const supplierMessage = await t('[data-testid="supplier-message"]')
    const supplierMatch = supplierMessage.match(/身份\s+(\S+?)[）)]/)
    record('创建本地样例供应商', Boolean(supplierMatch), supplierMessage)
    const supplierId = supplierMatch ? supplierMatch[1] : ''
    await click('[data-testid="module-workspace"]')
    await page.waitForSelector('[data-testid="workspace-panel"]')
    // 切回工作台会重新读取当前范围；必须等暂存区渲染稳定后再选文件，
    // 否则范围刷新会把刚选中的文件清空。
    await page.waitForSelector('[data-testid="asset-empty"], [data-testid="asset-list"]')
    await page.waitForTimeout(800)

    // ---- 暂存本地样例资料（只走本地私有卷） -------------------------
    const uploadAsset = async (scenario, fileName) => {
      const before = await page.locator('[data-testid^="asset-item-"]').count()
      const beforeError = await t('[data-testid="asset-error"]')
      await page.setInputFiles(
        '[data-testid="asset-file"]',
        join(FIXTURE_DIR, 'demo', scenario, fileName),
      )
      await page.selectOption('[data-testid="asset-purpose"]', 'import_source')
      await click('[data-testid="asset-upload"]')
      await page.waitForFunction(
        ([count, prevError]) => {
          const node = document.querySelector('[data-testid="asset-error"]')
          const text = node ? (node.textContent || '').trim() : ''
          if (text && text !== prevError) return true
          return document.querySelectorAll('[data-testid^="asset-item-"]').length > count
        },
        [before, beforeError],
        { timeout: 30000 },
      )
      const error = await t('[data-testid="asset-error"]')
      if (error) {
        note(`asset-error-${scenario}-${fileName}`, error)
        return ''
      }
      const testid = await page
        .locator('[data-testid^="asset-item-"]')
        .first()
        .getAttribute('data-testid')
      return (testid || '').replace('asset-item-', '')
    }

    // ---- 导入 A 与 B（两款五规格背包） ------------------------------
    for (const [scenario, productNo] of [
      ['A', PRODUCT_NO_A],
      ['B', PRODUCT_NO_B],
    ]) {
      const quoteId = await uploadAsset(scenario, `supplier-quote-${productNo}.xlsx`)
      const notesId = await uploadAsset(scenario, `product-notes-${productNo}.txt`)
      const staged = record(
        `${scenario} 款报价表与说明已暂存到本地私有卷`,
        Boolean(quoteId && notesId),
        `${quoteId} / ${notesId}；错误：${await t('[data-testid="asset-error"]')}`,
      )
      if (!staged) continue
      await page.selectOption('[data-testid="confirm-supplier"]', supplierId)
      await page.fill('[data-testid="confirm-assets"]', `${quoteId}, ${notesId}`)
      await click('[data-testid="confirm-preview"]')
      await page.waitForSelector('[data-testid="confirm-plan"]')
      const groupText = (
        (await page.textContent(`[data-testid="confirm-group-${productNo}"]`)) || ''
      ).replace(/\s+/g, ' ')
      note(`import-${scenario}-group`, groupText)
      record(
        `导入预检显示 ${scenario} 款五个规格（蓝色仅大号，不补建蓝色小号）`,
        groupText.includes('5') && groupText.includes('蓝色 / 小号'),
        groupText.slice(0, 300),
      )
      await click(`[data-testid="confirm-select-${productNo}"]`)
      await click('[data-testid="confirm-submit"]')
      await page.waitForSelector('[data-testid="confirm-result"]')
      note(`import-${scenario}-result`, await t('[data-testid="confirm-result-note"]'))
    }

    const openProduct = async (name) => {
      await click('[data-testid="module-products"]')
      await page.waitForSelector('[data-testid="products-panel"]')
      // 导入确认是异步入队的：必须等 Worker 真正建好商品后才能查到；
      // 且上一款留下的列表可能还在，必须以「打开后的详情名称」为准，不能只看按钮存在。
      for (let attempt = 0; attempt < 90; attempt += 1) {
        await page.fill('[data-testid="product-query"]', name)
        await click('[data-testid="product-search"]')
        await page.waitForTimeout(1000)
        if (!(await exists('[data-testid^="product-open-"]'))) continue
        await click('[data-testid^="product-open-"]')
        await page.waitForSelector('[data-testid="product-detail"]')
        const opened = await t('[data-testid="product-detail-name"]')
        if (opened.includes(name)) return opened
      }
      throw new Error(`商品列表里打不开 ${name}`)
    }

    const runUnderstanding = async (scenario, productName, sampleId, imageName) => {
      const image = join(FIXTURE_DIR, 'demo', scenario, imageName)
      await page.setInputFiles('[data-testid="product-image-file"]', image)
      await page.selectOption('[data-testid="product-image-purpose"]', 'size_chart')
      await page.selectOption('[data-testid="product-image-target"]', 'product')
      await click('[data-testid="product-image-submit"]')
      await page.waitForSelector('[data-testid="product-images-list"] li')
      const imageTestId = await page
        .locator('[data-testid="product-images-list"] li')
        .first()
        .getAttribute('data-testid')
      const imageId = (imageTestId || '').replace('product-image-', '')

      // 理解面板的图片下拉只在挂载时读一次；离开再回到商品模块让它重新读取，
      // 否则刚关联的图片不会出现在下拉里。
      await click('[data-testid="module-workspace"]')
      await page.waitForSelector('[data-testid="workspace-panel"]')
      await click('[data-testid="module-products"]')
      await page.waitForSelector('[data-testid="products-panel"]')
      if (!(await exists('[data-testid="product-detail"]'))) {
        await page.fill('[data-testid="product-query"]', productName)
        await click('[data-testid="product-search"]')
        await page.waitForSelector('[data-testid^="product-open-"]')
        await click('[data-testid^="product-open-"]')
      }
      await page.waitForSelector('[data-testid="product-detail"]')
      await page.waitForFunction(
        (id) => {
          const select = document.querySelector('[data-testid="understanding-image"]')
          return !!select && Array.from(select.options).some((option) => option.value === id)
        },
        imageId,
        { timeout: 30000 },
      )

      const sampleDir = join(FIXTURE_DIR, 'samples', sampleId)
      await page.selectOption('[data-testid="understanding-sample"]', sampleId)
      await page.setInputFiles('[data-testid="understanding-files"]', [
        join(sampleDir, '供应商描述.txt'),
        join(sampleDir, '报价表.xlsx'),
      ])
      await page.selectOption('[data-testid="understanding-image"]', imageId)
      await click('[data-testid="understanding-submit"]')
      await page.waitForSelector(
        '[data-testid="understanding-result"], [data-testid="understanding-error"]',
      )
      const error = (await shown('[data-testid="understanding-error"]'))
        ? await t('[data-testid="understanding-error"]')
        : ''
      if (error) return { error, threadId: '' }
      const statusText = await t('[data-testid="understanding-status"]')
      const match = statusText.match(/线程\s+(\S+)/)
      return { error: '', threadId: match ? match[1] : '', statusText }
    }

    const readIssues = () =>
      page.$$eval('[data-testid="review-column-issues"] li', (nodes) =>
        nodes.map((node) => ({
          testid: node.querySelector('button')?.getAttribute('data-testid') || '',
          text: (node.textContent || '').replace(/\s+/g, ' ').trim(),
        })),
      )

    // 提交后必须等到「上次决定」或错误文本真的变化，否则会在 busy 期间点下一次提交。
    const submitDecision = async () => {
      const beforeLast = await t('[data-testid="review-last"]')
      const beforeError = await t('[data-testid="review-error"]')
      await click('[data-testid="review-submit"]')
      await page.waitForFunction(
        ([prevLast, prevError]) => {
          const read = (selector) => {
            const node = document.querySelector(selector)
            return node ? (node.textContent || '').replace(/\s+/g, ' ').trim() : ''
          }
          return (
            read('[data-testid="review-last"]') !== prevLast ||
            read('[data-testid="review-error"]') !== prevError
          )
        },
        [beforeLast, beforeError],
        { timeout: 30000 },
      )
      return t('[data-testid="review-error"]')
    }

    const reviewAll = async (threadId) => {
      await page.fill('[data-testid="review-thread"]', threadId)
      await click('[data-testid="review-open-session"]')
      await page.waitForSelector('[data-testid="review-result"]')
      const issueItems = await readIssues()
      note('review-issues', JSON.stringify(issueItems))
      const candidateIds = await page.$$eval('[data-testid^="review-candidate-"]', (nodes) =>
        nodes.map((node) => (node.getAttribute('data-testid') || '').replace('review-candidate-', '')),
      )
      note('review-candidates', JSON.stringify(candidateIds))
      const carrier = issueItems.find((item) => item.text.includes('非阻断'))
      const errors = []
      const missing = []
      const acceptCandidate = async (candidateId, reason) => {
        if (!carrier) {
          errors.push(`没有可承载决定的非阻断问题：${candidateId}`)
          return
        }
        if (!candidateIds.includes(candidateId)) {
          missing.push(candidateId)
          return
        }
        await click(`[data-testid="${carrier.testid}"]`)
        await click(`[data-testid="review-candidate-${candidateId}"]`)
        await page.selectOption('[data-testid="review-decision"]', 'accept')
        await page.fill('[data-testid="review-reason"]', reason)
        const error = await submitDecision()
        if (error) errors.push(`采纳 ${candidateId}：${error}`)
      }
      await acceptCandidate('nrm:fabric_type:not_applicable:牛津布:-:product', '面料按供应商描述确认')
      await acceptCandidate(
        'nrm:fiber_composition:not_applicable:100% 聚酯纤维:-:product',
        '里料成分按供应商描述确认',
      )
      await acceptCandidate('nrm:weight:net:520:g:sku', '小号净重按尺码表确认')
      await acceptCandidate('nrm:weight:net:680:g:sku', '大号净重按尺码表确认')

      for (const item of issueItems) {
        await click(`[data-testid="${item.testid}"]`)
        const blocking = item.text.includes('阻断') && !item.text.includes('非阻断')
        if (blocking) {
          await page.selectOption('[data-testid="review-decision"]', 'recheck')
          await page.selectOption('[data-testid="review-recheck"]', 'true')
          await page.fill(
            '[data-testid="review-reason"]',
            '已按修复动作复核：本次不采用更强声明，缺失规格不补造取值',
          )
        } else {
          await page.selectOption('[data-testid="review-decision"]', 'dismiss')
          await page.fill('[data-testid="review-reason"]', '本项不采用并记录理由：不影响本次导出内容')
        }
        const error = await submitDecision()
        if (error) errors.push(`${item.testid}：${error}`)
      }
      return {
        counts: await t('[data-testid="review-counts"]'),
        facts: await t('[data-testid="review-facts"]'),
        issueItems,
        candidateIds,
        missing,
        errors,
      }
    }

    const setPrices = async (skipLast) => {
      await click('[data-testid="listing-price-select-all"]')
      const skuIds = await page.$$eval('[data-testid^="listing-price-input-"]', (nodes) =>
        nodes.map((node) => (node.getAttribute('data-testid') || '').replace('listing-price-input-', '')),
      )
      const skipped = skipLast ? skuIds[skuIds.length - 1] : ''
      // 缺售价必须是「没有选中、没有填值」，不是填 0。
      if (skipped) await click(`[data-testid="listing-price-select-${skipped}"]`)
      for (const skuId of skuIds) {
        if (skuId === skipped) continue
        await page.fill(`[data-testid="listing-price-input-${skuId}"]`, PRICE)
      }
      await click('[data-testid="listing-price-preview"]')
      await page.waitForSelector('[data-testid="listing-price-plan"]')
      await click('[data-testid="listing-price-apply"]')
      await page.waitForTimeout(800)
      return {
        skuIds,
        skipped,
        error: await t('[data-testid="listing-price-error"]'),
        message: await t('[data-testid="listing-price-message"]'),
      }
    }

    const generate = async () => {
      await click('[data-testid="listing-generation-generate"]')
      await page.waitForSelector(
        '[data-testid="listing-generation-current"], [data-testid="listing-generation-error"]',
      )
      if (await shown('[data-testid="listing-generation-error"]')) {
        return { ok: false, error: await t('[data-testid="listing-generation-error"]') }
      }
      return { ok: true, error: '', current: await t('[data-testid="listing-generation-current"]') }
    }

    // ---- 两款各自走完：理解 → 审核 → 刊登 → 售价 → 英文生成 ----------
    const SCENARIOS = [
      { key: 'A', name: '演示双肩背包 A', image: 'BG-2026-001-size-chart.png', skipLastPrice: true },
      { key: 'B', name: '演示双肩背包 B', image: 'BG-2026-002-main.png', skipLastPrice: false },
    ]

    for (const scenario of SCENARIOS) {
      const tag = scenario.key
      const opened = await openProduct(scenario.name)
      record(`${tag} 款能在商品列表里打开`, opened.includes(scenario.name), opened)

      const understanding = await runUnderstanding(
        tag,
        scenario.name,
        SAMPLE_COMPLETE,
        scenario.image,
      )
      record(`${tag} 款理解工作流回放命中（无回放未命中）`, !understanding.error, understanding.error)
      if (understanding.error) {
        record(`${tag} 款后续交付链未到达（理解工作流失败）`, false, understanding.error)
        continue
      }
      note(`understanding-${tag}`, understanding.statusText || '')

      const issueLines = await page.$$eval('[data-testid="understanding-issues"] li', (nodes) =>
        nodes.map((node) => (node.textContent || '').replace(/\s+/g, ' ').trim()),
      )
      note(`understanding-${tag}-issues`, JSON.stringify(issueLines))
      record(
        `${tag} 款重量争议在页面上可见（650 g 范围未知 + 必填重量未覆盖全部在册规格）`,
        issueLines.some((line) => line.includes('650')) &&
          issueLines.some((line) => line.includes('重量') && line.includes('覆盖')),
        issueLines.join(' | ').slice(0, 400),
      )

      const review = await reviewAll(understanding.threadId)
      note(`review-${tag}-counts`, review.counts)
      note(`review-${tag}-facts`, review.facts)
      if (review.missing.length) note(`review-${tag}-missing-candidates`, JSON.stringify(review.missing))
      if (review.errors.length) note(`review-${tag}-errors`, JSON.stringify(review.errors))
      record(
        `${tag} 款审核后没有待审阻断项`,
        review.counts.includes('待审 0') && review.errors.length === 0,
        `${review.counts}${review.errors.length ? '；决定报错：' + review.errors.join(' | ') : ''}`,
      )

      await click('[data-testid="listing-create"]')
      await page.waitForSelector('[data-testid="listing-list"] li')
      const handle = await t('[data-testid="listing-handle"]')
      note(`listing-${tag}-handle`, handle)
      record(`${tag} 款创建模拟美国站刊登草稿并给出 handle`, Boolean(handle), handle)

      const priced = await setPrices(scenario.skipLastPrice)
      note(`price-${tag}-skus`, JSON.stringify(priced))
      if (scenario.skipLastPrice) {
        const missing = await t('[data-testid="listing-price-missing"]')
        const blocking = await shown('[data-testid="listing-price-blocking"]')
        record(
          `${tag} 款缺一个美元售价（页面明确列出缺价规格，不显示为 0）`,
          blocking && missing.includes(priced.skipped),
          `缺价规格：${missing}`,
        )
      } else {
        const complete = await shown('[data-testid="listing-price-complete"]')
        record(`${tag} 款五条规格售价齐全`, complete, await t('[data-testid="listing-price-panel"]'))
      }

      const generation = await generate()
      note(`generation-${tag}`, generation.error || generation.current || '')
      artifacts[`generationError${tag}`] = generation.error
      record(`${tag} 款英文生成成功`, generation.ok, generation.error)
      if (!generation.ok) {
        // 生成被业务规则挡住时，交付链（审批 → 预检 → 导出 → 回读 → 下载）不可达；
        // 如实记录为未到达，不伪造后续断言。
        record(
          `${tag} 款交付链（审批 → 预检 → 无图导出 → 回读 → 下载）未到达：生成被业务规则拦截`,
          false,
          generation.error,
        )
      }
    }
  } catch (error) {
    record('驱动流程未中断', false, error && error.message ? error.message : String(error))
  } finally {
    await context.close()
    await browser.close()
  }

  const digestSource = JSON.stringify(assertions.map((item) => ({ name: item.name, ok: item.ok })))
  const report = {
    run_index: RUN_INDEX,
    mode: MODE,
    steps,
    assertions,
    failed_steps: failedSteps,
    artifacts,
    external_requests: externalRequests,
    external_blocked: externalBlocked,
    external_targets: externalTargets.slice(0, 20),
    digest: createHash('sha256').update(digestSource).digest('hex').slice(0, 16),
  }
  process.stdout.write('LISTAI_BROWSER_REPORT_JSON:' + JSON.stringify(report) + '\n')
  if (failedSteps.length) process.exitCode = 1
}

main().catch((error) => {
  process.stderr.write(`driver failed: ${error && error.message ? error.message : error}\n`)
  process.exitCode = 1
})
