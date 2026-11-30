const state = {
  settings: null,
  artistCache: {},
  candidates: [],
  selectedCandidateIdx: 0,
  albumArtists: [], // [{name, ncm_id, ncm_name, unlinked}]
  tracks: [],       // TrackMeta[]
  localFiles: [],   // LocalAudioFile[]
  webCovers: [],    // CoverCandidate[]
  localCovers: [],  // CoverCandidate[]
  selectedCover: null,
  processedCover: null,
  coverMode: "auto",
  bandcampDesc: "",
  artistPickerTarget: null, // { type: 'album', index } | { type: 'track', trackIndex, artistIndex }
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);

function fmtDuration(sec) {
  if (!sec && sec !== 0) return "-";
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function playDoneBeep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    [523.25, 659.25, 783.99].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      gain.gain.value = 0.08;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(ctx.currentTime + idx * 0.14);
      osc.stop(ctx.currentTime + idx * 0.14 + 0.12);
    });
  } catch (_) {}
}

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  if (!res.ok) {
    const errText = await res.text();
    throw new Error(errText || `HTTP ${res.status}`);
  }
  return res.json();
}

// ---------- Init & Settings ----------
async function init() {
  state.settings = await api("/api/settings");
  state.artistCache = await api("/api/artist-cache");
  $("fGenres").value = state.settings.default_genre || "电子";
  $("fLanguage").value = state.settings.default_language || "纯音乐";
}

function bindArtistFromCache(name) {
  const key = (name || "").trim().toLowerCase();
  const cached = state.artistCache[key];
  if (cached) {
    return {
      name: name.trim(),
      ncm_id: cached.ncm_id,
      ncm_name: cached.ncm_name,
      unlinked: false,
    };
  }
  return { name: name.trim(), ncm_id: null, ncm_name: null, unlinked: false };
}

// ---------- Step 1: Search Metadata ----------
async function doSearch() {
  const album = $("searchAlbum").value.trim();
  const artist = $("searchArtist").value.trim();
  if (!album) {
    alert("请输入专辑名");
    return;
  }
  $("btnSearch").disabled = true;
  $("searchStatus").textContent = "正在并发检索 Discogs（首版优先）、Bandcamp、MusicBrainz / Spotify...";
  $("searchErrors").classList.add("hidden");

  try {
    const qs = new URLSearchParams({ album, artist });
    const data = await api(`/api/metadata/search?${qs.toString()}`);
    state.candidates = data.candidates || [];
    state.webCovers = data.covers || [];

    const rym = $("rymLink");
    rym.href = data.rym_search_url;
    rym.classList.remove("hidden");

    if (data.errors && data.errors.length) {
      $("searchErrors").textContent = "部分平台提示：" + data.errors.join(" | ");
      $("searchErrors").classList.remove("hidden");
    }

    // Check if any Bandcamp candidate has description
    const bc = state.candidates.find((c) => c.platform === "Bandcamp" && c.description);
    state.bandcampDesc = bc ? bc.description : "";
    $("btnUseBandcampDesc").classList.toggle("hidden", !state.bandcampDesc);

    renderCandidates();

    if (data.date_resolution) {
      const dr = data.date_resolution;
      $("dateResolutionBanner").innerHTML =
        `<strong>📅 发行日期推算结果：</strong>${dr.final_date || "未知"} &nbsp;—&nbsp; ${dr.note}`;
      $("dateResolutionBanner").classList.remove("hidden");
    } else {
      $("dateResolutionBanner").classList.add("hidden");
    }

    if (data.recommended_sources && data.recommended_sources.length) {
      $("fSources").value = data.recommended_sources.join("\n");
    }

    if (state.candidates.length) {
      applyCandidate(data.recommended_index || 0, data.date_resolution?.final_date);
      $("searchStatus").textContent = `共找到 ${state.candidates.length} 个候选版本，已默认采用最优首版。`;
    } else {
      $("searchStatus").textContent = "未检索到候选版本，你可以直接手动填写或在步骤 ② 导入本地音频。";
    }

    renderCoverPool();
    probeWebCovers();
  } catch (e) {
    $("searchStatus").textContent = "检索失败：" + e.message;
  } finally {
    $("btnSearch").disabled = false;
  }
}

