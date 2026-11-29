// Every page's `.tile` grid cells (photo/face/video thumbnails) are plain
// divs with a click listener delegated at the parent `.grid` -- convenient
// for mouse use, but with no tabindex/role/keydown handling a div can
// never receive keyboard focus or respond to Enter/Space, which fails
// WCAG 2.1's 2.1.1 (Keyboard) criterion: none of these grids were operable
// without a mouse. Each template still marks up its own tiles with
// tabindex="0" role="button" (so the accessible name/role are present in
// the very first render, not patched in after a script runs), but the
// actual Enter/Space handling lives here, once, delegated on `document` --
// dispatching a real click event so it runs through whatever click
// listener that page already attached (selection toggling, opening the
// lightbox, naming a face cluster, etc.) without duplicating that logic
// per template. Delegation also means this works for any tile added to
// the DOM later, not just ones present at page load.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && e.key !== " ") return;
  // Only handle Enter/Space when the tile itself is the focused element --
  // some tiles (faces_person.html's cover-btn, review.html/duplicate_
  // detail.html's view-btn, faces_overview.html's <a>-wrapped person
  // tiles) contain their own real, independently-focusable control, which
  // already handles its own Enter/Space natively. Matching on
  // e.target.closest(".tile") instead would also fire when one of THOSE
  // is focused, double-activating (or for a native <a>, incorrectly
  // pre-empting its default navigation, since e.preventDefault() on the
  // keydown suppresses it) -- checking e.target itself keeps this scoped
  // to exactly the tiles that only became keyboard-operable because of
  // this fix.
  if (!e.target.classList || !e.target.classList.contains("tile")) return;
  e.preventDefault(); // stop Space from also scrolling the page
  e.target.click();
});

// Shared tap-to-select-tile + bulk-action helper used by review.html and
// duplicate_detail.html. Tiles carry data-file-id; clicking toggles .selected.
// Shift-click selects the whole range from the last plain click (the
// "anchor") to the clicked tile, like Finder/Gmail.

function initSelectableGrid(gridEl) {
  const selected = new Set();
  let anchorIndex = null;

  gridEl.addEventListener("click", (e) => {
    const tile = e.target.closest(".tile");
    if (!tile) return;
    const tiles = Array.from(gridEl.querySelectorAll(".tile"));
    const index = tiles.indexOf(tile);
    const id = tile.dataset.fileId;

    if (e.shiftKey && anchorIndex !== null) {
      const [start, end] = index < anchorIndex ? [index, anchorIndex] : [anchorIndex, index];
      for (let i = start; i <= end; i++) {
        selected.add(tiles[i].dataset.fileId);
        tiles[i].classList.add("selected");
      }
    } else {
      if (selected.has(id)) {
        selected.delete(id);
        tile.classList.remove("selected");
      } else {
        selected.add(id);
        tile.classList.add("selected");
      }
      anchorIndex = index;
    }
    document.dispatchEvent(new CustomEvent("selection-changed", { detail: { count: selected.size } }));
  });

  return {
    getSelected: () => Array.from(selected).map(Number),
    clear: () => {
      selected.clear();
      anchorIndex = null;
      gridEl.querySelectorAll(".tile.selected").forEach((t) => t.classList.remove("selected"));
    },
    selectAll: () => {
      gridEl.querySelectorAll(".tile").forEach((t) => {
        selected.add(t.dataset.fileId);
        t.classList.add("selected");
      });
      document.dispatchEvent(new CustomEvent("selection-changed", { detail: { count: selected.size } }));
    },
  };
}

async function postJSON(url, body) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(text);
  }
  return resp.json();
}

// Copies text to the clipboard. The app is served over plain http on the LAN,
// where navigator.clipboard doesn't exist, so fall back to the old
// execCommand route, and as a last resort show it in a prompt to copy by hand.
async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { /* fall through */ }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  ta.remove();
  if (!ok) window.prompt("Copy this link:", text);
  return ok;
}

