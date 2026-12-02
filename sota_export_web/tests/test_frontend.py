import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "app" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")
CSS = (STATIC / "styles.css").read_text(encoding="utf-8")


class Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.resources = []
        self.scripts = []
        self.handlers = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name.startswith("on"):
                self.handlers.append((tag, name))
            if name in {"src", "href", "poster"}:
                self.resources.append((tag, name, value or ""))
        if tag == "script":
            self.scripts.append(dict(attrs))


@pytest.mark.parametrize(
    ("route", "renderer", "label"),
    [
        ("dashboard", "renderDashboard", "Обзор"),
        ("groups", "renderGroups", "Группы"),
        ("servers", "renderServers", "Ключи для панелей"),
        ("custom", "renderCustom", "Custom"),
        ("latency", "renderLatency", "Замеры"),
        ("backups", "renderBackups", "Копии"),
        ("settings", "renderSettings", "Настройки"),
    ],
)
def test_final_navigation_routes(route, renderer, label):
    assert f'href="#/{route}"' in HTML
    assert HTML.count(f'data-route="{route}"') == 2
    assert f"{route}: {renderer}" in JS
    assert f"function {renderer}" in JS
    assert label in HTML


def test_removed_views_and_unknown_route_fallbacks():
    assert "#/upstream" not in HTML
    for removed in (
        "renderUpstream",
        "renderClients",
        "renderSubscriptions",
        "/api/admin/clients",
        "/api/admin/subscriptions",
        "revealedSubscription",
        "innerHTML",
        "localStorage",
        "sessionStorage",
    ):
        assert removed not in JS
    assert 'if (route === "upstream") return "groups";' in JS
    assert 'return Object.hasOwn(routeMeta, route) ? route : "dashboard"' in JS
    assert "poland" not in (HTML + JS).lower()
    assert "secret" not in (HTML + JS).lower()


def test_only_local_module_no_inline_handlers_or_external_assets():
    parser = Parser()
    parser.feed(HTML)
    assert parser.scripts == [{"type": "module", "src": "/static/app.js"}]
    assert not parser.handlers
    for tag, attribute, value in parser.resources:
        assert not re.match(r"^(?:[a-z]+:)?//", value), (tag, attribute, value)
        assert value.startswith(("/", "#"))
    assert "@import" not in CSS
    assert "url(" not in CSS
    assert "https://" not in HTML + JS + CSS
    assert "http://" not in JS.replace("http://www.w3.org/2000/svg", "")


def test_csrf_json_operation_ids_and_secret_safe_one_time_paths():
    assert len(re.findall(r"\bfetch\s*\(", JS)) == 2
    assert 'fetch("/api/session", { credentials: "same-origin" })' in JS
    assert 'headers["Content-Type"] = "application/json"' in JS
    assert 'headers["X-CSRF-Token"] = state.csrfToken' in JS
    assert "body: mutating ? JSON.stringify(requestBody) : undefined" in JS
    assert "const operationIds = new Map()" in JS
    assert "operationIds.set(operationKey, crypto.randomUUID())" in JS
    assert 'oneTimeOperationPaths = new Set(["/api/admin/latency/settings", "/api/admin/custom", "/api/admin/groups", "/api/admin/devices/provision"])' in JS
    assert "deviceLoginPath.test(path)" in JS
    assert "requestBody = { ...requestBody, operation_id: crypto.randomUUID() }" in JS
    assert "if (operationKey) operationIds.delete(operationKey)" in JS


def test_only_explicit_export_job_has_polling_timer():
    timers = re.findall(r"(?:window\.)?setTimeout\s*\((.*?)\)", JS)
    assert timers == ["pollExportJob, 1200"]
    assert "setInterval" not in JS
    assert "window.clearTimeout(state.exportTimer)" in JS
    assert 'currentRoute() !== "groups"' in JS
    assert "activeExportJob()" in JS
    assert "requestAnimationFrame" not in JS


def test_dashboard_compact_system_summary_without_backups_or_server_catalog():
    source = JS[JS.index("async function renderDashboard"):JS.index("function serverDisplayName")]
    assert 'api("/api/admin/dashboard")' in source
    assert 'api("/api/admin/upstream")' not in source
    assert 'api("/api/admin/latency")' not in source
    assert "loadLatencyServers" not in source
    assert "Серверы и задержки" not in source
    assert "Резервные копии" not in source
    assert "status.backups" not in source
    assert "dashboard-summary" in source
    assert "generation-hero" in source
    assert "Previous generation:" in source
    assert '"x-ui": "3x-ui"' in source
    assert '"sota-sing-box": "sing-box"' in source
    assert "service-list" in source


def test_groups_unified_catalog_export_and_generations():
    page = JS[JS.index("function renderGroupsPage"):JS.index("function updateCustomState")]
    assert "renderGenerationControls(catalog, generation, active)" in page
    assert "renderActiveGroups(payload, generation)" in page
    assert "renderReadOnlyGeneration(generation)" in page
    assert "renderExportPanel()" in page
    loader = JS[JS.index("async function renderGroups"):JS.index("function customIsAssigned")]
    assert 'catalog = await api("/api/admin/upstream")' in loader
    assert 'payload = await api("/api/admin/groups")' in loader
    assert 'customPayload = await api("/api/admin/custom")' in loader
    controls = JS[JS.index("function renderGenerationControls"):JS.index("function groupNodeIds")]
    assert 'api("/api/admin/upstream/apply"' in controls
    assert 'api("/api/admin/upstream/rollback"' in controls
    assert "showConfirm" in controls
    export = JS[JS.index("function exportStatusContent"):JS.index("function selectedForGeneration")]
    assert 'status === "completed"' in export
    assert 'api("/api/admin/upstream/import"' in export
    assert "job_id: job.id" in export
    assert 'api("/api/scans"' in export


