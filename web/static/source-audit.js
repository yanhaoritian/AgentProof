(() => {
  "use strict";

  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  const TERMINAL = new Set(["COMPLETED", "FAILED", "CANCELLED"]);
  const STATUS = {
    QUEUED: "已接收，等待审计开始。",
    READING: "正在逐段阅读源码，整理业务理解与候选问题。",
    REVIEWING: "正在补读代码、寻找反证并复核问题。",
    REPORTING: "正在整理证据与报告。",
    COMPLETED: "报告已生成，请结合证据进行人工复核。",
    FAILED: "本次审计未能完整完成。这不代表你的项目测试失败。",
    CANCELLED: "已停止后续审阅。已完成的部分仍会保留。"
  };
  const STOP = {
    REVIEW_FINISHED: "本次计划阅读与复核已结束；不代表已找出全部缺陷。",
    NO_NEW_EVIDENCE: "复核没有提出新的可用证据，本次审计已结束；仍需人工核查。",
    FINDING_LIMIT: "已达到问题记录上限，剩余范围仍待检查。",
    AMBIGUOUS_MODEL_CALL: "一次模型调用的结果无法确认。为避免重复调用，系统已停止继续审阅。",
    SOURCE_CONTENT_UNAVAILABLE: "源码快照已不可用，无法继续补读；如需重新审计请重新上传。",
    SOURCE_REVIEW_UNAVAILABLE: "模型审查服务暂不可用，请联系维护者检查。已有证据不等于完整审阅。",
    SOURCE_REVIEW_DESCRIPTOR_MISMATCH: "模型配置与本次冻结配置不一致，已停止审阅。请联系维护者检查。",
    SOURCE_REVIEW_INVALID_OUTPUT: "模型返回的内容未通过结构或证据检查，不能据此形成可靠结论。",
    SOURCE_REVIEW_FAILED: "模型审查未能完成，请联系维护者检查。已有证据不等于完整审阅。",
    SOURCE_REVIEW_CAPACITY_LIMIT: "单组完整证据超出本轮容量，已保留已有报告；剩余范围需要拆小项目后继续审计。",
    INTERNAL_ERROR: "审计过程发生异常，请联系维护者检查。这不是项目测试失败。",
    COMPLETED: "本次计划阅读与复核已结束；不代表已找出全部缺陷。",
    REVIEW_COMPLETE: "本次计划阅读与复核已结束；不代表已找出全部缺陷。",
    COVERED: "本次可读范围已审阅；不代表已找出全部缺陷。",
    MAX_ROUNDS: "已达到轮次上限，未读部分仍待检查。",
    ROUND_LIMIT: "已达到轮次上限，未读部分仍待检查。",
    BUDGET_EXHAUSTED: "已达到预算上限，未读部分仍待检查。",
    BUDGET_LIMIT: "已达到预算上限，未读部分仍待检查。",
    TIME_LIMIT: "已达到时间上限，未读部分仍待检查。",
    WALL_TIME_LIMIT: "已达到时间上限，未读部分仍待检查。",
    CANCELLED: "用户已停止后续审阅。",
    USER_CANCELLED: "用户已停止后续审阅。",
    PROVIDER_ERROR: "模型服务暂时不可用，请联系维护者检查。已有证据不等于完整审阅。",
    PROVIDER_UNAVAILABLE: "模型服务暂时不可用，请联系维护者检查。已有证据不等于完整审阅。",
    INVALID_MODEL_OUTPUT: "模型返回的内容未通过结构或证据检查，不能据此形成可靠结论。",
    AMBIGUOUS_DELIVERY: "一次模型调用的结果无法确认。为避免重复调用，系统已停止继续审阅。",
    SOURCE_EXPIRED: "源码快照已到保留期限，无法继续补读；如需重新审计请重新上传。",
    SNAPSHOT_EXPIRED: "源码快照已到保留期限，无法继续补读；如需重新审计请重新上传。"
  };
  const VERIFICATION = {
    static_observation: "静态观察，不代表运行时故障",
    suspected: "AI 疑似问题，待确认",
    supported: "AI 复核后仍认为有依据，待人工确认",
    dismissed: "复核发现反证，不再作为待修复问题",
    unverified: "尚未完成复核"
  };
  const CATEGORY = {
    CONFIRMED_NOT_IMPLEMENTED: "存在未实现的静态证据",
    TEST_FAILURE: "外部测试记录中的失败（本系统未复现）",
    COVERAGE_GAP: "测试或覆盖证据缺口",
    CONTRACT_MISMATCH: "合同疑似不匹配",
    STATIC_RISK: "静态风险",
    DEPENDENCY_OR_BUILD_UNKNOWN: "依赖或构建尚未验证",
    HARNESS_ERROR: "审计过程异常",
    NOT_MEASURED: "尚未测量"
  };
  class SourceUiError extends Error {}

  const count = (value) => Number.isSafeInteger(value) && value >= 0 ? value : "未记录";
  const text = (value, fallback = "未提供") => typeof value === "string" && value ? value : fallback;
  const list = (value) => Array.isArray(value) ? value : [];
  const stopText = (value) => value ? (STOP[value] || "本次审计已停止；未覆盖部分仍待检查。请联系维护者核查停止原因。") : "";
  const errorText = (error, fallback) => error instanceof SourceUiError ? error.message : fallback;

  function errorMessage(status, payload) {
    const code = typeof payload?.detail === "string" ? payload.detail : payload?.detail?.code || payload?.code;
    if (typeof code === "string" && /SECRET|SENSITIVE|CREDENTIAL/.test(code)) {
      return "压缩包可能包含敏感信息，已拒绝接收。请移除凭据、环境配置和真实数据后重新选择文件。不要把这些内容发给维护者。";
    }
    if (typeof code === "string" && /CONSENT/.test(code)) {
      return "请先勾选源码处理与模型发送授权，再开始审计。";
    }
    if (code === "SOURCE_AUDIT_BUSY") return "当前正在审计的项目已达到上限，请等待已有任务完成后重试。";
    if (code === "SOURCE_CONTENT_UNAVAILABLE") return "源码或报告内容已不可用。如需重新审计，请重新上传已去除敏感信息的源码。";
    if (code === "SOURCE_AUDIT_DISABLED") return "源码审计暂不可用，请联系维护者开启本地功能并配置模型服务。无需在页面提供密钥。";
    if (code === "SOURCE_ORIGIN_REJECTED") return "当前页面地址与本地服务配置不一致。请通过维护者提供的本地入口重新打开后上传。";
    if (code === "SOURCE_MEMBER_TOO_LARGE") return "压缩包中的某个文件解压后超过单文件安全上限。请按页面提示移除非必要大文件，或合理拆分必要源码后重新打包；仅提高压缩率不能解决此限制。";
    if (status === 413 || typeof code === "string" && /SIZE|TOO_LARGE|LIMIT_EXCEEDED/.test(code)) {
      return "压缩包或解压内容超过安全上限。请移除依赖、构建产物及非必要文件后重新选择 ZIP。";
    }
    if (status === 404) return "未找到这次审计。请确认地址完整且来自当前本地环境。";
    if (status === 410) return "该内容已到保留期限。如需重新审计，请重新上传已去除敏感信息的源码。";
    if (status === 409) return "这次请求与已有记录冲突。请刷新进度；如要审计修改后的项目，请重新选择 ZIP。";
    if (status === 429) return "当前请求较多，请稍后重试；重试同一次上传不会主动创建新的审计。";
    if (status === 503 || typeof code === "string" && /DISABLED|PROVIDER_NOT_CONFIGURED/.test(code)) {
      return "源码审计暂不可用，请联系维护者检查功能开关和模型服务配置。无需在页面提供密钥。";
    }
    if (status === 400 || status === 415 || status === 422) {
      return "未能接收此压缩包。请使用普通 ZIP，仅保留必要源码；移除加密文件、链接、嵌套压缩包及敏感内容后重试。";
    }
    return "请求未完成，请稍后刷新进度或联系维护者。系统不会把这次异常计为你的项目测试失败。";
  }

  function addNode(document, parent, tag, value, className) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    if (className) node.className = className;
    parent.appendChild(node);
    return node;
  }

  function renderReport(document, container, report) {
    if (report?.report_version !== "source-audit-report.v1" || report.dynamic_tests !== "NOT_EXECUTED" || report.decision !== "NEEDS_REVIEW") {
      throw new SourceUiError("报告格式与只读审计合同不匹配，暂不展示结论。请联系维护者检查。");
    }
    container.replaceChildren();
    const evidence = new Map(list(report.evidence).map((item) => [item.evidence_id, item]));
    const evidenceLabel = (id) => {
      const item = evidence.get(id);
      return item ? `${text(item.path)} · 第 ${count(item.start_line)}–${count(item.end_line)} 行` : "对应证据位置未提供";
    };
    const section = (title) => {
      const node = addNode(document, container, "section", undefined, "report-panel");
      addNode(document, node, "h3", title);
      return node;
    };
    const summary = section("业务理解");
    addNode(document, summary, "p", text(report.business_summary, "当前尚未形成有充分证据的业务摘要。"));
    const summaryRefs = addNode(document, summary, "ul", undefined, "plain-list");
    list(report.business_summary_evidence_ids).forEach((id) => addNode(document, summaryRefs, "li", evidenceLabel(id)));

    const findings = section("问题与复核结果");
    if (list(report.findings).length === 0) {
      addNode(document, findings, "p", "本次没有形成可列出的问题。这不代表项目没有缺陷或功能已全部实现。");
    }
    list(report.findings).forEach((finding) => {
      const card = addNode(document, findings, "article", undefined, "subtle-card report-panel");
      const severity = {high: "高优先级", medium: "中优先级", low: "低优先级"}[finding.severity] || "优先级待确认";
      const origin = finding.origin === "rule" ? "规则观察" : "AI 判断";
      addNode(document, card, "p", `${origin} · ${severity} · ${CATEGORY[finding.category] || "代码审查问题"}`, "muted");
      addNode(document, card, "strong", text(finding.summary));
      addNode(document, card, "p", VERIFICATION[finding.verification] || "尚未完成复核");
      addNode(document, card, "p", `建议：${text(finding.recommendation, "请结合上下文进行人工复核。")}`);
      const refs = addNode(document, card, "ul", undefined, "plain-list");
      list(finding.evidence_ids).forEach((id) => addNode(document, refs, "li", evidenceLabel(id)));
    });

    const coverage = report.coverage || {};
    const scope = section("实际审阅范围");
    addNode(document, scope, "p", `已审阅 ${count(coverage.reviewed_chunks)} / ${count(coverage.total_chunks)} 个源码片段；已读完全部片段的文件 ${count(coverage.reviewed_files)} / ${count(coverage.total_files)} 个。`);
    addNode(document, scope, "p", "已审阅仅表示对应片段的模型响应通过结构验证；不是缺陷覆盖率。", "muted");
    const unread = new Set(list(coverage.unread_chunks));
    const coverageKnown = Array.isArray(coverage.unread_chunks)
      && coverage.total_chunks === evidence.size
      && coverage.reviewed_chunks === evidence.size - unread.size
      && Array.from(unread).every(id => evidence.has(id));
    const readItems = coverageKnown ? list(report.evidence).filter((item) => !unread.has(item.evidence_id)) : [];
    if (!coverageKnown) addNode(document, scope, "p", "片段清单与计数未能对齐，无法可靠列出已读范围；请联系维护者核查。");
    [["已读片段", readItems.map((item) => evidenceLabel(item.evidence_id))],
      ["未读片段", Array.from(unread, evidenceLabel)],
      ["排除文件", list(coverage.excluded_files).map((item) => `${text(item.path)} · ${excludedReason(item.reason)}`)]
    ].forEach(([label, values]) => {
      const details = addNode(document, scope, "details");
      addNode(document, details, "summary", `${label}（${values.length}）`);
      const lines = addNode(document, details, "ul", undefined, "plain-list");
      if (values.length === 0) addNode(document, lines, "li", "无");
      values.forEach((value) => addNode(document, lines, "li", value));
    });

    const methodology = report.methodology || {};
    const method = section("审计过程与停止原因");
    addNode(document, method, "p", `完成 ${count(methodology.completed_rounds)} 轮，其中复核 ${count(methodology.review_rounds)} 轮。`);
    addNode(document, method, "p", stopText(methodology.stop_reason) || "未记录停止原因，请联系维护者核查。");
    addNode(document, method, "p", `预算预约 ${count(methodology.budget_reserved_units)} 单位，不等于实际 Token 或费用。`);
    const measured = methodology.usage_status === "MEASURED" && Number.isSafeInteger(methodology.actual_input_tokens) && Number.isSafeInteger(methodology.actual_output_tokens);
    addNode(document, method, "p", measured
      ? `供应商报告输入 ${count(methodology.actual_input_tokens)} Token、输出 ${count(methodology.actual_output_tokens)} Token。费用未测量。`
      : "实际 Token 用量：未测量。供应商未提供完整用量，不用预算预约代替实际消费。");
    const limits = section("能力局限与后续行动");
    const limitations = addNode(document, limits, "ul", undefined, "plain-list");
    list(report.limitations).forEach((value) => addNode(document, limitations, "li", text(value)));
    addNode(document, limitations, "li", "请人工核对问题，再在你自己的安全测试环境运行测试验证；本次动态测试未执行。");
    const provenance = addNode(document, container, "details", undefined, "report-panel");
    addNode(document, provenance, "summary", "报告来源标识");
    addNode(document, provenance, "p", `源码 ZIP 校验值：${text(report.archive_sha256)}`, "mono report-json");
  }

  function excludedReason(value) {
    const reasons = {
      UNSUPPORTED_FORMAT: "暂不支持该文件格式；请保留受支持的源码，必要说明可另存为 UTF-8 文本。",
      NOT_UTF8_TEXT: "不是 UTF-8 文本；请在本地转换为 UTF-8 编码后重新打包。",
      BINARY_OR_CONTROL_CHARACTERS: "包含二进制内容或控制字符；请移除非源码文件，文本请清理控制字符后重新打包。",
      LINE_EXCEEDS_CHUNK_LIMIT: "单行超过 4000 个字符；请合理拆分长行，避免上传压缩生成的代码文件。",
      GENERATED_OR_VENDOR_DIRECTORY: "属于生成产物或第三方依赖目录；请移除这些目录，仅保留需要审阅的项目源码。",
      BINARY: "二进制文件，不进行文本审阅", BINARY_FILE: "二进制文件，不进行文本审阅",
      UNSUPPORTED_TYPE: "暂不支持的文件类型", UNSUPPORTED_EXTENSION: "暂不支持的文件类型",
      NON_UTF8: "不是支持的 UTF-8 文本", EMPTY: "空文件", EMPTY_FILE: "空文件",
      GENERATED: "生成或依赖文件，未纳入审阅", IGNORED_DIRECTORY: "生成或依赖目录，未纳入审阅"
    };
    return reasons[value] || (typeof value === "string" && /[\u3400-\u9fff]/.test(value) ? value : "未纳入可读源码范围");
  }

  function createController(document, environment = globalThis) {
    const root = document.getElementById("source-audit");
    if (!root) return null;
    const node = (id) => document.getElementById(`source-${id}`);
    let auditId = null;
    let uploadKey = null;
    let cancelKey = null;
    let timer = null;
    let failures = 0;
    let busy = false;
    let polling = false;
    let reportLoaded = false;
    const enabled = root.dataset.enabled === "true";
    const maxZipBytes = Number(root.dataset.maxZipBytes);
    const message = (value) => { node("message").textContent = value; };
    const newKey = () => {
      if (typeof environment.crypto?.randomUUID !== "function") throw new SourceUiError("浏览器不支持安全请求标识，请使用新版浏览器打开本地地址。");
      return `source-audit-${environment.crypto.randomUUID()}`;
    };
    const setBusy = (value) => {
      busy = value;
      node("audit-form").setAttribute("aria-busy", value ? "true" : "false");
      ["zip", "consent", "start"].forEach((id) => { node(id).disabled = value || !enabled || auditId !== null; });
    };
    const request = async (path, options = {}) => {
      let response;
      try {
        response = await environment.fetch(path, {
          credentials: "same-origin", cache: "no-store", redirect: "error", ...options,
          headers: {Accept: "application/json", ...options.headers}
        });
      } catch (_) {
        throw new SourceUiError("与本地服务的连接中断。请留在本页重试同一次上传，或刷新已有任务进度；不要重复新建审计。");
      }
      let payload = {};
      try { payload = await response.json(); } catch (_) { /* Never render transport bodies. */ }
      if (!response.ok) throw new SourceUiError(errorMessage(response.status, payload));
      return payload;
    };
    const showProgress = (payload) => {
      if (!Object.hasOwn(STATUS, payload.status)) throw new SourceUiError("审计状态暂时无法识别，请联系维护者检查。不会将未知状态当成已完成。");
      node("progress").hidden = false;
      node("status").textContent = STATUS[payload.status];
      node("read-count").textContent = `${count(payload.reviewed_chunks)} / ${count(payload.total_chunks)} 个源码片段`;
      node("round-count").textContent = `${count(payload.completed_rounds)} 轮`;
      node("budget").textContent = `${count(payload.budget_reserved_units)} 单位（不是实际用量）`;
      const limits = payload.limits || {};
      node("limits").textContent = `${count(limits.max_rounds)} 轮 · ${count(limits.wall_seconds)} 秒 · ${count(limits.budget_units)} 预算单位`;
      node("stop-reason").textContent = stopText(payload.stop_reason);
      node("cancel-container").hidden = TERMINAL.has(payload.status);
      node("new").hidden = !TERMINAL.has(payload.status);
      return TERMINAL.has(payload.status);
    };
    const poll = async () => {
      if (!auditId || polling) return;
      environment.clearTimeout(timer);
      polling = true;
      node("refresh").disabled = true;
      try {
        const payload = await request(`/v1/source-audits/${auditId}`);
        const terminal = showProgress(payload);
        if (payload.report_available && !reportLoaded) {
          const report = await request(`/v1/source-audits/${auditId}/report`);
          if (report.audit_id !== auditId) throw new SourceUiError("报告与当前审计标识不一致，暂不展示。请联系维护者核查。");
          renderReport(document, node("report-body"), report);
          node("report").hidden = false;
          node("download").href = `/v1/source-audits/${auditId}/report`;
          node("download-container").hidden = false;
          reportLoaded = true;
        }
        failures = 0;
        message(terminal
          ? (reportLoaded ? "请查看本次报告及未覆盖范围。" : "本次尚无可用报告，请查看停止原因；如有疑问请联系维护者。")
          : "审计正在后台进行，无需继续操作。");
        if (!terminal || payload.status === "COMPLETED" && !payload.report_available) timer = environment.setTimeout(poll, 2500);
      } catch (error) {
        failures += 1;
        message(`${errorText(error, "进度或报告暂时无法显示，请稍后刷新或联系维护者。")} ${failures >= 3 ? "自动刷新已暂停，可点击“刷新进度”继续。" : "正在等待恢复连接，不会重新上传。"}`);
        if (failures < 3) timer = environment.setTimeout(poll, 4000);
      } finally {
        polling = false;
        node("refresh").disabled = false;
      }
    };
    const start = async (event) => {
      event?.preventDefault();
      if (busy || auditId || !enabled) return;
      const file = node("zip").files?.[0];
      if (!file || !/\.zip$/i.test(file.name)) { message("请先选择一个项目 ZIP 压缩包。"); return; }
      if (!Number.isSafeInteger(maxZipBytes) || maxZipBytes <= 0) { message("页面未提供有效的上传上限，请刷新页面或联系维护者检查。"); return; }
      if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > maxZipBytes) { message(`请选择不超过 ${maxZipBytes / (1024 * 1024)} MiB 的非空 ZIP。上传容量不等于 AI 可读文本容量，请按页面提示精简源码后重新打包。`); return; }
      if (!node("consent").checked) { message("请先确认源码处理权、移除敏感数据，并勾选模型发送授权。"); return; }
      try {
        uploadKey = uploadKey || newKey();
        setBusy(true);
        message("正在上传并进行安全筛查，请保持页面打开。网络中断后可在本页重试同一次上传。");
        const payload = await request("/v1/source-audits", {
          method: "POST",
          headers: {"Content-Type": "application/zip", "Idempotency-Key": uploadKey, "X-Source-Consent": "screened-source-ai-v1"},
          body: file
        });
        if (!UUID.test(payload.id)) throw new SourceUiError("上传响应未提供有效的审计标识，请留在本页重试同一次请求。");
        auditId = payload.id.toLowerCase();
        const location = new URL(environment.location.href);
        location.search = `?audit=${encodeURIComponent(auditId)}`;
        location.hash = "";
        environment.history.replaceState(null, "", location.pathname + location.search);
        node("progress").hidden = false;
        await poll();
      } catch (error) {
        message(errorText(error, "上传未完成。请留在本页重试，将继续使用相同请求标识，不会主动重复创建任务。"));
      } finally { setBusy(false); }
    };
    const cancel = async () => {
      if (!auditId) return;
      node("cancel").disabled = true;
      try {
        cancelKey = cancelKey || newKey();
        await request(`/v1/source-audits/${auditId}/cancel`, {
          method: "POST", headers: {"Content-Type": "application/json", "Idempotency-Key": cancelKey}, body: "{}"
        });
        message("已请求停止后续审阅，正在读取最终状态。");
        await poll();
      } catch (error) { message(errorText(error, "停止请求未确认，请刷新进度后重试。")); }
      finally { node("cancel").disabled = false; }
    };
    node("audit-form").addEventListener("submit", start);
    node("zip").addEventListener("change", () => { uploadKey = null; message(""); });
    node("cancel").addEventListener("click", cancel);
    node("refresh").addEventListener("click", () => { failures = 0; poll(); });
    const candidate = new URL(environment.location.href).searchParams.get("audit");
    if (candidate) {
      if (UUID.test(candidate)) { auditId = candidate.toLowerCase(); setBusy(false); node("progress").hidden = false; poll(); }
      else message("审计地址不完整或格式不正确，请使用原来的完整页面地址。");
    }
    return {start, poll, cancel};
  }

  if (typeof module !== "undefined" && module.exports) module.exports = {createController, renderReport, errorMessage, stopText};
  if (typeof document !== "undefined") createController(document);
})();
