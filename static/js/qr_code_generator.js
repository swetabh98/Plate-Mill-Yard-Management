(function () {
  const cfg = window.QR_GENERATOR_CONFIG || {};
  const $ = (s, r = document) => r.querySelector(s);

  let sessionUserName = "";

  const state = {
    editingBatch: null,
    currentRecord: null,
    customers: [],
    customersLoadedAt: 0,
    customerOptions: [],
    highlightedCustomer: -1,
    customerLookupId: 0,
    allowManualCustomer: false,
    manualCustomerSelected: false,
    printerState: null,
    trendPeriod: "7d",
    trendMetric: "generated",
    trendRequestId: 0,
    listPage: 1,
    listPageSize: 50,
    listRequestId: 0,
    listTotal: 0,
    listPages: 1
  };

  function text(v) {
    return (v == null ? "" : String(v)).trim();
  }

  function esc(v) {
    return text(v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatIST(isoStr) {
    if (!isoStr || isoStr === "-") return "-";
    try {
      const d = new Date(isoStr);
      if (isNaN(d.getTime())) return isoStr;
      // Convert to IST (UTC+5:30)
      const ist = new Date(d.getTime() + (5 * 60 + 30) * 60 * 1000);
      const day   = String(ist.getUTCDate()).padStart(2, "0");
      const month = String(ist.getUTCMonth() + 1).padStart(2, "0");
      const year  = String(ist.getUTCFullYear()).slice(2);
      let   hours = ist.getUTCHours();
      const mins  = String(ist.getUTCMinutes()).padStart(2, "0");
      const ampm  = hours >= 12 ? "PM" : "AM";
      hours = hours % 12 || 12;
      return `${day}-${month}-${year} & ${hours}:${mins} ${ampm}`;
    } catch (e) {
      return isoStr;
    }
  }

  function buildGetApi(batch) {
    return `/api/qr/batch/${encodeURIComponent(batch)}`;
  }

  function notify(message, type) {
    const box = $("#qr-generator-message");
    if (!box) return;
    box.textContent = message || "";
    box.className = `qr-message ${type ? `is-${type}` : ""}`;
    box.style.display = message ? "block" : "none";
  }

  function getFormPayload() {
    return {
      batch: text($("#qr-batch")?.value),
      v_length: text($("#qr-length")?.value),
      v_width: text($("#qr-width")?.value),
      v_thickness: text($("#qr-thickness")?.value),
      v_pieces: text($("#qr-pieces")?.value),
      grade: text($("#qr-grade")?.value),
      customer_name: text($("#qr-customer")?.value),
      user_name: sessionUserName,
      action_type: state.editingBatch ? "edited" : "generated"
    };
  }

  function setPartyNames(record = {}) {
    for (const [id, value] of [
      ["qr-ship-to-party-name", record.ship_to_party_name || record.ShipToPartyName],
      ["qr-sold-to-party-name", record.sold_to_party_name || record.SoldToPartyName],
      ["qr-ship-to-party-city", record.ship_to_party_city || record.ShipToPartyCity]
    ]) {
      const el = document.getElementById(id);
      if (el) el.textContent = text(value) || "Not available";
    }
  }

  function setFormValues(record) {
    ++state.customerLookupId;
    setPartyNames(record);
    $("#qr-batch").value = text(record.Batch || record.batch || "");
    $("#qr-length").value = text(record.V_LENGTH || record.v_length || "");
    $("#qr-width").value = text(record.V_WIDTH || record.v_width || "");
    $("#qr-thickness").value = text(record.V_THICKNESS || record.v_thickness || "");
    $("#qr-pieces").value = text(record.V_PIECES || record.v_pieces || "");
    $("#qr-grade").value = text(record.V_EXT_GRADE || record.v_ext_grade || record.grade || "");
    chooseCustomer(text(record.CustomerName || record.customer_name || ""), { manual: false });
  }

  function clearForm() {
    setFormValues({});
    state.editingBatch = null;
    ++state.customerLookupId;
    state.allowManualCustomer = false;
    state.manualCustomerSelected = false;

    const btn = $("#qr-generate-btn");
    if (btn) btn.textContent = "Generate QR Code";

    const cancelBtn = $("#qr-cancel-edit-btn");
    if (cancelBtn) cancelBtn.style.display = "none";
  }

  function validatePayload(payload) {
    if (!text(payload.batch)) {
      notify("Batch ID is required.", "error");
      return false;
    }
    for (const [key, label] of [["v_width", "Width"], ["v_thickness", "Thickness"], ["grade", "Grade"]]) {
      if (!text(payload[key])) { notify(`${label} is unavailable. Please enter it.`, "error"); return false; }
    }
    if (!text(payload.v_pieces)) {
      notify("Pieces is required.", "error");
      return false;
    }
    return true;
  }

  function setTopLinks(record) {
    const meta = (record && record.__meta) || {};

    const openDetail = $("#qr-open-detail-current");
    const openPrint = $("#qr-open-print");

    if (openDetail) {
      openDetail.href = meta.current_detail_url || "#";
      openDetail.style.pointerEvents = meta.current_detail_url ? "auto" : "none";
      openDetail.style.opacity = meta.current_detail_url ? "1" : ".5";
    }

    if (openPrint) {
      openPrint.href = meta.current_print_url || "#";
      openPrint.style.pointerEvents = meta.current_print_url ? "auto" : "none";
      openPrint.style.opacity = meta.current_print_url ? "1" : ".5";
    }
  }

  function setPreviewImages(record) {
    const holder = $("#qr-preview-holder");
    const empty = $("#qr-preview-empty");
    const title = $("#qr-preview-batch");

    const combinedImg = $("#qr-preview-combined-image");
    const combinedLink = $("#qr-open-combined-label");

    const meta = (record && record.__meta) || {};
    const batch = text(meta.batch || record.Batch || "");

    if (title) {
      title.textContent = batch ? `Generated QR Label - ${batch}` : "Generated QR Label";
    }

    if (!holder || !combinedImg) return;

    if (!meta.current_public_image_url) {
      holder.style.display = "none";
      if (empty) empty.style.display = "block";
      return;
    }

    // Now uses the single combined image from the server
    const separator = meta.current_public_image_url.includes("?") ? "&" : "?";
    const imgSrc = `${meta.current_public_image_url}${separator}preview=1&ts=${Date.now()}`;
    combinedImg.src = imgSrc;

    if (combinedLink) combinedLink.href = meta.current_public_image_url;

    holder.style.display = "flex";
    if (empty) empty.style.display = "none";
  }

  function renderDetailPreview(record) {
    const body = $("#qr-detail-preview");
    if (!body) return;

    const meta = (record && record.__meta) || {};
    const rows = [
      ["Batch", record.Batch || "-"],
      ["Printing Location (original)", record.GenerationLocation || "-"],
      ["Customer Name (saved)", record.CustomerName || "-"],
      ["Length", record.V_LENGTH || "-"],
      ["Width", record.V_WIDTH || "-"],
      ["Thickness", record.V_THICKNESS || "-"],
      ["Pieces", record.V_PIECES || "-"],
      ["Grade", record.V_EXT_GRADE || "-"],
      ["BinNo", record.BinNo || "-"],
      ["CustomerName", record.CustomerName || "-"],
      ["SO No", record["SO No"] || "-"],
      ["SO_ITEM", record.SO_ITEM || "-"],
      ["Material", record.Material || "-"],
      ["Qty", record.Qty || "-"],
      ["Status", record.Status || "-"]
    ];

    body.innerHTML = `
      <table class="qr-detail-table compact-table">
        <tbody>
          ${rows.map(([k, v]) => {
            if (k === "BinNo") {
              return `
                <tr>
                  <th>${esc(k)}</th>
                  <td>
                    <div class="qr-value-cell">
                      <span>${esc(v)}</span>
                      <a class="mini-btn btn-edit" href="${esc(meta.update_bin_url || "#")}" target="_blank" rel="noopener">Update BinNo</a>
                    </div>
                  </td>
                </tr>
              `;
            }
            return `
              <tr>
                <th>${esc(k)}</th>
                <td>${esc(v)}</td>
              </tr>
            `;
          }).join("")}
        </tbody>
      </table>
    `;
  }

  // CTL location is original generation site, never overwritten by a reprint.
  function locationBadge(location) {
    const name = text(location);
    if (name === "CTL-1" || name === "CTL-3" || name === "EF" || name === "AC") {
      return `<span class="qr-location-badge qr-location-${name === "CTL-1" ? "ctl1" : (name === "EF" ? "ef" : (name === "AC" ? "ac" : "ctl3"))}">${name}</span>`;
    }
    if (name === "UNKNOWN") return `<span class="qr-location-badge qr-location-unknown">Unknown</span>`;
    return '<span class="qr-location-missing" title="Generated before location tracking was introduced">—</span>';
  }

  function dayDisplay(day) {
    const parts = text(day).split("-");
    if (parts.length !== 3) return text(day);
    const date = new Date(Date.UTC(+parts[0], +parts[1] - 1, +parts[2]));
    return new Intl.DateTimeFormat("en-IN", { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" }).format(date);
  }

  let summaryRequest = null;
  async function fetchQrActivitySummary() {
    if (summaryRequest) return summaryRequest;
    summaryRequest = (async () => {
      try {
        const response = await fetch(cfg.activitySummaryApi, { credentials: "same-origin", cache: "no-store" });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.ok) throw new Error(data.error || "Summary unavailable");
        const counts = data.generated || {};
        for (const [id, key] of [["qr-today-ctl1", "CTL-1"], ["qr-today-ctl3", "CTL-3"], ["qr-today-ef", "EF"], ["qr-today-ac", "AC"], ["qr-today-total", "total"]]) {
          const el = $("#" + id);
          if (el) el.textContent = Number(counts[key] || 0).toLocaleString("en-IN");
        }
        const date = $("#qr-today-date");
        if (date) date.textContent = dayDisplay(data.date) + " • 12:00 AM – 11:59 PM IST";
        const print = data.printed || {};
        const textArea = $("#qr-today-print-note");
        if (textArea) {
          textArea.textContent = `Print jobs submitted: CTL-1 ${print["CTL-1"] || 0} • CTL-3 ${print["CTL-3"] || 0} • EF ${print.EF || 0} • AC ${print.AC || 0} • Total ${print.total || 0}`;
        }
        const regenerated = data.regenerated || {};
        const regenNote = $("#qr-today-regenerated-note");
        if (regenNote) regenNote.textContent =
          `Existing QR batches regenerated today: CTL-1 ${regenerated["CTL-1"] || 0} • CTL-3 ${regenerated["CTL-3"] || 0} • EF ${regenerated.EF || 0} • AC ${regenerated.AC || 0} • Total ${regenerated.total || 0}`;
        const unknown = $("#qr-today-unknown-note");
        if (unknown) unknown.textContent = (Number(counts.UNKNOWN || 0) || Number(print.UNKNOWN || 0))
          ? `Unidentified PC: ${counts.UNKNOWN || 0} generated, ${print.UNKNOWN || 0} print jobs (included in totals).` : "";
        const error = $("#qr-activity-error");
        if (error) error.textContent = "";
      } catch (err) {
        for (const id of ["qr-today-ctl1", "qr-today-ctl3", "qr-today-total"]) {
          const el = $("#" + id); if (el) el.textContent = "—";
        }
        const error = $("#qr-activity-error");
        if (error) error.textContent = `QR statistics unavailable: ${err.message || "request failed"}`;
      }
    })();
    try { return await summaryRequest; } finally { summaryRequest = null; }
  }

  function trendChart(points, metric) {
    const container = $("#qr-trend-chart");
    if (!container) return;
    container.replaceChildren();
    const series = [
      { key: "CTL-1", color: "#2563a6" },
      { key: "CTL-3", color: "#16a085" },
      { key: "EF", color: "#F47920" },
      { key: "AC", color: "#7C4548" }
    ];
    const maxVal = Math.max(1, ...points.flatMap(p => series.map(s => Number(p[s.key] || 0))));
    const maxScale = maxVal <= 5 ? 5 : Math.ceil(maxVal / 5) * 5;
    const width = Math.max(650, points.length * 40 + 100);
    const height = 295, left = 48, top = 18, bottom = 62, right = 18;
    const plotW = width - left - right, plotH = height - top - bottom;
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Daily CTL-1, CTL-3, EF and AC QR ${metric} trend`);
    const element = (tag, attrs, label) => {
      const node = document.createElementNS(svgNS, tag);
      Object.entries(attrs).forEach(([key, val]) => node.setAttribute(key, String(val)));
      if (label != null) node.textContent = label;
      svg.appendChild(node);
      return node;
    };
    for (let n = 0; n <= 5; n++) {
      const value = maxScale * n / 5;
      const y = top + plotH - plotH * n / 5;
      element("line", {x1:left, y1:y, x2:width-right, y2:y, stroke:"#9ca3af", "stroke-opacity": ".23", "stroke-width":1});
      element("text", {x:left-9, y:y+4, "text-anchor":"end", "font-size":12, fill:"currentColor"}, String(Math.round(value)));
    }
    const slot = plotW / Math.max(1, points.length);
    const labelStep = points.length > 16 ? 5 : (points.length > 9 ? 2 : 1);
    points.forEach((p, idx) => {
      const x = left + idx * slot + slot / 2;
      series.forEach((s, si) => {
        const value = Math.max(0, Number(p[s.key] || 0));
        const h = plotH * value / maxScale;
        const bw = Math.min(16, slot * .17);
        const rect = element("rect", {x:x+(si - (series.length - 1) / 2) * (bw + 2) - bw / 2, y:top+plotH-h, width:bw, height:h,
                                     fill:s.color, rx:2});
        const title = document.createElementNS(svgNS, "title");
        title.textContent = `${dayDisplay(p.day)} • ${s.key}: ${value} ${metric}`;
        rect.appendChild(title);
      });
      if (idx % labelStep === 0 || idx === points.length - 1) {
        element("text", {x, y:height-33, "text-anchor":"middle", "font-size":points.length > 9 ? 10 : 12,
                         fill:"currentColor"}, p.day.slice(5));
      }
    });
    container.appendChild(svg);
  }

  async function loadQrTrend() {
    const reqId = ++state.trendRequestId;
    const errorEl = $("#qr-trend-message");
    const tbody = $("#qr-trend-table-body");
    if (errorEl) errorEl.textContent = "Loading QR activity...";
    if (tbody) tbody.innerHTML = '<tr><td colspan="7" class="qr-empty-row">Loading...</td></tr>';
    const p = new URLSearchParams({period: state.trendPeriod, metric: state.trendMetric});
    try {
      const response = await fetch(`${cfg.activityTrendApi}?${p}`, {credentials:"same-origin", cache:"no-store"});
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.error || "Trend unavailable");
      if (reqId !== state.trendRequestId) return;
      const points = Array.isArray(data.dates) ? data.dates : [];
      trendChart(points, state.trendMetric);
      const totals = data.totals || {};
      const summary = $("#qr-trend-totals");
      if (summary) summary.textContent = `CTL-1: ${totals["CTL-1"] || 0}  •  CTL-3: ${totals["CTL-3"] || 0}  •  EF: ${totals.EF || 0}  •  AC: ${totals.AC || 0}  •  Total: ${totals.total || 0}`;
      if (tbody) tbody.innerHTML = points.map(p => `<tr><td>${esc(dayDisplay(p.day))}</td><td>${Number(p["CTL-1"]||0)}</td><td>${Number(p["CTL-3"]||0)}</td><td>${Number(p.EF||0)}</td><td>${Number(p.AC||0)}</td><td>${Number(p.UNKNOWN||0)}</td><td><strong>${Number(p.total||0)}</strong></td></tr>`).join("");
      if (errorEl) errorEl.textContent = Number(totals.total || 0) ? "" : "No recorded QR activity for this period.";
      const exportLink = $("#qr-trend-export");
      if (exportLink) exportLink.href = `${cfg.activityTrendExportApi}?${p}`;
    } catch (err) {
      if (reqId !== state.trendRequestId) return;
      if (errorEl) errorEl.textContent = `Could not load QR trend: ${err.message || "request failed"}`;
      if (tbody) tbody.innerHTML = '<tr><td colspan="7" class="qr-empty-row">Trend unavailable.</td></tr>';
      $("#qr-trend-chart")?.replaceChildren();
      const exportLink = $("#qr-trend-export");
      if (exportLink) exportLink.removeAttribute("href");
    }
  }

  function initQrActivity() {
    const open = $("#qr-view-trend-btn");
    const modal = $("#qr-trend-modal");
    const close = $("#qr-trend-close");
    if (!open || !modal) return;
    // Escape the main Yard layout stacking context; never sit below sidebar.
    if (modal.parentElement !== document.body) document.body.appendChild(modal);
    let previousOverflow = "";
    fetchQrActivitySummary();
    setInterval(() => { if (!document.hidden) fetchQrActivitySummary(); }, 30000);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) fetchQrActivitySummary();
    });
    open.addEventListener("click", () => {
      previousOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      modal.style.display = "flex";
      close?.focus();
      state.trendPeriod = "7d";
      state.trendMetric = "generated";
      $("#qr-trend-period").value = state.trendPeriod;
      $("#qr-trend-metric").value = state.trendMetric;
      loadQrTrend();  // Lazy: never load historical activity on normal page load.
    });
    const hide = () => {
      modal.style.display = "none";
      document.body.style.overflow = previousOverflow;
      state.trendRequestId++;
      open.focus();
    };
    close?.addEventListener("click", hide);
    modal.addEventListener("click", e => { if (e.target === modal) hide(); });
    document.addEventListener("keydown", e => { if (e.key === "Escape" && modal.style.display !== "none") hide(); });
    $("#qr-trend-period")?.addEventListener("change", e => {
      state.trendPeriod = e.target.value; loadQrTrend();
    });
    $("#qr-trend-metric")?.addEventListener("change", e => {
      state.trendMetric = e.target.value; loadQrTrend();
    });
  }

  async function fetchList() {
    const requestId = ++state.listRequestId;
    const search = text($("#qr-search-input")?.value);
    const tbody = $("#qr-list-body");
    if (!tbody) return;
    const info = $("#qr-list-page-info");
    const prev = $("#qr-list-prev");
    const next = $("#qr-list-next");
    if (!tbody.children.length || tbody.querySelector(".qr-empty-row")) {
      tbody.innerHTML = '<tr><td colspan="10" class="qr-empty-row">Loading...</td></tr>';
    }
    if (info) info.textContent = "Loading records...";
    try {
      const params = new URLSearchParams({
        search, page: String(state.listPage), page_size: String(state.listPageSize)
      });
      const res = await fetch(`${cfg.listApi}?${params}`, {
        credentials: "same-origin", cache: "no-store"
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "Could not load stored QR codes.");
      if (requestId !== state.listRequestId) return;
      const rows = Array.isArray(data.rows) ? data.rows : [];
      state.listPage = Math.max(1, Number(data.page || 1));
      state.listPages = Math.max(1, Number(data.pages || 1));
      state.listTotal = Math.max(0, Number(data.total || 0));
      if (prev) prev.disabled = state.listPage <= 1;
      if (next) next.disabled = state.listPage >= state.listPages;
      if (info) {
        const first = state.listTotal ? ((state.listPage - 1) * state.listPageSize + 1) : 0;
        const last = Math.min(state.listTotal, state.listPage * state.listPageSize);
        info.textContent = `${first}–${last} of ${state.listTotal.toLocaleString("en-IN")} QR records • Page ${state.listPage} of ${state.listPages}`;
      }
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="10" class="qr-empty-row">No QR codes found.</td></tr>';
        return;
      }
      tbody.innerHTML = rows.map((row) => {
        const batch = esc(row.batch);
        return `
          <tr>
            <td>${batch}</td>
            <td>${locationBadge(row.generation_location)}</td>
            <td>${esc(row.customer_name || "-")}</td>
            <td>${esc(row.v_length || "-")}</td>
            <td>${esc(row.v_width || "-")}</td>
            <td>${esc(row.v_thickness || "-")}</td>
            <td>${esc(row.pieces || "-")}</td>
            <td>${esc(row.grade || "-")}</td>
            <td>${esc(formatIST(row.updated_at))}</td>
            <td>
              <div class="qr-row-actions">
                <button type="button" class="mini-btn btn-view" data-action="view" data-batch="${batch}">View</button>
                <button type="button" class="mini-btn btn-edit" data-action="edit" data-batch="${batch}">Edit</button>
                <button type="button" class="mini-btn btn-print" data-action="print" data-batch="${batch}">Print</button>
                <button type="button" class="mini-btn btn-delete danger-btn" data-action="delete" data-batch="${batch}">Delete</button>
              </div>
            </td>
          </tr>`;
      }).join("");
    } catch (err) {
      if (requestId !== state.listRequestId) return;
      tbody.innerHTML = `<tr><td colspan="10" class="qr-empty-row">${esc(err.message || "Failed to load data.")}</td></tr>`;
      if (info) info.textContent = "Could not load QR records";
    }
  }


  async function loadBatch(batch, editMode) {
    try {
      const res = await fetch(buildGetApi(batch), { credentials: "same-origin" });
      const data = await res.json().catch(() => ({}));

      if (!res.ok || !data.ok) {
        throw new Error(data.error || "Could not load batch.");
      }

      const record = data.record || {};
      state.currentRecord = record;

      if (editMode) {
        setFormValues(record);
        state.editingBatch = text(record.Batch || batch);
        $("#qr-generate-btn").textContent = "Update QR Code";
        $("#qr-cancel-edit-btn").style.display = "inline-flex";
        notify(`Editing Batch ${state.editingBatch}`, "info");
        window.scrollTo({ top: 0, behavior: "smooth" });
      } else {
        const meta = record.__meta || {};
        const detailUrl = meta.current_detail_url || "#";
        window.open(detailUrl, "_blank", "noopener");
      }
    } catch (err) {
      notify(err.message || "Failed to load batch.", "error");
    }
  }

  async function deleteBatch(batch) {
    if (!confirm(`Delete stored QR code for batch ${batch}?`)) return;

    try {
      const res = await fetch(cfg.deleteApi, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ batch, user_name: sessionUserName })
      });
      const data = await res.json().catch(() => ({}));

      if (!res.ok || !data.ok) {
        throw new Error(data.error || "Delete failed.");
      }

      if (state.editingBatch && state.editingBatch === batch) {
        clearForm();
      }

      notify(`Deleted batch ${batch}.`, "success");
      await fetchList();
    } catch (err) {
      notify(err.message || "Delete failed.", "error");
    }
  }

  async function handleGenerate(ev) {
    ev.preventDefault();

    await suggestBatchCustomer($("#qr-batch")?.value);
    const payload = getFormPayload();
    if (!validatePayload(payload)) return;

    notify("Generating QR labels...", "info");

    try {
      const submitGenerate = async (requestBody) => fetch(cfg.generateApi, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(requestBody)
      });
      let res = await submitGenerate(payload);
      let data = await res.json().catch(() => ({}));
      if (res.status === 409 && data.requires_customer_confirmation) {
        const matches = (data.google_customers || []).join(", ") || "unknown";
        if (!confirm(`Selected customer differs from the Google Sheet for this Batch.\nGoogle customer(s): ${matches}\nSelected: ${payload.customer_name}\n\nProceed with your selected customer?`)) {
          notify("QR generation cancelled. Please verify the customer.", "info");
          return;
        }
        res = await submitGenerate({ ...payload, confirm_customer_mismatch: true });
        data = await res.json().catch(() => ({}));
      }
      if (!res.ok || !data.ok) {
        throw new Error(data.error || "Generation failed.");
      }

      const record = data.record || {};
      state.currentRecord = record;
      state.editingBatch = null;

      setTopLinks(record);
      setPreviewImages(record);
      renderDetailPreview(record);

      $("#qr-generate-btn").textContent = "Generate QR Code";
      $("#qr-cancel-edit-btn").style.display = "none";

      notify("QR labels generated successfully.", "success");
      state.listPage = 1;
      void fetchList();
      void fetchQrActivitySummary();
    } catch (err) {
      notify(err.message || "Generation failed.", "error");
    }
  }

  function bindListActions() {
    const tbody = $("#qr-list-body");
    if (!tbody) return;

    tbody.addEventListener("click", async (ev) => {
      const btn = ev.target.closest("button[data-action]");
      if (!btn) return;

      const action = btn.getAttribute("data-action");
      const batch = text(btn.getAttribute("data-batch"));
      if (!batch) return;

      if (action === "view") {
        await loadBatch(batch, false);
      } else if (action === "edit") {
        await loadBatch(batch, true);
      } else if (action === "print") {
        try {
          const res = await fetch(buildGetApi(batch), { credentials: "same-origin" });
          const data = await res.json().catch(() => ({}));

          if (!res.ok || !data.ok) {
            throw new Error(data.error || "Could not load batch.");
          }

          const record = data.record || {};
          const meta = record.__meta || {};
          const printUrl = meta.current_print_url || "#";
          window.open(printUrl, "_blank", "noopener");
        } catch (err) {
          notify(err.message || "Could not open print page.", "error");
        }
      } else if (action === "delete") {
        await deleteBatch(batch);
      }
    });
  }

  function closeCustomerMenu() {
    const results = $("#qr-customer-results");
    const input = $("#qr-customer-search");
    if (results) results.hidden = true;
    if (input) input.setAttribute("aria-expanded", "false");
    state.highlightedCustomer = -1;
  }

  function chooseCustomer(value, opts = {}) {
    const val = text(value);
    const hidden = $("#qr-customer");
    const input = $("#qr-customer-search");
    if (!hidden || !input) return;
    hidden.value = val;
    input.value = val;
    state.manualCustomerSelected = !!opts.manual;
    closeCustomerMenu();
  }

  function drawCustomerMenu(filter = "") {
    const results = $("#qr-customer-results");
    const input = $("#qr-customer-search");
    if (!results || !input) return;
    const q = text(filter).toLocaleLowerCase();
    state.customerOptions = state.customers.filter(n => n.toLocaleLowerCase().includes(q));
    state.highlightedCustomer = -1;
    results.replaceChildren();
    if (!state.customerOptions.length) {
      const empty = document.createElement("div");
      empty.className = "qr-customer-empty";
      empty.textContent = state.customers.length ? "No matching customers in Google Sheet." : "Customer list is unavailable.";
      results.appendChild(empty);
    } else {
      for (const [i, name] of state.customerOptions.entries()) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.role = "option";
        btn.className = "qr-customer-option";
        btn.textContent = name;
        btn.dataset.index = String(i);
        btn.setAttribute("aria-selected", "false");
        // pointerdown prevents focus-out from closing menu before selection.
        btn.addEventListener("pointerdown", e => e.preventDefault());
        btn.addEventListener("click", () => chooseCustomer(name, { manual: true }));
        results.appendChild(btn);
      }
    }
    results.hidden = false;
    input.setAttribute("aria-expanded", "true");
  }

  function moveCustomerHighlight(next) {
    const menu = $("#qr-customer-results");
    if (!menu || menu.hidden || !state.customerOptions.length) return;
    state.highlightedCustomer = (next + state.customerOptions.length) % state.customerOptions.length;
    menu.querySelectorAll(".qr-customer-option").forEach((el, i) => {
      el.setAttribute("aria-selected", String(i === state.highlightedCustomer));
      if (i === state.highlightedCustomer) el.scrollIntoView({ block: "nearest" });
    });
  }

  async function fetchCustomers(force = false) {
    const age = Date.now() - state.customersLoadedAt;
    if (!force && age < 60000 && state.customers.length) return state.customers;
    try {
      const res = await fetch(cfg.customersApi, { credentials: "same-origin", cache: "no-store" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "Customer source unavailable");
      const names = Array.isArray(data.customers) ? data.customers.map(text).filter(Boolean) : [];
      state.customers = names;
      state.customersLoadedAt = Date.now();
      const hint = $("#qr-customer-help");
      if (hint) hint.textContent = `${names.length} customers available from Google Sheet. Search and select one.`;
      return names;
    } catch (err) {
      const hint = $("#qr-customer-help");
      if (hint) hint.textContent = `Customer list unavailable: ${err.message}. Retry by clicking the field.`;
      return state.customers;
    }
  }

  async function suggestBatchCustomer(batch) {
    const lookupId = ++state.customerLookupId;
    const batchValue = text(batch);
    if (!batchValue || state.editingBatch) return;
    try {
      await fetchCustomers();
      const res = await fetch(`${cfg.batchCustomersApi}?batch=${encodeURIComponent(batchValue)}`, {
        credentials: "same-origin", cache: "no-store"
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok || lookupId !== state.customerLookupId ||
          batchValue !== text($("#qr-batch")?.value)) return;
      state.allowManualCustomer = !!data.allow_manual_customer;
      const fields = data.fields || {};
      setPartyNames(fields);
      if (state.allowManualCustomer && !text($("#qr-customer")?.value) && text($("#qr-customer-search")?.value)) {
        chooseCustomer($("#qr-customer-search").value, { manual: true });
      }
      for (const [key, id] of [["v_length", "qr-length"], ["v_width", "qr-width"], ["v_thickness", "qr-thickness"], ["grade", "qr-grade"], ["v_pieces", "qr-pieces"]]) {
        const input = document.getElementById(id);
        if (input && !text(input.value)) input.value = text(fields[key]);
      }
      if (!state.manualCustomerSelected && !text($("#qr-customer")?.value) && fields.customer_name) {
        chooseCustomer(fields.customer_name, { manual: false });
      }
      const matches = Array.isArray(data.customers) ? data.customers : [];
      const hint = $("#qr-customer-help");
      if (matches.length === 1) {
        if (!state.manualCustomerSelected && !text($("#qr-customer")?.value)) {
          chooseCustomer(matches[0]);
          if (hint) hint.textContent = `Customer auto-selected for Batch ${batchValue}. You can change it.`;
        } else if (hint && text($("#qr-customer")?.value) !== text(matches[0])) {
          hint.textContent = `Google Sheet suggests ${matches[0]}. A different customer will require confirmation.`;
        }
      } else if (matches.length > 1) {
        if (hint) hint.textContent = `${matches.length} customers matched this Batch. Please confirm the correct customer.`;
      } else if (hint) {
        hint.textContent = fields.customer_name ? "Saved customer restored for this batch." : "Customer unavailable for this batch. You may leave Customer Name blank, or select/type one if known; enter any missing details.";
      }
    } catch (_) {
      // Customer dropdown remains usable if a batch lookup times out.
    }
  }

  function initCustomerField() {
    const input = $("#qr-customer-search");
    const hidden = $("#qr-customer");
    const batch = $("#qr-batch");
    if (!input || !hidden) return;
    fetchCustomers();
    input.addEventListener("focus", async () => {
      await fetchCustomers();
      if (document.activeElement === input) drawCustomerMenu(input.value);
    });
    input.addEventListener("input", () => {
      hidden.value = state.allowManualCustomer ? text(input.value) : "";
      state.manualCustomerSelected = state.allowManualCustomer && !!text(input.value);
      drawCustomerMenu(input.value);
    });
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        if ($( "#qr-customer-results").hidden) drawCustomerMenu(input.value);
        moveCustomerHighlight(state.highlightedCustomer + 1);
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        moveCustomerHighlight(state.highlightedCustomer - 1);
      } else if (ev.key === "Enter" && !$("#qr-customer-results").hidden) {
        ev.preventDefault();
        if (state.highlightedCustomer >= 0) {
          chooseCustomer(state.customerOptions[state.highlightedCustomer], { manual: true });
        } else if (state.customerOptions.length === 1) {
          chooseCustomer(state.customerOptions[0], { manual: true });
        }
      } else if (ev.key === "Escape") {
        closeCustomerMenu();
      }
    });
    document.addEventListener("pointerdown", (ev) => {
      if (!$("#qr-customer-combobox")?.contains(ev.target)) closeCustomerMenu();
    });
    let lookupDelay;
    if (batch) {
      batch.addEventListener("input", () => {
        ++state.customerLookupId;
        clearTimeout(lookupDelay);
        if (!state.editingBatch) {
          chooseCustomer("");
          setPartyNames();
          state.allowManualCustomer = false;
          for (const id of ["qr-length", "qr-width", "qr-thickness", "qr-grade", "qr-pieces"]) $("#" + id).value = "";
          lookupDelay = setTimeout(() => suggestBatchCustomer(batch.value), 350);
        }
      });
      batch.addEventListener("blur", () => suggestBatchCustomer(batch.value));
    }
  }

  function printerMessage(msg, isError = false) {
    const el = $("#qr-printer-setting-message");
    if (el) {
      el.textContent = msg;
      el.style.color = isError ? "#ef4444" : "var(--text-secondary)";
    }
  }

  async function loadPrinters() {
    const res = await fetch(cfg.printerSettingsApi, { credentials: "same-origin", cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.error || "Could not load printers");
    state.printerState = data;
    if ($( "#qr-printer-ctl3")) $("#qr-printer-ctl3").value = text(data.printers?.["CTL-3"]?.printer_ip);
    if ($( "#qr-printer-ctl1")) $("#qr-printer-ctl1").value = text(data.printers?.["CTL-1"]?.printer_ip);
    if ($("#qr-printer-ef")) $("#qr-printer-ef").value = text(data.printers?.EF?.printer_ip);
    if ($("#qr-printer-ac")) $("#qr-printer-ac").value = text(data.printers?.AC?.printer_ip);
    const pinRow = $("#qr-printer-pin-row");
    if (pinRow) pinRow.hidden = !data.pin_required;
    const save = $("#qr-printer-settings-save");
    if (save) save.disabled = !data.can_edit;
    const active = data.active_profile;
    const info = data.printers?.[active];
    const status = $("#qr-printer-active");
    if (status && info) {
      status.textContent = data.matched_client
        ? `This PC: ${active} • Printer ${data.selected_printer_ip || "not configured — enter IP in Printer Settings"} • ${info.dpi} DPI • client ${data.current_client_ip}.`
        : `Other PC: current printer ${data.selected_printer_ip} • original fallback selection unchanged • client ${data.current_client_ip}.`;
    }
    if (!data.can_edit) printerMessage("Printer settings can only be modified from the plant LAN or by a logged-in administrator.", true);
    else printerMessage("Changes are saved for CTL-1, CTL-3, EF and AC. DPI and client PC assignments remain fixed.");
    return data;
  }

  function initPrinterSettings() {
    const open = $("#qr-printer-settings-btn");
    const modal = $("#qr-printer-settings-modal");
    const close = $("#qr-printer-settings-close");
    const form = $("#qr-printer-settings-form");
    if (!modal || !open || !form) return;
    // Keep the settings dialog above the Yard sidebar and fixed footer.
    if (modal.parentElement !== document.body) document.body.appendChild(modal);
    loadPrinters().catch(() => {});
    open.addEventListener("click", async () => {
      modal.style.display = "flex";
      printerMessage("Loading printer settings...");
      try { await loadPrinters(); } catch (err) { printerMessage(err.message, true); }
    });
    close?.addEventListener("click", () => { modal.style.display = "none"; });
    modal.addEventListener("click", ev => { if (ev.target === modal) modal.style.display = "none"; });
    form.addEventListener("submit", async ev => {
      ev.preventDefault();
      const ips = {
        "CTL-3": text($("#qr-printer-ctl3")?.value),
        "CTL-1": text($("#qr-printer-ctl1")?.value),
        "EF": text($("#qr-printer-ef")?.value),
        "AC": text($("#qr-printer-ac")?.value)
      };
      const ipPattern = /^(?:\d{1,3}\.){3}\d{1,3}$/;
      if (!Object.entries(ips).every(([profile, ip]) => (profile === "AC" && !ip) || (ipPattern.test(ip) && ip.split(".").every(x => +x <= 255)))) {
        printerMessage("Enter valid IPv4 printer addresses for all printers.", true);
        return;
      }
      if (!confirm(`Save printer settings?\nCTL-3 (600 DPI): ${ips["CTL-3"]}\nCTL-1 (300 DPI): ${ips["CTL-1"]}\nEF (300 DPI): ${ips.EF}\nAC (300 DPI): ${ips.AC || "Not configured"}\n\nOnly IP addresses will change.`)) return;
      const btn = $("#qr-printer-settings-save");
      btn.disabled = true;
      printerMessage("Saving printer IPs...");
      try {
        const res = await fetch(cfg.printerSettingsApi, {
          method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ printers: ips, pin: text($("#qr-printer-pin")?.value), user_name: sessionUserName })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) throw new Error(data.error || "Unable to save printer settings");
        await loadPrinters();
        printerMessage("Printer IP addresses saved. The original DPI assignments are unchanged.");
        if ($( "#qr-printer-pin")) $("#qr-printer-pin").value = "";
        notify("Printer IP settings updated successfully.", "success");
      } catch (err) {
        printerMessage(err.message, true);
      } finally { btn.disabled = false; }
    });
  }

  function initGeneratorPage() {
    const form = $("#qr-generator-form");
    if (!form) return;

    // Trigger Name Modal logic
    const nameModal = $("#qr-name-modal");
    const nameInput = $("#qr-name-input");
    const nameSubmit = $("#qr-name-submit");

    if (nameModal) {
      nameModal.style.display = "flex";
      nameSubmit.addEventListener("click", () => {
        const val = nameInput.value.trim();
        if (val) {
          sessionUserName = val;
          nameModal.style.display = "none";
        } else {
          alert("Please enter your name.");
        }
      });
      nameInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") nameSubmit.click();
      });
    }

    // Trigger History Modal logic
    const historyBtn = $("#qr-view-history-btn");
    const historyModal = $("#qr-history-modal");
    const historyClose = $("#qr-history-close");
    const historyBody = $("#qr-history-body");

    if (historyBtn && historyModal) {
      historyBtn.addEventListener("click", async () => {
        historyBody.innerHTML = '<tr><td colspan="4" class="qr-empty-row">Loading...</td></tr>';
        historyModal.style.display = "flex";
        try {
          const res = await fetch(cfg.historyApi);
          const data = await res.json();
          if (data.ok && data.history.length > 0) {
            historyBody.innerHTML = data.history.map(row => {
              const d = formatIST(row.timestamp);
              return `<tr>
                <td>${d}</td>
                <td><strong>${esc(row.user_name)}</strong></td>
                <td>${esc(row.action)}</td>
                <td>${esc(row.batch)}</td>
              </tr>`;
            }).join("");
          } else {
            historyBody.innerHTML = '<tr><td colspan="4" class="qr-empty-row">No history found.</td></tr>';
          }
        } catch (e) {
          historyBody.innerHTML = '<tr><td colspan="4" class="qr-empty-row">Failed to load history.</td></tr>';
        }
      });

      historyClose.addEventListener("click", () => {
        historyModal.style.display = "none";
      });
    }

    initCustomerField();
    initPrinterSettings();
    initQrActivity();
    form.addEventListener("submit", handleGenerate);

    const searchBtn = $("#qr-search-btn");
    if (searchBtn) searchBtn.addEventListener("click", () => {
      state.listPage = 1;
      void fetchList();
    });
    $("#qr-list-prev")?.addEventListener("click", () => {
      if (state.listPage > 1) { state.listPage--; void fetchList(); }
    });
    $("#qr-list-next")?.addEventListener("click", () => {
      if (state.listPage < state.listPages) { state.listPage++; void fetchList(); }
    });

    const refreshBtn = $("#qr-refresh-btn");
    if (refreshBtn) refreshBtn.addEventListener("click", () => {
      fetchList();
      fetchQrActivitySummary();
    });

    const searchInput = $("#qr-search-input");
    if (searchInput) {
      searchInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          state.listPage = 1;
          void fetchList();
        }
      });
    }

    const cancelEditBtn = $("#qr-cancel-edit-btn");
    if (cancelEditBtn) {
      cancelEditBtn.addEventListener("click", () => {
        clearForm();
        notify("", "");
      });
    }

    bindListActions();
    fetchList();
  }

  document.addEventListener("DOMContentLoaded", initGeneratorPage);
})();