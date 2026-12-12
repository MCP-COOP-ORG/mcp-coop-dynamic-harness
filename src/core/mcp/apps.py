"""Модуль виджетов MCP Apps (`io.modelcontextprotocol/ui`, Layer 2).

Содержит:
- Расширение `Apps` с двумя self-contained HTML-ресурсами (`text/html;profile=mcp-app`):
  1. `ui://mcp-coop/status` — дашборд состояния сервисов фабрики, счётчиков БД и Tier 2 провайдеров.
  2. `ui://mcp-coop/context-graph` — интерактивный SVG-граф узлов `.context/` и панель инспектора.
- Метаданные точек входа `com.google.antigravity/ui` (`aux_pane`) для регистрации UI-инструментов
  исключительно через `@apps.tool(...)`.

Инварианты безопасности CSP (`default-src 'none'`):
- Полное отсутствие внешних `<script src>`, `<link>` и CDN URL; только inline CSS/JS.
- Использование CSS-токенов хоста Antigravity с обязательными fallback-значениями.
"""

from __future__ import annotations

import html
import json
from typing import Any

from mcp.server.apps import APP_MIME_TYPE, Apps, ResourceCsp

UI_STATUS_URI: str = "ui://mcp-coop/status"
UI_CONTEXT_GRAPH_URI: str = "ui://mcp-coop/context-graph"
ANTIGRAVITY_UI_META_KEY: str = "com.google.antigravity/ui"

TOOL_STATUS_ENTRYPOINTS: dict[str, Any] = {
    ANTIGRAVITY_UI_META_KEY: {
        "entrypoints": [{"type": "aux_pane", "title": "Factory Status"}]
    }
}
TOOL_CONTEXT_GRAPH_ENTRYPOINTS: dict[str, Any] = {
    ANTIGRAVITY_UI_META_KEY: {
        "entrypoints": [{"type": "aux_pane", "title": "Context Graph"}]
    }
}

_SHARED_BASE_CSS: str = """
:root {
  color-scheme: light dark;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--color-background-primary, #ffffff);
  color: var(--color-text-primary, #1f2328);
  font-family: var(--font-sans, system-ui, -apple-system, sans-serif);
  font-size: 13px;
  line-height: 1.45;
}
.app-shell {
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.app-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--color-border-primary, #d0d7de);
}
.app-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}
.app-subtitle {
  font-size: 12px;
  color: var(--color-text-secondary, #57606a);
}
.btn {
  appearance: none;
  border: 1px solid var(--color-border-primary, #d0d7de);
  background: var(--color-background-secondary, #f6f8fa);
  color: var(--color-text-primary, #1f2328);
  border-radius: 6px;
  padding: 5px 10px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.btn:disabled {
  opacity: 0.55;
  cursor: default;
}
.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.card {
  background: var(--color-background-secondary, #f6f8fa);
  border: 1px solid var(--color-border-primary, #d0d7de);
  border-radius: 8px;
  padding: 10px;
}
.card-label {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--color-text-secondary, #57606a);
  margin-bottom: 4px;
}
.card-value {
  font-size: 15px;
  font-weight: 600;
}
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  border: 1px solid var(--color-border-primary, #d0d7de);
}
.badge-ok {
  background: var(--color-background-success, #dafbe1);
}
.badge-err {
  background: var(--color-background-danger, #ffebe9);
}
.panel {
  background: var(--color-background-secondary, #f6f8fa);
  border: 1px solid var(--color-border-primary, #d0d7de);
  border-radius: 8px;
  padding: 10px;
}
.panel-title {
  margin: 0 0 8px 0;
  font-size: 13px;
  font-weight: 600;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
th, td {
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--color-border-primary, #d0d7de);
}
th {
  color: var(--color-text-secondary, #57606a);
  font-weight: 600;
}
.muted {
  color: var(--color-text-secondary, #57606a);
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
}
"""

