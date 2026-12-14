import asyncio
import importlib
import json
import shutil
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import responses
from aiohttp import web as aioweb
from aiohttp.test_utils import TestClient, TestServer

SONARR = "http://sonarr:8989"
SINCE = "2026-01-01T00:00:00+00:00"


def days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")


WEBHOOK = "https://discord.com/api/webhooks/1/token"  # Apprise reads a Discord webhook as is
SERVICES = [{"tag": "RTLP", "cli_params": [{"name": "movie", "kind": "option", "opts": ["--movie"], "is_flag": True}]},
            {"tag": "MLT", "cli_params": []}, {"tag": "CRAVE", "cli_params": []}, {"tag": "ATV", "cli_params": []}]


def load(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "defaults: {--quality: '1080', --noatmos: true}\n"
        "series:\n"
        f"  111: {{service: RTLP, title: https://rtl/show, since: '{SINCE}', options: {{--noatmos: false}}, service_options: {{--movie: true}}}}\n"
        f"notifications: {{urls: ['{WEBHOOK}']}}\n"
    )
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.setenv("SONARR_URL", SONARR)
    monkeypatch.setenv("SONARR_API_KEY", "k")
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("DOWNLOADS", str(tmp_path))  # the same folder for unshackle and Sonarr in tests
    import unshacklarr.sync
    module = importlib.reload(unshacklarr.sync)
    monkeypatch.setattr(module.UNSHACKLE, "services", lambda: SERVICES)
    monkeypatch.setattr(module.UNSHACKLE, "dl_config", lambda: {})
    monkeypatch.setattr(module.UNSHACKLE, "cdm_config", lambda: {})
    return module


def episode(tvdb, season, number, title="Show", aired=None):
    aired = aired or days_ago(2)  # recent enough for the automatic sync, late enough for a warning
    return {
        "id": season * 100 + number,
        "seriesId": 7,
        "seasonNumber": season,
        "episodeNumber": number,
        "airDateUtc": aired,
        "series": {"tvdbId": tvdb, "title": title, "qualityProfileId": 1},
    }


def fake_tools(calls, on_dl, mkv_titles):
    """Stand-in for unshackle serve (its /api/download payloads land in calls too), mkvmerge and mkvpropedit."""

    def run(cmd, **_):
        calls.append(cmd)
        if isinstance(cmd, dict):
            on_dl(Path(cmd["output_dir"]), cmd["wanted"][0])
            return []
        if cmd[:2] == ["mkvmerge", "-J"]:
            title = mkv_titles.get(Path(cmd[2]).name, "")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"title": title}}}))
        elif cmd[0] == "mkvmerge":
            Path(cmd[cmd.index("-o") + 1]).touch()
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    return run


def use_tools(monkeypatch, sync, run):
    monkeypatch.setattr(sync.subprocess, "run", run)
    monkeypatch.setattr(sync, "run_job", lambda payload, run_=None: run(payload))


def wanted(calls):
    return [c["wanted"][0] for c in calls if isinstance(c, dict)]


def sonarr_sees_folder(quality=3):
    """/manualimport lists the files Sonarr finds in the folder, as the real one does."""

    def callback(request):
        assert "seriesId" not in request.params  # with it, Sonarr would list the library instead
        folder = Path(request.params["folder"])
        q = quality[0] if isinstance(quality, list) else quality  # a list lets a test change it midway
        files = [
            {"path": str(f), "quality": {"quality": {"id": q, "name": f"Q{q}"}}, "languages": [{"id": 2}]}
            for f in folder.rglob("*.mkv")
        ]
        return 200, {}, json.dumps(files)

    responses.add_callback(responses.GET, f"{SONARR}/api/v3/manualimport", callback=callback)


def as_text(body) -> str:
    """A Discord card as text: "Kind: series episode", then its message and fields."""
    card = json.loads(body.decode() if isinstance(body, bytes) else body)["embeds"][0]
    return "\n".join([f"{card['author']['name']}: {card['title']}", card.get("description", ""),
                      *(f"{f['name']}: {f['value']}" for f in card.get("fields", []))])


def discord_messages():
    """What reached the Discord webhook, as text."""
    return [as_text(c.request.body) for c in responses.calls if c.request.url.split("?")[0] == WEBHOOK]


def sonarr_imports(status="completed", has_file=True, before=None):
    """Sonarr takes the ManualImport as command 1, runs it, and the episode then has file 900; before it,
    the episode is as `before` says (no file by default)."""
    responses.post(f"{SONARR}/api/v3/command", json={"id": 1})
    responses.get(f"{SONARR}/api/v3/command/1", json={"id": 1, "status": status, "message": "Import failed: disk full" if status != "completed" else "Completed"})

    def episode_now(request):
        imported = any(c.request.method == "POST" and c.request.url == f"{SONARR}/api/v3/command" for c in responses.calls)
        state = {"hasFile": has_file, "episodeFileId": 900 if has_file else 0} if imported else (before or {"hasFile": False, "episodeFileId": 0})
        return 200, {}, json.dumps(state)
    responses.add_callback(responses.GET, re.compile(re.escape(SONARR) + r"/api/v3/episode/\d+$"), callback=episode_now)


def commands():
    return [json.loads(c.request.body) for c in responses.calls if c.request.url == f"{SONARR}/api/v3/command"]


@responses.activate
def test_downloads_mapped_episodes_and_imports_them_by_id(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    records = [episode(111, 2, 5), episode(111, 2, 6), episode(999, 1, 1)]  # 999 is not mapped
    responses.get(f"{SONARR}/api/v3/calendar", json=records)
    sonarr_imports()
    responses.post(re.compile(re.escape(WEBHOOK)))
    sonarr_sees_folder()

    def dl(out, wanted):
        out.mkdir()
        if wanted == "S02E05":  # only E05 is on the service yet
            (out / "Service.Name.S02E05.Pilot.mkv").touch()

    calls = []
    use_tools(monkeypatch, sync, fake_tools(calls, dl, {}))

    assert sync.main() == 0
    assert wanted(calls) == ["S02E05", "S02E06"]
    # defaults, overridden per series, and the service's own option, typed as the API wants them
    assert calls[0] == {"service_params": {"movie": True}, "quality": [1080], "service": "RTLP", "title_id": "https://rtl/show",
                        "wanted": ["S02E05"], "output_dir": str(tmp_path / "unshackle-111-S02E05")}
    assert not (tmp_path / "unshackle-111-S02E06").exists()  # retried next run

    folder = tmp_path / "unshackle-111-S02E05"
    assert [f.name for f in folder.iterdir()] == ["Show.S02E05.Pilot.mkv"]  # named after Sonarr's series
    [imported] = commands()
    assert imported["name"] == "ManualImport"
    assert imported["files"] == [{
        "path": str(folder / "Show.S02E05.Pilot.mkv"), "seriesId": 7, "episodeIds": [205],
        "quality": {"quality": {"id": 3, "name": "Q3"}}, "languages": [{"id": 2}], "releaseGroup": None,
    }]

    discord = discord_messages()
    assert len(discord) == 2
    # S02E05's import goes on while S02E06 is looked for: either may be told first
    assert any("Downloaded: Show S02E05" in m for m in discord)
    assert any("Still unavailable: Show S02E06" in m for m in discord)  # aired two days ago

    calls.clear()
    responses.calls.reset()
    assert sync.main() == 0
    assert wanted(calls) == ["S02E06"]  # E05 waits for Sonarr
    assert not discord_messages()  # E06 already warned about


@responses.activate
def test_two_sonarr_episodes_in_one_service_episode_share_one_file(tmp_path, monkeypatch):
    """Paw Patrol S13 on Canal+: its S13E01 is Sonarr's S13E01 and S13E02, its S13E02 Sonarr's S13E03 and S13E04."""
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(f"series:\n  272472: {{service: MLT, title: https://canal/paw, since: '{SINCE}', "
                                          "episode_map: {S13E02: S13E01, S13E03: S13E02, S13E04: S13E02}}\n")
    records = [episode(272472, 13, n, title="Paw Patrol") for n in (1, 2, 3, 4)]
    responses.get(f"{SONARR}/api/v3/calendar", json=records)
    responses.get(f"{SONARR}/api/v3/episode", json=records)  # the series' episodes, to find who shares a number
    sonarr_imports()
    sonarr_sees_folder()

    def dl(out, wanted):
        out.mkdir()
        (out / f"Paw.Patrol.{wanted}.Galinetta.FRENCH-GROUP.mkv").touch()

    calls = []
    use_tools(monkeypatch, sync, fake_tools(calls, dl, {}))
    monkeypatch.setattr(sync, "better_than_library", lambda *_: (True, ""))  # the fake Sonarr gives every episode a file at the first import

    assert sync.main() == 0
    assert wanted(calls) == ["S13E01", "S13E02"]  # once each, not once per Sonarr episode
    imports = list(dict.fromkeys((tuple(c["files"][0]["episodeIds"]), Path(c["files"][0]["path"]).name) for c in commands()))
    assert [ids for ids, _ in imports] == [(1301, 1302), (1303, 1304)]  # one file for both episodes
    assert [name for _, name in imports] == [
        "Paw.Patrol.S13E01-E02.Galinetta.FRENCH-GROUP.mkv", "Paw.Patrol.S13E03-E04.Galinetta.FRENCH-GROUP.mkv"]


@responses.activate
def test_maps_the_season_joins_parts_and_renames_after_sonarr(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(f"series:\n  222: {{service: MLT, title: https://mlt/koh, since: '{SINCE}', season_map: {{34: 29}}}}\n")
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(222, 34, 5, title="Koh-Lanta")])
    sonarr_imports()
    sonarr_sees_folder()

    def dl(out, wanted):  # Molotov ships S29E05 in two parts, under another show name
        (out / "Koh").mkdir(parents=True)
        (out / "Koh" / "Koh-Lanta.All.stars.S29E05.Part.2.Emission.FRENCH-GROUP.mkv").touch()
        (out / "Koh" / "Koh-Lanta.All.stars.S29E05.Part.1.All.Stars.FRENCH-GROUP.mkv").touch()

    calls = []
    titles = {"Koh-Lanta.All.stars.S29E05.All.Stars.FRENCH-GROUP.mkv": "Koh-Lanta : All stars S29E05.1 All Stars"}
    use_tools(monkeypatch, sync, fake_tools(calls, dl, titles))

    assert sync.main() == 0
    assert calls[0]["wanted"] == ["S29E05"]
    folder = tmp_path / "unshackle-222-S34E05" / "Koh"
    assert calls[1] == [
        "mkvmerge", "-q", "-o", str(folder / "Koh-Lanta.All.stars.S29E05.All.Stars.FRENCH-GROUP.mkv"),
        str(folder / "Koh-Lanta.All.stars.S29E05.Part.1.All.Stars.FRENCH-GROUP.mkv"),
        "+", str(folder / "Koh-Lanta.All.stars.S29E05.Part.2.Emission.FRENCH-GROUP.mkv"),
    ]
    final = folder / "Koh-Lanta.S34E05.FRENCH-GROUP.mkv"  # the parts' names are dropped
    assert list(folder.iterdir()) == [final]
    assert calls[-1] == ["mkvpropedit", "-q", str(final), "--edit", "info", "--set", "title=Koh-Lanta S34E05"]
    assert commands()[0]["files"][0]["episodeIds"] == [3405]


