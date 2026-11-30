const NCM_LANGUAGES = [
  "纯音乐",
  "未知",
  "英语",
  "华语",
  "日语",
  "韩语",
  "德语",
  "法语",
  "西班牙语",
  "葡萄牙语",
  "意大利语",
  "印地语",
  "俄语",
  "泰语",
  "其他",
];

// NetEase Cloud Music wiki/add-album official genres (UI shows Chinese only; "电子" placed first)
const NCM_GENRES = [
  "电子",
  "民谣",
  "流行",
  "中国传统特色",
  "新世纪",
  "轻音乐",
  "摇滚",
  "爵士",
  "原声带",
  "世界音乐",
  "另类/独立",
  "嘻哈说唱",
  "古典",
  "R&B",
  "儿童",
  "放克",
  "蓝调",
  "金属",
  "雷鬼",
  "拉丁音乐",
  "乡村",
  "二次元",
  "国风",
  "慢摇DJ",
  "纯演奏音乐",
  "朋克",
];

const VA_NCM_ID = "104700";

const state = {
  settings: null,
  artistCache: {},
  candidates: [],
  selectedCandidateIdx: 0,
  albumArtists: [], // [{name, ncm_id, ncm_name, unlinked}]
  albumGenres: ["电子"],
  tracks: [], // TrackMeta[]
  localFiles: [], // LocalAudioFile[]
  unmatchedFiles: [], // LocalAudioFile[]
  hasScannedAudio: false,
  webCovers: [], // CoverCandidate[]
  localCovers: [], // CoverCandidate[]
  selectedCover: null,
  processedCover: null,
  coverMode: "auto",
  bandcampDesc: "",
  artistPickerTarget: null,
  artistSearchQuery: "",
  artistSearchPage: 1,
  artistSearchTotalPages: 1,
  artistSearchTotal: 0,
  pendingAutofillPayload: null,
  trackGenreTargetIdx: null,
  trackGenreTemp: [],
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);

