const csrf = document.querySelector('meta[name="csrf-token"]').content
const dialog = document.querySelector('#upstream-dialog')
const form = document.querySelector('#upstream-form')
const toast = document.querySelector('#toast')
const discoverModelsButton = document.querySelector('#discover-models')
const modelSelectionDialog = document.querySelector('#model-selection-dialog')
const modelSelectionSearch = document.querySelector('#model-selection-search')
const modelSelectionList = document.querySelector('#model-selection-list')
const modelSelectionSelectAll = document.querySelector('#model-selection-select-all')
const modelSelectionConfirm = document.querySelector('#model-selection-confirm')
const addRouteButton = document.querySelector('#add-route')
const toggleRouteParamsButton = document.querySelector('#toggle-route-params')
const routeRows = document.querySelector('#route-rows')
const routeEmpty = document.querySelector('#route-empty')
const auditDialog = document.querySelector('#audit-dialog')
const auditVideo = document.querySelector('#audit-video')
const auditEvent = document.querySelector('#audit-event')
const auditJson = document.querySelector('#audit-json')
const copyAuditJsonButton = document.querySelector('#copy-audit-json')
const MAX_DURATION_SECONDS = 60
const publicLinkForm = document.querySelector('#public-link-form')
const publicLinkBaseUrl = document.querySelector('#public-link-base-url')
const publicVideoSettingsForm = document.querySelector('#public-video-settings-form')
const publicVideoDownloadLimit = document.querySelector('#public-video-download-limit')
const integrationDocumentButton = document.querySelector('#integration-document-button')
const taskSummary = document.querySelector('#task-summary')
const taskPagination = document.querySelector('#task-pagination')
const taskPageTotal = document.querySelector('#task-page-total')
const taskPageIndicator = document.querySelector('#task-page-indicator')
const taskPagePrev = document.querySelector('#task-page-prev')
const taskPageNext = document.querySelector('#task-page-next')
const taskPageSizeSelect = document.querySelector('#task-page-size')
let dashboard = { upstreams: [], tasks: [], stats: {} }
let activeAudit = null
let activeAuditView = 'request'
let activeDurationMenu = null
let pendingDiscoveredModels = []
let selectedDiscoveredModels = new Set()
let taskRefreshInFlight = false
let taskPage = 1

function updateResponsiveClass() {
  document.documentElement.classList.toggle('is-mobile', window.matchMedia('(max-width: 760px)').matches)
}

updateResponsiveClass()
window.addEventListener('resize', updateResponsiveClass)

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[char])
}

const toastIsPopover = typeof toast.showPopover === 'function'
if (toastIsPopover) toast.removeAttribute('hidden')

function showToast(message, tone = 'default') {
  toast.textContent = message
  toast.dataset.tone = tone
  if (toastIsPopover) {
    if (!toast.matches(':popover-open')) toast.showPopover()
  } else {
    toast.hidden = false
  }
  clearTimeout(showToast.timer)
  showToast.timer = setTimeout(() => {
    if (!toastIsPopover) {
      toast.hidden = true
      return
    }
    if (toast.matches(':popover-open')) toast.hidePopover()
  }, 2800)
}

function profileLabel(profile) {
  return dashboard.profiles?.find((item) => item.id === profile)?.label || profile
}

async function downloadIntegrationDocument(event) {
  event.preventDefault()
  integrationDocumentButton.setAttribute('aria-disabled', 'true')
  try {
    const response = await fetch(integrationDocumentButton.href, { cache: 'no-store' })
    if (response.status === 401) {
      window.location.assign('/admin/login')
      return
    }
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}))
      throw new Error(payload.detail || `生成失败 (${response.status})`)
    }
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = 'video-api-integration.md'
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
    showToast('对接文档已生成')
  } catch (error) {
    showToast(error instanceof Error ? error.message : '生成对接文档失败', 'error')
  } finally {
    integrationDocumentButton.removeAttribute('aria-disabled')
  }
}

function profileOptions(selected) {
  return (dashboard.profiles || [])
    .map((profile) => `<option value="${escapeHtml(profile.id)}"${profile.id === selected ? ' selected' : ''}>${escapeHtml(profile.label)}</option>`)
    .join('')
}

async function api(url, options = {}) {
  const headers = { ...(options.headers || {}) }
  if (options.method && options.method !== 'GET') headers['X-CSRF-Token'] = csrf
  const response = await fetch(url, { ...options, headers })
  if (response.status === 401) {
    window.location.assign('/admin/login')
    throw new Error('登录已过期')
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}))
    throw new Error(payload.detail || `请求失败 (${response.status})`)
  }
  return response.json()
}

function statusLabel(status) {
  const labels = { queued: '排队中', processing: '处理中', completed: '已完成', failed: '失败', rejected: '请求拒绝' }
  return labels[status] || status
}

// A create the upstream has not confirmed is still queued for the caller, but
// the operator needs to see that it is waiting on verification.
function taskStatusBadge(task) {
  if (task.create_state && task.status === 'queued') {
    return '<span class="task-status unconfirmed">待核对</span>'
  }
  return `<span class="task-status ${escapeHtml(task.status)}">${escapeHtml(statusLabel(task.status))}</span>`
}

function formatTime(timestamp) {
  if (!timestamp) return '—'
  return new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium' }).format(new Date(timestamp * 1000))
}

function formatJson(value) {
  if (value === null || value === undefined || value === '') return '无记录'
  if (typeof value === 'string') {
    try { return JSON.stringify(JSON.parse(value), null, 2) } catch { return value }
  }
  return JSON.stringify(value, null, 2)
}

async function copyText(value) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(value)
    return
  }
  const textarea = document.createElement('textarea')
  textarea.value = value
  textarea.setAttribute('readonly', '')
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.select()
  const copied = document.execCommand('copy')
  textarea.remove()
  if (!copied) throw new Error('复制失败')
}

