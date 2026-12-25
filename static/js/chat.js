(() => {
  const { api, toast, escapeHtml, promptModal, confirmModal } = window.KeySpaceUtils;
  const boot = window.KEYSPACE_BOOT;

  const channelsListEl = document.getElementById("chat-channels-list");
  const newChannelBtn = document.getElementById("new-chat-channel-btn");
  const deleteChannelBtn = document.getElementById("delete-chat-channel-btn");
  const activeChannelTitleEl = document.getElementById("chat-active-channel-title");
  const headerActivityEl = document.getElementById("chat-header-activity");

  const messagesEl = document.getElementById("chat-messages");
  const countBadge = document.getElementById("chat-count-badge");
  const unreadBadgeDesktop = document.getElementById("chat-unread-badge");
  const unreadBadgeMobile = document.getElementById("chat-unread-badge-mobile");
  const composer = document.getElementById("chat-composer");
  const inputEl = document.getElementById("chat-input");
  const recordBtn = document.getElementById("chat-record-btn");
  const activityEl = document.getElementById("chat-activity-indicator");

  const replyBar = document.getElementById("chat-reply-bar");
  const replySenderEl = document.getElementById("chat-reply-sender");
  const replyPreviewEl = document.getElementById("chat-reply-preview");
  const replyCancelBtn = document.getElementById("chat-reply-cancel");

  const recordingBar = document.getElementById("chat-recording-bar");
  const recTimerEl = document.getElementById("chat-rec-timer");
  const recCancelBtn = document.getElementById("chat-rec-cancel");
  const recSendBtn = document.getElementById("chat-rec-send");

  const REACTION_EMOJIS = ["👍", "❤️", "😂", "😮", "😢", "🙏", "🔥"];

  let channels = [];
  let activeChannelId = "";
  const channelCache = new Map(); // channelId -> { messages, ids, lastCreatedAt, lastUpdatedAt, loaded }
  let unreadCount = 0;
  let replyTo = null;
  let openPickerMsgId = "";
  let pollInFlight = false;
  let lastChannelSyncAt = 0;

  // Live typing/recording state map: member_id -> { display_name, state, channel_id, expiresAt }
  const activeStates = new Map();
  let lastActivitySent = "";
  let lastActivitySentAt = 0;
  let idleTimeout = null;

  // Voice recording state
  let mediaRecorder = null;
  let recStream = null;
  let recChunks = [];
  let recStartMs = 0;
  let recInterval = null;
  let recAction = "send";

  function getBucket(channelId = activeChannelId) {
    if (!channelId) {
      return { messages: [], ids: new Set(), lastCreatedAt: "", lastUpdatedAt: "", loaded: false };
    }
    if (!channelCache.has(channelId)) {
      channelCache.set(channelId, {
        messages: [],
        ids: new Set(),
        lastCreatedAt: "",
        lastUpdatedAt: "",
        loaded: false,
      });
    }
    return channelCache.get(channelId);
  }

  function formatDuration(ms) {
    const totalSec = Math.max(0, Math.round(ms / 1000));
    const m = Math.floor(totalSec / 60);
    const s = totalSec % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function updateUnreadBadges() {
    [unreadBadgeDesktop, unreadBadgeMobile].forEach((b) => {
      if (!b) return;
      b.textContent = String(unreadCount);
      b.classList.toggle("hidden", unreadCount === 0);
    });
  }

  function renderChannels() {
    if (!channelsListEl) return;
    if (!channels.length) {
      channelsListEl.innerHTML = '<div class="hint">Loading...</div>';
      return;
    }
    if (!activeChannelId || !channels.some((c) => c.id === activeChannelId)) {
      activeChannelId = channels[0].id;
    }
    const activeCh = channels.find((c) => c.id === activeChannelId);
    if (activeChannelTitleEl && activeCh) {
      activeChannelTitleEl.textContent = `# ${activeCh.name}`;
    }
    if (deleteChannelBtn) {
      deleteChannelBtn.classList.toggle("hidden", channels.length <= 1);
    }

    channelsListEl.innerHTML = channels
      .map((c) => {
        const hasActivity = Array.from(activeStates.values()).some(
          (info) => info.expiresAt > Date.now() && (!info.channel_id || info.channel_id === c.id)
        );
        return `
          <button class="doc-item ${c.id === activeChannelId ? "active" : ""}" data-chat-channel="${c.id}" type="button">
            <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"># ${escapeHtml(c.name)}</span>
            ${hasActivity ? '<span class="dot-online" title="Active"></span>' : ""}
          </button>`;
      })
      .join("");
  }

  function renderActivityIndicators() {
    const now = Date.now();
    const typingNames = [];
    const recordingNames = [];
    for (const [mid, info] of activeStates.entries()) {
      if (info.expiresAt < now || !info.state) {
        activeStates.delete(mid);
        continue;
      }
      if (info.channel_id && activeChannelId && info.channel_id !== activeChannelId) {
        continue;
      }
      if (info.state === "recording") recordingNames.push(info.display_name);
      else if (info.state === "typing") typingNames.push(info.display_name);
    }

    const parts = [];
    if (recordingNames.length) {
      parts.push(
        `🎙️ ${recordingNames.join(", ")} ${recordingNames.length === 1 ? "is" : "are"} recording an audio...`
      );
    }
    if (typingNames.length) {
      parts.push(
        `✍️ ${typingNames.join(", ")} ${typingNames.length === 1 ? "is" : "are"} typing...`
      );
    }
    const text = parts.join("   •   ");

    if (activityEl) {
      activityEl.textContent = text;
      activityEl.classList.toggle("hidden", !text);
      activityEl.classList.toggle("is-recording", recordingNames.length > 0);
    }
    if (headerActivityEl) {
      headerActivityEl.textContent = text || "Text & voice messages • Saved persistently";
      headerActivityEl.style.color = recordingNames.length ? "#fca5a5" : typingNames.length ? "#6ee7b7" : "";
    }
    syncActivitySweepTimer();
  }

  let activitySweepTimer = null;

  function syncActivitySweepTimer() {
    if (activeStates.size > 0 && !activitySweepTimer) {
      activitySweepTimer = setInterval(renderActivityIndicators, 1000);
    } else if (activeStates.size === 0 && activitySweepTimer) {
      clearInterval(activitySweepTimer);
      activitySweepTimer = null;
    }
  }

  function sendActivityState(state) {
    const now = Date.now();
    if (state === lastActivitySent && state !== "idle" && now - lastActivitySentAt < 1200) {
      return;
    }
    if (state === "idle" && lastActivitySent === "idle") return;
    lastActivitySent = state;
    lastActivitySentAt = now;

    const sentViaWs = window.KeySpaceApp.sendWs({
      type: "chat.activity",
      state: state === "idle" ? "" : state,
      channel_id: activeChannelId || null,
    });
    if (!sentViaWs) {
      api(`/api/workspaces/${boot.workspaceId}/chat/activity/`, {
        method: "POST",
        body: JSON.stringify({ state, channel_id: activeChannelId || null }),
      })
        .then((res) => {
          if (res && Array.isArray(res.activities)) {
            applyServerActivities(res.activities);
          }
        })
        .catch(() => {});
    }
  }

  function handleTypingSignal() {
    sendActivityState("typing");
    clearTimeout(idleTimeout);
    idleTimeout = setTimeout(() => sendActivityState("idle"), 3000);
  }

  function renderReactionsHtml(msg) {
    const reactions = msg.reactions || {};
    const entries = Object.entries(reactions).filter(
      ([, users]) => Array.isArray(users) && users.length > 0
    );
    if (!entries.length) return "";
    const pills = entries
      .map(([emoji, users]) => {
        const reacted = users.includes(boot.memberId);
        return `<button class="chat-reaction-pill ${reacted ? "reacted" : ""}" data-react-msg="${msg.id}" data-react-emoji="${escapeHtml(emoji)}" type="button" title="Toggle reaction"><span>${escapeHtml(emoji)}</span><span>${users.length}</span></button>`;
      })
      .join("");
    return `<div class="chat-reactions">${pills}</div>`;
  }

  function renderPickerHtml(msg) {
    if (openPickerMsgId !== msg.id || msg.pending) return "";
    const options = REACTION_EMOJIS.map(
      (em) =>
        `<button class="chat-react-option" data-react-msg="${msg.id}" data-react-emoji="${em}" type="button">${em}</button>`
    ).join("");
    return `<div class="chat-react-picker">${options}</div>`;
  }

  function renderMessages(scrollToBottom = true) {
    const bucket = getBucket(activeChannelId);
    const list = bucket.messages;
    countBadge.textContent = `${list.length} ${list.length === 1 ? "message" : "messages"}`;

    if (!list.length) {
      messagesEl.innerHTML =
        '<div class="hint" style="text-align:center; margin:auto;">No messages in this chat section yet. Say hello or record a voice note!</div>';
      return;
    }

    const wasNearBottom =
      messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 140;

    messagesEl.innerHTML = list
      .map((m) => {
        const isSelf = m.sender_id === boot.memberId;
        const canDelete = !m.pending && (isSelf || boot.memberRole === "owner");
        const timeStr = new Date(m.created_at).toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
        });

        const quoteHtml = m.reply_to
          ? `<div class="chat-quote">
              <strong>${escapeHtml(m.reply_to.sender_name)}</strong>
              <div>${escapeHtml(m.reply_to.preview)}</div>
            </div>`
          : "";

        const bodyHtml =
          m.msg_type === "audio"
            ? `<div class="chat-voice">
                <audio controls preload="none" src="${escapeHtml(m.audio_url)}"></audio>
                <span class="hint" style="font-size:0.74rem;">Voice note • ${formatDuration(m.audio_duration_ms)}</span>
              </div>`
            : `<div class="chat-text">${escapeHtml(m.text)}</div>`;

        return `
          <div class="chat-row ${isSelf ? "outgoing" : "incoming"}" data-msg-id="${m.id}">
            <div class="chat-bubble" ${m.pending ? 'style="opacity:0.78;"' : ""}>
              ${!isSelf ? `<div class="chat-sender">${escapeHtml(m.sender_name)}</div>` : ""}
              ${quoteHtml}
              ${bodyHtml}
              ${renderReactionsHtml(m)}
              ${renderPickerHtml(m)}
              <div class="chat-meta">
                ${!m.pending ? `<button class="chat-action-btn" data-toggle-picker="${m.id}" type="button" title="React">😊</button>` : ""}
                ${!m.pending ? `<button class="chat-action-btn" data-reply-msg="${m.id}" type="button">Reply</button>` : ""}
                ${canDelete ? `<button class="chat-action-btn" data-delete-msg="${m.id}" type="button">Delete</button>` : ""}
                <span>${m.pending ? "Sending…" : timeStr}</span>
              </div>
            </div>
          </div>`;
      })
      .join("");

    if (scrollToBottom || wasNearBottom) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  }

  function trackTimestamp(bucket, isoStr) {
    if (!isoStr) return;
    if (!bucket.lastUpdatedAt || isoStr > bucket.lastUpdatedAt) {
      bucket.lastUpdatedAt = isoStr;
    }
  }

  function applyReactionUpdate(msgId, reactions, updatedAt, channelId = null) {
    const targets = channelId && channelCache.has(channelId)
      ? [[channelId, channelCache.get(channelId)]]
      : Array.from(channelCache.entries());
    for (const [chId, bucket] of targets) {
      const msg = bucket.messages.find((m) => m.id === msgId);
      if (msg) {
        msg.reactions = reactions || {};
        if (updatedAt) msg.updated_at = updatedAt;
        trackTimestamp(bucket, updatedAt || msg.updated_at);
        if (chId === activeChannelId) renderMessages(false);
        return true;
      }
    }
    return false;
  }

  function appendMessage(msg) {
    if (!msg) return;
    const chId = msg.channel_id || activeChannelId;
    const bucket = getBucket(chId);
    if (bucket.ids.has(msg.id)) return;

    // If our optimistic pending message arrives via WS/poll before the POST response,
    // upgrade that pending bubble in place instead of appending a second copy.
    if (msg.sender_id === boot.memberId && msg.msg_type === "text") {
      const pendingIdx = bucket.messages.findIndex(
        (m) => m.pending && m.sender_id === boot.memberId && m.text === msg.text
      );
      if (pendingIdx >= 0) {
        const tempId = bucket.messages[pendingIdx].id;
        bucket.messages[pendingIdx] = msg;
        bucket.ids.delete(tempId);
        bucket.ids.add(msg.id);
        if (!bucket.lastCreatedAt || msg.created_at > bucket.lastCreatedAt) {
          bucket.lastCreatedAt = msg.created_at;
        }
        trackTimestamp(bucket, msg.updated_at || msg.created_at);
        if (chId === activeChannelId) renderMessages(false);
        return;
      }
    }

    bucket.ids.add(msg.id);
    bucket.messages.push(msg);
    if (!bucket.lastCreatedAt || msg.created_at > bucket.lastCreatedAt) {
      bucket.lastCreatedAt = msg.created_at;
    }
    trackTimestamp(bucket, msg.updated_at || msg.created_at);

    if (msg.sender_id) activeStates.delete(msg.sender_id);
    renderActivityIndicators();

    if (window.KeySpaceApp.state.activeTab !== "chat" && msg.sender_id !== boot.memberId) {
      unreadCount += 1;
      updateUnreadBadges();
    }
    if (chId === activeChannelId) {
      renderMessages(true);
    }
  }

  function applyServerActivities(list) {
    activeStates.clear();
    const expiresAt = Date.now() + 6500;
    for (const item of list || []) {
      if (item.member_id && item.member_id !== boot.memberId && item.state) {
        activeStates.set(item.member_id, {
          display_name: item.display_name,
          state: item.state,
          channel_id: item.channel_id || null,
          expiresAt,
        });
      }
    }
    renderActivityIndicators();
    renderChannels();
  }

  async function loadMessages(incremental = false) {
    if (incremental && pollInFlight) return;
    pollInFlight = true;
    try {
      const bucket = getBucket(activeChannelId);
      const params = new URLSearchParams();
      if (activeChannelId) params.set("channel_id", activeChannelId);
      if (incremental && bucket.loaded && bucket.lastCreatedAt) {
        params.set("after", bucket.lastCreatedAt);
        params.set("reactions_since", bucket.lastUpdatedAt || bucket.lastCreatedAt);
        if (Date.now() - lastChannelSyncAt > 15000) {
          params.set("include_channels", "1");
        }
      } else {
        params.set("include_channels", "1");
      }
      const qs = params.toString();
      const res = await api(`/api/workspaces/${boot.workspaceId}/chat/${qs ? `?${qs}` : ""}`);

      if (res.channels) {
        channels = res.channels;
        lastChannelSyncAt = Date.now();
      }
      lastChatSyncAt = Date.now();
      if (!activeChannelId && res.active_channel_id) {
        activeChannelId = res.active_channel_id;
      }
      if (res.channels || !incremental) renderChannels();
      applyServerActivities(res.activities);

      const targetId = res.active_channel_id || activeChannelId;
      const targetBucket = getBucket(targetId);
      const incoming = res.messages || [];

      if (!incremental || !targetBucket.loaded) {
        targetBucket.loaded = true;
        targetBucket.messages = incoming;
        targetBucket.ids = new Set(incoming.map((m) => m.id));
        if (incoming.length) {
          targetBucket.lastCreatedAt = incoming[incoming.length - 1].created_at;
          incoming.forEach((m) => trackTimestamp(targetBucket, m.updated_at || m.created_at));
        }
        if (targetId === activeChannelId) renderMessages(true);
      } else {
        if (incoming.length) incoming.forEach(appendMessage);
        if (Array.isArray(res.updated_reactions) && res.updated_reactions.length) {
          res.updated_reactions.forEach((upd) => {
            applyReactionUpdate(upd.id, upd.reactions, upd.updated_at, targetId);
          });
        }
      }
    } catch (_) {
    } finally {
      pollInFlight = false;
    }
  }

  function clearReply() {
    replyTo = null;
    replyBar.classList.add("hidden");
  }

  replyCancelBtn.addEventListener("click", clearReply);

  async function sendTextMessage() {
    const text = inputEl.value.trim();
    if (!text) return;

    const targetChannelId = activeChannelId;
    const replySnapshot = replyTo;
    const tempId = `temp-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;

    // Instant optimistic render (< 5ms)
    const bucket = getBucket(targetChannelId);
    const optimisticMsg = {
      id: tempId,
      channel_id: targetChannelId,
      sender_id: boot.memberId,
      sender_name: boot.memberName,
      msg_type: "text",
      text,
      reply_to: replySnapshot
        ? {
            id: replySnapshot.id,
            sender_name: replySnapshot.sender_name,
            preview: replySnapshot.msg_type === "audio" ? "Voice message" : replySnapshot.text.slice(0, 90),
          }
        : null,
      created_at: new Date().toISOString(),
      pending: true,
    };
    bucket.ids.add(tempId);
    bucket.messages.push(optimisticMsg);

    inputEl.value = "";
    inputEl.style.height = "auto";
    clearReply();
    clearTimeout(idleTimeout);
    lastActivitySent = "idle";
    renderMessages(true);
    inputEl.focus();

    try {
      const res = await api(`/api/workspaces/${boot.workspaceId}/chat/`, {
        method: "POST",
        body: JSON.stringify({
          channel_id: targetChannelId,
          text,
          reply_to_id: replySnapshot ? replySnapshot.id : "",
        }),
      });
      const real = res.message;
      const existingIdx = bucket.messages.findIndex((m) => m.id === real.id);
      const pendingIdx = bucket.messages.findIndex((m) => m.id === tempId);
      if (existingIdx >= 0) {
        // Real message was already inserted by WS/poll; remove the temporary placeholder cleanly
        if (pendingIdx >= 0) {
          bucket.messages.splice(pendingIdx, 1);
          bucket.ids.delete(tempId);
        }
      } else if (pendingIdx >= 0) {
        bucket.messages[pendingIdx] = real;
        bucket.ids.delete(tempId);
        bucket.ids.add(real.id);
      } else {
        appendMessage(real);
      }
      bucket.lastCreatedAt = real.created_at;
      trackTimestamp(bucket, real.updated_at || real.created_at);
      if (targetChannelId === activeChannelId) renderMessages(false);
    } catch (err) {
      bucket.messages = bucket.messages.filter((m) => m.id !== tempId);
      bucket.ids.delete(tempId);
      if (targetChannelId === activeChannelId) renderMessages(false);
      toast(err.message, "error");
    }
  }

  composer.addEventListener("submit", (e) => {
    e.preventDefault();
    sendTextMessage();
  });

  inputEl.addEventListener("input", () => {
    inputEl.style.height = "auto";
    inputEl.style.height = `${Math.min(inputEl.scrollHeight, 110)}px`;
    if (inputEl.value.trim()) handleTypingSignal();
    else sendActivityState("idle");
  });

  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendTextMessage();
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey) {
      handleTypingSignal();
    }
  });

  // Create & Switch Chat Sections
  if (newChannelBtn) {
    newChannelBtn.addEventListener("click", async () => {
      const name = await promptModal("New Chat Section", "", "Enter a name (e.g. Design, Ideas, Urgent):");
      if (!name || !name.trim()) return;
      try {
        const res = await api(`/api/workspaces/${boot.workspaceId}/chat/channels/`, {
          method: "POST",
          body: JSON.stringify({ name: name.trim() }),
        });
        channels.push(res.channel);
        activeChannelId = res.channel.id;
        renderChannels();
        await loadMessages(false);
        toast(`Created #${res.channel.name}`, "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  if (deleteChannelBtn) {
    deleteChannelBtn.addEventListener("click", async () => {
      const current = channels.find((c) => c.id === activeChannelId);
      if (!current) return;
      const ok = await confirmModal(
        "Delete Chat Section",
        `Delete "# ${current.name}" and all its messages?`,
        true
      );
      if (!ok) return;
      try {
        await api(`/api/workspaces/${boot.workspaceId}/chat/channels/${current.id}/`, {
          method: "DELETE",
        });
        channelCache.delete(current.id);
        channels = channels.filter((c) => c.id !== current.id);
        activeChannelId = channels[0] ? channels[0].id : "";
        renderChannels();
        await loadMessages(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  if (channelsListEl) {
    channelsListEl.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-chat-channel]");
      if (!btn) return;
      const nextId = btn.dataset.chatChannel;
      if (nextId === activeChannelId) return;
      sendActivityState("idle");
      openPickerMsgId = "";
      activeChannelId = nextId;
      clearReply();
      renderChannels();
      renderActivityIndicators();
      const bucket = getBucket(activeChannelId);
      if (bucket.loaded) {
        renderMessages(true);
        loadMessages(true);
      } else {
        messagesEl.innerHTML = '<div class="hint" style="text-align:center; margin:auto;">Loading messages...</div>';
        loadMessages(false);
      }
    });
  }

  // Voice Note Recording + live recording alert
  function stopRecordingCleanup() {
    if (recInterval) {
      clearInterval(recInterval);
      recInterval = null;
    }
    if (recStream) {
      recStream.getTracks().forEach((t) => t.stop());
      recStream = null;
    }
    sendActivityState("idle");
    recordingBar.classList.add("hidden");
    composer.classList.remove("hidden");
  }

  recordBtn.addEventListener("click", async () => {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
      toast("Voice recording is not supported in this browser.", "error");
      return;
    }
    try {
      recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const preferredMime = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"].find(
        (m) => MediaRecorder.isTypeSupported(m)
      );
      mediaRecorder = preferredMime ? new MediaRecorder(recStream, { mimeType: preferredMime }) : new MediaRecorder(recStream);
      recChunks = [];
      recStartMs = Date.now();
      recAction = "send";
      const targetChannelId = activeChannelId;

      mediaRecorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) recChunks.push(ev.data);
      };

      mediaRecorder.onstop = async () => {
        const durationMs = Date.now() - recStartMs;
        const mimeType = mediaRecorder.mimeType || "audio/webm";
        const blob = new Blob(recChunks, { type: mimeType });
        stopRecordingCleanup();
        if (recAction !== "send" || blob.size === 0) return;

        const fd = new FormData();
        fd.append("audio", blob, "voice-note.webm");
        fd.append("duration_ms", String(durationMs));
        if (targetChannelId) fd.append("channel_id", targetChannelId);
        if (replyTo) fd.append("reply_to_id", replyTo.id);
        try {
          const res = await api(`/api/workspaces/${boot.workspaceId}/chat/`, {
            method: "POST",
            body: fd,
          });
          clearReply();
          appendMessage(res.message);
        } catch (err) {
          toast(err.message, "error");
        }
      };

      mediaRecorder.start(250);
      composer.classList.add("hidden");
      recordingBar.classList.remove("hidden");
      recTimerEl.textContent = "0:00";
      sendActivityState("recording");
      recInterval = setInterval(() => {
        recTimerEl.textContent = formatDuration(Date.now() - recStartMs);
        sendActivityState("recording");
      }, 300);
    } catch (_) {
      stopRecordingCleanup();
      toast("Microphone permission is needed to record voice notes.", "error");
    }
  });

  recCancelBtn.addEventListener("click", () => {
    recAction = "cancel";
    if (mediaRecorder && mediaRecorder.state !== "inactive") {
      mediaRecorder.stop();
    } else {
      stopRecordingCleanup();
    }
  });

  recSendBtn.addEventListener("click", () => {
    recAction = "send";
    if (mediaRecorder && mediaRecorder.state !== "inactive") {
      mediaRecorder.stop();
    }
  });

  async function toggleReaction(msgId, emoji) {
    const bucket = getBucket(activeChannelId);
    const msg = bucket.messages.find((m) => m.id === msgId);
    if (!msg || msg.pending) return;

    const prevReactions = JSON.parse(JSON.stringify(msg.reactions || {}));
    const nextReactions = JSON.parse(JSON.stringify(prevReactions));
    const currentUsers = Array.isArray(nextReactions[emoji]) ? [...nextReactions[emoji]] : [];
    const idx = currentUsers.indexOf(boot.memberId);
    if (idx >= 0) {
      currentUsers.splice(idx, 1);
    } else {
      currentUsers.push(boot.memberId);
    }
    if (currentUsers.length) nextReactions[emoji] = currentUsers;
    else delete nextReactions[emoji];

    msg.reactions = nextReactions;
    openPickerMsgId = "";
    renderMessages(false);

    try {
      const res = await api(`/api/workspaces/${boot.workspaceId}/chat/${msgId}/react/`, {
        method: "POST",
        body: JSON.stringify({ emoji }),
      });
      if (res && res.message) {
        applyReactionUpdate(msgId, res.message.reactions, res.message.updated_at, res.message.channel_id);
      }
    } catch (err) {
      msg.reactions = prevReactions;
      renderMessages(false);
      toast(err.message, "error");
    }
  }

  messagesEl.addEventListener("click", async (e) => {
    const togglePickerBtn = e.target.closest("[data-toggle-picker]");
    if (togglePickerBtn) {
      const targetId = togglePickerBtn.dataset.togglePicker;
      openPickerMsgId = openPickerMsgId === targetId ? "" : targetId;
      renderMessages(false);
      return;
    }

    const reactBtn = e.target.closest("[data-react-msg]");
    if (reactBtn) {
      await toggleReaction(reactBtn.dataset.reactMsg, reactBtn.dataset.reactEmoji);
      return;
    }

    if (openPickerMsgId && !e.target.closest(".chat-react-picker")) {
      openPickerMsgId = "";
      renderMessages(false);
    }

    const replyBtn = e.target.closest("[data-reply-msg]");
    if (replyBtn) {
      const bucket = getBucket(activeChannelId);
      const target = bucket.messages.find((m) => m.id === replyBtn.dataset.replyMsg);
      if (target) {
        replyTo = target;
        replySenderEl.textContent = `Replying to ${target.sender_name}`;
        replyPreviewEl.textContent = target.msg_type === "audio" ? "Voice message" : target.text;
        replyBar.classList.remove("hidden");
        inputEl.focus();
      }
      return;
    }

    const delBtn = e.target.closest("[data-delete-msg]");
    if (delBtn) {
      const ok = await confirmModal("Delete Message", "Delete this message for everyone?", true);
      if (!ok) return;
      const msgId = delBtn.dataset.deleteMsg;
      try {
        await api(`/api/workspaces/${boot.workspaceId}/chat/${msgId}/`, { method: "DELETE" });
        const bucket = getBucket(activeChannelId);
        bucket.messages = bucket.messages.filter((m) => m.id !== msgId);
        bucket.ids.delete(msgId);
        renderMessages(false);
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  let lastChatSyncAt = 0;

  window.addEventListener("ks:tab-changed", (e) => {
    if (e.detail.tab === "chat") {
      unreadCount = 0;
      updateUnreadBadges();
      const bucket = getBucket(activeChannelId);
      const ws = window.KeySpaceApp.state.ws;
      const wsOpen = ws && ws.readyState === WebSocket.OPEN;
      if (bucket.loaded && (wsOpen || Date.now() - lastChatSyncAt < 8000)) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
        return;
      }
      loadMessages(bucket.loaded).then(() => {
        messagesEl.scrollTop = messagesEl.scrollHeight;
      });
    }
  });

  window.addEventListener("ks:state-loaded", () => {
    if (!getBucket(activeChannelId).loaded) {
      loadMessages(false);
    }
  });

  window.addEventListener("ks:ws-message", (e) => {
    const msg = e.detail;
    if (msg.type === "chat.message" && msg.message) {
      appendMessage(msg.message);
    } else if (msg.type === "chat.reaction" && msg.message_id) {
      applyReactionUpdate(msg.message_id, msg.reactions, msg.updated_at, msg.channel_id);
    } else if (msg.type === "chat.deleted" && msg.message_id) {
      for (const bucket of channelCache.values()) {
        bucket.messages = bucket.messages.filter((m) => m.id !== msg.message_id);
        bucket.ids.delete(msg.message_id);
      }
      renderMessages(false);
    } else if (msg.type === "chat.channels_changed") {
      loadMessages(false);
    } else if (msg.type === "chat.activity" && msg.member_id !== boot.memberId) {
      if (msg.state) {
        activeStates.set(msg.member_id, {
          display_name: msg.display_name,
          state: msg.state,
          channel_id: msg.channel_id || null,
          expiresAt: Date.now() + 6500,
        });
      } else {
        activeStates.delete(msg.member_id);
      }
      renderActivityIndicators();
      renderChannels();
    }
  });

  // Incremental fallback poll ONLY when Key Chat is visible and WebSocket is not active
  setInterval(() => {
    const appState = window.KeySpaceApp.state;
    const ws = appState.ws;
    if (
      document.visibilityState === "visible" &&
      !appState.wsPausedIdle &&
      appState.activeTab === "chat" &&
      (!ws || (ws.readyState !== WebSocket.OPEN && ws.readyState !== WebSocket.CONNECTING))
    ) {
      loadMessages(true);
    }
  }, 4000);
})();