def test_group_tabs_one_per_row_single_panel_selection_and_keyboard_access():
    tabs = JS[JS.index("function renderGroupTabs"):JS.index("function renderReadOnlyGeneration")]
    assert "selectedGroupId: null" in JS
    assert "groups.some((group) => group.group_id === state.selectedGroupId)" in tabs
    assert "state.selectedGroupId = groups[0]?.group_id || null" in tabs
    assert 'role: "tablist"' in tabs
    assert '"aria-orientation": "vertical"' in tabs
    assert 'role: "tab"' in tabs
    assert '"aria-selected": String(selected)' in tabs
    assert '"aria-controls": `group-panel-${suffix}`' in tabs
    assert 'panel.setAttribute("role", "tabpanel")' in tabs
    assert 'panel.setAttribute("aria-labelledby", `group-tab-${suffix}`)' in tabs
    assert "panelRegion.replaceChildren(panel)" in tabs
    assert "state.selectedGroupId = groupId" in tabs
    assert "tab.tabIndex = selected ? 0 : -1" in tabs
    for key in ("ArrowDown", "ArrowRight", "ArrowUp", "ArrowLeft", "Home", "End"):
        assert f'event.key === "{key}"' in tabs
    assert "event.preventDefault()" in tabs
    assert "selectGroup(groups[next].group_id, true)" in tabs
    assert "localStorage" not in JS
    assert "sessionStorage" not in JS
    assert re.search(r"\.group-tabs\s*\{\s*display:grid;\s*grid-template-columns:minmax\(0,1fr\);", CSS)
    assert ".group-tab[aria-selected=\"true\"]" in CSS
    active = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    assert 'renderGroupTabs(groups, renderGroupPanel, "Upstream-группы")' in active
    assert "group-grid" not in JS
    read_only = JS[JS.index("function renderReadOnlyGeneration"):JS.index("function poolLatencyMatches")]
    assert 'renderGroupTabs(groups, (group) =>' in read_only


def test_group_delete_is_available_for_static_and_dynamic_groups():
    active = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    panel = active[active.index("const renderGroupPanel"):active.index("if (groups.length)")]
    assert 'const remove = makeButton("Удалить группу"' in panel
    assert 'remove.addEventListener("click", () => deleteGroup(group, remove))' in panel
    assert 'dom("div", { className: "button-group" }, edit, remove)' in panel
    assert "groupNumber" not in panel
    delete = JS[JS.index("async function deleteGroup"):JS.index("function autoToggle")]
    assert 'method: "DELETE"' in delete
    assert "groupNumber" not in delete
    assert "group-1..group-5" not in delete
    assert "Статические группы" not in JS


def test_groups_create_edit_assignment_auto_and_mixed_nodes():
    assert "function openCreateGroupDialog" in JS
    assert "function openEditGroupDialog" in JS
    assert "node_ids: groupNodeIds(group)" in JS
    assert "auto_select: group.auto_select === true" in JS
    assert "expected_active_id: expectedActiveId" in JS
    assert "Переместить в группу" in JS
    assert "Unassigned pool" in JS
    assert 'id: "unassigned-search"' in JS
    assert 'id: "unassigned-country"' in JS
    assert "Выбрать все видимые" in JS
    assert "Снять выбор" in JS
    assert "selectedNodes.has(server.node_id)" in JS
    assert "function autoToggle" in JS
    assert "auto.bad_streak" in JS
    assert "auto.last_switch_at" in JS
    assert "2 bad passes: >= 400 ms" in JS
    assert "candidate <= 250 ms" in JS
    assert ">= 150 ms" in JS
    assert "cooldown 6 часов" in JS
    assert "без auto return" in JS
    assert "Пустой inbound" in JS


def test_direct_default_selection_payload_pending_and_active_only():
    source = JS[JS.index("async function selectGroupDefault"):JS.index("function renderGenerationControls")]
    assert "showConfirm" not in source
    assert "handleMutationError" not in source
    assert 'api("/api/admin/upstream/selection"' in source
    assert "group_id: group.group_id" in source
    assert "country_id: country.country_id" in source
    assert "node_id: server.node_id" in source
    assert "expected_active_id: expectedActiveId" in source
    assert "await renderRoute()" in source
    assert "setDefaultSelectionPending(button)" in source
    assert "setTimeout" not in source
    rows = JS[JS.index("function assignmentNode"):JS.index("function renderReadOnlyGeneration")]
    assert "options.directSelection && group && options.generation" in rows
    assert 'choose.setAttribute("aria-pressed", String(selected))' in rows
    assert 'choose.dataset.defaultSelection = group.group_id' in rows
    assert "readOnly: true" in JS
    assert "transportBadge(server)" in rows


def test_quarantine_badges_reason_streak_and_selection_guard():
    assert "server.enabled === false" in JS
    assert 'status === "disabled"' in JS
    assert 'status === "degraded"' in JS
    assert "server.bad_streak" in JS
    assert "server.good_streak" in JS
    assert "server.disabled_since" in JS
    assert "server.last_change_reason" in JS
    assert "2 плохих замера" in JS
    assert "вернётся после 2 хороших замеров <=250ms" in JS
    assert "2 bad >=400 ms/error отключают" in JS
    assert "2 good <=250 ms возвращают" in JS
    assert "последний node не отключается" in JS
    assert 'selected ? "Проблемный, резервный маршрут" : "Degraded"' in JS
    assert "quarantineBadges(server, selected, true)" in JS
    assert 'omitStreak ? null : makeBadge(streak, "neutral")' in JS
    assert "dom(\"small\", { text: `last tested: ${formatDate(server.last_tested)}` })" in JS
    assert "if (quarantineState(server).quarantined || state.selectionPending) return;" in JS
    assert 'button.dataset.selectionDisabled === "true"' in JS


def test_custom_dedicated_page_refreshes_list_and_group_catalog():
    page = JS[JS.index("async function renderCustom"):JS.index("function renderLatencyPanel")]
    assert 'customPayload = await api("/api/admin/custom")' in page
    assert 'payload = await api("/api/admin/groups")' in page
    assert "renderCustomUpstreams(state.customUpstreams, payload)" in page
    groups = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    assert "renderCustomUpstreams" not in groups
    assert "customImportForm" not in groups
    assert "createUnassignedPool(entries, groups, generation, selectedNodes, updateSelection, assignmentBar)" in groups
    assert JS.count('id: "custom-vless-link"') == 1
    assert JS.count('id: "custom-display-name"') == 1


def test_custom_import_secret_clearing_and_payload():
    source = JS[JS.index("function customImportForm"):JS.index("function renderCustomUpstreams")]
    assert 'dom("textarea"' in source
    assert 'type: "password"' not in source
    assert 'autocomplete: "off"' in source
    assert "const body = { vless: value }" in source
    assert "if (name) body.display_name = name" in source
    assert 'api("/api/admin/custom", { method: "POST", body })' in source
    assert 'vless.value = ""' in source
    assert 'displayName.value = ""' in source
    assert "await renderRoute()" in source
    assert "Runtime: Xray, не sing-box" in source
    assert "console." not in source
    assert "localStorage" not in source
    assert "sessionStorage" not in source


