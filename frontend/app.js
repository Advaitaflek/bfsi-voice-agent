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
  auditStream: document.getElementById("audit-stream"),
  callbacksList: document.getElementById("callbacks-list"),
};

const SPEECH_RMS_THRESHOLD = 500;

let ws = null;
let sessionId = null;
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
let clientTtfaRecorded = false;
let agentCurrentlySpeaking = false;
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

function sendClientMetrics(payload) {
  if (ws && ws.readyState === WebSocket.OPEN) {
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
    if (lastUserSpeechEndMs !== null) {
      const clientTtfaMs = Math.max(0, Math.round(performance.now() - lastUserSpeechEndMs));
      sendClientMetrics({ client_ttfa_ms: clientTtfaMs });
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
  clientTtfaRecorded = false;
  agentCurrentlySpeaking = false;
  setControlsActive(false);
  isCleaningUp = false;
}

function complianceClass(status) {
  if (status === "VIOLATION_GUARANTEED_RETURN") {
    return "badge-violation";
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

    const slotSpan = document.createElement("span");
    slotSpan.className = "callback-slot";
    slotSpan.textContent = cb.preferred_slot || "";

    top.appendChild(idSpan);
    top.appendChild(slotSpan);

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
  if (!targetSessionId) {
    return;
  }
  try {
    const resp = await fetch(`/api/audit/${encodeURIComponent(targetSessionId)}`);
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
  sessionId = `sess_${Date.now()}`;
  els.sessionIdLabel.textContent = sessionId;
  updateTtfaBadge(null);
  isMuted = false;
  lastUserSpeechEndMs = null;
  clientTtfaRecorded = false;
  agentCurrentlySpeaking = false;

  els.auditStream.innerHTML = "";
  const waiting = document.createElement("div");
  waiting.className = "empty-state";
  waiting.textContent = "Call connected. Speak in English, Hindi, or Hinglish...";
  els.auditStream.appendChild(waiting);

  try {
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
    ws = new WebSocket(`${wsProto}//${location.host}/ws/call/${sessionId}`);
    ws.binaryType = "arraybuffer";

    workletNode.port.onmessage = (event) => {
      const payload = event.data;
      const pcm = payload instanceof ArrayBuffer ? payload : payload.pcm;
      const rms = payload instanceof ArrayBuffer ? 0 : payload.rms;

      if (!isMuted && !agentCurrentlySpeaking && rms > SPEECH_RMS_THRESHOLD) {
        lastUserSpeechEndMs = performance.now();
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

      if (msg.type === "status") {
        if (msg.state === "listening") {
          agentCurrentlySpeaking = false;
          clientTtfaRecorded = false;
        }
        setStatus(msg.state || "listening");
      } else if (msg.type === "interrupted") {
        const flushStart = performance.now();
        flushPlayback();
        const flushMs = Math.max(0, Math.round(performance.now() - flushStart));
        agentCurrentlySpeaking = false;
        clientTtfaRecorded = false;
        sendClientMetrics({ barge_in_flush_ms: flushMs });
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

els.btnStart.addEventListener("click", startCall);
els.btnMute.addEventListener("click", toggleMute);
els.btnEnd.addEventListener("click", endCall);

window.addEventListener("DOMContentLoaded", async () => {
  setStatus("idle");
  setControlsActive(false);
  await Promise.all([refreshSummary(), refreshSessionAudit("bootstrap")]);
});