function render() {
  for (const [key, value] of Object.entries(dashboard.stats)) {
    const node = document.querySelector(`#stat-${key}`)
    if (node) node.textContent = value
  }

  publicLinkBaseUrl.innerHTML = (dashboard.public_link_base_url_options || [])
    .map((url) => `<option value="${escapeHtml(url)}">${escapeHtml(url)}</option>`)
    .join('')
  publicLinkBaseUrl.value = dashboard.public_link_base_url || 'https://zl.yyapi.cloud'
  publicVideoDownloadLimit.value = dashboard.public_video_download_limit || 50

  const upstreamRows = document.querySelector('#upstream-rows')
  upstreamRows.innerHTML = dashboard.upstreams.map((upstream) => `
    <tr>
      <td><span class="state ${upstream.enabled ? 'enabled' : 'disabled'}">${upstream.enabled ? '启用' : '停用'}</span></td>
      <td><strong>${escapeHtml(upstream.name)}</strong>${upstream.passthrough_video_url ? '<span class="state passthrough" title="任务完成后直接返回上游原始链接">透传</span>' : ''}</td>
      <td><code>${escapeHtml(upstream.base_url)}</code></td>
      <td><div class="route-list">${upstream.routes.map((route) => `<span>${escapeHtml(route.model)}${route.mapped_upstream_model ? `<b>→ ${escapeHtml(route.upstream_model)}</b>` : ''}<small>${route.protocol} · ${escapeHtml(profileLabel(route.profile))}${route.durations?.length ? ` · ${route.durations.map((duration) => `${duration}s`).join(', ')}` : ''}</small></span>`).join('')}</div></td>
      <td>${upstream.priority}</td>
      <td class="align-right"><button class="table-action" data-edit="${upstream.id}" type="button">编辑</button></td>
    </tr>`).join('')
  document.querySelector('#upstream-empty').hidden = dashboard.upstreams.length > 0
  document.querySelector('#upstream-cards').innerHTML = dashboard.upstreams.map((upstream) => `
    <article class="mobile-item">
      <div class="mobile-item-heading">
        <div><strong>${escapeHtml(upstream.name)}</strong><span class="mobile-subtitle">优先级 ${upstream.priority}${upstream.passthrough_video_url ? ' · 透传返回链接' : ''}</span></div>
        <div class="mobile-item-actions"><span class="state ${upstream.enabled ? 'enabled' : 'disabled'}">${upstream.enabled ? '启用' : '停用'}</span><button class="table-action" data-edit="${upstream.id}" type="button">编辑</button></div>
      </div>
      <code class="mobile-url">${escapeHtml(upstream.base_url)}</code>
      <div class="route-list">${upstream.routes.map((route) => `<span>${escapeHtml(route.model)}${route.mapped_upstream_model ? `<b>→ ${escapeHtml(route.upstream_model)}</b>` : ''}<small>${route.protocol} · ${escapeHtml(profileLabel(route.profile))}${route.durations?.length ? ` · ${route.durations.map((duration) => `${duration}s`).join(', ')}` : ''}</small></span>`).join('')}</div>
    </article>`).join('')

  const taskRows = document.querySelector('#task-rows')
  taskRows.innerHTML = dashboard.tasks.map((task) => `
    <tr>
      <td><code>${escapeHtml(task.relay_request_id)}</code></td>
      <td>${escapeHtml(task.model)}</td>
      <td>${escapeHtml(task.upstream_name)}</td>
      <td>${taskStatusBadge(task)}</td>
      <td>${formatTime(task.created_at)}</td>
      <td class="align-right"><button class="table-action" data-audit="${escapeHtml(task.relay_request_id)}" type="button">详情</button></td>
    </tr>`).join('')
  document.querySelector('#task-empty').hidden = dashboard.tasks.length > 0
  document.querySelector('#task-cards').innerHTML = dashboard.tasks.map((task) => `
    <article class="mobile-item task-item">
      <div class="mobile-item-heading"><code>${escapeHtml(task.relay_request_id)}</code>${taskStatusBadge(task)}</div>
      <div class="task-summary"><strong>${escapeHtml(task.model)}</strong><span>${escapeHtml(task.upstream_name)}</span></div>
      <div class="mobile-item-footer"><time>${formatTime(task.created_at)}</time><button class="table-action" data-audit="${escapeHtml(task.relay_request_id)}" type="button">详情</button></div>
    </article>`).join('')
  renderTaskPagination()
}

function renderTaskPagination() {
  const page = dashboard.pagination
  const total = page?.total ?? dashboard.tasks.length
  taskSummary.textContent = total ? `共 ${total} 条记录` : '暂无记录'
  if (!total) {
    taskPagination.hidden = true
    return
  }
  taskPagination.hidden = false
  const first = (page.page - 1) * page.page_size + 1
  taskPageTotal.textContent = `第 ${first} – ${first + dashboard.tasks.length - 1} 条`
  taskPageIndicator.textContent = `${page.page} / ${page.pages}`
  taskPagePrev.disabled = page.page <= 1
  taskPageNext.disabled = page.page >= page.pages
}

async function loadDashboard() {
  dashboard = await api('/admin/api/dashboard')
  taskPage = dashboard.pagination?.page || 1
  render()
}

async function loadTasks() {
  const params = new URLSearchParams()
  const query = document.querySelector('#task-search').value.trim()
  const status = document.querySelector('#task-status').value
  if (query) params.set('q', query)
  if (status) params.set('status', status)
  params.set('page', taskPage)
  params.set('page_size', taskPageSizeSelect.value)
  const result = await api(`/admin/api/tasks?${params}`)
  dashboard.tasks = result.tasks
  dashboard.pagination = result.pagination
  taskPage = result.pagination.page
  render()
}

async function goToTaskPage(page) {
  taskPage = page
  try {
    await loadTasks()
  } catch (error) {
    showToast(error.message, 'error')
  }
}

async function refreshPendingTasks() {
  if (document.hidden || taskRefreshInFlight) return
  if (!dashboard.tasks.some((task) => task.status === 'queued' || task.status === 'processing')) return
  taskRefreshInFlight = true
  try {
    await loadTasks()
  } catch {
    // The next interval retries without interrupting other admin operations.
  } finally {
    taskRefreshInFlight = false
  }
}

function selectedAuditEvent() {
  if (!activeAudit) return null
  const eventId = Number(auditEvent.value)
  return activeAudit.events.find((event) => event.id === eventId) || activeAudit.events[0] || null
}

function renderAuditJson() {
  const event = selectedAuditEvent()
  if (activeAuditView === 'request') {
    auditJson.textContent = formatJson(activeAudit?.request_payload)
  } else if (activeAuditView === 'transformed') {
    auditJson.textContent = formatJson(activeAudit?.upstream_request_payload)
  } else if (activeAuditView === 'upstream') {
    auditJson.textContent = formatJson(event?.upstream_body)
  } else {
    auditJson.textContent = formatJson(event?.sanitized_body)
  }
  copyAuditJsonButton.disabled = !auditJson.textContent
}

