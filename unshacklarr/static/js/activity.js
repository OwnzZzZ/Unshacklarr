/* Activity. The list holds what runs, then the history; the picked download shows
   its steps, a bar per track and why it ended, with Unshackle's raw output (xterm) folded underneath. */
const TERM_COLS = 110;
const OUTCOME = { running: "Running", downloaded: "Downloaded", failed: "Failed", kept: "Kept", import: "Import needed", interrupted: "Interrupted", stopped: "Stopped", unavailable: "Not out yet", cancelled: "Cancelled" };
/* A separate programme no search found has aired: it is not on the service, rather than not out yet */
const outcomeOf = (c) => c.outcome === "unavailable" && c.notOn ? trWith("Not on {0}", c.notOn) : OUTCOME[c.outcome] || c.outcome;
const KIND = { auto: "automatic sync", burst: "release time", manual: "started by hand", retry: "retried by hand", upgrade: "better language" };
let term = null, termFit = null, termSocket = null, termFor = null, runsShown = 50, runsTimer = null;
let runCards = [], picked_run = null, conFilter = "all";
let landOnLive = false;  // the menu's Activity was clicked: the next list shows what runs
const speedLog = {};  // run id -> [[time, progress]], for the time left

function duration(ms) {
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s` : `${Math.floor(s / 3600)} h ${String(Math.floor(s / 60) % 60).padStart(2, "0")} min`;
}
const posterOf = (c) => { const s = S.series.find((x) => x.tvdbId === c.tvdbId); return posterSrc(s?.poster, s?.title || c.series); };
const isLive = (c) => c.outcome === "running";
const speedOf = (c) => (c.live?.speed || "").replace(/^[A-Za-z]+\s+(?=\d)/, "");  // serve writes "DASH 8.4 MB/s"
const isQueued = (c) => isLive(c) && (c.live?.status || "queued") === "queued" && c.step === "queued";
function timeLeft(c) {
  const p = Number(c.live?.progress) || 0, log = (speedLog[c.id] ||= []), now = Date.now();
  if (!log.length || log[log.length - 1][1] !== p) log.push([now, p]);
  while (log.length > 20) log.shift();
  const [t0, p0] = log[0], rate = (p - p0) / ((now - t0) / 1000);
  return rate > 0 && p < 100 ? duration(((100 - p) / rate) * 1000) : "";
}

function further(a, b) {  // a is ahead of b in the same step: more tracks done, else more progress
  return a.step === b.step && ((a.live?.completed_tracks || 0) - (b.live?.completed_tracks || 0) || Number(a.live?.progress || 0) - Number(b.live?.progress || 0)) > 0;
}

/* What the page keeps per download (time left, bar widths, posters, unfolded tracks) goes with the run, or it grows
   for as long as the tab stays open. Keys are `row:<run>`, `row:job:<job>`, `job:<job>`, `mux:<run>`, `t:<run>:<track>`. */
function forgetGoneRuns() {
  const runs = new Set(runCards.map((c) => c.id)), jobs = new Set(runCards.map((c) => c.batch).filter(Boolean));
  const listed = (key) => {
    const [kind, a, b] = key.split(":");
    return kind === "row" ? (a === "job" ? jobs.has(b) : runs.has(a)) : kind === "job" ? jobs.has(a) : kind === "mux" || kind === "t" ? runs.has(a) : true;
  };
  for (const log of [speedLog, muxLog]) for (const id of Object.keys(log)) if (!runs.has(id)) delete log[id];
  for (const id of tracksOpen) if (!runs.has(id)) tracksOpen.delete(id);
  for (const cache of [barWidths, thumbs]) for (const key of cache.keys()) if (!listed(key)) cache.delete(key);
}
let runsSeq = 0;
async function openActivity() {
  const seq = ++runsSeq, asked = Date.now();
  let cards;
  try { cards = await api("/api/runs"); }
  catch (e) {
    if (seq !== runsSeq) return;
    $("#runs-live").replaceChildren(failed(`Could not load the downloads: ${e.message}`, openActivity));
    if ($("#cd-main > #downloads-loading")) nothingPicked();
    clearTimeout(runsTimer);
    runsTimer = setTimeout(activityLater, 10000);  // back from a sleep, the network may not be up yet: tried again
    return;
  }
  if (seq !== runsSeq) return;  // a newer call is on its way: this answer may predate a Stop
  // an answer made before a live message can land after it: the bar must not step back (a card the feed drew since
  // the request began, further on in the same step, stays; an answer further on than that message is newer)
  const drawn = new Map(runCards.map((c) => [c.id, c]));
  runCards = cards.map((c) => { const was = drawn.get(c.id); return isLive(c) && was?.liveAt >= asked && further(was, c) ? was : c; });
  forgetGoneRuns();
  clearTimeout(runsTimer);
  renderConsole();
  api("/api/leftovers").then((r) => { $("#con-left-n").textContent = r.items.length ? `(${r.items.length})` : ""; }).catch(() => {});
  if ($("#tab-log").hidden) return;
  followLive();
  runsTimer = setTimeout(activityLater, liveFeed ? 15000 : runCards.some(isLive) ? 2000 : 15000);  // without the feed: polling
}
function activityLater() {  // the history asked again, not while the tab is out of sight (left open for days)
  if (document.hidden) runsTimer = setTimeout(activityLater, 15000); else openActivity();
}
/* The downloads going on now, pushed by the server as they move; the whole list again when one starts or ends. */
let liveFeed = null, liveNext = null, liveDrawn = 0;
function followLive() {
  if (liveFeed || !window.EventSource || document.hidden) return;
  liveFeed = new EventSource("/api/runs/live");
  liveFeed.onmessage = (e) => {
    if ($("#tab-log").hidden) { liveFeed.close(); liveFeed = null; return; }
    if (document.hidden) return;  // nothing drawn out of sight: the next message, once back, draws it
    // several messages waiting (a slow phone, a tab just back, a long job): only the last one is drawn, once a second
    if (liveNext === null) setTimeout(() => requestAnimationFrame(() => { const data = liveNext; liveNext = null; liveDrawn = Date.now(); liveTick(data); }),
      Math.max(0, 1000 - (Date.now() - liveDrawn)));
    liveNext = e.data;
  };
  liveFeed.onerror = () => { liveFeed?.close(); liveFeed = null; };  // polling takes over; the next load tries again
}
// a reload the feed started is on its way: the newest message is kept for after it, and every download the messages
// name is noted; after it, one the answer has no card for (started and ended meanwhile) has the history asked once
// more, else the kept message asks again if it differs from the answer. It is never drawn: the answer may be newer
let feedReloading = false, feedMissed = null, feedSeen = new Set();
const feedChanged = (live) => {
  const known = new Set(runCards.filter((c) => isLive(c) && !c.waiting).map((c) => c.id));  // the queued aren't in the feed
  return live.length !== known.size || live.some((c) => !known.has(c.id));  // one started or ended
};
function feedReload(again = false) {  // again: the one follow-up, never a loop (a card the history may never hold)
  feedReloading = true;
  return openActivity().finally(() => {
    feedReloading = false;
    const missed = feedMissed, have = new Set(runCards.map((c) => c.id));
    const unseen = [...feedSeen].some((id) => !have.has(id));
    feedMissed = null;
    feedSeen = new Set();
    if ((unseen && !again) || (missed !== null && !$("#tab-log").hidden && feedChanged(JSON.parse(missed)))) feedReload(true);
  });
}
function liveTick(data) {
  if (data === null || $("#tab-log").hidden) return;
  const live = JSON.parse(data), ids = new Set(live.map((c) => c.id));
  if (feedReloading) {  // the newest kept for after it (the feed says a change once), and what each one names
    feedMissed = data;
    ids.forEach((id) => feedSeen.add(id));
  }
  if (feedChanged(live)) {
    if (!feedReloading) feedReload();
    return;
  }
  const now = Date.now();
  runCards = runCards.map((c) => (ids.has(c.id) ? { ...live.find((x) => x.id === c.id), liveAt: now } : c));
  renderConsole(true);
}
/* Out of sight, Activity stops its live feed and Unshackle's output: a hidden tab runs its timers once a minute
   after 5 minutes, and the output piled up meanwhile froze the page when it came back. Back in sight, it starts
   again from what is now, the output from its end. */
let termResume = null;
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    liveFeed?.close(); liveFeed = null; liveNext = null;
    if (termSocket) { termResume = termQuery; termSocket.onmessage = null; termSocket.close(); termSocket = null; }
    return;
  }
  if ($("#tab-log").hidden) { termResume = null; return; }
  if (termResume && termFor) streamTerm(termFor, termResume);
  termResume = null;
  openActivity();
});
/* A bar redrawn with the page keeps moving from where it was, instead of jumping. */
const barWidths = new Map();
function glideBars(root) {
  const bars = [...root.querySelectorAll(".bar > i[data-k]")];
  const targets = bars.map((b) => b.style.width);
  bars.forEach((b) => { const was = barWidths.get(b.dataset.k); if (was) b.style.width = was; });
  root.offsetWidth;  // the start widths are laid out before the targets are set
  bars.forEach((b, i) => { b.style.width = targets[i]; barWidths.set(b.dataset.k, targets[i]); });
}
/* No download to list: what was asked for named, with a way back to the whole history. */
function emptyHistory(query, filter) {
  if (!query && filter === "all") return el("p", { className: "con-empty", textContent: "No download yet. Downloads start from a series, or with Run sync now." });
  const label = document.querySelector(`#tab-log .con-filters [data-f="${filter}"]`).firstChild.textContent.trim();
  const text = query && filter !== "all" ? `No download under ${label} matches “${query}”.` : query ? `No download matches “${query}”.` : `No download under ${label}.`;
  return el("div", { className: "con-empty", role: "status" }, el("p", { textContent: text }),
    ...(query ? [el("button", { type: "button", className: "btn small", textContent: "Clear search", dataset: { fk: "empty-clear" }, onclick: () => { $("#con-search").value = ""; renderConsole(); $("#con-search").focus(); } })] : []),
    ...(filter !== "all" ? [el("button", { type: "button", className: "btn small", textContent: "Show all", dataset: { fk: "empty-all" }, onclick: () => { setConFilter("all"); document.querySelector('#tab-log .con-filters [data-f="all"]').focus(); } })] : []));
}
const nothingPicked = () => {
  $("#cd-raw").hidden = true; renderDock(null); $("#cd-foot").replaceChildren();
  $("#cd-main").replaceChildren(el("div", { className: "con-none" }, el("b", { textContent: "Nothing picked" }), "Pick a download on the left to see where it stands."));
};
/* Each tick redraws the lists and the detail: the control in use is found again by its data-fk. */
function renderConsole(liveOnly = false) {
  const key = document.activeElement?.dataset.fk;
  keepFocus($("#tab-log"), () => drawConsole(liveOnly));
  if (key?.startsWith("chip:") && document.activeElement === document.body) {
    const row = $(`#runs-history [data-fk="row:${key.slice(5)}"]`);
    (row?.getClientRects().length ? row : $("#con-downloads")).focus();
  }
}
function watchRunningChipEdge(row) {
  if (CSS.supports("animation-timeline", "scroll()")) return;
  const update = () => row.classList.toggle("more-chips", row.scrollWidth - row.clientWidth - row.scrollLeft > 1);
  row.addEventListener("scroll", update, { passive: true });
  new ResizeObserver(update).observe(row);
  return update;
}
const syncRunningChipEdge = watchRunningChipEdge($("#con-running"));
document.querySelectorAll(".toolbar .seg, .ax-seg, .sched-filter, .seasons, .ds-nav:not(.set-jumps), .ep-sel, #tab-log .con-views, header nav").forEach((el) => watchRunningChipEdge(el));
function drawRunningChips(items) {
  const row = $("#con-running");
  const chips = items.flatMap((item) => {
    const cards = item.cards || [item];
    if (!cards.some((c) => isLive(c) && !c.waiting && !isQueued(c))) return [];
    const series = new Set(cards.map((c) => c.series)).size > 1 ? "Several series" : cards[0].series;
    const episode = item.job ? `${cards.length} episodes` : item.sxxeyy;
    return [[itemKey(item), series, episode]];
  });
  const signature = JSON.stringify(chips);
  if (row.dataset.chips === signature) return;
  row.dataset.chips = signature;
  row.replaceChildren(...chips.map(([key, series, episode]) => el("button", {
    type: "button", className: "chip", dataset: { fk: `chip:${key}` }, title: `${series} · ${episode}`, onclick: () => pickRun(key, `chip:${key}`),
  }, el("span", {}, series, " · ", episode))));
  syncRunningChipEdge?.();
}
function drawConsole(liveOnly) {  // liveOnly: a tick of the live feed, the same downloads moving on
  const live = runCards.filter(isLive);
  // A job (episodes picked together) is running while one of its episodes is; the others wait in it, not in the history
  const liveJobs = new Set(live.map((c) => c.batch).filter(Boolean));
  const liveItems = jobsOf(runCards.filter((c) => isLive(c) || liveJobs.has(c.batch)));
  drawRunningChips(liveItems);
  $("#con-live-n").textContent = live.length || "";
  $("#runs-live").replaceChildren(...(liveItems.length ? liveItems.map(itemRow) : [el("p", { className: "con-empty", textContent: "Nothing is downloading right now. Start one from a series, or select Run sync now." })]));
  glideBars($("#runs-live"));
  if (!liveOnly) {  // the history and its counts: unchanged while the same downloads only move on
    const query = $("#con-search").value.trim(), q = query.toLowerCase();
    const groups = { all: () => true, downloaded: (c) => c.outcome === "downloaded", failed: (c) => c.outcome === "failed",
      kept: (c) => c.outcome === "kept" || c.outcome === "import", stopped: (c) => ["stopped", "interrupted", "cancelled"].includes(c.outcome) };
    const historyItems = jobsOf(runCards.filter((c) => !isLive(c) && !liveJobs.has(c.batch)));
    const matches = (item, filter) => (item.cards || [item]).some((c) =>
      (!q || c.series.toLowerCase().includes(q)) && groups[filter](c));
    document.querySelectorAll("#tab-log .con-filters button").forEach((b) => {
      const n = historyItems.filter((item) => matches(item, b.dataset.f)).length;
      b.querySelector("span").textContent = `(${n})`;
      b.hidden = !n && b.dataset.f !== "all" && b.dataset.f !== conFilter;  // an empty kind is noise; the pressed one stays, to be let go
    });
    const pastItems = historyItems.filter((item) => matches(item, conFilter));
    $("#runs-history").replaceChildren(...(pastItems.length ? pastItems.slice(0, runsShown).map(itemRow)
      : [emptyHistory(query, conFilter)]));
    $("#runs-more").hidden = pastItems.length <= runsShown;
  }
  // Activity opened from the menu while a download runs: straight to it, a phone too.
  if (landOnLive && liveItems.length && picked_run !== "serve" && !history.state?.activity && activityIsVisible()) {
    picked_run = itemKey(liveItems[0]); runBackKey = null; $("#con").classList.add("open");
    recordActivityDetail(picked_run);
  }
  landOnLive = false;
  // On a wide screen, something is always shown: what runs first, else the latest download.
  if (!picked_run && innerWidth > 700) picked_run = itemKey(liveItems[0] || jobsOf(runCards)[0]) || null;
  if (markPicked(picked_run) !== "downloads") return;
  if (picked_run?.startsWith("job:")) {
    const job = jobsOf(runCards).find((i) => i.job === picked_run.slice(4));
    if (job) return renderJob(job);
  }
  const card = runCards.find((c) => c.id === picked_run);
  if (card) renderDetail(card);
  // the history is in, nothing picked (a phone, an empty history): said so, in place of the loading the page opened with
  else if (!picked_run) nothingPicked();
}
/* Episodes picked together, as one job: [{job, cards}] in place of their cards, in the list's order. */
function jobsOf(cards) {
  const items = [], jobs = new Map();
  for (const c of cards) {
    if (!c.batch) { items.push(c); continue; }
    if (!jobs.has(c.batch)) { const job = { job: c.batch, cards: [] }; jobs.set(c.batch, job); items.push(job); }
    jobs.get(c.batch).cards.push(c);
  }
  jobs.forEach((j) => {  // one card per episode: its try going on or queued, else its latest
    const best = new Map();
    for (const c of j.cards) {
      const episode = JSON.stringify([c.instance || "", c.tvdbId || c.series, c.episodeId ?? c.sxxeyy]);
      const was = best.get(episode), rank = (x) => (x.waiting || isLive(x) ? 2 : 1);
      if (!was || rank(c) > rank(was) || (rank(c) === rank(was) && c.started > was.started)) best.set(episode, c);
    }
    j.cards = [...best.values()].sort((a, b) => a.sxxeyy.localeCompare(b.sxxeyy));
  });
  return items.map((i) => (i.job && i.cards.length === 1 ? i.cards[0] : i));  // a job left with one episode is that episode
}
/* What the pointer is on, kept across redraws: a redrawn element isn't :hover until the pointer moves (its border blinked). */
let hoverKey = null;
const hovering = (key) => (key === hoverKey ? " is-hover" : "");
document.addEventListener("mouseover", (e) => {
  const on = e.target.closest?.("[data-hk]");
  if ((on?.dataset.hk || null) === hoverKey) return;
  hoverKey = on?.dataset.hk || null;
  document.querySelectorAll(".is-hover").forEach((x) => x !== on && x.classList.remove("is-hover"));
  on?.classList.add("is-hover");
});
/* Lists are redrawn at each update: an animation there starts where the clock has it, not over (no blink). */
const phase = (ms) => `animation-delay: -${Date.now() % ms}ms`;
const pulse = () => el("span", { className: "pulse", role: "img", ariaLabel: "Running", style: phase(1600) });
/* A row's poster, the same element from one render to the next: a redrawn row doesn't reload it (no blink). */
const thumbs = new Map();
function thumb(key, src) {
  let img = thumbs.get(key);
  if (!img || img.getAttribute("src") !== src) thumbs.set(key, img = el("img", { alt: "", loading: "lazy", src, onerror: posterFail("") }));
  return img;
}
const itemKey = (i) => (i?.job ? `job:${i.job}` : i?.id);
const itemRow = (i) => (i.job ? jobRow(i) : listRow(i));
const FINISHING = new Set(["joining", "finishing", "renaming", "importing"]);
/* Where a job's episodes stand: counts, and how far it is as a whole. */
/* Where an episode of a job stands, as its counts say it: waiting for a slot counts as queued (by mj23au, #10). */
function cardKind(c) {
  if (c.waiting || (isLive(c) && c.step === "queued")) return "queued";
  if (isLive(c)) return FINISHING.has(c.step) ? "finishing" : "downloading";
  if (["downloaded", "kept", "import"].includes(c.outcome)) return "done";
  return c.outcome === "failed" || c.outcome === "cancelled" ? c.outcome : "stopped";
}
function jobState(j) {
  const n = { done: 0, failed: 0, stopped: 0, cancelled: 0, downloading: 0, finishing: 0, queued: 0 };
  let progress = 0;
  for (const c of j.cards) {
    const kind = cardKind(c);
    n[kind]++;
    progress += kind === "queued" ? 0 : kind === "finishing" ? 0.95 : kind === "downloading" ? (Number(c.live?.progress) || 0) / 100 * 0.9 : 1;
  }
  const live = n.queued + n.downloading + n.finishing > 0;
  const paused = j.cards.some((c) => c.waiting && c.paused);
  const words = [paused && "paused", n.done && `${n.done} done`, n.downloading && `${n.downloading} downloading`, n.finishing && `${n.finishing} finishing`,
    n.queued && `${n.queued} queued`, n.failed && `${n.failed} failed`, n.stopped && `${n.stopped} stopped`, n.cancelled && `${n.cancelled} cancelled`].filter(Boolean);
  return { n, live, running: n.downloading + n.finishing > 0, paused, words, progress: Math.round(100 * progress / j.cards.length) };
}
function jobRow(j) {
  const first = j.cards[0], st = jobState(j), key = `job:${j.job}`;
  const series = new Set(j.cards.map((c) => c.series)).size > 1 ? "Several series" : first.series;
  return el("button", { className: "crow job" + (key === picked_run ? " sel" : "") + hovering(`row:${key}`), ariaCurrent: String(key === picked_run), dataset: { hk: `row:${key}`, fk: `row:${key}` }, onclick: () => pickRun(key) },
    thumb(`row:${key}`, posterOf(first)),
    el("span", {}, el("b", {}, el("span", { textContent: series }), el("em", { textContent: `${j.cards.length} episodes` })),
      el("small", { textContent: (st.live ? st.words : [...st.words, ...jobTotals(j)]).join(" · ") }),
      ...(st.live ? [el("span", { className: st.running ? "bar" : "bar idle" }, el("i", { style: `width:${st.progress}%`, dataset: { k: `row:${key}` } }))] : [])),
    st.live ? pulse()
      : el("span", { className: `chip o-${st.n.failed ? "failed" : st.n.stopped && !st.n.done ? "stopped" : "downloaded"}`,
          textContent: st.n.failed ? `${st.n.failed} failed` : !st.n.done && (st.n.stopped || st.n.cancelled) ? "Stopped" : `${st.n.done}/${j.cards.length}` }));
}
const jobHidden = new Set();  // the kinds of episodes hidden in a job (done, queued…), from its counts
const jobCards = new Map();  // card id -> {sig, li}: the cards of the job shown, kept while they don't change
const openCards = new Set();  // a job's cards unfolded: they stay so as the job moves on
let justOpened = null;  // the card unfolding now: it alone fades in
let following = null;  // a card unfolded by hand while downloading: once done, the next download unfolds in its place
const ICON_SPEED = '<path d="M13 3 4 14h7l-1 7 9-11h-7z"/>', ICON_CLOCK = '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>';
const ICON_GLOBE = '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>', ICON_SWAP = '<path d="M4 8h13l-3-3M20 16H7l3 3"/>';
const ICON_FILM = '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 12h4M17 12h4"/>';
/* What serve does once every track is in, before the file is made: decrypting them (a DRM title), repackaging,
   muxing. "" while it still downloads. Without it, a card showed 96% and a stale time left, and seemed stuck. */
