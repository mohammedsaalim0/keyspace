(() => {
  const { api, toast, formatBytes, escapeHtml, getCookie, promptModal, confirmModal } = window.KeySpaceUtils;
  const boot = window.KEYSPACE_BOOT;

  const quotaTextEl = document.getElementById("quota-text");
  const quotaFillEl = document.getElementById("quota-fill");
  const dropzone = document.getElementById("file-dropzone");
  const filePicker = document.getElementById("file-picker");
  const folderPicker = document.getElementById("folder-picker");
  const progressWrap = document.getElementById("upload-progress-wrap");
  const progressLabel = document.getElementById("upload-progress-label");
  const progressPct = document.getElementById("upload-progress-pct");
  const progressFill = document.getElementById("upload-progress-fill");
  const breadcrumbsEl = document.getElementById("file-breadcrumbs");
  const tbody = document.getElementById("files-tbody");

  let currentFolderId = null;
  let lastFilesLoadAt = 0;

  async function loadFiles(folderId = currentFolderId) {
    currentFolderId = folderId || null;
    const q = currentFolderId ? `?folder_id=${encodeURIComponent(currentFolderId)}` : "";
    try {
      const data = await api(`/api/workspaces/${boot.workspaceId}/files/${q}`);
      lastFilesLoadAt = Date.now();
      renderQuota(data.quota);
      renderBreadcrumbs(data.breadcrumbs || []);
      renderTable(data.folders || [], data.files || []);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function renderQuota(quota) {
    if (!quota) return;
    const pct = quota.quota_bytes > 0 ? Math.min(100, Math.round((quota.used_bytes / quota.quota_bytes) * 100)) : 0;
    quotaTextEl.textContent = `${formatBytes(quota.used_bytes)} of ${formatBytes(quota.quota_bytes)} used (${pct}%)`;
    quotaFillEl.style.width = `${pct}%`;
  }

  function renderBreadcrumbs(crumbs) {
    const parts = [
      `<button class="btn btn-sm" data-nav-folder="" type="button">Root</button>`,
      ...crumbs.map(
        (c) =>
          `<span class="hint">/</span><button class="btn btn-sm" data-nav-folder="${c.id}" type="button">${escapeHtml(c.name)}</button>`
      ),
    ];
    breadcrumbsEl.innerHTML = parts.join(" ");
  }

  function renderTable(folders, files) {
    if (!folders.length && !files.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="hint">This folder is empty. Drag files or folders above to upload.</td></tr>';
      return;
    }

    const folderRows = folders.map(
      (f) => `
      <tr>
        <td>
          <button class="btn btn-sm" data-open-folder="${f.id}" type="button">📁 ${escapeHtml(f.name)}</button>
        </td>
        <td>Folder</td>
        <td>—</td>
        <td>${new Date(f.created_at).toLocaleString()}</td>
        <td style="text-align:right; white-space:nowrap;">
          <a class="btn btn-sm" href="/api/workspaces/${boot.workspaceId}/folders/${f.id}/zip/">ZIP</a>
          <button class="btn btn-sm" data-rename-folder="${f.id}" data-current-name="${escapeHtml(f.name)}" type="button">Rename</button>
          <button class="btn btn-sm btn-danger" data-delete-folder="${f.id}" data-current-name="${escapeHtml(f.name)}" type="button">Delete</button>
        </td>
      </tr>`
    );

    const fileRows = files.map(
      (file) => `
      <tr>
        <td>📄 ${escapeHtml(file.name)} <span class="hint">by ${escapeHtml(file.uploaded_by || "member")}</span>${
          file.available === false
            ? ' <span class="badge badge-warning" title="Uploaded before persistent storage; re-upload needed">Missing (Re-upload)</span>'
            : ""
        }</td>
        <td><span class="hint">${escapeHtml(file.mime_type)}</span></td>
        <td>${formatBytes(file.size_bytes)}</td>
        <td>${new Date(file.created_at).toLocaleString()}</td>
        <td style="text-align:right; white-space:nowrap;">
          <a class="btn btn-sm btn-primary" data-download-file="${file.id}" data-file-available="${file.available === false ? "0" : "1"}" href="/api/workspaces/${boot.workspaceId}/files/${file.id}/download/" download>Download</a>
          <button class="btn btn-sm" data-rename-file="${file.id}" data-current-name="${escapeHtml(file.name)}" type="button">Rename</button>
          <button class="btn btn-sm btn-danger" data-delete-file="${file.id}" data-current-name="${escapeHtml(file.name)}" type="button">Delete</button>
        </td>
      </tr>`
    );

    tbody.innerHTML = [...folderRows, ...fileRows].join("");
  }

  function putDirectPresigned(url, file, contentType, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", url);
      if (contentType) xhr.setRequestHeader("Content-Type", contentType);
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && typeof onProgress === "function") {
          onProgress(ev.loaded);
        }
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) resolve();
        else reject(new Error(`Direct upload failed (${xhr.status})`));
      };
      xhr.onerror = () => reject(new Error("Direct storage upload blocked or failed."));
      xhr.send(file);
    });
  }

  function uploadEntriesViaServer(itemsWithPaths) {
    const formData = new FormData();
    if (currentFolderId) formData.append("folder_id", currentFolderId);

    itemsWithPaths.forEach(({ file, relativePath }) => {
      formData.append("files", file, file.name);
      formData.append("relative_paths", relativePath || file.webkitRelativePath || "");
    });

    progressWrap.classList.remove("hidden");
    progressLabel.textContent = `Uploading ${itemsWithPaths.length} file(s)...`;
    progressPct.textContent = "0%";
    progressFill.style.width = "0%";

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/workspaces/${boot.workspaceId}/files/upload/`);
    xhr.setRequestHeader("X-CSRFToken", getCookie("csrftoken"));
    xhr.withCredentials = true;

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) {
        const pct = Math.round((ev.loaded / ev.total) * 100);
        progressPct.textContent = `${pct}%`;
        progressFill.style.width = `${pct}%`;
      }
    };

    xhr.onload = () => {
      progressWrap.classList.add("hidden");
      let data = {};
      try {
        data = JSON.parse(xhr.responseText);
      } catch (_) {}
      if (xhr.status >= 200 && xhr.status < 300) {
        toast(`Uploaded ${data.uploaded ? data.uploaded.length : itemsWithPaths.length} file(s).`, "success");
        loadFiles(currentFolderId);
      } else {
        toast(data.error || `Upload failed (${xhr.status})`, "error");
      }
    };

    xhr.onerror = () => {
      progressWrap.classList.add("hidden");
      toast("Network error during upload.", "error");
    };

    xhr.send(formData);
  }

  async function uploadEntries(itemsWithPaths) {
    if (!itemsWithPaths.length) return;
    progressWrap.classList.remove("hidden");
    progressLabel.textContent = `Uploading ${itemsWithPaths.length} file(s)...`;
    progressPct.textContent = "0%";
    progressFill.style.width = "0%";

    try {
      const presign = await api(`/api/workspaces/${boot.workspaceId}/files/presign/`, {
        method: "POST",
        body: JSON.stringify({
          folder_id: currentFolderId,
          files: itemsWithPaths.map(({ file, relativePath }) => ({
            name: file.name,
            relative_path: relativePath || file.webkitRelativePath || "",
            size: file.size,
            content_type: file.type || "application/octet-stream",
          })),
        }),
      });

      if (presign && presign.direct_upload && Array.isArray(presign.items) && presign.items.length) {
        const totalBytes = itemsWithPaths.reduce((acc, it) => acc + (it.file.size || 0), 0) || 1;
        const uploadedBytes = new Array(presign.items.length).fill(0);
        const updateTotalProgress = () => {
          const sum = uploadedBytes.reduce((a, b) => a + b, 0);
          const pct = Math.min(99, Math.round((sum / totalBytes) * 100));
          progressPct.textContent = `${pct}%`;
          progressFill.style.width = `${pct}%`;
        };
        try {
          for (let i = 0; i < presign.items.length; i++) {
            const p = presign.items[i];
            const entry = itemsWithPaths[p.index];
            if (!entry) continue;
            await putDirectPresigned(p.upload_url, entry.file, p.content_type, (loaded) => {
              uploadedBytes[i] = loaded;
              updateTotalProgress();
            });
            uploadedBytes[i] = entry.file.size || 0;
            updateTotalProgress();
          }
          const confirmed = await api(`/api/workspaces/${boot.workspaceId}/files/confirm/`, {
            method: "POST",
            body: JSON.stringify({ upload_token: presign.upload_token }),
          });
          progressPct.textContent = "100%";
          progressFill.style.width = "100%";
          progressWrap.classList.add("hidden");
          toast(`Uploaded ${confirmed.uploaded ? confirmed.uploaded.length : itemsWithPaths.length} file(s).`, "success");
          loadFiles(currentFolderId);
          return;
        } catch (directErr) {
          // Fallback to server-mediated upload if direct S3/R2 CORS PUT is not configured
          console.warn("Direct presigned upload failed, falling back:", directErr);
          uploadEntriesViaServer(itemsWithPaths);
          return;
        }
      }
    } catch (err) {
      progressWrap.classList.add("hidden");
      if (err && err.status && err.status >= 400 && err.status < 500) {
        toast(err.message, "error");
        return;
      }
    }

    uploadEntriesViaServer(itemsWithPaths);
  }

  async function readEntryRecursively(entry, prefix = "") {
    if (entry.isFile) {
      return new Promise((resolve) => {
        entry.file(
          (file) => resolve([{ file, relativePath: `${prefix}${file.name}` }]),
          () => resolve([])
        );
      });
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      const entries = [];
      const readAll = () =>
        new Promise((resolve) => {
          reader.readEntries((batch) => {
            if (!batch.length) resolve(entries);
            else {
              entries.push(...batch);
              readAll().then(resolve);
            }
          });
        });
      const children = await readAll();
      const nested = [];
      for (const child of children) {
        const res = await readEntryRecursively(child, `${prefix}${entry.name}/`);
        nested.push(...res);
      }
      return nested;
    }
    return [];
  }

  // Drag & Drop handlers
  ["dragenter", "dragover"].forEach((evName) => {
    dropzone.addEventListener(evName, (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
  });

  ["dragleave", "drop"].forEach((evName) => {
    dropzone.addEventListener(evName, (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
    });
  });

  dropzone.addEventListener("drop", async (e) => {
    const dt = e.dataTransfer;
    if (dt.items && dt.items.length && dt.items[0].webkitGetAsEntry) {
      const collected = [];
      const entries = Array.from(dt.items)
        .map((it) => it.webkitGetAsEntry())
        .filter(Boolean);
      for (const entry of entries) {
        const res = await readEntryRecursively(entry, "");
        collected.push(...res);
      }
      if (collected.length) {
        uploadEntries(collected);
      } else if (dt.files && dt.files.length) {
        uploadEntries(Array.from(dt.files).map((file) => ({ file, relativePath: "" })));
      }
    } else if (dt.files && dt.files.length) {
      uploadEntries(Array.from(dt.files).map((file) => ({ file, relativePath: "" })));
    }
  });

  dropzone.addEventListener("click", () => filePicker.click());
  document.getElementById("upload-files-btn").addEventListener("click", () => filePicker.click());
  document.getElementById("upload-folder-btn").addEventListener("click", () => folderPicker.click());

  filePicker.addEventListener("change", () => {
    const files = Array.from(filePicker.files).map((file) => ({ file, relativePath: "" }));
    filePicker.value = "";
    uploadEntries(files);
  });

  folderPicker.addEventListener("change", () => {
    const files = Array.from(folderPicker.files).map((file) => ({
      file,
      relativePath: file.webkitRelativePath || file.name,
    }));
    folderPicker.value = "";
    uploadEntries(files);
  });

  document.getElementById("new-folder-btn").addEventListener("click", async () => {
    const name = await promptModal("Create Folder", "", "Enter a folder name:");
    if (!name || !name.trim()) return;
    try {
      await api(`/api/workspaces/${boot.workspaceId}/folders/`, {
        method: "POST",
        body: JSON.stringify({ name: name.trim(), parent_id: currentFolderId }),
      });
      toast("Folder created.", "success");
      loadFiles(currentFolderId);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.getElementById("download-zip-btn").addEventListener("click", () => {
    if (currentFolderId) {
      window.location.href = `/api/workspaces/${boot.workspaceId}/folders/${currentFolderId}/zip/`;
    } else {
      window.location.href = `/api/workspaces/${boot.workspaceId}/files/zip/`;
    }
  });

  breadcrumbsEl.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-nav-folder]");
    if (!btn) return;
    loadFiles(btn.dataset.navFolder || null);
  });

  tbody.addEventListener("click", async (e) => {
    const openFolder = e.target.closest("[data-open-folder]");
    if (openFolder) {
      loadFiles(openFolder.dataset.openFolder);
      return;
    }

    const renFolder = e.target.closest("[data-rename-folder]");
    if (renFolder) {
      const next = await promptModal("Rename Folder", renFolder.dataset.currentName);
      if (!next || !next.trim()) return;
      try {
        await api(`/api/workspaces/${boot.workspaceId}/folders/${renFolder.dataset.renameFolder}/`, {
          method: "PATCH",
          body: JSON.stringify({ name: next.trim() }),
        });
        loadFiles(currentFolderId);
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    const delFolder = e.target.closest("[data-delete-folder]");
    if (delFolder) {
      const ok = await confirmModal(
        "Delete Folder",
        `Delete folder "${delFolder.dataset.currentName}" and everything inside it?`,
        true
      );
      if (!ok) return;
      try {
        await api(`/api/workspaces/${boot.workspaceId}/folders/${delFolder.dataset.deleteFolder}/`, {
          method: "DELETE",
        });
        loadFiles(currentFolderId);
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    const dlFile = e.target.closest("[data-download-file]");
    if (dlFile) {
      e.preventDefault();
      const href = dlFile.getAttribute("href");
      if (dlFile.dataset.fileAvailable === "0") {
        toast("This file was uploaded before persistent storage was enabled and its data expired. Please delete and re-upload it.", "error");
        return;
      }
      try {
        const headResp = await fetch(href, { method: "HEAD", credentials: "same-origin" });
        if (!headResp.ok) {
          toast("Stored file could not be found. It may have expired before persistent storage — please re-upload it.", "error");
          loadFiles(currentFolderId);
          return;
        }
        const a = document.createElement("a");
        a.href = href;
        a.download = "";
        a.style.display = "none";
        document.body.appendChild(a);
        a.click();
        a.remove();
      } catch (_) {
        toast("Unable to reach server for download.", "error");
      }
      return;
    }

    const renFile = e.target.closest("[data-rename-file]");
    if (renFile) {
      const next = await promptModal("Rename File", renFile.dataset.currentName);
      if (!next || !next.trim()) return;
      try {
        await api(`/api/workspaces/${boot.workspaceId}/files/${renFile.dataset.renameFile}/`, {
          method: "PATCH",
          body: JSON.stringify({ name: next.trim() }),
        });
        loadFiles(currentFolderId);
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    const delFile = e.target.closest("[data-delete-file]");
    if (delFile) {
      const ok = await confirmModal(
        "Delete File",
        `Delete file "${delFile.dataset.currentName}"?`,
        true
      );
      if (!ok) return;
      try {
        await api(`/api/workspaces/${boot.workspaceId}/files/${delFile.dataset.deleteFile}/`, {
          method: "DELETE",
        });
        loadFiles(currentFolderId);
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  let filesInitialized = false;
  window.addEventListener("ks:state-loaded", (e) => {
    if (!filesInitialized || !e.detail.isPoll) {
      filesInitialized = true;
      loadFiles(currentFolderId);
    }
  });

  window.addEventListener("ks:tab-changed", (e) => {
    if (e.detail.tab === "files") {
      if (filesInitialized && Date.now() - lastFilesLoadAt < 15000) return;
      loadFiles(currentFolderId);
    }
  });

  window.addEventListener("ks:ws-message", (e) => {
    if (e.detail.type === "files.changed") {
      loadFiles(currentFolderId);
    }
  });
})();