// Full-screen photo/video viewer: click a tile to open, arrow keys or
// swipe left/right to move through the set, Delete key or button trashes
// the current item and advances. Wired up once here; pages call
// window.Lightbox.open(ids, startIndex, mediaType, onDelete).
window.Lightbox = (() => {
  const lb = document.getElementById("lightbox");
  if (!lb) return null;

  const img = lb.querySelector(".lb-img");
  const vid = lb.querySelector(".lb-video");
  const counter = lb.querySelector(".lb-counter");
  const filenameEl = lb.querySelector(".lb-filename");
  const facesEl = lb.querySelector(".lb-faces");
  // Optional: a page rendered from an older/cached base.html won't have it,
  // and a missing map must never take the whole viewer down with it.
  const mapEl = document.getElementById("lbMap");
  const mapFrame = mapEl && mapEl.querySelector("iframe");
  const mapLink = mapEl && mapEl.querySelector("a");
  function hideMap() {
    if (mapEl) mapEl.hidden = true;
  }
  const fileMetaCache = new Map();
  const deleteBtn = document.getElementById("lbDeleteBtn");
  const rotateCwBtn = document.getElementById("lbRotateCwBtn");
  const rotateCcwBtn = document.getElementById("lbRotateCcwBtn");
  const keepAllBtn = document.getElementById("lbKeepAllBtn");

  let ids = [];
  let names = [];
  let idx = 0;
  let mediaType = "photo";
  let onDelete = null;
  let onRotate = null;
  let onKeepAll = null;
  let coverEventId = null;

  async function loadFileMeta(id) {
    if (fileMetaCache.has(id)) return fileMetaCache.get(id);
    try {
      const data = await (await fetch(`/files/${id}/face_names`)).json();
      const meta = {
        names: data.names || [], size: data.size || "",
        filename: data.filename || "", album: data.album || "", taken: data.taken || "",
        gps: data.gps || null,
      };
      fileMetaCache.set(id, meta);
      return meta;
    } catch (e) {
      return { names: [], size: "", filename: "", album: "", taken: "", gps: null };
    }
  }

  // Small OpenStreetMap panel in the corner when the file has EXIF GPS.
  function showMap(gps) {
    if (!mapEl || !mapFrame || !mapLink) return;
    if (!gps) {
      mapEl.hidden = true;
      return;
    }
    const { lat, lon } = gps;
    const dLat = 0.008;
    const dLon = dLat / Math.max(Math.cos((lat * Math.PI) / 180), 0.1);
    const bbox = [lon - dLon, lat - dLat, lon + dLon, lat + dLat].map((v) => v.toFixed(5)).join(",");
    const src = `https://www.openstreetmap.org/export/embed.html?bbox=${bbox}&layer=mapnik&marker=${lat.toFixed(6)},${lon.toFixed(6)}`;
    if (mapFrame.src !== src) mapFrame.src = src;
    mapLink.href = `https://maps.apple.com/?ll=${lat},${lon}&q=${lat},${lon}`;
    mapEl.hidden = false;
  }

  function render() {
    const id = ids[idx];
    counter.textContent = `${idx + 1} / ${ids.length}`;
    // names[idx], when the caller supplied one, shows instantly; the fetch
    // below is authoritative and overwrites it once it lands (a caller that
    // passes nothing -- e.g. the Faces page's "view full photo" button --
    // used to just leave this blank instead of falling back to anything).
    const baseName = names[idx] || "";
    filenameEl.textContent = baseName;
    facesEl.textContent = "";
    hideMap();
    loadFileMeta(id).then((meta) => {
      if (ids[idx] !== id) return; // navigated away while fetching
      const displayName = meta.filename || baseName;
      const parts = [displayName, meta.taken, meta.album, meta.size].filter(Boolean);
      filenameEl.textContent = parts.join(" · ");
      showNames(id, meta.names);
      showMap(meta.gps);
    });
    const cacheBust = `?t=${Date.now()}`;
    if (mediaType === "video") {
      img.hidden = true;
      vid.hidden = false;
      vid.src = `/file/${id}${cacheBust}`;
      rotateCwBtn.hidden = true;
      rotateCcwBtn.hidden = true;
    } else {
      vid.pause();
      vid.hidden = true;
      vid.removeAttribute("src");
      img.hidden = false;
      img.src = `/file/${id}${cacheBust}`;
      rotateCwBtn.hidden = false;
      rotateCcwBtn.hidden = false;
    }
  }

  function open(newIds, startIndex, type, callbacks) {
    ids = newIds.slice();
    // .slice() a copy, same as ids above -- callers that also splice their
    // own copy on delete (via onDelete) would otherwise share this exact
    // array, so doDelete()'s own names.splice() below runs a second time
    // on an already-shortened array and throws the display out of sync
    // with which file is actually showing (found via real testing: the
    // filename label went blank after a delete-driven advance).
    names = (callbacks && callbacks.names) ? callbacks.names.slice() : [];
    idx = startIndex;
    mediaType = type || "photo";
    onDelete = (callbacks && callbacks.onDelete) || null;
    onRotate = (callbacks && callbacks.onRotate) || null;
    // Only shown for callers that opt in (e.g. the duplicate-group page) --
    // "keep all, not dupes" makes no sense for a plain photo/video viewer.
    onKeepAll = (callbacks && callbacks.onKeepAll) || null;
    keepAllBtn.hidden = !onKeepAll;
    // Only album pages pass coverEventId (choose the cover).
    coverEventId = (callbacks && callbacks.coverEventId) || null;
    if (coverBtn) coverBtn.hidden = !coverEventId;
    lb.hidden = false;
    document.body.style.overflow = "hidden";
    render();
  }

  function close() {
    lb.hidden = true;
    hideMap();
    vid.pause();
    vid.removeAttribute("src");
    document.body.style.overflow = "";
  }

  function next() {
    if (idx < ids.length - 1) {
      idx++;
      render();
    }
  }

  function prev() {
    if (idx > 0) {
      idx--;
      render();
    }
  }

  async function doDelete() {
    if (!ids.length) return;
    const id = ids[idx];
    if (!confirm("Delete this file?")) return;
    await postJSON(`/files/${id}/delete`, {});
    if (onDelete) onDelete(id);
    ids.splice(idx, 1);
    if (names.length) names.splice(idx, 1);
    if (!ids.length) {
      close();
      return;
    }
    if (idx >= ids.length) idx = ids.length - 1;
    render();
  }

  async function doRotate(direction) {
    if (!ids.length || mediaType !== "photo") return;
    const id = ids[idx];
    rotateCwBtn.disabled = true;
    rotateCcwBtn.disabled = true;
    try {
      await postJSON(`/files/${id}/rotate`, { direction });
      if (onRotate) onRotate(id);
      render();
    } finally {
      rotateCwBtn.disabled = false;
      rotateCcwBtn.disabled = false;
    }
  }

  lb.querySelector(".lb-close").addEventListener("click", close);
  lb.querySelector(".lb-next").addEventListener("click", next);
  lb.querySelector(".lb-prev").addEventListener("click", prev);
  deleteBtn.addEventListener("click", doDelete);
  rotateCwBtn.addEventListener("click", () => doRotate("cw"));
  rotateCcwBtn.addEventListener("click", () => doRotate("ccw"));
  keepAllBtn.addEventListener("click", () => {
    if (onKeepAll) onKeepAll();
  });

  // Links: "Copy link" = /photo/<id> for logged-in family; "Share" = a
  // no-login /s/<token> link, which the same button then offers to turn off.
  const coverBtn = document.getElementById("lbCoverBtn");
  if (coverBtn) {
    coverBtn.addEventListener("click", async () => {
      if (!ids.length || !coverEventId) return;
      try {
        const res = await postJSON(`/events/${coverEventId}/set_cover`, { file_id: ids[idx] });
        flash(coverBtn, res.ok ? "Cover set" : "Failed");
      } catch (err) {
        flash(coverBtn, "Failed");
      }
    });
  }

  // Resolves to the picked expiry ("1d", "7d", "30d", "never"), or null if cancelled.
  function chooseShareExpiry() {
    const dlg = document.getElementById("shareDialog");
    if (!dlg) return Promise.resolve("30d");
    const select = document.getElementById("shareDialogExpiry");
    const ok = document.getElementById("shareDialogConfirm");
    const cancel = document.getElementById("shareDialogCancel");
    return new Promise((resolve) => {
      const done = (value) => {
        dlg.hidden = true;
        ok.removeEventListener("click", onOk);
        cancel.removeEventListener("click", onCancel);
        dlg.removeEventListener("click", onBackdrop);
        dlg.removeEventListener("keydown", onKey);
        resolve(value);
      };
      const onOk = () => done(select.value);
      const onCancel = () => done(null);
      const onBackdrop = (e) => { if (e.target === dlg) done(null); };
      const onKey = (e) => {
        e.stopPropagation();  // keep the viewer's shortcuts (arrows, Delete...) away from the dialog
        if (e.key === "Escape") done(null);
        if (e.key === "Enter") done(select.value);
      };
      ok.addEventListener("click", onOk);
      cancel.addEventListener("click", onCancel);
      dlg.addEventListener("click", onBackdrop);
      dlg.addEventListener("keydown", onKey);
      dlg.hidden = false;
      select.focus();
    });
  }

  const linkBtn = document.getElementById("lbLinkBtn");
  const shareBtn = document.getElementById("lbShareBtn");
  function flash(btn, text) {
    const old = btn.dataset.label || btn.textContent;
    btn.dataset.label = old;
    btn.textContent = text;
    setTimeout(() => { btn.textContent = btn.dataset.label; }, 1600);
  }
  if (linkBtn) {
    linkBtn.addEventListener("click", async () => {
      if (!ids.length) return;
      const ok = await copyText(`${location.origin}/photo/${ids[idx]}`);
      if (ok) flash(linkBtn, "Copied");
    });
  }
  if (shareBtn) {
    shareBtn.addEventListener("click", async () => {
      if (!ids.length) return;
      const id = ids[idx];
      try {
        const status = await (await fetch(`/files/${id}/share`)).json();
        if (status.shared) {
          const until = status.expires === "never" ? "it never expires" : `it expires ${status.expires}`;
          const choice = window.prompt(
            `This photo already has a no-login link (copy it below; ${until}).\nType OFF and press OK to turn the link off.`,
            status.url);
          if (choice !== null && choice.trim().toUpperCase() === "OFF") {
            await postJSON(`/files/${id}/unshare`, {});
            flash(shareBtn, "Link off");
          }
          return;
        }
        const expires = await chooseShareExpiry();
        if (!expires) return;
        const res = await postJSON(`/files/${id}/share`, { expires });
        const ok = await copyText(res.url);
        if (ok) flash(shareBtn, "Link copied");
      } catch (e) {
        alert("Couldn't make a share link: " + e.message);
      }
    });
  }
  lb.addEventListener("click", (e) => {
    if (e.target === lb) close();
  });

  document.addEventListener("keydown", (e) => {
    if (lb.hidden) return;
    // Without this, every keystroke while typing a face name also fires
    // these shortcuts -- "R" (anywhere in "Oliver", "Laura"...) rotates the
    // photo, and Backspace/Delete while fixing a typo deletes it outright.
    const tag = e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || e.target.isContentEditable) return;
    if (e.key === "ArrowRight") next();
    else if (e.key === "ArrowLeft") prev();
    else if (e.key === "Escape") close();
    else if (e.key === "r" || e.key === "R") doRotate(e.shiftKey ? "ccw" : "cw");
    else if (e.key === "Delete" || e.key === "Backspace") {
      e.preventDefault();
      doDelete();
    }
  });

  let touchStartX = null;
  lb.addEventListener("touchstart", (e) => {
    // No swipe-to-next while zoomed (one finger pans then) or pinching.
    touchStartX = (e.touches.length === 1 && !lb.classList.contains("zoomed")) ? e.touches[0].clientX : null;
  });
  lb.addEventListener("touchend", (e) => {
    if (touchStartX === null || lb.classList.contains("zoomed")) {
      touchStartX = null;
      return;
    }
    const dx = e.changedTouches[0].clientX - touchStartX;
    if (Math.abs(dx) > 50) {
      dx < 0 ? next() : prev();
    }
    touchStartX = null;
  });

  // ---------------------------------------------------- face tag overlay
  const facesOverlay = document.getElementById("lbFacesOverlay");
  const facesBtn = document.getElementById("lbFacesBtn");
  const addFaceBtn = document.getElementById("lbAddFaceBtn");
  const namePopup = document.getElementById("faceNamePopup");
  const namePopupInput = document.getElementById("faceNamePopupInput");
  const namePopupSave = document.getElementById("faceNamePopupSave");
  const namePopupCancel = document.getElementById("faceNamePopupCancel");
  const namePopupUntag = document.getElementById("faceNamePopupUntag");
  const namePopupNotFace = document.getElementById("faceNamePopupNotFace");
  const knownNamesList = document.getElementById("lbKnownNames");

  let overlayVisible = false;
  let drawMode = false;
  let knownNamesLoaded = false;
  let drawStart = null;
  let drawRectEl = null;
  let pendingSave = null; // function(name) -> Promise, set when popup is open
  let pendingUntag = null; // function(notAFace) -> Promise, set for an existing face box

  async function ensureKnownNames() {
    if (knownNamesLoaded) return;
    knownNamesLoaded = true;
    try {
      const names = await (await fetch("/api/known_face_names")).json();
      knownNamesList.innerHTML = names.map((n) => `<option value="${n.replace(/"/g, "&quot;")}">`).join("");
    } catch (e) {
      /* non-critical */
    }
  }

  function positionOverlay() {
    const rect = img.getBoundingClientRect();
    facesOverlay.style.left = `${rect.left}px`;
    facesOverlay.style.top = `${rect.top}px`;
    facesOverlay.style.width = `${rect.width}px`;
    facesOverlay.style.height = `${rect.height}px`;
  }

  async function loadFaceBoxes() {
    if (!overlayVisible || mediaType !== "photo" || !ids.length) return;
    positionOverlay();
    facesOverlay.innerHTML = "";
    const id = ids[idx];
    let faces = [];
    try {
      faces = await (await fetch(`/files/${id}/faces_detail`)).json();
    } catch (e) {
      return;
    }
    if (ids[idx] !== id) return; // navigated away while fetching
    for (const f of faces) {
      const box = document.createElement("div");
      box.className = "lb-face-box" + (f.person_name ? "" : " unnamed");
      box.style.left = `${f.region_x * 100}%`;
      box.style.top = `${f.region_y * 100}%`;
      box.style.width = `${f.region_w * 100}%`;
      box.style.height = `${f.region_h * 100}%`;
      const label = document.createElement("span");
      label.className = "lb-face-label";
      label.textContent = f.person_name || "Unnamed – tap to name";
      box.appendChild(label);
      box.addEventListener("click", (e) => {
        e.stopPropagation();
        // A box left over from the previous photo (still on screen while the
        // next one loads) must not name a face in a photo already left.
        if (ids[idx] !== id) return;
        openNamePopupFor(box, f.person_name || "", async (name) => {
          const data = await postJSON(`/faces/${f.id}/name`, { name });
          if (data.ok) {
            refreshFaceNames(id);
            loadFaceBoxes();
          } else alert(data.error || "Could not save that name.");
          return data;
        }, async (notAFace) => {
          const data = await postJSON(`/faces/${f.id}/untag`, { not_a_face: notAFace });
          if (data.ok) {
            refreshFaceNames(id);
            loadFaceBoxes();
          } else alert(data.error || "Could not remove that tag.");
          return data;
        }, !!f.person_name);
      });
      facesOverlay.appendChild(box);
    }
  }

  // The names line under the photo comes from loadFileMeta()'s per-photo
  // cache, so a just-saved name only showed after a full page reload.
  function refreshFaceNames(id) {
    fileMetaCache.delete(id);
    loadFileMeta(id).then((meta) => {
      if (ids[idx] === id) showNames(id, meta.names);
    });
  }

  // The names line. Photos list names as plain text (they're edited through
  // the face boxes); a video has no face boxes, so each name gets its own
  // x button to take that person off the video.
  function showNames(id, list) {
    facesEl.textContent = "";
    if (mediaType !== "video") {
      facesEl.textContent = list.join(", ");
      return;
    }
    for (const n of list) {
      const chip = document.createElement("span");
      chip.className = "lb-name-chip";
      chip.textContent = n + " ";
      const x = document.createElement("button");
      x.type = "button";
      x.textContent = "×";
      x.title = `Remove ${n} from this video`;
      x.setAttribute("aria-label", x.title);
      x.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm(`Remove ${n} from this video?`)) return;
        const data = await postJSON(`/faces/person/${encodeURIComponent(n)}/untag_file`, { file_id: id });
        if (data.ok) refreshFaceNames(id);
        else alert(data.error || "Could not remove that name.");
      });
      chip.appendChild(x);
      facesEl.appendChild(chip);
    }
  }

  // Videos have no face boxes: "+ Tag person" just records that someone is
  // in it (stored as a whole-frame face, which is what people search reads).
  const tagPersonBtn = document.getElementById("lbTagPersonBtn");
  if (tagPersonBtn) {
    tagPersonBtn.addEventListener("click", () => {
      const id = ids[idx];
      openNamePopupFor(tagPersonBtn, "", async (name) => {
        const data = await postJSON(`/files/${id}/faces/add`, { name, x: 0, y: 0, w: 1, h: 1 });
        if (data.ok) refreshFaceNames(id);
        else alert(data.error || "Could not tag that person.");
      });
    });
  }

  function openNamePopupFor(anchorEl, currentValue, onSave, onUntag = null, isNamed = false) {
    ensureKnownNames();
    const rect = anchorEl.getBoundingClientRect();
    namePopup.hidden = false;
    namePopup.style.left = `${Math.max(8, Math.min(window.innerWidth - 260, rect.left))}px`;
    namePopup.style.top = `${Math.min(window.innerHeight - 60, rect.bottom + 8)}px`;
    namePopupInput.value = currentValue;
    namePopupInput.focus();
    pendingSave = onSave;
    pendingUntag = onUntag;
    namePopupUntag.hidden = !(onUntag && isNamed);
    namePopupNotFace.hidden = !onUntag;
  }

  function closeNamePopup() {
    namePopup.hidden = true;
    pendingSave = null;
    pendingUntag = null;
  }

  namePopupCancel.addEventListener("click", closeNamePopup);
  for (const [btn, notAFace] of [[namePopupUntag, false], [namePopupNotFace, true]]) {
    btn.addEventListener("click", async () => {
      if (!pendingUntag) return;
      const untag = pendingUntag;
      closeNamePopup();
      await untag(notAFace);
    });
  }
  namePopupSave.addEventListener("click", async () => {
    const name = namePopupInput.value.trim();
    if (!name || !pendingSave) return;
    const save = pendingSave;
    closeNamePopup();
    await save(name);
  });
  namePopupInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") namePopupSave.click();
    else if (e.key === "Escape") closeNamePopup();
  });

  function setDrawMode(on) {
    drawMode = on;
    facesOverlay.classList.toggle("drawing", on);
    addFaceBtn.textContent = on ? "Cancel add" : "+ Add face";
  }

  addFaceBtn.addEventListener("click", () => setDrawMode(!drawMode));

  function overlayPointFromEvent(e) {
    const rect = facesOverlay.getBoundingClientRect();
    const point = e.touches ? e.touches[0] : e;
    return {
      x: Math.max(0, Math.min(1, (point.clientX - rect.left) / rect.width)),
      y: Math.max(0, Math.min(1, (point.clientY - rect.top) / rect.height)),
    };
  }

  function startDraw(e) {
    if (!drawMode) return;
    e.preventDefault();
    drawStart = overlayPointFromEvent(e);
    drawRectEl = document.createElement("div");
    drawRectEl.className = "lb-face-draw-rect";
    facesOverlay.appendChild(drawRectEl);
  }

  function updateDraw(e) {
    if (!drawMode || !drawStart || !drawRectEl) return;
    e.preventDefault();
    const p = overlayPointFromEvent(e);
    const x = Math.min(p.x, drawStart.x), y = Math.min(p.y, drawStart.y);
    const w = Math.abs(p.x - drawStart.x), h = Math.abs(p.y - drawStart.y);
    drawRectEl.style.left = `${x * 100}%`;
    drawRectEl.style.top = `${y * 100}%`;
    drawRectEl.style.width = `${w * 100}%`;
    drawRectEl.style.height = `${h * 100}%`;
    drawRectEl._region = { x, y, w, h };
  }

  function endDraw() {
    if (!drawMode || !drawStart || !drawRectEl) return;
    const region = drawRectEl._region;
    const rectEl = drawRectEl;
    drawStart = null;
    drawRectEl = null;
    if (!region || region.w < 0.01 || region.h < 0.01) {
      rectEl.remove();
      return;
    }
    setDrawMode(false);
    const id = ids[idx];
    openNamePopupFor(rectEl, "", async (name) => {
      const data = await postJSON(`/files/${id}/faces/add`, { name, ...region });
      rectEl.remove();
      if (data.ok) {
        refreshFaceNames(id);
        loadFaceBoxes();
      }
      return data;
    });
  }

  facesOverlay.addEventListener("mousedown", startDraw);
  facesOverlay.addEventListener("mousemove", updateDraw);
  facesOverlay.addEventListener("mouseup", endDraw);
  facesOverlay.addEventListener("touchstart", startDraw, { passive: false });
  facesOverlay.addEventListener("touchmove", updateDraw, { passive: false });
  facesOverlay.addEventListener("touchend", endDraw);

  facesBtn.addEventListener("click", () => {
    overlayVisible = !overlayVisible;
    facesOverlay.hidden = !overlayVisible;
    addFaceBtn.hidden = !overlayVisible;
    if (!overlayVisible) setDrawMode(false);
    else loadFaceBoxes();
  });

  window.addEventListener("resize", () => {
    if (overlayVisible) positionOverlay();
  });

  const _origRender = render;
  render = function () {
    _origRender();
    closeNamePopup();
    setDrawMode(false);
    // Clear now, not once the next image loads -- until then the previous
    // photo's boxes stayed tappable over it.
    facesOverlay.innerHTML = "";
    const isVideo = mediaType === "video";
    facesBtn.hidden = isVideo;
    addFaceBtn.hidden = isVideo || !overlayVisible;
    if (tagPersonBtn) tagPersonBtn.hidden = !isVideo;
    if (overlayVisible) {
      if (mediaType === "photo") {
        img.addEventListener("load", loadFaceBoxes, { once: true });
        if (img.complete) loadFaceBoxes(); // cached image -- 'load' may not fire
      }
    }
  };

  // ------------------------------------------------------------- zoom
  // CSS transform on the <img> (translate + scale about its centre). Buttons,
  // mouse wheel, double-click/double-tap, drag to pan, two-finger pinch,
  // and +/-/0 keys. Resets on every new photo. The face overlay reads the
  // image's on-screen rect, so re-positioning it keeps the boxes on the faces.
  const zoomOutBtn = document.getElementById("lbZoomOutBtn");
  const zoomInBtn = document.getElementById("lbZoomInBtn");
  const zoomLabel = document.getElementById("lbZoomLabel");
  const ZOOM_MIN = 1, ZOOM_MAX = 8, ZOOM_STEP = 1.5;
  let zoom = 1, tx = 0, ty = 0;

  function layoutBox() {
    // The image's untransformed size and centre, from its current on-screen rect.
    const r = img.getBoundingClientRect();
    const w = r.width / zoom, h = r.height / zoom;
    return { w, h, cx: r.left + r.width / 2 - tx, cy: r.top + r.height / 2 - ty };
  }

  function applyZoom() {
    if (zoom <= ZOOM_MIN + 1e-3) { zoom = ZOOM_MIN; tx = 0; ty = 0; }
    img.style.transform = zoom === 1 ? "" : `translate(${tx}px, ${ty}px) scale(${zoom})`;
    img.style.cursor = zoom > 1 ? "grab" : "";
    lb.classList.toggle("zoomed", zoom > 1);
    if (zoomLabel) zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
    if (zoomOutBtn) zoomOutBtn.disabled = zoom <= ZOOM_MIN;
    if (zoomInBtn) zoomInBtn.disabled = zoom >= ZOOM_MAX;
    if (overlayVisible) positionOverlay();
  }

  function clampPan(box) {
    const maxX = (box.w * zoom - box.w) / 2 + box.w * 0.1;
    const maxY = (box.h * zoom - box.h) / 2 + box.h * 0.1;
    tx = Math.max(-maxX, Math.min(maxX, tx));
    ty = Math.max(-maxY, Math.min(maxY, ty));
  }

  // Zoom to `next`, keeping the screen point (px, py) over the same spot of
  // the photo (centre of the image when no point is given).
  function zoomTo(next, px, py) {
    if (mediaType !== "photo" || img.hidden) return;
    const box = layoutBox();
    next = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, next));
    if (px === undefined) { px = box.cx + tx; py = box.cy + ty; }
    const k = next / zoom;
    tx = px - box.cx - (px - box.cx - tx) * k;
    ty = py - box.cy - (py - box.cy - ty) * k;
    zoom = next;
    clampPan(box);
    applyZoom();
  }

  function resetZoom() {
    zoom = 1; tx = 0; ty = 0;
    applyZoom();
  }

  if (zoomInBtn) zoomInBtn.addEventListener("click", () => zoomTo(zoom * ZOOM_STEP));
  if (zoomOutBtn) zoomOutBtn.addEventListener("click", () => zoomTo(zoom / ZOOM_STEP));
  if (zoomLabel) zoomLabel.addEventListener("click", resetZoom);

  lb.querySelector(".lb-content").addEventListener("wheel", (e) => {
    if (mediaType !== "photo") return;
    e.preventDefault();
    zoomTo(zoom * Math.exp(-e.deltaY * 0.0015), e.clientX, e.clientY);
  }, { passive: false });

  img.addEventListener("dblclick", (e) => {
    zoom > 1 ? resetZoom() : zoomTo(2.5, e.clientX, e.clientY);
  });

  // Drag to pan (mouse/pen; touch is handled below so pinch can work).
  let drag = null;
  img.addEventListener("pointerdown", (e) => {
    if (zoom <= 1 || e.pointerType === "touch" || drawMode) return;
    e.preventDefault();
    drag = { x: e.clientX, y: e.clientY, tx, ty };
    img.setPointerCapture(e.pointerId);
    img.style.cursor = "grabbing";
  });
  img.addEventListener("pointermove", (e) => {
    if (!drag) return;
    tx = drag.tx + (e.clientX - drag.x);
    ty = drag.ty + (e.clientY - drag.y);
    clampPan(layoutBox());
    applyZoom();
  });
  const endDrag = () => { if (drag) { drag = null; applyZoom(); } };
  img.addEventListener("pointerup", endDrag);
  img.addEventListener("pointercancel", endDrag);
  img.addEventListener("dragstart", (e) => e.preventDefault());

  // Touch: pinch to zoom, one finger pans while zoomed, double-tap toggles.
  let pinch = null, pan = null, lastTap = 0;
  const dist = (a, b) => Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
  img.addEventListener("touchstart", (e) => {
    if (mediaType !== "photo" || drawMode) return;
    if (e.touches.length === 2) {
      const [a, b] = e.touches;
      pinch = { d: dist(a, b), zoom, mx: (a.clientX + b.clientX) / 2, my: (a.clientY + b.clientY) / 2 };
      pan = null;
    } else if (e.touches.length === 1) {
      const t = e.touches[0];
      const now = Date.now();
      if (now - lastTap < 300) {
        zoom > 1 ? resetZoom() : zoomTo(2.5, t.clientX, t.clientY);
        lastTap = 0;
        return;
      }
      lastTap = now;
      if (zoom > 1) pan = { x: t.clientX, y: t.clientY, tx, ty };
    }
  }, { passive: true });
  img.addEventListener("touchmove", (e) => {
    if (pinch && e.touches.length === 2) {
      e.preventDefault();
      const [a, b] = e.touches;
      zoomTo(pinch.zoom * (dist(a, b) / pinch.d), pinch.mx, pinch.my);
    } else if (pan && e.touches.length === 1) {
      e.preventDefault();
      const t = e.touches[0];
      tx = pan.tx + (t.clientX - pan.x);
      ty = pan.ty + (t.clientY - pan.y);
      clampPan(layoutBox());
      applyZoom();
    }
  }, { passive: false });
  img.addEventListener("touchend", (e) => {
    if (e.touches.length < 2) pinch = null;
    if (e.touches.length === 0) pan = null;
  });

  document.addEventListener("keydown", (e) => {
    if (lb.hidden || mediaType !== "photo") return;
    const tag = e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || e.target.isContentEditable) return;
    if (e.key === "+" || e.key === "=") zoomTo(zoom * ZOOM_STEP);
    else if (e.key === "-" || e.key === "_") zoomTo(zoom / ZOOM_STEP);
    else if (e.key === "0") resetZoom();
  });
  window.addEventListener("resize", () => { if (!lb.hidden && zoom > 1) resetZoom(); });

  const _faceRender = render;
  render = function () {
    resetZoom();
    _faceRender();
    const isPhoto = mediaType === "photo";
    [zoomOutBtn, zoomInBtn, zoomLabel].forEach((el) => { if (el) el.hidden = !isPhoto; });
  };

  return { open, close };
})();

