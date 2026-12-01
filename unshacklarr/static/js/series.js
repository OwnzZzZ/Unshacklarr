/* Numbering and file names: the series' own, or one download's while its dialog is open (not saved). */
let oneOff = null;
const advConf = () => oneOff || S.config.series[current.tvdbId];
const advDirty = () => { if (oneOff) renderPreview(); else dirty(); };
function fillAdv(conf, title) {
  $("#d-filename").value = conf.file_name || "";
  $("#d-filename").placeholder = title;
  $("#d-seasons").value = Object.entries(conf.season_map || {}).map(([a, b]) => `${a}=${b}`).join(", ");
  $("#d-offset").value = conf.episode_offset || "";
  $("#d-soffset").value = conf.season_offset || "";
  $("#d-sfrom").value = conf.season_offset ? conf.season_offset_from || 1 : "";
  $("#d-epmap").value = Object.entries(conf.episode_map || {}).map(([a, b]) => `${a}=${b}`).join(", ");
  $("#d-join").checked = conf.join_parts !== false;
  $("#d-epname").value = conf.episode_name || "joined";
  $("#d-parts").value = String(conf.parts || "");
}
const setNumbering = (key, value) => { const conf = advConf(); if (value) conf[key] = value; else delete conf[key]; advDirty(); };  // empty: as if never set, so putting it back hides Save
$("#d-offset").oninput = (e) => setNumbering("episode_offset", parseInt(e.target.value, 10));
$("#d-soffset").oninput = (e) => setNumbering("season_offset", parseInt(e.target.value, 10));
$("#d-sfrom").oninput = (e) => setNumbering("season_offset_from", Math.max(1, parseInt(e.target.value, 10)));
$("#d-epmap").oninput = (e) => {
  const pairs = [...e.target.value.toUpperCase().matchAll(/(S\d+E\d+)\s*=\s*(S\d+E\d+(?:\.\d+)?)/g)];
  setNumbering("episode_map", pairs.length && Object.fromEntries(pairs.map((m) => [m[1], m[2]])));
};
$("#d-join").onchange = (e) => { advConf().join_parts = e.target.checked; advDirty(); };
$("#d-epname").onchange = (e) => { advConf().episode_name = e.target.value; advDirty(); };
$("#d-parts").onchange = (e) => { advConf().parts = Number(e.target.value) || undefined; advDirty(); };
$("#d-release").oninput = (e) => { S.config.series[current.tvdbId].release_time = e.target.value; dirty(); renderReleaseNext(); };  // at once: Save shows then, not on leaving the field
$("#d-audio").oninput = (e) => { S.config.series[current.tvdbId].audio_accept = e.target.value.trim() || undefined; dirty(); };
$("#d-release-gap").oninput = (e) => {
  const v = e.target.value === "" ? 0 : Number(e.target.value), bad = !Number.isInteger(v) || v < 0 || v > 600;
  e.target.setCustomValidity(bad ? "A whole number of minutes, from 0 to 600" : "");
  e.target.reportValidity();
  if (!bad) { S.config.series[current.tvdbId].release_gap = v || undefined; dirty(); renderReleaseNext(); }
};
$("#d-release-day").onchange = (e) => { S.config.series[current.tvdbId].release_day = Number(e.target.value); dirty(); renderReleaseNext(); };
/* The day a service publishes, from the day Sonarr says an episode airs: that day, the day after, or up to two weeks
   before (a platform ahead of the channel: sync.EARLY_DAYS_MAX). */
const RELEASE_DAYS = Array.from({ length: 16 }, (_, i) => i - 14);  // -14 to 1: every day the server accepts
const releaseDayLabel = (d) => d === 0 ? "the day it airs" : d === 1 ? "the day after" : d === -1 ? "the day before"
  : d === -7 ? "a week before" : d === -14 ? "two weeks before" : `${-d} days before`;
$("#d-release-day").replaceChildren(...RELEASE_DAYS.map((d) => el("option", { value: String(d), textContent: releaseDayLabel(d) })));
/* A series' own broadcast schedule (sync.broadcast_dates, in the browser's time): episode id -> when it airs. From its
   first episode on, every one after it; its first evening always counts, then its days (or every day), so many an
   evening except the days changed on its calendar. */
const weekday = (d) => (d.getDay() + 6) % 7;  // Monday 0, as Python counts
function broadcastCount(plan, d, first) {
  const regular = plan.every === "daily" || (plan.days || []).includes(weekday(d)) || isoDay(d) === first;
  return Number((plan.evenings || {})[isoDay(d)] ?? (regular ? plan.per_evening || 1 : 0));
}
const nextBroadcastCount = (n, usual) => (n + 1) % (Math.max(usual, 3) + 1);  // 0 up to 3 or the usual number, round again
function broadcastDates(plan, eps) {
  const out = new Map();
  if (!plan?.start || !plan.time) return out;
  const [fs, fe] = (/S(\d+)E(\d+)/i.exec(plan.from || "S01E01") || [0, 1, 1]).slice(1).map(Number);
  let todo = eps.filter((e) => e.seasonNumber > 0 && (e.seasonNumber > fs || (e.seasonNumber === fs && e.episodeNumber >= fe)))
    .sort((a, b) => a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber);
  const [h, m] = plan.time.split(":").map(Number), day = new Date(`${plan.start}T00:00`), gap = Number(plan.gap || 0);
  for (let i = 0; i < 3 * 366 && todo.length; i++, day.setDate(day.getDate() + 1)) {
    const n = broadcastCount(plan, day, plan.start);
    const at = new Date(day); at.setHours(h, m, 0, 0);
    todo.slice(0, n).forEach((e, rank) => out.set(e.id, new Date(at.getTime() + gap * rank * 60000)));  // one after the other with a gap
    todo = todo.slice(n);
  }
  return out;
}
function applyBroadcast(conf) {  // the episodes' dates as the series stands, its own schedule first
  const eps = Object.values(epSeasons || {}).flat(), dates = broadcastDates(conf?.broadcast, eps);
  for (const e of eps) e.airDateUtc = dates.get(e.id)?.toISOString() ?? e.sonarrAir;
}
/* The schedule's editor: its fields, its days, a month to click (each day: 0, 1, 2 or 3 episodes; back to the usual),
   and the dates it gives the episodes. */
