const statusEl = document.getElementById("status");
const joinForm = document.getElementById("join-form");
const roomInput = document.getElementById("room-input");
const callPanel = document.getElementById("call-panel");
const transcriptEl = document.getElementById("transcript");
const remoteAudio = document.getElementById("remote-audio");
const remoteVideo = document.getElementById("remote-video");
const localVideo = document.getElementById("local-video");
const hangupBtn = document.getElementById("hangup-btn");
const muteBtn = document.getElementById("mute-btn");
const filterBtn = document.getElementById("filter-btn");
const chatForm = document.getElementById("chat-form");
const chatInput = document.getElementById("chat-input");
const chatMessages = document.getElementById("chat-messages");

let ws = null;
let pc = null;
let localStream = null;
let micMuted = false;
let videoFilter = "cat";
const interimEls = new Map();
let lastFinalUtterance = { 1: 0, 2: 0 };

function setStatus(text) {
  statusEl.textContent = text;
}

function formatTime(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const minutes = String(Math.floor(total / 60)).padStart(2, "0");
  const secs = String(total % 60).padStart(2, "0");
  return `${minutes}:${secs}`;
}

function addTranscriptLine(message) {
  const line = document.createElement("div");
  line.className = "transcript-line";
  line.dataset.speaker = String(message.speaker);
  line.textContent = `[${formatTime(message.start)}] Участник ${message.speaker}: ${message.text}`;
  transcriptEl.appendChild(line);
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
}

function removeInterim(speaker) {
  const el = interimEls.get(speaker);
  if (el) {
    el.remove();
    interimEls.delete(speaker);
  }
}

function updateInterim(message) {
  const speaker = message.speaker;
  const utteranceId = message.utterance_id || 0;
  if (utteranceId <= (lastFinalUtterance[speaker] || 0)) {
    return;
  }
  let el = interimEls.get(speaker);
  if (!el) {
    el = document.createElement("div");
    el.className = "transcript-line interim-line";
    el.dataset.speaker = String(speaker);
    const stable = document.createElement("span");
    stable.className = "interim-stable";
    const tail = document.createElement("span");
    tail.className = "interim-tail";
    el.appendChild(stable);
    el.appendChild(tail);
    interimEls.set(speaker, el);
  }
  const committed = message.committed || "";
  const tailText = message.tail || "";
  el.querySelector(".interim-stable").textContent = committed;
  el.querySelector(".interim-tail").textContent =
    (committed && tailText ? " " : "") + tailText;
  transcriptEl.appendChild(el);
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
}

function addChatLine(message) {
  const line = document.createElement("div");
  line.className = "chat-line";
  line.dataset.speaker = String(message.speaker);
  line.textContent = `Участник ${message.speaker}: ${message.text}`;
  chatMessages.appendChild(line);
  chatMessages.scrollTop = chatMessages.scrollHeight;
}

function waitForIceGathering(peer) {
  if (peer.iceGatheringState === "complete") {
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    const onChange = () => {
      if (peer.iceGatheringState === "complete") {
        peer.removeEventListener("icegatheringstatechange", onChange);
        resolve();
      }
    };
    peer.addEventListener("icegatheringstatechange", onChange);
    setTimeout(() => {
      peer.removeEventListener("icegatheringstatechange", onChange);
      resolve();
    }, 3000);
  });
}

async function setupPeerConnection() {
  pc = new RTCPeerConnection();
  pc.ontrack = (event) => {
    const stream = new MediaStream([event.track]);
    if (event.track.kind === "video") {
      remoteVideo.srcObject = stream;
    } else {
      remoteAudio.srcObject = stream;
    }
  };
  for (const track of localStream.getTracks()) {
    pc.addTrack(track, localStream);
  }
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  await waitForIceGathering(pc);
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "offer", sdp: pc.localDescription.sdp }));
  }
}

function setMicMuted(muted) {
  micMuted = muted;
  if (localStream) {
    for (const track of localStream.getAudioTracks()) {
      track.enabled = !micMuted;
    }
  }
  muteBtn.textContent = micMuted ? "Включить микрофон" : "Отключить микрофон";
  muteBtn.classList.toggle("is-muted", micMuted);
  muteBtn.setAttribute("aria-pressed", String(micMuted));
}

