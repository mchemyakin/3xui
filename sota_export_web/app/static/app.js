const mainView = document.querySelector("#main-view");
const pageTitle = document.querySelector("#page-title");
const pageKicker = document.querySelector("#page-kicker");
const pageDescription = document.querySelector("#page-description");
const refreshButton = document.querySelector("#refresh-view");
const logoutButton = document.querySelector("#logout-view");
const sessionBadge = document.querySelector("#session-badge");
const toastRegion = document.querySelector("#toast-region");
const modalRoot = document.querySelector("#modal-root");

const routeMeta = {
  dashboard: { title: "Обзор", kicker: "Центр управления", description: "Состояние инфраструктуры и активной конфигурации." },
  groups: { title: "Группы", kicker: "Единый центр управления", description: "Generations, экспорт, узлы и автоматический выбор." },
  servers: { title: "Ключи для панелей", kicker: "Ключи доступа", description: "Создание VLESS-ключей напрямую из ваших групп." },
  custom: { title: "Custom upstreams", kicker: "Xray custom nodes", description: "VLESS import, transport, адреса и управление custom upstreams." },
  latency: { title: "Замеры", kicker: "Latency control", description: "Status, schedule, Direct/proxy routes и ручной TCP pass." },
  backups: { title: "Резервные копии", kicker: "Восстановление", description: "Список копий, даты, размеры и создание вручную." },
  settings: { title: "Настройки", kicker: "Система", description: "Версии, состояние helper и службы." },
};

const operationIds = new Map();
const oneTimeOperationPaths = new Set(["/api/admin/latency/settings", "/api/admin/custom", "/api/admin/groups", "/api/admin/devices/provision"]);
const deviceLoginPath = /^\/api\/admin\/devices\/[^/]+\/login$/;
const state = {
  csrfToken: null,
  routeVersion: 0,
  upstream: null,
  selectedGenerationId: null,
  exportJob: null,
  exportTimer: null,
  exportPollingError: null,
  exportPollInFlight: false,
  latencyStatus: null,
  latencyError: null,
  latencySettingsCache: null,
  selectionPending: null,
  groupsData: null,
  selectedGroupId: null,
  customUpstreams: [],
  customById: new Map(),
  devices: [],
  preferredDeviceServers: new Map(),
};
const numberFormat = new Intl.NumberFormat("ru-RU");
const SVG_NAMESPACE = "http://www.w3.org/2000/svg";
let dialogSequence = 0;
let assignmentNodeSequence = 0;
let focusHeading = false;

class ApiError extends Error {
  constructor(message, status = 0, code = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

function dom(tag, options = {}, ...children) {
  const element = document.createElement(tag);
  if (options.className) element.className = options.className;
  if (options.text !== undefined && options.text !== null) element.textContent = String(options.text);
  for (const [name, value] of Object.entries(options.attrs || {})) {
    if (value === false || value === null || value === undefined) continue;
    element.setAttribute(name, value === true ? "" : String(value));
  }
  for (const [name, value] of Object.entries(options.props || {})) element[name] = value;
  const append = (child) => {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) {
      child.forEach(append);
      return;
    }
    element.append(child instanceof Node ? child : document.createTextNode(String(child)));
  };
  children.forEach(append);
  return element;
}

function icon(name) {
  const svg = document.createElementNS(SVG_NAMESPACE, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NAMESPACE, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

function makeButton(label, options = {}) {
  const variant = options.variant || "secondary";
  const button = dom("button", {
    className: `button ${variant}${options.small ? " small" : ""}${options.iconOnly ? " icon-only" : ""}`,
    attrs: { type: options.type || "button", "aria-label": options.ariaLabel || null },
  });
  if (options.icon) button.append(icon(options.icon));
  if (!options.iconOnly) button.append(dom("span", { text: label }));
  return button;
}

function makeBadge(text, tone = "neutral", withIcon = null) {
  const badge = dom("span", { className: `badge ${tone}` });
  if (withIcon) badge.append(icon(withIcon));
  badge.append(dom("span", { text }));
  return badge;
}

function proxySchemeLabel(scheme) {
  return "VLESS";
}

function routeModeBadge(routeMode, fallbackActive = false, scheme = null) {
  const schemeLabel = proxySchemeLabel(scheme);
  if (routeMode === "direct" && fallbackActive) return makeBadge(`Direct (после сбоя ${schemeLabel})`, "warning", "alert");
  if (routeMode === "proxy") return makeBadge(`Через ${schemeLabel}`, "info", "shield");
  if (routeMode === "direct") return makeBadge("Прямые замеры", "neutral", "server");
  return makeBadge("Маршрут неизвестен", "neutral");
}

function sidecarBadge(sidecar) {
  if (!sidecar || !sidecar.state) return null;
  const running = sidecar.state === "running";
  const tone = running ? "success" : sidecar.state === "stopped" ? "danger" : "neutral";
  return makeBadge(`Sidecar: ${sidecar.state}`, tone);
}

async function ensureSession() {
  if (state.csrfToken) return;
  let response;
  try {
    response = await fetch("/api/session", { credentials: "same-origin" });
  } catch {
    throw new ApiError("Не удалось создать защищённую сессию. Проверьте соединение.");
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || typeof payload.csrf_token !== "string" || !payload.csrf_token) {
    throw new ApiError("Не удалось создать защищённую сессию.", response.status);
  }
  state.csrfToken = payload.csrf_token;
}

function responseError(response, payload) {
  const code = payload && typeof payload.code === "string" ? payload.code : null;
  if (code === "stale_conflict") return new ApiError("Активная конфигурация изменилась. Обновите данные и повторите действие.", response.status, code);
  if (code === "helper_unavailable" || response.status === 503) return new ApiError("Helper временно недоступен. Изменение не выполнено.", response.status, code || "helper_unavailable");
  if (response.status === 422) return new ApiError("Проверьте правильность заполненных полей.", response.status, code);
  if (response.status === 403) return new ApiError("Сессия истекла или запрос отклонён. Обновите страницу.", response.status, code);
  if (response.status === 404) return new ApiError("Запрошенные данные больше не найдены. Обновите страницу.", response.status, code);
  if (response.status === 408) return new ApiError("Каталог не получен (408). Проверьте helper и повторите действие вручную; автоматического retry нет.", response.status, code);
  if (response.status === 409) return new ApiError("Действие конфликтует с текущим состоянием. Обновите данные.", response.status, code);
  if (response.status === 429) return new ApiError("Сервис ограничил запросы. Автоматическое повторение отключено.", response.status, code);
  if (response.status >= 500) return new ApiError("Сервер не выполнил запрос. Автоматическое повторение отключено.", response.status, code);
  return new ApiError("Запрос не выполнен.", response.status, code);
}

async function api(path, options = {}) {
  const method = options.method || "GET";
  const mutating = method !== "GET";
  if (mutating) await ensureSession();
  const headers = { Accept: "application/json" };
  let requestBody = options.body ?? {};
  let operationKey = null;
  if (mutating) {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = state.csrfToken;
    if (path.startsWith("/api/admin/")) {
      if (oneTimeOperationPaths.has(path) || deviceLoginPath.test(path)) {
        requestBody = { ...requestBody, operation_id: crypto.randomUUID() };
      } else {
        operationKey = `${method} ${path} ${JSON.stringify(requestBody)}`;
        if (!operationIds.has(operationKey)) operationIds.set(operationKey, crypto.randomUUID());
        requestBody = { ...requestBody, operation_id: operationIds.get(operationKey) };
      }
    }
  }
  let response;
  let renewed = false;
  for (;;) {
    try {
      response = await fetch(path, {
        method,
        headers,
        credentials: "same-origin",
        body: mutating ? JSON.stringify(requestBody) : undefined,
      });
    } catch {
      throw new ApiError("Нет связи с сервером. Проверьте соединение и повторите действие вручную.");
    }
    if (response.status === 403 && mutating && !renewed) {
      renewed = true;
      state.csrfToken = null;
      try {
        await ensureSession();
      } catch {
        break;
      }
      headers["X-CSRF-Token"] = state.csrfToken;
      continue;
    }
    break;
  }
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    if (operationKey && response.status < 500) operationIds.delete(operationKey);
    throw responseError(response, payload);
  }
  if (operationKey) operationIds.delete(operationKey);
  return payload;
}

function currentRoute() {
  const route = window.location.hash.replace(/^#\//, "");
  if (route === "upstream") return "groups";
  return Object.hasOwn(routeMeta, route) ? route : "dashboard";
}

function formatNumber(value) {
  return Number.isFinite(Number(value)) ? numberFormat.format(Number(value)) : "—";
}

function formatBytes(value) {
  const bytes = Number(value);
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes === 0) return "0 Б";
  const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const amount = bytes / 1024 ** index;
  return `${amount.toLocaleString("ru-RU", { maximumFractionDigits: amount >= 10 || index === 0 ? 0 : 1 })} ${units[index]}`;
}

function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("ru-RU", { dateStyle: "medium", timeStyle: "short" });
}

function sectionHeading(title, description, action = null) {
  return dom("div", { className: "section-heading" },
    dom("div", {}, dom("h2", { text: title }), description ? dom("p", { text: description }) : null), action);
}

function metricCard(label, value, note, iconName) {
  return dom("article", { className: "card metric" },
    dom("div", { className: "metric-label" }, dom("span", { text: label }), icon(iconName)),
    dom("strong", { className: "metric-value", text: value }),
    dom("span", { className: "metric-note", text: note }));
}

function skeletonPage() {
  return dom("div", { className: "skeleton-layout", attrs: { role: "status", "aria-label": "Загрузка данных" } },
    dom("span", { className: "visually-hidden", text: "Загрузка данных…" }),
    dom("div", { className: "skeleton skeleton-title" }),
    dom("div", { className: "skeleton-grid" },
      dom("div", { className: "skeleton skeleton-card" }),
      dom("div", { className: "skeleton skeleton-card" }),
      dom("div", { className: "skeleton skeleton-card" })));
}

function emptyState(title, description, iconName = "archive") {
  return dom("div", { className: "empty-state" }, icon(iconName), dom("h2", { text: title }), dom("p", { text: description }));
}

function errorState(error, retry = null) {
  const container = dom("div", { className: "card error-state", attrs: { role: "alert" } }, icon("alert"),
    dom("h2", { text: "Не удалось загрузить данные" }),
    dom("p", { text: error instanceof Error ? error.message : "Неизвестная ошибка." }));
  if (retry) {
    const button = makeButton("Обновить данные", { icon: "refresh", variant: "secondary" });
    button.addEventListener("click", () => withPending(button, retry));
    container.append(button);
  }
  return container;
}

function showToast(message, tone = "info", action = null) {
  const toast = dom("div", { className: `toast ${tone}`, attrs: { role: tone === "error" ? "alert" : "status" } },
    icon(tone === "error" ? "alert" : tone === "success" ? "check" : "shield"));
  const content = dom("div", { className: "toast-content" }, dom("p", { text: message }));
  if (action) {
    const actionButton = makeButton(action.label, { small: true, variant: "secondary", icon: "refresh" });
    actionButton.addEventListener("click", () => {
      toast.remove();
      action.callback();
    });
    content.append(actionButton);
  }
  const close = makeButton("Закрыть", { icon: "close", iconOnly: true, variant: "ghost", ariaLabel: "Закрыть уведомление" });
  close.className = "toast-close";
  close.addEventListener("click", () => toast.remove());
  toast.append(content, close);
  toastRegion.append(toast);
  while (toastRegion.children.length > 4) toastRegion.firstElementChild.remove();
}

function handleMutationError(error) {
  showToast(error instanceof Error ? error.message : "Действие не выполнено.", "error",
    error instanceof ApiError && error.code === "stale_conflict" ? { label: "Обновить данные", callback: renderRoute } : null);
}

async function withPending(button, callback) {
  if (!button || button.dataset.pending === "true") return undefined;
  button.dataset.pending = "true";
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    return await callback();
  } finally {
    delete button.dataset.pending;
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
}

function closeDialogs() {
  for (const dialog of modalRoot.querySelectorAll("dialog[open]")) dialog.close("cancel");
}

function createDialog(title, description) {
  const sequence = ++dialogSequence;
  const titleId = `dialog-title-${sequence}`;
  const descriptionId = `dialog-description-${sequence}`;
  const dialog = dom("dialog", { className: "modal", attrs: { "aria-labelledby": titleId, "aria-describedby": descriptionId } });
  const form = dom("form", { className: "modal-form" });
  const close = makeButton("Закрыть", { icon: "close", iconOnly: true, variant: "ghost", ariaLabel: "Закрыть диалог" });
  close.addEventListener("click", () => dialog.close("cancel"));
  form.append(dom("div", { className: "modal-header" },
    dom("div", {}, dom("h2", { text: title, attrs: { id: titleId } }), dom("p", { text: description, attrs: { id: descriptionId } })), close));
  const body = dom("div", { className: "modal-body" });
  const footer = dom("div", { className: "modal-footer" });
  form.append(body, footer);
  dialog.append(form);
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  modalRoot.append(dialog);
  dialog.showModal();
  return { dialog, form, body, footer };
}

function showConfirm({ title, description, target = null, confirmLabel = "Подтвердить", danger = false, typedConfirmation = null }) {
  return new Promise((resolve) => {
    const { dialog, form, body, footer } = createDialog(title, description);
    form.method = "dialog";
    if (target) body.append(dom("div", { className: "confirm-target code", text: target }));
    let input = null;
    let error = null;
    if (typedConfirmation !== null) {
      input = dom("input", { attrs: { id: `confirm-input-${dialogSequence}`, autocomplete: "off", required: true, autofocus: true } });
      error = dom("p", { className: "form-error", text: "Текст не совпадает. Проверьте ввод.", attrs: { role: "alert", hidden: true } });
      body.append(dom("div", { className: "field" },
        dom("label", { text: `Введите «${typedConfirmation}» для подтверждения`, attrs: { for: input.id } }), input), error);
    }
    const cancel = makeButton("Отмена", { variant: "secondary", type: "submit" });
    cancel.value = "cancel";
    if (!input) cancel.autofocus = true;
    const confirm = makeButton(confirmLabel, { variant: danger ? "danger" : "primary", type: "submit" });
    confirm.value = "confirm";
    footer.append(cancel, confirm);
    form.addEventListener("submit", (event) => {
      if (event.submitter !== confirm) return;
      if (input && input.value !== typedConfirmation) {
        event.preventDefault();
        error.hidden = false;
        input.setAttribute("aria-invalid", "true");
        input.focus();
      }
    });
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
  });
}

async function toggleDashboardDevice(device, button) {
  if (device.authenticated !== true || !device.server) return;
  await withPending(button, async () => {
    try {
      if (device.connected === true) {
        await api(`/api/admin/devices/${encodeURIComponent(device.device_id)}/disconnect`, { method: "POST", body: {} });
        await api(`/api/admin/devices/${encodeURIComponent(device.device_id)}/stop`, { method: "POST", body: {} });
        showToast("Device отключён и остановлен.", "success");
      } else {
        await api(`/api/admin/devices/${encodeURIComponent(device.device_id)}/start`, { method: "POST", body: {} });
        await api(`/api/admin/devices/${encodeURIComponent(device.device_id)}/connect`, {
          method: "POST",
          body: { server: device.server, confirm: true },
        });
        showToast("Device запущен и подключён к сохранённому server.", "success");
      }
    } catch (error) {
      showToast(error instanceof Error ? error.message : "Device action не выполнен.", "error");
    }
    await renderRoute();
  });
}

async function checkDashboardDevice(device, button) {
  if (device.connected !== true) return;
  await withPending(button, async () => {
    try {
      await api(`/api/admin/devices/${encodeURIComponent(device.device_id)}/check`, { method: "POST", body: {} });
      showToast("last_check обновлён; device.list перезагружен.", "success");
      await renderRoute();
    } catch (error) {
      showToast(error instanceof Error ? error.message : "Не удалось обновить пинг.", "error");
    }
  });
}

function renderDashboardDevices(devices, loadError = null) {
  const section = dom("section", { className: "section" },
    sectionHeading("Sota devices", "Простое управление: running, connected, server, proxy и last ping."));
  if (loadError) {
    section.append(dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Не удалось загрузить device.list" }), dom("p", { text: loadError.message }))));
    return section;
  }
  if (!devices.length) {
    section.append(dom("div", { className: "card" }, emptyState("Devices не найдены", "Создайте device в Groups, затем вернитесь к Dashboard.", "server")));
    return section;
  }
  section.append(dom("div", { className: "dashboard-devices" }, devices.map((device) => {
    const connected = device.connected === true;
    const toggle = makeButton("Включить/Выключить", { icon: "power", variant: connected ? "danger" : "primary", small: true });
    const allowed = device.authenticated === true && Boolean(device.server);
    toggle.disabled = !allowed;
    if (!allowed) toggle.title = "Сначала активируйте HWID и выберите сервер в Groups";
    toggle.addEventListener("click", () => toggleDashboardDevice(device, toggle));
    const check = makeButton("Обновить пинг", { icon: "refresh", variant: "secondary", small: true });
    check.disabled = !connected;
    check.title = connected ? "Один device.check" : "Ping доступен только при connected";
    check.addEventListener("click", () => checkDashboardDevice(device, check));
    const lastCheck = device.last_check;
    const checkText = lastCheck
      ? `${lastCheck.ok === true ? "ok" : "error"} · HTTP ${lastCheck.http_status ?? "—"} · ${lastCheck.latency_ms ?? "—"} ms · ${lastCheck.stage || "—"}`
      : "Нет данных";
    return dom("article", { className: "card dashboard-device-card" },
      dom("div", { className: "dashboard-device-top" },
        dom("strong", { text: device.device_id }),
        dom("div", { className: "server-badges" },
          makeBadge(device.running ? "running" : "stopped", device.running ? "success" : "neutral"),
          makeBadge(connected ? "connected" : "disconnected", connected ? "success" : "warning"))),
      dom("dl", { className: "definition-list" },
        dom("div", {}, dom("dt", { text: "Server" }), dom("dd", { className: "code", text: device.server || "—" })),
        dom("div", {}, dom("dt", { text: "Proxy" }), dom("dd", { className: "code", text: device.proxy || "—" })),
        dom("div", {}, dom("dt", { text: "Auto-stop" }), dom("dd", { text: device.auto_stop === true ? `${idleMinutesFromSeconds(device.idle_seconds) || 15} мин` : "off" })),
        dom("div", {}, dom("dt", { text: "Last ping" }), dom("dd", { text: checkText }))),
      !allowed ? dom("p", { className: "field-hint", text: "Сначала активируйте HWID и выберите сервер в Groups" }) : null,
      dom("div", { className: "button-group" }, toggle, check));
  })));
  return section;
}

async function renderDashboard(version) {
  let payload;
  try {
    payload = await api("/api/admin/dashboard");
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
    return;
  }
  if (version !== state.routeVersion) return;
  if (!payload.available || !payload.status) {
    const refresh = makeButton("Обновить обзор", { icon: "refresh", variant: "secondary" });
    refresh.addEventListener("click", () => withPending(refresh, renderRoute));
    mainView.replaceChildren(dom("div", { className: "stack" },
      dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
        dom("div", {}, dom("strong", { text: "Helper недоступен" }), dom("p", { text: "Состояние служб и конфигурации временно неизвестно. Автоматических повторов и health-check нет." }))),
      dom("div", { className: "card" }, emptyState("Данные недоступны", "Проверьте helper на сервере, затем обновите раздел вручную.", "server")), refresh));
    return;
  }
  const status = payload.status;
  let devices = [];
  let devicesError = null;
  try {
    const devicePayload = await api("/api/admin/devices");
    devices = Array.isArray(devicePayload.devices) ? devicePayload.devices : [];
  } catch (error) {
    devicesError = error;
  }
  if (version !== state.routeVersion) return;
  const counts = status.counts || {};
  const serviceNames = { "x-ui": "3x-ui", "sota-sing-box": "sing-box" };
  const serviceRows = Object.entries(serviceNames).map(([id, name]) => {
    const service = status.services?.[id] || {};
    const active = service.active === true;
    return dom("div", { className: "service-row" },
      dom("div", { className: "service-name" }, icon("server"),
        dom("div", {}, dom("strong", { text: name }), dom("small", { text: service.state || "Состояние неизвестно" }))),
      makeBadge(active ? "Работает" : "Остановлен", active ? "success" : "danger"));
  });
  const blocked = Array.isArray(status.blocked_providers) ? status.blocked_providers.length : 0;
  mainView.replaceChildren(dom("div", { className: "stack dashboard-page" },
    blocked ? dom("div", { className: "notice warning" }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Есть ограничения провайдеров" }), dom("p", { text: `Отмечено провайдеров: ${blocked}. Панель не выполняет автоматических проверок узлов.` }))) : null,
    dom("section", { className: "section dashboard-summary", attrs: { "aria-labelledby": "summary-heading" } },
      dom("div", { className: "visually-hidden", text: "Сводка", attrs: { id: "summary-heading" } }),
      dom("div", { className: "grid metrics" },
        metricCard("Группы", formatNumber(counts.groups), "Независимые направления", "dashboard"),
        metricCard("Страны", formatNumber(counts.countries), "Доступные локации", "globe"),
        metricCard("VLESS", formatNumber(counts.vless), "Серверы в активной генерации", "server"))),
    dom("section", { className: "section" },
      sectionHeading("Активная конфигурация", "Изменения применяются только после подтверждения."),
      dom("article", { className: "card generation-hero" },
        dom("div", { className: "generation-identity" },
          dom("p", { text: "Active generation" }),
          dom("strong", { className: "generation-id code", text: status.active_generation_id || "—" }),
          dom("span", { className: "cell-note", text: `Previous generation: ${status.previous_generation_id || "—"}` })),
        makeBadge("Активна", "success", "check"))),
    dom("div", { className: "grid" },
      dom("article", { className: "card" },
        dom("div", { className: "card-heading" }, dom("div", {}, dom("h2", { text: "Службы" }), dom("p", { text: "Текущее состояние по данным helper" })), icon("server")),
        dom("div", { className: "service-list" }, serviceRows))),
    renderDashboardDevices(devices, devicesError),
  ));
}

function serverDisplayName(server) {
  if (server.custom) return state.customById.get(server.node_id)?.display_name || server.display_name || server.tag || server.node_id || "Custom upstream";
  return server.display_name || server.tag || server.node_id || "Без имени";
}

function latencyBadge(server) {
  const status = String(server.status || server.test_status || "").toLowerCase();
  const failed = ["error", "failed", "failure", "timeout"].includes(status);
  const value = Number(server.ms);
  const hasValue = server.ms !== null && server.ms !== undefined && Number.isFinite(value) && value >= 0;
  if (failed) return makeBadge(hasValue ? `${formatNumber(value)} ms` : "Ошибка", "danger");
  if (!hasValue) return makeBadge("Нет данных", "neutral");
  const tone = value >= 400 ? "danger" : value > 250 ? "warning" : "success";
  const quality = tone === "success" ? "хорошая" : tone === "warning" ? "средняя" : "плохая";
  const badge = makeBadge(`${formatNumber(value)} ms`, tone);
  badge.setAttribute("title", `Задержка: ${quality}`);
  badge.setAttribute("aria-label", `${formatNumber(value)} миллисекунд, ${quality} задержка`);
  return badge;
}

function quarantineState(server) {
  const status = String(server.status || "").toLowerCase();
  const disabled = server.enabled === false || status === "disabled";
  const degraded = !disabled && status === "degraded";
  return { disabled, degraded, quarantined: disabled || degraded };
}

function quarantineBadges(server, selected = false, omitStreak = false) {
  const quarantine = quarantineState(server);
  if (!quarantine.quarantined) return [];
  const label = quarantine.disabled ? "Отключён" : selected ? "Проблемный, резервный маршрут" : "Degraded";
  const streak = `bad ${formatNumber(server.bad_streak ?? 0)} · good ${formatNumber(server.good_streak ?? 0)}`;
  return [
    makeBadge(label, quarantine.disabled ? "danger" : "warning", quarantine.disabled ? "alert" : null),
    omitStreak ? null : makeBadge(streak, "neutral"),
  ];
}

function quarantineSummary(server, detailed = false) {
  const quarantine = quarantineState(server);
  if (!quarantine.quarantined) return "";
  const streak = `bad ${formatNumber(server.bad_streak ?? 0)} · good ${formatNumber(server.good_streak ?? 0)}`;
  if (!detailed) return streak;
  if (quarantine.disabled) {
    const reason = server.last_change_reason ? ` · ${server.last_change_reason}` : "";
    return `2 плохих замера${reason} · disabled_since: ${formatDate(server.disabled_since)} · вернётся после 2 хороших замеров <=250ms · ${streak}`;
  }
  return `Degraded · ${streak} · резервный маршрут сохраняется для selected node`;
}

function quarantineLegend() {
  return dom("p", { className: "field-hint quarantine-legend", text: "Quarantine: 2 bad >=400 ms/error отключают; 2 good <=250 ms возвращают; последний node не отключается." });
}

function transportBadge(server) {
  if (!server.custom) return null;
  const labels = { tcp: "TCP", xhttp: "xHTTP", grpc: "gRPC" };
  return makeBadge(labels[server.transport] || "Custom", "info");
}

function flattenLatencyServers(catalog) {
  const generations = Array.isArray(catalog.generations) ? catalog.generations : [];
  const generation = generations.find((item) => item.generation_id === catalog.active_generation_id)
    || (!catalog.active_generation_id ? generations.find((item) => item.active === true) : null);
  if (!generation) return [];
  const rows = [];
  for (const group of Array.isArray(generation.groups) ? generation.groups : []) {
    for (const country of Array.isArray(group.countries) ? group.countries : []) {
      for (const server of Array.isArray(country.servers) ? country.servers : []) {
        const groupName = group.display_name || group.group_id || "—";
        const countryName = country.display_name || country.country_id || "—";
        rows.push({
          groupKey: group.group_id || "—",
          groupName,
          groupId: group.group_id || "—",
          countryName,
          countryId: country.country_id || "—",
          server,
          unassigned: false,
          search: `${groupName} ${group.group_id || ""} ${countryName} ${country.country_id || ""} ${serverDisplayName(server)} ${server.node_id || ""}`.toLocaleLowerCase("ru-RU"),
        });
      }
    }
  }
  for (const server of Array.isArray(generation.unassigned) ? generation.unassigned : []) {
    const countryName = server.display_name || server.country_id || "—";
    rows.push({
      groupKey: "__unassigned__",
      groupName: "Unassigned",
      groupId: "Без группы",
      countryName,
      countryId: server.country_id || "—",
      server,
      unassigned: true,
      search: `Unassigned ${countryName} ${server.country_id || ""} ${serverDisplayName(server)} ${server.node_id || ""}`.toLocaleLowerCase("ru-RU"),
    });
  }
  return rows;
}

function latencyServerLabel(item) {
  const fullTag = serverDisplayName(item.server);
  const hostPrefix = fullTag.split(".", 1)[0] || fullTag;
  const countryPrefix = item.countryId && item.countryId !== "—" ? `${item.countryId} · ` : "";
  return `${countryPrefix}${hostPrefix}`;
}

function latencyServerOverview(rows) {
  const grouped = new Map();
  for (const item of rows) {
    if (!grouped.has(item.groupKey)) grouped.set(item.groupKey, { name: item.groupName, id: item.groupId, items: [] });
    grouped.get(item.groupKey).items.push(item);
  }
  const grid = dom("div", { className: "dashboard-server-grid", attrs: { "aria-label": "Серверы активной generation" } });
  for (const group of grouped.values()) {
    const chips = group.items.map((item) => {
      const server = item.server;
      const fullTag = serverDisplayName(server);
      const address = typeof server.address === "string" ? server.address : "";
      const quarantine = quarantineState(server);
      const statusClass = quarantine.disabled ? " is-disabled" : quarantine.degraded ? " is-degraded" : "";
      return dom("span", {
        className: `dashboard-server-chip${statusClass}`,
        attrs: { title: fullTag, "aria-label": fullTag, role: "group" },
      },
        dom("span", { className: "dashboard-chip-copy" },
          dom("span", { className: "dashboard-chip-label", text: latencyServerLabel(item) }),
          address ? dom("span", { className: "dashboard-chip-address code", text: address }) : null),
        latencyBadge(server),
        quarantine.disabled ? makeBadge("Отключён", "danger") : quarantine.degraded ? makeBadge("Degraded", "warning") : null);
    });
    grid.append(dom("article", { className: "dashboard-group-card" },
      dom("div", { className: "dashboard-group-heading" },
        dom("div", {}, dom("h3", { text: group.name }), dom("small", { text: group.id })),
        dom("span", { className: "dashboard-group-count", text: `${formatNumber(group.items.length)} nodes` })),
      dom("div", { className: "dashboard-chip-list" }, chips)));
  }
  return grid;
}

async function loadLatencyServers(version) {
  const layout = mainView.querySelector(".stack");
  if (!layout || version !== state.routeVersion || currentRoute() !== "latency") return;
  const search = dom("input", {
    attrs: { id: "latency-server-search", type: "search", autocomplete: "off", placeholder: "Группа, страна или tag" },
    props: { disabled: true },
  });
  const groupFilter = dom("select", { attrs: { id: "latency-group-filter" }, props: { disabled: true } },
    dom("option", { text: "Все группы", attrs: { value: "" } }));
  const count = makeBadge("Загрузка", "neutral");
  const routeBadge = dom("span", {});
  const content = dom("div", { attrs: { id: "latency-servers-content" } },
    dom("div", { className: "card", attrs: { role: "status", "aria-label": "Загрузка серверов" } },
      dom("div", { className: "skeleton skeleton-line short" }),
      dom("div", { className: "skeleton skeleton-line" }),
      dom("div", { className: "skeleton skeleton-line" })));
  layout.append(dom("section", { className: "section latency-servers-section", attrs: { id: "latency-servers" } },
    sectionHeading("Серверы и задержки", "Все узлы active generation и Unassigned · read-only · без pagination и активных проверок.", dom("div", { className: "button-group" }, routeBadge, count)),
    quarantineLegend(),
    dom("div", { className: "dashboard-server-controls" },
      dom("div", { className: "field" }, dom("label", { text: "Поиск по group, country или tag", attrs: { for: search.id } }), search),
      dom("div", { className: "field" }, dom("label", { text: "Группа", attrs: { for: groupFilter.id } }), groupFilter)),
    content));
  let catalog;
  try {
    catalog = await api("/api/admin/upstream");
  } catch (error) {
    if (version !== state.routeVersion) return;
    count.textContent = "Недоступно";
    content.replaceChildren(dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Каталог серверов недоступен" }),
        dom("p", { text: `${error.message} Latency status и настройки выше сохранены; повторный запрос не выполнялся автоматически.` }))));
    return;
  }
  if (version !== state.routeVersion) return;
  routeBadge.replaceChildren(routeModeBadge(state.latencyStatus?.route_mode || catalog.route_mode, state.latencyStatus?.fallback_active, state.latencyStatus?.proxy?.scheme));
  const rows = flattenLatencyServers(catalog);
  const groupOptions = new Map();
  for (const item of rows) if (!groupOptions.has(item.groupKey)) groupOptions.set(item.groupKey, item.groupName);
  for (const [value, label] of groupOptions) groupFilter.append(dom("option", { text: label, attrs: { value } }));
  if (!rows.length) {
    count.textContent = "0 серверов";
    content.replaceChildren(dom("div", { className: "card" }, emptyState("Нет серверов", "В active generation нет groups/servers или Unassigned узлов. Проверьте catalog.", "server")));
    return;
  }
  search.disabled = false;
  groupFilter.disabled = false;
  const renderFiltered = () => {
    const query = search.value.trim().toLocaleLowerCase("ru-RU");
    const group = groupFilter.value;
    const filtered = rows.filter((item) => (!query || item.search.includes(query)) && (!group || item.groupKey === group));
    count.textContent = `${formatNumber(filtered.length)} из ${formatNumber(rows.length)}`;
    if (!filtered.length) {
      content.replaceChildren(dom("div", { className: "card" }, emptyState("Ничего не найдено", "Измените поиск или фильтр группы. Выполняется только локальная фильтрация уже загруженных данных.", "server")));
      return;
    }
    content.replaceChildren(latencyServerOverview(filtered));
  };
  search.addEventListener("input", renderFiltered);
  groupFilter.addEventListener("change", renderFiltered);
  renderFiltered();
}

