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

// 夸大声明：已确认的只有「防泼水」（强度 1），文案里写 fully waterproof（强度 3）必须被拒。
const OVERREACH_TEXT = 'Surface protection fully waterproof'

// 与 draft_csv.EXPORT_COLUMNS 逐字一致；导出文件不得出现任何图片列。
const EXPORT_COLUMNS = [
  'Title',
  'Description',
  'URL handle',
  'Status',
  'Published on online store',
  'SKU',
  'Price',
  'Option1 name',
  'Option1 value',
  'Option2 name',
  'Option2 value',
]

const assertions = []
const failedSteps = []
const steps = []
const artifacts = {}
const stable = []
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

// handle 形如 `bg-2026-001-prd-<随机商品号>`：只把稳定前缀放进可重现摘要。
function handlePrefix(handle) {
  const index = handle.indexOf('-prd-')
  return index === -1 ? handle : handle.slice(0, index + 5)
}

function csvSummary(rows) {
  const header = rows[0] || []
  const body = rows.slice(1)
  const column = (name) => header.indexOf(name)
  return {
    header,
    rowCount: body.length,
    handles: [...new Set(body.map((item) => item[column('URL handle')] || ''))],
    // Status / Published 是商品级列：只有每款首行填写，同款后续行必须留空。
    statuses: body.map((item) => item[column('Status')] || ''),
    published: body.map((item) => item[column('Published on online store')] || ''),
    prices: body.map((item) => item[column('Price')] || ''),
    options: body.map((item) => [
      item[column('Option1 name')] || '',
      item[column('Option1 value')] || '',
      item[column('Option2 name')] || '',
      item[column('Option2 value')] || '',
    ]),
  }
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

  // 读文本一律走 evaluate：不存在就立刻返回空串，绝不因为「元素还没出现」白等 30 秒。
  const t = async (selector) =>
    page
      .evaluate((sel) => {
        const node = document.querySelector(sel)
        return node ? (node.textContent || '').replace(/\s+/g, ' ').trim() : ''
      }, selector)
      .catch(() => '')
  const shown = async (selector) =>
    page.locator(selector).first().isVisible().catch(() => false)
  const click = async (selector) => page.locator(selector).first().click()
  const exists = async (selector) => (await page.locator(selector).count()) > 0
  const waitEnabled = async (selector) =>
    page.waitForFunction(
      (sel) => {
        const node = document.querySelector(sel)
        return !!node && node.disabled !== true
      },
      selector,
      { timeout: 30000 },
    )
  const postJson = (pattern, method = 'POST') =>
    page.waitForResponse(
      (response) =>
        response.request().method() === method && pattern.test(response.url()),
      { timeout: 60000 },
    )
  const RE = {
    understanding: /\/understanding-workflow(\?|$)/,
    decision: /\/evidence-review\/decisions(\?|$)/,
    pricePreview: /\/variant-prices\/preview(\?|$)/,
    priceSave: /\/variant-prices(\?|$)/,
    priceConfirm: /\/variant-prices\/confirm(\?|$)/,
    generation: /\/listing-generation\/drafts(\?|$)/,
    revisionSeed: /\/listing-revisions(\?|$)/,
    revisionEdit: /\/listing-revisions\/edits(\?|$)/,
    claimReview: /\/claim-reviews(\?|$)/,
    exportPreview: /\/api\/v1\/exports\/preview(\?|$)/,
    exportCreate: /\/api\/v1\/exports(\?|$)/,
    readback: /\/exports\/[^/]+\/readback(\?|$)/,
    readbackGet: /\/exports\/[^/]+\/readback(\?|$)/,
  }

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
      const testids = await page.$$eval('[data-testid]', (nodes) =>
        nodes.map((node) => node.getAttribute('data-testid')),
      )
      note('testids', JSON.stringify([...new Set(testids)].sort()))
      await context.close()
      await browser.close()
      const reconReport = {
        run_index: RUN_INDEX,
        mode: MODE,
        steps,
        assertions,
        failed_steps: failedSteps,
        artifacts,
        external_requests: externalRequests,
        external_blocked: externalBlocked,
        external_targets: externalTargets.slice(0, 20),
        digest: createHash('sha256').update(JSON.stringify(steps)).digest('hex').slice(0, 16),
      }
      process.stdout.write('LISTAI_BROWSER_REPORT_JSON:' + JSON.stringify(reconReport) + '\n')
      return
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

    // 打开商品：必须以「打开后的详情名称」为准，不能只看按钮存在（上一款的列表可能还在）。
    const ensureProductOpen = async (name) => {
      await click('[data-testid="module-products"]')
      await page.waitForSelector('[data-testid="products-panel"]')
      if (await exists('[data-testid="product-detail"]')) {
        const already = await t('[data-testid="product-detail-name"]')
        if (already.includes(name)) return already
      }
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

    // 商品面板是 v-if 渲染的：切走再切回会让全部子面板重新挂载并重新读取服务端状态。
    const reloadPanels = async (name) => {
      await click('[data-testid="module-workspace"]')
      await page.waitForSelector('[data-testid="workspace-panel"]')
      return ensureProductOpen(name)
    }

    const runUnderstanding = async (scenario, productName, sampleId, imageName, taskId) => {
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
      await reloadPanels(productName)
      await page.waitForFunction(
        (id) => {
          const select = document.querySelector('[data-testid="understanding-image"]')
          return !!select && Array.from(select.options).some((option) => option.value === id)
        },
        imageId,
        { timeout: 30000 },
      )

      const sampleDir = join(FIXTURE_DIR, 'samples', sampleId)
      // 线程标识只由（任务标识, 输入代次）决定，全局唯一：两款必须用不同的任务标识，
      // 否则第二款会命中第一款已经建好的线程，审核会话也就打不开。
      await page.fill('[data-testid="understanding-task"]', taskId)
      await page.selectOption('[data-testid="understanding-sample"]', sampleId)
      await page.setInputFiles('[data-testid="understanding-files"]', [
        join(sampleDir, '供应商描述.txt'),
        join(sampleDir, '报价表.xlsx'),
      ])
      await page.selectOption('[data-testid="understanding-image"]', imageId)
      await Promise.all([
        postJson(RE.understanding),
        click('[data-testid="understanding-submit"]'),
      ])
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

    const readCandidateIds = () =>
      page.$$eval('[data-testid^="review-candidate-"]', (nodes) =>
        nodes.map((node) =>
          (node.getAttribute('data-testid') || '').replace('review-candidate-', ''),
        ),
      )

    const workspaceGet = () =>
      page
        .waitForResponse(
          (response) =>
            response.request().method() === 'GET' &&
            /\/evidence-review\/threads\//.test(response.url()),
          { timeout: 60000 },
        )
        .catch(() => null)

    // 点问题或候选都会重新读取工作区；必须等这次读取回来，否则「适用规格」的
    // 默认勾选可能还是上一个候选的。
    const clickAndWaitWorkspace = async (selector) => {
      const waiter = workspaceGet()
      await click(selector)
      await waiter
    }

    // 提交决定：等 POST 回来；成功时还会重新读取队列与工作区，失败时不会。
    const submitDecision = async () => {
      const post = postJson(RE.decision)
      const after = workspaceGet()
      await click('[data-testid="review-submit"]')
      const response = await post
      await Promise.race([after, page.waitForTimeout(1500)])
      await waitEnabled('[data-testid="review-submit"]')
      return { status: response.status(), error: await t('[data-testid="review-error"]') }
    }

    const reviewAll = async (threadId) => {
      await page.fill('[data-testid="review-thread"]', threadId)
      await click('[data-testid="review-open-session"]')
      await page.waitForSelector('[data-testid="review-result"]')
      const issueItems = await readIssues()
      note('review-issues', JSON.stringify(issueItems))
      const candidateIds = await readCandidateIds()
      note('review-candidates', JSON.stringify(candidateIds))
      const errors = []
      const missing = []

      const carrier = issueItems.find((item) => item.text.includes('非阻断'))
      const claimIssue = issueItems.find((item) => item.text.includes('CLAIM_SEMANTIC_DIFFERENCE'))

      const pick = async (issueTestid, candidateId) => {
        if (!issueTestid) {
          errors.push(`没有可承载决定的已存在问题：${candidateId}`)
          return false
        }
        if (!candidateIds.includes(candidateId)) {
          missing.push(candidateId)
          return false
        }
        await clickAndWaitWorkspace(`[data-testid="${issueTestid}"]`)
        await clickAndWaitWorkspace(`[data-testid="review-candidate-${candidateId}"]`)
        return true
      }

      const acceptCandidate = async (issueTestid, candidateId, reason) => {
        if (!(await pick(issueTestid, candidateId))) return
        await page.selectOption('[data-testid="review-decision"]', 'accept')
        await page.fill('[data-testid="review-reason"]', reason)
        const outcome = await submitDecision()
        if (outcome.error) errors.push(`采纳 ${candidateId}：${outcome.error}`)
      }

      const rejectCandidate = async (issueTestid, candidateId, reason) => {
        if (!(await pick(issueTestid, candidateId))) return
        await page.selectOption('[data-testid="review-decision"]', 'reject')
        await page.fill('[data-testid="review-reason"]', reason)
        const outcome = await submitDecision()
        if (outcome.error) errors.push(`驳回 ${candidateId}：${outcome.error}`)
      }

      // 「修正」决定 + 「适用规格」多选：把一条重量事实的适用范围扩展到
      // **与候选当前规格同尺码**的全部在册规格。绝不默认勾选全部规格 ——
      // 覆盖是否充分仍由后端按必填字段规则判定（坑 190：只有「修正」读 applicable_sku_ids）。
      const correctCandidate = async (issueTestid, candidateId, value, unit, reason) => {
        if (!(await pick(issueTestid, candidateId))) return
        await page.selectOption('[data-testid="review-decision"]', 'correct')
        await page.waitForSelector('[data-testid="review-applicable-skus"]')
        const choices = await page.$$eval(
          '[data-testid^="review-applicable-sku-"]',
          (nodes) =>
            nodes.map((node) => {
              const input = node.querySelector('input[type="checkbox"]')
              return {
                skuId: (node.getAttribute('data-testid') || '').replace(
                  'review-applicable-sku-',
                  '',
                ),
                label: (node.textContent || '').replace(/\s+/g, ' ').trim(),
                checked: Boolean(input && input.checked),
              }
            }),
        )
        const sizeOf = (label) => {
          const match = label.match(/Size:\s*([^）)]+)/)
          return match ? match[1].trim() : ''
        }
        const currentSizes = [
          ...new Set(choices.filter((item) => item.checked).map((item) => sizeOf(item.label))),
        ].filter(Boolean)
        if (currentSizes.length !== 1) {
          errors.push(
            `修正 ${candidateId}：候选当前适用规格的尺码不唯一（${currentSizes.join('、') || '读不到'}）`,
          )
          return
        }
        const wanted = currentSizes[0]
        for (const choice of choices) {
          const want = sizeOf(choice.label) === wanted
          if (choice.checked === want) continue
          await page
            .locator(`[data-testid="review-applicable-sku-${choice.skuId}"] input[type="checkbox"]`)
            .first()
            .click()
        }
        await page.fill('[data-testid="review-corrected-value"]', value)
        await page.fill('[data-testid="review-corrected-unit"]', unit)
        await page.fill('[data-testid="review-reason"]', reason)
        const outcome = await submitDecision()
        if (outcome.error) errors.push(`修正 ${candidateId}：${outcome.error}`)
      }

      await acceptCandidate(
        carrier?.testid,
        'nrm:fabric_type:not_applicable:牛津布:-:product',
        '面料按供应商描述确认',
      )
      await acceptCandidate(
        carrier?.testid,
        'nrm:fiber_composition:not_applicable:100% 聚酯纤维:-:product',
        '里料成分按供应商描述确认',
      )
      await correctCandidate(
        carrier?.testid,
        'nrm:weight:net:520:g:sku',
        '520',
        'g',
        '小号净重按尺码表确认，并声明适用于全部小号在册规格',
      )
      await correctCandidate(
        carrier?.testid,
        'nrm:weight:net:680:g:sku',
        '680',
        'g',
        '大号净重按尺码表确认，并声明适用于全部大号在册规格',
      )
      // 声明型事实：只确认证据支持的那一档（防泼水），更强的「防水」不采纳。
      await acceptCandidate(
        claimIssue?.testid,
        'clm:water_resistance:防泼水:product',
        '证据只支持面料表面防泼水，按该强度确认',
      )
      await rejectCandidate(
        claimIssue?.testid,
        'clm:water_resistance:防水:product',
        '拉链处压胶不足以支持整款防水声明，本次不采用更强声明',
      )

      // 逐条问题收尾：阻断项只能靠复查消除；非阻断项记录理由后忽略。
      for (const item of await readIssues()) {
        if (!(await exists(`[data-testid="${item.testid}"]`))) continue
        await clickAndWaitWorkspace(`[data-testid="${item.testid}"]`)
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
        const outcome = await submitDecision()
        if (outcome.error) errors.push(`${item.testid}：${outcome.error}`)
      }

      return {
        counts: await t('[data-testid="review-counts"]'),
        facts: await t('[data-testid="review-facts"]'),
        guarantees: await t('[data-testid="review-guarantees"]'),
        issueItems,
        candidateIds,
        missing,
        errors,
      }
    }

    const waitListingDetail = () =>
      page
        .waitForResponse(
          (response) =>
            response.request().method() === 'GET' &&
            /\/api\/v1\/listings\/[^/?]+(\?|$)/.test(response.url()),
          { timeout: 60000 },
        )
        .catch(() => null)

    // 变体售价：先「保存金额」（保存不等于确认），再单独走一趟「确认售价」。
    const readVariantSkus = () =>
      page.$$eval('[data-testid^="listing-price-variant-"]', (nodes) =>
        nodes.map((node) => ({
          skuId: (node.getAttribute('data-testid') || '').replace(
            'listing-price-variant-',
            '',
          ),
          text: (node.textContent || '').replace(/\s+/g, ' ').trim(),
        })),
      )

    const savePrices = async (skuIds, price) => {
      await click('[data-testid="listing-price-select-all"]')
      for (const skuId of (await readVariantSkus()).map((item) => item.skuId)) {
        if (skuIds.includes(skuId)) continue
        await click(`[data-testid="listing-price-select-${skuId}"]`)
      }
      for (const skuId of skuIds) {
        await page.fill(`[data-testid="listing-price-input-${skuId}"]`, price)
      }
      await Promise.all([
        postJson(RE.pricePreview),
        click('[data-testid="listing-price-preview"]'),
      ])
      await page.waitForSelector('[data-testid="listing-price-plan"]')
      const reload = waitListingDetail()
      await Promise.all([
        postJson(RE.priceSave, 'PATCH'),
        click('[data-testid="listing-price-apply"]'),
      ])
      await reload
      await page.waitForTimeout(300)
      return t('[data-testid="listing-price-error"]')
    }

    // 确认那一趟必须让选中项的输入框为空：只要有任一选中项填了金额，面板就走「保存」模式。
    const confirmPrices = async (skuIds) => {
      await click('[data-testid="listing-price-select-all"]')
      for (const skuId of (await readVariantSkus()).map((item) => item.skuId)) {
        if (skuIds.includes(skuId)) {
          await page.fill(`[data-testid="listing-price-input-${skuId}"]`, '')
        } else {
          await click(`[data-testid="listing-price-select-${skuId}"]`)
        }
      }
      await Promise.all([
        postJson(RE.pricePreview),
        click('[data-testid="listing-price-preview"]'),
      ])
      await page.waitForSelector('[data-testid="listing-price-plan"]')
      const mode = await t('[data-testid="listing-price-plan-summary"]')
      const reload = waitListingDetail()
      await Promise.all([
        postJson(RE.priceConfirm),
        click('[data-testid="listing-price-apply"]'),
      ])
      await reload
      await page.waitForTimeout(300)
      return { mode, error: await t('[data-testid="listing-price-error"]') }
    }

    const generate = async () => {
      await Promise.all([
        postJson(RE.generation),
        click('[data-testid="listing-generation-generate"]'),
      ])
      await page.waitForSelector(
        '[data-testid="listing-generation-current"], [data-testid="listing-generation-error"]',
      )
      if (await shown('[data-testid="listing-generation-error"]')) {
        return { ok: false, error: await t('[data-testid="listing-generation-error"]') }
      }
      return { ok: true, error: '', current: await t('[data-testid="listing-generation-current"]') }
    }

    const approve = async () => {
      // 警告必须逐条记录理由后才能批准。
      const warningIds = await page.$$eval(
        '[data-testid^="claim-review-warning-reason-"]',
        (nodes) => nodes.map((node) => node.getAttribute('data-testid') || ''),
      )
      for (const testid of warningIds) {
        await page.fill(`[data-testid="${testid}"]`, '已核对：本次不采用更强声明，理由随批准一并记录')
      }
      const [response] = await Promise.all([
        postJson(RE.claimReview),
        click('[data-testid="claim-review-approve"]'),
      ])
      await page.waitForTimeout(400)
      return {
        status: response.status(),
        error: await t('[data-testid="claim-review-error"]'),
        message: await t('[data-testid="claim-review-message"]'),
      }
    }

    const preview = async () => {
      await Promise.all([postJson(RE.exportPreview), click('[data-testid="draft-csv-reload"]')])
      await page.waitForTimeout(400)
      return {
        summary: await t('[data-testid="draft-csv-summary"]'),
        excluded: await t('[data-testid="draft-csv-excluded"]'),
        error: await t('[data-testid="draft-csv-error"]'),
      }
    }

    const exportCsv = async (productId) => {
      await click(`[data-testid="draft-csv-pick-${productId}"]`)
      await click('[data-testid="draft-csv-ack-no-images"]')
      const [response] = await Promise.all([
        postJson(RE.exportCreate),
        click('[data-testid="draft-csv-submit"]'),
      ])
      await page.waitForTimeout(500)
      const receipt = await t('[data-testid="draft-csv-receipt"]')
      const match = receipt.match(/导出标识\s+(\S+)/)
      return {
        status: response.status(),
        receipt,
        exportId: match ? match[1] : '',
        error: await t('[data-testid="draft-csv-error"]'),
      }
    }

    const readbackAndDownload = async (exportId) => {
      await page.fill('[data-testid="verified-download-export-id"]', exportId)
      await Promise.all([
        page.waitForResponse((r) => RE.readbackGet.test(r.url()) && r.request().method() === 'GET', {
          timeout: 60000,
        }),
        click('[data-testid="verified-download-load"]'),
      ])
      await page.waitForSelector('[data-testid="verified-download-summary"]')
      const summary = await t('[data-testid="verified-download-summary"]')
      const [response] = await Promise.all([
        postJson(RE.readback),
        click('[data-testid="verified-download-submit"]'),
      ])
      await page.waitForTimeout(800)
      const readbackError = await t('[data-testid="verified-download-error"]')
      await page.waitForSelector('[data-testid="verified-download-download"]', { timeout: 30000 })
      const [download] = await Promise.all([
        page.waitForEvent('download', { timeout: 60000 }),
        click('[data-testid="verified-download-download"]'),
      ])
      const text = await readDownload(download)
      return {
        status: response.status(),
        summary,
        readbackError,
        reports: await t('[data-testid="verified-download-reports"]'),
        delivery: await t('[data-testid="verified-download-delivery"]'),
        filename: download.suggestedFilename(),
        text,
      }
    }

    // ---- 两款各自走完：理解 → 审核 → 刊登 → 售价 → 英文生成 → 审批 → 预检 → 导出 → 回读 → 下载 ----
    const SCENARIOS = [
      {
        key: 'A',
        name: '演示双肩背包 A',
        image: 'BG-2026-001-size-chart.png',
        missingPrice: true,
        taskId: 'tsk-0001',
      },
      {
        key: 'B',
        name: '演示双肩背包 B',
        image: 'BG-2026-002-main.png',
        missingPrice: false,
        taskId: 'tsk-0002',
      },
    ]

    const identity = {}

    for (const scenario of SCENARIOS) {
      const tag = scenario.key
      const opened = await ensureProductOpen(scenario.name)
      record(`${tag} 款能在商品列表里打开`, opened.includes(scenario.name), opened)

      const understanding = await runUnderstanding(
        tag,
        scenario.name,
        SAMPLE_COMPLETE,
        scenario.image,
        scenario.taskId,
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
      record(
        `${tag} 款审核面板声明自动确认、机器确认、刊登批准与导出批准全部为否`,
        review.guarantees.includes('自动确认：否') &&
          review.guarantees.includes('机器可确认：否') &&
          review.guarantees.includes('刊登已获批：否') &&
          review.guarantees.includes('导出已获批：否'),
        review.guarantees,
      )
      stable.push({ step: `review-${tag}`, counts: review.counts, facts: review.facts })

      // 建草稿后列表与详情是两次读取：必须等详情（变体与售价面板）真的渲染出来。
      const detailWait = waitListingDetail()
      await click('[data-testid="listing-create"]')
      await detailWait
      await page.waitForSelector('[data-testid="listing-list"] li')
      await page.waitForSelector('[data-testid="listing-price-variants"]')
      const handle = await t('[data-testid="listing-handle"]')
      const listingId = await t('[data-testid="listing-id"]')
      note(`listing-${tag}-handle`, handle)
      record(`${tag} 款创建模拟美国站刊登草稿并给出 handle`, Boolean(handle), handle)

      const variants = await readVariantSkus()
      const skuIds = variants.map((item) => item.skuId)
      // A 款缺价的那一条必须是资料里明确缺建议零售价的蓝色大号。
      const missingSku = variants.find((item) => item.text.includes('蓝色'))?.skuId || ''
      record(
        `${tag} 款在册变体共五条`,
        skuIds.length === 5,
        skuIds.join('、'),
      )

      if (scenario.missingPrice) {
        const toSave = skuIds.filter((skuId) => skuId !== missingSku)
        const saveError = await savePrices(toSave, PRICE)
        record(`${tag} 款保存四条美元金额`, !saveError, saveError)
        const confirmed = await confirmPrices(toSave)
        record(
          `${tag} 款单独走一趟确认售价（确认模式，不是保存模式）`,
          confirmed.mode.includes('确认售价') && !confirmed.error,
          `${confirmed.mode}；错误：${confirmed.error}`,
        )
        const missingText = await t('[data-testid="listing-price-missing"]')
        const blocking = await shown('[data-testid="listing-price-blocking"]')
        record(
          `${tag} 款缺一个美元售价（页面明确列出缺价规格，不显示为 0）`,
          blocking && missingText.includes(missingSku) && !missingText.includes(toSave[0]),
          `缺价规格：${missingText}`,
        )
        const restSave = await savePrices([missingSku], PRICE)
        const restConfirm = await confirmPrices([missingSku])
        record(
          `${tag} 款补齐第五条售价后整款售价齐全`,
          !restSave && !restConfirm.error && (await shown('[data-testid="listing-price-complete"]')),
          `${restSave}${restConfirm.error}`,
        )
      } else {
        const saveError = await savePrices(skuIds, PRICE)
        const confirmed = await confirmPrices(skuIds)
        record(
          `${tag} 款五条规格售价齐全`,
          !saveError && !confirmed.error && (await shown('[data-testid="listing-price-complete"]')),
          `${saveError}${confirmed.error}`,
        )
      }

      const generation = await generate()
      note(`generation-${tag}`, generation.error || generation.current || '')
      artifacts[`generationError${tag}`] = generation.error
      record(`${tag} 款英文生成成功`, generation.ok, generation.error)
      if (!generation.ok) {
        record(
          `${tag} 款交付链（审批 → 预检 → 无图导出 → 回读 → 下载）未到达：生成被业务规则拦截`,
          false,
          generation.error,
        )
        continue
      }

      // 生成之后必须让面板重新挂载：手稿面板的候选版本号只在挂载时读一次。
      await reloadPanels(scenario.name)
      await page.waitForSelector('[data-testid="listing-revision-seed"]')
      await Promise.all([
        postJson(RE.revisionSeed),
        click('[data-testid="listing-revision-seed"]'),
      ])
      await page.waitForSelector('[data-testid="listing-revision-current"]')
      const seeded = await t('[data-testid="listing-revision-current"]')
      note(`revision-${tag}-seed`, seeded)
      record(`${tag} 款从待核验候选版本建立第一版手稿`, seeded.includes('v1'), seeded)

      // 修正前的夸大声明必须被拒：只改英文措辞、引用与适用范围保持不变。
      await page.selectOption('[data-testid="listing-revision-edit-field"]', 'bullets')
      const statements = await page.$$eval(
        '[data-testid^="listing-revision-statement-"]',
        (nodes) =>
          nodes.map((node, index) => ({
            index,
            text: (node.querySelector('textarea')?.value || '').trim(),
            meta: (node.textContent || '').replace(/\s+/g, ' ').trim(),
          })),
      )
      note(`revision-${tag}-statements`, JSON.stringify(statements))
      const claimIndex = statements.findIndex((item) =>
        item.text.toLowerCase().includes('water-repellent'),
      )
      const targetIndex = claimIndex === -1 ? 0 : claimIndex
      const originalText = statements[targetIndex].text
      const [editResponse] = await Promise.all([
        postJson(RE.revisionEdit),
        (async () => {
          await page.fill(
            `[data-testid="listing-revision-statement-${targetIndex}"] textarea`,
            OVERREACH_TEXT,
          )
          await click('[data-testid="listing-revision-edit-submit"]')
        })(),
      ])
      await page.waitForTimeout(600)
      const editError = await t('[data-testid="listing-revision-error"]')
      const afterVersion = await t('[data-testid="listing-revision-current"]')
      const reverted = (
        await page
          .locator(`[data-testid="listing-revision-statement-${targetIndex}"] textarea`)
          .first()
          .inputValue()
      ).trim()
      const rejection = await editResponse.json().catch(() => null)
      record(
        `${tag} 款修正前的夸大声明被拒（请求被拒、编辑器文本被还原、手稿版本未增加）`,
        editResponse.status() >= 400 &&
          reverted === originalText &&
          afterVersion.includes('v1') &&
          !afterVersion.includes('v2'),
        `HTTP ${editResponse.status()}；${rejection && rejection.code ? rejection.code + '：' : ''}${editError || (rejection && rejection.message) || ''}`,
      )
      stable.push({ step: `overreach-${tag}`, rejected: editResponse.status() >= 400 })

      // 重新挂载，让声明核验面板读到刚建立的手稿版本。
      await reloadPanels(scenario.name)
      const firstApproval = await approve()
      note(`approve-${tag}-first`, `${firstApproval.status} ${firstApproval.error} ${firstApproval.message}`)
      record(
        `${tag} 款第一次人工批准成立`,
        firstApproval.status < 300 && !firstApproval.error,
        `${firstApproval.status} ${firstApproval.error}`,
      )

      const firstPreview = await preview()
      note(`preview-${tag}-first`, `${firstPreview.summary} | ${firstPreview.excluded} | ${firstPreview.error}`)
      record(
        `${tag} 款第一次预检合格（无阻断、整款未被排除）`,
        !firstPreview.error && firstPreview.summary.includes('合格 1 款'),
        `${firstPreview.summary}；错误：${firstPreview.error}`,
      )

      if (scenario.missingPrice) {
        // 变更后旧批准不得复用、旧预检摘要失效：先做一次不越界的措辞修订产生 v2，
        // 再用**旧预检**尝试导出，必须被拒。
        await page.selectOption('[data-testid="listing-revision-edit-field"]', 'bullets')
        const currentStatements = await page.$$eval(
          '[data-testid^="listing-revision-statement-"]',
          (nodes) => nodes.length,
        )
        const benignIndex = currentStatements > 1 ? currentStatements - 1 : 0
        const benignText = await page
          .locator(`[data-testid="listing-revision-statement-${benignIndex}"] textarea`)
          .first()
          .inputValue()
        await Promise.all([
          postJson(RE.revisionEdit),
          (async () => {
            await page.fill(
              `[data-testid="listing-revision-statement-${benignIndex}"] textarea`,
              `${benignText.trim()} Built for everyday carry.`,
            )
            await click('[data-testid="listing-revision-edit-submit"]')
          })(),
        ])
        await page.waitForTimeout(500)
        const benignError = await t('[data-testid="listing-revision-error"]')
        const v2 = await t('[data-testid="listing-revision-current"]')
        record(
          `${tag} 款不越界的措辞修订产生新版本（变更后旧批准不再对应当前刊登）`,
          !benignError && v2.includes('v2'),
          `${benignError}；${v2}`,
        )

        const stalePickIds = await page.$$eval('[data-testid^="draft-csv-pick-"]', (nodes) =>
          nodes.map((node) =>
            (node.getAttribute('data-testid') || '').replace('draft-csv-pick-', ''),
          ),
        )
        const staleExport = await exportCsv(stalePickIds[0] || '')
        record(
          `${tag} 款用失效的旧预检导出被拒（没有任何文件产生）`,
          staleExport.status >= 400 && Boolean(staleExport.error) && !staleExport.exportId,
          `HTTP ${staleExport.status}；${staleExport.error}`,
        )

        // 重新审批：重新挂载让核验面板读到 v2，再批准一次。
        await reloadPanels(scenario.name)
        const drift = await t('[data-testid="claim-review-queue"]')
        note(`approve-${tag}-drift`, drift)
        const secondApproval = await approve()
        record(
          `${tag} 款变更后重新审批成立`,
          secondApproval.status < 300 && !secondApproval.error,
          `${secondApproval.status} ${secondApproval.error}`,
        )
        const secondPreview = await preview()
        record(
          `${tag} 款重新预检合格`,
          !secondPreview.error && secondPreview.summary.includes('合格 1 款'),
          `${secondPreview.summary}；错误：${secondPreview.error}`,
        )
      }

      const pickIds = await page.$$eval('[data-testid^="draft-csv-pick-"]', (nodes) =>
        nodes.map((node) => (node.getAttribute('data-testid') || '').replace('draft-csv-pick-', '')),
      )
      const exportTarget = pickIds[0] || ''
      const exported = await exportCsv(exportTarget)
      note(`export-${tag}`, `${exported.status} ${exported.receipt} ${exported.error}`)
      record(
        `${tag} 款生成私有无图草稿 CSV（成功文案明确是本地校验，不代表平台导入成功）`,
        exported.status < 300 &&
          Boolean(exported.exportId) &&
          exported.receipt.includes('本地校验') &&
          exported.receipt.includes('不代表平台导入成功'),
        `HTTP ${exported.status}；${exported.receipt}；错误：${exported.error}`,
      )
      record(
        `${tag} 款导出回执确认不含图片、不提供下载入口`,
        exported.receipt.includes('回读校验：未执行') &&
          exported.receipt.includes('可下载：否') &&
          (await t('[data-testid="draft-csv-image-notice"]')).length > 0,
        exported.receipt,
      )
      if (!exported.exportId) continue

      const delivered = await readbackAndDownload(exported.exportId)
      note(`download-${tag}`, `${delivered.status} ${delivered.summary} ${delivered.readbackError}`)
      record(
        `${tag} 款回读校验通过并登记成功`,
        delivered.status < 300 && !delivered.readbackError && Boolean(delivered.delivery),
        `HTTP ${delivered.status}；${delivered.readbackError}；${delivered.summary}`,
      )

      const rows = parseCsv(delivered.text)
      const summary = csvSummary(rows)
      note(`csv-${tag}`, JSON.stringify(summary).slice(0, 1200))
      artifacts[`csv${tag}`] = {
        filename: delivered.filename,
        header: summary.header,
        rows: summary.rowCount,
        prices: summary.prices,
        statuses: summary.statuses,
        published: summary.published,
      }
      record(
        `${tag} 款下载文件表头与固定本地模板逐字一致（无任何图片列）`,
        JSON.stringify(summary.header) === JSON.stringify(EXPORT_COLUMNS),
        summary.header.join('、'),
      )
      record(`${tag} 款下载文件恰好五行`, summary.rowCount === 5, String(summary.rowCount))
      record(
        `${tag} 款五行共用同一个 handle`,
        summary.handles.length === 1 && summary.handles[0] === handle,
        summary.handles.join('、'),
      )
      record(
        `${tag} 款金额与页面确认的美元售价一致`,
        summary.prices.every((price) => price === PRICE),
        summary.prices.join('、'),
      )
      record(
        `${tag} 款首行带草稿标志且未发布，同款后续行按商品级列留空`,
        summary.statuses[0] === 'draft' &&
          summary.published[0] === 'false' &&
          summary.statuses.slice(1).every((item) => item === '') &&
          summary.published.slice(1).every((item) => item === ''),
        `Status：${summary.statuses.join('|')}；Published：${summary.published.join('|')}`,
      )
      record(
        `${tag} 款文件正文不含任何图片链接或本地路径`,
        !/https?:\/\//i.test(delivered.text) &&
          !/\.(png|jpe?g|gif|webp)/i.test(delivered.text) &&
          !delivered.text.includes('/data/private'),
        delivered.text.slice(0, 200),
      )

      identity[tag] = {
        productId: exportTarget,
        handle,
        listingId,
        skuIds,
        text: delivered.text,
      }
      stable.push({
        step: `csv-${tag}`,
        header: summary.header,
        rows: summary.rowCount,
        prices: summary.prices,
        statuses: summary.statuses,
        published: summary.published,
        options: summary.options,
        handlePrefix: summary.handles.map(handlePrefix),
      })
    }

    // ---- AC3：B 的文件里不得出现 A 的任何标识 -------------------------
    if (identity.A && identity.B) {
      const forbidden = [
        identity.A.productId,
        identity.A.handle,
        identity.A.listingId,
        'BG-2026-001',
        ...identity.A.skuIds,
      ].filter(Boolean)
      const hits = forbidden.filter((needle) => identity.B.text.includes(needle))
      record(
        'B 款文件里 A 款标识零命中',
        hits.length === 0,
        hits.join('、') || `已核对 ${forbidden.length} 个标识`,
      )
    } else {
      record('B 款文件里 A 款标识零命中', false, 'A 或 B 的下载文件缺失，无法核对')
    }
  } catch (error) {
    record('驱动流程未中断', false, error && error.message ? error.message : String(error))
  } finally {
    await context.close()
    await browser.close()
  }

  const digestSource = JSON.stringify({
    assertions: assertions.map((item) => ({ name: item.name, ok: item.ok })),
    stable,
  })
  const report = {
    run_index: RUN_INDEX,
    mode: MODE,
    steps,
    assertions,
    failed_steps: failedSteps,
    artifacts,
    stable,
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