function afterTracks(c) {
  const lv = c.live || {}, phase = String(lv.phase || "");
  if (phase.startsWith("mux")) return muxPct(c) != null ? `Muxing ${muxPct(c)}%` : "Muxing";
  if (phase.startsWith("repack")) return "Repackaging";
  if (lv.total_tracks && Number(lv.completed_tracks) >= Number(lv.total_tracks)) return "Processing the tracks";
  return "";
}
/* How far serve's mux is, from the file it writes in its work folder (DownStream reads that folder when it is
   mounted, UNSHACKLE_TEMP_DIR): a percentage, and the time left at the pace it goes; null when unknown. */
const muxPct = (c) => c.mux?.total ? Math.min(99, Math.floor((c.mux.done / c.mux.total) * 100)) : null;
const muxLog = {};  // run id -> [[time, bytes written]]
function muxLeft(c) {
  if (!c.mux?.total) return "";
  const log = (muxLog[c.id] ||= []), now = Date.now();
  if (!log.length || log[log.length - 1][1] !== c.mux.done) log.push([now, c.mux.done]);
  while (log.length > 20) log.shift();
  const [t0, d0] = log[0], rate = (c.mux.done - d0) / ((now - t0) / 1000);
  return rate > 0 ? duration(((c.mux.total - c.mux.done) / rate) * 1000) : "";
}
const since = (iso) => iso ? duration(Date.now() - new Date(iso)) : "";
/* The proxy asked for a download; "" for none. */
function proxyOf(c) {
  const asked = c.setup?.proxy;
  return !asked || asked === "none" ? "" : asked.includes("//") ? "Custom proxy" : asked.toUpperCase();
}
/* The video asked for this download over the series' ladder: "1080p H.264"; "" when none was. */
function videoOf(c) {
  const v = c.video_override;
  if (!v) return "";
  return [v.quality && `${v.quality}p`, { AVC: "H.264", HEVC: "H.265" }[v.vcodec] || v.vcodec].filter(Boolean).join(" ");
}
function metaChip(svg, text) {
  const chip = el("span", { className: "mchip" });
  chip.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${svg}</svg>`;
  chip.append(text);
  return chip;
}
// Match sync.py's TRANSIENT classifier for both current and historical cards.
const JOB_TRANSIENT = /timed? ?out|timeout|connection (reset|refused|aborted|error)|remote end closed|temporarily|NETWORK_ERROR|SERVICE_UNAVAILABLE|SERVER_DRAINING|\b424\b|max retries|\b50[234]\b|service unavailable|bad gateway|name resolution|network is unreachable/i;
function jobFailure(c) {
  const reasonLimit = 100;
  const cause = c.cause || "", lines = cause.trim().split(/\r?\n/);
  // The service error can be wrapped in the backend's own HTTP status (often 422).
  let http;
  for (const line of lines) {
    http = line.match(/\b(\d{3}) (?:Client|Server) Error:\s*(.*)/i) || line.match(/\bHTTP (\d{3}):\s*(.*)/i);
    if (http) break;
  }
  const [, status, message = lines[0]] = http || [];
  // A diagnostic payload can end mid-field when the backend truncates it.
  const detail = message.match(/['"]detail['"]:\s*(['"])(.*?)(?:\1(?=\s*[,}])|$)/i)?.[2];
  const clean = (detail?.replace(/^[\w/-]+:\s+/, "") || message)
    .replace(/\s*\((?:ref\s+|E\d+-)[^)]*(?:\)|$)/gi, "")
    .replace(/\bE\d+-[\w+/=.-]+/gi, "")
    .replace(/(?:\bfor url:\s*)?https?:\/\/[^\s)]+/gi, "")
    .replace(/\S*\?[\w%-]+=[^\s)]+/g, "")
    .replace(/\s+/g, " ").trim();
  const short = clean.length > reasonLimit ? `${clean.slice(0, reasonLimit).trimEnd()}…` : clean;
  return {
    reason: [status, clean].filter(Boolean).join(" "),
    label: [status, short].filter(Boolean).join(" "),
    nonTransient: !JOB_TRANSIENT.test(cause) && (status === "451" || Boolean(signInFailed(c))),
  };
}
/* A job: a card per episode, in order, unfolding to its details, and one output for them all. */
function renderJob(j) {
  const first = j.cards[0], st = jobState(j), started = new Date(Math.min(...j.cards.map((c) => new Date(c.started))));
  const series = S.series.find((x) => x.tvdbId === first.tvdbId);
  const retryable = j.cards.filter((c) => c.episodeId && ["failed", "stopped", "interrupted"].includes(c.outcome));  // not the cancelled ones: taken out on purpose
  const failures = new Map(), reasons = new Map(), providersPerReason = new Map();
  for (const c of j.cards) {
    if (cardKind(c) !== "failed") continue;
    const failure = jobFailure(c);
    failures.set(c.id, failure);
    if (failure.reason) {
      const { reason, label } = failure, key = JSON.stringify([c.service, reason]);
      if (!reasons.has(key)) {
        reasons.set(key, { reason, label, service: c.service, episodes: [] });
        providersPerReason.set(reason, (providersPerReason.get(reason) || 0) + 1);
      }
      reasons.get(key).episodes.push(c.sxxeyy);
    }
  }
  const retryPrimary = retryable.some((c) => !failures.get(c.id)?.nonTransient);
  const groupFailures = j.cards.length > 1 && reasons.size > 0;
  const title = new Set(j.cards.map((c) => c.series)).size > 1 ? `${j.cards.length} episodes` : `${first.series} · ${j.cards.length} episodes`;
  $("#cd-top-title").textContent = $("#cd-top-title").title = title;
  const signIn = signInAction(j.cards.find(signInFailed), !retryPrimary);
  const acts = [series ? el("button", { className: "btn small", textContent: "Open series", dataset: { fk: "open" }, onclick: () => openDrawer(series) }) : "",
    st.live && st.n.queued ? el("button", { className: `btn small${st.paused && !signIn && !retryPrimary ? " primary" : ""}`, textContent: st.paused ? "Resume" : "Pause", dataset: { fk: "pause" },
      title: st.paused ? "The next episode starts" : "The current download finishes; the next one waits",
      onclick: (e) => pauseJob(j, !st.paused, e.target) }) : "",
    st.live && st.n.queued ? el("button", { className: "btn small", textContent: "Options", dataset: { fk: "options" }, title: "Download options for the episodes still to come in this job",
      onclick: () => openJobOptions(j) }) : "",
    st.live ? el("button", { className: "btn small danger", textContent: "Stop the job", dataset: { fk: "stop" }, title: "Stops the current download. The queued episodes don't start",
      onclick: (e) => stopJob(j, e.target) }) : "",
    signIn,
    retryable.length ? el("button", { className: `btn small${retryPrimary ? " primary" : ""}`, textContent: `Retry ${retryable.length} failed`, dataset: { fk: "retry" },
      title: st.live ? "Downloads them again, before the episodes still to come" : "Downloads them again, in this job",
      onclick: (e) => retryJob(j, retryable, e.target) }) : "",
    !st.live ? el("button", { className: "btn small danger", textContent: "Delete the job", dataset: { focusKey: `delete:${j.job}`, fk: "delete" }, title: "Removes every episode of this job from the history",
      onclick: (e) => deleteJob(j, e.target) }) : ""].filter(Boolean);
  $("#cd-foot").replaceChildren(...acts.map((b) => { const copy = b.cloneNode(true); copy.onclick = b.onclick; return copy; }));
  const head = el("div", { className: "cd-head" }, thumb("detail", posterOf(first)),
    el("div", {}, el("h2", { textContent: title }),
      el("small", { className: "line1", textContent: `${svcName(first.service)} · ${KIND[first.kind] || first.kind} · started ${day(started)} ${started.toLocaleTimeString(LOCALE)}` }),
      el("small", { className: "line2" }, el("b", { textContent: svcName(first.service) }), `${KIND[first.kind] || first.kind} · ${day(started)} ${time(started)}`)),
    el("div", { className: "act" }, ...acts));
  // each count shows or hides its episodes: a job of 200 episodes, its failed ones alone in sight
  const counts = el("div", { className: "job-counts" }, ...(st.paused ? [el("span", { className: "paused" }, icon("pause", "inl"), "Paused: the next episode waits")] : []), ...[["done", "Done", "ok"], ["downloading", "Downloading", "now"], ["finishing", "Finishing", "now"],
    ["queued", "Queued", ""], ["failed", "Failed", "err"], ["stopped", "Stopped", ""], ["cancelled", "Cancelled", ""]]
    .filter(([k]) => st.n[k]).map(([k, label, cls]) => el("button", { type: "button", className: `${cls}${jobHidden.has(k) ? " off" : ""}`, ariaPressed: String(!jobHidden.has(k)), dataset: { fk: `count:${k}` },
      title: jobHidden.has(k) ? "Show these episodes" : "Hide these episodes", onclick: () => { jobHidden.has(k) ? jobHidden.delete(k) : jobHidden.add(k); renderConsole(); } },
      el("b", { textContent: st.n[k] }), label)));
  const overall = el("div", { className: "job-sum" }, counts,
    el("span", { className: st.running ? "bar" : "bar idle" }, el("i", { style: `width:${st.progress}%`, dataset: { k: `job:${j.job}` } })));
  const isDownloading = (c) => isLive(c) && !c.waiting && !FINISHING.has(c.step) && !isQueued(c);
  const followed = j.cards.find((c) => c.id === following);
  const next = followed && !isDownloading(followed) && !isQueued(followed) && j.cards.find(isDownloading);
  if (next) { openCards.delete(followed.id); openCards.add(next.id); following = next.id; }
  const shown = j.cards.filter((c) => !jobHidden.has(cardKind(c)));
  const cards = shown.map((c) => {
    // a card that doesn't move (done, queued, folded) is the same element as at the last draw: a job of 200 episodes
    // redrawn each second rebuilt 200 cards and froze the page
    const still = !openCards.has(c.id) && (c.waiting || !isLive(c));
    const failure = failures.get(c.id), cause = failure ? (groupFailures ? "" : failure.label) : c.cause;
    const sig = still && JSON.stringify([c.outcome, c.ended, cause, c.size, c.waiting, c.paused]);
    const kept = still && jobCards.get(c.id);
    if (kept && kept.sig === sig) return kept.li;
    const li = jobCard(c, cause);
    if (still) jobCards.set(c.id, { sig, li }); else jobCards.delete(c.id);
    return li;
  });
  function jobCard(c, cause) {
    const live = isLive(c);
    const label = c.waiting ? "Queued" : live ? (FINISHING.has(c.step) ? { joining: "Joining parts", finishing: "Finishing", renaming: "Renaming", importing: "Importing" }[c.step]
      : isQueued(c) ? "Waiting for a slot" : afterTracks(c) || `Downloading ${Math.round(Number(c.live?.progress) || 0)}%`) : outcomeOf(c);
    const tone = c.waiting ? "" : live ? "now" : c.outcome === "downloaded" ? "ok" : c.outcome === "failed" ? "err" : c.outcome === "kept" || c.outcome === "import" ? "warn" : "";
    const downloading = isDownloading(c);
    const tookLine = !live && c.ended ? [cause, `took ${duration(new Date(c.ended) - new Date(c.started))}`, c.size && size(c.size)].filter(Boolean).join(" · ") : "";
    const detail = downloading ? el("div", { className: "jmeta" },  // how fast, how long still: in sight, not a grey line
        ...[...(afterTracks(c) ? [[ICON_CLOCK, muxLeft(c) ? `${afterTracks(c)} · ${muxLeft(c)} left` : `${afterTracks(c)} · ${since(c.mux_from || c.tracks_in)}`]] : [[ICON_SPEED, speedOf(c)], [ICON_CLOCK, timeLeft(c) && `${timeLeft(c)} left`]]), [ICON_GLOBE, proxyOf(c), "extra"], [ICON_FILM, videoOf(c), "extra"],
          [ICON_SWAP, c.serviceEpisode && c.serviceEpisode !== c.sxxeyy && trWith("{0} on {1}", c.serviceEpisode, svcName(c.service)), "extra"]]
          .filter(([, t]) => t).map(([svg, t, extra]) => { const chip = metaChip(svg, t); if (extra) chip.classList.add(extra); return chip; }))
      : el("small", { textContent: tookLine, title: tookLine });  // ellipsised when narrow: the whole line on hover
    const open = openCards.has(c.id) && !c.waiting;
    const acts = open ? cardActs(c) : [];
    const fold = () => {
      if (openCards.has(c.id)) { openCards.delete(c.id); if (following === c.id) following = null; }
      else { openCards.add(c.id); justOpened = c.id; if (isDownloading(c)) following = c.id; }
      renderConsole(); justOpened = null;
    };
    if (c.outcome === "cancelled") return el("li", { className: "jcard cancelled" },  // never started: kept in sight, struck
      el("div", { className: "jhead" }, el("b", { className: "ep", textContent: c.sxxeyy }),
        el("div", { className: "mid" }, el("small", { textContent: `Cancelled ${time(new Date(c.ended))}` })),
        el("span", { className: "jstate", textContent: "Cancelled" }),
        el("button", { type: "button", className: "jx again", dataset: { fk: `again:${c.id}` }, title: "Queue it again", ariaLabel: `Queue ${c.sxxeyy} again`, onclick: () => requeue(c) }, "↺")));
    if (c.waiting) return el("li", { className: "jcard queued" },  // not started: nothing to unfold, but it can be cancelled
      el("div", { className: "jhead" }, el("b", { className: "ep", textContent: c.sxxeyy }),
        el("div", { className: "mid" }, el("div", { className: "steps mini", ariaHidden: "true" }, ...stepStates(c).filter((x) => x !== "skip").map(() => el("span")))),
        el("span", { className: "jstate", textContent: "Queued" }),
        el("button", { type: "button", className: "jx", dataset: { fk: `cancel:${c.id}` }, title: "Cancel", ariaLabel: `Cancel ${c.sxxeyy}`,
          onclick: () => unqueue(c) }, icon("x"))));
    return el("li", { className: `jcard ${tone}${open ? " open" : ""}${hovering(`card:${c.id}`)}`, dataset: { hk: `card:${c.id}` } },
      el("div", { className: "jrow" }, el("button", { type: "button", className: "jhead", ariaExpanded: String(open), dataset: { fk: `card:${c.id}` }, onclick: fold },
        el("b", { className: "ep", textContent: c.sxxeyy }),
        el("div", { className: "mid" },
          el("div", { className: "steps mini", ariaHidden: "true" }, ...stepStates(c).filter((x) => x !== "skip")
            .map((x) => downloading && x === "now"  // the step going on fills as it downloads: one bar, not two
              ? el("span", { className: "now fill", style: `--p:${Math.round(Number(c.live?.progress) || 0)}%` })
              : el("span", { className: c.waiting ? "" : x, style: `--t:-${Date.now() % 1600}ms` }))),  // the shimmer goes on, not from the start
          detail),
        el("span", { className: `jstate ${tone}`, textContent: label }),
        ),
        ...(acts.length ? [el("div", { className: "jacts" }, ...acts)] : []),  // unfolded: its actions in its head, not a line of their own
        el("span", { className: "chev", ariaHidden: "true", onclick: fold }, icon("chevron"))),  // last, after the actions
      ...(open ? [el("div", { className: "jbody" + (justOpened === c.id ? " opening" : "") }, ...runBody(c))] : []));
  }
  // the same job drawn again: its list keeps its elements, only the cards that changed are put in
  let list = $("#cd-main").querySelector(`ol.job-cards[data-job="${j.job}"]`);
  if (!list) { list = el("ol", { className: "job-cards", dataset: { job: j.job } }); jobCards.clear(); }
  cards.forEach((li, i) => { if (list.children[i] !== li) list.insertBefore(li, list.children[i] || null); });
  while (list.children.length > cards.length) list.lastChild.remove();
  const summary = groupFailures ? el("div", { className: "cd-note err" }, ...Array.from(reasons.values(), ({ reason, label, service, episodes }) => {
    const count = episodes.length, names = episodes.filter(Boolean).join(", ");
    const title = providersPerReason.get(reason) > 1 ? `${label} · ${svcName(service)}` : label;
    const text = reasons.size === 1 || !names
      ? count === 1 ? trWith("1 episode: {0}", title) : trWith("{0} episodes: {1}", count, title)
      : count === 1 ? trWith("1 episode: {0} ({1})", title, names) : trWith("{0} episodes: {1} ({2})", count, title, names);
    return el("span", { textContent: text });
  })) : "";
  const sum = el("div", { style: "display:grid;gap:12px" }, ...(st.live ? [overall] : [jobDone(j, st), counts]), summary), box = list.parentElement;
  if (box?.isConnected) { box.children[0].replaceWith(head); box.children[1].replaceWith(sum); }  // the list stays where it is
  else $("#cd-main").replaceChildren(el("div", { style: "display:grid;gap:18px" }, head, sum, list));
  glideBars($("#cd-main"));
  $("#cd-raw").hidden = false;
  if ($("#cd-raw").open && termFor !== `job:${j.job}`) streamJob(j.job);
  const now = j.cards.find(isDownloading) || j.cards.find((c) => isLive(c) && !c.waiting && !isQueued(c));
  renderDock({ ...(now ? dockOf(now) : { ep: `${j.cards.length} episodes`, line: st.words.join(" · "),
    pct: st.live ? `${st.progress}%` : st.n.failed ? `${st.n.failed} failed` : "✓", tone: st.live ? "" : st.n.failed ? "err" : "ok", progress: st.progress, running: st.running }),
    acts: [
      series ? { key: "open", label: "Open series", icon: DOCK.series, go: () => openDrawer(series) } : null,
      st.live && st.n.queued ? { key: "pause", label: st.paused ? "Resume the job" : "Pause the job", icon: st.paused ? DOCK.play : DOCK.pause, cls: st.paused ? "on" : "",
        go: (b) => pauseJob(j, !st.paused, b) } : null,
      st.live && st.n.queued ? { key: "opts", label: "Options of this job", icon: DOCK.opts, go: () => openJobOptions(j) } : null,
      retryable.length ? { key: "retry", label: `Retry ${retryable.length} failed`, icon: DOCK.retry, cls: "retry", go: (b) => retryJob(j, retryable, b) } : null,
      st.live ? { key: "stop", label: "Stop the job", icon: DOCK.stop, cls: "stop", go: (b) => stopJob(j, b) } : null].filter(Boolean) });
}
/* A job over, in a few words: how long, how big. */
function jobTotals(j) {
  const tried = j.cards.filter((c) => c.ended && c.outcome !== "cancelled");
  if (!tried.length) return [];
  const took = Math.max(...tried.map((c) => new Date(c.ended))) - Math.min(...tried.map((c) => new Date(c.started)));
  const bytes = j.cards.reduce((n, c) => n + (c.size || 0), 0);
  return [duration(took), bytes && size(bytes)].filter(Boolean);
}
/* A job over: how long it took from the first start to the last end, what it brought, and what didn't come. */
function jobDone(j, st) {
  const tried = j.cards.filter((c) => c.ended && c.outcome !== "cancelled");
  const first = Math.min(...tried.map((c) => new Date(c.started))), last = Math.max(...tried.map((c) => new Date(c.ended)));
  const done = j.cards.filter((c) => ["downloaded", "kept", "import"].includes(c.outcome)), bytes = done.reduce((n, c) => n + (c.size || 0), 0);
  const took = tried.length ? last - first : 0;
  const per = done.length ? done.reduce((n, c) => n + (new Date(c.ended) - new Date(c.started)), 0) / done.length : 0;
  const tone = st.n.failed ? "err" : done.length === j.cards.length ? "ok" : "mut";
  const stats = [["Took", took ? duration(took) : "–"], ["Downloaded", `${done.length} of ${j.cards.length}`], ["Size", bytes ? size(bytes) : "–"],
    ["Per episode", per ? duration(per) : "–"], ...(bytes && took ? [["Average", `${(bytes / 1e6 / (took / 1000)).toFixed(1)} MB/s`]] : [])];
  const rest = [st.n.failed && `${st.n.failed} failed`, st.n.stopped && `${st.n.stopped} stopped`, st.n.cancelled && `${st.n.cancelled} cancelled`].filter(Boolean);
  return el("div", { className: `job-done ${tone}` },
    el("b", { textContent: tone === "ok" ? "Job done" : rest.length ? `Job over · ${rest.join(" · ")}` : "Job over" }),
    el("div", { className: "cd-stats" }, ...stats.map(([k, v]) => el("div", {}, el("small", { textContent: k }), el("b", { textContent: v })))));
}
function listRow(c) {
  const started = new Date(c.started);
  const asking = isLive(c) && c.prompt;  // it waits for the person, not for the service: no pulse, no bar
  const sub = isLive(c)
    ? (asking ? svcName(c.service) : c.waiting ? `${svcName(c.service)} · in the queue`
      : isQueued(c) ? `${svcName(c.service)} · waiting for a slot` : `${svcName(c.service)} · ${afterTracks(c) || speedOf(c) || c.step}`)
    : c.outcome === "unavailable" && c.checks > 1 ? `${svcName(c.service)} · checked ${c.checks} times, last ${day(started)} ${time(started)}`
    : `${day(started)} ${time(started)}${c.ended ? ` · ${duration(new Date(c.ended) - started)}` : ""}`;
  const side = asking ? el("span", { className: "chip ask", textContent: "Waiting for your answer" })
    : isLive(c) ? (isQueued(c) ? el("span", { className: "chip", textContent: "Queued" }) : pulse())
    : el("span", { className: `chip o-${c.outcome}`, textContent: outcomeOf(c) });
  const row = el("button", { className: "crow" + (c.id === picked_run ? " sel" : "") + hovering(`row:${c.id}`), ariaCurrent: String(c.id === picked_run), dataset: { hk: `row:${c.id}`, fk: `row:${c.id}` }, onclick: () => pickRun(c.id) },
    thumb(`row:${c.id}`, posterOf(c)),
    el("span", {}, el("b", {}, el("span", { textContent: c.series }), el("em", { textContent: c.sxxeyy })),
      el("small", { textContent: c.attempts > 1 ? `${sub} · attempt ${c.attempts}` : sub }),
      ...(isLive(c) && !isQueued(c) && !asking ? [el("span", { className: "bar" }, el("i", { style: `width:${Number(c.live?.progress) || 0}%`, dataset: { k: `row:${c.id}` } }))] : [])),
    side);
  return row;
}
function markPicked(key) {
  const tools = document.querySelectorAll(".con-views [data-con-view]");
  const view = key === "serve" || [...tools].some((b) => b.dataset.conView === key) ? key : "downloads";
  tools.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.conView === view)));
  const chips = $("#con-running");
  chips.hidden = view !== "downloads" || !chips.childElementCount;
  document.querySelectorAll("#con-running .chip").forEach((r) => r.setAttribute("aria-current", String(r.dataset.fk === `chip:${key}`)));
  document.querySelectorAll("#con .crow").forEach((r) => {
    const on = !!key && r.dataset.hk === `row:${key}`;
    r.classList.toggle("sel", on); r.setAttribute("aria-current", String(on));
  });
  return view;
}
let runBackKey = null, activityDetail = null;
function activityIsVisible() {
  const route = parseRoute();
  return route.tab === "log" && !route.id && !$("#tab-log").hidden && !document.hidden
    && !current && !history.state?.inbox && !document.querySelector("dialog:modal");
}
function recordActivityDetail(id, tool = false) {
  if (innerWidth > 700 || !activityIsVisible()) return;
  const current = history.state?.activity;
  if (current?.id === id && current.tool === tool && current.backKey === runBackKey) {
    activityDetail = current;
    return;
  }
  activityDetail = { id, tool, backKey: runBackKey, hash: location.hash };
  history[current ? "replaceState" : "pushState"]({ ...history.state, activity: activityDetail }, "");
}
function syncActivityRoute(restoreFocus = true) {
  const detail = history.state?.activity;
  if (detail?.hash === location.hash) {
    if (activityDetail?.id === detail.id && picked_run === detail.id) return;
    activityDetail = detail;
    if (detail.tool) $(`#con-${detail.id}`).onclick();
    else pickRun(detail.id, detail.backKey);
  } else if (activityDetail || (!restoreFocus && innerWidth <= 700 && picked_run)) closeActivityDetail(restoreFocus);
}
function pickRun(id, backKey = null) {
  landOnLive = false;
  runBackKey = backKey;
  picked_run = id;
  recordActivityDetail(id);
  $("#con").classList.add("open");
  renderConsole();
  if (innerWidth <= 700) { scrollTo({ top: 0 }); focusHeading($("#cd-top-title")); }  // the list is out of sight: the keyboard goes with the view
}
function openActivityTool(show) {
  return () => {
    landOnLive = false;
    runBackKey = null;
    $("#cd-main").replaceChildren(loading("Loading…"));
    show();
    recordActivityDetail(picked_run, true);
    if (innerWidth <= 700) { scrollTo({ top: 0 }); focusHeading($("#cd-top-title")); }
  };
}
/* Waiting in downloads: folders Sonarr did not take, with why, imported anyway or deleted. */
async function showLeftovers() {
  picked_run = "left";
  $("#con").classList.add("open");
  markPicked(picked_run);
  $("#cd-top-title").textContent = "Waiting in downloads";
  $("#cd-raw").hidden = true; renderDock(null);
  $("#cd-foot").replaceChildren();
  let r;
  try { r = await api("/api/leftovers"); } catch (e) { return picked_run === "left" ? $("#cd-main").replaceChildren(failed(e.message, showLeftovers)) : undefined; }
  $("#con-left-n").textContent = r.items.length ? `(${r.items.length})` : "";
  if (picked_run !== "left") return;  // another pane was picked while this answer was on its way
  const act = (item, action, label, cls) => el("button", { className: `btn small ${cls}`, textContent: label, onclick: async (e) => {
    if (action === "delete" && !confirmClick(e.target, `Delete ${item.folder}?`)) return;
    e.target.disabled = true;
    try {
      await api(`/api/leftovers/${action}`, { method: "POST", wait: 360, body: JSON.stringify({ folder: item.folder }) });
      toast(action === "delete" ? `${item.folder} deleted` : `${item.series || item.folder}: imported by Sonarr`);
      showLeftovers();
    } catch (err) { e.target.disabled = false; toast(err.message, true); }
  } });
  const rows = r.items.map((it) => {
    const poster = posterSrc(S.series.find((x) => x.tvdbId === it.tvdbId)?.poster, it.series);
    const age = Math.floor((Date.now() / 1000 - it.since) / 86400);
    return el("div", { className: "left-row wait-row" }, el("img", { alt: "", loading: "lazy", src: poster, onerror: posterFail(it.series) }),
      el("div", {}, el("b", { textContent: `${it.series || `TVDB ${it.tvdbId}`} ${it.sxxeyy}` }),
        el("small", { className: "why", textContent: it.cause || (it.outcome ? OUTCOME[it.outcome] : "No download history for it") }),
        el("small", { textContent: `${it.size >= 2 ** 30 ? `${(it.size / 2 ** 30).toFixed(1)} GB` : `${Math.max(1, Math.round(it.size / 2 ** 20))} MB`} · waiting ${age < 1 ? "since today" : COUNT.day(age)} · ${it.sonarr_path}` }),
        ...(it.by_hand ? [el("small", { className: "left-hand", textContent: "Download only: kept until you import or delete it" })] : [])),
      el("div", { className: "btns" }, act(it, "import", it.by_hand ? "Import" : "Import anyway", ""), act(it, "delete", "Delete", "danger")));
  });
  $("#cd-main").replaceChildren(el("div", { style: "display:grid;gap:14px" },
    el("div", { className: "cd-head" }, el("div", {}, el("h2", { textContent: "Waiting in downloads" }),
      el("small", { className: "line1", textContent: r.days > 0 ? `Deleted on their own after ${r.days} days (Settings › Downloading › Automation).` : "Kept until you delete them (Settings › Downloading › Automation)." }))),
    ...(rows.length ? [el("div", {}, ...rows)] : [el("p", { className: "muted", textContent: "Nothing waits: every download went to Sonarr." })])));
}
$("#con-left").onclick = openActivityTool(showLeftovers);