function renderAuditDetail(task) {
  activeAudit = task
  document.querySelector('#audit-relay-id').textContent = task.relay_request_id
  document.querySelector('#audit-upstream-id').textContent = task.upstream_task_id || '尚未返回'
  document.querySelector('#audit-model').textContent = task.model
  document.querySelector('#audit-upstream').textContent = task.upstream_name
  document.querySelector('#audit-created').textContent = formatTime(task.created_at)
  document.querySelector('#audit-status').innerHTML = taskStatusBadge(task)

  // A refused request has no upstream task and no events; its only trace is
  // the reason. Show it here so the operator does not have to read the audit
  // JSON to learn why the gateway stopped the request.
  const errorSection = document.querySelector('#audit-error-section')
  const reason = String(task.error || '').trim()
  errorSection.hidden = !reason
  document.querySelector('#audit-error-heading').textContent = task.status === 'rejected' ? '拒绝原因' : '失败原因'
  document.querySelector('#audit-error').textContent = reason
  const rejected = task.status === 'rejected'
  document.querySelector('.media-section').hidden = rejected
  document.querySelector('.public-task-section').hidden = rejected

  const unconfirmed = Boolean(task.create_state) && task.status === 'queued' && !task.upstream_task_id
  document.querySelector('#create-check-section').hidden = !unconfirmed
  if (unconfirmed) {
    const submitting = task.create_state === 'submitting'
    document.querySelector('#create-check-note').textContent = submitting
      ? '创建请求正在提交，上游尚未答复。调用方已拿到临时任务 ID，结果确认后会自动接上。'
      : '上游没有明确答复是否创建了任务，为避免重复扣费不会自动重发。请到上游后台查到任务 ID 后在这里绑定；确认上游没有这个任务时，再标记失败（调用方会据此退款）。'
    document.querySelector('#upstream-task-id').value = ''
    document.querySelector('#upstream-task-form button').disabled = submitting
    document.querySelector('#fail-create-button').disabled = submitting
  }

  const sourceUrl = task.source_video_url || ''
  document.querySelector('#audit-source-url').textContent = sourceUrl || '尚未返回'
  const sourceOpen = document.querySelector('#audit-source-open')
  sourceOpen.hidden = !sourceUrl
  sourceOpen.href = sourceUrl || '#'
  document.querySelector('[data-copy-target="audit-source-url"]').disabled = !sourceUrl

  document.querySelector('#public-task-id').value = task.public_task_id || ''
  // A pass-through upstream returns its own official link, so the label must not
  // claim the link was desensitized.
  document.querySelector('#audit-public-url-label').textContent = task.passthrough_video_url ? '透传链接' : '脱敏链接'
  document.querySelector('#audit-public-url').textContent = task.sanitized_video_url || '填写公开任务 ID 后生成'
  document.querySelector('[data-copy-target="audit-public-url"]').disabled = !task.sanitized_video_url

  const videoAvailable = task.status === 'completed' && task.upstream_task_id
  auditVideo.hidden = !videoAvailable
  if (videoAvailable) {
    auditVideo.src = `/admin/api/tasks/${encodeURIComponent(task.relay_request_id)}/content`
    auditVideo.load()
  } else {
    auditVideo.removeAttribute('src')
    auditVideo.load()
  }

  auditEvent.innerHTML = task.events.map((event) => `
    <option value="${event.id}">${event.phase === 'create' ? '创建' : '轮询'} · HTTP ${event.http_status ?? '连接失败'} · ${formatTime(event.created_at)}</option>
  `).join('') || '<option value="">暂无事件</option>'
  activeAuditView = 'request'
  for (const tab of document.querySelectorAll('.audit-tab')) {
    const active = tab.dataset.auditView === activeAuditView
    tab.classList.toggle('active', active)
    tab.setAttribute('aria-selected', String(active))
  }
  renderAuditJson()
}

async function openAuditDialog(relayRequestId) {
  document.querySelector('#audit-loading').hidden = false
  document.querySelector('#audit-content').hidden = true
  auditDialog.showModal()
  try {
    const task = await api(`/admin/api/tasks/${encodeURIComponent(relayRequestId)}`)
    renderAuditDetail(task)
    document.querySelector('#audit-loading').hidden = true
    document.querySelector('#audit-content').hidden = false
  } catch (error) {
    auditDialog.close()
    showToast(error.message, 'error')
  }
}

function closeAuditDialog() {
  auditVideo.pause()
  auditVideo.removeAttribute('src')
  auditVideo.load()
  activeAudit = null
  auditDialog.close()
}

function updateRouteEmpty() {
  routeEmpty.hidden = routeRows.children.length > 0
}

// Keeps the toolbar label honest after rows are added, removed or reopened, so
// the button always describes what the next click will do.
function syncRouteParamsButton() {
  if (!toggleRouteParamsButton) return
  const rows = [...routeRows.children]
  const expanded = rows.some((row) => !row.querySelector('[data-route-params]')?.hidden)
  const collapsed = rows.some((row) => row.querySelector('[data-route-params]')?.hidden)
  toggleRouteParamsButton.textContent = expanded && !collapsed ? '收起全部参数' : '展开全部参数'
}

function routeDurations(route) {
  const values = Array.isArray(route.durations)
    ? route.durations
    : (route.duration_override ? [route.duration_override] : [])
  return [...new Set(values.map(Number))]
    .filter((duration) => Number.isInteger(duration) && duration >= 1 && duration <= MAX_DURATION_SECONDS)
    .sort((a, b) => a - b)
}

function durationRanges(values) {
  const durations = routeDurations({ durations: values })
  return durations.reduce((ranges, duration) => {
    const last = ranges.at(-1)
    if (last && duration === last.end + 1) last.end = duration
    else ranges.push({ start: duration, end: duration })
    return ranges
  }, [])
}

function formatDurationRange(range) {
  return range.start === range.end ? `${range.start}s` : `${range.start}–${range.end}s`
}

function updateDurationSummary(row) {
  const ranges = durationRanges(JSON.parse(row.dataset.durations || '[]'))
  row.querySelector('[data-duration-summary]').textContent = ranges.length ? ranges.map(formatDurationRange).join(', ') : '工作台默认'
  updateRouteSummary(row)
}

// 数量是唯一事实来源：留空与 0 同义（不支持），所以读取时统一按 0 处理。
function readMediaCount(row, field) {
  const raw = row.querySelector(`[data-route-field="${field}"]`).value.trim()
  if (raw === '') return 0
  const parsed = Math.trunc(Number(raw))
  if (!Number.isFinite(parsed)) return 0
  return Math.max(0, Math.min(50, parsed))
}

function mediaCountLabel(label, count) {
  return count > 0 ? `${label}${count}` : `${label}不支持`
}

function routeParamSummary(row) {
  const durations = durationRanges(JSON.parse(row.dataset.durations || '[]'))
  const resolutions = row.querySelector('[data-route-field="resolutions"]').value
    .split(/[,，]/).map((value) => value.trim()).filter(Boolean)
  const parts = [
    durations.length ? durations.map(formatDurationRange).join(', ') : '默认时长',
    resolutions.length ? resolutions.join(', ') : '默认分辨率',
    mediaCountLabel('图', readMediaCount(row, 'image_count')),
    mediaCountLabel('视', readMediaCount(row, 'video_count')),
    mediaCountLabel('音', readMediaCount(row, 'audio_count')),
  ]
  if (!row.querySelector('[data-route-forward="resolution"]').checked) parts.push('不传分辨率')
  return parts.join(' · ')
}

// The parameters live in a collapsed second row, so the summary has to track
// every edit: a stale summary would describe limits the relay does not honour.
function updateRouteSummary(row) {
  const summary = row.querySelector('[data-route-params-summary]')
  if (!summary) return
  summary.textContent = routeParamSummary(row)
  syncRouteSplitButton(row)
}

