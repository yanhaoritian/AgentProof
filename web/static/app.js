(() => {
  "use strict";

  const announce = (message) => {
    const region = document.getElementById("global-status");
    if (!region || !message) return;
    region.textContent = "";
    window.requestAnimationFrame(() => {
      region.textContent = message;
    });
  };

  const updateCharacterCount = (field) => {
    const outputId = field.getAttribute("data-character-count");
    const output = outputId ? document.getElementById(outputId) : null;
    if (!output) return;
    const maximum = Number(field.getAttribute("maxlength"));
    const current = Array.from(field.value).length;
    output.textContent = Number.isFinite(maximum)
      ? `已输入 ${current} / ${maximum} 字`
      : `已输入 ${current} 字`;
  };

  const bindCharacterCounters = (root = document) => {
    root.querySelectorAll("[data-character-count]").forEach((field) => {
      if (field.dataset.characterCounterBound === "true") return;
      field.dataset.characterCounterBound = "true";
      updateCharacterCount(field);
      field.addEventListener("input", () => updateCharacterCount(field));
    });
  };

  const bindDirtyForms = (root = document) => {
    root.querySelectorAll("form[data-dirty-message]").forEach((form) => {
      if (form.dataset.dirtyBound === "true") return;
      form.dataset.dirtyBound = "true";
      form.addEventListener("input", () => {
        const targetId = form.getAttribute("data-dirty-message");
        const target = targetId ? document.getElementById(targetId) : null;
        if (target) target.textContent = "有尚未保存的更改";
      });
      form.addEventListener("submit", () => {
        const targetId = form.getAttribute("data-dirty-message");
        const target = targetId ? document.getElementById(targetId) : null;
        if (target) target.textContent = "正在保存…";
      });
    });
  };

  const apiErrorMessage = (payload, fallback) => {
    if (typeof payload?.detail === "string") return payload.detail;
    if (Array.isArray(payload?.detail)) {
      return payload.detail
        .map((item) => item?.msg)
        .filter((item) => typeof item === "string")
        .join("；") || fallback;
    }
    return fallback;
  };

  const postJsonCommand = async (form, body) => {
    const response = await fetch(form.action, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Idempotency-Key": form.dataset.idempotencyKey,
        "X-Actor-Id": "ui-day3-user"
      },
      body: body === null ? null : JSON.stringify(body)
    });
    let payload = {};
    try { payload = await response.json(); } catch (_) { payload = {}; }
    if (!response.ok) {
      throw new Error(apiErrorMessage(payload, `请求失败（HTTP ${response.status}）`));
    }
    return payload;
  };

  const setCommandBusy = (form, busy) => {
    form.querySelectorAll("button, input, select, textarea").forEach((control) => {
      control.disabled = busy;
    });
    form.setAttribute("aria-busy", busy ? "true" : "false");
  };

  const renewIdempotencyKey = (form, prefix) => {
    const suffix = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    form.dataset.idempotencyKey = `${prefix}-${suffix}`;
  };

  const bindRunRetryForms = (root = document) => {
    root.querySelectorAll("form[data-run-retry]").forEach((form) => {
      if (form.dataset.apiBound === "true") return;
      form.dataset.apiBound = "true";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const statusNode = form.querySelector("[data-command-status]");
        setCommandBusy(form, true);
        if (statusNode) statusNode.textContent = "正在创建不可变的失败项重试 Run…";
        try {
          const payload = await postJsonCommand(form, null);
          if (typeof payload.id !== "string") throw new Error("API 未返回新 Run ID");
          const redirectBase = form.dataset.redirectBase || "/ui/runs/";
          window.location.assign(`${redirectBase}${encodeURIComponent(payload.id)}`);
        } catch (error) {
          if (statusNode) statusNode.textContent = error.message || "失败项重试未创建";
          announce(error.message || "失败项重试未创建");
          setCommandBusy(form, false);
        }
      });
    });
  };

  const bindReportShareForms = (root = document) => {
    root.querySelectorAll("form[data-report-share]").forEach((form) => {
      if (form.dataset.apiBound === "true") return;
      form.dataset.apiBound = "true";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const resultNode = form.querySelector("[data-share-result]");
        const ttlField = form.elements.namedItem("ttl_hours");
        setCommandBusy(form, true);
        if (resultNode) {
          resultNode.hidden = false;
          resultNode.textContent = "正在创建分享链接…";
        }
        try {
          const payload = await postJsonCommand(form, { ttl_hours: Number(ttlField.value) });
          if (typeof payload.share_url !== "string") throw new Error("API 未返回分享链接");
          if (resultNode) {
            const label = document.createElement("strong");
            label.textContent = "分享链接仅在此响应中显示：";
            const link = document.createElement("a");
            link.href = payload.share_url;
            link.textContent = payload.share_url;
            link.rel = "noreferrer";
            resultNode.replaceChildren(label, link);
          }
          renewIdempotencyKey(form, "ui-day3-report-share");
          announce("分享链接已创建；请立即安全保存");
        } catch (error) {
          if (resultNode) resultNode.textContent = error.message || "分享链接未创建";
          announce(error.message || "分享链接未创建");
        } finally {
          setCommandBusy(form, false);
        }
      });
    });

    root.querySelectorAll("form[data-share-revoke]").forEach((form) => {
      if (form.dataset.apiBound === "true") return;
      form.dataset.apiBound = "true";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const statusNode = form.querySelector("[data-command-status]");
        const reasonField = form.elements.namedItem("reason");
        setCommandBusy(form, true);
        if (statusNode) statusNode.textContent = "正在撤销分享…";
        try {
          await postJsonCommand(form, { action: "revoke", reason: reasonField.value });
          window.location.reload();
        } catch (error) {
          if (statusNode) statusNode.textContent = error.message || "分享未撤销";
          announce(error.message || "分享未撤销");
          setCommandBusy(form, false);
        }
      });
    });
  };

  const bindReportTabs = (root = document) => {
    root.querySelectorAll("[data-report-tabs]").forEach((tabList) => {
      if (tabList.dataset.tabsBound === "true") return;
      tabList.dataset.tabsBound = "true";
      const tabs = Array.from(tabList.querySelectorAll('[role="tab"]'));
      const panels = tabs
        .map((tab) => document.getElementById(tab.getAttribute("aria-controls")))
        .filter(Boolean);
      if (!tabs.length || panels.length !== tabs.length) return;

      const activate = (selected, { focus = false, updateHash = false } = {}) => {
        tabs.forEach((tab) => {
          const active = tab === selected;
          const panel = document.getElementById(tab.getAttribute("aria-controls"));
          tab.setAttribute("aria-selected", active ? "true" : "false");
          tab.tabIndex = active ? 0 : -1;
          panel.hidden = !active;
        });
        if (updateHash) history.replaceState(null, "", selected.hash);
        if (focus) selected.focus();
      };

      const tabForHash = () => tabs.find((tab) => tab.hash === window.location.hash);
      activate(tabForHash() || tabs[0]);
      tabs.forEach((tab, index) => {
        tab.addEventListener("click", (event) => {
          event.preventDefault();
          activate(tab, { updateHash: true });
        });
        tab.addEventListener("keydown", (event) => {
          let nextIndex = null;
          if (event.key === "ArrowRight") nextIndex = (index + 1) % tabs.length;
          if (event.key === "ArrowLeft") nextIndex = (index - 1 + tabs.length) % tabs.length;
          if (event.key === "Home") nextIndex = 0;
          if (event.key === "End") nextIndex = tabs.length - 1;
          if (nextIndex === null) return;
          event.preventDefault();
          activate(tabs[nextIndex], { focus: true, updateHash: true });
        });
      });
      window.addEventListener("hashchange", () => {
        const selected = tabForHash();
        if (selected) activate(selected);
      });
    });
  };

  let goldenGenerationPollTimer = null;

  const bindGoldenGenerationPolling = (root = document) => {
    const watcher = root.matches?.("[data-golden-generation-poll]")
      ? root
      : root.querySelector?.("[data-golden-generation-poll]");
    if (!watcher || watcher.dataset.pollBound === "true") return;
    const pollUrl = watcher.dataset.pollUrl;
    if (!pollUrl?.startsWith("/ui/golden-set-versions/")) return;
    watcher.dataset.pollBound = "true";
    if (goldenGenerationPollTimer !== null) {
      window.clearTimeout(goldenGenerationPollTimer);
    }
    const requestedInterval = Number(watcher.dataset.pollIntervalMs);
    const interval = Number.isFinite(requestedInterval)
      && requestedInterval >= 1000
      && requestedInterval <= 10000
      ? requestedInterval
      : 3000;
    goldenGenerationPollTimer = window.setTimeout(() => {
      window.location.assign(pollUrl);
    }, interval);
    window.addEventListener("pagehide", () => {
      if (goldenGenerationPollTimer !== null) {
        window.clearTimeout(goldenGenerationPollTimer);
        goldenGenerationPollTimer = null;
      }
    }, { once: true });
  };

  const initialize = (root = document) => {
    bindCharacterCounters(root);
    bindDirtyForms(root);
    bindRunRetryForms(root);
    bindReportShareForms(root);
    bindReportTabs(root);
    bindGoldenGenerationPolling(root);
  };

  document.addEventListener("DOMContentLoaded", () => initialize());

  document.addEventListener("htmx:beforeRequest", (event) => {
    const message = event.target.getAttribute?.("data-request-message");
    if (message) announce(message);
  });

  // Form endpoints render validation errors with 409 Conflict. Swap those
  // responses so the user sees the error summary instead of a stuck spinner.
  document.addEventListener("htmx:beforeSwap", (event) => {
    const statusCode = event.detail.xhr?.status;
    if (statusCode === 409 || statusCode === 422) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  document.addEventListener("htmx:afterSwap", (event) => {
    initialize(event.detail.target);
    const heading = event.detail.target.querySelector?.("[data-focus-after-swap]");
    if (heading) {
      heading.setAttribute("tabindex", "-1");
      heading.focus({ preventScroll: true });
    }
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    if (event.detail.successful) {
      announce("操作已完成");
      return;
    }
    const statusCode = event.detail.xhr?.status;
    if (statusCode === 409 || statusCode === 422) {
      announce("未保存成功，请查看页面中的错误提示");
      return;
    }
  });

  document.addEventListener("htmx:responseError", (event) => {
    const statusCode = event.detail.xhr?.status;
    if (statusCode === 409 || statusCode === 422) return;
    announce("请求未完成，请检查页面提示后重试");
  });

  document.addEventListener("htmx:sendError", () => {
    announce("网络连接失败，表单内容仍保留在当前页面");
  });
})();