_SHARED_BRIDGE_JS: str = """
(function () {
  var nextRpcId = 1;
  var pendingRpc = {};
  var hostCaps = {};

  function applyHostContext(ctx) {
    if (!ctx || typeof ctx !== "object") return;
    if (ctx.theme) {
      document.documentElement.dataset.theme = String(ctx.theme);
    }
    var vars = ctx.styles && ctx.styles.variables;
    if (vars && typeof vars === "object") {
      Object.keys(vars).forEach(function (k) {
        if (k.indexOf("--") === 0 && typeof vars[k] === "string") {
          document.documentElement.style.setProperty(k, vars[k]);
        }
      });
    }
  }

  function sendNotification(method, params) {
    if (!window.parent || window.parent === window) return;
    window.parent.postMessage({ jsonrpc: "2.0", method: method, params: params || {} }, "*");
  }

  function sendRequest(method, params) {
    return new Promise(function (resolve, reject) {
      if (!window.parent || window.parent === window) {
        reject(new Error("No host parent window"));
        return;
      }
      var id = nextRpcId++;
      pendingRpc[id] = { resolve: resolve, reject: reject };
      window.parent.postMessage({ jsonrpc: "2.0", id: id, method: method, params: params || {} }, "*");
    });
  }

  function extractResultPayload(params) {
    if (!params || typeof params !== "object") return null;
    if (params.structuredContent && typeof params.structuredContent === "object") {
      return params.structuredContent;
    }
    var items = Array.isArray(params.content) ? params.content : [];
    for (var i = 0; i < items.length; i++) {
      if (items[i] && items[i].type === "text" && typeof items[i].text === "string") {
        try {
          return JSON.parse(items[i].text);
        } catch (_err) {
          return null;
        }
      }
    }
    return null;
  }

  function reportSize() {
    var h = Math.max(document.documentElement.scrollHeight || 0, 150);
    sendNotification("ui/notifications/size-changed", { height: h });
  }

  window.addEventListener("message", function (event) {
    if (window.parent && window.parent !== window && event.source !== window.parent) return;
    var msg = event.data;
    if (!msg || msg.jsonrpc !== "2.0") return;
    if (Object.prototype.hasOwnProperty.call(msg, "id") && pendingRpc[msg.id]) {
      var cb = pendingRpc[msg.id];
      delete pendingRpc[msg.id];
      if (msg.error) cb.reject(msg.error);
      else cb.resolve(msg.result);
      return;
    }
    if (!msg.method) return;
    if (msg.method === "ui/notifications/host-context-changed") {
      applyHostContext(msg.params);
    } else if (msg.method === "ui/notifications/tool-input") {
      if (typeof window.__onToolInput === "function") window.__onToolInput(msg.params || {});
      reportSize();
    } else if (msg.method === "ui/notifications/tool-result") {
      var payload = extractResultPayload(msg.params);
      if (typeof window.__onToolResult === "function") window.__onToolResult(payload, msg.params);
      reportSize();
    } else if (msg.method === "ui/notifications/tool-cancelled") {
      if (typeof window.__onToolCancelled === "function") window.__onToolCancelled(msg.params || {});
      reportSize();
    }
  });

  window.__mcpAppBridge = {
    init: function (appName, refreshToolName) {
      var refreshBtn = document.getElementById("refresh-btn");
      if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.addEventListener("click", function () {
          if (!hostCaps || !hostCaps.serverTools) return;
          refreshBtn.disabled = true;
          sendRequest("tools/call", { name: refreshToolName, arguments: {} })
            .then(function (res) {
              var payload = extractResultPayload(res);
              if (payload && typeof window.__onToolResult === "function") {
                window.__onToolResult(payload, res);
              }
              reportSize();
            })
            .catch(function (_err) {})
            .finally(function () {
              refreshBtn.disabled = !(hostCaps && hostCaps.serverTools);
            });
        });
      }
      if (typeof ResizeObserver !== "undefined") {
        var ro = new ResizeObserver(function () { reportSize(); });
        ro.observe(document.body);
      }
      sendRequest("ui/initialize", {
        appInfo: { name: appName, version: "1.0.0" },
        appCapabilities: {},
        protocolVersion: "2026-01-26"
      })
        .then(function (result) {
          hostCaps = (result && result.hostCapabilities) || {};
          applyHostContext(result && result.hostContext);
          if (refreshBtn) refreshBtn.disabled = !hostCaps.serverTools;
          sendNotification("ui/notifications/initialized", {});
          reportSize();
        })
        .catch(function () {});
    }
  };
})();
"""