@responses.activate
def test_only_episodes_sent_to_the_same_number_go_together(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/episode", json=[episode(1, 13, n) for n in (1, 2, 3)])
    show = {"episode_map": {"S13E02": "S13E01", "S34E06": "S29E05.2"}}
    ids = lambda s, n: [e["id"] for e in sync.same_service_episode(show, episode(1, s, n))]
    assert ids(13, 1) == ids(13, 2) == [1301, 1302]  # E01 by its own number, E02 by the table
    assert ids(13, 3) == [1303]
    assert ids(34, 6) == [3406]  # a part is not the whole episode
    assert len(responses.calls) == 2  # Sonarr asked only when two share a number
    responses.replace(responses.GET, f"{SONARR}/api/v3/episode", json=[episode(1, 13, n) for n in (6, 9, 10)])
    show = {"episode_map": {"S13E09": "S13E06", "S13E10": "S13E06"}}  # a download's own numbering, Paw Patrol on Canal+
    assert ids(13, 9) == [1309, 1310]  # Sonarr's E06, the service's E06 by its number alone, is not one of them


@responses.activate
def test_an_import_by_hand_of_one_file_for_two_episodes_gives_it_to_both(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "unshackle-272472-S13E01"
    out.mkdir()
    (out / "Paw.Patrol.S13E01-E02.Galinetta.FRENCH-GROUP.mkv").touch()
    responses.get(f"{SONARR}/api/v3/series", json=[{"id": 7, "title": "Paw Patrol", "tvdbId": 272472}])
    responses.get(f"{SONARR}/api/v3/episode", json=[{**episode(272472, 13, n), "series": None} for n in (1, 2, 3)])
    sonarr_imports()
    sonarr_sees_folder()
    sync.import_into_sonarr(out, "", 272472, 13, 1)
    assert commands()[0]["files"][0]["episodeIds"] == [1301, 1302]


def test_service_episode_numbering(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    show = {"season_map": {34: 29}, "episode_offset": -1, "episode_map": {"S34E06": "S29E05.2"}}
    assert sync.service_episode(show, 34, 6) == "S29E05.2"  # the table wins, part included
    assert sync.service_episode(show, 34, 3) == "S29E02"  # season map and offset combine
    assert sync.service_episode(show, 1, 0) is None  # nothing before the first episode
    assert sync.service_episode({}, 2, 5) == "S02E05"


def split_episode(folder, names):
    folder.mkdir(parents=True)
    for part, name in enumerate(names, 1):
        (folder / f"Show.S01E05.Part.{part}.{name}.FRENCH-GROUP.mkv").touch()


def test_joining_off_keeps_the_parts_and_says_why(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    split_episode(tmp_path / "ep", ["One", "Two"])
    use_tools(monkeypatch, sync, fake_tools([], None, {}))
    try:
        sync.finalize(tmp_path / "ep", "S01E05", "Show", join_parts=False)
        raise AssertionError("expected a RuntimeError")
    except RuntimeError as e:
        assert "joining is off" in str(e)
    assert len(list((tmp_path / "ep").iterdir())) == 2  # nothing joined, nothing lost


def test_episode_name_modes(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    titles = {
        "Show.S01E05.One.FRENCH-GROUP.mkv": "Show S01E05.1 One",
        "Show.S01E05.Pilot.FRENCH-GROUP.mkv": "Show S01E05 Pilot",
    }
    use_tools(monkeypatch, sync, fake_tools([], None, titles))

    split_episode(tmp_path / "keep", ["One", "Two"])
    sync.finalize(tmp_path / "keep", "S01E05", "Show", episode_name="keep")
    assert [f.name for f in (tmp_path / "keep").iterdir()] == ["Show.S01E05.One.FRENCH-GROUP.mkv"]

    (tmp_path / "always").mkdir()
    (tmp_path / "always" / "Show.S01E05.Pilot.FRENCH-GROUP.mkv").touch()
    sync.finalize(tmp_path / "always", "S01E05", "Show", episode_name="always")
    assert [f.name for f in (tmp_path / "always").iterdir()] == ["Show.S01E05.FRENCH-GROUP.mkv"]

    (tmp_path / "joined").mkdir()
    (tmp_path / "joined" / "Show.S01E05.Pilot.FRENCH-GROUP.mkv").touch()
    sync.finalize(tmp_path / "joined", "S01E05", "Show")  # a single file keeps its name by default
    assert [f.name for f in (tmp_path / "joined").iterdir()] == ["Show.S01E05.Pilot.FRENCH-GROUP.mkv"]


@responses.activate
def test_automatic_sync_takes_new_episodes_only(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    records = [
        episode(111, 1, 1, aired="2020-05-01T20:00:00Z"),  # before the series got its service
        episode(111, 2, 1, aired=days_ago(20)),  # after it, but given up on
        episode(111, 2, 9),  # new: the only one to try
    ]
    responses.get(f"{SONARR}/api/v3/calendar", json=records)
    responses.get(f"{SONARR}/api/v3/episode", json=[records[0]])
    calls = []
    use_tools(monkeypatch, sync, fake_tools(calls, lambda out, wanted: out.mkdir(), {}))

    assert sync.main() == 0
    assert wanted(calls) == ["S02E09"]

    calls.clear()
    assert sync.main([101]) == 0  # picked by hand: taken, however old
    assert wanted(calls) == ["S01E01"]


def test_release_slot(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    slot = lambda time, aired, day=0: sync.release_slot({"release_time": time, "release_day": day}, {"airDateUtc": aired}).isoformat()
    # Koh-Lanta airs 21:15 in Paris, on Molotov at 23:30 the same evening
    assert slot("23:30", "2026-09-29T19:15:00Z") == "2026-09-29T23:30:00+02:00"
    # Scrubs airs 02:00 in Paris (US evening before): 09:00 that morning, not the day before
    assert slot("09:00", "2026-10-01T00:00:00Z") == "2026-10-01T09:00:00+02:00"
    # Brothers: TVDB says 06:00, Apple publishes at 03:00: the same morning
    assert slot("03:00", "2026-09-30T04:00:00Z") == "2026-09-30T03:00:00+02:00"
    assert slot("03:00", "2026-09-30T04:00:00Z", day=1) == "2026-10-01T03:00:00+02:00"
    # Has Fallen airs Monday 21:00 in Paris: 00:01 on its day is Monday 00:01, the day after Tuesday 00:01
    assert slot("00:01", "2026-09-28T19:00:00Z") == "2026-09-28T00:01:00+02:00"
    assert slot("00:01", "2026-09-28T19:00:00Z", day=1) == "2026-09-29T00:01:00+02:00"
    # Cyberpunk airs 22:00, on Netflix at 09:01 the day after
    assert slot("09:01", "2026-10-20T20:00:00Z", day=1) == "2026-10-21T09:01:00+02:00"
    assert sync.release_slot({}, {"airDateUtc": "2026-09-30T04:00:00Z"}) is None
    # A platform ahead of the channel: three days before it airs, at 03:00; without a time, from midnight
    assert slot("03:00", "2026-10-03T19:00:00Z", day=-3) == "2026-09-30T03:00:00+02:00"
    assert sync.release_slot({"release_day": -3}, {"airDateUtc": "2026-10-03T19:00:00Z"}).isoformat() == "2026-09-30T00:00:00+02:00"
    assert sync.release_slot({"release_day": 1}, {"airDateUtc": "2026-10-03T19:00:00Z"}) is None  # the day after needs a time
    assert sync.release_day({"release_day": -40}) == -sync.EARLY_DAYS_MAX
    # No release time but a broadcast schedule: its time (La Comtesse de Monte-Cristo, 21:25 on Auvio)
    broadcast = {"broadcast": {"start": "2026-11-03", "time": "21:25"}}
    assert sync.release_slot(broadcast, {"airDateUtc": "2026-11-03T20:25:00Z"}).isoformat() == "2026-11-03T21:25:00+01:00"
    assert sync.release_slot({**broadcast, "release_time": "22:00"}, {"airDateUtc": "2026-11-03T20:25:00Z"}).isoformat() == "2026-11-03T22:00:00+01:00"
    # No gap of its own: its broadcast's, for the second episode of an evening
    eps = [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2026-11-03T20:25:00Z"},
           {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "airDateUtc": "2026-11-03T20:25:00Z"}]
    monkeypatch.setattr(sync, "series_episodes", lambda _: eps)
    second = {**eps[1], "seriesId": 9}
    assert sync.release_slot({"release_time": "21:25", "broadcast": {"gap": 43}}, second).isoformat() == "2026-11-03T22:08:00+01:00"
    assert sync.release_slot({"release_time": "21:25", "release_gap": 10, "broadcast": {"gap": 43}}, second).isoformat() == "2026-11-03T21:35:00+01:00"


def test_an_episode_out_before_it_airs_joins_the_automatic_sync(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
    ep = lambda i, tvdb, aired, **kw: {"id": i, "airDateUtc": aired, "hasFile": False, "monitored": True, "series": {"tvdbId": tvdb}, **kw}
    calendar = [ep(1, 7, "2026-10-02T19:00:00Z"),  # its service has it three days ahead: out since the 29th
                ep(2, 7, "2026-10-05T19:00:00Z"),  # out on the 2nd: not yet
                ep(3, 7, "2026-10-01T19:00:00Z", hasFile=True),  # already on disk
                ep(4, 8, "2026-10-01T19:00:00Z")]  # a series released the day it airs: Sonarr's wanted list has it then
    asked = {}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **q: asked.update(q) or calendar)
    config = {"series": {7: {"service": "DSNP", "release_day": -3}, 8: {"service": "DSNP"}}}
    assert [e["id"] for e in sync.early_episodes(config, now)] == [1]
    assert asked["end"].startswith("2026-10-04")  # three days ahead, and one more
    assert sync.early_episodes({"series": {8: {"service": "DSNP"}}}, now) == []  # none ahead: Sonarr isn't even asked


def test_one_download_per_episode_at_a_time(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "unshackle-1-S01E01"
    with sync.episode_lock(out) as first:
        with sync.episode_lock(out) as second:
            assert (first, second) == (True, False)
    with sync.episode_lock(out) as again:
        assert again  # released once the first run is done


@responses.activate
def test_a_library_file_is_only_replaced_by_a_better_one(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = {**episode(111, 2, 5), "hasFile": True, "episodeFileId": 77}
    responses.get(f"{SONARR}/api/v3/episode", json=[ep])
    responses.get(f"{SONARR}/api/v3/episodefile/77", json={"quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}}})
    # Profile, lowest first: HDTV-720p, then a WEB 1080p group, then WEBDL-2160p
    responses.get(f"{SONARR}/api/v3/qualityprofile/1", json={"items": [
        {"quality": {"id": 4}}, {"items": [{"quality": {"id": 3}}, {"quality": {"id": 15}}]}, {"quality": {"id": 18}},
    ]})
    sonarr_imports(before={"hasFile": True, "episodeFileId": 77})
    responses.post(re.compile(re.escape(WEBHOOK)))

    def dl(out, wanted):
        out.mkdir()
        (out / "Show.S02E05.mkv").touch()

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    folder = tmp_path / "unshackle-111-S02E05"

    quality = [15]
    sonarr_sees_folder(quality)  # WEBRip-1080p: same group as the library's file
    assert sync.main([205]) == 0  # not a failure: the library keeps its file
    assert not commands()
    [warning] = discord_messages()
    assert "Kept the existing file: Show S02E05" in warning
    assert (folder / "Show.S02E05.mkv").exists()  # waits in the downloads folder

    folder.rename(tmp_path / "gone")
    assert sync.main([205], replace=True) == 0  # asked for: replaced anyway
    assert [c["name"] for c in commands()] == ["ManualImport"]

    (tmp_path / "unshackle-111-S02E05").rename(tmp_path / "gone2")
    responses.calls.reset()
    quality[0] = 18  # 2160p beats the library's 1080p
    assert sync.main([205]) == 0
    assert [c["name"] for c in commands()] == ["ManualImport"]


def test_options_stack_defaults_then_service_then_series(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = {
        "defaults": {"--quality": "1080", "--proxy": "fr"},
        "service_defaults": {"CRAVE": {"options": {"--proxy": "ca"}, "service_options": {"--movie": True}}},
    }
    show = {"service": "CRAVE", "title": "https://crave.ca/x", "options": {"--quality": "2160"}}
    cmd = sync.unshackle_command(show, config, "S01E02", tmp_path / "out")
    assert cmd[cmd.index("S01E02") + 1 :] == ["--quality", "2160", "--proxy", "ca", "CRAVE", "--movie", "https://crave.ca/x"]
    payload = sync.download_request(show, config, "S01E02", tmp_path / "out")
    assert (payload["quality"], payload["proxy"], payload["service_params"]) == ([2160], "ca", {"movie": True})
    other = sync.download_request({**show, "service": "ATV"}, config, "S01E02", tmp_path / "out")
    assert other["proxy"] == "fr" and "service_params" not in other  # another service only gets the defaults


def test_each_side_sees_the_downloads_folder_at_its_own_path(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sync.apply_settings({**sync.load_settings(), "unshackle_downloads": "/downloads", "sonarr_downloads": "D:\\Sonarr\\in"})
    out = sync.episode_folder(episode(111, 1, 2))
    assert out == tmp_path / "unshackle-111-S01E02"
    assert sync.seen_by("unshackle_downloads", out) == "/downloads/unshackle-111-S01E02"
    assert sync.seen_by("sonarr_downloads", out) == "D:\\Sonarr\\in/unshackle-111-S01E02"


def test_a_job_is_followed_to_its_end(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    states = iter([{"status": "queued"}, {"status": "downloading", "progress": 50.0, "completed_tracks": 1, "total_tracks": 2},
                   {"status": "completed", "output_files": ["/downloads/x.mkv"]}])
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: "job1")
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: next(states))
    assert sync.run_job({}, poll=0) == ["/downloads/x.mkv"]

    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: {"status": "failed", "error_message": "No such title"})
    try:
        sync.run_job({}, poll=0)
        raise AssertionError("expected JobFailed")
    except sync.JobFailed as e:
        assert "No such title" in str(e)


@responses.activate
def test_history_has_the_download_and_the_episode_not_out_yet(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    records = [episode(111, 2, 5), episode(111, 2, 6)]
    responses.get(f"{SONARR}/api/v3/calendar", json=records)
    sonarr_imports()
    responses.post(re.compile(re.escape(WEBHOOK)))
    sonarr_sees_folder()

    def dl(out, wanted):
        out.mkdir()
        if wanted == "S02E05":
            (out / "Show.S02E05.mkv").touch()

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    assert sync.main() == 0
    cards = sorted((json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")), key=lambda c: c["sxxeyy"])
    assert [(c["sxxeyy"], c["kind"], c["outcome"]) for c in cards] == [("S02E05", "auto", "downloaded"), ("S02E06", "auto", "unavailable")]
    assert b"downloaded and imported by Sonarr" in (tmp_path / "runs" / f"{cards[0]['id']}.log").read_bytes()
    assert not sync.EpisodeRun.active  # none left running


def test_settings_come_from_the_config_then_the_environment(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)  # SONARR_URL and TZ come from the environment here
    assert (sync.SONARR, str(sync.LOCAL)) == (SONARR, "Europe/Paris")
    settings = sync.load_settings({"settings": {"sonarr_url": "http://other:8989/", "timezone": "", "auto_days": 3}})
    sync.apply_settings(settings)
    assert sync.SONARR == "http://other:8989"  # the config wins over the environment
    assert str(sync.LOCAL) == "Europe/Paris"  # an empty setting leaves the environment's
    assert sync.AUTO_DAYS == 3 and settings["sync_every_hours"] == 2  # and a missing one, the default


def test_unshackle_yaml_dl_section_comes_first_as_on_the_command_line(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "dl_config", lambda: {
        "best": True, "best_available": True, "sub_format": "srt", "workers": 16, "lang": None,
        "s_lang": ["fr", "en"], "quality": 720, "CRAVE": {"workers": 4}, "EXAMPLE": {"bitrate": "CBR"},
    })
    show = {"service": "CRAVE", "title": "https://crave.ca/x", "options": {"--quality": "1080"}}
    payload = sync.download_request(show, {}, "S01E02", tmp_path / "out")
    assert payload["best_available"] is True and payload["sub_format"] == "srt"
    assert payload["s_lang"] == ["fr", "en"]
    assert payload["workers"] == 4  # the service's own dl: values win over the general ones
    assert payload["quality"] == [1080]  # and Unshacklarr's options over both
    assert "best" not in payload and "lang" not in payload and "bitrate" not in payload


def test_a_failure_is_notified_by_its_cause_and_paths_as_sonarr_sees_them(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    job = {  # as serve reported a missing subtitle language
        "status": "failed",
        "error_message": "Worker exited with code 1: Download failed with exit code 1",
        "worker_stderr": "Download exited with code 1\nStdout: \n  ── Series: Koh-Lanta ──\n\nStderr: en not found in tracks\n\n"
                         "Worker failed with error: Download failed with exit code 1",
    }
    assert sync.job_cause(job) == "en not found in tracks"
    assert sync.job_cause({"status": "failed", "error_message": "Worker exited with code 1: series/1 failed: 404"}) == "series/1 failed: 404"

    sync.apply_settings({**sync.load_settings(), "sonarr_downloads": "/Syno/0.Temp"})
    records = [episode(111, 2, 5)]
    responses_add = responses.RequestsMock()
    with responses_add as r:
        r.get(f"{SONARR}/api/v3/calendar", json=records)
        r.post(re.compile(re.escape(WEBHOOK)))

        def fail(payload, run_=None):
            raise sync.JobFailed("all of it", "failed", sync.job_cause(job))

        monkeypatch.setattr(sync, "run_job", fail)
        assert sync.main() == 1
        [message] = [as_text(c.request.body) for c in r.calls if c.request.url.split("?")[0] == WEBHOOK]
    assert "en not found in tracks" in message and "Service: RTLP" in message and "Stdout" not in message
    assert sync.seen_by("sonarr_downloads", sync.episode_folder(records[0])) == "/Syno/0.Temp/unshackle-111-S02E05"


def test_a_run_keeps_every_track_it_saw_and_its_parts(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep, show = episode(111, 2, 5), {"service": "RTLP"}
    run = sync.EpisodeRun(ep, show, "manual", "S02E05")
    t = lambda label, p: {"label": label, "progress": p}
    states = iter([
        {"status": "queued"},
        {"status": "downloading", "current_title": "Show S02E05.1", "progress": 20, "track_progress": [t("video 1080p", 30), t("audio fr 2.0", 50)]},
        {"status": "downloading", "current_title": "Show S02E05.1", "progress": 40, "track_progress": [t("video 1080p", 60)]},
        {"status": "downloading", "current_title": "Show S02E05.2", "progress": 70, "track_progress": [t("video 1080p", 10)]},
        {"status": "completed", "output_files": []},
    ])
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: "job1")
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: next(states))
    sync.run_job({}, run, poll=0)
    card = json.loads((tmp_path / "runs" / f"{run.id}.json").read_text())
    assert card["step"] == "downloading" and card["job_id"] == "job1" and card["episodeId"] == 205
    assert [{k: t[k] for k in ("label", "progress")} for t in card["tracks"]] == [
        {"label": "Part 1 · video 1080p", "progress": 100.0},  # gone from serve's list: done
        {"label": "Part 1 · audio fr 2.0", "progress": 100.0},
        {"label": "Part 2 · video 1080p", "progress": 100.0},  # the job completed: every track is done
    ]
    assert all(isinstance(t.get("took"), int) for t in card["tracks"])  # each done track: how long it took
    run.finish("failed", "en not found in tracks")
    card = json.loads((tmp_path / "runs" / f"{run.id}.json").read_text())
    assert (card["outcome"], card["cause"]) == ("failed", "en not found in tracks")


def test_two_tracks_named_alike_stay_two(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RTLP"}, "manual", "S02E05")
    t = lambda i, p: {"index": i, "label": "subtitle fr", "progress": p}
    states = iter([{"status": "downloading", "progress": 20, "track_progress": [t(2, 30), t(3, 50)]},
                   {"status": "completed", "output_files": []}])
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: "job1")
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: next(states))
    sync.run_job({}, run, poll=0)
    card = json.loads((tmp_path / "runs" / f"{run.id}.json").read_text())
    assert [t["label"] for t in card["tracks"]] == ["subtitle fr", "subtitle fr"]


def test_the_output_has_debug_only_in_debug_mode(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RMCP"}, "manual", "S02E05")
    states = iter([{"status": "downloading"}, {"status": "completed", "output_files": ["/downloads/x/Show.S02E05.mkv"]}])
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: "job1")
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: next(states))
    sync.trace("a debug line", debug=True)
    sync.run_job({}, run, poll=0)
    log = (tmp_path / "runs" / f"{run.id}.log").read_text()
    assert "job job1" in log and "made 1 file: Show.S02E05.mkv" in log and "a debug line" not in log
    monkeypatch.setattr(sync, "DEBUG", True)
    sync.trace("a debug line", debug=True)
    run.finish("downloaded")
    sync.trace("after the end")  # no attempt going on: nowhere to write
    log = (tmp_path / "runs" / f"{run.id}.log").read_text()
    assert "debug · a debug line" in log and "after the end" not in log


def test_episodes_picked_together_show_as_queued_until_their_turn(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    seen = []
    def download(payload, run=None):
        seen.append((run.card["sxxeyy"], sorted(c["sxxeyy"] for c in sync.waiting.values())))
        raise sync.UnshackleError("no such title")
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5), episode(111, 2, 6)], manual=True, kind="manual")
    assert seen == [("S02E05", ["S02E06"]), ("S02E06", [])]  # the second waits, visibly, then its turn comes
    assert sync.waiting == {}


def test_a_download_with_its_own_numbering_leaves_the_series_as_it_is(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    asked = []
    def download(payload, run=None):
        asked.append(payload["wanted"])
        raise sync.UnshackleError("no such title")
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    config = sync.read_file()
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual", numbering={"episode_map": {"S02E05": "S09E01.2"}})
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == [["S09E01.2"], ["S02E05"]]  # this download's numbering, then the series' own again
    assert "episode_map" not in sync.read_file()["series"][111]
    cards = [json.loads(f.read_text()) for f in sorted(sync.RUNS_DIR.glob("*.json"))]  # oldest first
    assert [c.get("numbering") for c in cards] == [{"episode_map": {"S02E05": "S09E01.2"}}, None]  # kept for a retry


def test_a_download_with_its_own_proxy_uses_it_queued_episodes_too_and_leaves_the_series_proxy(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    asked, queued = [], []
    def download(payload, run=None):
        asked.append((payload["wanted"][0], payload.get("proxy"), payload.get("no_proxy")))
        queued.extend(c.get("proxy_override") for c in sync.waiting.values())
        raise sync.UnshackleError("no such title")
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    config = sync.read_file()
    config["series"][111]["options"] = {**(config["series"][111].get("options") or {}), "--proxy": "us", "--no-proxy": True}
    sync.sync(config, {}, [episode(111, 2, 5), episode(111, 2, 6)], manual=True, kind="manual", proxy="nordvpn:fr")
    sync.sync(config, {}, [episode(111, 2, 7)], manual=True, kind="manual")
    # both episodes of the request (the second queued, started later) go through nordvpn:fr, "no proxy" set aside
    assert asked[:2] == [("S02E05", "nordvpn:fr", None), ("S02E06", "nordvpn:fr", None)]
    assert queued == ["nordvpn:fr"]  # the queued card keeps it, for a cancel then queue again
    assert asked[2] == ("S02E07", "us", True)  # the next download: the series' own options again
    assert config["series"][111]["options"]["--proxy"] == "us"  # the setup is never changed


def test_the_next_download_starts_while_the_one_before_is_imported(tmp_path, monkeypatch):
    import threading, time
    import time
    from pathlib import Path
    sync = load(tmp_path, monkeypatch)
    events, importing, go_on = [], threading.Event(), threading.Event()

    def download(payload, run=None):
        events.append(("download", payload["wanted"][0]))
        out = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / f"Show.{payload['wanted'][0]}.mkv").write_bytes(b"x")

    def import_episode(ep, out, replace=False):
        events.append(("import", ep["episodeNumber"]))
        if ep["episodeNumber"] == 5:
            importing.set()
            assert go_on.wait(5)  # a slow import in Sonarr
        for f in out.rglob("*.mkv"):
            f.unlink()

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "finalize", lambda *a, **k: 1)
    monkeypatch.setattr(sync, "check_audio", lambda *a: None)
    monkeypatch.setattr(sync, "import_episode", import_episode)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    batch = threading.Thread(target=sync.sync, args=(sync.read_file(), {}, [episode(111, 2, 5), episode(111, 2, 6)]),
                             kwargs={"manual": True, "kind": "manual"})
    batch.start()
    assert importing.wait(5)
    deadline = time.time() + 5
    while ("download", "S02E06") not in events and time.time() < deadline:
        time.sleep(0.01)
    assert ("download", "S02E06") in events  # while S02E05 is still in Sonarr's import
    go_on.set()
    batch.join(5)
    assert events.index(("import", 5)) < events.index(("import", 6))  # finished in the order they came
    cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert sorted(c["outcome"] for c in cards) == ["downloaded", "downloaded"] and len({c["batch"] for c in cards}) == 1


def test_a_job_can_lose_a_queued_episode_or_stop(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    started = []

    def download(payload, run=None):
        started.append(payload["wanted"][0])
        if payload["wanted"][0] == "S02E05":
            sync.waiting.pop(206, None)
            sync.unqueued.add(206)  # S02E06 taken out of the queue from Activity
        if payload["wanted"][0] == "S02E07":  # then the whole job stopped: its queued ones cancelled
            for i, card in list(sync.waiting.items()):
                if card.get("batch") == run.card["batch"]:
                    sync.waiting.pop(i)
                    sync.unqueued.add(i)
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, n) for n in (5, 6, 7, 8)], manual=True, kind="manual")
    assert started == ["S02E05", "S02E07"]  # S02E06 skipped, S02E08 never started
    assert not sync.unqueued and not sync.waiting
    sync.cancel_queued({"id": "waiting-208", "series": "Show", "tvdbId": 111, "sxxeyy": "S02E08", "batch": "b", "waiting": True, "outcome": "running"})
    kept = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*S02E08.json")]
    assert [(c["outcome"], c["batch"], "waiting" in c, bool(c["ended"])) for c in kept] == [("cancelled", "b", False, True)]  # still in its job


def test_a_retry_started_beside_its_job_leaves_the_job_and_its_options(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    proxies = []

    def download(payload, run=None):
        sx = payload["wanted"][0]
        proxies.append((sx, payload["proxy"]))
        if sx == "S02E05":  # options set for the job, then a Retry that can't join it (it doesn't replace) runs beside it
            sync.job_options["B"] = {"options": {"--proxy": "us"}, "service_options": {}}
            sync.sync(sync.read_file(), {}, [episode(111, 1, 1)], manual=True, kind="retry", batch="B")
            assert sync.running_jobs["B"]["replace"] and sync.job_options["B"]  # still the job's, options kept
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx],
                                                                                  "output_dir": str(out), "proxy": show.get("options", {}).get("--proxy")})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, n) for n in (5, 6)], manual=True, replace=True, kind="manual", batch="B")
    assert proxies == [("S02E05", None), ("S01E01", "us"), ("S02E06", "us")]
    assert not sync.running_jobs and not sync.job_options


def test_a_cancelled_episode_queued_again_keeps_its_place_or_goes_last(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    started = []

    def download(payload, run=None):
        sx, batch = payload["wanted"][0], run.card["batch"]
        started.append(sx)
        if sx == "S02E05":  # S02E06 and S02E07 cancelled, then S02E06 queued again before its turn
            for i in (206, 207):
                sync.waiting.pop(i)
                sync.unqueued.add(i)
            assert sync.add_to_job(batch, episode(111, 2, 6), {"service": "RTLP"})
        if sx == "S02E08":  # S02E07, skipped by now, queued again: it goes last
            assert sync.add_to_job(batch, episode(111, 2, 7), {"service": "RTLP"}) and 207 in sync.waiting
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, n) for n in (5, 6, 7, 8)], manual=True, kind="manual")
    assert started == ["S02E05", "S02E06", "S02E08", "S02E07"]
    assert not sync.running_jobs and not sync.waiting and not sync.unqueued
    assert not sync.add_to_job("gone", episode(111, 2, 6), {"service": "RTLP"})  # a job over: it starts on its own instead


def test_in_a_job_an_episode_has_one_card_whatever_its_tries(tmp_path, monkeypatch):
    from unshacklarr import sync
    monkeypatch.setattr(sync, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(sync, "prune_runs", lambda: None)
    ep = {"seasonNumber": 25, "episodeNumber": 1, "series": {"tvdbId": 84095, "title": "FELA"}, "id": 9}
    other = sync.EpisodeRun(ep, {"service": "RMCP"}, "manual", "S25E01", "job-a")
    other.finish("stopped")
    first = sync.EpisodeRun(ep, {"service": "RMCP"}, "manual", "S25E01", "job-b")
    first.finish("failed", "timeout")
    again = sync.EpisodeRun(ep, {"service": "RMCP"}, "manual", "S25E01", "job-b")  # retried in its job
    again.finish("downloaded")
    cards = sorted((c["batch"], c["outcome"], c.get("attempts", 1)) for c in (json.loads(p.read_text()) for p in tmp_path.glob("*.json")))
    assert cards == [("job-a", "stopped", 1), ("job-b", "downloaded", 2)]  # job-a keeps its own card


def test_a_paused_job_ends_its_download_then_waits(tmp_path, monkeypatch):
    import threading, time
    import time
    sync = load(tmp_path, monkeypatch)
    started = []

    def download(payload, run=None):
        started.append(payload["wanted"][0])
        if len(started) == 1:
            sync.pause_job(run.card["batch"], True)
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    job = threading.Thread(target=sync.sync, args=(sync.read_file(), {}, [episode(111, 2, 5), episode(111, 2, 6)]), kwargs={"manual": True, "kind": "manual"})
    job.start()
    time.sleep(1.5)
    assert started == ["S02E05"] and sync.waiting[206]["paused"]  # paused: S02E06 waits
    sync.pause_job(next(iter(sync.running_jobs)), False)
    job.join(5)
    assert started == ["S02E05", "S02E06"] and not sync.paused_jobs


def test_a_discord_card_has_colour_fields_and_poster():
    from unshacklarr import sync
    card = sync.discord_payload("success", "Downloaded: Show S02E05", "Imported by Sonarr.",
                                {"service": "RMCP", "size": "1.4 GB", "took": "38 s", "poster": "https://img/p.jpg"})["embeds"][0]
    assert (card["author"]["name"], card["title"], card["color"]) == ("Downloaded", "Show S02E05", 0x3FB97A)
    assert [(f["name"], f["value"]) for f in card["fields"]] == [("Service", "RMCP"), ("Size", "1.4 GB"), ("Took", "38 s")]
    assert card["thumbnail"]["url"] == "https://img/p.jpg"
    assert "fields" not in sync.discord_payload("error", "Unshacklarr sync stopped", "boom")["embeds"][0]
    assert sync.DISCORD_WEBHOOK.match("discord://1234/abc-DEF") and not sync.DISCORD_WEBHOOK.match("tgram://bot/chat")


def test_finalize_reports_joining_then_renaming(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    use_tools(monkeypatch, sync, fake_tools([], None, {}))
    steps = []
    split_episode(tmp_path / "two", ["One", "Two"])
    assert sync.finalize(tmp_path / "two", "S01E05", "Show", on_step=lambda st, n: steps.append((st, n))) == 2
    (tmp_path / "one").mkdir()
    (tmp_path / "one" / "Show.S01E05.Pilot.mkv").touch()
    assert sync.finalize(tmp_path / "one", "S01E05", "Show", on_step=lambda st, n: steps.append((st, n))) == 1
    assert steps == [("joining", 2), ("renaming", 2), ("renaming", 1)]  # one file: nothing to join


def test_parts_whose_sps_differs_in_its_vui_only_are_joined(tmp_path, monkeypatch):
    # Koh-Lanta on TF1+: same codec, size, frame rate, profile and level, the SPS's colour/timing part differs
    sync = load(tmp_path, monkeypatch)
    one = "01640028ffe1001e67640028acd940780227e5c05a808080db800000030080000019478c18cb01000668ebe08cb22c"
    two = "01640028ffe1001e67640028acd940780227e5c05a808080a0000003002000000651e30632c001000668ebe08cb22c"
    video = {"Part.1": one, "Part.2": two}
    doubt = ("Warning: The track number 0 from the file 'b.mkv' can probably not be appended correctly to the track "
             "number 0 from the file 'a.mkv': The codec's private data does not match. Both have the same length (47) "
             "but different content. Please make sure that the resulting file plays correctly the whole time.")

    def run(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            data = next((v for k, v in video.items() if k in cmd[2]), one)  # the joined file, once renamed
            props = {"codec_id": "V_MPEG4/ISO/AVC", "pixel_dimensions": "1920x1080", "default_duration": 40000000, "codec_private_data": data}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"tracks": [{"type": "video", "properties": props}]}))
        if cmd[0] == "mkvmerge":
            Path(cmd[cmd.index("-o") + 1]).touch()
            return subprocess.CompletedProcess(cmd, 1, stdout=doubt)
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(sync.subprocess, "run", run)
    split_episode(tmp_path / "ep", ["One", "Two"])
    assert sync.finalize(tmp_path / "ep", "S01E05", "Show") == 2
    [joined] = (tmp_path / "ep").iterdir()
    assert ".Part." not in joined.name
    video["Part.2"] = two.replace("01640028", "0164001f", 1)  # another level: refused, the parts kept
    split_episode(tmp_path / "ep2", ["One", "Two"])
    try:
        sync.finalize(tmp_path / "ep2", "S01E05", "Show")
        raise AssertionError("parts of another level were joined")
    except RuntimeError as e:
        assert "could not join" in str(e)
    assert len(list((tmp_path / "ep2").iterdir())) == 2


@responses.activate
def test_an_import_sonarr_did_not_do_is_an_import_left_to_do(tmp_path, monkeypatch):
    # Downloaded whole, only Sonarr's import failed: not a failed download, an import to do (by mj23au, #10)
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))
    sonarr_sees_folder()
    sonarr_imports(status="failed")

    def dl(out, wanted):
        out.mkdir()
        (out / "Show.S02E05.mkv").touch()

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    assert sync.main() == 0  # nothing failed to download
    [message] = discord_messages()
    assert "Import needed: Show S02E05" in message and "disk full" in message
    assert (tmp_path / "unshackle-111-S02E05" / "Show.S02E05.mkv").exists()  # kept, to import
    [card] = [json.loads(p.read_text()) for p in sync.RUNS_DIR.glob("*.json")]
    assert card["outcome"] == "import"


