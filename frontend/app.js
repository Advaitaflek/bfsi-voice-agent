const els = {
  summarySessions: document.getElementById("summary-sessions"),
  summaryTtfa: document.getElementById("summary-ttfa"),
  summaryTtfaAvg: document.getElementById("summary-ttfa-avg"),
  summaryBargeIns: document.getElementById("summary-barge-ins"),
  summaryCompliance: document.getElementById("summary-compliance"),
  sessionIdLabel: document.getElementById("session-id-label"),
  statusOrb: document.getElementById("status-orb"),
  statusText: document.getElementById("status-text"),
  ttfaBadge: document.getElementById("ttfa-badge"),
  btnStart: document.getElementById("btn-start"),
  btnMute: document.getElementById("btn-mute"),
  btnEnd: document.getElementById("btn-end"),
  authShield: document.getElementById("auth-shield"),
  authShieldText: document.getElementById("auth-shield-text"),
  authShieldBadge: document.getElementById("auth-shield-badge"),
  dtmfKeypad: document.getElementById("dtmf-keypad"),
  dtmfCallerName: document.getElementById("dtmf-caller-name"),
  dtmfMaskedPhone: document.getElementById("dtmf-masked-phone"),
  dtmfAttempts: document.getElementById("dtmf-attempts"),
  dtmfFeedback: document.getElementById("dtmf-feedback"),
  dtmfGrid: document.getElementById("dtmf-grid"),
  btnDtmfCancel: document.getElementById("btn-dtmf-cancel"),
  hitlCard: document.getElementById("hitl-confirm-card"),
  hitlVerificationBadge: document.getElementById("hitl-verification-badge"),
  hitlTimer: document.getElementById("hitl-timer"),
  hitlTopic: document.getElementById("hitl-topic"),
  hitlSlot: document.getElementById("hitl-slot"),
  hitlFeedback: document.getElementById("hitl-feedback"),
  btnHitlConfirm: document.getElementById("btn-hitl-confirm"),
  btnHitlCancel: document.getElementById("btn-hitl-cancel"),
  pinDots: [
    document.getElementById("pin-dot-0"),
    document.getElementById("pin-dot-1"),
    document.getElementById("pin-dot-2"),
    document.getElementById("pin-dot-3"),
  ],
  auditStream: document.getElementById("audit-stream"),
  callbacksList: document.getElementById("callbacks-list"),
};

const SPEECH_RMS_THRESHOLD = 500;
const DTMF_FREQS = {
  "1": [697, 1209],
  "2": [697, 1336],
  "3": [697, 1477],
  "4": [770, 1209],
  "5": [770, 1336],
  "6": [770, 1477],
  "7": [852, 1209],
  "8": [852, 1336],
  "9": [852, 1477],
  clear: [941, 1209],
  "0": [941, 1336],
  backspace: [941, 1477],
};

let ws = null;
let sessionId = null;
let sessionToken = null;
let isMuted = false;
let isCleaningUp = false;
let captureCtx = null;
let playbackCtx = null;
let micStream = null;
let micSource = null;
let workletNode = null;
let silentGain = null;
let nextPlayTime = 0;
let interruptFlashTimer = null;
let lastUserSpeechEndMs = null;
let pendingBargeInSpeechEndMs = null;
let userSpeakingDuringAgent = false;
let currentTurnId = null;
let clientTtfaRecorded = false;
let agentCurrentlySpeaking = false;
let currentPin = "";
let pinSubmitInFlight = false;
let pendingConfirmationId = null;
let hitlCountdownInterval = null;
const activeSources = new Set();

function setStatus(state) {
  const effective = isMuted && state === "listening" ? "muted" : state;
  const labels = {
    idle: "Idle",
    listening: "Listening",
    speaking: "Speaking",
    interrupted: "Interrupted",
    muted: "Muted",
    ended: "Ended",
  };
  els.statusOrb.className = `status-orb state-${effective}`;
  els.statusText.textContent = labels[effective] || effective;
}

function updateTtfaBadge(ttfaMs) {
  if (ttfaMs === null || ttfaMs === undefined) {
    els.ttfaBadge.textContent = "-- ms";
    els.ttfaBadge.className = "ttfa-badge ttfa-neutral";
    return;
  }
  els.ttfaBadge.textContent = `${ttfaMs} ms`;
  els.ttfaBadge.className =
    ttfaMs < 800 ? "ttfa-badge ttfa-fast" : "ttfa-badge ttfa-slow";
}