function autoResizeTextarea(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.max(el.scrollHeight, 34)}px`;
}

// ---------- Standard Track Title Capitalization (4 Modes incl. RYM Rules) ----------
const RYM_MINOR_WORDS = new Set([
  // 2.1 Articles
  "a", "an", "the",
  // 2.2 Coordinating conjunctions
  "and", "but", "or", "nor", "for", "yet", "so",
  // 2.3 Short prepositions (<= 3 letters) & 2.4 infinitive 'to'
  "as", "at", "by", "in", "of", "on", "to",
  // 2.3.1-2.3.2 & 3.4 Special lowercase forms
  "vs", "vs.", "v.", "versus", "etc", "etc.", "o'", "'n'", "n'", "'n",
]);

const RYM_ALWAYS_LOWER_EVEN_AT_END = new Set(["etc", "etc."]);

const RYM_KNOWN_ACRONYMS = new Set([
  "DJ", "EP", "LP", "UK", "USA", "NYC", "VIP", "BPM", "OST",
  "IDM", "EDM", "DIY", "AKA", "TV", "FM", "CD", "VHS", "VR",
  "WAV", "FLAC", "MP3", "MIDI", "BBQ", "UFO", "FBI", "CIA", "NASA",
]);

const ROMAN_NUMERAL_RE = /^(?:I{2,3}|IV|VI{1,3}|IX|XI{1,3}|XII|XIV|XV|XVI|XVII|XVIII|XIX|XX)$/i;
const DOTTED_ACRONYM_RE = /^(?:[A-Za-z]\.){2,}[A-Za-z]?$/;
const FILE_EXT_RE = /^(.+)\.(wav|flac|mp3|aiff|ogg|m4a|zip|exe|txt|jpg|png|gif|mov|mp4|pdf)$/i;

function capFirstLetter(word) {
  const lower = word.toLowerCase();
  return lower.replace(/[a-zA-Z\u00C0-\u024F]/, (ch) => ch.toUpperCase());
}

function formatWordTitleAll(word) {
  if (!word) return word;
  // Split hyphenated compounds so each part gets capitalized (e.g. Hi-Tech, Drive-In)
  return word
    .split("-")
    .map((part) => capFirstLetter(part))
    .join("-");
}

function formatRymSegment(seg, sourceIsUniformCase) {
  // Split into whitespace & non-whitespace tokens so spacing is preserved exactly
  const rawTokens = seg.split(/(\s+)/);
  // Identify indices of word-bearing tokens (ignoring pure whitespace/punctuation)
  const wordIndices = [];
  rawTokens.forEach((tok, i) => {
    if (/[a-zA-Z0-9\u00C0-\u024F]/.test(tok)) {
      wordIndices.push(i);
    }
  });
  if (!wordIndices.length) return seg;

  const firstIdx = wordIndices[0];
  const lastIdx = wordIndices[wordIndices.length - 1];

  const transformSinglePart = (part, forceCap, origPart) => {
    if (!part) return part;
    // Strip leading/trailing non-word punctuation (e.g. quotes, commas) while keeping inner apostrophes/dots
    const m = part.match(/^([^a-zA-Z0-9\u00C0-\u024F']*)(.*?)([^a-zA-Z0-9\u00C0-\u024F'.]*)$/);
    if (!m) return part;
    const [, lead, core, trail] = m;
    if (!core) return part;

    const lowerCore = core.toLowerCase();
    const upperCore = core.toUpperCase();

    // 3.9 File names with extensions (e.g. Whatever.wav -> keep extension lowercase)
    const extMatch = core.match(FILE_EXT_RE);
    if (extMatch) {
      const base = extMatch[1];
      const ext = extMatch[2].toLowerCase();
      return lead + (forceCap ? capFirstLetter(base) : base.toLowerCase()) + "." + ext + trail;
    }

    // 2.3.2 etc. stays lowercase even at end of title
    if (RYM_ALWAYS_LOWER_EVEN_AT_END.has(lowerCore)) {
      return lead + lowerCore + trail;
    }

    // 3.3 Dotted acronyms (R.E.M., U.S.A., R.O.C.K., N.W.A)
    if (DOTTED_ACRONYM_RE.test(core)) {
      return lead + upperCore + trail;
    }

    // 3.7 Roman numerals (II, III, IV, VI, VII, VIII, IX, XI, XII...)
    if (ROMAN_NUMERAL_RE.test(core)) {
      return lead + upperCore + trail;
    }

    // 3.6 CamelCase or intentional mixed case in non-uniform source (e.g. SpaceGhostPurrp, iTunes)
    if (!sourceIsUniformCase && /[a-z][A-Z]/.test(origPart || core)) {
      return lead + (origPart || core) + trail;
    }

    // 3.3 Known all-caps acronyms (or short uppercase acronyms preserved from mixed-case source)
    if (RYM_KNOWN_ACRONYMS.has(upperCore)) {
      return lead + upperCore + trail;
    }
    if (!sourceIsUniformCase && /^[A-Z]{2,4}$/.test(origPart || core) && !RYM_MINOR_WORDS.has(lowerCore)) {
      return lead + upperCore + trail;
    }

    // 2.1-2.4 & 3.4 Minor words (lowercase unless first/last word of segment)
    if (!forceCap && RYM_MINOR_WORDS.has(lowerCore)) {
      return lead + lowerCore + trail;
    }

    // 3.4 Leading apostrophe contractions like 'n' when forced or 'til
    if (core.startsWith("'") && core.length > 1) {
      return lead + "'" + capFirstLetter(core.slice(1)) + trail;
    }

    return lead + capFirstLetter(core) + trail;
  };

  for (const idx of wordIndices) {
    const tok = rawTokens[idx];
    const isSegFirst = idx === firstIdx;
    const isSegLast = idx === lastIdx;

    if (tok.includes("-")) {
      // 3.2 Hyphenated compounds: capitalize each part unless minor (first/last of segment always capped)
      const parts = tok.split("-");
      rawTokens[idx] = parts
        .map((p, pIdx) => {
          const forceCap = (isSegFirst && pIdx === 0) || (isSegLast && pIdx === parts.length - 1);
          return transformSinglePart(p, forceCap, p);
        })
        .join("-");
    } else {
      rawTokens[idx] = transformSinglePart(tok, isSegFirst || isSegLast, tok);
    }
  }

  return rawTokens.join("");
}

function formatTrackTitle(rawTitle, mode) {
  const text = String(rawTitle || "");
  if (!text.trim()) return text;

  if (mode === "lower") {
    return text.toLowerCase();
  }
  if (mode === "upper") {
    return text.toUpperCase();
  }
  if (mode === "title_all") {
    return text
      .split(/(\s+|[:?!()[\]"—–/])/)
      .map((part) => (/[a-zA-Z\u00C0-\u024F]/.test(part) ? formatWordTitleAll(part) : part))
      .join("");
  }
  if (mode === "title_rym") {
    // Check if source title is uniformly all-caps or all-lowercase (no reliable case hints)
    const letters = text.replace(/[^a-zA-Z]/g, "");
    const sourceIsUniformCase =
      !letters || letters === letters.toUpperCase() || letters === letters.toLowerCase();

    // 3.1 Major punctuation divisions: : ? ! — – ( ) [ ] " / and " - "
    const parts = text.split(/([:?!()[\]"—–/]|\s+-\s+)/);
    return parts
      .map((part, i) => (i % 2 === 1 ? part : formatRymSegment(part, sourceIsUniformCase)))
      .join("");
  }
  return text;
}

function applyTrackTitleFormat() {
  if (!state.tracks.length) {
    alert("当前曲目列表为空");
    return;
  }
  const mode = $("trackTitleFormatSelect").value || "title_all";
  state.tracks.forEach((t) => {
    if (typeof t._orig_title !== "string") {
      t._orig_title = t.title || "";
    }
    t.title = formatTrackTitle(t._orig_title, mode);
  });
  $("btnRestoreOrigTitles").classList.remove("hidden");
  renderTracks();
}

function restoreOrigTrackTitles() {
  state.tracks.forEach((t) => {
    if (typeof t._orig_title === "string") {
      t.title = t._orig_title;
    }
  });
  $("btnRestoreOrigTitles").classList.add("hidden");
  renderTracks();
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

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
    let msg = errText || `HTTP ${res.status}`;
    try {
      const parsed = JSON.parse(errText);
      if (parsed && parsed.detail) msg = parsed.detail;
    } catch (_) {}
    throw new Error(msg);
  }
  return res.json();
}

// ---------- Form Options Setup ----------
function populateSelect(selectEl, items) {
  selectEl.innerHTML = items
    .map((v) => `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`)
    .join("");
}

function renderAlbumGenrePicker() {
  const disp = $("albumGenreDisplay");
  const dd = $("albumGenreDropdown");

  if (!state.albumGenres.length) {
    disp.innerHTML = `<span class="genre-placeholder">点击选择曲风（可多选）...</span>`;
  } else {
    disp.innerHTML = state.albumGenres
      .map(
        (g) =>
          `<span class="genre-tag">${escapeHtml(g)}<button type="button" data-rm="${escapeHtml(g)}" title="移除">✕</button></span>`
      )
      .join("");
    disp.querySelectorAll("button[data-rm]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const g = btn.dataset.rm;
        state.albumGenres = state.albumGenres.filter((x) => x !== g);
        renderAlbumGenrePicker();
        renderTracks();
      });
    });
  }

  dd.innerHTML = NCM_GENRES.map((g) => {
    const sel = state.albumGenres.includes(g);
    return `<button type="button" class="genre-opt ${sel ? "selected" : ""}" data-g="${escapeHtml(g)}">${escapeHtml(g)}</button>`;
  }).join("");

  dd.querySelectorAll("button[data-g]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const g = btn.dataset.g;
      if (state.albumGenres.includes(g)) {
        state.albumGenres = state.albumGenres.filter((x) => x !== g);
      } else {
        state.albumGenres.push(g);
      }
      renderAlbumGenrePicker();
      renderTracks();
    });
  });
}

// ---------- Init & Settings ----------
async function init() {
  populateSelect($("fLanguage"), NCM_LANGUAGES);
  populateSelect($("sDefaultLang"), NCM_LANGUAGES);
  populateSelect($("sDefaultGenre"), NCM_GENRES);

  state.settings = await api("/api/settings");
  state.artistCache = await api("/api/artist-cache");

  const defLang = state.settings.default_language || "纯音乐";
  $("fLanguage").value = NCM_LANGUAGES.includes(defLang) ? defLang : "纯音乐";

  const defGenre = state.settings.default_genre || "电子";
  state.albumGenres = NCM_GENRES.includes(defGenre) ? [defGenre] : ["电子"];
  renderAlbumGenrePicker();

  const defFmt = state.settings.default_title_format || "title_all";
  if ($("trackTitleFormatSelect")) {
    $("trackTitleFormatSelect").value = defFmt;
  }
}

function bindArtistFromCache(name) {
  const clean = (name || "").trim();
  const key = clean.toLowerCase();
  const cached = state.artistCache[key];
  if (cached) {
    return {
      name: clean,
      ncm_id: cached.ncm_id,
      ncm_name: cached.ncm_name,
      unlinked: false,
    };
  }
  return { name: clean, ncm_id: null, ncm_name: null, unlinked: true };
}

// ---------- Various Artists Lock Logic ----------
function applyVariousArtistsState(isVA) {
  $("fIsVA").checked = !!isVA;
  $("newArtistInput").disabled = !!isVA;
  $("btnAddArtist").disabled = !!isVA;
  $("vaLockedHint").classList.toggle("hidden", !isVA);

  if (isVA) {
    state.albumArtists = [
      {
        name: "Various Artists",
        ncm_id: VA_NCM_ID,
        ncm_name: "Various Artists",
        unlinked: false,
      },
    ];
    // Do NOT clear track artists; lock inheritance to false while allowing adding artists
    state.tracks.forEach((t) => {
      t.inherit_album_artists = false;
    });
  } else {
    state.tracks.forEach((t) => {
      if (t.inherit_album_artists === false && !(t.artists && t.artists.length)) {
        t.inherit_album_artists = true;
      }
    });
  }
  renderAlbumArtists();
  renderTracks();
}

async function parseDirectReleaseUrl() {
  const url = $("directReleaseUrl").value.trim();
  if (!url) {
    alert("请先粘贴 Discogs / Bandcamp / MusicBrainz / Spotify 专辑链接");
    return;
  }
  $("btnParseDirectUrl").disabled = true;
  $("searchStatus").textContent = "正在解析专辑直链...";
  try {
    const res = await api(`/api/metadata/parse-url?url=${encodeURIComponent(url)}`);
    if (res.candidate) {
      const existingIdx = state.candidates.findIndex((c) => c.url === res.candidate.url);
      if (existingIdx >= 0) {
        state.candidates[existingIdx] = res.candidate;
      } else {
        state.candidates.push(res.candidate);
      }
      if (res.candidate.platform === "Bandcamp" && res.candidate.description) {
        state.bandcampDesc = res.candidate.description;
        $("btnUseBandcampDesc").classList.remove("hidden");
      }
      if (res.cover && !state.webCovers.some((c) => c.url === res.cover.url)) {
        state.webCovers.push(res.cover);
        renderCoverPool();
        probeWebCovers();
      }
      renderCandidates();
      // Auto-apply if this is the first candidate in the list
      if (state.candidates.length === 1) {
        applyCandidate(0);
      }
      $("searchStatus").textContent = `已成功解析 ${res.candidate.platform} 专辑《${res.candidate.title}》并加入候选列表（点击“选用”即可套用）。`;
      $("directReleaseUrl").value = "";
    }
  } catch (e) {
    alert("解析专辑直链失败：" + e.message);
    $("searchStatus").textContent = "专辑直链解析失败：" + e.message;
  } finally {
    $("btnParseDirectUrl").disabled = false;
  }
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

    const bcLink = $("bcSearchLink");
    bcLink.href = `https://bandcamp.com/search?q=${encodeURIComponent(data.query || `${artist} ${album}`.trim())}&item_type=a`;
    bcLink.classList.remove("hidden");

    if (data.errors && data.errors.length) {
      $("searchErrors").innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <span>部分平台提示：${escapeHtml(data.errors.join(" | "))}</span>
          <button type="button" id="btnRetrySearch" class="btn btn-secondary btn-xs">🔄 重新检索</button>
        </div>
      `;
      $("btnRetrySearch").addEventListener("click", doSearch);
      $("searchErrors").classList.remove("hidden");
    }

    const bc = state.candidates.find((c) => c.platform === "Bandcamp" && c.description);
    state.bandcampDesc = bc ? bc.description : "";
    $("btnUseBandcampDesc").classList.toggle("hidden", !state.bandcampDesc);

    renderCandidates();

    if (data.date_resolution) {
      const dr = data.date_resolution;
      $("dateResolutionBanner").innerHTML =
        `<strong>📅 发行日期推算结果：</strong>${escapeHtml(dr.final_date || "未知")} &nbsp;—&nbsp; ${escapeHtml(dr.note)}`;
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
    $("searchErrors").innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <span>检索异常：${escapeHtml(e.message)}</span>
        <button type="button" id="btnRetrySearch" class="btn btn-secondary btn-xs">🔄 重新检索</button>
      </div>
    `;
    $("btnRetrySearch").addEventListener("click", doSearch);
    $("searchErrors").classList.remove("hidden");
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
      <td><strong>${escapeHtml(c.platform)}</strong><div style="font-size:11px;color:#667085">${escapeHtml(c.edition_note || "")}</div></td>
      <td>${escapeHtml(c.title)}</td>
      <td>${escapeHtml((c.artists || []).join(", "))}</td>
      <td>${escapeHtml(c.release_date || "-")}</td>
      <td>${escapeHtml(c.label || "-")}</td>
      <td>${escapeHtml(c.release_type)} <span style="font-size:11px;color:#94a3b8">${escapeHtml(c.raw_type || "")}</span></td>
      <td>${(c.tracks || []).length}</td>
      <td><a href="${escapeHtml(c.url)}" target="_blank" rel="noopener">查看</a></td>
      <td><button type="button" class="btn btn-secondary btn-xs" data-idx="${idx}">选用</button></td>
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
  autoResizeTextarea($("fTitle"));
  $("fType").value = c.release_type || "专辑";
  $("fCompany").value = c.normalized_label || c.label || "";
  $("fDate").value = overrideDate || c.release_date || "";

  state.tracks = (c.tracks || []).map((t) => ({
    ...t,
    _orig_title: t.title || "",
    language: null,
    genres: null,
    inherit_album_artists: !c.is_various_artists,
    artists: (t.artists || []).map((a) => bindArtistFromCache(a.name)),
  }));
  $("btnRestoreOrigTitles").classList.add("hidden");

  if (c.is_various_artists) {
    applyVariousArtistsState(true);
  } else {
    state.albumArtists = (c.artists || []).map((name) => bindArtistFromCache(name));
    applyVariousArtistsState(false);
  }

  if (!overrideDate && c.url) {
    const existing = $("fSources").value.trim();
    if (!existing) $("fSources").value = c.url;
  }
}

