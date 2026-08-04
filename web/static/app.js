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

  const initialize = (root = document) => {
    bindCharacterCounters(root);
    bindDirtyForms(root);
  };

  document.addEventListener("DOMContentLoaded", () => initialize());

  document.addEventListener("htmx:beforeRequest", (event) => {
    const message = event.target.getAttribute?.("data-request-message");
    if (message) announce(message);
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
    if (event.detail.successful) announce("操作已完成");
  });

  document.addEventListener("htmx:responseError", () => {
    announce("请求未完成，请检查页面提示后重试");
  });

  document.addEventListener("htmx:sendError", () => {
    announce("网络连接失败，表单内容仍保留在当前页面");
  });
})();