@responses.activate
def test_an_imported_episode_leaves_no_folder(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))
    sonarr_sees_folder()
    sonarr_imports()

    def dl(out, wanted):
        (out / "sub").mkdir(parents=True)
        (out / "sub" / "Show.S02E05.mkv").touch()

    def sonarr_moves(ep, out, replace=False):  # what the real import does: the file leaves the folder
        for f in out.rglob("*.mkv"):
            f.unlink()

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    monkeypatch.setattr(sync, "import_episode", sonarr_moves)
    assert sync.main() == 0
    assert not (tmp_path / "unshackle-111-S02E05").exists()


def test_a_network_hiccup_is_tried_again_a_real_failure_is_not(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    tries, waits = [], []

    def job(payload, run=None):
        tries.append(1)
        if len(tries) < 3:
            raise sync.JobFailed("x", "failed", "HTTPSConnectionPool: Read timed out.")
        return ["/downloads/x.mkv"]

    monkeypatch.setattr(sync, "run_job", job)
    assert sync.run_job_retrying({}, sleep=waits.append) == ["/downloads/x.mkv"]
    assert (len(tries), waits) == (3, [30, 120])

    tries.clear(); waits.clear()
    monkeypatch.setattr(sync, "run_job", lambda payload, run=None: tries.append(1) or (_ for _ in ()).throw(
        sync.JobFailed("x", "failed", "series/1 failed: 404 not found")))
    try:
        sync.run_job_retrying({}, sleep=waits.append)
        raise AssertionError("expected JobFailed")
    except sync.JobFailed:
        pass
    assert (len(tries), waits) == (1, [])  # a 404 stays a 404


@responses.activate
def test_a_login_failure_points_to_the_cookies(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def refused(payload, run=None):
        raise sync.JobFailed("x", "failed", "series/1 failed: 401 Unauthorized")

    monkeypatch.setattr(sync, "run_job", refused)
    assert sync.main() == 1
    [message] = discord_messages()
    assert "Login failed on RTLP: Show S02E05" in message and "Settings, Cookies" in message



@responses.activate
def test_video_files_refused_are_not_called_expired_cookies(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def refused(payload, run=None):
        raise sync.JobFailed("x", "failed", "download worker failed: HTTPError: 403 Client Error: FORBIDDEN for url: redacted.mp4")

    monkeypatch.setattr(sync, "run_job", refused)
    assert sync.main() == 1
    [message] = discord_messages()
    assert "refused the licence or the video files" in message and "CDM" in message and "try --no-proxy-download" in message and "Cookies" not in message

def test_a_download_without_the_first_language_asked_for_is_not_imported(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = {"defaults": {"--a-lang": "fr,orig,en"}}
    assert sync.wanted_audio({"service": "X"}, config) == "fr"
    assert sync.wanted_audio({"service": "X", "options": {"--a-lang": "orig,en"}}, config) == "en"
    assert sync.wanted_audio({"service": "X"}, {}) is None
    (tmp_path / "ep").mkdir()
    (tmp_path / "ep" / "Show.S01E01.mkv").touch()

    def mkvmerge(langs):
        def run(cmd, **_):
            tracks = [{"type": "video"}] + [{"type": "audio", "properties": {"language": l}} for l in langs]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"tracks": tracks}))
        return run

    monkeypatch.setattr(sync.subprocess, "run", mkvmerge(["fre", "eng"]))
    sync.check_audio(tmp_path / "ep", ["fr"])  # fre is French: fine
    monkeypatch.setattr(sync.subprocess, "run", mkvmerge(["eng"]))
    try:
        sync.check_audio(tmp_path / "ep", ["fr"])
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "No fr audio" in str(e) and "eng" in str(e)
    monkeypatch.setattr(sync.subprocess, "run", mkvmerge([]))
    sync.check_audio(tmp_path / "ep", ["fr"])  # no tags at all: nothing to go by, let Sonarr judge
    monkeypatch.setattr(sync.subprocess, "run", mkvmerge(["fre"]))
    sync.check_audio(tmp_path / "ep", [sync.wanted_audio({"service": "X", "options": {"--a-lang": "fr-CA"}}, {})])  # a region asked: the file's tag has none
    monkeypatch.setattr(sync.subprocess, "run", mkvmerge(["kor"]))
    sync.check_audio(tmp_path / "ep", ["ko"])  # the older three-letter tag of any language the page knows, not only French


def test_the_release_time_is_learnt_from_what_was_seen(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)  # Europe/Paris
    assert sync.suggest_release([]) is None
    seen = [  # aired 21:15 local; not out at 23:20, out at 23:31 / 23:34 / 23:33
        {"aired": "2026-09-01T19:15:00Z", "not_yet": "2026-09-01T21:20:00Z", "available": "2026-09-01T21:31:00Z"},
        {"aired": "2026-09-08T19:15:00Z", "not_yet": "2026-09-08T21:21:00Z", "available": "2026-09-08T21:34:00Z"},
        {"aired": "2026-09-15T19:15:00Z", "available": "2026-09-15T21:33:00Z"},
    ]
    assert sync.suggest_release(seen) == {"time": "23:25", "day": 0, "episodes": 3, "between": ["23:21", "23:31"]}
    next_day = [{"aired": "2026-09-01T02:00:00Z", "available": "2026-09-02T01:07:00Z"}]  # out at 03:07 the day after
    assert sync.suggest_release(next_day) == {"time": "03:05", "day": 1, "episodes": 1, "between": [None, "03:07"]}

    ep = episode(111, 2, 5, aired="2026-09-01T19:15:00Z")
    out = tmp_path / "unshackle-111-S02E05"
    sync.note_availability(ep, out, False, sync.parse_time("2026-09-01T21:20:00Z"))
    sync.note_availability(ep, out, True, sync.parse_time("2026-09-01T21:31:00Z"))
    sync.note_availability(ep, out, False, sync.parse_time("2026-09-02T08:00:00Z"))  # later tries change nothing
    entry = json.loads((tmp_path / "availability.json").read_text())["unshackle-111-S02E05"]
    assert (entry["not_yet"], entry["available"]) == ("2026-09-01T21:20:00+00:00", "2026-09-01T21:31:00+00:00")


def test_leftovers_are_listed_and_the_old_ones_cleaned(tmp_path, monkeypatch):
    import os
    sync = load(tmp_path, monkeypatch)
    for name, age_days in (("unshackle-111-S02E05", 20), ("unshackle-111-S02E06", 1)):
        (tmp_path / name).mkdir()
        f = tmp_path / name / "Show.mkv"
        f.write_bytes(b"x" * 10)
        os.utime(f, (time_now := __import__("time").time(), time_now - age_days * 86400))
    (tmp_path / "unshackle-111-S02E07").mkdir()  # empty: nothing waits
    (tmp_path / "someone-else").mkdir()
    assert [l["folder"] for l in sync.leftovers()] == ["unshackle-111-S02E05", "unshackle-111-S02E06"]
    assert sync.leftovers()[0]["sxxeyy"] == "S02E05" and sync.leftovers()[0]["size"] == 10
    assert sync.clean_leftovers() == ["unshackle-111-S02E05"]  # 14 days by default
    assert not (tmp_path / "unshackle-111-S02E05").exists() and (tmp_path / "unshackle-111-S02E06").exists()
    for bad in ("../x", "unshackle-1-S01E01/../../x", ""):
        try:
            sync.leftover_path(bad)
            raise AssertionError(bad)
        except RuntimeError:
            pass


def test_the_sync_waits_for_the_release_time():
    from datetime import datetime, timezone
    from unshacklarr import sync
    show = {"since": "2026-09-01T00:00:00+00:00", "release_time": "09:00", "release_day": 0}
    ep = {"airDateUtc": "2026-09-25T02:00:00Z"}  # 04:00 in Paris; the service publishes at 09:00
    slot = sync.release_slot(show, ep)
    assert not sync.wanted_automatically(show, ep, slot.astimezone(timezone.utc).replace(hour=slot.astimezone(timezone.utc).hour - 1))
    assert sync.wanted_automatically(show, ep, slot.astimezone(timezone.utc))
    assert sync.wanted_automatically({"since": show["since"]}, ep, datetime(2026, 9, 25, 3, tzinfo=timezone.utc))  # no release time: from airing


def test_checks_fold_into_the_next_attempt(tmp_path, monkeypatch):
    from unshacklarr import sync
    monkeypatch.setattr(sync, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(sync, "prune_runs", lambda: None)
    ep = {"seasonNumber": 13, "episodeNumber": 1, "series": {"tvdbId": 250487, "title": "AHS"}, "id": 7}
    for i in range(3):
        run = sync.EpisodeRun(ep, {"service": "DSNP"}, "burst")
        run.say(f"check {i}")
        run.finish("unavailable", "Not on DSNP yet")
    cards = sorted(tmp_path.glob("*.json"))
    assert len(cards) == 1  # one line in the history
    card = sync.json.loads(cards[0].read_text())
    assert card["checks"] == 3 and card["outcome"] == "unavailable" and card["first_check"] < card["started"]
    log = cards[0].with_suffix(".log").read_text()
    assert log.index("check 0") < log.index("check 1") < log.index("check 2")  # every check, oldest first
    run = sync.EpisodeRun(ep, {"service": "DSNP"}, "auto")
    run.finish("downloaded")
    card = sync.json.loads(sorted(tmp_path.glob("*.json"))[0].read_text())
    assert len(list(tmp_path.glob("*.json"))) == 1 and card["outcome"] == "downloaded" and card["checks"] == 4


def test_a_retry_takes_the_place_of_the_failed_attempts(tmp_path, monkeypatch):
    from unshacklarr import sync
    monkeypatch.setattr(sync, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(sync, "prune_runs", lambda: None)
    ep = {"seasonNumber": 25, "episodeNumber": 13, "series": {"tvdbId": 79315, "title": "FELA"}, "id": 9}
    for outcome in ("failed", "stopped"):
        run = sync.EpisodeRun(ep, {"service": "MLT"}, "manual")
        run.say(outcome)
        run.finish(outcome, "no title found")
    run = sync.EpisodeRun(ep, {"service": "MLT"}, "retry")
    run.say("third")
    run.finish("downloaded")
    cards = list(tmp_path.glob("*.json"))
    assert len(cards) == 1  # one line in the history, updated
    card = sync.json.loads(cards[0].read_text())
    assert card["outcome"] == "downloaded" and card["attempts"] == 3
    log = cards[0].with_suffix(".log").read_text()
    assert log.index("failed") < log.index("stopped") < log.index("third")
    other = sync.EpisodeRun(ep, {"service": "MLT"}, "manual")  # anything but a retry: a line of its own
    other.finish("failed")
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_a_click_on_an_episode_waiting_in_downloads_says_why_nothing_happens(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)
    (tmp_path / "unshackle-111-S02E05").mkdir()  # a kept download, not imported
    (tmp_path / "unshackle-111-S02E05" / "Show.S02E05.mkv").write_bytes(b"x")
    config = sync.read_file()
    assert sync.sync(config, {}, [ep]) == 0 and not (tmp_path / "runs").exists()  # the automatic sync: quiet
    sync.sync(config, {}, [ep], manual=True, kind="manual")
    cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert [(c["outcome"], c["cause"]) for c in cards] == [("failed", "A download of this episode already waits in the downloads folder")]

    # By mj23au (#10): its file gone (imported or deleted) but the folder left empty: nothing waits, so a new try goes
    (tmp_path / "unshackle-111-S02E05" / "Show.S02E05.mkv").unlink()
    started = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: started.append(payload.get("wanted")) or [])
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    sync.sync(config, {}, [ep], manual=True, kind="manual")
    assert started == [["S02E05"]]  # downloaded again, not refused


def test_the_inbox_keeps_every_notification_and_its_action(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    sync.notify({"warning": False}, "warning", "Late: Show S01E01", "Not on DSNP yet.")  # off for Discord, kept here
    sync.notify({}, "warning", "DSNP needs you: 1234", "Open https://example.com and enter 1234", action={"code": "1234", "url": "https://example.com"})
    box = sync.read_inbox()
    assert [i["title"] for i in box["items"]] == ["DSNP needs you: 1234", "Late: Show S01E01"]  # newest first
    sync.inbox_resolve("1234")
    assert sync.read_inbox()["items"][0]["action"]["done"] is True
    sync.notify({}, "error", "Failed", "x", action={"code": "9", "url": "https://example.com"})
    sync.change_inbox(lambda b: b.update(items=[i for i in b["items"] if i.get("action") and not i["action"].get("done")]))
    assert [i["title"] for i in sync.read_inbox()["items"]] == ["Failed"]  # clear keeps what still waits for you


def test_a_question_is_asked_once_kept_in_the_bell_and_done_once_answered(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    monkeypatch.setattr(sync, "notification_urls", lambda settings: [])  # the bell only: no network in a test
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "DSNP"}, "auto")
    question = "Disney+ sent a code to the account's e-mail: enter it"
    sync.ask_for_input(run, question)
    sync.ask_for_input(run, question)  # the next polls: the same question, not sent again
    items = sync.read_inbox()["items"]
    assert len(items) == 1 and items[0]["action"]["kind"] == "input" and items[0]["action"]["run"] == run.id
    assert run.card["prompt"]["text"] == question and not items[0]["action"].get("done")
    sync.ask_for_input(run, None)  # answered: the job no longer asks
    assert "prompt" not in run.card and sync.read_inbox()["items"][0]["action"]["done"] is True
    run.finish("failed")


@responses.activate
def test_an_episode_in_two_parts_waits_for_both(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(
        f"series:\n  222: {{service: MLT, title: https://mlt/koh, since: '{SINCE}', season_map: {{34: 29}}, parts: 2}}\n")
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(222, 34, 5, title="Koh-Lanta", aired=days_ago(0.01))])
    out_parts = [["Koh-Lanta.S29E05.mkv"]]  # at the release time, Molotov has only the first part, unnamed

    def dl(out, wanted):
        out.mkdir(parents=True, exist_ok=True)
        for name in out_parts[0]:
            (out / name).touch()

    calls = []
    use_tools(monkeypatch, sync, fake_tools(calls, dl, {}))
    assert sync.main() == 0
    assert not (tmp_path / "unshackle-222-S34E05").exists()  # nothing kept, nothing imported
    assert not commands()
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert card["outcome"] == "unavailable" and "(1 of 2 parts)" in card["cause"]

    # The second part is out: both are joined and imported as one episode.
    out_parts[0] = ["Koh-Lanta.S29E05.Part.1.mkv", "Koh-Lanta.S29E05.Part.2.mkv"]
    sonarr_imports()
    sonarr_sees_folder()
    assert sync.main() == 0
    assert any(c[:3] == ["mkvmerge", "-q", "-o"] for c in calls if isinstance(c, list))
    assert commands()[0]["files"][0]["episodeIds"] == [3405]


def test_parts_in_counts_part_files_or_one_whole_file(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "X.S01E01.mkv").touch()
    assert sync.parts_in(tmp_path / "a") == 1
    (tmp_path / "b").mkdir()
    for n in (1, 2):
        (tmp_path / "b" / f"X.S01E01.Part.{n}.mkv").touch()
    assert sync.parts_in(tmp_path / "b") == 2


def test_a_download_shows_its_command_where_it_runs_and_its_proxy(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    request = {"quality": [1080], "no_atmos": True, "proxy": "http://user:pw@proxy.example:8080", "service": "RTLP",
               "service_params": {"movie": True}, "title_id": "https://www.rtl.fr/some show", "wanted": ["S02E08"], "output_dir": "/dl", "debug": True}
    setup = sync.setup_of(request)
    assert setup["command"] == ("unshackle dl --quality 1080 --noatmos --proxy 'http://***@proxy.example:8080'"
                                " RTLP --movie 'https://www.rtl.fr/some show' -w S02E08")
    assert setup["proxy"] == "http://***@proxy.example:8080" and setup["via"] == "this computer"
    assert sync.setup_of({**request, "remote": True, "server": "eu", "no_proxy": True})["via"] == "remote server eu"
    assert sync.setup_of({**request, "no_proxy": True})["proxy"] == "none"



def test_a_series_own_schedule_dates_its_episodes(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    eps = [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n} for n in range(1, 7)] + [{"id": 1, "seasonNumber": 0, "episodeNumber": 1}]
    # Cat's Eyes: from S01E02 on Wednesday 30 September at 20:39, weekly on Wednesdays, two on 7 October, a break on the 14th
    plan = {"from": "S01E02", "start": "2026-09-30", "time": "20:39", "every": "weekly", "days": [2], "per_evening": 1,
            "evenings": {"2026-10-07": 2, "2026-10-14": 0}}
    dates = {i: at.isoformat() for i, at in sync.broadcast_dates({"broadcast": plan}, eps).items()}
    assert dates == {102: "2026-09-30T20:39:00+02:00", 103: "2026-10-07T20:39:00+02:00", 104: "2026-10-07T20:39:00+02:00",
                     105: "2026-10-21T20:39:00+02:00", 106: "2026-10-28T20:39:00+01:00"}  # E01 and the special keep Sonarr's
    daily = sync.broadcast_dates({"broadcast": {**plan, "every": "daily", "evenings": {}}}, eps)
    assert daily[106].date().isoformat() == "2026-10-04"
    assert sync.broadcast_dates({}, eps) == {}
    # Two an evening, the next one 43 min later
    spaced = sync.broadcast_dates({"broadcast": {**plan, "gap": 43}}, eps)
    assert (spaced[103].isoformat(), spaced[104].isoformat()) == ("2026-10-07T20:39:00+02:00", "2026-10-07T21:22:00+02:00")
    assert spaced[105].isoformat() == "2026-10-21T20:39:00+02:00"


def test_an_episode_not_aired_yet_waits_without_a_release_time(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
    show = {"service": "X", "since": "2026-01-01T00:00:00+00:00"}
    assert not sync.wanted_automatically(show, {"airDateUtc": "2026-09-30T18:39:00Z"}, now)  # tonight: not yet
    assert sync.wanted_automatically(show, {"airDateUtc": "2026-09-29T18:39:00Z"}, now)
    assert sync.wanted_automatically({**show, "release_day": -1}, {"airDateUtc": "2026-09-30T18:39:00Z"}, now)  # out the day before


def test_a_schedule_starts_on_its_first_evening_whatever_the_day(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    eps = [{"id": n, "seasonNumber": 1, "episodeNumber": n} for n in (1, 2)]
    plan = {"from": "S01E01", "start": "2026-09-30", "time": "20:39", "every": "weekly", "days": [0]}  # a Wednesday, then Mondays
    assert [at.date().isoformat() for at in sync.broadcast_dates({"broadcast": plan}, eps).values()] == ["2026-09-30", "2026-10-05"]


def test_each_address_gets_its_levels_and_quiet_hours_hold_messages_for_one_summary(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    got = []
    monkeypatch.setattr(sync, "send_to", lambda url, level, title, message, details=None: got.append((url, level, title)) or (None if "ok" in url else "401 Unauthorized"))
    settings = {"targets": [{"url": "ntfy://ok", "levels": ["success", "warning", "error"]}, {"url": "tgram://bad/1", "levels": ["error"]}]}
    sync.notify(settings, "success", "Downloaded: Show S01E01", "x")
    assert [u for u, *_ in got] == ["ntfy://ok"]  # Telegram only takes failures
    sync.notify(settings, "error", "Failed: Show S01E02", "x")
    assert sync.read_json(sync.SENT_FILE, [])[0]["to"] == [{"app": "ntfy", "ok": True}, {"app": "Telegram", "ok": False, "error": "401 Unauthorized"}]
    got.clear()
    quiet = {**settings, "quiet": {"from": "00:00", "to": "23:59"}}
    monkeypatch.setattr(sync, "in_quiet_hours", lambda s, now=None: bool(s.get("quiet")))
    sync.notify(quiet, "success", "Downloaded: Show S01E03", "x")
    sync.notify(quiet, "error", "Failed: Show S01E04", "x")
    assert got == [] and sync.send_held(quiet) is False  # held while quiet
    assert sync.send_held(settings) is True  # over: one message, as bad as the worst of them, to who takes that
    assert [(u, lv, t) for u, lv, t in got] == [("ntfy://ok", "error", "During the quiet hours: 2 messages"), ("tgram://bad/1", "error", "During the quiet hours: 2 messages")]
    assert sync.send_held(settings) is False


def test_quiet_hours_over_midnight(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    at = lambda hm: datetime.fromisoformat(f"2026-09-30T{hm}:00").replace(tzinfo=sync.LOCAL)
    quiet = {"quiet": {"from": "23:00", "to": "08:00"}}
    assert sync.in_quiet_hours(quiet, at("23:30")) and sync.in_quiet_hours(quiet, at("07:59"))
    assert not sync.in_quiet_hours(quiet, at("08:00")) and not sync.in_quiet_hours({}, at("02:00"))


def test_a_missed_job_status_waits_instead_of_downloading_twice(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    started, answers = [], iter([sync.UnshackleError("unshackle serve is unreachable: Read timed out"),
                                 {"status": "completed", "output_files": []}])

    def job(_):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: started.append(payload) or "j1")
    monkeypatch.setattr(sync.UNSHACKLE, "job", job)
    monkeypatch.setattr(sync.time, "sleep", lambda _: None)
    assert sync.run_job_retrying({"service": "X"}) == [] and len(started) == 1  # the same job, followed to its end


def test_shown_commands_hide_a_proxy_password_and_hand_written_dates_count_as_utc(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.to_args({"--proxy": "http://user:secret@proxy:8080"}) == ["--proxy", "http://***@proxy:8080"]
    assert sync.parse_time("2026-09-24").tzinfo is not None  # `since: 2026-09-24` typed in config.yaml


@responses.activate
def test_a_job_that_fails_after_its_first_part_imports_nothing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def dl(out, wanted):
        out.mkdir(parents=True, exist_ok=True)
        (out / "Show.S02E05.Part.1.mkv").touch()
        raise sync.JobFailed("part 2: no licence", "failed", "No licence for part 2")

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    assert sync.main() == 1
    assert not commands()  # part 1 alone is not the episode
    assert (tmp_path / "unshackle-111-S02E05" / "Show.S02E05.Part.1.mkv").exists()  # kept, to look at
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert card["outcome"] == "failed" and card["cause"] == "No licence for part 2"


def test_an_offset_before_the_first_episode_asks_for_none_and_a_schedule_dates_only_its_own(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.service_episode({"episode_offset": -1}, 1, 1) is None and sync.service_episode({"episode_offset": -1}, 1, 2) == "S01E01"
    eps = [{"id": i, "seasonNumber": 1 + (i > 2), "episodeNumber": i} for i in (1, 2, 3, 4)]
    plan = {"broadcast": {"start": "2026-10-06", "time": "21:00", "from": "S02E03", "every": "daily"}}
    dated = sync.broadcast_dated([({}, eps, sync.broadcast_dates(plan, eps))])
    assert dated == {3, 4}  # S01 keeps Sonarr's dates: the sync still finds its missing episodes
    plan["broadcast"]["evenings"] = {datetime(2026, 10, 6).date(): 2}  # typed unquoted in config.yaml: a date key
    assert len(set(sync.broadcast_dates(plan, eps).values())) == 1


def test_a_link_planted_in_the_downloads_folder_is_never_written_through(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    out = tmp_path / "unshackle-111-S02E05"
    out.mkdir()
    for n in (1, 2):
        (out / f"Show.S02E05.Part.{n}.mkv").write_bytes(b"x")
    (out / "Show.S02E05.mkv").symlink_to(victim)  # where mkvmerge -o would write the joined file
    monkeypatch.setattr(sync.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("mkvmerge ran")))
    try:
        sync.finalize(out, "S02E05", "Show")
        raise AssertionError("finalize went on")
    except RuntimeError as e:
        assert "symbolic link" in str(e)
    assert victim.read_text() == "precious" and (out / "Show.S02E05.Part.1.mkv").exists()


@responses.activate
def test_a_better_file_sonarr_got_during_the_download_is_kept(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.get(f"{SONARR}/api/v3/episodefile/77", json={"quality": {"quality": {"id": 18, "name": "WEBDL-2160p"}}})
    responses.get(f"{SONARR}/api/v3/qualityprofile/1", json={"items": [{"quality": {"id": 3}}, {"quality": {"id": 18}}]})
    sonarr_imports(before={"hasFile": True, "episodeFileId": 77})  # missing when listed, a 2160p file by the import
    responses.post(re.compile(re.escape(WEBHOOK)))
    sonarr_sees_folder([3])  # ours: WEBDL-1080p

    def dl(out, wanted):
        out.mkdir()
        (out / "Show.S02E05.mkv").touch()

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    assert sync.main() == 0
    assert not commands()  # Sonarr's 2160p stays


@responses.activate
def test_a_network_error_never_shows_a_discord_webhook_token(tmp_path, monkeypatch):
    import requests as rq
    sync = load(tmp_path, monkeypatch)
    hook = "https://discord.com/api/webhooks/123/SECRETTOKEN"
    responses.post(hook, body=rq.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='discord.com', port=443): Max retries exceeded with url: /api/webhooks/123/SECRETTOKEN?wait=true"))
    error = sync.send_to(hook, "error", "t", "m")
    assert error and "SECRETTOKEN" not in error
    assert sync.no_credentials("unreachable at http://admin:hunter2@sonarr:8989") == "unreachable at http://***@sonarr:8989"


def test_a_service_with_no_cdm_at_all_is_refused_but_no_drm_and_the_default_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    sync = importlib.reload(unshacklarr.sync)
    for cdm, refused in (({"default": "phone_l3"}, False), ({"NF": "phone_l3"}, False), ({"DSNP": "none", "NF": "x"}, False),
                         ({"NF": "phone_l3"}, False), ({"CBC": "phone_l3"}, True), ({}, False)):
        monkeypatch.setattr(sync.UNSHACKLE, "cdm_config", lambda cdm=cdm: cdm)
        tag = "DSNP" if "DSNP" in cdm else "NF"
        assert bool(sync.no_cdm(tag)) is refused, cdm
    monkeypatch.setattr(sync.UNSHACKLE, "cdm_config", lambda: {"CBC": "phone_l3"})
    try:
        sync.download_request({"service": "NF", "title": "x"}, {}, "S01E01", tmp_path)
        raise AssertionError("a download with no CDM at all went through")
    except ValueError as e:
        assert "No CDM for NF" in str(e)


def test_an_episode_its_number_misses_is_found_by_its_title(tmp_path, monkeypatch):
    from pathlib import Path
    sync = load(tmp_path, monkeypatch)
    asked, listed, imported = [], [], []

    def download(payload, run=None):
        asked.append(payload["wanted"][0])
        if payload["wanted"][0] == "S01E07":  # the service numbers the whole series as one season
            out = Path(payload["output_dir"])
            out.mkdir(parents=True, exist_ok=True)
            (out / "Show.S01E07.mkv").write_bytes(b"x")

    def find(show, ep):
        listed.append(ep["id"])
        return {"available": {201: {"service": "S01E07", "match": "title", "same": True}}, "listed": {"S01E07"}}  # S02E01 by its title; S02E02 not out yet

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "find_by_title", find)
    monkeypatch.setattr(sync, "finalize", lambda *a, **k: 1)
    monkeypatch.setattr(sync, "check_audio", lambda *a: None)
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace=False: imported.append(ep["id"]))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, 1), episode(111, 2, 2)], manual=True, kind="manual")
    assert asked == ["S01E07", "S02E02"]  # S02E01 isn't listed and its title is: asked there at once
    assert listed == [201]  # the series listed once: S02E02 is looked up in that same list
    assert imported == [201]
    cards = {c["sxxeyy"]: c for c in (json.loads(f.read_text()) for f in sync.RUNS_DIR.glob("*.json"))}
    assert cards["S02E01"]["serviceEpisode"] == "S01E07"
    assert cards["S02E01"]["numbering"]["episode_map"] == {"S02E01": "S01E07"}  # a retry asks for S01E07 again
    assert cards["S02E02"]["outcome"] == "unavailable" and "numbering" not in cards["S02E02"]


def test_a_bursts_failures_make_one_card_told_once(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    told, causes = [], iter(["key not allowed", "key not allowed", "key not allowed", "no space left"])

    def download(payload, run=None):
        cause = next(causes)
        raise sync.JobFailed(cause, "failed", cause)

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message, **k: told.append(message.split("\n")[0]))
    monkeypatch.setattr(sync, "by_title", lambda *a: None)
    for kind in ("burst", "burst", "auto", "burst"):  # the release burst, the next sync, a burst again
        sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], kind=kind)
    cards = [json.loads(f.read_text()) for f in sync.RUNS_DIR.glob("*.json")]
    assert len(cards) == 1 and cards[0]["attempts"] == 4  # one line in Activity, its tries counted
    assert told == ["key not allowed", "no space left"]  # each cause told once


def test_an_episode_in_none_of_the_accepted_languages_waits_undownloaded(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.speaks({"en-US"}, ["fr", "en"]) and sync.speaks({"fre"}, ["fr"]) and not sync.speaks({"fr-FR"}, ["fr-CA"])
    assert sync.speaks({"fr"}, ["fr-ca"])  # --a-lang fr-CA: the file's plain French tag may be it, as before
    config = sync.read_file()
    assert sync.accepted_audio(config["series"][111], {**config, "settings": {"audio_accept": "fr, en"}}) == ["fr", "en"]
    config["series"][111]["audio_accept"] = "fr,en"
    tracks = {"S02E05": [{"language": "en"}], "S02E06": [{"language": "de"}, {"language": "de-AT"}]}  # what serve lists
    asked = []
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: asked.append(json) or {"episodes": [{"audio": tracks[json["wanted"][0]]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads, warnings = [], []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload["wanted"][0]))
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: warnings.append((level, title)))
    for _ in range(2):  # tried again at the next sync: still none, told once
        sync.sync(config, {}, [episode(111, 2, 6)], manual=True, kind="manual")
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert downloads == ["S02E05"]  # English is one of them: downloaded; German only: never
    assert warnings[:1] == [("warning", "No fr or en audio yet: Show S02E06")] and len([w for w in warnings if "audio" in w[1]]) == 1
    cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert {c["outcome"] for c in cards if c["sxxeyy"] == "S02E06"} == {"unavailable"}
    assert "de, de-AT" in next(c["cause"] for c in cards if c["sxxeyy"] == "S02E06")
    assert all(set(a) <= {"service", "title_id", "wanted", "profile", "proxy", "no_proxy", "cdm_type", "service_params"} for a in asked)  # only what the official serve takes


def test_nothing_is_downloaded_without_room_and_a_click_says_why(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    usage = lambda free_gb: (lambda path: shutil._ntuple_diskusage(100e9, 100e9 - free_gb * 1e9, free_gb * 1e9))
    monkeypatch.setattr(sync.shutil, "disk_usage", usage(2))
    assert sync.free_space_problem() == ""  # off unless set: an update changes nothing
    sync.apply_settings({**sync.SETTINGS, "min_free_gb": 5})
    assert "Only 2.0 GB free" in sync.free_space_problem() and "5 GB" in sync.free_space_problem()
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload["wanted"][0]))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)])  # the automatic sync: quiet, the health alert tells it
    assert downloads == [] and not (tmp_path / "runs").exists()
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert downloads == [] and card["outcome"] == "failed" and "Only 2.0 GB free" in card["cause"]
    sync.apply_settings({**sync.SETTINGS, "min_free_gb": 0})  # 0: never checked
    assert sync.free_space_problem() == ""
    monkeypatch.setattr(sync.shutil, "disk_usage", usage(50))
    sync.apply_settings({**sync.SETTINGS, "min_free_gb": 5})
    assert sync.free_space_problem() == ""