function renderAlbumArtists() {
  const wrap = $("albumArtistsList");
  const isVA = $("fIsVA").checked;
  wrap.innerHTML = "";

  if (!state.albumArtists.length) {
    wrap.innerHTML = `<span style="font-size:12px;color:#94a3b8;">暂未添加专辑艺人，请在上方输入框检索并添加</span>`;
    return;
  }

  state.albumArtists.forEach((a, idx) => {
    const chip = document.createElement("span");
    const isLinked = !!a.ncm_id && !a.unlinked;
    const cls = isVA ? "locked" : isLinked ? "bound" : "unlinked";
    chip.className = `artist-chip ${cls}`;

    const statusBadge = isLinked
      ? `<span class="artist-status-tag">已关联艺人链接 · ID: ${escapeHtml(a.ncm_id)}</span>`
      : `<span class="artist-status-tag">未关联艺人链接</span>`;

    const displayName = a.ncm_name && a.ncm_name !== a.name ? `${a.name} → ${a.ncm_name}` : a.name;

    if (isVA) {
      chip.innerHTML = `
        <span><strong>${escapeHtml(displayName)}</strong></span>
        ${statusBadge}
        <span style="font-size:11px;">🔒</span>
      `;
    } else {
      chip.innerHTML = `
        <span><strong>${escapeHtml(displayName)}</strong></span>
        ${statusBadge}
        <button type="button" class="chip-btn" title="重新检索并关联网易云艺人">🔍</button>
        <button type="button" class="chip-btn" title="移除">✕</button>
      `;
      const btns = chip.querySelectorAll("button");
      btns[0].addEventListener("click", () =>
        openArtistPicker({ type: "edit-album", index: idx }, a.name)
      );
      btns[1].addEventListener("click", () => {
        state.albumArtists.splice(idx, 1);
        renderAlbumArtists();
      });
    }
    wrap.appendChild(chip);
  });
}

