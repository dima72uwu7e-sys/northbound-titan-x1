const state = {
  userId: getUserId(),
  games: [],
  account: null,
  peerA: null,
  peerB: null,
  channel: null,
  stream: null,
  pingTimer: null,
  frameTimer: null,
  patternFrame: null,
  fpsActive: false,
  frames: 0,
  lastControl: "none",
  lastRtt: 0,
  lastFps: null,
};

function getUserId() {
  try {
    let id = localStorage.getItem("titanUserId");
    if (!id) {
      id = globalThis.crypto?.randomUUID?.() || `guest-${Math.random().toString(36).slice(2)}`;
      localStorage.setItem("titanUserId", id);
    }
    return id;
  } catch {
    return `guest-${Math.random().toString(36).slice(2)}`;
  }
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.message || `Помилка API (${response.status})`);
  return result;
}

function showView(viewName) {
  document.querySelectorAll(".content").forEach((element) => {
    element.classList.toggle("view-hidden", element.id !== `${viewName}View`);
  });
  document.querySelectorAll(".nav-item").forEach((item) => {
    item.classList.toggle("active", item.dataset.view === viewName);
  });
  document.querySelector(".sidebar").classList.remove("open");
  if (viewName === "sessions") refreshAccount();
}

document.querySelectorAll(".nav-item").forEach((item) => {
  item.addEventListener("click", () => showView(item.dataset.view));
});
document.getElementById("mobileMenu").addEventListener("click", () => {
  document.querySelector(".sidebar").classList.toggle("open");
});
document.getElementById("emptyStart").addEventListener("click", () => showView("library"));
document.getElementById("quickStart").addEventListener("click", () => showView("hardware"));

async function loadCore() {
  const statusElement = document.getElementById("coreStatus");
  const started = performance.now();
  try {
    const [status, gameData, account] = await Promise.all([
      api("/api/status"),
      api("/api/games"),
      api(`/api/account?user_id=${encodeURIComponent(state.userId)}`),
    ]);
    const latency = Math.round(performance.now() - started);
    state.account = account;
    state.games = gameData.games;
    statusElement.classList.add("core-connected");
    statusElement.textContent =
      `${status.name} · Локальний прототип · запуск ігор та віддалений стрим вимкнені`;
    document.getElementById("gpuStatus").textContent = status.gpu_count
      ? `${status.gpu_count} підтверджено: ${status.gpus.map((gpu) => gpu.name).join(", ")}`
      : "GPU не виявлено; назви відеокарт не вигадуються";
    document.getElementById("hostRegion").textContent = status.gpu_count
      ? `${status.gpu_count} GPU на цьому хості`
      : "На цьому хості GPU недоступні";
    document.getElementById("modalGpu").textContent = status.gpu_count
      ? status.gpus.map((gpu) => gpu.name).join(", ")
      : "не виявлено";
    document.getElementById("quotaStatus").textContent =
      `${status.access_seconds / 3600} год / ${status.rest_seconds / 3600} год · прототип`;
    document.getElementById("latencyStatus").textContent = `${latency} ms до локального API`;
    renderGames();
    renderHardware(status.gpus);
    renderAccount(account);
    applyFilters();
  } catch (error) {
    statusElement.classList.add("core-offline");
    statusElement.textContent = `TITAN Core недоступний: ${error.message} · Запустіть python3 titan_core.py`;
    document.getElementById("gpuStatus").textContent = "Немає зв'язку з сервером";
    document.getElementById("latencyStatus").textContent = "Недоступно";
  }
}

function availabilityLabel(game) {
  if (game.availability === "demo_metadata") return "Демо-запис · без ігрового процесу";
  if (game.id === "pubg-mobile") return "Потрібен офіційний мобільний провайдер";
  if (game.availability === "requires_authorized_provider") return "Потрібен авторизований провайдер";
  return "Потрібні ліцензія та провайдер";
}

function renderGames() {
  const grid = document.getElementById("gameGrid");
  grid.replaceChildren();
  state.games.forEach((game, index) => {
    const card = document.createElement("article");
    card.className = "game-card catalog-card";
    card.dataset.name = game.title.toLocaleLowerCase();
    card.dataset.category = game.category;
    const cover = document.createElement("div");
    cover.className = `game-cover catalog-cover catalog-cover-${index % 4}`;
    const tag = document.createElement("span");
    tag.className = "game-rating";
    tag.textContent = game.availability === "demo_metadata" ? "DEMO DATA" : "CATALOG";
    cover.append(tag);
    const info = document.createElement("div");
    info.className = "game-info";
    const copy = document.createElement("div");
    const title = document.createElement("h3");
    title.textContent = game.title;
    const detail = document.createElement("p");
    detail.textContent = availabilityLabel(game);
    copy.append(title, detail);
    const unavailable = document.createElement("span");
    unavailable.className = "catalog-status";
    unavailable.textContent = "Недоступна";
    info.append(copy, unavailable);
    card.append(cover, info);
    grid.append(card);
  });
}

