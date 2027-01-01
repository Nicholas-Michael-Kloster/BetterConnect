/* BetterConnect 2.2 Obsidian Optical Studio Client (strict CSP, zero inline styles/scripts) */

(function () {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const TOKEN = params.get("t") || "";
  let selectedProto = "upload";
  let lastState = null;
  let lastHistory = null;
  let toastTimer = null;
  let mjpegRetryCount = 0;
  let mjpegRetryTimer = null;

  const $ = (id) => document.getElementById(id);

  function fmtDuration(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const h = String(Math.floor(s / 3600)).padStart(2, "0");
    const m = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
    const r = String(s % 60).padStart(2, "0");
    return h === "00" ? `${m}:${r}` : `${h}:${m}:${r}`;
  }

  function fmtBytes(bytes) {
    const n = Math.max(0, Number(bytes) || 0);
    if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MB`;
    return `${Math.round(n / 1024)} KB`;
  }

  function showToast(msg) {
    const el = $("toast");
    if (!el || !msg) return;
    el.textContent = String(msg).trim().split("\n")[0].slice(0, 110);
    el.classList.remove("hidden");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  function showAlert(msg) {
    const bar = $("status-alert");
    const txt = $("status-alert-text");
    if (!bar || !txt) return;
    txt.textContent = String(msg || "Request failed").slice(0, 160);
    bar.classList.remove("hidden");
  }

  function clearAlert() {
    const bar = $("status-alert");
    if (bar) bar.classList.add("hidden");
  }

  function appendLog(text) {
    const pre = $("cpm-log");
    if (!pre || !text) return;
    pre.textContent += text;
    if (pre.textContent.length > 18000) {
      pre.textContent = pre.textContent.slice(-14000);
    }
    pre.scrollTop = pre.scrollHeight;
  }

  async function parseResponse(res) {
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {
      data = null;
    }
    if (!res.ok || (data && data.ok === false)) {
      const msg = (data && (data.error || data.message)) || `HTTP ${res.status}`;
      showAlert(msg);
      throw new Error(msg);
    }
    clearAlert();
    return data || {};
  }

  async function apiGet(path) {
    const res = await fetch(path, { headers: { "X-BC-Token": TOKEN } });
    return parseResponse(res);
  }

  async function apiPost(path, payload) {
    const res = await fetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-BC-Token": TOKEN,
      },
      body: JSON.stringify(payload || {}),
    });
    return parseResponse(res);
  }

  async function runCpm(cmd) {
    appendLog(`A>${cmd}\n`);
    try {
      const res = await apiPost("/api/cpm", { cmd });
      if (res.output) appendLog(res.output);
      if (typeof res.steps === "number") {
        $("lbl-z80-meta").textContent = `${res.steps} STEPS · ${res.cycles} CYC`;
      }
      if (res.state) applyState(res.state);
      const firstLine = (res.output || "").trim().split(/\r?\n/).pop();
      if (firstLine) showToast(firstLine);
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      appendLog(`ERR: ${msg}\n`);
      showToast(`CP/M error: ${msg}`);
    }
  }

  async function studioAction(action, extra) {
    try {
      const res = await apiPost("/api/studio", Object.assign({ action }, extra || {}));
      if (res.state) applyState(res.state);
      if (res.message) showToast(res.message);
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      showToast(`Action error: ${msg}`);
    }
  }

  function drawSparkline(history) {
    const canvas = $("telemetry-chart");
    if (!canvas || !history) return;
    lastHistory = history;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(200, Math.round(rect.width * dpr));
    const h = Math.max(70, Math.round(rect.height * dpr));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, w, h);

    const padX = 8 * dpr;
    const padY = 10 * dpr;
    const plotW = w - padX * 2;
    const plotH = h - padY * 2;

    const rawMax = Math.max(8000, ...(history.kbps || [0]));
    const targetMax = Math.ceil(rawMax / 1000) * 1000;
    const maxEl = $("chart-max");
    const midEl = $("chart-mid");
    const minEl = $("chart-min");
    if (maxEl) maxEl.textContent = `${targetMax}k`;
    if (midEl) midEl.textContent = `${Math.round(targetMax / 2)}k`;
    if (minEl) minEl.textContent = "0k";

    // Subtle horizontal gridlines
    ctx.strokeStyle = "rgba(255, 255, 255, 0.07)";
    ctx.lineWidth = 1 * dpr;
    for (let i = 0; i <= 3; i++) {
      const y = padY + (plotH * i) / 3;
      ctx.beginPath();
      ctx.moveTo(padX, y);
      ctx.lineTo(w - padX, y);
      ctx.stroke();
    }

    function plotSeries(vals, maxVal, strokeColor, fillTop) {
      if (!vals || vals.length < 2) return;
      const n = vals.length;
      ctx.beginPath();
      for (let i = 0; i < n; i++) {
        const x = padX + (plotW * i) / (n - 1);
        const norm = Math.max(0, Math.min(1, vals[i] / maxVal));
        const y = padY + plotH * (1 - norm);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = strokeColor;
      ctx.lineWidth = 2 * dpr;
      ctx.stroke();

      // Subtle translucent area fill
      ctx.lineTo(padX + plotW, padY + plotH);
      ctx.lineTo(padX, padY + plotH);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, padY, 0, padY + plotH);
      grad.addColorStop(0, fillTop);
      grad.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = grad;
      ctx.fill();
    }

    plotSeries(history.fps || [], 35, "#81C995", "rgba(129, 201, 149, 0.14)");
    plotSeries(history.audio || [], 100, "#F472B6", "rgba(244, 114, 182, 0.16)");
    plotSeries(history.kbps || [], targetMax, "#60A5FA", "rgba(96, 165, 250, 0.22)");
  }

  function syncDestinationPanels() {
    const isUpload = selectedProto === "upload";
    const upPanel = $("upload-panel");
    const ytPanel = $("youtube-panel");
    if (upPanel) upPanel.classList.toggle("hidden", !isUpload);
    if (ytPanel) ytPanel.classList.toggle("hidden", isUpload);
    const btnLive = $("btn-go-live");
    const liveNow = Boolean(lastState && lastState.engine && lastState.engine.live);
    if (btnLive && !liveNow) {
      btnLive.textContent = isUpload ? "Go Live · Upload" : "Go Live";
    }
    const rttTag = $("kpi-rtt-tag");
    if (rttTag) {
      rttTag.textContent = isUpload ? "UPLOAD RTT" : "YT RTT";
    }
  }

  function applyUploadStatus(eng, vault, upProbe) {
    const isUpload = selectedProto === "upload";
    const keyReady = Boolean(vault && vault.upload_key_ready);
    const probeOk = Boolean(upProbe && upProbe.ok);
    const handle = (upProbe && upProbe.handle) || eng.upload_handle || "";
    const displayName = (upProbe && upProbe.display_name) || eng.upload_display_name || "";

    const acctEl = $("lbl-upload-account");
    const rttEl = $("lbl-upload-rtt");
    const barEl = $("bar-upload");
    const watchEl = $("lbl-upload-watch");
    const openBtn = $("btn-open-upload");

    if (acctEl) {
      if (handle) {
        acctEl.textContent = displayName ? `${displayName} (@${handle})` : `@${handle}`;
      } else if (keyReady) {
        acctEl.textContent = "Upload Key Linked (0600)";
      } else if (probeOk) {
        acctEl.textContent = "Ready (Auto-links Upload account on Go Live)";
      } else {
        acctEl.textContent = "No Upload account linked";
      }
    }

    if (rttEl) {
      if (probeOk) {
        rttEl.textContent = `${upProbe.rtt_ms} ms`;
      } else if (upProbe) {
        rttEl.textContent = "OFFLINE";
      } else {
        rttEl.textContent = "--";
      }
    }

    if (barEl) {
      if (probeOk) {
        const pct = Math.max(20, Math.min(100, Math.round(100 - (upProbe.rtt_ms || 0) / 3.0)));
        barEl.value = pct;
      } else {
        barEl.value = 0;
      }
    }

    if (watchEl) {
      if (eng.live && eng.transport_mode === "upload" && eng.upload_watch_url) {
        watchEl.textContent = `ON AIR · ${eng.upload_watch_url}`;
      } else if (eng.upload_archive_url) {
        watchEl.textContent = `Last VOD Archive · ${eng.upload_archive_url}`;
      } else if (probeOk) {
        watchEl.textContent = `${upProbe.base_url} · Click Go Live to stream now`;
      } else {
        watchEl.textContent = eng.upload_base_url || "Start Upload server or link remote Upload URL";
      }
    }

    if (openBtn) {
      const isLiveUpload = Boolean(eng.live && eng.transport_mode === "upload");
      openBtn.textContent = isLiveUpload ? "Watch Live" : "Open Upload";
      openBtn.classList.toggle("is-live-chip", isLiveUpload);
    }

    const urlInput = $("input-upload-url");
    if (urlInput && document.activeElement !== urlInput && eng.upload_base_url) {
      urlInput.value = eng.upload_base_url;
    }
    const titleInput = $("input-upload-title");
    if (titleInput && document.activeElement !== titleInput && eng.upload_stream_title) {
      titleInput.value = eng.upload_stream_title;
    }

    if (isUpload) {
      const pKey = $("pill-key");
      const pYt = $("pill-yt");
      if (pKey) {
        if (handle) {
          pKey.textContent = `2 · @${handle}`;
          pKey.classList.add("ok");
        } else if (keyReady) {
          pKey.textContent = "2 · Upload Key OK";
          pKey.classList.add("ok");
        } else if (probeOk) {
          pKey.textContent = "2 · Upload Auto-Link";
          pKey.classList.add("ok");
        } else {
          pKey.textContent = "2 · Upload Account";
          pKey.classList.remove("ok");
        }
      }
      if (pYt) {
        if (probeOk) {
          pYt.textContent = `3 · Upload ${upProbe.rtt_ms}ms`;
          pYt.classList.add("ok");
        } else {
          pYt.textContent = "3 · Upload Offline";
          pYt.classList.remove("ok");
        }
      }
      $("preflight-advice").textContent = probeOk
        ? `Upload Live OK · ${upProbe.rtt_ms}ms`
        : "Upload server offline (start upload-server)";
      $("kpi-rtt").textContent = probeOk ? `${upProbe.rtt_ms}ms` : "OFF";
      $("kpi-rtt-sub").textContent = handle ? `Upload @${handle}` : "Upload Direct Ingest";
    }
  }

  function applyPreflight(pf) {
    const pillYt = $("pill-yt");
    if (!pf) return;
    const ok = Boolean(pf.rtmps_dual_ok || pf.hls_dual_ok);
    if (selectedProto !== "upload") {
      pillYt.textContent = ok ? `3 · YouTube ${pf.avg_rtt_ms}ms` : "3 · YouTube Offline";
      pillYt.classList.toggle("ok", ok);
      $("preflight-advice").textContent = pf.recommendation || "";
      $("kpi-rtt").textContent = ok ? `${pf.avg_rtt_ms}ms` : "OFF";
      $("kpi-rtt-sub").textContent = pf.all_ok ? "4/4 TLSv1.3 POPs OK" : "Check network";
    }

    const map = {
      rtmps_primary: ["rtt-rp", "bar-rp"],
      rtmps_backup: ["rtt-rb", "bar-rb"],
      hls_primary: ["rtt-hp", "bar-hp"],
      hls_backup: ["rtt-hb", "bar-hb"],
    };
    (pf.endpoints || []).forEach((ep) => {
      const ids = map[ep.key];
      if (!ids) return;
      const rttEl = $(ids[0]);
      const barEl = $(ids[1]);
      if (!rttEl || !barEl) return;
      if (ep.ok) {
        rttEl.textContent = `${ep.rtt_ms} ms`;
        rttEl.classList.remove("err");
        const pct = Math.max(12, Math.min(100, Math.round(100 - ep.rtt_ms / 3.5)));
        barEl.value = pct;
      } else {
        rttEl.textContent = ep.error || "ERR";
        rttEl.classList.add("err");
        barEl.value = 0;
      }
    });
  }

  function syncMonitorPoster() {
    const img = $("monitor-img");
    const poster = $("monitor-poster");
    if (!img || !poster) return;
    if (img.complete && img.naturalWidth > 0) {
      poster.classList.add("hidden");
    }
  }

  function initMonitorStream() {
    const img = $("monitor-img");
    const poster = $("monitor-poster");
    const pTitle = $("monitor-poster-title");
    const pSub = $("monitor-poster-sub");
    if (!img) return;

    const connectStream = () => {
      const suffix = mjpegRetryCount > 0 ? `&r=${Date.now()}` : "";
      img.src = `/preview.mjpg?t=${encodeURIComponent(TOKEN)}${suffix}`;
    };

    img.addEventListener("load", () => {
      mjpegRetryCount = 0;
      if (mjpegRetryTimer) {
        clearTimeout(mjpegRetryTimer);
        mjpegRetryTimer = null;
      }
      if (poster) poster.classList.add("hidden");
    });

    img.addEventListener("error", () => {
      if (poster) poster.classList.remove("hidden");
      if (mjpegRetryCount >= 8) {
        if (pTitle) pTitle.textContent = "PREVIEW STREAM STANDBY";
        if (pSub) pSub.textContent = "Local preview paused after 8 retries.";
        return;
      }
      const delay = Math.min(8000, 500 * Math.pow(2, Math.min(mjpegRetryCount, 4)));
      mjpegRetryCount += 1;
      if (pTitle) pTitle.textContent = "RECONNECTING PREVIEW BUS";
      if (pSub) pSub.textContent = `Retry ${mjpegRetryCount}/8 in ${delay} ms...`;
      if (mjpegRetryTimer) clearTimeout(mjpegRetryTimer);
      mjpegRetryTimer = setTimeout(connectStream, delay);
    });

    connectStream();
  }

  function activeSceneFromEngine(eng) {
    if (eng.scene) return eng.scene;
    if (eng.shield) return "shield";
    if (eng.screen_attached && eng.camera) return "screen_pip";
    if (eng.screen_attached) return "fullscreen";
    return "standby";
  }

  function applyState(data) {
    lastState = data;
    const eng = data.engine || {};
    const vault = data.vault || {};
    const audit = data.audit || {};

    syncMonitorPoster();

    // Readiness pills
    const pSrc = $("pill-source");
    pSrc.textContent = eng.screen_attached ? "1 · Source Ready" : "1 · Pick Source";
    pSrc.classList.toggle("ok", Boolean(eng.screen_attached));

    const pKey = $("pill-key");
    const keyReady = Boolean(vault.any_key_ready);
    if (selectedProto !== "upload") {
      pKey.textContent = keyReady ? "2 · Key 0600 OK" : "2 · Stream Key";
      pKey.classList.toggle("ok", keyReady);
    }

    // Header Live / Shield / REC pills
    const stPill = $("pill-state");
    const stText = $("pill-state-text");
    stPill.classList.remove("is-live", "is-shield");
    if (eng.live) {
      stPill.classList.add("is-live");
      stText.textContent = `ON AIR · ${fmtDuration(eng.uptime_sec)}`;
    } else if (eng.shield) {
      stPill.classList.add("is-shield");
      stText.textContent = "SHIELD ACTIVE";
    } else {
      stText.textContent = "STANDBY";
    }

    const recPill = $("pill-rec");
    if (eng.recording) {
      recPill.classList.remove("hidden");
      recPill.textContent = `REC ${fmtDuration(eng.recording_sec)} · ${eng.recording_mb} MB`;
    } else {
      recPill.classList.add("hidden");
    }

    // Monitor floating glass pills
    $("hud-spec-text").textContent = `${eng.resolution || "1920x1080"} · ${eng.fps || 0} FPS`;
    $("hud-dot").classList.toggle("live", Boolean(eng.live));
    $("hud-source-text").textContent = eng.screen_label || "Obsidian Standby Canvas";
    $("hud-shield-pill").classList.toggle("hidden", !eng.shield);
    $("monitor-frame").classList.toggle("shield-border", Boolean(eng.shield));
    const upPill = $("hud-uptime-pill");
    upPill.classList.toggle("hidden", !eng.live);
    if (eng.live) {
      const protoLabel = String(eng.transport_mode || "idle").toUpperCase();
      upPill.textContent = `ON AIR · ${protoLabel} · ${fmtDuration(eng.uptime_sec)}`;
    }

    // KPI tiles
    $("kpi-fps").textContent = String(eng.fps || 0);
    $("kpi-fps-sub").textContent = `Target ${eng.target_fps || 30} · ${eng.dropped || 0} drop`;
    $("kpi-kbps").textContent = String(eng.kbps || 0);
    $("kpi-kbps-sub").textContent = `Target ${eng.target_bitrate_kbps || 6000} CBR`;
    $("kpi-audio").textContent = String(eng.audio_peak_db ?? -60);
    $("dock-proto-tag").textContent = eng.live
      ? String(eng.transport_mode || "live").toUpperCase()
      : "STANDBY";

    // Primary Action Trio + Scene Presets
    const btnLive = $("btn-go-live");
    btnLive.textContent = eng.live ? "Stop Live" : (selectedProto === "upload" ? "Go Live · Upload" : "Go Live");
    btnLive.classList.toggle("is-live", Boolean(eng.live));

    const btnSh = $("btn-shield");
    btnSh.textContent = eng.shield ? "Shield ON · F12" : "Shield · F12";
    btnSh.classList.toggle("is-active", Boolean(eng.shield));

    const currentScene = activeSceneFromEngine(eng);
    document.querySelectorAll(".scene-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.scene === currentScene);
    });

    // Live Primary / Backup Transport Badges
    const role = String(eng.active_ingest_role || (eng.live ? "PRIMARY" : "IDLE")).toUpperCase();
    const roleBadge = $("badge-ingest-role");
    const priBadge = $("badge-primary-tx");
    const bakBadge = $("badge-backup-tx");
    if (roleBadge) {
      roleBadge.textContent = `ROLE ${role}`;
      roleBadge.classList.toggle("live", Boolean(eng.live));
    }
    if (priBadge) {
      const pStatus = eng.primary_ok ? "OK" : (eng.live ? "DOWN" : "IDLE");
      priBadge.textContent = `PRI ${pStatus} · ${fmtBytes(eng.primary_bytes)}`;
      priBadge.classList.toggle("ok", Boolean(eng.primary_ok));
      priBadge.classList.toggle("warn", Boolean(eng.live && !eng.primary_ok));
    }
    if (bakBadge) {
      if (eng.transport_mode === "upload" || (!eng.live && selectedProto === "upload")) {
        const segs = Number(eng.segments_sent || 0);
        bakBadge.textContent = `SEGS ${segs} · CMAF`;
        bakBadge.classList.toggle("ok", Boolean(eng.live && segs > 0));
        bakBadge.classList.remove("warn");
      } else {
        const bStatus = eng.backup_ok ? "OK" : (eng.live ? "DOWN" : "IDLE");
        bakBadge.textContent = `BAK ${bStatus} · ${fmtBytes(eng.backup_bytes)}`;
        bakBadge.classList.toggle("ok", Boolean(eng.backup_ok));
        bakBadge.classList.toggle("warn", Boolean(eng.live && !eng.backup_ok));
      }
    }

    // Recording button
    const btnRec = $("btn-rec");
    btnRec.textContent = eng.recording ? `Stop REC (${eng.recording_mb} MB)` : "Record Local .ts";
    btnRec.classList.toggle("is-rec", Boolean(eng.recording));

    // Bitrate pill highlight
    document.querySelectorAll("#bitrate-choices .choice-pill").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.kbps) === Number(eng.target_bitrate_kbps));
    });

    // Vault status
    if (keyReady && vault.keys) {
      let label = "READY (0600)";
      for (const k of ["default", "rtmps", "hls"]) {
        if (vault.keys[k] && vault.keys[k].present) {
          label = `READY · ${k}: ${vault.keys[k].masked}`;
          break;
        }
      }
      $("vault-status-text").textContent = label;
    } else {
      $("vault-status-text").textContent = "Not Set";
    }

    // Studio Mixer sync
    $("chk-mic").checked = Boolean(eng.mic);
    $("chk-desk").checked = Boolean(eng.desktop);
    $("chk-cam").checked = Boolean(eng.camera);
    $("chk-hud").checked = Boolean(eng.show_overlay);

    const mg = Math.round((eng.mic_gain ?? 1.0) * 100);
    const dg = Math.round((eng.desk_gain ?? 1.0) * 100);
    if (document.activeElement !== $("rng-mic-gain")) $("rng-mic-gain").value = String(mg);
    if (document.activeElement !== $("rng-desk-gain")) $("rng-desk-gain").value = String(dg);
    $("lbl-mic-gain").textContent = `${mg}%`;
    $("lbl-desk-gain").textContent = `${dg}%`;

    $("vu-fill").value = Math.max(0, Math.min(100, eng.audio_peak || 0));
    $("vu-text").textContent = `${Number(eng.audio_peak_db ?? -60).toFixed(1)} dB`;

    const led = $("lbl-cam-led");
    led.textContent = eng.camera_led_on ? "LED LIVE" : "LED OFF";
    led.classList.toggle("on", Boolean(eng.camera_led_on));

    document.querySelectorAll(".pad-cell").forEach((b) => {
      b.classList.toggle("active", b.dataset.corner === eng.pip_corner);
    });
    document.querySelectorAll("#pip-size-choices .choice-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.size === eng.pip_size);
    });

    // Mono Privacy Audit pills
    $("aud-wayland").classList.toggle("ok", Boolean(audit.wayland_portal_isolation));
    $("aud-dnd").classList.toggle("ok", Boolean(audit.dnd_banners_hidden));
    $("aud-vault").classList.toggle("ok", Boolean(audit.key_permissions_0600_ok));
    $("aud-argv").classList.toggle("ok", Boolean(audit.zero_argv_key_leak));

    if (data.preflight) applyPreflight(data.preflight);
    applyUploadStatus(eng, vault, data.upload_probe);
    syncDestinationPanels();
    if (eng.history) drawSparkline(eng.history);
  }

  function initTabs() {
    const btns = document.querySelectorAll(".seg-btn");
    const panels = {
      connect: $("tab-connect"),
      studio: $("tab-studio"),
      cpm: $("tab-cpm"),
    };
    btns.forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.tab;
        btns.forEach((b) => b.setAttribute("aria-selected", String(b === btn)));
        Object.entries(panels).forEach(([k, el]) => {
          el.classList.toggle("hidden", k !== target);
        });
      });
    });
  }

  function initChartObserver() {
    const canvas = $("telemetry-chart");
    if (!canvas || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      if (lastHistory) drawSparkline(lastHistory);
    });
    ro.observe(canvas.parentElement || canvas);
  }

  function bindEvents() {
    initTabs();
    initChartObserver();

    const dismissBtn = $("btn-dismiss-alert");
    if (dismissBtn) {
      dismissBtn.addEventListener("click", clearAlert);
    }

    $("btn-go-live").addEventListener("click", () => {
      if (lastState && lastState.engine && lastState.engine.live) {
        runCpm("STOP");
      } else {
        runCpm(`LIVE ${selectedProto.toUpperCase()}`);
      }
    });
    $("btn-shield").addEventListener("click", () => runCpm("SHIELD TOGGLE"));
    $("btn-pick-window").addEventListener("click", () => runCpm("WINDOW"));
    $("btn-restore-window").addEventListener("click", () => studioAction("restore_window"));
    $("btn-failover").addEventListener("click", () => runCpm("YT FAILOVER"));
    $("btn-rec").addEventListener("click", () => studioAction("rec_toggle"));

    document.querySelectorAll(".scene-btn").forEach((b) => {
      b.addEventListener("click", () => studioAction("scene", { scene: b.dataset.scene }));
    });

    $("btn-probe").addEventListener("click", async () => {
      showToast("Probing 4 YouTube TLSv1.3 POPs...");
      try {
        const res = await apiPost("/api/probe", {});
        if (res.state) applyState(res.state);
        if (res.preflight) showToast(res.preflight.recommendation);
      } catch (err) {
        showToast(`Probe error: ${err.message || err}`);
      }
    });

    $("btn-open-yt").addEventListener("click", async () => {
      try {
        await apiPost("/api/open-youtube", {});
        showToast("Opened YouTube Studio in browser");
      } catch (err) {
        showToast(`Browser launch error: ${err.message || err}`);
      }
    });

    document.querySelectorAll("#proto-choices .choice-pill").forEach((b) => {
      b.addEventListener("click", () => {
        selectedProto = b.dataset.proto;
        document.querySelectorAll("#proto-choices .choice-pill").forEach((x) => {
          x.classList.toggle("active", x === b);
        });
        syncDestinationPanels();
        if (lastState) applyState(lastState);
      });
    });

    // Upload Account Direct Controls
    const btnUpModeKey = $("btn-upload-mode-key");
    const btnUpModeReg = $("btn-upload-mode-reg");
    const rowUpKey = $("upload-link-key-row");
    const rowUpReg = $("upload-link-reg-row");
    if (btnUpModeKey && btnUpModeReg && rowUpKey && rowUpReg) {
      btnUpModeKey.addEventListener("click", () => {
        btnUpModeKey.classList.add("active");
        btnUpModeReg.classList.remove("active");
        rowUpKey.classList.remove("hidden");
        rowUpReg.classList.add("hidden");
      });
      btnUpModeReg.addEventListener("click", () => {
        btnUpModeReg.classList.add("active");
        btnUpModeKey.classList.remove("active");
        rowUpReg.classList.remove("hidden");
        rowUpKey.classList.add("hidden");
      });
    }

    const btnProbeUpload = $("btn-probe-upload");
    if (btnProbeUpload) {
      btnProbeUpload.addEventListener("click", async () => {
        showToast("Checking Upload server...");
        try {
          const res = await apiPost("/api/upload/probe", {});
          if (res.state) applyState(res.state);
          const up = res.upload_probe || {};
          showToast(up.ok ? `Upload OK (${up.rtt_ms} ms)` : `Upload offline: ${up.error || "unreachable"}`);
        } catch (err) {
          showToast(`Upload probe error: ${err.message || err}`);
        }
      });
    }

    const btnOpenUpload = $("btn-open-upload");
    if (btnOpenUpload) {
      btnOpenUpload.addEventListener("click", async () => {
        try {
          const res = await apiPost("/api/open-upload", {});
          showToast(res.message || "Opened Upload in browser");
        } catch (err) {
          showToast(`Browser launch error: ${err.message || err}`);
        }
      });
    }

    const btnSaveUploadCfg = $("btn-save-upload-cfg");
    if (btnSaveUploadCfg) {
      btnSaveUploadCfg.addEventListener("click", async () => {
        try {
          const res = await apiPost("/api/upload/config", {
            base_url: ($("input-upload-url")?.value || "").trim() || undefined,
            title: ($("input-upload-title")?.value || "").trim() || undefined,
          });
          if (res.state) applyState(res.state);
          showToast(res.message || "Saved Upload stream settings");
        } catch (err) {
          showToast(`Upload config error: ${err.message || err}`);
        }
      });
    }

    const btnConnectUpload = $("btn-connect-upload");
    if (btnConnectUpload) {
      btnConnectUpload.addEventListener("click", async () => {
        const keyInp = $("input-upload-key");
        const keyVal = (keyInp?.value || "").trim();
        if (!keyVal) {
          showToast("Paste your Upload API key (upl_live_...) first");
          return;
        }
        try {
          const res = await apiPost("/api/upload/connect", {
            api_key: keyVal,
            base_url: ($("input-upload-url")?.value || "").trim() || undefined,
            title: ($("input-upload-title")?.value || "").trim() || undefined,
          });
          if (keyInp) keyInp.value = "";
          if (res.state) applyState(res.state);
          showToast(res.message || "Linked Upload account (0600)");
        } catch (err) {
          showToast(`Upload link error: ${err.message || err}`);
        }
      });
    }

    const btnRegUpload = $("btn-register-upload");
    if (btnRegUpload) {
      btnRegUpload.addEventListener("click", async () => {
        const handle = ($("input-upload-handle")?.value || "").trim();
        const displayName = ($("input-upload-name")?.value || "").trim() || handle;
        if (!handle) {
          showToast("Enter a channel handle to create on Upload");
          return;
        }
        try {
          const res = await apiPost("/api/upload/register", {
            handle,
            display_name: displayName,
            base_url: ($("input-upload-url")?.value || "").trim() || undefined,
            title: ($("input-upload-title")?.value || "").trim() || undefined,
          });
          if ($("input-upload-handle")) $("input-upload-handle").value = "";
          if ($("input-upload-name")) $("input-upload-name").value = "";
          if (res.state) applyState(res.state);
          showToast(res.message || "Created & linked Upload channel");
        } catch (err) {
          showToast(`Upload create error: ${err.message || err}`);
        }
      });
    }

    document.querySelectorAll("#bitrate-choices .choice-pill").forEach((b) => {
      b.addEventListener("click", () => studioAction("bitrate", { kbps: Number(b.dataset.kbps) }));
    });

    $("btn-save-key").addEventListener("click", async () => {
      const inp = $("input-key");
      const kindEl = $("select-key-kind");
      const val = inp.value.trim();
      if (!val) {
        showToast("Paste your YouTube Stream Key first");
        return;
      }
      const kind = kindEl ? kindEl.value : "default";
      try {
        const res = await apiPost("/api/key", { key: val, kind });
        inp.value = "";
        if (res.state) applyState(res.state);
        showToast(res.message || "Key saved (0600)");
      } catch (err) {
        showToast(`Key error: ${err.message || err}`);
      }
    });

    // Studio Mixer events
    $("chk-mic").addEventListener("change", (e) => runCpm(e.target.checked ? "MIXER MIC ON" : "MIXER MIC OFF"));
    $("chk-desk").addEventListener("change", (e) => runCpm(e.target.checked ? "MIXER DESK ON" : "MIXER DESK OFF"));
    $("chk-cam").addEventListener("change", (e) => runCpm(e.target.checked ? "MIXER CAM ON" : "MIXER CAM OFF"));
    $("chk-hud").addEventListener("change", () => studioAction("overlay_toggle"));

    $("rng-mic-gain").addEventListener("input", (e) => {
      $("lbl-mic-gain").textContent = `${e.target.value}%`;
    });
    $("rng-mic-gain").addEventListener("change", (e) => {
      studioAction("mic_gain", { value: Number(e.target.value) / 100.0 });
    });

    $("rng-desk-gain").addEventListener("input", (e) => {
      $("lbl-desk-gain").textContent = `${e.target.value}%`;
    });
    $("rng-desk-gain").addEventListener("change", (e) => {
      studioAction("desk_gain", { value: Number(e.target.value) / 100.0 });
    });

    $("btn-preset-all").addEventListener("click", () => runCpm("MIXER ALL"));
    $("btn-preset-silent").addEventListener("click", () => runCpm("MIXER SILENT"));
    $("btn-preset-voice").addEventListener("click", async () => {
      await runCpm("MIXER SILENT");
      await runCpm("MIXER MIC ON");
    });

    document.querySelectorAll(".pad-cell").forEach((b) => {
      b.addEventListener("click", () => studioAction("pip_layout", { corner: b.dataset.corner }));
    });
    document.querySelectorAll("#pip-size-choices .choice-pill").forEach((b) => {
      b.addEventListener("click", () => studioAction("pip_layout", { size: b.dataset.size }));
    });

    $("btn-apply-overlay").addEventListener("click", () => {
      studioAction("overlay_text", { text: $("input-overlay").value });
    });

    // CP/M Console
    document.querySelectorAll(".com-chips .chip-btn").forEach((b) => {
      b.addEventListener("click", () => runCpm(b.dataset.cpm));
    });
    const runInputCpm = () => {
      const inp = $("input-cpm");
      const cmd = inp.value.trim();
      if (!cmd) return;
      inp.value = "";
      runCpm(cmd);
    };
    $("btn-run-cpm").addEventListener("click", runInputCpm);
    $("input-cpm").addEventListener("keydown", (e) => {
      if (e.key === "Enter") runInputCpm();
    });

    // Global F12 Privacy Shield shortcut
    window.addEventListener("keydown", (e) => {
      if (e.key === "F12") {
        e.preventDefault();
        runCpm("SHIELD TOGGLE");
      }
    });
  }

  async function pollLoop() {
    try {
      const state = await apiGet("/api/state");
      applyState(state);
    } catch (err) {
      showAlert(`Telemetry poll error: ${err && err.message ? err.message : err}`);
    }
    setTimeout(pollLoop, 500);
  }

  function boot() {
    initMonitorStream();
    syncDestinationPanels();
    appendLog("BetterConnect 2.2 [Nuclide Research |||]\n");
    appendLog("ISO C99 Z80 CPU + CP/M 2.2 BDOS/BIOS (0x40..0x4C) ONLINE\n");
    appendLog("Default Live Target: Upload Account Direct (A>LIVE UPLOAD)\n");
    appendLog("Press F12 anytime for instant 1-frame Privacy Shield.\n\n");
    bindEvents();
    pollLoop();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