function closeDurationMenu() {
  if (!activeDurationMenu) return
  activeDurationMenu.menu.remove()
  activeDurationMenu = null
}

function openDurationMenu(row, trigger) {
  closeDurationMenu()
  const menu = document.createElement('div')
  menu.className = 'duration-menu'
  menu.innerHTML = `
    <div class="duration-input-row">
      <input data-duration-input type="number" min="1" max="${MAX_DURATION_SECONDS}" step="1" placeholder="秒数" aria-label="输入支持时长">
      <button data-duration-add type="button">添加</button>
    </div>
    <div class="duration-range-row">
      <input data-duration-range-start type="number" min="1" max="${MAX_DURATION_SECONDS}" step="1" placeholder="起始" aria-label="范围起始秒数">
      <span>至</span>
      <input data-duration-range-end type="number" min="1" max="${MAX_DURATION_SECONDS}" step="1" placeholder="结束" aria-label="范围结束秒数">
      <button data-duration-range-add type="button">添加范围</button>
    </div>
    <div data-duration-values class="duration-values"></div>`
  dialog.appendChild(menu)
  const rect = trigger.getBoundingClientRect()
  const menuRect = menu.getBoundingClientRect()
  const left = Math.min(Math.max(8, rect.left), window.innerWidth - menuRect.width - 8)
  const below = rect.bottom + 4
  const top = below + menuRect.height <= window.innerHeight - 8
    ? below
    : Math.max(8, rect.top - menuRect.height - 4)
  menu.style.left = `${left}px`
  menu.style.top = `${top}px`
  activeDurationMenu = { menu, row }
  const renderValues = () => {
    const durations = routeDurations({ durations: JSON.parse(row.dataset.durations || '[]') })
    row.dataset.durations = JSON.stringify(durations)
    const ranges = durationRanges(durations)
    menu.querySelector('[data-duration-values]').innerHTML = ranges.length
      ? ranges.map((range) => `<span class="duration-value"><span>${formatDurationRange(range)}</span><button data-duration-remove-start="${range.start}" data-duration-remove-end="${range.end}" type="button" aria-label="移除 ${range.start}${range.start === range.end ? '' : ` 至 ${range.end}`} 秒">×</button></span>`).join('')
      : '<span class="duration-empty">未添加，使用工作台默认</span>'
    updateDurationSummary(row)
  }
  const addDuration = () => {
    const input = menu.querySelector('[data-duration-input]')
    const duration = Number(input.value)
    if (!Number.isInteger(duration) || duration < 1 || duration > MAX_DURATION_SECONDS) {
      showToast(`请输入 1-${MAX_DURATION_SECONDS} 之间的整数秒数`, 'error')
      input.focus()
      return
    }
    const durations = routeDurations({ durations: JSON.parse(row.dataset.durations || '[]') })
    row.dataset.durations = JSON.stringify([...durations, duration])
    input.value = ''
    renderValues()
    input.focus()
  }
  const addDurationRange = () => {
    const startInput = menu.querySelector('[data-duration-range-start]')
    const endInput = menu.querySelector('[data-duration-range-end]')
    const start = Number(startInput.value)
    const end = Number(endInput.value)
    if (
      !Number.isInteger(start) || !Number.isInteger(end) ||
      start < 1 || end > MAX_DURATION_SECONDS || start > end
    ) {
      showToast(`请输入有效范围，例如 2 至 15（最大 ${MAX_DURATION_SECONDS} 秒）`, 'error')
      startInput.focus()
      return
    }
    const durations = JSON.parse(row.dataset.durations || '[]')
    const range = Array.from({ length: end - start + 1 }, (_, index) => start + index)
    row.dataset.durations = JSON.stringify([...durations, ...range])
    startInput.value = ''
    endInput.value = ''
    renderValues()
    startInput.focus()
  }
  menu.querySelector('[data-duration-add]').addEventListener('click', addDuration)
  menu.querySelector('[data-duration-range-add]').addEventListener('click', addDurationRange)
  menu.querySelector('[data-duration-input]').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault()
      addDuration()
    }
  })
  for (const input of menu.querySelectorAll('[data-duration-range-start], [data-duration-range-end]')) {
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault()
        addDurationRange()
      }
    })
  }
  menu.addEventListener('click', (event) => {
    const removeButton = event.target.closest('[data-duration-remove-start]')
    if (!removeButton) return
    const start = Number(removeButton.dataset.durationRemoveStart)
    const end = Number(removeButton.dataset.durationRemoveEnd)
    const durations = JSON.parse(row.dataset.durations || '[]').filter((duration) => duration < start || duration > end)
    row.dataset.durations = JSON.stringify(durations)
    renderValues()
  })
  renderValues()
}