_STATUS_APP_JS: str = """
(function () {
  var statusBanner = document.getElementById("status-banner");
  var servicesGrid = document.getElementById("services-grid");
  var countsGrid = document.getElementById("counts-grid");
  var providersBody = document.getElementById("providers-body");

  function clearEl(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function makeCard(label, value, badgeOk) {
    var card = document.createElement("div");
    card.className = "card";
    var lbl = document.createElement("div");
    lbl.className = "card-label";
    lbl.textContent = label;
    card.appendChild(lbl);
    if (typeof badgeOk === "boolean") {
      var badge = document.createElement("span");
      badge.className = "badge " + (badgeOk ? "badge-ok" : "badge-err");
      badge.textContent = String(value);
      card.appendChild(badge);
    } else {
      var val = document.createElement("div");
      val.className = "card-value";
      val.textContent = String(value);
      card.appendChild(val);
    }
    return card;
  }

  function renderStatus(data) {
    if (!data || typeof data !== "object") return;
    statusBanner.textContent = (data.service || "mcp-coop-core") + " v" + (data.version || "?") + " | tenant=" + (data.tenant_id || "default");

    clearEl(servicesGrid);
    servicesGrid.appendChild(makeCard("PostgreSQL", data.postgres_connected ? "Connected" : "Offline", !!data.postgres_connected));
    servicesGrid.appendChild(makeCard("Redis", data.redis_connected ? "Connected" : "Offline", !!data.redis_connected));
    var emb = data.embedding_client || {};
    var embReady = !!(emb.configured || emb.enabled);
    servicesGrid.appendChild(makeCard("Embeddings", embReady ? (emb.model || "Configured") : "Unconfigured", embReady));
    var agy = data.antigravity_sdk || {};
    var agyReady = !!(agy.configured || agy.available);
    servicesGrid.appendChild(makeCard("Antigravity SDK", agyReady ? (agy.auth_mode || "Ready") : (agy.sdk_installed ? "Installed (Unconfigured)" : "Unavailable"), agyReady));

    clearEl(countsGrid);
    var counts = data.database_counts || {};
    ["projects", "harness_components", "memories", "hook_events", "session_compactions", "project_context_nodes"].forEach(function (key) {
      countsGrid.appendChild(makeCard(key, counts[key] !== undefined ? counts[key] : 0));
    });

    clearEl(providersBody);
    var providers = Array.isArray(data.decision_providers) ? data.decision_providers : [];
    if (!providers.length) {
      var emptyRow = document.createElement("tr");
      var td = document.createElement("td");
      td.colSpan = 5;
      td.className = "muted";
      td.textContent = "No Tier 2 decision providers configured for this tenant.";
      emptyRow.appendChild(td);
      providersBody.appendChild(emptyRow);
      return;
    }
    providers.forEach(function (prov) {
      var tr = document.createElement("tr");
      [
        prov.name || "-",
        prov.dialect || "-",
        prov.priority !== undefined ? String(prov.priority) : "-",
        prov.enabled ? "enabled" : "disabled",
        prov.circuit_status || "healthy"
      ].forEach(function (cell) {
        var td = document.createElement("td");
        td.textContent = cell;
        tr.appendChild(td);
      });
      providersBody.appendChild(tr);
    });
  }

  window.__onToolInput = function () {
    statusBanner.textContent = "Loading Factory status...";
  };
  window.__onToolResult = renderStatus;
  window.__onToolCancelled = function () {
    statusBanner.textContent = "Status request cancelled.";
  };
  window.__mcpAppBridge.init("Factory Status", "coop_get_factory_status");
})();
"""

_GRAPH_APP_CSS: str = """
.graph-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 260px;
  gap: 12px;
}
@media (max-width: 680px) {
  .graph-layout {
    grid-template-columns: 1fr;
  }
}
.svg-wrap {
  background: var(--color-background-secondary, #f6f8fa);
  border: 1px solid var(--color-border-primary, #d0d7de);
  border-radius: 8px;
  overflow: auto;
  min-height: 280px;
}
svg {
  display: block;
  width: 100%;
  height: 320px;
}
.node-box {
  cursor: pointer;
}
.node-rect {
  fill: var(--color-background-primary, #ffffff);
  stroke: var(--color-border-primary, #d0d7de);
  stroke-width: 1.5;
  rx: 8;
}
.node-rect.selected {
  stroke-width: 2.5;
  stroke: var(--color-text-primary, #1f2328);
}
.node-title {
  fill: var(--color-text-primary, #1f2328);
  font-size: 11px;
  font-weight: 600;
}
.node-meta {
  fill: var(--color-text-secondary, #57606a);
  font-size: 10px;
}
.edge-line {
  stroke: var(--color-text-secondary, #57606a);
  stroke-width: 1.4;
  fill: none;
}
.edge-label {
  fill: var(--color-text-secondary, #57606a);
  font-size: 9px;
}
.detail-list {
  margin: 6px 0;
  padding-left: 16px;
}
"""