def test_custom_transport_address_edit_delete_and_no_connection_secrets():
    listing = JS[JS.index("function renderCustomUpstreams"):JS.index("async function renderCustom")]
    assert 'tcp: "TCP", xhttp: "xHTTP", grpc: "gRPC"' in JS
    assert "node.display_name" in listing
    assert "node.country_id" in listing
    assert 'typeof node.address === "string" ? node.address : ""' in listing
    assert 'className: "custom-node-address code"' in listing
    assert "transportBadge(node)" in listing
    assert "latencyBadge(node)" in listing
    assert "quarantineBadges(node, false)" in listing
    assert "customIsAssigned(node.node_id, payload)" in listing
    assert 'makeBadge(assigned ? "Assigned" : "Unassigned"' in listing
    assert "if (assigned)" in listing
    edit = JS[JS.index("function openCustomEditDialog"):JS.index("async function deleteCustomUpstream")]
    assert 'method: "PATCH"' in edit
    assert "display_name: displayName" in edit
    assert "country_id: countryId" in edit
    delete = JS[JS.index("async function deleteCustomUpstream"):JS.index("function customImportForm")]
    assert 'method: "DELETE"' in delete
    assert "typedConfirmation: node.display_name || node.node_id" in delete
    assert "customIsAssigned(node.node_id)" in delete
    assert "Custom upstream назначен группе" in JS
    for forbidden in ("node.host", "node.uuid", "node.pbk", "node.sid", "node.vless", "node.port"):
        assert forbidden not in JS


def test_latency_status_manual_refresh_and_fallback_refresh():
    source = JS[JS.index("function renderLatencyPanel"):JS.index("async function loadLatencyStatus")]
    for field in ("last_run_at", "last_run_status", "next_run_at", "in_progress", "generation_count", "node_count", "last_success_count", "active_target_count"):
        assert field in source
    assert "Обновить задержки" in source
    assert "один полный TCP pass" in source
    assert "90 секунд" in source
    assert 'api("/api/admin/latency/refresh"' in source
    assert "result.fallback_from_proxy === true" in source
    assert 'state.latencySettingsCache = await api("/api/admin/latency/settings")' in source
    assert "Settings и catalog обновлены" in source
    assert "await renderRoute()" in source
    assert "setTimeout" not in source


def test_latency_independent_intervals_conversion_bounds_and_no_legacy_payload():
    assert "function secondsToLatencyField" in JS
    assert "value % 3600 === 0" in JS
    assert 'unit: "hours"' in JS
    assert 'unit: "minutes"' in JS
    assert 'unit === "hours" ? 3600 : 60' in JS
    source = JS[JS.index("function renderLatencySettingsForm"):JS.index("async function loadLatencySettings")]
    for field in ("direct_interval_min_seconds", "direct_interval_max_seconds", "proxy_interval_min_seconds", "proxy_interval_max_seconds"):
        assert f"settings.{field}" in source
    assert "validRange([directIntervalMin, directIntervalMax], 300)" in source
    assert "validRange([proxyIntervalMin, proxyIntervalMax], 60)" in source
    assert "value <= 604800" in source
    assert "direct_interval_min_seconds: directIntervalMin" in source
    assert "proxy_interval_max_seconds: proxyIntervalMax" in source
    assert not re.search(r"(?<![A-Za-z_])interval_(?:min|max)_seconds", source)
    assert "Равные и reversed значения допускаются" in source
    assert "enabled: scheduler.checked" in source


def test_latency_proxy_secret_clear_validation_and_clear_proxy():
    source = JS[JS.index("function renderLatencySettingsForm"):JS.index("async function loadLatencySettings")]
    assert 'type: "password"' in source
    assert 'placeholder: "vless://…"' in source
    assert 'autocomplete: "off"' in source
    assert "if (proxyUrl && clearProxy.checked)" in source
    assert "clear_proxy: clearProxy.checked" in source
    assert "if (proxyUrl) body.proxy_url = proxyUrl" in source
    assert 'proxyInput.value = ""' in source
    assert "clearProxy.checked = false" in source
    assert "renderLatencySettingsForm(region, result)" in source
    assert "settings.proxy_url" not in source
    assert "console." not in source


def test_manual_route_switch_and_fallback_badges():
    route = JS[JS.index("async function updateLatencyRouteMode"):JS.index("function renderLatencySettingsForm")]
    assert "showConfirm" in route
    assert "withPending(button" in route
    assert "body: { route_mode: routeMode }" in route
    assert "body.proxy_url" not in route
    assert "clear_proxy:" not in route
    assert "setTimeout" not in route
    assert 'updateLatencyRouteMode(region, "proxy", reenable, settings.proxy?.scheme)' in JS
    assert 'updateLatencyRouteMode(region, "direct", direct)' in JS
    assert "`Снова использовать ${schemeLabel}`" in JS
    assert "Использовать Direct" in JS
    assert 'makeBadge(`Direct (после сбоя ${schemeLabel})`, "warning", "alert")' in JS
    assert "`${schemeLabel} недоступен, включён Direct`" in JS
    assert 'code === "proxy_preflight_failed"' in JS
    assert 'code === "proxy_circuit_failed"' in JS
    assert "Preflight fail: один direct pass" in JS
    assert "midpass/circuit: следующий run direct" in JS
    assert "Auto return нет" in JS
    assert "high latency не вызывает fallback" in JS
    assert "Metrics direct/proxy раздельны" in JS