@responses.activate
def test_the_missing_episodes_come_from_the_calendar_and_the_library_is_asked_once(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    have = {**episode(111, 2, 4), "hasFile": True}
    off = {**episode(111, 2, 6), "monitored": False}
    shelved = {**episode(111, 2, 7), "series": {**episode(111, 2, 7)["series"], "monitored": False}}
    responses.get(f"{SONARR}/api/v3/calendar", json=[have, episode(111, 2, 5), off, shelved])
    assert [e["id"] for e in sync.missing_episodes()] == [205]  # a file, an unmonitored episode or series: not wanted
    asked = responses.calls[-1].request.params
    assert asked["unmonitored"] == "false" and asked["end"] > asked["start"]
    library = responses.get(f"{SONARR}/api/v3/series", json=[{"id": 7, "tvdbId": 111}])
    assert sync.sonarr_series({111})[111]["id"] == 7 and sync.sonarr_series({111})[111]["id"] == 7
    assert library.call_count == 1  # kept: the whole library is one big answer
    clock = [sync.time.monotonic()]
    monkeypatch.setattr(sync.time, "monotonic", lambda: clock[0])
    sync._series_by_tvdb[""] = (clock[0], {111: {"id": 7}})  # the main Sonarr's entry
    sync.sonarr_series({222})  # a series added since, but asked less than a minute ago: not again yet
    assert library.call_count == 1
    clock[0] += 61
    sync.sonarr_series({222})
    assert library.call_count == 2


def test_a_refused_login_is_tried_again_with_the_fallback_profiles(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["fallback_profiles"] = "default, alt, backup"  # its own (default) is never a fallback
    assert sync.fallback_profiles(config["series"][111], config) == ["alt", "backup"]
    tried = []

    def download(payload, run=None):
        profile = payload.get("profile") or "default"
        tried.append(profile)
        if profile == "backup":
            out = Path(payload["output_dir"])
            out.mkdir(parents=True, exist_ok=True)
            (out / "Show.S02E05.mkv").touch()
            return
        raise sync.UnshackleError("unshackle serve: 401 Unauthorized: your session has expired")
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    for name in ("finalize", "check_audio", "import_episode"):
        monkeypatch.setattr(sync, name, lambda *a, **k: None)
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert tried == ["default", "alt", "backup"] and card["outcome"] == "downloaded" and card["profile"] == "backup"

    tried.clear()
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: tried.append(payload.get("profile") or "default") or (_ for _ in ()).throw(sync.UnshackleError("No such title")))
    sync.sync(config, {}, [episode(111, 2, 6)], manual=True, kind="manual")
    assert tried == ["default"]  # not a login: another profile would not help


def test_an_episode_without_full_subtitles_in_a_required_language_waits(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["subs_accept"] = "fr"
    subtitles = {"S02E05": [{"language": "fr"}], "S02E06": [{"language": "fr", "forced": True}, {"language": "en"}]}
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [{"audio": [{"language": "en"}], "subtitles": subtitles[json["wanted"][0]]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads, warnings = [], []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload["wanted"][0]))
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: warnings.append(title))
    sync.sync(config, {}, [episode(111, 2, 6)], manual=True, kind="manual")
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert downloads == ["S02E05"] and [w for w in warnings if "subtitles" in w] == ["No fr subtitles yet: Show S02E06"]  # forced French lines are not subtitles
    cards = {json.loads(p.read_text())["sxxeyy"]: json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")}
    assert cards["S02E06"]["outcome"] == "unavailable" and "(it has en)" in cards["S02E06"]["cause"]

    (tmp_path / "ep").mkdir()
    (tmp_path / "ep" / "Show.S01E01.mkv").touch()
    tracks = [{"type": "subtitles", "properties": {"language": "fre", "forced_track": True}}, {"type": "subtitles", "properties": {"language": "eng"}}]
    monkeypatch.setattr(sync.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"tracks": tracks})))
    try:
        sync.check_subs(tmp_path / "ep", ["fr"])
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "No fr subtitles" in str(e) and "it has en" in str(e)
    tracks[0]["properties"]["forced_track"] = False
    sync.check_subs(tmp_path / "ep", ["fr"])  # full French subtitles: fine


def test_a_file_without_the_preferred_audio_is_noticed_before_sonarr_moves_it(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "ep").mkdir()
    (tmp_path / "ep" / "Show.S01E01.mkv").touch()
    audio = ["eng"]
    monkeypatch.setattr(sync.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(
        {"tracks": [{"type": "audio", "properties": {"language": a}} for a in audio]})))
    show, config = {"service": "X", "audio_prefer": "fr"}, {}
    assert sync.lacks_preferred(tmp_path / "ep", show, config) == "fr"  # English only: watched for French
    audio[:] = ["fre", "eng"]
    assert sync.lacks_preferred(tmp_path / "ep", show, config) == ""
    audio[:] = []
    assert sync.lacks_preferred(tmp_path / "ep", show, config) == ""  # no tags: nothing to go by
    assert sync.lacks_preferred(tmp_path / "ep", {"service": "X"}, {}) == ""  # none preferred