/* Catch up: the aired episodes DownStream's series still miss (those before a series got its service, or the
   automatic sync gave up on). Within so many days, or all. */
let missingDays = 30, missingSonarr = "", missingSeq = 0;  // missingSeq: the newest ask, an older answer is dropped
const missingSubmissions = new Map();  // Sonarr name -> episode ID -> submission state
let updateMissingButtons = null;
/* Catch up and Upgrades for another Sonarr (a 4K one) too: which one, beside the rest; one whose ladder was never chosen
   says so, and nothing is downloaded for it. */
function sonarrPicker(picked, pick) {
  const others = S.config.settings.sonarrs || [];
  if (!others.length) return null;
  return el("div", { className: "ax-seg", role: "group", ariaLabel: "Which Sonarr" },
    ...["", ...others.map((i) => i.name)].map((n) => el("button", { type: "button", textContent: n || mainSonarr(),
      ariaPressed: String(picked === n), onclick: () => pick(n) })));
}
function unsetNote(name) {
  const inst = (S.config.settings.sonarrs || []).find((i) => i.name === name);
  return inst && !inst.quality_ladder ? el("p", { className: "status-err", textContent: `Sonarr ${name} has no quality ladder chosen: nothing is downloaded for it until you choose one in Settings › Connections › Sonarr.` }) : null;
}
async function showMissing() {
  picked_run = "missing";
  const seq = ++missingSeq;
  updateMissingButtons = null;
  $("#con").classList.add("open");
  markPicked(picked_run);
  $("#cd-top-title").textContent = "Catch up";
  $("#cd-raw").hidden = true; renderDock(null);
  $("#cd-foot").replaceChildren();
  $("#cd-main").replaceChildren(loading("Asking Sonarr what your series miss…"));
  let r;
  if (missingSonarr && !(S.config.settings.sonarrs || []).some((i) => i.name === missingSonarr)) missingSonarr = "";
  const sonarr = missingSonarr, instance = savedSonarr(sonarr);
  if (!missingSubmissions.has(instance)) missingSubmissions.set(instance, new Map());
  const submissions = missingSubmissions.get(instance);
  const accepted = new Set([...submissions].filter(([, state]) => state === "accepted").map(([id]) => id));
  const stillShowing = () => picked_run === "missing" && seq === missingSeq;
  const q = new URLSearchParams({ ...(missingDays ? { days: missingDays } : {}), ...(instance ? { sonarr: instance } : {}) });
  // wait: as long as the server waits for a busy Sonarr (120 s)
  try { r = await api(`/api/missing${q.size ? `?${q}` : ""}`, { wait: 130 }); } catch (e) { return stillShowing() ? $("#cd-main").replaceChildren(failed(e.message, showMissing)) : undefined; }
  if (!stillShowing()) return;
  for (const { episodeId } of r.items) if (accepted.has(episodeId)) submissions.delete(episodeId);
  const ages = el("div", { className: "ax-seg", role: "group", ariaLabel: "Aired within" }, ...[[7, "7 days"], [30, "30 days"], [90, "90 days"], [0, "All"]].map(([d, label]) =>
    el("button", { type: "button", textContent: label, ariaPressed: String(missingDays === d), onclick: () => { missingDays = d; showMissing(); } })));
  const unset = unsetNote(sonarr);
  const rowButtons = new Map();
  const available = (id) => !unset && !submissions.has(id);
  const remaining = () => [...rowButtons.keys()].filter(available);
  const bulkLabel = (count) => count === 1 ? "Download it" : `Download the ${count}`;
  const updateButtons = () => {
    for (const [id, button] of rowButtons) button.ariaDisabled = String(!available(id));
    const count = remaining().length;
    go.disabled = !count;
    if (count) go.textContent = bulkLabel(count);
  };
  const download = async (ids) => {
    const episodeIds = ids.filter(available);
    if (!episodeIds.length) return;
    episodeIds.forEach((id) => submissions.set(id, "pending"));
    if (picked_run === "missing") updateMissingButtons?.();
    try {
      await api("/api/download", { method: "POST", body: JSON.stringify({ episodeIds, ...(instance ? { sonarr: instance } : {}) }) });
      episodeIds.forEach((id) => submissions.set(id, "accepted"));
      toast(episodeIds.length === 1 ? "1 episode queued" : `${episodeIds.length} episodes queued, one after the other`);
    } catch (err) {
      episodeIds.forEach((id) => submissions.delete(id));
      if (picked_run === "missing") updateMissingButtons?.();
      toast(err.message, true);
    }
  };
  const go = el("button", { className: "btn primary", textContent: bulkLabel(r.items.length), hidden: !r.items.length || !!unset,
    onclick: () => download(remaining()) });
  const rows = r.items.map((it) => {
    const poster = posterSrc(S.series.find((x) => x.tvdbId === it.tvdbId)?.poster, it.series);
    const season = Number(/^S(\d+)E/.exec(it.sxxeyy)?.[1]);
    const service = seasonTag(season, it.tvdbId);
    const button = el("button", { type: "button", className: "btn small", textContent: "Download",
      ariaLabel: trWith("Download {0} {1}", it.series, it.sxxeyy), disabled: !!unset, onclick: () => download([it.episodeId]) });
    rowButtons.set(it.episodeId, button);
    return el("div", { className: "left-row miss-row" }, el("img", { alt: "", loading: "lazy", src: poster, onerror: posterFail(it.series) }),
      el("div", {}, el("b", { textContent: `${it.series} ${it.sxxeyy}` }),
        el("small", {}, ...(it.title ? [episodeTitle(it.tvdbId, it.sxxeyy, it.title), " · "] : []), `aired ${ago(it.aired)}`),
        service ? el("span", { className: "sv-chip", textContent: svcName(service) }) : ""), button);
  });
  updateMissingButtons = updateButtons;
  updateButtons();
  $("#cd-main").replaceChildren(el("div", { style: "display:grid;gap:14px" },
    el("div", { className: "cd-head" }, el("div", {}, el("h2", { textContent: "Catch up" }),
      el("small", { className: "line1", textContent: "Episodes that aired, are monitored and have no file in Sonarr, for the series Unshackle downloads. The automatic sync only looks at recent ones." }))),
    ...[sonarrPicker(sonarr, (n) => { missingSonarr = n; showMissing(); }), unset].filter(Boolean),
    el("div", { className: "miss-bar" }, ages, go),
    ...(rows.length ? [el("div", {}, ...rows)] : [el("p", { className: "muted", textContent: missingDays ? `Nothing missing from the last ${missingDays} days.` : "Nothing missing: every aired episode has its file." })])));
}
$("#con-missing").onclick = openActivityTool(showMissing);