def test_proxy_scheme_vless_only_labels_and_sidecar_state():
    assert "function proxySchemeLabel" in JS
    assert 'return "VLESS";' in JS
    assert "SOCKS5" not in JS
    assert "socks5" not in JS
    assert 'makeBadge(`Через ${schemeLabel}`, "info", "shield")' in JS
    assert 'makeBadge(`Direct (после сбоя ${schemeLabel})`, "warning", "alert")' in JS
    assert "function sidecarBadge(sidecar)" in JS
    assert 'sidecar.state === "running"' in JS
    assert 'sidecar.state === "stopped"' in JS
    assert 'makeBadge(`Sidecar: ${sidecar.state}`' in JS
    assert "sidecarBadge(settings.sidecar)" in JS
    assert "sidecarBadge(state.latencyStatus?.sidecar)" in JS
    assert "routeModeBadge(settings.route_mode, settings.fallback_active, settings.proxy?.scheme)" in JS
    assert "state.latencyStatus?.proxy?.scheme" in JS
    assert 'updateLatencyRouteMode(region, "proxy", reenable, settings.proxy?.scheme)' in JS
    assert "proxyErrorText(settings.last_proxy_error, settings.proxy?.scheme)" in JS
    assert 'placeholder: "vless://…"' in JS
    assert "`Снова использовать ${schemeLabel}`" in JS
    assert 'configured ? `${proxySchemeLabel(settings.proxy?.scheme)} configured` : "Прокси не настроен"' in JS
    assert "Новый proxy (VLESS)" in JS
    for forbidden in ("local_auth", "private_key", "settings.proxy_url", "settings.sidecar.uuid", "settings.sidecar.proxy_url"):
        assert forbidden not in JS


def test_latency_full_read_only_catalog_search_counts_and_compact_chips():
    source = JS[JS.index("function flattenLatencyServers"):JS.index("function activeExportJob")]
    assert 'catalog = await api("/api/admin/upstream")' in source
    assert "generation.unassigned" in source
    assert "read-only" in source
    assert "без pagination" in source
    assert "quarantineLegend()" in source
    assert 'id: "latency-server-search", type: "search"' in source
    assert 'id: "latency-group-filter"' in source
    assert "rows.filter((item)" in source
    assert "count.textContent = `${formatNumber(filtered.length)} из ${formatNumber(rows.length)}`" in source
    assert "Каталог серверов недоступен" in source
    assert "Нет серверов" in source
    assert "Ничего не найдено" in source
    assert "latencyServerOverview" in source
    assert 'attrs: { title: fullTag, "aria-label": fullTag, role: "group" }' in source
    assert 'typeof server.address === "string" ? server.address : ""' in source
    assert "dashboard-chip-address" in source
    assert "server.port" not in source
    assert "server.uuid" not in source
    assert "last_tested" not in source
    assert "server.default" not in source
    assert "setTimeout" not in source
    assert "setInterval" not in source
    assert re.search(r"grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)", CSS)
    assert re.search(r"flex-wrap:\s*wrap", CSS)
    compact = CSS[CSS.index(".dashboard-server-grid"):CSS.index(".modal {")]
    assert "text-overflow" not in compact
    assert "overflow-x" not in compact
    assert not re.search(r"font-size:\s*(?:[0-9]|1[01])px", compact)
    assert re.search(r"font-size:\s*12px", compact)
    assert re.search(r"overflow-wrap:\s*anywhere", compact)


def test_latency_page_owns_status_settings_and_catalog_once():
    page = JS[JS.index("async function renderLatency(version)"):JS.index("function dataTable")]
    assert 'id: "latency-panel"' in page
    assert 'id: "latency-settings-card"' in page
    assert "await loadLatencyStatus(version)" in page
    assert "await loadLatencySettings(settingsRegion, version)" in page
    assert "await loadLatencyServers(version)" in page
    assert JS.count('id: "latency-panel"') == 1
    assert JS.count('id: "latency-settings-card"') == 1
    assert JS.count('id: "latency-servers"') == 1
    assert JS.count('search.addEventListener("input", renderFiltered)') == 1
    assert JS.count('groupFilter.addEventListener("change", renderFiltered)') == 1


def test_backups_page_list_create_dates_size_and_no_settings_duplicate():
    page = JS[JS.index("async function renderBackups"):JS.index("async function renderSettings")]
    assert 'api("/api/admin/backups", { method: "POST", body: {} })' in page
    assert "await loadBackups(region)" in page
    assert 'id: "backups-list"' in page
    listing = JS[JS.index("async function loadBackups"):JS.index("async function renderBackups")]
    assert "formatDate(backup.created_at)" in listing
    assert "formatBytes(backup.size_bytes)" in listing
    assert "backup.backup_id" in listing
    settings = JS[JS.index("async function renderSettings"):JS.index("const routeRenderers")]
    assert "loadBackups" not in settings
    assert "loadLatencySettings" not in settings
    assert "createBackup" not in settings
    assert 'id: "settings-backups"' not in settings


def test_settings_system_and_only_sing_box_restart():
    source = JS[JS.index("async function renderSettings"):JS.index("const routeRenderers")]
    assert "versions.web" in source
    assert "versions.helper" in source
    assert "settings.socket_available" in source
    assert "settings.health_checks === false" in source
    assert 'service: "sota-sing-box", confirm: true' in source
    assert "Whitelist: только sing-box" in source
    assert "showConfirm" in source
    assert "withPending" in source
    assert "backups" not in source
    assert "latency-settings-card" not in source


def test_logout_button_invalidates_session_and_clears_sensitive_state():
    assert 'id="logout-view"' in HTML
    assert 'api("/api/logout", { method: "POST", body: {} })' in JS
    assert "clearDeviceAccessKeys();\n    state.csrfToken = null;\n    window.location.reload();" in JS


def test_accessibility_responsive_and_pending_basics():
    assert '<html lang="ru">' in HTML
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in HTML
    assert 'class="skip-link" href="#main-view"' in HTML
    assert 'aria-live="polite"' in HTML
    assert 'aria-label="Разделы панели"' in HTML
    assert 'aria-labelledby": titleId' in JS
    assert 'aria-describedby": descriptionId' in JS
    assert 'dom("dialog"' in JS
    assert 'dom("label"' in JS
    assert 'role: "switch"' in JS
    assert "withPending" in JS
    assert ":focus-visible" in CSS
    assert re.search(r"@media\s*\(prefers-reduced-motion:\s*reduce\)", CSS)
    assert re.search(r"@media\s*\(max-width:\s*680px\)", CSS)
    assert re.search(r"min-width:\s*360px", CSS)
    assert re.search(r"grid-template-columns:\s*repeat\(7,\s*minmax\(0,\s*1fr\)\)", CSS)