function setControlsActive(active) {
  els.btnStart.disabled = active;
  els.btnMute.disabled = !active;
  els.btnEnd.disabled = !active;
  if (!active) {
    isMuted = false;
    els.btnMute.textContent = "Mute Mic";
    els.btnMute.classList.remove("is-muted");
  }
}

function renderPinDots() {
  for (let i = 0; i < els.pinDots.length; i++) {
    els.pinDots[i].classList.toggle("is-filled", i < currentPin.length);
  }
}

function playDtmfTone(key) {
  const pair = DTMF_FREQS[key];
  if (!pair || !playbackCtx) {
    return;
  }
  try {
    const now = playbackCtx.currentTime;
    const duration = 0.085;
    const gain = playbackCtx.createGain();
    gain.gain.setValueAtTime(0.05, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + duration);
    gain.connect(playbackCtx.destination);

    for (const freq of pair) {
      const osc = playbackCtx.createOscillator();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now);
      osc.connect(gain);
      osc.start(now);
      osc.stop(now + duration);
    }
  } catch (_) {
    // Ignore audio context errors when playing local DTMF tone
  }
}

function setKeypadKeysDisabled(disabled) {
  const buttons = els.dtmfGrid.querySelectorAll("button");
  for (const btn of buttons) {
    btn.disabled = disabled;
  }
}

function openPinKeypad(msg) {
  currentPin = "";
  pinSubmitInFlight = false;
  renderPinDots();
  setKeypadKeysDisabled(false);
  els.dtmfCallerName.textContent = msg.full_name || "Customer";
  els.dtmfMaskedPhone.textContent = msg.masked_phone || "******";
  const rem = msg.attempts_remaining ?? 3;
  els.dtmfAttempts.textContent = `${rem} attempt${rem === 1 ? "" : "s"} left`;
  els.dtmfFeedback.textContent = "Enter 4-digit PIN (never speak PIN aloud)";
  els.dtmfFeedback.className = "dtmf-feedback";
  els.dtmfKeypad.classList.remove("shake");
  els.dtmfKeypad.hidden = false;
}

function closePinKeypad() {
  currentPin = "";
  pinSubmitInFlight = false;
  renderPinDots();
  els.dtmfKeypad.classList.remove("shake");
  els.dtmfKeypad.hidden = true;
}

function showAuthShield(mode, text, badge) {
  els.authShield.className = `auth-shield ${mode}`;
  els.authShieldText.textContent = text;
  els.authShieldBadge.textContent = badge || "";
  els.authShield.hidden = false;
}

function hideAuthShield() {
  els.authShield.hidden = true;
}

function handlePinResult(msg) {
  pinSubmitInFlight = false;
  const status = msg.status;

  if (status === "VERIFIED") {
    closePinKeypad();
    showAuthShield(
      "shield-verified",
      `Session Verified (${msg.full_name || "Customer"})`,
      msg.kyc_status || "VERIFIED"
    );
    return;
  }

  if (status === "INVALID_PIN" || status === "RATE_LIMITED" || status === "SERVICE_UNAVAILABLE") {
    currentPin = "";
    renderPinDots();
    setKeypadKeysDisabled(false);
    if (status === "RATE_LIMITED") {
      els.dtmfFeedback.textContent = "Too many attempts. Wait a moment before retrying.";
    } else if (status === "SERVICE_UNAVAILABLE") {
      els.dtmfFeedback.textContent = "Verification service temporarily unavailable.";
    } else {
      const rem = msg.attempts_remaining;
      if (rem !== null && rem !== undefined) {
        els.dtmfAttempts.textContent = `${rem} attempt${rem === 1 ? "" : "s"} left`;
        els.dtmfFeedback.textContent = `Incorrect PIN. ${rem} attempt${rem === 1 ? "" : "s"} remaining.`;
      } else {
        els.dtmfFeedback.textContent = "Invalid PIN. Please try again.";
      }
    }
    els.dtmfFeedback.className = "dtmf-feedback feedback-warn";
    els.dtmfKeypad.classList.remove("shake");
    void els.dtmfKeypad.offsetWidth;
    els.dtmfKeypad.classList.add("shake");
    return;
  }

  if (status === "LOCKED") {
    currentPin = "";
    renderPinDots();
    setKeypadKeysDisabled(true);
    els.dtmfAttempts.textContent = "0 attempts left";
    els.dtmfFeedback.textContent = "Account locked for 15 minutes due to 3 failed attempts.";
    els.dtmfFeedback.className = "dtmf-feedback feedback-lock";
    showAuthShield("shield-locked", "Account Locked (15m)", "LOCKED");
    return;
  }

  if (status === "CANCELLED") {
    closePinKeypad();
  }
}