function addRouteRow(route = {}, before = null) {
  const row = document.createElement('div')
  row.className = `route-editor-row${route.enabled === false ? ' route-disabled' : ''}`
  const mappedUpstreamModel = route.upstream_model || route.mapped_upstream_model || ''
  const selectedDurations = routeDurations(route)
  const protocol = route.protocol || 'videos'
  const selectedProfile = protocol === 'ark-v3' ? (route.profile || 'ark-seedance-2') : protocol === 'o10-grok' ? (route.profile || 'grok-auto') : protocol === 'sub2api-video' ? (route.profile || 'sub2api-video') : protocol === 'mai-token' ? (route.profile || 'mai-token-720p') : protocol === 'funai' ? (route.profile || 'funai-veo') : protocol === 'autodl-comfyui' ? (route.profile || 'autodl-comfyui') : protocol === 'rolldek' ? (route.profile || 'rolldek-sd2-ch4') : protocol === 'fuyao' ? (route.profile || 'fuyao-video') : protocol === 'wangyue' ? (route.profile || 'wangyue-seedance-mini') : protocol === 'xingapi' ? (route.profile || 'xingapi-video') : (route.profile || 'default')
  row.dataset.durations = JSON.stringify(selectedDurations)
  row.innerHTML = `
    <div class="route-row-main">
    <label class="route-cell" data-route-cell="model"><span class="route-cell-label">对外模型名</span>
    <input data-route-field="model" maxlength="160" value="${escapeHtml(route.model || '')}" placeholder="对外模型名" aria-label="对外模型名">
    </label>
    <label class="route-cell" data-route-cell="protocol"><span class="route-cell-label">请求协议</span>
    <select data-route-field="protocol" aria-label="请求协议">
      <option value="videos"${protocol === 'videos' ? ' selected' : ''}>videos</option>
      <option value="seedance"${protocol === 'seedance' ? ' selected' : ''}>seedance</option>
      <option value="ark-v3"${protocol === 'ark-v3' ? ' selected' : ''}>ark-v3（方舟原生）</option>
      <option value="o10-grok"${protocol === 'o10-grok' ? ' selected' : ''}>o10-grok（Grok）</option>
      <option value="sub2api-video"${protocol === 'sub2api-video' ? ' selected' : ''}>sub2api-video（Sub2API）</option>
      <option value="mai-token"${protocol === 'mai-token' ? ' selected' : ''}>mai-token（MAI Token）</option>
      <option value="funai"${protocol === 'funai' ? ' selected' : ''}>funai（FunAI）</option>
      <option value="autodl-comfyui"${protocol === 'autodl-comfyui' ? ' selected' : ''}>autodl-comfyui（AutoDL）</option>
      <option value="rolldek"${protocol === 'rolldek' ? ' selected' : ''}>rolldek（RollDek）</option>
      <option value="fuyao"${protocol === 'fuyao' ? ' selected' : ''}>fuyao（扶摇 API）</option>
      <option value="wangyue"${protocol === 'wangyue' ? ' selected' : ''}>wangyue（望月号池）</option>
      <option value="xingapi"${protocol === 'xingapi' ? ' selected' : ''}>xingapi（XingAPI）</option>
    </select>
    </label>
    <label class="route-cell" data-route-cell="profile"><span class="route-cell-label">请求格式</span>
    <select data-route-field="profile" aria-label="请求格式"${protocol === 'seedance' ? ' disabled' : ''}>${profileOptions(protocol === 'seedance' ? 'default' : selectedProfile)}</select>
    </label>
    <label class="route-cell" data-route-cell="upstream"><span class="route-cell-label">映射上游模型名</span>
    <input data-route-field="upstream_model" maxlength="160" value="${escapeHtml(mappedUpstreamModel)}" placeholder="上游模型名" aria-label="映射上游模型名">
    </label>
    <div class="route-cell" data-route-cell="params"><span class="route-cell-label">能力与参数</span>
      <button class="route-params-toggle" data-route-params-toggle type="button" aria-expanded="false" title="展开或收起这一行的能力参数">
        <span data-route-params-summary class="route-params-summary"></span><span class="route-params-caret" aria-hidden="true">▾</span>
      </button>
    </div>
    <label class="route-enabled-cell" data-route-cell="enabled"><span class="route-cell-label">启用</span><input data-route-enabled type="checkbox"${route.enabled !== false ? ' checked' : ''} aria-label="启用模型"></label>
    <button class="route-remove" type="button" title="移除此模型" aria-label="移除此模型">×</button>
    <button class="route-split" data-route-split type="button" aria-label="按分辨率拆分">拆</button>
    </div>
    <div class="route-row-params" data-route-params hidden>
      <label class="route-param"><span>支持时长</span>
        <button class="duration-picker" data-duration-trigger data-duration-summary type="button">${selectedDurations.length ? durationRanges(selectedDurations).map(formatDurationRange).join(', ') : '工作台默认'}</button>
      </label>
      <label class="route-param"><span>支持分辨率</span>
        <input data-route-field="resolutions" maxlength="620" value="${escapeHtml((route.resolutions || []).join(', '))}" placeholder="工作台默认" aria-label="支持分辨率" title="多个分辨率用逗号分隔">
      </label>
      <label class="route-param"><span>图片数量</span>
        <span class="route-param-number"><input data-route-field="image_count" type="number" min="0" max="50" placeholder="0" value="${route.image_count ?? ''}" aria-label="图片数量" title="该模型最多能接收几张参考图片；留空或 0 表示不支持，用户传了会直接拒绝"><span>张</span></span>
      </label>
      <label class="route-param"><span>视频数量</span>
        <span class="route-param-number"><input data-route-field="video_count" type="number" min="0" max="50" placeholder="0" value="${route.video_count ?? ''}" aria-label="视频数量" title="该模型最多能接收几段参考视频；留空或 0 表示不支持，用户传了会直接拒绝"><span>个</span></span>
      </label>
      <label class="route-param"><span>音频数量</span>
        <span class="route-param-number"><input data-route-field="audio_count" type="number" min="0" max="50" placeholder="0" value="${route.audio_count ?? ''}" aria-label="音频数量" title="该模型最多能接收几段参考音频；留空或 0 表示不支持，用户传了会直接拒绝"><span>个</span></span>
      </label>
      <label class="route-param route-param-flag"><span>传分辨率</span>
        <input data-route-forward="resolution" type="checkbox"${route.forward_resolution !== false ? ' checked' : ''} aria-label="传分辨率">
      </label>
      <label class="route-param route-param-flag" title="提交上游后在后台读取每个参考视频的索引，量出真实时长，供 New API 按参考视频秒数计费；量不出的视频按上限计费"><span>计量参考视频</span>
        <input data-route-measure="reference_video" type="checkbox"${route.measure_reference_video ? ' checked' : ''} aria-label="计量参考视频时长">
      </label>
    </div>`
  routeRows.insertBefore(row, before)
  updateRouteSummary(row)
  updateRouteEmpty()
  syncRouteParamsButton()
  return row
}

function setRouteRows(routes) {
  closeDurationMenu()
  routeRows.innerHTML = ''
  for (const route of routes) addRouteRow(route)
  updateRouteEmpty()
  syncRouteParamsButton()
}

function readRowResolutions(row) {
  return [...new Set(row.querySelector('[data-route-field="resolutions"]').value
    .split(/[,，]/).map((value) => value.trim()).filter(Boolean))]
}

function readRouteRow(row, preserveBlankModel = false) {
  const model = row.querySelector('[data-route-field="model"]').value.trim()
  const upstreamModel = row.querySelector('[data-route-field="upstream_model"]').value.trim()
  const durations = JSON.parse(row.dataset.durations || '[]')
  const effectiveModel = model || upstreamModel
  if (!effectiveModel) throw new Error('每一行都必须填写对外模型名或映射上游模型名')
  return {
    model: preserveBlankModel ? model : effectiveModel,
    upstream_model: upstreamModel,
    protocol: row.querySelector('[data-route-field="protocol"]').value,
    profile: row.querySelector('[data-route-field="profile"]').value,
    durations,
    resolutions: readRowResolutions(row),
    duration_override: durations.length === 1 ? durations[0] : null,
    image_count: readMediaCount(row, 'image_count'),
    video_count: readMediaCount(row, 'video_count'),
    audio_count: readMediaCount(row, 'audio_count'),
    forward_resolution: row.querySelector('[data-route-forward="resolution"]').checked,
    measure_reference_video: row.querySelector('[data-route-measure="reference_video"]').checked,
    enabled: row.querySelector('[data-route-enabled]').checked,
  }
}

function readRoutes(allowEmpty = false, preserveBlankModel = false) {
  const routes = [...routeRows.children].map((row) => readRouteRow(row, preserveBlankModel))
  if (!routes.length && !allowEmpty) throw new Error('至少需要一个模型路由')
  // Only public names must be unique: split rows share one upstream model.
  const publicModels = routes.map((route) => route.model || route.upstream_model)
  if (new Set(publicModels).size !== publicModels.length) throw new Error('对外模型名不能重复')
  return routes
}