def test_broker_servers_page_loads_panels_clients_and_keys_without_tokens_or_exports():
    page = JS[JS.index("async function renderServers"):JS.index("const routeRenderers")]
    assert 'api("/api/admin/broker/servers")' not in page
    assert 'api("/api/admin/broker/clients")' in page
    assert 'api("/api/admin/groups")' in page
    assert "renderBrokerClients(clientList, groups)" in page
    assert "renderBrokerTokens" not in JS
    assert 'sectionHeading("Ключи из групп"' in page
    assert "openCreateBrokerServer" not in JS
    assert "Добавить панель" not in JS
    assert "Tokens и HTTPS exports" not in JS
    assert "HTTPS exports" not in JS
    assert "/api/admin/broker/tokens" not in JS
    assert "/api/broker/exports/" not in JS
    clients = JS[JS.index("function renderBrokerClients"):JS.index("async function renderServers")]
    assert "toggleBrokerKeys" in clients
    assert "Ключи VLESS" in clients
    assert "revoke.disabled = !enabled" in clients
    assert "keys.disabled = !enabled" in clients


def test_broker_client_create_update_attach_detach_and_typed_revoke():
    create = JS[JS.index("function openCreateBrokerClient"):JS.index("function openEditBrokerClient")]
    assert "server_id" not in create
    assert "broker-client-server" not in create
    assert "group_id: primary.value" in create
    assert "group_ids: groupIds" in create
    assert "traffic_limit_bytes: Number(quota.value)" in create
    assert "expiry_at: isoFromBrokerInput(expiry.value)" in create
    assert "limit_ip: Number(limitIp.value)" in create
    assert 'api("/api/admin/broker/clients", { method: "POST", body: bodyPayload })' in create
    edit = JS[JS.index("function openEditBrokerClient"):JS.index("function openBrokerAttachments")]
    assert "enabled: enabled.checked" in edit
    assert "bodyPayload.display_name = name.value.trim()" in edit
    assert 'method: "PATCH"' in edit
    attachments = JS[JS.index("function openBrokerAttachments"):JS.index("async function revokeBrokerClient")]
    assert "group_ids: groupIds" in attachments
    assert 'run("DELETE", detach)' in attachments
    assert "attachments" in attachments
    revoke = JS[JS.index("async function revokeBrokerClient"):JS.index("async function toggleBrokerKeys")]
    assert "typedConfirmation: client.display_name || client.client_id" in revoke
    assert "confirm: true" in revoke
    assert 'method: "POST", body: { confirm: true }' in revoke
    for forbidden in ("client.uuid", "client.subId", "client.vless"):
        assert forbidden not in JS


def test_broker_token_create_list_rotate_revoke_and_export_ui_are_absent():
    for removed in (
        "openCreateBrokerToken",
        "renderBrokerTokens",
        "rotateBrokerToken",
        "revokeBrokerToken",
        "brokerExportLinks",
        "showBrokerRawToken",
        "copyBrokerRawToken",
        "clearBrokerRawToken",
        "brokerRawToken",
        "brokerRawTokenExport",
        "broker-token-",
        "broker-raw-token",
        "/api/admin/broker/tokens",
        "/api/broker/exports/",
        "Authorization: Bearer",
        "Создать token",
        "Rotate token",
        "Revoke token",
    ):
        assert removed not in JS
    assert "Tokens" not in JS
    assert "HTTPS exports" not in JS


def test_broker_vless_keys_copy_remains_available_without_browser_storage():
    source = JS[JS.index("async function toggleBrokerKeys"):JS.index("function renderBrokerClients")]
    assert '/render`' in source
    assert "navigator.clipboard.writeText(text)" in source
    assert "VLESS ключи скопированы" in source
    assert JS.count("navigator.clipboard") >= 2
    assert "localStorage" not in JS
    assert "sessionStorage" not in JS
    assert "console." not in JS


def test_broker_responsive_cards_and_no_ordinary_subscription_clients():
    assert ".broker-grid" in CSS
    assert ".broker-form-grid" in CSS
    assert ".checkbox-grid" in CSS
    assert ".raw-token" not in CSS
    assert ".export-link" not in CSS
    assert ".broker-grid,.broker-form-grid,.checkbox-grid,.device-form" in CSS
    assert "Промежуточные панели создавать не нужно" in JS
    assert "renderSubscriptions" not in JS
    assert "/api/admin/subscriptions" not in JS
    assert "client_id" in JS


def test_device_panel_status_fields_and_secret_lifecycle():
    panel = JS[JS.index("function renderDevicePanel"):JS.index("async function runDeviceAction")]
    assert 'className: "device-access-key key-input"' in panel
    assert 'type: "password"' in panel
    assert 'autocomplete: "off"' in panel
    assert "Sota access key / Device ID" in panel
    assert "running" in panel
    assert "authenticated" in panel
    assert "connected" in panel
    assert "proxy:" in panel
    assert "server:" in panel
    assert "last_check: HTTP" in panel
    assert "latency_ms" in panel
    assert "lastCheck.stage" in panel
    assert "Активация HWID сама запускает остановленный контейнер; Connect выполняется отдельно." in panel
    assert "props: { value: state.preferredDeviceServers.get(group.group_id) || current.server || \"\" }" in panel
    assert "clearKey: true" in panel
    assert "options.accessInput.value = \"\";" in JS
    assert "function clearDeviceAccessKeys()" in JS
    assert "clearDeviceAccessKeys();\n  const meta = routeMeta[route];" in JS
    assert "clearDeviceAccessKeys();\n  state.csrfToken = null;" in JS
    assert "device.hwid" not in JS
    assert "local_auth" not in JS


def test_pool_export_import_download_and_delete_job():
    source = JS[JS.index("function exportStatusContent"):JS.index("function renderExportPanel")]
    assert "require_115" not in source
    assert "require115" not in source
    assert 'body: { job_id: job.id }' in source
    assert "Импортировать в общий пул" in source
    assert "result.generation_id || result.active_generation_id" in source
    assert "Скачать список ключей (ZIP)" in source
    assert "job.download_url" in source
    assert 'method: "DELETE"' in source
    assert "Удалить экспорт" in source


def test_generation_and_pool_delete_controls_have_typed_confirmation():
    generations = JS[JS.index("function renderGenerationControls"):JS.index("function autoToggle")]
    assert "Удалить staged generation" in generations
    assert "Удалить active generation и её группы" in generations
    assert "typedConfirmation: generation.generation_id" in generations
    assert "/api/admin/upstream/generations/" in generations
    pool = JS[JS.index("function createUnassignedPool"):JS.index("function renderActiveGroups")]
    assert "Удалить Sota pool" in pool
    assert 'typedConfirmation: "Sota pool"' in pool
    assert '"/api/admin/upstream/pool"' in pool