function sendClientMetrics(payload) {
  if (
    ws &&
    ws.readyState === WebSocket.OPEN &&
    payload.turn_id !== null &&
    payload.turn_id !== undefined
  ) {
    ws.send(JSON.stringify({ type: "client_metrics", ...payload }));
  }
}

function flushPlayback() {
  for (const source of activeSources) {
    try {
      source.stop();
    } catch (_) {
      // Ignore already-stopped nodes
    }
    try {
      source.disconnect();
    } catch (_) {
      // Ignore disconnect errors
    }
  }
  activeSources.clear();
  nextPlayTime = playbackCtx ? playbackCtx.currentTime : 0;
}

function schedulePlayback(arrayBuffer) {
  if (!playbackCtx) {
    return;
  }
  const int16 = new Int16Array(arrayBuffer);
  if (int16.length === 0) {
    return;
  }

  const float32 = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) {
    float32[i] = int16[i] / 32768.0;
  }

  const audioBuffer = playbackCtx.createBuffer(1, float32.length, 24000);
  audioBuffer.copyToChannel(float32, 0);

  const source = playbackCtx.createBufferSource();
  source.buffer = audioBuffer;
  source.connect(playbackCtx.destination);

  const startAt = Math.max(playbackCtx.currentTime + 0.02, nextPlayTime);
  nextPlayTime = startAt + audioBuffer.duration;
  activeSources.add(source);

  if (!clientTtfaRecorded) {
    clientTtfaRecorded = true;
    agentCurrentlySpeaking = true;
    if (lastUserSpeechEndMs !== null && currentTurnId !== null) {
      const clientTtfaMs = Math.max(0, Math.round(performance.now() - lastUserSpeechEndMs));
      sendClientMetrics({ turn_id: currentTurnId, client_ttfa_ms: clientTtfaMs });
    }
  }

  source.onended = () => {
    activeSources.delete(source);
  };
  source.start(startAt);
}

async function cleanupAudio() {
  if (isCleaningUp) {
    return;
  }
  isCleaningUp = true;

  if (interruptFlashTimer) {
    clearTimeout(interruptFlashTimer);
    interruptFlashTimer = null;
  }

  closePinKeypad();
  closeHitlCard();
  flushPlayback();

  if (workletNode) {
    workletNode.port.onmessage = null;
    try {
      workletNode.disconnect();
    } catch (_) {}
    workletNode = null;
  }
  if (micSource) {
    try {
      micSource.disconnect();
    } catch (_) {}
    micSource = null;
  }
  if (silentGain) {
    try {
      silentGain.disconnect();
    } catch (_) {}
    silentGain = null;
  }
  if (micStream) {
    for (const track of micStream.getTracks()) {
      track.stop();
    }
    micStream = null;
  }
  if (captureCtx) {
    try {
      await captureCtx.close();
    } catch (_) {}
    captureCtx = null;
  }
  if (playbackCtx) {
    try {
      await playbackCtx.close();
    } catch (_) {}
    playbackCtx = null;
  }

  lastUserSpeechEndMs = null;
  pendingBargeInSpeechEndMs = null;
  userSpeakingDuringAgent = false;
  currentTurnId = null;
  clientTtfaRecorded = false;
  agentCurrentlySpeaking = false;
  setControlsActive(false);
  isCleaningUp = false;
}

function complianceClass(status) {
  if (status === "VIOLATION_GUARANTEED_RETURN") {
    return "badge-violation";
  }
  if (status === "AUTH_BLOCKED") {
    return "badge-auth-blocked";
  }
  if (status === "PII_MASKED") {
    return "badge-masked";
  }
  return "badge-compliant";
}

function addTelemetryPill(container, label, value) {
  if (value === null || value === undefined) {
    return;
  }
  const pill = document.createElement("span");
  pill.className = "telemetry-pill";
  pill.textContent = `${label} ${value}ms`;
  container.appendChild(pill);
}