// The split button only makes sense for a row that lists several resolutions
// and forwards them; otherwise every split row would behave the same.
function syncRouteSplitButton(row) {
  const button = row.querySelector('[data-route-split]')
  if (!button) return
  const count = readRowResolutions(row).length
  const forwards = row.querySelector('[data-route-forward="resolution"]').checked
  button.disabled = count < 2 || !forwards
  button.title = !forwards
    ? '这一行不传分辨率，拆分后各行效果相同'
    : count < 2
      ? '至少需要两个分辨率才能拆分'
      : `按分辨率拆成 ${count} 行：对外模型名-分辨率`
}

// One row per resolution, named ``<public name>-<resolution>``, all mapped to
// the same upstream model. The proxy pins a single-resolution route to that
// resolution, so each split name really produces its own size.
function splitRouteRow(row) {
  const route = readRouteRow(row)
  if (route.resolutions.length < 2) {
    showToast('至少需要两个分辨率才能拆分', 'error')
    return
  }
  if (!route.forward_resolution) {
    showToast('这一行不传分辨率，拆分后各行效果相同', 'error')
    return
  }
  const baseName = route.model
  const splitNames = route.resolutions.map((resolution) => `${baseName}-${resolution}`)
  const tooLong = splitNames.find((name) => name.length > 160)
  if (tooLong) {
    showToast(`对外模型名超过 160 个字符：${tooLong}`, 'error')
    return
  }
  const otherNames = new Set([...routeRows.children]
    .filter((other) => other !== row)
    .map((other) => {
      const model = other.querySelector('[data-route-field="model"]').value.trim()
      return model || other.querySelector('[data-route-field="upstream_model"]').value.trim()
    }))
  const clash = splitNames.find((name) => otherNames.has(name))
  if (clash) {
    showToast(`对外模型名已存在：${clash}`, 'error')
    return
  }
  closeDurationMenu()
  const upstreamModel = route.upstream_model || baseName
  for (const [index, resolution] of route.resolutions.entries()) {
    addRouteRow({
      ...route,
      model: splitNames[index],
      upstream_model: upstreamModel,
      resolutions: [resolution],
    }, row)
  }
  row.remove()
  updateRouteEmpty()
  syncRouteParamsButton()
  showToast(`已拆分为 ${splitNames.length} 个模型，保存后生效`)
}

function openDialog(upstream = null) {
  document.querySelector('#dialog-title').textContent = upstream ? '编辑上游' : '添加上游'
  document.querySelector('#upstream-id').value = upstream?.id || ''
  document.querySelector('#upstream-name').value = upstream?.name || ''
  document.querySelector('#upstream-priority').value = upstream?.priority ?? 100
  document.querySelector('#upstream-base-url').value = upstream?.base_url || 'https://pidoi.com'
  document.querySelector('#upstream-api-key').value = ''
  document.querySelector('#upstream-passthrough-video-url').checked = upstream?.passthrough_video_url ?? false
  setRouteRows(upstream?.routes || [])
  document.querySelector('#upstream-enabled').checked = upstream?.enabled ?? true
  document.querySelector('#delete-upstream').hidden = !upstream
  document.querySelector('#form-error').hidden = true
  dialog.showModal()
  document.querySelector('#upstream-name').focus()
}

function closeDialog() {
  closeDurationMenu()
  dialog.close()
  form.reset()
  setRouteRows([])
}

function filteredDiscoveredModels() {
  const query = modelSelectionSearch.value.trim().toLowerCase()
  return pendingDiscoveredModels.filter((model) => {
    if (!query) return true
    return `${model.upstream_model} ${profileLabel(model.profile)} ${model.protocol}`.toLowerCase().includes(query)
  })
}

function updateModelSelectionState() {
  const checkboxes = [...modelSelectionList.querySelectorAll('[data-model-select]')]
  const visibleSelectedCount = checkboxes.filter((checkbox) => checkbox.checked).length
  const selectedCount = selectedDiscoveredModels.size
  modelSelectionConfirm.disabled = selectedCount === 0
  modelSelectionConfirm.textContent = selectedCount ? `添加选中模型（${selectedCount}）` : '添加选中模型'
  modelSelectionSelectAll.checked = checkboxes.length > 0 && checkboxes.every((checkbox) => checkbox.checked)
  modelSelectionSelectAll.indeterminate = visibleSelectedCount > 0 && visibleSelectedCount < checkboxes.length
}

function renderModelSelectionList() {
  const models = filteredDiscoveredModels()
  modelSelectionList.innerHTML = models.length
    ? models.map((model) => `
      <label class="model-selection-item">
        <input type="checkbox" data-model-select="${escapeHtml(model.upstream_model)}"${selectedDiscoveredModels.has(model.upstream_model) ? ' checked' : ''}>
        <span><strong>${escapeHtml(model.upstream_model)}</strong><small>${escapeHtml(profileLabel(model.profile))} · ${escapeHtml(model.protocol)}</small></span>
      </label>`).join('')
    : '<p class="model-selection-empty">没有匹配的未添加模型</p>'
  modelSelectionList.querySelectorAll('[data-model-select]').forEach((checkbox) => {
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) selectedDiscoveredModels.add(checkbox.dataset.modelSelect)
      else selectedDiscoveredModels.delete(checkbox.dataset.modelSelect)
      updateModelSelectionState()
    })
  })
  updateModelSelectionState()
}

function openModelSelection(models) {
  pendingDiscoveredModels = models
  selectedDiscoveredModels = new Set()
  modelSelectionSearch.value = ''
  modelSelectionSelectAll.checked = false
  modelSelectionSelectAll.indeterminate = false
  renderModelSelectionList()
  modelSelectionDialog.showModal()
  modelSelectionSearch.focus()
}

function closeModelSelection() {
  pendingDiscoveredModels = []
  selectedDiscoveredModels = new Set()
  modelSelectionDialog.close()
}

discoverModelsButton.addEventListener('click', async () => {
  const baseUrl = document.querySelector('#upstream-base-url').value.trim()
  const apiKey = document.querySelector('#upstream-api-key').value
  const upstreamId = document.querySelector('#upstream-id').value
  if (!baseUrl) {
    document.querySelector('#form-error').textContent = '请先填写 Base URL'
    document.querySelector('#form-error').hidden = false
    return
  }
  discoverModelsButton.disabled = true
  discoverModelsButton.textContent = '获取中...'
  try {
    const result = await api('/admin/api/upstreams/models', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        upstream_id: upstreamId ? Number(upstreamId) : null,
        base_url: baseUrl,
        api_key: apiKey,
      }),
    })
    const currentRoutes = readRoutes(true, true)
    const currentByUpstream = new Map(currentRoutes.map((route) => [route.upstream_model || route.model, route]))
    const addedRoutes = result.models.filter((item) => !currentByUpstream.has(item.upstream_model))
    if (!addedRoutes.length) {
      showToast(`发现 ${result.models.length} 个模型，均已添加`)
    } else {
      openModelSelection(addedRoutes)
      showToast(`发现 ${result.models.length} 个模型，其中 ${addedRoutes.length} 个尚未添加`)
    }
  } catch (error) {
    document.querySelector('#form-error').textContent = error.message
    document.querySelector('#form-error').hidden = false
  } finally {
    discoverModelsButton.disabled = false
    discoverModelsButton.textContent = '同步上游模型'
  }

})