let bcMonth = null;
const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
function renderBroadcast() {
  const conf = current && S.config.series[current.tvdbId], plan = conf?.broadcast;
  $("#d-bc").hidden = !conf?.service;
  $("#d-bc-on").checked = !!plan;
  $("#d-bc-form").hidden = !plan;
  if (!plan) return;
  const eps = Object.values(epSeasons || {}).flat().filter((e) => e.seasonNumber > 0).sort((a, b) => a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber);
  $("#d-bc-from").replaceChildren(...eps.map((e) => { const k = `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`;
    return el("option", { value: k, textContent: `${k}${e.title && e.title !== "TBA" && !titleHidden(current.tvdbId, k, e.title) ? ` · ${e.title}` : ""}` }); }));
  if (!eps.length) $("#d-bc-from").append(el("option", { value: plan.from, textContent: plan.from }));
  $("#d-bc-from").value = plan.from;
  $("#d-bc-start").value = plan.start;
  $("#d-bc-time").value = plan.time;
  $("#d-bc-every").value = plan.every;
  $("#d-bc-per").value = String(plan.per_evening || 1);
  $("#d-bc-gap").value = plan.gap || "";
  $("#d-bc-days").hidden = plan.every === "daily";
  keepFocus($("#d-bc-days"), () => $("#d-bc-days").replaceChildren(...DAY_NAMES.map((name, i) => el("button", { type: "button", textContent: name,
    ariaPressed: String((plan.days || []).includes(i)), onclick: () => {
      const days = new Set(plan.days || []);
      days.has(i) ? days.delete(i) : days.add(i);
      plan.days = [...days].sort();
      changedBroadcast();
    } }))));
  // the month: from the first evening's, one at a time
  bcMonth ??= new Date(`${plan.start}T00:00`);
  const first = new Date(bcMonth.getFullYear(), bcMonth.getMonth(), 1), today = isoDay(new Date());
  const cells = [];
  for (let i = 0; i < weekday(first); i++) cells.push(el("span"));
  for (let d = new Date(first); d.getMonth() === first.getMonth(); d.setDate(d.getDate() + 1)) {
    const iso = isoDay(d), n = iso < plan.start ? 0 : broadcastCount(plan, d, plan.start), changed = iso in (plan.evenings || {});
    const usual = Number(((plan.every === "daily" || (plan.days || []).includes(weekday(d)) || iso === plan.start) ? plan.per_evening || 1 : 0));
    const say = `${COUNT.episode(n)} that day${changed ? " (changed)" : ""}: select to change`;
    cells.push(el("button", { type: "button", className: `${n ? "on" : ""}${changed ? " changed" : ""}${iso === today ? " today" : ""}`,
      disabled: iso < plan.start, title: say, ariaLabel: `${d.toLocaleDateString(LOCALE, { weekday: "long", day: "numeric", month: "long" })} · ${say}`,
      onclick: () => {
        const next = nextBroadcastCount(n, usual);
        plan.evenings = { ...(plan.evenings || {}) };
        if (next === usual) delete plan.evenings[iso]; else plan.evenings[iso] = next;
        changedBroadcast();
      } }, String(d.getDate()), ...(n ? [el("b", { textContent: n > 1 || changed ? String(n) : "" })] : [])));
  }
  const move = (step) => { bcMonth = new Date(bcMonth.getFullYear(), bcMonth.getMonth() + step, 1); renderBroadcast(); };
  keepFocus($("#d-bc-cal"), () => $("#d-bc-cal").replaceChildren(
    el("div", { className: "bc-cal-head" }, el("button", { type: "button", ariaLabel: "Previous month", onclick: () => move(-1) }, icon("chevronLeft")),
      el("span", { textContent: first.toLocaleDateString(LOCALE, { month: "long", year: "numeric" }) }),
      el("button", { type: "button", ariaLabel: "Next month", onclick: () => move(1) }, icon("chevron"))),
    el("div", { className: "bc-cal-grid" }, ...DAY_NAMES.map((n) => el("small", { textContent: n.slice(0, 2) })), ...cells)));
  // what it gives: the episodes around now, dated
  const dates = broadcastDates(plan, eps), dated = eps.filter((e) => dates.has(e.id));
  const from = Math.max(0, dated.findIndex((e) => dates.get(e.id) > Date.now() - 86400000) - 2);
  $("#d-bc-list").replaceChildren(...dated.slice(from, from + 10).map((e) => {
    const at = dates.get(e.id);
    return el("li", { className: at < Date.now() ? "past" : "" }, el("b", { textContent: `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}` }),
      el("span", { textContent: `${day(at)} ${time(at)}` }), ...(e.hasFile ? [el("small", { textContent: "on disk" })] : []));
  }));
}
function changedBroadcast() {
  const conf = S.config.series[current.tvdbId];
  applyBroadcast(conf);
  dirty();
  renderBroadcast();
  renderReleaseNext();
  if ($("#ep-list")) renderSeason();
}
$("#d-bc-on").onchange = (e) => {
  const conf = S.config.series[current.tvdbId];
  if (e.target.checked) {  // a start: the next episode not on disk, tonight, at the release time or 20:00, weekly that day
    const eps = Object.values(epSeasons || {}).flat().filter((x) => x.seasonNumber > 0).sort((a, b) => a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber);
    const next = eps.find((x) => !x.hasFile) || eps[0], now = new Date();
    conf.broadcast = { from: next ? `S${pad2(next.seasonNumber)}E${pad2(next.episodeNumber)}` : "S01E01", start: isoDay(now),
      time: conf.release_time || "20:00", every: "weekly", days: [weekday(now)], per_evening: 1, evenings: {} };
    bcMonth = new Date(now.getFullYear(), now.getMonth(), 1);
    $("#d-bc").open = true;
  } else delete conf.broadcast;
  changedBroadcast();
};
$("#d-bc-from").onchange = (e) => { S.config.series[current.tvdbId].broadcast.from = e.target.value; changedBroadcast(); };
$("#d-bc-start").oninput = (e) => { if (!e.target.value) return; const plan = S.config.series[current.tvdbId].broadcast; plan.start = e.target.value; bcMonth = new Date(`${plan.start}T00:00`); changedBroadcast(); };
$("#d-bc-time").oninput = (e) => { if (e.target.value) { S.config.series[current.tvdbId].broadcast.time = e.target.value; changedBroadcast(); } };
$("#d-bc-every").onchange = (e) => { S.config.series[current.tvdbId].broadcast.every = e.target.value; changedBroadcast(); };
$("#d-bc-per").onchange = (e) => { S.config.series[current.tvdbId].broadcast.per_evening = Number(e.target.value); changedBroadcast(); };
$("#d-bc-gap").oninput = (e) => {
  const v = e.target.value === "" ? 0 : Number(e.target.value), bad = !Number.isInteger(v) || v < 0 || v > 600;
  e.target.setCustomValidity(bad ? "A whole number of minutes, from 0 to 600" : "");
  e.target.reportValidity();
  if (bad) return;
  S.config.series[current.tvdbId].broadcast.gap = v || undefined;
  $("#d-release-gap").placeholder = v || "";  // the release gap follows it while empty
  changedBroadcast();
};
/* When the series' next episode will be tried, as the settings stand: what they change, in sight. */
function releaseSlot(conf, ep) {
  const day = Number(conf.release_day || 0), time = conf.release_time || conf.broadcast?.time || "";  // sync.release_time
  if (!ep.airDateUtc || (!time && day >= 0)) return null;
  const at = new Date(ep.airDateUtc);
  at.setDate(at.getDate() + day);
  const [h, m] = (time || "00:00").split(":").map(Number);
  at.setHours(h, m, 0, 0);
  const gap = Number(conf.release_gap || conf.broadcast?.gap || 0), evening = new Date(ep.airDateUtc).toDateString(), number = ep.seasonNumber * 1e4 + ep.episodeNumber;
  const rank = gap ? Object.values(epSeasons || {}).flat().filter((e) => e.seasonNumber > 0 && e.airDateUtc
    && new Date(e.airDateUtc).toDateString() === evening && e.seasonNumber * 1e4 + e.episodeNumber < number).length : 0;  // sync.evening_rank
  at.setMinutes(at.getMinutes() + gap * rank);
  return at;
}
function renderReleaseNext() {
  const box = $("#d-release-next"), conf = current && S.config.series[current.tvdbId];
  const soon = Object.values(epSeasons || {}).flat().filter((e) => e.seasonNumber > 0 && e.airDateUtc && new Date(e.airDateUtc) > Date.now() - 86400000)
    .sort((a, b) => new Date(a.airDateUtc) - new Date(b.airDateUtc));
  const ep = soon.find((e) => !e.hasFile) || soon[0];
  box.hidden = !conf?.service || !ep;
  if (box.hidden) return;
  const aired = new Date(ep.airDateUtc), slot = releaseSlot(conf, ep);
  const when = (d) => `${day(d)} ${time(d)}`;
  box.replaceChildren(el("span", { textContent: "Next" }), el("b", { textContent: `S${pad2(ep.seasonNumber)}E${pad2(ep.episodeNumber)}` }),
    el("span", { textContent: `airs ${when(aired)}` }), el("span", { className: "arrow", ariaHidden: "true" }, icon("arrow", "inl")),
    el("b", { textContent: slot ? `tried ${when(slot)}` : "tried at the first sync after it airs" }));
}
$("#d-filename").oninput = (e) => { advConf().file_name = e.target.value.trim(); advDirty(); };
$("#d-seasons").oninput = (e) => {
  const pairs = [...e.target.value.matchAll(/(\d+)\s*=\s*(\d+)/g)];
  advConf().season_map = Object.fromEntries(pairs.map((m) => [m[1], +m[2]]));
  advDirty();
};
$("#close").onclick = () => closeDrawer();  // not closeDrawer itself: it would get the click event as fromRoute
function showDrawerTab(name, fromRoute = false) {
  if (!["episodes", "settings"].includes(name)) name = "episodes";
  if (drawerTab === "settings" && name !== "settings") leaveNews((n) => n.series);  // a series' settings left
  drawerTab = name;
  if (!fromRoute) navigate(false);
  document.querySelectorAll(".d-tabs button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.dtab === name));
  $("#dt-episodes").hidden = name !== "episodes";
  $("#dt-settings").hidden = name !== "settings";
  $("#ep-bar").classList.toggle("off", name !== "episodes");
  if (name === "settings") { dsPicked = null; requestAnimationFrame(dsLight); }  // measured once shown: hidden, every card is at 0
}
document.querySelectorAll(".d-tabs button").forEach((b) => b.onclick = () => showDrawerTab(b.dataset.dtab));
$("#d-save").onclick = () => saveHere($("#d-save"));

/* Sonarr-like episode list: tick episodes or whole seasons, then download them now. */
const picked = new Set();
let epSeasons = {}, epSeason = null, hideOnDisk = false;
/* Another Sonarr's episodes of the series (a 4K one): its own ids and files. What the service has was listed with the
   main Sonarr's ids: matched by SxxEyy. */
let epSonarr = "", epSonarrOf = null, mainKeys = null, epAvailRaw = null;
const sxxOf = (e) => `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`;
function viewAvail(raw) {
  epAvailRaw = raw;
  if (!raw || !epSonarr || !current?.id) return raw;  // a series in no main Sonarr: listed by its own Sonarr's ids
  if (!mainKeys) return null;  // until the main Sonarr's numbers are known
  const byKey = {};
  for (const list of Object.values(epSeasons)) for (const e of list) byKey[sxxOf(e)] = e.id;
  return Object.fromEntries(Object.entries(raw).map(([id, m]) => [byKey[mainKeys[id]], m]).filter(([k]) => k));
}
/* Which library's episodes: each Sonarr with the ladder it downloads by and how many episodes it misses. From #10,
   by mj23au. */
function sonarrSwitch(s) {
  const insts = Object.fromEntries((S.config.settings?.sonarrs || []).map((i) => [i.name, i]));
  const others = (S.sonarrsOf?.[s.tvdbId] || []).map((o) => ({ ...o, ladder: insts[o.name]?.quality_ladder }));
  if (!others.length || (!s.id && others.length < 2)) return "";  // one library: nothing to switch
  const conf = S.config.series[s.tvdbId] || {};
  const own = conf.ladder || S.config.service_defaults?.[conf.service]?.ladder || S.config.settings?.quality_ladder || "";
  const shown = (l) => !l || l === "off" ? "" : l === "series" ? (own && own !== "off" ? own : "") : l;  // "series": the series' own
  const opts = [...(s.id ? [{ name: "", label: mainSonarr(), ladder: shown(own), missing: S.series.find((x) => x.tvdbId === s.tvdbId)?.missing }] : []),
    ...others.map((i) => ({ name: i.name, label: i.name, ladder: i.ladder ? shown(i.ladder) : "no ladder chosen", missing: i.missing }))];
  return el("div", { className: "ep-sonarr", role: "group", ariaLabel: "Which Sonarr's episodes" },
    el("span", { className: "ep-sonarr-label", textContent: "Library" }),
    ...opts.map((o) => el("button", { type: "button", ariaPressed: String(epSonarr === o.name),
      onclick: () => { if (epSonarr !== o.name) { epSonarr = o.name; loadEpisodes(s); } } },
      el("span", { textContent: o.label }),
      ...(o.ladder ? [el("small", { textContent: o.ladder })] : []),
      ...(o.missing ? [el("em", { textContent: `${o.missing} missing` })] : []))));
}
let epSeq = 0;  // the newest loadEpisodes call: an older answer (another library, a quick switch) is dropped
async function loadEpisodes(s, keep = false) {  // keep: a reload after a download ended, same season and selection
  const seq = ++epSeq;
  const box = $("#d-episodes");
  const libs = S.sonarrsOf?.[s.tvdbId] || [];
  if (epSonarrOf !== s.tvdbId) { epSonarr = s.id ? "" : libs[0]?.name || ""; epSonarrOf = s.tvdbId; }  // the main Sonarr's first
  const inst = libs.find((i) => i.name === epSonarr);
  if (!inst) epSonarr = "";
  if (!keep) {
    epAvail = epTitles = epAvailRaw = null;
    epPagesListed = {};
    epPages = {};
    epElsewhere = {};
    epElsewhereFresh = false;
    epSeasons = {}; epSeason = null; epBusy = new Map();  // nothing of the series open before
    picked.clear();
    updateEpBar();
    box.replaceChildren(loading("Loading episodes from Sonarr…"));
    refreshEpBusy(s);
    epChecked = null; epTitlesAgree = null;
    epQualities = {};
    epUp = null;
    // What Upgrades found the service has better, once it checked the series: the page alone only knows the ladder,
    // not the service's tracks (ALL4 has 1080p H.264 only: a step-2 file there is as good as it gets). By mj23au
    // its finds only, and only once a check covered it: a series set up since keeps the ladder's guess
    api(`/api/upgrades?tvdb=${s.tvdbId}${epSonarr ? `&sonarr=${encodeURIComponent(savedSonarr(epSonarr))}` : ""}`).then((u) => {
      if (current !== s || !u.scanned) return;
      epUp = new Set((u.items || []).map((i) => i.episodeId));
      if ($("#ep-list")) renderSeason();
    }).catch(() => {});
    api(`/api/probe/${s.tvdbId}`).then((hit) => {  // the last check of the service, refreshed weekly: no need to ask again
      if (!hit || current !== s) return;
      if (!epElsewhereFresh) epElsewhere = hit.elsewhere || {};  // a manual refresh response takes precedence over the initial saved result
      if (epAvail) { if ($("#ep-list")) renderCatchUp(); return; }
      epAvail = viewAvail(hit.available); epTitles = hit.titles; epPagesListed = hit.pages || {}; epChecked = hit.checked; epQualities = hit.qualities || {}; localTitles(hit.local_titles);
      epTitlesAgree = hit.titlesAgree ?? null; renderSeriesLanguage();
      if ($("#ep-list")) { $("#ep-avail").hidden = false; renderSeason(); checkLabel(`Refresh what's on ${seriesSvcs(S.config.series[s.tvdbId])}`); }
    }).catch(() => {});
  }
  let eps, keys = null;
  try {
    // as long as the server waits for a busy Sonarr (120 s)
    eps = await api(inst ? `/api/series/${inst.id}/episodes?sonarr=${encodeURIComponent(savedSonarr(inst.name))}` : `/api/series/${s.id}/episodes`, { wait: 130 });
    if (seq !== epSeq || current !== s) return;  // superseded: no second request to a busy Sonarr for an answer nobody draws
    if (inst && s.id) keys = Object.fromEntries((await api(`/api/series/${s.id}/episodes`, { wait: 130 })).map((e) => [e.id, sxxOf(e)]));
  }
  catch (e) { if (seq === epSeq && current === s) box.replaceChildren(failed(`Could not load the episodes: ${e.message}`, () => loadEpisodes(s))); return; }
  if (seq !== epSeq || current !== s) return;
  mainKeys = keys;
  epSeasons = {};
  for (const e of eps) { e.sonarrAir = e.airDateUtc; (epSeasons[e.seasonNumber] ??= []).push(e); }
  if (epAvailRaw && epSonarr) epAvail = viewAvail(epAvailRaw);  // what the service has, by this Sonarr's ids
  applyBroadcast(S.config.series[s.tvdbId]);  // a series with its own schedule: its dates, not Sonarr's
  renderReleaseNext();  // Timing says when the next one is tried
  renderBroadcast();
  const numbers = Object.keys(epSeasons).map(Number).sort((a, b) => (a === 0) - (b === 0) || b - a);  // newest first, specials last
  if (!numbers.length) return box.replaceChildren(el("p", { className: "muted", textContent: "Sonarr lists no episode for this series." }),
    el("button", { type: "button", className: "btn small", textContent: "Refresh", onclick: () => loadEpisodes(s) }));
  if (!(keep && numbers.includes(epSeason))) epSeason = numbers[0];  // the newest; seasons with gaps stand out in the strip
  box.replaceChildren(
    sonarrSwitch(s),
    ...(numbers.length > 1 ? [el("div", { className: "seasons", role: "group", ariaLabel: "Seasons" }, ...numbers.map((n) => {  // one season: the title row below names it
      const list = epSeasons[n], disk = list.filter((e) => e.hasFile).length, miss = list.filter((e) => state(e) === "miss").length;
      const b = el("button", { onclick: () => { epSeason = n; renderSeason(); }, title: s.seasonTitles?.[n] || "" },
        el("b", { textContent: n === 0 ? "Specials" : `S${String(n).padStart(2, "0")}` }),
        el("small", { className: miss ? "gap" : disk === list.length ? "complete" : "", textContent: miss ? `${miss} missing` : `${disk}/${list.length}` }));
      b.dataset.season = n;
      return b;
    }))] : []),
    ...seriesTags(S.config.series[s.tvdbId]).map(cdmNote),
    el("div", { className: "lang-note", hidden: true }),  // titles in your language: offered here too (renderSeriesLanguage)
    el("div", { className: "ep-catchup", id: "ep-catchup", hidden: true }),
    /* Two lines: the season and what the service has; then what to select, and how to show the list. */
    el("div", { className: "ep-tools" },
      el("div", { className: "ep-top" }, el("h3", { id: "ep-title" })),
      el("div", { className: "ep-row" },
        el("div", { className: "ep-sel", role: "group", ariaLabel: "Select" },
          el("span", { textContent: "Select" }),
          el("button", { type: "button", textContent: "Missing", title: "Every missing episode of this season", onclick: () => selectSeason((e) => state(e) === "miss") }),
          el("button", { type: "button", textContent: "All", onclick: () => selectSeason(() => true) }),
          el("button", { type: "button", id: "ep-odd", hidden: true, className: "odd", title: "Episodes in orange can be downloaded again to replace Sonarr's file",
            onclick: () => { const norm = seasonNorm(epSeasons[epSeason]); selectSeason((e) => isOutlier(e, norm)); } })),
        el("div", { className: "ep-view" },
          el("label", { className: "pill" }, el("input", { type: "checkbox", checked: hideOnDisk,
            onchange: (e) => { hideOnDisk = e.target.checked; renderSeason(); } }), "Hide on disk"),
          colsButton()))),
    el("ul", { className: "ep-list", id: "ep-list" }));
  renderSeriesLanguage();
  renderCheck(s);
  renderSeason();
}
/* "What's on <service>?" and its pick of the missing episodes it has, for the series' service and URL as they stand:
   set or changed in its Settings after the list was drawn, they show at once, and what the old link listed is forgotten. */
function renderCheck(s, changed = false) {
  if (current !== s || !$("#ep-list")) return;
  $(".ep-check")?.remove();
  $("#ep-avail")?.remove();
  if (changed) epQualities = {};  // the old service's or URL's
  if (changed && epAvail) { epAvail = epTitles = epChecked = null; epPagesListed = {}; renderSeason(); }
  const conf = S.config.series[s.tvdbId];
  if (!conf?.service || !conf.title) return;  // what the service has, listed (unshackle's --list-titles): nothing downloaded
  const svc = seriesSvcs(conf);
  const pick = el("button", { type: "button", id: "ep-avail", className: "svc", hidden: !epAvail,
    title: `The missing episodes ${svc} has`, onclick: () => selectSeason((e) => state(e) === "miss" && epAvail?.[e.id]) });
  const check = el("button", { className: "btn ep-check", title: `Ask ${svc} which episodes of this series it has, and mark them in the list`,
    onclick: () => check.ariaDisabled !== "true" && askService(s).then((r) => r && toast(`${svc} has ${Object.keys(r.available).length} of this series' episodes`)) });
  $(".ep-sel").after(check);
  checkLabel(epAvail ? `Refresh what's on ${svc}` : `What's on ${svc}?`);
  $("#ep-odd").before(pick);
}
let epUp = null;  // episode ids Upgrades found better on the service; null: Upgrades hasn't checked the series
let epElsewhere = {}, epElsewhereFresh = false;  // Sonarr season -> {service, url, count}: another service has it
let epPages = {};  // Sonarr season -> a show of its own the service has for it, as the last check found (by mj23au)
let epAvail = null;  // episode id -> what the service calls it, once "What's on <service>?" asked it
let epPagesListed = {};  // season -> {url, count} for each season page the last check listed (a failed one is absent)
let epTitles = null;  // everything the service lists then: [{key: "S26E11", part, name}]
let epChecked = null;  // when that was
let epQualities = {};  // season -> the best video and audio on the service, from the weekly check
let epTitlesAgree = null;  // whether the service's titles and Sonarr's agree, once asked; null: not asked yet
/* TVDB's titles in your language (its website), over Sonarr's where it has none ("TBA"): a French series reads. Kept
   on each episode too: a service naming it in your language ("Donjon") is Sonarr's English one ("Dungeon"). */
function localTitles(names) {
  for (const e of Object.values(epSeasons || {}).flat()) {
    const name = names?.[e.id];
    if (name) e.localName = name;
    if (name && (!e.title || /^(tba|tbc)$/i.test(e.title))) { e.title = name; e.localTitle = true; }
  }
}
const svcName = (tag) => S.serviceNames?.[tag] || tag;  // "RMC+" for RMCP
/* This series' downloads going on now: shown on their episodes, which can't be picked again meanwhile. */
let epBusy = new Map(), epBusyTimer = null;
async function refreshEpBusy(s) {
  let cards;
  if (document.hidden) { clearTimeout(epBusyTimer); epBusyTimer = setTimeout(() => refreshEpBusy(s), 20000); return; }  // out of sight
  try { cards = await api("/api/runs?live=1"); } catch { cards = null; }
  if (current !== s) return;
  if (cards) {
    const was = epBusy;
    epBusy = new Map(cards.filter((c) => isLive(c) && c.tvdbId === s.tvdbId && (c.instance || "") === epSonarr).map((c) => [c.episodeId, c]));
    epBusy.forEach((_, id) => picked.delete(id));
    if ([...was.keys()].some((id) => !epBusy.has(id))) {  // one ended: on disk now, or not, and the series failing or mended
      loadEpisodes(s, true);
      api("/api/health").then((health) => { S.health = health; if (current === s) renderSeriesState(); }, () => {});  // its last state stands
    }
    else if ($("#ep-list")) renderSeason();
    updateEpBar();
  }
  // ponytail: polls the live cards while the series is open; Activity's live feed if this gets heavy
  clearTimeout(epBusyTimer);  // after the await: one loop, however many calls overlapped
  epBusyTimer = setTimeout(() => refreshEpBusy(s), epBusy.size ? 3000 : 20000);
}
function state(e) {
  if (epBusy.has(e.id)) return "busy";
  return e.hasFile ? "disk" : e.airDateUtc && new Date(e.airDateUtc) <= Date.now() ? "miss" : "soon";
}
/* An episode on disk whose file is unlike most of its season (the orange ones); norm: seasonNorm of the season,
   worked out once for all its episodes, not once per episode. */
function isOutlier(e, norm) {
  if (!e.file) return false;
  const odd = oddities(e.file, norm);
  return Object.values(odd).some(Boolean);
}
function selectSeason(test) {
  const list = epSeasons[epSeason].filter((e) => !epBusy.has(e.id) && test(e));
  const all = list.every((e) => picked.has(e.id));
  list.forEach((e) => all ? picked.delete(e.id) : picked.add(e.id));  // a second click unselects
  renderSeason();
  updateEpBar();
}
/* An episode on disk: its file's specs, from Sonarr's media info, set against the rest of
   its season. What most episodes have is the norm; a value off it is flagged, with why. */
const rate = (bps) => bps >= 1e6 ? `${(bps / 1e6).toFixed(1)} Mb/s` : `${Math.round(bps / 1e3)} kb/s`;
const layout = (n) => ({ 1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1" })[n] || (Number.isInteger(n) ? `${n} ch` : n ? String(n) : "");  // Sonarr gives 6 or 5.1
const langSet = (list) => [...list].sort().join(", ");  // the same languages in another order are the same
const size = (b) => `${(b / 2 ** 30).toFixed(b >= 10 * 2 ** 30 ? 0 : 1)} GB`;
const bitrate = (f) => f.videoBitrate || f.averageBitrate || 0;
function seasonNorm(list) {
  const files = list.map((e) => e.file).filter(Boolean);
  const mode = (values) => {
    const counts = new Map();
    values.forEach((v) => counts.set(v, (counts.get(v) || 0) + 1));
    return [...counts].sort((a, b) => b[1] - a[1])[0]?.[0];
  };
  const rates = files.map(bitrate).filter(Boolean).sort((a, b) => a - b);
  return files.length < 3 ? null : {  // two files make no majority
    height: mode(files.map((f) => f.height || 0)),
    audio: mode(files.map((f) => langSet(f.audioLanguages))),
    subs: mode(files.map((f) => langSet(f.subtitles))),
    rate: rates[Math.floor(rates.length / 2)],
  };
}
function oddities(f, norm) {
  if (!norm) return {};
  return {
    height: f.height && norm.height && f.height < norm.height ? `Most of this season is ${norm.height}p` : "",
    audio: langSet(f.audioLanguages) !== norm.audio ? `Most of this season has audio in ${norm.audio || "no language tagged"}` : "",
    subs: langSet(f.subtitles) !== norm.subs ? (norm.subs ? `Most of this season has subtitles in ${norm.subs}` : "Most of this season has no subtitles") : "",
    rate: norm.rate && bitrate(f) && bitrate(f) < norm.rate * 0.6 ? `Well below the season's usual ${rate(norm.rate)}` : "",
  };
}
function resBadge(f, why) {
  const tier = f.height >= 1000 ? "r1080" : f.height >= 700 ? "r720" : "rsd";
  return el("span", { className: `res ${tier}${why ? " odd" : ""}`, title: why || f.resolution, textContent: f.height ? `${f.height}p` : "?" });
}
const flagged = (text, why) => why ? el("span", { className: "odd", title: why, textContent: text }) : text;
/* A file's dynamic range, beside its codec: "DV + HDR10", "HDR10+"; nothing for SDR */
const RANGE_NAMES = { DV: "DV", HDR10: "HDR10", HDR10P: "HDR10+", HLG: "HLG" };
const fileRange = (f) => (f.track?.layers || []).map((r) => RANGE_NAMES[r]).filter(Boolean).join(" + ");
const fileVideo = (f) => [f.video || "?", fileRange(f)].filter(Boolean).join(" ");
/* The episode list's columns, as in Sonarr: which ones and in what order, kept in this browser. */
const COLUMNS = [
  { id: "res", label: "Res.", file: true, on: true, cell: (f, odd) => resBadge(f, odd.height) },
  { id: "video", label: "Video", file: true, on: true, cell: (f, odd) => el("span", { className: "spec",
      title: f.videoBitrate ? "" : "The file's average bitrate: Sonarr has none for its video" },
      fileVideo(f), " ", el("small", {}, flagged(bitrate(f) ? `${f.videoBitrate ? "" : "≈"}${rate(bitrate(f))}` : "", odd.rate))) },
  { id: "audio", label: "Audio", file: true, on: true, cell: (f, odd) => el("span", { className: "spec" },
      [f.audio, layout(f.channels)].filter(Boolean).join(" "), " ", el("small", {}, flagged(f.audioLanguages.join(", "), odd.audio))) },
  { id: "subs", label: "Subtitles", file: true, on: true },
  { id: "size", label: "Size", file: true, on: true, cell: (f) => el("span", { className: "spec", textContent: f.size ? size(f.size) : "" }) },
  { id: "quality", label: "Quality", file: true, on: false, cell: (f) => el("span", { className: "spec", textContent: f.quality }) },
  { id: "group", label: "Group", file: true, on: false, cell: (f) => el("span", { className: "spec", textContent: f.releaseGroup }) },
  { id: "runtime", label: "Duration", file: true, on: false, cell: (f) => el("span", { className: "spec", textContent: f.runTime }) },
  { id: "aired", label: "Aired", file: false, on: true,
    cell: (_, __, e) => el("time", { textContent: e.airDateUtc ? new Date(e.airDateUtc).toLocaleDateString(LOCALE) : "" }) },
];
const COLS_KEY = "unshacklarr.episodeColumns";
function colPrefs() {  // [{id, on}] in display order; columns added since are appended as they default
  let saved = [];
  try { saved = JSON.parse(localStorage.getItem(COLS_KEY)) || []; } catch { /* private window: the defaults */ }
  const known = saved.filter((p) => COLUMNS.some((c) => c.id === p.id));
  return [...known, ...COLUMNS.filter((c) => !known.some((p) => p.id === c.id)).map((c) => ({ id: c.id, on: c.on }))];
}
function saveColPrefs(prefs) {
  try { localStorage.setItem(COLS_KEY, JSON.stringify(prefs)); } catch { /* kept for this visit only */ }
  colsNow = prefs;
  renderSeason();
}
let colsNow = colPrefs();
function colsButton() {
  const b = el("button", { className: "btn cols-btn", type: "button", onclick: openColumns }, "Columns");
  b.insertAdjacentHTML("afterbegin", `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16M15 4v16"/></svg>`);
  return b;
}
function openColumns() {
  const draw = () => $("#col-rows").replaceChildren(...colsNow.map((p, i) => {
    const c = COLUMNS.find((x) => x.id === p.id);
    const box = el("input", { type: "checkbox", checked: p.on, onchange: () => { p.on = box.checked; saveColPrefs(colsNow); } });
    const move = (d) => { const next = [...colsNow]; [next[i], next[i + d]] = [next[i + d], next[i]]; saveColPrefs(next); draw(); $("#col-rows").children[i + d]?.querySelector(d < 0 ? ".up" : ".down")?.focus(); };
    return el("li", {}, el("label", {}, box, c.label, c.file ? "" : el("small", { textContent: "any episode" })),
      el("button", { type: "button", className: "mv up", ariaLabel: trWith("Move {0} up", tr(c.label)), disabled: i === 0, onclick: () => move(-1) }, icon("arrowUp")),
      el("button", { type: "button", className: "mv down", ariaLabel: trWith("Move {0} down", tr(c.label)), disabled: i === colsNow.length - 1, onclick: () => move(1) }, icon("arrowDown")));
  }));
  $("#cols-reset").onclick = (e) => { e.preventDefault(); try { localStorage.removeItem(COLS_KEY); } catch { /* nothing kept */ } colsNow = colPrefs(); renderSeason(); draw(); };
  draw();
  $("#cols-dialog").showModal();
}
function fileLine(f, odd) {
  const unbroken = (value) => value.replaceAll(" ", "\u00a0");
  const parts = [fileVideo(f), bitrate(f) ? flagged(unbroken(`${f.videoBitrate ? "" : "≈"}${rate(bitrate(f))}`), odd.rate) : "",
    unbroken([f.audio, layout(f.channels)].filter(Boolean).join(" ")), flagged(f.audioLanguages.join(", "), odd.audio),
    f.size ? unbroken(size(f.size)) : ""].filter(Boolean);
  return el("small", { className: "ep-file-line" }, resBadge(f, odd.height), ...parts.flatMap((p, i) => i ? ["\u00a0· ", p] : [p]));
}
function setSubtitleExpanded(chip, detail, expanded) {
  detail.hidden = !expanded;
  chip.setAttribute("aria-expanded", String(expanded));
}
function subtitleSummary(tracks, required, why, id, number, expanded) {
  const normalize = (code) => {
    try { return new Intl.Locale(code).baseName.toLowerCase(); }
    catch { return code.toLowerCase(); }
  };
  const accepted = required.split(/[,\s]+/).filter(Boolean).map(normalize);
  const priority = (code) => {
    const tag = normalize(code);
    return accepted.includes(tag) ? 0 : accepted.some((a) => tag.startsWith(`${a}-`) || a.startsWith(`${tag}-`)) ? 1 : 2;
  };
  const preview = (accepted.length ? [...tracks].sort((a, b) => priority(a) - priority(b)) : tracks).slice(0, 2);
  const remaining = tracks.length - preview.length;
  const cell = el("span", { className: "spec subs" + (tracks.length ? "" : " blank") },
    el("span", { className: "ep-subs-label", textContent: "Subtitles" }), flagged(preview.join(", ") || "none", why));
  if (!remaining) return { cell };
  const detail = el("div", { id: `ep-subs-${id}`, className: "ep-subs-detail", hidden: !expanded, textContent: tracks.join(", ") });
  const chip = el("button", { type: "button", className: "ep-subs-chip", textContent: `+${remaining}`,
    ariaLabel: trWith("+{0}: Show subtitles for {1}", remaining, number),
    onclick: () => setSubtitleExpanded(chip, detail, detail.hidden) });
  chip.setAttribute("aria-controls", detail.id);
  chip.setAttribute("aria-expanded", String(expanded));
  cell.append(chip);
  return { cell, detail };
}
function fileTooltip(e) {
  const f = e.file, title = titleHidden(current.tvdbId, `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`, e.title) ? "" : e.title;
  if (!f) return title || "";
  return [title, `${f.quality}${f.releaseGroup ? ` · ${f.releaseGroup}` : ""}`, `${f.resolution}${f.runTime ? ` · ${f.runTime}` : ""}`,
    f.subtitles.length ? `Subtitles: ${f.subtitles.join(", ")}` : ""].filter(Boolean).join("\n");
}
const STATE_ICONS = {
  disk: '<circle cx="12" cy="12" r="10" fill="currentColor"/><path d="m7.5 12.5 3 3 6-6.5" fill="none" style="stroke: var(--accent-ink)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>',
  miss: '<circle cx="12" cy="12" r="9.2" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M12 7.5v8M8.5 12.5l3.5 3.5 3.5-3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
  busy: '<circle cx="12" cy="12" r="9.2" fill="none" stroke="currentColor" stroke-width="1.8" opacity=".3"/><path d="M12 2.8a9.2 9.2 0 0 1 9.2 9.2" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>',
  soon: '<circle cx="12" cy="12" r="9.2" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M12 7v5.2l3.2 2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>',
};
function stateIcon(st, label) {
  const i = el("span", { className: `ep-state ${st}`, title: label, role: "img", ariaLabel: label });
  if (st === "busy") i.style.setProperty("--spin", `-${Date.now() % 1000}ms`);  // redrawn every 3 s: it keeps turning
  i.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true">${STATE_ICONS[st]}</svg>`;
  return i;
}
/* The columns under the title only when, side by side, they would overflow the list. */
function fitEpList(list) {
  list.classList.remove("stack");
  if (innerWidth > 700 && list.scrollWidth > list.clientWidth + 1) list.classList.add("stack");
}
const epFit = new ResizeObserver(([e]) => fitEpList(e.target));
/* A tooltip over everything (the list clips its cells), fading in on hover or focus. */
let tipEl = null, tipFor = null;
const hideTip = () => { tipFor?.removeAttribute("aria-describedby"); tipEl?.remove(); tipEl = tipFor = null; };
/* What floats (the tooltip, the toasts) goes to the browser's top layer, above any window or menu opened
   before it: no z-index beats a dialog opened as a modal. Shown again, it comes above the newest. */
function onTop(node) {
  if (!node.showPopover) return;  // an older browser: its z-index, as before
  if (!node.popover) node.popover = "manual";
  if (node.matches(":popover-open")) node.hidePopover();
  node.showPopover();
}
/* A pop-up opened from a button, for the keyboard: focus goes in, Tab and the arrows stay in it, and closing it
   (Escape, a choice) gives focus back to the button; refind: where that button went if the page drew it again meanwhile. */
function popOpen(pop, anchor, label, refind = () => null) {
  Object.assign(pop, { anchor, refind });
  pop.setAttribute("role", "dialog");
  pop.setAttribute("aria-label", label);
  anchor.setAttribute("aria-haspopup", "dialog");
  anchor.setAttribute("aria-expanded", "true");
  pop.tabIndex = -1;  // every action off (a device in use, nothing to test): the window itself holds the focus until Escape
  const fields = () => [...pop.querySelectorAll("button:not(:disabled), input")];
  pop.addEventListener("keydown", (e) => {
    const step = e.key === "Tab" ? (e.shiftKey ? -1 : 1) : e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const all = fields();
    all[(all.indexOf(document.activeElement) + step + all.length) % all.length]?.focus();
  });
  (fields()[0] || pop).focus();
}
function popClose(pop) {
  const back = pop.anchor.isConnected ? pop.anchor : pop.refind();
  pop.anchor.setAttribute("aria-expanded", "false");
  if (pop.contains(document.activeElement)) back?.focus();
}
{  // a window opened as a modal while a tooltip or a toast shows: they come above it again
  const showModal = HTMLDialogElement.prototype.showModal;
  HTMLDialogElement.prototype.showModal = function () {
    showModal.call(this);
    if ($("#toasts").children.length) onTop($("#toasts"));
    if (tipEl) onTop(tipEl);
  };
}
function showTip(target, nodes) {
  hideTip();
  tipFor = target;
  tipEl = el("div", { className: "tip", role: "tooltip", id: "tip" }, ...nodes);
  document.body.append(tipEl);
  target.setAttribute("aria-describedby", "tip");  // read out with the focused badge, not only shown
  onTop(tipEl);
  const r = target.getBoundingClientRect(), t = tipEl.getBoundingClientRect();
  tipEl.style.left = `${Math.min(Math.max(8, r.left + r.width / 2 - t.width / 2), innerWidth - t.width - 8)}px`;
  tipEl.style.top = `${r.top - t.height - 10 < 8 ? r.bottom + 10 : r.top - t.height - 10}px`;
  requestAnimationFrame(() => tipEl?.classList.add("on"));
}
function hoverTip(target, build) {  // on focus too: the keyboard and a tap on a phone reach it as the pointer does
  target.tabIndex = 0;
  for (const [open, shut] of [["mouseenter", "mouseleave"], ["focus", "blur"]]) {
    target.addEventListener(open, () => showTip(target, build()));
    target.addEventListener(shut, hideTip);
  }
  return target;
}
/* Every button or link with only an icon in sight (no letter) shows what it does in the common tooltip, on hover
   or keyboard focus: its title (taken off, so the browser's own doesn't show too), else its aria-label.
   Delegated: the ones added later have it as well. */
function iconOnly(target) {
  const b = target.closest?.("button, a[href], [role=button]");
  if (!b || /\p{L}/u.test(b.innerText)) return null;  // the text in sight: a phone may hide a button's words
  if (b.title) { b.dataset.tip = b.title; b.removeAttribute("title"); }
  const label = b.dataset.tip || b.getAttribute("aria-label");  // a short title for the eye, the full aria-label for a screen reader
  return label ? [b, label] : null;
}
for (const [kind, leave] of [["mouseover", "mouseout"], ["focusin", "focusout"]]) {
  document.addEventListener(kind, (e) => {
    const found = iconOnly(e.target);
    if (!found && tipFor && !tipFor.isConnected) return hideTip();  // its button went (a row removed): nothing left to leave
    if (!found || found[0] === tipFor || (kind === "focusin" && !found[0].matches(":focus-visible"))) return;
    if (setupPop && found[0].classList.contains("setup-btn")) return;  // its menu open: no tooltip over it
    if (tipEl && !tipFor?.isConnected && tipEl.textContent === found[1]) tipFor = found[0];  // the same button, redrawn: the tip stays
    else showTip(found[0], [found[1]]);
  });
  document.addEventListener(leave, (e) => {
    if (tipFor && !tipFor.contains(e.relatedTarget) && e.target.closest?.("button, a[href], [role=button]") === tipFor) hideTip();
  });
}
document.addEventListener("click", (e) => { if (tipFor?.contains(e.target)) hideTip(); }, true);  // clicked: said what it does
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !tipEl) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  hideTip();
}, true);
/* The resolution asked of Unshackle for the series: its --quality, else its service's, else the defaults'
   (the highest listed); 1080 when none is set. What a service can give, unlike Sonarr's cutoff (a Blu-ray). */