def test_groups_render_without_generation_and_pool_labels_include_node_tag():
    source = JS[JS.index("function renderGroupsPage"):JS.index("function updateCustomState")]
    assert 'else page.append(renderActiveGroups(payload, { generation_id: null, groups: [], selections: {} }))' in source
    pool = JS[JS.index("function createUnassignedPool"):JS.index("function renderActiveGroups")]
    assert "server.country_display_name || server.display_name" in JS


def test_group_nodes_can_be_unassigned_and_group_renamed():
    source = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    assert "Убрать из групп" in source
    assert "Переименовать группу" in source
    assert "node_ids: item.remaining" in source
    assert "method: \"PATCH\"" in source


def test_backup_download_import_and_delete_controls():
    source = JS[JS.index("async function loadBackups"):JS.index("async function renderSettings")]
    assert "Скачать выбранную" in source
    assert "/api/admin/backups/${encodeURIComponent(selectedId)}/download" in source
    assert "/api/admin/backups/import" in source
    assert "fileToBase64" in source
    assert "Удалить резервную копию" in source
    assert "не будут применены автоматически" in source


def test_broker_client_has_permanent_delete_action():
    source = JS[JS.index("async function deleteBrokerClient"):JS.index("async function toggleBrokerKeys")]
    assert "Удалить ключ безвозвратно" in source
    assert 'method: "DELETE", body: { confirm: true }' in source
    cards = JS[JS.index("function renderBrokerClients"):JS.index("async function renderServers")]
    assert "deleteBrokerClient(client, remove)" in cards


def test_group_sni_editor_uses_official_update_and_warns_about_old_keys():
    source = JS[JS.index("async function saveGroupSni"):JS.index("function openEditGroupDialog")]
    assert "/sni`" in source
    assert 'method: "PATCH"' in source
    assert "serverNames/dest/target" in source
    assert "Старые ключи придётся обновить" in source
    panel = JS[JS.index("const renderGroupPanel"):JS.index("if (groups.length) side.append(renderGroupTabs")]
    assert "SNI для новых ключей" in panel
    assert "saveGroupSni(group, sniInput, sniSave)" in panel


def test_device_start_stop_login_actions_do_not_auto_login_or_connect():
    panel = JS[JS.index("function renderDevicePanel"):JS.index("async function runDeviceAction")]
    assert 'start.addEventListener("click", () => run("start", start, {}, { success: "Container запущен без auto login/connect." }));' in panel
    assert 'stop.addEventListener("click", () => run("stop", stop, {}, { confirmTitle: "Остановить Sota device?"' in panel
    assert 'run("login", login, body, { clearKey: true' in panel
    assert "body.access_key = access.value.trim()" in panel
    start = panel[panel.index('start.addEventListener("click"'):panel.index('stop.addEventListener("click"')]
    assert 'run("login"' not in start
    assert 'run("connect"' not in start
    loader = JS[JS.index("async function runDeviceAction"):JS.index("function openCreateGroupDialog")]
    assert 'api(`/api/admin/devices/${encodeURIComponent(group.group_id)}/${action}`' in loader
    assert "withPending(button" in loader
    assert "await renderRoute()" in loader
    assert "setTimeout" not in loader


def test_device_exact_server_connect_disconnect_and_single_check_refresh():
    panel = JS[JS.index("function renderDevicePanel"):JS.index("async function runDeviceAction")]
    assert "function deviceCatalogEntries" in JS
    assert "server.tag || server.node_id" in JS
    assert "const allowed = new Set(entries.map((entry) => entry.tag));" in panel
    assert "if (!allowed.has(exactServer))" in panel
    assert "{ server: exactServer, confirm: true }" in panel
    assert "Сервер для Connect (точный tag)" in panel
    assert "Не меняет основной upstream группы" in panel
    assert 'run("disconnect", disconnect, {}, { confirmTitle: "Disconnect Sota device?"' in panel
    assert 'run("check", check, {}, { success: "Пинг обновлён; device.list перезагружен." }));' in panel
    groups = JS[JS.index("async function renderGroups"):JS.index("function customIsAssigned")]
    assert 'devicePayload = await api("/api/admin/devices")' in groups
    assert "state.devices = Array.isArray(devicePayload.devices)" in groups
    assert "renderDevicePanel(group, generation, state.devices.find" in JS
    assert JS.count('run("check", check') == 1


def test_group_create_device_defaults_optional_secret_and_server_preselection():
    form = JS[JS.index("function openCreateGroupDialog"):JS.index("async function updateGroup")]
    assert 'id: "new-group-create-device", type: "checkbox"' in form
    assert "props: { checked: true }" in form
    assert "create_device: createDevice.checked" in form
    assert "bodyPayload.country_id = country.value.trim()" in form
    assert "bodyPayload.access_key = access.value.trim()" in form
    assert 'id: "new-group-access-key", type: "password"' in form
    assert "createDevice.checked && exactServer && result.group?.group_id" in form
    assert "state.preferredDeviceServers.set(result.group.group_id, exactServer)" in form
    assert 'access.value = "";' in form
    assert "bodyPayload.server" not in form
    assert "без auto login/connect" in form
    assert "container создаётся без auto login/connect" in form.lower()
    assert "deviceLoginPath" in JS


def test_group_device_panel_is_collapsed_with_status_in_summary():
    panel = JS[JS.index("function renderDevicePanel"):JS.index("async function runDeviceAction")]
    assert 'dom("details", { className: "device-panel group-device"' in panel
    assert 'dom("summary", {}' in panel
    assert "HWID, access key, Connect и auto-stop." in panel
    assert panel.index('dom("summary", {}') < panel.index("device-form")
    assert "group-device-body" in panel
    assert ".group-device { padding:0; }" in CSS
    assert ".group-device-body" in CSS
    assert ".group-device[open]>summary>.group-device-heading>.icon" in CSS


def test_device_responsive_styles():
    assert ".device-panel" in CSS
    assert ".device-status" in CSS
    assert ".device-form" in CSS
    assert ".device-actions" in CSS
    assert ".device-check" in CSS
    assert ".device-form,.device-idle-form" in CSS


