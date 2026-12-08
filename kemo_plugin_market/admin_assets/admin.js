(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const meta = document.querySelector('meta[name="csrf-token"]');
  const App = {
    csrf: meta ? meta.content : "",
    revision: 0,
    page: "overview",
    packages: [],
    overview: null,
    settings: null,
    preview: null,
    confirm: null,
    lastFocus: null,
    authenticated: false,
  };

  const statusLabels = {
    published: "已发布",
    pending: "待发布",
    unlisted: "已下架",
    error: "异常",
    missing: "文件缺失",
    unregistered: "未登记",
  };
  const pageNames = {
    overview: "概览",
    packages: "插件包",
    upload: "上传插件",
    config: "市场配置",
    release: "发布与校验",
    logs: "运行日志",
  };

  class ApiError extends Error {
    constructor(code, message, status) {
      super(message);
      this.code = code;
      this.status = status;
    }
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function formatBytes(value) {
    const n = Number(value || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  function formatTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString("zh-CN", { hour12: false });
  }

  function initial(name, id) {
    const text = String(name || id || "PK").trim();
    return text.slice(0, 2).toUpperCase();
  }

  let toastTimer = 0;
  function toast(text) {
    const el = $("#toast");
    el.textContent = text;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2400);
  }

  async function api(path, options = {}) {
    const {
      method = "GET",
      json,
      raw,
      query,
      revision = true,
      headers = {},
    } = options;
    let url = path;
    if (query) {
      const params = new URLSearchParams();
      Object.entries(query).forEach(([key, value]) => {
        if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
      });
      const text = params.toString();
      if (text) url += (url.includes("?") ? "&" : "?") + text;
    }
    const init = {
      method,
      credentials: "same-origin",
      headers: { "X-CSRF-Token": App.csrf, ...headers },
    };
    if (revision && method !== "GET" && App.revision) {
      init.headers["X-Market-Revision"] = String(App.revision);
    }
    if (json !== undefined) {
      init.body = JSON.stringify(json);
      init.headers["Content-Type"] = "application/json";
    } else if (raw !== undefined) {
      init.body = raw;
      init.headers["Content-Type"] = "application/zip";
    }
    let response;
    try {
      response = await fetch(url, init);
    } catch (error) {
      throw new ApiError("network_error", "无法连接管理服务", 0);
    }
    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }
    if (!response.ok || !(payload && payload.ok)) {
      const info = (payload && payload.error) || {
        code: `http_${response.status}`,
        message: response.status === 401 ? "请先登录管理端" : "请求失败",
      };
      if (response.status === 401) showLogin();
      throw new ApiError(info.code, info.message, response.status);
    }
    if (payload.revision != null) {
      App.revision = payload.revision;
      updateRevision();
    }
    return payload.data;
  }

  function updateRevision() {
    $("#sideRevision").textContent = `revision ${App.revision || "-"}`;
  }

  function showLogin() {
    App.authenticated = false;
    $("#loginBackdrop").classList.add("open");
    $("#sessionBadge").innerHTML = '<span class="dot"></span>未登录';
    $("#logoutBtn").hidden = true;
    setTimeout(() => $("#loginToken").focus(), 60);
  }

  function showAuthenticated() {
    App.authenticated = true;
    $("#loginBackdrop").classList.remove("open");
    $("#loginError").hidden = true;
    $("#sessionBadge").innerHTML = '<span class="dot"></span>已登录';
    $("#logoutBtn").hidden = false;
  }

  async function login() {
    const token = $("#loginToken").value.trim();
    const error = $("#loginError");
    error.hidden = true;
    if (!token) {
      error.textContent = "请输入管理令牌";
      error.hidden = false;
      return;
    }
    const button = $("#loginBtn");
    button.disabled = true;
    button.textContent = "登录中…";
    try {
      await api("/admin/api/login", { method: "POST", json: { token }, revision: false });
      $("#loginToken").value = "";
      showAuthenticated();
      await loadOverview();
      if (App.page !== "overview") await loadPage(App.page);
      toast("已登录");
    } catch (exc) {
      error.textContent = exc.message || "登录失败";
      error.hidden = false;
    } finally {
      button.disabled = false;
      button.textContent = "登录";
    }
  }

  async function logout() {
    try {
      await api("/admin/api/logout", { method: "POST", json: {}, revision: false });
    } catch (exc) {
      if (exc.status !== 401) toast(exc.message);
    }
    App.revision = 0;
    updateRevision();
    showLogin();
  }

  function showPage(name, { load = true } = {}) {
    App.page = name;
    $$(".page").forEach((el) => { el.hidden = el.id !== `page-${name}`; });
    $$(".nav-item").forEach((el) => el.classList.toggle("active", el.dataset.page === name));
    $("#crumb").textContent = pageNames[name] || name;
    $("#sidebar").classList.remove("open");
    document.title = `${pageNames[name] || name} · Kemo Plugin Market`;
    window.scrollTo({ top: 0 });
    if (load) loadPage(name);
  }

  async function loadPage(name) {
    if (!App.authenticated) {
      showLogin();
      return;
    }
    if (name === "overview") return loadOverview();
    if (name === "packages") return loadPackages();
    if (name === "config") return loadSettings();
    if (name === "logs") return loadLogs();
    if (name === "release") return loadRelease();
    return undefined;
  }

  async function loadOverview() {
    const data = await api("/admin/api/overview");
    App.overview = data;
    App.revision = data.revision;
    updateRevision();
    renderOverview(data);
    showAuthenticated();
  }

  function renderOverview(data) {
    const counts = data.counts || {};
    $("#statPublished").textContent = counts.published ?? 0;
    $("#statPublishedNote").textContent = `共 ${counts.total ?? 0} 个已登记包`;
    $("#statPending").textContent = counts.pending ?? 0;
    const problem = (counts.error || 0) + (counts.unlisted || 0) + (counts.missing || 0) + (counts.unregistered || 0);
    $("#statProblem").textContent = problem;
    $("#statProblemNote").textContent = `异常 ${counts.error || 0} · 下架 ${counts.unlisted || 0} · 缺失 ${counts.missing || 0}`;
    const last = data.last_build;
    $("#statBuild").textContent = last ? formatTime(last.at) : "尚未构建";
    $("#statBuild").classList.toggle("stat-text", true);
    $("#statBuildNote").textContent = last ? `${last.entries} 个条目 · ${formatBytes(last.size)}` : "尚未构建";
    $("#overviewBaseUrl").textContent = data.base_url || "—";
    $("#indexStateText").textContent = data.index && data.index.exists
      ? `${data.index.entries} 个条目 · ${formatBytes(data.index.size)}${data.index.error ? ` · ${data.index.error}` : ""}`
      : "index.json 尚不存在";
    $("#indexBadge").textContent = data.index && data.index.exists ? "index.json · 已生成" : "index.json · 未生成";
    $("#overviewLastBuild").textContent = last
      ? `${formatTime(last.at)} · 新增 ${last.added.length} / 更新 ${last.updated.length} / 移除 ${last.removed.length}`
      : "尚未构建";
    $("#navCount").textContent = counts.total ?? 0;
    $("#sideIndexUrl").textContent = data.index_url || "-";

    const rows = data.recent || [];
    $("#overviewRows").innerHTML = rows.map((item) => `
      <tr>
        <td><div class="pkg"><div class="avatar">${escapeHtml(initial(item.name, item.id))}</div><div><b>${escapeHtml(item.name)}</b><small>${escapeHtml(item.id || item.filename)}</small></div></div></td>
        <td class="mono">${escapeHtml(item.version || "—")}</td>
        <td><span class="badge ${item.status === "published" ? "solid" : ""}"><span class="dot"></span>${escapeHtml(statusLabels[item.status] || item.status)}</span></td>
        <td class="mono">${formatBytes(item.size)}</td>
        <td><div class="row-actions"><button class="btn ghost small" data-open-package="${escapeHtml(item.filename)}">详情</button></div></td>
      </tr>`).join("") || '<tr><td colspan="5"><div class="empty"><b>还没有插件包</b>从「上传插件」开始。</div></td></tr>';

    $$("[data-open-package]").forEach((btn) => {
      btn.onclick = () => openDrawer(btn.dataset.openPackage);
    });
  }

  async function loadPackages() {
    const data = await api("/admin/api/packages");
    App.packages = data.packages || [];
    if (data.index) {
      $("#indexStateText").textContent = data.index.exists
        ? `${data.index.entries} 个条目 · ${formatBytes(data.index.size)}`
        : "index.json 尚不存在";
    }
    renderPackages();
    $("#navCount").textContent = App.packages.length;
  }

  function renderPackages() {
    const q = $("#packageSearch").value.trim().toLowerCase();
    const category = $("#categoryFilter").value;
    const status = $("#statusFilter").value;
    const filtered = App.packages.filter((item) => {
      if (category && item.category !== category) return false;
      if (status && item.status !== status) return false;
      if (!q) return true;
      return [item.name, item.id, item.author, item.filename].join(" ").toLowerCase().includes(q);
    });
    $("#packageRows").innerHTML = filtered.map((item) => `
      <tr>
        <td><div class="pkg"><div class="avatar">${escapeHtml(initial(item.name, item.id))}</div><div><b>${escapeHtml(item.name)}</b><small>${escapeHtml(item.id || item.filename)}</small></div></div></td>
        <td class="mono">${escapeHtml(item.version || "—")}</td>
        <td><span class="badge outline">${escapeHtml(item.category || "—")}</span></td>
        <td class="mono">${formatBytes(item.size)}</td>
        <td class="mono">${formatTime(item.added_at || item.mtime)}</td>
        <td><span class="badge ${item.status === "published" ? "solid" : ""}"><span class="dot"></span>${escapeHtml(statusLabels[item.status] || item.status)}</span></td>
        <td><div class="row-actions"><button class="btn ghost small" data-open-package="${escapeHtml(item.filename)}">详情</button></div></td>
      </tr>`).join("") || '<tr><td colspan="7"><div class="empty"><b>没有匹配的插件</b>调整搜索词或筛选条件后重试。</div></td></tr>';
    $("#resultCount").textContent = `显示 ${filtered.length} 个插件包`;
    $$("[data-open-package]").forEach((btn) => {
      btn.onclick = () => openDrawer(btn.dataset.openPackage);
    });
  }

  function findPackage(filename) {
    return App.packages.find((item) => item.filename === filename);
  }

  async function openDrawer(filename) {
    let item = findPackage(filename);
    if (!item) {
      try {
        await loadPackages();
        item = findPackage(filename);
      } catch (exc) {
        toast(exc.message);
        return;
      }
    }
    if (!item) return;
    App.lastFocus = document.activeElement;
    $("#drawerAvatar").textContent = initial(item.name, item.id);
    $("#drawerTitle").textContent = item.name || item.filename;
    const badgeClass = item.status === "published" ? "badge solid" : "badge";
    let actions = "";
    if (item.status === "published" || item.status === "pending") {
      actions += '<button class="btn small" data-package-action="unlist">下架</button>';
    }
    if (item.status === "unlisted") {
      actions += '<button class="btn small" data-package-action="restore">恢复上架</button>';
      actions += `<button class="btn danger small" data-package-action="delete" ${item.in_index ? "disabled" : ""}>删除 ZIP</button>`;
    }
    const warning = item.status === "unlisted" && item.in_index
      ? "索引仍包含此包：请先在「发布与校验」重建索引，确认下架生效后才能删除。"
      : "";
    $("#drawerBody").innerHTML = `
      <div class="cover"><b>${escapeHtml(item.name || item.filename)}</b></div>
      <p class="muted">${escapeHtml(item.summary || "该插件包没有填写说明。")}</p>
      <div class="tag-list">
        <span class="${badgeClass}"><span class="dot"></span>${escapeHtml(statusLabels[item.status] || item.status)}</span>
        ${item.capabilities.map((cap) => `<span class="badge outline">${escapeHtml(cap)}</span>`).join("")}
        <span class="badge outline">${escapeHtml(item.category || "—")}</span>
      </div>
      ${item.error ? `<div class="detail-warning">${escapeHtml(item.error)}</div>` : ""}
      ${warning ? `<div class="detail-warning">${escapeHtml(warning)}</div>` : ""}
      <dl class="kv">
        <dt>文件名</dt><dd class="mono">${escapeHtml(item.filename)}</dd>
        <dt>插件 ID</dt><dd class="mono">${escapeHtml(item.id || "—")}</dd>
        <dt>当前版本</dt><dd class="mono">${escapeHtml(item.version || "—")}</dd>
        <dt>兼容范围</dt><dd class="mono">${escapeHtml(item.compatibility || "—")}</dd>
        <dt>开发者</dt><dd>${escapeHtml(item.author || "—")}</dd>
        <dt>文件大小</dt><dd class="mono">${formatBytes(item.size)}</dd>
        <dt>SHA-256</dt><dd class="mono">${escapeHtml(item.sha256 || "—")}</dd>
        <dt>安装时间</dt><dd class="mono">${formatTime(item.added_at)}</dd>
        <dt>索引状态</dt><dd>${item.in_index ? "索引中存在" : "索引中不存在"}</dd>
        <dt>下载地址</dt><dd class="mono">${escapeHtml(item.url)}</dd>
      </dl>
      <div class="section"><h3>危险操作</h3><p>下架保留 ZIP，重新构建后生效。已发布包必须先下架并重建索引，才能删除。</p><div class="detail-actions">${actions || '<span class="help">当前状态没有可执行操作</span>'}</div></div>`;
    $("#drawer").classList.add("open");
    $("#drawerBackdrop").style.display = "block";
    $("#closeDrawer").focus();
    $$("[data-package-action]", $("#drawerBody")).forEach((button) => {
      button.onclick = () => handlePackageAction(button.dataset.packageAction, item);
    });
  }

  function closeDrawer() {
    $("#drawer").classList.remove("open");
    $("#drawerBackdrop").style.display = "none";
    if (App.lastFocus) App.lastFocus.focus();
  }

  function handlePackageAction(action, item) {
    if (action === "unlist") {
      openConfirm({
        title: "下架插件",
        body: `将把 <b>${escapeHtml(item.name)} ${escapeHtml(item.version)}</b> 移出公网索引，本地 ZIP 保留。下架后必须在「发布与校验」重新构建索引才会生效。`,
        confirmText: "确认下架",
        successToast: "已下架，重新构建索引后生效",
        run: () => api(`/admin/api/packages/${encodeURIComponent(item.filename)}/unlist`, {
          method: "POST", json: { revision: App.revision },
        }),
      });
    } else if (action === "restore") {
      openConfirm({
        title: "恢复上架",
        body: `将把 <b>${escapeHtml(item.name)} ${escapeHtml(item.version)}</b> 恢复为待发布状态。需要重新构建索引后才会进入公网。`,
        confirmText: "确认恢复",
        successToast: "已恢复，重新构建索引后生效",
        run: () => api(`/admin/api/packages/${encodeURIComponent(item.filename)}/list`, {
          method: "POST", json: { revision: App.revision },
        }),
      });
    } else if (action === "delete") {
      openConfirm({
        title: "删除插件包",
        body: `将删除 <b>${escapeHtml(item.filename)}</b> 的 ZIP 文件。此操作不可撤销。`,
        confirmText: "确认删除",
        successToast: "插件包已删除",
        run: () => api(`/admin/api/packages/${encodeURIComponent(item.filename)}`, {
          method: "DELETE", json: { revision: App.revision },
        }),
      });
    }
  }

  function openConfirm({ title, body, confirmText, successToast, run }) {
    App.lastFocus = document.activeElement;
    $("#modalTitle").textContent = title;
    $("#modalBody").innerHTML = body;
    $("#confirmModal").textContent = confirmText || "确认";
    $("#modalError").hidden = true;
    $("#modalBackdrop").classList.add("open");
    $("#cancelModal").focus();
    App.confirm = async () => {
      await run();
      if (successToast) toast(successToast);
    };
  }

  function closeModal() {
    $("#modalBackdrop").classList.remove("open");
    App.confirm = null;
    if (App.lastFocus) App.lastFocus.focus();
  }

  async function confirmModal() {
    if (!App.confirm) return;
    const button = $("#confirmModal");
    const errorBox = $("#modalError");
    errorBox.hidden = true;
    button.disabled = true;
    const oldText = button.textContent;
    button.textContent = "处理中…";
    try {
      await App.confirm();
      closeModal();
      closeDrawer();
      await loadPackages();
      await loadOverview();
    } catch (exc) {
      errorBox.textContent = exc.message || "操作失败";
      errorBox.hidden = false;
    } finally {
      button.disabled = false;
      button.textContent = oldText;
    }
  }

  async function loadSettings() {
    const data = await api("/admin/api/settings");
    App.settings = data;
    App.revision = data.revision;
    updateRevision();
    $("#baseUrl").value = data.base_url || "";
    $("#packagesDir").value = data.packages_dir || "packages";
    $("#configIndexUrl").value = data.index_url || "";
    $("#sideIndexUrl").textContent = data.index_url || "-";
    $("#overrides").value = Object.keys(data.overrides || {}).length
      ? JSON.stringify(data.overrides, null, 2)
      : "";
    $("#configError").hidden = true;
  }

  async function saveSettings() {
    const errorBox = $("#configError");
    errorBox.hidden = true;
    let overrides = {};
    const text = $("#overrides").value.trim();
    if (text) {
      try {
        overrides = JSON.parse(text);
      } catch (exc) {
        $("#configErrorText").textContent = `overrides 不是合法 JSON：${exc.message}`;
        errorBox.hidden = false;
        return;
      }
    }
    try {
      const data = await api("/admin/api/settings", {
        method: "PUT",
        json: {
          base_url: $("#baseUrl").value.trim(),
          packages_dir: $("#packagesDir").value.trim(),
          overrides,
          revision: App.revision,
        },
      });
      App.settings = data;
      App.revision = data.revision;
      updateRevision();
      toast("配置已保存，重新构建索引后生效");
      await loadOverview();
    } catch (exc) {
      $("#configErrorText").textContent = exc.message || "保存失败";
      errorBox.hidden = false;
    }
  }

  async function loadRelease() {
    const data = await api("/admin/api/overview");
    App.overview = data;
    App.revision = data.revision;
    updateRevision();
    const counts = data.counts || {};
    $("#releaseNotice").textContent = `已发布 ${counts.published || 0} 个，待发布 ${counts.pending || 0} 个，异常 ${counts.error || 0} 个，下架 ${counts.unlisted || 0} 个。构建失败不会替换当前索引。`;
    if (!$("#verifyUrl").value) $("#verifyUrl").value = data.index_url || "";
    if (data.last_build) renderBuildResult(data.last_build, true);
  }

  function renderBuildResult(data, isLast = false) {
    $("#buildBadge").textContent = isLast ? "最近一次" : "本次结果";
    if (!data) {
      $("#buildResult").innerHTML = '<div class="empty"><b>尚未执行构建</b>点击「构建并发布」后显示结果。</div>';
      return;
    }
    const added = data.added || [];
    const updated = data.updated || [];
    const removed = data.removed || [];
    const warnings = data.warnings || [];
    $("#buildResult").innerHTML = `
      <dl class="kv">
        <dt>条目数</dt><dd class="mono">${data.entries ?? "—"}</dd>
        <dt>索引大小</dt><dd class="mono">${formatBytes(data.size)}</dd>
        <dt>时间</dt><dd class="mono">${formatTime(data.at)}</dd>
        <dt>新增</dt><dd>${added.length} 个${added.length ? ` · <span class="mono">${escapeHtml(added.join(", "))}</span>` : ""}</dd>
        <dt>更新</dt><dd>${updated.length} 个${updated.length ? ` · <span class="mono">${escapeHtml(updated.join(", "))}</span>` : ""}</dd>
        <dt>移除</dt><dd>${removed.length} 个${removed.length ? ` · <span class="mono">${escapeHtml(removed.join(", "))}</span>` : ""}</dd>
      </dl>
      ${warnings.length ? `<div class="notice notice-bottom"><span>ⓘ</span><div><strong>非阻断提示</strong><br>${warnings.map((w) => escapeHtml(w)).join("<br>")}</div></div>` : '<div class="notice notice-bottom"><span>✓</span><div>没有重复 ID / 版本，索引小于 2 MiB。</div></div>'}`;
  }

  async function buildIndex() {
    openConfirm({
      title: "构建并发布索引",
      body: "将只构建已上架且摘要有效的插件包。构建成功后原子替换 index.json；失败不会替换旧索引。",
      confirmText: "构建并发布",
      successToast: "索引已构建并原子发布",
      run: async () => {
        const data = await api("/admin/api/build", { method: "POST", json: { revision: App.revision } });
        renderBuildResult(data, false);
        toast(`索引已发布：${data.entries} 个条目`);
      },
    });
  }

  async function verifySource() {
    const box = $("#verifyResult");
    const button = $("#verifyBtn");
    box.hidden = false;
    box.innerHTML = '<div class="result-line"><span class="spinner"></span>正在校验…</div>';
    button.disabled = true;
    try {
      const data = await api("/admin/api/verify", {
        method: "POST",
        json: { url: $("#verifyUrl").value.trim() },
      });
      box.innerHTML = data.lines.map((line) => `<div class="result-line ${data.ok ? "good" : "bad"}">${escapeHtml(line)}</div>`).join("");
      toast(data.ok ? `校验通过：${data.entries} 个条目` : `校验失败：${data.failures} 个条目`);
    } catch (exc) {
      box.innerHTML = `<div class="result-line bad">${escapeHtml(exc.message || "校验失败")}</div>`;
    } finally {
      button.disabled = false;
    }
  }

  let logTimer = 0;
  async function loadLogs() {
    const data = await api("/admin/api/logs", {
      query: {
        level: $("#logLevel").value,
        q: $("#logSearch").value.trim(),
        limit: 100,
      },
    });
    renderLogs(data.logs || []);
  }

  function renderLogs(rows) {
    $("#logList").innerHTML = rows.map((row) => `
      <div class="log-row"><time>${escapeHtml(formatTime(row.time))}</time><span class="level">${escapeHtml(row.level || "INFO")}</span><span class="message">${escapeHtml(row.message || "")}</span></div>
    `).join("") || '<div class="empty"><b>没有日志</b>上传、构建、校验与下架操作会记录在这里。</div>';
    $("#logCount").textContent = `显示 ${rows.length} 条日志`;
  }

  async function previewUpload(file) {
    const errorBox = $("#uploadError");
    errorBox.hidden = true;
    $("#uploadResult").hidden = true;
    App.preview = null;
    $("#uploadFilename").value = file.name;
    if (!file.name.toLowerCase().endsWith(".zip")) {
      $("#uploadErrorText").textContent = "只接受 .zip 文件";
      errorBox.hidden = false;
      return;
    }
    const dropZone = $("#dropZone");
    dropZone.classList.add("busy");
    try {
      const data = await api(`/admin/api/uploads/preview?filename=${encodeURIComponent(file.name)}`, {
        method: "POST",
        raw: file,
        revision: false,
      });
      App.preview = data;
      $("#uploadResultText").textContent = `${data.name} v${data.version} · ${formatBytes(data.size)} · ${data.file_count} 个文件 · SHA-256 ${data.sha256.slice(0, 16)}…`;
      $("#uploadResult").hidden = false;
    } catch (exc) {
      $("#uploadErrorText").textContent = exc.message || "上传预览失败";
      errorBox.hidden = false;
    } finally {
      dropZone.classList.remove("busy");
    }
  }

  async function commitUpload() {
    if (!App.preview) return;
    const button = $("#commitUpload");
    button.disabled = true;
    button.textContent = "写入中…";
    try {
      const data = await api("/admin/api/uploads/commit", {
        method: "POST",
        json: { token: App.preview.token, revision: App.revision },
      });
      toast(`已写入 ${data.filename}，请构建索引`);
      resetUpload();
      await loadPackages();
      await loadOverview();
    } catch (exc) {
      $("#uploadErrorText").textContent = exc.message || "写入失败";
      $("#uploadError").hidden = false;
    } finally {
      button.disabled = false;
      button.textContent = "确认写入待发布区";
    }
  }

  function resetUpload() {
    App.preview = null;
    $("#fileInput").value = "";
    $("#uploadFilename").value = "未选择文件";
    $("#uploadResult").hidden = true;
    $("#uploadError").hidden = true;
  }

  function bind() {
    $$("[data-page]").forEach((button) => {
      button.onclick = () => showPage(button.dataset.page);
    });
    $$("[data-go]").forEach((button) => {
      button.onclick = () => showPage(button.dataset.go);
    });
    $("#menuBtn").onclick = () => $("#sidebar").classList.toggle("open");
    $("#themeBtn").onclick = toggleTheme;
    $("#logoutBtn").onclick = logout;
    $("#loginBtn").onclick = login;
    $("#loginToken").addEventListener("keydown", (event) => {
      if (event.key === "Enter") login();
    });
    $("#closeDrawer").onclick = closeDrawer;
    $("#drawerBackdrop").onclick = closeDrawer;
    $("#closeModal").onclick = closeModal;
    $("#cancelModal").onclick = closeModal;
    $("#confirmModal").onclick = confirmModal;
    $("#modalBackdrop").onclick = (event) => {
      if (event.target === $("#modalBackdrop")) closeModal();
    };
    $("#refreshPackages").onclick = () => loadPackages().then(() => toast("列表已刷新"));
    ["packageSearch", "categoryFilter", "statusFilter"].forEach((id) => {
      $(`#${id}`).addEventListener("input", renderPackages);
      $(`#${id}`).addEventListener("change", renderPackages);
    });
    $("#saveConfig").onclick = saveSettings;
    $("#resetConfig").onclick = () => loadSettings().then(() => toast("已重置为当前配置"));
    $("#buildBtn").onclick = buildIndex;
    $("#checkBtn").onclick = verifySource;
    $("#verifyBtn").onclick = verifySource;
    $("#exportLogs").onclick = () => window.open("/admin/api/logs/export", "_blank", "noopener");
    $("#logSearch").addEventListener("input", () => {
      clearTimeout(logTimer);
      logTimer = setTimeout(loadLogs, 250);
    });
    $("#logLevel").addEventListener("change", loadLogs);
    $("#chooseFile").onclick = () => $("#fileInput").click();
    $("#fileInput").onchange = (event) => {
      const file = event.target.files[0];
      if (file) previewUpload(file);
    };
    const drop = $("#dropZone");
    ["dragenter", "dragover"].forEach((name) => drop.addEventListener(name, (event) => {
      event.preventDefault();
      drop.classList.add("active");
    }));
    ["dragleave", "drop"].forEach((name) => drop.addEventListener(name, (event) => {
      event.preventDefault();
      drop.classList.remove("active");
    }));
    drop.addEventListener("drop", (event) => {
      const file = event.dataTransfer.files[0];
      if (file) previewUpload(file);
    });
    $("#commitUpload").onclick = commitUpload;
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      if ($("#modalBackdrop").classList.contains("open")) closeModal();
      else if ($("#drawer").classList.contains("open")) closeDrawer();
      else $("#sidebar").classList.remove("open");
    });
  }

  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    $("#themeBtn").textContent = theme === "dark" ? "☀" : "◐";
  }

  function toggleTheme() {
    const current = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    try { localStorage.setItem("kemo.admin.theme", current); } catch (error) { /* ignore */ }
    applyTheme(current);
  }

  async function init() {
    let saved = "light";
    try { saved = localStorage.getItem("kemo.admin.theme") || "light"; } catch (error) { /* ignore */ }
    applyTheme(saved);
    bind();
    $("#sideBind").textContent = window.location.host;
    updateRevision();
    try {
      const session = await api("/admin/api/session", { revision: false });
      if (!session.authenticated) {
        showLogin();
        return;
      }
      await loadOverview();
    } catch (exc) {
      if (exc.status !== 401) {
        toast(exc.message || "管理服务不可用");
        showLogin();
      }
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