function renderCandidates() {
  const body = $("candidatesBody");
  if (!state.candidates.length) {
    $("candidatesWrap").classList.add("hidden");
    return;
  }
  $("candidatesWrap").classList.remove("hidden");
  body.innerHTML = "";

  state.candidates.forEach((c, idx) => {
    const tr = document.createElement("tr");
    if (idx === state.selectedCandidateIdx) tr.classList.add("selected-row");
    tr.innerHTML = `
      <td><strong>${c.platform}</strong><div style="font-size:11px;color:#667085">${c.edition_note || ""}</div></td>
      <td>${c.title}</td>
      <td>${(c.artists || []).join(", ")}</td>
      <td>${c.release_date || "-"}</td>
      <td>${c.label || "-"}</td>
      <td>${c.release_type} <span style="font-size:11px;color:#94a3b8">${c.raw_type || ""}</span></td>
      <td>${(c.tracks || []).length}</td>
      <td><a href="${c.url}" target="_blank" rel="noopener">查看</a></td>
      <td><button class="btn btn-secondary btn-xs" data-idx="${idx}">选用</button></td>
    `;
    tr.querySelector("button").addEventListener("click", () => applyCandidate(idx));
    body.appendChild(tr);
  });
}

function applyCandidate(idx, overrideDate = null) {
  const c = state.candidates[idx];
  if (!c) return;
  state.selectedCandidateIdx = idx;
  renderCandidates();

  $("fTitle").value = c.title || "";
  $("fType").value = c.release_type || "专辑";
  $("fCompany").value = c.label || "";
  $("fDate").value = overrideDate || c.release_date || "";
  $("fIsVA").checked = !!c.is_various_artists;

  state.albumArtists = (c.artists || []).map((name) => bindArtistFromCache(name));
  renderAlbumArtists();

  // Map tracks & apply artist cache to track-level artists
  state.tracks = (c.tracks || []).map((t) => ({
    ...t,
    artists: (t.artists || []).map((a) => bindArtistFromCache(a.name)),
  }));
  renderTracks();

  // If user chose another candidate explicitly, keep highest-priority source or prepend its URL
  if (!overrideDate && c.url) {
    const existing = $("fSources").value.trim();
    if (!existing) $("fSources").value = c.url;
  }
}

function renderAlbumArtists() {
  const wrap = $("albumArtistsList");
  wrap.innerHTML = "";
  state.albumArtists.forEach((a, idx) => {
    const chip = document.createElement("span");
    const cls = a.unlinked ? "unlinked" : a.ncm_id ? "bound" : "";
    chip.className = `artist-chip ${cls}`;
    const statusText = a.unlinked
      ? "(纯文本)"
      : a.ncm_id
      ? `(ID: ${a.ncm_id})`
      : "(未绑定ID)";
    chip.innerHTML = `
      <span>${a.name} <strong>${statusText}</strong></span>
      <button class="chip-btn" title="检索网易云艺人ID">🔍</button>
      <button class="chip-btn" title="切换未关联纯文本">灰</button>
      <button class="chip-btn" title="移除">✕</button>
    `;
    const btns = chip.querySelectorAll("button");
    btns[0].addEventListener("click", () => openArtistPicker({ type: "album", index: idx }, a.name));
    btns[1].addEventListener("click", () => {
      a.unlinked = !a.unlinked;
      if (a.unlinked) a.ncm_id = null;
      renderAlbumArtists();
    });
    btns[2].addEventListener("click", () => {
      state.albumArtists.splice(idx, 1);
      renderAlbumArtists();
    });
    wrap.appendChild(chip);
  });
}

// ---------- Step 2: Audio Scan & Track Table ----------
async function scanAudio() {
  const folder_path = $("audioFolder").value.trim();
  if (!folder_path) {
    alert("请粘贴本地音频文件夹路径");
    return;
  }
  $("btnScanAudio").disabled = true;
  $("audioWarnings").classList.add("hidden");

  try {
    const data = await api("/api/audio/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ folder_path, tracks: state.tracks }),
    });
    state.localFiles = data.files || [];
    state.tracks = (data.matched_tracks || []).map((t) => ({
      ...t,
      artists: (t.artists || []).map((a) =>
        a.ncm_id ? a : bindArtistFromCache(a.name)
      ),
    }));
    state.localCovers = data.local_covers || [];

    if (data.warnings && data.warnings.length) {
      $("audioWarnings").innerHTML = data.warnings.map((w) => `<div>⚠️ ${w}</div>`).join("");
      $("audioWarnings").classList.remove("hidden");
    }

    renderTracks();
    renderCoverPool();
  } catch (e) {
    alert("扫描失败：" + e.message);
  } finally {
    $("btnScanAudio").disabled = false;
  }
}