def test_dashboard_compact_device_cards_load_device_list_and_status():
    source = JS[JS.index("async function renderDashboard"):JS.index("function serverDisplayName")]
    assert 'devicePayload = await api("/api/admin/devices")' in source
    assert "renderDashboardDevices(devices, devicesError)" in source
    assert 'api("/api/admin/upstream")' not in source
    assert 'api("/api/admin/latency/refresh")' not in source
    cards = JS[JS.index("function renderDashboardDevices"):JS.index("async function renderDashboard")]
    assert "dashboard-device-card" in cards
    assert "device.running" in cards
    assert "connected" in cards
    assert "device.server" in cards
    assert "device.proxy" in cards
    assert "lastCheck.ok === true ? \"ok\" : \"error\"" in cards
    assert "lastCheck.http_status" in cards
    assert "lastCheck.latency_ms" in cards
    assert "lastCheck.stage" in cards
    assert "Включить/Выключить" in cards
    assert "Обновить пинг" in cards
    assert "device-access-key" not in cards
    assert "device-server" not in cards
    assert "renderLatencyPanel" not in cards
    assert ".dashboard-devices" in CSS
    assert ".dashboard-device-card" in CSS


def test_dashboard_connected_toggle_disconnects_then_stops_in_order():
    source = JS[JS.index("async function toggleDashboardDevice"):JS.index("async function checkDashboardDevice")]
    connected = source.index("device.connected === true")
    disconnect = source.index("/disconnect`")
    stop = source.index("/stop`")
    start = source.index("/start`")
    connect = source.index("/connect`")
    assert connected < disconnect < stop < start < connect
    assert '/disconnect`, { method: "POST", body: {} }' in source
    assert '/stop`, { method: "POST", body: {} }' in source
    assert "Device отключён и остановлен." in source
    assert "await renderRoute()" in source
    assert "withPending(button" in source


def test_dashboard_disconnected_toggle_starts_then_connects_saved_server_only():
    source = JS[JS.index("async function toggleDashboardDevice"):JS.index("async function checkDashboardDevice")]
    start = source.index("/start`")
    connect = source.index("/connect`")
    assert start < connect
    assert "body: { server: device.server, confirm: true }" in source
    assert "body.access_key" not in source
    assert "body.country_id" not in source
    assert "body.server" not in source.replace("device.server", "")
    assert "Device запущен и подключён к сохранённому server." in source
    assert "login" not in source[source.index("/start`"):source.index("/connect`")]


def test_dashboard_toggle_disabled_without_auth_or_saved_server_no_action():
    cards = JS[JS.index("function renderDashboardDevices"):JS.index("async function renderDashboard")]
    assert "const allowed = device.authenticated === true && Boolean(device.server)" in cards
    assert "toggle.disabled = !allowed" in cards
    assert "Сначала активируйте HWID и выберите сервер в Groups" in cards
    toggle = JS[JS.index("async function toggleDashboardDevice"):JS.index("async function checkDashboardDevice")]
    assert toggle.index("device.authenticated !== true || !device.server") < toggle.index("withPending")
    assert toggle.index("device.authenticated !== true || !device.server") < toggle.index('api(`/api/admin/devices/')
    assert "device.login" not in toggle


def test_dashboard_check_only_connected_once_and_updates_last_check():
    source = JS[JS.index("async function checkDashboardDevice"):JS.index("function renderDashboardDevices")]
    assert "device.connected !== true" in source
    assert source.index("device.connected !== true") < source.index("withPending")
    assert '/check`, { method: "POST", body: {} }' in source
    assert "last_check обновлён; device.list перезагружен." in source
    assert "await renderRoute()" in source
    assert "setTimeout" not in source
    assert "setInterval" not in source
    assert "/api/admin/latency/refresh" not in source
    cards = JS[JS.index("function renderDashboardDevices"):JS.index("async function renderDashboard")]
    assert "check.disabled = !connected" in cards
    assert "Ping доступен только при connected" in cards
    assert JS.count('check.addEventListener("click", () => checkDashboardDevice') == 1


def test_device_idle_default_mapping_checked_15_minutes_and_payload():
    panel = JS[JS.index("function renderDevicePanel"):JS.index("async function runDeviceAction")]
    assert 'id: `device-idle-enabled-${group.group_id}`, type: "checkbox"' in panel
    assert "current.auto_stop !== false" in panel
    assert "idleMinutesFromSeconds(current.idle_seconds) || 15" in panel
    assert "Останавливать при неактивности" in panel
    assert "minutes (0=выключено, 1–10080)" in panel
    save = JS[JS.index("async function saveDeviceIdle"):JS.index("function renderDevicePanel")]
    assert "idleSecondsFromMinutes(minutes)" in save
    assert "auto_stop: enabled" in save
    assert "idle_seconds: enabled ? idleSecondsFromMinutes(minutes) : 0" in save
    assert "auto_stop: enabled, idle_seconds: enabled ? idleSecondsFromMinutes(minutes) : 0" in save
    assert '/idle`, {' in save
    assert "withPending(button" in save
    assert "await renderRoute()" in save
    assert "Running state сразу не меняется; HWID сохраняется." in panel
    assert "setTimeout" not in save
    assert "setInterval" not in save


def test_device_idle_checkbox_off_payload_and_conversion_bounds():
    save = JS[JS.index("async function saveDeviceIdle"):JS.index("function renderDevicePanel")]
    assert "const enabled = enabledInput.checked" in save
    assert "enabled ? idleSecondsFromMinutes(minutes) : 0" in save
    assert "minutes < 1 || minutes > 10080" in save
    assert "Number.isInteger(minutes)" in save
    assert "minutes от 1 до 10080" in save
    assert "function idleMinutesFromSeconds" in JS
    assert "Math.round(value / 60)" in JS
    assert "function idleSecondsFromMinutes" in JS
    assert "Math.round(Number(minutes) * 60)" in JS
    assert "/start`" not in save
    assert "/stop`" not in save
    assert "/check`" not in save


def test_dashboard_auto_stop_status_uses_sanitized_fields_only():
    cards = JS[JS.index("function renderDashboardDevices"):JS.index("async function renderDashboard")]
    assert "device.auto_stop === true" in cards
    assert "idleMinutesFromSeconds(device.idle_seconds) || 15" in cards
    assert 'Auto-stop' in cards
    assert ': "off"' in cards
    assert "last_activity" not in cards
    assert "device.access_key" not in cards
    assert "device.hwid" not in cards
    assert ".device-idle-form" in CSS
    assert ".device-idle-form,.pool-filters { grid-template-columns:1fr; }" in CSS