function createAuditCard(log) {
  const card = document.createElement("article");
  card.className = `audit-card speaker-${(log.speaker || "SYSTEM").toLowerCase()}`;
  if (log.log_id !== null && log.log_id !== undefined) {
    card.dataset.logId = String(log.log_id);
  }

  const header = document.createElement("div");
  header.className = "audit-card-header";

  const leftMeta = document.createElement("div");
  leftMeta.className = "audit-meta-group";

  const speakerBadge = document.createElement("span");
  speakerBadge.className = "speaker-pill";
  speakerBadge.textContent = log.speaker || "SYSTEM";
  leftMeta.appendChild(speakerBadge);

  const compBadge = document.createElement("span");
  compBadge.className = `compliance-pill ${complianceClass(log.compliance_status)}`;
  compBadge.textContent = log.compliance_status || "COMPLIANT";
  leftMeta.appendChild(compBadge);

  if (Array.isArray(log.pii_detected_types)) {
    for (const piiType of log.pii_detected_types) {
      const piiPill = document.createElement("span");
      piiPill.className = "pii-pill";
      piiPill.textContent = piiType;
      leftMeta.appendChild(piiPill);
    }
  }

  if (log.tool_called) {
    const toolPill = document.createElement("span");
    toolPill.className = "tool-pill";
    toolPill.textContent = `tool:${log.tool_called}`;
    leftMeta.appendChild(toolPill);
  }

  if (log.is_barge_in) {
    const bargePill = document.createElement("span");
    bargePill.className = "barge-pill";
    bargePill.textContent = "BARGE-IN";
    leftMeta.appendChild(bargePill);
  }

  const serverTtfa = log.server_ttfa_ms ?? log.ttfa_ms;
  addTelemetryPill(leftMeta, "Server TTFA", serverTtfa);
  addTelemetryPill(leftMeta, "Client TTFA", log.client_ttfa_ms);
  addTelemetryPill(leftMeta, "Tool", log.tool_latency_ms);
  addTelemetryPill(leftMeta, "Flush", log.barge_in_flush_ms);

  const rightMeta = document.createElement("span");
  rightMeta.className = "audit-time";
  const timePart = log.created_at
    ? new Date(log.created_at).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : "";
  rightMeta.textContent = timePart;

  header.appendChild(leftMeta);
  header.appendChild(rightMeta);

  const body = document.createElement("p");
  body.className = "audit-text";
  body.textContent = log.raw_redacted_text || "";

  card.appendChild(header);
  card.appendChild(body);
  return card;
}

function appendAuditLog(log) {
  const placeholder = els.auditStream.querySelector(".empty-state");
  if (placeholder) {
    placeholder.remove();
  }
  const newCard = createAuditCard(log);
  if (log.log_id !== null && log.log_id !== undefined) {
    const existing = els.auditStream.querySelector(
      `[data-log-id="${CSS.escape(String(log.log_id))}"]`
    );
    if (existing) {
      existing.replaceWith(newCard);
      return;
    }
  }
  els.auditStream.prepend(newCard);
}

function renderCallbacks(callbacks) {
  els.callbacksList.innerHTML = "";
  if (!Array.isArray(callbacks) || callbacks.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No RM callbacks booked yet.";
    els.callbacksList.appendChild(empty);
    return;
  }

  for (const cb of callbacks) {
    const item = document.createElement("div");
    item.className = "callback-card";

    const top = document.createElement("div");
    top.className = "callback-top";

    const idSpan = document.createElement("span");
    idSpan.className = "callback-id";
    idSpan.textContent = `CB-${cb.callback_id}`;

    const rightGroup = document.createElement("div");
    rightGroup.style.display = "flex";
    rightGroup.style.alignItems = "center";
    rightGroup.style.gap = "8px";

    const cbStatus = (cb.status || "SCHEDULED").toUpperCase();
    const statusPill = document.createElement("span");
    statusPill.className = `cb-status-pill ${
      cbStatus === "CANCELLED" ? "cb-status-cancelled" : "cb-status-scheduled"
    }`;
    statusPill.textContent = cbStatus;

    const slotSpan = document.createElement("span");
    slotSpan.className = "callback-slot";
    slotSpan.textContent = cb.preferred_slot || "";

    rightGroup.appendChild(statusPill);
    rightGroup.appendChild(slotSpan);

    top.appendChild(idSpan);
    top.appendChild(rightGroup);

    const topicEl = document.createElement("div");
    topicEl.className = "callback-topic";
    topicEl.textContent = `${cb.full_name ? cb.full_name + " — " : ""}${cb.topic || ""}`;

    const notesEl = document.createElement("div");
    notesEl.className = "callback-notes";
    notesEl.textContent = cb.redacted_notes || "";

    item.appendChild(top);
    item.appendChild(topicEl);
    item.appendChild(notesEl);
    els.callbacksList.appendChild(item);
  }
}