function askedHeight(season) {
  const conf = seasonConf(season);
  const q = [conf.options, S.config.service_defaults?.[conf.service]?.options, S.config.defaults].map((o) => o?.["--quality"]).find((v) => v != null && v !== "");
  const heights = String(q ?? "").match(/\d{3,4}/g)?.map(Number) || [];
  return heights.length ? Math.max(...heights) : 1080;
}
// With a quality ladder: a file not on its first step. Without: under --quality (1072 or 1040 lines are 1080p all the same)
const belowAsked = (e) => {
  if (epUp) return epUp.has(e.id);  // Upgrades asked the service: what it found, not the ladder's guess
  const lad = ladderOfSeries(seasonConf(e.seasonNumber));
  return lad ? !!e.file?.track && stepOf(lad, e.file.track) > 0 : e.file?.height && e.file.height < askedHeight(e.seasonNumber) * 0.9;
};
/* The service a season downloads from: its own page's when that is on another service, else the series'. */
function seasonTag(season, tvdbId = current.tvdbId) {
  const conf = S.config.series[tvdbId] || {};
  return conf.season_pages?.[season]?.service || conf.service;
}
const seasonSvc = (season) => svcName(seasonTag(season));
/* The series as its season downloads: its ladder and quality defaults are its service's (sync.season_page). */
const seasonConf = (season) => ({ ...S.config.series[current.tvdbId], service: seasonTag(season) });
/* Every service the series downloads from, for what is said of them all: "ABC iview and SBS". */
function seriesTags(conf) {
  return [...new Set([conf?.service, ...Object.values(conf?.season_pages || {}).map((p) => p.service)].filter(Boolean))];
}
const seriesSvcs = (conf) => seriesTags(conf).map(svcName).join(" and ");
/* Once the service was asked, every aired episode says where it stands there: on it (maybe under another
   number, or better than the file on disk) or not; one not aired yet says nothing. */
