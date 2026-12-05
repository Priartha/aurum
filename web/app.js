/* AURUM — BTC · GOLD market intelligence */
(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const esc = (value) =>
    String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");

  const S = {
    data: null,
    symbol: "BTC",
    tf: "15m",
    ws: null,
    wsConnected: false,
    wsRetry: 1500,
    chartReady: false,
    chartData: null,
    chartToken: 0,
    chartLoading: false,
    priceChart: null,
    candleSeries: null,
    volumeSeries: null,
    overlaySeries: {},
    rsiChart: null,
    rsiSeries: null,
    planLines: [],
    chartVisibility: { ema20: true, ema50: true, ema200: true, vwap: true, bb: true },
    pendingOpp: null,
    deltaPreviewToken: 0,
    deltaSetupMessage: null,
    journalTab: "lessons",
    toastTimer: null,
    syncing: false,
    clockTimer: null,
    pollTimer: null,
    chartTimer: null,
    deltaAccountTimer: null,
    deltaRefreshing: false,
    deltaAccountError: null,
    gaugeLen: 0,
    lastStateFetch: 0,
    statePending: false,
  };

  // -------------------------------------------------------------------------
  // formatting
  // -------------------------------------------------------------------------
  const fmtPrice = (value) => {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const v = Number(value);
    const digits = v >= 1000 ? 2 : v >= 10 ? 2 : 4;
    return v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  };

  const money = (value, signed = false) => {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const v = Number(value);
    const sign = v < 0 ? "-" : signed && v > 0 ? "+" : "";
    return `${sign}$${Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  };

  const assetBalance = (value, asset) => {
    if (value == null || Number.isNaN(Number(value))) return "—";
    return `${Number(value).toLocaleString("en-US", { maximumFractionDigits: 8 })} ${esc(asset)}`;
  };

  const pct = (value, digits = 2, signed = true) => {
    if (value == null || Number.isNaN(Number(value))) return "—";
    const v = Number(value);
    const sign = signed && v > 0 ? "+" : "";
    return `${sign}${v.toFixed(digits)}%`;
  };

  const compact = (value) => {
    if (value == null || Number.isNaN(Number(value))) return "—";
    return new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 2 }).format(Number(value));
  };

  const compactUsd = (value) => (value == null ? "—" : `$${compact(value)}`);

  const fundingText = (m) => {
    if (m?.funding_pct == null) return "—";
    const rank = m.funding_percentile;
    return rank == null ? pct(m.funding_pct, 4) : `${pct(m.funding_pct, 4)} · ${Math.round(rank)}p`;
  };

  const fundingTitle = (m) => {
    if (m?.funding_pct == null) return "Funding unavailable";
    const bits = [`Funding ${pct(m.funding_pct, 4)}`];
    if (m.funding_percentile != null) bits.push(`${Number(m.funding_percentile).toFixed(0)}th percentile of recent settlements`);
    if (m.funding_interval_h != null) bits.push(`${Number(m.funding_interval_h).toFixed(0)}h interval`);
    if (m.funding_annualized_pct != null) bits.push(`${Number(m.funding_annualized_pct).toFixed(1)}% annualized`);
    if (m.funding_extreme) bits.push("crowded positioning");
    return bits.join(" · ");
  };

  const timeAgo = (iso) => {
    if (!iso) return "—";
    const then = new Date(iso).getTime();
    if (Number.isNaN(then)) return "—";
    const diff = Math.max(0, (Date.now() - then) / 1000);
    if (diff < 8) return "just now";
    if (diff < 60) return `${Math.floor(diff)}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return new Date(then).toLocaleDateString("en-US", { month: "short", day: "numeric" });
  };

  const clockUtc = () => {
    const now = new Date();
    return `${String(now.getUTCHours()).padStart(2, "0")}:${String(now.getUTCMinutes()).padStart(2, "0")}:${String(now.getUTCSeconds()).padStart(2, "0")} UTC`;
  };

  const dirClass = (v) => (Number(v) > 0 ? "positive" : Number(v) < 0 ? "negative" : "flat");
  const scoreClass = (v) => (Number(v) >= 20 ? "positive" : Number(v) <= -20 ? "negative" : "gold");
  const signArrow = (v) => (Number(v) > 0 ? "▲" : Number(v) < 0 ? "▼" : "•");
  const debounce = (fn, ms = 160) => {
    let t;
    return (...args) => {
      clearTimeout(t);
      t = setTimeout(() => fn(...args), ms);
    };
  };
  const setHTML = (el, html) => {
    if (el && el.innerHTML !== html) el.innerHTML = html;
  };

  function toast(message, type = "info") {
    const el = $("#toast");
    if (!el) return;
    el.textContent = message;
    el.className = `toast show ${type}`;
    clearTimeout(S.toastTimer);
    S.toastTimer = setTimeout(() => {
      el.className = "toast";
    }, 4200);
  }

  async function fetchJSON(url, options = {}) {
    const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
    const res = await fetch(url, { ...options, headers });
    if (res.status === 401) {
      location.replace("/login");
      throw new Error("Please sign in again.");
    }
    let body = null;
    try {
      body = await res.json();
    } catch (_) {
      body = null;
    }
    if (!res.ok) {
      throw new Error((body && (body.detail || body.error)) || `Request failed (${res.status})`);
    }
    return body;
  }

  // -------------------------------------------------------------------------
  // state ingestion
  // -------------------------------------------------------------------------
  function applyState(data) {
    if (!data || Date.parse(data.server_time) < Date.parse(S.data?.server_time)) return;
    S.data = data;
    S.lastStateFetch = Date.now();
    renderTop();
    renderTape();
    renderMarketCards();
    renderContext();
    renderBrief();
    renderRisk();
    renderDeltaStatus();
    renderActivity();
    renderScanner();
    renderPositions();
    renderPerformance();
    renderJournal();
    renderLearning();
    renderTrades();
    renderFeed();
    updateChartHeader();
    updatePlanLines();
    if (S.chartReady && !S.chartData && !S.chartLoading) loadChart(true);
  }

  async function fetchState() {
    if (S.statePending) return;
    S.statePending = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const data = await fetchJSON("/api/state", {signal: controller.signal});
      applyState(data);
      return data;
    } catch (err) {
      console.warn("Dashboard state update failed", err.message);
      renderFeed();
    } finally {
      clearTimeout(timeout);
      S.statePending = false;
    }
  }

  // -------------------------------------------------------------------------
  // top / tape
  // -------------------------------------------------------------------------
  function renderTop() {
    if (!S.data) return;
    const account = S.data.account || {};
    const net = Number(account.net_equity ?? account.equity ?? 0);
    const start = Number(account.starting_equity || 1);
    const ret = ((net - start) / start) * 100;
    $("#topEquity").textContent = money(net);
    const delta = $("#topEquityDelta");
    delta.textContent = pct(ret, 2);
    delta.className = `delta ${dirClass(ret)}`;

    const ai = S.data.ai || {};
    const aiChip = $("#aiChip");
    $("#aiChipText").textContent = ai.configured ? `AI · ${String(ai.provider || "llm").toUpperCase()}` : "LOCAL ENGINE";
    aiChip.querySelector(".dot").className = `dot ${ai.configured ? "live" : "warn"}`;

    const settings = S.data.settings || {};
    $("#riskNote").textContent = `Hard caps: max ${settings.max_positions ?? 3} positions · ${settings.leverage_cap ?? 5}× notional · ${settings.max_portfolio_heat_pct ?? 3}% portfolio heat · ${settings.max_spread_bps ?? 12} bps spread · ${settings.min_depth_usd ? `$${Number(settings.min_depth_usd).toLocaleString()}` : "$0"} depth.`;
    $("#footerMeta").textContent = `AURUM v${S.data.version || "1.0"} · Binance + Delta Exchange public data`;
  }

  function renderTape() {
    if (!S.data) return;
    const btc = S.data.markets?.BTC || {};
    const gold = S.data.markets?.GOLD || {};
    $("#tapeBtc").textContent = fmtPrice(btc.price);
    $("#tapeBtcChg").textContent = `${signArrow(btc.change24h)} ${pct(btc.change24h)}`;
    $("#tapeBtcChg").className = dirClass(btc.change24h);
    $("#tapeGold").textContent = fmtPrice(gold.price);
    $("#tapeGoldChg").textContent = `${signArrow(gold.change24h)} ${pct(gold.change24h)}`;
    $("#tapeGoldChg").className = dirClass(gold.change24h);
    const brief = S.data.brief || {};
    $("#tapeBias").textContent = `${brief.sentiment || "—"} ${brief.score != null ? `(${brief.score > 0 ? "+" : ""}${brief.score})` : ""}`;
    $("#tapeBias").className = scoreClass(brief.score);
    $("#tapeFunding").textContent = fundingText(btc);
    $("#tapeFunding").className = dirClass(btc.funding_pct);
    $("#tapeFunding").title = fundingTitle(btc);
    $("#tapeBasis").textContent = btc.basis_bps == null ? "—" : `${Number(btc.basis_bps || 0) >= 0 ? "+" : ""}${Number(btc.basis_bps || 0).toFixed(1)} bps`;
    $("#tapeBasis").className = dirClass(btc.basis_bps);
    $("#tapeTime").textContent = clockUtc();
  }

  function renderContext() {
    if (!S.data) return;
    const s = S.data.session || {};
    const macro = S.data.macro || {};
    const dq = S.data.data_quality || {};
    const ex = S.data.exposure || {};
    const gold = S.data.markets?.GOLD || {};
    const real = macro.real_yield || {};
    const dollar = macro.dollar || {};

    $("#ctxSession").textContent = s.session_label || "—";
    $("#ctxSession").title = s.window ? `${s.window} · UTC hour ${s.utc_hour}` : "";
    $("#ctxLiquidity").textContent = s.liquidity ? String(s.liquidity).toUpperCase() : "—";
    $("#ctxLiquidity").className = s.liquidity === "high" ? "positive" : s.liquidity === "low" ? "negative" : "flat";
    $("#ctxComex").textContent = s.cme_gold_open ? "OPEN" : "CLOSED";
    $("#ctxComex").className = s.cme_gold_open ? "positive" : "negative";

    $("#ctxMacro").textContent = macro.score != null ? `${Number(macro.score) > 0 ? "+" : ""}${Number(macro.score).toFixed(0)} · ${macro.label || ""}` : "—";
    $("#ctxMacro").className = scoreClass(macro.score);
    $("#ctxMacro").title = [...(macro.drivers || []), ...(macro.risks || [])].join(" · ");

    const realChg = real.chg_20d != null ? Number(real.chg_20d) * 100 : null;
    $("#ctxRealYield").textContent = real.value != null
      ? `${Number(real.value).toFixed(2)}%${realChg != null ? ` · ${realChg >= 0 ? "+" : ""}${realChg.toFixed(0)}bp` : ""}`
      : "—";
    $("#ctxRealYield").className = realChg == null ? "flat" : realChg < 0 ? "positive" : "negative";

    const dollarChg = dollar.chg_20d != null && dollar.value ? (Number(dollar.chg_20d) / Math.abs(Number(dollar.value))) * 100 : null;
    $("#ctxDollar").textContent = dollar.value != null
      ? `${Number(dollar.value).toFixed(1)}${dollarChg != null ? ` · ${dollarChg >= 0 ? "+" : ""}${dollarChg.toFixed(2)}%` : ""}`
      : "—";
    $("#ctxDollar").className = dollarChg == null ? "flat" : dollarChg < 0 ? "positive" : "negative";

    const premium = gold.paxg_premium_bps;
    $("#ctxPremium").textContent = premium != null ? `${Number(premium) >= 0 ? "+" : ""}${Number(premium).toFixed(0)} bps` : "—";
    $("#ctxPremium").className = premium == null ? "flat" : Number(premium) > 60 ? "negative" : Number(premium) < -60 ? "positive" : "flat";
    $("#ctxPremium").title = premium == null ? "" : "PAXG perp mark versus spot XAU. A large premium means the token is rich; a discount means it is cheap.";

    $("#ctxCorr").textContent = S.data.correlation_1h != null ? Number(S.data.correlation_1h).toFixed(2) : "—";
    $("#ctxCorr").title = "Rolling 1h log-return correlation. Positive values mean BTC and gold are moving together, which concentrates portfolio risk.";

    $("#ctxData").textContent = dq.score != null ? `${Number(dq.score).toFixed(0)} · ${dq.status || ""}` : "—";
    $("#ctxData").className = dq.score == null ? "flat" : Number(dq.score) >= 80 ? "positive" : Number(dq.score) >= 55 ? "gold" : "negative";
    $("#ctxData").title = dq.stale?.length ? `Stale candles: ${dq.stale.join(", ")}` : "Feed, spread and basis quality.";

    $("#ctxHeat").textContent = ex.heat_pct != null ? `${Number(ex.heat_pct).toFixed(2)}% / ${Number(ex.max_heat_pct ?? 3).toFixed(1)}%` : "—";
    $("#ctxHeat").className = ex.heat_pct == null ? "flat" : Number(ex.heat_pct) > Number(ex.max_heat_pct ?? 3) ? "negative" : "flat";
  }

  // -------------------------------------------------------------------------
  // market cards
  // -------------------------------------------------------------------------
  function renderMarketCards() {
    if (!S.data) return;
    ["BTC", "GOLD"].forEach((sym) => {
      const m = S.data.markets?.[sym] || {};
      const score = Number(m.sentiment || 0);
      $("#price-" + sym).textContent = fmtPrice(m.price);
      const change = $("#change-" + sym);
      change.textContent = m.price_fresh === false ? "Quote unavailable" : `${signArrow(m.change24h)} ${pct(m.change24h)} · 24H`;
      change.className = `mc-change delta ${dirClass(m.change24h)}`;
      $("#funding-" + sym).textContent = fundingText(m);
      $("#funding-" + sym).className = dirClass(m.funding_pct);
      $("#funding-" + sym).title = fundingTitle(m);
      $("#oi-" + sym).textContent = compactUsd(m.oi_usd);
      $("#oi-" + sym).title = m.oi_change_24h_pct != null
        ? `Open interest 24h ${Number(m.oi_change_24h_pct) >= 0 ? "+" : ""}${Number(m.oi_change_24h_pct).toFixed(2)}%${m.oi_percentile != null ? ` · ${Number(m.oi_percentile).toFixed(0)}th percentile` : ""}`
        : "Open interest unavailable";
      $("#basis-" + sym).textContent = m.basis_bps == null ? "—" : `${Number(m.basis_bps || 0) >= 0 ? "+" : ""}${Number(m.basis_bps || 0).toFixed(1)} bps`;
      $("#basis-" + sym).className = dirClass(m.basis_bps);
      $("#basis-" + sym).title = m.basis_source === "delta"
        ? "Delta mark versus Binance spot (Delta venue is liquid enough to trust)"
        : "Binance perpetual mark versus index (Delta venue too thin for a reliable basis)";
      $("#rsi-" + sym).textContent = m.rsi != null ? Number(m.rsi).toFixed(1) : "—";
      $("#sentLabel-" + sym).textContent = m.sentiment_label || "—";
      $("#sentLabel-" + sym).className = scoreClass(score);
      $("#sentScore-" + sym).textContent = `${score > 0 ? "+" : ""}${score.toFixed(0)} / 100`;
      $("#sentConf-" + sym).textContent = m.sentiment_confidence != null ? `${Number(m.sentiment_confidence).toFixed(0)}% confidence` : "—";
      const forecast = String(m.forecast || "SIDEWAYS");
      const forecastEl = $("#forecast-" + sym);
      forecastEl.textContent = `${forecast} · ${Number(m.forecast_probability ?? 50).toFixed(0)}%`;
      forecastEl.className = forecast === "UP" ? "positive" : forecast === "DOWN" ? "negative" : "";
      forecastEl.title = "Probabilistic multi-timeframe model estimate, not a guarantee.";
      const fill = $("#sentFill-" + sym);
      const width = Math.min(50, Math.abs(score) / 2);
      fill.className = `sent-fill ${score >= 0 ? "pos" : "neg"}`;
      fill.style.width = `${width}%`;
      const card = $("#card-" + sym);
      card.classList.toggle("active", S.symbol === sym);
      drawSpark($("#spark-" + sym), m.spark || [], m.change24h);
    });
  }

  function drawSpark(canvas, values, change) {
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth;
    const h = canvas.clientHeight || 54;
    if (!w) return;
    canvas.width = Math.max(1, Math.floor(w * dpr));
    canvas.height = Math.max(1, Math.floor(h * dpr));
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const nums = values.map(Number).filter((v) => Number.isFinite(v));
    if (nums.length < 2) return;
    const color = Number(change) >= 0 ? "#2ed3a0" : "#ff6b6b";
    const min = Math.min(...nums);
    const max = Math.max(...nums);
    const pad = (max - min) * 0.12 || 1;
    const x = (i) => (i / (nums.length - 1)) * (w - 2) + 1;
    const y = (v) => h - 3 - ((v - min + pad) / (max - min + pad * 2)) * (h - 6);
    ctx.beginPath();
    nums.forEach((v, i) => (i === 0 ? ctx.moveTo(x(i), y(v)) : ctx.lineTo(x(i), y(v))));
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, color + "38");
    grad.addColorStop(1, color + "00");
    ctx.lineTo(x(nums.length - 1), h);
    ctx.lineTo(x(0), h);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.beginPath();
    nums.forEach((v, i) => (i === 0 ? ctx.moveTo(x(i), y(v)) : ctx.lineTo(x(i), y(v))));
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.35;
    ctx.lineJoin = "round";
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(x(nums.length - 1), y(nums[nums.length - 1]), 1.8, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
  }

  // -------------------------------------------------------------------------
  // AI brief
  // -------------------------------------------------------------------------
  function renderBrief() {
    if (!S.data) return;
    const b = S.data.brief || {};
    const score = Number(b.score || 0);
    $("#briefScore").textContent = `${score > 0 ? "+" : ""}${score.toFixed(0)}`;
    $("#briefScore").className = scoreClass(score);
    $("#briefLabel").textContent = b.sentiment || "Neutral";
    $("#briefHeadline").textContent = b.headline || "Waiting for the first market read…";
    $("#briefSummary").textContent = b.summary || "The engine is ingesting Binance and Delta data.";
    const source = b.source || "AURUM engine";
    $("#briefSource").textContent = source === "AURUM engine" ? "local engine" : `${source} · ${b.model || "llm"}`;
    $("#briefTime").textContent = b.generated_at ? timeAgo(b.generated_at) : "—";

    const drivers = $("#briefDrivers");
    drivers.innerHTML = (b.drivers || [])
      .slice(0, 5)
      .map((d) => `<span class="chip">${esc(d)}</span>`)
      .join("");

    const risks = $("#briefRisks");
    const riskItems = (b.risks || []).slice(0, 4);
    if (b.ai_error) riskItems.push(`AI provider note: ${b.ai_error}`);
    risks.innerHTML = riskItems.map((r) => `<div class="risk-item">${esc(r)}</div>`).join("");

    $("#briefAction").textContent = b.action || "No action bias available.";
    const bias = b.bias || {};
    $("#briefBias").innerHTML = ["BTC", "GOLD"]
      .map((sym) => {
        const side = String(bias[sym] || "neutral").toLowerCase();
        return `<span class="bias-pill ${side}">${sym} <strong>${esc(side)}</strong></span>`;
      })
      .join("");

    // Gauge
    if (!S.gaugeLen) {
      try {
        S.gaugeLen = $("#gaugeFill").getTotalLength();
      } catch (_) {
        S.gaugeLen = 180;
      }
    }
    const pctScore = Math.max(0, Math.min(1, (score + 100) / 200));
    $("#gaugeFill").style.strokeDasharray = `${pctScore * S.gaugeLen} ${S.gaugeLen}`;
    $("#gaugeNeedle").style.transform = `rotate(${(score / 100) * 90}deg)`;
  }

  // -------------------------------------------------------------------------
  // risk
  // -------------------------------------------------------------------------
  function renderRisk() {
    if (!S.data) return;
    const a = S.data.account || {};
    const s = S.data.settings || {};
    $("#riskOpenPnl").textContent = money(a.open_pnl, true);
    $("#riskOpenPnl").className = dirClass(a.open_pnl);
    $("#riskExposure").textContent = `${Number(a.exposure_pct || 0).toFixed(0)}%`;
    $("#riskDayPnl").textContent = money(a.day_pnl, true);
    $("#riskDayPnl").className = dirClass(a.day_pnl);
    $("#riskPerTrade").textContent = `${Number(s.risk_pct || 0).toFixed(2)}%`;

    const limit = Number(a.daily_loss_limit || 1);
    const used = Math.max(0, -Number(a.day_pnl || 0));
    const usedPct = Math.min(100, (used / limit) * 100);
    $("#guardFill").style.width = `${usedPct}%`;
    $("#guardText").textContent = a.guard_active ? "Triggered" : "Armed";
    $("#guardText").className = a.guard_active ? "danger" : "";
    $("#guardMeta").textContent = `Used ${money(used)} today`;
    $("#guardLimit").textContent = `Cap ${money(limit)}`;

    const toggle = $("#autoToggle");
    if (document.activeElement !== toggle) toggle.checked = Boolean(s.auto_trade);
    $("#paperBrainStatus").textContent = S.data.auto?.status || "Waiting for the first scan";
    $("#paperPosCount").textContent = String((S.data.positions || []).filter((position) => position.source !== "delta_live").length);
    const positions = S.data.positions || [];
    const deployed = positions.reduce((sum, p) => sum + Number(p.risk_usd || 0), 0);
    $("#riskDeployed").textContent = money(deployed);
    $("#riskHeat").textContent = a.heat_pct != null ? `${Number(a.heat_pct).toFixed(2)}% / ${Number(a.max_heat_pct ?? s.max_portfolio_heat_pct ?? 3).toFixed(1)}%` : "—";
    $("#riskHeat").className = a.heat_pct != null && Number(a.heat_pct) > Number(a.max_heat_pct ?? 3) ? "negative" : "";
    $("#riskNotional").textContent = money(a.notional);
    $("#riskMaxNotional").textContent = money(Number(a.equity || 0) * Number(s.leverage_cap || 5));
    $("#riskCooldown").textContent = `${Number(s.cooldown_min || 25).toFixed(0)} min`;
    const session = S.data.session || {};
    $("#riskSession").textContent = `${session.session_label || "—"} · ${String(session.liquidity || "—").toUpperCase()}`;
    $("#riskSession").className = session.liquidity === "high" ? "positive" : session.liquidity === "low" ? "negative" : "";
  }

  // -------------------------------------------------------------------------
  // activity log
  // -------------------------------------------------------------------------
  function renderActivity() {
    if (!S.data) return;
    const events = (S.data.events || []).slice(0, 7);
    $("#activityCount").textContent = String(events.length);
    const body = $("#activityBody");
    if (!events.length) {
      setHTML(body, `<div class="empty-state" style="min-height:90px"><span>Engine events appear here.</span></div>`);
      return;
    }
    setHTML(body, events
      .map((e) => {
        const level = ["profit", "loss", "error", "info"].includes(e.level) ? e.level : "info";
        return `<div class="activity-row">
          <span class="activity-dot ${level}"></span>
          <div><div class="activity-msg">${esc(e.message)}</div><span class="activity-time">${timeAgo(e.ts)} · ${esc(e.kind || "system")}</span></div>
        </div>`;
      })
      .join(""));
  }

  // -------------------------------------------------------------------------
  // scanner
  // -------------------------------------------------------------------------
  function renderScanner() {
    if (!S.data) return;
    const opps = S.data.opportunities || [];
    const held = new Set((S.data.positions || []).map((p) => p.symbol));
    const body = $("#scannerBody");
    const paper = S.data.settings?.execution_mode === "paper";
    const empirical = S.data.empirical || {};
    const watched = getWatched();
    if (!opps.length) {
      const measured = empirical.available
        ? ` Empirical replay of ${Number(empirical.replay_trades || 0).toLocaleString()} real signals: ${empirical.positive_cells}/${empirical.calibrated_cells} cells positive after costs, so the scanner is staying flat rather than forcing a trade.`
        : "";
      setHTML(body, `<tr><td colspan="14" class="empty-cell">No qualified setup right now. The scanner is watching for a volume-confirmed break, VWAP reclaim, pullback or liquidity sweep.${measured}</td></tr>`);
    } else {
      setHTML(body, opps
        .map((o) => {
          const action = held.has(o.symbol)
            ? `<button class="exec-btn" disabled>In trade</button>`
            : o.actionable || (paper && o.paper_trial)
            ? `<button class="exec-btn" data-opp-id="${esc(o.id)}">${o.paper_trial ? "Paper trial" : "Execute"}</button>`
            : `<button class="exec-btn watch-btn ${watched.has(o.id) ? "watching" : ""}" data-watch-id="${esc(o.id)}">${watched.has(o.id) ? "Watching" : "Watch"}</button>`;
          const title = esc([...(o.reasons || []), ...(o.warnings || [])].join(" · "));
          return `<tr data-symbol="${esc(o.symbol)}" data-tf="${esc(o.timeframe)}" title="${title}">
            <td class="rank">${o.rank}</td>
            <td><div class="mkt-cell"><span class="mkt-glyph ${o.symbol === "GOLD" ? "gold" : ""}">${esc(o.glyph)}</span><div><strong>${esc(o.symbol)}</strong><span>${esc(o.label)}</span></div></div></td>
            <td><div class="setup-cell"><strong>${esc(o.setup_label)}</strong><span>${esc(o.regime.replace(/_/g, " "))}</span></div></td>
            <td><span class="tf-pill">${esc(o.timeframe)}</span></td>
            <td><span class="side-pill ${o.side}">${o.side === "long" ? "LONG" : "SHORT"}</span></td>
            <td><div class="score-cell"><div class="score-bar"><div style="width:${Math.min(100, o.score)}%"></div></div><strong>${Number(o.score).toFixed(0)}</strong></div></td>
            <td class="num">${fmtPrice(o.entry)}</td>
            <td class="num muted">${fmtPrice(o.stop)}</td>
            <td class="num">${fmtPrice(o.tp2)}</td>
            <td class="num">${Number(o.rr).toFixed(1)}R</td>
            <td class="win-cell">${Number(o.win_prob).toFixed(0)}%</td>
            <td class="ev-cell ${dirClass(o.ev_r_net)}">${Number(o.ev_r_net).toFixed(2)}R<span>${Number(o.cost_r || 0).toFixed(2)}R cost${Math.abs(Number(o.funding_drag_r || 0)) >= 0.005 ? ` · ${Math.abs(Number(o.funding_drag_r)).toFixed(2)}R funding ${Number(o.funding_drag_r) > 0 ? "cost" : "credit"}` : ""}</span></td>
            <td class="edge-cell">${Number(o.weight).toFixed(2)}×<span>${o.samples ? `${o.samples} trades` : "new"}</span></td>
            <td>${action}</td>
          </tr>`;
        })
        .join(""));
    }
    const actionable = opps.filter((o) => o.actionable || (paper && o.paper_trial)).length;
    const threshold = S.data.settings?.min_score ?? 64;
    const auto = S.data.settings?.auto_trade ? "armed" : "off";
    const edge = empirical.available
      ? ` · empirical ${empirical.positive_cells}/${empirical.calibrated_cells} cells positive`
      : "";
    $("#scannerFoot").innerHTML = `<span>${opps.length} setups · ${actionable} actionable above ${Number(threshold).toFixed(0)} · autopilot ${auto}${edge} · ${esc(S.data.auto?.status || "")}</span><span>updated ${S.data.updated_at ? timeAgo(S.data.updated_at) : "-"}</span>`;
    $("#scanUpdated").textContent = S.data.updated_at ? timeAgo(S.data.updated_at) : "-";
  }

  function getWatched() {
    try {
      return new Set(JSON.parse(localStorage.getItem("aurum.watched") || "[]"));
    } catch (_) {
      return new Set();
    }
  }

  function toggleWatch(id) {
    const watched = getWatched();
    if (watched.has(id)) watched.delete(id);
    else watched.add(id);
    localStorage.setItem("aurum.watched", JSON.stringify([...watched]));
    renderScanner();
    toast(watched.has(id) ? "Setup added to watchlist." : "Setup removed from watchlist.", "success");
  }

  async function loadEmpiricalBoard() {
    const board = $("#empiricalBoard");
    if (!board) return;
    try {
      const result = await fetchJSON("/api/calibration?limit=200");
      const summary = result.summary || {};
      if (!summary.available) return;
      const order = ["BTC|5m", "BTC|15m", "BTC|1h", "BTC|4h", "GOLD|5m", "GOLD|15m", "GOLD|1h", "GOLD|4h"];
      const rows = (result.top || [])
        .filter((row) => /\|(5m|15m|1h|4h)\|\*\|\*$/.test(row.cell || ""))
        .sort((a, b) => order.indexOf(a.cell.replace(/\|\*\|\*$/, "")) - order.indexOf(b.cell.replace(/\|\*\|\*$/, "")));
      if (!rows.length) return;
      const blocked = Number(summary.block_samples || 120);
      const chips = rows
        .map((row) => {
          const label = row.cell.replace(/\|\*\|\*$/, "").replace("|", " ");
          const net = Number(row.net_expectancy_r || 0);
          const veto = Number(row.n || 0) >= blocked && Number(row.edge_low_r || 0) < -0.2;
          return `<span class="emp-chip ${net > 0 ? "pos" : "neg"}${veto ? " veto" : ""}">
            <b>${esc(label)}</b>
            <span>${net >= 0 ? "+" : ""}${net.toFixed(2)}R net</span>
            <i>${Number(row.n || 0).toLocaleString()} trades${veto ? " · vetoed" : ""}</i>
          </span>`;
        })
        .join("");
      const qualified = Object.values(summary.validation || {}).filter(row => row.qualified).length;
      board.innerHTML = `<div class="emp-head"><strong>Measured edge by market</strong><span>Average net R after fees, slippage and spread · ${qualified} 4h pullback directions passed both windows</span></div><div class="emp-chips">${chips}</div>`;
      board.hidden = false;
    } catch {
      board.hidden = true;
    }
  }

  // -------------------------------------------------------------------------
  // positions
  // -------------------------------------------------------------------------
  function renderPositions() {
    if (!S.data) return;
    const positions = S.data.positions || [];
    const paperPositions = positions.filter((position) => position.source !== "delta_live");
    const deltaPositions = positions.filter((position) => position.source === "delta_live");
    $("#paperPosCount").textContent = String(paperPositions.length);
    $("#deltaPosCount").textContent = String(deltaPositions.length);

    const renderCards = (body, rows, emptyMessage) => {
      if (!body) return;
      if (!rows.length) {
        setHTML(body, `<div class="empty-state"><span class="empty-icon">◎</span><strong>${emptyMessage}</strong><span>${body.id === "deltaPositionsBody"
          ? "Open Delta India positions will be synced here automatically."
          : "Paper positions appear here when a setup is executed."}</span></div>`);
        return;
      }
      setHTML(body, rows.map((p) => {
        const cls = dirClass(p.pnl_net);
        const progress = Math.max(0, Math.min(100, Number(p.progress || 0)));
        const isLive = p.source === "delta_live";
        const protection = isLive ? p.protection_status || "UNVERIFIED" : null;
        return `<div class="pos-card" data-pos-symbol="${esc(p.symbol)}" data-pos-tf="${esc(p.timeframe || S.tf)}" title="Show ${esc(p.symbol)} ${esc(p.timeframe || "")} on the chart">
          <div class="pos-top">
            <div class="pos-id"><strong>${esc(p.symbol)}</strong><span class="side-pill ${p.side}">${p.side === "long" ? "LONG" : "SHORT"}</span>${isLive ? '<span class="badge live">DELTA LIVE</span>' : ""}</div>
            <div class="pos-pnl ${cls}">${money(p.pnl_net, true)} <span class="muted">(${Number(p.r).toFixed(2)}R)</span></div>
          </div>
          <div class="pos-meta"><span>ENTRY <b>${fmtPrice(p.entry)}</b></span><span>MARK <b>${fmtPrice(p.mark)}</b></span><span>${isLive ? "CONTRACTS" : "QTY"} <b>${Number(p.qty).toFixed(isLive ? 0 : 5)}</b></span></div>
          <div class="pos-progress"><div style="width:${progress}%"></div></div>
          <div class="pos-meta"><span>STOP <b>${fmtPrice(p.stop)}</b></span>${isLive
            ? `<span>TP2 <b>${fmtPrice(p.tp2)}</b></span><span>PROTECTION <b class="${protection === "protected" ? "positive" : "negative"}">${esc(protection)}</b></span>`
            : `<span>TP1 <b>${fmtPrice(p.tp1)}</b>${p.tp1_hit ? " ✓" : ""}</span><span>TP2 <b>${fmtPrice(p.tp2)}</b></span>`}</div>
          <div class="pos-meta"><span>FUNDING <b class="${dirClass(p.funding)}">${money(p.funding, true)}</b></span><span>SIZE <b>${Number(p.size_mult || 1).toFixed(2)}×</b></span><span>${esc(p.session || "—")} · ${esc(p.regime || "")}</span></div>
          ${p.brain_decision ? `<div class="risk-note">${esc(p.brain_decision)}</div>` : ""}
          <div class="pos-foot"><span>${esc(p.strategy || "setup")} · ${esc(p.timeframe || (isLive ? "Delta Exchange" : ""))} · ${Number(p.age_min || 0).toFixed(0)}m</span><button class="close-btn" data-close-trade="${esc(p.id)}">${isLive ? "Close on Delta" : "Close"}</button></div>
        </div>`;
      }).join(""));
    };

    renderCards($("#positionsBody"), paperPositions, "No open paper positions");
    renderCards($("#deltaPositionsBody"), deltaPositions, "No open Delta positions");
  }

  // -------------------------------------------------------------------------
  // performance
  // -------------------------------------------------------------------------
  function renderPerformance() {
    if (!S.data) return;
    const p = S.data.performance || {};
    const trades = Number(p.trades || 0);
    $("#perfTrades").textContent = `${trades} trade${trades === 1 ? "" : "s"}`;
    const kpis = [
      ["Win rate", trades ? `${Number(p.win_rate).toFixed(1)}%` : "—", p.win_rate >= 50 ? "positive" : trades ? "negative" : ""],
      ["Net P&L", money(p.net_pnl, true), dirClass(p.net_pnl)],
      ["Profit factor", trades ? Number(p.profit_factor).toFixed(2) : "—", p.profit_factor >= 1 ? "positive" : trades ? "negative" : ""],
      ["Expectancy", trades ? `${Number(p.expectancy_r).toFixed(2)}R` : "—", dirClass(p.expectancy_r)],
      ["Max drawdown", trades ? `${Number(p.max_drawdown_pct).toFixed(1)}%` : "—", "negative"],
      ["Sharpe / trade", p.sharpe != null ? Number(p.sharpe).toFixed(2) : "—", p.sharpe >= 1 ? "positive" : ""],
    ];
    $("#perfKpis").innerHTML = kpis
      .map(([label, value, cls]) => `<div class="perf-kpi"><span>${label}</span><strong class="${cls}">${value}</strong></div>`)
      .join("");

    const curve = p.equity_curve || [];
    drawEquity($("#equityChart"), curve, Number(p.starting_equity || 0));
    $("#equityEmpty").style.display = curve.length >= 2 && trades > 0 ? "none" : "grid";

    const cal = (S.data.learning?.calibration || []).find((c) => c.n >= 3);
    const calText = cal ? `Calibration: ${cal.bucket} bucket wins ${cal.win_rate}% over ${cal.n} trades.` : "Calibration begins after a few closed trades.";
    $("#perfNote").innerHTML = `<b>${trades}</b> closed · avg hold <b>${(Number(p.avg_hold_min || 0) / 60).toFixed(1)}h</b> · streak <b>${p.streak > 0 ? "+" + p.streak : p.streak || 0}</b> · funding <b>${money(p.funding_paid, true)}</b> · MFE <b>${Number(p.avg_mfe_r || 0).toFixed(2)}R</b> / MAE <b>${Number(p.avg_mae_r || 0).toFixed(2)}R</b> · ${esc(calText)}`;
  }

  function drawEquity(canvas, curve, starting) {
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth;
    const h = canvas.clientHeight || 112;
    if (!w) return;
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    // grid
    ctx.strokeStyle = "rgba(255,255,255,0.045)";
    ctx.lineWidth = 1;
    [0.25, 0.5, 0.75].forEach((f) => {
      ctx.beginPath();
      ctx.moveTo(0, h * f);
      ctx.lineTo(w, h * f);
      ctx.stroke();
    });

    const values = curve.map((p) => Number(p.equity)).filter((v) => Number.isFinite(v));
    if (values.length < 2) {
      const y = h * 0.55;
      ctx.strokeStyle = "rgba(232,180,74,0.25)";
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
      ctx.setLineDash([]);
      return;
    }
    const min = Math.min(starting || values[0], ...values);
    const max = Math.max(starting || values[0], ...values);
    const pad = (max - min) * 0.14 || 1;
    const lo = min - pad;
    const hi = max + pad;
    const x = (i) => (i / (values.length - 1)) * w;
    const y = (v) => h - 4 - ((v - lo) / (hi - lo)) * (h - 8);
    const color = values[values.length - 1] >= (starting || values[0]) ? "#2ed3a0" : "#ff6b6b";

    if (starting) {
      ctx.strokeStyle = "rgba(255,255,255,0.13)";
      ctx.setLineDash([4, 5]);
      ctx.beginPath();
      ctx.moveTo(0, y(starting));
      ctx.lineTo(w, y(starting));
      ctx.stroke();
      ctx.setLineDash([]);
    }

    ctx.beginPath();
    values.forEach((v, i) => (i === 0 ? ctx.moveTo(x(i), y(v)) : ctx.lineTo(x(i), y(v))));
    ctx.lineTo(x(values.length - 1), h);
    ctx.lineTo(x(0), h);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, color + "2e");
    grad.addColorStop(1, color + "00");
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    values.forEach((v, i) => (i === 0 ? ctx.moveTo(x(i), y(v)) : ctx.lineTo(x(i), y(v))));
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.6;
    ctx.lineJoin = "round";
    ctx.stroke();

    ctx.beginPath();
    ctx.arc(x(values.length - 1), y(values[values.length - 1]), 2.4, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
  }

  // -------------------------------------------------------------------------
  // journal / learning
  // -------------------------------------------------------------------------
  function renderJournal() {
    if (!S.data) return;
    const lessons = S.data.lessons || [];
    const body = $("#journalBody");
    if (!lessons.length) {
      setHTML(body, `<div class="empty-state"><span class="empty-icon">✎</span><strong>No lessons yet</strong><span>Every closed trade is reviewed, tagged and fed back into strategy weights.</span></div>`);
    } else {
      setHTML(body, lessons
        .slice(0, 8)
        .map((l) => {
          const outcome = l.outcome === "win" ? "win" : l.outcome === "loss" ? "loss" : "flat";
          return `<div class="lesson">
            <div class="lesson-head"><span class="outcome ${outcome}">${outcome}</span><strong>${esc(l.symbol || "—")}</strong><span>${esc(l.strategy || "")}</span><span class="source-tag">${esc(l.source || "engine")} · ${timeAgo(l.ts)}</span></div>
            <div class="lesson-text">${esc(l.lesson)}</div>
          </div>`;
        })
        .join(""));
    }
  }

  function renderLearning() {
    if (!S.data) return;
    const learning = S.data.learning || {};
    const board = learning.leaderboard || [];
    const cal = learning.calibration || [];
    const regimes = Object.entries(learning.regimes || {});
    const sessions = Object.entries(learning.sessions || {});
    const body = $("#learningBody");
    let html = "";
    html += `<div class="learning-section"><h4>Adaptive strategy weights</h4>`;
    if (!board.length) {
      html += `<div class="empty-state" style="min-height:60px"><span>Weights appear after closed trades.</span></div>`;
    } else {
      html += `<div class="lb-head"><span>Strategy</span><span style="text-align:right">Trades</span><span style="text-align:right">Win</span><span style="text-align:right">Weight</span></div>`;
      html += board
        .slice(0, 8)
        .map(
          (r) => `<div class="lb-row">
            <div class="lb-name" title="${esc(r.strategy)} · avg ${Number(r.avg_r).toFixed(2)}R">${esc(r.strategy)}</div>
            <div class="lb-num">${r.trades}</div>
            <div class="lb-num">${r.trades ? Number(r.win_rate).toFixed(0) + "%" : "—"}</div>
            <div><div class="lb-bar"><div style="width:${Math.min(100, (r.weight / 1.65) * 100)}%"></div></div><div class="lb-num" style="margin-top:2px">${Number(r.weight).toFixed(2)}×</div></div>
          </div>`
        )
        .join("");
    }
    html += `</div>`;

    html += `<div class="learning-section"><h4>Confidence calibration</h4>`;
    const calRows = cal
      .map((c) => `<div class="cal-row"><span>${esc(c.bucket)} score</span><b>${c.n ? `${c.win_rate}% · n=${c.n}` : "no sample"}</b></div>`)
      .join("");
    html += calRows;
    html += `</div>`;

    html += `<div class="learning-section"><h4>Regime memory</h4>`;
    if (!regimes.length) {
      html += `<div class="cal-row"><span>No regime samples yet</span><b>—</b></div>`;
    } else {
      html += regimes
        .slice(0, 6)
        .map(([key, r]) => `<div class="cal-row"><span>${esc(key.replace(/_/g, " "))}</span><b>${r.n ? `${r.win_rate}% · ${r.avg_r}R · n=${r.n}` : "—"}</b></div>`)
        .join("");
    }
    html += `</div>`;

    html += `<div class="learning-section"><h4>Session memory</h4>`;
    if (!sessions.length) {
      html += `<div class="cal-row"><span>No session samples yet</span><b>—</b></div>`;
    } else {
      html += sessions
        .slice(0, 8)
        .map(([key, r]) => `<div class="cal-row"><span>${esc(key.replace(":", " · ").replace(/_/g, " "))}</span><b>${r.n ? `${r.win_rate}% · ${r.avg_r}R · n=${r.n}` : "—"}</b></div>`)
        .join("");
    }
    html += `</div>`;
    setHTML(body, html);
  }

  function renderTrades() {
    if (!S.data) return;
    const trades = (S.data.recent_trades || []).slice(0, 14);
    const body = $("#tradesBody");
    if (!trades.length) {
      setHTML(body, `<div class="empty-state"><span class="empty-icon">▤</span><strong>No trades yet</strong><span>Paper fills will appear here with their post-trade review.</span></div>`);
      return;
    }
    setHTML(body, trades
      .map((t) => {
        const open = t.status === "open";
        const pnl = Number(t.pnl || 0);
        const cls = open ? "flat" : dirClass(pnl);
        let entryDecision;
        try { entryDecision = JSON.parse(t.features || "{}")?.brain_entry; } catch {}
        const lesson = t.lesson ? `<div class="trade-lesson">${esc(t.lesson)}</div>` : "";
        return `<div class="trade-row">
          <div class="trade-row-main"><span class="side-pill ${t.side}">${String(t.side).toUpperCase()}</span><strong>${esc(t.symbol)}</strong><span>${esc(t.strategy || "")} · ${esc(t.timeframe || "")}${t.source === "paper_trial" ? " · Paper trial" : ""}${t.session ? ` · ${esc(t.session)}` : ""}</span></div>
          <div class="trade-row-side ${cls}">${open ? "OPEN" : money(pnl, true)}<span>${open ? `${Number(t.qty).toFixed(4)} qty` : `${Number(t.r || 0).toFixed(2)}R${Number(t.funding || 0) ? ` · funding ${money(t.funding, true)}` : ""}`}</span></div>
          ${entryDecision ? `<div class="trade-lesson">Entry · ${esc(entryDecision)}</div>` : ""}
          ${!open && entryDecision ? `<div class="trade-lesson">Exit · ${esc(t.reason)}</div>` : ""}
          ${lesson}
        </div>`;
      })
      .join(""));
  }

  function setJournalTab(tab) {
    S.journalTab = tab;
    $$("#journalTabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    $("#journalBody").classList.toggle("hidden", tab !== "lessons");
    $("#learningBody").classList.toggle("hidden", tab !== "learning");
    $("#tradesBody").classList.toggle("hidden", tab !== "trades");
  }

  // -------------------------------------------------------------------------
  // connection
  // -------------------------------------------------------------------------
  function setFeedChip(dot, text) {
    const chip = $("#feedChip");
    chip.querySelector(".dot").className = `dot ${dot}`;
    $("#feedText").textContent = text;
    $("#railStatus").className = `rail-dot ${dot === "live" ? "live" : dot === "warn" ? "warn" : "off"}`;
  }

  function renderFeed() {
    if (!S.data) {
      setFeedChip("warn", "CONNECTING");
      return;
    }
    // Use server time for quote age even when the viewer's clock differs.
    const now = Date.parse(S.data.server_time) + Date.now() - S.lastStateFetch;
    let freshCount = 0;
    for (const symbol of ["BTC", "GOLD"]) {
      const market = S.data.markets?.[symbol];
      const timestamp = Date.parse(market?.ts);
      const fresh = market?.price > 0 && market.price_fresh && now - timestamp <= 60000;
      const label = $("#quote-" + symbol);
      if (Number.isFinite(timestamp)) {
        label.textContent = (fresh ? "" : "Stale · ") + new Date(timestamp).toISOString().slice(11, 19) + " UTC";
      } else {
        label.textContent = "Awaiting quote";
      }
      label.parentElement.classList.toggle("fresh", Boolean(fresh));
      if (fresh) freshCount++;
    }
    if (!freshCount) setFeedChip("warn", S.data.updated_at ? "STALE QUOTES" : "AWAITING QUOTES");
    else if (freshCount < 2 || S.data.health?.status === "degraded") setFeedChip("warn", "DEGRADED");
    else setFeedChip("live", S.wsConnected ? "LIVE FEED" : "LIVE · POLLING");
  }

  function connectWS() {
    if (S.ws && (S.ws.readyState === WebSocket.OPEN || S.ws.readyState === WebSocket.CONNECTING)) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    let ws;
    try {
      ws = new WebSocket(`${proto}//${location.host}/ws`);
    } catch (_) {
      scheduleReconnect();
      return;
    }
    S.ws = ws;
    ws.onopen = () => {
      S.wsConnected = true;
      S.wsRetry = 1500;
      renderFeed();
    };
    ws.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "state" && msg.data) applyState(msg.data);
      } catch (err) {
        console.warn("Dashboard stream update failed", err.message);
      }
    };
    ws.onclose = () => {
      S.wsConnected = false;
      renderFeed();
      scheduleReconnect();
    };
    ws.onerror = () => {
      try {
        ws.close();
      } catch (_) {}
    };
  }

  function scheduleReconnect() {
    setTimeout(connectWS, S.wsRetry);
    S.wsRetry = Math.min(10000, S.wsRetry * 1.6);
  }

  // -------------------------------------------------------------------------
  // chart
  // -------------------------------------------------------------------------
  function initCharts() {
    if (!window.LightweightCharts) {
      const el = $("#priceChart");
      if (el) el.innerHTML = `<div class="chart-loading">Chart library failed to load.</div>`;
      return;
    }
    const LWC = window.LightweightCharts;
    const priceEl = $("#priceChart");
    const rsiEl = $("#rsiChart");
    priceEl.querySelector(".chart-loading")?.remove();

    const baseOptions = {
      layout: {
        background: { type: "solid", color: "transparent" },
        textColor: "#7f8b9b",
        fontSize: 10,
        fontFamily: "'Cascadia Code', 'Segoe UI', monospace",
      },
      grid: {
        vertLines: { color: "rgba(255,255,255,0.035)" },
        horzLines: { color: "rgba(255,255,255,0.035)" },
      },
      crosshair: {
        mode: LWC.CrosshairMode.Normal,
        vertLine: { color: "rgba(232,180,74,0.35)", width: 1, style: LWC.LineStyle.Dashed, labelBackgroundColor: "#1b2430" },
        horzLine: { color: "rgba(232,180,74,0.22)", width: 1, style: LWC.LineStyle.Dashed, labelBackgroundColor: "#1b2430" },
      },
      rightPriceScale: { borderColor: "rgba(255,255,255,0.07)", scaleMargins: { top: 0.08, bottom: 0.22 } },
      timeScale: { borderColor: "rgba(255,255,255,0.07)", timeVisible: true, secondsVisible: false, rightOffset: 5 },
      localization: { priceFormatter: (p) => fmtPrice(p) },
      handleScroll: true,
      handleScale: true,
    };

    S.priceChart = LWC.createChart(priceEl, {
      ...baseOptions,
      width: priceEl.clientWidth,
      height: priceEl.clientHeight || 386,
    });

    S.candleSeries = S.priceChart.addCandlestickSeries({
      upColor: "#2ed3a0",
      downColor: "#ff6b6b",
      borderVisible: false,
      wickUpColor: "#2ed3a0",
      wickDownColor: "#ff6b6b",
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });

    S.volumeSeries = S.priceChart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
    });
    S.volumeSeries.priceScale().applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });

    S.overlaySeries.ema20 = S.priceChart.addLineSeries({ color: "#f0b35b", lineWidth: 1.5, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
    S.overlaySeries.ema50 = S.priceChart.addLineSeries({ color: "#59c8ff", lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
    S.overlaySeries.ema200 = S.priceChart.addLineSeries({ color: "#a78bfa", lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
    S.overlaySeries.vwap = S.priceChart.addLineSeries({ color: "rgba(233,238,245,0.55)", lineWidth: 1, lineStyle: LWC.LineStyle.Dashed, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
    S.overlaySeries.bbUp = S.priceChart.addLineSeries({ color: "rgba(255,255,255,0.15)", lineWidth: 1, lineStyle: LWC.LineStyle.Dotted, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
    S.overlaySeries.bbLow = S.priceChart.addLineSeries({ color: "rgba(255,255,255,0.15)", lineWidth: 1, lineStyle: LWC.LineStyle.Dotted, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });

    S.priceChart.subscribeCrosshairMove((param) => {
      if (!param.time || !param.seriesData) return;
      const bar = param.seriesData.get(S.candleSeries);
      if (bar) setOHLC(bar);
    });

    S.rsiChart = LWC.createChart(rsiEl, {
      ...baseOptions,
      width: rsiEl.clientWidth,
      height: rsiEl.clientHeight || 84,
      timeScale: { ...baseOptions.timeScale, visible: false },
      rightPriceScale: { borderColor: "rgba(255,255,255,0.05)", scaleMargins: { top: 0.15, bottom: 0.15 } },
      crosshair: {
        ...baseOptions.crosshair,
        vertLine: { ...baseOptions.crosshair.vertLine, labelVisible: false },
      },
    });
    S.rsiSeries = S.rsiChart.addLineSeries({
      color: "#59c8ff",
      lineWidth: 1.3,
      lastValueVisible: true,
      priceLineVisible: false,
      priceFormat: { type: "price", precision: 1, minMove: 0.1 },
      autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
    });
    S.rsiSeries.createPriceLine({ price: 70, color: "rgba(255,107,107,0.35)", lineWidth: 1, lineStyle: LWC.LineStyle.Dashed, axisLabelVisible: false, title: "" });
    S.rsiSeries.createPriceLine({ price: 30, color: "rgba(46,211,160,0.35)", lineWidth: 1, lineStyle: LWC.LineStyle.Dashed, axisLabelVisible: false, title: "" });

    S.rsiChart.subscribeCrosshairMove((param) => {
      if (!param.time || !param.seriesData) return;
      const val = param.seriesData.get(S.rsiSeries);
      if (val) $("#rsiValue").textContent = Number(val.value).toFixed(1);
    });

    const sync = (src, dst) => {
      src.timeScale().subscribeVisibleLogicalRangeChange((range) => {
        if (!range || S.syncing) return;
        S.syncing = true;
        try {
          dst.timeScale().setVisibleLogicalRange(range);
        } catch (_) {}
        S.syncing = false;
      });
    };
    sync(S.priceChart, S.rsiChart);
    sync(S.rsiChart, S.priceChart);

    const ro = new ResizeObserver(() => {
      if (!S.priceChart) return;
      S.priceChart.applyOptions({ width: priceEl.clientWidth, height: priceEl.clientHeight || 386 });
      S.rsiChart.applyOptions({ width: rsiEl.clientWidth, height: rsiEl.clientHeight || 84 });
    });
    ro.observe(priceEl);
    ro.observe(rsiEl);
    S.chartReady = true;
  }

  function applyChartVisibility() {
    const v = S.chartVisibility;
    ["ema20", "ema50", "ema200", "vwap"].forEach((key) => {
      S.overlaySeries[key]?.applyOptions({ visible: Boolean(v[key]) });
    });
    ["bbUp", "bbLow"].forEach((key) => {
      S.overlaySeries[key]?.applyOptions({ visible: Boolean(v.bb) });
    });
    $$("#chartControls [data-overlay]").forEach((button) => {
      button.classList.toggle("active", Boolean(v[button.dataset.overlay]));
    });
  }

  async function loadChart(fit = false) {
    if (!S.chartReady) return;
    const token = ++S.chartToken;
    S.chartLoading = true;
    try {
      const data = await fetchJSON(`/api/chart/${S.symbol}?tf=${S.tf}&limit=320`);
      if (token !== S.chartToken) return;
      $("#priceChart .chart-loading")?.remove();
      S.chartData = data;
      S.candleSeries.setData(data.candles || []);
      S.volumeSeries.setData(
        (data.candles || []).map((c) => ({
          time: c.time,
          value: c.volume,
          color: c.close >= c.open ? "rgba(46,211,160,0.22)" : "rgba(255,107,107,0.22)",
        }))
      );
      ["ema20", "ema50", "ema200", "vwap", "bbUp", "bbLow"].forEach((key) => {
        const sourceKey = key === "bbUp" ? "bb_up" : key === "bbLow" ? "bb_low" : key;
        if (S.overlaySeries[key]) S.overlaySeries[key].setData(data.overlays?.[sourceKey] || []);
      });
      S.rsiSeries.setData(data.rsi || []);
      const markers = [];
      if (data.plan && data.candles?.length) {
        const last = data.candles[data.candles.length - 1];
        markers.push({
          time: last.time,
          position: data.plan.side === "long" ? "belowBar" : "aboveBar",
          color: data.plan.side === "long" ? "#2ed3a0" : "#ff6b6b",
          shape: data.plan.side === "long" ? "arrowUp" : "arrowDown",
          text: `${data.plan.setup} · ${data.plan.score.toFixed(0)}`,
        });
      }
      if (data.position && data.candles?.length) {
        const last = data.candles[data.candles.length - 1];
        markers.push({
          time: last.time,
          position: data.position.side === "long" ? "belowBar" : "aboveBar",
          color: "#e8b44a",
          shape: "circle",
          text: "OPEN",
        });
      }
      if (S.candleSeries.setMarkers) S.candleSeries.setMarkers(markers);
      applyChartVisibility();
      if (fit) S.priceChart.timeScale().fitContent();
      if (data.candles?.length) setOHLC(data.candles[data.candles.length - 1]);
      const lastRsi = (data.rsi || []).slice(-1)[0];
      if (lastRsi) $("#rsiValue").textContent = Number(lastRsi.value).toFixed(1);
      $("#chartSource").textContent = `${String(data.source || "binance").toUpperCase()} · ${S.tf.toUpperCase()}`;
      updateChartHeader();
      updatePlanLines();
    } catch (err) {
      if (token === S.chartToken) {
        const el = $("#priceChart");
        let status = el.querySelector(".chart-loading");
        if (!status) {
          status = document.createElement("div");
          status.className = "chart-loading";
          el.append(status);
        }
        status.textContent = `Chart update unavailable: ${err.message}`;
      }
    } finally {
      if (token === S.chartToken) S.chartLoading = false;
    }
  }

  function setOHLC(c) {
    if (!c) return;
    $("#ohlcRow").innerHTML = `<span>O <b>${fmtPrice(c.open)}</b></span><span>H <b>${fmtPrice(c.high)}</b></span><span>L <b>${fmtPrice(c.low)}</b></span><span>C <b>${fmtPrice(c.close)}</b></span><span class="chart-source" id="chartSource"></span>`;
    const src = S.chartData ? `${String(S.chartData.source || "binance").toUpperCase()} · ${S.tf.toUpperCase()}` : "";
    const el = $("#chartSource");
    if (el) el.textContent = src;
  }

  function updateChartHeader() {
    if (!S.data) return;
    const m = S.data.markets?.[S.symbol] || {};
    $("#chartPrice").textContent = fmtPrice(m.price);
    const change = $("#chartChange");
    change.textContent = pct(m.change24h);
    change.className = `delta ${dirClass(m.change24h)}`;
    $$("#symbolSwitch button").forEach((b) => b.classList.toggle("active", b.dataset.symbol === S.symbol));
    $$("#tfSwitch button").forEach((b) => b.classList.toggle("active", b.dataset.tf === S.tf));
    $$(".market-card").forEach((c) => c.classList.toggle("active", c.dataset.symbol === S.symbol));
  }

  function updatePlanLines() {
    if (!S.candleSeries || !S.data) return;
    S.planLines.forEach((line) => {
      try {
        S.candleSeries.removePriceLine(line);
      } catch (_) {}
    });
    S.planLines = [];
    const positions = S.data.positions || [];
    const position = positions.find((p) => p.symbol === S.symbol && p.timeframe === S.tf);
    let plan = null;
    if (position) {
      plan = { ...position, kind: "position" };
    } else {
      const opps = S.data.opportunities || [];
      plan = opps.find((o) => o.symbol === S.symbol && o.timeframe === S.tf);
      if (plan) plan = { ...plan, kind: "plan" };
    }
    if (!plan) {
      $("#legendPlan").textContent = `No active ${S.symbol} plan on ${S.tf}`;
      return;
    }
    const LWC = window.LightweightCharts;
    const long = plan.side === "long";
    const levels = [
      { price: plan.entry, color: "#e8b44a", title: `${plan.kind === "position" ? "IN" : "PLAN"} ${long ? "LONG" : "SHORT"}` },
      { price: plan.stop, color: "#ff6b6b", title: "STOP" },
      { price: plan.tp1, color: "#2ed3a0", title: "TP1" },
      { price: plan.tp2, color: "#79e6c4", title: "TP2" },
    ];
    levels.forEach((lvl) => {
      if (lvl.price == null) return;
      S.planLines.push(
        S.candleSeries.createPriceLine({
          price: Number(lvl.price),
          color: lvl.color,
          lineWidth: 1,
          lineStyle: LWC.LineStyle.Dashed,
          axisLabelVisible: true,
          title: lvl.title,
        })
      );
    });
    const tag = plan.kind === "position" ? "IN POSITION" : "PLAN";
    $("#legendPlan").textContent = `${tag} · ${long ? "LONG" : "SHORT"} · ${esc(plan.setup_label || plan.setup || plan.strategy || "")} · score ${plan.score != null ? Number(plan.score).toFixed(0) : "—"}`;
  }

  function selectSymbol(symbol, tf = S.tf) {
    if (S.chartReady && (S.symbol !== symbol || S.tf !== tf)) {
      S.chartData = null;
      for (const series of [S.candleSeries, S.volumeSeries, S.rsiSeries, ...Object.values(S.overlaySeries)]) {
        series.setData([]);
      }
      $("#ohlcRow").textContent = "";
      $("#rsiValue").textContent = "—";
    }
    S.symbol = symbol;
    S.tf = tf;
    updateChartHeader();
    loadChart(true);
  }

  // -------------------------------------------------------------------------
  // settings / trade dialogs
  // -------------------------------------------------------------------------
  function openSettings() {
    if (!S.data) return;
    const s = S.data.settings || {};
    $("#setRisk").value = s.risk_pct ?? 0.75;
    $("#setMaxPos").value = s.max_positions ?? 3;
    $("#setMinScore").value = s.min_score ?? 64;
    $("#setDailyLoss").value = s.max_daily_loss_pct ?? 3;
    $("#setCooldown").value = s.cooldown_min ?? 25;
    $("#setLeverage").value = s.leverage_cap ?? 5;
    $("#setHeat").value = s.max_portfolio_heat_pct ?? 3;
    $("#setLossStreak").value = s.max_consecutive_losses ?? 4;
    $("#setLossPause").value = s.loss_pause_min ?? 120;
    $("#setSpread").value = s.max_spread_bps ?? 12;
    $("#setDepth").value = s.min_depth_usd ?? 20000;
    $("#setAuto").checked = Boolean(s.auto_trade);
    renderAIStatus();
    renderDeltaStatus();
    const dlg = $("#settingsDialog");
    if (!dlg.open) dlg.showModal();
    loadResearchStatus();
    loadCalibrationStatus();
  }

  async function loadCalibrationStatus() {
    const status = $("#calibrationStatus");
    if (!status) return;
    try {
      const result = await fetchJSON("/api/calibration?limit=1");
      const s = result.summary || {};
      if (!s.available) {
        status.textContent = "Empirical calibration is not loaded. Run tools/optimize.py to replay real candles.";
        return;
      }
      const when = s.generated_at ? timeAgo(s.generated_at) : "recently";
      status.textContent = `Empirical replay ${when} · up to ${s.window_days} days of Binance history · ${Number(s.replay_trades || 0).toLocaleString()} simulated signals · ${s.positive_cells}/${s.calibrated_cells} calibrated cells positive after costs.`;
    } catch {
      // Keep the static hint if the calibration endpoint is unavailable.
    }
  }

  async function loadResearchStatus() {
    const status = $("#researchStatus");
    if (!status) return;
    try {
      const result = await fetchJSON("/api/research?limit=100");
      const rows = result.strategies || [];
      if (!rows.length) return;
      const latest = rows[0];
      const approved = rows.filter((row) => row.approved).length;
      const when = latest.ts ? timeAgo(latest.ts) : "recently";
      status.textContent = `Last run ${when} · ${latest.window_days}-day window · ${approved} of ${rows.length} stored candidates passed the train/test gate. Results are gross R before fees, slippage and funding.`;
    } catch {
      // Keep the static hint if the research history is unavailable.
    }
  }

  function renderAIStatus() {
    const ai = S.data?.ai || {};
    const chain = ai.chain || [];
    let html = `<b>AI brain:</b> ${ai.configured ? `${esc(ai.provider)} · ${esc(ai.model)}` : "local deterministic engine"}`;
    html += `<div class="ai-chain">${chain.length ? chain.map((c) => `<span>${esc(c.name)} · ${esc(c.model)}</span>`).join("") : `<span>no LLM key detected</span>`}</div>`;
    html += ai.configured
      ? `<div style="margin-top:6px">Calls: ${ai.calls} · errors: ${ai.errors}${ai.last_latency_ms ? ` · last ${ai.last_latency_ms}ms` : ""}</div>`
      : `<div style="margin-top:6px">Add <code>GEMINI_API_KEY</code> to <code>.env</code>, then restart.</div>`;
    if (ai.last_error) html += `<div style="margin-top:6px;color:var(--red)">Last error: ${esc(ai.last_error)}</div>`;
    $("#aiStatus").innerHTML = html;
  }

  function renderDeltaStatus() {
    const delta = S.data?.delta || {};
    const usdBalance = delta.account?.assets?.find((row) => row.asset === "USD");
    const balanceChip = $("#deltaAvailableBalance");
    if (balanceChip) {
      balanceChip.textContent = usdBalance ? money(usdBalance.available_balance) : "—";
      const refreshedAt = delta.account?.updated_at ? new Date(delta.account.updated_at).toLocaleTimeString() : "not loaded";
      balanceChip.parentElement.title = usdBalance
        ? `Available USD collateral for live sizing; wallet refreshed ${refreshedAt}.`
        : "Delta USD available balance is not loaded. Refresh the wallet or verify the account.";
    }

    const chip = $("#deltaChip");
    const chipText = $("#deltaChipText");
    const dot = chip?.querySelector(".dot");
    const mode = S.data?.settings?.execution_mode;
    const venue = delta.venue || "Delta India";
    const positionsVenue = $("#deltaPositionsVenue");
    if (positionsVenue) positionsVenue.textContent = `${venue.toUpperCase()} · LIVE`;
    if (chip && chipText && dot) {
      const state = delta.execution_error || delta.position_sync_error
        ? "warn" : delta.enabled ? "live" : delta.configured ? "warn" : "off";
      chipText.textContent = delta.execution_error
        ? "DELTA · LOCKED"
        : delta.position_sync_error
          ? "DELTA · SYNC ISSUE"
          : delta.enabled ? "DELTA · ARMED" : delta.configured ? "DELTA · NOT ARMED" : "DELTA · OFF";
      dot.className = `dot ${state}`;
      chip.title = delta.execution_error
        ? `Live entries are locked: ${delta.execution_error}`
        : delta.position_sync_error
          ? `Delta position sync failed; new entries are blocked: ${delta.position_sync_error}`
          : delta.enabled
        ? `${venue} is armed; manual confirmation is required for every live order.`
        : delta.configured
          ? "Delta credentials are configured, but live execution is not armed."
          : "Delta is not configured. Click to open setup.";
      chip.setAttribute("aria-label", chip.title);
    }

    const badge = $("#executionBadge");
    if (badge) {
      const liveMode = mode === "delta_live";
      const liveHealthy = delta.enabled && !delta.execution_error && !delta.position_sync_error;
      badge.textContent = liveMode ? (liveHealthy ? "LIVE ARMED" : "LIVE CHECK") : "PAPER";
      badge.className = `badge ${liveMode ? (liveHealthy ? "live" : "paper") : "paper"}`;
    }

    let message = S.deltaSetupMessage || (delta.execution_error
      ? `Live entries are locked for safety: ${delta.execution_error}`
      : delta.position_sync_error
        ? `Delta position sync failed; new entries are blocked until reconciliation succeeds: ${delta.position_sync_error}`
        : delta.enabled
        ? `${venue} is armed. Each live order needs manual confirmation, and autopilot cannot submit live orders.`
      : delta.configured
        ? "Delta API credentials are loaded but not verified; live orders are disabled."
        : "Delta is not configured. Open Settings, enter both API values, then select Verify & arm Delta.");
    const livePositions = Array.isArray(delta.positions) ? delta.positions : [];
    if (livePositions.length) {
      const protectedCount = livePositions.filter((position) => position.protection_status === "protected").length;
      const livePnl = livePositions.reduce((sum, position) => sum + Number(position.pnl_net || 0), 0);
      message += ` ${venue} reports ${livePositions.length} open position(s); ${protectedCount}/${livePositions.length} have verified reduce-only stops; unrealized P&L ${money(livePnl, true)}.`;
    }
    const settingsStatus = $("#deltaStatus");
    const dashboardStatus = $("#deltaLiveStatus");
    if (settingsStatus) settingsStatus.textContent = message;
    if (dashboardStatus) dashboardStatus.textContent = message;
    renderDeltaPositionSync(delta, venue);
    renderDeltaAccount();
  }

  function renderDeltaPositionSync(delta, venue) {
    const sync = $("#deltaPositionsSync");
    if (!sync) return;
    sync.classList.toggle("error", Boolean(delta.position_sync_error));
    if (delta.position_sync_error) {
      sync.textContent = `Position sync issue: ${delta.position_sync_error}`;
      return;
    }
    if (delta.positions_updated_at) {
      const syncedAt = new Date(delta.positions_updated_at);
      sync.textContent = `${venue} synced ${timeAgo(delta.positions_updated_at)} · updates automatically.`;
      sync.title = `Last position sync: ${syncedAt.toLocaleString()}`;
    } else if (delta.configured) {
      sync.textContent = `Waiting for the first ${venue} position sync.`;
      sync.removeAttribute("title");
    } else {
      sync.textContent = "Connect and verify Delta to track live positions here.";
      sync.removeAttribute("title");
    }
  }

  function renderDeltaAccount() {
    const body = $("#deltaAccountBody");
    if (!body) return;
    const delta = S.data?.delta || {};
    const account = delta.account;
    if (!delta.configured) {
      body.textContent = "Connect and verify Delta to load wallet balances.";
      return;
    }
    if (!account) {
      body.textContent = delta.account_error || "Wallet balance has not been loaded yet.";
      return;
    }

    const assets = account.assets || [];
    const relevant = assets.filter((row) =>
      Number(row.total_balance || 0) !== 0 ||
      Number(row.available_balance || 0) !== 0 ||
      Number(row.position_margin || 0) !== 0 ||
      Number(row.order_margin || 0) !== 0 ||
      row.asset === "USD"
    );
    const rows = relevant.map((row) => `
      <div class="delta-balance-row">
        <div>${esc(row.asset)}</div>
        <div><span>Available</span><strong>${assetBalance(row.available_balance, row.asset)}</strong></div>
        <div><span>Total · locked</span><strong>${assetBalance(row.total_balance, row.asset)} · ${assetBalance(row.locked_balance, row.asset)}</strong></div>
      </div>`).join("");
    const updated = account.updated_at ? new Date(account.updated_at).toLocaleTimeString() : "—";
    const error = S.deltaAccountError || delta.account_error;
    body.innerHTML = `${rows || `<div>No non-zero wallet balances returned.</div>`}
      <div class="delta-account-meta">Available balance is refreshed before sizing; last account refresh ${esc(updated)}. USD collateral is used for live BTCUSD/PAXGUSD sizing.</div>
      ${error ? `<div class="delta-account-error">Balance refresh failed: ${esc(error)}</div>` : ""}`;
  }

  async function refreshDeltaAccount(showToast = false) {
    if (S.deltaRefreshing || !S.data?.delta?.configured) return;
    const btn = $("#refreshDeltaAccount");
    const original = btn?.textContent;
    S.deltaRefreshing = true;
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Loading…";
    }
    try {
      const result = await fetchJSON("/api/delta/account");
      if (S.data?.delta) S.data.delta.account = result.account;
      S.deltaAccountError = null;
      renderDeltaStatus();
      if (showToast) toast("Delta wallet balance refreshed.", "success");
    } catch (err) {
      S.deltaAccountError = err.message;
      renderDeltaStatus();
      if (showToast) toast(err.message, "error");
    } finally {
      S.deltaRefreshing = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = original || "Refresh";
      }
    }
  }

  async function setupDelta() {
    const apiKey = $("#deltaApiKey").value.trim();
    const apiSecret = $("#deltaApiSecret").value.trim();
    if (!apiKey || !apiSecret) {
      renderDeltaSetupError("Paste both the API key and API secret before verifying.");
      return;
    }
    const btn = $("#setupDelta");
    btn.disabled = true;
    const originalText = btn.textContent;
    btn.textContent = "Verifying…";
    renderDeltaSetupStatus("Verifying Delta credentials and loading contract details. This can take several seconds.");
    try {
      await fetchJSON("/api/delta/setup", {
        method: "POST",
        body: JSON.stringify({
          api_key: apiKey,
          api_secret: apiSecret,
          require_confirmation: true,
        }),
      });
      $("#deltaApiKey").value = "";
      $("#deltaApiSecret").value = "";
      S.deltaSetupMessage = null;
      toast("Delta credentials verified. Live adapter is armed.", "success");
      await fetchState();
      await refreshDeltaAccount(false);
      renderDeltaStatus();
    } catch (err) {
      renderDeltaSetupError(err.message);
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }

  function renderDeltaSetupStatus(message) {
    S.deltaSetupMessage = message;
    const settingsStatus = $("#deltaStatus");
    const dashboardStatus = $("#deltaLiveStatus");
    if (settingsStatus) settingsStatus.textContent = message;
    if (dashboardStatus) dashboardStatus.textContent = message;
  }

  function renderDeltaSetupError(message) {
    renderDeltaSetupStatus(`Delta setup failed: ${message}`);
  }

  async function terminateDelta() {
    if (!window.confirm("Terminate all Delta open orders and positions? This disables live trading immediately.")) return;
    try {
      await fetchJSON("/api/delta/terminate", { method: "POST" });
      toast("All Delta orders and positions termination requested.", "success");
      await fetchState();
      renderDeltaStatus();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function killAllTrades() {
    const warning = [
      "KILL ALL TRADES?",
      "",
      "This will close all Delta live positions, cancel every open Delta order, and close all paper positions at their latest market prices.",
      "It will disable autopilot and switch AURUM to paper mode. This cannot be undone.",
      "",
      "Continue?",
    ].join("\n");
    if (!window.confirm(warning)) return;
    const btn = $("#killAllTrades");
    const originalText = btn?.textContent || "KILL ALL TRADES";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "CLOSING…";
    }
    try {
      const result = await fetchJSON("/api/trades/kill-all", { method: "POST" });
      toast(
        `Kill-all complete: ${result.delta_closed ? "Delta account confirmed flat" : "Delta account was not checked"}; ${result.paper_closed} paper position(s) closed. Live execution and autopilot are disabled.`,
        "success",
      );
      await fetchState();
    } catch (err) {
      toast(err.message, "error");
      await fetchState();
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = originalText;
      }
    }
  }

  async function runResearch() {
    const btn = $("#runResearch");
    btn.disabled = true;
    $("#researchStatus").textContent = "Testing completed candles across BTC and GOLD (minimum 20 train/test trades per candidate)…";
    try {
      let result = await fetchJSON("/api/research/run?window_days=30&background=true", { method: "POST" });
      const runId = result.id;
      let misses = 0;
      while (result.state === "running") {
        await new Promise(resolve => setTimeout(resolve, 1500));
        try {
          result = await fetchJSON("/api/research/status");
          misses = 0;
        } catch (err) {
          if (!(err instanceof TypeError) || ++misses >= 8) throw err;
          $("#researchStatus").textContent = "Reconnecting to the research run…";
          continue;
        }
        if (result.id !== runId) throw new Error("Run status changed. Reopen Settings to see the saved results.");
      }
      if (result.state === "failed") throw new Error(result.error);
      const approved = (result.top || []).filter((row) => row.approved).length;
      $("#researchStatus").textContent = `${approved} strategies passed the 30-day train/test gate; ${result.tested} parameter combinations were tested. Results are gross R before fees, slippage, and funding.`;
      toast("Historical strategy research completed.", "success");
    } catch (err) {
      $("#researchStatus").textContent = err instanceof TypeError
        ? "Lost contact with AURUM. Reopen Settings when connected to check the last saved run."
        : `Historical research failed: ${err.message}`;
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function saveSettings() {
    const payload = {
      risk_pct: Number($("#setRisk").value),
      max_positions: Number($("#setMaxPos").value),
      min_score: Number($("#setMinScore").value),
      max_daily_loss_pct: Number($("#setDailyLoss").value),
      cooldown_min: Number($("#setCooldown").value),
      leverage_cap: Number($("#setLeverage").value),
      max_portfolio_heat_pct: Number($("#setHeat").value),
      max_consecutive_losses: Number($("#setLossStreak").value),
      loss_pause_min: Number($("#setLossPause").value),
      max_spread_bps: Number($("#setSpread").value),
      min_depth_usd: Number($("#setDepth").value),
      auto_trade: $("#setAuto").checked,
    };
    const btn = $("#saveSettings");
    btn.disabled = true;
    try {
      await fetchJSON("/api/settings", { method: "POST", body: JSON.stringify(payload) });
      $("#settingsDialog").close();
      toast("Risk settings saved.", "success");
      await fetchState();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function resetPaper() {
    if (!window.confirm("Reset the paper account? All trades, lessons and learned weights will be cleared.")) return;
    const btn = $("#resetBtn");
    btn.disabled = true;
    try {
      await fetchJSON("/api/reset", { method: "POST", body: JSON.stringify({}) });
      $("#settingsDialog").close();
      toast("Paper account reset to the starting balance.", "success");
      S.chartData = null;
      await fetchState();
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function toggleAutopilot(enabled) {
    try {
      await fetchJSON("/api/settings", { method: "POST", body: JSON.stringify({ auto_trade: enabled }) });
      const live = S.data?.settings?.execution_mode === "delta_live";
      toast(enabled
        ? live ? "Autopilot enabled; Delta confirmation still gates every live order." : "Autopilot armed — paper execution only."
        : "Autopilot disabled.", "success");
      await fetchState();
    } catch (err) {
      toast(err.message, "error");
      $("#autoToggle").checked = !enabled;
    }
  }

  function openTradeDialog(oppId) {
    if (!S.data) return;
    const opp = (S.data.opportunities || []).find((o) => o.id === oppId);
    if (!opp) {
      toast("That opportunity expired. Wait for the next scan.", "error");
      return;
    }
    S.pendingOpp = { ...opp, ticketMode: S.data.settings.execution_mode };
    const live = S.data.settings?.execution_mode === "delta_live";
    const modalHead = $("#tradeDialog .modal-head h2");
    if (modalHead) modalHead.textContent = live ? "Confirm live Delta trade" : "Confirm paper trade";
    const confirmBtn = $("#confirmTrade");
    if (confirmBtn) {
      confirmBtn.textContent = live ? "Execute live on Delta" : "Execute paper trade";
      confirmBtn.disabled = live;
    }
    const warnings = (opp.warnings || []).map((w) => `<div class="tp-warning">${esc(w)}</div>`).join("");
    const reasons = (opp.reasons || []).map((r) => `<li>${esc(r)}</li>`).join("");
    $("#tradePreview").innerHTML = `
      <div class="tp-head">
        <div><strong>${esc(opp.symbol)} · ${opp.side === "long" ? "LONG" : "SHORT"}</strong><span>${esc(opp.setup_label)} · ${esc(opp.timeframe)} · ${esc(opp.regime.replace(/_/g, " "))}</span></div>
        <span>SCORE ${Number(opp.score).toFixed(0)}</span>
      </div>
      <div class="tp-grid">
        <div><span>Entry</span><strong>${fmtPrice(opp.entry)}</strong></div>
        <div><span>Stop</span><strong>${fmtPrice(opp.stop)}</strong></div>
        <div><span>Target</span><strong>${fmtPrice(opp.tp2)}</strong></div>
        <div><span>${live ? "Delta contracts" : "Quantity"}</span>${live
          ? `<input id="deltaContracts" class="contract-input" type="number" min="1" step="1" value="1" inputmode="numeric" aria-label="Delta contract quantity">`
          : `<strong>${Number(opp.qty).toFixed(5)}</strong>`}</div>
        <div><span>${live ? "Estimated stop risk" : "Risk"}</span><strong id="tradeRisk">${live ? "—" : money(opp.risk_usd)}</strong></div>
        ${live ? `<div><span>Risk % of available USD</span><strong id="tradeRiskPct">—</strong></div>` : ""}
        <div><span>Notional</span><strong id="tradeNotional">${live ? "—" : money(opp.notional)}</strong></div>
        <div><span>R : R</span><strong>${Number(opp.rr).toFixed(2)}R</strong></div>
        <div><span>Est. win</span><strong>${Number(opp.win_prob).toFixed(0)}%</strong></div>
        <div><span>Confidence</span><strong>${Number(opp.confidence).toFixed(0)}%</strong></div>
      </div>
      ${live ? `<div class="delta-sizing-status" id="deltaSizingStatus">Loading Delta quote and available balance to calculate your selected contract size…</div>` : ""}
      <div class="tp-reasons"><strong>Why the engine likes it</strong><ul>${reasons}</ul></div>
      ${warnings}
      <div class="settings-note">${live
        ? "Choose a whole-contract quantity. Estimated stop loss is shown as a percentage of available USD; the selected size is rechecked against collateral, notional and product limits before submission."
        : `Paper fill includes ${S.data.settings?.slippage_bps ?? 2} bps slippage and ${S.data.settings?.fee_bps ?? 5} bps taker fee per side. Stop is hard; TP1 banks half and moves the stop to break-even.`}</div>`;
    const dlg = $("#tradeDialog");
    if (!dlg.open) dlg.showModal();
    if (live) loadDeltaTradePreview(opp.id, null);
  }

  async function loadDeltaTradePreview(opportunityId, contracts) {
    const requestToken = ++S.deltaPreviewToken;
    const confirmBtn = $("#confirmTrade");
    const status = $("#deltaSizingStatus");
    if (confirmBtn) confirmBtn.disabled = true;
    try {
      const result = await fetchJSON("/api/delta/preview", {
        method: "POST",
        body: JSON.stringify({
          opportunity_id: opportunityId,
          contracts,
        }),
      });
      if (S.pendingOpp?.id !== opportunityId || requestToken !== S.deltaPreviewToken) return;
      const preview = result.preview || {};
      const contractsInput = $("#deltaContracts");
      if (contractsInput) {
        if (contracts == null) contractsInput.value = String(preview.size ?? preview.minimum_size ?? 1);
        contractsInput.min = String(preview.minimum_size ?? 1);
        if (preview.maximum_size > 0) contractsInput.max = String(preview.maximum_size);
        else contractsInput.removeAttribute("max");
      }
      if ($("#tradeRisk")) $("#tradeRisk").textContent = preview.estimated_risk == null ? "—" : money(preview.estimated_risk);
      if ($("#tradeRiskPct")) $("#tradeRiskPct").textContent = preview.risk_pct_of_balance == null
        ? "—"
        : pct(preview.risk_pct_of_balance, 2, false);
      if ($("#tradeNotional")) $("#tradeNotional").textContent = preview.notional == null ? "—" : money(preview.notional);
      if (status) {
        status.classList.toggle("error", !preview.executable);
        status.textContent = preview.executable
          ? `Selected ${preview.size} contract(s) · estimated stop loss ${money(preview.estimated_risk)} (${pct(preview.risk_pct_of_balance, 2, false)} of available ${assetBalance(preview.available_balance, preview.currency)}) · notional ${money(preview.notional)} · maximum ${preview.maximum_size} under current caps.`
          : `${preview.reason || "This contract quantity exceeds the available collateral or product limits."}${preview.estimated_risk == null ? "" : ` Selected quantity stop-loss estimate: ${money(preview.estimated_risk)} (${pct(preview.risk_pct_of_balance, 2, false)} of available balance).`}`;
      }
      if (confirmBtn) confirmBtn.disabled = !preview.executable;
    } catch (err) {
      if (S.pendingOpp?.id !== opportunityId || requestToken !== S.deltaPreviewToken) return;
      if (status) {
        status.classList.add("error");
        status.textContent = `Live sizing unavailable: ${err.message}. No order can be submitted until the balance and contract are verified.`;
      }
      if (confirmBtn) confirmBtn.disabled = true;
    }
  }

  async function confirmTrade() {
    if (!S.pendingOpp) return;
    const opportunity = S.pendingOpp;
    if (opportunity.ticketMode !== S.data?.settings?.execution_mode) {
      $("#tradeDialog").close();
      S.pendingOpp = null;
      toast("Execution mode changed. Open a new trade ticket.", "error");
      return;
    }
    const live = opportunity.ticketMode === "delta_live";
    const btn = $("#confirmTrade");
    btn.disabled = true;
    try {
      const result = await fetchJSON("/api/trade/open", {
        method: "POST",
        body: JSON.stringify({
          opportunity_id: opportunity.id,
          contracts: live ? Number($("#deltaContracts")?.value) : null,
        }),
      });
      $("#tradeDialog").close();
      const trade = result.trade || {};
      if (live) {
        toast(trade.filled
          ? `${trade.size} ${trade.contract || opportunity.symbol} contract(s) filled on Delta.`
          : "Delta IOC order was not filled; no position was opened.", trade.filled ? "success" : "error");
      } else {
        toast(`${opportunity.symbol} ${opportunity.side.toUpperCase()} opened in the paper account.`, "success");
      }
      S.pendingOpp = null;
      await fetchState();
      if (live) await refreshDeltaAccount(false);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function closePosition(tradeId) {
    const isLive = tradeId.startsWith("delta:");
    if (!window.confirm(isLive
      ? "Submit a reduce-only market order to close this Delta position?"
      : "Close this paper position at the live mark?")) return;
    try {
      await fetchJSON(`/api/trade/${encodeURIComponent(tradeId)}/close`, { method: "POST" });
      toast(isLive ? "Delta close order submitted and position reconciled." : "Position closed and reviewed.", "success");
      await fetchState();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function refreshBrief() {
    const btn = $("#refreshBrief");
    btn.disabled = true;
    const original = btn.textContent;
    btn.textContent = "Thinking…";
    try {
      await fetchJSON("/api/brief/refresh", { method: "POST" });
      await fetchState();
      toast("Market read refreshed.", "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }

  // -------------------------------------------------------------------------
  // events / boot
  // -------------------------------------------------------------------------
  function bindEvents() {
    $("#logoutBtn").addEventListener("click", async () => {
      try {
        await fetchJSON("/api/logout", {method: "POST"});
        location.replace("/login");
      } catch (err) { toast(err.message, "error"); }
    });
    $("#settingsBtn")?.addEventListener("click", openSettings);
    $("#settingsBtn2")?.addEventListener("click", openSettings);
    $("#deltaChip")?.addEventListener("click", openSettings);
    $("#saveSettings")?.addEventListener("click", saveSettings);
    $("#resetBtn")?.addEventListener("click", resetPaper);
    $("#setupDelta")?.addEventListener("click", setupDelta);
    $("#terminateDelta")?.addEventListener("click", terminateDelta);
    $("#killAllTrades")?.addEventListener("click", killAllTrades);
    $("#refreshDeltaAccount")?.addEventListener("click", () => refreshDeltaAccount(true));
    $("#runResearch")?.addEventListener("click", runResearch);
    $("#refreshBrief")?.addEventListener("click", refreshBrief);
    $("#confirmTrade")?.addEventListener("click", confirmTrade);
    $("#tradePreview")?.addEventListener("change", (event) => {
      if (event.target?.id !== "deltaContracts" || !S.pendingOpp) return;
      const contracts = Number(event.target.value);
      const status = $("#deltaSizingStatus");
      const confirmBtn = $("#confirmTrade");
      if (!Number.isInteger(contracts) || contracts < Number(event.target.min)) {
        if (status) {
          status.classList.add("error");
          status.textContent = `Enter a whole-contract quantity of at least ${event.target.min}.`;
        }
        if (confirmBtn) confirmBtn.disabled = true;
        return;
      }
      loadDeltaTradePreview(S.pendingOpp.id, contracts);
    });
    $("#viewAllBtn")?.addEventListener("click", () => {
      setJournalTab("trades");
      $("#learning").scrollIntoView({ behavior: "smooth", block: "center" });
    });
    $("#autoToggle")?.addEventListener("change", (e) => toggleAutopilot(e.target.checked));
    $("#setAuto")?.addEventListener("change", () => {});

    $$("[data-close]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const dlg = document.getElementById(btn.dataset.close);
        if (dlg?.open) dlg.close();
      })
    );

    $$("#symbolSwitch button").forEach((btn) =>
      btn.addEventListener("click", () => selectSymbol(btn.dataset.symbol))
    );
    $$("#tfSwitch button").forEach((btn) => btn.addEventListener("click", () => selectSymbol(S.symbol, btn.dataset.tf)));
    $$(".market-card").forEach((card) => {
      card.addEventListener("click", () => selectSymbol(card.dataset.symbol));
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          selectSymbol(card.dataset.symbol);
        }
      });
    });

    $("#scannerBody")?.addEventListener("click", (e) => {
      const watch = e.target.closest("[data-watch-id]");
      if (watch) {
        e.stopPropagation();
        toggleWatch(watch.dataset.watchId);
        return;
      }
      const btn = e.target.closest("[data-opp-id]");
      if (btn) {
        openTradeDialog(btn.dataset.oppId);
        return;
      }
      const row = e.target.closest("tr[data-symbol]");
      if (row) selectSymbol(row.dataset.symbol, row.dataset.tf);
    });
    $("#chartControls")?.addEventListener("click", (e) => {
      const button = e.target.closest("[data-overlay]");
      if (button) {
        const key = button.dataset.overlay;
        S.chartVisibility[key] = !S.chartVisibility[key];
        applyChartVisibility();
        return;
      }
      if (e.target.closest("[data-chart-reset]")) {
        S.chartVisibility = { ema20: true, ema50: true, ema200: true, vwap: true, bb: true };
        applyChartVisibility();
        S.priceChart?.timeScale().fitContent();
      }
    });

    ["#positionsBody", "#deltaPositionsBody"].forEach((selector) => {
      $(selector)?.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-close-trade]");
        if (btn) {
          closePosition(btn.dataset.closeTrade);
          return;
        }
        const card = e.target.closest("[data-pos-symbol]");
        if (card) selectSymbol(card.dataset.posSymbol, card.dataset.posTf || S.tf);
      });
    });

    $("#journalTabs")?.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-tab]");
      if (btn) setJournalTab(btn.dataset.tab);
    });

    $$(".rail-btn[data-target]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const target = document.getElementById(btn.dataset.target);
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
        $$(".rail-btn[data-target]").forEach((b) => b.classList.toggle("active", b === btn));
      })
    );

    const navSections = ["terminal", "scanner", "positions", "learning"].map((id) => document.getElementById(id)).filter(Boolean);
    if ("IntersectionObserver" in window) {
      const observer = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (!entry.isIntersecting) return;
            const id = entry.target.id;
            $$(".rail-btn[data-target]").forEach((b) => b.classList.toggle("active", b.dataset.target === id));
          });
        },
        { rootMargin: "-30% 0px -55% 0px", threshold: 0.01 }
      );
      navSections.forEach((s) => observer.observe(s));
    }

    window.addEventListener(
      "resize",
      debounce(() => {
        if (S.data) {
          renderMarketCards();
          drawEquity($("#equityChart"), S.data.performance?.equity_curve || [], Number(S.data.performance?.starting_equity || 0));
        }
      }, 180)
    );

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        fetchState();
        if (S.data?.delta?.configured) refreshDeltaAccount(false);
        if (S.chartReady) loadChart(false);
      }
    });
  }

  function startTimers() {
    clearInterval(S.clockTimer);
    S.clockTimer = setInterval(() => {
      $("#tapeTime").textContent = clockUtc();
    }, 1000);
    clearInterval(S.pollTimer);
    S.pollTimer = setInterval(() => {
      renderFeed();
      if (!S.wsConnected || Date.now() - S.lastStateFetch >= 18000) fetchState();
    }, 12000);
    clearInterval(S.chartTimer);
    S.chartTimer = setInterval(() => {
      if (document.visibilityState === "visible" && S.chartReady && !S.chartLoading) loadChart(false);
    }, 6000);
    clearInterval(S.deltaAccountTimer);
    S.deltaAccountTimer = setInterval(() => {
      if (document.visibilityState === "visible" && S.data?.delta?.configured) {
        refreshDeltaAccount(false);
      }
    }, 60000);
    setInterval(() => {
      if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send("ping");
    }, 25000);
  }

  async function init() {
    bindEvents();
    startTimers();
    try {
      initCharts();
    } catch (err) {
      $("#priceChart").textContent = "Chart unavailable in this browser.";
      console.warn("Chart initialization failed", err.message);
    }
    try {
      S.gaugeLen = $("#gaugeFill")?.getTotalLength?.() || 180;
    } catch (_) {
      S.gaugeLen = 180;
    }
    connectWS();
    await fetchState();
    loadEmpiricalBoard();
    if (S.data?.delta?.configured) refreshDeltaAccount(false);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