modelSelectionSearch.addEventListener('input', renderModelSelectionList)
modelSelectionSelectAll.addEventListener('change', () => {
  modelSelectionList.querySelectorAll('[data-model-select]').forEach((checkbox) => {
    checkbox.checked = modelSelectionSelectAll.checked
    if (checkbox.checked) selectedDiscoveredModels.add(checkbox.dataset.modelSelect)
    else selectedDiscoveredModels.delete(checkbox.dataset.modelSelect)
  })
  updateModelSelectionState()
})
modelSelectionConfirm.addEventListener('click', () => {
  const currentRoutes = readRoutes(true, true)
  const selectedRoutes = pendingDiscoveredModels.filter((model) => selectedDiscoveredModels.has(model.upstream_model))
  setRouteRows([...currentRoutes, ...selectedRoutes])
  closeModelSelection()
  showToast(`已追加 ${selectedRoutes.length} 个模型，原有顺序未改变`)
})
document.querySelectorAll('#model-selection-cancel, #model-selection-cancel-action').forEach((button) => {
  button.addEventListener('click', closeModelSelection)
})

addRouteButton.addEventListener('click', () => addRouteRow())
toggleRouteParamsButton.addEventListener('click', () => {
  const rows = [...routeRows.children]
  // Collapse only when every row is already open. Testing "any row is open"
  // instead would collapse everything from a half-open state, while the button
  // still reads `展开全部参数` -- the label and the action have to agree.
  const collapseAll = rows.length > 0
    && rows.every((row) => !row.querySelector('[data-route-params]')?.hidden)
  for (const row of rows) {
    const panel = row.querySelector('[data-route-params]')
    const trigger = row.querySelector('[data-route-params-toggle]')
    if (!panel || !trigger) continue
    panel.hidden = collapseAll
    trigger.setAttribute('aria-expanded', String(!panel.hidden))
    updateRouteSummary(row)
  }
  if (collapseAll) closeDurationMenu()
  syncRouteParamsButton()
})
routeRows.addEventListener('click', (event) => {
  const target = event.target instanceof Element ? event.target : null
  // The toggle holds the summary text and the caret, so the click usually lands
  // on a child element. Look up from `event.target` instead of matching it.
  const toggle = target?.closest('[data-route-params-toggle]')
  if (toggle) {
    const row = toggle.closest('.route-editor-row')
    const panel = row?.querySelector('[data-route-params]')
    if (!panel) return
    panel.hidden = !panel.hidden
    toggle.setAttribute('aria-expanded', String(!panel.hidden))
    updateRouteSummary(row)
    return
  }
  if (target?.matches('[data-duration-trigger]')) {
    openDurationMenu(target.closest('.route-editor-row'), target)
    return
  }
  const splitButton = target?.closest('[data-route-split]')
  if (splitButton) {
    try {
      splitRouteRow(splitButton.closest('.route-editor-row'))
    } catch (error) {
      showToast(error.message, 'error')
    }
    return
  }
  const removeButton = target?.closest('.route-remove')
  if (!removeButton) return
  closeDurationMenu()
  removeButton.closest('.route-editor-row').remove()
  updateRouteEmpty()
  syncRouteParamsButton()
})
routeRows.addEventListener('change', (event) => {
  const target = event.target instanceof Element ? event.target : null
  if (target?.matches('[data-route-enabled]')) {
    target.closest('.route-editor-row')?.classList.toggle('route-disabled', !target.checked)
    return
  }
  // Number and text edits need the same refresh, otherwise the collapsed summary
  // keeps advertising the previous limits until the row is reopened.
  const editedRow = target?.closest('.route-editor-row')
  if (editedRow && target?.matches('[data-route-field="resolutions"], [data-route-field="image_count"], [data-route-field="video_count"], [data-route-field="audio_count"], [data-route-forward="resolution"]')) {
    updateRouteSummary(editedRow)
  }
  if (!target?.matches('[data-route-field="protocol"]')) return
  const row = target.closest('.route-editor-row')
  const profile = row?.querySelector('[data-route-field="profile"]')
  if (!profile) return
  profile.disabled = target.value === 'seedance'
  if (profile.disabled) {
    profile.value = 'default'
  } else if (target.value === 'ark-v3') {
    profile.value = 'ark-seedance-2'
  } else if (target.value === 'o10-grok') {
    profile.value = 'grok-auto'
  } else if (target.value === 'sub2api-video') {
    profile.value = 'sub2api-video'
  } else if (target.value === 'mai-token') {
    profile.value = 'mai-token-720p'
  } else if (target.value === 'funai') {
    profile.value = 'funai-veo'
  } else if (target.value === 'autodl-comfyui') {
    profile.value = 'autodl-comfyui'
  } else if (target.value === 'rolldek') {
    profile.value = 'rolldek-sd25-ch1-15s'
  } else if (target.value === 'fuyao') {
    // Keep a Fuyao family the operator already picked; only fall back to the
    // generic profile when the row carried another channel's format.
    if (!profile.value.startsWith('fuyao-')) profile.value = 'fuyao-video'
  } else if (target.value === 'wangyue') {
    if (!profile.value.startsWith('wangyue-')) profile.value = 'wangyue-seedance-mini'
  } else if (target.value === 'xingapi') {
    profile.value = 'xingapi-video'
  } else if (profile.value === 'ark-seedance-2' || profile.value === 'autodl-comfyui' || profile.value === 'sub2api-video' || profile.value.startsWith('mai-token-') || profile.value.startsWith('funai-') || profile.value.startsWith('rolldek-') || profile.value.startsWith('fuyao-') || profile.value.startsWith('wangyue-') || profile.value.startsWith('xingapi-')) {
    profile.value = 'default'
  }
})
document.addEventListener('click', (event) => {
  if (!activeDurationMenu) return
  const target = event.target instanceof Node ? event.target : null
  if (activeDurationMenu.menu.contains(target) || (target instanceof Element && target.matches('[data-duration-trigger]'))) return
  closeDurationMenu()
})
window.addEventListener('resize', closeDurationMenu)