function serviceBadge(e) {
  if (epAvail[e.id]) return [e.hasFile && belowAsked(e) ? upgradeBadge(e) : onBadge(e)];
  return e.hasFile || state(e) === "miss" ? [el("em", { className: "ep-off", textContent: trWith("not on {0}", seasonSvc(e.seasonNumber)) })] : [];
}
/* On disk under the resolution asked of the service, and on the service: worth downloading again. */
function upgradeBadge(e) {
  const svc = seasonSvc(e.seasonNumber), lad = ladderOfSeries(seasonConf(e.seasonNumber));
  if (lad) {
    const at = stepOf(lad, e.file.track);
    return hoverTip(el("em", { className: "ep-up", textContent: trWith("upgrade on {0}", svc) }), () => [
      el("b", { textContent: at < lad.steps.length ? `${trackText(e.file.track)} here: step ${at + 1} of the ladder ${lad.name}` : `${trackText(e.file.track)} here: outside the ladder ${lad.name}` }),
      el("small", { textContent: `${svc} may have it in better quality. Activity, Upgrades checks this and can replace the file.` }),
    ]);
  }
  return hoverTip(el("em", { className: "ep-up", textContent: trWith("upgrade on {0}", svc) }), () => [
    el("b", { textContent: `${e.file.height}p here, ${askedHeight(e.seasonNumber)}p asked of ${svc}` }),
    el("small", { textContent: `${svc} has this episode. Downloaded again, it replaces the file only if it ranks higher in Sonarr.` }),
  ]);
}
/* "on RMC+": what the service calls the episode, and its number there when not Sonarr's. */
function onBadge(e) {
  const svc = seasonSvc(e.seasonNumber), found = epAvail[e.id];
  const sxxeyy = `S${String(e.seasonNumber).padStart(2, "0")}E${String(e.episodeNumber).padStart(2, "0")}`;
  const other = found.service !== sxxeyy;  // under another number there: Download asks for it as found
  return hoverTip(el("em", { className: "ep-on" + (other ? " other" : ""), textContent: other ? trWith("on {0} as {1}", svc, found.service) : trWith("on {0}", svc) }), () => [
    el("b", { textContent: (!titleHidden(current.tvdbId, sxxeyy, found.name) && found.name) || trWith("On {0}", svc) }),
    el("small", {}, `${trWith("{0} lists it as", svc)} `, el("code", { textContent: found.service })),
    ...(found.match === "title" ? [el("small", { className: "diff", textContent: `Found by its title, under another number: Download asks the service for ${found.service}` })]
      : found.match === "absolute" ? [el("small", { className: "diff", textContent: `The service numbers episodes from the series' start, like Sonarr's absolute number: Download asks it for ${found.service}` })]
      : found.service !== sxxeyy ? [el("small", { className: "diff", textContent: `Sonarr numbers it ${sxxeyy}: this series' Numbering settings map it there` })] : []),
  ]);
}
function checkLabel(text) {
  const check = $(".ep-check");
  if (!check) return;
  check.innerHTML = `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>`;
  check.setAttribute("aria-label", text);
  check.append(el("span", { className: "ep-check-label", textContent: text }),
    ...(epChecked ? [el("small", { textContent: `checked ${ago(epChecked)}` })] : []));
}
/* What the service has of the missing episodes: under each season, and in one line for them all with a way to pick them. */
function renderCatchUp() {
  const box = $("#ep-catchup");
  if (!box) return;
  const svc = seriesSvcs(S.config.series[current.tvdbId]), missing = Object.values(epSeasons).flat().filter((e) => state(e) === "miss");
  const there = epAvail ? missing.filter((e) => epAvail[e.id]) : [];
  const upgrades = Object.values(epSeasons).flat().filter((e) => belowAsked(e) && epAvail?.[e.id] && !epBusy.has(e.id));
  const elsewhere = Object.entries(epElsewhere).filter(([season, p]) => p.service !== seasonSvc(Number(season)) && !S.config.series[current.tvdbId].season_pages?.[season]
    && epSeasons[season]?.length && !epSeasons[season].some((e) => Date.parse(e.sonarrAir) <= Date.now() && epAvail?.[e.id]));
  document.querySelectorAll(".seasons button").forEach((b) => {
    const n = there.filter((e) => e.seasonNumber === Number(b.dataset.season)).length;
    b.querySelector(".avail")?.remove();
    b.classList.toggle("has-avail", n > 0);
    if (epAvail && missing.some((e) => e.seasonNumber === Number(b.dataset.season))) {
      const service = seasonSvc(Number(b.dataset.season));
      b.append(el("small", { className: "avail" + (n ? "" : " none"), textContent: n ? trWith("{0} on {1}", n, service) : trWith("none on {0}", service) }));
    }
  });
  const renumbered = there.filter((e) => epAvail[e.id].service !== `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`).length;
  // One season's counts are in the title row and the select row: the box says more only for several, or for what they lack
  box.hidden = !epAvail || !(new Set(missing.map((e) => e.seasonNumber)).size > 1 || upgrades.length || renumbered || elsewhere.length || Object.keys(epPages).length);
  if (box.hidden) return;
  const bySeason = Object.entries(there.reduce((g, e) => ((g[e.seasonNumber] ||= []).push(e), g), {})).sort((a, b) => b[0] - a[0]);  // not Object.groupBy: Safari 17.4
  const free = there.filter((e) => !epBusy.has(e.id));
  const confirmedUpgrade = upgrades.length > 0 && Boolean(epUp);
  const upgradeMessage = confirmedUpgrade ? `${upgrades.length} on disk ${svc} has in better quality (Activity, Upgrades)` : `${COUNT.episode(upgrades.length)} may be better on ${svc}`;
  box.replaceChildren(
    el("div", {}, el("b", { className: missing.length ? (there.length ? "ok" : "none") : (upgrades.length && !confirmedUpgrade ? "warn" : "ok"),
      textContent: !missing.length && !upgrades.length ? "Available on other services" : !missing.length ? upgradeMessage
      : there.length ? `${svc} has ${there.length} of your ${COUNT.missingEpisode(missing.length)}` : `${svc} has none of your ${COUNT.missingEpisode(missing.length)}` }),
      ...(bySeason.length ? [el("small", { textContent: bySeason.map(([n, list]) => `${Number(n) === 0 ? "Specials" : `S${pad2(n)}`} (${list.length})`).join(" · ") })] : []),
      ...(upgrades.length && missing.length ? [el("small", { className: confirmedUpgrade ? "renum ok" : "renum warn", textContent: confirmedUpgrade ? upgradeMessage : `${upgrades.length} on disk in a lower resolution than asked: ${svc} may have better` })] : []),
      ...(renumbered ? [el("small", { className: "renum ok", textContent: renumbered > 1 ? `${renumbered} episodes have another number on ${svc}: Download takes care of them` : `1 episode has another number on ${svc}: Download takes care of it` })] : []),
      // a whole season on a show of its own there (SBS: Has Fallen's S02 is "Apollo Has Fallen"): offered, saved with the series
      ...Object.entries(epPages).map(([season, p]) => el("small", { className: "renum" },
        el("span", { className: "ok", textContent: p.count === 1 ? `${svc} lists season ${season} as a separate series: ${p.name} (1 episode). ` : `${svc} lists season ${season} as a separate series: ${p.name} (${p.count} episodes). ` }),
        el("button", { className: "btn small", type: "button", textContent: "Use this series", title: p.url, onclick: () => {
          const conf = S.config.series[current.tvdbId];
          conf.season_pages = { ...(conf.season_pages || {}), [season]: { url: p.url, ...(p.season ? { season: p.season } : {}) } };
          delete epPages[season];
          fillPages(conf);
          dirty();
          toast(`Season ${season} will be downloaded from ${p.name}. Select Save, then check ${svc} again.`);
          renderCatchUp();
        } }))),
      // a season its service lacks, found on another one by the weekly check: offered, never set on its own
      ...elsewhere.map(([season, p]) => el("small", { className: "renum" },
          el("span", { className: "ok", textContent: `Season ${season} is on ${svcName(p.service)} (${COUNT.episode(p.count)}). ` }),
          el("button", { className: "btn small", type: "button", textContent: `Use ${svcName(p.service)} for season ${season}`, title: p.url, onclick: () => {
            const conf = S.config.series[current.tvdbId];
            conf.season_pages = { ...(conf.season_pages || {}), [season]: { url: p.url, service: p.service, ...(p.season ? { season: p.season } : {}) } };
            delete epElsewhere[season];
            fillPages(conf);
            dirty();
            toast(`Season ${season} will be downloaded from ${svcName(p.service)}. Select Save, then check again.`);
            renderCatchUp();
          } })))),
    el("div", { className: "catchup-acts" },
      ...(upgrades.length ? [el("button", { className: "btn small", type: "button", textContent: `Select ${COUNT.upgrade(upgrades.length)}`,
        title: `On disk in a lower resolution than asked of ${svc}, and available on ${svc}`, onclick: () => { upgrades.forEach((e) => picked.add(e.id)); renderSeason(); updateEpBar(); } })] : []),
      ...(free.length ? [el("button", { className: "btn primary small", type: "button", textContent: `Select all ${free.length}`,
        onclick: () => { free.forEach((e) => picked.add(e.id)); renderSeason(); updateEpBar(); } })] : [])));
}
/* What the service lists of the series (unshackle's --list-titles): marked on the episodes, and for a download's preview. */
/* After Sonarr was asked for the series' titles in your language: its refresh takes a few seconds; the episodes are
   loaded again every 3 s until their titles change, then the service is asked again so its episodes match. */