// ---------- Step 2: Audio Scan & Track Table ----------
async function pickAudioFolder() {
  $("btnPickFolder").disabled = true;
  try {
    const res = await api("/api/system/pick-folder", { method: "POST" });
    if (res && res.path) {
      $("audioFolder").value = res.path;
      await scanAudio();
    }
  } catch (e) {
    alert("打开文件夹选择器失败：" + e.message);
  } finally {
    $("btnPickFolder").disabled = false;
  }
}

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
    state.unmatchedFiles = data.unmatched_files || [];
    state.hasScannedAudio = true;

    state.tracks = (data.matched_tracks || []).map((t) => ({
      ...t,
      inherit_album_artists: $("fIsVA").checked
        ? false
        : t.inherit_album_artists !== false,
      artists: (t.artists || []).map((a) =>
        a.ncm_id ? a : bindArtistFromCache(a.name)
      ),
    }));
    state.localCovers = data.local_covers || [];

    if (data.warnings && data.warnings.length) {
      $("audioWarnings").innerHTML = data.warnings
        .map((w) => `<div>⚠️ ${escapeHtml(w)}</div>`)
        .join("");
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

function computeOverallMatch() {
  if (!state.hasScannedAudio || !state.tracks.length) {
    return null;
  }
  const issues = [];
  let sum = 0;

  state.tracks.forEach((t, idx) => {
    const label = `Disc ${t.disc || 1} #${t.track_number || idx + 1}《${t.title || "未命名"}》`;
    if (!t.file_path) {
      issues.push(`${label}：未匹配到本地音频`);
      return;
    }
    const conf = typeof t.match_confidence === "number" ? t.match_confidence : 1.0;
    sum += conf;
    const tIssues = [...(t.match_issues || [])];
    if (t.is_lossless === false && !tIssues.some((x) => x.includes("无损"))) {
      tIssues.push("非无损音频");
    }
    if (tIssues.length) {
      issues.push(`${label}：${tIssues.join("；")}`);
    } else if (conf < 0.99) {
      issues.push(`${label}：匹配度 ${Math.round(conf * 100)}%`);
    }
  });

  // Check if any local files are unused
  const usedPaths = new Set(state.tracks.map((t) => t.file_path).filter(Boolean));
  const pool = state.localFiles.some((f) => f.is_lossless)
    ? state.localFiles.filter((f) => f.is_lossless)
    : state.localFiles;
  const unused = pool.filter((f) => !usedPaths.has(f.file_path));
  unused.forEach((f) => {
    issues.push(`多余本地音频未匹配：${f.file_name}`);
  });

  let rate = Math.round((sum / state.tracks.length) * 1000) / 10;
  if (issues.length > 0 && rate >= 100) {
    rate = 99;
  }
  return { rate, issues };
}

function renderOverallMatchBadge() {
  const badge = $("overallMatchBadge");
  const info = computeOverallMatch();
  if (!info) {
    badge.classList.add("hidden");
    return;
  }
  badge.classList.remove("hidden", "perfect", "imperfect");
  if (info.rate >= 100 && !info.issues.length) {
    badge.classList.add("perfect");
    badge.innerHTML = `✅ 整体匹配度：100%（全部无损）`;
  } else {
    badge.classList.add("imperfect");
    const listHtml = info.issues.map((x) => `<div>• ${escapeHtml(x)}</div>`).join("");
    badge.innerHTML = `
      ⚠️ 整体匹配度：${info.rate}%（悬停看明细）
      <div class="tooltip-box">
        <div style="font-weight:700;margin-bottom:4px;">未达 100% 原因（含无损校验）：</div>
        ${listHtml || "<div>部分曲目存在偏差</div>"}
      </div>
    `;
  }
}

function renderTracks() {
  renderOverallMatchBadge();
  const body = $("tracksBody");
  if (!state.tracks.length) {
    body.innerHTML = `<tr><td colspan="10" class="empty-cell">暂无曲目</td></tr>`;
    return;
  }

  const albumLang = $("fLanguage").value || "纯音乐";
  const albumGenresText = state.albumGenres.length ? state.albumGenres.join("/") : "未设";

  body.innerHTML = "";
  state.tracks.forEach((t, idx) => {
    const tr = document.createElement("tr");

    // Confidence + hover tooltip
    let confHtml = "-";
    if (state.hasScannedAudio || t.file_path) {
      if (!t.file_path) {
        confHtml = `
          <span class="tooltip-wrap conf-low">
            0%
            <div class="tooltip-box">• 未匹配到本地音频文件</div>
          </span>
        `;
      } else {
        const pct = Math.round((typeof t.match_confidence === "number" ? t.match_confidence : 1) * 100);
        const cls = pct >= 95 ? "conf-high" : pct >= 60 ? "conf-mid" : "conf-low";
        const lossyBadge = t.is_lossless === false ? `<span class="lossy-tag">有损</span>` : "";
        const issues = [...(t.match_issues || [])];
        if (t.is_lossless === false && !issues.some((x) => x.includes("无损"))) {
          issues.push("非无损音频");
        }
        if (pct < 100 || issues.length) {
          const tipLines = issues.length
            ? issues.map((x) => `<div>• ${escapeHtml(x)}</div>`).join("")
            : `<div>• 匹配度 ${pct}%，建议核对文件名或时长</div>`;
          confHtml = `
            <span class="tooltip-wrap ${cls}">
              ${pct}% ${lossyBadge}
              <div class="tooltip-box">${tipLines}</div>
            </span>
          `;
        } else {
          confHtml = `<span class="${cls}">100%</span>`;
        }
      }
    }

    // Track artist pills
    const trArtists = t.artists || [];
    const artistPillsHtml = trArtists
      .map((a, aIdx) => {
        const isLinked = !!a.ncm_id && !a.unlinked;
        const label = isLinked ? `${a.name} (${a.ncm_id})` : `${a.name} (未关联)`;
        return `<span class="track-artist-pill ${isLinked ? "bound" : "unlinked"}">
          ${escapeHtml(label)}
          <button type="button" data-act="edit-tr-a" data-aidx="${aIdx}" title="重新匹配">🔍</button>
          <button type="button" data-act="del-tr-a" data-aidx="${aIdx}" title="移除">✕</button>
        </span>`;
      })
      .join("");

    // Language select (inherit album by default)
    const langOpts = [
      `<option value="" ${!t.language ? "selected" : ""}>继承(${escapeHtml(albumLang)})</option>`,
    ]
      .concat(
        NCM_LANGUAGES.map(
          (l) =>
            `<option value="${escapeHtml(l)}" ${t.language === l ? "selected" : ""}>${escapeHtml(l)}</option>`
        )
      )
      .join("");

    // Track genre button text
    const trGenreLabel =
      t.genres && t.genres.length ? t.genres.join("/") : `继承(${albumGenresText})`;
    const trGenreCustom = !!(t.genres && t.genres.length);

    // Local file select options
    const fileOpts = [`<option value="">-- 未绑定音频 --</option>`]
      .concat(
        state.localFiles.map(
          (f) =>
            `<option value="${escapeHtml(f.file_path)}" ${
              t.file_path === f.file_path ? "selected" : ""
            }>D${f.disc} ${escapeHtml(f.file_name)}${f.is_lossless ? "" : " [有损]"} (${fmtDuration(f.duration_sec)})</option>`
        )
      )
      .join("");

    const isVA = $("fIsVA").checked;
    const inheritChecked = !isVA && t.inherit_album_artists !== false;

    tr.innerHTML = `
      <td><input type="number" min="1" value="${t.disc || 1}" style="width:48px;padding:5px 6px;" data-k="disc" /></td>
      <td><input type="number" min="1" value="${t.track_number || idx + 1}" style="width:48px;padding:5px 6px;" data-k="track_number" /></td>
      <td><textarea class="auto-wrap-input" rows="1" data-k="title">${escapeHtml(t.title || "")}</textarea></td>
      <td>${fmtDuration(t.duration_sec)}</td>
      <td>
        <div class="track-artist-cell">
          <div class="track-artist-controls">
            <label class="track-inherit-toggle ${isVA ? "disabled" : ""}" title="${isVA ? "Various Artists 专辑不允许继承专辑艺人" : "勾选后将在保留专辑艺人的基础上叠加下方添加的单曲艺人"}">
              <input type="checkbox" data-act="toggle-inherit" ${inheritChecked ? "checked" : ""} ${isVA ? "disabled" : ""} />
              继承专辑艺人
            </label>
            <button type="button" class="btn btn-secondary btn-xs" data-act="add-tr-artist" title="检索并添加单曲艺人">+ 艺人</button>
          </div>
          ${artistPillsHtml ? `<div class="track-artist-pills">${artistPillsHtml}</div>` : ""}
        </div>
      </td>
      <td>
        <select data-k="language" style="font-size:12px;padding:5px 6px;min-width:116px;">${langOpts}</select>
      </td>
      <td>
        <button type="button" class="btn ${trGenreCustom ? "btn-ghost" : "btn-secondary"} btn-xs track-genre-btn" data-act="edit-tr-genre" title="${escapeHtml(trGenreLabel)}">
          ${escapeHtml(trGenreLabel)}
        </button>
      </td>
      <td>
        ${
          state.localFiles.length
            ? `<select data-k="file_path" style="font-size:12px;padding:5px 6px;">${fileOpts}</select>`
            : `<span style="font-size:12px;color:#94a3b8">${escapeHtml(t.file_name || "未导入本地音频")}</span>`
        }
      </td>
      <td>${confHtml}</td>
      <td><button type="button" class="btn btn-secondary btn-xs" data-act="del">✕</button></td>
    `;

    const inheritCb = tr.querySelector("[data-act='toggle-inherit']");
    if (inheritCb) {
      inheritCb.addEventListener("change", () => {
        t.inherit_album_artists = inheritCb.checked;
      });
    }

    tr.querySelectorAll("input[data-k], textarea[data-k]").forEach((inp) => {
      if (inp.tagName === "TEXTAREA") {
        setTimeout(() => autoResizeTextarea(inp), 0);
        inp.addEventListener("input", () => {
          if (inp.value.includes("\n")) {
            inp.value = inp.value.replace(/[\r\n]+/g, " ");
          }
          autoResizeTextarea(inp);
          t[inp.dataset.k] = inp.value;
        });
      }
      inp.addEventListener("change", () => {
        const k = inp.dataset.k;
        t[k] = k === "title" ? inp.value.replace(/[\r\n]+/g, " ").trim() : parseInt(inp.value, 10) || 1;
      });
    });

    const langSel = tr.querySelector("select[data-k='language']");
    langSel.addEventListener("change", () => {
      t.language = langSel.value || null;
    });

    const fileSel = tr.querySelector("select[data-k='file_path']");
    if (fileSel) {
      fileSel.addEventListener("change", () => {
        t.file_path = fileSel.value || null;
        const found = state.localFiles.find((f) => f.file_path === t.file_path);
        t.file_name = found ? found.file_name : null;
        t.file_duration_sec = found ? found.duration_sec : null;
        t.is_lossless = found ? found.is_lossless : null;
        if (!t.file_path) {
          t.match_confidence = 0.0;
          t.match_issues = ["未匹配到本地音频"];
        } else if (found && !found.is_lossless) {
          t.match_confidence = 0.6;
          t.match_issues = [`非无损音频（${found.ext}）`];
        } else {
          t.match_confidence = 1.0;
          t.match_issues = [];
        }
        renderTracks();
      });
    }

    tr.querySelector("[data-act='add-tr-artist']").addEventListener("click", () => {
      openArtistPicker({ type: "add-track", trackIndex: idx }, "");
    });
    tr.querySelectorAll("[data-act='edit-tr-a']").forEach((btn) => {
      btn.addEventListener("click", () => {
        const aIdx = parseInt(btn.dataset.aidx, 10);
        const cur = t.artists[aIdx];
        openArtistPicker(
          { type: "edit-track", trackIndex: idx, artistIndex: aIdx },
          cur ? cur.name : ""
        );
      });
    });
    tr.querySelectorAll("[data-act='del-tr-a']").forEach((btn) => {
      btn.addEventListener("click", () => {
        const aIdx = parseInt(btn.dataset.aidx, 10);
        t.artists.splice(aIdx, 1);
        renderTracks();
      });
    });
    tr.querySelector("[data-act='edit-tr-genre']").addEventListener("click", () => {
      openTrackGenreModal(idx);
    });
    tr.querySelector("[data-act='del']").addEventListener("click", () => {
      state.tracks.splice(idx, 1);
      renderTracks();
    });
    body.appendChild(tr);
  });
}

// ---------- Track Genre Modal ----------
function openTrackGenreModal(trackIndex) {
  const t = state.tracks[trackIndex];
  if (!t) return;
  state.trackGenreTargetIdx = trackIndex;
  state.trackGenreTemp = t.genres ? [...t.genres] : [...state.albumGenres];
  $("trackGenreModalTitle").textContent = `单曲曲风：${t.title || `第 ${trackIndex + 1} 首`}（可多选）`;
  renderTrackGenreGrid();
  $("trackGenreModal").classList.remove("hidden");
}

function renderTrackGenreGrid() {
  const grid = $("trackGenreGrid");
  grid.innerHTML = NCM_GENRES.map((g) => {
    const sel = state.trackGenreTemp.includes(g);
    return `<button type="button" class="genre-opt ${sel ? "selected" : ""}" data-g="${escapeHtml(g)}">${escapeHtml(g)}</button>`;
  }).join("");
  grid.querySelectorAll("button[data-g]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const g = btn.dataset.g;
      if (state.trackGenreTemp.includes(g)) {
        state.trackGenreTemp = state.trackGenreTemp.filter((x) => x !== g);
      } else {
        state.trackGenreTemp.push(g);
      }
      renderTrackGenreGrid();
    });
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
        <img src="${c.preview_url}" alt="${escapeHtml(c.source)}" loading="lazy" />
        <button type="button" class="zoom-btn" title="查看原图">🔍 原图</button>
      </div>
      <div class="cover-info">
        <div class="cover-source">${escapeHtml(c.source)}</div>
        <div class="cover-dims">${escapeHtml(dims)}</div>
        ${c.warning ? `<div class="cover-warn">${escapeHtml(c.warning)}</div>` : ""}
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
      b.classList.toggle("btn-active", m === mode);
    });
    const modeLabel =
      { stretch: "拉伸 1:1", pad_black: "黑底填充", pad_white: "白底填充" }[res.applied_mode] ||
      res.applied_mode;
    $("coverMetaInfo").innerHTML = `
      <div>原图：${res.orig_width}×${res.orig_height} → 输出：<strong>${res.final_width}×${res.final_height}</strong>（${modeLabel}）</div>
      ${res.warning ? `<div class="cover-warn">⚠️ ${escapeHtml(res.warning)}</div>` : ""}
    `;
  } catch (e) {
    $("processedCoverBox").innerHTML = `<span class="cover-warn">处理失败: ${escapeHtml(e.message)}</span>`;
  }
}