def test_unassigned_pool_unifies_nodes_without_autogroups_and_duplicates():
    pool = JS[JS.index("function createUnassignedPool"):JS.index("function renderActiveGroups")]
    assert "function createUnassignedPool" in pool
    assert "assignedGroup: null" in JS
    assert "assignedGroup: group" in JS
    assert "без автогрупп" in pool
    assert "Unassigned pool" in pool
    assert "entry.assignedGroup" in pool
    assert "options.assignedGroup" in JS
    assert 'makeBadge("Unassigned", "neutral")' in JS
    assert "Nodes этой группы находятся в unified pool." in JS
    active = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    assert "createUnassignedPool(entries, groups, generation, selectedNodes, updateSelection, assignmentBar)" in active
    assert "dom(\"details\", { className: \"group-nodes\"" not in active


def test_unassigned_pool_search_country_address_latency_status_custom_filters():
    pool = JS[JS.index("function createUnassignedPool"):JS.index("function renderActiveGroups")]
    for element_id in (
        "unassigned-search",
        "unassigned-country",
        "unassigned-latency",
        "unassigned-status",
        "unassigned-custom",
    ):
        assert f'id: "{element_id}"' in pool
    assert "Search node/country/address" in pool
    assert "server.address" in JS
    assert "function poolLatencyMatches" in JS
    assert 'filter === "no-data"' in JS
    assert 'filter === "good"' in JS
    assert 'filter === "medium"' in JS
    assert 'filter === "bad"' in JS
    assert "value <= 250" in JS
    assert "value > 250 && value < 400" in JS
    assert "value >= 400" in JS
    assert 'custom.value === "custom" ? entry.server.custom === true' in pool
    assert 'status.value === "error"' in pool
    assert "const free = filtered.filter((entry) => !entry.assignedGroup);" in pool
    assert "const assigned = filtered.filter((entry) => entry.assignedGroup);" in pool
    assert 'countryBlocks(free, true)' in pool
    assert 'countryBlocks(assigned, false)' in pool
    assert 'className: "pool-assigned"' in pool
    assert "Уже выбрано в группах" in pool
    assert "Свободных узлов нет" in pool
    assert ".pool-assigned" in CSS
    assert ".pool-free-empty" in CSS


def test_unassigned_pool_country_blocks_select_visible_and_sticky_assignment():
    pool = JS[JS.index("function createUnassignedPool"):JS.index("function renderActiveGroups")]
    assert 'className: "pool-country", props: { open }' in pool
    assert "selectVisible.disabled = free.length === 0;" in pool
    assert "if (entry.server.node_id && !entry.assignedGroup) selectedNodes.add(entry.server.node_id);" in pool
    assert "Выбрать текущую страну" in pool
    assert "Выбрать все видимые" in pool
    assert "Снять выбор" in pool
    assert "selectedNodes.add(entry.server.node_id)" in pool
    assert "selectedNodes.clear()" in pool
    assert "poolCount.textContent" in pool
    assert "assignmentBar" in pool
    assert "assignment-sticky" in JS
    assert "selectionCount.textContent = `Выбрано: ${selectedNodes.size}`" in JS
    assert 'id: "assignment-target"' in JS
    assert ".assignment-sticky { position:sticky;" in CSS
    assert ".pool-filters" in CSS
    assert ".pool-country" in CSS


def test_unassigned_pool_empty_and_408_states():
    pool = JS[JS.index("function createUnassignedPool"):JS.index("function renderActiveGroups")]
    assert "Unassigned pool пуст" in pool
    assert "После import новые nodes появятся здесь без автогрупп." in pool
    assert "Ничего не найдено" in pool
    assert "Новых запросов нет" in pool
    assert 'response.status === 408' in JS
    assert "Каталог не получен (408)" in JS
    assert "автоматического retry нет" in JS


def test_groups_page_puts_group_settings_and_pool_in_two_columns():
    active = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    assert 'className: "groups-layout"' in active
    assert 'className: "groups-side"' in active
    assert 'className: "groups-main"' in active
    assert 'side.append(renderGroupTabs(groups, renderGroupPanel, "Upstream-группы"))' in active
    assert "main.append(createUnassignedPool(" in active
    assert "container.append(side, main)" in active
    assert re.search(r"\.groups-layout\s*\{\s*display:grid;\s*grid-template-columns:minmax\(330px,\.85fr\) minmax\(0,1\.15fr\);", CSS)
    assert ".groups-layout { grid-template-columns:1fr; }" in CSS
    assert ".groups-side,.groups-main { display:grid;" in CSS


def test_groups_page_collapses_export_job_and_auto_rules_by_default():
    page = JS[JS.index("function renderGroupsPage"):JS.index("function updateCustomState")]
    assert 'className: "section-collapse", props: { open: Boolean(activeExportJob()) }' in page
    assert 'attrs: { id: "export-panel" }' in page
    assert 'className: "notice-details"' in page
    assert "Пороги Auto и quarantine" in page
    assert "2 bad passes: >= 400 ms" in page
    assert re.search(r"\.section-collapse\s*\{\s*overflow:hidden;", CSS)
    assert ".notice-details>summary" in CSS


def test_group_card_moves_port_and_node_count_into_heading_badges():
    active = JS[JS.index("function renderActiveGroups"):JS.index("function renderGroupsPage")]
    panel = active[active.index("const renderGroupPanel"):active.index("if (groups.length)")]
    assert 'className: "card group-card compact"' in panel
    assert 'className: "group-heading-meta"' in panel
    assert "makeBadge(`Port " in panel
    assert "makeBadge(`Nodes " in panel
    assert 'dom("dt", { text: "Public port" })' not in panel
    assert 'dom("dt", { text: "Nodes" })' not in panel
    assert ".compact input,.compact select { min-height:34px;" in CSS
    assert ".group-heading-meta" in CSS


def test_servers_renamed_keys_and_no_socks_text_anywhere():
    assert 'data-route="servers"' in HTML
    assert "Ключи для панелей" in HTML
    assert "Ключи" in HTML
    assert 'title: "Ключи для панелей"' in JS
    assert "SOCKS5" not in JS
    assert "socks5" not in JS
    assert 'placeholder: "vless://…"' in JS
    assert 'return "VLESS";' in JS