async function followTitles(s, want) {
  const titles = () => Object.values(epSeasons).flat().map((e) => e.title).join("|");
  if (!Object.keys(epSeasons).length) await loadEpisodes(s);  // its Episodes not open yet: what Sonarr had before
  const before = titles(), conf = S.config.series[s.tvdbId] || {};
  for (let i = 0; i < 20; i++) {
    await new Promise((r) => setTimeout(r, 3000));
    if (current !== s) return;
    await loadEpisodes(s, true);
    if (titles() === before) continue;
    if (s.id) {  // its own title changed too ("Famille en Réparation"): in its panel and on the wall
      try {
        Object.assign(s, await api(`/api/series/${s.id}`));
        if (current === s) { $("#d-title").textContent = s.title; renderMeta(s); }
        renderWall();
      } catch { /* the next page load shows it */ }
    }
    const asked = conf.service && conf.title ? await askService(s) : null;  // its own message when that fails
    return toast(asked ? `The ${want} titles are in Sonarr, and ${svcName(conf.service)} was checked again.` : `The ${want} titles are in Sonarr.`);
  }
  toast(`Sonarr has not updated the titles yet. Reload the page in a few minutes.`, true);
}
async function askService(s) {
  const conf = S.config.series[s.tvdbId], svc = seriesSvcs(conf), check = $(".ep-check");
  const libs = S.sonarrsOf?.[s.tvdbId] || [], inst = libs.find((o) => o.name === epSonarr) || libs[0];  // in no main Sonarr: the Sonarr being viewed, else the first
  if (check) {
    check.setAttribute("aria-disabled", "true");
    check.setAttribute("aria-label", `Asking ${svc}…`);
    check.replaceChildren(el("span", { className: "spinner", ariaHidden: "true" }), el("span", { className: "ep-check-label", textContent: `Asking ${svc}…` }));
  }
  let r = null;
  const slow = slowHint(svc);
  try {
    // Each season page can list for 65 s; each other service can search and list, plus its 2 s pause.
    r = await api("/api/probe", { method: "POST", wait: 120 + 65 * Object.keys(conf.season_pages || {}).length + 132 * S.services.length, body: JSON.stringify({ show: conf, seriesId: s.id ?? inst?.id, tvdbId: s.tvdbId, title: s.title,
      ...(s.id ? {} : { sonarr: savedSonarr(inst?.name) }) }) });  // in no main Sonarr: its own Sonarr's episodes
    if (current === s) { epElsewhere = r.elsewhere || {}; epElsewhereFresh = true; epPages = r.page_suggest || {}; epAvail = viewAvail(r.available); epTitles = r.titles || []; epPagesListed = r.pages || {}; epChecked = r.checked; localTitles(r.local_titles); $("#ep-avail").hidden = false; renderSeason(); renderPreview();
      epTitlesAgree = r.titlesAgree ?? null; renderSeriesLanguage(); }
    if (current === s && r.elsewhere_error) toast(`Availability refreshed, but the search on other services failed: ${r.elsewhere_error}`, true);
  } catch (e) { toast(e.message, true); }
  clearTimeout(slow);
  if (current === s && $(".ep-check")) { $(".ep-check").removeAttribute("aria-disabled"); checkLabel(epAvail ? `Refresh what's on ${svc}` : `What's on ${svc}?`); }
  return r;
}
/* The season picked in sight in its strip: the strip scrolls sideways, never the page (a redraw every 20 s
   brought the page back up to the strip). */