def test_a_quality_ladder_takes_its_first_step_the_episode_has_and_nothing_outside_it(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["ladder"] = "1080p"  # H.264 then H.265, 1080p then 720p, SDR only
    video = {"S02E05": [{"height": 2160, "codec": "HEVC", "range": "DV"}, {"height": 1080, "codec": "HEVC", "range": "SDR", "bitrate": 5000},
                        {"height": 720, "codec": "AVC", "range": "SDR"}],
             "S02E06": [{"height": 2160, "codec": "HEVC", "range": "DV"}, {"height": 480, "codec": "AVC", "range": "SDR"}]}
    asked = []
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: asked.append(json) or {"episodes": [{"video": video[json["wanted"][0]]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked[0]["range_"] == ["SDR"] and asked[0]["vcodec"] == ["AVC", "HEVC"]  # a service lists only what is asked for
    assert [(d["quality"], d["vcodec"], d["range"]) for d in downloads] == [([1080], ["HEVC"], ["SDR"])]

    sync.sync(config, {}, [episode(111, 2, 6)], manual=True, kind="manual")
    assert len(downloads) == 1  # 2160p DV and 480p are outside the ladder: nothing downloaded
    cards = {json.loads(p.read_text())["sxxeyy"]: json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")}
    assert cards["S02E06"]["outcome"] == "failed" and "None of the quality ladder 1080p's steps" in cards["S02E06"]["cause"]
    assert "480p AVC SDR" in cards["S02E06"]["cause"]

    config["series"][111]["options"] = {"--range": "HYBRID"}  # the series' own range is kept over the track's DV
    config["series"][111]["ladder"] = "4K, then 1080p"
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert [(d["quality"], d["vcodec"], d["range"]) for d in downloads[1:]] == [([2160], ["HEVC"], ["HYBRID"])]
    del config["series"][111]["options"]

    config["quality_ladders"] = [{"name": "Hybrid", "steps": [{"codec": "", "range": "HYBRID", "min": 2160, "max": 0},
                                                            {"codec": "", "range": "SDR", "min": 1080, "max": 1080}]}]
    config["series"][111]["ladder"] = "Hybrid"
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")  # DV alone: no hybrid, the next step
    assert asked[-1]["range_"] == ["DV", "HDR10", "HDR10P", "SDR"]
    video["S02E05"].append({"height": 2160, "codec": "HEVC", "range": "HDR10"})
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")  # DV and HDR10: merged
    assert [(d["quality"], d["range"]) for d in downloads[2:]] == [([1080], ["SDR"]), ([2160], ["HYBRID"])]
    ladder = config["quality_ladders"][0]
    assert sync.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10"]}) == 0
    assert sync.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV"]}) == 2  # DV alone: an upgrade
    video["S02E05"].pop()
    del config["quality_ladders"]

    config["settings"] = {"quality_ladder": "1080p"}
    config["series"][111]["ladder"] = "off"  # a series can turn its service's or the settings' ladder off
    assert sync.ladder_of(config["series"][111], config) is None
    del config["series"][111]["ladder"]
    assert sync.ladder_of(config["series"][111], config)["name"] == "1080p"


def test_a_download_with_its_own_codec_and_height_takes_them_over_the_ladder_and_leaves_the_series_as_it_is(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["ladder"] = "4K, then 1080p"
    video = [{"height": 2160, "codec": "HEVC", "range": "DV"}, {"height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 5000},
             {"height": 1080, "codec": "HEVC", "range": "SDR", "bitrate": 4000}]
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [{"video": video}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads, queued = [], []
    def download(payload, run=None):
        downloads.append(payload)
        queued.extend(c.get("video_override") for c in sync.waiting.values())
    monkeypatch.setattr(sync, "run_job_retrying", download)
    sync.sync(config, {}, [episode(111, 2, 5), episode(111, 2, 6)], manual=True, kind="manual", video={"vcodec": "AVC", "quality": 1080})
    sync.sync(config, {}, [episode(111, 2, 7)], manual=True, kind="manual")
    picked = [(d["quality"], d["vcodec"], d["range"]) for d in downloads]
    assert picked[:2] == [([1080], ["AVC"], ["SDR"])] * 2  # both, the queued one too: 1080p H.264, the ladder's 4K set aside
    assert queued == [{"vcodec": "AVC", "quality": 1080}]  # the queued card keeps it, for a cancel then queue again
    assert picked[2] == ([2160], ["HEVC"], ["DV"])  # the next download: the series' ladder again
    assert config["series"][111]["ladder"] == "4K, then 1080p" and "asked_video" not in config["series"][111]
    cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert sorted(str(c.get("video_override")) for c in cards).count(str({"vcodec": "AVC", "quality": 1080})) == 2

    # a codec alone: the best height in it; a height the service doesn't have: nothing else downloaded
    sync.sync(config, {}, [episode(111, 2, 8)], manual=True, kind="manual", video={"vcodec": "HEVC"})
    assert (downloads[-1]["quality"], downloads[-1]["vcodec"]) == ([2160], ["HEVC"])
    sync.sync(config, {}, [episode(111, 2, 9)], manual=True, kind="manual", video={"quality": 720})
    assert len(downloads) == 4
    card = next(c for c in (json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")) if c["sxxeyy"] == "S02E09")
    assert card["outcome"] == "failed" and "asked for this download (720p any codec any range)" in card["cause"]


@responses.activate
def test_a_download_only_series_is_downloaded_never_imported_nor_cleaned(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text((tmp_path / "config.yaml").read_text().replace("options: {--noatmos: false}", "download_only: true, options: {--noatmos: false}"))
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def dl(out, wanted):
        out.mkdir(parents=True)
        (out / "Show.S02E05.mkv").write_bytes(b"x")

    imported = []
    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    monkeypatch.setattr(sync, "import_episode", lambda *a, **k: imported.append(a))
    assert sync.main() == 0
    assert not imported and (tmp_path / "unshackle-111-S02E05" / "Show.S02E05.mkv").exists()
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["outcome"] == "kept" and card["cause"].startswith("Download only")
    assert "Downloaded, not imported: Show S02E05" in discord_messages()[0]
    assert sync.clean_leftovers(now=datetime.now().timestamp() + 30 * 86400) == []  # waits for an import by hand
    assert sync.download_only({"download_only": False}, {"settings": {"download_only": True}}) is False  # the series wins
    assert sync.download_only({}, {"settings": {"download_only": True}}) is True


def test_each_service_downloads_with_its_own_unshackle_server(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sync.apply_settings({**sync.SETTINGS, "backends": [{"name": "vpn", "url": "http://vpn:8786", "api_key": "k2", "downloads": "/vpn/dl"}]})
    vpn = sync.BACKENDS["vpn"]
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: SERVICES)
    monkeypatch.setattr(vpn, "services", lambda: [{"tag": "CRAVE", "cli_params": []}, {"tag": "NF", "cli_params": []}])
    monkeypatch.setattr(vpn, "dl_config", lambda: {})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    config = {"service_defaults": {"CRAVE": {"backend": "vpn"}}}
    assert sync.backend_for("CRAVE", config) is vpn and sync.backend_for("RTLP", config) is sync.UNSHACKLE
    assert sync.backend_for("NF", config) is vpn  # only that server has it
    assert [s["tag"] for s in sync.all_services() if s.get("backend") == "vpn"] == ["NF"]
    out = tmp_path / "unshackle-111-S02E05"
    request = sync.download_request({"service": "CRAVE", "title": "x"}, config, "S02E05", out)
    assert request["output_dir"] == "/vpn/dl/unshackle-111-S02E05"  # the folder as that server sees it
    assert sync.setup_of(request, vpn)["via"] == "vpn (vpn)"

    started = []
    monkeypatch.setattr(vpn, "download", lambda payload: started.append(payload) or "j1")
    monkeypatch.setattr(vpn, "job", lambda job_id: {"status": "completed", "output_files": []})
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "CRAVE"}, "manual")
    run.card["backend"] = "vpn"
    assert sync.run_job(request, run) == [] and len(started) == 1


def test_the_rename_keeps_the_resolution_and_a_title_starting_with_a_number(tmp_path, monkeypatch):
    # From #9, by mj23au: S17E03.1080p was read as part 1080 of S17E03, and renamed S17E03p
    sync = load(tmp_path, monkeypatch)
    found = lambda name: sync.SXXEYY.search(name).group()  # noqa: E731
    assert found("Show.S17E03.1080p.ALL4.WEB-DL.mkv") == "S17E03"
    assert found("Show.S01E01.576i.mkv") == "S01E01"
    assert found("Show.S02E01.1000.Days.1080p.mkv") == "S02E01"  # a title, not a part
    assert found("Show.S29E05.Part.2.1080p.mkv") == "S29E05.Part.2"  # a part is still one
    out = tmp_path / "ep"
    out.mkdir()
    (out / "Bake.Off.S17E03.1080p.ALL4.WEB-DL.mkv").touch()
    use_tools(monkeypatch, sync, fake_tools([], lambda *a: None, {}))
    sync.finalize(out, "S17E03", "Bake Off")
    assert [f.name for f in out.iterdir()] == ["Bake.Off.S17E03.1080p.ALL4.WEB-DL.mkv"]


def test_a_ladder_takes_widescreen_tracks_by_their_16_9_height_and_its_language_order(tmp_path, monkeypatch):
    # From #11, by mj23au: a cropped 1920x800 film is 1080p to Unshackle's own --quality
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["ladder"] = "1080p"
    config["quality_ladders"] = [{**sync.BUILTIN_LADDERS[0], "audio": ["en-AU", "en"], "subtitles": ["fr"]}]
    tracks = {"video": [{"height": 800, "width": 1920, "codec": "AVC", "range": "SDR"}],
              "audio": [{"language": "en-GB"}, {"language": "de"}], "subtitles": [{"language": "fr", "forced": True}, {"language": "en"}]}
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [tracks]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert downloads[0]["quality"] == [800]  # its own height: Unshackle takes the track by it exactly
    assert downloads[0]["a_lang"] == ["en-GB"]  # no en-AU: en takes en-GB
    assert "s_lang" not in downloads[0]  # forced French lines are not subtitles
    config["series"][111]["options"] = {"--lang": "fr,en"}  # the series asks for languages itself: the ladder's order stays out
    sync.sync(config, {}, [episode(111, 2, 6)], manual=True, kind="manual")
    assert "a_lang" not in downloads[1]
    assert sync.eq_height({"width": 3840, "height": 1920}) == 2160 and sync.eq_height({"height": 720}) == 720
    assert sync.eq_height({"width": 1918, "height": 802}) == 1080  # Apple's: 1078 at 16:9, within 2% of 1080
    assert sync.eq_height({"width": 1280, "height": 534}) == 720 and sync.eq_height({"height": 900}) == 900
    assert sync.first_language(["pt-BR", "pt"], [{"language": "pt-PT"}, {"language": "pt-BR"}]) == "pt-BR"


def test_a_server_that_is_down_keeps_its_services_and_another_takes_the_main_folder(tmp_path, monkeypatch):
    # From #13, by mj23au
    sync = load(tmp_path, monkeypatch)
    sync.apply_settings({**sync.SETTINGS, "unshackle_downloads": "/srv/dl", "backends": [{"name": "vpn", "url": "http://vpn:8786", "api_key": "k"}]})
    vpn = sync.BACKENDS["vpn"]
    assert vpn.settings["unshackle_downloads"] == "/srv/dl"  # empty: as the main serve sees it
    monkeypatch.setattr(vpn, "services", lambda: [{"tag": "RTLP", "cli_params": []}])

    def down():
        raise sync.UnshackleError("unshackle serve is unreachable")
    monkeypatch.setattr(sync.UNSHACKLE, "services", down)
    assert sync.backend_for("RTLP", {}) is sync.UNSHACKLE  # down is not "doesn't have it": no other cookies, proxy or CDM
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: [{"tag": "MLT"}])
    assert sync.backend_for("RTLP", {}) is vpn


def test_a_number_its_title_gives_to_another_episode_is_not_downloaded(tmp_path, monkeypatch):
    # From #12, by mj23au: a same-named series elsewhere, seasons numbered apart
    sync = load(tmp_path, monkeypatch)
    listing = {"available": {}, "listed": {"S02E05", "S03E01"}, "titled": {"S02E05"}}  # another episode's title gives S02E05
    monkeypatch.setattr(sync, "find_by_title", lambda show, ep: listing)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    asked = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: asked.append(payload["wanted"][0]))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == []  # listed under its number, but its title says another episode
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["outcome"] == "failed" and "is another episode, by its title" in card["cause"]

    sync.title_matches.clear()
    listing["available"] = {205: {"service": "S03E01", "match": "title"}}  # its title puts it there
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == ["S03E01"]

    sync.title_matches.clear()
    listing["available"] = {205: {"service": "S02E05"}}  # its number is right
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == ["S03E01", "S02E05"]

    sync.title_matches.clear()
    listing.update(available={}, titled=set())  # its title merely differs (no translation yet): downloaded by its number
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == ["S03E01", "S02E05", "S02E05"]

@responses.activate
def test_another_sonarr_gets_its_own_copy_with_its_own_ladder(tmp_path, monkeypatch):
    # From #10, by mj23au: sonarr for 1080p, sonarr-4k for 4K, the same series set up once
    sync = load(tmp_path, monkeypatch)
    sync.apply_settings({**sync.SETTINGS, "sonarrs": [{"name": "sonarr-4k", "url": "http://sonarr-4k:8989", "api_key": "k4",
                                                        "downloads": "/4k-sees", "quality_ladder": "4K, then 1080p"}]})
    responses.get(f"{SONARR}/api/v3/calendar", json=[episode(111, 2, 5)])
    responses.get("http://sonarr-4k:8989/api/v3/calendar", json=[{**episode(111, 2, 5), "id": 9905}, episode(999, 1, 1)])  # 999: not set up here
    responses.post(re.compile(re.escape(WEBHOOK)))
    asked, imported = [], []

    def dl(out, wanted):
        out.mkdir(parents=True)
        (out / "Show.S02E05.mkv").write_bytes(b"x")

    def fake_import(ep, out, replace=False):
        imported.append((sync.sonarr_url(), sync.seen_by("sonarr_downloads", out), ep["id"]))
        for f in out.rglob("*.mkv"):
            f.unlink()

    listed = []

    def listing(show, ep):  # each Sonarr's episode ids are its own: one listing each
        listed.append(ep["id"])
        return {"available": {ep["id"]: {"service": "S02E05"}}, "listed": {"S02E05"}, "titled": {"S02E05"}}

    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    monkeypatch.setattr(sync, "find_by_title", listing)
    monkeypatch.setattr(sync, "import_episode", fake_import)
    monkeypatch.setattr(sync, "apply_ladder", lambda show, config, request: asked.append((sync.instance() or {}).get("name"), ) or
                        asked.append(sync.ladder_of(show, config) and sync.ladder_of(show, config)["name"]))
    assert sync.main() == 0
    assert imported == [(SONARR, str(tmp_path / "unshackle-111-S02E05"), 205),
                        ("http://sonarr-4k:8989", "/4k-sees/unshackle-sonarr-4k-111-S02E05", 9905)]  # each into its own Sonarr
    assert asked == [None, None, "sonarr-4k", "4K, then 1080p"]  # its ladder over the series' (none here)
    assert listed == [205, 9905]  # the main Sonarr's list never answers for the other's ids
    cards = sorted((json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")), key=lambda c: c["id"])
    assert [(c.get("instance"), c["series"], c["outcome"]) for c in cards] == [(None, "Show", "downloaded"), ("sonarr-4k", "Show · sonarr-4k", "downloaded")]
    m = sync.FOLDER.fullmatch("unshackle-sonarr-4k-111-S02E05")
    assert m.groups() == ("sonarr-4k", "111", "02", "05") and sync.FOLDER.fullmatch("unshackle-111-S02E05").group(1) is None


# From #10, by mj23au: another Sonarr picked by hand, its own series list, Catch up
FOURK = {"name": "sonarr-4k", "url": "http://sonarr4k:8989", "api_key": "k4", "downloads": "", "quality_ladder": "4K only",
         "download_only": None}


def with_4k(sync):
    sync.apply_settings({**sync.SETTINGS, "sonarrs": [FOURK]})
    return sync.SONARRS["sonarr-4k"]


@responses.activate
def test_another_sonarr_needs_a_ladder_chosen_and_waits_until_it_is(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    import unshacklarr.web
    web = importlib.reload(unshacklarr.web)
    try:  # a new one: chosen before it is saved
        web.check_sonarrs([{**FOURK, "quality_ladder": ""}], [], "http://sonarr:8989")
        raise AssertionError("a new instance without a ladder chosen was kept")
    except aioweb.HTTPBadRequest as e:
        assert "Choose a quality ladder" in e.text
    assert web.check_sonarrs([FOURK], [], "http://sonarr:8989")[0]["quality_ladder"] == "4K only"
    same = web.check_sonarrs([{**FOURK, "quality_ladder": "series"}], [], "http://sonarr:8989")[0]
    assert sync.instance_config(same, {"series": {1: {"ladder": "1080p"}}})["series"][1]["ladder"] == "1080p"  # each series' own
    # one saved before (a test build): kept as it is, so other settings still save, but paused and told once
    old = {**FOURK, "quality_ladder": ""}
    assert web.check_sonarrs([{**old, "api_key": ""}], [old], "http://sonarr:8989")[0]["quality_ladder"] == ""
    told = []
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    monkeypatch.setattr(sync, "missing_episodes", lambda: (_ for _ in ()).throw(AssertionError("asked Sonarr for a paused instance")))
    assert sync.sync_instance(old, sync.read_file(), {}) == 0 and sync.sync_instance(old, sync.read_file(), {}) == 0
    assert told == ["Sonarr sonarr-4k has no quality ladder chosen"]
    sync.apply_settings({**sync.SETTINGS, "sonarrs": [old]})
    try:
        sync.main([5], sonarr="sonarr-4k")
        raise AssertionError("a hand-picked download went to a paused instance")
    except RuntimeError as e:
        assert "Choose a quality ladder" in str(e)


def test_each_sonarr_keeps_its_own_series_list(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    inst = with_4k(sync)
    libraries = {"": [{"tvdbId": 1, "id": 10}], "sonarr-4k": [{"tvdbId": 1, "id": 77}]}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: libraries[(sync.instance() or {}).get("name", "")])
    assert sync.sonarr_series({1})[1]["id"] == 10
    with sync.on_instance(inst):
        assert sync.sonarr_series({1})[1]["id"] == 77  # not the main Sonarr's id, cached a moment ago
    assert sync.sonarr_series({1})[1]["id"] == 10


def test_episodes_picked_in_another_sonarr_download_for_it_with_its_ladder(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    with_4k(sync)
    seen = {}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: seen.setdefault("asked_in", (sync.instance() or {}).get("name")) and [])
    monkeypatch.setattr(sync, "sync", lambda config, settings, episodes, **kw: seen.update(
        ran_in=(sync.instance() or {}).get("name"), ladder=config["series"][111].get("ladder"), manual=kw.get("manual")) or 0)
    sync.main([5], sonarr="sonarr-4k")
    assert seen == {"asked_in": "sonarr-4k", "ran_in": "sonarr-4k", "ladder": "4K only", "manual": True}
    seen.clear()
    sync.main([5])
    assert seen["ran_in"] is None and seen["ladder"] is None  # the main Sonarr, the series' own ladder


def test_episodes_catch_up_and_download_name_another_sonarr(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    import unshacklarr.web
    web = importlib.reload(unshacklarr.web)
    with_4k(web.sonarr_sync)
    asked = []
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **_: asked.append((path, (web.sonarr_sync.instance() or {}).get("name"))) or [])
    monkeypatch.setattr(web, "missing_of_managed", lambda days: [{"from": (web.sonarr_sync.instance() or {}).get("name")}])
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: asked.append(("cdm", (web.sonarr_sync.instance() or {}).get("name"))) or "")
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append(kw.get("sonarr")))
    monkeypatch.setattr(web, "room_for_one_more", lambda: None)
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test
    h = {"X-Unshackle": "1"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            eps = (await client.get("/api/series/77/episodes?sonarr=sonarr-4k", headers=h)).status
            bad = (await client.get("/api/series/77/episodes?sonarr=nope", headers=h)).status
            caught = await (await client.get("/api/missing?sonarr=sonarr-4k", headers=h)).json()
            down = (await client.post("/api/download", json={"episodeIds": [5], "sonarr": "sonarr-4k"}, headers=h)).status
            return eps, bad, caught, down

    eps, bad, caught, down = asyncio.run(go())
    assert eps == 200 and bad == 400
    assert ("episode", "sonarr-4k") in asked and ("cdm", "sonarr-4k") in asked  # episodes with their files, from that Sonarr
    assert caught["items"] == [{"from": "sonarr-4k"}]
    assert down == 200 and started == ["sonarr-4k"]


def test_the_series_page_and_upgrades_know_the_other_sonarr(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    import unshacklarr.web
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "series": {1: {"service": "X", "title": "t"}, 2: {"service": "X", "title": "u"}}})
    with_4k(web.sonarr_sync)  # after: writing the config applies its settings
    libraries = {"": {1: {"id": 10}, 2: {"id": 20}}, "sonarr-4k": {1: {"id": 77, "statistics": {"episodeCount": 6, "episodeFileCount": 1}}}}
    monkeypatch.setattr(web.sonarr_sync, "sonarr_series", lambda wanted, keep=3600: libraries[(web.sonarr_sync.instance() or {}).get("name", "")])
    assert web.instances_of_series() == {1: [{"name": "sonarr-4k", "id": 77, "ladder": "4K only", "download_only": None, "missing": 5}]}
    libraries["sonarr-4k"][3] = {"id": 78, "titleSlug": "tehran"}  # in sonarr-4k, not set up here yet
    libraries["sonarr-4k"][3].update(tvdbId=3, title="Tehran")
    url = web.sonarr_sync.SONARRS["sonarr-4k"]["url"]
    others, only = web.sonarrs_of_series({1, 2})
    assert others == {1: [{"name": "sonarr-4k", "url": url, "slug": "", "missing": 5, "id": 77, "monitored": None}],
                      3: [{"name": "sonarr-4k", "url": url, "slug": "tehran", "missing": 0, "id": 78, "monitored": None}]}
    assert [(s["tvdbId"], s["title"], s["id"]) for s in only] == [(3, "Tehran", None)]  # in sonarr-4k only: listed, no main id
    web.health["sonarrs"] = {"sonarr-4k": {"ok": False}}
    assert web.instances_of_series() == {} and web.sonarrs_of_series() == ({}, [])  # down: the page opens without waiting for it
    assert web.upgrades_file("") == web.UPGRADES_FILE and web.upgrades_file("sonarr-4k").name == "upgrades_found-sonarr-4k.json"
    seen = []
    monkeypatch.setattr(web, "upgrade_candidates", lambda config, only=None: seen.append(((web.sonarr_sync.instance() or {}).get("name"),
                                                                              config["series"][1].get("ladder"))) or [])
    web.scan_upgrades("sonarr-4k")
    assert seen == [("sonarr-4k", "4K only")]  # its files, on its own ladder
    assert web.read_json(web.upgrades_file("sonarr-4k"), {})["items"] == [] and not web.UPGRADES_FILE.exists()


def test_a_hybrid_dolby_vision_file_stands_where_its_best_layer_does(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    import unshacklarr.web
    web = importlib.reload(unshacklarr.web)
    four_k = {"name": "4K only", "steps": [{"codec": "HEVC", "range": "HDR10P", "min": 2160, "max": 0},
                                           {"codec": "HEVC", "range": "HDR10", "min": 2160, "max": 0},
                                           {"codec": "HEVC", "range": "DV", "min": 2160, "max": 0}]}
    track = lambda dynamic: web.ladder_track({"resolution": "3840x1920", "videoCodec": "h265", "videoDynamicRangeType": dynamic})  # noqa: E731
    assert track("DV HDR10Plus")["layers"] == ["DV", "HDR10P"] and track("DV HDR10")["layers"] == ["DV", "HDR10"]
    assert sync.step_of(four_k, track("DV HDR10Plus")) == 0  # its HDR10+ layer: step 1, nothing to upgrade
    assert sync.step_of(four_k, track("DV HDR10")) == 1  # its HDR10 layer: step 2, before plain DV
    assert sync.step_of(four_k, track("DV")) == 2 and sync.step_of(four_k, track("HDR10Plus")) == 0
    assert track("")["layers"] == ["SDR"]
    assert sync.track_label(track("DV HDR10Plus")) == "2160p HEVC DV + HDR10P"  # labelled by every layer, not DV alone
    assert sync.track_label(track("DV")) == "2160p HEVC DV"


def test_the_release_group_set_only_in_unshackle_yaml_is_read_from_the_file(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    folder = tmp_path / "unshackle-config"
    folder.mkdir()
    (folder / "unshackle.yaml").write_text("tag: TiNA\ndl:\n  sub_format: srt\n")
    monkeypatch.setitem(sync.SETTINGS, "unshackle_config_dir", str(folder))
    monkeypatch.setattr(sync.UNSHACKLE, "dl_config", lambda: {"sub_format": "srt"})  # serve's /api/config: no tag
    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: sync.UNSHACKLE)
    assert sync.release_group_of({"service": "NF"}, {"settings": {}, "defaults": {}, "service_defaults": {}}) == ("TiNA", "unshackle.yaml (tag:)")


def test_a_series_switches_another_sonarr_off_or_adds_options_for_it(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    import unshacklarr.web
    web = importlib.reload(unshacklarr.web)
    inst = {"name": "sonarr-4k", "quality_ladder": "4K only", "download_only": None}
    config = {"series": {1: {"service": "X", "options": {"--tag": "a"}},
                         2: {"service": "X", "options": {"--tag": "a"}, "sonarrs": {"sonarr-4k": {"options": {"--atmos": True}}}},
                         3: {"service": "X", "sonarrs": {"sonarr-4k": {"off": True}}}}}
    got = sync.instance_config(inst, config)["series"]
    assert got[1]["ladder"] == "4K only" and "download_only" not in got[1]  # that Sonarr's own, for every series
    assert got[2]["ladder"] == "4K only" and got[2]["options"] == {"--tag": "a", "--atmos": True}  # that Sonarr's ladder, its own options
    assert config["series"][2]["options"] == {"--tag": "a"}  # the main Sonarr's copy keeps the series' own
    assert [sync.off_in(inst, s) for s in config["series"].values()] == [False, False, True]
    assert sync.off_in(None, {"main_off": True}) and not sync.off_in(None, config["series"][3])  # the main Sonarr's own switch

    downloads = []
    monkeypatch.setattr(sync, "run_episodes", lambda config, settings, episodes, *a, **k: downloads.append([e["id"] for e in episodes]) or 0)
    eps = [{"id": n, "series": {"tvdbId": n, "title": "S"}, "seasonNumber": 1, "episodeNumber": n} for n in (1, 2)]
    off = {"series": {1: {"service": "X", "main_off": True}, 2: {"service": "X"}}}
    sync.sync(off, {}, eps, kind="auto")
    sync.sync(off, {}, eps, kind="burst")
    assert downloads == [[2], [2]]  # switched off for the main Sonarr: none of its new episodes (picked ones aren't filtered)

    body = {"settings": {"sonarrs": [{"name": "sonarr-4k"}]}}
    specs = [{"flag": "--atmos", "is_flag": True, "choices": []}]
    assert web.check_series_sonarrs({"sonarr-4k": {"off": True, "ladder": "1080p", "options": {}}}, body, specs, "1") == {"sonarr-4k": {"off": True}}  # a ladder is that Sonarr's
    assert web.check_series_sonarrs({"sonarr-4k": {}}, body, specs, "1") == {}  # nothing of its own: left out
    assert web.check_series_sonarrs({"nope": {"off": True}}, body, specs, "1") == {}  # a Sonarr taken out of Settings: dropped

def test_the_download_window_keeps_the_automatic_sync_to_its_hours(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    at = lambda hhmm: datetime(2026, 10, 7, *map(int, hhmm.split(":")), tzinfo=sync.LOCAL)  # noqa: E731
    assert sync.in_download_window(at("15:00"))  # none set: always
    sync.SETTINGS.update(download_from="01:00", download_to="07:00")
    assert sync.in_download_window(at("03:00")) and not sync.in_download_window(at("15:00"))
    sync.SETTINGS.update(download_from="23:00", download_to="06:00")  # over midnight
    assert sync.in_download_window(at("23:30")) and sync.in_download_window(at("05:59")) and not sync.in_download_window(at("06:00"))
    monkeypatch.setattr(sync, "missing_episodes", lambda: (_ for _ in ()).throw(AssertionError("asked Sonarr outside the window")))
    monkeypatch.setattr(sync, "in_download_window", lambda now=None: False)
    assert sync.main() == 0


def test_a_series_falls_back_on_another_service_when_its_own_has_nothing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(season_map={2: 9}, fallback={"service": "MLT", "title": "https://mlt/show", "episode_offset": 1})
    alt = sync.fallback_show(config["series"][111])
    assert alt["service"] == "MLT" and "season_map" not in alt and alt["episode_offset"] == 1  # its own numbering, not the main one's
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    asked = []

    def download(payload, run=None):
        asked.append((payload["service"], payload["wanted"][0]))
        if payload["service"] == "MLT":  # only the fallback has it
            out = Path(payload["output_dir"])
            out.mkdir(parents=True, exist_ok=True)
            (out / "Show.S02E06.mkv").write_bytes(b"x")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "finalize", lambda *a, **k: 1)
    monkeypatch.setattr(sync, "check_audio", lambda *a: None)
    imported = []
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace=False: imported.append(ep["id"]))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == [("RTLP", "S09E05"), ("MLT", "S02E06")] and imported == [205]
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["service"] == "MLT" and card["fallback"] == "RTLP" and card["outcome"] == "downloaded"


def test_a_release_time_is_learnt_once_clear_and_never_over_one_set(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    seen = {f"unshackle-111-S02E0{n}": {"tvdbId": 111, "aired": f"2026-09-0{n}T19:00:00Z", "not_yet": f"2026-09-0{n}T20:55:00Z",
                                         "available": f"2026-09-0{n}T21:05:00Z"} for n in (1, 2, 3)}
    sync.write_atomic(sync.SEEN_FILE, json.dumps(seen))
    learnt, told = [], []
    monkeypatch.setattr(sync, "on_release_learned", lambda tvdb, at, day: learnt.append((tvdb, at, day)))
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    ep = episode(111, 2, 4)
    sync.learn_release(ep, {"service": "RTLP"}, {})
    assert learnt == [] and told == []  # off by default
    sync.SETTINGS["release_learn"] = True
    sync.learn_release(ep, {"service": "RTLP", "release_time": "20:00"}, {})
    assert learnt == []  # one set by hand stays
    sync.learn_release(ep, {"service": "RTLP"}, {})
    assert learnt == [(111, sync.suggest_release(list(seen.values()))["time"], 0)] and told == ["Release time set: Show"]


def test_the_preferred_audio_is_added_to_the_file_it_has(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    assert sync.library_file("/tv/Show/Season 02/Show - S02E05.mkv") == library / "Show - S02E05.mkv"
    assert sync.library_file("/elsewhere/x.mkv") == Path("/elsewhere/x.mkv")
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    file = {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: file)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    asked = []

    def download(payload, run=None):
        asked.append(payload)
        (Path(payload["output_dir"]) / "audio.mka").parent.mkdir(parents=True, exist_ok=True)
        (Path(payload["output_dir"]) / "audio.mka").write_bytes(b"fr")

    calls, imported = [], []

    def tools(cmd, **_):
        calls.append(cmd)
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}] if cmd[2].endswith(".mka") else \
                [{"id": 0, "type": "video", "properties": {}}, {"id": 1, "type": "audio", "properties": {"language": "eng", "default_track": True}},
                 {"id": 2, "type": "subtitles", "properties": {"language_ietf": "fr", "default_track": True}},  # full French: shown now
                 {"id": 3, "type": "subtitles", "properties": {"language": "fre", "track_name": "Forced"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: imported.append((sorted(f.name for f in out.iterdir()), replace)))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    assert sync.add_track(205, "fr") is True
    assert asked[0]["audio_only"] is True and asked[0]["a_lang"] == ["fr"] and "lang" not in asked[0]
    merge = calls[-1]
    assert merge[:4] == ["mkvmerge", "-q", "-o", str(tmp_path / "unshackle-111-S02E05" / "Show - S02E05.mkv")]
    assert str(library / "Show - S02E05.mkv") in merge and merge[-1].endswith("audio.mka")
    # the French audio is the default one; French subtitles only its forced ones, the full ones off
    lib = merge.index(str(library / "Show - S02E05.mkv"))
    assert merge[4:lib] == ["--default-track-flag", "1:0", "--default-track-flag", "2:0", "--default-track-flag", "3:1"]
    assert merge[-3:-1] == ["--default-track-flag", "0:1"]
    assert imported == [(["Show - S02E05.mkv"], True)]  # the joined file only, in place of the library's
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["kind"] == "upgrade" and card["outcome"] == "downloaded"

    file.update(path="/tv/Show/Gone.mkv", sceneName="Show.S02E05.1080p.RTLP.WEB-DL")
    assert sync.add_track(205, "fr") is False  # out of reach here: downloaded again as before
    file.update(path="/tv/Show/Season 02/Show - S02E05.mkv", sceneName="Show.S02E05.1080p.WEB-DL.x264-OTHERTEAM")
    sync.UPGRADES_FILE.write_text(json.dumps({"205": {"want": "fr", "tvdb": 111}}))
    merges = len(calls)
    assert sync.add_track(205, "fr") is True  # not said to come from RTLP: asked in the bell, nothing downloaded yet
    assert len(calls) == merges and json.loads(sync.UPGRADES_FILE.read_text())["205"]["asked"]
    waiting = [i for i in json.loads(sync.INBOX_FILE.read_text())["items"] if (i.get("action") or {}).get("kind") == "confirm-audio"]
    assert waiting and waiting[0]["action"]["episode"] == 205
    folder = tmp_path / "unshackle-111-S02E05"
    shutil.rmtree(folder, ignore_errors=True)  # the import is a stand-in: the joined file stays, a new try would wait for it
    assert sync.add_track(205, "fr", anyway=True) is True and len(calls) > merges  # the person said add it
    monkeypatch.setitem(sync.SETTINGS, "add_track_other_source", "add")
    shutil.rmtree(folder, ignore_errors=True)
    merges = len(calls)
    assert sync.add_track(205, "fr") is True and len(calls) > merges  # set to add it anyway: no question
    for own in ({"parts": 2}, {"programmes": True}):  # in parts, or found by its title: the whole episode again
        monkeypatch.setattr(sync, "read_file", lambda own=own: {"series": {111: {"service": "RTLP", "title": "t", **own}}})
        assert sync.add_track(205, "fr") is False
    assert sync.same_source({"path": "/tv/Show - S01E01.mkv", "originalFilePath": "x/Doc.2026.1080p.iP.WEB-DL.mkv"}, "iP")
    assert not sync.same_source({"sceneName": "Show.S01E01.ip.WEB-DL"}, "iP")  # a short tag as Unshackle writes it


def test_a_series_can_send_only_its_failures_or_nothing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sent, boxed = [], []
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message, *a, **k: sent.append(level) or True)
    monkeypatch.setattr(sync, "inbox_add", lambda level, title, message, action=None, batch=None: boxed.append(level))
    for mode, level in (("failures", "success"), ("failures", "error"), ("none", "error"), (None, "success")):
        sync.notify_series({"notify": mode} if mode else {}, {}, level, "t", "m")
    assert sent == ["error", "success"] and boxed == ["success", "error"]  # the bell keeps what is not sent


def test_an_import_sonarr_does_not_answer_is_asked_again(tmp_path, monkeypatch):
    # Sonarr busy moving another big file: the import's answer times out. Asked again, a minute apart (here none);
    # an import it did all the same is not asked twice; one it never answers fails after IMPORT_ASKS
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "IMPORT_RETRY_WAIT", 0)
    out = tmp_path / "unshackle-111-S02E05"
    out.mkdir()
    folder = sync.seen_by("sonarr_downloads", out)
    candidate = {"path": f"{folder}/Show.S02E05.mkv", "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": []}
    state = {"hasFile": False, "episodeFileId": 0}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: [candidate] if path == "manualimport" else dict(state))
    monkeypatch.setattr(sync, "wait_for_import", lambda ep, command, old: None)
    posts = []

    class Answer:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"id": 7}

    def post(url, answers, **kw):
        posts.append(kw["timeout"])
        answer = answers.pop(0)
        if state.pop("on_post", None):  # Sonarr takes it, then answers too late
            state.update(hasFile=True, episodeFileId=9)
        if isinstance(answer, Exception):
            raise answer
        return answer
    ep = {"id": 5, "seriesId": 1}
    answers = [sync.requests.Timeout("read timed out"), Answer()]
    monkeypatch.setattr(sync.requests, "post", lambda url, **kw: post(url, answers, **kw))
    sync.import_episode(dict(ep), out)
    assert posts == [120, 120]  # asked again once, each time as patiently as its reads

    posts.clear()
    answers[:] = [sync.requests.Timeout("read timed out")]
    state["on_post"] = True  # it imported it all the same
    sync.import_episode(dict(ep), out)
    assert posts == [120]

    posts.clear()
    state.update(hasFile=False, episodeFileId=0)
    answers[:] = [sync.requests.ConnectionError("refused")] * 3
    try:
        sync.import_episode(dict(ep), out)
        raise AssertionError("an import Sonarr never answered passed")
    except RuntimeError as e:
        assert "did not answer the import 3 times" in str(e)
    assert len(posts) == 3

    class Locked(Answer):  # Sonarr's 500 while its database is locked (by mj23au, #10): nothing queued
        status_code = 500
        def raise_for_status(self): raise sync.requests.HTTPError("500 Server Error: Internal Server Error")

    posts.clear()
    answers[:] = [Locked(), Answer()]  # refused once while busy, taken the next time
    sync.import_episode(dict(ep), out)
    assert len(posts) == 2

    posts.clear()
    answers[:] = [Locked()] * 3  # refused every time: it fails, as before
    try:
        sync.import_episode(dict(ep), out)
        raise AssertionError("an import Sonarr refused 3 times passed")
    except sync.requests.HTTPError:
        pass
    assert len(posts) == 3


def test_subtitles_asked_for_that_the_episode_lacks_do_not_stop_its_download(tmp_path, monkeypatch):
    # By mj23au (#16): s_lang en (here from unshackle.yaml's dl:) on an episode with no English subtitles: Unshackle
    # would exit ("en not found in tracks"); the download goes on without them. With them there, nothing changes.
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["ladder"] = "1080p"
    subs = {"S02E05": [], "S02E06": [{"language": "en-GB"}], "S02E07": [{"language": "fr"}]}
    video = [{"height": 1080, "codec": "AVC", "range": "SDR"}]
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_:
                        {"episodes": [{"video": video, "subtitles": subs[json["wanted"][0]]}]} if path == "/api/list-tracks" else {})
    monkeypatch.setattr(sync.UNSHACKLE, "dl_config", lambda: {"s_lang": ["en"]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    for n in (5, 6, 7):
        sync.sync(config, {}, [episode(111, 2, n)], manual=True, kind="manual")
    assert [(d.get("s_lang"), d.get("no_subs")) for d in downloads] == [(None, True), (["en"], None), (None, True)]

    config["series"][111]["options"] = {"--require-subs": "en"}  # required: it stops as before, nothing relaxed
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert downloads[-1].get("no_subs") is None


def test_one_import_at_a_time_per_sonarr(tmp_path, monkeypatch):
    # Three downloads ending together: their imports go one after the other, never several big files at once
    import threading, time
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "unshackle-111-S02E05"
    out.mkdir()
    folder = sync.seen_by("sonarr_downloads", out)
    candidate = {"path": f"{folder}/Show.S02E05.mkv", "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": []}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: [candidate] if path == "manualimport" else {"hasFile": False})
    now, most = [0], [0]

    def wait(ep, command, old):
        now[0] += 1
        most[0] = max(most[0], now[0])
        time.sleep(.05)
        now[0] -= 1

    class Answer:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"id": 7}
    monkeypatch.setattr(sync, "wait_for_import", wait)
    monkeypatch.setattr(sync.requests, "post", lambda url, **kw: Answer())
    threads = [threading.Thread(target=sync.import_episode, args=({"id": i, "seriesId": 1}, out)) for i in range(3)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert most[0] == 1

def test_only_the_missing_subtitle_languages_are_dropped(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.subs_dropped({"s_lang": ["fr", "en"]}, {"fr"}) == {"s_lang": ["en"]}  # partly there: the rest kept
    assert sync.subs_dropped({"s_lang": ["fr", "-es"]}, {"fr"}) == {"no_subs": True}
    assert sync.subs_dropped({"s_lang": ["fr"], "require_subs": ["fr"]}, {"fr"}) is None  # required: it waits
    assert sync.subs_dropped({"s_lang": ["en"]}, {"fr"}) is None  # nothing to drop
    # none left, forced subtitles wanted: --no-subs would drop them, --best-available keeps them
    assert sync.subs_dropped({"s_lang": ["fr"], "forced_s_lang": ["fr"]}, {"fr"}) == {"s_lang": ["fr"], "forced_s_lang": ["fr"], "best_available": True}


def test_a_download_stopped_for_missing_subtitles_goes_again_without_them(tmp_path, monkeypatch):
    # Any series, with no ladder (or --remote): Unshackle's own error says which, the download goes again once, at once
    sync = load(tmp_path, monkeypatch)
    asked = []

    def job(payload, run=None):
        asked.append(payload)
        if len(asked) == 1:
            raise sync.JobFailed("Tracks listed\nfr not found in subtitle tracks", "failed")
        return ["ok"]
    monkeypatch.setattr(sync, "run_job", job)
    assert sync.run_job_retrying({"s_lang": ["fr", "en"]}, sleep=lambda s: None) == ["ok"]
    assert asked[1] == {"s_lang": ["en"]}


def test_the_official_unshackle_wording_of_missing_subtitles_is_read(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.SUBS_MISSING.search("fr, de not found in tracks").group(1) == "fr, de"  # Unshackle 5.x
    assert sync.SUBS_MISSING.search("fr not found in subtitle tracks").group(1) == "fr"
    assert not sync.SUBS_MISSING.search("fr not found in audio tracks")
    assert not sync.SUBS_MISSING.search("fr not found in video tracks")


def test_downloads_at_once_per_server_and_a_slow_serve_waited_for(tmp_path, monkeypatch):
    # Downloads at once 1: a second download on the same server waits for the first; another server doesn't (#10)
    import threading, time
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    now, most = {"": 0, "b": 0}, {"": 0, "b": 0}

    def busy(server):
        with sync.download_slot(server):
            now[server] += 1
            most[server] = max(most[server], now[server])
            time.sleep(.05)
            now[server] -= 1
    threads = [threading.Thread(target=busy, args=(s,)) for s in ("", "", "", "b", "b")]
    for t in threads: t.start()
    for t in threads: t.join()
    assert most == {"": 1, "b": 1}
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 0)  # 0: no limit here
    threads = [threading.Thread(target=busy, args=("",)) for _ in range(3)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert most[""] == 3

    # serve too slow to answer: waited for 1, 3 then 10 min; another hiccup 30 s then 2 min
    slept = []
    for cause, waits in (("unshackle serve is unreachable at http://x: Read timed out. (read timeout=60)", [60, 180, 600]),
                         ("502 Bad Gateway", [30, 120])):
        slept.clear()
        monkeypatch.setattr(sync, "run_job", lambda payload, run=None: (_ for _ in ()).throw(sync.UnshackleError(cause)))
        try:
            sync.run_job_retrying({}, sleep=slept.append)
            raise AssertionError("it never failed")
        except sync.UnshackleError:
            pass
        assert slept == waits


def test_an_attempt_that_got_through_keeps_nothing_unconfirmed(tmp_path, monkeypatch):
    # By mj23au (#10): a cancel serve answered (404, no such job) marks nothing; one it couldn't be reached for does,
    # and an attempt that then downloads after all clears its own mark
    sync = load(tmp_path, monkeypatch)
    from unshacklarr.backend import UnshackleError

    class Serve:
        name = ""
        def __init__(self, cancel_error): self.cancel_error = cancel_error
        def download(self, payload): return "j1"
        def job(self, job_id): raise UnshackleError("unshackle serve: Job not found")  # not transient: gives up at once
        def cancel(self, job_id): raise UnshackleError(self.cancel_error)

    for cancel_error, marked in (("unshackle serve: Job not found", False),
                                 ("unshackle serve is unreachable at http://serve:8786: Read timed out", True)):
        run = sync.EpisodeRun({"id": 5, "seriesId": 1, "series": {"title": "Show", "tvdbId": 111}, "seasonNumber": 1,
                               "episodeNumber": 5}, {"service": "X"}, "manual")
        try:
            sync.follow_job(Serve(cancel_error), {"service": "X"}, run, 0)
        except UnshackleError:
            pass
        assert ("unconfirmed_job" in run.card) is marked
        run.finish("downloaded")
        assert "unconfirmed_job" not in run.card  # got through after all: nothing left to ask about


def test_downloads_waiting_for_a_slot_go_in_the_order_they_came(tmp_path, monkeypatch):
    # By mj23au (#10): a slot that frees up goes to the one waiting longest, not to whoever checks first
    import threading, time
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    order, hold = [], threading.Event()

    def take(name, wait=None):
        with sync.download_slot(""):
            order.append(name)
            if wait:
                wait.wait(2)
    first = threading.Thread(target=take, args=("first", hold))
    first.start()
    time.sleep(.05)
    waiters = []
    for name in ("a", "b", "c"):  # they come one after the other while the slot is taken
        waiters.append(threading.Thread(target=take, args=(name,)))
        waiters[-1].start()
        time.sleep(.05)
    hold.set()
    for t in [first, *waiters]: t.join()
    assert order == ["first", "a", "b", "c"]


def test_a_job_keeps_its_slot_so_picks_run_whole_in_order(tmp_path, monkeypatch):
    # By mj23au (#10): Downloads at once 1 and Season 1, then Season 2, picked as two jobs: all of Season 1 first,
    # not the two taking turns; a job paused between episodes lets the next one through
    import threading, time
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    order = []

    class Run:
        def __init__(self, batch, n): self.card, self.id = {"batch": batch}, f"{batch}-{n}"
        def say(self, text): pass

    def job(batch, episodes, pause_after=None):
        for n in range(1, episodes + 1):
            with sync.download_slot("", Run(batch, n)):
                order.append(f"{batch}{n}")
                time.sleep(.05)
            if n == pause_after:
                sync.pause_job(batch, True)
                time.sleep(.3)  # the other job goes meanwhile
                sync.pause_job(batch, False)
            time.sleep(.02)  # between episodes: the next one asks a moment later, as a real job does
        sync.release_job(batch)

    s1 = threading.Thread(target=job, args=("S1", 3))
    s1.start(); time.sleep(.01)
    s2 = threading.Thread(target=job, args=("S2", 2))
    s2.start(); s1.join(); s2.join()
    assert order == ["S11", "S12", "S13", "S21", "S22"]  # whole picks, in the order they were made

    order.clear()
    a = threading.Thread(target=job, args=("A", 3, 1))  # paused after its first episode
    a.start(); time.sleep(.01)
    b = threading.Thread(target=job, args=("B", 1))
    b.start(); a.join(); b.join()
    assert order == ["A1", "B1", "A2", "A3"]  # paused: B's turn; resumed, A goes on
    assert sync.slot_jobs[""] == [] and not sync.slot_line.get("")


def test_picks_keep_their_order_whichever_is_ready_to_download_first(tmp_path, monkeypatch):
    # By mj23au (#10): Season 3 picked before Season 4, but Season 4's first episode done checking the service sooner:
    # when the slot frees up, Season 3 still goes first
    import threading, time
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    order = []

    class Run:
        def __init__(self, batch, n): self.card, self.id = {"batch": batch}, f"{batch}-{n}"
        def say(self, text): pass

    def job(batch, ready_after):
        time.sleep(ready_after)  # checking the service before the download
        with sync.download_slot("", Run(batch, 1)):
            order.append(batch)
            time.sleep(.1)
        sync.release_job(batch)

    for b in ("S02", "S03", "S04"):
        sync.number_job(b)  # picked in this order
    jobs = [threading.Thread(target=job, args=a) for a in (("S02", 0), ("S03", .03), ("S04", .01))]  # both waiting before S02 ends
    for t in jobs: t.start()
    for t in jobs: t.join()
    assert order == ["S02", "S03", "S04"]  # S04 waited first, but S03 was picked first
    assert sync.job_order == {}


def test_a_paused_job_marks_its_waiting_episodes_whether_or_not_one_downloads(tmp_path, monkeypatch):
    # Its queued episodes say "paused" in Activity, and lose it once resumed, while one of them downloads too
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "waiting", {7: {"batch": "J"}, 8: {"batch": "other"}})
    for active in (set(), {"J"}):
        monkeypatch.setattr(sync, "slot_active", active)
        sync.pause_job("J", True)
        assert sync.waiting[7]["paused"] is True and "paused" not in sync.waiting[8]
        sync.pause_job("J", False)
        assert sync.waiting[7]["paused"] is False


def test_a_job_takes_in_only_episodes_with_its_own_replace_choice(tmp_path, monkeypatch):
    # A job picked with Replace anyway takes in an episode queued again only if it replaces too, and the other way
    # round: one that doesn't match starts on its own, with its own choice
    sync = load(tmp_path, monkeypatch)
    ep = {"id": 9, "seasonNumber": 2, "episodeNumber": 2, "series": {"title": "Cat's Eyes", "tvdbId": 433161}}
    show = {"service": "DSNP"}
    monkeypatch.setitem(sync.running_jobs, "J", {"episodes": [], "stubs": {}, "closed": False, "replace": True})
    assert sync.add_to_job("J", ep, show, replace=False) is False
    assert sync.add_to_job("J", ep, show, replace=True) is True
    assert sync.waiting[9]["replace"] is True  # cancelled from here, it is queued again replacing
    sync.waiting.pop(9, None)


def test_the_sign_in_hint_waits_for_two_quiet_minutes(tmp_path, monkeypatch):
    # A download whose tracks move is not waiting for a sign-in
    sync = load(tmp_path, monkeypatch)
    clock = {"t": 0.0}
    monkeypatch.setattr(sync.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(sync.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + 30))
    said = []
    run = sync.EpisodeRun({"id": 5, "seriesId": 1, "series": {"title": "Show", "tvdbId": 111}, "seasonNumber": 1,
                           "episodeNumber": 5}, {"service": "DSNP"}, "manual")
    asked = [0]
    monkeypatch.setattr(run, "say", lambda text: said.append((asked[0], text)))

    polls = iter([{"status": "downloading", "track_progress": [{"label": "video", "progress": n}]} for n in (1, 2, 3, 4, 5)] +  # it moves: no hint
                 [{"status": "downloading"}] * 6 + [{"status": "failed", "error": "x"}])

    class Serve:
        name = ""
        def download(self, payload): return "j"
        def job(self, job_id):
            asked[0] += 1
            return next(polls)
        def cancel(self, job_id): pass
    try:
        sync.follow_job(Serve(), {}, run, 0)
    except sync.JobFailed:
        pass
    hints = [n for n, s in said if "sign in" in s]
    assert len(hints) == 1 and hints[0] >= 9  # only once quiet for 2 minutes (30 s a poll here), not while serve talks


def test_a_download_stuck_for_ten_minutes_is_stopped_and_tried_again(tmp_path, monkeypatch):
    # Unshackle waiting for ever on a server that never answers: the same 8/9 tracks every poll
    sync = load(tmp_path, monkeypatch)
    clock = {"t": 0.0}
    monkeypatch.setattr(sync.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(sync.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + 30))
    cancelled = []

    class Serve:
        name = ""
        def __init__(self, polls): self.polls = iter(polls)
        def download(self, payload): return "j"
        def job(self, job_id): return next(self.polls)
        def cancel(self, job_id): cancelled.append(job_id)
    stuck = {"status": "downloading", "progress": 78.9, "completed_tracks": 8, "total_tracks": 9, "phase": "downloading 8/9 tracks"}
    try:
        sync.follow_job(Serve([stuck] * 30), {}, None, 0)
        raise AssertionError("not stopped")
    except sync.JobFailed as e:
        assert e.status == "stalled" and cancelled == ["j"] and sync.TRANSIENT.search(e.cause)
    # one that moves, or waits on a question, is left alone
    moving = [{**stuck, "progress": 50 + n} for n in range(25)] + [{"status": "completed", "output_files": []}]
    asked = [{**stuck, "input_prompt": {"prompt": "code"}}] * 25 + [{"status": "completed", "output_files": []}]
    for polls in (moving, asked):
        assert sync.follow_job(Serve(polls), {}, None, 0) == []
    assert cancelled == ["j"]


def test_a_separate_programme_is_found_by_its_title_and_looked_for_once_a_day(tmp_path, monkeypatch):
    # By mj23au (#17): BBC Documentaries S2026E56 is a programme of its own on iP, found by its Sonarr title; one
    # found nowhere is looked for again by the automatic sync a day later, at once when picked by hand
    sync = load(tmp_path, monkeypatch)
    asked = []

    class Serve:
        def call(self, method, path, json=None):
            asked.append(path)
            if path == "/api/search":
                return {"results": results}
            return {"titles": [{"type": "movie", "name": "Britain's Forgotten Girls", "year": 2026}]}
    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: Serve())
    monkeypatch.setattr(sync, "serve_params", lambda show, config: {})
    show, config = {"service": "iP", "programmes": True}, {}
    ep = {"id": 56, "seasonNumber": 2026, "episodeNumber": 56, "title": "Britain’s Forgotten Girls", "airDateUtc": "2026-10-01T20:00:00Z"}
    assert sync.title_key("The Britain's Forgotten Girls") == sync.title_key("britain’s forgotten girls")

    results = [{"id": "m01", "title": "Britain's Forgotten Girls"}, {"id": "m02", "title": "Forgotten"}]
    match = sync.programme_for(show, ep, config)
    assert (match["title"], match["code"], match["how"]) == ("m01", "S2026E56", "title")  # a film: Sonarr's code
    asked.clear()
    assert sync.programme_for(show, ep, config)["title"] == "m01" and asked == []  # kept: not searched again

    other = {**ep, "id": 57, "title": "Lost Film"}
    results = [{"id": "a", "title": "Lost Film"}, {"id": "b", "title": "Lost Film"}]  # two alike: not guessed
    for manual, searched in ((False, True), (False, False), (True, True)):
        asked.clear()
        try:
            sync.programme_for(show, other, config, manual)
            raise AssertionError("two programmes titled alike were guessed")
        except sync.Unmatched as e:
            assert "2 programmes on iP" in str(e)
        assert bool(asked) is searched  # the automatic sync waits a day; a pick by hand looks at once


def test_the_very_title_from_years_apart_is_another_programme(tmp_path, monkeypatch):
    # By mj23au (#17): an exact title is still checked by its year when the service gives one; a year apart is the
    # same programme (made one year, aired the next), more is a remake or an older film; no year, nothing to go by
    sync = load(tmp_path, monkeypatch)
    titles = []

    class Serve:
        def call(self, method, path, json=None):
            return {"results": [{"id": "p", "title": "The Siege"}]} if path == "/api/search" else {"titles": titles}
    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: Serve())
    monkeypatch.setattr(sync, "serve_params", lambda show, config: {})
    show = {"service": "iP", "programmes": True}
    ep = lambda id_, aired: {"id": id_, "seasonNumber": 2026, "episodeNumber": id_, "title": "The Siege", "airDateUtc": aired}
    titles[:] = [{"type": "movie", "name": "The Siege", "year": 2019}]
    try:
        sync.programme_for(show, ep(31, "2026-03-02T21:00:00Z"), {}, True)
        raise AssertionError("a programme seven years older was taken")
    except sync.Unmatched as e:
        assert "from 2019" in str(e)
    titles[:] = [{"type": "movie", "name": "The Siege", "year": 2025}]
    assert sync.programme_for(show, ep(32, "2026-01-10T21:00:00Z"), {}, True)["title"] == "p"
    titles[:] = [{"type": "episode", "season": 1, "number": 1, "name": "The Siege"}]
    assert sync.programme_for(show, ep(33, "2026-01-10T21:00:00Z"), {}, True)["code"] == "S01E01"


def test_a_job_paused_while_waiting_for_a_slot_blocks_no_one(tmp_path, monkeypatch):
    # A job paused while it waits loses its number (release_job): the next one asking still gets in line and in
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    sync.slot_line[""] = ["B"]  # B waits, then is paused: its number is gone
    sync.slot_jobs[""] = []
    sync.release_job("B")
    sync.slot_line[""].remove("B")  # B's thread leaves the line (its finally)
    with sync.download_slot(""):
        assert sync.slot_jobs[""]  # C got the slot at once
    sync.slot_line[""] = ["B"]
    with sync.download_slot(""):  # B still in line, numberless: sorted last, the sort raises nothing
        pass
    sync.slot_line.clear()
    sync.slot_jobs.clear()


def test_a_number_the_service_doesnt_list_is_asked_where_its_title_is(tmp_path, monkeypatch):
    # 24 Hours in Police Custody: Sonarr's special S00E45 is Channel 4's S04E21, which lists no S00E45
    sync = load(tmp_path, monkeypatch)
    listing = {"available": {205: {"service": "S04E21", "match": "title", "same": True}}, "listed": {"S04E21", "S04E22"}, "titled": {"S04E21"}}
    monkeypatch.setattr(sync, "find_by_title", lambda show, ep: listing)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    asked = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: asked.append(payload["wanted"][0]))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == ["S04E21"]  # never the S02E05 it doesn't list
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["numbering"]["episode_map"] == {"S02E05": "S04E21"}  # a retry asks the same again
    log = next((tmp_path / "runs").glob("*.log")).read_text()
    assert "not listed on RTLP as S02E05; found by its title as S04E21 instead" in log

    sync.title_matches.clear()
    listing["available"] = {205: {"service": "S04E21", "match": "title"}}  # a close title, not its very title (#12):
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")  # its number first, not an older one
    assert asked[1] == "S02E05"
    del asked[1:]

    sync.title_matches.clear()
    listing["available"] = {}  # not listed, and its title finds nothing: not out yet, asked by its number
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert asked == ["S04E21", "S02E05"]

def test_a_finished_run_is_never_read_as_interrupted(tmp_path, monkeypatch):
    # By mj23au (#17): the run leaves the active ones only once its ended card is on disk, so the history read when
    # the page hears it ended (run_cards: no end and not active is "interrupted") always finds its outcome
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun({"id": 5, "seriesId": 1, "series": {"title": "Show", "tvdbId": 111}, "seasonNumber": 1,
                           "episodeNumber": 5}, {"service": "X"}, "manual")
    seen, save = [], sync.EpisodeRun.save

    def watched(self):
        save(self)
        seen.append((self.card.get("outcome"), self.id in sync.EpisodeRun.active))
    monkeypatch.setattr(sync.EpisodeRun, "save", watched)
    run.finish("unavailable", "Not on HMAX yet")
    assert seen[-1] == ("unavailable", True)  # written while still active: never "no end, not running"
    assert run.id not in sync.EpisodeRun.active


def test_a_programme_is_found_inside_the_series_its_search_answers(tmp_path, monkeypatch):
    # By mj23au: in programmes mode, iPlayer's search for "Fallen Women" answers the brand "Stacey Dooley", not a
    # programme of that title; the episode is in the brand's listing, as S01E27. Two listings holding it: not guessed
    sync = load(tmp_path, monkeypatch)
    listings = {"b048vy8l": [{"type": "episode", "season": 1, "number": 26, "name": "Meet the Shoplifters"},
                             {"type": "episode", "season": 1, "number": 27, "name": "Fallen Women"}],
                "other": [{"type": "episode", "season": 1, "number": 1, "name": "Something Else"}]}
    results = [{"id": "b048vy8l", "title": "Stacey Dooley"}, {"id": "other", "title": "Other"}]

    class Serve:
        def call(self, method, path, json=None):
            return {"results": results} if path == "/api/search" else {"titles": listings[json["title_id"]]}
    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: Serve())
    monkeypatch.setattr(sync, "serve_params", lambda show, config: {})
    show = {"service": "iP", "programmes": True}
    ep = {"id": 101, "seasonNumber": 10, "episodeNumber": 1, "title": "Fallen Women", "airDateUtc": "2026-09-20T21:00:00Z"}
    match = sync.programme_for(show, ep, {}, True)
    assert (match["title"], match["code"], match["how"]) == ("b048vy8l", "S01E27", "title, in its series")
    listings["other"] = [{"type": "episode", "season": 3, "number": 4, "name": "Fallen Women"}]
    try:
        sync.programme_for(show, {**ep, "id": 102}, {}, True)
        raise AssertionError("a title found in two series was guessed")
    except sync.Unmatched as e:
        assert "2 episodes" in str(e)


def test_a_season_on_a_page_of_its_own_downloads_from_there(tmp_path, monkeypatch):
    # By mj23au: SBS lists Has Fallen's S01 as the show "Paris Has Fallen" and S02 as "Apollo Has Fallen"; S02E03 is
    # asked of Apollo's page as its S01E03, S01 stays on the series' own page with its own numbering
    sync = load(tmp_path, monkeypatch)
    show = {"service": "SBS", "title": "https://sbs/paris-has-fallen", "season_map": {1: 1},
            "season_pages": {2: {"url": "https://sbs/apollo-has-fallen"}}}
    assert sync.season_page(show, 1) is show
    page = sync.season_page(show, 2)
    assert (page["title"], page["season_map"], page["page_of"]) == ("https://sbs/apollo-has-fallen", {2: 1}, 2)
    assert sync.service_episode(page, 2, 3) == "S01E03"
    assert sync.service_episode(sync.season_page({**show, "episode_offset": 2}, 2), 2, 3) == "S01E03"  # Paris's offset stays with Paris
    assert sync.season_page({**show, "season_pages": {"2": {"url": "x", "season": 4}}}, 2)["season_map"] == {2: 4}  # yaml keys
    config = sync.read_file()
    config["series"][111] = {**config["series"][111], **show}
    asked = []
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    monkeypatch.setattr(sync, "find_by_title", None)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "SBS", "title_id": show["title"], "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: asked.append((payload["title_id"], payload["wanted"][0])))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(config, {}, [episode(111, 2, 3), episode(111, 1, 5)], manual=True, kind="manual")
    assert asked == [("https://sbs/apollo-has-fallen", "S01E03"), ("https://sbs/paris-has-fallen", "S01E05")]


def test_a_full_library_folder_stops_its_series_downloads(tmp_path, monkeypatch):
    # The room kept free holds for the library folder Sonarr moves a series into, as Sonarr reports it
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "min_free_gb", 50)
    sync._root_folders.clear()
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: [{"path": "/tv/", "freeSpace": 20e9}, {"path": "/tv/4K/", "freeSpace": 900e9}])
    assert "Only 20.0 GB free in Sonarr's library folder /tv" in sync.library_space_problem({"path": "/tv/Show"})
    assert sync.library_space_problem({"path": "/tv/4K/Show"}) == ""  # its own folder, the deepest one, has room
    assert sync.library_space_problem({"path": "/movies/Film"}) == ""  # no root folder of Sonarr's holds it
    monkeypatch.setitem(sync.SETTINGS, "min_free_gb", 0)
    assert sync.library_space_problem({"path": "/tv/Show"}) == ""  # not checked
    sync._root_folders.clear()


def test_an_import_sonarr_said_it_did_but_moved_nothing_is_asked_once_more(tmp_path, monkeypatch):
    # By mj23au (#10): Sonarr's database locked mid-import: its command ends "completed", the file is still in the
    # folder, the episode keeps its old file. Asked once more; not when the file has gone; never a third time
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "IMPORT_RETRY_WAIT", 0)
    out = tmp_path / "unshackle-111-S00E45"
    out.mkdir()
    (out / "Show.S00E45.mkv").write_bytes(b"x")
    folder = sync.seen_by("sonarr_downloads", out)
    candidate = {"path": f"{folder}/Show.S00E45.mkv", "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": []}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: [candidate] if path == "manualimport" else {"hasFile": True, "episodeFileId": 3})
    posts, outcomes = [], []

    class Answer:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"id": 7}

    def post(url, **kw):
        posts.append(1)
        return Answer()

    def wait(ep, command, old):
        if outcomes.pop(0):
            raise sync.NoNewFile("Sonarr finished the import but the episode has no new file: Manually imported 1 files")

    monkeypatch.setattr(sync.requests, "post", post)
    monkeypatch.setattr(sync, "wait_for_import", wait)
    ep = {"id": 5, "seriesId": 1}

    outcomes[:] = [True, False]  # moved nothing, then imported
    sync.import_episode(dict(ep), out, replace=True)
    assert len(posts) == 2

    posts.clear()
    outcomes[:] = [True, True]  # nothing either time: no third ask
    try:
        sync.import_episode(dict(ep), out, replace=True)
        raise AssertionError("an import that never moved the file passed")
    except sync.NoNewFile:
        pass
    assert len(posts) == 2

    posts.clear()
    outcomes[:] = [True]
    (out / "Show.S00E45.mkv").unlink()  # gone from the folder: something did move it, not asked again
    try:
        sync.import_episode(dict(ep), out, replace=True)
        raise AssertionError("asked again with nothing left to import")
    except sync.NoNewFile:
        pass
    assert len(posts) == 1