function renderTracks() {
  const body = $("tracksBody");
  if (!state.tracks.length) {
    body.innerHTML = `<tr><td colspan="8" class="empty-cell">暂无曲目</td></tr>`;
    return;
  }
  body.innerHTML = "";
  state.tracks.forEach((t, idx) => {
    const tr = document.createElement("tr");

    // Confidence display
    let confHtml = "-";
    if (t.file_path) {
      const pct = Math.round((t.match_confidence || 1) * 100);
      const cls = pct >= 70 ? "conf-high" : pct >= 45 ? "conf-mid" : "conf-low";
      confHtml = `<span class="${cls}">${pct}%</span>`;
    }

    // Track artist chips
    const artNames = (t.artists || [])
      .map((a) => `${a.name}${a.ncm_id ? `[${a.ncm_id}]` : ""}`)
      .join(", ");

    // Local file select options
    const fileOpts = [`<option value="">-- 未绑定音频 --</option>`]
      .concat(
        state.localFiles.map(
          (f) =>
            `<option value="${f.file_path.replace(/"/g, "&quot;")}" ${
              t.file_path === f.file_path ? "selected" : ""
            }>D${f.disc} ${f.file_name} (${fmtDuration(f.duration_sec)})</option>`
        )
      )
      .join("");

    tr.innerHTML = `
      <td><input type="number" min="1" value="${t.disc || 1}" style="width:52px" data-k="disc" /></td>
      <td><input type="number" min="1" value="${t.track_number || idx + 1}" style="width:52px" data-k="track_number" /></td>
      <td><input type="text" value="${(t.title || "").replace(/"/g, "&quot;")}" data-k="title" /></td>
      <td>${fmtDuration(t.duration_sec)}</td>
      <td>
        <div style="display:flex;gap:4px;align-items:center;">
          <input type="text" value="${artNames.replace(/"/g, "&quot;")}" placeholder="继承专辑艺人" readonly style="font-size:12px;background:#f8fafc;" />
          <button class="btn btn-secondary btn-xs" data-act="edit-tr-artist" title="精准绑定单曲艺人ID">🔍</button>
        </div>
      </td>
      <td>
        ${
          state.localFiles.length
            ? `<select data-k="file_path" style="font-size:12px">${fileOpts}</select>`
            : `<span style="font-size:12px;color:#94a3b8">${t.file_name || "未导入本地音频"}</span>`
        }
      </td>
      <td>${confHtml}</td>
      <td><button class="btn btn-secondary btn-xs" data-act="del">✕</button></td>
    `;

    tr.querySelectorAll("input[data-k]").forEach((inp) => {
      inp.addEventListener("change", () => {
        const k = inp.dataset.k;
        t[k] = k === "title" ? inp.value : parseInt(inp.value, 10) || 1;
      });
    });
    const sel = tr.querySelector("select[data-k='file_path']");
    if (sel) {
      sel.addEventListener("change", () => {
        t.file_path = sel.value || null;
        const found = state.localFiles.find((f) => f.file_path === t.file_path);
        t.file_name = found ? found.file_name : null;
        t.file_duration_sec = found ? found.duration_sec : null;
        t.match_confidence = t.file_path ? 1.0 : null;
        renderTracks();
      });
    }
    tr.querySelector("[data-act='edit-tr-artist']").addEventListener("click", () => {
      const currentName = t.artists && t.artists[0] ? t.artists[0].name : "";
      openArtistPicker({ type: "track", trackIndex: idx }, currentName);
    });
    tr.querySelector("[data-act='del']").addEventListener("click", () => {
      state.tracks.splice(idx, 1);
      renderTracks();
    });
    body.appendChild(tr);
  });
}

// ---------- Step 3: Covers & 1:1 Processing ----------
function getAllCovers() {
  return [...state.webCovers, ...state.localCovers];
}

