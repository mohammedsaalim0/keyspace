(() => {
  const { api, toast, escapeHtml, promptModal, confirmModal } = window.KeySpaceUtils;
  const boot = window.KEYSPACE_BOOT;

  const textarea = document.getElementById("doc-textarea");
  const preview = document.getElementById("markdown-preview");
  const editorBody = document.getElementById("editor-body");
  const titleInput = document.getElementById("doc-title-input");
  const docListEl = document.getElementById("doc-list");
  const saveStatusEl = document.getElementById("save-status");
  const typingEl = document.getElementById("typing-indicator");
  const wordCountEl = document.getElementById("word-count");
  const charCountEl = document.getElementById("char-count");

  let docs = [];
  let activeDoc = null;
  let saveTimer = null;
  let typingClearTimer = null;
  let viewMode = "edit"; // edit | split | preview
  let suppressInputSync = false;
  let isDirty = false;
  let isConflictOpen = false;
  let lastCursorSentAt = 0;

  function renderMarkdown(mdText) {
    const escaped = escapeHtml(mdText);
    const lines = escaped.split("\n");
    let inCode = false;
    const out = [];
    for (let raw of lines) {
      if (raw.trim().startsWith("```")) {
        out.push(inCode ? "</code></pre>" : "<pre><code>");
        inCode = !inCode;
        continue;
      }
      if (inCode) {
        out.push(raw + "\n");
        continue;
      }
      if (raw.startsWith("### ")) {
        out.push(`<h3>${inlineFormat(raw.slice(4))}</h3>`);
      } else if (raw.startsWith("## ")) {
        out.push(`<h2>${inlineFormat(raw.slice(3))}</h2>`);
      } else if (raw.startsWith("# ")) {
        out.push(`<h1>${inlineFormat(raw.slice(2))}</h1>`);
      } else if (raw.startsWith("&gt; ")) {
        out.push(`<blockquote>${inlineFormat(raw.slice(5))}</blockquote>`);
      } else if (/^[-*]\s+/.test(raw)) {
        out.push(`<div>• ${inlineFormat(raw.replace(/^[-*]\s+/, ""))}</div>`);
      } else if (!raw.trim()) {
        out.push("<br/>");
      } else {
        out.push(`<p style="margin:0 0 8px;">${inlineFormat(raw)}</p>`);
      }
    }
    if (inCode) out.push("</code></pre>");
    return out.join("");
  }

  function inlineFormat(s) {
    return s
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\*([^*]+)\*/g, "<em>$1</em>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)<>"']+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  }

  function updateCounters() {
    const text = textarea.value;
    const words = text.trim() ? text.trim().split(/\s+/).length : 0;
    wordCountEl.textContent = `${words} ${words === 1 ? "word" : "words"}`;
    charCountEl.textContent = `${text.length} ${text.length === 1 ? "character" : "characters"}`;
    if (viewMode !== "edit") {
      preview.innerHTML = renderMarkdown(text);
    }
  }

  function renderDocList() {
    docListEl.innerHTML = docs
      .map(
        (d) => `
        <button class="doc-item ${activeDoc && d.id === activeDoc.id ? "active" : ""}" data-doc-id="${d.id}" type="button">
          <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${escapeHtml(d.title)}</span>
          <span class="hint">v${d.version}</span>
        </button>`
      )
      .join("");
  }

  function selectDoc(doc) {
    if (!doc) return;
    activeDoc = doc;
    isDirty = false;
    suppressInputSync = true;
    titleInput.value = doc.title;
    textarea.value = doc.content || "";
    suppressInputSync = false;
    saveStatusEl.textContent = `Saved (v${doc.version})`;
    updateCounters();
    renderDocList();
  }

  async function resolveDocumentConflict(serverDoc) {
    if (!activeDoc || !serverDoc || isConflictOpen) return;
    isConflictOpen = true;
    try {
      const serverVersion = serverDoc.version || serverDoc.server_version;
      const serverContent =
        typeof serverDoc.content === "string"
          ? serverDoc.content
          : serverDoc.server_content || "";
      activeDoc.version = serverVersion;
      const useServer = await confirmModal(
        "Edit Conflict Detected",
        `Another collaborator saved v${serverVersion} while you were editing offline/concurrently.\n\nClick Confirm to load the server version (or Cancel to keep your draft ready to re-save).`,
        false
      );
      if (useServer) {
        activeDoc.content = serverContent;
        isDirty = false;
        suppressInputSync = true;
        textarea.value = serverContent;
        suppressInputSync = false;
        saveStatusEl.textContent = `Saved (v${serverVersion})`;
        updateCounters();
        renderDocList();
      } else {
        saveStatusEl.textContent = `Conflict vs v${serverVersion} — edit or retry save`;
      }
    } finally {
      isConflictOpen = false;
    }
  }

  async function saveActiveDoc(forceHttp = false, overrideBaseVersion = null) {
    if (!activeDoc) return;
    clearTimeout(saveTimer);
    saveTimer = null;
    const content = textarea.value;
    const baseVersion = overrideBaseVersion !== null ? overrideBaseVersion : activeDoc.version;
    activeDoc.content = content;
    saveStatusEl.textContent = "Saving...";

    const sentViaWs =
      !forceHttp &&
      window.KeySpaceApp.sendWs({
        type: "doc.sync",
        doc_id: activeDoc.id,
        content,
        version: baseVersion,
        base_version: baseVersion,
      });

    if (!sentViaWs) {
      try {
        const res = await api(`/api/workspaces/${boot.workspaceId}/documents/${activeDoc.id}/`, {
          method: "PUT",
          body: JSON.stringify({
            content,
            title: titleInput.value.trim(),
            base_version: baseVersion,
          }),
        });
        activeDoc.version = res.document.version;
        activeDoc.content = res.document.content;
        isDirty = false;
        if (res.merged && textarea.value !== res.document.content) {
          suppressInputSync = true;
          textarea.value = res.document.content;
          suppressInputSync = false;
          updateCounters();
          toast("Merged teammate's concurrent edits.", "info");
        }
        saveStatusEl.textContent = `Saved (v${activeDoc.version})`;
        renderDocList();
      } catch (err) {
        if (err && err.status === 409 && err.data && err.data.document) {
          await resolveDocumentConflict(err.data.document);
          return;
        }
        saveStatusEl.textContent = "Save failed";
        toast(err.message, "error");
      }
    }
  }

  textarea.addEventListener("input", () => {
    if (suppressInputSync || !activeDoc) return;
    isDirty = true;
    updateCounters();
    saveStatusEl.textContent = "Unsaved changes...";
    const now = Date.now();
    if (now - lastCursorSentAt >= 450) {
      lastCursorSentAt = now;
      window.KeySpaceApp.sendWs({
        type: "doc.cursor",
        doc_id: activeDoc.id,
        position: textarea.selectionStart || 0,
      });
    }
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => saveActiveDoc(false), 600);
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && isDirty && activeDoc) {
      saveActiveDoc(false);
    }
  });

  window.addEventListener("pagehide", () => {
    if (isDirty && activeDoc) {
      saveActiveDoc(false);
    }
  });

  titleInput.addEventListener("change", async () => {
    if (!activeDoc) return;
    const newTitle = titleInput.value.trim();
    if (!newTitle) return;
    try {
      const res = await api(`/api/workspaces/${boot.workspaceId}/documents/${activeDoc.id}/`, {
        method: "PUT",
        body: JSON.stringify({ title: newTitle }),
      });
      activeDoc.title = res.document.title;
      activeDoc.version = res.document.version;
      renderDocList();
      toast("Document renamed.", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // Formatting buttons
  document.querySelectorAll("[data-md]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const start = textarea.selectionStart;
      const end = textarea.selectionEnd;
      const selected = textarea.value.slice(start, end);
      let insert = selected;
      const kind = btn.dataset.md;
      if (kind === "bold") insert = `**${selected || "bold text"}**`;
      else if (kind === "italic") insert = `*${selected || "italic text"}*`;
      else if (kind === "heading") insert = `\n## ${selected || "Heading"}\n`;
      else if (kind === "list") insert = `\n- ${selected || "List item"}`;
      else if (kind === "code") insert = `\n\`\`\`\n${selected || "code"}\n\`\`\`\n`;
      else if (kind === "quote") insert = `\n> ${selected || "Quote"}`;
      else if (kind === "link") insert = `[${selected || "link text"}](https://example.com)`;

      textarea.setRangeText(insert, start, end, "end");
      textarea.focus();
      textarea.dispatchEvent(new Event("input"));
    });
  });

  document.getElementById("view-mode-btn").addEventListener("click", () => {
    if (viewMode === "edit") {
      viewMode = "split";
      textarea.classList.remove("hidden");
      preview.classList.remove("hidden");
      editorBody.classList.add("split");
      document.getElementById("view-mode-btn").textContent = "Preview Only";
    } else if (viewMode === "split") {
      viewMode = "preview";
      textarea.classList.add("hidden");
      preview.classList.remove("hidden");
      editorBody.classList.remove("split");
      document.getElementById("view-mode-btn").textContent = "Edit Mode";
    } else {
      viewMode = "edit";
      textarea.classList.remove("hidden");
      preview.classList.add("hidden");
      editorBody.classList.remove("split");
      document.getElementById("view-mode-btn").textContent = "Split Preview";
    }
    updateCounters();
  });

  document.getElementById("copy-doc-btn").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(textarea.value);
      toast("Document text copied!", "success");
    } catch (_) {
      toast("Unable to copy automatically.", "error");
    }
  });

  document.getElementById("export-doc-select").addEventListener("change", (e) => {
    const fmt = e.target.value;
    if (!fmt || !activeDoc) return;
    window.location.href = `/api/workspaces/${boot.workspaceId}/documents/${activeDoc.id}/export/?fmt=${fmt}`;
    e.target.value = "";
  });

  document.getElementById("clear-doc-btn").addEventListener("click", async () => {
    if (!activeDoc) return;
    const ok = await confirmModal("Clear Document", "Clear all text in this document?", true);
    if (!ok) return;
    textarea.value = "";
    updateCounters();
    saveActiveDoc(true);
  });

  document.getElementById("delete-doc-btn").addEventListener("click", async () => {
    if (!activeDoc) return;
    const ok = await confirmModal("Delete Document", `Delete "${activeDoc.title}"?`, true);
    if (!ok) return;
    try {
      await api(`/api/workspaces/${boot.workspaceId}/documents/${activeDoc.id}/`, {
        method: "DELETE",
      });
      await refreshDocs();
      toast("Document updated.", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.getElementById("new-doc-btn").addEventListener("click", async () => {
    const title = await promptModal("New Document", `Note ${docs.length + 1}`);
    if (title === null || !title.trim()) return;
    try {
      const res = await api(`/api/workspaces/${boot.workspaceId}/documents/`, {
        method: "POST",
        body: JSON.stringify({ title: title.trim() }),
      });
      docs.push(res.document);
      selectDoc(res.document);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  docListEl.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-doc-id]");
    if (!btn) return;
    if (isDirty && activeDoc && btn.dataset.docId !== activeDoc.id) {
      await saveActiveDoc(true);
    }
    const found = docs.find((d) => d.id === btn.dataset.docId);
    if (found) selectDoc(found);
  });

  async function refreshDocs() {
    const res = await api(`/api/workspaces/${boot.workspaceId}/documents/`);
    docs = res.documents || [];
    if (!activeDoc || !docs.some((d) => d.id === activeDoc.id)) {
      selectDoc(docs[0]);
    } else {
      activeDoc = docs.find((d) => d.id === activeDoc.id);
      renderDocList();
    }
  }

  window.addEventListener("ks:state-loaded", (e) => {
    docs = e.detail.documents || [];
    if (!activeDoc && docs.length > 0) {
      selectDoc(docs[0]);
    } else if (activeDoc) {
      const latest = docs.find((d) => d.id === activeDoc.id);
      if (latest && latest.version > activeDoc.version && !isDirty) {
        if (typeof latest.content === "string") {
          selectDoc(latest);
        } else {
          refreshDocs().catch(() => {});
        }
      } else {
        renderDocList();
      }
    }
  });

  window.addEventListener("ks:ws-message", (e) => {
    const msg = e.detail;
    if (msg.type === "doc.conflict") {
      if (activeDoc && activeDoc.id === msg.doc_id) {
        resolveDocumentConflict(msg);
      }
      return;
    }
    if (msg.type === "doc.update") {
      const idx = docs.findIndex((d) => d.id === msg.doc_id);
      if (idx >= 0) {
        docs[idx].content = msg.content;
        docs[idx].version = msg.version;
        if (msg.title) docs[idx].title = msg.title;
      }
      if (activeDoc && activeDoc.id === msg.doc_id) {
        activeDoc.version = msg.version;
        activeDoc.content = msg.content;
        if (msg.sender_id === boot.memberId && !saveTimer) {
          isDirty = false;
        }
        saveStatusEl.textContent = `Saved (v${msg.version})`;
        const shouldApplyRemote =
          (msg.sender_id !== boot.memberId || msg.merged) && textarea.value !== msg.content;
        if (shouldApplyRemote) {
          const selStart = textarea.selectionStart;
          const selEnd = textarea.selectionEnd;
          suppressInputSync = true;
          textarea.value = msg.content;
          textarea.setSelectionRange(
            Math.min(selStart, msg.content.length),
            Math.min(selEnd, msg.content.length)
          );
          suppressInputSync = false;
          isDirty = false;
          updateCounters();
          if (msg.merged) {
            toast("Merged teammate's concurrent edits.", "info");
          }
        }
      }
      renderDocList();
    } else if (msg.type === "doc.cursor" && msg.sender_id !== boot.memberId) {
      if (activeDoc && msg.doc_id === activeDoc.id) {
        typingEl.textContent = `${msg.sender_name} is editing...`;
        clearTimeout(typingClearTimer);
        typingClearTimer = setTimeout(() => {
          typingEl.textContent = "";
        }, 1800);
      }
    } else if (msg.type === "docs.changed") {
      refreshDocs().catch(() => {});
    }
  });
})();