def test_a_retry_follows_the_job_serve_never_confirmed_stopped_instead_of_downloading_again(tmp_path, monkeypatch):
    # serve too slow to answer: the first job's statuses and its cancel time out. The retry asks serve about that job
    # first: still there, it is followed again, not started a second time into the same folder (#10)
    import contextlib
    sync = load(tmp_path, monkeypatch)
    started, asked = [], {"job1": 0}
    slow = sync.UnshackleError("unshackle serve is unreachable at http://serve:8786: Read timed out. (read timeout=60)")

    class Serve:
        name = ""
        def download(self, payload):
            started.append(payload["output_dir"])
            return f"job{len(started)}"
        def job(self, job_id):
            asked[job_id] = asked.get(job_id, 0) + 1
            if asked[job_id] <= sync.POLL_MISSES:
                raise slow
            return {"status": "completed", "output_files": ["/downloads/x/S01E01.mkv"]}
        def cancel(self, job_id):
            raise slow
    monkeypatch.setattr(sync, "backend_named", lambda name: Serve())
    monkeypatch.setattr(sync, "download_slot", lambda name, run: contextlib.nullcontext())
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)

    class Run:
        card = {"step": "queued"}
        def save(self): pass
        def say(self, text): pass
        def raw(self, data): pass
    run = Run()
    files = sync.run_job_retrying({"output_dir": "/downloads/x"}, run, sleep=lambda s: None)
    assert started == ["/downloads/x"] and files == ["/downloads/x/S01E01.mkv"]
    assert "unconfirmed_job" not in run.card