function renderHardware(gpus) {
  const grid = document.getElementById("gpuGrid");
  grid.replaceChildren();
  if (!gpus.length) {
    const empty = document.createElement("div");
    empty.className = "empty-hardware";
    empty.textContent =
      "Цей хост не має підтвердженого NVIDIA GPU (nvidia-smi недоступний або пристроїв не знайдено).";
    grid.append(empty);
    return;
  }
  gpus.forEach((gpu) => {
    const card = document.createElement("article");
    card.className = "gpu-card detected-gpu";
    const visual = document.createElement("div");
    visual.className = "gpu-visual detected-visual";
    const chip = document.createElement("span");
    chip.textContent = "HOST GPU";
    visual.append(chip);
    const details = document.createElement("div");
    details.className = "gpu-details";
    const title = document.createElement("h3");
    title.textContent = gpu.name;
    const info = document.createElement("p");
    const telemetry = gpu.memory_total_mb !== null && gpu.memory_free_mb !== null &&
      gpu.utilization_percent !== null;
    info.textContent = telemetry
      ? `${gpu.memory_total_mb} MB пам'яті · ${gpu.utilization_percent}% завантаження`
      : `PCI ${gpu.name.match(/\(([^)]+)\)/)?.[1] || ""} · телеметрія недоступна`;
    const meter = document.createElement("div");
    meter.className = "gpu-meter";
    const fill = document.createElement("span");
    fill.style.width = telemetry
      ? `${Math.max(0, Math.min(100, gpu.utilization_percent))}%`
      : "0%";
    meter.append(fill);
    const footer = document.createElement("div");
    footer.className = "gpu-footer";
    const free = document.createElement("strong");
    free.textContent = telemetry ? `${gpu.memory_free_mb} MB вільно` : "Без телеметрії";
    const note = document.createElement("span");
    note.textContent = gpu.source === "nvidia-smi" ? "nvidia-smi" : "PCI sysfs";
    footer.append(free, note);
    details.append(title, info, meter, footer);
    card.append(visual, details);
    grid.append(card);
  });
}

function applyFilters() {
  const query = document.getElementById("gameSearch").value.trim().toLocaleLowerCase();
  const category = document.querySelector(".filter.active")?.dataset.category || "all";
  document.querySelectorAll(".catalog-card").forEach((card) => {
    card.hidden = !card.dataset.name.includes(query) ||
      (category !== "all" && card.dataset.category !== category);
  });
}
document.getElementById("gameSearch").addEventListener("input", applyFilters);
document.querySelectorAll(".filter").forEach((filter) => {
  filter.addEventListener("click", () => {
    document.querySelectorAll(".filter").forEach((item) => item.classList.remove("active"));
    filter.classList.add("active");
    applyFilters();
  });
});