/* Upgrades: the files of the series with a quality ladder that are not on its first step, checked against the
   service's tracks (a series' episodes 10 at a time, in the background; answers kept); those it has on an earlier step are replaced. */
let upgradeTimer = null, upgradePick = new Set(), upgradeOpen = new Set(), upgradeSonarr = "", upgradeSeq = 0;  // upgradeSeq: the newest ask, an older answer is dropped
let upgradeLast = null, upgradeLastSonarr = "";  // the last answer: a tick of a box draws again from it, without asking the server
async function showUpgrades(fresh = true) {
  picked_run = "upgrades";
  clearTimeout(upgradeTimer);
  $("#con").classList.add("open");
  markPicked(picked_run);
  $("#cd-top-title").textContent = "Upgrades";
  $("#cd-raw").hidden = true; renderDock(null);
  $("#cd-foot").replaceChildren();
  let r;
  if (upgradeSonarr && !(S.config.settings.sonarrs || []).some((i) => i.name === upgradeSonarr)) upgradeSonarr = "";
  let sonarr = upgradeSonarr;  // the one this list is for: the buttons send it, whatever the picker says by then
  if (fresh !== false || !upgradeLast) {
    const seq = ++upgradeSeq;
    let got;  // wait: as long as the server waits for a busy Sonarr (120 s)
    try { got = await api(`/api/upgrades${sonarr ? `?sonarr=${encodeURIComponent(savedSonarr(sonarr))}` : ""}`, { wait: 130 }); }
    catch (e) { return seq === upgradeSeq && picked_run === "upgrades" ? $("#cd-main").replaceChildren(failed(e.message, showUpgrades)) : undefined; }
    if (seq !== upgradeSeq) return;
    r = upgradeLast = got;
    upgradeLastSonarr = sonarr;
  } else { r = upgradeLast; sonarr = upgradeLastSonarr; }
  if (picked_run !== "upgrades") return;
  const scan = r.scan, free = r.items.filter((i) => !i.running), picked = free.filter((i) => upgradePick.has(i.episodeId));
  // every series, or one from its card (asked afresh); the ticks only choose what is replaced (by mj23au, #18)
  const checkUp = async (button, only = []) => {
    button.disabled = true;
    try { await api(scan.running ? "/api/upgrades/stop" : "/api/upgrades/check", { method: "POST", body: JSON.stringify({ sonarr: savedSonarr(sonarr), series: only }) }); } catch (err) { toast(err.message, true); }
    showUpgrades();
  };
  // a stopped check ends the batch it is asking (up to 10 episodes of a series): said, so Stop is seen to work
  const check = el("button", { className: "btn" + (scan.running ? " danger" : ""), disabled: !!scan.stopping,
    textContent: scan.stopping ? "Stopping after this batch…" : scan.running ? "Stop the check" : r.checked ? "Check again" : "Check now", onclick: (e) => checkUp(e.target) });
  const go = el("button", { className: "btn primary", hidden: !picked.length || scan.running,
    textContent: picked.length === 1 ? "Replace it" : `Replace the ${picked.length} selected`, onclick: async (e) => {
      e.target.disabled = true;
      try {
        await api("/api/download", { method: "POST", body: JSON.stringify({ episodeIds: picked.map((i) => i.episodeId), replace: true, ...(sonarr ? { sonarr: savedSonarr(sonarr) } : {}) }) });
        toast(picked.length === 1 ? "1 episode queued, replacing its file" : `${picked.length} episodes queued, replacing their files`);
        picked.forEach((i) => upgradePick.delete(i.episodeId));
        showUpgrades();
      } catch (err) { e.target.disabled = false; toast(err.message, true); }
    } });
  const state = scan.running ? `Checking ${scan.done} of ${scan.total}${scan.sonarr ? ` in ${scan.sonarr}` : ""}${scan.series ? ` · ${scan.series}` : ""}…`
    : r.checked ? `Checked ${ago(r.checked)}${r.stopped ? ", stopped before the end" : ""}${scan.errors ? ` · ${scan.errors} could not be asked` : ""}` : "Not checked yet.";
  const selAll = el("button", { className: "btn", hidden: !free.length || scan.running,
    textContent: picked.length === free.length ? "Select none" : "Select all",
    onclick: () => { if (picked.length === free.length) upgradePick.clear(); else free.forEach((i) => upgradePick.add(i.episodeId)); showUpgrades(false); } });
  const bySeries = new Map();
  for (const it of r.items) { const k = `${it.tvdbId}|${it.series}`; if (!bySeries.has(k)) bySeries.set(k, []); bySeries.get(k).push(it); }
  const FIN = { joining: "Joining parts", finishing: "Finishing", renaming: "Renaming", importing: "Importing" };
  const liveBy = new Map(runCards.filter((c) => isLive(c) && (c.instance || "") === sonarr).map((c) => [`${c.tvdbId}|${c.sxxeyy}`, c]));
  const liveOf = (it) => liveBy.get(`${it.tvdbId}|${it.sxxeyy}`);  // one lookup per row, not a scan of every card
  const stateOf = (c) => !c ? "" : c.waiting || isQueued(c) ? "Queued" : FIN[c.step] || `Downloading ${Math.round(Number(c.live?.progress) || 0)}%`;
  const rows = [...bySeries].map(([k, eps]) => {
    const poster = posterSrc(S.series.find((x) => x.tvdbId === eps[0].tvdbId)?.poster, eps[0].series);
    const ids = eps.filter((i) => !i.running).map((i) => i.episodeId), n = ids.filter((id) => upgradePick.has(id)).length;
    const all = el("input", { type: "checkbox", checked: ids.length > 0 && n === ids.length, indeterminate: n > 0 && n < ids.length, disabled: !ids.length,
      ariaLabel: `Select every ${eps[0].series} episode`,
      onclick: (e) => e.stopPropagation(),
      onchange: (e) => { ids.forEach((id) => (e.target.checked ? upgradePick.add(id) : upgradePick.delete(id))); showUpgrades(false); } });
    const busy = eps.filter((i) => i.running), queued = busy.filter((i) => { const c = liveOf(i); return !c || c.waiting || isQueued(c); }).length;
    const busyText = [busy.length - queued && `${busy.length - queued} downloading`, queued && `${queued} queued`].filter(Boolean).join(", ");
    const list = eps.map((it) => {
      const box = el("input", { type: "checkbox", checked: upgradePick.has(it.episodeId), disabled: it.running, ariaLabel: `Replace ${it.series} ${it.sxxeyy}`,
        onchange: (e) => { if (e.target.checked) upgradePick.add(it.episodeId); else upgradePick.delete(it.episodeId); showUpgrades(false); } });
      return el("label", { className: "left-row up-row up-ep" }, box,
        el("div", {}, el("b", { textContent: it.sxxeyy }),
          el("small", { textContent: `${it.file} here${it.fileStep ? ` (step ${it.fileStep})` : " (outside the ladder)"} → ${it.better} on the service (step ${it.betterStep} of ${it.ladder})` }),
          ...(it.running ? [el("small", { className: "left-hand up-live", textContent: `↓ ${stateOf(liveOf(it)) || "Being replaced now"}` })] : [])));
    });
    const card = el("details", { className: "up-card", open: upgradeOpen.has(k), ontoggle: (e) => { if (e.target.open) upgradeOpen.add(k); else upgradeOpen.delete(k); } },
      el("summary", { className: "left-row up-row" }, all, thumb(`up:${eps[0].tvdbId}`, poster),  // the same image every 3 s
        el("div", {}, el("b", { textContent: eps[0].series }),
          el("small", { textContent: [eps.length === 1 ? "1 episode" : `${eps.length} episodes`, n && `${n} selected`, busyText,
            r.seriesChecked?.[eps[0].tvdbId] && `checked ${ago(r.seriesChecked[eps[0].tvdbId])}`].filter(Boolean).join(" · ") }),
          ...(busy.length ? [el("small", { className: "left-hand up-live", textContent: "↓ Replacing" })] : [])),
        el("button", { type: "button", className: "btn small", textContent: "Check", hidden: scan.running,
          title: `Ask the service again about ${eps[0].series}`,
          onclick: (e) => { e.preventDefault(); e.stopPropagation(); checkUp(e.target, [eps[0].tvdbId]); } })),
      ...list);
    return card;
  });
  $("#cd-main").replaceChildren(el("div", { style: "display:grid;gap:14px" },
    el("div", { className: "cd-head" }, el("div", {}, el("h2", { textContent: "Upgrades" }),
      el("small", { textContent: "Your quality ladder decides which files can be upgraded. Checks run in batches of up to 10 episodes per series. Results are kept for the time set in Settings › Quality & Upgrades › Upgrades. Replacing a file can improve it even when Sonarr ranks both versions the same (for example, 1080p H.264 and H.265)." }))),
    ...[sonarrPicker(sonarr, (n) => { upgradeSonarr = n; upgradePick.clear(); upgradeOpen.clear(); showUpgrades(); }), unsetNote(sonarr)].filter(Boolean),
    el("div", { className: "miss-bar" }, el("span", { className: "muted", textContent: state }), el("span", { className: "up-acts" }, selAll, check, go)),
    ...(rows.length ? [el("div", {}, ...rows)] : scan.running || r.checked ? [el("p", { className: "muted", textContent: scan.running ? "Nothing better found yet." : "Nothing better on the services: every file is already on the best step they have." })] : [])));
  // asked again every 3 s while something runs, but not while Activity or the tab is out of sight
  const tick = () => { if (picked_run !== "upgrades") return; if (document.hidden || $("#tab-log").hidden) upgradeTimer = setTimeout(tick, 3000); else showUpgrades(); };
  if (scan.running || r.items.some((i) => i.running)) upgradeTimer = setTimeout(tick, 3000);
}
$("#con-upgrades").onclick = openActivityTool(showUpgrades);