def test_the_main_sonarr_down_still_syncs_the_others_and_is_told_once(tmp_path, monkeypatch):
    # three hourly syncs with the main Sonarr unreachable: one notification, and the 4K Sonarr synced each time
    import requests
    sync = load(tmp_path, monkeypatch)
    sent, other = [], []
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message, **k: sent.append(title))
    monkeypatch.setattr(sync, "in_download_window", lambda now=None: True)
    monkeypatch.setattr(sync, "broadcast_plans", lambda config: {})

    def down():
        raise requests.ConnectionError("main Sonarr down")
    monkeypatch.setattr(sync, "missing_episodes", down)
    monkeypatch.setitem(sync.SONARRS, "4k", {"name": "4k", "url": "http://x", "api_key": "", "quality_ladder": "L"})
    monkeypatch.setattr(sync, "sync_instance", lambda inst, config, settings: other.append(inst["name"]) or 0)
    assert [sync.main() for _ in range(3)] == [1, 1, 1]
    assert sent == ["Unshacklarr sync stopped"] and other == ["4k", "4k", "4k"]


def test_a_mux_is_measured_in_serves_work_folder(tmp_path, monkeypatch):
    # Slow Horses on a real server: serve's work folder as it muxes. The video that goes in is the largest other file (the DV
    # one rebuilt beside its source), with every audio and subtitle track; the source and the DV layer don't
    sync = load(tmp_path, monkeypatch)
    root = tmp_path / "temp"
    work = root / "task_ce8b2231c32c"
    work.mkdir(parents=True)
    sizes = {"Audio_6030ed43.mp4": 134, "Audio_a74fe037.mp4": 269, "Chapters_Slow.Horses.txt": 1, "DV.hevc": 128,
             "HDR10-DV-1920p.hevc": 8626, "RPU.bin": 16, "Subtitle_6e6bce47.srt": 1, "Video_a8ee7221.mp4": 8610,
             "Video_d9f06954.mp4": 129, ".lock": 0}
    for name, n in sizes.items():
        with open(work / name, "wb") as f:
            f.truncate(n * 1000)
    assert sync.mux_progress(work) is None  # not muxing yet
    with open(work / "HDR10-DV-1920p.muxed.1.mkv", "wb") as f:
        f.truncate(4495 * 1000)
    assert sync.mux_progress(work) == {"done": 4_495_000, "total": (134 + 269 + 8626 + 1) * 1000}  # half way
    monkeypatch.setitem(sync.SETTINGS, "unshackle_temp_dir", str(root))
    assert sync.work_root() == root and sync.task_folders(root) == {work}