function openLightbox(src, caption) {
  $("lightboxImg").src = src;
  $("lightboxCaption").textContent = caption;
  $("lightboxModal").classList.remove("hidden");
}

// ---------- NCM Artist Picker Modal (Match BEFORE Confirming Add + Full Pagination) ----------
function openArtistPicker(target, initialQuery = "") {
  state.artistPickerTarget = target;
  state.artistSearchPage = 1;
  state.artistSearchTotalPages = 1;
  state.artistSearchTotal = 0;
  const isTrack = target.type === "add-track" || target.type === "edit-track";
  $("artistModalTitle").textContent = isTrack
    ? "检索并添加单曲艺人（关联网易云 ID）"
    : "检索并添加专辑艺人（关联网易云 ID）";
  $("ncmArtistQuery").value = initialQuery || "";
  $("ncmArtistSummary").classList.add("hidden");
  $("ncmArtistPagination").classList.add("hidden");
  $("ncmArtistResults").innerHTML = `<div class="empty-cell">输入艺人名或网易云数字 ID 点击搜索</div>`;
  $("ncmUnlinkedFooter").classList.add("hidden");
  $("artistModal").classList.remove("hidden");
  setTimeout(() => $("ncmArtistQuery").focus(), 30);
  if (initialQuery) searchNcmArtists(1);
}