_GRAPH_APP_JS: str = """
(function () {
  var SVG_NS = "http://www.w3.org/2000/svg";
  var graphSummary = document.getElementById("graph-summary");
  var svgRoot = document.getElementById("graph-svg");
  var inspectorBody = document.getElementById("inspector-body");
  var selectedId = null;
  var currentGraph = null;

  function clearEl(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function svgEl(tag, attrs) {
    var node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        node.setAttribute(k, String(attrs[k]));
      });
    }
    return node;
  }

  function showInspector(nodeObj, validation) {
    clearEl(inspectorBody);
    if (!nodeObj) {
      var p = document.createElement("p");
      p.className = "muted";
      p.textContent = "Click a node in the SVG graph to inspect files, stack tags, and AI Traces.";
      inspectorBody.appendChild(p);
      return;
    }
    var fm = nodeObj.frontmatter || {};
    var fields = [
      ["ID", fm.id || ""],
      ["Class", fm.class || "Module"],
      ["Status", fm.status || "Active"],
      ["Name", fm.name || ""]
    ];
    fields.forEach(function (pair) {
      var row = document.createElement("div");
      var b = document.createElement("strong");
      b.textContent = pair[0] + ": ";
      row.appendChild(b);
      row.appendChild(document.createTextNode(String(pair[1])));
      inspectorBody.appendChild(row);
    });

    var stack = Array.isArray(fm.stack) ? fm.stack : [];
    var stackRow = document.createElement("div");
    stackRow.className = "muted";
    stackRow.textContent = "Stack: " + (stack.length ? stack.join(", ") : "none");
    inspectorBody.appendChild(stackRow);

    var files = Array.isArray(fm.files) ? fm.files : [];
    var filesHdr = document.createElement("div");
    filesHdr.style.marginTop = "8px";
    var filesStrong = document.createElement("strong");
    filesStrong.textContent = "Files (" + files.length + ")";
    filesHdr.appendChild(filesStrong);
    inspectorBody.appendChild(filesHdr);

    var ul = document.createElement("ul");
    ul.className = "detail-list mono";
    files.forEach(function (f) {
      var li = document.createElement("li");
      li.textContent = String(f);
      ul.appendChild(li);
    });
    inspectorBody.appendChild(ul);

    var bodyHdr = document.createElement("div");
    var bodyStrong = document.createElement("strong");
    bodyStrong.textContent = "Body & AI Traces";
    bodyHdr.appendChild(bodyStrong);
    inspectorBody.appendChild(bodyHdr);

    var pre = document.createElement("pre");
    pre.className = "mono";
    pre.style.whiteSpace = "pre-wrap";
    pre.textContent = String(nodeObj.body_md || "");
    inspectorBody.appendChild(pre);

    if (validation && validation.broken_links && validation.broken_links[fm.id]) {
      var warn = document.createElement("div");
      warn.className = "badge badge-err";
      warn.textContent = "Broken links: " + validation.broken_links[fm.id].join(", ");
      inspectorBody.appendChild(warn);
    }
  }

  function renderGraph(data) {
    currentGraph = data;
    clearEl(svgRoot);
    if (!data || typeof data !== "object") return;
    var nodes = Array.isArray(data.nodes) ? data.nodes : [];
    var edges = Array.isArray(data.edges) ? data.edges : [];
    var validation = data.validation || {};
    var isValid = data.is_valid !== undefined ? !!data.is_valid : !!validation.is_valid;
    graphSummary.textContent = "project=" + (data.project_id || "all") + " | nodes=" + nodes.length + " | edges=" + edges.length + " | valid=" + isValid;

    if (!nodes.length) {
      var emptyText = svgEl("text", { x: 20, y: 40, class: "node-meta" });
      emptyText.textContent = data.error ? String(data.error) : "No cloud Context Graph nodes found.";
      svgRoot.appendChild(emptyText);
      showInspector(null, validation);
      return;
    }

    var defs = svgEl("defs");
    var marker = svgEl("marker", {
      id: "arrow",
      viewBox: "0 0 10 10",
      refX: 9,
      refY: 5,
      markerWidth: 6,
      markerHeight: 6,
      orient: "auto-start-reverse"
    });
    marker.appendChild(svgEl("path", { d: "M 0 1 L 10 5 L 0 9 z", fill: "currentColor" }));
    defs.appendChild(marker);
    svgRoot.appendChild(defs);

    var layers = { Module: [], Contract: [], Decision: [] };
    nodes.forEach(function (n) {
      var cls = (n.frontmatter && n.frontmatter.class) || "Module";
      if (!layers[cls]) layers[cls] = [];
      layers[cls].push(n);
    });

    var positions = {};
    var colOrder = ["Module", "Contract", "Decision"];
    Object.keys(layers).forEach(function (cls) {
      if (colOrder.indexOf(cls) === -1) colOrder.push(cls);
    });
    var boxW = 165;
    var boxH = 52;
    var colGap = 210;
    var rowGap = 76;
    var maxRows = 1;

    colOrder.forEach(function (cls, colIdx) {
      var list = layers[cls] || [];
      if (list.length > maxRows) maxRows = list.length;
      list.forEach(function (n, rowIdx) {
        var id = (n.frontmatter && n.frontmatter.id) || ("node-" + rowIdx);
        positions[id] = { x: 20 + colIdx * colGap, y: 20 + rowIdx * rowGap, node: n };
      });
    });

    var svgW = Math.max(640, colOrder.length * colGap + 40);
    var svgH = Math.max(280, maxRows * rowGap + 40);
    svgRoot.setAttribute("viewBox", "0 0 " + svgW + " " + svgH);
    svgRoot.style.height = svgH + "px";

    edges.forEach(function (edge) {
      var src = positions[edge.source];
      var dst = positions[edge.target];
      if (!src || !dst) return;
      var x1 = src.x + boxW;
      var y1 = src.y + boxH / 2;
      var x2 = dst.x;
      var y2 = dst.y + boxH / 2;
      if (src.x >= dst.x) {
        x1 = src.x + boxW / 2;
        y1 = src.y + boxH;
        x2 = dst.x + boxW / 2;
        y2 = dst.y;
      }
      svgRoot.appendChild(svgEl("line", {
        x1: x1, y1: y1, x2: x2, y2: y2,
        class: "edge-line",
        "marker-end": "url(#arrow)"
      }));
      var lbl = svgEl("text", { x: (x1 + x2) / 2, y: (y1 + y2) / 2 - 4, class: "edge-label" });
      lbl.textContent = String(edge.relation || "");
      svgRoot.appendChild(lbl);
    });

    Object.keys(positions).forEach(function (id) {
      var pos = positions[id];
      var fm = pos.node.frontmatter || {};
      var g = svgEl("g", { class: "node-box", transform: "translate(" + pos.x + "," + pos.y + ")" });
      var rect = svgEl("rect", {
        width: boxW,
        height: boxH,
        class: "node-rect" + (selectedId === id ? " selected" : "")
      });
      var title = svgEl("text", { x: 10, y: 21, class: "node-title" });
      title.textContent = String(id).slice(0, 22);
      var meta = svgEl("text", { x: 10, y: 38, class: "node-meta" });
      meta.textContent = (fm.class || "Module") + " | " + (fm.status || "Active");
      g.appendChild(rect);
      g.appendChild(title);
      g.appendChild(meta);
      g.addEventListener("click", function () {
        selectedId = id;
        renderGraph(currentGraph);
        showInspector(pos.node, validation);
      });
      svgRoot.appendChild(g);
    });

    if (selectedId && positions[selectedId]) {
      showInspector(positions[selectedId].node, validation);
    } else {
      showInspector(nodes[0], validation);
    }
  }

  window.__onToolInput = function () {
    graphSummary.textContent = "Loading Context Graph...";
  };
  window.__onToolResult = renderGraph;
  window.__onToolCancelled = function () {
    graphSummary.textContent = "Context Graph request cancelled.";
  };
  window.__mcpAppBridge.init("Context Graph", "coop_query_context_graph");
})();
"""