function formatDuration(seconds) {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 3600)}г ${Math.floor((whole % 3600) / 60)}хв`;
}

function renderAccount(account) {
  state.account = account;
  document.getElementById("sessionCount").textContent = account.active_sessions.length;
  document.getElementById("planLabel").textContent = `${account.plan} · демо`;
  const quotaText = account.cooldown_until
    ? `Перерва ще ${formatDuration(account.rest_remaining_seconds)}`
    : `Залишилось ${formatDuration(account.remaining_seconds)} із 9 год`;
  document.getElementById("quotaStatus").textContent =
    `${quotaText} · після ліміту 3 год відновлення`;
  document.getElementById("emptyState").style.display = account.active_sessions.length ? "none" : "flex";
  const list = document.getElementById("sessionList");
  list.replaceChildren();
  account.active_sessions.forEach((session) => {
    const row = document.createElement("div");
    row.className = "session-row";
    const icon = document.createElement("div");
    icon.className = "session-game-icon";
    icon.textContent = "T";
    const copy = document.createElement("div");
    const title = document.createElement("h3");
    title.textContent = "Тестовий запис · гра не запущена";
    const detail = document.createElement("p");
    detail.textContent = `ID ${session.id.slice(0, 8)} · ${session.mode}`;
    copy.append(title, detail);
    const status = document.createElement("span");
    status.className = "session-status";
    status.textContent = "● Облік часу";
    const stop = document.createElement("button");
    stop.className = "stop-session";
    stop.type = "button";
    stop.textContent = "Зупинити";
    stop.addEventListener("click", () => stopSession(session.id));
    row.append(icon, copy, status, stop);
    list.append(row);
  });
  const create = document.getElementById("createSession");
  create.disabled = !account.can_start || account.active_sessions.length > 0;
  create.title = !account.can_start
    ? "Ліміт використано або триває перерва"
    : account.active_sessions.length
      ? "Спершу зупиніть активний запис"
      : "";
}

async function refreshAccount() {
  try {
    renderAccount(await api(`/api/account?user_id=${encodeURIComponent(state.userId)}`));
  } catch (error) {
    document.getElementById("quotaStatus").textContent = `Помилка обліку: ${error.message}`;
  }
}
async function stopSession(sessionId) {
  try {
    await api(`/api/sessions/${encodeURIComponent(sessionId)}?user_id=${encodeURIComponent(state.userId)}`, {
      method: "DELETE",
    });
    await refreshAccount();
  } catch (error) {
    document.getElementById("quotaStatus").textContent = `Не вдалося зупинити запис: ${error.message}`;
  }
}
setInterval(() => {
  if (state.account?.active_sessions.length || state.account?.cooldown_until) refreshAccount();
}, 15_000);

const sessionModal = document.getElementById("sessionModal");
const launchAction = document.getElementById("launchAction");
function openSessionModal() {
  document.getElementById("modalMessage").textContent = "Створити тестову сесію?";
  launchAction.disabled = false;
  launchAction.textContent = "Створити запис";
  sessionModal.classList.add("open");
  sessionModal.setAttribute("aria-hidden", "false");
}
function closeSessionModal() {
  sessionModal.classList.remove("open");
  sessionModal.setAttribute("aria-hidden", "true");
}
document.getElementById("createSession").addEventListener("click", openSessionModal);
document.getElementById("modalClose").addEventListener("click", closeSessionModal);
sessionModal.addEventListener("click", (event) => {
  if (event.target === sessionModal) closeSessionModal();
});
launchAction.addEventListener("click", async () => {
  launchAction.disabled = true;
  launchAction.textContent = "Зберігаємо...";
  try {
    await api("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ user_id: state.userId, game_id: "cyber-rider" }),
    });
    closeSessionModal();
    showView("sessions");
  } catch (error) {
    document.getElementById("modalMessage").textContent = error.message;
    launchAction.disabled = false;
    launchAction.textContent = "Спробувати ще раз";
  }
});
document.getElementById("openStream").addEventListener("click", openWebRtcDemo);
document.getElementById("planToggle").addEventListener("click", async () => {
  const plan = state.account?.plan === "PREMIUM" ? "FREE" : "PREMIUM";
  try {
    await api("/api/plan", {
      method: "POST",
      body: JSON.stringify({ user_id: state.userId, plan }),
    });
    await refreshAccount();
  } catch (error) {
    document.getElementById("coreStatus").textContent = `Помилка зміни демо-тарифу: ${error.message}`;
  }
});

const streamDialog = document.getElementById("streamDialog");
const streamVideo = document.getElementById("streamVideo");
const patternCanvas = document.getElementById("patternCanvas");
const patternContext = patternCanvas.getContext("2d");
function drawPattern() {
  if (!streamDialog.open) return;
  const { width, height } = patternCanvas;
  const gradient = patternContext.createLinearGradient(0, 0, width, height);
  gradient.addColorStop(0, "#111a11");
  gradient.addColorStop(1, "#26321d");
  patternContext.fillStyle = gradient;
  patternContext.fillRect(0, 0, width, height);
  patternContext.strokeStyle = "rgba(185,255,61,.28)";
  for (let x = 0; x < width; x += 32) {
    patternContext.beginPath();
    patternContext.moveTo(x, 0);
    patternContext.lineTo(x, height);
    patternContext.stroke();
  }
  patternContext.fillStyle = "#b9ff3d";
  patternContext.font = "bold 22px sans-serif";
  patternContext.fillText("TITAN X1 · WEBRTC TEST PATTERN", 24, 42);
  patternContext.fillStyle = "#e5ebdc";
  patternContext.font = "16px sans-serif";
  patternContext.fillText("NO GAME SOURCE CONNECTED", 24, 76);
  patternContext.fillText(`Local input: ${state.lastControl}`, 24, 108);
  state.patternFrame = requestAnimationFrame(drawPattern);
}

function waitForIceGathering(peer) {
  if (peer.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    const timeout = setTimeout(resolve, 3000);
    peer.addEventListener("icegatheringstatechange", () => {
      if (peer.iceGatheringState === "complete") {
        clearTimeout(timeout);
        resolve();
      }
    });
  });
}

function sendControl(payload) {
  if (state.channel?.readyState === "open") state.channel.send(JSON.stringify(payload));
}

function setGamepadEnabled(enabled) {
  document.getElementById("stickZone").classList.toggle("is-disabled", !enabled);
  document.getElementById("stickZone").setAttribute("aria-disabled", String(!enabled));
  document.querySelectorAll(".pad-buttons button").forEach((button) => {
    button.disabled = !enabled;
  });
}

function updateQuality(rtt, fps) {
  let level = 2;
  if (rtt > 160 || (fps !== null && fps < 12)) level = 0;
  else if (rtt > 80 || (fps !== null && fps < 18)) level = 1;
  const modes = [
    { label: "Low · 426×240", width: 426, height: 240 },
    { label: "Balanced · 640×360", width: 640, height: 360 },
    { label: "High · 854×480", width: 854, height: 480 },
  ];
  const mode = modes[level];
  if (patternCanvas.width !== mode.width || patternCanvas.height !== mode.height) {
    patternCanvas.width = mode.width;
    patternCanvas.height = mode.height;
  }
  document.getElementById("streamQuality").textContent = mode.label;
}

async function openWebRtcDemo() {
  streamDialog.showModal();
  setGamepadEnabled(false);
  if (typeof window.RTCPeerConnection !== "function" || !patternCanvas.captureStream) {
    document.getElementById("controllerStatus").textContent =
      "Цей браузер не підтримує потрібні WebRTC/canvas API.";
    document.getElementById("webrtcLatency").textContent = "Недоступно";
    document.getElementById("streamFps").textContent = "Недоступно";
    document.getElementById("streamQuality").textContent = "Недоступно";
    return;
  }
  document.getElementById("controllerStatus").textContent = "Створення локальної WebRTC-пари...";
  document.getElementById("webrtcLatency").textContent = "—";
  document.getElementById("streamFps").textContent = "—";
  document.getElementById("streamQuality").textContent = "Очікування";
  state.lastRtt = 0;
  state.lastFps = null;
  try {
    patternCanvas.width = 640;
    patternCanvas.height = 360;
    state.stream = patternCanvas.captureStream(24);
    state.peerA = new RTCPeerConnection({ iceServers: [] });
    state.peerB = new RTCPeerConnection({ iceServers: [] });
  } catch (error) {
    document.getElementById("controllerStatus").textContent = `Помилка WebRTC демо: ${error.message}`;
    document.getElementById("webrtcLatency").textContent = "Недоступно";
    document.getElementById("streamFps").textContent = "Недоступно";
    document.getElementById("streamQuality").textContent = "Недоступно";
    cleanupWebRtcTransport();
    return;
  }
  const pendingForA = [];
  const pendingForB = [];
  state.peerA.onicecandidate = (event) => {
    if (!event.candidate) return;
    if (state.peerB.remoteDescription) {
      state.peerB.addIceCandidate(event.candidate).catch(() => {});
    } else {
      pendingForB.push(event.candidate);
    }
  };
  state.peerB.onicecandidate = (event) => {
    if (!event.candidate) return;
    if (state.peerA.remoteDescription) {
      state.peerA.addIceCandidate(event.candidate).catch(() => {});
    } else {
      pendingForA.push(event.candidate);
    }
  };
  state.peerB.ontrack = (event) => {
    streamVideo.srcObject = event.streams[0];
  };
  state.peerB.ondatachannel = (event) => {
    event.channel.onmessage = (messageEvent) => {
      let payload;
      try {
        payload = JSON.parse(messageEvent.data);
      } catch {
        return;
      }
      if (payload.kind === "ping") {
        event.channel.send(JSON.stringify({ kind: "pong", sentAt: payload.sentAt }));
      } else if (payload.kind === "controller") {
        state.lastControl = payload.control;
        document.getElementById("controllerStatus").textContent =
          `Локальна тестова подія: ${payload.control}`;
      }
    };
  };
  try {
    state.stream.getTracks().forEach((track) => state.peerA.addTrack(track, state.stream));
    state.channel = state.peerA.createDataChannel("titan-controller");
  } catch (error) {
    document.getElementById("controllerStatus").textContent = `Помилка WebRTC демо: ${error.message}`;
    document.getElementById("webrtcLatency").textContent = "Недоступно";
    document.getElementById("streamFps").textContent = "Недоступно";
    document.getElementById("streamQuality").textContent = "Недоступно";
    cleanupWebRtcTransport();
    return;
  }
  state.channel.onopen = () => {
    setGamepadEnabled(true);
    document.getElementById("controllerStatus").textContent =
      "WebRTC loopback підключено. Віддаленої гри або ігрового сервера немає.";
    state.pingTimer = setInterval(() => {
      if (state.channel?.readyState === "open") {
        state.channel.send(JSON.stringify({ kind: "ping", sentAt: performance.now() }));
      }
    }, 750);
  };
  state.channel.onmessage = (event) => {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch {
      return;
    }
    if (payload.kind === "pong") {
      state.lastRtt = performance.now() - payload.sentAt;
      document.getElementById("webrtcLatency").textContent =
        `${Math.round(state.lastRtt)} ms (loopback)`;
      updateQuality(state.lastRtt, state.lastFps);
    }
  };
  state.peerA.onconnectionstatechange = () => {
    if (state.peerA) {
      document.getElementById("controllerStatus").textContent =
        `Локальна WebRTC-пара: ${state.peerA.connectionState}.`;
    }
  };
  state.peerA.oniceconnectionstatechange = () => {
    if (state.peerA?.iceConnectionState === "connected" ||
        state.peerA?.iceConnectionState === "completed") {
      document.getElementById("controllerStatus").textContent =
        "ICE з'єднання встановлено; локальний loopback працює.";
    }
    if (state.peerA?.iceConnectionState === "failed") {
      document.getElementById("controllerStatus").textContent =
        "ICE loopback не встановлено; браузер не зміг з'єднати локальні кінці.";
    }
  };
  state.peerB.oniceconnectionstatechange = () => {
    if (state.peerB?.iceConnectionState === "failed") {
      document.getElementById("controllerStatus").textContent =
        "ICE приймача не вдалося з'єднати; віддалений сервіс не використовується.";
    }
  };
  state.peerB.onconnectionstatechange = () => {
    if (state.peerB?.connectionState === "failed") {
      document.getElementById("controllerStatus").textContent =
        "Приймач WebRTC не зміг встановити локальний loopback.";
    }
  };

  drawPattern();
  try {
    const offer = await state.peerA.createOffer();
    await state.peerA.setLocalDescription(offer);
    await waitForIceGathering(state.peerA);
    const offerCandidates = state.peerA.localDescription.sdp.match(/a=candidate:/g)?.length || 0;
    if (!offerCandidates) {
      throw new Error("браузер не надав ICE-кандидатів; локальний WebRTC-потік недоступний у цьому середовищі");
    }
    await state.peerB.setRemoteDescription(state.peerA.localDescription);
    await Promise.all(pendingForB.splice(0).map((candidate) => state.peerB.addIceCandidate(candidate)));
    const answer = await state.peerB.createAnswer();
    await state.peerB.setLocalDescription(answer);
    await waitForIceGathering(state.peerB);
    const answerCandidates = state.peerB.localDescription.sdp.match(/a=candidate:/g)?.length || 0;
    if (!answerCandidates) {
      throw new Error("приймач браузера не надав ICE-кандидатів; локальний WebRTC-потік недоступний");
    }
    await state.peerA.setRemoteDescription(state.peerB.localDescription);
    await Promise.all(pendingForA.splice(0).map((candidate) => state.peerA.addIceCandidate(candidate)));
    document.getElementById("controllerStatus").textContent =
      "SDP обміняно; очікування локального WebRTC-з'єднання...";
    state.frames = 0;
    state.fpsActive = true;
    const canCountVideoFrames = typeof streamVideo.requestVideoFrameCallback === "function";
    const canReadPlaybackQuality = typeof streamVideo.getVideoPlaybackQuality === "function";
    let lastTotalFrames = canReadPlaybackQuality
      ? streamVideo.getVideoPlaybackQuality().totalVideoFrames
      : 0;
    if (canCountVideoFrames) {
      const countFrames = () => {
        if (!state.fpsActive) return;
        state.frames += 1;
        streamVideo.requestVideoFrameCallback(countFrames);
      };
      streamVideo.requestVideoFrameCallback(countFrames);
    }
    state.frameTimer = setInterval(() => {
      let fps = null;
      if (canCountVideoFrames) {
        fps = state.frames;
      } else if (canReadPlaybackQuality) {
        const totalFrames = streamVideo.getVideoPlaybackQuality().totalVideoFrames;
        fps = Math.max(0, totalFrames - lastTotalFrames);
        lastTotalFrames = totalFrames;
      }
      document.getElementById("streamFps").textContent = fps === null
        ? "Недоступно · браузер не надає frame stats"
        : `${fps} FPS · прийнятий локальний потік`;
      state.frames = 0;
      state.lastFps = fps;
      updateQuality(state.lastRtt, fps);
    }, 1000);
  } catch (error) {
    document.getElementById("controllerStatus").textContent = `Помилка WebRTC демо: ${error.message}`;
    document.getElementById("webrtcLatency").textContent = "Недоступно";
    document.getElementById("streamFps").textContent = "Недоступно";
    document.getElementById("streamQuality").textContent = "Недоступно";
    cleanupWebRtcTransport();
  }
}

function cleanupWebRtcTransport() {
  clearInterval(state.pingTimer);
  clearInterval(state.frameTimer);
  cancelAnimationFrame(state.patternFrame);
  state.fpsActive = false;
  state.channel?.close();
  state.peerA?.close();
  state.peerB?.close();
  state.stream?.getTracks().forEach((track) => track.stop());
  streamVideo.srcObject = null;
  state.channel = null;
  state.peerA = null;
  state.peerB = null;
  state.stream = null;
  state.lastControl = "none";
  state.lastFps = null;
  setGamepadEnabled(false);
}
function closeWebRtcDemo() {
  cleanupWebRtcTransport();
  if (streamDialog.open) streamDialog.close();
}
document.getElementById("streamClose").addEventListener("click", closeWebRtcDemo);
streamDialog.addEventListener("close", closeWebRtcDemo);

const stickZone = document.getElementById("stickZone");
const stick = document.getElementById("stick");
let pointerId = null;
stickZone.addEventListener("pointerdown", (event) => {
  if (state.channel?.readyState !== "open") return;
  pointerId = event.pointerId;
  stickZone.setPointerCapture(pointerId);
  updateStick(event);
});
stickZone.addEventListener("pointermove", (event) => {
  if (event.pointerId === pointerId) updateStick(event);
});
function updateStick(event) {
  const bounds = stickZone.getBoundingClientRect();
  const dx = Math.max(-35, Math.min(35, event.clientX - bounds.left - bounds.width / 2));
  const dy = Math.max(-35, Math.min(35, event.clientY - bounds.top - bounds.height / 2));
  stick.style.transform = `translate(${dx}px, ${dy}px)`;
  sendControl({ kind: "controller", control: `stick:${(dx / 35).toFixed(2)},${(dy / 35).toFixed(2)}` });
}
function releaseStick() {
  pointerId = null;
  stick.style.transform = "translate(0, 0)";
  sendControl({ kind: "controller", control: "stick:0,0" });
}
stickZone.addEventListener("pointerup", releaseStick);
stickZone.addEventListener("pointercancel", releaseStick);
document.querySelectorAll(".pad-buttons button").forEach((button) => {
  button.addEventListener("pointerdown", (event) => {
    if (state.channel?.readyState !== "open") return;
    button.setPointerCapture(event.pointerId);
    sendControl({ kind: "controller", control: `button:${button.dataset.control}:down` });
  });
  const releaseButton = () => {
    sendControl({ kind: "controller", control: `button:${button.dataset.control}:up` });
  };
  button.addEventListener("pointerup", releaseButton);
  button.addEventListener("pointercancel", releaseButton);
});
window.addEventListener("keydown", (event) => {
  if (!streamDialog.open || event.repeat) return;
  const key = event.key.toLowerCase();
  if ("wasd ".includes(key)) {
    event.preventDefault();
    sendControl({ kind: "controller", control: `key:${key === " " ? "space" : key}:down` });
  }
});
window.addEventListener("keyup", (event) => {
  const key = event.key.toLowerCase();
  if (streamDialog.open && "wasd ".includes(key)) {
    sendControl({ kind: "controller", control: `key:${key === " " ? "space" : key}:up` });
  }
});

loadCore();