function renderUnlinkedFooter(queryText, hasResults) {
  const footer = $("ncmUnlinkedFooter");
  const clean = (queryText || "").trim();
  if (!clean) {
    footer.classList.add("hidden");
    return;
  }
  footer.classList.remove("hidden");
  const prefix = hasResults
    ? `以上都不是目标艺人？`
    : `无匹配结果，`;
  footer.innerHTML = `
    <span>${prefix}</span>
    <button type="button" class="unlinked-link-btn" id="btnAddUnlinkedDirect">
      点击以「未关联艺人链接」直接添加「${escapeHtml(clean)}」
    </button>
  `;
  $("btnAddUnlinkedDirect").addEventListener("click", () => {
    commitArtistToTarget({
      name: clean,
      ncm_id: null,
      ncm_name: null,
      unlinked: true,
    });
  });
}

function buildPageRange(current, total) {
  if (total <= 7) {
    return Array.from({ length: total }, (_, i) => i + 1);
  }
  const pages = [1];
  const start = Math.max(2, current - 2);
  const end = Math.min(total - 1, current + 2);
  if (start > 2) pages.push("...");
  for (let p = start; p <= end; p++) pages.push(p);
  if (end < total - 1) pages.push("...");
  pages.push(total);
  return pages;
}

function renderArtistPagination() {
  const bar = $("ncmArtistPagination");
  const totalPages = state.artistSearchTotalPages;
  const page = state.artistSearchPage;
  if (totalPages <= 1) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  const range = buildPageRange(page, totalPages);
  const pageBtnsHtml = range
    .map((item) => {
      if (item === "...") return `<span class="page-ellipsis">…</span>`;
      return `<button type="button" class="page-btn ${item === page ? "active" : ""}" data-page="${item}">${item}</button>`;
    })
    .join("");

  bar.innerHTML = `
    <button type="button" class="page-btn" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>
    ${pageBtnsHtml}
    <button type="button" class="page-btn" data-page="${page + 1}" ${page >= totalPages ? "disabled" : ""}>下一页</button>
    <span class="page-jump-wrap">
      跳至
      <input type="number" id="ncmPageJumpInput" min="1" max="${totalPages}" value="${page}" />
      / ${totalPages} 页
      <button type="button" class="page-btn" id="btnNcmPageJump">跳转</button>
    </span>
  `;

  bar.querySelectorAll("button[data-page]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetPage = parseInt(btn.dataset.page, 10);
      if (targetPage >= 1 && targetPage <= totalPages && targetPage !== page) {
        searchNcmArtists(targetPage);
      }
    });
  });

  const doJump = () => {
    const val = parseInt($("ncmPageJumpInput").value, 10);
    if (val >= 1 && val <= totalPages && val !== page) {
      searchNcmArtists(val);
    }
  };
  $("btnNcmPageJump").addEventListener("click", doJump);
  $("ncmPageJumpInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      doJump();
    }
  });
}