async function refreshSummary() {
  try {
    const resp = await fetch("/api/metrics/summary");
    if (!resp.ok) {
      return;
    }
    const data = await resp.json();
    els.summarySessions.textContent = String(data.total_sessions ?? 0);
    els.summaryTtfa.textContent = `${data.p50_ttfa_ms ?? 0} / ${data.p95_ttfa_ms ?? 0} ms`;
    if (els.summaryTtfaAvg) {
      els.summaryTtfaAvg.textContent = `Avg: ${data.avg_ttfa_ms ?? 0} ms`;
    }
    els.summaryBargeIns.textContent = String(data.total_barge_ins ?? 0);
    const rate = Number(data.compliance_pass_rate ?? 100);
    els.summaryCompliance.textContent = `${rate.toFixed(1)}%`;
  } catch (err) {
    console.warn("Failed to fetch summary metrics:", err);
  }
}

async function refreshSessionAudit(targetSessionId) {
  if (!targetSessionId || !sessionToken) {
    return;
  }
  try {
    const resp = await fetch(`/api/audit/${encodeURIComponent(targetSessionId)}`, {
      headers: { "X-Session-Token": sessionToken },
    });
    if (!resp.ok) {
      return;
    }
    const data = await resp.json();
    renderCallbacks(data.callbacks || []);
  } catch (err) {
    console.warn("Failed to refresh session audit:", err);
  }
}