function keepInStrip(b) {
  const strip = b?.parentElement;
  if (!strip) return;
  const r = b.getBoundingClientRect(), sr = strip.getBoundingClientRect();
  if (r.left < sr.left) strip.scrollLeft += r.left - sr.left - 8;
  else if (r.right > sr.right) strip.scrollLeft += r.right - sr.right + 8;
}
function renderSeason() {
  renderCatchUp();
  document.querySelectorAll(".seasons button").forEach((b) => b.setAttribute("aria-pressed", Number(b.dataset.season) === epSeason));
  keepInStrip(document.querySelector(".seasons [aria-pressed=true]"));
  const list = epSeasons[epSeason];
  const labels = { disk: "On disk", miss: "Missing", soon: "Not aired", busy: "Downloading now" };
  const norm = seasonNorm(list), shown = list.filter((e) => !hideOnDisk || !e.hasFile);
  const specs = shown.some((e) => e.file);  // file columns only where some episode has a file
  const cols = colsNow.filter((p) => p.on).map((p) => COLUMNS.find((c) => c.id === p.id)).filter((c) => specs || !c.file);
  const table = $("#ep-list"), focusedChip = document.activeElement?.closest(".ep-subs-chip")?.getAttribute("aria-controls");
  const expanded = new Set([...table.querySelectorAll(".ep-subs-detail:not([hidden])")].map((detail) => detail.id));
  table.classList.toggle("compact", !specs);
  table.style.setProperty("--cols", cols.map(() => "auto").join(" ") || "0px");
  table.style.setProperty("--cols-s", cols.map((c) => c.id === "subs" ? "minmax(max-content, auto)" : "minmax(0, auto)").join(" ") || "0px");
  const required = S.config.series[current.tvdbId]?.subs_accept || S.config.settings?.subs_accept || "";
  const showSubsColumn = cols.some((c) => c.id === "subs");
  const rows = shown.map((e) => {
    const odd = e.file ? oddities(e.file, norm) : {};
    const run = epBusy.get(e.id);
    const number = `E${pad2(e.episodeNumber)}`, status = labels[state(e)];
    const tip = fileTooltip(e), tipId = tip ? `ep-tip-${e.id}` : "";
    const box = el("input", { type: "checkbox", ariaLabel: number, checked: picked.has(e.id), disabled: !!run, title: run ? "Downloading now" : "",
      onchange: () => { box.checked ? picked.add(e.id) : picked.delete(e.id); updateEpBar(); } });
    if (tipId) box.setAttribute("aria-describedby", tipId);
    const subs = e.file ? subtitleSummary(e.file.subtitles, required, odd.subs, e.id, number, expanded.has(`ep-subs-${e.id}`)) : null;
    if (subs && !showSubsColumn) {
      subs.cell.classList.add("ep-mobile-subs");
      subs.detail?.classList.add("ep-mobile-subs");
    }
    return el("li", {}, el("div", { className: "ep",
      onclick: (event) => { if (!event.target.closest("input, button, a, [role=button]")) box.click(); } },
      box,
      el("span", { className: "num", textContent: number }),
      el("span", { className: "t", title: tip }, e.title ? episodeTitle(current.tvdbId, `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`, e.title, "tt") : el("span", { className: "tt", textContent: "TBA" }),  // the title gives way, its badge doesn't
        ...(tip ? [el("span", { className: "sr-only", id: tipId, textContent: tip })] : []),
        ...(run ? [el("em", { className: "ep-busy", textContent: isQueued(run) ? "Queued" : afterTracks(run) || `Downloading ${Math.round(Number(run.live?.progress) || 0)}%` })] : []),
        ...(!run && epAvail ? serviceBadge(e) : [])),
      ...(e.file ? [fileLine(e.file, odd)] : []),
      ...(subs && !showSubsColumn ? [subs.cell] : []),
      ...cols.flatMap((c, i) => {
        if (c.file && !e.file) return [];
        const cell = c.id === "subs" ? subs.cell : c.cell(e.file, odd, e);
        cell.classList.add("col");
        cell.style.setProperty("--c", i + 3);
        return cell;
      }),
      e.file ? stateIcon(state(e), status) : el("span", { className: "ep-status", textContent: status })),
      ...(subs?.detail ? [subs.detail] : []));
  });
  const head = el("li", { className: "ep-head", ariaHidden: "true" }, ...["", "", "Title", ...cols.map((c) => c.label), ""]
    .map((t, i) => el("span", { className: i === 0 ? "cb" : i === 2 ? "th" : i > 2 && i < cols.length + 3 ? "col" : "", style: `--c: ${i}`, textContent: t })));
  const flagged = rows.some((r) => r.querySelector(".odd"));
  const outliers = list.filter((e) => isOutlier(e, norm)).length;
  $("#ep-odd").hidden = !outliers;
  $("#ep-odd").textContent = `Outliers (${outliers})`;
  if ($("#ep-avail")) {
    const onService = list.filter((e) => state(e) === "miss" && epAvail?.[e.id]).length;
    $("#ep-avail").textContent = `Missing, available on ${seasonSvc(epSeason)} (${onService})`;
    $("#ep-avail").hidden = !onService;
  }
  const named = current.seasonTitles?.[epSeason];  // its name in Sonarr, when it has one
  const q = epQualities[epSeason], missing = list.filter((e) => state(e) === "miss").length;
  $("#ep-title").replaceChildren(el("span", { textContent: epSeason === 0 ? "Specials" : named ? `Season ${epSeason}: ${named}` : `Season ${epSeason}` }),
    el("small", { textContent: `${list.filter((e) => e.hasFile).length} of ${list.length} on disk` }),
    ...(missing ? [el("small", { textContent: `${missing} missing` })] : []),
    ...(q && (q.video || q.audio) ? [el("small", {
      textContent: `${seasonSvc(epSeason)}: up to ${[q.video, q.audio].filter(Boolean).join(", ")}` })] : []),
    ...(flagged ? [el("small", { className: "odd-legend", textContent: "Orange: different from most of this season" })] : []));
  table.replaceChildren(...(rows.length ? [head, ...rows] : [el("li", { className: "none", textContent: "Every episode of this season is on disk." })]));
  epFit.observe(table);  // on a resize; now, for new rows or columns
  fitEpList(table);
  if (focusedChip) table.querySelector(`[aria-controls="${focusedChip}"]`)?.focus({ preventScroll: true });
  if (tipFor && !tipFor.isConnected) hideTip();  // its badge went with the redraw
}
/* unshackle.yaml gives the series' service no CDM: the default one decrypts it, and fails when it holds the other
   DRM (FRTV wants Widevine; a PlayReady default gets "Invalid challenge format"). Said on the series and before a download. */