async function searchNcmArtists(page = 1) {
  const q = $("ncmArtistQuery").value.trim();
  if (!q) return;
  state.artistSearchQuery = q;
  state.artistSearchPage = page;

  $("ncmArtistResults").innerHTML = `<div class="empty-cell">检索网易云艺人中（第 ${page} 页）...</div>`;
  $("ncmArtistPagination").classList.add("hidden");
  $("ncmUnlinkedFooter").classList.add("hidden");

  try {
    const data = await api(
      `/api/ncm/artists?q=${encodeURIComponent(q)}&page=${page}&page_size=20`
    );
    const list = data.items || [];
    state.artistSearchTotal = data.total || list.length;
    state.artistSearchTotalPages = data.total_pages || 1;
    state.artistSearchPage = data.page || page;

    if (!list.length) {
      $("ncmArtistSummary").classList.add("hidden");
      $("ncmArtistResults").innerHTML = `<div class="empty-cell">未找到匹配的网易云艺人</div>`;
      renderUnlinkedFooter(q, false);
      return;
    }

    $("ncmArtistSummary").textContent =
      `共找到 ${state.artistSearchTotal} 位相关艺人，当前第 ${state.artistSearchPage} / ${state.artistSearchTotalPages} 页` +
      (state.artistSearchPage === 1 ? "（完全同名艺人已自动置顶）" : "");
    $("ncmArtistSummary").classList.remove("hidden");

    $("ncmArtistResults").innerHTML = "";
    list.forEach((c) => {
      const row = document.createElement("div");
      row.className = "artist-result-row";
      const works =
        c.sample_works && c.sample_works.length
          ? `代表作：${c.sample_works.join(" / ")}`
          : `专辑数：${c.album_size}`;
      row.innerHTML = `
        <img src="${escapeHtml(c.avatar || "")}" alt="" />
        <div class="artist-result-info">
          <div class="artist-result-name">${escapeHtml(c.name)} <span style="font-size:12px;color:#667085">ID: ${escapeHtml(c.id)} · 专辑数: ${c.album_size}</span></div>
          <div class="artist-result-sub">${escapeHtml(works)}</div>
          <div class="artist-result-sub"><a href="${escapeHtml(c.url)}" target="_blank" rel="noopener">打开网易云艺人主页核实 ↗</a></div>
        </div>
        <button type="button" class="btn btn-primary btn-sm">选择并关联</button>
      `;
      row.querySelector("button").addEventListener("click", () => bindSelectedNcmArtist(c, q));
      $("ncmArtistResults").appendChild(row);
    });

    renderArtistPagination();
    renderUnlinkedFooter(q, true);
    const contentEl = $("artistModal").querySelector(".modal-content");
    if (contentEl) contentEl.scrollTop = 0;
  } catch (e) {
    $("ncmArtistSummary").classList.add("hidden");
    $("ncmArtistResults").innerHTML = `<div class="cover-warn">检索出错: ${escapeHtml(e.message)}</div>`;
    renderUnlinkedFooter(q, false);
  }
}

function commitArtistToTarget(binding) {
  const tgt = state.artistPickerTarget;
  if (!tgt) return;

  // If user adds/binds Various Artists (ID: 104700) to album artists -> auto-check & lock VA mode!
  const isAlbumTarget = tgt.type === "add-album" || tgt.type === "edit-album";
  if (isAlbumTarget && String(binding.ncm_id || "") === VA_NCM_ID) {
    $("newArtistInput").value = "";
    $("artistModal").classList.add("hidden");
    applyVariousArtistsState(true);
    return;
  }

  if (tgt.type === "add-album") {
    const exists = state.albumArtists.some(
      (a) => (binding.ncm_id && a.ncm_id === binding.ncm_id) || a.name.toLowerCase() === binding.name.toLowerCase()
    );
    if (!exists) {
      state.albumArtists.push(binding);
    }
    $("newArtistInput").value = "";
    renderAlbumArtists();
  } else if (tgt.type === "edit-album") {
    state.albumArtists[tgt.index] = binding;
    renderAlbumArtists();
  } else if (tgt.type === "add-track") {
    const trk = state.tracks[tgt.trackIndex];
    if (trk) {
      trk.artists = trk.artists || [];
      trk.artists.push(binding);
    }
    renderTracks();
  } else if (tgt.type === "edit-track") {
    const trk = state.tracks[tgt.trackIndex];
    if (trk && trk.artists) {
      trk.artists[tgt.artistIndex] = binding;
    }
    renderTracks();
  }

  $("artistModal").classList.add("hidden");
}

async function bindSelectedNcmArtist(candidate, typedQuery = "") {
  const tgt = state.artistPickerTarget;
  if (!tgt) return;

  let aliasName = candidate.name;
  if (tgt.type === "edit-album" && state.albumArtists[tgt.index]) {
    aliasName = state.albumArtists[tgt.index].name || candidate.name;
  } else if (
    tgt.type === "edit-track" &&
    state.tracks[tgt.trackIndex]?.artists?.[tgt.artistIndex]
  ) {
    aliasName = state.tracks[tgt.trackIndex].artists[tgt.artistIndex].name || candidate.name;
  } else if (typedQuery && !/^\d+$/.test(typedQuery)) {
    aliasName = candidate.name;
  }

  const binding = {
    name: candidate.name,
    ncm_id: candidate.id,
    ncm_name: candidate.name,
    unlinked: false,
  };
  commitArtistToTarget(binding);

  // Persist both aliasName and typedQuery to local artist cache
  const aliasesToSave = new Set([aliasName]);
  if (typedQuery && !/^\d+$/.test(typedQuery)) {
    aliasesToSave.add(typedQuery);
  }
  for (const al of aliasesToSave) {
    try {
      const qs = new URLSearchParams({
        alias: al,
        ncm_id: candidate.id,
        ncm_name: candidate.name,
      });
      const res = await api(`/api/artist-cache?${qs.toString()}`, { method: "POST" });
      state.artistCache = res.cache || state.artistCache;
    } catch (_) {}
  }
}

function mergeTrackArtists(track, isVA) {
  const extra = track.artists || [];
  if (isVA || track.inherit_album_artists === false) {
    return extra;
  }
  const merged = [...state.albumArtists];
  for (const a of extra) {
    const dup = merged.some(
      (m) =>
        (a.ncm_id && m.ncm_id && String(a.ncm_id) === String(m.ncm_id)) ||
        m.name.toLowerCase() === a.name.toLowerCase()
    );
    if (!dup) merged.push(a);
  }
  return merged;
}

// ---------- Step 4: Autofill (with Unlinked Artist Warning) ----------
function collectUnlinkedArtistWarnings(payload) {
  const warnings = [];
  const albumUnlinked = (payload.artists || []).filter((a) => !a.ncm_id || a.unlinked);
  if (albumUnlinked.length) {
    warnings.push({
      scope: "专辑艺人",
      names: albumUnlinked.map((a) => a.name),
    });
  }
  const albumUnlinkedNames = new Set(albumUnlinked.map((a) => a.name.toLowerCase()));
  (payload.tracks || []).forEach((t, idx) => {
    const trUnlinked = (t.artists || []).filter(
      (a) => (!a.ncm_id || a.unlinked) && !albumUnlinkedNames.has((a.name || "").toLowerCase())
    );
    if (trUnlinked.length) {
      warnings.push({
        scope: `Disc ${t.disc || 1} #${t.track_number || idx + 1}《${t.title || "未命名"}》`,
        names: trUnlinked.map((a) => a.name),
      });
    }
  });
  return warnings;
}