/* Languages (Sonarr 5): the library's files without the preferred audio language, or without any accepted one, read
   from Sonarr's own tracks (nothing opened). Nothing ticked at first: the first are watched for their language (added,
   or the episode got again, once their service has it), the others downloaded again. */
let langTimer = null, langPick = new Set(), langLast = null;
async function showLanguages(fresh = true) {
  picked_run = "languages";
  clearTimeout(langTimer);
  $("#con").classList.add("open");
  markPicked(picked_run);
  $("#cd-top-title").textContent = "Languages";
  $("#cd-raw").hidden = true; renderDock(null);
  $("#cd-foot").replaceChildren();
  let r;
  if (fresh !== false || !langLast) {
    try { r = langLast = await api("/api/languages"); }
    catch (e) { return picked_run === "languages" ? $("#cd-main").replaceChildren(failed(e.message, showLanguages)) : undefined; }
  } else r = langLast;
  if (picked_run !== "languages") return;
  const scan = r.scan;
  const check = el("button", { className: "btn" + (scan.running ? " danger" : ""), textContent: scan.running ? "Stop the check" : r.checked ? "Check again" : "Check now",
    onclick: async (e) => {
      e.target.disabled = true;
      try { await api(scan.running ? "/api/languages/stop" : "/api/languages/check", { method: "POST", body: "{}" }); } catch (err) { toast(err.message, true); }
      showLanguages();
    } });
  const state = scan.running ? `Checking ${scan.done} of ${scan.total}${scan.series ? ` · ${scan.series}` : ""}…`
    : r.checked ? `Checked ${ago(r.checked)}${r.stopped ? ", stopped before the end" : ""}${scan.errors ? ` · ${scan.errors} could not be asked` : ""}` : "Not checked yet.";
  const group = (lacks) => r.items.filter((i) => i.lacks === lacks);
  const section = (lacks, title, help, act) => {
    const items = group(lacks), free = items.filter((i) => !i.waiting), picked = free.filter((i) => langPick.has(i.episodeId));
    if (!items.length) return [];
    const go = el("button", { className: "btn primary small", hidden: !picked.length, textContent: act(picked.length), onclick: async (e) => {
      e.target.disabled = true;
      const ids = picked.map((i) => i.episodeId);
      try {
        if (lacks === "preferred") await api("/api/languages/wait", { method: "POST", body: JSON.stringify({ episodeIds: ids }) });
        else await api("/api/download", { method: "POST", body: JSON.stringify({ episodeIds: ids, replace: true }) });
        toast(lacks === "preferred" ? `${ids.length} episode${ids.length > 1 ? "s" : ""} watched for their audio` : `${ids.length} episode${ids.length > 1 ? "s" : ""} queued again`);
        ids.forEach((id) => langPick.delete(id));
        showLanguages();
      } catch (err) { e.target.disabled = false; toast(err.message, true); }
    } });
    const all = el("button", { className: "btn small", hidden: !free.length, textContent: picked.length === free.length ? "Select none" : "Select all",
      onclick: () => { if (picked.length === free.length) free.forEach((i) => langPick.delete(i.episodeId)); else free.forEach((i) => langPick.add(i.episodeId)); showLanguages(false); } });
    const rows = items.map((it) => el("label", { className: "left-row up-row" },
      el("input", { type: "checkbox", checked: langPick.has(it.episodeId), disabled: it.waiting, ariaLabel: `${it.series} ${it.sxxeyy}`,
        onchange: (e) => { if (e.target.checked) langPick.add(it.episodeId); else langPick.delete(it.episodeId); showLanguages(false); } }),
      thumb(`lang:${it.episodeId}`, S.series.find((x) => x.tvdbId === it.tvdbId)?.poster || ""),  // one image per row
      el("div", {}, el("b", { textContent: `${it.series} ${it.sxxeyy}` }),
        el("small", { textContent: [`Audio: ${it.audio.join(", ")}`, it.forced.length && `forced subtitles: ${it.forced.join(", ")}`, it.file].filter(Boolean).join(" · ") }),
        ...(it.waiting ? [el("small", { className: "left-hand", textContent: `Watched for the ${it.want} audio` })] : []))));
    return [el("div", { className: "miss-bar" }, el("span", {}, el("b", { textContent: `${title} (${items.length})` }), el("br"), el("small", { className: "muted", textContent: help })),
      el("span", { className: "up-acts" }, all, go)), el("div", {}, ...rows)];
  };
  const parts = [
    ...section("preferred", "Without the preferred audio", "Watch for it: once the series' service has that language, it is added to the file or the episode is downloaded again, as set in Settings › Downloading › Download options.",
      (n) => (n === 1 ? "Watch for it" : `Watch for the ${n}`)),
    ...section("accepted", "Without an accepted audio", "None of the series' accepted audio languages: download the episode again from its service.",
      (n) => (n === 1 ? "Download it again" : `Download the ${n} again`)),
  ];
  $("#cd-main").replaceChildren(el("div", { style: "display:grid;gap:14px" },
    el("div", { className: "cd-head" }, el("div", {}, el("h2", { textContent: "Languages" }),
      el("small", { className: "line1", textContent: "Your files without your audio languages, read from Sonarr 5's own tracks: no file is opened, and nothing is downloaded until you choose. Only the series set up here are checked, against their accepted and preferred audio languages." }))),
    el("div", { className: "miss-bar" }, el("span", { className: "muted", textContent: state }), el("span", { className: "up-acts" }, check)),
    ...(parts.length ? parts : [el("p", { className: "muted", textContent: scan.running ? "Nothing found yet." : r.checked ? "Every file has your audio languages." : "Check now reads each series' files from Sonarr." })])));
  const tick = () => { if (picked_run !== "languages") return; if (document.hidden || $("#tab-log").hidden) langTimer = setTimeout(tick, 3000); else showLanguages(); };
  if (scan.running) langTimer = setTimeout(tick, 3000);
}
$("#con-languages").onclick = openActivityTool(showLanguages);

