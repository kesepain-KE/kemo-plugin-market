"use strict";

globalThis.marketUI = (() => {
  const find = (selector, context = document) => context.querySelector(selector);

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs)) {
      if (value === false || value == null) continue;
      if (name === "class") node.className = value;
      else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
      else node.setAttribute(name, value === true ? "" : value);
    }
    node.append(...children.flat().filter(child => child != null));
    return node;
  }

  async function request(prefix, path, { method = "GET", body, headers = {} } = {}) {
    const options = { method, credentials: "same-origin", headers: { ...headers } };
    if (body instanceof Blob) {
      options.body = body;
      options.headers["Content-Type"] = "application/zip";
    } else if (body !== undefined) {
      options.body = JSON.stringify(body);
      options.headers["Content-Type"] = "application/json";
    }
    const csrf = find('meta[name="market-csrf"]')?.content;
    if (csrf && method !== "GET") options.headers["X-CSRF-Token"] = csrf;
    const reply = await fetch(prefix + path, options);
    let value;
    try {
      value = await reply.json();
    } catch {
      throw new Error("服务未返回 JSON（HTTP " + reply.status + "）");
    }
    if (!reply.ok || !value.ok) {
      const error = new Error(value.error?.message || "请求失败");
      error.status = reply.status;
      error.code = value.error?.code;
      error.issues = value.errors;
      throw error;
    }
    return value.data;
  }

  const states = {
    pending: "○ 待审核", approved: "✓ 审核已通过", rejected: "× 审核未通过",
    published: "● 已发布", unpublished: "○ 已下架", ready: "✓ 索引就绪",
    stale: "△ 待同步", missing: "○ 未构建", error: "× 索引异常", failed: "× 构建失败",
  };
  const labels = {
    knowledge: "知识库", agent: "子智能体", tool: "工具", skill: "技能",
    sense: "感知", expand: "拓展", message_route: "消息路由", super_workflow: "超级工作流",
  };
  const status = key => states[key] || "○ 状态未知";
  const kind = key => labels[key] || key;
  const button = (label, click, primary = false) => el("button",
    { type: "button", class: "btn" + (primary ? " primary" : ""), onclick: click }, label);
  const link = (label, href, cls = "btn small") => el("a", { class: cls, href }, label);
  const list = (items, empty = "无") => items.length
    ? el("ul", { class: "market-list" }, items.map(item => el("li", {}, item)))
    : el("p", { class: "muted" }, empty);
  const when = value => value ? new Date(value).toLocaleString("zh-CN") : "—";
  const pairs = rows => el("dl", { class: "market-meta" },
    rows.flatMap(([key, value]) => [el("dt", {}, key), el("dd", {}, value == null || value === "" ? "—" : value)]));
  const feedback = (node, message, error = false) => {
    node.textContent = message;
    node.classList.toggle("market-status-error", error);
  };

  function methodPreview(pkg) {
    if (!pkg.method) return null;
    return el("details", {},
      el("summary", {}, "方法文档（只读，不安装、不执行）"),
      pairs([["正文", pkg.method.document], ["作者声明的工具（未授权）", pkg.method.tools.join("、") || "无"],
        ["作者声明的工具调用上限", pkg.method.max_tool_calls], ["作者声明的时限", pkg.method.timeout_seconds + " 秒"]]),
      el("pre", { class: "market-method-text" }, pkg.method_text));
  }

  function packagePreview(pkg) {
    return [
      el("h2", {}, pkg.name + " · " + pkg.version),
      pairs([["类型", kind(pkg.primary_kind)], ["作用域", pkg.supported_scopes.join("、")],
        ["标签", (pkg.tags || []).join("、")], ["权限", pkg.permissions.join("、") || "未声明"],
        ["网络域", pkg.network_domains.join("、") || "未声明"]]),
      methodPreview(pkg),
      list(pkg.warnings || [], "没有静态校验警告"),
    ];
  }

  return { find, el, request, status, kind, button, link, list, when, pairs, feedback, packagePreview, methodPreview };
})();