def _render_mcp_app_document(
    *,
    title: str,
    subtitle_id: str,
    initial_subtitle: str,
    extra_css: str,
    body_html: str,
    app_js: str,
) -> str:
    """Собирает единый self-contained HTML-документ MCP App без внешних зависимостей и CDN."""
    safe_title = html.escape(title)
    safe_subtitle = html.escape(initial_subtitle)
    return (
        "<!doctype html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<title>{safe_title}</title>\n"
        f"<style>{_SHARED_BASE_CSS}{extra_css}</style>\n"
        "</head>\n"
        "<body>\n"
        "<main class=\"app-shell\">\n"
        "  <header class=\"app-header\">\n"
        "    <div>\n"
        f"      <h1 class=\"app-title\">{safe_title}</h1>\n"
        f"      <div id=\"{subtitle_id}\" class=\"app-subtitle\">{safe_subtitle}</div>\n"
        "    </div>\n"
        "    <button id=\"refresh-btn\" class=\"btn\" type=\"button\">Refresh</button>\n"
        "  </header>\n"
        f"{body_html}\n"
        "</main>\n"
        f"<script>{_SHARED_BRIDGE_JS}{app_js}</script>\n"
        "</body>\n"
        "</html>\n"
    )


def render_status_app_html() -> str:
    """Генерирует автономный HTML-виджет состояния MCP-COOP Factory (`ui://mcp-coop/status`)."""
    body_html = """
  <section id="services-grid" class="card-grid"></section>
  <section class="panel">
    <h2 class="panel-title">Database Counts</h2>
    <div id="counts-grid" class="card-grid"></div>
  </section>
  <section class="panel">
    <h2 class="panel-title">Tier 2 Decision Providers</h2>
    <table>
      <thead>
        <tr>
          <th>Name</th>
          <th>Dialect</th>
          <th>Priority</th>
          <th>State</th>
          <th>Circuit</th>
        </tr>
      </thead>
      <tbody id="providers-body"></tbody>
    </table>
  </section>
"""
    return _render_mcp_app_document(
        title="MCP-COOP Factory Status",
        subtitle_id="status-banner",
        initial_subtitle="Waiting for factory status payload...",
        extra_css="",
        body_html=body_html,
        app_js=_STATUS_APP_JS,
    )