function cdmMissing(tag) {
  const cdm = S.cdm || {};
  if (!tag || !Object.keys(cdm).length) return "";  // Unshackle unreachable: nothing to say
  const truthy = (value) => Boolean(value && (typeof value !== "object" || (Array.isArray(value) ? value.length : Object.keys(value).length)));
  const slotsOf = (entry) => entry && typeof entry === "object" && !Array.isArray(entry)
    ? Object.fromEntries(Object.entries(entry).map(([key, value]) => [key.toLowerCase(), value])) : null;
  const hasDrmSlots = (slots) => !!(slots && ("widevine" in slots || "playready" in slots));
  const isQualityKey = (key) => /^(?:>=|<=|>|<)?\d+$/.test(key);
  const automaticNames = (entry, slots, allowQuality = true) => {
    if (typeof entry === "string") return entry.trim() ? [entry.trim()] : [];
    if (!slots) return [];
    const qualityNames = allowQuality ? Object.entries(entry)
      .filter(([key, value]) => isQualityKey(key) && truthy(value))
      .flatMap(([, value]) => automaticNames(value, slotsOf(value), false)) : [];
    if (!hasDrmSlots(slots)) return [...qualityNames, ...Object.entries(entry)
      .filter(([key]) => !(allowQuality && isQualityKey(key)))
      .flatMap(([, value]) => automaticNames(value, slotsOf(value), false))];
    const first = Object.keys(slots).find((key) => key === "widevine" || key === "playready");
    const selected = truthy(slots[first]) ? slots[first] : slots.playready;
    return [...qualityNames, ...(typeof selected === "string" ? automaticNames(selected, null, false) : [])];
  };
  const routes = Object.entries(cdm);
  const lookup = (name) => Object.prototype.hasOwnProperty.call(cdm, name) ? cdm[name]
    : routes.find(([key]) => key.toLowerCase() === name.toLowerCase())?.[1];
  const rawEntry = tag.toLowerCase() !== "default" ? lookup(tag) : undefined;
  const entry = truthy(rawEntry) ? rawEntry : undefined;
  const defaultEntry = lookup("default");
  const hasScalarDefault = typeof defaultEntry === "string" && defaultEntry.trim() && defaultEntry.trim() !== "none";
  const mapInheritsDefault = (item) => {
    const itemSlots = slotsOf(item);
    return !!(hasScalarDefault && itemSlots && truthy(item) && !hasDrmSlots(itemSlots) && !truthy(item.default));
  };
  const entrySlots = slotsOf(entry);
  const qualityRules = entrySlots ? Object.entries(entry).filter(([key, value]) => isQualityKey(key) && truthy(value)) : [];
  const inheritsDefault = mapInheritsDefault(entry) || qualityRules.some(([, value]) => mapInheritsDefault(value));
  const hasOverride = entry !== undefined && !inheritsDefault;
  if (entry === "none" || automaticNames(entry, entrySlots).some((name) => name !== "none")) return "";
  const fallback = hasOverride ? null : defaultEntry;
  const slots = slotsOf(fallback);
  if (slots && [slots.widevine, slots.playready].every((entry) => typeof entry === "string" && entry.trim() && entry.trim() !== "none")) return "";
  const devices = automaticNames(fallback, slots).filter((name) => name !== "none").join(", ");
  if (!devices) return "unshackle.yaml sets no device for it and no default device: its downloads are refused. "
    + "Pick one in Settings › Services & Devices › Devices (CDM), or No CDM if it has no DRM.";
  const deviceLabel = ` (${devices})`;
  return `unshackle.yaml sets no device for it, so the default one${deviceLabel} is used. A download fails `
    + "if the service needs the other DRM (Widevine or PlayReady). Set one under cdm: in Settings › Connections › Unshackle › Edit unshackle.yaml.";
}
function cdmNote(tag) {
  const text = cdmMissing(tag);
  return text ? el("div", { className: "cd-note warn cdm-note" }, el("b", { textContent: trWith("No CDM for {0}", svcName(tag)) }), el("span", { textContent: text })) : "";
}
function updateEpBar() {
  $("#ep-bar").hidden = !picked.size;
  $("#ep-count").textContent = `${picked.size} selected`;
  const seasons = new Set(Object.values(epSeasons).flat().filter((e) => picked.has(e.id)).map((e) => e.seasonNumber));
  const missing = current && [...seasons].map((n) => cdmMissing(seasonTag(n))).find(Boolean);
  $("#ep-cdm").hidden = !missing;
  $("#ep-cdm").title = missing || "";
  $("#ep-go").textContent = "Download";
}
function askReplace(title) {
  const dialog = $("#replace-dialog");
  $("#replace-title").textContent = title;
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise((done) => dialog.addEventListener("close", () => done(dialog.returnValue || "cancel"), { once: true }));
}
$("#ep-clear").onclick = () => { picked.clear(); renderSeason(); updateEpBar(); };
/* The section itself moves into the dialog, filled from a copy of the series' numbering; back in place after. */
const NUMBERING = ["season_map", "season_offset", "season_offset_from", "episode_offset", "episode_map", "file_name", "join_parts", "parts", "episode_name"];
const advHome = document.createComment("numbering");
$("#ep-go-edit").onclick = () => {
  const conf = S.config.series[current.tvdbId];
  oneOff = structuredClone(Object.fromEntries(NUMBERING.filter((k) => conf[k] !== undefined).map((k) => [k, conf[k]])));
  $("#d-adv").before(advHome);
  $("#oneoff-slot").append($("#d-adv"));
  $("#d-adv").open = true;
  oneOff.join_parts = false;  // not ticked at first here: the preview says what joining would change
  for (const e of Object.values(epSeasons).flat().filter((e) => picked.has(e.id) && elsewhere(e)))
    oneOff.episode_map = { ...(oneOff.episode_map || {}), [`S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`]: epAvail[e.id].service };  // found by its title or absolute number
  fillAdv(oneOff, current.title);
  renderPreview();
  $("#oneoff-cdm").replaceChildren(cdmNote(conf.service));
  $("#oneoff-dialog").showModal();
  // the preview says what the service has; a listing from before season pages' titles were kept is asked again (a series with no main page: nothing to ask)
  if (conf.title && (!epTitles || Object.keys(S.config.series[current.tvdbId]?.season_pages || {}).some((page) => !epTitles.some((t) => t.page != null && String(t.page) === page) 
    && !(epPagesListed[page]?.count === 0 && epPagesListed[page].url === S.config.series[current.tvdbId].season_pages[page].url)))) askService(current);  // listed empty, at this URL
};
/* Sonarr's episode as the service numbers it, the rule sync.service_episode applies: the episode table, else offset and seasons. */
const pad2 = (n) => String(n).padStart(2, "0");
/* The series' season on a page of its own (Settings, "Seasons listed as separate shows"), or none. */
const seasonPage = (season) => S.config.series[current.tvdbId]?.season_pages?.[season]?.url ? S.config.series[current.tvdbId].season_pages[season] : null;
/* A season on a page of its own, numbered as that page has it (sync.season_page): its season there, no offsets. */
function seasonNumbering(conf, season) {
  const page = seasonPage(season);
  if (!page) return conf;
  const { season_map, season_offset, season_offset_from, episode_offset, ...own } = conf;
  return { ...own, season_map: { [season]: Number(page.season || 1) } };
}
/* What the service listed for the season: its own page's titles, or the main page's. */
const titlesOf = (season) => epTitles?.filter((t) => (t.page ?? null) === (seasonPage(season) ? season : null));
function serviceEpisode(conf, season, number) {
  const mapped = (conf.episode_map || {})[`S${pad2(season)}E${pad2(number)}`];
  if (mapped) return mapped;
  number += Number(conf.episode_offset || 0);
  season = (conf.season_map || {})[season] != null ? Number(conf.season_map[season])
    : season >= Number(conf.season_offset_from || 1) ? season + Number(conf.season_offset || 0) : season;
  return number >= 1 ? `S${pad2(season)}E${pad2(number)}` : null;
}
const dotted = (text) => String(text).replace(/[^\p{L}\p{N}_-]+/gu, ".").replace(/^\.+|\.+$/g, "");  // finalize()'s dots
/* Which of the service's episodes a Sonarr episode is, picked by name: written into the episode table. */
function pickServiceEpisode(e, sx, theirs, svc, missing) {
  const byKey = new Map();
  for (const t of titlesOf(e.seasonNumber)) byKey.set(t.key, [...(byKey.get(t.key) || []), t]);
  const opts = [];
  for (const key of [...byKey.keys()].sort().reverse()) {  // newest first
    const items = byKey.get(key), parts = items.filter((t) => t.part).sort((a, b) => a.part - b.part);
    if (parts.length > 1) {
      const name = (items[0].name || "").replace(/\s*\(\d+\s*\/\s*\d+\)\s*$/, "");
      opts.push([key, `${key} · ${name ? `${name} · ` : ""}parts ${parts.map((t) => t.part).join(" + ")}`]);
      for (const t of parts) opts.push([`${key}.${t.part}`, `${key}.${t.part} · ${t.name || `part ${t.part}`}`]);
    } else {  // TF1+ numbers both parts of an episode alike: both come with that number, both are listed
      const names = [...new Set(items.map((t) => t.name).filter(Boolean))].sort();
      opts.push([key, `${key}${names.length ? ` · ${names.join(" + ")}` : ""}`]);
    }
  }
  if (!opts.some(([v]) => v === (theirs || ""))) opts.unshift([theirs || "", theirs ? trWith("{0} · not on {1}", theirs, svc) : "Nothing: before the first episode"]);
  const titled = elsewhere(e) && epAvail[e.id].service;
  if (titled) opts.forEach((o) => { if (o[0] === titled) o[1] += " ✓"; });  // the one with the same title, in the list too
  const select = el("select", { className: missing ? "bad" : "", ariaLabel: trWith("{0} on {1}", sx, svc), onchange: () => {
    const map = { ...(oneOff.episode_map || {}) };
    const bare = serviceEpisode(seasonNumbering({ ...oneOff, episode_map: {} }, e.seasonNumber), e.seasonNumber, e.episodeNumber);  // what the rules give anyway
    if (!select.value || select.value === bare) delete map[sx]; else map[sx] = select.value;
    oneOff.episode_map = map;
    $("#d-epmap").value = Object.entries(map).map(([a, b]) => `${a}=${b}`).join(", ");
    renderPreview();
  } }, ...opts.map(([value, text]) => el("option", { value, textContent: text })));
  select.value = theirs || "";
  return select;
}
/* The dialog's preview, per episode picked: what is asked of the service, the file it becomes, its parts. */
function renderPreview() {
  const conf = oneOff;
  if (!conf || !current) return;
  const svc = seriesSvcs(S.config.series[current.tvdbId]), name = conf.file_name || current.title;
  const eps = Object.values(epSeasons).flat().filter((e) => picked.has(e.id))
    .sort((a, b) => a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber);
  const rows = eps.map((e) => {
    const svc = seasonSvc(e.seasonNumber);  // a season on another service: its own name in its row
    const sx = `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`, theirs = serviceEpisode(seasonNumbering(conf, e.seasonNumber), e.seasonNumber, e.episodeNumber);
    const [plain, part] = (theirs || "").split(".");
    // a season page with no titles kept (its listing failed, or is from before they were): not known, not "not on"
    const listed = epTitles && !(seasonPage(e.seasonNumber) && !titlesOf(e.seasonNumber).length);
    const same = listed ? titlesOf(e.seasonNumber).filter((t) => t.key === plain) : [];
    const found = !listed ? null : same.filter((t) => !part || String(t.part) === part);
    const parts = same.filter((t) => t.part).length;
    const ask = listed ? el("span", { className: "pick" }, pickServiceEpisode(e, sx, theirs, svc, found && !found.length), agreement(e, theirs, found, svc))
      : !theirs ? el("span", { className: "bad", textContent: `Before ${svc}'s first episode: nothing to ask for` })
      : el("span", {}, el("code", { textContent: theirs }), epTitles ? " · not listed" : " · checking…");
    const joined = parts > 1 && !part && conf.join_parts !== false;
    const dropName = conf.episode_name === "always" || ((conf.episode_name || "joined") === "joined" && joined);
    const epName = found?.[0]?.name && !(parts > 1 && !part && joined) ? found[0].name : "";
    const notes = [];
    if (parts > 1 && !part) notes.push(conf.join_parts === false
      ? [`${parts} parts on ${svc} and joining is off: it stops there, unless each part is mapped (${sx}=${plain}.1)`, "bad"]
      : [`${parts} parts on ${svc}: joined into one file`, ""]);
    if (conf.parts) notes.push([`Waits for ${conf.parts} parts before importing`, ""]);
    const named = e.title && e.title !== "TBA" ? e.title : "";
    return el("li", {}, el("div", { className: "ours" }, el("b", { textContent: sx }), ...(named ? [el("small", { textContent: named, title: named })] : [])),
      el("span", { className: "arrow", ariaHidden: "true" }, icon("arrow", "inl")), ask,
      el("div", { className: "side" }, el("small", { className: "file", title: "The file it becomes",
        textContent: `${dotted(name)}.${sx}${!dropName && epName ? `.${dotted(epName)}` : ""}….mkv` }),
        ...notes.map(([text, cls]) => el("small", { className: cls, textContent: text }))));
  });
  $("#oneoff-preview").replaceChildren(...(rows.length ? [el("li", { className: "head" }, el("span", { textContent: "In Sonarr" }), el("span", { textContent: trWith("On {0}", svc) }))] : []), ...rows);
}
/* Whether the service's episode picked is Sonarr's: the same title, another one, or none there. */
const plainTitle = (t) => (t || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/\(\s*\d+\s*\/\s*\d+\s*\)/g, "").replace(/[^a-z0-9]+/g, " ").trim();
/* Found on the service under another number than the series' numbering gives: by its title, or by Sonarr's
   absolute number (a service numbering an anime from its first episode). A Download asks for it as found. */
