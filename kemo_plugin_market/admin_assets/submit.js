"use strict";

(() => {
  const { find, el, request, feedback, packagePreview, list } = marketUI;
  const api = (path, options) => request("/submit/api", path, options);
  const previewForm = find("#preview-form");
  const submissionForm = find("#submission-form");
  const receiptForm = find("#receipt-form");
  const selected = previewForm.elements.package;
  const check = find("#validation");
  const preview = find("#preview");
  const commit = find("#commit");
  const message = find("#submission-message");
  const receipt = find("#receipt-status");
  let staged = null, busy = false;
  let limit = 16 * 1024 * 1024;

  function clear() {
    staged = null;
    check.textContent = selected.files.length ? "已选择 ZIP，请先校验。" : "尚未选择能力包。";
    commit.disabled = true;
    feedback(message, "");
  }

  selected.addEventListener("change", clear);

  async function run(button, fn, report) {
    if (busy) return;
    busy = true;
    selected.disabled = true;
    preview.disabled = true;
    commit.disabled = true;
    button.disabled = true;
    try {
      await fn();
    } catch (err) {
      feedback(report, "× " + err.message, true);
      if (report === check && err.issues?.length) check.replaceChildren(el("p", {}, "× 静态校验未通过"), list(err.issues));
      if (err.code === "preview_expired" || err.code === "checksum_mismatch") staged = null;
    } finally {
      selected.disabled = false;
      preview.disabled = false;
      button.disabled = false;
      commit.disabled = !staged;
      busy = false;
    }
  }

  previewForm.addEventListener("submit", event => {
    event.preventDefault();
    const file = selected.files[0];
    if (!file || busy) return;
    clear();
    if (file.size > limit) {
      feedback(check, "× ZIP 超过允许大小。", true);
      return;
    }
    feedback(check, "正在静态校验 ZIP…");
    run(preview, async () => {
      staged = await api("/preview?filename=" + encodeURIComponent(file.name), { method: "POST", body: file });
      check.classList.remove("market-status-error");
      check.replaceChildren(el("p", {}, "✓ 静态校验通过，10 分钟内可确认投稿。"), ...packagePreview(staged.package));
    }, check);
  });

  submissionForm.addEventListener("submit", event => {
    event.preventDefault();
    if (!staged || busy) return;
    const info = Object.fromEntries(new FormData(submissionForm));
    feedback(message, "正在提交…");
    run(commit, async () => {
      const value = await api("/commit", { method: "POST", body: { ...info, token: staged.token, sha256: staged.sha256 } });
      submissionForm.reset();
      previewForm.reset();
      clear();
      receiptForm.elements.receipt.value = value.receipt_id;
      feedback(receipt, value.message + " · " + value.receipt_id);
      feedback(message, "✓ 投稿已提交，请保存下方回执 ID。");
    }, message);
  });

  receiptForm.addEventListener("submit", event => {
    event.preventDefault();
    feedback(receipt, "查询回执中…");
    run(receiptForm.querySelector("button"), async () => {
      const value = await api("/status/" + encodeURIComponent(receiptForm.elements.receipt.value.trim()));
      feedback(receipt, value.message);
    }, receipt);
  });

  api("/config").then(config => {
    limit = config.max_zip_bytes;
    find("#policy").append(" 每来源每小时最多预览 " + config.preview_per_hour + " 次、提交 " + config.commit_per_hour + " 次。");
  }).catch(err => feedback(message, "× 暂不可读取投稿规则：" + err.message, true));
})();
