"use strict";

(() => {
  const { find, el, request, status, kind, button, link, list, when, pairs, feedback, packagePreview, methodPreview } = marketUI;
  const api = (path, options) => request("/admin/api", path, options);
  const content = find("#content");
  const notice = find("#feedback");
  const upload = find("#upload");
  const confirm = find("#confirm");
  const uploadForm = find("#upload-form");
  const uploadCommit = find("#upload-commit");
  const login = find("#login");
  const work = find("#work");
  const view = location.pathname.split("/").filter(Boolean)[1] || "overview";
  const detailId = view === "submissions" && location.pathname.split("/")[3];
  const filters = new Set(["all", "pending", "approved", "rejected", "published"]);
  const query = new URLSearchParams(location.search);
  let filter = filters.has(query.get("status")) ? query.get("status") : "all";
  let revision, busy = false, staged = null, confirmAction = null;

  function navFilter() {
    return filter === "all" ? "" : "?status=" + filter;
  }

  function detailLink(id, filterQuery = navFilter()) {
    return "/admin/submissions/" + encodeURIComponent(id) + filterQuery;
  }

  function packagePath(item) {
    return "/packages/" + encodeURIComponent(item.id) + "/" + encodeURIComponent(item.version);
  }

  function stateBadge(value) {
    return el("span", { class: "badge" }, status(value));
  }

  function heading(title, text, action) {
    return el("header", { class: "market-page-head" },
      el("div", {}, el("h1", {}, title), text ? el("p", { class: "muted" }, text) : null), action);
  }

  function panel(title, body, cls = "", attributes = {}) {
    return el("section", { class: "panel " + cls, ...attributes },
      el("header", { class: "panel-head" }, el("h2", {}, title)),
      el("div", { class: "panel-body" }, body));
  }

  function empty(label) {
    return el("div", { class: "market-empty muted" }, label);
  }

  function loginView(message = "") {
    work.hidden = true;
    login.hidden = false;
    feedback(find("#login-message"), message, !!message);
    find('#login input').focus();
  }

  async function run(label, fn, output = notice, scope = work) {
    if (busy) return;
    busy = true;
    const controls = [...scope.querySelectorAll("button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled)")];
    controls.forEach(node => { node.disabled = true; });
    scope.setAttribute("aria-busy", "true");
    feedback(output, label);
    try {
      await fn();
    } catch (err) {
      feedback(output, err.message, true);
      if (scope === upload && err.issues?.length) find("#upload-result").replaceChildren(list(err.issues));
      if (err.status === 401 && scope !== login) {
        if (upload.open) upload.close();
        if (confirm.open) confirm.close();
        loginView("登录已过期，请重新登录。");
      } else if (err.status === 409 && scope === work) {
        await render().catch(() => {});
      }
    } finally {
      controls.forEach(node => { node.disabled = false; });
      scope.removeAttribute("aria-busy");
      busy = false;
    }
  }

  function write(path, data = {}, method = "POST", expected = revision) {
    return api(path, { method, body: { ...data, expected_revision: expected } });
  }

  function showUpload() {
    if (busy) return;
    uploadForm.reset();
    resetUpload();
    upload.showModal();
  }

  function resetUpload() {
    staged = null;
    uploadCommit.disabled = true;
    find("#upload-result").textContent = "校验后查看组件、权限与注意事项。";
    feedback(find("#upload-message"), "");
  }

  uploadForm.elements.package.addEventListener("change", resetUpload);
  uploadForm.addEventListener("submit", event => {
    event.preventDefault();
    const file = uploadForm.elements.package.files[0];
    if (!file) return;
    resetUpload();
    run("正在静态校验 ZIP…", async () => {
      staged = await api("/uploads/preview?filename=" + encodeURIComponent(file.name), {
        method: "POST", body: file, headers: { "X-Market-Revision": String(revision) },
      });
      find("#upload-result").replaceChildren(...packagePreview(staged.package));
      uploadCommit.disabled = false;
      feedback(find("#upload-message"), "✓ 校验通过。预览 10 分钟内有效，确认后才会创建投稿。");
    }, find("#upload-message"), upload);
  });
  uploadCommit.addEventListener("click", () => {
    if (!staged) return;
    run("正在创建待审核投稿…", async () => {
      const data = await write("/uploads/commit", { token: staged.token, sha256: staged.sha256 }, "POST", staged.revision);
      location.assign(detailLink(data.submission.id, "?status=pending"));
    }, find("#upload-message"), upload);
  });

  for (const dialog of [upload, confirm]) {
    for (const close of dialog.querySelectorAll("[data-close]")) {
      close.addEventListener("click", () => dialog.close());
    }
    dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  }

  function confirmDialog(title, body, action) {
    find("#confirm-title").textContent = title;
    find("#confirm-body").replaceChildren(body);
    feedback(find("#confirm-message"), "");
    confirmAction = action;
    confirm.showModal();
  }
  find("#confirm-go").addEventListener("click", () => run("正在等待服务器处理结果…", async () => {
    await confirmAction();
    confirm.close();
    const idx = await render();
    feedback(notice, idx?.status === "stale" ? "△ 操作完成，索引仍有待同步的变更。" : "✓ 操作完成。");
  }, find("#confirm-message"), confirm));
  confirm.addEventListener("close", () => { confirmAction = null; });

  function reviewRow(item, search = navFilter()) {
    const pkg = item.package;
    return el("div", { class: "market-row" },
      el("span", { class: "market-icon", "aria-hidden": "true" }, "□"),
      el("div", {}, el("strong", {}, pkg.name), el("small", { class: "muted" }, pkg.version + " · " + kind(pkg.primary_kind)),
        stateBadge(item.status), el("small", { class: "muted" },
          (item.warnings.length ? item.warnings.length + " 条静态提示 · " : "") + when(item.created_at))),
      link("查看审核", detailLink(item.id, search)));
  }

  const actionNames = {
    submit: "收到投稿", publish: "请求发布", unpublish: "请求下架", approve: "审核通过",
    reject: "拒绝投稿", build: "完成索引构建", build_failed: "索引构建失败",
    verify: "公网验证通过", verify_failed: "公网验证失败", settings: "保存发布设置",
    login: "管理员登录", login_failed: "管理员登录失败",
  };

  function activity(rows) {
    if (!rows.length) return empty("暂无活动。");
    return rows.map(item => el("div", { class: "market-row" },
      el("span", { class: "market-icon", "aria-hidden": "true" }, item.action.endsWith("failed") ? "×" : "·"),
      el("div", {}, el("strong", {}, actionNames[item.action] || item.action),
        el("small", { class: "muted" }, [when(item.at), item.package_id, item.version].filter(Boolean).join(" · "))),
      item.submission_id ? link("查看投稿", detailLink(item.submission_id)) : null));
  }

  function healthBlock(index, includeBuild = false) {
    const build = index.last_build || {};
    const verify = index.verify;
    const verifyInfo = verify ? (verify.ok ? "✓ 通过 · " : "× 未通过 · ") + when(verify.at) : "未验证";
    const nodes = [
      pairs([["状态", status(index.status)], ["条目", index.entries?.toString()],
        ["索引大小", index.size == null ? null : index.size + " 字节"],
        ["上次构建", build.status ? status(build.status) + " · " + when(build.at) : "未构建"],
        ["上次成功", when(build.last_success)], ["公网 verify", verifyInfo]]),
    ];
    if (build.error) nodes.push(el("p", { class: "market-status-error" }, "× " + build.error));
    if (verify) nodes.push(el("details", {}, el("summary", {}, "验证详情"), list(verify.lines)));
    nodes.push(el("div", { class: "actions" },
      includeBuild ? button("重建索引", () => run("正在等待索引构建结果…", async () => {
        await write("/build");
        await render();
        feedback(notice, "✓ 已完成索引构建。");
      })) : null,
      button("验证公网发布", () => run("正在检查公网索引、下载、摘要与包清单…", async () => {
        const result = await write("/verify");
        await render();
        feedback(notice, result.ok ? "✓ 公网验证通过。" : "× 公网验证失败，请查看索引健康中的详情。", !result.ok);
      }))));
    return nodes;
  }

  function overview(data) {
    const fragment = find("#overview").content.cloneNode(true);
    find("[data-upload]", fragment).addEventListener("click", showUpload);
    const metrics = [
      ["待审核", String(data.pending), "/admin/submissions?status=pending"],
      ["已发布版本", String(data.published), "/admin/packages"],
      ["异常包（缺失或大小异常）", String(data.anomalies), "/admin/diagnostics"],
      ["最近构建", data.index.last_build?.at ? when(data.index.last_build.at) : "未构建", "/admin/diagnostics"],
    ];
    find(".market-metrics", fragment).append(...metrics.map(([name, value, href]) =>
      el("a", { href, class: "market-metric" }, el("b", {}, value), el("span", {}, name))));
    find("#pending", fragment).append(...(data.submissions.length
      ? data.submissions.map(row => reviewRow(row, "?status=pending"))
      : [empty("暂无待审核投稿。可查看全部投稿或上传新的能力包。")]));
    const recent = activity(data.activity);
    find("#recent", fragment).append(...(Array.isArray(recent) ? recent : [recent]));
    find("#health", fragment).append(...healthBlock(data.index));
    content.replaceChildren(fragment);
  }

  function submissions(data) {
    const selection = el("select", { id: "filter", "aria-label": "按审核状态筛选" },
      [...filters].map(key => el("option", { value: key, selected: key === filter }, key === "all" ? "全部状态" : status(key))));
    const rows = el("div");
    function apply() {
      const chosen = data.submissions.filter(item => filter === "all" || filter === item.status);
      rows.replaceChildren(...(chosen.length ? chosen.map(item => reviewRow(item)) : [empty("没有符合条件的投稿。")]));
    }
    selection.addEventListener("change", () => {
      filter = selection.value;
      history.replaceState(null, "", location.pathname + navFilter());
      apply();
    });
    content.replaceChildren(heading("投稿审核", "选择一条投稿查看校验、权限与提交者信息。", button("上传能力包", showUpload, true)),
      el("section", { class: "panel" }, el("header", { class: "panel-head" }, el("h2", {}, "投稿列表"), selection), rows));
    apply();
  }

  function publicationLabel(item) {
    if (item.status === "published" && !item.public) return "△ 期望发布，尚未进入公网索引";
    if (item.status === "unpublished" && item.public) return "△ 期望下架，公网索引仍可见";
    return status(item.status);
  }

  function askPublication(item, publish) {
    run("正在读取包影响范围…", async () => {
      const latest = await api(packagePath(item));
      const pkg = latest.package;
      const description = publish
        ? "发布会校验包体并重新构建公网索引。已发布版本无法覆盖。"
        : "下架会从新索引移除该版本，保留原始包体，不会卸载用户已安装的副本。";
      feedback(notice, "");
      confirmDialog((publish ? "发布 " : "下架 ") + pkg.name + " " + pkg.version,
        el("div", {}, el("p", {}, description), el("p", {}, "当前公网依赖提示："),
          list(pkg.dependents.map(row => row.id + " " + row.version), "未发现公开版本声明依赖此能力。")),
        () => write(packagePath(pkg) + (publish ? "/publish" : "/unpublish"), {}, "POST", latest.revision));
    });
  }

  function publicationButtons(item) {
    return el("div", { class: "actions" },
      !item.public ? button(item.status === "published" ? "重试发布" : "发布", () => askPublication(item, true), true) : null,
      (item.public || item.status === "published")
        ? button(item.status === "unpublished" ? "重试下架" : "下架", () => askPublication(item, false)) : null);
  }

  function packages(data) {
    const grouped = new Map();
    for (const item of data.packages) {
      if (!grouped.has(item.id)) grouped.set(item.id, []);
      grouped.get(item.id).push(item);
    }
    const tables = [...grouped.values()].map(rows => el("section", { class: "panel" },
      el("header", { class: "panel-head" }, el("h2", {}, rows[0].name), el("code", {}, rows[0].id)),
      el("table", { class: "market-version-table" },
        el("thead", {}, el("tr", {}, ["版本", "类型", "发布状态", "操作"].map(name => el("th", { scope: "col" }, name)))),
        el("tbody", {}, rows.map(item => el("tr", {},
          el("td", {}, el("code", {}, item.version)), el("td", {}, kind(item.primary_kind)),
          el("td", {}, el("strong", {}, publicationLabel(item)), el("small", { class: "muted" }, " · " + when(item.published_at))),
          el("td", {}, el("div", { class: "actions" }, link("查看审核", detailLink(item.source_submission)), publicationButtons(item)))))))));
    content.replaceChildren(heading("能力包", "按能力包查看历史版本；通过审核后才能发布。", button("上传能力包", showUpload, true)),
      el("div", { class: "market-stack" }, tables.length ? tables : empty("尚无审核通过的能力包。")));
  }

  function details(data) {
    const row = data.submission;
    const validation = row.validation;
    const summary = panel("包摘要", pairs([["能力包", row.package.name], ["ID", row.package.id], ["版本", row.package.version],
      ["类型", kind(row.package.primary_kind)], ["SHA-256", el("code", {}, row.sha256)], ["提交时间", when(row.created_at)],
      ["状态", status(row.status)]]));
    const components = (validation.components || []).map(item => kind(item.kind) + " · " + item.name + " → " + item.target);
    const result = panel("校验结果", [
      el("p", {}, validation.errors.length ? "× 静态校验失败" : "✓ 静态校验通过"),
      validation.errors.length ? list(validation.errors) : null,
      pairs([["作用域", (validation.supported_scopes || []).join("、")], ["标签", (validation.tags || []).join("、")],
        ["权限", (validation.permissions || []).join("、") || "未声明"],
        ["网络域", (validation.network_domains || []).join("、") || "未声明"], ["兼容范围", validation.compatibility],
        ["依赖", (validation.dependencies || []).join("、")]]),
      el("h3", {}, "组件"), list(components, "无可展示组件"),
      methodPreview(validation),
      el("h3", {}, "警告"), list(validation.warnings),
    ], "wide");
    const questions = Object.entries(validation.questions?.properties || {}).map(([field, value]) =>
      (value.title || field) + " · " + value["x-ui"] + ((validation.questions.required || []).includes(field) ? " · 必填" : ""));
    const secrets = (validation.secrets || []).map(item => item.id + " → " + item.target + "（" + item.key + "）");
    const survey = panel("问卷预览", [el("h3", {}, "普通问题"), list(questions, "无普通问题"),
      el("h3", {}, "密钥字段及目标"), list(secrets, "无密钥字段")]);
    const submitter = panel("提交者信息 · 仅管理员可见",
      pairs([["昵称", row.submitter.name], ["联系方式", row.submitter.contact], ["说明", row.submitter.note], ["原始文件名", row.filename]]));
    let operations;
    if (row.status === "pending") {
      const note = el("textarea", { id: "review-note", name: "note", maxlength: 2000, required: true });
      const form = el("form", { class: "market-form" },
        el("label", { class: "field" }, "审核备注（必填）", note),
        el("div", { class: "actions" },
          el("button", { class: "btn primary", type: "submit", value: "approve", disabled: !!validation.errors.length }, "审核通过"),
          el("button", { class: "btn", type: "submit", value: "reject" }, "拒绝投稿")));
      form.addEventListener("submit", event => {
        event.preventDefault();
        const decision = event.submitter?.value || "approve";
        const text = note.value.trim();
        if (!text) {
          feedback(notice, "请填写审核备注。", true);
          note.focus();
          return;
        }
        const submit = async () => {
          await write("/submissions/" + encodeURIComponent(row.id) + "/decision", { decision, note: text });
        };
        if (decision === "reject") {
          confirmDialog("确认拒绝投稿", el("p", {}, "拒绝后保留记录；该投稿不会进入索引。"), submit);
        } else {
          run("正在保存审核决定…", async () => {
            await submit();
            await render();
            feedback(notice, "✓ 审核已通过，尚未发布。");
          });
        }
      });
      operations = form;
    } else {
      operations = [pairs([["审核决定", row.review?.decision === "approve" ? "通过" : "拒绝"],
        ["审核时间", when(row.review?.reviewed_at)], ["备注", row.review?.note]]),
        row.package_status ? el("p", {}, publicationLabel(row.package_status)) : null,
        row.package_status ? publicationButtons(row.package_status) : null];
    }
    const back = el("p", {}, link("← 返回投稿列表", "/admin/submissions" + navFilter()));
    content.replaceChildren(back, heading("投稿审核详情", row.id),
      el("div", { class: "market-detail" }, summary, result, survey, submitter, panel("审核操作", operations, "wide")));
  }

  function diagnostics(data, logs) {
    const checks = data.checks.map(item => (item.ok ? "✓ " : "× ") + item.name + "：" + item.detail);
    content.replaceChildren(heading("索引与诊断", "查看本地存储、锁与公网发布状态。"),
      el("div", { class: "market-stack" }, panel("索引健康", healthBlock(data.index, true)),
        panel("诊断列表", [list(checks), el("p", { class: "muted" }, "合同快照：" + data.contract)]),
        panel("管理日志 · 已脱敏", activity(logs), "", { id: "activity" })));
    if (location.hash === "#activity") find("#activity").scrollIntoView();
  }

  function settings(data) {
    const inputs = [
      ["公网 HTTPS 根地址", "base_url", "url"], ["每来源每小时最多预览", "preview_per_hour", "number"],
      ["每来源每小时最多提交", "commit_per_hour", "number"],
    ];
    const form = el("form", { class: "market-form" }, inputs.map(([label, name, type]) => el("label", { class: "field" }, label,
      el("input", { name, type, required: true, value: data.settings[name], min: type === "number" ? 1 : null,
        max: type === "number" ? 120 : null }))), el("button", { class: "btn primary", type: "submit" }, "保存设置"));
    form.addEventListener("submit", event => {
      event.preventDefault();
      const value = Object.fromEntries(new FormData(form));
      value.preview_per_hour = Number(value.preview_per_hour);
      value.commit_per_hour = Number(value.commit_per_hour);
      run("正在保存发布设置…", async () => {
        await write("/settings", value, "PUT");
        await render();
        feedback(notice, "✓ 设置已保存。公网根地址变化后，请重建索引。");
      });
    });
    content.replaceChildren(heading("设置", "管理站点地址和投稿限流。凭据不在此处读取或保存。"), panel("发布配置", form));
  }

  async function render() {
    work.hidden = false;
    login.hidden = true;
    find('[data-page="' + view + '"]')?.setAttribute("aria-current", "page");
    content.setAttribute("aria-busy", "true");
    try {
      const home = await api("/overview");
      find("#top-index").textContent = status(home.index.status);
      revision = home.revision;
      if (view === "overview") overview(home);
      else {
        const path = detailId ? "/submissions/" + encodeURIComponent(detailId) : "/" + view;
        const data = await api(path);
        revision = data.revision;
        if (detailId) details(data);
        else if (view === "submissions") submissions(data);
        else if (view === "packages") packages(data);
        else if (view === "diagnostics") diagnostics(data, (await api("/logs")).logs);
        else if (view === "settings") settings(data);
      }
      return home.index;
    } catch (err) {
      if (err.status === 401) loginView("登录已过期，请重新登录。");
      else content.replaceChildren(heading(err.status === 404 ? "投稿不存在（404）" : "页面读取失败", err.message),
        button("重新加载", () => render().catch(() => {})), detailId ? link("返回投稿列表", "/admin/submissions" + navFilter()) : null);
      throw err;
    } finally {
      content.removeAttribute("aria-busy");
    }
  }

  const menu = find("#menu");
  const rail = find("#market-rail");
  menu.addEventListener("click", () => {
    menu.setAttribute("aria-expanded", String(rail.classList.toggle("open")));
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && rail.classList.contains("open") && !upload.open && !confirm.open) {
      rail.classList.remove("open");
      menu.setAttribute("aria-expanded", "false");
      menu.focus();
    }
  });

  find("#logout").addEventListener("click", () => run("正在退出…", async () => {
    await api("/logout", { method: "POST", body: {} });
    loginView();
  }));
  const loginForm = find("#login-form");
  loginForm.addEventListener("submit", event => {
    event.preventDefault();
    run("正在验证令牌…", async () => {
      await api("/login", { method: "POST", body: { token: loginForm.elements.token.value } });
      loginForm.reset();
      feedback(notice, "");
      await render();
    }, find("#login-message"), login);
  });

  api("/session").then(session => {
    if (session.authenticated) return render();
    loginView();
  }).catch(err => {
    if (work.hidden && login.hidden) loginView(err.message);
  });
})();