async function probeWebCovers() {
  for (const cov of state.webCovers) {
    if (cov.width && cov.height) continue;
    try {
      const info = await api(`/api/cover/probe?url=${encodeURIComponent(cov.url)}`);
      cov.width = info.width;
      cov.height = info.height;
      cov.ratio = info.ratio;
      cov.warning = info.warning;
      renderCoverPool();
    } catch (_) {}
  }
}

function renderCoverPool() {
  const grid = $("coverGrid");
  const all = getAllCovers();
  if (!all.length) {
    grid.innerHTML = `<div class="empty-cell">暂无封面候选</div>`;
    return;
  }
  grid.innerHTML = "";
  all.forEach((c) => {
    const item = document.createElement("div");
    item.className = `cover-item ${state.selectedCover && state.selectedCover.id === c.id ? "active" : ""}`;
    const dims = c.width && c.height ? `${c.width}×${c.height} (${c.ratio}:1)` : "探测尺寸中...";
    item.innerHTML = `
      <div class="cover-thumb-wrap">
        <img src="${c.preview_url}" alt="${c.source}" loading="lazy" />
        <button class="zoom-btn" title="查看原图">🔍 原图</button>
      </div>
      <div class="cover-info">
        <div class="cover-source">${c.source}</div>
        <div class="cover-dims">${dims}</div>
        ${c.warning ? `<div class="cover-warn">${c.warning}</div>` : ""}
      </div>
    `;
    item.querySelector(".zoom-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      openLightbox(c.preview_url, `${c.source} · ${c.label || ""} · ${dims}`);
    });
    item.addEventListener("click", () => selectCover(c, "auto"));
    grid.appendChild(item);
  });
}

async function selectCover(cover, mode = "auto") {
  state.selectedCover = cover;
  state.coverMode = mode;
  renderCoverPool();

  $("processedCoverBox").innerHTML = `<span class="empty-cell">正在生成 1:1 封面...</span>`;
  try {
    const res = await api("/api/cover/process", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        cover_id: cover.id,
        url: cover.url || null,
        local_path: cover.local_path || null,
        mode,
      }),
    });
    state.processedCover = res;
    $("processedCoverBox").innerHTML = `<img src="${res.preview_url}&t=${Date.now()}" alt="1:1 成品" />`;
    $("coverModeBtns").classList.remove("hidden");
    $("coverModeBtns").querySelectorAll("button").forEach((b) => {
      const m = b.dataset.mode;
      b.classList.toggle("btn-active", m === mode || (mode === "auto" && m === "auto"));
    });
    const modeLabel = { stretch: "拉伸 1:1", pad_black: "黑底填充", pad_white: "白底填充" }[res.applied_mode] || res.applied_mode;
    $("coverMetaInfo").innerHTML = `
      <div>原图：${res.orig_width}×${res.orig_height} → 输出：<strong>${res.final_width}×${res.final_height}</strong>（${modeLabel}）</div>
      ${res.warning ? `<div class="cover-warn">⚠️ ${res.warning}</div>` : ""}
    `;
  } catch (e) {
    $("processedCoverBox").innerHTML = `<span class="cover-warn">处理失败: ${e.message}</span>`;
  }
}

function openLightbox(src, caption) {
  $("lightboxImg").src = src;
  $("lightboxCaption").textContent = caption;
  $("lightboxModal").classList.remove("hidden");
}

// ---------- NCM Artist Picker Modal ----------
function openArtistPicker(target, initialQuery = "") {
  state.artistPickerTarget = target;
  $("ncmArtistQuery").value = initialQuery || "";
  $("ncmArtistResults").innerHTML = `<div class="empty-cell">输入艺人名或网易云艺人 ID 点击搜索</div>`;
  $("artistModal").classList.remove("hidden");
  if (initialQuery) searchNcmArtists();
}

