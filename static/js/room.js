(() => {
  const { api, toast, escapeHtml, confirmModal } = window.KeySpaceUtils;
  const boot = window.KEYSPACE_BOOT;

  const LIVEKIT_CDN_URL =
    "https://cdn.jsdelivr.net/npm/livekit-client@2.26.2/dist/livekit-client.umd.min.js";
  const RTK_CDN_URL =
    "https://cdn.jsdelivr.net/npm/@cloudflare/realtimekit@2.2.0/dist/browser.js";
  const MAX_ICE_RESTARTS = 3;

  const roomSelect = document.getElementById("room-select");
  const roomPillsEl = document.getElementById("rooms-pill-list");
  const modeSelect = document.getElementById("room-mode-select");
  const previewBtn = document.getElementById("preview-cam-btn");
  const joinBtn = document.getElementById("join-room-btn");
  const statusBadge = document.getElementById("room-status-badge");
  const videoGrid = document.getElementById("video-grid");
  const controlsBar = document.getElementById("room-controls");
  const participantsList = document.getElementById("room-participants-list");
  const participantCountEl = document.getElementById("room-participant-count");
  const hostBox = document.getElementById("host-controls-box");
  const hostLockBtn = document.getElementById("host-lock-btn");

  const toggleMicBtn = document.getElementById("toggle-mic-btn");
  const toggleCamBtn = document.getElementById("toggle-cam-btn");
  const flipCamBtn = document.getElementById("flip-cam-btn");
  const toggleScreenBtn = document.getElementById("toggle-screen-btn");
  const toggleHandBtn = document.getElementById("toggle-hand-btn");
  const reactionsLayer = document.getElementById("room-reactions-layer");
  const roomChatFeedEl = document.getElementById("room-chat-feed");
  const roomChatForm = document.getElementById("room-chat-form");
  const roomChatInput = document.getElementById("room-chat-input");

  const newRoomModal = document.getElementById("new-room-modal");
  const newRoomForm = document.getElementById("new-room-form");
  const newRoomNameInput = document.getElementById("new-room-name");
  const newRoomModeSelect = document.getElementById("new-room-mode");

  let rooms = [];
  let activeRoomId = boot.initialRoom || "";
  let activeProvider = "webrtc-mesh"; // "livekit" | "cloudflare-realtimekit" | "webrtc-mesh"
  let activeCallMode = "video";

  // LiveKit Cloud SFU state
  let lkSdkPromise = null;
  let lkRoom = null;
  const lkAudioElements = new Map(); // trackSid -> HTMLAudioElement
  let sfuHeartbeatTimer = null;
  let lkReconnectingManual = false;

  // Cloudflare RealtimeKit SFU state (retained as optional secondary SFU fallback)
  let rtkSdkPromise = null;
  let rtkMeeting = null;

  // Legacy WebRTC P2P mesh fallback state (used only when no SFU is configured)
  let roomWs = null;
  let pollTimer = null;
  let lastSignalId = 0;
  let localStream = null;
  let screenStream = null;
  let peerConnections = new Map(); // peerId -> { pc, makingOffer, ignoreOffer, iceRestarts }
  let iceServers = [
    {
      urls: [
        "stun:stun.l.google.com:19302",
        "stun:stun1.l.google.com:19302",
        "stun:stun2.l.google.com:19302",
        "stun:global.stun.twilio.com:3478",
      ],
    },
  ];

  // Shared UI state
  let peerStates = new Map();
  let isHost = false;
  let isLocked = false;
  let micEnabled = true;
  let camEnabled = true;
  let screenSharing = false;
  let handRaised = false;
  let inCall = false;
  let currentFacingMode = "user"; // "user" (front) | "environment" (back)
  let roomChatMessages = [];

  // Voice-responsive RGB glow state (Web Audio RMS + LiveKit audioLevel)
  let voiceAudioCtx = null;
  let voiceMeterTimer = null;
  const voiceAnalysers = new Map(); // peerId -> { trackId, analyser, data, source, level }
  const smoothedLevels = new Map(); // peerId -> number (0..1)

  function getOrAttachVoiceAnalyser(peerId, track) {
    if (!track || track.kind !== "audio" || track.readyState !== "live") return 0;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return 0;
    try {
      if (!voiceAudioCtx) {
        voiceAudioCtx = new AudioCtx();
      }
      if (voiceAudioCtx.state === "suspended") {
        voiceAudioCtx.resume().catch(() => {});
      }
      const prev = voiceAnalysers.get(peerId);
      if (!prev || prev.trackId !== track.id) {
        if (prev && prev.source) {
          try { prev.source.disconnect(); } catch (_) {}
        }
        const analyser = voiceAudioCtx.createAnalyser();
        analyser.fftSize = 256;
        analyser.smoothingTimeConstant = 0.45;
        const source = voiceAudioCtx.createMediaStreamSource(new MediaStream([track]));
        source.connect(analyser);
        const data = new Uint8Array(analyser.frequencyBinCount);
        voiceAnalysers.set(peerId, { trackId: track.id, analyser, data, source });
      }
      const entry = voiceAnalysers.get(peerId);
      entry.analyser.getByteTimeDomainData(entry.data);
      let sum = 0;
      for (let i = 0; i < entry.data.length; i += 1) {
        const norm = (entry.data[i] - 128) / 128;
        sum += norm * norm;
      }
      const rms = Math.sqrt(sum / entry.data.length);
      return Math.min(1, Math.max(0, (rms - 0.015) * 4.8));
    } catch (_) {
      return 0;
    }
  }

  function applyTileSpeakLevel(peerId, rawLevel) {
    const tile = document.getElementById(`tile-${peerId}`);
    if (!tile) return;
    const prev = smoothedLevels.get(peerId) || 0;
    const level = prev * 0.42 + rawLevel * 0.58;
    smoothedLevels.set(peerId, level);
    if (level > 0.035) {
      tile.classList.add("speaking");
      tile.style.setProperty("--speak-level", Math.min(1, level).toFixed(3));
    } else {
      tile.classList.remove("speaking");
      tile.style.setProperty("--speak-level", "0");
    }
  }

  function startVoiceMeter() {
    if (voiceMeterTimer) clearInterval(voiceMeterTimer);
    voiceMeterTimer = setInterval(() => {
      if (!inCall) return;

      if (activeProvider === "livekit" && lkRoom && window.LivekitClient) {
        const lp = lkRoom.localParticipant;
        if (lp) {
          const pub = lp.getTrackPublication(window.LivekitClient.Track.Source.Microphone);
          const micTrack = lp.isMicrophoneEnabled && pub && pub.track ? pub.track.mediaStreamTrack : null;
          const analyserLvl = micTrack ? getOrAttachVoiceAnalyser(boot.memberId, micTrack) : 0;
          const lkLvl = lp.isMicrophoneEnabled ? (lp.audioLevel || (lp.isSpeaking ? 0.35 : 0)) : 0;
          applyTileSpeakLevel(boot.memberId, Math.max(analyserLvl, lkLvl));
        }
        if (lkRoom.remoteParticipants) {
          lkRoom.remoteParticipants.forEach((p) => {
            const pub = p.getTrackPublication(window.LivekitClient.Track.Source.Microphone);
            const rTrack = p.isMicrophoneEnabled && pub && pub.track ? pub.track.mediaStreamTrack : null;
            const analyserLvl = rTrack ? getOrAttachVoiceAnalyser(p.identity, rTrack) : 0;
            const lkLvl = p.isMicrophoneEnabled ? (p.audioLevel || (p.isSpeaking ? 0.35 : 0)) : 0;
            applyTileSpeakLevel(p.identity, Math.max(analyserLvl, lkLvl));
          });
        }
        return;
      }

      if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
        const selfAudio = rtkMeeting.self.audioEnabled ? rtkMeeting.self.audioTrack : null;
        applyTileSpeakLevel(boot.memberId, selfAudio ? getOrAttachVoiceAnalyser(boot.memberId, selfAudio) : 0);
        if (rtkMeeting.participants && rtkMeeting.participants.joined) {
          rtkMeeting.participants.joined.forEach((p) => {
            const rAudio = p.audioEnabled ? p.audioTrack : null;
            applyTileSpeakLevel(p.id, rAudio ? getOrAttachVoiceAnalyser(p.id, rAudio) : 0);
          });
        }
        return;
      }

      // Legacy WebRTC mesh
      const localMic = localStream && micEnabled ? localStream.getAudioTracks()[0] : null;
      applyTileSpeakLevel(boot.memberId, localMic ? getOrAttachVoiceAnalyser(boot.memberId, localMic) : 0);
      peerStates.forEach((pState, pid) => {
        if (pid === boot.memberId) return;
        const rTrack = pState.stream && pState.audio_enabled ? pState.stream.getAudioTracks()[0] : null;
        applyTileSpeakLevel(pid, rTrack ? getOrAttachVoiceAnalyser(pid, rTrack) : 0);
      });
    }, 65);
  }

  function stopVoiceMeter() {
    if (voiceMeterTimer) {
      clearInterval(voiceMeterTimer);
      voiceMeterTimer = null;
    }
    voiceAnalysers.forEach((entry) => {
      if (entry.source) {
        try { entry.source.disconnect(); } catch (_) {}
      }
    });
    voiceAnalysers.clear();
    smoothedLevels.clear();
    if (voiceAudioCtx) {
      try { voiceAudioCtx.close().catch(() => {}); } catch (_) {}
      voiceAudioCtx = null;
    }
  }

  function loadGlobalScript(url, globalName, errorMsg) {
    if (window[globalName]) return Promise.resolve(window[globalName]);
    return new Promise((resolve, reject) => {
      const existing = document.querySelector(`script[src="${url}"]`);
      const onReady = () => {
        if (window[globalName]) resolve(window[globalName]);
        else reject(new Error(errorMsg));
      };
      if (existing) {
        if (window[globalName]) {
          resolve(window[globalName]);
          return;
        }
        existing.addEventListener("load", onReady, { once: true });
        existing.addEventListener("error", () => reject(new Error(errorMsg)), { once: true });
        return;
      }
      const script = document.createElement("script");
      script.src = url;
      script.async = true;
      script.onload = onReady;
      script.onerror = () => reject(new Error(errorMsg));
      document.head.appendChild(script);
    });
  }

  function ensureLivekitSdk() {
    if (window.LivekitClient) return Promise.resolve(window.LivekitClient);
    if (!lkSdkPromise) {
      lkSdkPromise = loadGlobalScript(
        LIVEKIT_CDN_URL,
        "LivekitClient",
        "Failed to load LiveKit Client SDK."
      ).catch((err) => {
        lkSdkPromise = null;
        throw err;
      });
    }
    return lkSdkPromise;
  }

  function ensureRealtimeKitSdk() {
    if (window.RealtimeKitClient) return Promise.resolve(window.RealtimeKitClient);
    if (!rtkSdkPromise) {
      rtkSdkPromise = loadGlobalScript(
        RTK_CDN_URL,
        "RealtimeKitClient",
        "Failed to load Cloudflare RealtimeKit SDK."
      ).catch((err) => {
        rtkSdkPromise = null;
        throw err;
      });
    }
    return rtkSdkPromise;
  }

  function renderRoomsDropdown() {
    if (!rooms.length) {
      roomSelect.innerHTML = '<option value="">No rooms available</option>';
      if (roomPillsEl) roomPillsEl.innerHTML = "";
      return;
    }
    if (!activeRoomId || !rooms.some((r) => r.id === activeRoomId)) {
      activeRoomId = rooms[0].id;
    }
    roomSelect.innerHTML = rooms
      .map(
        (r) =>
          `<option value="${r.id}" ${r.id === activeRoomId ? "selected" : ""}>${escapeHtml(r.room_name)} (${r.participant_count} in call)${r.is_locked ? " 🔒" : ""}</option>`
      )
      .join("");

    if (roomPillsEl) {
      roomPillsEl.innerHTML = rooms
        .map(
          (r) => `
          <button type="button" class="room-pill ${r.id === activeRoomId ? "active" : ""}" data-select-room="${r.id}">
            <span>${r.mode === "audio" ? "🎙️" : "📹"} ${escapeHtml(r.room_name)}</span>
            <span class="badge">${r.participant_count}</span>
            ${r.is_locked ? "<span>🔒</span>" : ""}
          </button>`
        )
        .join("");
    }
  }

  function createOrUpdateTile(
    peerId,
    name,
    stream,
    audioOn,
    videoOn,
    isLocal = false,
    isScreen = false,
    isHandRaised = false
  ) {
    const empty = document.getElementById("room-empty-state");
    if (empty) empty.remove();

    let tile = document.getElementById(`tile-${peerId}`);
    if (!tile) {
      tile = document.createElement("div");
      tile.id = `tile-${peerId}`;
      tile.className = "video-tile";

      const media = document.createElement("video");
      media.autoplay = true;
      media.playsInline = true;
      media.setAttribute("playsinline", "");
      // LiveKit and RealtimeKit manage remote audio separately from muted <video> tiles
      const shouldMuteVideo = isLocal || activeProvider !== "webrtc-mesh";
      media.muted = shouldMuteVideo;
      if (shouldMuteVideo) media.setAttribute("muted", "");
      tile.appendChild(media);

      const av = document.createElement("div");
      av.className = "video-avatar";
      tile.appendChild(av);

      const handBadge = document.createElement("div");
      handBadge.className = "hand-raised-badge hidden";
      handBadge.textContent = "✋ Hand Raised";
      tile.appendChild(handBadge);

      const label = document.createElement("div");
      label.className = "video-label";
      tile.appendChild(label);

      videoGrid.appendChild(tile);
    }

    const media = tile.querySelector("video");
    const av = tile.querySelector(".video-avatar");
    const handBadge = tile.querySelector(".hand-raised-badge");
    const label = tile.querySelector(".video-label");

    av.textContent = (name || "?").slice(0, 2).toUpperCase();

    if (activeProvider === "webrtc-mesh") {
      if (stream && media.srcObject !== stream) {
        media.srcObject = stream;
        media.play().catch(() => {});
      }
    }

    const liveVideoTrack =
      stream && stream.getVideoTracks().some((t) => t.readyState === "live" && t.enabled);
    const showVideo =
      activeProvider !== "webrtc-mesh"
        ? Boolean(videoOn || isScreen)
        : Boolean(stream && (liveVideoTrack || (!isLocal && videoOn)));

    media.classList.toggle("video-off", !showVideo);
    media.classList.toggle("screen-share", Boolean(isScreen));
    media.classList.toggle(
      "mirror",
      Boolean(isLocal && !isScreen && currentFacingMode !== "environment")
    );
    if (stream && media.paused) {
      media.play().catch(() => {});
    }
    av.classList.toggle("hidden", showVideo);
    if (handBadge) handBadge.classList.toggle("hidden", !isHandRaised);

    label.textContent = `${name}${isLocal ? " (You)" : ""} ${audioOn ? "🎙️" : "🔇"}${isScreen ? " 🖥️" : ""}${isHandRaised ? " ✋" : ""}`;
    return media;
  }

  function removeTile(peerId) {
    const tile = document.getElementById(`tile-${peerId}`);
    if (tile) tile.remove();
    if (!videoGrid.children.length) {
      videoGrid.innerHTML = `
        <div class="video-tile" id="room-empty-state">
          <div style="text-align:center; padding:24px;">
            <h3 style="margin:0 0 6px;">Ready to meet</h3>
            <p class="hint" style="margin:0;">Select Video or Audio-Only mode and click <strong>Join Meeting</strong>.</p>
          </div>
        </div>`;
    }
  }

  function renderParticipantList() {
    const list = Array.from(peerStates.values());
    participantCountEl.textContent = String(list.length);
    if (!list.length) {
      participantsList.innerHTML = '<div class="hint">Join a room to see live participants.</div>';
      return;
    }
    participantsList.innerHTML = list
      .map((p) => {
        const isSelf = p.id === boot.memberId || (rtkMeeting && p.id === rtkMeeting.self.id);
        const hostControls =
          isHost && !isSelf
            ? `<div style="display:flex; gap:4px;">
                <button class="btn btn-sm" data-host-act="mute_audio" data-target="${p.id}" title="Mute Mic" type="button">Mute</button>
                <button class="btn btn-sm" data-host-act="disable_video" data-target="${p.id}" title="Turn Off Camera" type="button">Cam Off</button>
                <button class="btn btn-sm btn-danger" data-host-act="kick" data-target="${p.id}" title="Remove from room" type="button">Kick</button>
              </div>`
            : "";
        return `
          <div class="participant-row" style="flex-wrap:wrap;">
            <span>
              <strong>${escapeHtml(p.display_name)}</strong>${isSelf ? " (You)" : ""}
              ${p.is_host ? '<span class="badge">Host</span>' : ""}
              ${p.hand_raised ? '<span class="badge badge-warning">✋ Raised</span>' : ""}
              <span class="hint">${p.audio_enabled ? "🎙️" : "🔇"} ${p.video_enabled ? "📷" : ""} ${p.screen_sharing ? "🖥️" : ""}</span>
            </span>
            ${hostControls}
          </div>`;
      })
      .join("");
  }

  function spawnFloatingReaction(emoji, senderName) {
    if (!reactionsLayer) return;
    const el = document.createElement("div");
    el.className = "floating-reaction";
    const leftPct = 14 + Math.random() * 72;
    el.style.left = `${leftPct}%`;
    el.innerHTML = `<span>${escapeHtml(emoji)}</span><span class="floating-reaction-name">${escapeHtml(senderName)}</span>`;
    reactionsLayer.appendChild(el);
    setTimeout(() => el.remove(), 2350);
  }

  function renderRoomChatFeed() {
    if (!roomChatFeedEl) return;
    if (!roomChatMessages.length) {
      roomChatFeedEl.innerHTML = inCall
        ? '<div class="hint">No call messages yet. Say hi!</div>'
        : '<div class="hint">Join a room to chat with call participants.</div>';
      return;
    }
    roomChatFeedEl.innerHTML = roomChatMessages
      .slice(-50)
      .map(
        (m) =>
          `<div class="room-chat-item"><strong>${escapeHtml(m.sender_name)}:</strong> ${escapeHtml(m.text)}</div>`
      )
      .join("");
    roomChatFeedEl.scrollTop = roomChatFeedEl.scrollHeight;
  }

  function sendSfuBroadcast(type, payload = {}) {
    if (activeProvider === "livekit" && lkRoom && lkRoom.localParticipant) {
      try {
        const bytes = new TextEncoder().encode(JSON.stringify({ type, payload }));
        lkRoom.localParticipant.publishData(bytes, { reliable: true }).catch(() => {});
      } catch (_) {}
    } else if (activeProvider === "cloudflare-realtimekit" && rtkMeeting && rtkMeeting.participants) {
      rtkMeeting.participants.broadcastMessage(type, payload).catch(() => {});
    }
  }

  function startSfuHeartbeat() {
    if (sfuHeartbeatTimer) clearInterval(sfuHeartbeatTimer);
    sfuHeartbeatTimer = setInterval(async () => {
      if (!inCall || !activeRoomId || activeProvider === "webrtc-mesh") return;
      try {
        const res = await api(
          `/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/heartbeat/`,
          {
            method: "POST",
            body: JSON.stringify({
              mode: activeCallMode,
              audio_enabled: micEnabled,
              video_enabled: camEnabled,
              screen_sharing: screenSharing,
              hand_raised: handRaised,
            }),
          }
        );
        if (res && res.is_active === false) {
          toast("This meeting was ended by the host.", "info");
          leaveRoom(false);
        } else if (res && typeof res.is_locked === "boolean" && res.is_locked !== isLocked) {
          isLocked = res.is_locked;
          updateMediaControlsUi();
        }
      } catch (err) {
        if (err && (err.status === 401 || err.status === 403 || err.status === 410)) {
          toast(err.message || "You no longer have access to this room.", "error");
          leaveRoom(false);
        }
      }
    }, 45000);
  }

  function handleSfuControlMessage(senderId, type, payload) {
    if (!payload || senderId === boot.memberId) return;
    if (type === "keyspace.reaction" && payload.emoji) {
      spawnFloatingReaction(payload.emoji, payload.sender_name || "Participant");
    } else if (type === "keyspace.chat" && payload.text) {
      roomChatMessages.push({
        sender_name: payload.sender_name || "Participant",
        text: String(payload.text),
      });
      renderRoomChatFeed();
    } else if (type === "keyspace.hand") {
      const p = peerStates.get(senderId);
      if (p) {
        p.hand_raised = Boolean(payload.hand_raised);
        if (activeProvider === "livekit" && lkRoom) {
          const remoteP = Array.from(lkRoom.remoteParticipants.values()).find(
            (rp) => rp.identity === senderId
          );
          if (remoteP) refreshRemoteLivekitTile(remoteP);
          else renderParticipantList();
        } else if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
          const rtkPeer = rtkMeeting.participants.joined.get(senderId);
          if (rtkPeer) refreshRemoteRtkTile(rtkPeer);
          else renderParticipantList();
        }
      }
    } else if (type === "keyspace.lock") {
      isLocked = Boolean(payload.is_locked);
      updateMediaControlsUi();
      toast(isLocked ? "Room locked by host." : "Room unlocked by host.", "info");
    } else if (type === "keyspace.ended") {
      toast(`Meeting ended by ${payload.by || "host"}.`, "info");
      leaveRoom(false);
    }
  }

  // ---------------------------------------------------------------------------
  // LiveKit Cloud SFU Session Lifecycle
  // ---------------------------------------------------------------------------
  function getLkTrackForParticipant(participant, source) {
    if (!participant || typeof participant.getTrackPublication !== "function") return null;
    const pub = participant.getTrackPublication(source);
    return pub && pub.track && !pub.isMuted ? pub.track : null;
  }

  function attachLivekitVideoToTile(tileId, participant, preferScreen) {
    const LK = window.LivekitClient;
    if (!LK || !participant) return;
    const tile = document.getElementById(`tile-${tileId}`);
    if (!tile) return;
    const videoEl = tile.querySelector("video");
    if (!videoEl) return;

    const screenTrack = getLkTrackForParticipant(participant, LK.Track.Source.ScreenShare);
    const camTrack = getLkTrackForParticipant(participant, LK.Track.Source.Camera);
    const targetTrack = (preferScreen && screenTrack) || camTrack || screenTrack || null;
    const nextSid = targetTrack ? targetTrack.sid || "local-video" : "";
    const prevSid = videoEl.dataset.lkTrackSid || "";

    if (prevSid === nextSid) return;

    if (videoEl.srcObject) {
      try {
        if (camTrack && prevSid === (camTrack.sid || "local-video")) camTrack.detach(videoEl);
        if (screenTrack && prevSid === (screenTrack.sid || "local-video")) screenTrack.detach(videoEl);
      } catch (_) {}
      videoEl.srcObject = null;
    }

    if (targetTrack) {
      targetTrack.attach(videoEl);
      videoEl.play().catch(() => {});
    }
    videoEl.dataset.lkTrackSid = nextSid;
  }

  function parseLkHostFlag(participant) {
    if (!participant || !participant.metadata) return false;
    try {
      const meta = JSON.parse(participant.metadata);
      return Boolean(meta.is_host || meta.role === "owner");
    } catch (_) {
      return false;
    }
  }

  function playRoomChime(kind) {
    if (window.KeySpaceApp && typeof window.KeySpaceApp.playChime === "function") {
      window.KeySpaceApp.playChime(kind);
    }
  }

  function refreshLocalLivekitTile() {
    if (!lkRoom || !lkRoom.localParticipant) return;
    const lp = lkRoom.localParticipant;
    micEnabled = Boolean(lp.isMicrophoneEnabled);
    camEnabled = Boolean(lp.isCameraEnabled);
    screenSharing = Boolean(lp.isScreenShareEnabled);

    const me = peerStates.get(boot.memberId);
    if (me) {
      me.audio_enabled = micEnabled;
      me.video_enabled = camEnabled;
      me.screen_sharing = screenSharing;
      me.hand_raised = handRaised;
    }
    createOrUpdateTile(
      boot.memberId,
      boot.memberName,
      null,
      micEnabled,
      camEnabled || screenSharing,
      true,
      screenSharing,
      handRaised
    );
    attachLivekitVideoToTile(boot.memberId, lp, screenSharing);
    renderParticipantList();
  }

  function refreshRemoteLivekitTile(participant) {
    if (!participant) return;
    const peerId = participant.identity;
    const prev = peerStates.get(peerId) || {};
    const audioOn = Boolean(participant.isMicrophoneEnabled);
    const videoOn = Boolean(participant.isCameraEnabled);
    const screenOn = Boolean(participant.isScreenShareEnabled);
    const isHandRaised = Boolean(prev.hand_raised);

    const state = {
      id: peerId,
      display_name: participant.name || prev.display_name || "Participant",
      is_host: parseLkHostFlag(participant),
      audio_enabled: audioOn,
      video_enabled: videoOn,
      screen_sharing: screenOn,
      hand_raised: isHandRaised,
    };
    peerStates.set(peerId, state);
    createOrUpdateTile(
      peerId,
      state.display_name,
      null,
      audioOn,
      videoOn || screenOn,
      false,
      screenOn,
      isHandRaised
    );
    attachLivekitVideoToTile(peerId, participant, screenOn);
    renderParticipantList();
  }

  async function startLiveKitSession(joinRes, mode) {
    const LK = await ensureLivekitSdk();
    const lkCfg = joinRes.livekit;
    if (!lkCfg || !lkCfg.url || !lkCfg.token) {
      throw new Error("Missing LiveKit server URL or token.");
    }

    const { Room, RoomEvent, Track, VideoPresets, VideoQuality, DisconnectReason } = LK;
    const captureResolution =
      VideoPresets && VideoPresets.h720
        ? VideoPresets.h720.resolution
        : { width: 1280, height: 720, frameRate: 30 };

    const simulcastLayers = [];
    if (VideoPresets && VideoPresets.h360) simulcastLayers.push(VideoPresets.h360);
    if (VideoPresets && VideoPresets.h540) simulcastLayers.push(VideoPresets.h540);
    if (VideoPresets && VideoPresets.h720) simulcastLayers.push(VideoPresets.h720);

    lkRoom = new Room({
      adaptiveStream: true,
      dynacast: true,
      stopLocalTrackOnUnpublish: true,
      audioCaptureDefaults: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      videoCaptureDefaults: {
        resolution: captureResolution,
        facingMode: currentFacingMode,
      },
      publishDefaults: {
        simulcast: true,
        videoEncoding: {
          maxBitrate: 2_200_000,
          maxFramerate: 30,
        },
        screenShareEncoding: {
          maxBitrate: 3_500_000,
          maxFramerate: 30,
        },
        degradationPreference: "maintain-resolution",
        ...(simulcastLayers.length ? { videoSimulcastLayers: simulcastLayers } : {}),
      },
    });

    lkRoom.on(RoomEvent.Reconnecting, () => {
      if (!inCall) return;
      statusBadge.textContent = "Reconnecting...";
      statusBadge.className = "badge badge-warning";
    });

    lkRoom.on(RoomEvent.Reconnected, () => {
      if (!inCall) return;
      statusBadge.textContent = mode === "audio" ? "In Audio Call" : "In Video Call";
      statusBadge.className = "badge badge-success";
    });

    lkRoom.on(RoomEvent.AudioPlaybackStatusChanged, () => {
      if (inCall && lkRoom && !lkRoom.canPlaybackAudio) {
        toast("Tap anywhere on the page to enable meeting audio.", "info");
        document.addEventListener(
          "click",
          () => {
            if (lkRoom) lkRoom.startAudio().catch(() => {});
          },
          { once: true }
        );
      }
    });

    lkRoom.on(RoomEvent.Disconnected, async (reason) => {
      if (!inCall || lkReconnectingManual) return;
      if (DisconnectReason && reason === DisconnectReason.PARTICIPANT_REMOVED) {
        toast("You were removed from the meeting by the host.", "error");
        leaveRoom(false);
        return;
      }
      if (DisconnectReason && reason === DisconnectReason.ROOM_DELETED) {
        toast("Meeting ended by the host.", "info");
        leaveRoom(false);
        return;
      }
      if (DisconnectReason && reason === DisconnectReason.CLIENT_INITIATED) {
        leaveRoom(false);
        return;
      }

      // Attempt automatic connection recovery with a freshly minted short-lived token
      lkReconnectingManual = true;
      statusBadge.textContent = "Reconnecting...";
      statusBadge.className = "badge badge-warning";
      let recovered = false;
      for (let attempt = 1; attempt <= 2; attempt += 1) {
        if (!inCall) break;
        try {
          const fresh = await api(
            `/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/token/`,
            { method: "POST" }
          );
          if (fresh && fresh.provider === "livekit" && fresh.livekit && lkRoom) {
            await lkRoom.connect(fresh.livekit.url, fresh.livekit.token);
            if (typeof lkRoom.startAudio === "function") {
              lkRoom.startAudio().catch(() => {});
            }
            if (micEnabled) await lkRoom.localParticipant.setMicrophoneEnabled(true).catch(() => {});
            if (camEnabled && activeCallMode === "video") {
              await lkRoom.localParticipant.setCameraEnabled(true).catch(() => {});
            }
            statusBadge.textContent = activeCallMode === "audio" ? "In Audio Call" : "In Video Call";
            statusBadge.className = "badge badge-success";
            updateMediaControlsUi();
            recovered = true;
            break;
          }
        } catch (err) {
          if (err && (err.status === 401 || err.status === 403 || err.status === 410)) {
            break;
          }
          await new Promise((r) => setTimeout(r, 1200 * attempt));
        }
      }
      lkReconnectingManual = false;
      if (!recovered && inCall) {
        toast("Disconnected from LiveKit meeting.", "info");
        leaveRoom(false);
      }
    });

    lkRoom.on(RoomEvent.ParticipantConnected, (participant) => {
      playRoomChime("room_join");
      refreshRemoteLivekitTile(participant);
      if (handRaised) {
        sendSfuBroadcast("keyspace.hand", {
          hand_raised: true,
          sender_name: boot.memberName,
        });
      }
    });

    lkRoom.on(RoomEvent.ParticipantDisconnected, (participant) => {
      const peerId = participant.identity;
      peerStates.delete(peerId);
      for (const [sid, el] of Array.from(lkAudioElements.entries())) {
        if (el.dataset.peerId === peerId) {
          el.remove();
          lkAudioElements.delete(sid);
        }
      }
      removeTile(peerId);
      renderParticipantList();
      playRoomChime("room_leave");
    });

    lkRoom.on(RoomEvent.TrackSubscribed, (track, publication, participant) => {
      if (track.kind === Track.Kind.Audio) {
        const sid = publication.trackSid || `${participant.identity}-${Date.now()}`;
        if (lkAudioElements.has(sid)) {
          lkAudioElements.get(sid).remove();
        }
        const audioEl = track.attach();
        audioEl.className = "hidden";
        audioEl.dataset.peerId = participant.identity;
        document.body.appendChild(audioEl);
        lkAudioElements.set(sid, audioEl);
      } else if (track.kind === Track.Kind.Video && VideoQuality && typeof publication.setVideoQuality === "function") {
        try {
          publication.setVideoQuality(VideoQuality.HIGH);
        } catch (_) {}
      }
      refreshRemoteLivekitTile(participant);
    });

    lkRoom.on(RoomEvent.TrackUnsubscribed, (track, publication, participant) => {
      const sid = publication && publication.trackSid;
      if (sid && lkAudioElements.has(sid)) {
        lkAudioElements.get(sid).remove();
        lkAudioElements.delete(sid);
      }
      track.detach().forEach((el) => {
        if (el.tagName === "AUDIO") el.remove();
        else el.srcObject = null;
      });
      if (participant) refreshRemoteLivekitTile(participant);
    });

    lkRoom.on(RoomEvent.TrackMuted, (pub, participant) => {
      if (!participant) return;
      if (participant.identity === boot.memberId) updateMediaControlsUi();
      else refreshRemoteLivekitTile(participant);
    });

    lkRoom.on(RoomEvent.TrackUnmuted, (pub, participant) => {
      if (!participant) return;
      if (participant.identity === boot.memberId) updateMediaControlsUi();
      else refreshRemoteLivekitTile(participant);
    });

    lkRoom.on(RoomEvent.LocalTrackPublished, () => updateMediaControlsUi());
    lkRoom.on(RoomEvent.LocalTrackUnpublished, () => updateMediaControlsUi());

    lkRoom.on(RoomEvent.DataReceived, (payload, participant) => {
      try {
        const msg = JSON.parse(new TextDecoder().decode(payload));
        const senderId = (participant && participant.identity) || "";
        if (msg && msg.type) {
          handleSfuControlMessage(senderId, msg.type, msg.payload || {});
        }
      } catch (_) {}
    });

    lkRoom.on(RoomEvent.ActiveSpeakersChanged, (speakers) => {
      if (!inCall) return;
      const activeIds = new Set();
      (speakers || []).forEach((sp) => {
        const id = sp.identity === lkRoom.localParticipant.identity ? boot.memberId : sp.identity;
        activeIds.add(id);
        applyTileSpeakLevel(id, Math.max(sp.audioLevel || 0.45, smoothedLevels.get(id) || 0));
      });
    });

    await lkRoom.connect(lkCfg.url, lkCfg.token);
    playRoomChime("room_join");

    if (typeof lkRoom.startAudio === "function") {
      lkRoom.startAudio().catch(() => {});
    }

    try {
      await lkRoom.localParticipant.setMicrophoneEnabled(true);
    } catch (_) {
      toast("Microphone unavailable or blocked; joined as listener.", "info");
    }

    if (mode === "video") {
      try {
        await lkRoom.localParticipant.setCameraEnabled(true);
      } catch (_) {
        toast("Camera unavailable or blocked; joined with audio only.", "info");
      }
    }

    statusBadge.textContent = mode === "audio" ? "In Audio Call" : "In Video Call";
    statusBadge.className = "badge badge-success";
    updateMediaControlsUi();

    // Render participants already in the room prior to connect
    if (lkRoom.remoteParticipants) {
      lkRoom.remoteParticipants.forEach((participant) => {
        refreshRemoteLivekitTile(participant);
      });
    }

    startVoiceMeter();
    startSfuHeartbeat();
  }

  // ---------------------------------------------------------------------------
  // Cloudflare RealtimeKit Helpers (retained as secondary fallback)
  // ---------------------------------------------------------------------------
  function attachRtkVideoElement(tileId, participantObj, videoOn, isScreen) {
    if (!participantObj) return;
    const tile = document.getElementById(`tile-${tileId}`);
    if (!tile) return;
    const videoEl = tile.querySelector("video");
    if (!videoEl) return;

    const prevMode = videoEl.dataset.rtkMode || "";
    const nextMode = isScreen ? "screen" : videoOn ? "camera" : "";

    if (
      prevMode === "screen" &&
      nextMode !== "screen" &&
      typeof participantObj.deregisterScreenshareVideoElement === "function"
    ) {
      try {
        participantObj.deregisterScreenshareVideoElement(videoEl);
      } catch (_) {}
    }
    if (
      prevMode === "camera" &&
      nextMode !== "camera" &&
      typeof participantObj.deregisterVideoElement === "function"
    ) {
      try {
        participantObj.deregisterVideoElement(videoEl);
      } catch (_) {}
    }

    if (
      nextMode === "screen" &&
      prevMode !== "screen" &&
      typeof participantObj.registerScreenshareVideoElement === "function"
    ) {
      participantObj.registerScreenshareVideoElement(videoEl);
    } else if (
      nextMode === "camera" &&
      prevMode !== "camera" &&
      typeof participantObj.registerVideoElement === "function"
    ) {
      participantObj.registerVideoElement(videoEl);
    }
    videoEl.dataset.rtkMode = nextMode;
    if (nextMode && videoEl.paused) {
      videoEl.play().catch(() => {});
    }
  }

  function refreshLocalRtkTile() {
    if (!rtkMeeting) return;
    const self = rtkMeeting.self;
    micEnabled = Boolean(self.audioEnabled);
    camEnabled = Boolean(self.videoEnabled);
    screenSharing = Boolean(self.screenShareEnabled);

    const me = peerStates.get(boot.memberId);
    if (me) {
      me.audio_enabled = micEnabled;
      me.video_enabled = camEnabled;
      me.screen_sharing = screenSharing;
      me.hand_raised = handRaised;
    }
    createOrUpdateTile(
      boot.memberId,
      boot.memberName,
      null,
      micEnabled,
      camEnabled || screenSharing,
      true,
      screenSharing,
      handRaised
    );
    attachRtkVideoElement(boot.memberId, self, camEnabled, screenSharing);
    renderParticipantList();
  }

  function refreshRemoteRtkTile(participant) {
    if (!participant || (rtkMeeting && participant.id === rtkMeeting.self.id)) return;
    const prev = peerStates.get(participant.id) || {};
    const audioOn = Boolean(participant.audioEnabled);
    const videoOn = Boolean(participant.videoEnabled);
    const screenOn = Boolean(participant.screenShareEnabled);
    const isHandRaised = Boolean(prev.hand_raised);

    const state = {
      id: participant.id,
      display_name: participant.name || prev.display_name || "Participant",
      is_host: Boolean(
        participant.isHost || (participant.presetName && participant.presetName.includes("host"))
      ),
      audio_enabled: audioOn,
      video_enabled: videoOn,
      screen_sharing: screenOn,
      hand_raised: isHandRaised,
    };
    peerStates.set(participant.id, state);
    createOrUpdateTile(
      participant.id,
      state.display_name,
      null,
      audioOn,
      videoOn || screenOn,
      false,
      screenOn,
      isHandRaised
    );
    attachRtkVideoElement(participant.id, participant, videoOn, screenOn);
    renderParticipantList();
  }

  async function startRealtimeKitSession(joinRes, mode) {
    const SDK = await ensureRealtimeKitSdk();
    const authToken = joinRes.realtimekit && joinRes.realtimekit.auth_token;
    if (!authToken) {
      throw new Error("Missing Cloudflare RealtimeKit participant token.");
    }

    rtkMeeting = await SDK.init({
      authToken,
      defaults: { audio: true, video: mode === "video" },
    });

    rtkMeeting.self.on("roomJoined", () => {
      if (!inCall) return;
      playRoomChime("room_join");
      statusBadge.textContent = mode === "audio" ? "In Audio Call" : "In Video Call";
      statusBadge.className = "badge badge-success";
      if (rtkMeeting.audio && typeof rtkMeeting.audio.play === "function") {
        rtkMeeting.audio.play().catch(() => {});
      }
      updateMediaControlsUi();
    });
    rtkMeeting.self.on("audioUpdate", () => updateMediaControlsUi());
    rtkMeeting.self.on("videoUpdate", () => updateMediaControlsUi());
    rtkMeeting.self.on("screenShareUpdate", () => updateMediaControlsUi());
    rtkMeeting.self.on("roomLeft", ({ state }) => {
      if (!inCall) return;
      if (["kicked", "ended", "failed", "disconnected"].includes(state)) {
        leaveRoom(false);
      }
    });
    rtkMeeting.participants.joined.on("participantJoined", (p) => {
      playRoomChime("room_join");
      refreshRemoteRtkTile(p);
    });
    rtkMeeting.participants.joined.on("participantLeft", (p) => {
      peerStates.delete(p.id);
      removeTile(p.id);
      renderParticipantList();
      playRoomChime("room_leave");
    });
    rtkMeeting.participants.joined.on("videoUpdate", refreshRemoteRtkTile);
    rtkMeeting.participants.joined.on("audioUpdate", refreshRemoteRtkTile);
    rtkMeeting.participants.joined.on("screenShareUpdate", refreshRemoteRtkTile);
    rtkMeeting.participants.on("broadcastedMessage", ({ type, payload, peerId }) => {
      handleSfuControlMessage(peerId, type, payload);
    });

    await rtkMeeting.join();
    if (rtkMeeting.participants && rtkMeeting.participants.joined) {
      const existing =
        typeof rtkMeeting.participants.joined.toArray === "function"
          ? rtkMeeting.participants.joined.toArray()
          : Array.from(rtkMeeting.participants.joined.values());
      existing.forEach(refreshRemoteRtkTile);
    }
    startVoiceMeter();
    startSfuHeartbeat();
  }

  function updateMediaControlsUi() {
    toggleMicBtn.textContent = micEnabled ? "Mute Mic" : "Unmute Mic";
    toggleCamBtn.textContent = camEnabled ? "Stop Camera" : "Start Camera";
    toggleScreenBtn.textContent = screenSharing ? "Stop Screen Share" : "Share Screen";
    if (toggleHandBtn) {
      toggleHandBtn.textContent = handRaised ? "✋ Lower Hand" : "✋ Raise Hand";
      toggleHandBtn.classList.toggle("btn-hand-active", handRaised);
    }
    hostLockBtn.textContent = isLocked ? "Unlock Room" : "Lock Room";

    if (activeProvider === "livekit" && lkRoom) {
      refreshLocalLivekitTile();
      return;
    }
    if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
      refreshLocalRtkTile();
      return;
    }

    const me = peerStates.get(boot.memberId);
    if (me) {
      me.audio_enabled = micEnabled;
      me.video_enabled = camEnabled;
      me.screen_sharing = screenSharing;
      me.hand_raised = handRaised;
      createOrUpdateTile(
        boot.memberId,
        boot.memberName,
        getActiveLocalDisplayStream(),
        micEnabled,
        camEnabled || screenSharing,
        true,
        screenSharing,
        handRaised
      );
      renderParticipantList();
    }

    if (inCall) {
      sendSignal({
        type: "media.state",
        audio_enabled: micEnabled,
        video_enabled: camEnabled,
        screen_sharing: screenSharing,
        hand_raised: handRaised,
      });
    }
  }

  // ---------------------------------------------------------------------------
  // Legacy WebRTC P2P Mesh Fallback (used only when no SFU env vars are set)
  // ---------------------------------------------------------------------------
  function sendSignal(payload) {
    if (activeProvider !== "webrtc-mesh") return;
    if (inCall && activeRoomId) {
      api(`/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/signal/`, {
        method: "POST",
        body: JSON.stringify(payload),
      }).catch(() => {});
    }
    if (roomWs && roomWs.readyState === WebSocket.OPEN) {
      roomWs.send(JSON.stringify(payload));
    }
  }

  function getOrCreatePeer(peerId, peerName) {
    if (peerConnections.has(peerId)) {
      return peerConnections.get(peerId);
    }

    const pc = new RTCPeerConnection({
      iceServers,
      iceCandidatePoolSize: 4,
    });
    const entry = {
      pc,
      polite: String(boot.memberId) < String(peerId),
      makingOffer: false,
      ignoreOffer: false,
      suppressNegotiation: true,
      iceRestarts: 0,
    };
    peerConnections.set(peerId, entry);

    if (localStream) {
      localStream.getTracks().forEach((track) => pc.addTrack(track, localStream));
    }
    if (screenStream) {
      const screenTrack = screenStream.getVideoTracks()[0];
      if (screenTrack) {
        const sender = pc.getSenders().find((s) => s.track && s.track.kind === "video");
        if (sender) sender.replaceTrack(screenTrack);
        else pc.addTrack(screenTrack, screenStream);
      }
    }
    entry.suppressNegotiation = false;

    pc.onnegotiationneeded = async () => {
      if (entry.suppressNegotiation) return;
      try {
        entry.makingOffer = true;
        await pc.setLocalDescription();
        sendSignal({
          type: "webrtc.offer",
          target_id: peerId,
          sdp: pc.localDescription,
        });
      } catch (_) {
      } finally {
        entry.makingOffer = false;
      }
    };

    pc.onicecandidate = (event) => {
      if (event.candidate) {
        sendSignal({
          type: "webrtc.ice",
          target_id: peerId,
          candidate: event.candidate,
        });
      }
    };

    pc.ontrack = (event) => {
      const remoteStream = event.streams[0] || new MediaStream([event.track]);
      const pState = peerStates.get(peerId) || {
        id: peerId,
        display_name: peerName || "Participant",
        audio_enabled: true,
        video_enabled: true,
        screen_sharing: false,
      };
      pState.stream = remoteStream;
      if (event.track.kind === "video") {
        pState.video_enabled = true;
      }
      peerStates.set(peerId, pState);
      createOrUpdateTile(
        peerId,
        pState.display_name,
        remoteStream,
        pState.audio_enabled,
        pState.video_enabled || pState.screen_sharing,
        false,
        Boolean(pState.screen_sharing),
        Boolean(pState.hand_raised)
      );
    };

    pc.oniceconnectionstatechange = () => {
      if (pc.iceConnectionState === "connected" || pc.iceConnectionState === "completed") {
        entry.iceRestarts = 0;
        statusBadge.textContent = activeCallMode === "audio" ? "In Audio Call" : "In Video Call";
        statusBadge.className = "badge badge-success";
      } else if (pc.iceConnectionState === "failed") {
        if (entry.iceRestarts < MAX_ICE_RESTARTS && typeof pc.restartIce === "function") {
          entry.iceRestarts += 1;
          statusBadge.textContent = "Reconnecting...";
          statusBadge.className = "badge badge-warning";
          pc.restartIce();
        } else {
          statusBadge.textContent = "NAT / Relay Blocked";
          statusBadge.className = "badge badge-danger";
        }
      }
    };

    return entry;
  }

  async function initiateOffer(peer) {
    const entry = getOrCreatePeer(peer.id, peer.display_name);
    if (entry.makingOffer || entry.pc.signalingState !== "stable") return;
    try {
      entry.makingOffer = true;
      await entry.pc.setLocalDescription();
      sendSignal({
        type: "webrtc.offer",
        target_id: peer.id,
        sdp: entry.pc.localDescription,
      });
    } catch (_) {
    } finally {
      entry.makingOffer = false;
    }
  }

  function getActiveLocalDisplayStream() {
    if (screenSharing && screenStream) return screenStream;
    return localStream;
  }

  async function acquireLocalMedia(mode) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast("Camera/mic APIs require HTTPS or localhost.", "error");
      return new MediaStream();
    }
    try {
      return await navigator.mediaDevices.getUserMedia({
        audio: true,
        video: mode === "video" ? { width: { ideal: 1280 }, height: { ideal: 720 } } : false,
      });
    } catch (_) {
      if (mode === "video") {
        try {
          const audioOnly = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
          toast("Camera unavailable or blocked; joined with audio only.", "info");
          return audioOnly;
        } catch (_) {
          toast("Camera and microphone unavailable or blocked; joined as listener.", "info");
          return new MediaStream();
        }
      }
      toast("Microphone unavailable or blocked; joined as listener.", "info");
      return new MediaStream();
    }
  }

  async function handleIncomingSignal(msg) {
    if (!msg || !msg.type || activeProvider !== "webrtc-mesh") return;

    if (msg.type === "room.peer_joined") {
      const peer = msg.peer;
      if (!peer || peer.id === boot.memberId) return;
      const isNewPeer = !peerStates.has(peer.id);
      peerStates.set(peer.id, peer);
      if (isNewPeer) playRoomChime("room_join");
      createOrUpdateTile(
        peer.id,
        peer.display_name,
        null,
        peer.audio_enabled,
        peer.video_enabled,
        false,
        Boolean(peer.screen_sharing),
        Boolean(peer.hand_raised)
      );
      renderParticipantList();
      if (String(boot.memberId) < String(peer.id)) {
        await initiateOffer(peer);
      }
    } else if (msg.type === "room.peer_left") {
      const entry = peerConnections.get(msg.peer_id);
      if (entry) {
        entry.pc.close();
        peerConnections.delete(msg.peer_id);
      }
      const hadPeer = peerStates.delete(msg.peer_id);
      if (hadPeer) playRoomChime("room_leave");
      removeTile(msg.peer_id);
      renderParticipantList();
    } else if (msg.type === "room.peer_state") {
      const peer = msg.peer;
      if (!peer) return;
      const prev = peerStates.get(peer.id) || {};
      const merged = { ...prev, ...peer };
      peerStates.set(peer.id, merged);
      if (merged.id === boot.memberId) {
        createOrUpdateTile(
          merged.id,
          merged.display_name,
          getActiveLocalDisplayStream(),
          merged.audio_enabled,
          merged.video_enabled || merged.screen_sharing,
          true,
          Boolean(merged.screen_sharing),
          Boolean(merged.hand_raised)
        );
      } else {
        createOrUpdateTile(
          merged.id,
          merged.display_name,
          merged.stream || null,
          merged.audio_enabled,
          merged.video_enabled || merged.screen_sharing,
          false,
          Boolean(merged.screen_sharing),
          Boolean(merged.hand_raised)
        );
      }
      renderParticipantList();
    } else if (msg.type === "room.reaction") {
      if (msg.sender_id !== boot.memberId && msg.emoji) {
        spawnFloatingReaction(msg.emoji, msg.sender_name || "Participant");
      }
    } else if (msg.type === "room.chat") {
      if (msg.sender_id !== boot.memberId && msg.text) {
        roomChatMessages.push({
          sender_name: msg.sender_name || "Participant",
          text: msg.text,
        });
        renderRoomChatFeed();
      }
    } else if (msg.type === "webrtc.offer") {
      if (!msg.from_id || msg.from_id === boot.memberId) return;
      const entry = getOrCreatePeer(msg.from_id, msg.from_name);
      const pc = entry.pc;
      const offerCollision = entry.makingOffer || pc.signalingState !== "stable";
      entry.ignoreOffer = !entry.polite && offerCollision;
      if (entry.ignoreOffer) return;
      try {
        await pc.setRemoteDescription(new RTCSessionDescription(msg.sdp));
        await pc.setLocalDescription();
        sendSignal({
          type: "webrtc.answer",
          target_id: msg.from_id,
          sdp: pc.localDescription,
        });
      } catch (_) {}
    } else if (msg.type === "webrtc.answer") {
      const entry = peerConnections.get(msg.from_id);
      if (entry && entry.pc.signalingState === "have-local-offer") {
        await entry.pc.setRemoteDescription(new RTCSessionDescription(msg.sdp)).catch(() => {});
      }
    } else if (msg.type === "webrtc.ice") {
      const entry = peerConnections.get(msg.from_id);
      if (entry && msg.candidate) {
        try {
          await entry.pc.addIceCandidate(new RTCIceCandidate(msg.candidate));
        } catch (_) {}
      }
    } else if (msg.type === "host.command") {
      if (msg.action === "mute_audio") {
        if (localStream) localStream.getAudioTracks().forEach((t) => (t.enabled = false));
        micEnabled = false;
        updateMediaControlsUi();
        toast(`Host ${msg.by} muted your microphone.`, "info");
      } else if (msg.action === "disable_video") {
        if (localStream) localStream.getVideoTracks().forEach((t) => (t.enabled = false));
        camEnabled = false;
        updateMediaControlsUi();
        toast(`Host ${msg.by} turned off your camera.`, "info");
      } else if (msg.action === "kick") {
        toast(`You were removed from the room by ${msg.by}.`, "error");
        leaveRoom(true);
      }
    } else if (msg.type === "room.lock_changed") {
      isLocked = msg.is_locked;
      updateMediaControlsUi();
      toast(isLocked ? "Room locked by host." : "Room unlocked by host.", "info");
    } else if (msg.type === "room.ended") {
      toast(`Meeting ended by ${msg.by}.`, "info");
      leaveRoom(false);
    }
  }

  function startSignalPolling() {
    if (pollTimer) clearInterval(pollTimer);
    let polling = false;
    pollTimer = setInterval(async () => {
      if (!inCall || !activeRoomId || activeProvider !== "webrtc-mesh" || polling) return;
      polling = true;
      try {
        const res = await api(
          `/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/poll/?after_id=${lastSignalId}`
        );
        if (typeof res.last_signal_id === "number") {
          lastSignalId = Math.max(lastSignalId, res.last_signal_id);
        }
        for (const evt of res.events || []) {
          await handleIncomingSignal(evt);
        }
        const activeIds = new Set((res.peers || []).map((p) => p.id));
        for (const peer of res.peers || []) {
          if (peer.id !== boot.memberId && !peerStates.has(peer.id)) {
            peerStates.set(peer.id, peer);
            createOrUpdateTile(
              peer.id,
              peer.display_name,
              null,
              peer.audio_enabled,
              peer.video_enabled,
              false,
              Boolean(peer.screen_sharing)
            );
            renderParticipantList();
            if (String(boot.memberId) < String(peer.id)) {
              await initiateOffer(peer);
            }
          }
        }
        for (const knownId of Array.from(peerStates.keys())) {
          if (knownId !== boot.memberId && !activeIds.has(knownId)) {
            await handleIncomingSignal({ type: "room.peer_left", peer_id: knownId });
          }
        }
      } catch (_) {
      } finally {
        polling = false;
      }
    }, 650);
  }

  previewBtn.addEventListener("click", async () => {
    if (inCall) return;
    if (localStream) {
      localStream.getTracks().forEach((t) => t.stop());
      localStream = null;
      removeTile(boot.memberId);
      previewBtn.textContent = "Test Camera";
      return;
    }
    const mode = modeSelect.value;
    localStream = await acquireLocalMedia(mode);
    const hasVideo = localStream.getVideoTracks().some((t) => t.enabled);
    const hasAudio = localStream.getAudioTracks().some((t) => t.enabled);
    createOrUpdateTile(boot.memberId, boot.memberName, localStream, hasAudio, hasVideo, true, false);
    previewBtn.textContent = "Stop Preview";
  });

  async function joinRoom() {
    if (!activeRoomId) {
      toast("Select or create a room first.", "error");
      return;
    }
    const mode = modeSelect.value;
    activeCallMode = mode;
    joinBtn.disabled = true;

    try {
      const joinRes = await api(
        `/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/join/`,
        {
          method: "POST",
          body: JSON.stringify({
            mode,
            audio_enabled: true,
            video_enabled: mode === "video",
          }),
        }
      );

      activeProvider =
        joinRes.provider === "livekit"
          ? "livekit"
          : joinRes.provider === "cloudflare-realtimekit"
          ? "cloudflare-realtimekit"
          : "webrtc-mesh";
      isHost = joinRes.is_host;
      isLocked = joinRes.is_locked;
      screenSharing = false;
      handRaised = false;
      micEnabled = true;
      camEnabled = mode === "video";

      if (activeProvider === "livekit" || activeProvider === "cloudflare-realtimekit") {
        // Release local preview camera before LiveKit/RealtimeKit acquires media devices
        if (localStream) {
          localStream.getTracks().forEach((t) => t.stop());
          localStream = null;
        }
        inCall = true;
        previewBtn.classList.add("hidden");
        previewBtn.textContent = "Test Camera";
        statusBadge.textContent = "Connecting...";
        statusBadge.className = "badge badge-warning";
        controlsBar.classList.remove("hidden");
        joinBtn.classList.add("hidden");
        hostBox.classList.toggle("hidden", !isHost);

        peerStates.set(boot.memberId, {
          id: boot.memberId,
          display_name: boot.memberName,
          is_host: isHost,
          audio_enabled: micEnabled,
          video_enabled: camEnabled,
          screen_sharing: false,
          hand_raised: false,
        });
        createOrUpdateTile(boot.memberId, boot.memberName, null, micEnabled, camEnabled, true, false, false);
        renderParticipantList();

        try {
          if (activeProvider === "livekit") {
            await startLiveKitSession(joinRes, mode);
          } else {
            await startRealtimeKitSession(joinRes, mode);
          }
        } catch (sfuErr) {
          leaveRoom(true);
          toast(sfuErr.message || "Could not connect to meeting server.", "error");
        }
        return;
      }

      // Legacy WebRTC P2P fallback
      const hasPreviewVideo = localStream && localStream.getVideoTracks().length > 0;
      if (!localStream || (mode === "video" && !hasPreviewVideo)) {
        if (localStream) localStream.getTracks().forEach((t) => t.stop());
        localStream = await acquireLocalMedia(mode);
      }

      micEnabled = localStream.getAudioTracks().some((t) => t.enabled);
      camEnabled = mode === "video" && localStream.getVideoTracks().some((t) => t.enabled);
      if (mode === "audio") {
        localStream.getVideoTracks().forEach((t) => (t.enabled = false));
      }

      iceServers = joinRes.ice_servers || iceServers;
      lastSignalId = joinRes.last_signal_id || 0;

      inCall = true;
      playRoomChime("room_join");
      previewBtn.classList.add("hidden");
      previewBtn.textContent = "Test Camera";
      statusBadge.textContent = mode === "audio" ? "In Audio Call" : "In Video Call";
      statusBadge.className = "badge badge-success";
      controlsBar.classList.remove("hidden");
      joinBtn.classList.add("hidden");
      hostBox.classList.toggle("hidden", !isHost);

      peerStates.set(boot.memberId, {
        id: boot.memberId,
        display_name: boot.memberName,
        is_host: isHost,
        audio_enabled: micEnabled,
        video_enabled: camEnabled,
        screen_sharing: false,
        hand_raised: false,
      });
      createOrUpdateTile(boot.memberId, boot.memberName, localStream, micEnabled, camEnabled, true, false, false);

      for (const peer of joinRes.peers || []) {
        peerStates.set(peer.id, peer);
        createOrUpdateTile(
          peer.id,
          peer.display_name,
          null,
          peer.audio_enabled,
          peer.video_enabled,
          false,
          Boolean(peer.screen_sharing),
          Boolean(peer.hand_raised)
        );
        if (String(boot.memberId) < String(peer.id)) {
          await initiateOffer(peer);
        }
      }
      renderParticipantList();
      startVoiceMeter();
      startSignalPolling();

      try {
        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        const wsUrl = `${proto}//${window.location.host}${joinRes.ws_path}?mode=${encodeURIComponent(mode)}`;
        roomWs = new WebSocket(wsUrl);
        roomWs.onmessage = async (ev) => {
          let msg;
          try {
            msg = JSON.parse(ev.data);
          } catch (_) {
            return;
          }
          if (msg.type === "room.joined") return;
          await handleIncomingSignal(msg);
        };
      } catch (_) {}
    } catch (err) {
      toast(err.message, "error");
    } finally {
      joinBtn.disabled = false;
    }
  }

  function leaveRoom(notifyServer = true) {
    const leavingRoomId = activeRoomId;
    const wasInCall = inCall;
    inCall = false;
    leaveBeaconSent = false;
    lkReconnectingManual = false;
    stopVoiceMeter();
    if (wasInCall) {
      playRoomChime("room_leave");
    }

    if (sfuHeartbeatTimer) {
      clearInterval(sfuHeartbeatTimer);
      sfuHeartbeatTimer = null;
    }

    if (lkRoom) {
      const r = lkRoom;
      lkRoom = null;
      try {
        r.disconnect(true);
      } catch (_) {}
    }
    lkAudioElements.forEach((el) => el.remove());
    lkAudioElements.clear();

    if (rtkMeeting) {
      const m = rtkMeeting;
      rtkMeeting = null;
      try {
        m.leave("left").catch(() => {});
      } catch (_) {}
    }

    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (roomWs) {
      roomWs.close();
      roomWs = null;
    }
    if (notifyServer && leavingRoomId) {
      api(`/api/workspaces/${boot.workspaceId}/rooms/${leavingRoomId}/leave/`, {
        method: "POST",
      }).catch(() => {});
    }
    peerConnections.forEach((entry) => entry.pc.close());
    peerConnections.clear();
    peerStates.clear();
    if (localStream) {
      localStream.getTracks().forEach((t) => t.stop());
      localStream = null;
    }
    if (screenStream) {
      screenStream.getTracks().forEach((t) => t.stop());
      screenStream = null;
    }
    screenSharing = false;
    handRaised = false;
    roomChatMessages = [];
    renderRoomChatFeed();
    videoGrid.innerHTML = "";
    removeTile("__reset");
    controlsBar.classList.add("hidden");
    hostBox.classList.add("hidden");
    joinBtn.classList.remove("hidden");
    previewBtn.classList.remove("hidden");
    previewBtn.textContent = "Test Camera";
    statusBadge.textContent = "Not in call";
    statusBadge.className = "badge";
    renderParticipantList();
  }

  toggleMicBtn.addEventListener("click", async () => {
    if (activeProvider === "livekit" && lkRoom) {
      try {
        await lkRoom.localParticipant.setMicrophoneEnabled(!lkRoom.localParticipant.isMicrophoneEnabled);
        updateMediaControlsUi();
      } catch (err) {
        toast((err && err.message) || "Unable to toggle microphone.", "error");
      }
      return;
    }

    if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
      try {
        if (rtkMeeting.self.audioEnabled) await rtkMeeting.self.disableAudio();
        else await rtkMeeting.self.enableAudio();
        updateMediaControlsUi();
      } catch (err) {
        toast((err && err.message) || "Unable to toggle microphone.", "error");
      }
      return;
    }

    if (!localStream || !localStream.getAudioTracks().length) {
      toast("No microphone track active.", "error");
      return;
    }
    micEnabled = !micEnabled;
    localStream.getAudioTracks().forEach((t) => (t.enabled = micEnabled));
    updateMediaControlsUi();
  });

  toggleCamBtn.addEventListener("click", async () => {
    if (activeProvider === "livekit" && lkRoom) {
      try {
        await lkRoom.localParticipant.setCameraEnabled(!lkRoom.localParticipant.isCameraEnabled);
        updateMediaControlsUi();
      } catch (err) {
        toast((err && err.message) || "Unable to toggle camera.", "error");
      }
      return;
    }

    if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
      try {
        if (rtkMeeting.self.videoEnabled) await rtkMeeting.self.disableVideo();
        else await rtkMeeting.self.enableVideo();
        updateMediaControlsUi();
      } catch (err) {
        toast((err && err.message) || "Unable to toggle camera.", "error");
      }
      return;
    }

    if (!localStream) return;
    const vTracks = localStream.getVideoTracks();
    if (!vTracks.length) {
      try {
        const extra = await navigator.mediaDevices.getUserMedia({
          video: { width: { ideal: 1280 }, height: { ideal: 720 } },
        });
        const track = extra.getVideoTracks()[0];
        localStream.addTrack(track);
        peerConnections.forEach((entry) => entry.pc.addTrack(track, localStream));
        camEnabled = true;
      } catch (_) {
        toast("Camera access unavailable.", "error");
        return;
      }
    } else {
      camEnabled = !camEnabled;
      vTracks.forEach((t) => (t.enabled = camEnabled));
    }
    updateMediaControlsUi();
  });

  if (flipCamBtn) {
    flipCamBtn.addEventListener("click", async () => {
      if (activeProvider === "livekit" && lkRoom && window.LivekitClient) {
        try {
          const devices = await window.LivekitClient.Room.getLocalDevices("videoinput");
          if (!devices || devices.length < 2) {
            toast("No secondary camera available to switch to.", "info");
            return;
          }
          const currentId = lkRoom.getActiveDevice ? lkRoom.getActiveDevice("videoinput") : null;
          const nextFacing = currentFacingMode === "user" ? "environment" : "user";
          const nextDevice =
            devices.find((d) =>
              nextFacing === "environment"
                ? /back|rear|environment/i.test(d.label)
                : /front|user|face/i.test(d.label)
            ) || devices.find((d) => !currentId || d.deviceId !== currentId);
          if (!nextDevice) return;
          if (!lkRoom.localParticipant.isCameraEnabled) {
            await lkRoom.localParticipant.setCameraEnabled(true);
          }
          await lkRoom.switchActiveDevice("videoinput", nextDevice.deviceId);
          currentFacingMode = nextFacing;
          flipCamBtn.textContent = currentFacingMode === "environment" ? "Front Camera" : "Flip Camera";
          updateMediaControlsUi();
          toast(
            currentFacingMode === "environment" ? "Switched to back camera." : "Switched to front camera.",
            "success"
          );
        } catch (_) {
          toast("Could not switch camera device.", "error");
        }
        return;
      }

      if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
        try {
          const devices = await rtkMeeting.self.getVideoDevices();
          if (!devices || devices.length < 2) {
            toast("No secondary camera available to switch to.", "info");
            return;
          }
          const current = rtkMeeting.self.getCurrentDevices && rtkMeeting.self.getCurrentDevices().video;
          const nextFacing = currentFacingMode === "user" ? "environment" : "user";
          const nextDevice =
            devices.find((d) =>
              nextFacing === "environment"
                ? /back|rear|environment/i.test(d.label)
                : /front|user|face/i.test(d.label)
            ) || devices.find((d) => !current || d.deviceId !== current.deviceId);
          if (!nextDevice) return;
          if (!rtkMeeting.self.videoEnabled) await rtkMeeting.self.enableVideo();
          await rtkMeeting.self.setDevice(nextDevice);
          currentFacingMode = nextFacing;
          flipCamBtn.textContent = currentFacingMode === "environment" ? "Front Camera" : "Flip Camera";
          updateMediaControlsUi();
          toast(
            currentFacingMode === "environment" ? "Switched to back camera." : "Switched to front camera.",
            "success"
          );
        } catch (_) {
          toast("Could not switch camera device.", "error");
        }
        return;
      }

      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        toast("Camera switching is unavailable on this browser.", "error");
        return;
      }
      if (!localStream) return;
      const nextFacing = currentFacingMode === "user" ? "environment" : "user";
      const oldTracks = localStream.getVideoTracks();
      const oldDeviceId = oldTracks[0] && oldTracks[0].getSettings ? oldTracks[0].getSettings().deviceId : null;

      oldTracks.forEach((t) => {
        t.stop();
        localStream.removeTrack(t);
      });

      let newStream = null;
      try {
        newStream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { exact: nextFacing }, width: { ideal: 1280 }, height: { ideal: 720 } },
        });
      } catch (_) {
        try {
          const devices = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "videoinput");
          const other = devices.find((d) => d.deviceId && d.deviceId !== oldDeviceId);
          if (other) {
            newStream = await navigator.mediaDevices.getUserMedia({
              video: { deviceId: { exact: other.deviceId }, width: { ideal: 1280 }, height: { ideal: 720 } },
            });
          } else {
            newStream = await navigator.mediaDevices.getUserMedia({
              video: { facingMode: nextFacing, width: { ideal: 1280 }, height: { ideal: 720 } },
            });
          }
        } catch (err) {
          toast("No secondary camera available to switch to.", "error");
          try {
            newStream = await navigator.mediaDevices.getUserMedia({ video: true });
          } catch (_) {
            return;
          }
        }
      }

      const newTrack = newStream.getVideoTracks()[0];
      if (!newTrack) return;
      currentFacingMode = nextFacing;
      camEnabled = true;
      localStream.addTrack(newTrack);

      peerConnections.forEach((entry) => {
        const sender = entry.pc.getSenders().find((s) => s.track && s.track.kind === "video");
        if (sender) sender.replaceTrack(newTrack).catch(() => {});
        else entry.pc.addTrack(newTrack, localStream);
      });

      flipCamBtn.textContent = currentFacingMode === "environment" ? "Front Camera" : "Flip Camera";
      updateMediaControlsUi();
      toast(currentFacingMode === "environment" ? "Switched to back camera." : "Switched to front camera.", "success");
    });
  }

  toggleScreenBtn.addEventListener("click", async () => {
    const canDisplayMedia = Boolean(
      navigator.mediaDevices && typeof navigator.mediaDevices.getDisplayMedia === "function"
    );
    if (!screenSharing && !canDisplayMedia) {
      toast("Screen sharing is not supported on this browser/device (desktop browser required).", "info");
      return;
    }

    if (activeProvider === "livekit" && lkRoom) {
      try {
        await lkRoom.localParticipant.setScreenShareEnabled(!lkRoom.localParticipant.isScreenShareEnabled);
        updateMediaControlsUi();
      } catch (err) {
        const msg =
          err && err.name === "NotAllowedError"
            ? "Screen sharing permission was denied or cancelled."
            : (err && err.message) || "Screen sharing cancelled or blocked.";
        toast(msg, "info");
      }
      return;
    }

    if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
      try {
        if (rtkMeeting.self.screenShareEnabled) await rtkMeeting.self.disableScreenShare();
        else await rtkMeeting.self.enableScreenShare();
        updateMediaControlsUi();
      } catch (err) {
        toast((err && err.message) || "Screen sharing cancelled or blocked.", "info");
      }
      return;
    }

    if (!screenSharing) {
      try {
        screenStream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
        const screenTrack = screenStream.getVideoTracks()[0];
        if (!screenTrack) {
          toast("No screen video track selected.", "error");
          return;
        }
        screenTrack.onended = () => stopScreenShare();
        for (const entry of peerConnections.values()) {
          const sender = entry.pc.getSenders().find((s) => s.track && s.track.kind === "video");
          if (sender) await sender.replaceTrack(screenTrack);
          else entry.pc.addTrack(screenTrack, screenStream);
        }
        screenSharing = true;
        updateMediaControlsUi();
      } catch (err) {
        if (screenStream) {
          screenStream.getTracks().forEach((t) => t.stop());
          screenStream = null;
        }
        const reason =
          err && err.name === "NotAllowedError"
            ? "Screen sharing permission was denied or cancelled."
            : err && err.name === "NotFoundError"
            ? "No screen or window source available to share."
            : (err && err.message) || "Screen sharing cancelled or unavailable.";
        toast(reason, "info");
      }
    } else {
      stopScreenShare();
    }
  });

  function stopScreenShare() {
    if (screenStream) {
      screenStream.getTracks().forEach((t) => t.stop());
      screenStream = null;
    }
    screenSharing = false;
    const camTrack = localStream ? localStream.getVideoTracks()[0] : null;
    if (camTrack) {
      peerConnections.forEach((entry) => {
        const sender = entry.pc.getSenders().find((s) => s.track && s.track.kind === "video");
        if (sender) sender.replaceTrack(camTrack);
      });
    }
    updateMediaControlsUi();
  }

  function selectRoom(roomId) {
    if (!roomId || roomId === activeRoomId) return;
    if (inCall) leaveRoom(true);
    activeRoomId = roomId;
    const r = rooms.find((item) => item.id === activeRoomId);
    if (r) modeSelect.value = r.mode;
    renderRoomsDropdown();
  }

  if (toggleHandBtn) {
    toggleHandBtn.addEventListener("click", () => {
      if (!inCall) return;
      handRaised = !handRaised;
      if (activeProvider !== "webrtc-mesh") {
        sendSfuBroadcast("keyspace.hand", {
          hand_raised: handRaised,
          sender_name: boot.memberName,
        });
      }
      updateMediaControlsUi();
    });
  }

  document.querySelectorAll("[data-room-emoji]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!inCall) return;
      const emoji = btn.dataset.roomEmoji;
      spawnFloatingReaction(emoji, boot.memberName);
      if (activeProvider !== "webrtc-mesh") {
        sendSfuBroadcast("keyspace.reaction", {
          emoji,
          sender_name: boot.memberName,
        });
      } else {
        sendSignal({ type: "room.reaction", emoji });
      }
    });
  });

  if (roomChatForm && roomChatInput) {
    roomChatForm.addEventListener("submit", (e) => {
      e.preventDefault();
      if (!inCall) {
        toast("Join the room first to send call chat messages.", "info");
        return;
      }
      const text = roomChatInput.value.trim();
      if (!text) return;
      roomChatInput.value = "";
      roomChatMessages.push({ sender_name: `${boot.memberName} (You)`, text });
      renderRoomChatFeed();
      if (activeProvider !== "webrtc-mesh") {
        sendSfuBroadcast("keyspace.chat", {
          text,
          sender_name: boot.memberName,
        });
      } else {
        sendSignal({ type: "room.chat", text });
      }
    });
  }

  joinBtn.addEventListener("click", joinRoom);
  document.getElementById("leave-room-btn").addEventListener("click", () => leaveRoom(true));

  roomSelect.addEventListener("change", () => selectRoom(roomSelect.value));
  if (roomPillsEl) {
    roomPillsEl.addEventListener("click", (e) => {
      const pill = e.target.closest("[data-select-room]");
      if (pill) selectRoom(pill.dataset.selectRoom);
    });
  }

  document.getElementById("new-room-btn").addEventListener("click", () => {
    newRoomNameInput.value = `Room ${rooms.length + 1}`;
    newRoomModeSelect.value = modeSelect.value;
    newRoomModal.classList.add("open");
    setTimeout(() => {
      newRoomNameInput.focus();
      newRoomNameInput.select();
    }, 30);
  });
  document.getElementById("close-new-room-modal").addEventListener("click", () => {
    newRoomModal.classList.remove("open");
  });
  document.getElementById("cancel-new-room").addEventListener("click", () => {
    newRoomModal.classList.remove("open");
  });

  newRoomForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = newRoomNameInput.value.trim();
    if (!name) return;
    try {
      const res = await api(`/api/workspaces/${boot.workspaceId}/rooms/`, {
        method: "POST",
        body: JSON.stringify({ room_name: name, mode: newRoomModeSelect.value }),
      });
      newRoomModal.classList.remove("open");
      if (inCall) leaveRoom(true);
      rooms.push(res.room);
      activeRoomId = res.room.id;
      modeSelect.value = res.room.mode;
      renderRoomsDropdown();
      toast(`Created room "${res.room.room_name}".`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.getElementById("room-qr-btn").addEventListener("click", () => {
    const ws = window.KeySpaceApp.state.workspace;
    const qrUrl = `/api/workspaces/${boot.workspaceId}/qr/?target=room&room_id=${encodeURIComponent(activeRoomId)}`;
    const base = ws ? ws.share_url : boot.shareUrl;
    const sep = base.includes("?") ? "&" : "?";
    const roomUrl = `${base}${sep}tab=rooms&room=${encodeURIComponent(activeRoomId)}`;
    window.KeySpaceApp.openQrModal("Room QR Access", qrUrl, roomUrl);
  });

  participantsList.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-host-act]");
    if (!btn || !inCall) return;
    const act = btn.dataset.hostAct;
    const targetId = btn.dataset.target;

    if (activeProvider === "livekit" && lkRoom && window.LivekitClient) {
      const remoteP = Array.from(lkRoom.remoteParticipants.values()).find(
        (rp) => rp.identity === targetId
      );
      if (!remoteP) return;
      let trackSid = "";
      if (act === "mute_audio") {
        const pub = remoteP.getTrackPublication(window.LivekitClient.Track.Source.Microphone);
        trackSid = pub ? pub.trackSid : "";
        if (!trackSid) {
          toast("Participant microphone is already off.", "info");
          return;
        }
      } else if (act === "disable_video") {
        const pub = remoteP.getTrackPublication(window.LivekitClient.Track.Source.Camera);
        trackSid = pub ? pub.trackSid : "";
        if (!trackSid) {
          toast("Participant camera is already off.", "info");
          return;
        }
      }
      try {
        await api(`/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/moderate/`, {
          method: "POST",
          body: JSON.stringify({ action: act, target_id: targetId, track_sid: trackSid }),
        });
        toast(
          act === "kick"
            ? "Participant removed."
            : act === "mute_audio"
            ? "Microphone muted."
            : "Camera turned off.",
          "success"
        );
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (activeProvider === "cloudflare-realtimekit" && rtkMeeting) {
      const target = rtkMeeting.participants.joined.get(targetId);
      if (!target) return;
      try {
        if (act === "mute_audio") await target.disableAudio();
        else if (act === "disable_video") await target.disableVideo();
        else if (act === "kick") await target.kick();
      } catch (err) {
        toast((err && err.message) || "Host permissions required.", "error");
      }
      return;
    }

    sendSignal({
      type: "host.action",
      action: act,
      target_id: targetId,
    });
  });

  hostLockBtn.addEventListener("click", async () => {
    if (!inCall) return;
    if (activeProvider !== "webrtc-mesh") {
      try {
        const res = await api(`/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/`, {
          method: "PATCH",
          body: JSON.stringify({ is_locked: !isLocked }),
        });
        isLocked = res.room.is_locked;
        updateMediaControlsUi();
        sendSfuBroadcast("keyspace.lock", { is_locked: isLocked });
        toast(isLocked ? "Room locked." : "Room unlocked.", "info");
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    sendSignal({
      type: "host.action",
      action: isLocked ? "unlock" : "lock",
    });
  });

  document.getElementById("host-end-btn").addEventListener("click", async () => {
    if (!inCall) return;
    const ok = await confirmModal("End Meeting", "End this meeting for all participants?", true);
    if (!ok) return;
    if (activeProvider === "livekit") {
      sendSfuBroadcast("keyspace.ended", { by: boot.memberName });
      try {
        await api(`/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/moderate/`, {
          method: "POST",
          body: JSON.stringify({ action: "end_room" }),
        });
      } catch (_) {}
      leaveRoom(true);
      return;
    }
    if (activeProvider === "cloudflare-realtimekit") {
      try {
        await api(`/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/`, {
          method: "PATCH",
          body: JSON.stringify({ is_active: false }),
        });
      } catch (_) {}
      sendSfuBroadcast("keyspace.ended", { by: boot.memberName });
      if (rtkMeeting && rtkMeeting.participants) {
        try {
          await rtkMeeting.participants.kickAll();
        } catch (_) {}
      }
      leaveRoom(true);
      return;
    }
    sendSignal({ type: "host.action", action: "end_room" });
    leaveRoom(true);
  });

  let leaveBeaconSent = false;
  function sendRoomUnloadLeaveBeacon() {
    if (!inCall || !activeRoomId || leaveBeaconSent) return;
    leaveBeaconSent = true;
    if (lkRoom) {
      try {
        lkRoom.disconnect(true);
      } catch (_) {}
    }
    const fd = new FormData();
    fd.append("csrfmiddlewaretoken", window.KeySpaceUtils.getCookie("csrftoken"));
    navigator.sendBeacon(`/api/workspaces/${boot.workspaceId}/rooms/${activeRoomId}/leave/`, fd);
  }

  window.addEventListener("pagehide", sendRoomUnloadLeaveBeacon);
  window.addEventListener("beforeunload", sendRoomUnloadLeaveBeacon);

  window.addEventListener("ks:state-loaded", (e) => {
    rooms = e.detail.rooms || [];
    renderRoomsDropdown();
  });

  window.addEventListener("ks:tab-changed", (e) => {
    if (e.detail.tab === "rooms") {
      ensureLivekitSdk().catch(() => {});
    }
  });

  window.addEventListener("ks:ws-message", async (e) => {
    if (e.detail.type === "rooms.changed") {
      const updatedRoom = e.detail.room;
      if (updatedRoom && updatedRoom.id) {
        const idx = rooms.findIndex((r) => r.id === updatedRoom.id);
        if (idx >= 0) {
          rooms[idx] = updatedRoom;
        } else {
          rooms.push(updatedRoom);
        }
        renderRoomsDropdown();
        return;
      }
      try {
        const res = await api(`/api/workspaces/${boot.workspaceId}/rooms/`);
        rooms = res.rooms || [];
        renderRoomsDropdown();
      } catch (_) {}
    }
  });
  window.KeySpaceRooms = {
    isInCall: () => inCall,
  };
})();