def render_context_graph_app_html() -> str:
    """Генерирует автономный SVG-обозреватель Контекстного Графа (`ui://mcp-coop/context-graph`)."""
    body_html = """
  <section class="graph-layout">
    <div class="svg-wrap">
      <svg id="graph-svg" role="img" aria-label="Context Graph SVG"></svg>
    </div>
    <aside class="panel">
      <h2 class="panel-title">Node Inspector</h2>
      <div id="inspector-body" class="muted">Select a node to inspect details.</div>
    </aside>
  </section>
"""
    return _render_mcp_app_document(
        title="Cloud Context Graph Explorer",
        subtitle_id="graph-summary",
        initial_subtitle="Waiting for context graph payload...",
        extra_css=_GRAPH_APP_CSS,
        body_html=body_html,
        app_js=_GRAPH_APP_JS,
    )


def build_mcp_apps_extension() -> Apps:
    """Создаёт расширение `Apps` (`io.modelcontextprotocol/ui`) с двумя CSP-безопасными HTML-ресурсами."""
    apps = Apps()
    apps.add_html_resource(
        UI_STATUS_URI,
        render_status_app_html(),
        name="factory-status-ui",
        title="Factory Status Dashboard",
        description="Interactive MCP-COOP Factory health, counts, and Tier 2 provider status.",
        prefers_border=True,
        csp=ResourceCsp(),
    )
    apps.add_html_resource(
        UI_CONTEXT_GRAPH_URI,
        render_context_graph_app_html(),
        name="context-graph-ui",
        title="Context Graph Explorer",
        description="Interactive SVG explorer for cloud .context/ modules, contracts, and ADRs.",
        prefers_border=True,
        csp=ResourceCsp(),
    )
    return apps


def serialize_tool_json(payload: dict[str, Any]) -> str:
    """Сериализует структурированный результат инструмента в компактный UTF-8 JSON."""
    return json.dumps(payload, ensure_ascii=False)


__all__ = [
    "ANTIGRAVITY_UI_META_KEY",
    "APP_MIME_TYPE",
    "TOOL_CONTEXT_GRAPH_ENTRYPOINTS",
    "TOOL_STATUS_ENTRYPOINTS",
    "UI_CONTEXT_GRAPH_URI",
    "UI_STATUS_URI",
    "build_mcp_apps_extension",
    "render_context_graph_app_html",
    "render_status_app_html",
    "serialize_tool_json",
]