/* Stats: what the history adds up to, in the detail pane. */
async function showStats() {
  picked_run = "stats";
  $("#con").classList.add("open");
  markPicked(picked_run);
  $("#cd-top-title").textContent = "Stats";
  $("#cd-raw").hidden = true; renderDock(null);
  $("#cd-foot").replaceChildren();
  let st;
  try { st = await api("/api/stats"); } catch (e) { return picked_run === "stats" ? $("#cd-main").replaceChildren(failed(e.message, showStats)) : undefined; }
  if (picked_run !== "stats") return;  // another pane was picked while this answer was on its way
  const m = st.month, fmt = (v, unit = "") => v === null || v === undefined ? "–" : `${v}${unit}`;
  const max = Math.max(1, ...st.weeks.map((w) => w.downloaded + w.failed + w.kept));
  const weekOf = (w, month = "short") => new Date(`${w.start}T00:00`).toLocaleDateString(LOCALE, { day: "numeric", month });
  const weeks = el("div", { className: "weeks", ariaHidden: "true" }, ...st.weeks.map((w) => {  // drawn for the eye: the table under it has the numbers
    const n = w.downloaded + w.failed + w.kept, h = (k) => `height:${(w[k] / max) * 130}px`;
    return el("div", { className: "w", title: `Week of ${weekOf(w)}: ${w.downloaded} downloaded, ${w.kept} kept, ${w.failed} failed` },
      el("span", { className: "stack" }, el("i", { className: "ok", style: h("downloaded") }), el("i", { className: "kp", style: h("kept") }), el("i", { className: "ko", style: h("failed") })),
      el("span", {}, el("b", { textContent: n || "" }), el("br"), el("small", { textContent: weekOf(w, "numeric") })));
  }));
  const perWeek = el("table", { className: "svc-table" }, el("caption", { className: "sr-only", textContent: "Downloads per week, the last 8 weeks" }),
    el("thead", {}, el("tr", {}, ...["Week", "Downloaded", "Failed", "Kept"].map((t) => el("th", { textContent: t })))),
    el("tbody", {}, ...st.weeks.map((w) => el("tr", {}, el("th", { scope: "row", textContent: weekOf(w) }), el("td", { textContent: w.downloaded }), el("td", { textContent: w.failed }), el("td", { textContent: w.kept })))));
  const table = el("table", { className: "svc-table" }, el("thead", {}, el("tr", {}, ...["Service", "Downloaded", "Failed", "Kept", "Success", "Last success", "Average"].map((t) => el("th", { textContent: t })))),
    el("tbody", {}, ...st.services.map((v) => el("tr", {}, el("td", {}, el("b", { textContent: svcName(v.service) })), el("td", { textContent: v.downloaded }),
      el("td", { className: v.failed ? "bad" : "", textContent: v.failed }), el("td", { textContent: v.kept }),
      el("td", { className: v.success === null ? "" : v.success < 70 ? "bad" : "fine", textContent: fmt(v.success, "%") }),
      el("td", { textContent: v.last_success ? ago(v.last_success) : "never" }), el("td", { textContent: v.average ? duration(v.average * 1000) : "–" })))));
  $("#cd-main").replaceChildren(el("div", { style: "display:grid;grid-template-columns:minmax(0,1fr);gap:22px" },
    el("div", { className: "cd-head" }, el("div", {}, el("h2", { textContent: "Stats" }),
      el("small", { className: "line1", textContent: st.since ? `From the history kept since ${day(new Date(st.since))}` : "Nothing in the history yet. Start a download from Series, or select Run sync now." }))),
    el("div", { className: "kpis" }, ...[["Downloaded, 30 days", fmt(m.downloaded)], ["Success rate", fmt(m.success, "%")], ["Failed", fmt(m.failed)],
      ["Kept", fmt(m.kept)], ["Average time", m.average ? duration(m.average * 1000) : "–"]]
      .map(([k, v]) => el("div", {}, el("small", { textContent: k }), el("b", { textContent: v })))),
    el("div", { style: "display:grid;gap:8px" }, weeks, el("div", { className: "legend", ariaHidden: "true" }, el("span", {}, el("i", { className: "ok", style: "background:var(--ok)" }), "Downloaded"),
      el("span", {}, el("i", { style: "background:var(--warn)" }), "Kept"), el("span", {}, el("i", { style: "background:var(--err)" }), "Failed"))),
    perWeek,
    st.services.length ? el("div", { className: "svc-scroll" }, table) : ""));
}
$("#con-stats").onclick = openActivityTool(showStats);
$("#con-downloads").onclick = (e) => {
  landOnLive = false;
  if (innerWidth > 700 && e.currentTarget.getAttribute("aria-pressed") === "true") return;
  if (history.state?.activity) return history.back();
  runBackKey = null;
  $("#con").classList.remove("open"); picked_run = null; renderConsole();
};
$("#cd-back").onclick = () => history.state?.activity ? history.back() : closeActivityDetail();
function closeActivityDetail(restoreFocus = true) {
  landOnLive = false;
  activityDetail = null;
  const from = picked_run, trigger = runBackKey;
  runBackKey = null;
  $("#con").classList.remove("open"); picked_run = null; renderConsole();
  if (!restoreFocus) return;
  if (trigger) {
    const chip = $(`#con-running [data-fk="${trigger}"]`);
    if (chip) {
      const strip = $("#con-running"), start = strip.getBoundingClientRect().left;
      const { left, right, width } = chip.getBoundingClientRect();
      const padding = parseFloat(getComputedStyle(strip).scrollPaddingInlineEnd) || 0;
      const end = start + strip.clientWidth - Math.min(padding, Math.max(0, strip.clientWidth - width));
      // Only move the strip; Back should not jump the page.
      if (left < start) strip.scrollLeft += left - start;
      else if (right > end) strip.scrollLeft += right - end;
    }
    (chip || $("#con-downloads")).focus({ preventScroll: true });
  } else {
    ($(`[data-fk="row:${from}"]`) || document.getElementById(`con-${from}`) ||
      $("#con-downloads")).focus({ preventScroll: true });
  }
}
let searchTimer = null;  // typed: the history filtered once the typing pauses, not at each key
$("#con-search").oninput = () => { clearTimeout(searchTimer); searchTimer = setTimeout(renderConsole, 150); };
function setConFilter(f) {
  conFilter = f;
  document.querySelectorAll("#tab-log .con-filters button").forEach((x) => x.setAttribute("aria-pressed", x.dataset.f === f));
  renderConsole();
}
document.querySelectorAll("#tab-log .con-filters button").forEach((b) => b.onclick = () => setConFilter(b.dataset.f));
const moreRuns = () => { if (!$("#runs-more").hidden) { runsShown += 50; renderConsole(); } };
$("#runs-more").onclick = moreRuns;
$("#runs-history").addEventListener("scroll", (e) => { const h = e.target; if (h.scrollTop + h.clientHeight > h.scrollHeight - 300) moreRuns(); }, { passive: true });
addEventListener("scroll", () => {  // a phone: the list is the page
  if (!$("#tab-log").hidden && innerWidth <= 700 && scrollY + innerHeight > document.documentElement.scrollHeight - 400) moreRuns();
}, { passive: true });

const STEPS = ["Queued", "Downloading", "Decrypting and muxing", "Joining parts", "Renaming", "Sonarr import"];
const STEP_STATE = { done: "Done", now: "Running", fail: "Failed", halt: "Stopped", "": "Waiting" };  // each step's state in words (warn: the outcome's own), the bar's colour aside
function stepStates(c) {
  // past the last step ("done") only a success or a kept file gets here: anything else ended on the last step, not after it
  const at = Math.min(STEPS.length - 1, c.step === "downloading" && afterTracks(c) ? 2  // every track in: serve makes the file
    : { queued: 0, downloading: 1, joining: 3, finishing: 3, renaming: 4, importing: 5, done: 6 }[c.step] ?? 0);
  return STEPS.map((_, i) => {
    if (i === 3 && c.parts === 1) return "skip";  // one file: nothing to join
    if (c.outcome === "downloaded") return "done";
    if (c.outcome === "kept" || c.outcome === "import") return i < 5 ? "done" : "warn";
    if (i < at) return "done";
    if (i === at) return { running: "now", failed: "fail", stopped: "halt", interrupted: "halt", unavailable: "halt" }[c.outcome] || "halt";
    return "";
  });
}
function renderDetail(c) {
  const series = S.series.find((x) => x.tvdbId === c.tvdbId);
  const started = new Date(c.started);
  const acts = [series ? el("button", { className: "btn small", textContent: "Open series", dataset: { fk: "open" }, onclick: () => openDrawer(series) }) : "", ...runActs(c)].filter(Boolean);
  const onService = c.serviceEpisode && c.serviceEpisode !== c.sxxeyy ? `, as ${c.serviceEpisode}` : "";
  const head = el("div", { className: "cd-head" }, thumb("detail", posterOf(c)),
    el("div", {}, el("h2", { textContent: `${c.series} ${c.sxxeyy}` }),
      el("small", { className: "line1", textContent: `${svcName(c.service)}${onService} · ${KIND[c.kind] || c.kind} · started ${day(started)} ${started.toLocaleTimeString(LOCALE)}` }),
      el("small", { className: "line2" }, el("b", { textContent: `${svcName(c.service)}${onService}` }), `${KIND[c.kind] || c.kind} · ${day(started)} ${time(started)}`)),
    el("div", { className: "act" }, ...acts));
  const topTitle = `${c.series} ${c.sxxeyy}`;
  $("#cd-top-title").textContent = $("#cd-top-title").title = topTitle;
  $("#cd-foot").replaceChildren(...acts.map((b) => { const copy = b.cloneNode(true); copy.onclick = b.onclick; return copy; }));
  const parts = [head, ...runBody(c)];
  $("#cd-main").replaceChildren(el("div", { style: "display:grid;gap:18px" }, ...parts));
  glideBars($("#cd-main"));
  $("#cd-raw").hidden = !!c.waiting;  // not started: no output yet
  if ($("#cd-raw").open && !c.waiting && termFor !== c.id) streamRun(c);
  renderDock(c.waiting ? null : dockOf(c));
}
/* The bar at the bottom of a job or a download: the episode going on (or how it ended), the job's actions on a phone
   (its head has them on a wide screen), and the output, opened over the page. Its elements stay from one draw to the
   next (a live download redraws each second): a press started on a button is not lost. */