function activeExportJob(job = state.exportJob) {
  return Boolean(job && ["queued", "running"].includes(job.status));
}

function stopExportPolling() {
  if (state.exportTimer !== null) window.clearTimeout(state.exportTimer);
  state.exportTimer = null;
}

function scheduleExportPolling() {
  stopExportPolling();
  if (currentRoute() !== "groups" || !activeExportJob() || state.exportPollingError) return;
  state.exportTimer = window.setTimeout(pollExportJob, 1200);
}

async function pollExportJob() {
  state.exportTimer = null;
  const job = state.exportJob;
  if (!job || !activeExportJob(job) || currentRoute() !== "groups" || state.exportPollInFlight) return;
  state.exportPollInFlight = true;
  try {
    const updated = await api(`/api/scans/${encodeURIComponent(job.id)}`);
    if (!state.exportJob || state.exportJob.id !== job.id) return;
    state.exportJob = updated;
    state.exportPollingError = null;
  } catch (error) {
    state.exportPollingError = error;
  } finally {
    state.exportPollInFlight = false;
  }
  if (currentRoute() === "groups" && state.exportJob?.id === job.id) {
    renderExportPanel();
    scheduleExportPolling();
  }
}

function exportStatusContent(job) {
  const status = job.status || "unknown";
  const active = activeExportJob(job);
  const container = dom("div", {});
  const title = active ? "Экспорт выполняется" : status === "completed" ? "Экспорт завершён" : status === "completed_with_errors" ? "Экспорт завершён с ошибками" : status === "failed" ? "Экспорт не выполнен" : "Статус экспорта";
  container.append(dom("div", { className: "card-heading" },
    dom("div", {}, dom("h2", { text: title }), dom("p", { text: active ? "Получение конфигураций выполняется последовательно." : `Задание: ${job.id || "—"}` })),
    makeBadge(active ? "В работе" : status === "completed" ? "Готов" : "Завершён", active ? "info" : status === "completed" ? "success" : status === "failed" ? "danger" : "warning")));
  if (active) {
    const total = Math.max(Number(job.total) || 0, 1);
    const processed = Math.max(Number(job.processed) || 0, 0);
    container.append(dom("div", { className: "progress-wrap" },
      dom("div", { className: "progress-labels" },
        dom("span", { text: job.total ? `Обработано ${formatNumber(job.processed)} из ${formatNumber(job.total)}` : "Проверка ключа и получение списка серверов…" }),
        dom("span", { text: `${Math.min(100, Math.round(processed / total * 100))}%` })),
      dom("progress", { attrs: { max: total, value: processed, "aria-label": "Прогресс экспорта" } })));
  }
  container.append(dom("div", { className: "job-stats" },
    dom("div", { className: "job-stat" }, dom("strong", { text: formatNumber(job.processed) }), dom("span", { text: "Обработано" })),
    dom("div", { className: "job-stat" }, dom("strong", { text: formatNumber(job.exported) }), dom("span", { text: "Получено" })),
    dom("div", { className: "job-stat" }, dom("strong", { text: formatNumber(job.failed) }), dom("span", { text: "Ошибки" }))));
  if (state.exportPollingError) {
    const retry = makeButton("Обновить статус", { icon: "refresh", variant: "secondary", small: true });
    retry.addEventListener("click", () => withPending(retry, async () => {
      state.exportPollingError = null;
      await pollExportJob();
    }));
    container.append(dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Не удалось получить статус" }), dom("p", { text: state.exportPollingError.message })), retry));
  }
  if (status === "failed") container.append(dom("div", { className: "notice danger" }, icon("alert"),
    dom("div", {}, dom("strong", { text: "Экспорт остановлен" }), dom("p", { text: job.error || "Ключ не сохранён. Проверьте данные и запустите новый экспорт вручную." }))));
  if (status === "completed_with_errors") container.append(dom("div", { className: "notice warning" }, icon("alert"),
    dom("div", {}, dom("strong", { text: "Импорт недоступен" }), dom("p", { text: "В staged generation можно импортировать только полностью успешный экспорт без ошибок." }))));
  const actions = dom("div", { className: "job-actions" });
  if (job.download_url) {
    actions.append(dom("a", { className: "button secondary", attrs: { href: job.download_url, download: true } }, icon("import"), dom("span", { text: "Скачать список ключей (ZIP)" })));
  }
  if (status === "completed") {
    const importButton = makeButton("Импортировать в общий пул", { icon: "import", variant: "primary" });
    importButton.addEventListener("click", async () => {
      const confirmed = await showConfirm({
        title: "Импортировать экспорт?",
        description: "Все извлечённые серверы попадут в Unassigned pool. Автогруппы и inbounds не создаются, активная маршрутизация не изменится.",
        target: job.id,
        confirmLabel: "Импортировать",
      });
      if (!confirmed) return;
      await withPending(importButton, async () => {
        try {
          const result = await api("/api/admin/upstream/import", { method: "POST", body: { job_id: job.id } });
          state.selectedGenerationId = result.generation_id || result.active_generation_id || state.selectedGenerationId;
          state.exportJob = null;
          state.exportPollingError = null;
          stopExportPolling();
          showToast(`В общий пул импортировано серверов: ${result.counts?.nodes ?? result.countries ?? 0}.`, "success");
          await renderRoute();
        } catch (error) {
          handleMutationError(error);
        }
      });
    });
    actions.append(importButton);
  }
  if (!active) {
    const newExport = makeButton("Новый экспорт", { icon: "plus", variant: "secondary", small: true });
    newExport.addEventListener("click", () => {
      stopExportPolling();
      state.exportJob = null;
      state.exportPollingError = null;
      renderExportPanel();
    });
    actions.append(newExport);
    const deleteExport = makeButton("Удалить экспорт", { icon: "close", variant: "danger", small: true });
    deleteExport.addEventListener("click", async () => {
      const confirmed = await showConfirm({
        title: "Удалить export job?",
        description: "ZIP и извлечённые ключи будут удалены из памяти web-службы. Импортированный pool при этом сохранится.",
        target: job.id,
        confirmLabel: "Удалить экспорт",
        danger: true,
      });
      if (!confirmed) return;
      await withPending(deleteExport, async () => {
        try {
          await api(`/api/scans/${encodeURIComponent(job.id)}`, { method: "DELETE" });
          stopExportPolling();
          state.exportJob = null;
          state.exportPollingError = null;
          renderExportPanel();
          showToast("Export job и ZIP удалены.", "success");
        } catch (error) {
          handleMutationError(error);
        }
      });
    });
    actions.append(deleteExport);
  }
  if (actions.childElementCount) container.append(actions);
  return container;
}

function renderExportPanel() {
  const panel = document.querySelector("#export-panel");
  if (!panel) return;
  panel.replaceChildren();
  if (state.exportJob) {
    panel.append(exportStatusContent(state.exportJob));
    return;
  }
  const form = dom("form", { className: "form-grid", attrs: { id: "export-form" } });
  const keyInput = dom("input", {
    className: "key-input",
    attrs: { id: "sota-access-key", name: "access-key", type: "password", minlength: 36, maxlength: 36, placeholder: "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx", autocomplete: "off", autocapitalize: "off", spellcheck: "false", required: true },
  });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  const submit = makeButton("Запустить один экспорт", { icon: "import", variant: "primary", type: "submit" });
  form.append(dom("div", { className: "field" },
      dom("label", { text: "Новый ключ Sota", attrs: { for: keyInput.id } }), keyInput,
      dom("p", { className: "field-hint", text: "UUID передаётся только серверу. После отправки поле очищается, ключ не показывается и не сохраняется в браузере." })),
    error,
    dom("div", { className: "form-row" },
      dom("p", { className: "field-hint", text: "Экспорт запускается только этой кнопкой. Запросы конфигураций выполняются последовательно, без параллельного сканирования." }), submit));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    error.hidden = true;
    const accessKey = keyInput.value.trim();
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(accessKey)) {
      error.textContent = "Введите корректный ключ в формате UUID.";
      error.hidden = false;
      keyInput.focus();
      return;
    }
    keyInput.value = "";
    withPending(submit, async () => {
      try {
        state.exportJob = await api("/api/scans", { method: "POST", body: { access_key: accessKey } });
        state.exportPollingError = null;
        renderExportPanel();
        scheduleExportPolling();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  });
  panel.append(form);
}

function selectedForGeneration(generation, groupId) {
  return generation.selections?.[groupId] || state.upstream?.selections?.[groupId] || null;
}

function setDefaultSelectionPending(pendingButton = null) {
  for (const button of mainView.querySelectorAll("[data-default-selection]")) {
    button.disabled = Boolean(pendingButton) || button.dataset.selectionDisabled === "true";
    if (button === pendingButton) button.setAttribute("aria-busy", "true");
    else button.removeAttribute("aria-busy");
  }
}

async function selectGroupDefault(button, generation, group, country, server) {
  if (quarantineState(server).quarantined || state.selectionPending) return;
  const expectedActiveId = state.upstream?.active_generation_id;
  if (!expectedActiveId || generation.generation_id !== expectedActiveId) {
    showToast("Выбор доступен только для active generation. Обновите catalog.", "error");
    return;
  }
  state.selectionPending = `${group.group_id}:${server.node_id}`;
  setDefaultSelectionPending(button);
  await withPending(button, async () => {
    try {
      await api("/api/admin/upstream/selection", {
        method: "POST",
        body: {
          group_id: group.group_id,
          country_id: country.country_id,
          node_id: server.node_id,
          expected_active_id: expectedActiveId,
        },
      });
      showToast(`${serverDisplayName(server)} выбран основным для ${group.display_name || group.group_id}. Auto выключен.`, "success");
      await renderRoute();
    } catch (error) {
      showToast(error instanceof Error ? error.message : "Не удалось выбрать сервер.", "error");
    } finally {
      state.selectionPending = null;
      if (currentRoute() === "groups") setDefaultSelectionPending();
    }
  });
}

function renderGenerationControls(catalog, generation, active) {
  const generations = Array.isArray(catalog.generations) ? catalog.generations : [];
  const section = dom("section", { className: "section" },
    sectionHeading("Generations", "Единый список: active управляется ниже, staged доступна для просмотра и применения."));
  if (!generations.length) {
    section.append(dom("div", { className: "card" }, emptyState("Нет generations", "Запустите экспорт вручную и импортируйте completed job.", "upstream")));
    return section;
  }
  const cards = generations.map((item) => {
    const selected = item.generation_id === generation?.generation_id;
    const itemActive = item.generation_id === catalog.active_generation_id || item.active === true;
    const card = dom("button", {
      className: "generation-card",
      attrs: { type: "button", "aria-pressed": String(selected), "aria-label": `Открыть generation ${item.generation_id}` },
    },
      dom("span", { className: "generation-card-top" },
        dom("span", { className: "code", text: item.generation_id || "—" }),
        makeBadge(itemActive ? "Active" : "Staged", itemActive ? "success" : "accent")),
      dom("small", { text: `${formatNumber(item.counts?.groups)} групп · ${formatNumber(item.counts?.countries)} стран · ${formatNumber(item.counts?.vless)} VLESS` }));
    card.addEventListener("click", () => {
      state.selectedGenerationId = item.generation_id;
      renderGroupsPage(state.groupsData, state.upstream);
    });
    return card;
  });
  section.append(dom("div", { className: "generation-list" }, cards));
  if (!generation) return section;
  const remove = makeButton(active ? "Удалить active generation и её группы" : "Удалить staged generation", { icon: "close", variant: "danger" });
  remove.addEventListener("click", async () => {
    const confirmed = await showConfirm({
      title: "Удалить generation?",
      description: active
        ? "Сначала будут удалены managed groups, inbounds, Xray routes и Docker device state/HWID этой active generation. Затем удалятся snapshots и selections. Другие generations не активируются автоматически."
        : "Snapshots, layout и selections этой staged generation будут удалены. Active generation не изменится.",
      target: generation.generation_id,
      confirmLabel: "Удалить generation",
      danger: true,
      typedConfirmation: generation.generation_id,
    });
    if (!confirmed) return;
    await withPending(remove, async () => {
      try {
        await api(`/api/admin/upstream/generations/${encodeURIComponent(generation.generation_id)}`, {
          method: "DELETE",
          body: { confirm: true, expected_active_id: catalog.active_generation_id || null },
        });
        state.selectedGenerationId = null;
        showToast("Generation и её сохранённые ключи удалены.", "success");
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  section.append(dom("div", { className: "button-group" }, remove));
  const apply = makeButton("Применить staged", { icon: "check", variant: "primary" });
  apply.disabled = active;
  const rollback = makeButton("Откатить active", { icon: "refresh", variant: "secondary" });
  rollback.disabled = !catalog.active_generation_id;
  apply.addEventListener("click", async () => {
    const expectedActiveId = catalog.active_generation_id;
    const confirmed = await showConfirm({
      title: "Применить staged generation?",
      description: "Выбранная конфигурация станет активной. Перед изменением будет проверен expected_active_id и создана резервная копия.",
      target: generation.generation_id,
      confirmLabel: "Применить generation",
    });
    if (!confirmed) return;
    await withPending(apply, async () => {
      try {
        const result = await api("/api/admin/upstream/apply", {
          method: "POST",
          body: { generation_id: generation.generation_id, expected_active_id: expectedActiveId },
        });
        state.selectedGenerationId = result.active_generation_id || generation.generation_id;
        showToast("Staged generation применена.", "success");
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  rollback.addEventListener("click", async () => {
    const expectedActiveId = catalog.active_generation_id;
    const confirmed = await showConfirm({
      title: "Откатить активную генерацию?",
      description: "Helper восстановит предыдущую подходящую генерацию. Текущий active ID будет проверен перед изменением.",
      target: expectedActiveId,
      confirmLabel: "Выполнить rollback",
      danger: true,
    });
    if (!confirmed) return;
    await withPending(rollback, async () => {
      try {
        const result = await api("/api/admin/upstream/rollback", { method: "POST", body: { expected_active_id: expectedActiveId } });
        state.selectedGenerationId = result.active_generation_id || null;
        showToast("Rollback выполнен.", "success");
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  section.append(dom("article", { className: "card generation-toolbar" },
    dom("div", {},
      dom("div", { className: "card-title" }, icon("upstream"), dom("h3", { className: "code", text: generation.generation_id || "—" })),
      dom("p", { text: active ? "Active generation: все инструменты групп доступны ниже." : "Staged generation: read-only catalog; Apply доступен после проверки." })),
    dom("div", { className: "button-group" }, rollback, apply)));
  return section;
}

function groupNodeIds(group) {
  const source = Array.isArray(group.node_ids)
    ? group.node_ids
    : (Array.isArray(group.countries) ? group.countries : []).flatMap((country) => Array.isArray(country.servers) ? country.servers : []).map((server) => server.node_id);
  return [...new Set(source.filter((nodeId) => typeof nodeId === "string" && nodeId))];
}

function selectedGroupNode(group, selections) {
  const selectedId = group.selected_node_id || selections?.[group.group_id]?.node_id;
  if (!selectedId) return "Не выбран";
  for (const country of Array.isArray(group.countries) ? group.countries : []) {
    const server = (Array.isArray(country.servers) ? country.servers : []).find((item) => item.node_id === selectedId);
    if (server) return serverDisplayName(server);
  }
  return selectedId;
}

function autoSwitchReason(reason) {
  const reasons = {
    current_bad_2_passes_latency_candidate: "2 bad pass · candidate с улучшением",
    manual_selection: "Ручной выбор",
    initial_selection: "Начальный выбор",
  };
  return reason ? reasons[reason] || String(reason) : "Переключений не было";
}

function clearDeviceAccessKeys() {
  for (const input of document.querySelectorAll(".device-access-key, #new-group-access-key")) input.value = "";
}

function deviceCatalogEntries(generation) {
  const entries = new Map();
  for (const group of Array.isArray(generation?.groups) ? generation.groups : []) {
    for (const country of Array.isArray(group.countries) ? group.countries : []) {
      for (const server of Array.isArray(country.servers) ? country.servers : []) {
        const tag = server.tag || server.node_id;
        if (tag) entries.set(tag, { tag, countryId: country.country_id || "", countryName: country.display_name || country.country_id || "—" });
      }
    }
  }
  return [...entries.values()];
}

function idleMinutesFromSeconds(seconds) {
  if (seconds === null || seconds === undefined) return 15;
  const value = Number(seconds);
  return Number.isFinite(value) && value > 0 ? Math.round(value / 60) : 0;
}

function idleSecondsFromMinutes(minutes) {
  return Math.round(Number(minutes) * 60);
}

async function saveDeviceIdle(group, enabledInput, minutesInput, button) {
  const enabled = enabledInput.checked;
  const minutes = Number(minutesInput.value);
  if (enabled && (!Number.isInteger(minutes) || minutes < 1 || minutes > 10080)) {
    showToast("Укажите minutes от 1 до 10080; 0 отключает auto-stop.", "error");
    minutesInput.focus();
    return;
  }
  await withPending(button, async () => {
    try {
      await api(`/api/admin/devices/${encodeURIComponent(group.group_id)}/idle`, {
        method: "POST",
        body: { auto_stop: enabled, idle_seconds: enabled ? idleSecondsFromMinutes(minutes) : 0 },
      });
      showToast("Auto-stop настройка сохранена без изменения running state. HWID сохраняется.", "success");
      await renderRoute();
    } catch (error) {
      showToast(error instanceof Error ? error.message : "Не удалось сохранить auto-stop.", "error");
    }
  });
}

function renderDevicePanel(group, generation, device) {
  const current = device || {
    running: false,
    authenticated: false,
    connected: false,
    proxy: null,
    server: null,
    country_id: null,
    last_check: null,
  };
  const access = dom("input", {
    className: "device-access-key key-input",
    attrs: { id: `device-key-${group.group_id}`, type: "password", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: 2048, placeholder: "Sota access key / Device ID" },
  });
  const country = dom("input", {
    className: "device-country",
    attrs: { id: `device-country-${group.group_id}`, type: "text", maxlength: 64, autocomplete: "off", placeholder: "country_id" },
    props: { value: current.country_id || "" },
  });
  const server = dom("input", {
    className: "device-server code",
    attrs: { id: `device-server-${group.group_id}`, type: "text", maxlength: 128, autocomplete: "off", placeholder: "Exact server", required: false, list: `device-server-list-${group.group_id}` },
    props: { value: state.preferredDeviceServers.get(group.group_id) || current.server || "" },
  });
  const list = dom("datalist", { attrs: { id: `device-server-list-${group.group_id}` } });
  const entries = deviceCatalogEntries(generation);
  const updateOptions = () => {
    const filter = country.value.trim().toLocaleLowerCase("ru-RU");
    list.replaceChildren();
    for (const entry of entries.filter((item) => !filter || item.countryId.toLocaleLowerCase("ru-RU") === filter)) {
      list.append(dom("option", { attrs: { value: entry.tag, label: `${entry.countryName} · ${entry.tag}` } }));
    }
  };
  country.addEventListener("input", updateOptions);
  updateOptions();
  const lastCheck = current.last_check || null;
  const status = dom("div", { className: "device-status" },
    makeBadge(current.running ? "running" : "stopped", current.running ? "success" : "neutral"),
    makeBadge(current.authenticated ? "authenticated" : "not authenticated", current.authenticated ? "success" : "warning"),
    makeBadge(current.connected ? "connected" : "disconnected", current.connected ? "success" : "neutral"),
    makeBadge(`proxy: ${current.proxy || "—"}`, "neutral"),
    makeBadge(`server: ${current.server || "—"}`, "neutral"));
  const start = makeButton("Start", { icon: "power", variant: "secondary", small: true });
  const stop = makeButton("Stop", { icon: "power", variant: "danger", small: true });
  const login = makeButton("Login / Активировать HWID", { icon: "check", variant: "primary", small: true });
  const connect = makeButton("Connect", { icon: "import", variant: "primary", small: true });
  const disconnect = makeButton("Disconnect", { icon: "close", variant: "danger", small: true });
  const check = makeButton("Обновить пинг", { icon: "refresh", variant: "secondary", small: true });
  start.disabled = current.running === true;
  stop.disabled = current.running !== true;
  login.disabled = current.authenticated === true;
  connect.disabled = current.connected === true;
  disconnect.disabled = current.connected !== true;
  const run = (action, button, body, options = {}) => runDeviceAction(group, action, button, body, { ...options, accessInput: access });
  start.addEventListener("click", () => run("start", start, {}, { success: "Container запущен без auto login/connect." }));
  stop.addEventListener("click", () => run("stop", stop, {}, { confirmTitle: "Остановить Sota device?", success: "Sota device остановлен." }));
  login.addEventListener("click", () => {
    const body = {};
    if (access.value.trim()) body.access_key = access.value.trim();
    run("login", login, body, { clearKey: true, success: "Login выполнен. Теперь можно выбрать exact server для Connect." });
  });
  connect.addEventListener("click", () => {
    const exactServer = server.value.trim();
    const allowed = new Set(entries.map((entry) => entry.tag));
    if (!allowed.has(exactServer)) {
      showToast("Выберите exact server из catalog datalist.", "error");
      server.focus();
      return;
    }
    run("connect", connect, { server: exactServer, confirm: true }, { confirmTitle: `Connect к ${exactServer}?`, success: `Device подключён к ${exactServer}.` });
  });
  disconnect.addEventListener("click", () => run("disconnect", disconnect, {}, { confirmTitle: "Disconnect Sota device?", success: "Device отключён." }));
  check.addEventListener("click", () => run("check", check, {}, { success: "Пинг обновлён; device.list перезагружен." }));
  const idleEnabled = dom("input", {
    attrs: { id: `device-idle-enabled-${group.group_id}`, type: "checkbox" },
    props: { checked: current.auto_stop !== false },
  });
  const idleMinutes = dom("input", {
    attrs: { id: `device-idle-minutes-${group.group_id}`, type: "number", min: "0", max: "10080", step: "1", required: true },
    props: { value: String(idleMinutesFromSeconds(current.idle_seconds) || 15) },
  });
  const idleSave = makeButton("Сохранить auto-stop", { icon: "check", variant: "secondary", small: true });
  idleSave.addEventListener("click", () => saveDeviceIdle(group, idleEnabled, idleMinutes, idleSave));
  return dom("details", { className: "device-panel group-device", attrs: { "aria-label": `Sota device ${group.group_id}` } },
    dom("summary", {},
      dom("div", { className: "group-device-heading" },
        dom("div", {}, dom("h3", { text: "Sota device" }), dom("p", { text: "HWID, access key, Connect и auto-stop." })),
        icon("chevron")),
      status,
      dom("div", { className: "device-check" },
        lastCheck ? dom("span", { className: "badge neutral", text: `last_check: HTTP ${lastCheck.http_status ?? "—"} · ${lastCheck.latency_ms ?? "—"} ms · ${lastCheck.stage || "—"}` }) : makeBadge("last_check: нет данных", "neutral"))),
    dom("div", { className: "group-device-body" },
      dom("p", { className: "field-hint", text: "Активация HWID сама запускает остановленный контейнер; Connect выполняется отдельно." }),
      dom("div", { className: "device-form" },
        dom("div", { className: "field" }, dom("label", { text: "Sota access key / Device ID", attrs: { for: access.id } }), access),
        dom("div", { className: "field" }, dom("label", { text: "country_id (фильтр)", attrs: { for: country.id } }), country),
        dom("div", { className: "field" }, dom("label", { text: "Сервер для Connect (точный tag)", attrs: { for: server.id } }), server, list,
          dom("p", { className: "field-hint", text: "Нужен только для подключения официального Docker-клиента. Не меняет основной upstream группы." }))),
      dom("div", { className: "device-actions" }, start, stop, login, connect, disconnect, check),
      dom("div", { className: "device-idle-form" },
        dom("label", { className: "checkbox-field", attrs: { for: idleEnabled.id } }, idleEnabled,
          dom("span", { text: "Останавливать при неактивности" })),
        dom("div", { className: "field" }, dom("label", { text: "minutes (0=выключено, 1–10080)", attrs: { for: idleMinutes.id } }), idleMinutes),
        idleSave),
      dom("p", { className: "field-hint", text: "Выключается только если нет активных соединений заданное время. Running state сразу не меняется; HWID сохраняется." })),
  );
}

async function runDeviceAction(group, action, button, body, options) {
  if (options.confirmTitle) {
    const confirmed = await showConfirm({
      title: options.confirmTitle,
      description: "Действие выполняется один раз, без автоматического retry.",
      target: group.group_id,
      confirmLabel: "Подтвердить",
      danger: action === "stop" || action === "disconnect",
    });
    if (!confirmed) return;
  }
  await withPending(button, async () => {
    try {
      await api(`/api/admin/devices/${encodeURIComponent(group.group_id)}/${action}`, { method: "POST", body });
      if (options.clearKey) options.accessInput.value = "";
      showToast(options.success, "success");
      await renderRoute();
    } catch (error) {
      showToast(error instanceof Error ? error.message : "Device action не выполнен.", "error");
    }
  });
}

function openCreateGroupDialog() {
  const { dialog, form, body, footer } = createDialog("Новая группа", "Введите понятное отображаемое имя upstream-группы.");
  const name = dom("input", { attrs: { id: "new-group-name", name: "display_name", type: "text", required: true, maxlength: 128, autocomplete: "off", autofocus: true, placeholder: "Например, Europe" } });
  const createDevice = dom("input", { attrs: { id: "new-group-create-device", type: "checkbox" }, props: { checked: true } });
  const country = dom("input", { attrs: { id: "new-group-country", type: "text", maxlength: 64, autocomplete: "off", placeholder: "country_id (optional)" } });
  const access = dom("input", { className: "key-input", attrs: { id: "new-group-access-key", type: "password", maxlength: 2048, autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "Sota access key / Device ID" } });
  const server = dom("input", { className: "code", attrs: { id: "new-group-server", type: "text", maxlength: 128, autocomplete: "off", placeholder: "Exact server для будущего Connect", list: "new-group-server-list" } });
  const serverList = dom("datalist", { attrs: { id: "new-group-server-list" } });
  for (const entry of deviceCatalogEntries(state.upstream)) {
    serverList.append(dom("option", { attrs: { value: entry.tag, label: `${entry.countryName} · ${entry.tag}` } }));
  }
  const deviceFields = dom("div", { className: "form-grid" },
    dom("div", { className: "field" }, dom("label", { text: "country_id", attrs: { for: country.id } }), country),
    dom("div", { className: "field" }, dom("label", { text: "Sota access key / Device ID", attrs: { for: access.id } }), access),
    dom("div", { className: "field" }, dom("label", { text: "Server для будущего Connect", attrs: { for: server.id } }), server, serverList),
    dom("p", { className: "field-hint", text: "create_device=true по умолчанию. Container создаётся без auto login/connect. Server используется только как preselection для последующего ручного Connect." }));
  createDevice.addEventListener("change", () => { deviceFields.hidden = !createDevice.checked; });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  body.append(dom("div", { className: "field" },
      dom("label", { text: "Display name", attrs: { for: name.id } }), name,
      dom("p", { className: "field-hint", text: "От 1 до 128 символов, без управляющих символов." })),
    dom("div", { className: "notice" }, icon("shield"),
      dom("div", {}, dom("strong", { text: "Пустой inbound в 3x-ui" }), dom("p", { text: "При создании группы будет создан пустой inbound в 3x-ui; клиентов добавляйте там. Назначить узлы можно сразу после сохранения." }))),
    dom("label", { className: "checkbox-field", attrs: { for: createDevice.id } }, createDevice, dom("span", { text: "Создать Sota device (create_device=true)" })),
    deviceFields,
    error);
  const cancel = makeButton("Отмена", { variant: "secondary" });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  const create = makeButton("Создать группу", { variant: "primary", icon: "plus", type: "submit" });
  footer.append(cancel, create);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const displayName = name.value.trim();
    error.hidden = true;
    if (!displayName) {
      error.textContent = "Введите отображаемое имя группы.";
      error.hidden = false;
      return;
    }
    const bodyPayload = { display_name: displayName, create_device: createDevice.checked };
    if (country.value.trim()) bodyPayload.country_id = country.value.trim();
    if (access.value.trim()) bodyPayload.access_key = access.value.trim();
    const exactServer = server.value.trim();
    if (createDevice.checked && exactServer && !deviceCatalogEntries(state.upstream).some((entry) => entry.tag === exactServer)) {
      error.textContent = "Выберите exact server из catalog для будущего Connect или оставьте поле пустым.";
      error.hidden = false;
      return;
    }
    withPending(create, async () => {
      try {
        const result = await api("/api/admin/groups", { method: "POST", body: bodyPayload });
        access.value = "";
        if (createDevice.checked && exactServer && result.group?.group_id) state.preferredDeviceServers.set(result.group.group_id, exactServer);
        dialog.close("created");
        showToast(`Группа ${result.group?.display_name || displayName} создана. Пустой inbound готов в 3x-ui.`, "success");
        await renderRoute();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  });
}

async function updateGroup(group, changes, pendingControl, confirmation) {
  const expectedActiveId = state.groupsData?.active_generation_id;
  if (!expectedActiveId) {
    showToast("Active generation неизвестна. Обновите данные перед сохранением.", "error");
    return;
  }
  const confirmed = await showConfirm({
    title: confirmation.title,
    description: confirmation.description,
    target: group.group_id,
    confirmLabel: "Сохранить группу",
  });
  if (!confirmed) return;
  await withPending(pendingControl, async () => {
    try {
      await api(`/api/admin/groups/${encodeURIComponent(group.group_id)}`, {
        method: "PATCH",
        body: {
          node_ids: groupNodeIds(group),
          auto_select: group.auto_select === true,
          ...changes,
          expected_active_id: expectedActiveId,
        },
      });
      showToast(confirmation.success, "success");
      await renderRoute();
    } catch (error) {
      handleMutationError(error);
    }
  });
}

async function saveGroupSni(group, input, button) {
  const expectedActiveId = state.groupsData?.active_generation_id;
  const sni = input.value.trim().toLowerCase();
  if (!expectedActiveId || !sni) {
    showToast("Введите SNI hostname.", "error");
    return;
  }
  const confirmed = await showConfirm({
    title: "Изменить SNI группы?",
    description: `Новый SNI: ${sni}. serverNames/dest/target будут обновлены через 3x-ui API. Старые ключи придётся обновить на внешних панелях.`,
    target: group.group_id,
    confirmLabel: "Сохранить SNI",
  });
  if (!confirmed) return;
  await withPending(button, async () => {
    try {
      await api(`/api/admin/groups/${encodeURIComponent(group.group_id)}/sni`, {
        method: "PATCH",
        body: { sni, expected_active_id: expectedActiveId },
      });
      showToast(`SNI ${sni} сохранён. Обновите ключи на внешних панелях.`, "success");
      await renderRoute();
    } catch (error) {
      handleMutationError(error);
    }
  });
}

function openEditGroupDialog(group, editButton) {
  const { dialog, form, body, footer } = createDialog("Изменить группу", "Изменится только display name; узлы и Auto-состояние сохранятся.");
  const name = dom("input", {
    attrs: { id: "edit-group-name", type: "text", required: true, maxlength: 128, autocomplete: "off", autofocus: true },
    props: { value: group.display_name || group.group_id },
  });
  const error = dom("p", { className: "form-error", text: "Введите непустое имя.", attrs: { role: "alert", hidden: true } });
  body.append(dom("div", { className: "field" }, dom("label", { text: "Display name", attrs: { for: name.id } }), name), error);
  const cancel = makeButton("Отмена", { variant: "secondary" });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  const save = makeButton("Продолжить", { variant: "primary", icon: "check", type: "submit" });
  footer.append(cancel, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const displayName = name.value.trim();
    if (!displayName) {
      error.hidden = false;
      return;
    }
    dialog.close("edit");
    updateGroup(group, { display_name: displayName }, editButton, {
      title: "Сохранить новое имя?",
      description: `Новое display name: ${displayName}. Будет отправлен PATCH с node_ids, auto_select и expected_active_id.`,
      success: "Display name группы обновлён.",
    });
  });
}

async function deleteGroup(group, button) {
  const expectedActiveId = state.groupsData?.active_generation_id;
  if (!expectedActiveId) {
    showToast("Active generation неизвестна. Обновите данные перед удалением.", "error");
    return;
  }
  const confirmed = await showConfirm({
    title: "Удалить группу?",
    description: "Будет удалён managed inbound в 3x-ui, Xray outbound/route и device контейнер с HWID. Узлы вернутся в Unassigned pool. Действие необратимо.",
    target: group.group_id,
    confirmLabel: "Удалить группу",
    danger: true,
    typedConfirmation: group.group_id,
  });
  if (!confirmed) return;
  await withPending(button, async () => {
    try {
      await api(`/api/admin/groups/${encodeURIComponent(group.group_id)}`, {
        method: "DELETE",
        body: { expected_active_id: expectedActiveId, confirm: true },
      });
      showToast(`Группа ${group.display_name || group.group_id} удалена. Узлы возвращены в Unassigned pool.`, "success");
      await renderRoute();
    } catch (error) {
      handleMutationError(error);
    }
  });
}

function autoToggle(group) {
  const enabled = group.auto_select === true;
  const input = dom("input", { attrs: { id: `auto-${group.group_id}`, type: "checkbox", role: "switch" }, props: { checked: enabled } });
  input.addEventListener("change", () => {
    const desired = input.checked;
    input.checked = enabled;
    updateGroup(group, { auto_select: desired }, input, {
      title: desired ? "Включить Auto?" : "Выключить Auto?",
      description: desired
        ? "Auto переключится только после 2 bad passes >= 400 ms/error, при candidate <= 250 ms, улучшении >= 150 ms и cooldown 6 часов. Автоматического возврата нет."
        : "Автоматический выбор будет остановлен. Текущий selected node сохранится; ручной выбор также отключает Auto.",
      success: `Auto ${desired ? "включён" : "выключен"} для ${group.display_name || group.group_id}.`,
    });
  });
  return dom("label", { className: "switch-field", attrs: { for: input.id } }, input,
    dom("span", {}, dom("strong", { text: "Auto select" }), dom("small", { text: enabled ? "Включён" : "Выключен · ручной режим" })));
}

function assignmentNode(server, country, selectedNodes, onSelectionChange, options = {}) {
  const readOnly = options.readOnly === true;
  const group = options.group || null;
  const selection = options.selection || null;
  const selected = Boolean(group && (group.selected_node_id === server.node_id || (selection && selection.node_id === server.node_id && selection.country_id === country.country_id)));
  const quarantine = quarantineState(server);
  const selectionDisabled = quarantine.quarantined || !server.node_id;
  const statusClass = quarantine.disabled ? " is-disabled" : quarantine.degraded ? " is-degraded" : "";
  const countryName = country.display_name || country.country_id || server.display_name || server.country_id || "—";
  const row = dom("div", { className: `assignment-node${statusClass}${readOnly ? " read-only" : ""}` });
  if (!readOnly) {
    const sequence = ++assignmentNodeSequence;
    const checkbox = dom("input", {
      attrs: { id: `assignment-node-${sequence}`, type: "checkbox", "aria-label": `Выбрать для перемещения ${serverDisplayName(server)}` },
      props: { checked: selectedNodes.has(server.node_id) },
    });
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selectedNodes.add(server.node_id);
      else selectedNodes.delete(server.node_id);
      onSelectionChange();
    });
    row.append(dom("label", { className: "assignment-check", attrs: { for: checkbox.id } }, checkbox));
  }
  row.append(dom("span", { className: "assignment-node-main" },
    dom("strong", { className: "code", text: serverDisplayName(server) }),
    dom("small", { text: `last tested: ${formatDate(server.last_tested)}` }),
    quarantine.quarantined ? dom("small", { className: "quarantine-note", text: quarantineSummary(server) }) : null));
  row.append(dom("span", { className: "server-badges" },
    options.assignedGroup ? makeBadge(options.assignedGroup.display_name || options.assignedGroup.group_id, "accent") : options.showAssignment ? makeBadge("Unassigned", "neutral") : null,
    transportBadge(server),
    latencyBadge(server),
    quarantineBadges(server, selected, true),
    server.default ? makeBadge("Default", "accent") : null,
    selected && !options.directSelection && !quarantine.degraded ? makeBadge("Основной", "success", "check") : null));
  if (options.directSelection && group && options.generation) {
    const choose = makeButton(selected ? "Основной" : selectionDisabled ? "Недоступен" : "Сделать основным", { small: true, variant: selected ? "primary" : "secondary", icon: selected ? "check" : null });
    choose.classList.add("default-selection-button");
    choose.setAttribute("aria-pressed", String(selected));
    choose.setAttribute("aria-disabled", String(selectionDisabled));
    choose.setAttribute("aria-label", `${selectionDisabled ? "Недоступен для выбора" : "Выбрать основным"} ${serverDisplayName(server)}, ${countryName}`);
    choose.dataset.defaultSelection = group.group_id;
    choose.dataset.selectionDisabled = String(selectionDisabled);
    choose.disabled = Boolean(state.selectionPending) || selectionDisabled;
    if (!selectionDisabled) choose.addEventListener("click", () => selectGroupDefault(choose, options.generation, group, country, server));
    row.append(choose);
  }
  return row;
}

function renderGroupTabs(groups, renderPanel, label) {
  if (!groups.some((group) => group.group_id === state.selectedGroupId)) {
    state.selectedGroupId = groups[0]?.group_id || null;
  }
  const layout = dom("div", { className: "group-tabs-layout" });
  const tabList = dom("div", {
    className: "group-tabs",
    attrs: { role: "tablist", "aria-label": label, "aria-orientation": "vertical" },
  });
  const panelRegion = dom("div", { className: "group-tabpanel-region" });
  const tabs = new Map();
  const selectGroup = (groupId, focus = false) => {
    const group = groups.find((item) => item.group_id === groupId);
    if (!group) return;
    state.selectedGroupId = groupId;
    for (const [id, tab] of tabs) {
      const selected = id === groupId;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }
    const suffix = encodeURIComponent(groupId);
    const panel = renderPanel(group);
    panel.id = `group-panel-${suffix}`;
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", `group-tab-${suffix}`);
    panel.setAttribute("tabindex", "0");
    panelRegion.replaceChildren(panel);
    if (focus) tabs.get(groupId)?.focus();
  };
  groups.forEach((group) => {
    const groupId = group.group_id;
    const suffix = encodeURIComponent(groupId);
    const selected = groupId === state.selectedGroupId;
    const tab = dom("button", {
      className: "group-tab",
      attrs: {
        id: `group-tab-${suffix}`, type: "button", role: "tab", tabindex: selected ? 0 : -1,
        "aria-selected": String(selected), "aria-controls": `group-panel-${suffix}`,
      },
    },
      dom("span", { className: "group-tab-copy" },
        dom("strong", { text: group.display_name || groupId }),
        dom("small", { className: "code", text: groupId })),
      dom("span", { className: "group-tab-meta" },
        makeBadge(`${formatNumber(groupNodeIds(group).length)} nodes`, "neutral"),
        makeBadge(group.auto_select === true ? "Auto ON" : "Auto OFF", group.auto_select === true ? "success" : "neutral"),
        icon("chevron")));
    tab.addEventListener("click", () => selectGroup(groupId));
    tab.addEventListener("keydown", (event) => {
      const current = groups.findIndex((item) => item.group_id === groupId);
      let next = null;
      if (event.key === "ArrowDown" || event.key === "ArrowRight") next = (current + 1) % groups.length;
      if (event.key === "ArrowUp" || event.key === "ArrowLeft") next = (current - 1 + groups.length) % groups.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = groups.length - 1;
      if (next === null) return;
      event.preventDefault();
      selectGroup(groups[next].group_id, true);
    });
    tabs.set(groupId, tab);
    tabList.append(tab);
  });
  layout.append(tabList, panelRegion);
  selectGroup(state.selectedGroupId);
  return layout;
}

function renderReadOnlyGeneration(generation) {
  const groups = Array.isArray(generation.groups) ? generation.groups : [];
  if (!groups.length) return dom("div", { className: "card" }, emptyState("Каталог пуст", "В выбранной staged generation нет групп.", "groups"));
  const selectedNodes = new Set();
  return renderGroupTabs(groups, (group) => {
    const selection = selectedForGeneration(generation, group.group_id);
    const nodes = (Array.isArray(group.countries) ? group.countries : []).flatMap((country) =>
      (Array.isArray(country.servers) ? country.servers : []).map((server) => ({ server, country })));
    const nodeList = nodes.length
      ? dom("div", { className: "assignment-list" }, nodes.map(({ server, country }) => assignmentNode(server, country, selectedNodes, () => {}, { readOnly: true, generation, group, selection })))
      : emptyState("В группе нет узлов", "Staged catalog не содержит серверов для этой группы.", "server");
    return dom("article", { className: "card group-card" },
      dom("div", { className: "card-heading" },
        dom("div", {}, dom("h2", { text: group.display_name || group.group_id }), dom("p", { className: "code", text: group.group_id })),
        makeBadge("Staged · read-only", "accent")),
      dom("dl", { className: "definition-list group-summary" },
        dom("div", {}, dom("dt", { text: "Public port" }), dom("dd", { className: "code", text: group.public_port ?? group.port ?? "—" })),
        dom("div", {}, dom("dt", { text: "Selected / default" }), dom("dd", { text: selectedGroupNode(group, generation.selections) })),
        dom("div", {}, dom("dt", { text: "Nodes" }), dom("dd", { text: formatNumber(groupNodeIds(group).length) }))),
      dom("details", { className: "group-nodes", props: { open: true } },
        dom("summary", {}, icon("chevron"), dom("span", { text: `Узлы группы · ${nodes.length}` })), nodeList));
  }, "Группы staged generation");
}

function poolLatencyMatches(server, filter) {
  if (!filter) return true;
  const status = String(server.status || server.test_status || "").toLowerCase();
  const failed = ["error", "failed", "failure", "timeout"].includes(status);
  const value = Number(server.ms);
  const hasValue = server.ms !== null && server.ms !== undefined && Number.isFinite(value) && value >= 0;
  if (filter === "no-data") return !hasValue;
  if (!hasValue) return false;
  if (filter === "good") return !failed && value <= 250;
  if (filter === "medium") return !failed && value > 250 && value < 400;
  if (filter === "bad") return failed || value >= 400;
  return true;
}

function createUnassignedPool(entries, groups, generation, selectedNodes, updateSelection, assignmentBar) {
  const search = dom("input", { attrs: { id: "unassigned-search", type: "search", autocomplete: "off", placeholder: "Node, country или address" } });
  const country = dom("select", { attrs: { id: "unassigned-country" } }, dom("option", { text: "Все страны", attrs: { value: "" } }));
  const countryOptions = new Map();
  for (const entry of entries) {
    if (!countryOptions.has(entry.countryId)) countryOptions.set(entry.countryId, entry.countryName);
  }
  for (const [value, label] of [...countryOptions].sort((a, b) => a[1].localeCompare(b[1], "ru-RU"))) {
    country.append(dom("option", { text: `${label} · ${value}`, attrs: { value } }));
  }
  const latency = dom("select", { attrs: { id: "unassigned-latency" } },
    dom("option", { text: "Любая задержка", attrs: { value: "" } }),
    dom("option", { text: "≤250 ms", attrs: { value: "good" } }),
    dom("option", { text: "251–399 ms", attrs: { value: "medium" } }),
    dom("option", { text: "≥400 ms / error", attrs: { value: "bad" } }),
    dom("option", { text: "Нет данных", attrs: { value: "no-data" } }));
  const status = dom("select", { attrs: { id: "unassigned-status" } },
    dom("option", { text: "Любой status", attrs: { value: "" } }),
    dom("option", { text: "Success", attrs: { value: "success" } }),
    dom("option", { text: "Disabled", attrs: { value: "disabled" } }),
    dom("option", { text: "Degraded", attrs: { value: "degraded" } }),
    dom("option", { text: "Not tested", attrs: { value: "not_tested" } }),
    dom("option", { text: "Error", attrs: { value: "error" } }));
  const custom = dom("select", { attrs: { id: "unassigned-custom" } },
    dom("option", { text: "Sota + Custom", attrs: { value: "" } }),
    dom("option", { text: "Только Sota", attrs: { value: "sota" } }),
    dom("option", { text: "Только Custom", attrs: { value: "custom" } }));
  const poolCount = makeBadge("0 свободно", "neutral");
  const selectVisible = makeButton("Выбрать все видимые", { icon: "check", variant: "secondary", small: true });
  const clearSelection = makeButton("Снять выбор", { icon: "close", variant: "secondary", small: true });
  const clearPool = makeButton("Удалить Sota pool", { icon: "close", variant: "danger", small: true });
  clearPool.addEventListener("click", async () => {
    const confirmed = await showConfirm({
      title: "Удалить все сохранённые Sota keys?",
      description: "Действие разрешено только если pool nodes не назначены ни в одной generation. Pool credentials будут удалены с сервера. Сначала удалите назначения или generations.",
      target: "Sota pool",
      confirmLabel: "Удалить pool",
      danger: true,
      typedConfirmation: "Sota pool",
    });
    if (!confirmed) return;
    await withPending(clearPool, async () => {
      try {
        await api("/api/admin/upstream/pool", {
          method: "DELETE",
          body: { confirm: true, expected_active_id: state.groupsData?.active_generation_id || null },
        });
        showToast("Sota pool и сохранённые ключи удалены.", "success");
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  const content = dom("div", {});
  const filteredEntries = () => {
    const query = search.value.trim().toLocaleLowerCase("ru-RU");
    return entries.filter((entry) => {
      const statusValue = String(entry.server.status || entry.server.test_status || "").toLowerCase();
      const statusMatches = !status.value
        || (status.value === "error" ? ["error", "failed", "failure", "timeout"].includes(statusValue) : statusValue === status.value);
      const customMatches = !custom.value || (custom.value === "custom" ? entry.server.custom === true : entry.server.custom !== true);
      return (!query || entry.search.includes(query))
        && (!country.value || entry.countryId === country.value)
        && poolLatencyMatches(entry.server, latency.value)
        && statusMatches
        && customMatches;
    });
  };
  const countryBlocks = (list, open) => {
    const countries = new Map();
    for (const entry of list) {
      if (!countries.has(entry.countryId)) countries.set(entry.countryId, { name: entry.countryName, entries: [] });
      countries.get(entry.countryId).entries.push(entry);
    }
    return [...countries.values()].sort((a, b) => a.name.localeCompare(b.name, "ru-RU")).map((countryBlock) => {
      const selectCountry = makeButton("Выбрать текущую страну", { icon: "check", variant: "secondary", small: true });
      selectCountry.addEventListener("click", () => {
        for (const entry of countryBlock.entries) {
          if (entry.server.node_id) selectedNodes.add(entry.server.node_id);
        }
        updateSelection();
        renderPool();
      });
      return dom("details", { className: "pool-country", props: { open } },
        dom("summary", {}, icon("chevron"), dom("span", { text: `${countryBlock.name} · ${formatNumber(countryBlock.entries.length)}` })),
        dom("div", { className: "pool-country-body" },
          dom("div", { className: "pool-country-actions" }, selectCountry),
          dom("div", { className: "assignment-list" }, countryBlock.entries.map((entry) => assignmentNode(
            entry.server,
            { country_id: entry.countryId, display_name: entry.countryName },
            selectedNodes,
            updateSelection,
            {
              generation,
              group: entry.assignedGroup,
              selection: entry.assignedGroup ? selectedForGeneration(generation, entry.assignedGroup.group_id) : null,
              directSelection: Boolean(entry.assignedGroup),
              assignedGroup: entry.assignedGroup,
              showAssignment: true,
            },
          )))));
    });
  };
  const renderPool = () => {
    const filtered = filteredEntries();
    const free = filtered.filter((entry) => !entry.assignedGroup);
    const assigned = filtered.filter((entry) => entry.assignedGroup);
    poolCount.textContent = `${formatNumber(free.length)} свободно · ${formatNumber(assigned.length)} в группах`;
    selectVisible.disabled = free.length === 0;
    if (!entries.length) {
      content.replaceChildren(dom("div", { className: "card" }, emptyState("Unassigned pool пуст", "После import новые nodes появятся здесь без автогрупп.", "server")));
      return;
    }
    if (!filtered.length) {
      content.replaceChildren(dom("div", { className: "card" }, emptyState("Ничего не найдено", "Измените search, country, latency, status или custom filters. Новых запросов нет.", "server")));
      return;
    }
    const blocks = countryBlocks(free, true);
    if (!free.length) {
      blocks.push(dom("div", { className: "card pool-free-empty" }, emptyState("Свободных узлов нет", "Под фильтры подходят только nodes, уже назначенные группам. Разверните блок ниже, чтобы переместить node между группами или вернуть его в pool.", "server")));
    }
    if (assigned.length) {
      blocks.push(dom("details", { className: "pool-assigned" },
        dom("summary", {}, icon("chevron"),
          dom("span", { text: "Уже выбрано в группах" }),
          makeBadge(`узлов: ${formatNumber(assigned.length)}`, "accent"),
          makeBadge(`стран: ${formatNumber(new Set(assigned.map((entry) => entry.countryId)).size)}`, "neutral"),
          dom("small", { className: "pool-assigned-hint", text: "Разверните, чтобы переместить node между группами или вернуть в pool." })),
        dom("div", { className: "pool-assigned-body" }, countryBlocks(assigned, false))));
    }
    content.replaceChildren(...blocks);
  };
  for (const input of [search, country, latency, status, custom]) {
    input.addEventListener(input === search ? "input" : "change", renderPool);
  }
  selectVisible.addEventListener("click", () => {
    for (const entry of filteredEntries()) {
      if (entry.server.node_id && !entry.assignedGroup) selectedNodes.add(entry.server.node_id);
    }
    updateSelection();
    renderPool();
  });
  clearSelection.addEventListener("click", () => {
    selectedNodes.clear();
    updateSelection();
    renderPool();
  });
  const section = dom("section", { className: "section unassigned-pool" },
    sectionHeading("Unassigned pool", "Свободные nodes и фильтры; уже выбранные страны — в отдельном свёрнутом блоке. Единый список без автогрупп.", dom("div", { className: "button-group" }, poolCount, selectVisible, clearSelection, clearPool)),
    dom("div", { className: "pool-filters" },
      dom("div", { className: "field" }, dom("label", { text: "Search node/country/address", attrs: { for: search.id } }), search),
      dom("div", { className: "field" }, dom("label", { text: "Country", attrs: { for: country.id } }), country),
      dom("div", { className: "field" }, dom("label", { text: "Latency", attrs: { for: latency.id } }), latency),
      dom("div", { className: "field" }, dom("label", { text: "Status", attrs: { for: status.id } }), status),
      dom("div", { className: "field" }, dom("label", { text: "Type", attrs: { for: custom.id } }), custom)),
    assignmentBar,
    content);
  renderPool();
  return section;
}

function renderActiveGroups(payload, generation) {
  const groups = Array.isArray(payload.groups) ? payload.groups : [];
  const unassigned = Array.isArray(payload.unassigned) ? payload.unassigned : [];
  const selectedNodes = new Set();
  const container = dom("div", { className: "groups-layout" });
  const side = dom("div", { className: "groups-side" });
  const main = dom("div", { className: "groups-main" });
  const create = makeButton("Создать группу", { icon: "plus", variant: "primary", small: true });
  create.addEventListener("click", openCreateGroupDialog);
  side.append(dom("section", { className: "section" },
    sectionHeading("Upstream-группы", "Настройки, device, Auto и default — только для выбранной группы.", create)));
  if (!groups.length) side.append(dom("div", { className: "card" }, emptyState("Групп пока нет", "Создайте группу: пустой inbound появится в 3x-ui, затем назначьте узлы из unassigned pool.", "groups")));
  const target = dom("select", { attrs: { id: "assignment-target", "aria-label": "Целевая группа для выбранных узлов" } });
  groups.forEach((group) => target.append(dom("option", { text: `${group.display_name || group.group_id} · ${group.group_id}`, attrs: { value: group.group_id } })));
  const selectionCount = dom("span", { className: "selection-count", text: "Выбрано: 0" });
  const move = makeButton("Переместить в группу", { icon: "import", variant: "primary" });
  move.disabled = true;
  const remove = makeButton("Убрать из групп", { icon: "close", variant: "danger" });
  remove.disabled = true;
  const updateSelection = () => {
    selectionCount.textContent = `Выбрано: ${selectedNodes.size}`;
    move.disabled = selectedNodes.size === 0 || groups.length === 0;
    remove.disabled = selectedNodes.size === 0 || groups.length === 0;
  };
  move.addEventListener("click", () => {
    const destination = groups.find((group) => group.group_id === target.value);
    if (!destination) return;
    const nodeIds = [...new Set([...groupNodeIds(destination), ...selectedNodes])];
    const additions = [...selectedNodes].filter((nodeId) => !groupNodeIds(destination).includes(nodeId));
    if (!additions.length) {
      showToast("Все выбранные узлы уже находятся в этой группе.", "info");
      return;
    }
    updateGroup(destination, { node_ids: nodeIds }, move, {
      title: "Переместить выбранные узлы?",
      description: `В ${destination.display_name || destination.group_id} будет перемещено узлов: ${additions.length}. Каждый node должен принадлежать только одной группе; страны могут повторяться.`,
      success: "Распределение узлов сохранено.",
    });
  });
  remove.addEventListener("click", async () => {
    const affected = groups.map((group) => ({
      group,
      remaining: groupNodeIds(group).filter((nodeId) => !selectedNodes.has(nodeId)),
    })).filter((item) => item.remaining.length !== groupNodeIds(item.group).length);
    if (!affected.length) {
      showToast("Выбранные узлы уже находятся в Unassigned pool.", "info");
      return;
    }
    const confirmed = await showConfirm({
      title: "Убрать выбранные узлы из групп?",
      description: `Будет изменено групп: ${affected.length}. Узлы вернутся в Unassigned pool; сами Sota/Custom credentials не удаляются.`,
      target: `${selectedNodes.size} nodes`,
      confirmLabel: "Убрать из групп",
      danger: true,
    });
    if (!confirmed) return;
    await withPending(remove, async () => {
      try {
        for (const item of affected) {
          await api(`/api/admin/groups/${encodeURIComponent(item.group.group_id)}`, {
            method: "PATCH",
            body: {
              node_ids: item.remaining,
              auto_select: item.group.auto_select === true,
              expected_active_id: state.groupsData?.active_generation_id,
            },
          });
        }
        showToast("Выбранные узлы возвращены в Unassigned pool.", "success");
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  const assignmentBar = dom("section", { className: "assignment-toolbar assignment-sticky", attrs: { "aria-label": "Перемещение и удаление выбранных узлов" } },
    dom("div", { className: "assignment-toolbar-copy" }, dom("strong", { text: "Перемещение nodes" }), selectionCount,
      dom("small", { text: "Отметьте nodes в списке ниже. «Убрать из групп» возвращает их в Unassigned pool." })),
    dom("div", { className: "assignment-controls" }, target, move, remove));
  const renderGroupPanel = (group) => {
    const auto = group.auto || {};
    const edit = makeButton("Переименовать группу", { icon: "settings", variant: "secondary", small: true });
    edit.addEventListener("click", () => openEditGroupDialog(group, edit));
    const remove = makeButton("Удалить группу", { icon: "close", variant: "danger", small: true });
    remove.addEventListener("click", () => deleteGroup(group, remove));
    const sniInput = dom("input", {
      attrs: { id: `group-sni-${group.group_id}`, type: "text", required: true, maxlength: 253, autocomplete: "off", spellcheck: "false" },
      props: { value: group.sni || "www.google.com" },
    });
    const sniSave = makeButton("Сохранить SNI", { icon: "check", variant: "secondary", small: true });
    sniSave.addEventListener("click", () => saveGroupSni(group, sniInput, sniSave));
    return dom("article", { className: "card group-card compact" },
      dom("div", { className: "card-heading" },
        dom("div", {}, dom("h2", { text: group.display_name || group.group_id }), dom("p", { className: "code", text: group.group_id })),
        dom("div", { className: "group-heading-meta" },
          makeBadge(`Port ${group.public_port ?? group.port ?? "—"}`, "neutral"),
          makeBadge(`Nodes ${formatNumber(groupNodeIds(group).length)}`, "neutral"),
          makeBadge(group.auto_select ? "Auto ON" : "Auto OFF", group.auto_select ? "success" : "neutral"))),
      dom("dl", { className: "definition-list group-summary" },
        dom("div", {}, dom("dt", { text: "Selected / default" }), dom("dd", { text: selectedGroupNode(group, generation.selections || payload.selections) }))),
      dom("div", { className: "form-row group-sni-form" },
        dom("div", { className: "field" }, dom("label", { text: "SNI для новых ключей", attrs: { for: sniInput.id } }), sniInput,
          dom("p", { className: "field-hint", text: "Hostname без схемы и порта. Меняет serverNames/dest/target. После изменения обновите ключи на внешних панелях." })), sniSave),
      renderDevicePanel(group, generation, state.devices.find((device) => device.device_id === group.group_id)),
      dom("div", { className: "group-auto-panel" },
        autoToggle(group),
        dom("dl", { className: "definition-list auto-state" },
          dom("div", {}, dom("dt", { text: "Bad streak" }), dom("dd", { text: formatNumber(auto.bad_streak ?? 0) })),
          dom("div", {}, dom("dt", { text: "Last switch" }), dom("dd", { text: formatDate(auto.last_switch_at) })),
          dom("div", {}, dom("dt", { text: "Причина" }), dom("dd", { text: autoSwitchReason(auto.last_switch_reason) })),
          dom("div", {}, dom("dt", { text: "Manual override" }), dom("dd", { text: auto.manual_override ? "Да" : "Нет" })))),
      dom("div", { className: "button-group" }, edit, remove),
      dom("p", { className: "field-hint", text: "Nodes этой группы находятся в unified pool." }));
  };
  if (groups.length) side.append(renderGroupTabs(groups, renderGroupPanel, "Upstream-группы"));
  const entries = groups.flatMap((group) => (Array.isArray(group.countries) ? group.countries : []).flatMap((country) =>
    (Array.isArray(country.servers) ? country.servers : []).map((server) => ({
      server,
      assignedGroup: group,
      countryId: country.country_id || "—",
      countryName: country.display_name || country.country_id || "—",
      search: `${country.display_name || ""} ${country.country_id || ""} ${serverDisplayName(server)} ${server.node_id || ""} ${server.address || ""} ${group.display_name || group.group_id}`.toLocaleLowerCase("ru-RU"),
    }))));
  entries.push(...unassigned.map((server) => ({
    server,
    assignedGroup: null,
    countryId: server.country_id || "—",
    countryName: server.country_display_name || server.display_name || server.country_id || "—",
    search: `${server.display_name || ""} ${server.country_id || ""} ${serverDisplayName(server)} ${server.node_id || ""} ${server.address || ""} Unassigned`.toLocaleLowerCase("ru-RU"),
  })));
  main.append(createUnassignedPool(entries, groups, generation, selectedNodes, updateSelection, assignmentBar));
  container.append(side, main);
  return container;
}

function renderGroupsPage(payload, catalog) {
  if (!payload || !catalog || currentRoute() !== "groups") return;
  const generations = Array.isArray(catalog.generations) ? catalog.generations : [];
  if (!generations.some((generation) => generation.generation_id === state.selectedGenerationId)) {
    state.selectedGenerationId = catalog.active_generation_id || generations[0]?.generation_id || null;
  }
  const generation = generations.find((item) => item.generation_id === state.selectedGenerationId) || null;
  const active = Boolean(generation && (generation.generation_id === catalog.active_generation_id || generation.active === true));
  const page = dom("div", { className: "stack" },
    dom("div", { className: "notice groups-notice" }, icon("shield"),
      dom("div", {}, dom("strong", { text: "Единое управление upstream-группами" }),
        dom("p", { text: "Export/import, generations, assignment, Auto и direct default selection. Замеры — в отдельном разделе. Ручной selection выключает Auto. Страна может быть в разных группах, node — только в одной." }),
        dom("details", { className: "notice-details" },
          dom("summary", { text: "Пороги Auto и quarantine" }),
          dom("p", { text: "2 bad passes: >= 400 ms или error; candidate <= 250 ms и улучшение >= 150 ms; cooldown 6 часов; без auto return." }),
          quarantineLegend()))),
    dom("details", { className: "section-collapse", props: { open: Boolean(activeExportJob()) } },
      dom("summary", {}, icon("chevron"), dom("span", { text: "Новый Sota export" }),
        dom("small", { text: "Явный запуск; только completed job можно импортировать в staged generation." })),
      dom("article", { className: "card", attrs: { id: "export-panel" } })),
    renderGenerationControls(catalog, generation, active));
  if (generation) page.append(active ? renderActiveGroups(payload, generation) : renderReadOnlyGeneration(generation));
  else page.append(renderActiveGroups(payload, { generation_id: null, groups: [], selections: {} }));
  mainView.replaceChildren(page);
  renderExportPanel();
  scheduleExportPolling();
}

function updateCustomState(payload) {
  state.customUpstreams = Array.isArray(payload.upstreams) ? payload.upstreams : [];
  state.customById.clear();
  for (const node of state.customUpstreams) state.customById.set(node.node_id, node);
}

async function renderGroups(version) {
  try {
    const catalog = await api("/api/admin/upstream");
    if (version !== state.routeVersion) return;
    state.upstream = catalog;
    const payload = await api("/api/admin/groups");
    if (version !== state.routeVersion) return;
    state.groupsData = payload;
    const customPayload = await api("/api/admin/custom");
    if (version !== state.routeVersion) return;
    updateCustomState(customPayload);
    const devicePayload = await api("/api/admin/devices");
    if (version !== state.routeVersion) return;
    state.devices = Array.isArray(devicePayload.devices) ? devicePayload.devices : [];
    renderGroupsPage(payload, catalog);
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
  }
}

function customIsAssigned(nodeId, payload = state.groupsData) {
  return (Array.isArray(payload?.groups) ? payload.groups : []).some((group) => groupNodeIds(group).includes(nodeId));
}

function customMutationError(error, deleting = false) {
  if (error instanceof ApiError && error.status === 409) {
    showToast("Custom upstream назначен группе. Сначала переместите его в Unassigned, затем повторите действие вручную.", "error");
    return;
  }
  showToast(error instanceof Error ? error.message : deleting ? "Не удалось удалить Custom upstream." : "Не удалось обновить Custom upstream.", "error");
}

function openCustomEditDialog(node) {
  const { dialog, form, body, footer } = createDialog("Изменить Custom upstream", "Доступны только display name и country ID. Connection details не показываются.");
  const name = dom("input", {
    attrs: { id: "custom-edit-name", type: "text", maxlength: 128, required: true, autocomplete: "off", autofocus: true },
    props: { value: node.display_name || serverDisplayName(node) },
  });
  const country = dom("input", {
    attrs: { id: "custom-edit-country", type: "text", minlength: 2, maxlength: 2, pattern: "[A-Za-z]{2}", required: true, autocomplete: "off", autocapitalize: "characters" },
    props: { value: node.country_id || "" },
  });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  body.append(dom("div", { className: "field" }, dom("label", { text: "Display name", attrs: { for: name.id } }), name),
    dom("div", { className: "field" }, dom("label", { text: "Country ID (2 буквы)", attrs: { for: country.id } }), country), error);
  const cancel = makeButton("Отмена", { variant: "secondary" });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  const save = makeButton("Сохранить", { icon: "check", variant: "primary", type: "submit" });
  footer.append(cancel, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const displayName = name.value.trim();
    const countryId = country.value.trim().toUpperCase();
    error.hidden = true;
    if (!displayName || !/^[A-Za-z]{2}$/.test(countryId)) {
      error.textContent = "Введите display name и country ID из двух латинских букв.";
      error.hidden = false;
      return;
    }
    withPending(save, async () => {
      try {
        await api(`/api/admin/custom/${encodeURIComponent(node.node_id)}`, { method: "PATCH", body: { display_name: displayName, country_id: countryId } });
        dialog.close("updated");
        showToast("Custom upstream обновлён; custom.list и group catalog обновляются.", "success");
        await renderRoute();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  });
}

async function deleteCustomUpstream(node, button) {
  if (customIsAssigned(node.node_id)) {
    showToast("Удаление доступно только для Unassigned custom upstream.", "error");
    return;
  }
  const confirmed = await showConfirm({
    title: "Удалить Custom upstream?",
    description: "Удаление необратимо и разрешено только для Unassigned. Если helper вернёт conflict, сначала уберите узел из группы и повторите вручную.",
    target: node.display_name || node.node_id,
    confirmLabel: "Удалить Custom upstream",
    danger: true,
    typedConfirmation: node.display_name || node.node_id,
  });
  if (!confirmed) return;
  await withPending(button, async () => {
    try {
      await api(`/api/admin/custom/${encodeURIComponent(node.node_id)}`, { method: "DELETE", body: {} });
      showToast("Custom upstream удалён; custom.list и group catalog обновляются.", "success");
      await renderRoute();
    } catch (error) {
      customMutationError(error, true);
    }
  });
}

function customImportForm() {
  const vless = dom("textarea", {
    className: "key-input custom-vless-input",
    attrs: {
      id: "custom-vless-link", name: "custom-vless-link", rows: 3, minlength: 1, maxlength: 8192,
      required: true, autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "vless://…",
    },
  });
  const displayName = dom("input", { attrs: { id: "custom-display-name", type: "text", maxlength: 128, autocomplete: "off", placeholder: "Необязательное display name" } });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  const submit = makeButton("Добавить Custom upstream", { icon: "plus", variant: "primary", type: "submit" });
  const form = dom("form", { className: "form-grid custom-import-form", attrs: { autocomplete: "off" } },
    dom("div", { className: "custom-form-grid" },
      dom("div", { className: "field" },
        dom("label", { text: "Одна VLESS ссылка", attrs: { for: vless.id } }), vless,
        dom("p", { className: "field-hint", text: "Ссылка используется только для import, не сохраняется в браузере и не выводится в списке или журнале." })),
      dom("div", { className: "field" },
        dom("label", { text: "Display name (optional)", attrs: { for: displayName.id } }), displayName,
        dom("p", { className: "field-hint", text: "Поддерживаются TCP, xHTTP и gRPC. Runtime: Xray, не sing-box." }))),
    error, submit);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const value = vless.value.trim();
    error.hidden = true;
    if (!value) {
      error.textContent = "Вставьте одну VLESS ссылку.";
      error.hidden = false;
      return;
    }
    const body = { vless: value };
    const name = displayName.value.trim();
    if (name) body.display_name = name;
    withPending(submit, async () => {
      try {
        await api("/api/admin/custom", { method: "POST", body });
        vless.value = "";
        displayName.value = "";
        showToast("Custom upstream импортирован; custom.list и group catalog обновляются.", "success");
        await renderRoute();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  });
  return form;
}

function renderCustomUpstreams(upstreams, payload) {
  const nodes = Array.isArray(upstreams) ? upstreams : [];
  const list = nodes.length
    ? dom("div", { className: "custom-list" }, nodes.map((node) => {
        const assigned = customIsAssigned(node.node_id, payload);
        const address = typeof node.address === "string" ? node.address : "";
        const edit = makeButton("Изменить", { icon: "settings", variant: "secondary", small: true });
        edit.addEventListener("click", () => openCustomEditDialog(node));
        const actions = dom("div", { className: "button-group" }, edit);
        if (assigned) {
          actions.append(makeBadge("В группе", "neutral", "shield"));
        } else {
          const remove = makeButton("Удалить", { icon: "close", variant: "danger", small: true });
          remove.addEventListener("click", () => deleteCustomUpstream(node, remove));
          actions.append(remove);
        }
        return dom("article", { className: "custom-node" },
          dom("div", { className: "custom-node-main" },
            dom("strong", { text: node.display_name || serverDisplayName(node) }),
            dom("small", { text: `${node.country_id || "—"} · ${assigned ? "Assigned" : "Unassigned"}` }),
            address ? dom("span", { className: "custom-node-address code", text: address }) : null),
          dom("div", { className: "server-badges" },
            transportBadge(node), latencyBadge(node), quarantineBadges(node, false),
            makeBadge(assigned ? "Assigned" : "Unassigned", assigned ? "accent" : "neutral")),
          actions);
      }))
    : emptyState("Custom upstreams пока нет", "Добавьте одну VLESS ссылку. Затем узел появится в Unassigned pool для mixed assignment.", "server");
  return dom("section", { className: "section custom-upstreams" },
    sectionHeading("Custom upstreams", "Runtime: Xray, не sing-box. Host, UUID и ключи не отображаются."),
    dom("article", { className: "card" },
      customImportForm(),
      dom("div", { className: "custom-transport-legend" }, makeBadge("TCP", "info"), makeBadge("xHTTP", "info"), makeBadge("gRPC", "info")),
      list));
}

async function renderCustom(version) {
  try {
    const customPayload = await api("/api/admin/custom");
    if (version !== state.routeVersion) return;
    const payload = await api("/api/admin/groups");
    if (version !== state.routeVersion) return;
    state.groupsData = payload;
    updateCustomState(customPayload);
    mainView.replaceChildren(dom("div", { className: "stack" }, renderCustomUpstreams(state.customUpstreams, payload)));
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
  }
}

function renderLatencyPanel() {
  const panel = document.querySelector("#latency-panel");
  if (!panel) return;
  panel.replaceChildren();
  panel.append(dom("div", { className: "card-heading" },
    dom("div", {}, dom("h2", { text: "TCP latency" }), dom("p", { text: "Кэш измерений и ручное обновление без периодического browser polling." })),
    routeModeBadge(state.latencyStatus?.route_mode || state.upstream?.route_mode, state.latencyStatus?.fallback_active, state.latencyStatus?.proxy?.scheme),
    sidecarBadge(state.latencyStatus?.sidecar)));
  if (state.latencyError) {
    const retry = makeButton("Загрузить статус", { icon: "refresh", variant: "secondary", small: true });
    retry.addEventListener("click", () => withPending(retry, () => loadLatencyStatus()));
    panel.append(dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Статус latency недоступен" }), dom("p", { text: state.latencyError.message })), retry));
    return;
  }
  const status = state.latencyStatus;
  if (!status) {
    panel.append(dom("div", { attrs: { role: "status", "aria-label": "Загрузка статуса latency" } },
      dom("div", { className: "skeleton skeleton-line short" }), dom("div", { className: "skeleton skeleton-line" })));
    return;
  }
  const cache = status.cache || {};
  const inProgress = status.in_progress === true;
  const enabled = status.enabled !== false;
  panel.append(dom("div", { className: "latency-layout" },
    dom("dl", { className: "definition-list" },
      dom("div", {}, dom("dt", { text: "Последний запуск" }), dom("dd", { text: formatDate(status.last_run_at) })),
      dom("div", {}, dom("dt", { text: "Статус" }), dom("dd", {}, makeBadge(status.last_run_status || "Нет данных", status.last_run_status === "success" ? "success" : "neutral"))),
      dom("div", {}, dom("dt", { text: "Следующий запуск" }), dom("dd", { text: formatDate(status.next_run_at) })),
      dom("div", {}, dom("dt", { text: "Сейчас" }), dom("dd", {}, makeBadge(inProgress ? "TCP pass выполняется" : enabled ? "Готов к ручному запуску" : "Adapter отключён", inProgress ? "info" : enabled ? "success" : "neutral")))),
    dom("div", { className: "cache-grid" },
      dom("div", { className: "cache-stat" }, dom("strong", { text: formatNumber(cache.generation_count) }), dom("span", { text: "Generations в кэше" })),
      dom("div", { className: "cache-stat" }, dom("strong", { text: formatNumber(cache.node_count) }), dom("span", { text: "Узлов" })),
      dom("div", { className: "cache-stat" }, dom("strong", { text: formatNumber(cache.last_success_count) }), dom("span", { text: "Успешно" })),
      dom("div", { className: "cache-stat" }, dom("strong", { text: formatNumber(cache.active_target_count) }), dom("span", { text: "Active targets" })))));
  const refresh = makeButton("Обновить задержки", { icon: "refresh", variant: "primary" });
  refresh.disabled = inProgress || !enabled;
  refresh.addEventListener("click", async () => {
    const confirmed = await showConfirm({
      title: "Обновить задержки?",
      description: "Запустить один полный TCP pass всех целей? Ожидание может занять до 90 секунд. Панель не выполняет автоматических повторов и периодических проверок.",
      confirmLabel: "Запустить один TCP pass",
    });
    if (!confirmed) return;
    await withPending(refresh, async () => {
      try {
        const result = await api("/api/admin/latency/refresh", { method: "POST", body: { confirm: true } });
        if (result.fallback_from_proxy === true) {
          state.latencySettingsCache = await api("/api/admin/latency/settings");
          showToast(`${proxySchemeLabel(state.latencyStatus?.proxy?.scheme)} недоступен, включён Direct. TCP pass: ${formatNumber(result.succeeded)} успешно, ${formatNumber(result.failed)} ошибок. Settings и catalog обновлены.`, "error");
        } else {
          state.latencySettingsCache = null;
          showToast(`TCP pass завершён: ${formatNumber(result.succeeded)} успешно, ${formatNumber(result.failed)} ошибок. Каталог обновляется.`, result.failed ? "info" : "success");
        }
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  panel.append(dom("div", { className: "latency-actions" },
    dom("p", { className: "field-hint", text: "Один полный TCP pass · ожидание до 90 секунд · без автоматического повтора. После успешного ответа catalog загружается заново." }), refresh));
}

async function loadLatencyStatus(version = state.routeVersion) {
  state.latencyError = null;
  try {
    const status = await api("/api/admin/latency");
    if (version !== state.routeVersion || currentRoute() !== "latency") return;
    state.latencyStatus = status;
  } catch (error) {
    if (version !== state.routeVersion || currentRoute() !== "latency") return;
    state.latencyError = error;
  }
  renderLatencyPanel();
}

function secondsToLatencyField(seconds) {
  const value = Number(seconds);
  if (Number.isFinite(value) && value >= 0 && value % 3600 === 0) return { value: String(value / 3600), unit: "hours" };
  return { value: String(Number(seconds) / 60), unit: "minutes" };
}

function latencyFieldToSeconds(value, unit) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return Number.NaN;
  return Math.round(numeric * (unit === "hours" ? 3600 : 60));
}

function latencyIntervalField(labelText, id, seconds) {
  const current = secondsToLatencyField(seconds);
  const input = dom("input", { attrs: { id, type: "number", min: "0", step: "any", inputmode: "decimal", required: true }, props: { value: current.value } });
  const unit = dom("select", { attrs: { id: `${id}-unit`, "aria-label": `${labelText}: единица времени` } },
    dom("option", { text: "Минуты", attrs: { value: "minutes" } }), dom("option", { text: "Часы", attrs: { value: "hours" } }));
  unit.value = current.unit;
  return { input, unit, field: dom("div", { className: "field" },
    dom("label", { text: labelText, attrs: { for: id } }), dom("div", { className: "interval-input" }, input, unit)) };
}

function proxyErrorText(code, scheme = null) {
  const schemeLabel = proxySchemeLabel(scheme);
  if (code === "proxy_preflight_failed") return `Preflight: ${schemeLabel} не прошёл проверку перед pass.`;
  if (code === "proxy_circuit_failed") return `Circuit: ${schemeLabel} отказал во время pass.`;
  return "Причина недоступности не раскрыта.";
}

async function updateLatencyRouteMode(region, routeMode, button, scheme = null) {
  const proxy = routeMode === "proxy";
  const schemeLabel = proxySchemeLabel(scheme);
  const confirmed = await showConfirm({
    title: proxy ? `Снова использовать ${schemeLabel}?` : "Использовать Direct?",
    description: proxy
      ? "Будет отправлен только route_mode=proxy. Credentials сохранятся; автоматического возврата к proxy в будущем нет."
      : "Будет отправлен только route_mode=direct. Proxy credentials сохранятся; clear_proxy и proxy_url не передаются.",
    confirmLabel: proxy ? `Использовать ${schemeLabel}` : "Использовать Direct",
  });
  if (!confirmed) return;
  await withPending(button, async () => {
    try {
      const result = await api("/api/admin/latency/settings", { method: "PATCH", body: { route_mode: routeMode } });
      state.latencySettingsCache = null;
      renderLatencySettingsForm(region, result);
      showToast(proxy ? `${schemeLabel} снова выбран для следующих замеров.` : "Direct выбран; proxy credentials сохранены.", "success");
    } catch (error) {
      showToast(error instanceof Error ? error.message : "Не удалось изменить route mode.", "error");
    }
  });
}

function renderLatencySettingsForm(region, settings) {
  const scheduler = dom("input", { attrs: { id: "latency-scheduler-enabled", type: "checkbox", role: "switch" }, props: { checked: settings.scheduler_enabled === true } });
  const directMin = latencyIntervalField("Минимум", "latency-direct-interval-min", settings.direct_interval_min_seconds);
  const directMax = latencyIntervalField("Максимум", "latency-direct-interval-max", settings.direct_interval_max_seconds);
  const proxyMin = latencyIntervalField("Минимум", "latency-proxy-interval-min", settings.proxy_interval_min_seconds);
  const proxyMax = latencyIntervalField("Максимум", "latency-proxy-interval-max", settings.proxy_interval_max_seconds);
  const proxyInput = dom("input", {
    className: "key-input",
    attrs: { id: "latency-proxy-url", name: "new-proxy-url", type: "password", placeholder: "vless://…", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: 2048 },
  });
  const clearProxy = dom("input", { attrs: { id: "latency-clear-proxy", type: "checkbox" } });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  const save = makeButton("Сохранить замеры", { icon: "check", variant: "primary", type: "submit" });
  const configured = settings.proxy?.configured === true;
  const schemeLabel = proxySchemeLabel(settings.proxy?.scheme);
  const fallbackActive = configured && settings.route_mode === "direct" && settings.fallback_active === true;
  const routeControls = dom("div", { className: "button-group" });
  if (fallbackActive) {
    const reenable = makeButton(`Снова использовать ${schemeLabel}`, { icon: "refresh", variant: "primary", small: true });
    reenable.addEventListener("click", () => updateLatencyRouteMode(region, "proxy", reenable, settings.proxy?.scheme));
    routeControls.append(reenable);
  }
  if (configured && settings.route_mode === "proxy") {
    const direct = makeButton("Использовать Direct", { icon: "server", variant: "secondary", small: true });
    direct.addEventListener("click", () => updateLatencyRouteMode(region, "direct", direct));
    routeControls.append(direct);
  }
  const fallbackWarning = fallbackActive
    ? dom("div", { className: "notice warning", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: `${schemeLabel} недоступен, включён Direct` }), dom("p", { text: proxyErrorText(settings.last_proxy_error, settings.proxy?.scheme) })))
    : null;
  const form = dom("form", { className: "form-grid", attrs: { autocomplete: "off" } },
    dom("div", { className: "latency-settings-status" },
      routeModeBadge(settings.route_mode, settings.fallback_active, settings.proxy?.scheme),
      sidecarBadge(settings.sidecar),
      makeBadge(configured ? `${proxySchemeLabel(settings.proxy?.scheme)} configured` : "Прокси не настроен", configured ? "info" : "neutral")),
    routeControls,
    fallbackWarning,
    dom("label", { className: "switch-field", attrs: { for: scheduler.id } }, scheduler,
      dom("span", {}, dom("strong", { text: "Scheduler" }), dom("small", { text: "Включить плановые замеры задержек" }))),
    dom("fieldset", { className: "schedule-block" },
      dom("legend", { text: "Прямые замеры" }),
      dom("div", { className: "interval-grid" }, directMin.field, directMax.field),
      dom("p", { className: "field-hint", text: "Минимум 5 минут, максимум 7 дней." })),
    dom("fieldset", { className: "schedule-block" },
      dom("legend", { text: `Через ${schemeLabel}` }),
      dom("div", { className: "interval-grid" }, proxyMin.field, proxyMax.field),
      dom("p", { className: "field-hint", text: "Минимум 1 минута, максимум 7 дней. Частые probes могут быть ограничены провайдером." })),
    dom("p", { className: "field-hint", text: "Равные и reversed значения допускаются: диапазон будет нормализован, например 5–3 → 3–5. Active route использует свой диапазон; inactive сохраняется без переноса current run. Route switch выбирает next run по новому диапазону. Сохранение не запускает probe сразу." }),
    dom("div", { className: "field" },
      dom("label", { text: "Новый proxy (VLESS)", attrs: { for: proxyInput.id } }), proxyInput,
      dom("p", { className: "field-hint", text: "Текущий proxy URL не загружается и не подставляется. Оставьте поле пустым, чтобы сохранить текущий proxy." })),
    dom("label", { className: "checkbox-field", attrs: { for: clearProxy.id } }, clearProxy,
      dom("span", { text: "Удалить прокси / использовать напрямую" })),
    dom("p", { className: "field-hint", text: "Ручной route switch сохраняет credentials. Только clear_proxy удаляет их." }),
    error,
    dom("div", { className: "notice" }, icon("shield"),
      dom("div", {}, dom("strong", { text: "Fallback без auto return" }),
        dom("p", { text: "Preflight fail: один direct pass; midpass/circuit: следующий run direct. Auto return нет; high latency не вызывает fallback. Metrics direct/proxy раздельны." }))),
    save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    error.hidden = true;
    const proxyUrl = proxyInput.value.trim();
    if (proxyUrl && clearProxy.checked) {
      error.textContent = "Нельзя одновременно задать proxy и удалить его. Выберите одно действие.";
      error.hidden = false;
      proxyInput.focus();
      return;
    }
    const directIntervalMin = latencyFieldToSeconds(directMin.input.value, directMin.unit.value);
    const directIntervalMax = latencyFieldToSeconds(directMax.input.value, directMax.unit.value);
    const proxyIntervalMin = latencyFieldToSeconds(proxyMin.input.value, proxyMin.unit.value);
    const proxyIntervalMax = latencyFieldToSeconds(proxyMax.input.value, proxyMax.unit.value);
    const validRange = (values, minimum) => values.every((value) => Number.isInteger(value) && value >= minimum && value <= 604800);
    if (!validRange([directIntervalMin, directIntervalMax], 300)) {
      error.textContent = "Прямые замеры: проверьте диапазон от 5 минут до 7 дней.";
      error.hidden = false;
      return;
    }
    if (!validRange([proxyIntervalMin, proxyIntervalMax], 60)) {
      error.textContent = `Через ${schemeLabel}: проверьте диапазон от 1 минуты до 7 дней.`;
      error.hidden = false;
      return;
    }
    const body = {
      enabled: scheduler.checked,
      direct_interval_min_seconds: directIntervalMin,
      direct_interval_max_seconds: directIntervalMax,
      proxy_interval_min_seconds: proxyIntervalMin,
      proxy_interval_max_seconds: proxyIntervalMax,
      clear_proxy: clearProxy.checked,
    };
    if (proxyUrl) body.proxy_url = proxyUrl;
    withPending(save, async () => {
      try {
        const result = await api("/api/admin/latency/settings", { method: "PATCH", body });
        state.latencySettingsCache = null;
        proxyInput.value = "";
        clearProxy.checked = false;
        showToast("Настройки замеров сохранены. Выбран новый random run; probe не запускался.", "success");
        renderLatencySettingsForm(region, result);
      } catch (requestError) {
        showToast(requestError instanceof Error ? requestError.message : "Не удалось сохранить настройки замеров.", "error");
      }
    });
  });
  region.replaceChildren(dom("div", {},
    dom("div", { className: "card-heading" },
      dom("div", {}, dom("h2", { text: "Замеры задержек" }), dom("p", { text: "Schedule, random interval и отдельный Direct/proxy route" })), icon("settings")), form));
}

async function loadLatencySettings(region, version = state.routeVersion) {
  region.replaceChildren(dom("div", { attrs: { role: "status", "aria-label": "Загрузка настроек замеров" } },
    dom("div", { className: "skeleton skeleton-line short" }), dom("div", { className: "skeleton skeleton-line" })));
  if (state.latencySettingsCache) {
    const cached = state.latencySettingsCache;
    state.latencySettingsCache = null;
    if (version === state.routeVersion && currentRoute() === "latency") renderLatencySettingsForm(region, cached);
    return;
  }
  try {
    const settings = await api("/api/admin/latency/settings");
    if (version !== state.routeVersion || currentRoute() !== "latency") return;
    renderLatencySettingsForm(region, settings);
  } catch (error) {
    if (version === state.routeVersion) region.replaceChildren(errorState(error, () => loadLatencySettings(region)));
  }
}

async function renderLatency(version) {
  state.latencyStatus = null;
  state.latencyError = null;
  const statusRegion = dom("article", { className: "card", attrs: { id: "latency-panel" } });
  const settingsRegion = dom("article", { className: "card", attrs: { id: "latency-settings-card" } });
  mainView.replaceChildren(dom("div", { className: "stack" },
    dom("section", { className: "section" }, sectionHeading("Статус замеров", "Last/next run, cache и один ручной полный TCP pass."), statusRegion),
    dom("section", { className: "section" }, settingsRegion)));
  await loadLatencyStatus(version);
  await loadLatencySettings(settingsRegion, version);
  await loadLatencyServers(version);
}

function dataTable(caption, headers) {
  const head = dom("thead", {}, dom("tr", {}, headers.map((header) => dom("th", { text: header, attrs: { scope: "col" } }))));
  const body = dom("tbody", {});
  return { body, table: dom("div", { className: "table-wrap" }, dom("table", {},
    dom("caption", { className: "visually-hidden", text: caption }), head, body)) };
}

function tableCell(label, ...children) {
  return dom("td", { attrs: { "data-label": label } }, ...children);
}

function backupContentBadges(backup) {
  return dom("div", { className: "button-group" },
    makeBadge("Database", backup.has_database ? "success" : "neutral"),
    makeBadge("Xray", backup.has_xray_config ? "success" : "neutral"),
    makeBadge("sing-box", backup.has_sing_box_config ? "success" : "neutral"),
    backup.has_custom_xray_config !== undefined ? makeBadge("Custom Xray", backup.has_custom_xray_config ? "success" : "neutral") : null);
}

async function loadBackups(region) {
  region.replaceChildren(dom("div", { className: "card", attrs: { role: "status", "aria-label": "Загрузка резервных копий" } },
    dom("div", { className: "skeleton skeleton-line short" }), dom("div", { className: "skeleton skeleton-line" }), dom("div", { className: "skeleton skeleton-line" })));
  try {
    const payload = await api("/api/admin/backups");
    const backups = Array.isArray(payload.backups) ? payload.backups : [];
    if (!backups.length) {
      region.replaceChildren(dom("div", { className: "card" }, emptyState("Резервных копий нет", "Создайте или импортируйте копию перед изменением конфигурации.", "archive")));
      return;
    }
    let selectedId = null;
    const download = makeButton("Скачать выбранную", { icon: "import", variant: "primary", small: true });
    download.disabled = true;
    download.addEventListener("click", () => {
      if (selectedId) window.location.assign(`/api/admin/backups/${encodeURIComponent(selectedId)}/download`);
    });
    const { body, table } = dataTable("Резервные копии конфигурации", ["Выбор", "Идентификатор", "Создана", "Состав", "Размер", "Действия"]);
    backups.forEach((backup) => {
      const checkbox = dom("input", { attrs: { type: "checkbox", "aria-label": `Выбрать backup ${backup.backup_id}` } });
      checkbox.addEventListener("change", () => {
        for (const other of body.querySelectorAll('input[type="checkbox"]')) {
          if (other !== checkbox) other.checked = false;
        }
        selectedId = checkbox.checked ? backup.backup_id : null;
        download.disabled = !selectedId;
      });
      const remove = makeButton("Удалить", { icon: "close", variant: "danger", small: true });
      remove.addEventListener("click", async () => {
        const confirmed = await showConfirm({
          title: "Удалить резервную копию?",
          description: "Файлы этой копии будут удалены с сервера. Другие копии и текущая конфигурация не изменятся.",
          target: backup.backup_id,
          confirmLabel: "Удалить backup",
          danger: true,
          typedConfirmation: backup.backup_id,
        });
        if (!confirmed) return;
        await withPending(remove, async () => {
          try {
            await api(`/api/admin/backups/${encodeURIComponent(backup.backup_id)}`, { method: "DELETE", body: { confirm: true } });
            showToast("Резервная копия удалена.", "success");
            await loadBackups(region);
          } catch (error) {
            handleMutationError(error);
          }
        });
      });
      body.append(dom("tr", {},
        tableCell("Выбор", checkbox),
        tableCell("Идентификатор", dom("div", { className: "primary-cell" }, dom("strong", { className: "code", text: backup.backup_id || "—" }))),
        tableCell("Создана", dom("span", { text: formatDate(backup.created_at) })),
        tableCell("Состав", backupContentBadges(backup)),
        tableCell("Размер", dom("span", { text: formatBytes(backup.size_bytes) })),
        tableCell("Действия", remove)));
    });
    region.replaceChildren(dom("div", { className: "button-group" }, download), table);
  } catch (error) {
    region.replaceChildren(errorState(error, () => loadBackups(region)));
  }
}

function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve(String(reader.result).split(",", 2)[1] || ""));
    reader.addEventListener("error", () => reject(reader.error || new Error("File read failed")));
    reader.readAsDataURL(file);
  });
}

async function renderBackups(version) {
  let settings;
  try {
    settings = await api("/api/admin/settings");
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
    return;
  }
  if (version !== state.routeVersion) return;
  const region = dom("div", { attrs: { id: "backups-list" } });
  const create = makeButton("Создать backup", { icon: "plus", variant: "primary" });
  create.disabled = settings.helper_available !== true;
  create.addEventListener("click", () => withPending(create, async () => {
    try {
      const result = await api("/api/admin/backups", { method: "POST", body: {} });
      showToast(`Резервная копия ${result.backup?.backup_id || ""} создана.`, "success");
      await loadBackups(region);
    } catch (error) {
      handleMutationError(error);
    }
  }));
  const file = dom("input", { attrs: { id: "backup-import-file", type: "file", accept: ".zip,application/zip", required: true } });
  const importButton = makeButton("Импортировать копию", { icon: "import", variant: "secondary" });
  importButton.disabled = settings.helper_available !== true;
  importButton.addEventListener("click", async () => {
    const archive = file.files?.[0];
    if (!archive) {
      showToast("Выберите ZIP резервной копии.", "error");
      return;
    }
    if (archive.size > 96 * 1024 * 1024) {
      showToast("ZIP превышает 96 MiB.", "error");
      return;
    }
    const confirmed = await showConfirm({
      title: "Импортировать резервную копию?",
      description: "ZIP будет проверен и добавлен как новая копия в список. Текущая база и конфигурация не изменятся и не будут применены автоматически.",
      target: archive.name,
      confirmLabel: "Импортировать",
    });
    if (!confirmed) return;
    await withPending(importButton, async () => {
      try {
        const contentBase64 = await fileToBase64(archive);
        const result = await api("/api/admin/backups/import", {
          method: "POST",
          body: { content_base64: contentBase64, confirm: true },
        });
        file.value = "";
        showToast(`Копия ${result.backup?.backup_id || ""} импортирована в список.`, "success");
        await loadBackups(region);
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  mainView.replaceChildren(dom("div", { className: "stack" },
    settings.helper_available !== true ? dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Helper недоступен" }), dom("p", { text: "Создание backup отключено. Автоматических повторов нет." }))) : null,
    dom("section", { className: "section" },
      sectionHeading("Импорт ZIP", "Добавляет копию в список без автоматического восстановления или замены текущей конфигурации."),
      dom("div", { className: "form-row" }, file, importButton)),
    dom("section", { className: "section" },
      sectionHeading("Список копий", "Выберите одну копию для скачивания или удалите ненужную.", create), region)));
  await loadBackups(region);
}

async function renderSettings(version) {
  let settings;
  try {
    settings = await api("/api/admin/settings");
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
    return;
  }
  if (version !== state.routeVersion) return;
  const versions = settings.versions || {};
  const available = settings.helper_available === true;
  const restart = makeButton("Перезапустить", { icon: "power", variant: "danger", small: true });
  restart.disabled = !available;
  restart.addEventListener("click", async () => {
    const confirmed = await showConfirm({
      title: "Перезапустить sing-box?",
      description: "Служба будет кратковременно недоступна. Разрешён только whitelisted sota-sing-box.",
      target: "sota-sing-box",
      confirmLabel: "Перезапустить службу",
      danger: true,
    });
    if (!confirmed) return;
    await withPending(restart, async () => {
      try {
        await api("/api/admin/services/restart", { method: "POST", body: { service: "sota-sing-box", confirm: true } });
        showToast("Служба sing-box перезапущена.", "success");
        await renderRoute();
      } catch (error) {
        handleMutationError(error);
      }
    });
  });
  mainView.replaceChildren(dom("div", { className: "stack" },
    !available ? dom("div", { className: "notice danger", attrs: { role: "alert" } }, icon("alert"),
      dom("div", {}, dom("strong", { text: "Helper недоступен" }), dom("p", { text: "Перезапуск служб отключён. Панель не выполняет повторных запросов автоматически." }))) : null,
    dom("section", { className: "section" },
      sectionHeading("Система", "Только диагностические сведения, без редактирования произвольного JSON."),
      dom("div", { className: "grid metrics" },
        metricCard("Web", versions.web || "—", "Версия панели", "dashboard"),
        metricCard("Helper", versions.helper || "unknown", `Protocol ${versions.helper_protocol || "—"}`, "server"),
        metricCard("Socket", settings.socket_available ? "Доступен" : "Недоступен", settings.socket_available ? "Связь с helper установлена" : "Изменения отключены", "settings"),
        metricCard("Health-check", settings.health_checks === false ? "Выключены" : "Не настроены", "Фоновых проверок узлов нет", "shield"))),
    dom("section", { className: "section" },
      sectionHeading("Службы", "Whitelist: только sing-box. 3x-ui из панели не перезапускается."),
      dom("div", { className: "grid" },
        dom("article", { className: "card" },
          dom("div", { className: "card-heading" },
            dom("div", {}, dom("h2", { className: "code", text: "sing-box" }), dom("p", { text: "Основной outbound и группы стран" })), icon("server")),
          dom("div", { className: "button-group" }, restart))))));
}

function brokerExpiry(value) {
  if (!value) return "Без ограничения";
  const date = new Date(value);
  if (Number.isNaN(date.getTime()) || date.getFullYear() <= 1970) return "Без ограничения";
  return formatDate(value);
}

function isoFromBrokerInput(value, fallback = "1970-01-01T00:00:00Z") {
  if (!value) return fallback;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? fallback : date.toISOString();
}

function renderGroupChecklist(container, groups, selected = []) {
  container.replaceChildren();
  for (const group of groups) {
    const id = `${container.id}-${group.group_id}`;
    const input = dom("input", {
      attrs: { type: "checkbox", id, value: group.group_id },
      props: { checked: selected.includes(group.group_id) },
    });
    container.append(dom("label", { className: "checkbox-field", attrs: { for: id } }, input,
      dom("span", { text: `${group.display_name || group.group_id} · ${group.group_id}` })));
  }
}

function checkedGroupIds(container) {
  return [...container.querySelectorAll('input[type="checkbox"]:checked')].map((input) => input.value);
}

function openCreateBrokerClient(groups) {
  const { dialog, form, body, footer } = createDialog("Новый ключ для панели", "Выберите созданную группу. Дополнительные панели или server records не нужны.");
  const primary = dom("select", { attrs: { id: "broker-client-primary", required: true } });
  for (const group of groups) primary.append(dom("option", { text: `${group.display_name || group.group_id} · ${group.group_id}`, attrs: { value: group.group_id } }));
  const name = dom("input", { attrs: { id: "broker-client-name", type: "text", maxlength: 128, autocomplete: "off", placeholder: "Необязательное display name" } });
  const quota = dom("input", { attrs: { id: "broker-client-quota", type: "number", min: "0", step: "1", required: true }, props: { value: "0" } });
  const expiry = dom("input", { attrs: { id: "broker-client-expiry", type: "datetime-local" } });
  const limitIp = dom("input", { attrs: { id: "broker-client-limit-ip", type: "number", min: "0", step: "1", required: true }, props: { value: "0" } });
  const groupBox = dom("div", { className: "checkbox-grid", attrs: { id: "broker-client-groups" } });
  renderGroupChecklist(groupBox, groups, groups[0] ? [groups[0].group_id] : []);
  primary.addEventListener("change", () => {
    const current = checkedGroupIds(groupBox);
    if (!current.includes(primary.value)) current.push(primary.value);
    renderGroupChecklist(groupBox, groups, current);
  });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  body.append(dom("div", { className: "broker-form-grid" },
      dom("div", { className: "field" }, dom("label", { text: "Primary group", attrs: { for: primary.id } }), primary),
      dom("div", { className: "field" }, dom("label", { text: "Display name", attrs: { for: name.id } }), name),
      dom("div", { className: "field" }, dom("label", { text: "Traffic limit bytes (0 = unlimited)", attrs: { for: quota.id } }), quota),
      dom("div", { className: "field" }, dom("label", { text: "Expiry", attrs: { for: expiry.id } }), expiry),
      dom("div", { className: "field" }, dom("label", { text: "Limit IP (0 = unlimited)", attrs: { for: limitIp.id } }), limitIp)),
    dom("div", { className: "field" }, dom("span", { className: "field-label", text: "Groups" }), groupBox), error);
  const cancel = makeButton("Отмена", { variant: "secondary" });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  const save = makeButton("Создать client", { icon: "plus", variant: "primary", type: "submit" });
  footer.append(cancel, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const groupIds = checkedGroupIds(groupBox);
    error.hidden = true;
    if (!groupIds.length) {
      error.textContent = "Выберите хотя бы одну group.";
      error.hidden = false;
      return;
    }
    const bodyPayload = {
      group_id: primary.value,
      group_ids: groupIds,
      traffic_limit_bytes: Number(quota.value),
      expiry_at: isoFromBrokerInput(expiry.value),
      limit_ip: Number(limitIp.value),
    };
    if (name.value.trim()) bodyPayload.display_name = name.value.trim();
    withPending(save, async () => {
      try {
        await api("/api/admin/broker/clients", { method: "POST", body: bodyPayload });
        dialog.close("created");
        showToast("Broker client создан.", "success");
        await renderRoute();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  });
}

function openEditBrokerClient(client) {
  const { dialog, form, body, footer } = createDialog("Изменить broker client", "Enabled, quota, expiry, limit IP и display name.");
  const name = dom("input", { attrs: { id: "broker-edit-name", type: "text", maxlength: 128, autocomplete: "off" }, props: { value: client.display_name || "" } });
  const enabled = dom("input", { attrs: { id: "broker-edit-enabled", type: "checkbox", role: "switch" }, props: { checked: client.enabled === true } });
  const quota = dom("input", { attrs: { id: "broker-edit-quota", type: "number", min: "0", step: "1", required: true }, props: { value: String(client.traffic_limit_bytes ?? 0) } });
  const expiry = dom("input", { attrs: { id: "broker-edit-expiry", type: "datetime-local" } });
  const limitIp = dom("input", { attrs: { id: "broker-edit-limit-ip", type: "number", min: "0", step: "1", required: true }, props: { value: String(client.limit_ip ?? 0) } });
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  body.append(dom("div", { className: "field" }, dom("label", { text: "Display name", attrs: { for: name.id } }), name),
    dom("label", { className: "switch-field", attrs: { for: enabled.id } }, enabled, dom("span", { text: "Enabled" })),
    dom("div", { className: "broker-form-grid" },
      dom("div", { className: "field" }, dom("label", { text: "Traffic limit bytes", attrs: { for: quota.id } }), quota),
      dom("div", { className: "field" }, dom("label", { text: "Expiry", attrs: { for: expiry.id } }), expiry),
      dom("div", { className: "field" }, dom("label", { text: "Limit IP", attrs: { for: limitIp.id } }), limitIp)), error);
  const cancel = makeButton("Отмена", { variant: "secondary" });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  const save = makeButton("Сохранить", { icon: "check", variant: "primary", type: "submit" });
  footer.append(cancel, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const bodyPayload = {
      enabled: enabled.checked,
      traffic_limit_bytes: Number(quota.value),
      expiry_at: isoFromBrokerInput(expiry.value),
      limit_ip: Number(limitIp.value),
    };
    if (name.value.trim()) bodyPayload.display_name = name.value.trim();
    withPending(save, async () => {
      try {
        await api(`/api/admin/broker/clients/${encodeURIComponent(client.client_id)}`, { method: "PATCH", body: bodyPayload });
        dialog.close("updated");
        showToast("Broker client обновлён.", "success");
        await renderRoute();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  });
}

function openBrokerAttachments(client, groups) {
  const { dialog, form, body, footer } = createDialog("Attach / detach groups", "Изменения применяются только к broker client.");
  const box = dom("div", { className: "checkbox-grid", attrs: { id: "broker-attachment-groups" } });
  renderGroupChecklist(box, groups, client.group_ids || []);
  const error = dom("p", { className: "form-error", attrs: { role: "alert", hidden: true } });
  body.append(dom("div", { className: "field" }, dom("span", { className: "field-label", text: "Groups" }), box), error);
  const cancel = makeButton("Отмена", { variant: "secondary" });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  const attach = makeButton("Attach выбранные", { icon: "plus", variant: "primary", type: "submit" });
  const detach = makeButton("Detach выбранные", { icon: "close", variant: "danger", type: "submit" });
  footer.append(cancel, attach, detach);
  const run = (method, button) => {
    const groupIds = checkedGroupIds(box);
    if (!groupIds.length) {
      error.textContent = "Выберите хотя бы одну group.";
      error.hidden = false;
      return;
    }
    withPending(button, async () => {
      try {
        await api(`/api/admin/broker/clients/${encodeURIComponent(client.client_id)}/attachments`, { method, body: { group_ids: groupIds } });
        dialog.close(method === "POST" ? "attached" : "detached");
        showToast(`Groups ${method === "POST" ? "attach" : "detach"} выполнены.`, "success");
        await renderRoute();
      } catch (requestError) {
        error.textContent = requestError.message;
        error.hidden = false;
      }
    });
  };
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (event.submitter === detach) run("DELETE", detach);
    else run("POST", attach);
  });
}

async function revokeBrokerClient(client, button) {
  const confirmed = await showConfirm({
    title: "Revoke broker client?",
    description: "Client будет отключён. Действие нельзя отменить через UI.",
    target: client.display_name || client.client_id,
    confirmLabel: "Revoke client",
    danger: true,
    typedConfirmation: client.display_name || client.client_id,
  });
  if (!confirmed) return;
  await withPending(button, async () => {
    try {
      await api(`/api/admin/broker/clients/${encodeURIComponent(client.client_id)}/revoke`, { method: "POST", body: { confirm: true } });
      showToast("Broker client отозван.", "success");
      await renderRoute();
    } catch (error) {
      handleMutationError(error);
    }
  });
}

async function deleteBrokerClient(client, button) {
  const confirmed = await showConfirm({
    title: "Удалить ключ безвозвратно?",
    description: "Client будет удалён из 3x-ui, broker metadata и subscription state. Связанные tokens отзываются. Останется только резервная копия.",
    target: client.display_name || client.client_id,
    confirmLabel: "Удалить ключ",
    danger: true,
    typedConfirmation: client.display_name || client.client_id,
  });
  if (!confirmed) return;
  await withPending(button, async () => {
    try {
      await api(`/api/admin/broker/clients/${encodeURIComponent(client.client_id)}`, { method: "DELETE", body: { confirm: true } });
      showToast("Ключ и его broker state удалены.", "success");
      await renderRoute();
    } catch (error) {
      handleMutationError(error);
    }
  });
}

async function toggleBrokerKeys(client, button, box) {
  if (!box.hidden) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  if (box.dataset.loaded === "true") return;
  await withPending(button, async () => {
    try {
      const result = await api(`/api/admin/broker/clients/${encodeURIComponent(client.client_id)}/render`);
      const text = typeof result.content === "string" ? result.content : "";
      const area = dom("textarea", {
        className: "client-keys-text code",
        attrs: { rows: Math.min(10, Math.max(3, text.split("\n").length)), readonly: true, "aria-label": `VLESS ключи ${client.display_name || client.client_id}`, spellcheck: "false" },
        props: { value: text },
      });
      area.addEventListener("focus", () => area.select());
      const copy = makeButton("Копировать ключи", { icon: "import", variant: "primary", small: true });
      copy.addEventListener("click", async () => {
        await withPending(copy, async () => {
          try {
            if (navigator.clipboard && window.isSecureContext) {
              await navigator.clipboard.writeText(text);
            } else {
              area.select();
              const copied = document.execCommand("copy");
              if (!copied) throw new Error("Copy unavailable");
            }
            showToast("VLESS ключи скопированы в буфер обмена.", "success");
          } catch {
            showToast("Автоматическое копирование недоступно. Выделите текст вручную.", "error");
          }
        });
      });
      box.replaceChildren(dom("div", { className: "client-keys-actions" },
        makeBadge(`${text.split("\n").filter(Boolean).length} ключей`, "info", "shield"), copy), area);
      box.dataset.loaded = "true";
    } catch (error) {
      box.hidden = true;
      showToast(error instanceof Error ? error.message : "Не удалось получить ключи.", "error");
    }
  });
}

function renderBrokerClients(clients, groups) {
  if (!clients.length) return dom("div", { className: "card" }, emptyState("Broker clients пока нет", "Создайте client с primary и multi groups.", "groups"));
  return dom("div", { className: "broker-grid" }, clients.map((client) => {
    const enabled = client.enabled === true;
    const edit = makeButton("Изменить", { icon: "settings", variant: "secondary", small: true });
    edit.addEventListener("click", () => openEditBrokerClient(client));
    const attach = makeButton("Groups", { icon: "groups", variant: "secondary", small: true });
    attach.addEventListener("click", () => openBrokerAttachments(client, groups));
    const revoke = makeButton("Revoke", { icon: "close", variant: "danger", small: true });
    revoke.disabled = !enabled;
    revoke.addEventListener("click", () => revokeBrokerClient(client, revoke));
    const keys = makeButton("Ключи VLESS", { icon: "import", variant: "primary", small: true });
    keys.disabled = !enabled;
    const remove = makeButton("Удалить ключ", { icon: "close", variant: "danger", small: true });
    remove.addEventListener("click", () => deleteBrokerClient(client, remove));
    const keysBox = dom("div", { className: "client-keys", attrs: { hidden: true } });
    keys.addEventListener("click", () => toggleBrokerKeys(client, keys, keysBox));
    const traffic = client.traffic || {};
    return dom("article", { className: "card broker-card" },
      dom("div", { className: "card-heading" },
        dom("div", {}, dom("h2", { text: client.display_name || client.client_id }), dom("p", { className: "code", text: client.client_id })),
        makeBadge(enabled ? "Enabled" : "Disabled", enabled ? "success" : "warning")),
      dom("dl", { className: "definition-list" },
        dom("div", {}, dom("dt", { text: "Primary" }), dom("dd", { className: "code", text: client.group_id || "—" })),
        dom("div", {}, dom("dt", { text: "Groups" }), dom("dd", { className: "code", text: (client.group_ids || []).join(", ") || "—" })),
        dom("div", {}, dom("dt", { text: "Traffic" }), dom("dd", { text: `${formatBytes(traffic.total ?? ((Number(traffic.up) || 0) + (Number(traffic.down) || 0)))} / ${formatBytes(client.traffic_limit_bytes)}` })),
        dom("div", {}, dom("dt", { text: "Expiry" }), dom("dd", { text: brokerExpiry(client.expiry_at) })),
        dom("div", {}, dom("dt", { text: "Limit IP" }), dom("dd", { text: client.limit_ip || "Unlimited" }))),
      dom("div", { className: "button-group" }, edit, attach, keys, revoke, remove),
      keysBox);
  }));
}

async function renderServers(version) {
  try {
    const clients = await api("/api/admin/broker/clients");
    if (version !== state.routeVersion) return;
    const groupPayload = await api("/api/admin/groups");
    if (version !== state.routeVersion) return;
    const clientList = Array.isArray(clients.clients) ? clients.clients : [];
    const groups = Array.isArray(groupPayload.groups) ? groupPayload.groups : [];
    const createClient = makeButton("Создать ключ", { icon: "plus", variant: "primary" });
    createClient.disabled = !groups.length;
    createClient.addEventListener("click", () => openCreateBrokerClient(groups));
    mainView.replaceChildren(dom("div", { className: "stack" },
      dom("div", { className: "notice" }, icon("shield"),
        dom("div", {}, dom("strong", { text: "Ключи для внешних панелей" }), dom("p", { text: "Выберите уже созданную группу и получите VLESS. Промежуточные панели создавать не нужно. UUID и subId в списке не отображаются." }))),
      dom("section", { className: "section" },
        sectionHeading("Ключи из групп", "Primary/multi groups, traffic, quota, expiry и enabled.", createClient),
        renderBrokerClients(clientList, groups)),
    ));
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
  }
}

const routeRenderers = {
  dashboard: renderDashboard,
  groups: renderGroups,
  servers: renderServers,
  custom: renderCustom,
  latency: renderLatency,
  backups: renderBackups,
  settings: renderSettings,
};

async function renderRoute() {
  const route = currentRoute();
  if (window.location.hash !== `#/${route}`) history.replaceState(null, "", `#/${route}`);
  const version = ++state.routeVersion;
  stopExportPolling();
  closeDialogs();
  clearDeviceAccessKeys();
  const meta = routeMeta[route];
  pageTitle.textContent = meta.title;
  pageKicker.textContent = meta.kicker;
  pageDescription.textContent = meta.description;
  document.title = `Sota Control — ${meta.title}`;
  for (const link of document.querySelectorAll("[data-route]")) {
    if (link.dataset.route === route) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  mainView.replaceChildren(skeletonPage());
  refreshButton.disabled = true;
  if (focusHeading) {
    pageTitle.focus({ preventScroll: true });
    focusHeading = false;
  }
  try {
    await routeRenderers[route](version);
  } catch (error) {
    if (version === state.routeVersion) mainView.replaceChildren(errorState(error, renderRoute));
  } finally {
    if (version === state.routeVersion) refreshButton.disabled = false;
  }
}

window.addEventListener("hashchange", () => {
  focusHeading = true;
  renderRoute();
});
window.addEventListener("pagehide", () => {
  stopExportPolling();
  clearDeviceAccessKeys();
  state.csrfToken = null;
});
logoutButton.addEventListener("click", () => withPending(logoutButton, async () => {
  try {
    await api("/api/logout", { method: "POST", body: {} });
  } finally {
    stopExportPolling();
    closeDialogs();
    clearDeviceAccessKeys();
    state.csrfToken = null;
    window.location.reload();
  }
}));
refreshButton.addEventListener("click", () => withPending(refreshButton, renderRoute));

async function bootstrap() {
  sessionBadge.classList.remove("error");
  try {
    await ensureSession();
    sessionBadge.replaceChildren(dom("span", { className: "status-dot" }), document.createTextNode("Защищённая сессия"));
    await renderRoute();
  } catch (error) {
    sessionBadge.classList.add("error");
    sessionBadge.replaceChildren(dom("span", { className: "status-dot" }), document.createTextNode("Сессия недоступна"));
    mainView.replaceChildren(errorState(error, bootstrap));
  }
}

bootstrap();
