(() => {
  const { api, toast, escapeHtml, confirmModal } = window.KeySpaceUtils;
  const boot = window.KEYSPACE_BOOT;

  const state = {
    workspace: null,
    currentMember: null,
    members: [],
    documents: [],
    rooms: [],
    invitations: [],
    activityLogs: [],
    ws: null,
    reconnectDelay: 1000,
    activeTab: boot.initialTab || "text",
    wsPausedIdle: false,
    etag: null,
  };

  window.KeySpaceApp = {
    state,
    sendWs(payload) {
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify(payload));
        return true;
      }
      return false;
    },
    switchTab(tab) {
      if (!["text", "chat", "rooms", "files"].includes(tab)) tab = "text";
      state.activeTab = tab;
      document.querySelectorAll(".ws-tab[data-tab]").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.tab === tab);
      });
      document.querySelectorAll(".module-panel").forEach((panel) => {
        panel.classList.toggle("active", panel.id === `panel-${tab}`);
      });
      window.dispatchEvent(new CustomEvent("ks:tab-changed", { detail: { tab } }));
    },
    openQrModal(title, qrUrl, shareUrl) {
      document.getElementById("share-modal-title").textContent = title;
      document.getElementById("share-qr-img").src = `${qrUrl}${qrUrl.includes("?") ? "&" : "?"}t=${Date.now()}`;
      document.getElementById("share-url-input").value = shareUrl;
      document.getElementById("download-qr-link").href = `${qrUrl}${qrUrl.includes("?") ? "&" : "?"}download=1`;
      document.getElementById("share-modal").classList.add("open");
    },
    async refreshWorkspace(isPoll = false) {
      const url = isPoll
        ? `/api/workspaces/${boot.workspaceId}/?compact=1`
        : `/api/workspaces/${boot.workspaceId}/`;
      const headers = {};
      if (isPoll && state.etag) {
        headers["If-None-Match"] = state.etag;
      }
      const data = await api(url, { headers });
      if (data && data.notModified) {
        return null;
      }
      if (data && data._etag) {
        state.etag = data._etag;
      }
      state.workspace = data.workspace;
      state.currentMember = data.current_member;
      state.members = data.members;
      if (isPoll && Array.isArray(data.documents) && state.documents.length) {
        const prevById = new Map(state.documents.map((d) => [d.id, d]));
        state.documents = data.documents.map((d) => {
          if (typeof d.content === "string") return d;
          const prev = prevById.get(d.id);
          return prev && prev.version === d.version ? { ...d, content: prev.content } : d;
        });
      } else {
        state.documents = data.documents;
      }
      state.rooms = data.rooms;
      if (!isPoll || Array.isArray(data.invitations)) {
        state.invitations = data.invitations || [];
      }
      if (!isPoll || Array.isArray(data.activity_logs)) {
        state.activityLogs = data.activity_logs || [];
      }
      renderHeader();
      renderManagementModal();
      window.dispatchEvent(
        new CustomEvent("ks:state-loaded", {
          detail: { ...data, documents: state.documents, isPoll },
        })
      );
      return data;
    },
  };

  function renderHeader() {
    if (!state.workspace) return;
    document.getElementById("ws-mode-badge").textContent =
      state.workspace.access_mode === "controlled" ? "Controlled Mode" : "Open Mode";
    const online = state.members.filter((m) => m.is_online && m.status === "approved");
    renderPresence(online);
  }

  // Presence join / leave notification chimes (Web Audio API, no external assets)
  let presenceAudioCtx = null;
  let presenceInitialized = false;
  let knownOnlineIds = new Set();
  const lastSoundAt = { join: 0, leave: 0, room_join: 0, room_leave: 0 };

  function ensurePresenceAudioCtx() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;
    if (!presenceAudioCtx) {
      presenceAudioCtx = new AudioCtx();
    }
    if (presenceAudioCtx.state === "suspended") {
      presenceAudioCtx.resume().catch(() => {});
    }
    return presenceAudioCtx;
  }

  ["pointerdown", "keydown", "touchstart"].forEach((evName) => {
    window.addEventListener(evName, ensurePresenceAudioCtx, { passive: true, once: true });
  });

  function _emitChimeNotes(ctx, kind) {
    try {
      const start = ctx.currentTime + 0.01;
      const presets = {
        join: [
          { freq: 523.25, delay: 0.0, dur: 0.14, gain: 0.065 },
          { freq: 659.25, delay: 0.08, dur: 0.16, gain: 0.07 },
          { freq: 783.99, delay: 0.16, dur: 0.22, gain: 0.06 },
        ],
        leave: [
          { freq: 659.25, delay: 0.0, dur: 0.14, gain: 0.06 },
          { freq: 493.88, delay: 0.11, dur: 0.22, gain: 0.06 },
        ],
        room_join: [
          { freq: 659.25, delay: 0.0, dur: 0.13, gain: 0.07 },
          { freq: 987.77, delay: 0.08, dur: 0.22, gain: 0.075 },
        ],
        room_leave: [
          { freq: 783.99, delay: 0.0, dur: 0.13, gain: 0.065 },
          { freq: 587.33, delay: 0.1, dur: 0.22, gain: 0.065 },
        ],
      };
      const notes = presets[kind] || presets.join;

      notes.forEach(({ freq, delay, dur, gain }) => {
        const osc = ctx.createOscillator();
        const amp = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, start + delay);
        amp.gain.setValueAtTime(0.0001, start + delay);
        amp.gain.exponentialRampToValueAtTime(gain, start + delay + 0.015);
        amp.gain.exponentialRampToValueAtTime(0.0001, start + delay + dur);
        osc.connect(amp);
        amp.connect(ctx.destination);
        osc.start(start + delay);
        osc.stop(start + delay + dur + 0.02);
      });
    } catch (_) {}
  }

  function playPresenceChime(kind) {
    const nowMs = Date.now();
    if (nowMs - (lastSoundAt[kind] || 0) < 400) return;
    lastSoundAt[kind] = nowMs;

    const ctx = ensurePresenceAudioCtx();
    if (!ctx) return;
    if (ctx.state === "running") {
      _emitChimeNotes(ctx, kind);
    } else if (ctx.state === "suspended" && typeof ctx.resume === "function") {
      ctx.resume()
        .then(() => {
          if (ctx.state === "running") _emitChimeNotes(ctx, kind);
        })
        .catch(() => {});
    }
  }

  window.KeySpaceApp.playChime = playPresenceChime;

  function renderPresence(onlineList) {
    const nextIds = new Set(
      (onlineList || []).map((m) => String(m.id || "")).filter(Boolean)
    );
    if (presenceInitialized) {
      let someoneJoined = false;
      let someoneLeft = false;
      for (const id of nextIds) {
        if (id !== boot.memberId && !knownOnlineIds.has(id)) {
          someoneJoined = true;
          break;
        }
      }
      for (const id of knownOnlineIds) {
        if (id !== boot.memberId && !nextIds.has(id)) {
          someoneLeft = true;
          break;
        }
      }
      if (someoneJoined) playPresenceChime("join");
      else if (someoneLeft) playPresenceChime("leave");
    } else if (nextIds.size > 0) {
      presenceInitialized = true;
    }
    knownOnlineIds = nextIds;

    const pillsEl = document.getElementById("presence-pills");
    const sidebarEl = document.getElementById("editor-participants");
    pillsEl.innerHTML = "";
    if (sidebarEl) sidebarEl.innerHTML = "";

    const list = onlineList.length
      ? onlineList
      : [{ id: boot.memberId, display_name: boot.memberName, role: boot.memberRole }];

    list.forEach((m) => {
      const pill = document.createElement("span");
      pill.className = "presence-pill";
      pill.innerHTML = `<span class="dot-online"></span>${escapeHtml(m.display_name)}`;
      pillsEl.appendChild(pill);

      if (sidebarEl) {
        const row = document.createElement("div");
        row.style.cssText = "display:flex;align-items:center;justify-content:space-between;font-size:0.84rem;";
        row.innerHTML = `<span><span class="dot-online" style="display:inline-block;margin-right:6px;"></span>${escapeHtml(m.display_name)}</span><span class="hint">${escapeHtml(m.role)}</span>`;
        sidebarEl.appendChild(row);
      }
    });
  }

  const HIDDEN_WS_GRACE_MS = 20000;
  const IDLE_WS_TIMEOUT_MS = 10 * 60 * 1000;

  let wsFailures = 0;
  let wsHasConnectedOnce = false;
  let wsReconnectTimer = null;
  let wsPingTimer = null;
  let wsHiddenPauseTimer = null;
  let lastUserActivityAt = Date.now();
  let wsRevoked = false;

  function isActiveCallInProgress() {
    return Boolean(window.KeySpaceRooms && typeof window.KeySpaceRooms.isInCall === "function" && window.KeySpaceRooms.isInCall());
  }

  function pauseWsForIdle(reasonLabel = "Paused (Idle)") {
    if (wsRevoked || isActiveCallInProgress()) return;
    state.wsPausedIdle = true;
    if (wsReconnectTimer) {
      clearTimeout(wsReconnectTimer);
      wsReconnectTimer = null;
    }
    if (wsPingTimer) {
      clearInterval(wsPingTimer);
      wsPingTimer = null;
    }
    const badge = document.getElementById("ws-conn-badge");
    if (state.ws) {
      const sock = state.ws;
      state.ws = null;
      try {
        sock.close(1000, "idle");
      } catch (_) {}
    }
    if (badge) {
      badge.textContent = reasonLabel;
      badge.className = "badge";
    }
  }

  function resumeWsFromIdle(forceRefresh = false) {
    lastUserActivityAt = Date.now();
    if (wsHiddenPauseTimer) {
      clearTimeout(wsHiddenPauseTimer);
      wsHiddenPauseTimer = null;
    }
    if (wsRevoked) return;
    const wasPaused = state.wsPausedIdle;
    state.wsPausedIdle = false;
    if (!state.ws || (state.ws.readyState !== WebSocket.OPEN && state.ws.readyState !== WebSocket.CONNECTING)) {
      state.reconnectDelay = 1000;
      connectWorkspaceWs();
      if (wasPaused || forceRefresh) {
        window.KeySpaceApp.refreshWorkspace(true).catch(() => {});
      }
    }
  }

  function scheduleWsReconnect(delayMs) {
    if (wsRevoked || state.wsPausedIdle || wsReconnectTimer) return;
    const jitter = Math.round(Math.random() * 600);
    wsReconnectTimer = setTimeout(() => {
      wsReconnectTimer = null;
      connectWorkspaceWs();
    }, delayMs + jitter);
  }

  function connectWorkspaceWs() {
    if (wsRevoked || state.wsPausedIdle) return;
    if (document.visibilityState === "hidden" && !isActiveCallInProgress()) return;
    if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    if (wsReconnectTimer) {
      clearTimeout(wsReconnectTimer);
      wsReconnectTimer = null;
    }
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}/ws/workspace/${boot.workspaceId}/`;
    const badge = document.getElementById("ws-conn-badge");
    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onopen = () => {
      const isReconnect = wsHasConnectedOnce;
      wsHasConnectedOnce = true;
      wsFailures = 0;
      state.reconnectDelay = 1000;
      badge.textContent = "Live";
      badge.className = "badge badge-success";

      if (wsPingTimer) clearInterval(wsPingTimer);
      wsPingTimer = setInterval(() => {
        if (state.ws === ws && ws.readyState === WebSocket.OPEN) {
          if (document.visibilityState === "hidden" && !isActiveCallInProgress()) return;
          if (!isActiveCallInProgress() && Date.now() - lastUserActivityAt >= IDLE_WS_TIMEOUT_MS) {
            pauseWsForIdle("Idle (Click to sync)");
            return;
          }
          try {
            ws.send(JSON.stringify({ type: "ping" }));
          } catch (_) {}
        }
      }, 45000);

      if (isReconnect) {
        window.KeySpaceApp.refreshWorkspace(true).catch(() => {});
      }
    };

    ws.onclose = (ev) => {
      if (wsPingTimer) {
        clearInterval(wsPingTimer);
        wsPingTimer = null;
      }
      if (state.ws === ws) state.ws = null;
      if (state.wsPausedIdle) return;
      if (ev.code === 4403 || wsRevoked) {
        wsRevoked = true;
        badge.textContent = "Unauthorized";
        badge.className = "badge badge-danger";
        return;
      }
      wsFailures += 1;
      if (wsFailures >= 3) {
        badge.textContent = "Polling Sync";
        badge.className = "badge badge-success";
        scheduleWsReconnect(45000);
        return;
      }
      badge.textContent = "Reconnecting...";
      badge.className = "badge badge-warning";
      state.reconnectDelay = Math.min(state.reconnectDelay * 2, 15000);
      scheduleWsReconnect(state.reconnectDelay);
    };

    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (_) {
        return;
      }
      if (msg.type === "pong") return;
      if (msg.type === "presence.update") {
        renderPresence(msg.online_members || []);
      } else if (msg.type === "member.revoked" && msg.member_id === boot.memberId) {
        wsRevoked = true;
        toast("Your access to this workspace was revoked.", "error");
        setTimeout(() => (window.location.href = "/"), 1200);
        return;
      } else if (msg.type === "workspace.deleted") {
        wsRevoked = true;
        toast("This workspace was deleted by the owner.", "error");
        setTimeout(() => (window.location.href = "/"), 1200);
        return;
      } else if (msg.type === "members.changed" || msg.type === "workspace.updated") {
        window.KeySpaceApp.refreshWorkspace().catch(() => {});
      }
      window.dispatchEvent(new CustomEvent("ks:ws-message", { detail: msg }));
    };
  }

  window.addEventListener("online", () => {
    if (!wsRevoked) {
      resumeWsFromIdle(true);
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      resumeWsFromIdle(false);
    } else if (!isActiveCallInProgress()) {
      if (wsHiddenPauseTimer) clearTimeout(wsHiddenPauseTimer);
      wsHiddenPauseTimer = setTimeout(() => {
        wsHiddenPauseTimer = null;
        if (document.visibilityState === "hidden" && !isActiveCallInProgress()) {
          pauseWsForIdle("Paused (Tab)");
        }
      }, HIDDEN_WS_GRACE_MS);
    }
  });

  ["pointerdown", "keydown", "input", "focus", "scroll"].forEach((evName) => {
    window.addEventListener(
      evName,
      () => {
        if (state.wsPausedIdle && document.visibilityState === "visible") {
          resumeWsFromIdle(false);
        } else {
          lastUserActivityAt = Date.now();
        }
      },
      { passive: true }
    );
  });

  function renderManagementModal() {
    const isOwner = state.currentMember && state.currentMember.role === "owner";

    // Members
    const pendingWrap = document.getElementById("pending-members-section");
    const pendingList = document.getElementById("pending-members-list");
    const approvedList = document.getElementById("approved-members-list");
    const pending = state.members.filter((m) => m.status === "pending");
    const approved = state.members.filter((m) => m.status === "approved");

    if (isOwner && pending.length > 0) {
      pendingWrap.classList.remove("hidden");
      pendingList.innerHTML = pending
        .map(
          (m) => `
          <div class="participant-row">
            <span><strong>${escapeHtml(m.display_name)}</strong> <span class="badge badge-warning">Pending</span></span>
            <div style="display:flex; gap:6px;">
              <button class="btn btn-sm btn-success" data-member-act="approve" data-member-id="${m.id}" type="button">Approve</button>
              <button class="btn btn-sm btn-danger" data-member-act="reject" data-member-id="${m.id}" type="button">Decline</button>
            </div>
          </div>`
        )
        .join("");
    } else {
      pendingWrap.classList.add("hidden");
      pendingList.innerHTML = "";
    }

    approvedList.innerHTML = approved
      .map((m) => {
        const isSelf = state.currentMember && m.id === state.currentMember.id;
        const controls =
          isOwner && !isSelf
            ? `<div style="display:flex; gap:6px;">
                <select class="select" data-member-role="${m.id}" style="width:auto; padding:4px 8px; font-size:0.8rem;">
                  <option value="member" ${m.role === "member" ? "selected" : ""}>Member</option>
                  <option value="guest" ${m.role === "guest" ? "selected" : ""}>Guest</option>
                  <option value="owner" ${m.role === "owner" ? "selected" : ""}>Owner</option>
                </select>
                <button class="btn btn-sm btn-danger" data-member-act="remove" data-member-id="${m.id}" type="button">Remove</button>
              </div>`
            : `<span class="badge">${escapeHtml(m.role)}</span>`;
        return `
          <div class="participant-row">
            <span>${m.is_online ? '<span class="dot-online" style="display:inline-block;margin-right:6px;"></span>' : ""}${escapeHtml(m.display_name)} ${isSelf ? "(You)" : ""}</span>
            ${controls}
          </div>`;
      })
      .join("");

    // Invites
    document.getElementById("owner-invites-box").classList.toggle("hidden", !isOwner);
    document.getElementById("non-owner-invites-note").classList.toggle("hidden", isOwner);
    const invList = document.getElementById("invites-list");
    invList.innerHTML = (state.invitations || [])
      .map(
        (inv) => `
        <div class="participant-row" style="flex-wrap:wrap;">
          <div>
            <strong>${escapeHtml(inv.label || "Invite Link")}</strong>
            <span class="badge">${escapeHtml(inv.role)}</span>
            <span class="hint">${inv.uses_count}/${inv.max_uses} uses ${inv.is_valid ? "" : "• Inactive"}</span>
          </div>
          <div style="display:flex; gap:6px;">
            <button class="btn btn-sm" data-copy-invite="${escapeHtml(inv.invite_url)}" type="button">Copy URL</button>
            ${inv.is_valid ? `<button class="btn btn-sm btn-danger" data-revoke-invite="${inv.id}" type="button">Revoke</button>` : ""}
          </div>
        </div>`
      )
      .join("") || '<div class="hint">No invite links created yet.</div>';

    // Settings
    if (state.workspace) {
      document.getElementById("setting-title").value = state.workspace.title || "";
      document.getElementById("setting-mode").value = state.workspace.access_mode;
      document.getElementById("setting-quota").value = Math.round(
        state.workspace.storage_quota_bytes / (1024 * 1024)
      );
    }
    ["setting-title", "setting-mode", "setting-password", "setting-remove-password", "setting-quota", "save-settings-btn"].forEach(
      (id) => {
        const el = document.getElementById(id);
        if (el) el.disabled = !isOwner;
      }
    );
    document.getElementById("delete-ws-btn").classList.toggle("hidden", !isOwner);

    // Activity Log
    document.getElementById("activity-list").innerHTML = (state.activityLogs || [])
      .map(
        (log) => `
        <div class="participant-row">
          <span>${escapeHtml(log.summary)}</span>
          <span class="hint">${new Date(log.created_at).toLocaleTimeString()}</span>
        </div>`
      )
      .join("") || '<div class="hint">No recent activity.</div>';
  }

  // Event wiring
  document.querySelectorAll(".ws-tab[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => window.KeySpaceApp.switchTab(btn.dataset.tab));
  });

  document.getElementById("open-share-btn").addEventListener("click", () => {
    const ws = state.workspace;
    window.KeySpaceApp.openQrModal(
      "Share Workspace",
      ws ? ws.qr_url : `/api/workspaces/${boot.workspaceId}/qr/`,
      ws ? ws.share_url : boot.shareUrl
    );
  });
  document.getElementById("close-share-modal").addEventListener("click", () => {
    document.getElementById("share-modal").classList.remove("open");
  });
  document.getElementById("copy-share-url-btn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(document.getElementById("share-url-input").value);
      toast("Link copied to clipboard!", "success");
    } catch (_) {
      toast("Copy the link from the field.", "info");
    }
  });

  document.getElementById("open-manage-btn").addEventListener("click", () => {
    window.KeySpaceApp.refreshWorkspace().catch(() => {});
    document.getElementById("manage-modal").classList.add("open");
  });
  document.getElementById("close-manage-modal").addEventListener("click", () => {
    document.getElementById("manage-modal").classList.remove("open");
  });

  document.querySelectorAll("[data-mtab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-mtab]").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".mtab-panel").forEach((p) => {
        p.classList.toggle("hidden", p.id !== `mtab-${btn.dataset.mtab}`);
      });
    });
  });

  document.getElementById("manage-modal").addEventListener("click", async (e) => {
    const actBtn = e.target.closest("[data-member-act]");
    if (actBtn) {
      try {
        await api(`/api/workspaces/${boot.workspaceId}/members/${actBtn.dataset.memberId}/action/`, {
          method: "POST",
          body: JSON.stringify({ action: actBtn.dataset.memberAct }),
        });
        toast("Member updated.", "success");
        await window.KeySpaceApp.refreshWorkspace();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    const copyBtn = e.target.closest("[data-copy-invite]");
    if (copyBtn) {
      try {
        await navigator.clipboard.writeText(copyBtn.dataset.copyInvite);
        toast("Invite link copied!", "success");
      } catch (_) {}
      return;
    }

    const revokeBtn = e.target.closest("[data-revoke-invite]");
    if (revokeBtn) {
      try {
        await api(`/api/workspaces/${boot.workspaceId}/invitations/${revokeBtn.dataset.revokeInvite}/`, {
          method: "DELETE",
        });
        toast("Invitation revoked.", "success");
        await window.KeySpaceApp.refreshWorkspace();
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  document.getElementById("manage-modal").addEventListener("change", async (e) => {
    const roleSelect = e.target.closest("[data-member-role]");
    if (roleSelect) {
      try {
        await api(`/api/workspaces/${boot.workspaceId}/members/${roleSelect.dataset.memberRole}/action/`, {
          method: "POST",
          body: JSON.stringify({ action: "set_role", role: roleSelect.value }),
        });
        toast("Member role updated.", "success");
        await window.KeySpaceApp.refreshWorkspace();
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  document.getElementById("create-invite-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api(`/api/workspaces/${boot.workspaceId}/invitations/`, {
        method: "POST",
        body: JSON.stringify({
          label: document.getElementById("invite-label").value.trim(),
          role: document.getElementById("invite-role").value,
        }),
      });
      document.getElementById("invite-label").value = "";
      toast("Invite link created.", "success");
      await window.KeySpaceApp.refreshWorkspace();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.getElementById("ws-settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const payload = {
        title: document.getElementById("setting-title").value.trim(),
        access_mode: document.getElementById("setting-mode").value,
        storage_quota_mb: Number(document.getElementById("setting-quota").value),
        remove_password: document.getElementById("setting-remove-password").checked,
      };
      const pw = document.getElementById("setting-password").value;
      if (pw) payload.password = pw;
      await api(`/api/workspaces/${boot.workspaceId}/settings/`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      document.getElementById("setting-password").value = "";
      document.getElementById("setting-remove-password").checked = false;
      toast("Workspace settings saved.", "success");
      await window.KeySpaceApp.refreshWorkspace();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.getElementById("leave-ws-btn").addEventListener("click", async () => {
    wsRevoked = true;
    if (state.ws) {
      try {
        state.ws.close(1000);
      } catch (_) {}
      state.ws = null;
    }
    try {
      await api(`/api/workspaces/${boot.workspaceId}/leave/`, { method: "POST" });
    } catch (_) {}
    window.location.href = "/";
  });

  window.addEventListener("pagehide", () => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      try {
        state.ws.close(1000);
      } catch (_) {}
    }
  });

  document.getElementById("delete-ws-btn").addEventListener("click", async () => {
    const ok = await confirmModal(
      "Delete Workspace",
      "Permanently delete this workspace, all documents, and all files?",
      true
    );
    if (!ok) return;
    try {
      await api(`/api/workspaces/${boot.workspaceId}/delete/`, { method: "DELETE" });
      window.location.href = "/";
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // Lightweight HTTP sync when WebSocket is not active (and tab is visible & not idle-paused)
  setInterval(() => {
    if (
      document.visibilityState === "visible" &&
      !state.wsPausedIdle &&
      (!state.ws || state.ws.readyState !== WebSocket.OPEN)
    ) {
      window.KeySpaceApp.refreshWorkspace(true).catch(() => {});
    }
  }, 20000);

  // Boot
  window.KeySpaceApp.switchTab(state.activeTab);
  window.KeySpaceApp.refreshWorkspace().catch((err) => toast(err.message, "error"));
  connectWorkspaceWs();
})();