const DOCK = {
  term: '<path d="m5 8 4 4-4 4M12 16h7"/>', up: '<path d="M6 15l6-6 6 6"/>', pause: '<path d="M8 5v14M16 5v14"/>', play: '<path d="M7 5v14l11-7z"/>',
  opts: '<path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/>',
  retry: '<path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/>', stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  series: '<rect x="3" y="5" width="18" height="12" rx="2"/><path d="M8 21h8M12 17v4"/>',
};
function dockOf(c) {  // one download: where it stands, in a line
  const live = isLive(c), pct = Math.round(Number(c.live?.progress) || 0);
  const track = (c.tracks || []).find((t) => t.progress < 100)?.label;
  const line = live ? [afterTracks(c) || (FINISHING.has(c.step) ? c.step : track && `downloading ${track}`), speedOf(c), timeLeft(c) && `${timeLeft(c)} left`].filter(Boolean).join(" · ")
    : [outcomeOf(c), c.cause].filter(Boolean).join(" · ");
  return { ep: c.sxxeyy, line, pct: live ? `${pct}%` : c.outcome === "downloaded" ? "✓" : "", tone: live ? "" : c.outcome === "downloaded" ? "ok" : c.outcome === "failed" ? "err" : "",
    progress: live ? pct : 100, running: live && !isQueued(c) && !c.prompt, acts: [] };
}
function renderDock(d) {
  const dock = $("#dock"), detail = $("#con-detail");
  detail.classList.toggle("docked", !!d);
  detail.classList.toggle("docked-acts", !!d?.acts.length);
  dock.hidden = !d;
  if (!d) return closeSheet();
  if (!dock.firstChild) {
    const svg = (path) => { const s = document.createElementNS("http://www.w3.org/2000/svg", "svg"); s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("aria-hidden", "true"); s.innerHTML = path; return s; };
    dock.append(el("span", { className: "d-ico" }, svg(DOCK.term)),
      el("div", { className: "d-mid" }, el("div", { className: "d-l1" }, el("b"), el("span"), el("em")), el("span", { className: "bar" }, el("i"))),
      el("div", { className: "d-acts" }), el("span", { className: "d-sep" }),
      el("button", { type: "button", className: "d-open", ariaLabel: "Show the output", ariaExpanded: "false", onclick: () => (dock.classList.contains("open") ? closeSheet() : openSheet()) }, svg(DOCK.up)));
  }
  const [b, span, em] = dock.querySelector(".d-l1").children;
  b.textContent = d.ep; span.textContent = d.line; span.title = d.line; em.textContent = d.pct; em.className = d.tone || "";
  dock.classList.toggle("running", d.running);
  const bar = dock.querySelector(".bar");
  bar.className = d.running ? "bar" : d.tone === "ok" ? "bar done" : "bar idle";
  bar.firstElementChild.style.width = `${d.progress}%`;
  const acts = dock.querySelector(".d-acts"), key = d.acts.map((a) => `${a.key}:${a.label}`).join("|");
  if (acts.dataset.key !== key) {  // rebuilt only when they change: a press is not lost to a redraw
    acts.dataset.key = key;
    acts.replaceChildren(...d.acts.map((a) => { const btn = el("button", { type: "button", className: a.cls || "", ariaLabel: a.label }); btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${a.icon}</svg>`; return btn; }));
  }
  [...acts.children].forEach((btn, i) => { btn.onclick = () => d.acts[i].go(btn); });  // the latest job state
  dock.querySelector(".d-sep").hidden = !d.acts.length;
}
/* The output, in the bar itself: it grows upwards and folds back (not over the page: a terminal under a transform
   took its scrollbar's drags wrong). */
function openSheet() {
  const raw = $("#cd-raw"), dock = $("#dock");
  dock.prepend(raw);
  dock.classList.add("open");
  dock.querySelector(".d-open").setAttribute("aria-expanded", String(true));
  raw.open = true;  // its toggle streams the output
  // in the page's flow now: scrolled into view at its open size, with the pinned bars it no longer counts among
  measureBars();
  dock.scrollIntoView?.({ behavior: SCROLL, block: "nearest" });
}
function closeSheet() {
  const raw = $("#cd-raw"), dock = $("#dock");
  if (!dock.classList.contains("open")) return;
  dock.classList.remove("open");
  dock.querySelector(".d-open").setAttribute("aria-expanded", String(false));
  raw.open = false;
  $("#cd-foot").before(raw);  // back in its place, hidden while the bar is there
}
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && $("#dock").classList.contains("open")) closeSheet(); });
$("#dock").addEventListener("click", (e) => {  // the bar's line opens or folds the output, as its arrow does
  if (e.target.closest(".d-acts, .d-open, .cd-raw")) return;  // its buttons do their own; the output's head folds it
  $("#dock").classList.contains("open") ? closeSheet() : openSheet();
});
document.addEventListener("click", (e) => {  // a click beside the open output folds it (not one in a dialog it opened)
  if ($("#dock").classList.contains("open") && !$("#dock").contains(e.target) && !e.target.closest("dialog, .toast")) closeSheet();
});
/* The same, as round icon buttons for a job's card (the common tooltip says what each does). */
const ACT_ICONS = {
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>', import: '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>',
  retry: '<path d="M4 12a8 8 0 1 0 2.4-5.7L4 8.7"/><path d="M4 4v4.7h4.7"/>', delete: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
  signin: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6M15.5 7.5l3 3L22 7l-3-3"/>',
};
function cardActs(c) {
  const live = isLive(c), signIn = signInFailed(c);
  const act = (kind, label, run, extra = "") => {
    const b = el("button", { type: "button", className: `jact ${extra}`, ariaLabel: label, dataset: { focusKey: `${kind}:${c.id}`, fk: `${label}:${c.id}` }, onclick: (e) => run(c, e.currentTarget) });
    b.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${ACT_ICONS[kind]}</svg>`;
    return b;
  };
  return [
    setupButton(c),
    live && c.job_id ? act("stop", "Stop", stopRun, "danger") : "",
    !live && c.outcome === "kept" ? act("import", "Import anyway", importKept) : "",
    !live && c.outcome === "import" ? act("import", "Import", importKept, "primary") : "",
    signIn ? act("signin", "Fix sign-in", fixSignIn, "primary") : "",
    !live && c.episodeId && !["downloaded", "kept", "import"].includes(c.outcome) ? act("retry", "Retry", retryRun, signIn ? "" : "primary") : "",
    !live ? act("delete", "Delete", deleteRun, "danger") : "",
  ].filter(Boolean);
}
/* The service whose sign-in failed the attempt, and on which server (the first schema's single failure too): a retry
   fails the same way. null when none did. */
function signInFailed(c) {
  if (c.outcome !== "failed") return null;
  const service = Object.keys(c.auth_failures || {})[0] || (c.auth_failure && (c.auth_failure_service || c.service));
  return service ? { service, backend: c.auth_failure_backends?.[service] ?? c.backend ?? "" } : null;
}
const fixSignIn = (c) => { const { service, backend } = signInFailed(c); openServiceRow(service, backend); };
function signInAction(c, primary = true) {
  const signIn = c && signInFailed(c);
  return signIn ? el("button", { className: `btn small${primary ? " primary" : ""}`, textContent: "Fix sign-in", title: `Check ${svcName(signIn.service)} in Settings › Services & Devices › Services`, dataset: { fk: "sign-in" }, onclick: () => fixSignIn(c) }) : "";
}
/* What can be done with an attempt: stop it, import it anyway, fix its sign-in, retry it, forget it. */
function runActs(c) {
  const live = isLive(c), signIn = signInAction(c);
  return [
    setupButton(c),
    signIn,
    live && c.job_id ? el("button", { className: "btn small danger", textContent: "Stop", dataset: { fk: "stop" }, onclick: (e) => stopRun(c, e.target) }) : "",
    !live && (c.outcome === "kept" || c.outcome === "import") ? el("button", { className: `btn small${c.outcome === "import" ? " primary" : ""}`, textContent: c.outcome === "kept" ? "Import anyway" : "Import", dataset: { fk: "import" }, onclick: (e) => importKept(c, e.target) }) : "",
    !live && c.episodeId && !["downloaded", "kept", "import"].includes(c.outcome) ? el("button", { className: `btn small${signIn ? "" : " primary"}`, textContent: "Retry", dataset: { fk: "retry" }, onclick: (e) => retryRun(c, e.target) }) : "",
    !live && c.episodeId && !["downloaded", "kept", "import"].includes(c.outcome) ? el("button", { className: "btn small", textContent: "Retry with…", dataset: { fk: "retry-with" },
      title: "Retry with other download options, this time only", onclick: () => openRetryOptions(c) }) : "",
    !live ? el("button", { className: "btn small", textContent: "Save diagnostic", dataset: { fk: "diagnostic" }, title: "A file to attach to a GitHub issue: versions, settings and this attempt's log, without passwords, keys or tokens",
      onclick: () => downloadDiagnostic(c) }) : "",
    !live ? el("button", { className: "btn small danger", textContent: "Delete", dataset: { focusKey: `delete:${c.id}`, fk: "delete" }, onclick: (e) => deleteRun(c, e.target) }) : "",
  ].filter(Boolean);
}
async function downloadDiagnostic(c) {
  try {
    const r = await fetch(`/api/runs/${encodeURIComponent(c.id)}/diagnostic`);
    if (!r.ok) throw await responseError(r);
    const a = el("a", { href: URL.createObjectURL(await r.blob()), download: `downstream-diagnostic-${c.id}.md` });
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);  // Safari fails the download if the file goes at the click
    toast("Diagnostic saved: check it, then attach it to the issue");
  } catch (e) { toast(e.message, true); }
}
/* A track as serve names it ("Part 1 · audio fr 2.0"): an icon for its kind, the kind, then what it is in chips. */
const TRACK_KINDS = {
  video: ["Video", '<rect x="3" y="5" width="18" height="12" rx="2"/><path d="M8 21h8M12 17v4"/>'],
  audio: ["Audio", '<path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/>'],
  subtitle: ["Subtitles", '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 13h4M13 13h4M7 16h10"/>'],
  chapter: ["Chapters", '<path d="M4 6h16M4 12h16M4 18h10"/>'],
};
/* An episode in parts: the part downloading and how many; serve's track count is that part's alone. */
function partStat(c) {
  const numbers = [...new Set((c.tracks || []).map((t) => Number(/^Part (\d+)/.exec(t.label)?.[1] || 0)).filter(Boolean))].sort((a, b) => a - b);
  if (numbers.length < 2) return [];
  const going = numbers.find((n) => c.tracks.some((t) => t.label.startsWith(`Part ${n} ·`) && t.progress < 100)) || numbers.at(-1);
  return [["Part", `${going} of ${numbers.length}`]];
}
function trackLabel(label, underPart = false) {  // underPart: its part's head says "Part N" already
  const part = /^Part (\d+) · /.exec(label), rest = part ? label.slice(part[0].length) : label;
  const [kind, ...bits] = rest.split(" ");
  const [name, icon] = TRACK_KINDS[kind.replace(/s$/, "")] || [kind[0].toUpperCase() + kind.slice(1), TRACK_KINDS.chapter[1]];
  const ico = el("span", { className: `tk ${kind.replace(/s$/, "")}`, ariaHidden: "true" });
  ico.innerHTML = `<svg viewBox="0 0 24 24">${icon}</svg>`;
  return el("span", { className: "tlabel", title: label }, ico,
    ...(part && !underPart ? [el("small", { textContent: `Part ${part[1]}` })] : []),
    el("b", { textContent: name }),
    ...bits.map((b) => el("i", { textContent: /^[a-z]{2,3}(-[a-z]{2,4})?$/i.test(b) ? b.toUpperCase() : b })));  // fr → FR
}
/* A track done: a tick, and how long it took. */
function trackDone(t) {
  const span = el("span", { className: "ok tdone", title: "Done" });
  span.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${STATE_ICONS.disk}</svg>`;  // the same round tick as an episode on disk
  if (t.took != null) span.append(duration(t.took * 1000));
  return span;
}
const tracksOpen = new Set();  // attempts whose downloaded tracks were unfolded: they stay so as it moves on
/* An attempt's steps, each with its state in words and the current one marked, so no state rests on a colour. */
function stepList(c) {
  const states = stepStates(c);
  const active = states.findIndex((st) => ["now", "fail", "halt", "warn"].includes(st));
  return el("div", {},
    el("div", { className: "steps", role: "list", ariaLabel: "Steps" },
      ...states.flatMap((st, i) => st === "skip" ? [] : [el("span", { className: st, role: "listitem", style: `--t:-${Date.now() % 1600}ms`, ...(["now", "fail", "halt"].includes(st) ? { ariaCurrent: "step" } : {}) },
        el("span", { className: "l", textContent: STEPS[i], title: STEPS[i] }),
        el("span", { className: "sr-only", textContent: st === "halt" ? OUTCOME[c.outcome] || STEP_STATE.halt : STEP_STATE[st] || OUTCOME[c.outcome] }))])),
    active < 0 ? "" : el("div", { className: `step-caption ${states[active]}`, ariaHidden: "true", textContent: STEPS[active] }));
}
/* An attempt's steps, what waits for you, its figures or its end, and its tracks: in its own view and in a job's card. */
function runBody(c) {
  const started = new Date(c.started), live = isLive(c);
  const steps = stepList(c);
  const parts = [steps];
  if (live && c.prompt) parts.push(promptBox(c.prompt));
  if (live) {
    const lv = c.live || {};
    const muxing = String(lv.phase || "").startsWith("mux");
    parts.push(el("div", { className: "cd-stats" },
      ...[["Progress", `${Math.round(Number(lv.progress) || 0)}%`],
        ...(muxing ? [["Now", "Muxing"], ["Muxed", c.mux?.total ? `${size(Math.min(c.mux.done, c.mux.total))} of ${size(c.mux.total)}` : since(c.mux_from)], ["Left", muxLeft(c) || "–"]]
          : afterTracks(c) ? [["Now", afterTracks(c)], ["For", since(c.tracks_in) || "–"]] : [["Speed", speedOf(c) || "–"], ["Left", timeLeft(c) || "–"]]),
        ...partStat(c), ...(muxing ? [] : [[partStat(c).length ? "Tracks in it" : "Tracks", lv.total_tracks ? `${lv.completed_tracks || 0} of ${lv.total_tracks}` : "–"]])]
        .map(([k, v]) => el("div", {}, el("small", { textContent: k }), el("b", { textContent: v })))));
    if (muxing) {  // the file being made: how far, or, without its work folder in reach, that it goes on
      const pct = muxPct(c);
      parts.push(el("div", { className: "cd-mux" },
        el("div", {}, el("b", { textContent: "Muxing" }), el("small", { textContent: pct != null
          ? `${pct}%${muxLeft(c) ? ` · ${muxLeft(c)} left` : ""}` : `for ${since(c.mux_from)}` })),
        el("span", { className: `bar${pct == null ? " busy" : ""}` }, el("i", { style: `width:${pct ?? 100}%`, dataset: { k: `mux:${c.id}` } }))));
    }
  } else {
    const note = { downloaded: ["ok", "Downloaded"], failed: ["err", "Failed"], kept: ["warn", "Kept: Sonarr's own file was not replaced"], import: ["warn", "Downloaded, import needed"],
      stopped: ["mut", "Stopped"], interrupted: ["mut", "Interrupted: DownStream stopped during it"],
      unavailable: ["mut", c.notOn ? `${outcomeOf(c)}: nothing to download` : "Not out yet: nothing to download"] }[c.outcome] || ["mut", c.outcome];
    if (c.outcome === "downloaded") {  // all went well: one quiet line, not a block
      parts.push(el("div", { className: "cd-note ok inline" }, el("b", {}, icon("check", "inl"), "Imported"),  // imported says downloaded too
        ...[c.ended && duration(new Date(c.ended) - started), c.size && size(c.size), checksNote(c)].filter(Boolean).map((t) => el("span", { textContent: t }))));
    } else parts.push(el("div", { className: `cd-note ${note[0]}` }, el("b", { textContent: note[1] }),
      ...[c.cause, c.detail, c.ended ? `Took ${duration(new Date(c.ended) - started)}` : "",
        checksNote(c)]
        .filter(Boolean).map((t) => el("span", { textContent: t }))));
  }
  if (c.tracks?.length) {
    // Unshackle's own order, part by part: video, audio, subtitles, chapters
    const rank = (t) => [Number(/^Part (\d+)/.exec(t.label)?.[1] || 0),
      ["video", "audio", "subtitle", "chapter"].findIndex((k) => t.label.replace(/^Part \d+ · /, "").startsWith(k)) >>> 0];
    const tracks = [...c.tracks].sort((a, b) => { const [pa, ta] = rank(a), [pb, tb] = rank(b); return pa - pb || ta - tb; });
    const row = (t) => el("div", { className: "t" },
      trackLabel(t.label, true),
      el("span", { className: "bar" + (t.progress >= 100 ? " done" : "") }, el("i", { style: `width:${t.progress}%`, dataset: { k: `t:${c.id}:${t.label}` } })),
      t.progress >= 100 ? trackDone(t) : el("span", { textContent: `${Math.round(t.progress)}%` }));
    const byPart = tracks.reduce((g, t) => ((g[/^Part (\d+)/.exec(t.label)?.[1] || ""] ||= []).push(t), g), {});  // not Object.groupBy: Safari 17.4
    const numbers = Object.keys(byPart).filter(Boolean);
    // An episode in parts (Koh-Lanta on Molotov): each part under its own head, how far it is, then its tracks
    const list = numbers.length > 1 ? el("div", { className: "cd-tracks" }, ...numbers.map((n) => {
      const list = byPart[n], done = list.every((t) => t.progress >= 100);
      const pct = Math.round(list.reduce((sum, t) => sum + Math.min(100, t.progress), 0) / list.length);
      return el("div", { className: `tpart${done ? " done" : ""}` },
        el("div", { className: "tpart-head" }, el("b", { textContent: `Part ${n}` }), el("small", { textContent: `of ${numbers.length}` }),
          done ? (() => { const d = trackDone({ took: null }); d.append("Done"); return d; })() : el("span", { className: "now", textContent: `${pct}%` })),
        ...list.map(row));
    })) : el("div", { className: "cd-tracks" }, ...tracks.map(row));
    // every track in: folded into one line, the steps after it in sight; a click shows them again
    if (tracks.every((t) => t.progress >= 100)) {
      const took = c.tracks_in && duration(new Date(c.tracks_in) - started);
      const head = el("summary", {}, trackDone({ took: null }),
        el("b", { textContent: tracks.length === 1 ? "1 track downloaded" : `${tracks.length} tracks downloaded` }),
        ...(took ? [el("small", { textContent: took })] : []));
      parts.push(el("details", { className: "cd-tracks-fold", open: tracksOpen.has(c.id),
        ontoggle: (e) => (e.target.open ? tracksOpen.add(c.id) : tracksOpen.delete(c.id)) }, head, list));
    } else parts.push(list);
  }
  return parts;
}
/* How a download runs, out of the way: an ⓘ opening a small menu (where, proxy, CDM, the episode on the service,
   the attempt, and the same as a command to copy). Closed by a click elsewhere or Escape. */
let setupPop = null;
const closeSetup = () => { if (!setupPop) return; const pop = setupPop; setupPop = null; popClose(pop); pop.remove(); };
document.addEventListener("pointerdown", (e) => { if (setupPop && !setupPop.contains(e.target) && !e.target.closest?.(".setup-btn")) closeSetup(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSetup(); });
function setupButton(c, className = "jact") {
  if (!c.setup) return "";
  const b = el("button", { type: "button", className: `${className} setup-btn`, ariaLabel: "How it runs", dataset: { run: c.id, fk: `setup:${c.id}` },
    onclick: (e) => { e.stopPropagation(); openSetup(c, e.currentTarget); } });
  b.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>';
  return b;
}
function openSetup(c, at) {
  const again = setupPop?.dataset.id === c.id;
  closeSetup();
  if (again) return;
  hideTip();
  setupPop = el("div", { className: "setup-pop", dataset: { id: c.id } }, ...setupBox(c));
  document.body.append(setupPop);
  onTop(setupPop);
  const r = at.getBoundingClientRect(), p = setupPop.getBoundingClientRect();
  setupPop.style.left = `${Math.min(Math.max(8, r.right - p.width), innerWidth - p.width - 8)}px`;
  setupPop.style.top = `${r.bottom + 8 + p.height > innerHeight - 8 ? Math.max(8, r.top - p.height - 8) : r.bottom + 8}px`;
  popOpen(setupPop, at, "How it runs", () => [...document.querySelectorAll(`.setup-btn[data-run="${CSS.escape(c.id)}"]`)].find((b) => b.getClientRects().length));
}
function setupBox(c) {
  const rows = [["Runs on", c.setup.via], ["On the service", c.serviceEpisode !== c.sxxeyy && c.serviceEpisode],
    ["Proxy", proxyOf(c) || (c.setup.proxy === "none" ? "None" : "")], ["Video asked", videoOf(c)], ["Attempt", c.attempts > 1 && String(c.attempts)]].filter(([, v]) => v);
  const copy = el("button", { type: "button", className: "jact", ariaLabel: "Copy the command",
    onclick: () => navigator.clipboard.writeText(c.setup.command).then(() => toast("Command copied"), () => toast("The browser refused to copy", true)) });
  copy.innerHTML = ICON_COPY;
  return [el("dl", {}, ...rows.flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })])),
    el("div", { className: "cmd" }, el("code", { textContent: c.setup.command }), copy)];
}
$("#cd-raw").addEventListener("toggle", () => {
  if (!$("#cd-raw").open) return closeSheet();  // its head pressed: down again
  if (picked_run?.startsWith("job:")) { if (termFor !== picked_run) streamJob(picked_run.slice(4)); return; }
  const c = runCards.find((x) => x.id === picked_run);
  if (c && !c.waiting && termFor !== c.id) streamRun(c);
});
/* The output's bytes as text, a character cut between two chunks kept for the next. */
function termFilter() {
  const decoder = new TextDecoder();
  return (bytes) => decoder.decode(bytes, { stream: true });
}
/* A job's own download options, for its episodes still to come: over the series' options, the series unchanged. */
let jobOpts = null;
async function openJobOptions(j) {
  const service = j.cards[0].service;
  $("#jobopts-err").textContent = "";
  try {
    const [now, specs] = await Promise.all([api(`/api/jobs/${encodeURIComponent(j.job)}/options`), loadServiceOptions(service).catch(() => [])]);
    // the options its episodes have now: the series' and the ones above it, then the job's own; one the job turned off
    // (false, "") is not shown
    const shownNow = (k) => Object.fromEntries(Object.entries({ ...(now.base?.[k] || {}), ...(now[k] || {}) }).filter(([, v]) => v !== false && v !== ""));
    jobOpts = { job: j.job, service, base: now.base || {}, options: shownNow("options"), service_options: shownNow("service_options") };
    showOptsDialog(specs, "Options of this job", "Apply to this job");
  } catch (e) { toast(e.message, true); }
}
function showOptsDialog(specs, title, apply, help = "For the episodes still to come in this job. It starts from the options they have now; what you change is for this job only, the series itself does not change.") {
  $("#jobopts-title").textContent = title;
  $("#jobopts-help").textContent = help;
  $("#jobopts-apply").textContent = apply;
  optionsEditor($("#jobopts-dl"), S.dlOptions, jobOpts.options);
  optionsEditor($("#jobopts-own"), specs, jobOpts.service_options, true);
  $("#jobopts-dialog").showModal();
}
/* A Retry with other options, this once: the series' options to start from, the series unchanged. */
async function openRetryOptions(c) {
  const conf = S.config.series?.[c.tvdbId] || {}, service = conf.service || c.service, per = S.config.service_defaults?.[service] || {};
  const base = { options: { ...S.config.defaults, ...per.options, ...conf.options }, service_options: { ...per.service_options, ...conf.service_options } };
  const shown = (o) => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== false && v !== ""));
  $("#jobopts-err").textContent = "";
  jobOpts = { retry: c, service, base, options: shown(base.options), service_options: shown(base.service_options) };
  showOptsDialog(await loadServiceOptions(service).catch(() => []), `Retry ${c.sxxeyy} with`, "Retry",
    "For this download only. It starts from the series' options; the series itself does not change.");
}
$("#jobopts-form").onsubmit = async (e) => {
  if (e.submitter?.value !== "apply" || !jobOpts) return;
  e.preventDefault();  // open until the server takes them: a wrong value is said here
  // only what differs from what its episodes would have anyway; one taken away turns that option off for the job
  const changes = (k) => {
    const base = jobOpts.base[k] || {}, now = Object.fromEntries(Object.entries(jobOpts[k]).filter(([, v]) => v !== "" && v !== undefined));
    const out = Object.fromEntries(Object.entries(now).filter(([f, v]) => base[f] !== v));
    for (const [f, v] of Object.entries(base)) if (!(f in now) && v !== false && v !== "") out[f] = v === true ? false : "";
    return out;
  };
  try {
    if (jobOpts.retry) {
      const c = jobOpts.retry;
      await api("/api/download", { method: "POST", body: JSON.stringify({ episodeIds: [c.episodeId], retry: true, ...(c.batch ? { batch: c.batch } : {}),
        ...forSonarr([c]), service: jobOpts.service, options: changes("options"), service_options: changes("service_options") }) });
      $("#jobopts-dialog").close();
      toast(`${c.series} ${c.sxxeyy}: downloading again, with these options`);
      picked_run = c.batch ? `job:${c.batch}` : null;
      return setTimeout(openActivity, 1500);
    }
    await api(`/api/jobs/${encodeURIComponent(jobOpts.job)}/options`, { method: "POST",
      body: JSON.stringify({ service: jobOpts.service, options: changes("options"), service_options: changes("service_options") }) });
    $("#jobopts-dialog").close();
    toast("Options applied to the episodes still to come in this job");
  } catch (err) { $("#jobopts-err").textContent = err.message; }
};
async function pauseJob(j, pause, button) {
  button.disabled = true;
  runCards = runCards.map((c) => (c.batch === j.job && c.waiting ? { ...c, paused: pause } : c));  // at once
  renderConsole();
  try {
    await api(`/api/jobs/${encodeURIComponent(j.job)}/${pause ? "pause" : "resume"}`, { method: "POST" });
    toast(pause ? "Job paused: the current download finishes, then the job waits" : "Job resumed");
  } catch (e) { toast(e.message, true); }
  openActivity();
}
async function stopJob(j, button) {
  button.disabled = true;
  const queued = j.cards.filter((c) => c.waiting).length;
  cancelLocally((c) => c.batch === j.job && c.waiting);  // at once, not at the next reload
  try {
    await api(`/api/jobs/${encodeURIComponent(j.job)}/stop`, { method: "POST" });
    toast(["Job stopped", queued && `${queued} cancelled`].filter(Boolean).join(" · "));
  } catch (e) { toast(e.message, true); }
  openActivity();
}
/* Queued episodes cancelled: shown so at once (a redraw would otherwise bring back a live button to click twice). */
function cancelLocally(test) {
  const now = new Date().toISOString();
  runCards = runCards.map((c) => (test(c) ? { ...c, waiting: false, outcome: "cancelled", ended: now } : c));
  renderConsole();
}
async function requeue(c) {
  const was = c.id;
  runCards = runCards.map((x) => (x.id === was ? { ...x, id: `waiting-${c.episodeId}`, waiting: true, outcome: "running", ended: null, step: "queued" } : x));
  renderConsole();  // queued at once
  try {
    await api(`/api/queue/${c.episodeId}/add`, { method: "POST", body: JSON.stringify({ batch: c.batch, run: was }) });
    toast(`${c.sxxeyy} queued`);
  } catch (e) { toast(e.message, true); }
  openActivity();
}
async function unqueue(c) {
  cancelLocally((x) => x.id === c.id);
  try {
    await api(`/api/queue/${c.episodeId}/remove`, { method: "POST" });
    toast(`${c.sxxeyy} cancelled`);
  } catch {
    toast(`${c.sxxeyy} had already started: stop it from its card`);
  }
  openActivity();
}
async function stopRun(c, button) {
  button.disabled = true;
  try { await api(`/api/runs/${encodeURIComponent(c.id)}/stop`, { method: "POST" }); toast(`Stopping ${c.series} ${c.sxxeyy}`); }
  catch (e) { button.disabled = false; toast(e.message, true); }
}
/* A question the service asks while downloading (an OTP code, a PIN): a field, and the answer sent to it. */
const promptDrafts = {};  // what was typed, kept across the page's redraws
function promptBox(p) {
  const field = el("input", { type: "text", autocomplete: "one-time-code", inputMode: /code|pin/i.test(p.text) ? "numeric" : "text",
    ariaLabel: p.text, placeholder: "Your answer", value: promptDrafts[p.id] || "", spellcheck: false, dataset: { fk: `prompt:${p.id}` } });
  field.oninput = () => { promptDrafts[p.id] = field.value; };
  const send = el("button", { className: "btn primary", type: "submit", textContent: "Send" });
  const form = el("form", { className: "act-row", onsubmit: async (e) => {
    e.preventDefault();
    if (!field.value.trim()) return field.focus();
    send.disabled = true;
    try {
      await api(p.login ? `/api/remote-logins/${encodeURIComponent(p.login)}/input` : `/api/runs/${encodeURIComponent(p.run)}/input`,
        { method: "POST", body: JSON.stringify({ response: field.value }) });
      delete promptDrafts[p.id];
      toast(p.login ? "Sent" : "Sent: the download goes on");
    } catch (err) { send.disabled = false; toast(err.message, true); }
  } }, field, send);
  return el("div", { className: "act-box", role: "status" },
    el("b", { textContent: trWith("{0} asks", svcName(p.service)) }), el("span", { className: "q", textContent: p.text }), form);
}