async function startCall() {
  els.btnStart.disabled = true;
  updateTtfaBadge(null);
  hideAuthShield();
  closePinKeypad();
  closeHitlCard();
  isMuted = false;
  lastUserSpeechEndMs = null;
  pendingBargeInSpeechEndMs = null;
  userSpeakingDuringAgent = false;
  currentTurnId = null;
  clientTtfaRecorded = false;
  agentCurrentlySpeaking = false;

  els.auditStream.innerHTML = "";
  const waiting = document.createElement("div");
  waiting.className = "empty-state";
  waiting.textContent = "Connecting session...";
  els.auditStream.appendChild(waiting);

  try {
    const sessResp = await fetch("/api/session", { method: "POST" });
    if (!sessResp.ok) {
      throw new Error(`Session allocation failed (${sessResp.status})`);
    }
    const sessData = await sessResp.json();
    sessionId = sessData.session_id;
    sessionToken = sessData.session_token;
    els.sessionIdLabel.textContent = sessionId;
    waiting.textContent = "Call connected. Speak in English, Hindi, or Hinglish...";

    playbackCtx = new AudioContext({ sampleRate: 24000 });
    await playbackCtx.resume();
    nextPlayTime = playbackCtx.currentTime;

    micStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      },
    });

    captureCtx = new AudioContext();
    await captureCtx.audioWorklet.addModule("/pcm-processor.js");
    micSource = captureCtx.createMediaStreamSource(micStream);
    workletNode = new AudioWorkletNode(captureCtx, "pcm-processor");
    silentGain = captureCtx.createGain();
    silentGain.gain.value = 0;

    micSource.connect(workletNode);
    workletNode.connect(silentGain);
    silentGain.connect(captureCtx.destination);

    const wsProto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(
      `${wsProto}//${location.host}/ws/call/${encodeURIComponent(sessionId)}?token=${encodeURIComponent(sessionToken)}`
    );
    ws.binaryType = "arraybuffer";

    workletNode.port.onmessage = (event) => {
      const payload = event.data;
      const pcm = payload instanceof ArrayBuffer ? payload : payload.pcm;
      const rms = payload instanceof ArrayBuffer ? 0 : payload.rms;

      if (!isMuted && rms > SPEECH_RMS_THRESHOLD) {
        if (!agentCurrentlySpeaking) {
          lastUserSpeechEndMs = performance.now();
          userSpeakingDuringAgent = false;
          pendingBargeInSpeechEndMs = null;
        } else {
          userSpeakingDuringAgent = true;
          pendingBargeInSpeechEndMs = performance.now();
        }
      } else if (!isMuted && agentCurrentlySpeaking && userSpeakingDuringAgent) {
        userSpeakingDuringAgent = false;
        pendingBargeInSpeechEndMs = performance.now();
      }

      if (!isMuted && ws && ws.readyState === WebSocket.OPEN && pcm) {
        ws.send(pcm);
      }
    };

    ws.onopen = () => {
      setControlsActive(true);
      setStatus("listening");
    };

    ws.onmessage = async (event) => {
      if (event.data instanceof ArrayBuffer) {
        schedulePlayback(event.data);
        return;
      }

      if (typeof event.data !== "string") {
        return;
      }

      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_) {
        return;
      }

      if (msg.type === "turn_start") {
        currentTurnId = msg.turn_id ?? null;
      } else if (msg.type === "status") {
        if (msg.state === "listening") {
          agentCurrentlySpeaking = false;
          clientTtfaRecorded = false;
          userSpeakingDuringAgent = false;
        }
        setStatus(msg.state || "listening");
      } else if (msg.type === "interrupted") {
        const flushStart = performance.now();
        flushPlayback();
        const flushMs = Math.max(0, Math.round(performance.now() - flushStart));
        const interruptedTurnId = msg.turn_id ?? currentTurnId;

        if (pendingBargeInSpeechEndMs !== null) {
          lastUserSpeechEndMs = pendingBargeInSpeechEndMs;
          pendingBargeInSpeechEndMs = null;
        }
        userSpeakingDuringAgent = false;
        agentCurrentlySpeaking = false;
        clientTtfaRecorded = false;
        currentTurnId = null;

        if (interruptedTurnId !== null && interruptedTurnId !== undefined) {
          sendClientMetrics({ turn_id: interruptedTurnId, barge_in_flush_ms: flushMs });
        }
        setStatus("interrupted");
        if (interruptFlashTimer) {
          clearTimeout(interruptFlashTimer);
        }
        interruptFlashTimer = setTimeout(() => {
          if (ws && ws.readyState === WebSocket.OPEN) {
            setStatus("listening");
          }
        }, 700);
      } else if (msg.type === "metrics") {
        updateTtfaBadge(msg.ttfa_ms);
      } else if (msg.type === "request_pin") {
        openPinKeypad(msg);
      } else if (msg.type === "pin_result") {
        handlePinResult(msg);
      } else if (msg.type === "confirm_callback") {
        openHitlCard(msg);
      } else if (msg.type === "callback_confirm_result") {
        await handleHitlResult(msg);
      } else if (msg.type === "audit_update" && msg.log) {
        appendAuditLog(msg.log);
        await Promise.all([refreshSummary(), refreshSessionAudit(sessionId)]);
      }
    };

    ws.onclose = async () => {
      ws = null;
      await cleanupAudio();
      setStatus("ended");
      await Promise.all([refreshSummary(), refreshSessionAudit(sessionId)]);
    };

    ws.onerror = (err) => {
      console.error("WebSocket error:", err);
    };
  } catch (err) {
    console.error("Failed to start call:", err);
    if (ws) {
      try {
        ws.close();
      } catch (_) {}
      ws = null;
    }
    await cleanupAudio();
    setStatus("idle");
  }
}

function toggleMute() {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    return;
  }
  isMuted = !isMuted;
  ws.send(JSON.stringify({ type: "mute", muted: isMuted }));
  els.btnMute.textContent = isMuted ? "Unmute Mic" : "Mute Mic";
  els.btnMute.classList.toggle("is-muted", isMuted);
  if (isMuted) {
    setStatus("muted");
  } else {
    setStatus("listening");
  }
}

async function endCall() {
  if (ws && ws.readyState === WebSocket.OPEN) {
    try {
      ws.send(JSON.stringify({ type: "end_call" }));
    } catch (_) {}
    ws.close();
  }
  ws = null;
  await cleanupAudio();
  setStatus("ended");
  await Promise.all([refreshSummary(), refreshSessionAudit(sessionId)]);
}