async function searchNcmArtists() {
  const q = $("ncmArtistQuery").value.trim();
  if (!q) return;
  $("ncmArtistResults").innerHTML = `<div class="empty-cell">检索网易云艺人中...</div>`;
  try {
    const list = await api(`/api/ncm/artists?q=${encodeURIComponent(q)}`);
    if (!list.length) {
      $("ncmArtistResults").innerHTML = `<div class="empty-cell">未找到匹配艺人，可尝试直接粘贴网易云数字 ID 或勾选未关联纯文本</div>`;
      return;
    }
    $("ncmArtistResults").innerHTML = "";
    list.forEach((c) => {
      const row = document.createElement("div");
      row.className = "artist-result-row";
      const works = c.sample_works && c.sample_works.length ? `代表作：${c.sample_works.join(" / ")}` : `专辑数：${c.album_size}`;
      row.innerHTML = `
        <img src="${c.avatar || ""}" alt="" />
        <div class="artist-result-info">
          <div class="artist-result-name">${c.name} <span style="font-size:12px;color:#667085">ID: ${c.id}</span></div>
          <div class="artist-result-sub">${works}</div>
          <div class="artist-result-sub"><a href="${c.url}" target="_blank" rel="noopener">打开网易云艺人主页核实 ↗</a></div>
        </div>
        <button class="btn btn-primary btn-sm">选择并记忆</button>
      `;
      row.querySelector("button").addEventListener("click", () => bindSelectedNcmArtist(c));
      $("ncmArtistResults").appendChild(row);
    });
  } catch (e) {
    $("ncmArtistResults").innerHTML = `<div class="cover-warn">检索出错: ${e.message}</div>`;
  }
}

async function bindSelectedNcmArtist(candidate) {
  const tgt = state.artistPickerTarget;
  if (!tgt) return;

  let aliasName = candidate.name;
  if (tgt.type === "album") {
    const item = state.albumArtists[tgt.index];
    aliasName = item.name || candidate.name;
    item.ncm_id = candidate.id;
    item.ncm_name = candidate.name;
    item.unlinked = false;
    renderAlbumArtists();
  } else if (tgt.type === "track") {
    const trk = state.tracks[tgt.trackIndex];
    aliasName = (trk.artists && trk.artists[0] && trk.artists[0].name) || candidate.name;
    trk.artists = [{ name: aliasName, ncm_id: candidate.id, ncm_name: candidate.name, unlinked: false }];
    renderTracks();
  }

  // Persist to local artist cache
  const qs = new URLSearchParams({
    alias: aliasName,
    ncm_id: candidate.id,
    ncm_name: candidate.name,
  });
  const res = await api(`/api/artist-cache?${qs.toString()}`, { method: "POST" });
  state.artistCache = res.cache || state.artistCache;
  $("artistModal").classList.add("hidden");
}

// ---------- Step 4: Autofill ----------
async function startAutofill() {
  const title = $("fTitle").value.trim();
  if (!title) {
    alert("请先填写专辑名");
    return;
  }
  const payload = {
    title,
    subtitle: $("fSubtitle").value.trim(),
    translated_title: $("fTransTitle").value.trim(),
    album_type: $("fType").value,
    artists: state.albumArtists,
    company: $("fCompany").value.trim(),
    release_date: $("fDate").value.trim(),
    language: $("fLanguage").value.trim(),
    genres: $("fGenres").value
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean),
    description: $("fDesc").value.trim(),
    cover_path: state.processedCover ? state.processedCover.processed_path : null,
    tracks: state.tracks,
    sources: $("fSources").value
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean),
    remark: $("fRemark").value.trim(),
    is_various_artists: $("fIsVA").checked,
  };

  $("btnStartAutofill").disabled = true;
  try {
    await api("/api/upload/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    startPollingStatus();
  } catch (e) {
    alert("启动填表失败：" + e.message);
    $("btnStartAutofill").disabled = false;
  }
}

function startPollingStatus() {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(async () => {
    try {
      const st = await api("/api/upload/status");
      $("progressBar").style.width = `${st.progress || 0}%`;
      $("uploadLogs").textContent = (st.logs || []).join("\n") || "执行中...";
      $("uploadLogs").scrollTop = $("uploadLogs").scrollHeight;

      if (["ready_for_review", "waiting_login", "error"].includes(st.status)) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        $("btnStartAutofill").disabled = false;
        if (st.status === "ready_for_review") {
          playDoneBeep();
        }
      }
    } catch (_) {}
  }, 1000);
}

