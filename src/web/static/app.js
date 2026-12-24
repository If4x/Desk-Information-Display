(() => {
  let currentConfig = null;
  let designerPreviewView = "weather";
  let receiptSectionOrder = ["weather", "calendar", "chores", "notes"];

  const SECTION_META = {
    weather: { label: "Weather Summary", flag: "show_weather" },
    calendar: { label: "Today's Calendar Events", flag: "show_calendar" },
    chores: { label: "Today's Chores & Tasks", flag: "show_chores" },
    notes: { label: "Custom Note / Quote", flag: "show_notes" },
  };

  function showToast(msg, duration = 2600) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add("hidden"), duration);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        detail = j.detail || detail;
      } catch {}
      throw new Error(detail);
    }
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) return res.json();
    return res;
  }

  function bustUrl(path) {
    const sep = path.includes("?") ? "&" : "?";
    return `${path}${sep}_t=${Date.now()}`;
  }

  function refreshPreviews() {
    document.getElementById("sim-screen-img").src = bustUrl("/api/screen/preview.png");
    document.getElementById("designer-screen-img").src = bustUrl(
      `/api/screen/preview.png?view=${designerPreviewView}`
    );
    const rUrl = bustUrl("/api/receipt/preview.png");
    document.getElementById("sim-receipt-img").src = rUrl;
    document.getElementById("designer-receipt-img").src = rUrl;
  }

  // -------------------- Tabs --------------------
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  // -------------------- Simulator Controls --------------------
  document.getElementById("btn-hw-press").addEventListener("click", async () => {
    try {
      const data = await api("/api/screen/button", { method: "POST" });
      showToast(`Button pressed → ${data.active_view}`);
      refreshPreviews();
      loadStatus();
    } catch (e) {
      showToast(`Error: ${e.message}`);
    }
  });

  document.querySelectorAll("[data-view]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const data = await api(`/api/screen/view/${btn.dataset.view}`, { method: "POST" });
        showToast(`Switched view → ${data.active_view}`);
        refreshPreviews();
        loadStatus();
      } catch (e) {
        showToast(`Error: ${e.message}`);
      }
    });
  });

  document.getElementById("btn-force-refresh").addEventListener("click", async () => {
    try {
      showToast("Syncing weather, calendar & tasks...");
      await api("/api/screen/refresh", { method: "POST" });
      refreshPreviews();
      loadStatus();
      showToast("Display refreshed!");
    } catch (e) {
      showToast(`Refresh failed: ${e.message}`);
    }
  });

  async function triggerMorningPrint() {
    try {
      showToast("Generating & printing morning receipt...");
      const job = await api("/api/receipt/print/morning", { method: "POST" });
      showToast(job.success ? "Morning receipt printed!" : `Print error: ${job.error_message}`);
      loadHistory();
      loadStatus();
    } catch (e) {
      showToast(`Print failed: ${e.message}`);
    }
  }

  document.getElementById("btn-print-morning").addEventListener("click", triggerMorningPrint);
  document.getElementById("btn-designer-print-morning").addEventListener("click", triggerMorningPrint);
  document.getElementById("btn-reload-history").addEventListener("click", loadHistory);

  async function loadHistory() {
    const container = document.getElementById("print-history-list");
    try {
      const items = await api("/api/receipt/history?limit=16");
      if (!items.length) {
        container.innerHTML = '<p class="muted">No receipts printed yet. Click "Print Now" above to simulate a receipt!</p>';
        return;
      }
      container.innerHTML = items
        .map(
          (item) => `
          <div class="history-card" data-file="${item.preview_file}" data-title="${escapeHtml(item.title)}">
            <img src="/api/receipt/history/${item.preview_file}" alt="${escapeHtml(item.title)}" loading="lazy" />
            <div class="history-meta">
              <strong>${escapeHtml(item.title)}</strong>
              <div>${item.source} • ${item.success ? "OK" : "FAILED"}</div>
              <div class="muted">${new Date(item.timestamp).toLocaleString()}</div>
            </div>
          </div>`
        )
        .join("");

      container.querySelectorAll(".history-card").forEach((card) => {
        card.addEventListener("click", () => {
          document.getElementById("modal-receipt-title").textContent = card.dataset.title;
          document.getElementById("modal-receipt-img").src = `/api/receipt/history/${card.dataset.file}`;
          document.getElementById("modal-receipt").classList.remove("hidden");
        });
      });
    } catch (e) {
      container.innerHTML = `<p class="muted">Failed to load print history: ${e.message}</p>`;
    }
  }

  // Modal close
  document.getElementById("modal-close").addEventListener("click", () => {
    document.getElementById("modal-receipt").classList.add("hidden");
  });
  document.querySelector("#modal-receipt .modal-backdrop").addEventListener("click", () => {
    document.getElementById("modal-receipt").classList.add("hidden");
  });

  // -------------------- Screen Designer --------------------
  document.querySelectorAll("[data-preview-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      designerPreviewView = btn.dataset.previewView;
      document.getElementById("designer-screen-img").src = bustUrl(
        `/api/screen/preview.png?view=${designerPreviewView}`
      );
    });
  });

  const screenForm = document.getElementById("form-screen-design");
  screenForm.elements.font_scale.addEventListener("input", (e) => {
    document.getElementById("val-screen-scale").textContent = Number(e.target.value).toFixed(2);
  });

  async function runCitySearch(queryInputId, resultsBoxId, targetFormEl) {
    const q = document.getElementById(queryInputId).value.trim();
    if (!q) return;
    const box = document.getElementById(resultsBoxId);
    box.innerHTML = '<span class="muted">Searching...</span>';
    try {
      const hits = await api(`/api/weather/search?q=${encodeURIComponent(q)}`);
      if (!hits.length) {
        box.innerHTML = '<span class="muted">No cities found.</span>';
        return;
      }
      box.innerHTML = hits
        .map(
          (c, i) => `
          <button type="button" class="city-option" data-idx="${i}">
            <strong>${escapeHtml(c.name)}</strong> ${c.admin1 ? "— " + escapeHtml(c.admin1) : ""} (${escapeHtml(c.country)})
            <span class="muted">[${c.latitude.toFixed(3)}, ${c.longitude.toFixed(3)}]</span>
          </button>`
        )
        .join("");
      box.querySelectorAll(".city-option").forEach((btn) => {
        btn.addEventListener("click", () => {
          const hit = hits[Number(btn.dataset.idx)];
          const f = targetFormEl.elements;
          f.w_location_name.value = hit.name;
          f.w_latitude.value = hit.latitude;
          f.w_longitude.value = hit.longitude;
          box.innerHTML = "";
          showToast(`Selected ${hit.name}. Click Save to apply.`);
        });
      });
    } catch (e) {
      box.innerHTML = `<span class="muted">Search error: ${e.message}</span>`;
    }
  }

  document.getElementById("btn-designer-city-search").addEventListener("click", () => {
    runCitySearch("designer-city-query", "designer-city-results", screenForm);
  });

  screenForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = screenForm.elements;
    const screenPayload = {
      date_format: f.date_format.value,
      refresh_interval_minutes: Number(f.refresh_interval_minutes.value),
      auto_return_seconds: Number(f.auto_return_seconds.value),
      font_scale: Number(f.font_scale.value),
      show_weather_forecast: f.show_weather_forecast.checked,
      forecast_days: Number(f.forecast_days.value),
      calendar_days: Number(f.calendar_days.value),
      calendar_start_hour: Number(f.calendar_start_hour.value),
      calendar_end_hour: Number(f.calendar_end_hour.value),
      max_calendar_events: Number(f.max_calendar_events.value),
      show_event_location: f.show_event_location.checked,
      show_completed_chores: f.show_completed_chores.checked,
      show_chore_source_badge: f.show_chore_source_badge.checked,
      max_chores_display: Number(f.max_chores_display.value),
      max_status_errors: Number(f.max_status_errors.value),
    };
    const weatherPayload = {
      ...(currentConfig?.weather || {}),
      location_name: f.w_location_name.value.trim(),
      latitude: Number(f.w_latitude.value),
      longitude: Number(f.w_longitude.value),
      unit: f.w_unit.value,
    };
    try {
      await api("/api/config/screen", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(screenPayload),
      });
      await api("/api/config/weather", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(weatherPayload),
      });
      await loadConfig();
      refreshPreviews();
      showToast("Screen design & weather location saved!");
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  });

  // -------------------- Receipt Designer --------------------
  const receiptForm = document.getElementById("form-receipt-design");
  receiptForm.elements.font_scale.addEventListener("input", (e) => {
    document.getElementById("val-receipt-scale").textContent = Number(e.target.value).toFixed(2);
  });

  function renderReceiptSectionList(receiptCfg) {
    receiptSectionOrder = [...(receiptCfg.section_order || ["weather", "calendar", "chores", "notes"])];
    const container = document.getElementById("receipt-sections-order");
    container.innerHTML = receiptSectionOrder
      .map((key, idx) => {
        const meta = SECTION_META[key];
        const checked = receiptCfg[meta.flag] ? "checked" : "";
        return `
          <div class="order-item" data-sec="${key}">
            <label class="inline-check">
              <input type="checkbox" data-flag="${meta.flag}" ${checked} />
              ${meta.label}
            </label>
            <div class="btn-row">
              <button type="button" class="btn btn-sm" data-move="-1" ${idx === 0 ? "disabled" : ""}>↑</button>
              <button type="button" class="btn btn-sm" data-move="1" ${idx === receiptSectionOrder.length - 1 ? "disabled" : ""}>↓</button>
            </div>
          </div>`;
      })
      .join("");

    container.querySelectorAll("[data-move]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = btn.closest(".order-item");
        const key = item.dataset.sec;
        const delta = Number(btn.dataset.move);
        const i = receiptSectionOrder.indexOf(key);
        const j = i + delta;
        if (j < 0 || j >= receiptSectionOrder.length) return;
        // Preserve current checkbox states before re-rendering
        const snap = { ...currentConfig.receipt, section_order: receiptSectionOrder };
        container.querySelectorAll("input[data-flag]").forEach((cb) => {
          snap[cb.dataset.flag] = cb.checked;
        });
        [receiptSectionOrder[i], receiptSectionOrder[j]] = [receiptSectionOrder[j], receiptSectionOrder[i]];
        snap.section_order = receiptSectionOrder;
        renderReceiptSectionList(snap);
      });
    });
  }

  receiptForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = receiptForm.elements;
    const flags = {};
    document.querySelectorAll("#receipt-sections-order input[data-flag]").forEach((cb) => {
      flags[cb.dataset.flag] = cb.checked;
    });
    const payload = {
      morning_print_enabled: f.morning_print_enabled.checked,
      morning_print_time: f.morning_print_time.value || "07:00",
      header_title: f.header_title.value,
      header_subtitle: f.header_subtitle.value,
      show_date: f.show_date.checked,
      date_format: f.date_format.value,
      divider_style: f.divider_style.value,
      font_scale: Number(f.font_scale.value),
      checkbox_style: f.checkbox_style.value,
      section_order: receiptSectionOrder,
      show_weather: Boolean(flags.show_weather),
      show_calendar: Boolean(flags.show_calendar),
      show_chores: Boolean(flags.show_chores),
      show_notes: Boolean(flags.show_notes),
      custom_note: f.custom_note.value,
      footer_text: f.footer_text.value,
    };
    try {
      await api("/api/config/receipt", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await loadConfig();
      refreshPreviews();
      loadStatus();
      showToast("Receipt design saved!");
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  });

  // -------------------- Bot Command Templates Studio --------------------
  let commandTemplates = [];
  let activeTemplateId = "";
  let tplPreviewTimer = null;

  const tplForm = document.getElementById("form-command-template");
  tplForm.elements.font_scale.addEventListener("input", (e) => {
    document.getElementById("val-tpl-scale").textContent = Number(e.target.value).toFixed(2);
    scheduleTemplatePreview();
  });

  function renderParamRow(param = { name: "", short: "", default: "", description: "" }) {
    const row = document.createElement("div");
    row.className = "param-row";
    row.innerHTML = `
      <input type="text" class="p-name" placeholder="name (e.g. days)" value="${escapeHtml(param.name)}" />
      <input type="text" class="p-short" placeholder="-f" maxlength="1" value="${escapeHtml(param.short)}" />
      <input type="text" class="p-default" placeholder="default" value="${escapeHtml(param.default)}" />
      <input type="text" class="p-desc" placeholder="description for /help" value="${escapeHtml(param.description)}" />
      <button type="button" class="btn btn-sm btn-danger p-del" title="Remove">×</button>
    `;
    row.querySelector(".p-del").addEventListener("click", () => {
      row.remove();
      scheduleTemplatePreview();
    });
    row.querySelectorAll("input").forEach((inp) => inp.addEventListener("input", scheduleTemplatePreview));
    document.getElementById("tpl-params-list").appendChild(row);
  }

  document.getElementById("btn-add-param").addEventListener("click", () => {
    renderParamRow();
  });

  function readTemplateForm() {
    const f = tplForm.elements;
    const params = [];
    document.querySelectorAll("#tpl-params-list .param-row").forEach((row) => {
      const name = row.querySelector(".p-name").value.trim().toLowerCase();
      if (!name) return;
      params.push({
        name,
        short: row.querySelector(".p-short").value.trim().slice(0, 1).toLowerCase(),
        default: row.querySelector(".p-default").value,
        description: row.querySelector(".p-desc").value.trim(),
      });
    });
    return {
      id: f.tpl_id.value.trim(),
      command: f.command.value.trim().replace(/^\/+/, "").toLowerCase() || "custom",
      name: f.name.value.trim() || "Custom Template",
      description: f.description.value.trim(),
      usage: f.usage.value.trim(),
      enabled: f.enabled.checked,
      header_title: f.header_title.value,
      header_subtitle: f.header_subtitle.value,
      show_date: f.show_date.checked,
      divider_style: f.divider_style.value,
      font_scale: Number(f.font_scale.value) || 1.0,
      footer_text: f.footer_text.value,
      parameters: params,
      body: f.body.value,
    };
  }

  function populateTemplateForm(tpl) {
    activeTemplateId = tpl.id || "";
    const f = tplForm.elements;
    f.tpl_id.value = tpl.id || "";
    f.command.value = tpl.command || "";
    f.name.value = tpl.name || "";
    f.description.value = tpl.description || "";
    f.usage.value = tpl.usage || "";
    f.enabled.checked = tpl.enabled !== false;
    f.header_title.value = tpl.header_title || "";
    f.header_subtitle.value = tpl.header_subtitle || "";
    f.show_date.checked = Boolean(tpl.show_date);
    f.divider_style.value = tpl.divider_style || "dashed";
    f.font_scale.value = tpl.font_scale || 1.0;
    document.getElementById("val-tpl-scale").textContent = Number(tpl.font_scale || 1.0).toFixed(2);
    f.footer_text.value = tpl.footer_text || "";
    f.body.value = tpl.body || "";

    const pList = document.getElementById("tpl-params-list");
    pList.innerHTML = "";
    (tpl.parameters || []).forEach((p) => renderParamRow(p));

    document.getElementById("tpl-cli-prefix").textContent = `/${tpl.command || "command"}`;

    // Suggest a helpful sample test arg string per command
    const sampleArgsMap = {
      weather: "week",
      reminders: "today",
      calendar: "3",
      message: '--title "QUICK NOTE" Hello from Telegram!',
      ascii: "Coffee Time!",
    };
    document.getElementById("tpl-test-args").value = sampleArgsMap[tpl.command] ?? "";
    renderTemplateChips();
    renderTemplatePreviewNow();
  }

  function renderTemplateChips() {
    const box = document.getElementById("template-list");
    if (!commandTemplates.length) {
      box.innerHTML = '<span class="muted">No templates yet. Click "+ New Template" to create one.</span>';
      return;
    }
    box.innerHTML = commandTemplates
      .map(
        (t) => `
        <button type="button" class="tpl-chip ${t.id === activeTemplateId ? "active" : ""} ${t.enabled ? "" : "disabled"}" data-tpl-id="${t.id}">
          <code>/${escapeHtml(t.command)}</code>
          <span>${escapeHtml(t.name)}</span>
        </button>`
      )
      .join("");
    box.querySelectorAll(".tpl-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        const found = commandTemplates.find((t) => t.id === btn.dataset.tplId);
        if (found) populateTemplateForm(found);
      });
    });
  }

  async function loadTemplates(selectId = null) {
    try {
      commandTemplates = await api("/api/templates");
      const helpRes = await api("/api/templates/help");
      document.getElementById("tpl-help-preview").textContent = helpRes.help_text || "";
      renderTemplateChips();
      const target =
        (selectId && commandTemplates.find((t) => t.id === selectId)) ||
        (activeTemplateId && commandTemplates.find((t) => t.id === activeTemplateId)) ||
        commandTemplates[0];
      if (target) populateTemplateForm(target);
    } catch (e) {
      showToast(`Failed loading templates: ${e.message}`);
    }
  }

  async function renderTemplatePreviewNow() {
    const tpl = readTemplateForm();
    document.getElementById("tpl-cli-prefix").textContent = `/${tpl.command || "command"}`;
    const testArgs = document.getElementById("tpl-test-args").value;
    const pillsBox = document.getElementById("tpl-parsed-pills");
    try {
      const res = await api("/api/templates/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ template: tpl, args: testArgs, sender: "Web UI" }),
      });
      document.getElementById("tpl-preview-img").src = `data:image/png;base64,${res.image_base64}`;
      const skip = new Set(["date", "date_long", "time", "command", "sender"]);
      const entries = Object.entries(res.parsed_args || {}).filter(([k, v]) => !skip.has(k) && v !== "");
      pillsBox.innerHTML = entries.length
        ? entries.map(([k, v]) => `<span class="pill">${escapeHtml(k)}=${escapeHtml(v)}</span>`).join("")
        : '<span class="muted">No CLI attributes passed (using defaults)</span>';
    } catch (e) {
      pillsBox.innerHTML = `<span class="muted">Preview error: ${escapeHtml(e.message)}</span>`;
    }
  }

  function scheduleTemplatePreview() {
    clearTimeout(tplPreviewTimer);
    tplPreviewTimer = setTimeout(renderTemplatePreviewNow, 380);
  }

  tplForm.addEventListener("input", scheduleTemplatePreview);
  document.getElementById("tpl-test-args").addEventListener("input", scheduleTemplatePreview);
  document.getElementById("btn-tpl-render-preview").addEventListener("click", renderTemplatePreviewNow);

  document.getElementById("btn-new-template").addEventListener("click", () => {
    populateTemplateForm({
      id: "",
      command: "custom",
      name: "New Command Template",
      description: "Describe what this command prints",
      usage: "/custom [text]",
      enabled: true,
      header_title: "CUSTOM RECEIPT",
      header_subtitle: "",
      show_date: true,
      divider_style: "dashed",
      font_scale: 1.0,
      footer_text: "",
      parameters: [{ name: "text", short: "t", default: "Hello!", description: "Custom text" }],
      body: "{text}",
    });
    tplForm.elements.command.focus();
  });

  document.querySelectorAll("[data-insert-snippet]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ta = document.getElementById("tpl-body");
      const snippet = btn.dataset.insertSnippet;
      const start = ta.selectionStart ?? ta.value.length;
      const end = ta.selectionEnd ?? ta.value.length;
      const prefix = start > 0 && ta.value[start - 1] !== "\n" ? "\n" : "";
      ta.value = ta.value.slice(0, start) + prefix + snippet + "\n" + ta.value.slice(end);
      ta.focus();
      scheduleTemplatePreview();
    });
  });

  tplForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = readTemplateForm();
    try {
      const saved = await api("/api/templates", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast(`Saved /${saved.command} template!`);
      await loadTemplates(saved.id);
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  });

  document.getElementById("btn-delete-template").addEventListener("click", async () => {
    const id = tplForm.elements.tpl_id.value.trim();
    if (!id) {
      showToast("This template has not been saved yet.");
      return;
    }
    try {
      await api(`/api/templates/${encodeURIComponent(id)}`, { method: "DELETE" });
      showToast("Template deleted.");
      activeTemplateId = "";
      await loadTemplates();
    } catch (err) {
      showToast(`Delete failed: ${err.message}`);
    }
  });

  document.getElementById("btn-tpl-test-print").addEventListener("click", async () => {
    const tpl = readTemplateForm();
    const testArgs = document.getElementById("tpl-test-args").value;
    try {
      showToast(`Running /${tpl.command} and printing...`);
      const job = await api("/api/templates/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ template: tpl, args: testArgs, sender: "Web UI" }),
      });
      showToast(job.success ? `Printed /${tpl.command}!` : `Print failed: ${job.error_message}`);
      loadHistory();
      loadStatus();
    } catch (err) {
      showToast(`Print failed: ${err.message}`);
    }
  });

  // -------------------- Chores & iCloud Webhook --------------------
  document.getElementById("webhook-url").textContent = `${window.location.origin}/api/tasks/webhook`;

  document.getElementById("chore-recurrence").addEventListener("change", (e) => {
    document.getElementById("weekly-days-picker").classList.toggle("hidden", e.target.value !== "weekly");
  });

  document.getElementById("btn-reload-tasks").addEventListener("click", loadTasks);

  async function loadTasks() {
    try {
      const data = await api("/api/tasks");
      const todayEl = document.getElementById("today-tasks-list");
      const rulesEl = document.getElementById("local-rules-list");

      if (!data.today.length) {
        todayEl.innerHTML = '<p class="muted">No chores or tasks due today.</p>';
      } else {
        todayEl.innerHTML = data.today
          .map(
            (t) => `
            <div class="task-row ${t.completed ? "done" : ""}">
              <div class="task-left">
                <input type="checkbox" ${t.completed ? "checked" : ""} data-toggle-task="${t.id}" />
                <div>
                  <div class="task-title"><strong>${escapeHtml(t.title)}</strong></div>
                  <div class="task-meta">${escapeHtml(t.notes || "")} ${t.due_time ? " • " + t.due_time : ""}</div>
                </div>
              </div>
              <span class="pill">${escapeHtml(t.source === "local" ? t.recurrence : t.source)}</span>
            </div>`
          )
          .join("");
      }

      todayEl.querySelectorAll("[data-toggle-task]").forEach((cb) => {
        cb.addEventListener("change", async () => {
          await api(`/api/tasks/${cb.dataset.toggleTask}/toggle`, { method: "POST" });
          await loadTasks();
          refreshPreviews();
        });
      });

      if (!data.local_rules.length) {
        rulesEl.innerHTML = '<p class="muted">No local recurring chore rules defined.</p>';
      } else {
        rulesEl.innerHTML = data.local_rules
          .map(
            (r) => `
            <div class="task-row">
              <div>
                <strong>${escapeHtml(r.title)}</strong>
                <div class="task-meta">${escapeHtml(r.recurrence)} ${r.due_time ? "• " + r.due_time : ""}</div>
              </div>
              <button class="btn btn-sm btn-danger" data-del-chore="${r.id}">Delete</button>
            </div>`
          )
          .join("");
      }

      rulesEl.querySelectorAll("[data-del-chore]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await api(`/api/tasks/local/${btn.dataset.delChore}`, { method: "DELETE" });
          showToast("Chore removed");
          await loadTasks();
          refreshPreviews();
        });
      });
    } catch (e) {
      showToast(`Failed loading tasks: ${e.message}`);
    }
  }

  document.getElementById("form-add-chore").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    const days = Array.from(document.querySelectorAll("#weekly-days-picker input:checked")).map((c) => Number(c.value));
    try {
      await api("/api/tasks/local", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: f.title.value,
          notes: f.notes.value,
          recurrence: f.recurrence.value,
          days_of_week: days,
          due_time: f.due_time.value || null,
        }),
      });
      e.target.reset();
      document.getElementById("weekly-days-picker").classList.add("hidden");
      showToast("Chore added!");
      await loadTasks();
      refreshPreviews();
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  });

  document.getElementById("btn-test-webhook").addEventListener("click", async () => {
    try {
      const apiKey = currentConfig?.icloud?.webhook_api_key || "";
      const res = await api("/api/tasks/webhook", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": apiKey },
        body: JSON.stringify({
          tasks: [
            { title: "Buy fresh coffee beans", due_time: "11:00", list_name: "iCloud" },
            { title: "Check package delivery", notes: "Synced via Shortcuts webhook", list_name: "iCloud" },
          ],
        }),
      });
      showToast(`Synced ${res.synced} webhook tasks!`);
      await loadTasks();
      refreshPreviews();
      loadStatus();
    } catch (e) {
      showToast(`Webhook test failed: ${e.message}`);
    }
  });

  // -------------------- Print Lab & Telegram --------------------
  document.getElementById("form-print-text").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target.elements;
    try {
      const job = await api("/api/receipt/print/text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: f.title.value, sender: f.sender.value, text: f.text.value }),
      });
      showToast(job.success ? "Printed text receipt!" : `Error: ${job.error_message}`);
      loadHistory();
    } catch (err) {
      showToast(`Print failed: ${err.message}`);
    }
  });

  const imgForm = document.getElementById("form-print-image");
  imgForm.elements.contrast.addEventListener("input", (e) => {
    document.getElementById("val-img-contrast").textContent = Number(e.target.value).toFixed(2);
  });
  imgForm.elements.brightness.addEventListener("input", (e) => {
    document.getElementById("val-img-brightness").textContent = Number(e.target.value).toFixed(2);
  });

  document.getElementById("btn-preview-dither").addEventListener("click", async () => {
    if (!imgForm.elements.file.files.length) {
      showToast("Select an image first.");
      return;
    }
    const fd = new FormData(imgForm);
    try {
      const res = await api("/api/receipt/preview/image", { method: "POST", body: fd });
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      document.getElementById("dither-preview-img").src = url;
      document.getElementById("dither-preview-wrap").classList.remove("hidden");
    } catch (e) {
      showToast(`Preview failed: ${e.message}`);
    }
  });

  imgForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(imgForm);
    try {
      const job = await api("/api/receipt/print/image", { method: "POST", body: fd });
      showToast(job.success ? "Image converted to B&W & printed!" : `Error: ${job.error_message}`);
      loadHistory();
    } catch (err) {
      showToast(`Image print failed: ${err.message}`);
    }
  });

  document.getElementById("form-telegram").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!currentConfig) return;
    const f = e.target.elements;
    const ids = f.allowed_chat_ids.value
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s !== "" && !Number.isNaN(Number(s)))
      .map((s) => Number(s));

    const updated = structuredClone(currentConfig);
    updated.telegram = {
      enabled: f.enabled.checked,
      bot_token: f.bot_token.value.trim(),
      allowed_chat_ids: ids,
      allow_all_chats: f.allow_all_chats.checked,
      print_sender_header: f.print_sender_header.checked,
      default_dither: f.default_dither.value,
      default_contrast: Number(f.default_contrast.value) || 1.15,
    };
    try {
      await api("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(updated),
      });
      await loadConfig();
      await loadStatus();
      showToast("Telegram settings saved!");
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  });

  // -------------------- Settings & Weather City Search --------------------
  function updatePrinterFieldVisibility() {
    const mode = document.getElementById("hw-printer-backend").value;
    document.getElementById("printer-serial-fields").classList.toggle("hidden", mode === "escpos_network");
    document.getElementById("printer-network-fields").classList.toggle("hidden", mode !== "escpos_network");
  }

  document.getElementById("hw-printer-backend").addEventListener("change", updatePrinterFieldVisibility);

  document.getElementById("btn-scan-serial").addEventListener("click", async () => {
    const box = document.getElementById("serial-ports-results");
    box.innerHTML = '<span class="muted">Scanning USB-RS232 serial ports...</span>';
    try {
      const ports = await api("/api/hardware/serial-ports");
      const autoOption = `
        <button type="button" class="city-option" data-port="auto">
          <strong>auto</strong> — Auto-detect FTDI FT232R (VID:PID 0403:6001) on Windows &amp; Linux
        </button>`;
      if (!ports.length) {
        box.innerHTML =
          autoOption +
          '<span class="muted">No serial ports detected right now. Plug in the FTDI USB-to-RS232 adapter or type the port manually (e.g. COM15 or /dev/ttyUSB0).</span>';
      } else {
        box.innerHTML =
          autoOption +
          ports
            .map((p) => {
              const tag = p.is_ftdi_printer ? ' <span class="pill">FTDI TM-T88IV</span>' : "";
              const vidPid = p.vid && p.pid ? ` [${p.vid}:${p.pid}]` : "";
              const serial = p.serial_number ? ` SN:${escapeHtml(p.serial_number)}` : "";
              return `
          <button type="button" class="city-option" data-port="${escapeHtml(p.device)}">
            <strong>${escapeHtml(p.device)}</strong> — ${escapeHtml(p.description || "Serial Port")}${vidPid}${serial}${tag}
          </button>`;
            })
            .join("");
      }
      box.querySelectorAll(".city-option").forEach((btn) => {
        btn.addEventListener("click", () => {
          document.getElementById("form-settings").elements.hw_printer_serial_port.value = btn.dataset.port;
          box.innerHTML = "";
          showToast(`Selected ${btn.dataset.port}. Click "Save All Settings" to apply.`);
        });
      });
    } catch (e) {
      box.innerHTML = `<span class="muted">Scan failed: ${e.message}</span>`;
    }
  });

  document.getElementById("btn-test-printer").addEventListener("click", async () => {
    try {
      showToast("Sending test slip to active printer...");
      const job = await api("/api/hardware/printer/test", { method: "POST" });
      showToast(job.success ? "Test slip printed!" : `Print error: ${job.error_message}`);
      loadHistory();
      loadStatus();
    } catch (e) {
      showToast(`Test print failed: ${e.message}`);
    }
  });

  document.getElementById("btn-city-search").addEventListener("click", () => {
    runCitySearch("weather-city-query", "city-search-results", document.getElementById("form-settings"));
  });

  document.getElementById("btn-sync-icloud-now").addEventListener("click", async () => {
    try {
      showToast("Syncing iCloud Calendar & Reminders...");
      const res = await api("/api/icloud/sync", { method: "POST" });
      showToast(
        res.calendar_is_sample
          ? "iCloud CalDAV not configured (showing sample events)."
          : `Synced ${res.calendar_events} calendar events & ${res.tasks_today} tasks!`
      );
      refreshPreviews();
      loadTasks();
      loadStatus();
    } catch (e) {
      showToast(`iCloud sync failed: ${e.message}`);
    }
  });

  document.getElementById("form-settings").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!currentConfig) return;
    const f = e.target.elements;
    const updated = structuredClone(currentConfig);

    updated.hardware = {
      ...updated.hardware,
      display_backend: f.hw_display_backend.value,
      display_rotation: Number(f.hw_display_rotation.value),
      display_grayscale_mode: f.hw_display_grayscale_mode.value,
      printer_backend: f.hw_printer_backend.value,
      printer_serial_port: f.hw_printer_serial_port.value.trim() || "auto",
      printer_baudrate: Number(f.hw_printer_baudrate.value) || 38400,
      printer_flow_control: f.hw_printer_flow_control.value,
      printer_mode: f.hw_printer_mode.value,
      printer_image_quality: f.hw_printer_image_quality.value || "fast",
      printer_width_px: Number(f.hw_printer_width_px.value) || 512,
      printer_host: f.hw_printer_host.value.trim(),
      printer_port: Number(f.hw_printer_port.value) || 9100,
      printer_cut_paper: f.hw_printer_cut_paper.checked,
      button_backend: f.hw_button_backend.value,
      button_gpio_pin: Number(f.hw_button_gpio_pin.value) || 17,
      button_debounce_ms: Number(f.hw_button_debounce_ms.value) || 300,
    };

    updated.weather = {
      ...updated.weather,
      enabled: f.w_enabled.checked,
      location_name: f.w_location_name.value.trim(),
      latitude: Number(f.w_latitude.value),
      longitude: Number(f.w_longitude.value),
      unit: f.w_unit.value,
      use_mock_fallback: f.w_use_mock_fallback.checked,
    };

    updated.icloud = {
      ...updated.icloud,
      caldav_enabled: f.ic_caldav_enabled.checked,
      caldav_url: f.ic_caldav_url.value.trim() || "https://caldav.icloud.com/",
      username: f.ic_username.value.trim(),
      app_password: f.ic_app_password.value,
      calendar_names: f.ic_calendar_names.value
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean),
      days_ahead: Number(f.ic_days_ahead.value) || 3,
      caldav_reminders_enabled: f.ic_caldav_reminders.checked,
      webhook_api_key: f.ic_webhook_api_key.value.trim(),
      use_sample_data_when_unconfigured: f.ic_use_sample.checked,
      pyicloud_enabled: f.ic_pyicloud_enabled.checked,
      pyicloud_password: f.ic_pyicloud_password.value,
    };

    try {
      await api("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(updated),
      });
      await loadConfig();
      await loadStatus();
      refreshPreviews();
      showToast("All settings saved & synced!");
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  });

  document.getElementById("btn-pyicloud-sync").addEventListener("click", async () => {
    try {
      const res = await api("/api/tasks/pyicloud/sync", { method: "POST" });
      showToast(res.message);
      loadTasks();
      loadStatus();
    } catch (e) {
      showToast(`pyicloud error: ${e.message}`);
    }
  });

  document.getElementById("btn-pyicloud-2fa").addEventListener("click", async () => {
    const code = document.getElementById("pyicloud-2fa-code").value.trim();
    if (!code) return;
    try {
      const res = await api("/api/tasks/pyicloud/2fa", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code }),
      });
      showToast(res.message);
      loadTasks();
    } catch (e) {
      showToast(`2FA failed: ${e.message}`);
    }
  });

  // -------------------- Diagnostics & Status --------------------
  document.getElementById("btn-reload-status").addEventListener("click", loadStatus);
  document.getElementById("btn-clear-errors").addEventListener("click", async () => {
    await api("/api/status/errors", { method: "DELETE" });
    showToast("Error log cleared");
    loadStatus();
    refreshPreviews();
  });

  async function loadStatus() {
    try {
      const data = await api("/api/status");
      const d = data.diagnostics;

      const bDisp = document.getElementById("badge-display");
      bDisp.textContent = `Display: ${d.display_backend} (${d.active_view})`;
      bDisp.className = "badge ok";

      const bPrn = document.getElementById("badge-printer");
      bPrn.textContent = `Printer: ${d.printer_backend} [${d.printer_reachable ? "OK" : "OFFLINE"}]`;
      bPrn.className = `badge ${d.printer_reachable ? "ok" : "err"}`;

      const bTg = document.getElementById("badge-telegram");
      bTg.textContent = `Telegram: ${d.telegram_running ? "Running" : "Off"}`;
      bTg.className = `badge ${d.telegram_running ? "ok" : ""}`;

      document.getElementById("diagnostics-summary").innerHTML = `
        <div class="diag-box"><strong>Device</strong>${escapeHtml(d.hostname)}<br/><span class="muted">${escapeHtml(d.platform)}</span></div>
        <div class="diag-box"><strong>Resources</strong>CPU ${d.cpu_percent.toFixed(0)}% • RAM ${d.memory_percent.toFixed(0)}% • Disk ${d.disk_percent.toFixed(0)}%${d.cpu_temp_c !== null ? ` • ${d.cpu_temp_c}°C` : ""}</div>
        <div class="diag-box"><strong>Network &amp; POS</strong>Wi-Fi: ${escapeHtml(d.wifi_ip)}<br/>Printer: ${escapeHtml(d.printer_ip)} (${d.printer_reachable ? "ONLINE" : "OFFLINE"})</div>
        <div class="diag-box"><strong>Schedule &amp; Sync</strong>Next print: ${escapeHtml(d.next_morning_print || "Disabled")}<br/>Cal: ${escapeHtml(d.last_calendar_sync || "-")} • Weather: ${escapeHtml(d.last_weather_sync || "-")}</div>
      `;

      const errBox = document.getElementById("diagnostics-errors");
      if (!d.recent_errors.length) {
        errBox.innerHTML = '<div class="muted">No warnings or error messages recorded.</div>';
      } else {
        errBox.innerHTML = d.recent_errors
          .map(
            (e) => `<div class="error-row ${e.level}">[${new Date(e.timestamp).toLocaleTimeString()}] [${e.level}] ${escapeHtml(e.component)}: ${escapeHtml(e.message)}</div>`
          )
          .join("");
      }
    } catch (e) {
      console.error("Failed loading status:", e);
    }
  }

  // -------------------- Populate Forms from Config --------------------
  async function loadConfig() {
    currentConfig = await api("/api/config");

    // Screen form (includes quick-access weather location + calendar grid settings)
    const sf = screenForm.elements;
    const sc = currentConfig.screen;
    const w = currentConfig.weather;
    sf.date_format.value = sc.date_format;
    sf.refresh_interval_minutes.value = sc.refresh_interval_minutes;
    sf.auto_return_seconds.value = sc.auto_return_seconds;
    sf.font_scale.value = sc.font_scale;
    document.getElementById("val-screen-scale").textContent = Number(sc.font_scale).toFixed(2);
    sf.w_location_name.value = w.location_name;
    sf.w_latitude.value = w.latitude;
    sf.w_longitude.value = w.longitude;
    sf.w_unit.value = w.unit;
    sf.show_weather_forecast.checked = sc.show_weather_forecast;
    sf.forecast_days.value = sc.forecast_days;
    sf.calendar_days.value = sc.calendar_days ?? 3;
    sf.calendar_start_hour.value = sc.calendar_start_hour ?? 8;
    sf.calendar_end_hour.value = sc.calendar_end_hour ?? 20;
    sf.max_calendar_events.value = sc.max_calendar_events;
    sf.show_event_location.checked = sc.show_event_location;
    sf.show_completed_chores.checked = sc.show_completed_chores;
    sf.show_chore_source_badge.checked = sc.show_chore_source_badge;
    sf.max_chores_display.value = sc.max_chores_display;
    sf.max_status_errors.value = sc.max_status_errors;

    // Receipt form
    const rf = receiptForm.elements;
    const rc = currentConfig.receipt;
    rf.morning_print_enabled.checked = rc.morning_print_enabled;
    rf.morning_print_time.value = rc.morning_print_time;
    rf.header_title.value = rc.header_title;
    rf.header_subtitle.value = rc.header_subtitle;
    rf.show_date.checked = rc.show_date;
    rf.date_format.value = rc.date_format;
    rf.divider_style.value = rc.divider_style;
    rf.checkbox_style.value = rc.checkbox_style;
    rf.font_scale.value = rc.font_scale;
    document.getElementById("val-receipt-scale").textContent = Number(rc.font_scale).toFixed(2);
    rf.custom_note.value = rc.custom_note;
    rf.footer_text.value = rc.footer_text;
    renderReceiptSectionList(rc);

    // Telegram form
    const tf = document.getElementById("form-telegram").elements;
    const tg = currentConfig.telegram;
    tf.enabled.checked = tg.enabled;
    tf.bot_token.value = tg.bot_token;
    tf.allowed_chat_ids.value = (tg.allowed_chat_ids || []).join(", ");
    tf.allow_all_chats.checked = tg.allow_all_chats;
    tf.print_sender_header.checked = tg.print_sender_header;
    tf.default_dither.value = tg.default_dither;
    tf.default_contrast.value = tg.default_contrast;

    // Settings form
    const cf = document.getElementById("form-settings").elements;
    const hw = currentConfig.hardware;
    cf.hw_display_backend.value = hw.display_backend;
    cf.hw_display_rotation.value = String(hw.display_rotation);
    cf.hw_display_grayscale_mode.value = hw.display_grayscale_mode || "4gray";
    cf.hw_printer_backend.value = hw.printer_backend;
    cf.hw_printer_serial_port.value = hw.printer_serial_port || "auto";
    cf.hw_printer_baudrate.value = String(hw.printer_baudrate || 38400);
    cf.hw_printer_flow_control.value = hw.printer_flow_control || "dsrdtr";
    cf.hw_printer_mode.value = hw.printer_mode;
    cf.hw_printer_image_quality.value = hw.printer_image_quality || "fast";
    cf.hw_printer_width_px.value = hw.printer_width_px || 512;
    cf.hw_printer_host.value = hw.printer_host;
    cf.hw_printer_port.value = hw.printer_port;
    cf.hw_printer_cut_paper.checked = hw.printer_cut_paper;
    cf.hw_button_backend.value = hw.button_backend;
    cf.hw_button_gpio_pin.value = hw.button_gpio_pin;
    cf.hw_button_debounce_ms.value = hw.button_debounce_ms || 300;
    updatePrinterFieldVisibility();

    cf.w_enabled.checked = w.enabled;
    cf.w_location_name.value = w.location_name;
    cf.w_latitude.value = w.latitude;
    cf.w_longitude.value = w.longitude;
    cf.w_unit.value = w.unit;
    cf.w_use_mock_fallback.checked = w.use_mock_fallback ?? true;

    const ic = currentConfig.icloud;
    cf.ic_caldav_enabled.checked = ic.caldav_enabled;
    cf.ic_caldav_url.value = ic.caldav_url;
    cf.ic_username.value = ic.username;
    cf.ic_app_password.value = ic.app_password;
    cf.ic_calendar_names.value = (ic.calendar_names || []).join(", ");
    cf.ic_days_ahead.value = ic.days_ahead;
    cf.ic_caldav_reminders.checked = ic.caldav_reminders_enabled ?? true;
    cf.ic_webhook_api_key.value = ic.webhook_api_key;
    cf.ic_use_sample.checked = ic.use_sample_data_when_unconfigured;
    cf.ic_pyicloud_enabled.checked = ic.pyicloud_enabled;
    cf.ic_pyicloud_password.value = ic.pyicloud_password;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  // Initial load
  (async () => {
    await loadConfig();
    await Promise.all([loadStatus(), loadTasks(), loadHistory(), loadTemplates()]);
    refreshPreviews();
    setInterval(loadStatus, 20000);
  })();
})();