document.querySelector('#add-upstream').addEventListener('click', () => openDialog())
integrationDocumentButton.addEventListener('click', downloadIntegrationDocument)
document.querySelector('#close-dialog').addEventListener('click', closeDialog)
document.querySelector('#cancel-dialog').addEventListener('click', closeDialog)
document.querySelector('#refresh-button').addEventListener('click', async () => {
  await loadDashboard()
  showToast('数据已刷新')
})
setInterval(refreshPendingTasks, 5000)
publicLinkForm.addEventListener('submit', async (event) => {
  event.preventDefault()
  const button = publicLinkForm.querySelector('button[type="submit"]')
  button.disabled = true
  try {
    const result = await api('/admin/api/settings/public-link', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ public_base_url: publicLinkBaseUrl.value }),
    })
    dashboard.public_link_base_url = result.public_link_base_url
    showToast('返回域名已保存')
  } catch (error) {
    showToast(error.message, 'error')
  } finally {
    button.disabled = false
  }
})
publicVideoSettingsForm.addEventListener('submit', async (event) => {
  event.preventDefault()
  const button = publicVideoSettingsForm.querySelector('button[type="submit"]')
  button.disabled = true
  try {
    const result = await api('/admin/api/settings/public-video', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ download_limit: Number(publicVideoDownloadLimit.value) }),
    })
    dashboard.public_video_download_limit = result.public_video_download_limit
    publicVideoDownloadLimit.value = result.public_video_download_limit
    showToast('下载上限已保存')
  } catch (error) {
    showToast(error.message, 'error')
  } finally {
    button.disabled = false
  }
})
document.querySelector('#task-filter').addEventListener('submit', async (event) => {
  event.preventDefault()
  await goToTaskPage(1)
})
taskPagePrev.addEventListener('click', () => goToTaskPage(taskPage - 1))
taskPageNext.addEventListener('click', () => goToTaskPage(taskPage + 1))
taskPageSizeSelect.addEventListener('change', () => goToTaskPage(1))
document.querySelector('#task-rows').addEventListener('click', (event) => {
  if (event.target.dataset.audit) openAuditDialog(event.target.dataset.audit)
})
document.querySelector('#task-cards').addEventListener('click', (event) => {
  if (event.target.dataset.audit) openAuditDialog(event.target.dataset.audit)
})
document.querySelector('#upstream-rows').addEventListener('click', (event) => {
  const id = Number(event.target.dataset.edit)
  if (id) openDialog(dashboard.upstreams.find((item) => item.id === id))
})
dialog.addEventListener('cancel', (event) => event.preventDefault())
document.querySelector('#close-audit').addEventListener('click', closeAuditDialog)
auditDialog.addEventListener('click', (event) => {
  if (event.target === auditDialog) closeAuditDialog()
})
auditEvent.addEventListener('change', renderAuditJson)
document.querySelector('.audit-tabs').addEventListener('click', (event) => {
  const view = event.target.dataset.auditView
  if (!view) return
  activeAuditView = view
  for (const tab of document.querySelectorAll('.audit-tab')) {
    const active = tab.dataset.auditView === view
    tab.classList.toggle('active', active)
    tab.setAttribute('aria-selected', String(active))
  }
  renderAuditJson()
})
document.querySelector('#public-task-form').addEventListener('submit', async (event) => {
  event.preventDefault()
  if (!activeAudit) return
  try {
    const task = await api(`/admin/api/tasks/${encodeURIComponent(activeAudit.relay_request_id)}/public-task`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ public_task_id: document.querySelector('#public-task-id').value.trim() }),
    })
    renderAuditDetail(task)
    showToast('公开任务 ID 已保存')
  } catch (error) {
    showToast(error.message, 'error')
  }
})
document.querySelector('#upstream-task-form').addEventListener('submit', async (event) => {
  event.preventDefault()
  if (!activeAudit) return
  const upstreamTaskId = document.querySelector('#upstream-task-id').value.trim()
  if (!upstreamTaskId) return
  try {
    const task = await api(`/admin/api/tasks/${encodeURIComponent(activeAudit.relay_request_id)}/upstream-task`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ upstream_task_id: upstreamTaskId }),
    })
    renderAuditDetail(task)
    showToast('已绑定上游任务')
  } catch (error) {
    showToast(error.message, 'error')
  }
})
document.querySelector('#fail-create-button').addEventListener('click', async () => {
  if (!activeAudit) return
  if (!window.confirm('确认上游没有创建这个任务？标记失败后调用方会按失败处理并退款。')) return
  try {
    const task = await api(`/admin/api/tasks/${encodeURIComponent(activeAudit.relay_request_id)}/fail-create`, {
      method: 'POST',
    })
    renderAuditDetail(task)
    showToast('已标记为失败')
  } catch (error) {
    showToast(error.message, 'error')
  }
})
document.querySelectorAll('.copy-button').forEach((button) => {
  button.addEventListener('click', async () => {
    const value = document.querySelector(`#${button.dataset.copyTarget}`).textContent
    if (!value || button.disabled) return
    try {
      await copyText(value)
      showToast('已复制')
    } catch (error) {
      showToast(error.message, 'error')
    }
  })
})
copyAuditJsonButton.addEventListener('click', async () => {
  const value = auditJson.textContent
  if (!value || copyAuditJsonButton.disabled) return
  try {
    await copyText(value)
    showToast('已复制全部内容')
  } catch (error) {
    showToast(error.message, 'error')
  }
})

form.addEventListener('submit', async (event) => {
  event.preventDefault()
  const errorBox = document.querySelector('#form-error')
  errorBox.hidden = true
  try {
    const id = document.querySelector('#upstream-id').value
    const payload = {
      name: document.querySelector('#upstream-name').value,
      priority: Number(document.querySelector('#upstream-priority').value),
      base_url: document.querySelector('#upstream-base-url').value,
      api_key: document.querySelector('#upstream-api-key').value,
      enabled: document.querySelector('#upstream-enabled').checked,
      passthrough_video_url: document.querySelector('#upstream-passthrough-video-url').checked,
      routes: readRoutes(),
    }
    await api(id ? `/admin/api/upstreams/${id}` : '/admin/api/upstreams', {
      method: id ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    closeDialog()
    await loadDashboard()
    showToast('上游已保存')
  } catch (error) {
    errorBox.textContent = error.message
    errorBox.hidden = false
  }
})

document.querySelector('#delete-upstream').addEventListener('click', async () => {
  const id = document.querySelector('#upstream-id').value
  if (!id || !window.confirm('确认删除这个上游？')) return
  try {
    await api(`/admin/api/upstreams/${id}`, { method: 'DELETE' })
    closeDialog()
    await loadDashboard()
    showToast('上游已删除')
  } catch (error) {
    document.querySelector('#form-error').textContent = error.message
    document.querySelector('#form-error').hidden = false
  }
})

document.querySelector('#logout-button').addEventListener('click', async () => {
  await api('/admin/api/logout', { method: 'POST' })
  window.location.assign('/admin/login')
})

loadDashboard().catch((error) => showToast(error.message, 'error'))