els.dtmfGrid.addEventListener("click", (event) => {
  const btn = event.target.closest("button");
  if (!btn || btn.disabled || pinSubmitInFlight) {
    return;
  }

  const digit = btn.dataset.digit;
  const action = btn.dataset.action;

  if (action === "clear") {
    playDtmfTone("clear");
    currentPin = "";
    renderPinDots();
    return;
  }

  if (action === "backspace") {
    playDtmfTone("backspace");
    currentPin = currentPin.slice(0, -1);
    renderPinDots();
    return;
  }

  if (digit !== undefined && currentPin.length < 4) {
    playDtmfTone(digit);
    currentPin += digit;
    renderPinDots();

    if (currentPin.length === 4) {
      const submittedPin = currentPin;
      currentPin = "";
      pinSubmitInFlight = true;
      setKeypadKeysDisabled(true);
      els.dtmfFeedback.textContent = "Verifying PIN...";
      els.dtmfFeedback.className = "dtmf-feedback";
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "dtmf_pin", pin: submittedPin }));
      }
    }
  }
});

els.btnDtmfCancel.addEventListener("click", () => {
  closePinKeypad();
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "dtmf_cancel" }));
  }
});

function closeHitlCard() {
  if (hitlCountdownInterval) {
    clearInterval(hitlCountdownInterval);
    hitlCountdownInterval = null;
  }
  pendingConfirmationId = null;
  if (els.hitlCard) {
    els.hitlCard.hidden = true;
  }
  if (els.btnHitlConfirm) {
    els.btnHitlConfirm.disabled = false;
  }
  if (els.btnHitlCancel) {
    els.btnHitlCancel.disabled = false;
  }
}

function openHitlCard(msg) {
  closeHitlCard();
  if (!els.hitlCard) {
    return;
  }
  pendingConfirmationId = msg.confirmation_id || null;
  const verState = (msg.verification_state || "UNVERIFIED").toUpperCase();
  els.hitlVerificationBadge.textContent = verState;
  els.hitlVerificationBadge.className = `hitl-sub ${
    verState === "VERIFIED" ? "hitl-badge-verified" : "hitl-badge-unverified"
  }`;
  els.hitlTopic.textContent = msg.topic || "--";
  els.hitlSlot.textContent = msg.preferred_slot || "--";
  els.hitlFeedback.textContent = "Review the read-back details and tap Confirm to save.";

  let remaining = Number(msg.expires_in_sec ?? 120);
  if (!Number.isFinite(remaining) || remaining <= 0) {
    remaining = 120;
  }
  els.hitlTimer.textContent = `${remaining}s`;
  els.hitlCard.hidden = false;

  hitlCountdownInterval = setInterval(() => {
    remaining -= 1;
    if (remaining <= 0) {
      closeHitlCard();
      return;
    }
    els.hitlTimer.textContent = `${remaining}s`;
  }, 1000);
}

function sendHitlDecision(decision) {
  if (!pendingConfirmationId || !ws || ws.readyState !== WebSocket.OPEN) {
    return;
  }
  const confId = pendingConfirmationId;
  if (hitlCountdownInterval) {
    clearInterval(hitlCountdownInterval);
    hitlCountdownInterval = null;
  }
  els.btnHitlConfirm.disabled = true;
  els.btnHitlCancel.disabled = true;
  els.hitlFeedback.textContent =
    decision === "confirm" ? "Saving callback..." : "Cancelling callback...";
  ws.send(
    JSON.stringify({
      type: "callback_confirm",
      confirmation_id: confId,
      decision,
    })
  );
}

async function handleHitlResult(msg) {
  closeHitlCard();
  if (msg.status === "BOOKED" || msg.status === "CANCELLED" || msg.status === "EXPIRED") {
    await Promise.all([refreshSummary(), refreshSessionAudit(sessionId)]);
  }
}

if (els.btnHitlConfirm) {
  els.btnHitlConfirm.addEventListener("click", () => sendHitlDecision("confirm"));
}
if (els.btnHitlCancel) {
  els.btnHitlCancel.addEventListener("click", () => sendHitlDecision("cancel"));
}

els.btnStart.addEventListener("click", startCall);
els.btnMute.addEventListener("click", toggleMute);
els.btnEnd.addEventListener("click", endCall);

window.addEventListener("DOMContentLoaded", async () => {
  setStatus("idle");
  setControlsActive(false);
  renderCallbacks([]);
  await refreshSummary();
});