def test_a_series_that_names_its_cdm_is_not_refused_for_want_of_one(tmp_path, monkeypatch):
    # unshackle.yaml maps no device to the service: refused before Unshackle's first license, unless the series names
    # its own device (--cdm, Unshackle 6), which needs no mapping
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "No CDM for X")
    config = sync.read_file()
    show = {"service": "X", "title": "t"}
    try:
        sync.download_request(show, config, "S01E01", tmp_path)
        raise AssertionError("refused")
    except ValueError as e:
        assert "No CDM" in str(e)
    request = sync.download_request({**show, "options": {"--cdm": "my_l3"}}, config, "S01E01", tmp_path)
    assert request["cdm"] == "my_l3"


def test_orig_in_the_accepted_audio_is_the_series_original_language(tmp_path, monkeypatch):
    # "orig, fr" for every series: an anime takes ja or fr, a French series fr; Sonarr not saying it (v3): orig left out
    sync = load(tmp_path, monkeypatch)
    config = {"settings": {"audio_accept": "orig, fr"}}
    assert sync.accepted_audio({}, config, {"originalLanguage": {"id": 8, "name": "Japanese"}}) == ["ja", "fr"]
    assert sync.accepted_audio({}, config, {"originalLanguage": {"id": 2, "name": "French"}}) == ["fr"]
    assert sync.accepted_audio({}, config, {"originalLanguage": {"name": "Portuguese (Brazil)"}}) == ["pt-br", "fr"]
    assert sync.accepted_audio({}, config, {}) == ["fr"]
    assert sync.speaks({"ja"}, sync.accepted_audio({}, config, {"originalLanguage": {"name": "Japanese"}}))


def test_service_options_go_under_service_params(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "dl_config", lambda: {})
    show = {"service": "AMZN", "title": "x", "options": {"--remote": True}, "service_options": {"-B": True}}
    payload = sync.download_request(show, {}, "S01E01", tmp_path / "out")
    assert payload["service_params"] == {"b": True} and payload["remote"] is True  # serve hands a remote server only these
    assert "service_params" not in sync.options.command_line(payload)
    local = sync.download_request({**show, "options": {}}, {}, "S01E01", tmp_path / "out")
    assert local["service_params"] == {"b": True} and "b" not in local  # the same without --remote


def test_a_service_profile_is_not_the_account_profile(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "dl_config", lambda: {})
    monkeypatch.setattr(sync, "service_entry", lambda tag, config=None: {"tag": tag, "cli_params": [
        {"kind": "option", "name": "profile", "opts": ["-p", "--profile"], "type": "text"}]})
    show = {"service": "NF", "title": "https://www.netflix.com/title/1", "service_options": {"--profile": "PRK_DO"}}
    payload = sync.download_request(show, {}, "S01E01", tmp_path / "out")
    assert "profile" not in payload and payload["service_params"] == {"profile": "PRK_DO"}  # not an account named PRK_DO
    line = sync.options.command_line(payload)
    assert line.index("--profile PRK_DO") > line.index(" NF ")  # after the service: its option, not dl's
    assert sync.serve_params(show, {})["service_params"] == {"profile": "PRK_DO"}


def test_a_retry_goes_before_the_episodes_still_to_come(tmp_path, monkeypatch):
    # In its job, a retried episode is next; on its own, it gets the first slot free, the job running lending its own
    import threading, time
    sync = load(tmp_path, monkeypatch)
    started = []

    def download(payload, run=None):
        sx = payload["wanted"][0]
        started.append(sx)
        if sx == "S02E06":  # S02E05 failed: retried while S02E07 and S02E08 wait
            assert sync.add_to_job(run.card["batch"], episode(111, 2, 5), {"service": "RTLP"}, first=True)
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, n) for n in (5, 6, 7, 8)], manual=True, kind="manual")
    assert started == ["S02E05", "S02E06", "S02E05", "S02E07", "S02E08"]

    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    order = []

    class Run:
        def __init__(self, batch, n, kind="manual"): self.card, self.id = {"batch": batch, "kind": kind}, f"{batch}-{n}"
        def say(self, text): pass

    def job(batch, episodes):
        sync.number_job(batch)
        for n in range(1, episodes + 1):
            with sync.download_slot("", Run(batch, n)):
                order.append(f"{batch}{n}")
                time.sleep(.05)
            time.sleep(.02)
        sync.release_job(batch)

    def other(name, kind):
        with sync.download_slot("", Run(None, name, kind)):
            order.append(name)

    a = threading.Thread(target=job, args=("A", 3)); a.start(); time.sleep(.01)
    b = threading.Thread(target=job, args=("B", 1)); b.start(); time.sleep(.01)
    r = threading.Thread(target=other, args=("R", "retry")); r.start()
    for t in (a, b, r): t.join()
    assert order == ["A1", "R", "A2", "A3", "B1"]  # the retry between two of A's episodes, A still before B
    assert sync.slot_jobs[""] == [] and not sync.slot_line.get("")


def test_a_proxy_that_fails_is_tried_again_then_its_job_pauses(tmp_path, monkeypatch):
    # nordvpn:fr gives another server at each try: tried again at once, 3 times; past that, the error says so
    sync = load(tmp_path, monkeypatch)
    tries, waits = [], []
    proxy = "The proxy for this session failed: Proxy check failed: no IP lookup got through the proxy (ProxyError)."

    def job(payload, run=None):
        tries.append(1)
        if len(tries) < 3:
            raise sync.JobFailed("x", "failed", proxy)
        return ["/downloads/x.mkv"]

    monkeypatch.setattr(sync, "run_job", job)
    assert sync.run_job_retrying({}, sleep=waits.append) == ["/downloads/x.mkv"] and waits == [5, 5]

    tries.clear(); waits.clear()
    monkeypatch.setattr(sync, "run_job", lambda payload, run=None: (tries.append(1), (_ for _ in ()).throw(sync.JobFailed("x", "failed", proxy)))[1])
    try:
        sync.run_job_retrying({}, sleep=waits.append)
        assert False, "it should give up"
    except sync.JobFailed as e:
        assert e.proxy_down and len(tries) == 1 + sync.PROXY_RETRIES


def test_a_job_pauses_when_its_proxy_keeps_failing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    paused, said = [], []

    def download(payload, run=None):
        e = sync.JobFailed("x", "failed", "Server error [INVALID_PROXY]: Proxy check failed: no IP lookup got through the proxy")
        e.proxy_down = True
        raise e

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message, **k: said.append(title))
    monkeypatch.setattr(sync, "pause_job", lambda batch, pause: paused.append((batch, pause)))  # not a real pause: the test would wait
    sync.sync(sync.read_file(), {}, [episode(111, 2, n) for n in (5, 6)], manual=True, kind="manual")
    assert paused and paused[0][1] is True and any("Job paused: the proxy failed" in t for t in said)


def test_a_video_track_says_its_codec(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.codec_in("Black.Clover.S01E20.MULTi.NF.1080p.WEB.H265.AAC2.0-TiNA.mkv") == "H.265"
    assert sync.codec_in("Ranma.S03E01.MULTi.NF.1080p.WEB.H.264.AAC2.0-TiNA.mkv") == "H.264" and sync.codec_in("Show.S01E01.mkv") == ""
    assert sync.with_codec("video 1080p SDR", "H.265") == "video 1080p SDR H.265"
    assert sync.with_codec("Part 2 · video 1080p SDR", "H.264") == "Part 2 · video 1080p SDR H.264"
    assert sync.with_codec("audio fr 2.0", "H.265") == "audio fr 2.0" and sync.with_codec("video 1080p SDR", "") == "video 1080p SDR"


def test_the_next_episode_of_an_evening_is_tried_after_its_airing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    episodes = [{"id": n, "seriesId": 7, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": at}
                for n, at in ((1, "2026-10-06T19:00:00Z"), (2, "2026-10-13T19:00:00Z"), (3, "2026-10-13T19:00:00Z"))]
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: episodes)
    show = {"release_time": "21:10", "release_gap": 50}
    assert [sync.release_slot(show, e).isoformat() for e in episodes] == [
        "2026-10-06T21:10:00+02:00", "2026-10-13T21:10:00+02:00", "2026-10-13T22:00:00+02:00"]
    assert sync.release_slot({"release_time": "21:10"}, episodes[2]).isoformat() == "2026-10-13T21:10:00+02:00"  # no gap: together


def test_an_episode_serve_finds_no_title_for_is_not_out_yet(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)

    def refused(*_, **__):  # serve after 6.0.0, the episode not on the service yet
        raise sync.UnshackleError("unshackle serve: No titles found matching wanted criteria (ref 4d8140)")
    monkeypatch.setattr(sync, "run_job", refused)
    assert sync.run_job_retrying({"service": "DSNP"}, sleep=lambda _: None) == []


def test_a_failure_that_says_nothing_shows_the_last_error_logged(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    job = {"status": "failed", "error_message": "Download failed with exit code 1",
           "log": ["Downloading", "PermissionError: [Errno 13] Permission denied: '/config/cache/AMZN/titles_1.json'", "Exiting"]}
    assert sync.job_cause(job).startswith("PermissionError: [Errno 13] Permission denied")
    job = {"status": "failed", "error_message": "Download failed with exit code 1",
           "error_details": "requests.exceptions.ProxyError: HTTPSConnectionPool(host='x', port=443): Max retries exceeded"}
    assert sync.job_cause(job).startswith("ProxyError: HTTPSConnectionPool")
    assert sync.job_cause({"status": "failed", "error_message": "Download failed with exit code 1"}) == "Download failed with exit code 1"
    assert sync.job_cause({"status": "failed", "error_message": "User is not entitled"}) == "User is not entitled"


def test_a_ladder_that_trusts_its_steps_tries_a_codec_the_listing_lacks(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["quality_ladders"] = [{"name": "AV1", "blind": True, "steps": [{"codec": "AV1", "range": "SDR", "min": 1080, "max": 1080}]}]
    config["series"][111]["ladder"] = "AV1"
    # the listing comes back in H.264 only (serve does not pass the codec on to the service)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [{"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert [(d["quality"], d["vcodec"], d["range"]) for d in downloads] == [([1080], ["AV1"], ["SDR"])]
    # an unlisted step above a listed one goes first: H.265, not the H.264 step under it
    config["quality_ladders"][0]["steps"] = [{"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080}, {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert downloads[-1]["vcodec"] == ["HEVC"]
    del downloads[1:]
    config["quality_ladders"][0]["steps"] = [{"codec": "AV1", "range": "SDR", "min": 1080, "max": 1080}]
    del config["quality_ladders"][0]["blind"]
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert len(downloads) == 1  # without it: nothing outside what the service lists


def test_after_download_posts_the_episode_and_its_file_for_a_script(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    from types import SimpleNamespace
    sent = []
    monkeypatch.setattr(sync.requests, "post", lambda url, json=None, timeout=None: sent.append((url, json)) or SimpleNamespace(raise_for_status=lambda: None))
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: {"episodeFileId": 9} if path.startswith("episode/") else {"path": "/tv/Show/Season 2/Show.S02E05.mkv"})
    run = SimpleNamespace(id="r1", card={"sxxeyy": "S02E05"})
    ep = {**episode(111, 2, 5), "title": "Pilot"}
    sync.SETTINGS["after_download_url"] = ""
    sync.after_download(ep, {"service": "RTLP"}, run, [], True)
    assert sent == []  # not set: nothing sent
    sync.SETTINGS["after_download_url"] = "http://hook/done"
    sync.after_download(ep, {"service": "RTLP"}, run, [], True)
    for t in sync.threading.enumerate():
        if t.name == "after-download":
            t.join(5)
    url, body = sent[0]
    assert url == "http://hook/done" and body["imported"] is True and body["service"] == "RTLP"
    assert body["episode"]["code"] == "S02E05" and body["series"]["tvdbId"] == 111
    assert body["files"] == [{"path": "/tv/Show/Season 2/Show.S02E05.mkv", "name": "Show.S02E05.mkv"}]


def test_another_sonarrs_copies_take_the_service_options_the_series_adds_for_it(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = {"series": {1: {"service": "AMZN", "options": {"--quality": "1080"}, "service_options": {"--tier": "x"},
                             "sonarrs": {"4K": {"options": {"--quality": "2160"}, "service_options": {"--profile-name": "uhd"}}}}}}
    got = sync.instance_config({"name": "4K", "quality_ladder": ""}, config)["series"][1]
    assert got["options"] == {"--quality": "2160"} and got["service_options"] == {"--tier": "x", "--profile-name": "uhd"}
    assert sync.instance_config({"name": "AV1", "quality_ladder": ""}, config)["series"][1]["service_options"] == {"--tier": "x"}