// ---------- Settings Modal ----------
async function openSettingsModal() {
  const s = await api("/api/settings");
  state.settings = s;
  $("sDiscogsToken").value = s.discogs_token || "";
  $("sThreshold").value = s.cover_stretch_threshold || 1.15;
  $("sDefaultGenre").value = s.default_genre || "电子";
  $("sDefaultLang").value = s.default_language || "纯音乐";
  $("sSpotifyId").value = s.spotify_client_id || "";
  $("sSpotifySecret").value = s.spotify_client_secret || "";

  state.artistCache = await api("/api/artist-cache");
  renderArtistCache();
  $("settingsModal").classList.remove("hidden");
}

function renderArtistCache() {
  const wrap = $("artistCacheList");
  const entries = Object.entries(state.artistCache || {});
  if (!entries.length) {
    wrap.innerHTML = `<div class="empty-cell">尚无记忆记录，绑定艺人 ID 后会自动记住</div>`;
    return;
  }
  wrap.innerHTML = "";
  entries.forEach(([key, val]) => {
    const row = document.createElement("div");
    row.className = "cache-row";
    row.innerHTML = `
      <span><strong>${val.alias}</strong> → ${val.ncm_name} (ID: ${val.ncm_id})</span>
      <button class="btn btn-secondary btn-xs">删除</button>
    `;
    row.querySelector("button").addEventListener("click", async () => {
      const res = await api(`/api/artist-cache?alias=${encodeURIComponent(key)}`, { method: "DELETE" });
      state.artistCache = res.cache || {};
      renderArtistCache();
    });
    wrap.appendChild(row);
  });
}

async function saveSettings() {
  const payload = {
    discogs_token: $("sDiscogsToken").value.trim(),
    spotify_client_id: $("sSpotifyId").value.trim(),
    spotify_client_secret: $("sSpotifySecret").value.trim(),
    cover_stretch_threshold: parseFloat($("sThreshold").value) || 1.15,
    cover_min_size: 600,
    default_genre: $("sDefaultGenre").value.trim() || "电子",
    default_language: $("sDefaultLang").value.trim() || "纯音乐",
    playwright_headless: false,
  };
  state.settings = await api("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  $("fGenres").value = state.settings.default_genre;
  $("fLanguage").value = state.settings.default_language;
  $("settingsModal").classList.add("hidden");
  alert("设置已保存！");
}

// ---------- Event Listeners ----------
$("btnSearch").addEventListener("click", doSearch);
$("searchAlbum").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });
$("searchArtist").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });

$("btnAddArtist").addEventListener("click", () => {
  const v = $("newArtistInput").value.trim();
  if (!v) return;
  if (/^\d+$/.test(v)) {
    state.albumArtists.push({ name: `ID:${v}`, ncm_id: v, ncm_name: `ID:${v}`, unlinked: false });
  } else {
    state.albumArtists.push(bindArtistFromCache(v));
  }
  $("newArtistInput").value = "";
  renderAlbumArtists();
});

$("btnUseBandcampDesc").addEventListener("click", () => {
  $("fDesc").value = state.bandcampDesc;
});

$("btnScanAudio").addEventListener("click", scanAudio);
$("btnAddTrack").addEventListener("click", () => {
  state.tracks.push({
    disc: 1,
    track_number: state.tracks.length + 1,
    title: "",
    artists: [],
  });
  renderTracks();
});

$("coverModeBtns").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-mode]");
  if (!btn || !state.selectedCover) return;
  selectCover(state.selectedCover, btn.dataset.mode);
});

$("btnStartAutofill").addEventListener("click", startAutofill);
$("btnOpenLogin").addEventListener("click", async () => {
  await api("/api/upload/open-login", { method: "POST" });
  startPollingStatus();
});

$("btnOpenSettings").addEventListener("click", openSettingsModal);
$("btnSaveSettings").addEventListener("click", saveSettings);
$("closeSettingsModal").addEventListener("click", () => $("settingsModal").classList.add("hidden"));

$("btnSearchNcmArtist").addEventListener("click", searchNcmArtists);
$("ncmArtistQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") searchNcmArtists(); });
$("closeArtistModal").addEventListener("click", () => $("artistModal").classList.add("hidden"));
$("closeLightbox").addEventListener("click", () => $("lightboxModal").classList.add("hidden"));
$("lightboxModal").addEventListener("click", (e) => {
  if (e.target === $("lightboxModal")) $("lightboxModal").classList.add("hidden");
});

init();
