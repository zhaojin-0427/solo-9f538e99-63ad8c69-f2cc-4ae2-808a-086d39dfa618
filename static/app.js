/* 校稿页交互：所有写操作带 base_rev；409 时提示冲突、保留草稿，并刷新到当前版本。 */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const USER_KEY = "proof_user";
  const FLASH_KEY = "proof_flash";

  function toast(message, kind) {
    const el = $("#toast");
    if (!el) return;
    el.textContent = message;
    el.className = "toast " + (kind || "");
    el.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { el.hidden = true; }, 6000);
  }

  function flashLater(kind, message) {
    try { sessionStorage.setItem(FLASH_KEY, JSON.stringify({ kind, message })); } catch (e) {}
  }

  function restoreFlash() {
    try {
      const raw = sessionStorage.getItem(FLASH_KEY);
      if (!raw) return;
      sessionStorage.removeItem(FLASH_KEY);
      const data = JSON.parse(raw);
      toast(data.message, data.kind);
    } catch (e) {}
  }

  function currentUser() {
    const input = $("#user-name");
    const value = (input && input.value || "").trim();
    if (value) {
      try { sessionStorage.setItem(USER_KEY, value); setCookie(value); } catch (e) {}
      return value;
    }
    try { return (sessionStorage.getItem(USER_KEY) || "").trim(); } catch (e) { return ""; }
  }

  function setCookie(value) {
    document.cookie = "proof_user=" + encodeURIComponent(value) + ";path=/;max-age=2592000;samesite=lax";
  }

  function requireUser() {
    const user = currentUser();
    if (!user) {
      toast("请先在“粘贴稿件”一栏填写核对人姓名。", "error");
      const input = $("#user-name");
      if (input) { input.focus(); input.classList.add("shake"); setTimeout(() => input.classList.remove("shake"), 600); }
      return null;
    }
    return user;
  }

  async function post(url, payload, opts) {
    const body = Object.assign({}, payload);
    const user = currentUser();
    if (user) body.user = user;
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Proofread": "1" },
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch (e) { data = { ok: false, message: "服务返回无法解析（" + response.status + "）" }; }
    return { status: response.status, data };
  }

  function handleResult(result, successMessage) {
    if (result.status === 200 && result.data.ok) {
      flashLater("", result.data.message || successMessage || "已保存");
      location.reload();
      return;
    }
    if (result.status === 409 && result.data.conflict) {
      // 冲突：草稿已由服务端留存。刷新页面以显示当前版本与新出现的草稿卡。
      flashLater("conflict", result.data.message || "该组已被改动，操作被挡下并留档。");
      location.reload();
      return;
    }
    toast(result.data.message || result.data.error || "操作失败", "error");
  }

  function busy(button, on) {
    if (!button) return;
    if (on) { button.dataset.label = button.textContent; button.textContent = "…"; button.disabled = true; }
    else { if (button.dataset.label) button.textContent = button.dataset.label; button.disabled = false; }
  }

  /* ------------------------------------------------------------ 粘贴 / 配对 */
  async function loadTexts(button) {
    const user = requireUser();
    if (!user) return;
    const left = $("#left-raw").value;
    const right = $("#right-raw").value;
    if (!left.trim() && !right.trim()) { toast("两栏都是空的。", "error"); return; }
    const reset = $("#reset").checked;
    if (!reset && document.querySelectorAll(".group").length) {
      toast("已有分组。换稿会清空分组；请勾选“清空分组与确认”。", "error");
      return;
    }
    busy(button, true);
    const result = await post("/groups/load", { left_raw: left, right_raw: right, reset: reset ? "1" : "0" });
    busy(button, false);
    handleResult(result, "已载入");
  }

  async function autopair(button) {
    const user = requireUser();
    if (!user) return;
    if (!confirm("重新配对会清空现有分组、确认与未处理草稿，确定继续？")) return;
    busy(button, true);
    const result = await post("/groups/autopair", {});
    busy(button, false);
    handleResult(result, "已重新配对");
  }

  /* ------------------------------------------------------------ 组操作 */
  async function confirmGroup(groupId, rev, button) {
    const user = requireUser();
    if (!user) return;
    busy(button, true);
    const result = await post("/groups/" + groupId + "/confirm", { base_rev: rev });
    busy(button, false);
    handleResult(result, "已确认");
  }

  async function unconfirmGroup(groupId, rev, button) {
    const user = requireUser();
    if (!user) return;
    busy(button, true);
    const result = await post("/groups/" + groupId + "/unconfirm", { base_rev: rev });
    busy(button, false);
    handleResult(result, "已撤销确认");
  }

  async function splitGroup(form, button) {
    const user = requireUser();
    if (!user) return;
    const groupId = form.dataset.group;
    const rev = form.dataset.rev;
    const payload = { base_rev: rev };
    const leftInput = form.querySelector('input[name="cut_left"]');
    const rightInput = form.querySelector('input[name="cut_right"]');
    if (leftInput && leftInput.value !== "") payload.cut_left = leftInput.value;
    if (rightInput && rightInput.value !== "") payload.cut_right = rightInput.value;
    const err = form.querySelector(".inline-error");
    if (err) err.textContent = "";
    busy(button, true);
    const result = await post("/groups/" + groupId + "/split", payload);
    busy(button, false);
    if (result.status === 400 || result.status === 200) {
      handleResult(result, "已拆组");
      return;
    }
    if (result.status === 409 && result.data.conflict) {
      handleResult(result, "拆组冲突");
      return;
    }
    if (err) err.textContent = result.data.message || "拆组失败";
    else toast(result.data.message || "拆组失败", "error");
  }

  async function mergeGroups(groupId, rev, neighborId, neighborRev, button) {
    const user = requireUser();
    if (!user) return;
    if (!confirm("合并后此组与下一组的对应关系会改写，两组都需要重新核对。继续？")) return;
    busy(button, true);
    const result = await post("/groups/" + groupId + "/merge", {
      base_rev: rev, neighbor_id: neighborId, neighbor_rev: neighborRev,
    });
    busy(button, false);
    handleResult(result, "已并组");
  }

  /* ------------------------------------------------------------ 草稿 */
  async function draftApply(draftId, button) {
    busy(button, true);
    const result = await post("/drafts/" + draftId + "/apply", {});
    busy(button, false);
    handleResult(result, "草稿已落版");
  }

  async function draftDiscard(draftId, button) {
    if (!confirm("丢弃后该草稿不再保留，确定？")) return;
    busy(button, true);
    const result = await post("/drafts/" + draftId + "/discard", {});
    busy(button, false);
    handleResult(result, "草稿已丢弃");
  }

  /* ------------------------------------------------------------ 绑定 */
  function bind() {
    const userInput = $("#user-name");
    if (userInput) {
      try { userInput.value = userInput.value || sessionStorage.getItem(USER_KEY) || ""; } catch (e) {}
      userInput.addEventListener("change", currentUser);
    }

    const loadBtn = $("#btn-load");
    if (loadBtn) loadBtn.addEventListener("click", () => loadTexts(loadBtn));
    const autoBtn = $("#btn-autopair");
    if (autoBtn) autoBtn.addEventListener("click", () => autopair(autoBtn));

    const toggle = $("#toggle-paste");
    const body = $("#paste-body");
    if (toggle && body) {
      toggle.addEventListener("click", () => {
        body.hidden = !body.hidden;
        toggle.textContent = body.hidden ? "展开" : "收起";
      });
    }

    $$(".act-confirm").forEach((btn) => btn.addEventListener("click", () =>
      confirmGroup(btn.dataset.group, btn.dataset.rev, btn)));
    $$(".act-unconfirm").forEach((btn) => btn.addEventListener("click", () =>
      unconfirmGroup(btn.dataset.group, btn.dataset.rev, btn)));
    $$(".act-merge").forEach((btn) => btn.addEventListener("click", () =>
      mergeGroups(btn.dataset.group, btn.dataset.rev, btn.dataset.neighbor, btn.dataset.neighborRev, btn)));

    $$(".act-split-toggle").forEach((btn) => btn.addEventListener("click", () => {
      const form = btn.closest(".group").querySelector(".split-form");
      form.hidden = !form.hidden;
      if (!form.hidden) {
        const first = form.querySelector("input");
        if (first) { first.focus(); first.select(); }
      }
    }));
    $$(".act-cancel").forEach((btn) => btn.addEventListener("click", () => {
      btn.closest(".split-form").hidden = true;
    }));
    $$(".split-form").forEach((form) => form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      splitGroup(form, form.querySelector('button[type="submit"]'));
    }));

    $$(".act-draft-apply").forEach((btn) => btn.addEventListener("click", () =>
      draftApply(btn.dataset.draft, btn)));
    $$(".act-draft-discard").forEach((btn) => btn.addEventListener("click", () =>
      draftDiscard(btn.dataset.draft, btn));

    const printBtn = $("#print-link");
    if (printBtn && printBtn.dataset.print === "blocked") {
      printBtn.addEventListener("click", (ev) => {
        ev.preventDefault();
        const list = $("#blockers");
        if (list) {
          list.scrollIntoView({ behavior: "smooth", block: "center" });
          list.classList.add("shake");
          setTimeout(() => list.classList.remove("shake"), 700);
        }
        toast("还不能打印：请先补齐分组并逐组确认。", "error");
      });
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    bind();
    restoreFlash();
  });
})();