// Move-to-album picker: a search box over the existing albums for a media
// type, with recently used albums and albums dated near the selected files
// listed first. Tapping an album (or Enter on the highlighted one) picks it;
// typing a new album name instead creates one. Resolves with { eventId } or
// { newLabel } (never both).
window.MoveDialog = (() => {
  const dialog = document.getElementById("moveDialog");
  if (!dialog) return null;

  const search = document.getElementById("moveDialogSearch");
  const list = document.getElementById("moveDialogList");
  const newName = document.getElementById("moveDialogNewName");
  const confirmBtn = document.getElementById("moveDialogConfirm");
  const cancelBtn = document.getElementById("moveDialogCancel");

  const RECENT_KEY = "moveDialogRecent";
  const RECENT_MAX = 5;
  const SUGGEST_MAX = 6;
  const SUGGEST_DAYS = 14;
  const SUGGEST_MAX_SPAN_DAYS = 45;
  const RENDER_MAX = 500; // rows per render; typing narrows the rest

  let resolvePromise = null;
  let events = [];
  let byId = new Map();
  let nearDate = null;
  let excluded = new Set();
  let rows = []; // rendered album rows, in display order (for arrow keys)
  let active = -1;

  function readRecent() {
    try {
      return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
    } catch (e) {
      return [];
    }
  }

  function rememberRecent(eventId) {
    try {
      const ids = [eventId, ...readRecent().filter((id) => id !== eventId)].slice(0, 20);
      localStorage.setItem(RECENT_KEY, JSON.stringify(ids));
    } catch (e) {
      // private window / blocked storage -- recents are just a convenience
    }
  }

  // Lowercase words split on anything non-alphanumeric, so "beach 2015"
  // matches "2015-07-04_Beach-Day".
  const words = (s) => s.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);

  // Every search term must start a word of the label -- plain substring
  // matching had "howe" pulling in every "Shower" album.
  function matches(ev, terms) {
    if (!ev._words) ev._words = words(ev.label);
    return terms.every((t) => ev._words.some((w) => w.startsWith(t)));
  }

  // Days between an album's date range and the selected files' date
  // (0 when the date falls inside the range). Albums spanning more than
  // SUGGEST_MAX_SPAN_DAYS (catch-alls, scan batches with stray dates) would
  // "contain" almost any date, so they're never suggested.
  function daysFromNear(ev) {
    if (!nearDate || !ev.start_datetime) return Infinity;
    const t = Date.parse(nearDate);
    const start = Date.parse(ev.start_datetime);
    const end = Date.parse(ev.end_datetime || ev.start_datetime);
    if (isNaN(t) || isNaN(start) || isNaN(end)) return Infinity;
    if ((end - start) / 86400000 > SUGGEST_MAX_SPAN_DAYS) return Infinity;
    const gap = t < start ? start - t : t > end ? t - end : 0;
    return gap / 86400000;
  }

  function addSection(title) {
    const el = document.createElement("div");
    el.className = "move-dialog-section";
    el.textContent = title;
    list.appendChild(el);
  }

  function addRow(ev) {
    const el = document.createElement("div");
    el.className = "move-dialog-row";
    el.setAttribute("role", "option");
    const name = document.createElement("span");
    name.textContent = ev.label;
    const count = document.createElement("span");
    count.className = "count";
    count.textContent = ev.live_count;
    el.append(name, count);
    el.addEventListener("click", () => pick(ev.id));
    rows.push({ el, id: ev.id });
    list.appendChild(el);
  }

  function addNote(text) {
    const el = document.createElement("div");
    el.className = "move-dialog-empty";
    el.textContent = text;
    list.appendChild(el);
  }

  function setActive(i) {
    if (active >= 0 && rows[active]) rows[active].el.classList.remove("active");
    active = rows.length ? Math.max(0, Math.min(i, rows.length - 1)) : -1;
    if (active >= 0) {
      rows[active].el.classList.add("active");
      rows[active].el.scrollIntoView({ block: "nearest" });
    }
  }

  function render() {
    list.innerHTML = "";
    rows = [];
    active = -1;
    const terms = words(search.value);
    const candidates = events.filter((ev) => !excluded.has(ev.id));

    if (terms.length) {
      const found = candidates.filter((ev) => matches(ev, terms));
      found.slice(0, RENDER_MAX).forEach(addRow);
      if (!found.length) addNote("No albums match. Type a new album name below to create one.");
      else if (found.length > RENDER_MAX) addNote(`${found.length - RENDER_MAX} more -- keep typing to narrow.`);
      setActive(0);
      return;
    }

    const recent = readRecent()
      .map((id) => byId.get(id))
      .filter((ev) => ev && !excluded.has(ev.id))
      .slice(0, RECENT_MAX);
    if (recent.length) {
      addSection("Recent");
      recent.forEach(addRow);
    }

    const shown = new Set(recent.map((ev) => ev.id));
    const near = candidates
      .filter((ev) => !shown.has(ev.id))
      .map((ev) => ({ ev, d: daysFromNear(ev) }))
      .filter((x) => x.d <= SUGGEST_DAYS)
      .sort((a, b) => a.d - b.d)
      .slice(0, SUGGEST_MAX)
      .map((x) => x.ev);
    if (near.length) {
      addSection(`Near ${nearDate.slice(0, 10)}`);
      near.forEach(addRow);
    }

    addSection("All albums");
    candidates.slice(0, RENDER_MAX).forEach(addRow);
    if (candidates.length > RENDER_MAX) addNote(`${candidates.length - RENDER_MAX} more -- type to search.`);
  }

  async function open(mediaType, fileIds = []) {
    search.value = "";
    newName.value = "";
    events = [];
    nearDate = null;
    excluded = new Set();
    list.innerHTML = "";
    dialog.hidden = false;
    search.focus();
    try {
      let url = `/api/events?media_type=${encodeURIComponent(mediaType)}`;
      if (fileIds.length) url += `&file_ids=${fileIds.join(",")}`;
      const data = await (await fetch(url)).json();
      if (Array.isArray(data)) {
        events = data;
      } else {
        events = data.events;
        nearDate = data.near_date;
        excluded = new Set(data.current_event_ids);
      }
    } catch (e) {
      // leave the list empty if this fails; creating a new album still works
    }
    byId = new Map(events.map((ev) => [ev.id, ev]));
    render();
    return new Promise((resolve) => {
      resolvePromise = resolve;
    });
  }

  function close(result) {
    dialog.hidden = true;
    if (resolvePromise) {
      resolvePromise(result);
      resolvePromise = null;
    }
  }

  function pick(eventId) {
    rememberRecent(eventId);
    close({ eventId });
  }

  function confirmChoice() {
    const label = newName.value.trim();
    if (label) {
      close({ newLabel: label });
    } else if (active >= 0) {
      pick(rows[active].id);
    }
  }

  search.addEventListener("input", render);
  search.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive(active + 1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive(active - 1);
    } else if (e.key === "Enter") {
      e.preventDefault();
      confirmChoice();
    } else if (e.key === "Escape") {
      close(null);
    }
  });
  newName.addEventListener("keydown", (e) => {
    if (e.key === "Enter") confirmChoice();
  });
  confirmBtn.addEventListener("click", confirmChoice);
  cancelBtn.addEventListener("click", () => close(null));
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog) close(null);
  });

  return { open };
})();
