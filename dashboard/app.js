/* THEERAM dashboard client. Talks only to the local FastAPI server. */
(function () {
  "use strict";

  const state = {
    status: null,
    incidents: [],
    ems: { ambulances: [], hospitals: [] },
    rejected: [],
    pending: [],
    metrics: null,
    contacts: [],
    coverage: null,
    selectedId: null,
    selectedDetail: null,
    activeTab: "monitor",
    detailTab: "notifications",
    busy: false,
  };

  const $ = (id) => document.getElementById(id);

  function esc(value) {
    return String(value === null || value === undefined ? "" : value).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    return String(ts).replace("T", " ").slice(0, 19);
  }

  function toast(message) {
    const el = $("toast");
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => { el.hidden = true; }, 3500);
  }

  async function api(path, options) {
    const res = await fetch(path, Object.assign({
      headers: { "Content-Type": "application/json" },
    }, options || {}));
    let body = null;
    try { body = await res.json(); } catch (err) { body = { detail: "Invalid response" }; }
    if (!res.ok) {
      const msg = body && (body.detail || body.error || body.reason);
      throw new Error(typeof msg === "string" ? msg : "Request failed (" + res.status + ")");
    }
    return body;
  }

  // ------------------------------------------------------------------
  // Badge helpers
  // ------------------------------------------------------------------
  function priorityBadge(priority) {
    const cls = {
      "CRITICAL": "bad", "HIGH": "warn", "MEDIUM": "ok", "VERIFICATION REQUIRED": "violet",
    }[priority] || "neutral";
    return `<span class="badge ${cls}">${esc(priority)}</span>`;
  }

  function confidenceBadge(status) {
    const cls = {
      "HIGH": "ok", "MEDIUM": "warn", "LOW_SUSPICIOUS": "bad", "FALLBACK_LAST_VALID": "violet",
    }[status] || "neutral";
    return `<span class="badge ${cls}">${esc(status)}</span>`;
  }

  function stateBadge(stateName) {
    const cls = stateName === "INCIDENT_CLOSED" ? "neutral"
      : stateName === "ALERT_RECEIVED" ? "bad"
      : stateName === "EMS_NOTIFIED" ? "warn"
      : stateName === "ARRIVED" ? "ok" : "info";
    return `<span class="badge ${cls}">${esc(stateName)}</span>`;
  }

  function statusBadge(status) {
    const cls = status === "AVAILABLE" || status === "SENT" || status === "ACKED" ? "ok"
      : status === "PENDING" || status === "MISSED" || status === "BUSY" ? "warn"
      : status === "ENROUTE" ? "info"
      : status === "DEAD" || status === "FAILED" ? "bad"
      : status === "ARRIVED" ? "violet" : "neutral";
    return `<span class="badge ${cls}">${esc(status)}</span>`;
  }

  function escalationBadge(level) {
    return level > 0 ? `<span class="badge violet">escalation ${esc(level)}</span>` : "";
  }

  // ------------------------------------------------------------------
  // Tabs
  // ------------------------------------------------------------------
  function setTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.dataset.panel === tab);
    });
    if (tab === "map") renderMap();
  }

  function setDetailTab(tab) {
    state.detailTab = tab;
    renderDetail();
  }

  function renderTabBadges() {
    const activeCount = state.incidents.filter((d) => d.incident.state !== "INCIDENT_CLOSED").length;
    const incBadge = $("badge-incidents");
    incBadge.textContent = String(activeCount);
    incBadge.classList.toggle("hidden", activeCount === 0);

    const openQueue = state.pending.filter((p) => p.status === "PENDING").length;
    const logCount = state.rejected.length + openQueue;
    const logBadge = $("badge-logs");
    logBadge.textContent = String(logCount);
    logBadge.classList.toggle("hidden", logCount === 0);
  }

  // ------------------------------------------------------------------
  // Header status
  // ------------------------------------------------------------------
  function renderStatus() {
    const s = state.status;
    const el = $("status-badges");
    if (!s) { el.innerHTML = ""; return; }
    const gw = s.gateway || {};
    const pills = [];
    pills.push(s.test_mode
      ? `<span class="pill warn">TEST MODE &middot; ${esc(s.test_phone_number)}</span>`
      : '<span class="pill bad">LIVE MODE</span>');
    pills.push(gw.online
      ? '<span class="pill ok"><i class="pill-dot"></i>Link online</span>'
      : '<span class="pill bad"><i class="pill-dot"></i>Link offline</span>');
    pills.push(`<span class="pill info">${esc(gw.mode || "UNKNOWN")}</span>`);
    pills.push(`<span class="pill">Timeout ${esc(s.escalation_timeout_sec)} s</span>`);
    pills.push(`<span class="pill">Radius ${esc(s.initial_radius_km)}&ndash;${esc(s.max_radius_km)} km</span>`);
    el.innerHTML = pills.join("");

    const toggleBtn = $("btn-link-toggle");
    toggleBtn.textContent = gw.online ? "Simulate offline" : "Restore link";
  }

  // ------------------------------------------------------------------
  // Live Monitor: incident feed
  // ------------------------------------------------------------------
  function renderIncidents() {
    const list = $("incident-list");
    const activeOnly = $("active-only").checked;
    const items = state.incidents.filter((d) => !activeOnly || d.incident.state !== "INCIDENT_CLOSED");
    if (!items.length) {
      list.innerHTML = '<p class="empty">No incidents yet. Send an SMS from the right panel.</p>';
      return;
    }
    list.innerHTML = items.map((d) => {
      const inc = d.incident;
      const selected = inc.incident_id === state.selectedId ? " selected" : "";
      return `
        <div class="incident-card${selected}" data-incident="${esc(inc.incident_id)}">
          <div class="row">
            <span class="mono strong">${esc(inc.incident_id)}</span>
            ${priorityBadge(inc.priority)}
          </div>
          <div class="meta-line">
            <span class="mono">${esc(inc.regd)}</span>
            ${stateBadge(inc.state)}
          </div>
          <div class="meta">${esc(inc.severity)} &middot; ${esc(inc.crash_type)} &middot; impact ${esc(inc.impact)} g</div>
          <div class="meta">${esc(Number(inc.lat).toFixed(4))}, ${esc(Number(inc.lon).toFixed(4))} ${confidenceBadge(inc.location_confidence)}</div>
        </div>`;
    }).join("");
  }

  // ------------------------------------------------------------------
  // Live Monitor: selected incident detail
  // ------------------------------------------------------------------
  function kmEtaLine(d) {
    if (!d) return "";
    const parts = [];
    if (d.straight_km !== undefined && d.straight_km !== null) {
      parts.push(`<span class="metric"><b>${Number(d.straight_km).toFixed(2)}</b> km straight</span>`);
    }
    if (d.eta_min !== undefined && d.eta_min !== null) {
      parts.push(`<span class="metric">ETA <b>${Number(d.eta_min).toFixed(1)}</b> min</span>`);
    }
    return parts.join("");
  }

  function emsCard(title, d, badge, extraLine) {
    if (!d) {
      return `
        <div class="mini-card">
          <div class="mini-head"><h4>${esc(title)}</h4></div>
          <div class="sub">None assigned</div>
        </div>`;
    }
    return `
      <div class="mini-card">
        <div class="mini-head"><h4>${esc(title)}</h4>${badge || ""}</div>
        <div class="name">${esc(d.name)}</div>
        <div class="metrics">${kmEtaLine(d)}</div>
        <div class="sub">${extraLine || ""}Phone ${esc(d.phone)} (mock)</div>
      </div>`;
  }

  function buildVictimsInfo(d) {
    const inc = d.incident;
    const victimRows = d.victims.map((v) => `
      <tr>
        <td>#${esc(v.id)}</td>
        <td>${statusBadge(v.status)}</td>
        <td>${esc(v.severity)}</td>
        <td class="wrap">${esc(v.notes || "-")}</td>
      </tr>`).join("");
    return `
      <dl class="kv">
        <dt>Priority score</dt><dd>${esc(inc.priority)} (rule-based)</dd>
        <dt>Vehicle</dt><dd class="mono">${esc(inc.regd)}</dd>
        <dt>Crash type</dt><dd>${esc(inc.crash_type)}</dd>
        <dt>Severity / impact</dt><dd>${esc(inc.severity)} / ${esc(inc.impact)} g</dd>
        <dt>Sensor confidence</dt><dd>${esc(inc.sensor_confidence)}</dd>
        <dt>Location</dt><dd class="mono">${esc(Number(inc.lat).toFixed(5))}, ${esc(Number(inc.lon).toFixed(5))} ${confidenceBadge(inc.location_confidence)}</dd>
        <dt>Dispatch distance</dt><dd>${inc.ambulance_straight_km !== null && inc.ambulance_straight_km !== undefined
          ? esc(Number(inc.ambulance_straight_km).toFixed(3)) + " km straight / ETA " + esc(inc.ambulance_eta_min) + " min"
          : "-"}</dd>
        <dt>SMS timestamp</dt><dd class="mono">${esc(inc.sms_timestamp)}</dd>
        <dt>Escalation level</dt><dd>${esc(inc.escalation_level)}</dd>
        <dt>Incoming messages</dt><dd>${esc(inc.incoming_count)}</dd>
        <dt>Created / updated</dt><dd>${fmtTime(inc.created_at)} / ${fmtTime(inc.updated_at)}</dd>
      </dl>
      <table>
        <thead><tr><th>Victim</th><th>Status</th><th>Severity</th><th>Notes</th></tr></thead>
        <tbody>${victimRows || '<tr><td colspan="4" class="empty">No victims.</td></tr>'}</tbody>
      </table>`;
  }

  function buildNotifications(d) {
    if (!d.notifications.length) return '<p class="empty">No notifications yet.</p>';
    return `<ul class="tl">` + d.notifications.map((n) => {
      const cls = n.status === "FAILED" || n.status === "DEAD" ? " tl-bad"
        : n.status === "MISSED" || n.status === "PENDING" ? " tl-warn" : "";
      return `
        <li class="${cls}">
          <div class="tl-top">
            <span class="tl-type">${esc(n.recipient_role)}</span>
            ${statusBadge(n.status)}
            ${escalationBadge(n.escalation_level)}
          </div>
          <div class="tl-time">${fmtTime(n.sent_at)}${n.acked_at ? " &middot; ACK " + fmtTime(n.acked_at) + " (" + esc(n.ack_seconds) + " s)" : ""}</div>
          <div class="tl-msg">To ${esc(n.recipient_phone)} via ${esc(n.actual_phone)} (mock / test)</div>
        </li>`;
    }).join("") + "</ul>";
  }

  function buildAudit(d) {
    if (!d.events.length) return '<p class="empty">No events yet.</p>';
    return `<ul class="tl">` + d.events.slice().reverse().map((e) => {
      const cls = ["REJECTED_SMS", "NOTIFICATION_DEAD", "NOTIFICATION_FAILED"].includes(e.event_type) ? " tl-bad"
        : ["DUPLICATE_SMS", "ALTERED_REPEAT", "MULTI_VICTIM", "ESCALATED", "FOLLOWUP_ESCALATED"].includes(e.event_type) ? " tl-warn" : "";
      return `
        <li class="${cls}">
          <div class="tl-top">
            <span class="tl-type">${esc(e.event_type)}</span>
            <span class="badge neutral">${esc(e.direction)}</span>
          </div>
          <div class="tl-time">${fmtTime(e.timestamp)}</div>
          <div class="tl-msg">${esc(e.message)}</div>
        </li>`;
    }).join("") + "</ul>";
  }

  function renderDetail() {
    const el = $("incident-detail");
    const d = state.selectedDetail;
    if (!d) {
      el.innerHTML = `
        <div class="empty-state">
          <p class="empty-title">No incident selected</p>
          <p class="hint">Send an SMS from the right panel, or select an incident from the list.</p>
        </div>`;
      return;
    }
    const inc = d.incident;
    const states = (state.status && state.status.states) || [];
    const currentIdx = states.indexOf(inc.state);
    const stepper = states.map((s, i) => {
      const cls = i < currentIdx ? "done" : i === currentIdx ? "current" : "";
      return `<div class="step ${cls}">
        <span class="step-num">${i + 1}</span>
        <span class="step-label" title="${esc(s)}">${esc(s)}</span>
      </div>`;
    }).join("");

    const nextState = states[currentIdx + 1] || null;
    const canAck = inc.state === "EMS_NOTIFIED";
    const canAdvance = nextState && nextState !== "EMS_ACKNOWLEDGED";
    const canEscalate = inc.state === "EMS_NOTIFIED" && inc.escalation_level < 1;
    const canFollowup = inc.state === "EMS_ACKNOWLEDGED" && inc.escalation_level < 1;
    const canAddVictim = inc.state !== "INCIDENT_CLOSED";

    const actions = `
      <div class="actions">
        <button class="primary" data-action="ack" ${canAck ? "" : "disabled"}>ACK</button>
        <button data-action="advance" ${canAdvance ? "" : "disabled"}>Advance to ${esc(nextState || "none")}</button>
        <button data-action="escalate" ${canEscalate ? "" : "disabled"}>Escalate now</button>
        <button data-action="followup" ${canFollowup ? "" : "disabled"}>Follow-up</button>
        <button data-action="victim" ${canAddVictim ? "" : "disabled"}>Add victim</button>
      </div>`;

    const ambBadge = d.ambulance ? statusBadge(d.ambulance.ambulance_status || "UNKNOWN") : "";
    const hospBadge = (h) => h ? statusBadge(h.hospital_status || "UNKNOWN") : "";
    const ambExtra = d.ambulance ? `Status: ${esc(d.ambulance.ambulance_status || "UNKNOWN")}. ` : "";
    const hospExtra = (h) => h ? `Trauma level ${esc(h.trauma_level)}. ` : "";

    const cards = `
      <div class="cards">
        ${emsCard("Primary ambulance", d.ambulance, ambBadge, ambExtra)}
        ${emsCard("Backup ambulance", d.backup_ambulance, d.backup_ambulance ? statusBadge(d.backup_ambulance.ambulance_status || "UNKNOWN") : "", "Used on escalation. ")}
        ${emsCard("Primary hospital", d.primary_hospital, hospBadge(d.primary_hospital), hospExtra(d.primary_hospital))}
        ${emsCard("Backup hospital", d.backup_hospital, hospBadge(d.backup_hospital), hospExtra(d.backup_hospital))}
      </div>`;

    const tabs = [
      ["notifications", "Notifications & ACK", d.notifications.length],
      ["audit", "Audit trail", d.events.length],
      ["victims", "Victims & info", d.victims.length],
    ];
    const subtabs = `<div class="subtabs" role="tablist">` + tabs.map(([key, label, count]) =>
      `<button class="subtab ${state.detailTab === key ? "active" : ""}" data-detail-tab="${key}">
        ${esc(label)}<span class="count">${esc(count)}</span>
      </button>`).join("") + "</div>";

    let body = "";
    if (state.detailTab === "notifications") body = buildNotifications(d);
    else if (state.detailTab === "audit") body = buildAudit(d);
    else body = buildVictimsInfo(d);

    el.innerHTML = `
      <div class="detail-head">
        <div>
          <div class="detail-id">${esc(inc.incident_id)}</div>
          <div class="detail-sub">
            <b>${esc(inc.regd)}</b> &middot; ${esc(inc.crash_type)} &middot; ${esc(inc.severity)} &middot; impact ${esc(inc.impact)} g
          </div>
          <div class="detail-sub">
            ${esc(Number(inc.lat).toFixed(5))}, ${esc(Number(inc.lon).toFixed(5))} ${confidenceBadge(inc.location_confidence)}
            &middot; ${fmtTime(inc.created_at)}
          </div>
        </div>
        <div class="detail-badges">
          ${priorityBadge(inc.priority)}
          ${stateBadge(inc.state)}
          ${inc.escalation_level > 0 ? `<span class="badge violet">escalation ${esc(inc.escalation_level)}</span>` : ""}
        </div>
      </div>
      <div class="stepper">${stepper}</div>
      ${actions}
      ${cards}
      ${subtabs}
      <div>${body}</div>`;
  }

  // ------------------------------------------------------------------
  // Map tab (local SVG coordinate grid)
  // ------------------------------------------------------------------
  const MAP = { latMin: 12.72, latMax: 13.22, lonMin: 77.32, lonMax: 77.92, w: 800, h: 560 };

  function project(lat, lon) {
    const x = ((lon - MAP.lonMin) / (MAP.lonMax - MAP.lonMin)) * MAP.w;
    const y = ((MAP.latMax - lat) / (MAP.latMax - MAP.latMin)) * MAP.h;
    return [Math.max(4, Math.min(MAP.w - 4, x)), Math.max(4, Math.min(MAP.h - 4, y))];
  }

  function renderMap() {
    const svg = $("map");
    if (!svg) return;
    const parts = [];
    parts.push(`<rect x="0" y="0" width="${MAP.w}" height="${MAP.h}" fill="#f7fafe"/>`);
    for (let lon = 77.35; lon <= 77.90 + 1e-9; lon += 0.05) {
      const [x] = project(12.9, lon);
      parts.push(`<line x1="${x.toFixed(1)}" y1="0" x2="${x.toFixed(1)}" y2="${MAP.h}" stroke="#e2e8f0" stroke-width="1"/>`);
      parts.push(`<text x="${(x + 3).toFixed(1)}" y="${MAP.h - 6}" font-size="10" fill="#94a3b8">${lon.toFixed(2)}E</text>`);
    }
    for (let lat = 12.75; lat <= 13.20 + 1e-9; lat += 0.05) {
      const [, y] = project(lat, 77.5);
      parts.push(`<line x1="0" y1="${y.toFixed(1)}" x2="${MAP.w}" y2="${y.toFixed(1)}" stroke="#e2e8f0" stroke-width="1"/>`);
      parts.push(`<text x="4" y="${(y - 3).toFixed(1)}" font-size="10" fill="#94a3b8">${lat.toFixed(2)}N</text>`);
    }

    const hospColors = { 1: "#0f5a9c", 2: "#2e7d6b", 3: "#8a94a3" };
    state.ems.hospitals.forEach((h) => {
      const [x, y] = project(h.lat, h.lon);
      const closed = h.hospital_status && h.hospital_status !== "AVAILABLE";
      const color = closed ? "#c7cdd5" : (hospColors[h.trauma_level] || "#8a94a3");
      parts.push(`<rect x="${(x - 4.5).toFixed(1)}" y="${(y - 4.5).toFixed(1)}" width="9" height="9" fill="${color}" stroke="#ffffff" stroke-width="1"><title>${esc(h.name)} | trauma level ${esc(h.trauma_level)} | ${esc(h.hospital_status || "UNKNOWN")}</title></rect>`);
    });

    const ambColors = { AVAILABLE: "#1f7a3d", BUSY: "#64748b", ENROUTE: "#b06000", ARRIVED: "#6b55a3" };
    state.ems.ambulances.forEach((a) => {
      const [x, y] = project(a.lat, a.lon);
      const color = ambColors[a.ambulance_status] || "#9aa3af";
      parts.push(`<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="5.5" fill="${color}" stroke="#ffffff" stroke-width="1"><title>${esc(a.name)} | ${esc(a.ambulance_status || "UNKNOWN availability")}</title></circle>`);
    });

    state.incidents.forEach((d) => {
      const inc = d.incident;
      const [x, y] = project(inc.lat, inc.lon);
      const selected = inc.incident_id === state.selectedId;
      const r = selected ? 8 : 6;
      parts.push(`<g data-map-incident="${esc(inc.incident_id)}" style="cursor:pointer">
        ${selected ? `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r + 5}" fill="none" stroke="#0f2740" stroke-width="1.5"/>` : ""}
        <polygon points="${x.toFixed(1)},${(y - r).toFixed(1)} ${(x + r).toFixed(1)},${y.toFixed(1)} ${x.toFixed(1)},${(y + r).toFixed(1)} ${(x - r).toFixed(1)},${y.toFixed(1)}" fill="#b3261e" stroke="#ffffff" stroke-width="1">
          <title>${esc(inc.incident_id)} | ${esc(inc.priority)} | ${esc(inc.state)}</title>
        </polygon>
      </g>`);
    });

    svg.innerHTML = parts.join("");

    // Side panels for the Map tab.
    const amb = state.ems.ambulances;
    const countBy = (list, key) => list.reduce((acc, item) => {
      const val = item[key] || "UNKNOWN";
      acc[val] = (acc[val] || 0) + 1;
      return acc;
    }, {});
    const ambCounts = countBy(amb, "ambulance_status");
    const hospCounts = countBy(state.ems.hospitals, "hospital_status");
    $("map-facility-summary").innerHTML = `
      <div class="side-row"><span class="k">Ambulances total</span><span class="v">${amb.length}</span></div>
      ${Object.keys(ambCounts).sort().map((k) => `<div class="side-row"><span class="k">${statusBadge(k)}</span><span class="v">${ambCounts[k]}</span></div>`).join("")}
      <div class="side-row"><span class="k">Hospitals total</span><span class="v">${state.ems.hospitals.length}</span></div>
      ${Object.keys(hospCounts).sort().map((k) => `<div class="side-row"><span class="k">${statusBadge(k)}</span><span class="v">${hospCounts[k]}</span></div>`).join("")}
      <div class="side-row"><span class="k">Active incidents</span><span class="v">${state.incidents.filter((d) => d.incident.state !== "INCIDENT_CLOSED").length}</span></div>`;

    const sel = state.incidents.find((d) => d.incident.incident_id === state.selectedId);
    if (sel) {
      const inc = sel.incident;
      $("map-selected").innerHTML = `
        <div class="side-row"><span class="k">Incident</span><span class="v mono">${esc(inc.incident_id)}</span></div>
        <div class="side-row"><span class="k">Priority</span><span class="v">${priorityBadge(inc.priority)}</span></div>
        <div class="side-row"><span class="k">State</span><span class="v">${stateBadge(inc.state)}</span></div>
        <div class="side-row"><span class="k">Vehicle</span><span class="v mono">${esc(inc.regd)}</span></div>
        <div class="side-row"><span class="k">Location</span><span class="v mono">${esc(Number(inc.lat).toFixed(4))}, ${esc(Number(inc.lon).toFixed(4))}</span></div>
        <div class="side-row"><span class="k">Confidence</span><span class="v">${confidenceBadge(inc.location_confidence)}</span></div>
        <div class="side-row"><span class="k">Ambulance</span><span class="v">${esc(sel.ambulance ? sel.ambulance.name : "NONE")}</span></div>
        <div class="side-row"><span class="k">Hospital</span><span class="v">${esc(sel.primary_hospital ? sel.primary_hospital.name : "NONE")}</span></div>`;
    } else {
      $("map-selected").innerHTML = '<p class="empty">Click an incident marker on the map.</p>';
    }
  }

  // ------------------------------------------------------------------
  // Analytics tab
  // ------------------------------------------------------------------
  function renderAnalytics() {
    const m = state.metrics;
    if (m) {
      const stats = [
        ["Total incidents", m.total_incidents],
        ["Escalated", m.escalated_incidents + " (" + Math.round(m.escalation_rate * 100) + "%)"],
        ["Avg time to ACK", m.avg_time_to_ack_seconds === null ? "-" : m.avg_time_to_ack_seconds + " s"],
        ["Avg ACK to ENROUTE", m.avg_time_ack_to_enroute_seconds === null ? "-" : m.avg_time_ack_to_enroute_seconds + " s"],
        ["Avg time to ARRIVED", m.avg_time_to_arrived_seconds === null ? "-" : m.avg_time_to_arrived_seconds + " s"],
        ["Closed incidents", (m.state_counts && m.state_counts.INCIDENT_CLOSED) || 0],
      ];
      $("metrics").innerHTML = stats.map(([label, value]) =>
        `<div class="stat"><div class="num">${esc(value)}</div><div class="label">${esc(label)}</div></div>`).join("");

      const counts = m.priority_counts || {};
      const total = Object.values(counts).reduce((a, b) => a + b, 0) || 1;
      const classBy = {
        "CRITICAL": "critical", "HIGH": "high", "MEDIUM": "medium", "VERIFICATION REQUIRED": "verify",
      };
      const entries = Object.keys(counts).sort((a, b) => counts[b] - counts[a]);
      $("priority-mix").innerHTML = entries.length
        ? entries.map((p) => {
          const pct = Math.round((counts[p] / total) * 100);
          const cls = classBy[p] || "other";
          return `<div class="pmix-row">
            <span>${esc(p)}</span>
            <div class="pmix-track"><div class="pmix-fill ${cls}" style="width:${pct}%"></div></div>
            <span class="mono">${esc(counts[p])}</span>
          </div>`;
        }).join("")
        : '<p class="empty">No incidents yet.</p>';
    }

    const contacts = state.contacts || [];
    if (contacts.length) {
      const rows = contacts.map((c) => `
        <tr>
          <td class="mono">${esc(c.phone)}</td>
          <td>${esc(c.total_sent)}</td>
          <td>${esc(c.total_acked)}</td>
          <td>${Math.round(c.ack_rate * 100)}%</td>
          <td>${esc(c.avg_ack_seconds)} s</td>
          <td>${esc(c.total_missed)}</td>
          <td><b>${esc(c.reliability_score)}</b></td>
        </tr>`).join("");
      $("contacts").innerHTML = `<table>
        <thead><tr><th>Phone</th><th>Sent</th><th>ACK</th><th>ACK rate</th><th>Avg ACK</th><th>Missed</th><th>Score</th></tr></thead>
        <tbody>${rows}</tbody></table>`;
    } else {
      $("contacts").innerHTML = '<p class="empty">No contact history yet.</p>';
    }

    const cov = state.coverage;
    if (cov) {
      const s = cov.summary;
      const rows = cov.zones.slice(0, 40).map((z) => `
        <tr>
          <td class="mono">${esc(z.zone_lat.toFixed(2))}, ${esc(z.zone_lon.toFixed(2))}</td>
          <td>${esc(z.flags.join(", "))}</td>
          <td>${esc(z.nearest_ambulance_km)} km</td>
          <td>${esc(z.nearest_trauma_hospital_km)} km</td>
          <td>${esc(z.risk_score)}</td>
        </tr>`).join("");
      $("coverage").innerHTML = `
        <p class="hint">${esc(s.gap_zone_count)} grid cells flagged: ${esc(s.ambulance_gap_zones)} ambulance gaps, ${esc(s.trauma_gap_zones)} trauma hospital gaps. Thresholds: ambulance ${esc(s.ambulance_gap_threshold_km)} km, trauma ${esc(s.trauma_gap_threshold_km)} km. Grid step ${esc(s.grid_step_deg)} deg.</p>
        <table>
          <thead><tr><th>Zone</th><th>Flags</th><th>Nearest ambulance</th><th>Nearest trauma hospital</th><th>Risk</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="5" class="empty">No coverage gaps in this grid.</td></tr>'}</tbody>
        </table>`;
    }
  }

  // ------------------------------------------------------------------
  // SMS Logs tab
  // ------------------------------------------------------------------
  function renderLogs() {
    if (state.rejected.length) {
      const rows = state.rejected.map((r) => `
        <tr>
          <td class="mono">${fmtTime(r.received_at)}</td>
          <td class="wrap">${esc(r.reason)}</td>
          <td class="mono wrap">${esc(r.raw_message).slice(0, 160)}</td>
        </tr>`).join("");
      $("rejected").innerHTML = `<table>
        <thead><tr><th>Time</th><th>Reason</th><th>Message</th></tr></thead>
        <tbody>${rows}</tbody></table>`;
    } else {
      $("rejected").innerHTML = '<p class="empty">No rejected messages.</p>';
    }

    if (state.pending.length) {
      const rows = state.pending.map((p) => `
        <tr>
          <td class="mono">${esc(p.id)}</td>
          <td class="mono">${esc(p.incident_id || "-")}</td>
          <td class="mono">${esc(p.recipient_phone)}</td>
          <td>${statusBadge(p.status)}</td>
          <td>${esc(p.retries)}</td>
          <td class="mono">${fmtTime(p.last_attempt_at)}</td>
        </tr>`).join("");
      $("pending").innerHTML = `<table>
        <thead><tr><th>ID</th><th>Incident</th><th>Recipient</th><th>Status</th><th>Retries</th><th>Last attempt</th></tr></thead>
        <tbody>${rows}</tbody></table>`;
    } else {
      $("pending").innerHTML = '<p class="empty">Queue is empty.</p>';
    }
  }

  // ------------------------------------------------------------------
  // Facilities tab
  // ------------------------------------------------------------------
  function renderFacilities() {
    const ambRows = state.ems.ambulances.map((a) => {
      const options = ["AVAILABLE", "BUSY", "ENROUTE", "ARRIVED"].map((s) =>
        `<option value="${s}" ${a.ambulance_status === s ? "selected" : ""}>${s}</option>`).join("");
      return `
        <tr>
          <td>${esc(a.name)}</td>
          <td class="mono">${esc(a.phone)}</td>
          <td>${statusBadge(a.ambulance_status || "UNKNOWN")}</td>
          <td>
            <select data-ems-select="${esc(a.id)}">${options}</select>
            <button class="small" data-ems-apply="${esc(a.id)}">Set</button>
          </td>
        </tr>`;
    }).join("");
    $("ambulances").innerHTML = `<table>
      <thead><tr><th>Station</th><th>Phone (mock)</th><th>Status</th><th>Update</th></tr></thead>
      <tbody>${ambRows}</tbody></table>`;

    const hospRows = state.ems.hospitals.map((h) => `
      <tr>
        <td>${esc(h.name)}</td>
        <td>Level ${esc(h.trauma_level)}</td>
        <td>${statusBadge(h.hospital_status || "UNKNOWN")}</td>
        <td class="mono">${esc(h.phone)}</td>
      </tr>`).join("");
    $("hospitals").innerHTML = `<table>
      <thead><tr><th>Hospital</th><th>Trauma</th><th>Status</th><th>Phone (mock)</th></tr></thead>
      <tbody>${hospRows}</tbody></table>`;
  }

  // ------------------------------------------------------------------
  // Data refresh
  // ------------------------------------------------------------------
  async function refresh() {
    if (state.busy) return;
    state.busy = true;
    try {
      const activeOnly = $("active-only").checked;
      const [status, incidentsRes, ems, rejected, pending, metrics, contacts, coverage] = await Promise.all([
        api("/api/status"),
        api("/api/incidents?limit=60" + (activeOnly ? "&active_only=true" : "")),
        api("/api/ems"),
        api("/api/rejected?limit=100"),
        api("/api/pending?limit=100"),
        api("/api/analytics/metrics"),
        api("/api/analytics/contacts"),
        api("/api/analytics/coverage"),
      ]);
      state.status = status;
      state.incidents = incidentsRes.incidents || [];
      state.ems = ems;
      state.rejected = rejected.rejected || [];
      state.pending = pending.pending || [];
      state.metrics = metrics;
      state.contacts = contacts.contacts || [];
      state.coverage = coverage;

      if (state.selectedId) {
        const found = state.incidents.find((d) => d.incident.incident_id === state.selectedId);
        if (found) {
          state.selectedDetail = found;
        } else {
          try {
            state.selectedDetail = await api("/api/incidents/" + encodeURIComponent(state.selectedId));
          } catch (err) {
            state.selectedId = null;
            state.selectedDetail = null;
          }
        }
      }
      if (!state.selectedId && state.incidents.length) {
        state.selectedId = state.incidents[0].incident.incident_id;
        state.selectedDetail = state.incidents[0];
      }

      renderStatus();
      renderTabBadges();
      renderIncidents();
      renderDetail();
      renderMap();
      renderAnalytics();
      renderLogs();
      renderFacilities();
    } catch (err) {
      console.error("Refresh failed:", err);
    } finally {
      state.busy = false;
    }
  }

  async function selectIncident(incidentId, openMonitor) {
    state.selectedId = incidentId;
    const found = state.incidents.find((d) => d.incident.incident_id === incidentId);
    if (found) {
      state.selectedDetail = found;
    } else {
      try {
        state.selectedDetail = await api("/api/incidents/" + encodeURIComponent(incidentId));
      } catch (err) {
        toast(err.message);
      }
    }
    if (openMonitor) setTab("monitor");
    renderIncidents();
    renderDetail();
    renderMap();
  }

  // ------------------------------------------------------------------
  // Demo actions
  // ------------------------------------------------------------------
  function validSample() {
    const ts = new Date().toISOString().replace(/\.\d+Z$/, "Z");
    return `THEERAM|SEVERE|MOTORCYCLE_CRASH|12.9328|77.6272|4.2|KA01AB1234|${ts}|ACTIVE|0.92`;
  }

  function malformedSample() {
    return "THEERAM|SEVERE|MOTORCYCLE_CRASH|12.9352|77.6245|4.2|KA01AB1234|ACTIVE";
  }

  async function sendSms() {
    const raw = $("sms-input").value;
    try {
      const result = await api("/api/sms/inject", {
        method: "POST",
        body: JSON.stringify({ raw: raw, sender: "DASHBOARD" }),
      });
      $("inject-result").textContent = JSON.stringify(result, null, 2);
      if (result.accepted) {
        if (result.incident_id) state.selectedId = result.incident_id;
        setTab("monitor");
        toast(result.status + (result.incident_id ? " - " + result.incident_id : ""));
      } else {
        toast("SMS rejected: " + result.reason);
      }
      await refresh();
    } catch (err) {
      toast(err.message);
    }
  }

  async function handleDetailAction(action) {
    const d = state.selectedDetail;
    if (!d) return;
    const iid = d.incident.incident_id;
    const base = "/api/incidents/" + encodeURIComponent(iid);
    try {
      let result;
      if (action === "ack") {
        result = await api(base + "/ack", { method: "POST", body: JSON.stringify({}) });
        toast("ACK recorded: state " + result.state);
      } else if (action === "advance") {
        result = await api(base + "/advance", { method: "POST", body: JSON.stringify({ actor: "DASHBOARD" }) });
        toast("State changed to " + result.state);
      } else if (action === "escalate") {
        result = await api(base + "/escalate", { method: "POST", body: JSON.stringify({ reason: "dashboard manual" }) });
        toast(result.escalated ? "Escalation sent" : "Not escalated: " + (result.reason || result.error));
      } else if (action === "followup") {
        result = await api(base + "/followup", { method: "POST", body: "{}" });
        toast(result.escalated ? "Follow-up sent" : "Not sent: " + (result.reason || result.error));
      } else if (action === "victim") {
        result = await api(base + "/victims", {
          method: "POST",
          body: JSON.stringify({ status: "ALERTED", severity: "MODERATE", notes: "Added from dashboard" }),
        });
        toast("Victim #" + result.victim_id + " added");
      }
      await refresh();
    } catch (err) {
      toast(err.message);
    }
  }

  function bindEvents() {
    // Tab bar
    document.querySelector(".tabbar").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".tab-btn");
      if (btn) setTab(btn.dataset.tab);
    });

    $("btn-preload-valid").addEventListener("click", () => { $("sms-input").value = validSample(); });
    $("btn-preload-bad").addEventListener("click", () => { $("sms-input").value = malformedSample(); });
    $("btn-send-sms").addEventListener("click", sendSms);

    $("btn-link-toggle").addEventListener("click", async () => {
      const online = !(state.status && state.status.gateway && state.status.gateway.online);
      try {
        await api("/api/demo/link", { method: "POST", body: JSON.stringify({ online: online }) });
        toast(online ? "Link restored (online)" : "Link offline (dead zone simulated)");
        await refresh();
      } catch (err) { toast(err.message); }
    });

    $("btn-retry-pending").addEventListener("click", async () => {
      try {
        const res = await api("/api/demo/retry", { method: "POST", body: "{}" });
        toast(`Retry: attempted ${res.attempted}, sent ${res.sent}, failed ${res.failed}, dead ${res.dead}`);
        await refresh();
      } catch (err) { toast(err.message); }
    });

    $("btn-reset").addEventListener("click", async () => {
      if (!window.confirm("Reset the local database and remove all demo incidents?")) return;
      try {
        await api("/api/demo/reset", { method: "POST", body: "{}" });
        state.selectedId = null;
        state.selectedDetail = null;
        toast("Demo data reset");
        await refresh();
      } catch (err) { toast(err.message); }
    });

    $("active-only").addEventListener("change", refresh);

    $("incident-list").addEventListener("click", (ev) => {
      const card = ev.target.closest("[data-incident]");
      if (card) selectIncident(card.dataset.incident, false);
    });

    $("map").addEventListener("click", (ev) => {
      const g = ev.target.closest("[data-map-incident]");
      if (g) selectIncident(g.dataset.mapIncident, true);
    });

    $("incident-detail").addEventListener("click", (ev) => {
      const sub = ev.target.closest("[data-detail-tab]");
      if (sub) {
        setDetailTab(sub.dataset.detailTab);
        return;
      }
      const btn = ev.target.closest("[data-action]");
      if (btn && !btn.disabled) handleDetailAction(btn.dataset.action);
    });

    $("ambulances").addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-ems-apply]");
      if (!btn) return;
      const emsId = btn.dataset.emsApply;
      const sel = document.querySelector(`[data-ems-select="${emsId}"]`);
      if (!sel) return;
      try {
        await api("/api/ems/" + encodeURIComponent(emsId) + "/status", {
          method: "POST",
          body: JSON.stringify({ status: sel.value }),
        });
        toast("Ambulance " + emsId + " status set to " + sel.value);
        await refresh();
      } catch (err) { toast(err.message); }
    });
  }

  async function init() {
    $("sms-input").value = validSample();
    bindEvents();
    await refresh();
    setInterval(refresh, 2500);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