const elsewhere = (e) => ["title", "absolute"].includes(epAvail?.[e.id]?.match);
function agreement(e, theirs, found, svc) {
  if (!theirs) return "";
  if (!found.length) return el("span", { className: "st bad", textContent: trWith("Not on {0}", svc) });
  const ours = plainTitle(e.title), other = plainTitle(found[0].name), generic = /^(tba|tbd|tbc|episode( \d+)?)$/;
  const titled = epAvail?.[e.id]?.match === "title" && epAvail[e.id].service === theirs;
  const meets = (a) => a && other && (a === other || a.includes(other) || other.includes(a));
  if (titled || meets(ours) || meets(plainTitle(e.localName)))  // Sonarr's title, or TVDB's in your language
    return el("span", { className: "st ok" }, icon("check", "inl"), "Same title");
  if (!ours || !other || generic.test(ours) || generic.test(other)) return "";
  if (epTitlesAgree === false) return "";  // Sonarr's titles in another language than the service's: a translation, not another episode
  return el("span", { className: "st warn", textContent: "Other title", title: `In Sonarr: ${e.title}\nOn ${svc}: ${found[0].name}` });
}
function closeOneOff() {  // at once, not on the dialog's close event: that comes later, after a quick reopening
  if (!oneOff) return;
  oneOff = null;
  advHome.replaceWith($("#d-adv"));
  if (current) fillAdv(S.config.series[current.tvdbId], current.title);
  $("#oneoff-dialog").close();
}
$("#oneoff-cancel").onclick = closeOneOff;
$("#oneoff-x").onclick = closeOneOff;
$("#oneoff-dialog").addEventListener("click", (e) => {  // a click outside the window (on the backdrop) closes it
  const r = $("#oneoff-dialog").getBoundingClientRect();
  if (e.target === $("#oneoff-dialog") && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) closeOneOff();
});
$("#oneoff-go").onclick = async () => { const numbering = oneOff; closeOneOff(); await startDownload(numbering); };
$("#oneoff-dialog").addEventListener("close", () => { if (!$("#oneoff-dialog").open) closeOneOff(); });  // Escape; not a late one after reopening
$("#ep-go").onclick = () => startDownload();
async function startDownload(numbering = null) {
  const conf = S.config.series[current.tvdbId];
  if (!conf.service || !(conf.title || conf.programmes)) return toast("Pick a service and the series URL first, then save.", true);
  if (unsaved) return toast("Save your changes first: the download reads the saved settings.", true);
  let replace = false;
  const onDisk = Object.values(epSeasons).flat().filter((e) => picked.has(e.id) && e.hasFile).length;
  if (onDisk) {
    const choice = await askReplace(onDisk === picked.size
      ? `${onDisk > 1 ? `These ${onDisk} episodes are` : "This episode is"} already on disk`
      : onDisk > 1 ? `${onDisk} of these ${picked.size} episodes are already on disk` : `1 of these ${picked.size} episodes is already on disk`);
    if (choice === "cancel") return;
    replace = choice === "force";
  }
  if (!numbering) {  // episodes found by their title or absolute number where the series' numbering says otherwise: asked as found, not saved
    const byTitle = Object.values(epSeasons).flat().filter((e) => picked.has(e.id) && elsewhere(e)
      && epAvail[e.id].service !== serviceEpisode(seasonNumbering(conf, e.seasonNumber), e.seasonNumber, e.episodeNumber));
    if (byTitle.length) {
      numbering = structuredClone(Object.fromEntries(NUMBERING.filter((k) => conf[k] !== undefined).map((k) => [k, conf[k]])));
      numbering.episode_map = { ...(numbering.episode_map || {}),
        ...Object.fromEntries(byTitle.map((e) => [`S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`, epAvail[e.id].service])) };
      toast(`Under the service's own number: ${byTitle.map((e) => `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)} as ${epAvail[e.id].service}`).join(", ")}`);
    }
  }
  try {
    await api("/api/download", { method: "POST", body: JSON.stringify({ episodeIds: [...picked], replace, ...(numbering ? { numbering } : {}),
      ...(epSonarr ? { sonarr: savedSonarr(epSonarr) } : {}) }) });  // picked in another Sonarr's episodes: its ids, its ladder
    toast(`Downloading ${COUNT.episode(picked.size)}${epSonarr ? ` for ${epSonarr}` : ""}: follow it in Activity`);
    $("#ep-clear").click();
    const s = current;
    setTimeout(() => { if (s && current === s) refreshEpBusy(s); }, 1500);
  } catch (e) { toast(e.message, true); }
}
$("#backdrop").onclick = () => closeDrawer();
$("#d-back").onclick = () => closeDrawer();
function dismissEpisodeSubtitles(target) {
  const chip = $("#ep-list").querySelector('.ep-subs-chip[aria-expanded="true"]');
  if (!chip) return null;
  const detail = document.getElementById(chip.getAttribute("aria-controls"));
  if (target && (chip.contains(target) || detail.contains(target))) return null;
  setSubtitleExpanded(chip, detail, false);
  return chip;
}
// Dismiss before another chip opens or a drawer control redraws the list.
$("#drawer").addEventListener("click", (e) => dismissEpisodeSubtitles(e.target), true);
document.addEventListener("keydown", (e) => {  // a dialog's Escape closes it alone
  if (e.key !== "Escape" || document.querySelector("dialog[open]")) return;
  if (e.repeat) return;  // a held Escape: the press that closed the subtitles must not close the drawer too
  if ($("#drawer").classList.contains("open")) {
    e.preventDefault();  // "unsaved changes" opens in this keydown: left alone, the same Escape would cancel it
    const chip = dismissEpisodeSubtitles();
    if (chip?.getClientRects().length) { chip.focus(); return; }
  }
  closeDrawer();
});

/* Settings' shortcuts: straight to a card, opened if folded, the page's address left as it is. */
$(".ds-nav:not(.set-jumps)").onclick = (e) => {
  const a = e.target.closest("a[data-to]");
  if (!a) return;
  e.preventDefault();
  const card = $(`#${a.dataset.to}`);
  if (card.tagName === "DETAILS") card.open = true;
  dsPicked = a.dataset.to;  // lit at the click, and kept while the page glides there (the last card may not reach the top)
  dsLight();
  card.scrollIntoView({ behavior: SCROLL, block: "start" });
};
// the card in view lights its shortcut
let dsPicked = null;  // the shortcut clicked: lit until the person scrolls on their own
function dsLight() {  // the card in view: the last one whose top went under what is pinned
  if ($("#dt-settings").hidden) return;  // the episodes scrolling, or the drawer closed: nothing to light
  const nav = $(".ds-nav:not(.set-jumps)"), links = [...nav.querySelectorAll("a[data-to]")];
  const pinned = (box) => (getComputedStyle(box).position === "sticky" ? box.getBoundingClientRect().bottom : 0);  // a bar that scrolled away covers nothing
  const bar = Math.max(pinned($(".d-head")), pinned(nav)) + 24;
  let on = dsPicked || links[0]?.dataset.to;
  if (!dsPicked) for (const a of links) if ($(`#${a.dataset.to}`)?.getBoundingClientRect().top <= bar) on = a.dataset.to;
  links.forEach((a) => {
    const lit = a.dataset.to === on;
    if (lit && a.getAttribute("aria-current") !== "true") {  // a phone's bar scrolls sideways: its own scroll only, never the page's or the drawer's
      const at = a.getBoundingClientRect(), box = nav.getBoundingClientRect();
      nav.scrollLeft += at.left < box.left ? at.left - box.left : Math.max(0, at.right - box.right);
    }
    a.setAttribute("aria-current", String(lit));
  });
}
addEventListener("scroll", dsLight, { passive: true, capture: true });  // the drawer scrolls, or the page on a phone
// scrolled by hand (wheel, finger, keys): the card in view leads again
for (const type of ["wheel", "touchmove", "keydown"]) addEventListener(type, () => { if (dsPicked) { dsPicked = null; dsLight(); } }, { passive: true, capture: true });
new ResizeObserver(([e]) => document.documentElement.style.setProperty("--d-head", `${Math.round(e.target.getBoundingClientRect().height)}px`)).observe($(".d-head"));