function setVideoFilter(filter, notify = true) {
  videoFilter = filter === "cat" ? "cat" : "none";
  filterBtn.textContent = videoFilter === "cat" ? "Маска: котик" : "Маска: выкл";
  filterBtn.classList.toggle("is-active", videoFilter === "cat");
  filterBtn.setAttribute("aria-pressed", String(videoFilter === "cat"));
  if (notify && ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "set_filter", filter: videoFilter }));
  }
}

function cleanupCall() {
  if (ws) {
    const socket = ws;
    ws = null;
    socket.onclose = null;
    socket.onmessage = null;
    socket.close();
  }
  if (pc) {
    pc.close();
    pc = null;
  }
  if (localStream) {
    for (const track of localStream.getTracks()) {
      track.stop();
    }
    localStream = null;
  }
  remoteAudio.srcObject = null;
  remoteVideo.srcObject = null;
  localVideo.srcObject = null;
  setMicMuted(false);
  setVideoFilter("cat", false);
  interimEls.clear();
  lastFinalUtterance = { 1: 0, 2: 0 };
  transcriptEl.innerHTML = "";
  chatMessages.innerHTML = "";
  chatInput.value = "";
  callPanel.hidden = true;
  joinForm.hidden = false;
  roomInput.value = "";
}

async function handleMessage(event) {
  const message = JSON.parse(event.data);
  switch (message.type) {
    case "room_full":
      setStatus("Комната заполнена (максимум 2 участника)");
      cleanupCall();
      break;
    case "joined":
      setVideoFilter(message.filter || "cat", false);
      setStatus(`Вы — Участник ${message.speaker}. Ожидание собеседника…`);
      await setupPeerConnection();
      break;
    case "peer_joined":
      setStatus("Собеседник подключился");
      break;
    case "answer":
      await pc.setRemoteDescription({ type: "answer", sdp: message.sdp });
      setStatus("Звонок идёт");
      break;
    case "transcript_segment":
      removeInterim(message.speaker);
      lastFinalUtterance[message.speaker] = Math.max(
        lastFinalUtterance[message.speaker] || 0,
        message.utterance_id || 0,
      );
      addTranscriptLine(message);
      break;
    case "transcript_interim":
      updateInterim(message);
      break;
    case "chat_message":
      addChatLine(message);
      break;
    case "call_processing":
      setStatus("Обработка транскрипта…");
      break;
    case "call_saved":
      setStatus(`Сохранено: ${message.path}`);
      cleanupCall();
      break;
    case "call_error":
      setStatus(`Ошибка: ${message.message}`);
      cleanupCall();
      break;
    case "no_speech":
      setStatus("Речь не распознана — файл не создан");
      cleanupCall();
      break;
  }
}

async function joinRoom() {
  const room = roomInput.value.trim();
  if (!room) {
    return;
  }
  try {
    localStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
  } catch (err) {
    setStatus(`Нет доступа к камере/микрофону: ${err.message}`);
    return;
  }
  joinForm.hidden = true;
  callPanel.hidden = false;
  localVideo.srcObject = localStream;
  transcriptEl.innerHTML = "";
  chatMessages.innerHTML = "";
  setStatus("Подключение…");
  const protocol = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${protocol}://${location.host}/ws/${encodeURIComponent(room)}`);
  ws.onmessage = (event) => {
    handleMessage(event).catch((err) => {
      setStatus(`Ошибка: ${err.message}`);
    });
  };
  ws.onerror = () => setStatus("Ошибка WebSocket");
  ws.onclose = () => {
    if (ws !== null) {
      ws = null;
      setStatus("Соединение закрыто");
      cleanupCall();
    }
  };
}

joinForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  await joinRoom();
});

chatForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = chatInput.value.trim();
  if (!text) {
    return;
  }
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "chat_message", text }));
    chatInput.value = "";
  }
});

hangupBtn.addEventListener("click", () => {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "hangup" }));
    setStatus("Завершение звонка…");
  }
});

muteBtn.addEventListener("click", () => {
  setMicMuted(!micMuted);
});

filterBtn.addEventListener("click", () => {
  setVideoFilter(videoFilter === "cat" ? "none" : "cat");
});