async function executeAutofill(payload) {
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

async function startAutofill() {
  const title = $("fTitle").value.replace(/[\r\n]+/g, " ").trim();
  if (!title) {
    alert("请先填写专辑名");
    return;
  }
  const albumLang = $("fLanguage").value || "纯音乐";
  const isVA = $("fIsVA").checked;
  const payload = {
    title,
    subtitle: $("fSubtitle").value.trim(),
    translated_title: $("fTransTitle").value.trim(),
    album_type: $("fType").value,
    artists: state.albumArtists,
    company: $("fCompany").value.trim(),
    release_date: $("fDate").value.trim(),
    language: albumLang,
    genres: state.albumGenres.length ? [...state.albumGenres] : ["电子"],
    description: $("fDesc").value.trim(),
    cover_path: state.processedCover ? state.processedCover.processed_path : null,
    tracks: state.tracks.map((t) => ({
      ...t,
      inherit_album_artists: !isVA && t.inherit_album_artists !== false,
      artists: mergeTrackArtists(t, isVA),
      language: t.language || albumLang,
      genres: t.genres && t.genres.length ? t.genres : [...state.albumGenres],
    })),
    sources: $("fSources").value
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean),
    remark: $("fRemark").value.trim(),
    is_various_artists: isVA,
  };

  const unlinkedWarnings = collectUnlinkedArtistWarnings(payload);
  if (unlinkedWarnings.length) {
    state.pendingAutofillPayload = payload;
    $("unlinkedWarnList").innerHTML = unlinkedWarnings
      .map(
        (w) =>
          `<div class="unlinked-warn-item">• <strong>${escapeHtml(w.scope)}</strong>：${escapeHtml(w.names.join("、"))}（未关联艺人链接）</div>`
      )
      .join("");
    $("unlinkedWarnModal").classList.remove("hidden");
    return;
  }

  await executeAutofill(payload);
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
  $("sDefaultGenre").value = NCM_GENRES.includes(s.default_genre) ? s.default_genre : "电子";
  $("sDefaultLang").value = NCM_LANGUAGES.includes(s.default_language) ? s.default_language : "纯音乐";
  $("sDefaultTitleFormat").value = s.default_title_format || "title_all";
  $("sSpotifyId").value = s.spotify_client_id || "";
  $("sSpotifySecret").value = s.spotify_client_secret || "";
  $("sProxyUrl").value = s.proxy_url || "";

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
      <span><strong>${escapeHtml(val.alias)}</strong> → ${escapeHtml(val.ncm_name)} (ID: ${escapeHtml(val.ncm_id)})</span>
      <button type="button" class="btn btn-secondary btn-xs">删除</button>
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
    default_genre: $("sDefaultGenre").value || "电子",
    default_language: $("sDefaultLang").value || "纯音乐",
    default_title_format: $("sDefaultTitleFormat").value || "title_all",
    proxy_url: $("sProxyUrl").value.trim(),
    playwright_headless: false,
  };
  state.settings = await api("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  state.albumGenres = [state.settings.default_genre];
  renderAlbumGenrePicker();
  $("fLanguage").value = state.settings.default_language;
  $("trackTitleFormatSelect").value = state.settings.default_title_format || "title_all";
  renderTracks();
  $("settingsModal").classList.add("hidden");
  alert("设置已保存！");
}

// ---------- Event Listeners ----------
$("btnSearch").addEventListener("click", doSearch);
$("searchAlbum").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });
$("searchArtist").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });
$("btnParseDirectUrl").addEventListener("click", parseDirectReleaseUrl);
$("directReleaseUrl").addEventListener("keydown", (e) => { if (e.key === "Enter") parseDirectReleaseUrl(); });

$("fTitle").addEventListener("input", () => {
  if ($("fTitle").value.includes("\n")) {
    $("fTitle").value = $("fTitle").value.replace(/[\r\n]+/g, " ");
  }
  autoResizeTextarea($("fTitle"));
});

$("btnSetNoLabel").addEventListener("click", () => {
  $("fCompany").value = "No Label";
});

$("fLanguage").addEventListener("change", () => {
  renderTracks();
});

// Album genre dropdown open/close
$("albumGenreDisplay").addEventListener("click", (e) => {
  e.stopPropagation();
  $("albumGenreDropdown").classList.toggle("hidden");
});
document.addEventListener("click", (e) => {
  if (!$("albumGenrePicker").contains(e.target)) {
    $("albumGenreDropdown").classList.add("hidden");
  }
});

// Various Artists checkbox
$("fIsVA").addEventListener("change", (e) => {
  applyVariousArtistsState(e.target.checked);
});

// Add album artist -> opens NCM search modal BEFORE confirming add!
function triggerAddAlbumArtist() {
  if ($("fIsVA").checked) return;
  const v = $("newArtistInput").value.trim();
  openArtistPicker({ type: "add-album" }, v);
}
$("btnAddArtist").addEventListener("click", triggerAddAlbumArtist);
$("newArtistInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    triggerAddAlbumArtist();
  }
});

$("btnUseBandcampDesc").addEventListener("click", () => {
  $("fDesc").value = state.bandcampDesc;
});

$("btnPickFolder").addEventListener("click", pickAudioFolder);
$("btnScanAudio").addEventListener("click", scanAudio);
$("btnApplyTitleFormat").addEventListener("click", applyTrackTitleFormat);
$("btnRestoreOrigTitles").addEventListener("click", restoreOrigTrackTitles);
$("btnAddTrack").addEventListener("click", () => {
  state.tracks.push({
    disc: 1,
    track_number: state.tracks.length + 1,
    title: "",
    artists: [],
    inherit_album_artists: !$("fIsVA").checked,
    language: null,
    genres: null,
  });
  renderTracks();
});

// Track genre modal actions
$("closeTrackGenreModal").addEventListener("click", () => $("trackGenreModal").classList.add("hidden"));
$("btnTrackGenreInherit").addEventListener("click", () => {
  const t = state.tracks[state.trackGenreTargetIdx];
  if (t) t.genres = null;
  $("trackGenreModal").classList.add("hidden");
  renderTracks();
});
$("btnTrackGenreConfirm").addEventListener("click", () => {
  const t = state.tracks[state.trackGenreTargetIdx];
  if (t) {
    t.genres = state.trackGenreTemp.length ? [...state.trackGenreTemp] : null;
  }
  $("trackGenreModal").classList.add("hidden");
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

$("btnSearchNcmArtist").addEventListener("click", () => searchNcmArtists(1));
$("ncmArtistQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") searchNcmArtists(1); });
$("closeArtistModal").addEventListener("click", () => $("artistModal").classList.add("hidden"));
$("closeLightbox").addEventListener("click", () => $("lightboxModal").classList.add("hidden"));
$("closeUnlinkedWarnModal").addEventListener("click", () => $("unlinkedWarnModal").classList.add("hidden"));
$("btnCancelAutofillUnlinked").addEventListener("click", () => {
  $("unlinkedWarnModal").classList.add("hidden");
  $("albumArtistsList").scrollIntoView({ behavior: "smooth", block: "center" });
});
$("btnConfirmAutofillUnlinked").addEventListener("click", async () => {
  $("unlinkedWarnModal").classList.add("hidden");
  if (state.pendingAutofillPayload) {
    const p = state.pendingAutofillPayload;
    state.pendingAutofillPayload = null;
    await executeAutofill(p);
  }
});

// Close any modal on backdrop click or Escape key
["lightboxModal", "artistModal", "settingsModal", "trackGenreModal", "unlinkedWarnModal"].forEach((id) => {
  $(id).addEventListener("click", (e) => {
    if (e.target === $(id)) $(id).classList.add("hidden");
  });
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    ["lightboxModal", "artistModal", "settingsModal", "trackGenreModal", "unlinkedWarnModal"].forEach((id) => {
      $(id).classList.add("hidden");
    });
  }
});

init();
