import asyncio
import importlib
import json
import shutil
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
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


def write_authentication_setups(sync, sessions):
    sync._write_authentication_checkpoint(sessions, sync._read_authentication_cleanups())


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

    responses.add_callback(responses.GET, f"{SONARR}/api/v5/manualimport", callback=callback)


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
    responses.post(f"{SONARR}/api/v5/command", json={"id": 1})
    responses.get(f"{SONARR}/api/v5/command/1", json={"id": 1, "status": status, "message": "Import failed: disk full" if status != "completed" else "Completed"})

    def episode_now(request):
        imported = any(c.request.method == "POST" and c.request.url == f"{SONARR}/api/v5/command" for c in responses.calls)
        state = {"hasFile": has_file, "episodeFileId": 900 if has_file else 0} if imported else (before or {"hasFile": False, "episodeFileId": 0})
        return 200, {}, json.dumps(state)
    responses.add_callback(responses.GET, re.compile(re.escape(SONARR) + r"/api/v5/episode/\d+$"), callback=episode_now)


def commands():
    return [json.loads(c.request.body) for c in responses.calls if c.request.url == f"{SONARR}/api/v5/command"]


@responses.activate
def test_downloads_mapped_episodes_and_imports_them_by_id(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    records = [episode(111, 2, 5), episode(111, 2, 6), episode(999, 1, 1)]  # 999 is not mapped
    responses.get(f"{SONARR}/api/v5/calendar", json=records)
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
def test_maps_the_season_joins_parts_and_renames_after_sonarr(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(f"series:\n  222: {{service: MLT, title: https://mlt/koh, since: '{SINCE}', season_map: {{34: 29}}}}\n")
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(222, 34, 5, title="Koh-Lanta")])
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
    responses.get(f"{SONARR}/api/v5/calendar", json=records)
    responses.get(f"{SONARR}/api/v5/episode", json=[records[0]])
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
    responses.get(f"{SONARR}/api/v5/episode", json=[ep])
    responses.get(f"{SONARR}/api/v5/episodefile/77", json={"quality": {"quality": {"id": 3, "name": "WEBDL-1080p"}}})
    # Profile, lowest first: HDTV-720p, then a WEB 1080p group, then WEBDL-2160p
    responses.get(f"{SONARR}/api/v5/qualityprofile/1", json={"items": [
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

    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: {
        "status": "failed", "error_message": "No such title", "error_code": "NOT_FOUND",
    })
    try:
        sync.run_job({}, poll=0)
        raise AssertionError("expected JobFailed")
    except sync.JobFailed as e:
        assert "No such title" in str(e)
        assert e.error_code == "NOT_FOUND"


@responses.activate
def test_history_has_the_download_and_the_episode_not_out_yet(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    records = [episode(111, 2, 5), episode(111, 2, 6)]
    responses.get(f"{SONARR}/api/v5/calendar", json=records)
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
    assert payload["quality"] == [1080]  # and DownStream's options over both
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
        r.get(f"{SONARR}/api/v5/calendar", json=records)
        r.post(re.compile(re.escape(WEBHOOK)))

        def fail(payload, run_=None):
            raise sync.JobFailed("all of it", "failed", sync.job_cause(job))

        monkeypatch.setattr(sync, "run_job", fail)
        assert sync.main() == 1
        [message] = [as_text(c.request.body) for c in r.calls if c.request.url.split("?")[0] == WEBHOOK]
    assert "en not found in tracks" in message and "Service: RTLP" in message and "Stdout" not in message
    assert sync.seen_by("sonarr_downloads", sync.episode_folder(records[0])) == "/Syno/0.Temp/unshackle-111-S02E05"


def test_a_failure_cause_uses_the_final_traceback_reason(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    cause = sync.job_cause({
        "error_message": "Traceback (most recent call last):\n  File \"provider.py\", line 10, in login\n"
                         "ValueError: HAYU Invalid Token (ref ef1b9f)",
    })
    assert cause == "HAYU Invalid Token (ref ef1b9f)"
    assert "Traceback" not in cause and "ValueError" not in cause


def test_a_failure_cause_uses_the_last_chained_exception(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    cause = sync.job_cause({
        "error_message": "Traceback (most recent call last):\nValueError: login rejected\n\n"
                         "The above exception was the direct cause of the following exception:\n\n"
                         "Traceback (most recent call last):\nDownloadFailed: catalogue unavailable",
    })
    assert cause == "catalogue unavailable"


def test_a_failure_cause_keeps_multiline_provider_guidance(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    cause = sync.job_cause({
        "error_message": "Traceback (most recent call last):\nDownloadFailed: pairing required\n"
                         "Open the service and approve this device.",
    })
    assert cause == "pairing required\nOpen the service and approve this device."


def test_a_failure_cause_stops_before_worker_output(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    cause = sync.job_cause({
        "error_message": "Traceback (most recent call last):\nDownloadFailed: pairing required\n"
                         "Open the service and approve this device.\n"
                         "Worker failed with error: pairing required",
    })
    assert cause == "pairing required\nOpen the service and approve this device."


def test_a_failure_cause_never_returns_an_empty_traceback_reason(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    cause = sync.job_cause({
        "error_message": "Traceback (most recent call last):\nDownloadFailed:   ",
    })
    assert cause == "failed"


def test_a_new_run_is_active_before_its_card_is_on_disk(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.EpisodeRun, "active", set())
    seen = []
    save = sync.EpisodeRun.save
    monkeypatch.setattr(sync.EpisodeRun, "save", lambda self: (seen.append(self.id in sync.EpisodeRun.active), save(self))[1])
    sync.EpisodeRun(episode(111, 2, 5), {"service": "RTLP"}, "manual", "S02E05")
    assert seen and all(seen)  # the history's Delete and Clear skip active runs, so a card is never removable while being born


def test_a_run_whose_first_card_cannot_be_saved_is_not_left_active(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.EpisodeRun, "active", set())
    monkeypatch.setattr(sync.EpisodeRun, "save", lambda self: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        sync.EpisodeRun(episode(111, 2, 5), {"service": "RTLP"}, "manual", "S02E05")
    assert sync.EpisodeRun.active == set()  # active, it would be kept from Delete and Clear for good


def test_a_run_redacts_credentials_before_saving_a_failure(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RTLP"}, "manual", "S02E05")
    run.say("X-Secret-Key: example-sensitive-value")
    sync.trace("X-Secret-Key: example-sensitive-value")
    run.finish(
        "failed",
        "GET https://provider.invalid/play?access_token=private&language=en",
        "Authorization: Bearer also-private",
    )
    sent = []
    monkeypatch.setattr(sync, "deliver", lambda settings, level, title, message, details=None: sent.append(message) or True)
    sync.notify({}, "error", "Failed", "X-Secret-Key: example-sensitive-value")
    card = json.loads((tmp_path / "runs" / f"{run.id}.json").read_text())
    assert "example-sensitive-value" not in (tmp_path / "runs" / f"{run.id}.log").read_text()
    assert sync.read_inbox()["items"][0]["message"] == "X-Secret-Key: ***"
    assert sent == ["X-Secret-Key: ***"]
    assert card["cause"].endswith("access_token=***&language=en")
    assert card["detail"] == "Authorization: Bearer ***"


def test_log_in_inside_an_ordinary_word_is_not_a_login_failure():
    from unshacklarr.sync import login_failure
    assert not login_failure("Title not found in the catalog index")
    assert not login_failure("could not assign in time")
    assert not login_failure("Failed while signing the manifest") and not login_failure("logins table is empty")
    assert login_failure("Please log in again") and login_failure("You must sign in first") and login_failure("login required")


def test_http_context_does_not_turn_a_server_permission_failure_into_a_login_failure():
    from unshacklarr.sync import login_failure
    assert not login_failure("Unshackle: HTTP 403: Unshackle refuses to pick the requested CDM")
    assert not login_failure("Unshackle: HTTP 401: Unshackle rejected the internal API key. Check Settings › Connections › Unshackle.")
    assert login_failure("HAYU through Unshackle: HTTP 403: Forbidden")
    assert login_failure("HAYU through Unshackle: HTTP 401: Authentication failed: Invalid token")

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
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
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
            sync.unqueued.add((run.card["batch"], 206))  # S02E06 taken out of the queue from Activity
        if payload["wanted"][0] == "S02E07":  # then the whole job stopped: its queued ones cancelled
            for i, card in list(sync.waiting.items()):
                if card.get("batch") == run.card["batch"]:
                    sync.waiting.pop(i)
                    sync.unqueued.add((run.card["batch"], i))
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(sync.read_file(), {}, [episode(111, 2, n) for n in (5, 6, 7, 8)], manual=True, kind="manual")
    assert started == ["S02E05", "S02E07"]  # S02E06 skipped, S02E08 never started
    assert not sync.unqueued and not sync.waiting
    sync.cancel_queued({"id": "waiting-208", "series": "Show", "tvdbId": 111, "sxxeyy": "S02E08", "batch": "b", "waiting": True, "outcome": "running"})
    kept = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*S02E08.json")]
    assert [(c["outcome"], c["batch"], "waiting" in c, bool(c["ended"])) for c in kept] == [("cancelled", "b", False, True)]  # still in its job


def test_an_episode_taken_out_of_one_job_is_still_downloaded_by_another(tmp_path, monkeypatch):
    # Taken out of job A's queue, then downloaded on its own: that download happens, and A still skips it
    sync = load(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: started.append(payload["wanted"][0]))
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "finish_download", lambda *a, **k: None, raising=False)
    sync.waiting[205] = {"batch": "20261122-100000-aaaaaa", "tvdbId": 111, "sxxeyy": "S02E05"}
    assert sync.take_out(205)
    sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert started == ["S02E05"]
    assert ("20261122-100000-aaaaaa", 205) in sync.unqueued  # job A, reaching it, still skips it
    sync.unqueued.clear()


def test_a_cancelled_episode_queued_again_keeps_its_place_or_goes_last(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    started = []

    def download(payload, run=None):
        sx, batch = payload["wanted"][0], run.card["batch"]
        started.append(sx)
        if sx == "S02E05":  # S02E06 and S02E07 cancelled, then S02E06 queued again before its turn
            for i in (206, 207):
                sync.waiting.pop(i)
                sync.unqueued.add((batch, i))
            assert sync.add_to_job(batch, episode(111, 2, 6), {"service": "RTLP"})
        if sx == "S02E08":  # S02E07, skipped by now, queued again: it goes last
            assert sync.add_to_job(batch, episode(111, 2, 7), {"service": "RTLP"}) and 207 in sync.waiting
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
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
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    job = threading.Thread(target=sync.sync, args=(sync.read_file(), {}, [episode(111, 2, 5), episode(111, 2, 6)]), kwargs={"manual": True, "kind": "manual"})
    job.start()
    time.sleep(1.5)
    assert started == ["S02E05"] and sync.waiting[206]["paused"]  # paused: S02E06 waits
    sync.pause_job(next(iter(sync.running_jobs)), False)
    job.join(5)
    assert started == ["S02E05", "S02E06"] and not sync.paused_jobs


def test_a_job_paused_during_its_last_episode_ends(tmp_path, monkeypatch):
    import threading
    sync = load(tmp_path, monkeypatch)
    started = []

    def download(payload, run=None):
        started.append(payload["wanted"][0])
        if len(started) == 2:  # paused during the last episode: nothing is left to wait for
            sync.pause_job(run.card["batch"], True)
        raise sync.UnshackleError("no such title")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    job = threading.Thread(target=sync.sync, args=(sync.read_file(), {}, [episode(111, 2, 5), episode(111, 2, 6)]),
                           kwargs={"manual": True, "kind": "manual"}, daemon=True)
    job.start()
    job.join(3)
    ended = not job.is_alive()
    sync.paused_jobs.clear()  # lets a job that still waits finish, whatever the assertions say
    job.join(5)
    assert started == ["S02E05", "S02E06"] and ended and not sync.running_jobs and not sync.paused_jobs


def test_an_episode_queued_into_a_paused_job_is_handed_out_after_resume(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    first, second, added = episode(111, 2, 5), episode(111, 2, 6), episode(111, 2, 7)
    episodes = [first, second]
    monkeypatch.setitem(sync.running_jobs, "J", {"episodes": episodes, "stubs": {}, "closed": False, "replace": False})
    monkeypatch.setitem(sync.batch_jobs, "J", [sync.running_jobs["J"]])
    taken, sleeps = [], []
    handed = sync.job_episodes(episodes, "J")
    taken.append(next(handed))
    sync.paused_jobs.add("J")

    def sleep(seconds):  # while it waits: an episode is queued into the job, then the job is resumed
        sleeps.append(seconds)
        if len(sleeps) == 1:
            episodes.append(added)
        if len(sleeps) == 2:
            sync.paused_jobs.discard("J")

    monkeypatch.setattr(sync.time, "sleep", sleep)
    taken.extend(handed)
    assert [ep["id"] for ep in taken] == [205, 206, 207] and len(sleeps) == 2
    assert sync.running_jobs["J"]["closed"]


def test_a_retry_into_a_job_whose_other_sync_ended_goes_next_not_behind(tmp_path, monkeypatch):
    # A retry with another Replace ran beside the job under its batch, the job going on meanwhile: once the retry
    # ends, a retry accepted into the job goes right after the episode it is on, never before it (then skipped)
    sync = load(tmp_path, monkeypatch)
    episodes = [episode(111, 2, 5), episode(111, 2, 6), episode(111, 2, 7)]
    job = {"episodes": episodes, "stubs": {}, "closed": False, "replace": False}
    retry = {"episodes": [], "stubs": {}, "closed": False, "replace": True}
    monkeypatch.setitem(sync.batch_jobs, "J", [job])
    monkeypatch.setitem(sync.running_jobs, "J", job)
    handed = sync.job_episodes(episodes, "J")
    taken = [next(handed)]
    sync.batch_jobs["J"].append(retry)  # the retry starts: the running one under the batch
    sync.running_jobs["J"] = retry
    taken.append(next(handed))
    sync.batch_jobs["J"].remove(retry)  # and ends: the job is the running one again
    sync.running_jobs["J"] = job
    assert sync.add_to_job("J", episode(111, 2, 8), {"service": "NF"}, first=True)
    taken.extend(handed)
    assert [ep["id"] for ep in taken] == [205, 206, 208, 207]
    assert job["closed"] and not retry["closed"]


def test_a_discord_card_has_colour_fields_and_poster():
    from unshacklarr import sync
    card = sync.discord_payload("success", "Downloaded: Show S02E05", "Imported by Sonarr.",
                                {"service": "RMCP", "size": "1.4 GB", "took": "38 s", "poster": "https://img/p.jpg"})["embeds"][0]
    assert (card["author"]["name"], card["title"], card["color"]) == ("Downloaded", "Show S02E05", 0x3FB97A)
    assert [(f["name"], f["value"]) for f in card["fields"]] == [("Service", "RMCP"), ("Size", "1.4 GB"), ("Took", "38 s")]
    assert card["thumbnail"]["url"] == "https://img/p.jpg"
    assert "fields" not in sync.discord_payload("error", "DownStream sync stopped", "boom")["embeds"][0]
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
    # If probing a part times out while verifying codec_private_data, the joined file is still cleaned up
    def failing_run(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            raise RuntimeError("mkvmerge timed out")
        return run(cmd)
    monkeypatch.setattr(sync.subprocess, "run", failing_run)
    split_episode(tmp_path / "ep3", ["One", "Two"])
    try:
        sync.finalize(tmp_path / "ep3", "S01E05", "Show")
        raise AssertionError("timeout in same_video should propagate")
    except RuntimeError as e:
        assert "timed out" in str(e)
    assert len(list((tmp_path / "ep3").iterdir())) == 2


@responses.activate
def test_an_import_sonarr_did_not_do_is_an_import_left_to_do(tmp_path, monkeypatch):
    # Downloaded whole, only Sonarr's import failed: not a failed download, an import to do (by mj23au, #10)
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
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
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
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
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def refused(payload, run=None):
        raise sync.JobFailed("x", "failed", "series/1 failed: 401 Unauthorized")

    monkeypatch.setattr(sync, "run_job", refused)
    assert sync.main() == 1
    [message] = discord_messages()
    assert "Sign-in failed on RTLP: Show S02E05" in message and "Settings › Services & Devices › Services" in message
    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert "auth_failures" not in card  # free text alone is not retained as classified authentication evidence


@responses.activate
def test_a_classified_login_failure_is_kept_as_authentication_evidence(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def refused(payload, run=None):
        raise sync.JobFailed("refused", "failed", "Authentication failed", error_code="AUTH_FAILED")

    monkeypatch.setattr(sync, "run_job", refused)
    assert sync.main() == 1
    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert set(card["auth_failures"]) == {"RTLP"}


def test_local_finishing_does_not_turn_a_failed_provider_attempt_into_validation(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    card = {
        "service": "RTLP",
        "backend": "vpn",
        "outcome": "downloaded",
        "ended": "2026-11-14T01:00:00+00:00",
        "auth_failures": {"RTLP": "2026-11-14T00:59:00+00:00"},
        "auth_failure_backends": {"RTLP": "vpn"},
    }

    assert sync.authentication_validations(card) == {}


def test_a_classified_programme_lookup_failure_is_kept_as_authentication_evidence(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["programmes"] = True
    error = sync.UnshackleError("Authentication failed")
    error.error_code = "AUTH_FAILED"
    monkeypatch.setattr(sync, "backend_for", lambda *args: type("Backend", (), {"name": "vpn"})())
    monkeypatch.setattr(sync, "programme_for", lambda *args: (_ for _ in ()).throw(error))
    monkeypatch.setattr(sync, "notify", lambda *args, **kwargs: None)

    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")

    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert set(card["auth_failures"]) == {"RTLP"}
    assert card["auth_failure_backends"] == {"RTLP": "vpn"}


def test_a_classified_language_preflight_failure_is_kept_as_authentication_evidence(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["audio_accept"] = "fr"
    error = sync.UnshackleError("Authentication failed")
    error.error_code = "AUTH_FAILED"
    monkeypatch.setattr(sync, "list_tracks", lambda *args, **kwargs: (_ for _ in ()).throw(error))
    monkeypatch.setattr(
        sync,
        "run_job_retrying",
        lambda *args, **kwargs: (_ for _ in ()).throw(sync.JobFailed("No manifest")),
    )
    monkeypatch.setattr(sync, "notify", lambda *args, **kwargs: None)

    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")

    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert set(card["auth_failures"]) == {"RTLP"}


def test_track_preflight_uses_the_selected_backend(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)

    class Backend:
        name = "selected"

        def services(self):
            return [{"tag": "RTLP", "cli_params": []}]

        def call(self, method, path, json=None):
            return {"episodes": [{"audio": [{"language": "fr"}]}]}

    backend = Backend()
    monkeypatch.setattr(sync, "backend_for", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("reselected")))

    episodes = sync.list_tracks(
        {"service": "RTLP"},
        {},
        {"service": "RTLP", "wanted": ["S02E05"]},
        backend=backend,
    )

    assert episodes == [{"audio": [{"language": "fr"}]}]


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
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "Film.mkv").write_bytes(b"x")
    (tmp_path / "unshackle-111-S02E08").symlink_to(tmp_path / "elsewhere", target_is_directory=True)  # named like ours
    assert [l["folder"] for l in sync.leftovers()] == ["unshackle-111-S02E05", "unshackle-111-S02E06"]
    try:
        sync.leftover_path("unshackle-111-S02E08")  # nor imported, nor deleted through, by its name
        raise AssertionError("a linked folder was taken for a waiting one")
    except RuntimeError:
        pass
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    sync.sync(config, {}, [ep], manual=True, kind="manual")
    assert started == [["S02E05"]]  # downloaded again, not refused

    # a link named like the episode's folder (another writer of the shared folder): not a download that waits, nor
    # one downloaded through; the link alone goes, never what it points to (#117)
    import shutil
    shutil.rmtree(tmp_path / "unshackle-111-S02E05", ignore_errors=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "Film.mkv").write_bytes(b"keep me")
    (tmp_path / "unshackle-111-S02E05").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    sync.sync(config, {}, [ep], manual=True, kind="manual")
    assert started == [["S02E05"], ["S02E05"]] and not (tmp_path / "unshackle-111-S02E05").is_symlink()
    assert (tmp_path / "elsewhere" / "Film.mkv").read_bytes() == b"keep me"


def test_approval_details_are_transient_isolated_and_never_saved(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    first = sync.EpisodeRun(episode(111, 2, 5), {"service": "DSNP"}, "auto")
    second = sync.EpisodeRun(episode(112, 1, 1), {"service": "HMAX"}, "auto")
    first.set_approval({"message": "Open https://example.invalid/pair and enter PAIR-CODE"})
    second.set_approval({"message": "Approve SECOND-CODE on the other device"})

    assert sync.EpisodeRun.approvals() == [
        {"run": first.id, "service": "DSNP", "message": "Open https://example.invalid/pair and enter PAIR-CODE"},
        {"run": second.id, "service": "HMAX", "message": "Approve SECOND-CODE on the other device"},
    ]
    persisted = "".join(path.read_text(errors="replace") for path in tmp_path.rglob("*") if path.is_file())
    assert "PAIR-CODE" not in persisted and "SECOND-CODE" not in persisted

    first.set_approval(None)
    first.finish("failed")
    assert sync.EpisodeRun.approvals() == [
        {"run": second.id, "service": "HMAX", "message": "Approve SECOND-CODE on the other device"}
    ]
    second.finish("cancelled")
    assert sync.EpisodeRun.approvals() == []


def test_job_approval_is_visible_only_while_the_job_waits(tmp_path, monkeypatch):
    import contextlib

    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "DEBUG", True)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "DSNP"}, "manual")
    seen = []
    polls = iter([
        {"status": "downloading", "approval": {
            "message": "Open https://example.invalid/pair and enter TRANSIENT-CODE",
        }, "log_count": 1, "log": ["INFO Code: TRANSIENT-CODE"]},
        {"status": "failed", "error_message": "Pairing timed out", "worker_stderr": "TRANSIENT-CODE was refused"},
    ])

    class Serve:
        name = ""

        def download(self, payload):
            return "job"

        def job(self, job_id):
            return next(polls)

        def cancel(self, job_id):
            pass

    monkeypatch.setattr(sync, "backend_named", lambda name: Serve())
    monkeypatch.setattr(sync, "download_slot", lambda name, active_run: contextlib.nullcontext())
    monkeypatch.setattr(sync.time, "sleep", lambda seconds: seen.extend(sync.EpisodeRun.approvals()))

    with pytest.raises(sync.JobFailed) as caught:
        sync.run_job({}, run, poll=0)
    assert seen == [{"run": run.id, "service": "DSNP",
                     "message": "Open https://example.invalid/pair and enter TRANSIENT-CODE"}]
    assert sync.EpisodeRun.approvals() == []
    persisted = "".join(path.read_text(errors="replace") for path in tmp_path.rglob("*") if path.is_file())
    assert "TRANSIENT-CODE" not in persisted
    assert "TRANSIENT-CODE" not in str(caught.value)
    run.finish("failed")


def test_job_authentication_is_run_owned_transient_and_terminal_only_on_disk(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    first = sync.EpisodeRun(episode(111, 2, 5), {"service": "HMAX"}, "manual")
    second = sync.EpisodeRun(episode(112, 1, 1), {"service": "AMZN"}, "manual")
    first.set_authentication({"state": "waiting", "method": "pairing"})
    second.set_authentication({"state": "renewing", "method": "pairing"})

    assert sync.EpisodeRun.authentications() == [
        {"run": first.id, "service": "HMAX", "observation": {"state": "waiting", "method": "pairing"}},
        {"run": second.id, "service": "AMZN", "observation": {"state": "renewing", "method": "pairing"}},
    ]
    cards = [json.loads(path.read_text()) for path in (tmp_path / "runs").glob("*.json")]
    assert all("authentication" not in card for card in cards)

    first.set_authentication({"state": "authenticated", "method": "pairing"})
    assert sync.EpisodeRun.authentications() == [
        {"run": second.id, "service": "AMZN", "observation": {"state": "renewing", "method": "pairing"}}
    ]
    assert first.card["authentication"] == {"state": "authenticated", "method": "pairing"}

    first.finish("downloaded")
    second.finish("failed")
    assert sync.EpisodeRun.authentications() == []
    persisted = json.loads((tmp_path / "runs" / f"{first.id}.json").read_text())
    assert persisted["authentication"] == {"state": "authenticated", "method": "pairing"}


def test_identical_terminal_authentication_snapshots_do_not_rewrite_the_run_card(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "HMAX"}, "manual")
    original_save = run.save
    saves = []
    monkeypatch.setattr(
        run,
        "save",
        lambda: saves.append(dict(run.card["authentication"])),
    )

    for _ in range(20):
        run.set_authentication({"state": "authenticated", "method": "pairing"})
    run.set_authentication({"state": "authenticated", "method": "cookies"})

    assert saves == [
        {"state": "authenticated", "method": "pairing"},
        {"state": "authenticated", "method": "cookies"},
    ]
    run.save = original_save
    run.finish("downloaded")


def test_follow_job_publishes_redacted_authentication_and_clears_it_at_terminal(tmp_path, monkeypatch):
    import contextlib

    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "HMAX"}, "manual")
    seen = []
    polls = iter(
        [
            {
                "status": "downloading",
                "authentication": {"state": "fallback", "method": "pairing", "next_method": "cookies", "failure": "authentication_rejected"},
            },
            {"status": "completed", "authentication": {"state": "authenticated", "method": "cookies"}},
        ]
    )

    class Serve:
        name = ""

        def download(self, payload):
            return "job"

        def job(self, job_id):
            return next(polls)

    monkeypatch.setattr(sync, "backend_named", lambda name: Serve())
    monkeypatch.setattr(sync, "download_slot", lambda name, active_run: contextlib.nullcontext())
    monkeypatch.setattr(sync.time, "sleep", lambda seconds: seen.extend(sync.EpisodeRun.authentications()))

    sync.run_job({}, run, poll=0)

    assert seen == [
        {
            "run": run.id,
            "service": "HMAX",
            "observation": {
                "state": "fallback",
                "method": "pairing",
                "next_method": "cookies",
                "failure": "authentication_rejected",
            },
        }
    ]
    assert sync.EpisodeRun.authentications() == []
    assert run.card["authentication"] == {"state": "authenticated", "method": "cookies"}
    run.finish("downloaded")


def test_follow_job_excludes_raw_authentication_from_debug_logs(tmp_path, monkeypatch):
    import contextlib

    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "DEBUG", True)
    traces = []
    monkeypatch.setattr(sync, "trace", lambda message, **kwargs: traces.append(message))
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "HMAX"}, "manual")

    class Serve:
        name = ""

        def download(self, payload):
            return "job"

        def job(self, job_id):
            return {
                "status": "completed",
                "authentication": {
                    "state": "authenticated",
                    "method": "cookies",
                    "provider_text": "RAW-AUTH-SECRET",
                },
            }

    monkeypatch.setattr(sync, "backend_named", lambda name: Serve())
    monkeypatch.setattr(sync, "download_slot", lambda name, active_run: contextlib.nullcontext())

    sync.run_job({}, run, poll=0)

    assert any('"status": "completed"' in trace for trace in traces)
    assert all("RAW-AUTH-SECRET" not in trace and '"authentication"' not in trace for trace in traces)


def test_authentication_setup_uses_the_control_titles_profile_and_proxy(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["service_defaults"] = {
        "RTLP": {"options": {"--profile": "viewer", "--proxy": "au"}},
    }
    config["series"][111]["service_options"] = {}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    created = []

    def create(method, path, **kwargs):
        created.append((method, path, kwargs))
        return {"session_id": "session-one", "status": "authenticating"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", create)

    sync.start_authentication_setup("RTLP")

    assert created == [
        (
            "POST",
            "/api/session/create",
            {
                "json": {
                    "service": "RTLP",
                    "title_id": "https://rtl/show",
                    "profile": "viewer",
                    "proxy": "au",
                }
            },
        )
    ]


def test_authentication_setup_uses_the_selected_backends_service_option_types(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["service_defaults"] = {
        "RTLP": {
            "backend": "configured",
            "service_options": {"--count": "7", "--ratio": "1.5"},
        },
    }
    config["series"][111]["service_options"] = {}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    created = []

    class Unavailable:
        def services(self):
            raise sync.UnshackleError("configured backend unavailable")

    class Selected:
        def services(self):
            return [
                {
                    "tag": "RTLP",
                    "cli_params": [
                        {"name": "count", "kind": "option", "opts": ["--count"], "type": "integer"},
                        {"name": "ratio", "kind": "option", "opts": ["--ratio"], "type": "float"},
                    ],
                }
            ]

        def call(self, method, path, **kwargs):
            created.append((method, path, kwargs))
            return {"session_id": "selected-session", "status": "authenticating"}

    sync.BACKENDS.update({"configured": Unavailable(), "selected": Selected()})

    sync.start_authentication_setup("RTLP", "selected")

    assert created == [
        (
            "POST",
            "/api/session/create",
            {
                "json": {
                    "service": "RTLP",
                    "title_id": "https://rtl/show",
                    "service_params": {"count": 7, "ratio": 1.5},  # a service's own options, apart (0c30234)
                }
            },
        )
    ]


def test_authentication_setup_restores_after_reload_and_keeps_approval_transient(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    created = []

    def create(method, path, **kwargs):
        created.append((method, path, kwargs))
        return {"session_id": "session-one", "status": "authenticating"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", create)
    assert sync.start_authentication_setup("RTLP") == {
        "service": "RTLP",
        "backend": "",
        "state": "authenticating",
    }
    assert created == [
        (
            "POST",
            "/api/session/create",
            {"json": {"service": "RTLP", "title_id": "https://rtl/show", "service_params": {"movie": True}}},
        )
    ]
    assert sync.AUTHENTICATION_SESSIONS_FILE.stat().st_mode & 0o777 == 0o600
    assert "https://rtl/show" not in sync.AUTHENTICATION_SESSIONS_FILE.read_text()

    sync = load(tmp_path, monkeypatch)
    fallback = {
        "state": "fallback",
        "method": "pairing",
        "next_method": "cookies",
        "failure": "authentication_rejected",
    }
    polls = iter(
        [
            {"status": "authenticating", "authentication": fallback, "approval": {"message": "Approve TRANSIENT-CODE"}},
            {"status": "authenticated", "authentication": {"state": "authenticated", "method": "cookies"}},
        ]
    )
    calls = []

    def poll(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "GET":
            return next(polls)
        assert method == "DELETE"
        return {"status": "ok"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", poll)
    [waiting] = sync.authentication_setups()
    assert waiting == {
        "service": "RTLP",
        "backend": "",
        "state": "fallback",
        "method": "pairing",
        "next_method": "cookies",
        "failure": "authentication_rejected",
        "approval": {"message": "Approve TRANSIENT-CODE"},
    }
    assert "TRANSIENT-CODE" not in sync.AUTHENTICATION_SESSIONS_FILE.read_text()

    [authenticated] = sync.authentication_setups()
    assert authenticated == {
        "service": "RTLP",
        "backend": "",
        "state": "authenticated",
        "method": "cookies",
        "fallback": fallback,
    }
    assert json.loads(sync.AUTHENTICATION_SESSIONS_FILE.read_text()) == {}
    assert calls == [
        ("GET", "/api/session/session-one/prompt", {"timeout": (2, 4)}),
        ("GET", "/api/session/session-one/prompt", {"timeout": (2, 4)}),
        ("DELETE", "/api/session/session-one", {"timeout": (2, 4)}),
    ]
    stored = sync.read_authentication_observations()[""]["RTLP"]
    assert stored["state"] == "validated"
    assert stored["authentication"] == {"state": "authenticated", "method": "cookies"}
    assert stored["fallback"] == fallback


def test_authentication_setup_uses_a_configured_programme_url_when_the_series_has_no_title(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)
    programme_url = "https://example.invalid/programmes/control"
    monkeypatch.setattr(
        sync,
        "read_file",
        lambda: {
            "series": {
                "1": {
                    "service": "RTLP",
                    "programmes": True,
                    "title": "",
                    "programme_map": {"S01E01": programme_url},
                }
            }
        },
    )
    calls = []
    monkeypatch.setattr(
        sync.UNSHACKLE,
        "call",
        lambda method, path, **kwargs: calls.append((method, path, kwargs))
        or {"session_id": "session-one"},
    )

    sync.start_authentication_setup("RTLP")

    assert calls == [
        (
            "POST",
            "/api/session/create",
            {"json": {"service": "RTLP", "title_id": programme_url}},
        )
    ]


def test_authentication_setup_reuses_concurrent_start_and_cancels_without_retaining_input(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    calls = []

    def call(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == "/api/session/create":
            return {"session_id": "session-one", "status": "authenticating"}
        return {"status": "accepted" if method == "POST" else "ok", "provider_text": "must not escape"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", call)
    first = sync.start_authentication_setup("RTLP")
    assert sync.start_authentication_setup("RTLP") == first
    assert sync.answer_authentication_setup("RTLP", "123456") == {"status": "accepted"}
    assert "123456" not in sync.AUTHENTICATION_SESSIONS_FILE.read_text()
    assert sync.cancel_authentication_setup("RTLP") == {
        "service": "RTLP",
        "backend": "",
        "state": "cancelled",
    }
    assert [item[:2] for item in calls] == [
        ("POST", "/api/session/create"),
        ("POST", "/api/session/session-one/prompt"),
        ("DELETE", "/api/session/session-one"),
    ]
    assert calls[1][2] == {"json": {"response": "123456"}}
    assert json.loads(sync.AUTHENTICATION_SESSIONS_FILE.read_text()) == {}


def test_authentication_setup_cancel_treats_a_missing_core_session_as_already_cancelled(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": "session-one"})
    sync.start_authentication_setup("RTLP")
    missing = sync.UnshackleError("gone")
    missing.status = 404
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(missing))

    assert sync.cancel_authentication_setup("RTLP") == {
        "service": "RTLP",
        "backend": "",
        "state": "cancelled",
    }
    assert sync._read_authentication_setups() == {}


def test_authentication_setup_cancel_orphans_cleanup_when_core_refuses_it(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": "session-one"})
    sync.start_authentication_setup("RTLP")
    unavailable = sync.UnshackleError("temporarily unavailable")
    unavailable.status = 503
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(unavailable))

    assert sync.cancel_authentication_setup("RTLP") == {
        "service": "RTLP",
        "backend": "",
        "state": "cancelled",
        "cleanup_pending": True,
    }
    assert sync._read_authentication_setups() == {}
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "session-one"


def test_authentication_setup_accepts_configured_backend_names_and_never_routes_removed_ones_to_main(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)
    backend_name = "Living Room.vpn-É"
    main_calls = []

    class Backend:
        def __init__(self, url, key, session_id="session-one"):
            self.settings = {
                "unshackle_mode": "remote",
                "unshackle_url": url,
                "unshackle_api_key": key,
            }
            self.calls = []
            self.session_id = session_id

        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            self.calls.append((method, path, kwargs))
            if method == "POST":
                return {"session_id": self.session_id}
            if path != f"/api/session/{self.session_id}/prompt":
                missing = sync.UnshackleError("session is not on this server")
                missing.status = 404
                raise missing
            return {"status": "ok"}

    backend = Backend("https://original.invalid", "k" * 32)
    sync.BACKENDS[backend_name] = backend
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: main_calls.append((args, kwargs)))

    sync.start_authentication_setup("RTLP", backend_name)
    checkpoint = sync._read_authentication_setups()[f"RTLP@{backend_name}"]
    assert checkpoint["backend"] == backend_name
    assert checkpoint["session_id"] == "session-one"
    assert len(checkpoint["backend_identity"]) == 64
    assert "original.invalid" not in sync.AUTHENTICATION_SESSIONS_FILE.read_text()
    assert "k" * 32 not in sync.AUTHENTICATION_SESSIONS_FILE.read_text()

    sync.BACKENDS.pop(backend_name)
    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": backend_name, "state": "error", "failure": "application"}
    ]
    assert main_calls == []
    assert f"RTLP@{backend_name}" in sync._read_authentication_setups()

    with pytest.raises(ValueError, match="no longer configured"):
        sync.answer_authentication_setup("RTLP", "response", backend_name)
    assert f"RTLP@{backend_name}" in sync._read_authentication_setups()
    pending = sync.cancel_authentication_setup("RTLP", backend_name)
    assert pending == {
        "service": "RTLP",
        "backend": backend_name,
        "state": "cancelled",
        "cleanup_pending": True,
    }
    assert "session_id" not in pending
    assert f"RTLP@{backend_name}" not in sync._read_authentication_setups()
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "session-one"
    assert cleanup["backend"] == backend_name
    assert main_calls == []

    sync = load(tmp_path, monkeypatch)
    main_calls = []
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: main_calls.append((args, kwargs)))
    replacement = Backend("https://replacement.invalid", "r" * 32, "replacement-session")
    sync.BACKENDS[backend_name] = replacement
    assert sync.authentication_setups() == []
    assert [call[:2] for call in replacement.calls] == [
        ("GET", "/api/session/session-one/prompt")
    ]
    assert sync.start_authentication_setup("RTLP", backend_name) == {
        "service": "RTLP",
        "backend": backend_name,
        "state": "authenticating",
    }
    assert sync._read_authentication_setups()[f"RTLP@{backend_name}"]["session_id"] == "replacement-session"
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "session-one"

    restored = Backend("https://original.invalid", "k" * 32)
    sync.BACKENDS["Restored owner"] = restored
    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": backend_name, "state": "authenticating"}
    ]
    assert restored.calls[-1][:2] == ("DELETE", "/api/session/session-one")
    assert sync._read_authentication_cleanups() == {}
    assert sync._read_authentication_setups()[f"RTLP@{backend_name}"]["session_id"] == "replacement-session"
    assert main_calls == []


def test_legacy_setup_cancel_proves_its_owner_before_cleanup_and_recovers_when_it_returns(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    backend_name = "living-room"
    key = f"RTLP@{backend_name}"
    legacy = {"service": "RTLP", "backend": backend_name, "session_id": "legacy-session"}
    write_authentication_setups(sync, {key: legacy})
    missing = sync.UnshackleError("session is not on this server")
    missing.status = 404
    replacement_calls = []
    main_calls = []

    class Replacement:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://replacement.invalid",
            "unshackle_api_key": "r" * 32,
        }

        def call(self, method, path, **kwargs):
            replacement_calls.append((method, path, kwargs))
            if method != "GET":
                pytest.fail(f"replacement received {method}")
            raise missing

    sync.BACKENDS[backend_name] = Replacement()
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: main_calls.append((args, kwargs)))

    pending = sync.cancel_authentication_setup("RTLP", backend_name)
    assert pending == {
        "service": "RTLP",
        "backend": backend_name,
        "state": "cancelled",
        "cleanup_pending": True,
    }
    assert key not in sync._read_authentication_setups()
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "legacy-session"
    assert "backend_identity" not in cleanup
    assert replacement_calls == [
        ("GET", "/api/session/legacy-session/prompt", {"timeout": (2, 4)})
    ]
    assert sync.authentication_setups() == []
    assert [call[:2] for call in replacement_calls] == [
        ("GET", "/api/session/legacy-session/prompt"),
        ("GET", "/api/session/legacy-session/prompt"),
    ]
    assert sync._read_authentication_setups() == {}
    assert len(sync._read_authentication_cleanups()) == 1

    owner_calls = []

    class RestoredOwner:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://original.invalid",
            "unshackle_api_key": "o" * 32,
        }

        def call(self, method, path, **kwargs):
            owner_calls.append((method, path, kwargs))
            if method == "GET":
                return {"authentication": {"state": "authenticating", "method": "pairing"}}
            assert "backend_identity" in next(iter(sync._read_authentication_cleanups().values()))
            return {"status": "ok"}

    sync.BACKENDS[backend_name] = RestoredOwner()
    assert sync.authentication_setups() == []
    assert [call[:2] for call in owner_calls] == [
        ("GET", "/api/session/legacy-session/prompt"),
        ("DELETE", "/api/session/legacy-session"),
    ]
    assert sync._read_authentication_cleanups() == {}
    assert main_calls == []


def test_legacy_setup_requires_read_proof_before_answer_or_retry(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    backend_name = "living-room"
    key = f"RTLP@{backend_name}"
    legacy = {"service": "RTLP", "backend": backend_name, "session_id": "legacy-session"}
    missing = sync.UnshackleError("session is not on this server")
    missing.status = 404
    calls = []

    class Replacement:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://replacement.invalid",
            "unshackle_api_key": "r" * 32,
        }

        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            if method == "GET":
                raise missing
            assert path == "/api/session/create"
            return {"session_id": "replacement-session"}

    sync.BACKENDS[backend_name] = Replacement()
    write_authentication_setups(sync, {key: legacy})
    with pytest.raises(sync.UnshackleError, match="not on this server"):
        sync.answer_authentication_setup("RTLP", "response", backend_name)
    assert sync._read_authentication_setups()[key] == legacy

    write_authentication_setups(sync, {key: {**legacy, "error": True}})
    assert sync.start_authentication_setup("RTLP", backend_name) == {
        "service": "RTLP",
        "backend": backend_name,
        "state": "authenticating",
    }
    assert sync._read_authentication_setups()[key]["session_id"] == "replacement-session"
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "legacy-session"
    assert [call[:2] for call in calls] == [
        ("GET", "/api/session/legacy-session/prompt"),
        ("GET", "/api/session/legacy-session/prompt"),
        ("POST", "/api/session/create"),
    ]

    owner_calls = []

    class RestoredOwner:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://original.invalid",
            "unshackle_api_key": "o" * 32,
        }

        def call(self, method, path, **kwargs):
            owner_calls.append((method, path, kwargs))
            if method == "GET":
                return {"prompt": "Enter the code"}
            return {"status": "accepted"}

    sync._write_authentication_checkpoint({key: legacy}, {})
    sync.BACKENDS[backend_name] = RestoredOwner()
    assert sync.answer_authentication_setup("RTLP", "response", backend_name) == {"status": "accepted"}
    assert [call[:2] for call in owner_calls] == [
        ("GET", "/api/session/legacy-session/prompt"),
        ("POST", "/api/session/legacy-session/prompt"),
    ]
    assert "backend_identity" in sync._read_authentication_setups()[key]


def test_authentication_setup_retry_cleans_the_old_owner_then_uses_the_requested_backend(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    backend_name = "living-room"

    class Backend:
        def __init__(self, url, key, session_id):
            self.settings = {
                "unshackle_mode": "remote",
                "unshackle_url": url,
                "unshackle_api_key": key,
            }
            self.session_id = session_id
            self.calls = []

        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            self.calls.append((method, path, kwargs))
            return {"session_id": self.session_id} if method == "POST" else {"status": "ok"}

    original = Backend("https://original.invalid", "o" * 32, "original-session")
    sync.BACKENDS[backend_name] = original
    sync.start_authentication_setup("RTLP", backend_name)
    key = f"RTLP@{backend_name}"
    session = sync._read_authentication_setups()[key]
    write_authentication_setups(sync, {key: {**session, "error": True}})

    replacement = Backend("https://replacement.invalid", "r" * 32, "replacement-session")
    sync.BACKENDS[backend_name] = replacement
    sync.BACKENDS["restored-owner"] = original

    assert sync.start_authentication_setup("RTLP", backend_name) == {
        "service": "RTLP",
        "backend": backend_name,
        "state": "authenticating",
    }
    assert [call[:2] for call in original.calls] == [
        ("POST", "/api/session/create"),
        ("DELETE", "/api/session/original-session"),
    ]
    assert [call[:2] for call in replacement.calls] == [("POST", "/api/session/create")]
    assert sync._read_authentication_setups()[key]["session_id"] == "replacement-session"


def test_authentication_setup_stable_owner_identity_survives_api_key_rotation(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    backend_name = "living-room"

    class Backend:
        def __init__(self, key, session_id="session-one"):
            self.settings = {
                "unshackle_mode": "remote",
                "unshackle_url": "https://unchanged.invalid",
                "unshackle_api_key": key,
            }
            self.session_id = session_id
            self.calls = []

        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            self.calls.append((method, path, kwargs))
            if method == "POST" and path == "/api/session/create":
                return {"session_id": self.session_id}
            if method == "GET":
                return {"authentication": {"state": "authenticating", "method": "pairing"}}
            return {"status": "ok"}

    initial = Backend("o" * 32)
    sync.BACKENDS[backend_name] = initial
    sync.start_authentication_setup("RTLP", backend_name)
    rotated = Backend("n" * 32)
    assert sync._authentication_backend_identity(initial) == sync._authentication_backend_identity(rotated)
    sync.BACKENDS[backend_name] = rotated

    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": backend_name, "state": "authenticating"}
    ]
    assert sync.answer_authentication_setup("RTLP", "response", backend_name) == {"status": "accepted"}
    assert sync.cancel_authentication_setup("RTLP", backend_name) == {
        "service": "RTLP",
        "backend": backend_name,
        "state": "cancelled",
    }
    assert [call[:2] for call in rotated.calls] == [
        ("GET", "/api/session/session-one/prompt"),
        ("POST", "/api/session/session-one/prompt"),
        ("DELETE", "/api/session/session-one"),
    ]
    remote_with_command = Backend("n" * 32)
    remote_with_command.settings["unshackle_command"] = "unused-command"
    remote_at_other_url = Backend("n" * 32)
    remote_at_other_url.settings["unshackle_url"] = "https://other.invalid"
    assert sync._authentication_backend_identity(rotated) == sync._authentication_backend_identity(remote_with_command)
    assert sync._authentication_backend_identity(rotated) != sync._authentication_backend_identity(remote_at_other_url)

    local_a = type(
        "Local",
        (),
        {"settings": {"unshackle_mode": "local", "unshackle_command": "serve-a", "unshackle_url": "unused-a"}},
    )()
    local_same_command = type(
        "Local",
        (),
        {"settings": {"unshackle_mode": "local", "unshackle_command": "serve-a", "unshackle_url": "unused-b"}},
    )()
    local_other_command = type(
        "Local",
        (),
        {"settings": {"unshackle_mode": "local", "unshackle_command": "serve-b", "unshackle_url": "unused-a"}},
    )()
    assert sync._authentication_backend_identity(local_a) == sync._authentication_backend_identity(local_same_command)
    assert sync._authentication_backend_identity(local_a) != sync._authentication_backend_identity(local_other_command)


def test_cancel_and_retry_serialize_orphaning_before_replacement_sign_in(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    backend_name = "living-room"
    delete_started = threading.Event()
    release_delete = threading.Event()
    replacement_started = threading.Event()
    results = []
    errors = []

    class Original:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://original.invalid",
            "unshackle_api_key": "o" * 32,
        }

        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            if method == "POST":
                return {"session_id": "original-session"}
            delete_started.set()
            assert release_delete.wait(2)
            unavailable = sync.UnshackleError("temporarily unavailable")
            unavailable.status = 503
            raise unavailable

    class Replacement:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://replacement.invalid",
            "unshackle_api_key": "r" * 32,
        }

        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            assert method == "POST"
            replacement_started.set()
            return {"session_id": "replacement-session"}

    original = Original()
    sync.BACKENDS[backend_name] = original
    sync.start_authentication_setup("RTLP", backend_name)
    sync.BACKENDS[backend_name] = Replacement()
    sync.BACKENDS["restored-owner"] = original

    def run(operation):
        try:
            results.append(operation())
        except BaseException as error:
            errors.append(error)

    cancel = threading.Thread(target=run, args=(lambda: sync.cancel_authentication_setup("RTLP", backend_name),))
    retry = threading.Thread(target=run, args=(lambda: sync.start_authentication_setup("RTLP", backend_name),))
    cancel.start()
    assert delete_started.wait(1)
    retry.start()
    assert not replacement_started.wait(0.1)
    release_delete.set()
    cancel.join(2)
    retry.join(2)

    assert errors == []
    assert replacement_started.is_set()
    assert {result["state"] for result in results} == {"cancelled", "authenticating"}
    assert any(result.get("cleanup_pending") is True for result in results)
    key = f"RTLP@{backend_name}"
    assert sync._read_authentication_setups()[key]["session_id"] == "replacement-session"
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "original-session"


def test_authentication_checkpoint_rejects_malformed_active_and_cleanup_records(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    valid_active = {"service": "RTLP", "backend": "", "session_id": "active-session"}
    valid_cleanup = {
        "service": "RTLP",
        "backend": "living-room",
        "session_id": "cleanup-session",
        "backend_identity": "a" * 64,
    }
    sync.AUTHENTICATION_SESSIONS_FILE.write_text(
        json.dumps(
            {
                "RTLP": valid_active,
                "SBS": {**valid_active, "service": "SBS", "backend_identity": "not-a-fingerprint"},
                sync.AUTHENTICATION_CLEANUPS_KEY: {
                    "b" * 32: valid_cleanup,
                    "bad/key": valid_cleanup,
                    "c" * 32: "not a record",
                    "d" * 32: {**valid_cleanup, "session_id": "bad/session"},
                },
            }
        )
    )

    assert sync._read_authentication_setups() == {"RTLP": valid_active}
    assert sync._read_authentication_cleanups() == {"b" * 32: valid_cleanup}

    sync.AUTHENTICATION_SESSIONS_FILE.write_text(
        json.dumps({"RTLP": valid_active, sync.AUTHENTICATION_CLEANUPS_KEY: []})
    )
    assert sync._read_authentication_setups() == {"RTLP": valid_active}
    assert sync._read_authentication_cleanups() == {}


@pytest.mark.parametrize("session_id", ["bad/session", "bad?session", "неверно"])
def test_authentication_setup_rejects_session_ids_that_cannot_be_restored(tmp_path, monkeypatch, session_id):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": session_id})

    with pytest.raises(sync.UnshackleError, match="did not create"):
        sync.start_authentication_setup("RTLP")

    assert sync._read_authentication_setups() == {}


def test_authentication_setup_migrates_the_previous_backend_fingerprint(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)

    class Backend:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://living-room.invalid/",
            "unshackle_api_key": "old-key",
            "unshackle_command": "unused",
        }

        def call(self, method, path, **kwargs):
            assert (method, path) == ("GET", "/api/session/legacy-session/prompt")
            return {}

    backend = Backend()
    sync.BACKENDS["living-room"] = backend
    legacy_material = sync.json.dumps(
        [
            "legacy-session",
            "remote",
            "https://living-room.invalid",
            "old-key",
            "unused",
        ],
        separators=(",", ":"),
    )
    legacy_identity = sync.hashlib.sha256(legacy_material.encode()).hexdigest()
    key = "RTLP@living-room"
    write_authentication_setups(sync, 
        {
            key: {
                "service": "RTLP",
                "backend": "living-room",
                "session_id": "legacy-session",
                "backend_identity": legacy_identity,
            }
        }
    )

    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "living-room", "state": "authenticating"}
    ]
    assert sync._read_authentication_setups()[key][
        "backend_identity"
    ] == sync._authentication_backend_identity(backend)


def test_authentication_setup_proves_previous_fingerprint_after_key_rotation(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)
    calls = []

    class Backend:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://living-room.invalid/",
            "unshackle_api_key": "new-key",
            "unshackle_command": "unused",
        }

        def call(self, method, path, **kwargs):
            calls.append((method, path))
            return {}

    backend = Backend()
    sync.BACKENDS["living-room"] = backend
    legacy_material = sync.json.dumps(
        [
            "legacy-session",
            "remote",
            "https://living-room.invalid",
            "old-key",
            "unused",
        ],
        separators=(",", ":"),
    )
    key = "RTLP@living-room"
    write_authentication_setups(sync, 
        {
            key: {
                "service": "RTLP",
                "backend": "living-room",
                "session_id": "legacy-session",
                "backend_identity": sync.hashlib.sha256(
                    legacy_material.encode()
                ).hexdigest(),
            }
        }
    )

    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "living-room", "state": "authenticating"}
    ]
    assert calls == [("GET", "/api/session/legacy-session/prompt")]
    assert sync._read_authentication_setups()[key][
        "backend_identity"
    ] == sync._authentication_backend_identity(backend)


def test_authentication_cleanup_proves_previous_fingerprint_after_key_rotation(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)
    calls = []

    class Backend:
        settings = {
            "unshackle_mode": "remote",
            "unshackle_url": "https://living-room.invalid/",
            "unshackle_api_key": "new-key",
            "unshackle_command": "unused",
        }

        def call(self, method, path, **kwargs):
            calls.append((method, path))
            return {}

    backend = Backend()
    sync.BACKENDS["living-room"] = backend
    legacy_material = sync.json.dumps(
        [
            "legacy-session",
            "remote",
            "https://living-room.invalid",
            "old-key",
            "unused",
        ],
        separators=(",", ":"),
    )
    sync._write_authentication_checkpoint(
        {},
        {
            "a" * 32: {
                "service": "RTLP",
                "backend": "living-room",
                "session_id": "legacy-session",
                "backend_identity": sync.hashlib.sha256(
                    legacy_material.encode()
                ).hexdigest(),
            }
        },
    )

    sync._retry_authentication_cleanups()

    assert calls == [
        ("GET", "/api/session/legacy-session/prompt"),
        ("DELETE", "/api/session/legacy-session"),
    ]
    assert sync._read_authentication_cleanups() == {}


def test_authentication_cleanup_retries_one_session_per_interval(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    calls = []
    now = [100.0]
    monkeypatch.setattr(sync.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        sync.UNSHACKLE,
        "call",
        lambda method, path, **kwargs: calls.append((method, path)),
    )
    identity = sync._authentication_backend_identity(sync.UNSHACKLE)
    cleanup = {
        "service": "RTLP",
        "backend": "",
        "backend_identity": identity,
    }
    sync._write_authentication_checkpoint(
        {},
        {
            "a" * 32: {**cleanup, "session_id": "session-one"},
            "b" * 32: {**cleanup, "session_id": "session-two"},
        },
    )

    sync._retry_authentication_cleanups()
    assert calls == [("DELETE", "/api/session/session-one")]
    assert len(sync._read_authentication_cleanups()) == 1

    sync._retry_authentication_cleanups()
    assert len(calls) == 1

    now[0] += 30
    sync._retry_authentication_cleanups()
    assert calls[-1] == ("DELETE", "/api/session/session-two")
    assert sync._read_authentication_cleanups() == {}


def test_authentication_setup_with_an_unresolved_owner_can_be_retried(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "serve_params", lambda *args: {})

    class Backend:
        def __init__(self, url, session_id):
            self.settings = {"unshackle_mode": "remote", "unshackle_url": url}
            self.session_id = session_id

        def call(self, method, path, **kwargs):
            if path == "/api/session/create":
                return {"session_id": self.session_id}
            if path != f"/api/session/{self.session_id}/prompt":
                missing = sync.UnshackleError("session is not on this server")
                missing.status = 404
                raise missing
            return {}

    sync.BACKENDS["living-room"] = Backend("https://old.invalid", "old-session")
    sync.start_authentication_setup("RTLP", "living-room")
    sync.BACKENDS["living-room"] = Backend("https://new.invalid", "new-session")

    assert sync.authentication_setups() == [
        {
            "service": "RTLP",
            "backend": "living-room",
            "state": "error",
            "failure": "application",
        }
    ]
    assert sync._read_authentication_setups()["RTLP@living-room"]["error"] is True
    assert sync.start_authentication_setup("RTLP", "living-room") == {
        "service": "RTLP",
        "backend": "living-room",
        "state": "authenticating",
    }
    assert (
        sync._read_authentication_setups()["RTLP@living-room"]["session_id"]
        == "new-session"
    )


@pytest.mark.parametrize(
    "terminal",
    [
        {"state": "timed_out", "method": "pairing"},
        {"state": "authenticated", "method": "pairing"},
    ],
)
def test_terminal_authentication_setup_with_an_unresolved_owner_can_be_retried(
    tmp_path, monkeypatch, terminal
):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "serve_params", lambda *args: {})

    class Backend:
        def __init__(self, url, session_id):
            self.settings = {"unshackle_mode": "remote", "unshackle_url": url}
            self.session_id = session_id

        def call(self, method, path, **kwargs):
            if path == "/api/session/create":
                return {"session_id": self.session_id}
            if path != f"/api/session/{self.session_id}/prompt":
                missing = sync.UnshackleError("session is not on this server")
                missing.status = 404
                raise missing
            return {}

    key = "RTLP@living-room"
    sync.BACKENDS["living-room"] = Backend("https://old.invalid", "old-session")
    sync.start_authentication_setup("RTLP", "living-room")
    session = sync._read_authentication_setups()[key]
    sync._checkpoint_authentication_setup(
        key,
        {
            **session,
            "terminal": terminal,
            "terminal_at": "2026-11-15T05:00:00+00:00",
        },
    )
    sync.BACKENDS["living-room"] = Backend("https://new.invalid", "new-session")

    assert sync.start_authentication_setup("RTLP", "living-room") == {
        "service": "RTLP",
        "backend": "living-room",
        "state": "authenticating",
    }
    assert sync._read_authentication_setups()[key]["session_id"] == "new-session"
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "old-session"
    assert sync.read_authentication_observations().get("living-room", {}).get("RTLP") is None


def test_authenticated_terminal_setup_is_recorded_before_failed_cleanup_is_detached(
    tmp_path, monkeypatch
):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "serve_params", lambda *args: {})
    calls = []

    class Backend:
        settings = {"unshackle_mode": "remote", "unshackle_url": "https://core.invalid"}

        def call(self, method, path, **kwargs):
            calls.append((method, path))
            if path == "/api/session/create":
                return {"session_id": "old-session"}
            unavailable = sync.UnshackleError("temporarily unavailable")
            unavailable.status = 503
            raise unavailable

    key = "RTLP@living-room"
    sync.BACKENDS["living-room"] = Backend()
    sync.start_authentication_setup("RTLP", "living-room")
    session = sync._read_authentication_setups()[key]
    sync._checkpoint_authentication_setup(
        key,
        {
            **session,
            "terminal": {"state": "authenticated", "method": "pairing"},
            "terminal_at": "2026-11-15T05:00:00+00:00",
        },
    )

    assert sync.start_authentication_setup("RTLP", "living-room") == {
        "service": "RTLP",
        "backend": "living-room",
        "state": "authenticated",
        "method": "pairing",
    }
    assert calls == [
        ("POST", "/api/session/create"),
        ("DELETE", "/api/session/old-session"),
    ]
    assert sync._read_authentication_setups() == {}
    [cleanup] = sync._read_authentication_cleanups().values()
    assert cleanup["session_id"] == "old-session"
    assert sync.read_authentication_observations()["living-room"]["RTLP"]["authentication"] == {
        "state": "authenticated",
        "method": "pairing",
    }


def test_authentication_setup_only_serializes_network_calls_for_the_same_identity(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    main_started = threading.Event()
    release_main = threading.Event()
    vpn_finished = threading.Event()
    errors = []

    class Main:
        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            main_started.set()
            assert release_main.wait(2)
            return {"session_id": "main-session"}

    class Vpn:
        def services(self):
            return SERVICES

        def call(self, method, path, **kwargs):
            return {"session_id": "vpn-session"}

    monkeypatch.setattr(sync, "UNSHACKLE", Main())
    sync.BACKENDS["vpn"] = Vpn()

    def start_main():
        try:
            sync.start_authentication_setup("RTLP")
        except BaseException as error:
            errors.append(error)

    def start_vpn():
        try:
            sync.start_authentication_setup("RTLP", "vpn")
        except BaseException as error:
            errors.append(error)
        finally:
            vpn_finished.set()

    main_thread = threading.Thread(target=start_main)
    vpn_thread = threading.Thread(target=start_vpn)
    main_thread.start()
    assert main_started.wait(1)
    vpn_thread.start()
    try:
        assert vpn_finished.wait(1)
    finally:
        release_main.set()
        main_thread.join(2)
        vpn_thread.join(2)

    assert errors == []
    assert set(sync._read_authentication_setups()) == {"RTLP", "RTLP@vpn"}


def test_authentication_setup_serializes_duplicate_starts_per_identity(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    create_started = threading.Event()
    release_create = threading.Event()
    calls = []
    results = []

    def create(method, path, **kwargs):
        calls.append((method, path))
        create_started.set()
        assert release_create.wait(2)
        return {"session_id": "session-one"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", create)
    threads = [threading.Thread(target=lambda: results.append(sync.start_authentication_setup("RTLP"))) for _ in range(2)]
    threads[0].start()
    assert create_started.wait(1)
    threads[1].start()
    release_create.set()
    for thread in threads:
        thread.join(2)

    assert results == [
        {"service": "RTLP", "backend": "", "state": "authenticating"},
        {"service": "RTLP", "backend": "", "state": "authenticating"},
    ]
    assert calls == [("POST", "/api/session/create")]


def test_authentication_setup_locks_do_not_retain_nonexistent_identities(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)

    for number in range(20):
        service = f"MISSING_{number}"
        with pytest.raises(ValueError, match="No authentication session"):
            sync.answer_authentication_setup(service, "response")
        sync.cancel_authentication_setup(service)

    assert sync.authentication_session_locks == {}


def test_authentication_setup_lock_keeps_concurrent_waiters_serialized_until_the_last_exit(tmp_path, monkeypatch):
    import time

    sync = load(tmp_path, monkeypatch)
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    release_second = threading.Event()
    third_entered = threading.Event()

    def hold_first():
        with sync._authentication_setup_lock("shared"):
            first_entered.set()
            assert release_first.wait(2)

    def hold_second():
        with sync._authentication_setup_lock("shared"):
            second_entered.set()
            assert release_second.wait(2)

    def enter_third():
        with sync._authentication_setup_lock("shared"):
            third_entered.set()

    first = threading.Thread(target=hold_first)
    second = threading.Thread(target=hold_second)
    third = threading.Thread(target=enter_third)
    first.start()
    assert first_entered.wait(1)
    second.start()
    deadline = time.monotonic() + 1
    users = 0
    while time.monotonic() < deadline:
        with sync.authentication_sessions_lock:
            entry = sync.authentication_session_locks.get("shared")
            users = entry[1] if isinstance(entry, tuple) else 0
        if users == 2:
            break
        time.sleep(0.001)
    try:
        assert users == 2
        release_first.set()
        assert second_entered.wait(1)
        third.start()
        assert not third_entered.wait(0.1)
        release_second.set()
        assert third_entered.wait(1)
    finally:
        release_first.set()
        release_second.set()
        for thread in (first, second, third):
            if thread.ident is not None:
                thread.join(2)

    assert sync.authentication_session_locks == {}


def test_authentication_setup_releases_core_session_when_private_checkpoint_fails(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    calls = []

    def call(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"session_id": "session-one"} if method == "POST" else {"status": "ok"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", call)
    monkeypatch.setattr(
        sync,
        "_write_authentication_checkpoint",
        lambda sessions, cleanups: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        sync.start_authentication_setup("RTLP")

    assert calls[-1] == ("DELETE", "/api/session/session-one", {"timeout": (2, 4)})


def test_authentication_setup_retries_terminal_cleanup_before_recording_success(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sync.UNSHACKLE,
        "call",
        lambda method, path, **kwargs: {"session_id": "session-one"},
    )
    sync.start_authentication_setup("RTLP")
    cleanup_error = sync.UnshackleError("temporarily unavailable")
    cleanup_error.status = 503

    def blocked_cleanup(method, path, **kwargs):
        if method == "DELETE":
            raise cleanup_error
        return {"status": "authenticated", "authentication": {"state": "authenticated", "method": "pairing"}}

    monkeypatch.setattr(sync.UNSHACKLE, "call", blocked_cleanup)
    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "", "state": "error", "failure": "application"}
    ]
    assert json.loads(sync.AUTHENTICATION_SESSIONS_FILE.read_text())["RTLP"]["session_id"] == "session-one"
    assert sync.read_authentication_observations() == {}

    monkeypatch.setattr(
        sync.UNSHACKLE,
        "call",
        lambda method, path, **kwargs: {"status": "authenticated", "authentication": {"state": "authenticated", "method": "pairing"}},
    )
    assert sync.authentication_setups()[0]["state"] == "authenticated"
    assert json.loads(sync.AUTHENTICATION_SESSIONS_FILE.read_text()) == {}
    assert sync.read_authentication_observations()[""]["RTLP"]["state"] == "validated"

    sync.record_authentication_observation(
        "RTLP",
        "",
        "validated",
        "2026-11-14T01:00:00+00:00",
        authentication={"state": "authenticated", "method": "pairing"},
    )
    write_authentication_setups(sync, {"RTLP": {"service": "RTLP", "backend": "", "session_id": "session-two"}})
    missing = sync.UnshackleError("gone")
    missing.status = 404
    monkeypatch.setattr(
        sync.UNSHACKLE,
        "call",
        lambda method, path, **kwargs: (_ for _ in ()).throw(missing),
    )
    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "", "state": "error", "failure": "application"}
    ]
    assert sync._read_authentication_setups()["RTLP"] == {
        "service": "RTLP",
        "backend": "",
        "session_id": "session-two",
        "error": True,
    }


def test_authentication_setup_checkpoints_its_terminal_result_before_cleanup(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": "session-one"})
    sync.start_authentication_setup("RTLP")
    calls = []

    def terminal(method, path, **kwargs):
        calls.append((method, path))
        if method == "GET":
            return {"authentication": {"state": "authenticated", "method": "pairing"}}
        return {"status": "ok"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", terminal)
    monkeypatch.setattr(
        sync,
        "record_authentication_observation",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "", "state": "error", "failure": "application"}
    ]
    checkpoint = sync._read_authentication_setups()["RTLP"]
    assert checkpoint["terminal"] == {"state": "authenticated", "method": "pairing"}
    assert calls == [("GET", "/api/session/session-one/prompt"), ("DELETE", "/api/session/session-one")]

    sync = load(tmp_path, monkeypatch)
    missing = sync.UnshackleError("gone")
    missing.status = 404
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(missing))

    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "", "state": "authenticated", "method": "pairing"}
    ]
    assert sync._read_authentication_setups() == {}
    assert sync.read_authentication_observations()[""]["RTLP"]["authentication"] == {
        "state": "authenticated",
        "method": "pairing",
    }


def test_authentication_setup_retry_replaces_a_retained_error_session(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    calls = []

    def create(method, path, **kwargs):
        calls.append((method, path))
        return {"session_id": "session-one"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", create)
    sync.start_authentication_setup("RTLP")
    unavailable = sync.UnshackleError("temporarily unavailable")
    unavailable.status = 503
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(unavailable))
    assert sync.authentication_setups()[0]["state"] == "error"
    assert sync._read_authentication_setups()["RTLP"]["error"] is True

    def restart(method, path, **kwargs):
        calls.append((method, path))
        return {"session_id": "session-two"} if method == "POST" else {"status": "ok"}

    monkeypatch.setattr(sync.UNSHACKLE, "call", restart)
    sync.start_authentication_setup("RTLP")

    assert calls[-2:] == [("DELETE", "/api/session/session-one"), ("POST", "/api/session/create")]
    assert sync._read_authentication_setups()["RTLP"]["session_id"] == "session-two"


@pytest.mark.parametrize("status", [404, 503])
def test_authentication_setup_poll_returns_its_redacted_error_when_error_checkpointing_fails(
    tmp_path, monkeypatch, status
):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": "session-one"})
    sync.start_authentication_setup("RTLP")
    poll_error = sync.UnshackleError("provider details must not escape")
    poll_error.status = status
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(poll_error))
    if status == 404:
        monkeypatch.setattr(
            sync,
            "record_authentication_observation",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
        )
    monkeypatch.setattr(
        sync,
        "_checkpoint_authentication_setup",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    assert sync.authentication_setups() == [
        {"service": "RTLP", "backend": "", "state": "error", "failure": "application"}
    ]


def test_authentication_setup_poll_does_not_hide_unexpected_checkpoint_failures(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": "session-one"})
    sync.start_authentication_setup("RTLP")
    unavailable = sync.UnshackleError("temporarily unavailable")
    unavailable.status = 503
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(unavailable))
    monkeypatch.setattr(
        sync,
        "_checkpoint_authentication_setup",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )

    with pytest.raises(RuntimeError, match="unexpected"):
        sync.authentication_setups()


def test_authentication_setup_does_not_rewrite_an_unchanged_fallback(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"session_id": "session-one"})
    sync.start_authentication_setup("RTLP")
    fallback = {
        "state": "fallback",
        "method": "pairing",
        "next_method": "cookies",
        "failure": "authentication_rejected",
    }
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda *args, **kwargs: {"authentication": fallback})
    sync.authentication_setups()
    writes = []
    original_write = sync._write_authentication_checkpoint
    monkeypatch.setattr(
        sync,
        "_write_authentication_checkpoint",
        lambda sessions, cleanups: writes.append(json.loads(json.dumps(sessions))) or original_write(sessions, cleanups),
    )

    sync.authentication_setups()

    assert writes == []


def test_current_and_legacy_approval_payloads_share_the_transient_contract(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.approval_from_job({"approval": {"message": "Approve CURRENT-CODE"}}) == {"message": "Approve CURRENT-CODE"}
    assert sync.approval_from_job({"action_needed": {
        "message": "Link this device", "url": "https://example.invalid/link", "code": "LEGACY-CODE",
    }}) == {"message": "Link this device\nOpen: https://example.invalid/link\nCode: LEGACY-CODE"}
    assert sync.approval_from_job({"notice": "Approve NOTICE-CODE"}) == {"message": "Approve NOTICE-CODE"}
    assert sync.approval_from_job({"approval": {"message": "Approve CURRENT-CODE"}}, terminal=True) is None
    fallback_job = {"action_needed": {"code": "PAIR-CODE"}}
    assert "this" not in sync.approval_fragments(fallback_job, sync.approval_from_job(fallback_job))


def test_redacting_an_approval_keeps_ordinary_words(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    entered = sync.approval_fragments({}, {"message": "enter your code ABCD-1234"})
    assert "ABCD-1234" in entered and "your" not in entered
    assert "expires" not in sync.approval_fragments({}, {"message": "Your code expires soon"})
    assert "this" not in sync.approval_fragments({}, {"message": "Use  this device"})
    padded = sync.approval_fragments({}, {"message": "Link a device\n   \n\t\nUse code ABCD-1234"})
    assert all(len(fragment.strip()) >= 4 and fragment == fragment.strip() for fragment in padded)  # no blank line
    assert sync.without_approval("connection refused: check your network, ABCD-1234", entered) == (
        "connection refused: check your network, [approval removed]")


def test_terminal_first_job_snapshot_cannot_retain_approval(tmp_path, monkeypatch):
    import contextlib

    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "DEBUG", True)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "HMAX"}, "manual")

    class Serve:
        name = ""

        def download(self, payload):
            return "job"

        def job(self, job_id):
            return {
                "status": "failed",
                "approval": {"message": "Approve CURRENT-CODE at https://example.invalid/terminal"},
                "log_count": 1,
                "log": ["CURRENT-CODE was not approved"],
                "worker_stderr": "https://example.invalid/terminal refused CURRENT-CODE",
            }

    monkeypatch.setattr(sync, "backend_named", lambda name: Serve())
    monkeypatch.setattr(sync, "download_slot", lambda name, active_run: contextlib.nullcontext())
    with pytest.raises(sync.JobFailed) as caught:
        sync.run_job({}, run, poll=0)

    persisted = "".join(path.read_text(errors="replace") for path in tmp_path.rglob("*") if path.is_file())
    assert "CURRENT-CODE" not in persisted and "example.invalid/terminal" not in persisted
    assert "CURRENT-CODE" not in str(caught.value) and "example.invalid/terminal" not in str(caught.value)
    assert sync.EpisodeRun.approvals() == []
    run.finish("failed")


def test_legacy_approval_history_cleanup_preserves_unrelated_history(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.legacy_approval_fragments(
        "Go to: https://example.invalid/spaced\nUse the code : SPACED-CODE"
    ) == {"https://example.invalid/spaced", "SPACED-CODE"}
    assert sync.legacy_approval_fragments("Use the code : LOG-ONLY-CODE") == {"LOG-ONLY-CODE"}
    assert sync.legacy_approval_fragments("Use code: SAVE20") == set()
    assert sync.legacy_approval_fragments("Go to: https://example.invalid/help") == set()
    run_id = "20261114-120000-000000-111-S02E05"
    code = "OLD-PAIR-CODE"
    card = {
        "id": run_id,
        "service": "DSNP",
        "notice": f"Open https://example.invalid/link\nand enter {code}",
        "action": {"service": "DSNP", "url": "https://example.invalid/link", "code": code},
        "cause": f"https://example.invalid/link refused {code}",
        "detail": f"Pairing failed for {code}",
        "told": f"Already reported {code}",
        "outcome": "failed",
    }
    sync.RUNS_DIR.mkdir(exist_ok=True)
    (sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps(card))
    (sync.RUNS_DIR / f"{run_id}.log").write_text(f"ordinary line\nopen https://example.invalid/link and enter {code}\nkept line\n")
    notice_id = "20261114-123000-000000-113-S01E02"
    notice_code = "NOTICE-ONLY-CODE"
    (sync.RUNS_DIR / f"{notice_id}.json").write_text(json.dumps({
        "id": notice_id,
        "service": "AMZN",
        "notice": f"Open https://example.invalid/notice and enter {notice_code}",
        "detail": f"{notice_code} was refused",
        "outcome": "failed",
    }))
    resolved_id = "20261114-130000-000000-112-S01E01"
    resolved_path = sync.RUNS_DIR / f"{resolved_id}.json"
    resolved_path.write_text(json.dumps({
        "id": resolved_id,
        "service": "HMAX",
        "cause": f"https://example.invalid/notice refused {notice_code}",
        "detail": f"Pairing failed for {notice_code}",
        "outcome": "failed",
    }))
    (sync.RUNS_DIR / f"{resolved_id}.log").write_text("before\nHMAX: open https://example.invalid/approve and enter RESOLVED-CODE (within 5 min)\nafter\n")
    sync.write_atomic(sync.INBOX_FILE, json.dumps({"read_at": None, "items": [
        {"id": "approval", "at": sync.datetime.now(sync.timezone.utc).isoformat(), "level": "warning",
         "title": f"DSNP needs you: {code}", "message": "Open the action", "action": {"url": "https://example.invalid/link", "code": code}},
        {"id": "failure", "at": sync.datetime.now(sync.timezone.utc).isoformat(), "level": "error",
         "title": f"Pairing failed for {code}", "message": f"https://example.invalid/link refused {code}"},
        {"id": "ordinary", "at": sync.datetime.now(sync.timezone.utc).isoformat(), "level": "success",
         "title": "Download complete", "message": "Show S02E05"},
    ]}))
    sync.write_atomic(sync.SENT_FILE, json.dumps([
        {"at": "now", "level": "warning", "title": f"DSNP needs you: {code}", "to": []},
        {"at": "earlier", "level": "warning", "title": "SEVEN needs you: STANDALONE-CODE", "to": []},
        {"at": "now", "level": "success", "title": "Download complete", "to": []},
    ]))
    sync.UNSHACKLE.local.log_file.write_text(f"Go to: https://example.invalid/link\nEnter code: {code}\nhealthy line\n")
    sync.UNSHACKLE.local.log_file.with_suffix(".log.1").write_text(f"Use the code : {code}\nolder healthy line\n")

    original_glob = sync.Path.glob

    def resolved_first(path, pattern):
        found = list(original_glob(path, pattern))
        return iter(sorted(found, key=lambda item: item != resolved_path)) if path == sync.RUNS_DIR and pattern == "*.json" else iter(found)

    monkeypatch.setattr(sync.Path, "glob", resolved_first)
    assert sync.clean_approval_history() == {"cards": 3, "logs": 4, "inbox": 1, "sent": 2}
    cleaned = json.loads((sync.RUNS_DIR / f"{run_id}.json").read_text())
    assert "notice" not in cleaned and "action" not in cleaned
    assert code not in cleaned["cause"] and code not in cleaned["detail"] and code not in cleaned["told"]
    assert "example.invalid/link" not in cleaned["cause"]
    notice_cleaned = json.loads((sync.RUNS_DIR / f"{notice_id}.json").read_text())
    assert "notice" not in notice_cleaned and notice_code not in notice_cleaned["detail"]
    resolved = json.loads((sync.RUNS_DIR / f"{resolved_id}.json").read_text())
    assert notice_code not in resolved["cause"] and notice_code not in resolved["detail"]
    assert "example.invalid/notice" not in resolved["cause"]
    assert (sync.RUNS_DIR / f"{run_id}.log").read_text() == "ordinary line\n[approval removed]\nkept line\n"
    assert (sync.RUNS_DIR / f"{resolved_id}.log").read_text() == "before\n[approval removed]\nafter\n"
    cleaned_inbox = sync.read_inbox()["items"]
    assert [item["id"] for item in cleaned_inbox] == ["failure", "ordinary"]
    assert code not in cleaned_inbox[0]["title"] and code not in cleaned_inbox[0]["message"]
    assert "example.invalid/link" not in cleaned_inbox[0]["message"]
    assert [item["title"] for item in sync.read_json(sync.SENT_FILE, [])] == ["Download complete"]
    assert sync.UNSHACKLE.local.log_file.read_text() == "[approval removed]\nhealthy line\n"
    assert sync.UNSHACKLE.local.log_file.with_suffix(".log.1").read_text() == "[approval removed]\nolder healthy line\n"
    assert sync.clean_approval_history() == {"cards": 0, "logs": 0, "inbox": 0, "sent": 0}


def test_approval_cleanup_keeps_its_source_if_a_dependent_write_fails(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    code = "RETRY-CODE"
    sync.write_atomic(sync.INBOX_FILE, json.dumps({"read_at": None, "items": [{
        "id": "approval", "title": f"DSNP needs you: {code}", "message": "Open the action",
        "action": {"url": "https://example.invalid/retry", "code": code},
    }]}))
    sync.RUNS_DIR.mkdir(exist_ok=True)
    card = sync.RUNS_DIR / "retained.json"
    card.write_text(json.dumps({"notice": f"Enter code: {code}", "detail": f"Pairing failed for {code}"}))
    original_write = sync.write_atomic

    def fail_card_write(path, data):
        if path == card:
            raise OSError("disk full")
        return original_write(path, data)

    monkeypatch.setattr(sync, "write_atomic", fail_card_write)

    with pytest.raises(OSError, match="disk full"):
        sync.clean_approval_history()

    assert sync.read_inbox()["items"][0]["action"]["code"] == code


def test_approval_cleanup_keeps_a_card_source_if_a_later_card_write_fails(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    code = "CARD-ONLY-CODE"
    sync.RUNS_DIR.mkdir(exist_ok=True)
    source = sync.RUNS_DIR / "a-source.json"
    source.write_text(json.dumps({
        "notice": f"Enter code: {code}",
        "action": {"url": "https://example.invalid/card", "code": code},
    }))
    dependent = sync.RUNS_DIR / "z-dependent.json"
    dependent.write_text(json.dumps({"detail": f"Pairing failed for {code}"}))
    original_write = sync.write_atomic
    original_glob = sync.Path.glob

    def source_first(path, pattern):
        found = list(original_glob(path, pattern))
        return iter(sorted(found)) if path == sync.RUNS_DIR and pattern == "*.json" else iter(found)

    def fail_dependent_write(path, data):
        if path == dependent:
            raise OSError("disk full")
        return original_write(path, data)

    monkeypatch.setattr(sync.Path, "glob", source_first)
    monkeypatch.setattr(sync, "write_atomic", fail_dependent_write)

    with pytest.raises(OSError, match="disk full"):
        sync.clean_approval_history()

    retained_source = json.loads(source.read_text())
    assert retained_source["action"]["code"] == code
    assert code in retained_source["notice"]


def test_approval_cleanup_uses_a_legacy_log_source_before_removing_it(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    code = "LOG-ONLY-CODE"
    url = "https://example.invalid/log-only"
    sync.RUNS_DIR.mkdir(exist_ok=True)
    card = sync.RUNS_DIR / "terminal.json"
    card.write_text(json.dumps({"detail": f"Pairing failed for {code}"}))
    log = sync.RUNS_DIR / "terminal.log"
    log.write_text(f"ordinary line\nopen {url} and enter {code}\n")
    sync.write_atomic(sync.INBOX_FILE, json.dumps({"read_at": None, "items": [{
        "id": "failure", "title": f"Pairing failed for {code}", "message": f"{url} refused {code}",
    }]}))
    original_write = sync.write_atomic

    def fail_inbox_write(path, data):
        if path == sync.INBOX_FILE:
            raise OSError("disk full")
        return original_write(path, data)

    monkeypatch.setattr(sync, "write_atomic", fail_inbox_write)

    with pytest.raises(OSError, match="disk full"):
        sync.clean_approval_history()
    assert code in log.read_text() and url in log.read_text()

    monkeypatch.setattr(sync, "write_atomic", original_write)
    assert sync.clean_approval_history() == {"cards": 0, "logs": 1, "inbox": 0, "sent": 0}
    assert code not in card.read_text()
    assert code not in sync.INBOX_FILE.read_text() and url not in sync.INBOX_FILE.read_text()
    assert log.read_text() == "ordinary line\n[approval removed]\n"


def test_approval_cleanup_keeps_log_sources_until_dependent_logs_are_sanitized(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    code = "SHARED-LOG-CODE"
    sync.RUNS_DIR.mkdir(exist_ok=True)
    source = sync.RUNS_DIR / "a-source.log"
    source.write_text(f"open https://example.invalid/shared\nand enter {code}\n")
    dependent = sync.RUNS_DIR / "z-dependent.log"
    dependent.write_text(f"Pairing failed for {code}\n")
    original_write = sync.write_atomic
    original_glob = sync.Path.glob

    def source_first(path, pattern):
        found = list(original_glob(path, pattern))
        return iter(sorted(found)) if path == sync.RUNS_DIR and pattern == "*.log" else iter(found)

    def fail_dependent_write(path, data):
        if path == dependent:
            raise OSError("disk full")
        return original_write(path, data)

    monkeypatch.setattr(sync.Path, "glob", source_first)
    monkeypatch.setattr(sync, "write_atomic", fail_dependent_write)

    with pytest.raises(OSError, match="disk full"):
        sync.clean_approval_history()

    assert code in source.read_text()


def test_approval_cleanup_removes_cross_source_values_before_deleting_log_sources(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    first_code, second_code = "FIRST-SOURCE", "SECOND-SOURCE"
    first_url = "https://example.invalid/shared"
    second_url = f"{first_url}?device=second"
    sync.RUNS_DIR.mkdir(exist_ok=True)
    first = sync.RUNS_DIR / "a-first.log"
    first.write_text(f"open {first_url} and enter {first_code}\n")
    second = sync.RUNS_DIR / "z-second.log"
    second.write_text(
        f"Pairing failed for {first_code}; open {second_url} and enter {second_code}\n"
    )
    original_write = sync.write_atomic
    writes = 0

    def fail_second_source_removal(path, data):
        nonlocal writes
        if path == second:
            writes += 1
            if writes == 2:
                raise OSError("disk full")
        return original_write(path, data)

    monkeypatch.setattr(sync, "write_atomic", fail_second_source_removal)

    with pytest.raises(OSError, match="disk full"):
        sync.clean_approval_history()

    assert first_code not in second.read_text()
    assert second_code in second.read_text()
    assert second_url in second.read_text()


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


def test_action_notifications_keep_the_private_link_in_unshacklarr(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(sync.PUSH, "send", lambda title, message: sent.append(message) or True)
    url = "https://provider.invalid/link?token=example-sensitive-value"
    sync.notify({}, "warning", "Service needs you", f"Open {url} and enter 1234",
                action={"code": "1234", "url": url})
    item = sync.read_inbox()["items"][0]
    assert item["action"]["url"] == url
    assert item["message"] == "Open the action in DownStream to continue."
    assert sent == ["Open the action in DownStream to continue."]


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


def test_a_replaced_or_abandoned_question_is_done_in_the_bell(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    monkeypatch.setattr(sync, "notification_urls", lambda settings: [])
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "DSNP"}, "auto")
    sync.ask_for_input(run, "Enter the code sent to your e-mail")
    sync.ask_for_input(run, "Wrong code, try again")  # a new question: the old one is no longer waiting
    first, second = sync.read_inbox()["items"][::-1]
    assert first["action"].get("done") is True and not second["action"].get("done")
    run.finish("failed")  # stopped or failed while it asked: nothing waits for an answer
    assert all(item["action"].get("done") for item in sync.read_inbox()["items"]) and "prompt" not in run.card


@responses.activate
def test_an_episode_in_two_parts_waits_for_both(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(
        f"series:\n  222: {{service: MLT, title: https://mlt/koh, since: '{SINCE}', season_map: {{34: 29}}, parts: 2}}\n")
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(222, 34, 5, title="Koh-Lanta", aired=days_ago(0.01))])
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


def test_a_held_summary_is_kept_until_it_is_delivered_and_keeps_what_came_meanwhile(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    up = [False]
    got = []

    def send_to(url, level, title, message, details=None):
        got.append(message)
        if not up[0]:
            return "503 Service Unavailable"
        sync.write_atomic(sync.HELD_FILE, json.dumps([*sync.read_json(sync.HELD_FILE, []), {"level": "success", "title": "Came during"}]))
        return None
    monkeypatch.setattr(sync, "send_to", send_to)
    settings = {"targets": [{"url": "ntfy://ok", "levels": ["success", "warning", "error"]}]}
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "Failed: Show S01E04"}]))
    assert sync.send_held(settings) is False  # every address failed: the night's summary waits for the next try
    assert [h["title"] for h in sync.read_json(sync.HELD_FILE, [])] == ["Failed: Show S01E04"]
    up[0] = True
    assert sync.send_held(settings) is True  # delivered: gone, but not the message that came while it went
    assert [h["title"] for h in sync.read_json(sync.HELD_FILE, [])] == ["Came during"]
    assert "Failed: Show S01E04" in got[-1]
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "x"}]))
    assert sync.send_held({}) is False and not sync.HELD_FILE.exists()  # no address to send to: nothing to wait for
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "success", "title": "Downloaded: Show"}]))
    assert sync.send_held({"targets": [{"url": "ntfy://errors", "levels": ["error"]}]}) is False
    assert not sync.HELD_FILE.exists()  # the one address takes failures only: this summary has nowhere to go


def test_a_held_summary_no_address_ever_takes_is_dropped_after_an_hour_of_tries(tmp_path, monkeypatch, capsys):
    # Its only address is gone for good (a deleted webhook): tried each minute for an hour, then given up, said once
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    tries = []
    monkeypatch.setattr(sync, "send_to", lambda url, level, title, message, details=None: tries.append(url) or "404 Not Found")
    settings = {"targets": [{"url": "discord://gone", "levels": ["success", "warning", "error"]}]}
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "Failed: Show S01E04"}]))
    for _ in range(sync.HELD_TRIES - 1):
        assert sync.send_held(settings) is False
    # a new message held meanwhile: the summary is another one, with its own hour of tries
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "Failed: Show S01E04"}, {"level": "error", "title": "Failed: Show S01E05"}]))
    tries.clear()
    for _ in range(sync.HELD_TRIES - 1):
        assert sync.send_held(settings) is False
    assert sync.HELD_FILE.exists()
    assert sync.send_held(settings) is False and not sync.HELD_FILE.exists()
    assert "gave up" in capsys.readouterr().err
    assert sync.send_held(settings) is False and len(tries) == sync.HELD_TRIES  # nothing left to try


def test_an_address_with_no_level_ticked_gets_nothing_and_one_without_a_levels_key_gets_all(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    got = []
    monkeypatch.setattr(sync, "send_to", lambda url, level, title, message, details=None: got.append((url, level)) or None)
    settings = {"targets": [{"url": "ntfy://none", "levels": []}, {"url": "ntfy://old"}]}
    for level in sync.ALL_LEVELS:
        sync.deliver(settings, level, "t", "x")
    assert got == [("ntfy://old", level) for level in sync.ALL_LEVELS]


def test_quiet_hours_over_midnight(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    at = lambda hm: datetime.fromisoformat(f"2026-09-30T{hm}:00").replace(tzinfo=sync.LOCAL)
    quiet = {"quiet": {"from": "23:00", "to": "08:00"}}
    assert sync.in_quiet_hours(quiet, at("23:30")) and sync.in_quiet_hours(quiet, at("07:59"))
    assert not sync.in_quiet_hours(quiet, at("08:00")) and not sync.in_quiet_hours({}, at("02:00"))


def test_quiet_hours_typed_without_quotes_still_work_and_unreadable_ones_are_off(tmp_path, monkeypatch):
    # YAML reads an unquoted 23:00 as the number 1380 (minutes) but 08:00 as text: neither may break a notification
    sync = load(tmp_path, monkeypatch)
    at = lambda hm: datetime.fromisoformat(f"2026-09-30T{hm}:00").replace(tzinfo=sync.LOCAL)
    unquoted = {"quiet": {"from": 1380, "to": "08:00"}}
    assert sync.in_quiet_hours(unquoted, at("23:30")) and sync.in_quiet_hours(unquoted, at("07:59"))
    assert not sync.in_quiet_hours(unquoted, at("12:00"))
    assert sync.in_quiet_hours({"quiet": {"from": "23:00", "to": 480}}, at("02:00"))  # 8:00: 480
    for broken in ({"from": "late", "to": "08:00"}, {"from": 99999, "to": "08:00"}, {"from": 1.5, "to": "08:00"}, {"from": True, "to": "08:00"}):
        assert not sync.in_quiet_hours({"quiet": broken}, at("23:30"))
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    assert sync.notify({"quiet": {"from": 1380, "to": "08:00"}}, "success", "Downloaded: Show", "x") is False  # held, not a TypeError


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


SERVE = "http://serve:8786"


def serve_answering_jobs(monkeypatch, sync, answers):
    """The real Unshackle client over `responses`: each status poll gets the next of (HTTP status, JSON body)."""
    monkeypatch.setattr(sync.UNSHACKLE, "settings", {"unshackle_url": SERVE, "unshackle_api_key": "a-long-random-key"})
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: "j1")
    monkeypatch.setattr(sync.time, "sleep", lambda _: None)
    for status, body in answers:
        responses.add(responses.GET, f"{SERVE}/api/download/jobs/j1", status=status, json=body)
    responses.add(responses.DELETE, f"{SERVE}/api/download/jobs/j1", json={})


def cancels():
    return [c for c in responses.calls if c.request.method == "DELETE"]


@responses.activate
def test_one_http_500_from_a_status_poll_does_not_cancel_the_job(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    serve_answering_jobs(monkeypatch, sync, [(500, {"message": "database is locked"}),
                                             (200, {"status": "completed", "output_files": ["/downloads/x.mkv"]})])
    assert sync.run_job({"service": "X"}) == ["/downloads/x.mkv"]
    assert not cancels()


@responses.activate
def test_a_job_whose_status_answers_500_every_time_is_cancelled_after_the_usual_misses(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.POLL_MISSES == 12  # the usual misses, as before
    serve_answering_jobs(monkeypatch, sync, [(500, {"message": "database is locked"})] * sync.POLL_MISSES)
    try:
        sync.run_job({"service": "X"})
        raise AssertionError("a job whose status never came went on")
    except sync.UnshackleError:
        pass
    polls = [c for c in responses.calls if c.request.method == "GET"]
    assert len(polls) == sync.POLL_MISSES and len(cancels()) == 1


@pytest.mark.parametrize("message", ["Job not found", "HTTP 500: upstream failure"])  # a 404 is a 404, whatever it says
@responses.activate
def test_a_job_serve_does_not_know_still_ends_the_wait_at_once(tmp_path, monkeypatch, message):
    sync = load(tmp_path, monkeypatch)
    serve_answering_jobs(monkeypatch, sync, [(404, {"message": message})])
    try:
        sync.run_job({"service": "X"})
        raise AssertionError("a job that does not exist was waited for")
    except sync.UnshackleError:
        pass
    assert len([c for c in responses.calls if c.request.method == "GET"]) == 1 and len(cancels()) == 1


def test_a_download_that_failed_on_a_500_is_not_started_again(tmp_path, monkeypatch):
    # serve may have queued the job before it answered 500: a retry could run it twice into the same folder
    sync = load(tmp_path, monkeypatch)
    started = []

    def run_job(payload, run=None, **kw):
        started.append(payload)
        raise sync.JobFailed("unshackle serve: HTTP 500: Internal Server Error", "failed", "unshackle serve: HTTP 500: Internal Server Error")
    monkeypatch.setattr(sync, "run_job", run_job)
    with pytest.raises(sync.JobFailed):
        sync.run_job_retrying({"service": "X"}, sleep=lambda s: None)
    assert len(started) == 1


def test_shown_commands_hide_a_proxy_password_and_hand_written_dates_count_as_utc(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.to_args({"--proxy": "http://user:secret@proxy:8080"}) == ["--proxy", "http://***@proxy:8080"]
    assert sync.to_args({"--proxy": "http://user:se@cret@proxy:8080"}) == ["--proxy", "http://***@proxy:8080"]  # a raw @ in it
    assert sync.parse_time("2026-09-24").tzinfo is not None  # `since: 2026-09-24` typed in config.yaml


@responses.activate
def test_a_job_that_fails_after_its_first_part_imports_nothing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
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
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
    responses.get(f"{SONARR}/api/v5/episodefile/77", json={"quality": {"quality": {"id": 18, "name": "WEBDL-2160p"}}})
    responses.get(f"{SONARR}/api/v5/qualityprofile/1", json={"items": [{"quality": {"id": 3}}, {"quality": {"id": 18}}]})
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
    # a raw @ in the password: masked through the last @ before the host, not the first
    assert sync.no_credentials("at http://admin:pa@ss@sonarr:8989/api") == "at http://***@sonarr:8989/api"
    assert sync.no_credentials("http://sonarr/api?mail=a@b and https://u:p@h") == "http://sonarr/api?mail=a@b and https://***@h"  # a query is not a password
    assert sync.no_credentials("http://user:sec#r?t@proxy:8080") == "http://***@proxy:8080"  # nor stop at a raw # or ?
    # an @ in the query too: the password mask takes the ?, so the diagnostic hides what follows as the query
    from unshacklarr import web
    for url in ("http://u:p@host?email=a@b.com&token=SECRET1", "http://u:p@host?email=a@b.com!&token=SECRET1",
                "http://u:p@host?email=a@b.com;token=SECRET1", "http://u:p@host?email=a@b.com/path&token=SECRET1",
                "http://u:p@host#a@b.com&token=SECRET1",
                "http://u:p@one/path,http://u:p@host?email=a@b.com/path&token=SECRET1",  # two on a line
                "http://u:p@one/path/http://u:p@host?email=a@b.com/path&token=SECRET1",  # one inside another
                "http://u:p@host?email=a@b.com/path//tail&token=SECRET1",  # a // in the query
                "http://u:p@host?email=a@b.com&redirect=https://example.com/path&token=SECRET1",
                'http://u:p@host?mail=a@b.com/path//prefix"admin:SECRET1@internal/path',  # a password past a quote
                "http://u:p@host?mail=a@b.com/path//prefix'admin:SECRET1@internal/path"):
        assert "SECRET1" not in web.scrubbed(f"GET {url}") and "u:p" not in web.scrubbed(f"GET {url}"), url
    assert sync.no_credentials("http://u:abc@foo?hidden@[fe80::1%25eth0]:8080") == "http://***@[fe80::1%25eth0]:8080"
    import time
    start = time.monotonic()
    web.scrubbed("//***@a" * 20000)  # many masked addresses on one line: scanned once, not once each to the end
    web.scrubbed("https://u:p@host?token=a@" + "A" * 50000)  # a long token straight after: one way to split it
    assert time.monotonic() - start < 1
    assert web.scrubbed("http://u:p@sonarr:8989/api/v3?apikey=abc") == "http://***@sonarr:8989/api/v3?…"  # paths kept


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
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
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
    told, causes = [], iter([
        ("key not allowed", "AUTH_FAILED"),
        ("key not allowed", ""),
        ("key not allowed", ""),
        ("no space left", ""),
    ])

    def download(payload, run=None):
        cause, error_code = next(causes)
        raise sync.JobFailed(cause, "failed", cause, error_code=error_code)

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message, **k: told.append(message.split("\n")[0]))
    monkeypatch.setattr(sync, "by_title", lambda *a: None)
    for kind in ("burst", "burst", "auto", "burst"):  # the release burst, the next sync, a burst again
        sync.sync(sync.read_file(), {}, [episode(111, 2, 5)], kind=kind)
    cards = [json.loads(f.read_text()) for f in sync.RUNS_DIR.glob("*.json")]
    assert len(cards) == 1 and cards[0]["attempts"] == 4  # one line in Activity, its tries counted
    assert set(cards[0]["auth_failures"]) == {"RTLP"}
    assert cards[0]["auth_failures"]["RTLP"] < cards[0]["ended"]  # the later unrelated failure did not move the evidence
    assert told == ["key not allowed", "no space left"]  # each cause told once


def test_inherited_authentication_failure_keeps_its_service_identity(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)

    failed = sync.EpisodeRun(ep, {"service": "FIRST"}, "retry")
    failed.finish("failed", auth_failed=True)
    retry = sync.EpisodeRun(ep, {"service": "FIRST"}, "retry")
    retry.card["service"] = "SECOND"
    retry.finish("failed")

    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert card["auth_failures"] == {"FIRST": card["auth_failures"]["FIRST"]}


def test_a_fresh_preflight_failure_replaces_inherited_authentication_evidence(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)

    failed = sync.EpisodeRun(ep, {"service": "FIRST"}, "retry")
    failed.finish("failed", auth_failed=True)
    inherited_at = failed.card["auth_failures"]["FIRST"]
    retry = sync.EpisodeRun(ep, {"service": "FIRST"}, "retry")
    retry.finish("failed", auth_failed=True)

    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert card["auth_failures"]["FIRST"] > inherited_at


def test_unavailable_checks_keep_inherited_authentication_evidence(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)

    failed = sync.EpisodeRun(ep, {"service": "FIRST"}, "auto")
    failed.finish("failed", auth_failed=True)
    for _ in range(2):
        check = sync.EpisodeRun(ep, {"service": "FIRST"}, "auto")
        check.finish("unavailable")

    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert set(card["auth_failures"]) == {"FIRST"}


def test_fallback_success_clears_only_that_service_authentication_failure(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)

    failed = sync.EpisodeRun(ep, {"service": "FIRST"}, "retry")
    failed.finish("failed", auth_failed=True)
    retry = sync.EpisodeRun(ep, {"service": "FIRST"}, "retry")
    retry.card["service"] = "SECOND"
    retry.finish("downloaded")

    [card] = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
    assert set(card["auth_failures"]) == {"FIRST"}


def test_an_episode_in_none_of_the_accepted_languages_waits_undownloaded(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.speaks({"en-US"}, ["fr", "en"]) and sync.speaks({"fre"}, ["fr"]) and not sync.speaks({"fr-FR"}, ["fr-CA"])
    assert sync.speaks({"fr"}, ["fr-ca"])  # --a-lang fr-CA: the file's plain French tag may be it, as before
    assert sync.speaks({"fre-CA"}, ["fr-ca"]) and not sync.speaks({"fre-FR"}, ["fr-ca"])  # a three-letter tag with a region
    assert sync.speaks({"fr-CA"}, ["fre-CA"]) and sync.speaks({"fr"}, ["fra"])  # and an accepted code written that way too
    config = sync.read_file()
    assert sync.accepted_audio(config["series"][111], {**config, "settings": {"audio_accept": "fr, en"}}) == ["fr", "en"]
    config["series"][111]["audio_accept"] = "fr,en"
    tracks = {"S02E05": [{"language": "en"}], "S02E06": [{"language": "de"}, {"language": "de-AT"}]}  # what serve lists
    asked = []
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: asked.append(json) or {"episodes": [{"audio": tracks[json["wanted"][0]]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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


def test_picked_episodes_are_fetched_in_groups_and_come_back_sorted(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    asked = []

    def sonarr_get(path, **params):
        assert params.get("includeSubresources") == "series"  # Sonarr 5's name: without it, no series comes back
        asked.append(params["episodeIds"])
        return [{"id": i, "seriesId": 7, "seasonNumber": 1 + i // 100, "episodeNumber": i % 100} for i in params["episodeIds"]]

    monkeypatch.setattr(sync, "sonarr_get", sonarr_get)
    ids = list(range(500, 0, -1))
    picked = sync.chosen_episodes(ids)
    assert len(asked) > 1 and all(len(group) <= sync.SONARR_IDS_PER_REQUEST for group in asked)
    assert sorted(i for group in asked for i in group) == sorted(ids)
    assert picked == sorted(picked, key=lambda e: (e["seriesId"], e["seasonNumber"], e["episodeNumber"])) and len(picked) == 500
    asked.clear()
    sync.chosen_episodes([205, 206])
    assert asked == [[205, 206]]  # a small pick is still one request
    assert len(sync.chosen_episodes([1] + list(range(2, 202)) + [1])) == 201  # an id picked twice: one episode


@responses.activate
def test_the_missing_episodes_come_from_the_calendar_and_the_library_is_asked_once(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    have = {**episode(111, 2, 4), "hasFile": True}
    off = {**episode(111, 2, 6), "monitored": False}
    shelved = {**episode(111, 2, 7), "series": {**episode(111, 2, 7)["series"], "monitored": False}}
    responses.get(f"{SONARR}/api/v5/calendar", json=[have, episode(111, 2, 5), off, shelved])
    assert [e["id"] for e in sync.missing_episodes()] == [205]  # a file, an unmonitored episode or series: not wanted
    asked = responses.calls[-1].request.params
    assert asked["includeUnmonitored"] == "false" and asked["includeSubresources"] == "series" and asked["end"] > asked["start"]
    library = responses.get(f"{SONARR}/api/v5/series", json=[{"id": 7, "tvdbId": 111}])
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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


def test_a_fallback_profile_with_missing_language_clears_the_authentication_failure(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(fallback_profiles="alt", audio_accept="fr")

    def tracks(show, config, request, backend=None):
        return {"audio": {"en"}, "subtitles": set()} if request.get("profile") == "alt" else None

    def download(payload, run=None):
        raise sync.JobFailed("authentication failed", cause="401 Unauthorized", error_code="AUTH_FAILED")

    monkeypatch.setattr(sync, "tracks_on_service", tracks)
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "no_cdm", lambda *args, **kwargs: "")
    monkeypatch.setattr(sync, "apply_ladder", lambda *args: False)
    monkeypatch.setattr(sync, "notify", lambda *args, **kwargs: None)

    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")

    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert card["outcome"] == "unavailable"
    assert "auth_failures" not in card
    assert sync.read_authentication_observations()[""]["RTLP"]["state"] == "validated"


def test_classified_login_failure_survives_later_fallback_transport_failure(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["fallback_profiles"] = "alt"

    def download(payload, run=None):
        if payload.get("profile") == "alt":
            raise sync.JobFailed("network failed", cause="network failed")
        raise sync.JobFailed(
            "authentication failed",
            cause="401 Unauthorized",
            error_code="AUTH_FAILED",
        )

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "notify", lambda *args, **kwargs: None)
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")

    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert set(card["auth_failures"]) == {"RTLP"}


@pytest.mark.parametrize("profile_succeeds", [False, True])
def test_fallback_authentication_keeps_its_identity_across_its_profile_retries(
    tmp_path, monkeypatch, profile_succeeds
):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(
        fallback={"service": "MLT", "title": "https://mlt/show"},
        fallback_profiles="alt",
    )
    backends = {
        tag: type(
            "Backend",
            (),
            {"name": name, "mode": "remote", "settings": {}, "dl_config": lambda self: {}, "services": lambda self: []},
        )()
        for tag, name in (("RTLP", "primary"), ("MLT", "fallback"))
    }
    tried = []

    def download(payload, run=None):
        service, profile = payload["service"], payload.get("profile") or "default"
        tried.append((service, profile))
        if service == "RTLP":
            return []
        if profile == "default":
            raise sync.JobFailed("authentication failed", cause="401 Unauthorized", error_code="AUTH_FAILED")
        if not profile_succeeds:
            raise sync.JobFailed("network failed", cause="network failed")
        out = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "Show.S02E05.mkv").touch()
        return []

    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: backends[tag])
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "no_cdm", lambda *args, **kwargs: "")
    monkeypatch.setattr(sync, "apply_ladder", lambda *args: False)
    monkeypatch.setattr(sync, "by_title", lambda *args: None)
    monkeypatch.setattr(sync, "notify", lambda *args, **kwargs: None)
    for name in ("finalize", "check_audio", "check_subs", "import_episode"):
        monkeypatch.setattr(sync, name, lambda *args, **kwargs: None)

    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")

    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert tried == [("RTLP", "default"), ("MLT", "default"), ("MLT", "alt")]  # retried on the service that refused
    observations = sync.read_authentication_observations()
    assert observations["primary"]["RTLP"]["state"] == "validated"
    if profile_succeeds:
        assert observations["fallback"]["MLT"]["state"] == "validated" and card["outcome"] == "downloaded"
    else:
        assert card["auth_failure_backends"] == {"MLT": "fallback"}
        assert observations["fallback"]["MLT"]["state"] == "needs_user_action"


def test_an_episode_without_full_subtitles_in_a_required_language_waits(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["subs_accept"] = "fr"
    subtitles = {"S02E05": [{"language": "fr"}], "S02E06": [{"language": "fr", "forced": True}, {"language": "en"}]}
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [{"audio": [{"language": "en"}], "subtitles": subtitles[json["wanted"][0]]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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


def test_a_download_asked_in_one_audio_language_asks_it_first_and_accepts_it(tmp_path, monkeypatch):
    # The API's "audio": "fr" for a series set to English: French first, its English after it as a fallback, the French
    # file accepted though the series accepts English only; the series stays as it is, the next download its own again
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(options={"--a-lang": "en"}, audio_accept="en")
    monkeypatch.setattr(sync, "tracks_on_service", lambda show, config, request, backend=None: {"audio": {"fr", "en"}, "subtitles": set()})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    for name in ("finalize", "import_episode"):
        monkeypatch.setattr(sync, name, lambda *a, **k: None)
    downloads, accepted, queued = [], [], []
    monkeypatch.setattr(sync, "check_audio", lambda out, langs, *a: accepted.append(langs))

    def download(payload, run=None):
        downloads.append(payload)
        queued.extend(c.get("audio_override") for c in sync.waiting.values())
        if run and (job := sync.job_store().get_job(run.card.get("batch"))):
            if any(child.state == "waiting" and child.request.sonarr_episode_id != run.card["episodeId"] for child in job.children):
                queued.append(job.request.runtime_options().get("audio"))
        out = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "Show.mkv").touch()
    monkeypatch.setattr(sync, "run_job_retrying", download)
    from unshacklarr import jobs
    selected = [episode(111, 2, n) for n in (5, 6)]
    request = jobs.NormalizedJobRequest(None, None, tuple(jobs.episode_item(None, ep["id"]) for ep in selected), {"audio": "fr"})
    added = sync.job_store().admit(request)
    sync.sync(config, {}, selected, manual=True, kind="manual", audio="fr", batch=added.job_id)
    assert [d["a_lang"] for d in downloads] == [["fr", "en"]] * 2
    assert accepted == [["fr", "en"]] * 2
    assert queued == ["fr", "fr"]  # the queued card and the job on disk keep it, for a queue again and a restart
    cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert [c.get("audio_override") for c in cards] == ["fr", "fr"]
    assert config["series"][111]["options"] == {"--a-lang": "en"} and "asked_audio" not in config["series"][111]
    sync.sync(config, {}, [episode(111, 2, 7)], manual=True, kind="manual")
    assert downloads[-1]["a_lang"] == ["en"] and accepted[-1] == ["en"]  # without it: the series' own, as before

    show = {"service": "CRAVE", "title": "x", "asked_audio": "fr"}
    assert sync.download_request({**show, "options": {"--lang": "orig,en"}}, {}, "S01E01", tmp_path)["a_lang"] == ["fr", "orig", "en"]
    assert sync.download_request(show, {}, "S01E01", tmp_path)["a_lang"] == ["fr"]
    assert sync.accepted_audio(show, {}) == ["fr"]

    # queued again in its job while it runs, its card keeps the language: cancelled again, then queued again, it still asks it
    sync.running_jobs["20261117-000000-abcdef"] = {"episodes": [], "stubs": {}, "closed": False, "audio": "fr"}
    assert sync.add_to_job("20261117-000000-abcdef", episode(111, 2, 8), config["series"][111])
    assert sync.waiting[episode(111, 2, 8)["id"]]["audio_override"] == "fr"


def test_a_download_asked_in_one_audio_language_replaces_a_file_only_in_it(tmp_path, monkeypatch):
    # The API's "audio": "fr" for an episode that has a file: an English-only download is refused, the file kept;
    # for one with no file the series' English is still a fallback and imported
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(options={"--a-lang": "en"}, audio_accept="en")
    monkeypatch.setattr(sync, "tracks_on_service", lambda show, config, request, backend=None: {"audio": {"fr", "en"}, "subtitles": set()})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "finalize", lambda *a, **k: None)
    monkeypatch.setattr(sync, "audio_languages", lambda f: {"en"})
    imported = []
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace=False: imported.append(ep["id"]))

    def download(payload, run=None):
        out = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "Show.mkv").touch()
    monkeypatch.setattr(sync, "run_job_retrying", download)
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual", audio="fr", replace=True)
    assert imported == []
    [card] = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert card["outcome"] == "failed" and "No fr audio in the download (it has en)" in card["cause"]
    sync.sync(config, {}, [episode(111, 2, 6)], manual=True, kind="manual", audio="fr")
    assert imported == [episode(111, 2, 6)["id"]]


def test_a_download_asked_in_one_audio_language_keeps_it_on_an_attempt_the_service_lacks_it_for(tmp_path, monkeypatch):
    # The API's "audio": "fr" replacing a file, French not on the service yet: the attempt still saves "fr",
    # so a Retry of it asks French again and does not replace the file in the series' English
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(options={"--a-lang": "en"}, audio_accept="en")
    monkeypatch.setattr(sync, "tracks_on_service", lambda show, config, request, backend=None: {"audio": {"en"}, "subtitles": set()})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual", audio="fr", replace=True)
    [card] = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json")]
    assert card["outcome"] == "unavailable" and card.get("audio_override") == "fr" and card.get("replace") is True


def test_a_download_asked_in_one_audio_language_replaces_a_file_only_with_proof_of_it(tmp_path, monkeypatch):
    # The API's "audio": "fr" replacing a file: a download with no French tag (none at all, or not an MKV) is refused,
    # the file kept; for an episode with no file an untagged download is still imported, as before
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    monkeypatch.setattr(sync, "tracks_on_service", lambda show, config, request, backend=None: {"audio": {"fr"}, "subtitles": set()})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "finalize", lambda *a, **k: None)
    monkeypatch.setattr(sync, "audio_languages", lambda f: set())
    imported, name = [], ["Show.mkv"]
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace=False: imported.append(ep["id"]))

    def download(payload, run=None):
        out = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / name[0]).touch()
    monkeypatch.setattr(sync, "run_job_retrying", download)
    for number, name[0] in ((5, "Show.mkv"), (6, "Show.mp4")):
        sync.sync(config, {}, [{**episode(111, 2, number), "hasFile": True, "episodeFileId": 9}], manual=True, kind="manual",
                  audio="fr", replace=True)
    assert imported == []
    causes = [json.loads(p.read_text())["cause"] for p in (tmp_path / "runs").glob("*.json")]
    assert len(causes) == 2 and all("No fr audio in the download (it has no language tag)" in c for c in causes)
    name[0] = "Show.mkv"
    sync.sync(config, {}, [episode(111, 2, 7)], manual=True, kind="manual", audio="fr", replace=True)
    assert imported == [episode(111, 2, 7)["id"]]


@responses.activate
def test_a_download_only_series_is_downloaded_never_imported_nor_cleaned(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text((tmp_path / "config.yaml").read_text().replace("options: {--noatmos: false}", "download_only: true, options: {--noatmos: false}"))
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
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



@responses.activate
def test_a_download_only_episode_in_a_subfolder_is_posted_with_its_subfolder(tmp_path, monkeypatch):
    # finalize renames a file where it is: the after-download script gets the path it has, subfolders kept
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text((tmp_path / "config.yaml").read_text().replace("options: {--noatmos: false}", "download_only: true, options: {--noatmos: false}"))
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def dl(out, wanted):
        (out / "Show" / "Season 2").mkdir(parents=True)
        (out / "Show" / "Season 2" / "Show.S02E05.mkv").write_bytes(b"x")

    posted = []
    use_tools(monkeypatch, sync, fake_tools([], dl, {}))
    monkeypatch.setattr(sync, "after_download", lambda ep, show, run, files, imported: posted.append(files))
    assert sync.main() == 0
    assert len(posted) == 1 and [f.split("unshackle-111-S02E05/", 1)[1] for f in posted[0]] == ["Show/Season 2/Show.S02E05.mkv"]

def test_each_service_downloads_with_its_own_unshackle_server(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sync.apply_settings({**sync.SETTINGS, "backends": [{"name": "vpn", "url": "http://vpn:8786", "api_key": "k2", "downloads": "/vpn/dl"}]})
    vpn = sync.BACKENDS["vpn"]
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: SERVICES)
    monkeypatch.setattr(vpn, "services", lambda: [{"tag": "CRAVE", "cli_params": []}, {"tag": "NF", "cli_params": []}])
    monkeypatch.setattr(vpn, "dl_config", lambda: {})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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


def test_a_track_at_a_standard_height_keeps_that_class_however_wide_it_is(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    assert sync.eq_height({"width": 1998, "height": 1080}) == 1080 and sync.eq_height({"width": 4096, "height": 2160}) == 2160
    assert sync.eq_height({"width": 1920, "height": 800}) == 1080 and sync.eq_height({"width": 1920, "height": 960}) == 1080
    assert sync.eq_height({"width": 1918, "height": 802}) == 1080 and sync.eq_height({"width": 3840, "height": 1920}) == 2160
    assert sync.eq_height({"width": 4096, "height": 1440}) == 2304  # far wider: a crop of a bigger picture, by its width as before
    assert sync.eq_height({"width": 2160, "height": 1080}) == 1080  # 2:1 at full height


def test_the_page_classes_tracks_as_the_server_does(tmp_path, monkeypatch):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    sync = load(tmp_path, monkeypatch)
    src = (Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "quality.js").read_text()
    code = re.search(r"^const HEIGHTS = .*?^const eqHeight = (?:[^\n]*;$|.*?^\};$)", src, re.M | re.S).group(0)  # the page's copy
    sizes = [(1998, 1080), (4096, 2160), (4096, 1440), (2160, 1080), (1920, 800), (1920, 960), (1918, 802), (3840, 1920), (1280, 534), (1280, 720), (1920, 1080), (1000, 1000)]
    run = subprocess.run(["node", "-e", code + f"\nconsole.log(JSON.stringify({json.dumps(sizes)}.map(([width, height]) => eqHeight({{width, height}}))))"],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [sync.eq_height({"width": w, "height": h}) for w, h in sizes]


def test_a_ladder_takes_widescreen_tracks_by_their_16_9_height_and_its_language_order(tmp_path, monkeypatch):
    # From #11, by mj23au: a cropped 1920x800 film is 1080p to Unshackle's own --quality
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["ladder"] = "1080p"
    config["quality_ladders"] = [{**sync.BUILTIN_LADDERS[0], "audio": ["en-AU", "en"], "subtitles": ["fr"]}]
    tracks = {"video": [{"height": 800, "width": 1920, "codec": "AVC", "range": "SDR"}],
              "audio": [{"language": "en-GB"}, {"language": "de"}], "subtitles": [{"language": "fr", "forced": True}, {"language": "en"}]}
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [tracks]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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


def test_an_episode_its_very_title_finds_under_another_number_is_asked_there(tmp_path, monkeypatch):
    # RBT on 9Now: S21E06 is its S05E166 by the first of its stories; S19E07, its second story, is not listed
    sync = load(tmp_path, monkeypatch)
    listing = {"available": {2106: {"service": "S05E166", "match": "title", "same": True}}, "listed": {"S05E166"}, "titled": {"S05E166"}}
    monkeypatch.setattr(sync, "find_by_title", lambda show, ep: listing)
    assert sync.wrong_number({}, episode(111, 21, 6), "S21E06", None) == {"service": "S05E166", "match": "title", "unlisted": True}
    assert sync.wrong_number({}, episode(111, 19, 7), "S19E07", None) is None  # asked as before: not on the service yet

@responses.activate
def test_another_sonarr_gets_its_own_copy_with_its_own_ladder(tmp_path, monkeypatch):
    # From #10, by mj23au: sonarr for 1080p, sonarr-4k for 4K, the same series set up once
    sync = load(tmp_path, monkeypatch)
    sync.apply_settings({**sync.SETTINGS, "sonarrs": [{"name": "sonarr-4k", "url": "http://sonarr-4k:8989", "api_key": "k4",
                                                        "downloads": "/4k-sees", "quality_ladder": "4K, then 1080p"}]})
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
    responses.get("http://sonarr-4k:8989/api/v5/calendar", json=[{**episode(111, 2, 5), "id": 9905}, episode(999, 1, 1)])  # 999: not set up here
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
    monkeypatch.setattr(sync, "apply_ladder", lambda show, config, request, backend=None: asked.append((sync.instance() or {}).get("name"), ) or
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


def test_another_sonarr_takes_the_same_episodes_the_main_one_does(tmp_path, monkeypatch):
    # Early releases and a series' own schedule reach the second Sonarr too, for the series set up here only
    sync = load(tmp_path, monkeypatch)
    inst = with_4k(sync)
    now = datetime.now(timezone.utc)
    show = lambda tvdb: {"tvdbId": tvdb, "monitored": True}
    ep = lambda id_, tvdb: {"id": id_, "seasonNumber": 1, "episodeNumber": id_, "airDateUtc": days_ago(1), "series": show(tvdb)}
    plan = [(show(111), [{"id": 3, "seasonNumber": 1, "episodeNumber": 3}], {3: now - timedelta(hours=5)})]
    monkeypatch.setattr(sync, "missing_episodes", lambda: [ep(1, 111), ep(3, 111), ep(4, 999)])  # 3: dated by its schedule
    monkeypatch.setattr(sync, "early_episodes", lambda config, at: [ep(2, 111), ep(5, 999)])
    monkeypatch.setattr(sync, "broadcast_plans", lambda config, fresh=False: plan)
    taken = []
    monkeypatch.setattr(sync, "sync", lambda config, settings, episodes, **kw: taken.extend(e["id"] for e in episodes) or 0)
    assert sync.sync_instance(inst, sync.read_file(), {}) == 0
    assert sorted(taken) == [1, 2, 3]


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
    sync.apply_settings({
        **sync.SETTINGS,
        "backends": [{"name": "vpn", "url": "http://vpn:8786", "api_key": "test-key"}],
    })
    config.setdefault("service_defaults", {})["RTLP"] = {"backend": "vpn"}
    alt = sync.fallback_show(config["series"][111])
    assert alt["service"] == "MLT" and "season_map" not in alt and alt["episode_offset"] == 1  # its own numbering, not the main one's
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out, backend=None: {
        "service": show["service"], "title_id": show["title"], "wanted": [wanted], "output_dir": str(out),
    })
    asked = []

    def download(payload, run=None):
        asked.append((payload["service"], payload["wanted"][0], run.card.get("backend")))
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
    assert asked == [("RTLP", "S09E05", "vpn"), ("MLT", "S02E06", "")] and imported == [205]
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["service"] == "MLT" and card["fallback"] == "RTLP" and card["outcome"] == "downloaded"


def fallback_run(sync, tmp_path, monkeypatch, own, fallback_delivers=True):
    config = sync.read_file()
    config["series"][111].update(fallback={"service": "MLT", "title": "https://mlt/show"}, fallback_profiles="default, alt")
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out, backend=None: {
        "service": show["service"], "title_id": show["title"], "wanted": [wanted], "output_dir": str(out),
    })
    asked = []

    def download(payload, run=None):
        asked.append((payload["wanted"][0], payload["service"], payload.get("profile") or "default"))
        if payload["service"] == "MLT":
            if fallback_delivers:
                out = Path(payload["output_dir"])
                out.mkdir(parents=True, exist_ok=True)
                (out / "Show.S02E05.mkv").write_bytes(b"x")
            return
        own(payload)

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    for name in ("finalize", "check_audio", "import_episode"):
        monkeypatch.setattr(sync, name, lambda *a, **k: None)
    return config, asked


def test_the_language_fallback_finishes_when_the_fallback_service_delivers(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)

    def own(payload):
        raise sync.Missing("audio", ["fr"], {"en"})

    config, asked = fallback_run(sync, tmp_path, monkeypatch, own)
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert asked == [("S02E05", "RTLP", "default"), ("S02E05", "MLT", "default")]
    assert card["outcome"] == "downloaded" and card["service"] == "MLT" and card["fallback"] == "RTLP"


def test_the_language_fallback_never_reads_the_login_error_of_an_earlier_episode(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)

    def own(payload):
        if payload["wanted"][0] == "S02E05":
            raise sync.UnshackleError("unshackle serve: 401 Unauthorized: your session has expired")
        raise sync.Missing("audio", ["fr"], {"en"})

    config, asked = fallback_run(sync, tmp_path, monkeypatch, own, fallback_delivers=False)
    sync.sync(config, {}, [episode(111, 2, 5), episode(111, 2, 6)], manual=True, kind="manual")
    assert [a for a in asked if a[0] == "S02E06"] == [("S02E06", "RTLP", "default"), ("S02E06", "MLT", "default")]  # no profile for it


def test_a_release_time_is_learnt_once_clear_and_never_over_one_set(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    seen = {f"unshackle-111-S02E0{n}": {"tvdbId": 111, "aired": f"2026-09-0{n}T19:00:00Z", "not_yet": f"2026-09-0{n}T20:55:00Z",
                                         "available": f"2026-09-0{n}T21:05:00Z"} for n in (1, 2, 3)}
    sync.write_atomic(sync.SEEN_FILE, json.dumps(seen))
    learnt, told = [], []
    monkeypatch.setattr(sync, "on_release_learned", lambda tvdb, at, day: learnt.append((tvdb, at, day)) or True)
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    ep = episode(111, 2, 4)
    sync.learn_release(ep, {"service": "RTLP"}, {})
    assert learnt == [] and told == []  # off by default
    sync.SETTINGS["release_learn"] = True
    sync.learn_release(ep, {"service": "RTLP", "release_time": "20:00"}, {})
    assert learnt == []  # one set by hand stays
    sync.learn_release(ep, {"service": "RTLP"}, {})
    assert learnt == [(111, sync.suggest_release(list(seen.values()))["time"], 0)] and told == ["Release time set: Show"]


def test_a_learnt_release_time_is_told_once_for_the_whole_run(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    seen = {f"unshackle-111-S02E0{n}": {"tvdbId": 111, "aired": f"2026-09-0{n}T19:00:00Z", "not_yet": f"2026-09-0{n}T20:55:00Z",
                                         "available": f"2026-09-0{n}T21:05:00Z"} for n in (1, 2, 3)}
    sync.write_atomic(sync.SEEN_FILE, json.dumps(seen))
    stored, told = {}, []

    def learned(tvdb, at, day):  # like web.release_learned: only the first write counts
        if tvdb in stored:
            return False
        stored[tvdb] = at
        return True

    monkeypatch.setattr(sync, "on_release_learned", learned)
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    sync.SETTINGS["release_learn"] = True
    show = {"service": "RTLP"}  # read once when the run started, so it never shows the time written since
    for number in (4, 5, 6):
        sync.learn_release(episode(111, 2, number), show, {})
    assert told == ["Release time set: Show"]


def test_a_release_time_set_by_hand_during_the_run_is_not_told(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    seen = {f"unshackle-111-S02E0{n}": {"tvdbId": 111, "aired": f"2026-09-0{n}T19:00:00Z", "not_yet": f"2026-09-0{n}T20:55:00Z",
                                         "available": f"2026-09-0{n}T21:05:00Z"} for n in (1, 2, 3)}
    sync.write_atomic(sync.SEEN_FILE, json.dumps(seen))
    told = []
    monkeypatch.setattr(sync, "on_release_learned", lambda tvdb, at, day: False)
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    sync.SETTINGS["release_learn"] = True
    sync.learn_release(episode(111, 2, 4), {"service": "RTLP"}, {})
    assert told == []


def test_the_preferred_audio_is_added_to_the_file_it_has(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    original_backend_for = sync.backend_for
    selected_backends = []
    monkeypatch.setattr(
        sync,
        "backend_for",
        lambda service, current_config=None: selected_backends.append(service)
        or original_backend_for(service, current_config),
    )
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
    def import_audio(e, out, replace=False):
        imported.append((sorted(f.name for f in out.iterdir()), replace))
        sync.record_authentication_observation(
            "RTLP", "", "needs_user_action", datetime.now(timezone.utc).isoformat()
        )

    monkeypatch.setattr(sync, "import_episode", import_audio)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    assert sync.add_track(205, "fr") is True
    assert selected_backends == ["RTLP"]
    assert asked[0]["title_id"] == "https://service/season-two" and asked[0]["wanted"] == ["S01E05"]
    assert asked[0]["audio_only"] is True and asked[0]["a_lang"] == ["fr"] and "lang" not in asked[0]
    merge = calls[-1]
    assert merge[:4] == ["mkvmerge", "-q", "-o", str(tmp_path / "unshackle-111-S02E05" / "Show - S02E05.mkv.part")]
    assert str(library / "Show - S02E05.mkv") in merge and merge[-1].endswith("audio.mka")
    # the French audio is the default one; French subtitles only its forced ones, the full ones off
    lib = merge.index(str(library / "Show - S02E05.mkv"))
    assert merge[4:lib] == ["--default-track-flag", "1:0", "--default-track-flag", "2:0", "--default-track-flag", "3:1"]
    assert merge[-3:-1] == ["--default-track-flag", "0:1"]
    assert imported == [(["Show - S02E05.mkv"], True)]  # the joined file only, in place of the library's
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["kind"] == "upgrade" and card["outcome"] == "downloaded"
    assert sync.read_authentication_observations()[""]["RTLP"]["state"] == "needs_user_action"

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
    # a folder it cannot write: the attempt ends failed, never a card left running, and no second download
    monkeypatch.setattr(sync, "read_file", lambda: config)
    shutil.rmtree(folder, ignore_errors=True)
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: (_ for _ in ()).throw(PermissionError("denied")))
    assert sync.add_track(205, "fr") is True
    newest = max((tmp_path / "runs").glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
    assert json.loads(newest.read_text())["outcome"] == "failed"


def test_audio_only_authentication_failure_is_kept_as_evidence(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda path, **params: {
            "path": "/tv/Show/Season 02/Show - S02E05.mkv",
            "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264",
        },
    )
    monkeypatch.setattr(
        sync,
        "run_job_retrying",
        lambda payload, run=None: (_ for _ in ()).throw(
            sync.JobFailed("authentication failed", error_code="AUTH_FAILED")
        ),
    )

    assert sync.add_track(205, "fr") is True
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert set(card["auth_failures"]) == {"RTLP"}


def test_authentication_observations_are_private_and_backend_isolated(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)

    failed = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual")
    failed.card["backend"] = "vpn"
    failed.finish("failed", auth_failed=True)
    passed = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual")
    passed.card["backend"] = ""
    passed.finish("downloaded")

    observations = sync.read_authentication_observations()
    assert observations[""]["RTLP"]["state"] == "validated"
    assert observations["vpn"]["RTLP"]["state"] == "needs_user_action"
    assert sync.AUTHENTICATION_FILE.stat().st_mode & 0o777 == 0o600

    sync.record_authentication_observation("RTLP", "vpn", "validated", "2000-01-01T00:00:00+00:00")
    vpn_observation = sync.read_authentication_observations()["vpn"]["RTLP"]
    assert vpn_observation["state"] == "needs_user_action"
    assert vpn_observation["validated_at"] == "2000-01-01T00:00:00+00:00"


def test_late_import_completion_does_not_overwrite_a_newer_authentication_failure(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RTLP"}, "manual")
    run.card["auth_validations"] = {
        "RTLP": {"backend": "", "observed_at": "2000-01-01T00:00:00+00:00"}
    }
    sync.record_authentication_observation("RTLP", "", "needs_user_action", "2001-01-01T00:00:00+00:00")

    run.finish("downloaded")

    assert sync.read_authentication_observations()[""]["RTLP"]["state"] == "needs_user_action"


def test_preflight_authentication_failure_keeps_the_selected_backend(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    error = sync.UnshackleError("authentication failed")
    error.error_code = "AUTH_FAILED"
    backend = type(
        "Backend", (), {"name": "vpn", "settings": {}, "dl_config": lambda self: {}, "services": lambda self: []}
    )()
    monkeypatch.setattr(sync, "backend_for", lambda *args: backend)
    monkeypatch.setattr(sync, "no_cdm", lambda *args, **kwargs: "")
    monkeypatch.setattr(sync, "apply_ladder", lambda *args: (_ for _ in ()).throw(error))
    monkeypatch.setattr(sync, "notify", lambda *args, **kwargs: None)

    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")

    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert card["auth_failure_backends"] == {"RTLP": "vpn"}


def test_authentication_observation_write_failure_still_finishes_the_run(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RTLP"}, "manual")
    pruned = []
    monkeypatch.setattr(sync, "record_authentication_observation", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(sync, "prune_runs", lambda: pruned.append(True))

    run.finish("downloaded")

    assert run.id not in sync.EpisodeRun.active
    assert pruned == [True]
    assert json.loads((sync.RUNS_DIR / f"{run.id}.json").read_text())["outcome"] == "downloaded"


def test_the_added_audio_is_written_as_a_matroska_file_whatever_the_library_file_is_called(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    file = {}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: file)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: (
        Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True), (Path(payload["output_dir"]) / "audio.mka").write_bytes(b"fr")))
    calls, imported = [], []

    def tools(cmd, **_):
        calls.append(cmd)
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: imported.append((sorted(f.name for f in out.iterdir()), replace)))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    for name, written in (("Show - S02E05.mp4", "Show - S02E05.mkv"), ("Show - S02E05.mkv", "Show - S02E05.mkv")):
        (library / name).write_bytes(b"video")
        file.update(path=f"/tv/Show/Season 02/{name}", sceneName="Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264")
        shutil.rmtree(tmp_path / "unshackle-111-S02E05", ignore_errors=True)
        assert sync.add_track(205, "fr") is True
        assert calls[-1][:4] == ["mkvmerge", "-q", "-o", str(tmp_path / "unshackle-111-S02E05" / f"{written}.part")]
        assert imported[-1] == ([written], True)  # the one file, in place of the library's: Sonarr drops the old .mp4


@pytest.mark.parametrize("code", [2, -9, "stuck", "rename"])  # an error, killed (a negative code), never ends, or not renamed
@pytest.mark.parametrize("audio", ["audio.mka", "audio.mkv"])  # the audio alone may come in a video container
def test_a_failed_audio_join_leaves_no_partial_file_for_import(tmp_path, monkeypatch, code, audio):
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    file = {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: file)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")

    def download(payload, run=None):
        (Path(payload["output_dir"]) / audio).parent.mkdir(parents=True, exist_ok=True)
        (Path(payload["output_dir"]) / audio).write_bytes(b"fr")

    def tools(cmd, **kwargs):
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"half")  # disk full: the output is cut short
        if code == "stuck":
            assert kwargs.get("timeout") == sync.MKV_WRITE_TIMEOUT  # without one, the sync would wait for good
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if code == "rename":
            return subprocess.CompletedProcess(cmd, 0, stdout="")
        return subprocess.CompletedProcess(cmd, code, stdout="Error: disk full")

    if code == "rename":  # only the merge's own rename refused (a share's permissions): the run's files still saved
        real_replace = sync.os.replace

        def refused(src, dst):
            if str(src).endswith(".part"):
                raise PermissionError(13, "Permission denied")
            return real_replace(src, dst)
        monkeypatch.setattr(sync.os, "replace", refused)
    imported = []
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: imported.append(out))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    assert sync.add_track(205, "fr") is True
    folder = tmp_path / "unshackle-111-S02E05"
    assert not (folder / "Show - S02E05.mkv").exists() and not folder.exists()  # nothing left for Import to pick up
    assert imported == []
    card = next(json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))
    assert card["outcome"] == "failed"
    assert {"stuck": "mkvmerge did not finish within 1 h 00 min", "rename": "could not be renamed: [Errno 13] Permission denied"}.get(
        code, "mkvmerge could not add the audio: Error: disk full") in card["cause"]
    assert sync.leftovers() == []
    assert (library / "Show - S02E05.mkv").read_bytes() == b"video"


def test_a_failed_audio_add_never_deletes_through_a_folder_swapped_for_a_link(tmp_path, monkeypatch):
    code, audio = 2, "audio.mkv"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "film.mkv").write_bytes(b"keep me")
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    file = {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: file)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")

    def download(payload, run=None):
        out = Path(payload["output_dir"])
        shutil.rmtree(out, ignore_errors=True)
        out.symlink_to(elsewhere, target_is_directory=True)  # another writer of the shared folder swaps it for a link

    def tools(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"half")  # disk full: the output is cut short
        return subprocess.CompletedProcess(cmd, code, stdout="Error: disk full")

    imported = []
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: imported.append(out))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    assert sync.add_track(205, "fr") is True
    assert (elsewhere / "film.mkv").read_bytes() == b"keep me"  # refused, and nothing deleted through the link


def test_a_failed_audio_add_never_deletes_through_a_folder_swapped_after_its_check(tmp_path, monkeypatch):
    # another writer of the shared folder swaps it for a link between the clean-up's look at it and its deletes
    code = 2
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "audio.mkv").write_bytes(b"keep me")
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    file = {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: file)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    folder = {}

    def download(payload, run=None):
        out = folder["out"] = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "audio.mkv").write_bytes(b"audio")

    def tools(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        folder["failed"] = True
        return subprocess.CompletedProcess(cmd, code, stdout="Error: disk full")

    real_is_symlink, real_open = Path.is_symlink, sync.os.open

    def swap():
        if folder.get("failed") and not folder.get("swapped"):
            folder["swapped"] = True
            shutil.rmtree(folder["out"])
            folder["out"].symlink_to(elsewhere, target_is_directory=True)

    def is_symlink(self):
        answer = real_is_symlink(self)
        if self == folder.get("out") and not answer:  # looked at once it failed: swapped right after
            swap()
        return answer

    def open_(path, *a, **k):
        if Path(path) == folder.get("out"):  # or swapped as it is opened
            swap()
        return real_open(path, *a, **k)
    monkeypatch.setattr(Path, "is_symlink", is_symlink)
    monkeypatch.setattr(sync.os, "open", open_)
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: None)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    assert sync.add_track(205, "fr") is True
    assert folder["swapped"] and (elsewhere / "audio.mkv").read_bytes() == b"keep me"


@pytest.mark.parametrize("handles", [True, False])  # False: Windows, with no folder handles
def test_unlink_inside_deletes_only_what_is_really_inside(tmp_path, monkeypatch, handles):
    import errno
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "NO_FOLLOW_FDS", handles and sync.NO_FOLLOW_FDS)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "film.mkv").write_bytes(b"keep me")
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    plain, nested, loop = out / "audio.mkv", out / "sub" / "audio.mka", out / "loop.mkv"
    plain.write_bytes(b"a")
    nested.write_bytes(b"a")
    loop.symlink_to(loop.name)
    assert sync.unlink_inside(out, [plain, nested, loop]) == []
    assert not plain.exists() and not nested.exists() and not loop.is_symlink()
    linked = tmp_path / "linked"
    linked.symlink_to(elsewhere, target_is_directory=True)
    assert sync.unlink_inside(linked, [linked / "film.mkv"]) == []
    assert (elsewhere / "film.mkv").read_bytes() == b"keep me"  # a linked folder: nothing deleted through it
    plain.write_bytes(b"a")

    def full(*a, **k):
        raise OSError(errno.EMFILE, "Too many open files")
    monkeypatch.setattr(sync.os, "open", full)
    monkeypatch.setattr(Path, "unlink", full)
    assert sync.unlink_inside(out, [plain]) == [plain] and plain.exists()  # left, and said: not taken for a link


def test_a_failed_audio_add_survives_a_file_that_links_to_itself(tmp_path, monkeypatch):
    # on Python 3.12 (the image's) resolving a link to itself raises: the failure must still be recorded, the link removed
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111]["season_pages"] = {2: {"url": "https://service/season-two"}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    file = {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: file)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    links = []

    def download(payload, run=None):
        link = Path(payload["output_dir"]) / "audio.mkv"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(link.name)  # planted in the shared folder: a link to itself
        links.append(link)

    def tools(cmd, **_):
        tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))

    finished = []
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    real_finish = sync.EpisodeRun.finish
    monkeypatch.setattr(sync.EpisodeRun, "finish", lambda self, outcome, *a, **k: finished.append(outcome) or real_finish(self, outcome, *a, **k))
    assert sync.add_track(205, "fr") is True
    assert finished == ["failed"] and not links[0].is_symlink()  # refused, recorded, and the link itself removed


def test_a_series_can_send_only_its_failures_or_nothing(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sent, boxed = [], []
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message, *a, **k: sent.append(level) or True)
    monkeypatch.setattr(sync, "inbox_add", lambda level, title, message, action=None, batch=None: boxed.append(level))
    for mode, level in (("failures", "success"), ("failures", "error"), ("none", "error"), (None, "success")):
        sync.notify_series({"notify": mode} if mode else {}, {}, level, "t", "m")
    assert sent == ["error", "success"] and boxed == ["success", "error"]  # the bell keeps what is not sent


def test_the_import_catch_all_follows_the_series_notification_setting(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: (Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True), (Path(payload["output_dir"]) / "Show.S02E05.mkv").touch()))
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    for name in ("finalize", "check_audio", "check_subs"):
        monkeypatch.setattr(sync, name, lambda *a, **k: None)
    monkeypatch.setattr(sync, "import_episode", lambda *a, **k: (_ for _ in ()).throw(ValueError("disk exploded")))  # not one the finish step expects
    sent = []
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: sent.append((level, title)) or True)
    boxed = []
    monkeypatch.setattr(sync, "inbox_add", lambda level, title, *a, **k: boxed.append(title))
    for mode, number in (("none", 5), (None, 6)):
        config = sync.read_file()
        config["series"][111]["notify"] = mode
        sync.sync(config, {}, [episode(111, 2, number)], manual=True, kind="manual")
    cards = {c["sxxeyy"]: c for c in (json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json"))}
    assert [c["outcome"] for _, c in sorted(cards.items())] == ["failed", "failed"]
    assert all("ValueError: disk exploded" in c["cause"] for c in cards.values())
    assert sent == [("error", "Not imported: Show S02E06")] and boxed == ["Not imported: Show S02E05"]  # the bell keeps what the series does not send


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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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
        def cancel(self, job_id):
            error = UnshackleError(self.cancel_error)
            error.status = 404 if "not found" in self.cancel_error else 0  # serve's own answer carries its status
            raise error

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


def serve_error(message, status=0, retry_after=0):
    from unshacklarr.backend import UnshackleError
    error = UnshackleError(message)
    error.status, error.retry_after = status, retry_after
    return error


@pytest.mark.parametrize("refusal", [serve_error("Unshackle: HTTP 500: boom", 500), serve_error("Unshackle: HTTP 401: key", 401),
                                     serve_error("busy", retry_after=1), serve_error("http://x redirects to http://y/", 0)])
def test_a_serve_that_answers_without_naming_the_job_gone_keeps_it_unconfirmed(tmp_path, monkeypatch, refusal):
    # #197: only serve saying "no such job" (404) frees the folder; a busy or failing one may still be writing to it
    sync = load(tmp_path, monkeypatch)
    run = type("Run", (), {"card": {"unconfirmed_job": {"backend": "", "job_id": "j1"}}})()
    serve = type("Serve", (), {"job": lambda self, job_id: (_ for _ in ()).throw(refusal)})()
    monkeypatch.setattr(sync, "backend_named", lambda name: serve)
    with pytest.raises(sync.UnshackleError):
        sync.unconfirmed_still_on(run)
    assert run.card["unconfirmed_job"]["job_id"] == "j1"  # asked again by the next try, no second download started

    gone = serve_error("Unshackle: HTTP 404: Job not found", 404)
    serve = type("Serve", (), {"job": lambda self, job_id: (_ for _ in ()).throw(gone)})()
    monkeypatch.setattr(sync, "backend_named", lambda name: serve)
    assert sync.unconfirmed_still_on(run) is None and "unconfirmed_job" not in run.card


@pytest.mark.parametrize("refused, marked", [(serve_error("Unshackle: HTTP 500: boom", 500), True),
                                             (serve_error("Unshackle: HTTP 401: key", 401), True),
                                             (serve_error("busy", retry_after=1), True),
                                             (serve_error("Unshackle: HTTP 404: Job not found", 404), False)])
def test_a_cancel_serve_did_not_accept_leaves_the_job_unconfirmed(tmp_path, monkeypatch, refused, marked):
    sync = load(tmp_path, monkeypatch)

    class Serve:
        name = ""
        def download(self, payload): return "j1"
        def job(self, job_id): raise serve_error("Unshackle: HTTP 404: Job not found", 404)  # not transient: gives up at once
        def cancel(self, job_id): raise refused

    run = sync.EpisodeRun({"id": 5, "seriesId": 1, "series": {"title": "Show", "tvdbId": 111}, "seasonNumber": 1,
                           "episodeNumber": 5}, {"service": "X"}, "manual")
    with pytest.raises(sync.UnshackleError):
        sync.follow_job(Serve(), {"service": "X"}, run, 0)
    assert ("unconfirmed_job" in run.card) is marked


class BusyClock:
    """time for sync alone: a sleep moves the clock on at once, and a wait that never ends fails instead of hanging."""
    def __init__(self): self.now = 0.0
    def monotonic(self): return self.now
    def sleep(self, seconds):
        self.now += seconds
        assert self.now < 10 * 3600, "still following a job serve only answers busy to"


def test_a_serve_busy_for_two_hours_gives_the_download_up_and_frees_its_slot(tmp_path, monkeypatch):
    # #227: an hourly limit (Retry-After 3600) waited through, but a serve that never stops answering 429 no longer
    # holds the job's slot until DownStream restarts
    sync = load(tmp_path, monkeypatch)
    clock = BusyClock()
    monkeypatch.setattr(sync, "time", clock)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    cancelled = []

    class Serve:
        name = "nas"
        def download(self, payload): return "j1"
        def job(self, job_id): raise serve_error("unshackle serve is busy: its limit of requests for this key is reached",
                                                 429, retry_after=3600)
        def cancel(self, job_id): cancelled.append(job_id)

    monkeypatch.setattr(sync, "backend_named", lambda name=None: Serve())
    run = sync.EpisodeRun({"id": 5, "seriesId": 1, "series": {"title": "Show", "tvdbId": 111}, "seasonNumber": 1,
                           "episodeNumber": 5}, {"service": "X"}, "manual")
    with pytest.raises(sync.JobFailed, match="^unshackle serve nas stayed busy for 2 hours") as failed:
        sync.run_job_retrying({"service": "X"}, run, sleep=clock.sleep)
    assert clock.now == sync.BUSY_GIVE_UP  # 120 s apart at most: given up at the first look past 2 hours, not tried again
    assert cancelled == ["j1"] and failed.value.status == "failed"
    assert run.id not in sync.slot_jobs.get("nas", [])  # the next download in line gets the slot


def test_a_busy_server_named_like_a_network_error_is_given_up_once(tmp_path, monkeypatch):
    # its name is in the message, not in the cause a retry is decided on: "timeout" doesn't make it a passing stumble
    sync = load(tmp_path, monkeypatch)
    clock = BusyClock()
    monkeypatch.setattr(sync, "time", clock)
    cancelled = []

    class Serve:
        name = "timeout"
        def download(self, payload): return "j1"
        def job(self, job_id): raise serve_error("unshackle serve is busy: its limit of requests for this key is reached",
                                                 429, retry_after=3600)
        def cancel(self, job_id): cancelled.append(job_id)

    monkeypatch.setattr(sync, "backend_named", lambda name=None: Serve())
    run = sync.EpisodeRun({"id": 5, "seriesId": 1, "series": {"title": "Show", "tvdbId": 111}, "seasonNumber": 1,
                           "episodeNumber": 5}, {"service": "X"}, "manual")
    with pytest.raises(sync.JobFailed, match="^unshackle serve timeout stayed busy for 2 hours"):
        sync.run_job_retrying({"service": "X"}, run, sleep=clock.sleep)
    assert cancelled == ["j1"] and clock.now == sync.BUSY_GIVE_UP  # not started again for another 2 hours


def test_a_serve_busy_less_than_two_hours_at_a_time_keeps_the_download(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    clock = BusyClock()
    monkeypatch.setattr(sync, "time", clock)
    busy = serve_error("unshackle serve is busy: its limit of requests for this key is reached", 429, retry_after=60)
    answers = iter([busy] * 119 + [{"status": "downloading", "progress": 50}] + [busy] * 119
                   + [{"status": "completed", "output_files": ["/x/Show.S01E05.mkv"]}])

    class Serve:
        name = ""
        def download(self, payload): return "j1"
        def job(self, job_id):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        def cancel(self, job_id): raise AssertionError("a download serve still moves on is not cancelled")

    # 1 h 59 busy, a status, 1 h 59 busy again: each answer starts the 2 hours over
    assert sync.follow_job(Serve(), {"service": "X"}, None, 0) == ["/x/Show.S01E05.mkv"]
    assert clock.now > sync.BUSY_GIVE_UP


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


def test_two_jobs_taking_two_servers_in_opposite_order_do_not_wait_on_each_other(tmp_path, monkeypatch):
    # Downloads at once 1: job X holds the main server and asks for "b", job Y holds "b" and asks for the main one;
    # a job waiting in one line gives back its idle slot on the other server (#45)
    import threading
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    both_hold = threading.Barrier(2)
    done = []

    class Run:
        def __init__(self, batch, n): self.card, self.id = {"batch": batch}, f"{batch}-{n}"
        def say(self, text): pass

    def job(batch, first, second):
        with sync.download_slot(first, Run(batch, 1)):
            pass  # its episode ends; the job still holds the slot, as the next episode may use it
        both_hold.wait(2)
        with sync.download_slot(second, Run(batch, 2)):
            done.append(batch)
        sync.release_job(batch)

    for b in ("X", "Y"):
        sync.number_job(b)
    jobs = [threading.Thread(target=job, args=a, daemon=True) for a in (("X", "", "b"), ("Y", "b", ""))]
    for t in jobs: t.start()
    for t in jobs: t.join(6)
    assert not any(t.is_alive() for t in jobs), "the two jobs wait on each other"
    assert sorted(done) == ["X", "Y"]
    assert sync.slot_jobs == {"": [], "b": []} and not any(sync.slot_line.values())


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


def test_a_job_stays_downloading_while_any_of_its_downloads_runs(tmp_path, monkeypatch):
    # a retry with another Replace choice runs beside its job under the same batch: one ending is not both
    sync = load(tmp_path, monkeypatch)
    run = lambda: type("Run", (), {"card": {"batch": "J"}, "id": "r", "say": lambda self, text: None})()
    with sync.download_slot("serve", run()):
        with sync.download_slot("serve", run()):
            pass
        assert "J" in sync.slot_active  # the other still downloads: its slots are not idle
    assert "J" not in sync.slot_active


def test_a_waiting_job_gives_back_a_slot_once_its_last_download_there_ends(tmp_path, monkeypatch):
    # J holds A, downloading, and waits for B, which K holds while it waits for A: once J's download on A ends, J
    # must give A back, or neither job ever goes on (#45)
    import threading
    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS["downloads_at_once"] = 1
    j_waits = threading.Event()
    run = lambda batch, rid: type("Run", (), {"card": {"batch": batch}, "id": rid,
                                               "say": lambda self, text: rid == "j2" and j_waits.set()})()
    on_a, a_done, k_has_a = threading.Event(), threading.Event(), threading.Event()

    def j_on_a():
        with sync.download_slot("A", run("J", "j1")):
            on_a.set()
            a_done.wait(10)

    def j_waits_for_b():
        try:
            with sync.download_slot("B", run("J", "j2")):
                pass
        except sync.JobFailed:
            pass

    def k_waits_for_a():
        try:
            with sync.download_slot("A", run("K", "k1")):
                k_has_a.set()
        except sync.JobFailed:
            pass
    with sync.download_slot("B", run("K", "k0")):  # K holds B, between its episodes
        threads = [threading.Thread(target=j_on_a, daemon=True)]
        threads[0].start()
        on_a.wait(5)
        threads += [threading.Thread(target=f, daemon=True) for f in (j_waits_for_b, k_waits_for_a)]
        for t in threads[1:]:
            t.start()
        assert j_waits.wait(5)  # J waits for B while its download on A still runs
        a_done.set()  # that download ends: J only waits now
        got = k_has_a.wait(6)
        sync.stop_waiting.update({"j2", "k1"})
        for t in threads:
            t.join(6)
    assert got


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
    with sync.on_instance({"name": "sonarr-4k"}):
        assert sync.queued_card(ep, show, "manual", "J")["instance"] == "sonarr-4k"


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
    results[:] = [{"id": "m03", "title": "Britain's Forgotten Girls"}]
    asked.clear()
    assert sync.programme_for({**show, "service": "ALT"}, ep, config)["title"] == "m03"
    assert asked == ["/api/search", "/api/list-titles"]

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


def test_the_year_of_a_new_years_airing_is_the_local_one(tmp_path, monkeypatch):
    # Aired 00:30 on 1 January in Paris, 23:30 on 31 December in UTC: the programme from 2026 is the one, not refused
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "LOCAL", sync.ZoneInfo("Europe/Paris"))

    class Serve:
        def call(self, method, path, json=None):
            if path == "/api/search":
                return {"results": [{"id": "p", "title": "Wonder: The Film"}]}
            return {"titles": [{"type": "movie", "name": "Wonder", "year": 2026}]}
    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: Serve())
    monkeypatch.setattr(sync, "serve_params", lambda show, config: {})
    show = {"service": "iP", "programmes": True}
    ep = {"id": 1, "seasonNumber": 2026, "episodeNumber": 1, "title": "Wonder", "airDateUtc": "2025-12-31T23:30:00Z"}
    assert sync.programme_for(show, ep, {}, True)["how"] == "title and subtitle"  # the UTC date converted to local
    assert sync.programme_for(show, {**ep, "id": 2, "airDate": "2026-01-01"}, {}, True)["how"] == "title and subtitle"  # Sonarr's own date
    with pytest.raises(sync.Unmatched, match="aired in 2025"):
        sync.programme_for(show, {**ep, "id": 3, "airDate": "2025-12-31"}, {}, True)  # a real year apart is still refused


def test_a_series_with_an_unreadable_start_date_takes_nothing_and_stops_no_other(tmp_path, monkeypatch):
    # since: soon (a hand edit or an API client) read as no start date, as when none is set
    sync = load(tmp_path, monkeypatch)
    now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    ep = {"airDateUtc": "2026-09-30T18:00:00Z"}
    assert sync.wanted_automatically({"since": "2026-09-01T00:00:00Z"}, ep, now)
    assert not sync.wanted_automatically({"since": "soon"}, ep, now)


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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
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
    other = {**show, "service_options": {"--quality": "x"}, "season_pages": {2: {"url": "https://sbs/s2", "service": "SBS2"}}}
    assert (sync.season_page(other, 2)["service"], sync.season_page(other, 2).get("service_options")) == ("SBS2", None)  # its own service, without the series' service's options
    assert sync.season_page({**other, "season_pages": {2: {"url": "u"}}}, 2)["service_options"] == {"--quality": "x"}  # same service: kept
    assert sync.queued_card({"id": 7, "seasonNumber": 2, "episodeNumber": 1, "series": {"title": "T", "tvdbId": 1}}, other, "manual", None)["service"] == "SBS2"
    config = sync.read_file()
    config["series"][111] = {**config["series"][111], **show}
    asked = []
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "find_by_title", None)
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, backend=None: {"service": "SBS", "title_id": show["title"], "wanted": [sx], "output_dir": str(out)})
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
        id, card = "r1", {"step": "queued"}
        def save(self): pass
        def say(self, text): pass
        def raw(self, data): pass
        def set_approval(self, approval): pass
        def set_authentication(self, observation): pass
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
    assert sent == ["DownStream sync stopped"] and other == ["4k", "4k", "4k"]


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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "No CDM for X")
    config = sync.read_file()
    show = {"service": "X", "title": "t"}
    try:
        sync.download_request(show, config, "S01E01", tmp_path)
        raise AssertionError("refused")
    except ValueError as e:
        assert "No CDM" in str(e)
    request = sync.download_request({**show, "options": {"--cdm": "my_l3"}}, config, "S01E01", tmp_path)
    assert request["cdm"] == "my_l3"


def test_a_sync_ending_keeps_the_slot_its_batchs_other_sync_still_uses(tmp_path, monkeypatch):
    # a retry with another Replace choice runs beside its job under the same batch: the first to end frees nothing
    # the other still holds, and an episode it queues under the paused batch shows paused
    import threading
    sync = load(tmp_path, monkeypatch)
    run = type("Run", (), {"card": {"batch": "J"}, "id": "r", "say": lambda self, text: None})()
    downloading, done = threading.Event(), threading.Event()

    def long_job(*a, **k):
        with sync.download_slot("serve", run):
            downloading.set()
            done.wait(5)
        return 0
    monkeypatch.setattr(sync, "run_episodes", long_job)
    first = threading.Thread(target=sync.sync, args=({}, {}, []), kwargs={"kind": "manual", "batch": "J"})
    first.start()
    assert downloading.wait(5)
    ep = {"id": 9, "seasonNumber": 1, "episodeNumber": 2, "series": {"title": "Show", "tvdbId": 111}}
    sync.pause_job("J", True)

    def retry_ends_at_once(*a, **k):
        assert sync.waiting[9]["paused"] is True  # queued under a paused batch: shown paused
        return 0
    monkeypatch.setattr(sync, "run_episodes", retry_ends_at_once)
    sync.sync({"series": {111: {"service": "iV"}}}, {}, [ep], kind="manual", batch="J")  # the retry, ending first
    assert "J" in sync.slot_jobs["serve"]  # still the first's, downloading
    done.set()
    first.join(5)
    assert "J" not in sync.slot_jobs["serve"]


def test_a_run_keeps_its_slot_while_it_waits_to_try_again(tmp_path, monkeypatch):
    # serve stopped answering, even the cancel: the download may still run there, so the slot stays held until the
    # next try finds it (or the run gives up), and no other job starts there meanwhile (#118)
    sync = load(tmp_path, monkeypatch)
    run = type("Run", (), {"card": {}, "id": "r1", "say": lambda self, text: None, "save": lambda self: None})()
    tries = []

    def run_job(payload, run=None, job_id=None):
        tries.append(job_id)
        if len(tries) == 1:
            run.card["unconfirmed_job"] = {"backend": "", "job_id": "j1"}
            raise sync.UnshackleError(f"{sync.UNREACHABLE} at http://serve: timed out")
        return ["/downloads/x.mkv"]
    held = []
    monkeypatch.setattr(sync, "run_job", run_job)
    monkeypatch.setattr(sync, "unconfirmed_still_on", lambda run: (run.card.get("unconfirmed_job") or {}).get("job_id"))
    assert sync.run_job_retrying({}, run, sleep=lambda s: held.append("r1" in sync.slot_jobs.get("", []))) == ["/downloads/x.mkv"]
    assert held == [True] and tries == [None, "j1"]  # held while it waited, then the same job followed again
    assert "r1" not in sync.slot_jobs.get("", [])  # done: the slot goes


def test_two_syncs_of_one_batch_waiting_for_a_full_server_both_get_in(tmp_path, monkeypatch):
    # both wait while another job holds the server: once the first takes the batch's slot, the second shares it
    # (#114: the first sync no longer frees it while the second is counted, so a second wait would be forever)
    import threading
    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS["downloads_at_once"] = 1
    run = lambda batch, rid: type("Run", (), {"card": {"batch": batch}, "id": rid, "say": lambda self, text: None})()
    k_in, k_go = threading.Event(), threading.Event()
    inside = {"a": threading.Event(), "b": threading.Event()}
    leave = threading.Event()

    def k():
        with sync.download_slot("serve", run(None, "k")):
            k_in.set()
            k_go.wait(30)  # longer than the wait below for both to be in line: never freed before they are

    def j(name):
        try:
            with sync.download_slot("serve", run("J", name)):
                inside[name].set()
                leave.wait(5)
        except sync.JobFailed:
            pass
    threads = [threading.Thread(target=k, daemon=True)]
    threads[0].start()
    assert k_in.wait(5)
    threads += [threading.Thread(target=j, args=(n,), daemon=True) for n in ("a", "b")]
    for t in threads[1:]:
        t.start()
    for _ in range(500):  # both in line before the server frees up, or the test proves nothing
        with sync.slots:
            if sync.slot_line.get("serve", []).count("J") == 2:
                break
        sync.time.sleep(0.01)
    assert sync.slot_line["serve"].count("J") == 2
    k_go.set()  # the other job's download ends: the batch takes the slot
    both = inside["a"].wait(6) and inside["b"].wait(6)
    sync.stop_waiting.update({"a", "b"})
    leave.set()
    for t in threads:
        t.join(6)
    assert both
    assert sync.slot_jobs["serve"].count("J") <= 1  # one slot for the batch, not one each


def test_a_retry_stopped_while_it_waited_does_not_start_once_its_batch_gets_in(tmp_path, monkeypatch):
    # Stop pressed on it in Activity, then its sibling takes the batch's slot before it wakes: it ends, stopped
    import threading
    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS["downloads_at_once"] = 1
    run = lambda batch, rid: type("Run", (), {"card": {"batch": batch}, "id": rid, "say": lambda self, text: None})()
    with sync.slots:
        sync.slot_jobs["serve"] = ["k"]  # another job holds the server
    waiting, outcome = threading.Event(), {}

    def retry():
        run_b = run("J", "b")
        run_b.say = lambda text: waiting.set()
        try:
            with sync.download_slot("serve", run_b):
                outcome["b"] = "started"
        except sync.JobFailed as e:
            outcome["b"] = str(e)
    t = threading.Thread(target=retry, daemon=True)
    t.start()
    assert waiting.wait(5)
    with sync.slots:  # Stop, then the sibling gets in, all before it wakes
        sync.stop_waiting.add("b")
        sync.slot_jobs["serve"][:] = ["J"]  # the same list the wait reads
        sync.slots.notify_all()
    t.join(5)
    assert outcome == {"b": "Stopped before it started"} and "b" not in sync.stop_waiting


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


@responses.activate
def test_video_files_refused_are_not_called_expired_cookies(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    responses.get(f"{SONARR}/api/v5/calendar", json=[episode(111, 2, 5)])
    responses.post(re.compile(re.escape(WEBHOOK)))

    def refused(payload, run=None):
        raise sync.JobFailed("x", "failed", "download worker failed: HTTPError: 403 Client Error: FORBIDDEN for url: redacted.mp4")

    monkeypatch.setattr(sync, "run_job", refused)
    assert sync.main() == 1
    [message] = discord_messages()
    assert "refused the video files" in message and "--no-proxy-download" in message and "Cookies" not in message


def test_a_numbering_set_for_another_episode_order_is_said(tmp_path, monkeypatch):
    # Sonarr 5: a series numbered in its Netflix order since its numbering here was set for the aired one
    sync = load(tmp_path, monkeypatch)
    serie = {"title": "Show", "seasonType": "netflix", "seasonTypes": [{"type": "official", "name": "Aired Order"}, {"type": "netflix", "name": "Netflix Order"}]}
    show = {"service": "NF", "season_map": {"2": 3}, "sonarr_order": "official"}
    assert sync.order_changed(show, serie) == "Sonarr now numbers Show in Netflix Order, but its numbering in DownStream was set for Aired Order"
    assert sync.order_changed({**show, "sonarr_order": "netflix"}, serie) == ""  # set for that order
    assert sync.order_changed({"service": "NF", "sonarr_order": "official"}, serie) == ""  # no numbering of its own
    assert sync.order_changed(show, {"title": "Show"}) == ""  # Sonarr 4: no order, the aired one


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
    monkeypatch.setattr(sync, "service_entry", lambda tag, config=None, backend=None: {"tag": tag, "cli_params": [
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
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, *a, **k: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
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
    monkeypatch.setattr(sync, "download_request", lambda show, config, sx, out, *a, **k: {"service": "RTLP", "title_id": "t", "wanted": [sx], "output_dir": str(out)})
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
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert [(d["quality"], d["vcodec"], d["range"]) for d in downloads] == [([1080], ["AV1"], ["SDR"])]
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


def test_a_job_that_lent_its_slot_on_one_server_downloads_its_next_episode_on_another(tmp_path, monkeypatch):
    # Its place was kept in server X's line for a retry; its next episode goes through server Y: it downloads there,
    # and X's line no longer holds a place nobody will take
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)

    class Run:
        def __init__(self, batch, n): self.card, self.id = {"batch": batch}, f"{batch}-{n}"
        def say(self, text): pass

    sync.number_job("job1")
    sync.slot_line["X"] = ["job1", "job1"]  # its kept place, and another sync of the job waiting there
    sync.lent["job1"] = "X"
    with sync.download_slot("Y", Run("job1", 2)):
        assert sync.slot_jobs["Y"] == ["job1"]
    assert sync.slot_line["X"] == ["job1"] and "job1" not in sync.lent  # the other sync still waits
    sync.release_job("job1")


def test_a_release_burst_holds_a_series_whose_episode_order_changed(tmp_path, monkeypatch):
    # The burst at the release time names its episode, as a click does, but nobody asked for it: like the regular
    # sync, it waits for the numbering to be checked rather than downloading what the old numbering now points at
    sync = load(tmp_path, monkeypatch)
    serie = {"tvdbId": 7, "title": "Show", "seasonType": "netflix", "seasonTypes": []}
    show = {"service": "NF", "title": "https://example.com/show", "season_map": {"2": 3}, "sonarr_order": "official"}
    ep = {"id": 1, "seasonNumber": 2, "episodeNumber": 1, "series": serie}
    reached = []
    monkeypatch.setattr(sync, "season_page", lambda show, season: reached.append(season) or show)
    monkeypatch.setattr(sync, "notify_series", lambda *a, **k: True)
    sync.run_episodes({"series": {7: show}}, {}, [ep], manual=True, replace=False, kind="burst")
    assert reached == [], "held, as the regular sync holds it"
    assert ("", 1) in sync.held_bursts, "noted, so the release watch does not start it again every 30 s"
    sync.run_episodes({"series": {7: show}}, {}, [ep], manual=True, replace=False, kind="manual")
    assert reached == [2], "picked by hand: asked for, so tried"


def test_a_ladder_step_tried_unlisted_still_picks_the_ladders_languages(tmp_path, monkeypatch):
    # "Try unlisted codecs": only the video is a guess; the audio and subtitles are listed, and the ladder's order picks them
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["quality_ladders"] = [{"name": "AV1", "blind": True, "audio": ["fr", "en"], "subtitles": ["fr"],
                                  "steps": [{"codec": "AV1", "range": "SDR", "min": 1080, "max": 1080}]}]
    config["series"][111]["ladder"] = "AV1"
    listing = {"episodes": [{"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}],
                             "audio": [{"language": "en"}, {"language": "fr"}], "subtitles": [{"language": "fr"}]}]}
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: listing)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert [(d["vcodec"], d.get("a_lang"), d.get("s_lang")) for d in downloads] == [(["AV1"], ["fr"], ["fr"])]


def test_a_ladder_picks_a_language_every_part_of_the_episode_has(tmp_path, monkeypatch):
    # An episode in two parts, the second without French audio: English, which both have, rather than a French the
    # second part would stop on
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["quality_ladders"] = [{"name": "AV1", "blind": True, "audio": ["fr", "en"],
                                  "steps": [{"codec": "AV1", "range": "SDR", "min": 1080, "max": 1080}]}]
    config["series"][111]["ladder"] = "AV1"
    part = lambda *langs: {"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}], "audio": [{"language": l} for l in langs]}
    listing = {"episodes": [part("en", "fr"), part("en")]}
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: listing)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert [d.get("a_lang") for d in downloads] == [["en"]]


@pytest.mark.parametrize("numbering", [None, {}])
def test_migrated_numbering_survives_second_restart(tmp_path, monkeypatch, numbering):
    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    entry = {"episodes": [5], "kind": "manual"}
    if numbering is not None:
        entry["numbering"] = numbering
    legacy = json.dumps({batch: entry})
    sync.QUEUE_FILE.write_text(legacy)
    records = sync.job_store().migrate_legacy_queue(sync.QUEUE_FILE)
    assert records[0].request.runtime_options().get("numbering") == numbering
    assert sync.save_queue() == sync.JOBS_FILE.read_text()
    assert sync.QUEUE_FILE.read_text() == legacy
    assert sync.job_store().migrate_legacy_queue(sync.QUEUE_FILE) == records


@pytest.mark.parametrize("paused, extra", [(True, {"replace": True, "numbering": {}}), (False, {"kind": "manual"})])
def test_saved_job_keeps_pause_and_options_across_restart(tmp_path, monkeypatch, paused, extra):
    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    entry = {"episodes": [7], "paused": paused, "options": {"options": {"--a-lang": ["fr"]}}, **extra}
    legacy = json.dumps({batch: [entry]})
    sync.QUEUE_FILE.write_text(legacy)
    store = sync.job_store()
    store.migrate_legacy_queue(sync.QUEUE_FILE)
    sync.pause_job(batch, not paused)
    override = {"options": {"--a-lang": ["de"]}}
    store.set_job_options(batch, override)
    sync.save_queue()
    job, = store.migrate_legacy_queue(sync.QUEUE_FILE)
    assert job.state == ("waiting" if paused else "paused")
    assert job.request.runtime_options()["options"] == override
    assert job.children[0].request.sonarr_episode_id == 7
    assert sync.QUEUE_FILE.read_text() == legacy


def test_a_worker_starting_during_save_cannot_drop_its_job(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    sync.QUEUE_FILE.write_text(json.dumps({batch: [{"episodes": [7], "kind": "manual"}]}))
    record, = sync.job_store().migrate_legacy_queue(sync.QUEUE_FILE)
    sync.batch_jobs[batch] = [{"episodes": [{"id": 7}], "stubs": {}}]
    assert sync.save_queue() == sync.JOBS_FILE.read_text()
    assert sync.job_store().load() == (record,)


def test_a_paused_job_stays_paused_and_running_while_another_sync_of_it_still_downloads(tmp_path, monkeypatch):
    # Two syncs of a job picked up after a restart, the later one ends first: the other is still the job in Activity,
    # its pause and options buttons working, and it stays paused
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "run_episodes", lambda *a, **k: 0)
    other = {"episodes": [], "stubs": {}, "closed": False}
    monkeypatch.setitem(sync.batch_jobs, "B", [other])
    monkeypatch.setitem(sync.running_jobs, "B", other)
    sync.paused_jobs.add("B")
    try:
        sync.sync(sync.read_file(), {}, [], manual=True, kind="manual", batch="B")
        assert sync.running_jobs.get("B") is other
        assert "B" in sync.paused_jobs
    finally:
        sync.paused_jobs.discard("B")


def test_a_jobs_own_options_stay_while_another_sync_of_it_still_downloads(tmp_path, monkeypatch):
    # A retry ran beside its job under the same batch and ended first: the job's next episodes keep its French override
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "run_episodes", lambda *a, **k: 0)
    sync.job_options["B"] = {"options": {"--a-lang": ["fr"]}}
    sync.batch_jobs["B"] = [{"episodes": [], "stubs": {}}]  # the job's own sync, still running
    sync.sync(sync.read_file(), {}, [], manual=True, kind="retry", batch="B")
    assert sync.job_options.get("B") == {"options": {"--a-lang": ["fr"]}}
    sync.batch_jobs.pop("B")  # the job's own sync gone: one more sync of it is then the last
    sync.sync(sync.read_file(), {}, [], manual=True, kind="manual", batch="B")
    assert "B" not in sync.job_options


def test_a_stuck_mkvmerge_or_mkvpropedit_fails_its_step_and_leaves_no_partial_file(tmp_path, monkeypatch):
    # On a stalled share a tool never returns: without a time limit the sweep holds its lock for good
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "unshackle-111-S02E05"
    out.mkdir()
    for n in (1, 2):
        (out / f"Show.S02E05.Part.{n}.mkv").write_bytes(b"part")
    limits = []

    def stuck(cmd, **kwargs):
        if "timeout" not in kwargs:
            raise AssertionError(f"{cmd[0]} has no time limit: it would hang the sync")
        limits.append((cmd[0], cmd[1], kwargs["timeout"]))
        if "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"half")  # cut short when it is killed
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(sync.subprocess, "run", stuck)
    with pytest.raises(RuntimeError, match="mkvmerge did not finish within 1 h 00 min"):
        sync.finalize(out, "S02E05", "Show")
    assert sorted(f.name for f in out.iterdir()) == ["Show.S02E05.Part.1.mkv", "Show.S02E05.Part.2.mkv"]  # no joined file
    assert limits == [("mkvmerge", "-q", sync.MKV_WRITE_TIMEOUT)]
    (out / "Show.S02E05.Part.2.mkv").unlink()
    (out / "Show.S02E05.Part.1.mkv").rename(out / "Show.S02E05.mkv")
    with pytest.raises(RuntimeError, match="did not finish within 2 min 00 s"):  # a probe that times out is not "no tracks"
        sync.audio_languages(out / "Show.S02E05.mkv")
    monkeypatch.setattr(sync, "mkvmerge_info", lambda path: {})
    with pytest.raises(RuntimeError, match="mkvpropedit did not finish"):
        sync.finalize(out, "S02E05", "Show")
    assert limits[-1] == ("mkvpropedit", "-q", sync.MKV_READ_TIMEOUT)


def test_an_audio_merge_cut_short_is_never_offered_for_import(tmp_path, monkeypatch):
    # The merge is written under .part and renamed once whole: a restart midway leaves nothing Import takes for a video
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: {"path": "/tv/Show/Season 02/Show - S02E05.mkv",
                                                               "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: (
        Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True), (Path(payload["output_dir"]) / "audio.mka").write_bytes(b"fr")))
    folder = tmp_path / "unshackle-111-S02E05"
    while_merging = []

    def tools(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"half")
        while_merging.append((sorted(f.name for f in folder.iterdir()), sync.leftovers()))
        raise KeyboardInterrupt  # the container stopped midway: nothing after this line runs, no clean-up
    imported = []
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: imported.append(out))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync.shutil, "rmtree", lambda *a, **k: None)  # a killed process cleans nothing up
    with pytest.raises(KeyboardInterrupt):
        sync.add_track(205, "fr")
    assert while_merging == [([".audio-add", "Show - S02E05.mkv.part", "audio.mka"], [])]  # no video in sight while it runs
    assert sync.leftovers() == [] and imported == []  # after the stop, nothing waits in downloads to replace the file
    busy = tmp_path / "unshackle-111-S02E06"
    busy.mkdir()
    (busy / "Show - S02E06.mkv.part").write_bytes(b"merging")
    gone = tmp_path / "unshackle-111-S02E07"
    gone.mkdir()
    (gone / "Show - S02E07.mkv.part").write_bytes(b"half")
    with sync.episode_lock(busy):  # a merge going on is never touched
        assert sync.remove_partial_merges() == 2
    assert not folder.exists()  # the audio add's own folder: its audio alone goes too
    assert not gone.exists()  # left empty: removed with it
    assert (busy / "Show - S02E06.mkv.part").exists()


def test_removing_cut_short_merges_never_deletes_through_a_folder_swapped_for_a_link(tmp_path, monkeypatch):
    # another writer of the shared folder swaps an episode folder for a link between the start-up clean-up's look and its delete
    sync = load(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "Show - S02E05.mkv.part").write_bytes(b"keep me")
    folder = tmp_path / "unshackle-111-S02E05"
    folder.mkdir()
    (folder / "Show - S02E05.mkv.part").write_bytes(b"half")
    real_is_file = Path.is_file

    def is_file(self):
        answer = real_is_file(self)
        if self.parent == folder and not folder.is_symlink():  # looked at, then swapped
            shutil.rmtree(folder)
            folder.symlink_to(elsewhere, target_is_directory=True)
        return answer
    monkeypatch.setattr(Path, "is_file", is_file)
    sync.remove_partial_merges()
    assert (elsewhere / "Show - S02E05.mkv.part").read_bytes() == b"keep me"


def test_audio_in_a_video_container_left_by_a_stop_mid_merge_is_never_offered_for_import(tmp_path, monkeypatch):
    # The audio alone came as .mkv: after a stop midway and the next start, nothing waits in downloads to replace the file
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: {"path": "/tv/Show/Season 02/Show - S02E05.mkv",
                                                               "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: (
        Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True), (Path(payload["output_dir"]) / "audio.mkv").write_bytes(b"fr")))

    def tools(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"half")
        raise KeyboardInterrupt  # the container stopped midway: no clean-up runs
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: None)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    real_rmtree = sync.shutil.rmtree
    monkeypatch.setattr(sync.shutil, "rmtree", lambda *a, **k: None)  # a killed process cleans nothing up
    with pytest.raises(KeyboardInterrupt):
        sync.add_track(205, "fr")
    monkeypatch.setattr(sync.shutil, "rmtree", real_rmtree)
    sync.remove_partial_merges()  # the next start
    assert sync.leftovers() == []
    assert not (tmp_path / "unshackle-111-S02E05").exists()


def test_an_empty_episode_folder_does_not_turn_adding_the_audio_into_a_whole_download(tmp_path, monkeypatch):
    # A folder left without a video (an import done after its poll gave up) is in the way of nothing, as in the sync
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    monkeypatch.setattr(sync, "read_file", lambda: config)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: {"path": "/tv/Show/Season 02/Show - S02E05.mkv",
                                                               "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL.AAC2.0.H.264"})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    asked = []

    def download(payload, run=None):
        asked.append(payload)
        Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True)
        (Path(payload["output_dir"]) / "audio.mka").write_bytes(b"fr")

    def tools(cmd, **_):
        if cmd[:2] == ["mkvmerge", "-J"]:
            tracks = [{"id": 0, "type": "audio", "properties": {"language": "eng"}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"container": {"properties": {"duration": 2_400_000_000_000}}, "tracks": tracks}))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    imported = []
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync.subprocess, "run", tools)
    monkeypatch.setattr(sync, "import_episode", lambda e, out, replace=False: imported.append(sorted(f.name for f in out.iterdir())))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    folder = tmp_path / "unshackle-111-S02E05"
    (folder / "sub").mkdir(parents=True)  # what an import leaves: folders, no video
    assert sync.add_track(205, "fr") is True  # the track added, not the whole episode again
    assert asked[0]["audio_only"] is True and imported == [["Show - S02E05.mkv"]]
    shutil.rmtree(folder)
    folder.mkdir()
    (folder / "Show.S02E05.mkv").write_bytes(b"waiting")  # a download waiting for Sonarr: still kept as it is
    asked.clear()
    assert sync.add_track(205, "fr") is False and asked == []
    assert (folder / "Show.S02E05.mkv").read_bytes() == b"waiting"


def test_a_full_disk_in_the_quiet_hours_sends_the_message_and_the_job_goes_on(tmp_path, monkeypatch, capsys):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    got = []
    monkeypatch.setattr(sync, "send_to", lambda url, level, title, message, details=None: got.append(title) or None)
    monkeypatch.setattr(sync, "in_quiet_hours", lambda s, now=None: True)
    real_write = sync.write_atomic

    def full(path, *a, **k):
        if Path(path) in (sync.HELD_FILE, sync.INBOX_FILE):
            raise OSError(28, "No space left on device")
        return real_write(path, *a, **k)

    monkeypatch.setattr(sync, "write_atomic", full)
    settings = {"targets": [{"url": "ntfy://ok"}], "quiet": {"from": "00:00", "to": "23:59"}}
    assert sync.notify(settings, "error", "Failed: Show S01E01", "x") is True  # sent at once instead of held
    assert got == ["Failed: Show S01E01"] and not sync.HELD_FILE.exists()
    assert "could not hold a message" in capsys.readouterr().err
    tried = []

    def download(payload, run=None):  # the first episode breaks in an unexpected way: its handler notifies
        tried.append(payload["wanted"][0])
        if len(tried) == 1:
            raise TypeError("unexpected")

    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    config = sync.read_file()
    config["notifications"] = settings
    sync.sync(config, settings, [episode(111, 2, 5), episode(111, 2, 6)], manual=True, kind="manual")
    assert tried == ["S02E05", "S02E06"]  # the rest of the job still ran


@pytest.mark.parametrize("which", ["inbox", "sent", "held", "warned", "authentication", "sign-in"])
def test_a_saved_file_that_cannot_be_read_is_never_written_over(tmp_path, monkeypatch, which):
    # A NAS share gone for a moment: the file read as empty, then written with the new item only, lost the rest
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    monkeypatch.setattr(sync, "send_to", lambda *a, **k: None)
    monkeypatch.setattr(sync, "in_quiet_hours", lambda s, now=None: bool(s.get("quiet")))
    path = {"inbox": sync.INBOX_FILE, "sent": sync.SENT_FILE, "held": sync.HELD_FILE, "warned": sync.WARNED_FILE,
            "authentication": sync.AUTHENTICATION_FILE, "sign-in": sync.AUTHENTICATION_SESSIONS_FILE}[which]
    write = {
        "inbox": lambda: sync.notify({}, "success", "Downloaded: Show S01E01", "x"),
        "sent": lambda: sync.note_sent("success", "Downloaded: Show S01E01", []),
        "held": lambda: sync.notify({"quiet": {"from": "00:00", "to": "23:59"}}, "success", "Downloaded: Show S01E01", "x"),
        "warned": lambda: sync.first_warning("unshackle-111-S01E01"),
        "authentication": lambda: sync.record_authentication_observation("RTLP", "", "validated", "2026-11-16T00:00:00+00:00"),
        "sign-in": lambda: sync.start_authentication_setup("RTLP"),
    }[which]
    asked = []
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, **k: asked.append(method) or {"session_id": "session-one"})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"kept": "everything already there"}')
    broken = [True]
    real_read = Path.read_text

    def flaky(self, *a, **k):
        if broken[0] and self == path:
            raise OSError(5, "Input/output error")
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", flaky)
    try:
        write()
    except OSError:  # as a failed write would: its callers already log it and go on
        pass
    assert path.read_bytes() == b'{"kept": "everything already there"}'
    if which == "inbox":
        assert sync.read_inbox()["items"] == []  # a read for the page stays as lenient as it was
    if which == "sign-in":
        assert asked == ["POST", "DELETE"]  # the session it could not keep is closed on Unshackle, not left open
    broken[0] = False
    path.unlink()
    write()
    assert path.exists()  # a missing file is still an empty one, started with the new item


def test_a_sign_in_refused_on_the_fallback_service_is_retried_there_with_its_own_number(tmp_path, monkeypatch):
    # The fallback's S02E05 is Sonarr's S01E05: asked of the series' own service, S02E05 is another episode
    sync = load(tmp_path, monkeypatch)
    config = sync.read_file()
    config["series"][111].update(fallback={"service": "MLT", "title": "https://mlt/show", "season_map": {1: 2}},
                                 fallback_profiles="alt")
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out, backend=None: {
        "service": show["service"], "title_id": show["title"], "wanted": [wanted], "output_dir": str(out)})
    asked, refused = [], {"default", "alt"}

    def download(payload, run=None):
        profile = payload.get("profile") or "default"
        asked.append((payload["service"], payload["wanted"][0], profile))
        if payload["service"] == "RTLP":
            return  # not on its own service
        if profile in refused:
            raise sync.UnshackleError("unshackle serve: 401 Unauthorized: your session has expired")
        out = Path(payload["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "Show.S02E05.mkv").write_bytes(b"x")

    told = []
    monkeypatch.setattr(sync, "run_job_retrying", download)
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    imported = []
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace=False: imported.append(ep["id"]))
    for name in ("finalize", "check_audio"):
        monkeypatch.setattr(sync, name, lambda *a, **k: 1)
    sync.sync(config, {}, [episode(111, 1, 5)], manual=True, kind="manual")
    assert asked == [("RTLP", "S01E05", "default"), ("MLT", "S02E05", "default"), ("MLT", "S02E05", "alt")]
    assert told == ["Sign-in failed on MLT: Show S01E05"] and imported == []  # the service that refused, named

    refused.discard("alt")
    asked.clear()
    shutil.rmtree(tmp_path / "runs")
    sync.sync(config, {}, [episode(111, 1, 5)], manual=True, kind="manual")
    assert asked[-1] == ("MLT", "S02E05", "alt") and imported == [105]
    card = json.loads(next((tmp_path / "runs").glob("*.json")).read_text())
    assert card["service"] == "MLT" and card["profile"] == "alt" and card["outcome"] == "downloaded"


def test_generate_dv_lets_hdr10_plus_alone_fill_a_hybrid_step(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    ladder = {"name": "Hybrid", "steps": [{"codec": "", "range": "HYBRID", "min": 2160, "max": 0},
                                          {"codec": "", "range": "SDR", "min": 1080, "max": 1080}]}
    hdr10p = {"height": 2160, "codec": "HEVC", "range": "HDR10P", "bitrate": 15000}
    hdr10 = {"height": 2160, "codec": "HEVC", "range": "HDR10", "bitrate": 20000}
    dv = {"height": 2160, "codec": "HEVC", "range": "DV", "bitrate": 16000}
    sdr = {"height": 1080, "codec": "AVC", "range": "SDR"}
    part = lambda *tracks: {"video": list(tracks)}
    assert sync.climb(ladder, [part(hdr10p, sdr)], generate_dv=True) == (1, hdr10p)  # its DV made from the HDR10+
    assert sync.climb(ladder, [part(hdr10p, sdr)]) == (2, sdr)  # without the option, as before: the next step
    assert sync.climb(ladder, [part(hdr10p, hdr10, sdr)], generate_dv=True) == (1, hdr10p)  # never the plain HDR10 for it
    assert sync.climb(ladder, [part(hdr10, sdr)], generate_dv=True) == (2, sdr)  # plain HDR10 has nothing to make DV from
    for generate_dv in (False, True):  # a native DV and an HDR base: the step, with the option or not
        assert sync.climb(ladder, [part(dv, hdr10, sdr)], generate_dv)[0] == 1
    assert sync.climb(ladder, [part(hdr10p, sdr), part(hdr10, sdr)], generate_dv=True) == (2, sdr)  # every part must have it

    config = sync.read_file()
    config["quality_ladders"] = [ladder]
    config["series"][111].update(ladder="Hybrid", options={"--generate-dv": True})
    monkeypatch.setattr(sync.UNSHACKLE, "call", lambda method, path, json=None, **_: {"episodes": [{"video": [hdr10p, sdr]}]})
    monkeypatch.setattr(sync, "no_cdm", lambda tag, config=None, backend=None: "")
    downloads = []
    monkeypatch.setattr(sync, "run_job_retrying", lambda payload, run=None: downloads.append(payload))
    sync.sync(config, {}, [episode(111, 2, 5)], manual=True, kind="manual")
    assert [(d["quality"], d["range"], d.get("generate_dv")) for d in downloads] == [([2160], ["HYBRID"], True)]


@pytest.mark.parametrize("ends", ["pause", "episode"])
def test_a_job_that_lets_its_slot_go_never_frees_one_another_of_its_episodes_just_took(tmp_path, monkeypatch, ends):
    # another episode of the job starts just after it was found idle: the slot it now downloads in stays held,
    # whether the job was paused between episodes or its episode ended while it was paused
    sync = load(tmp_path, monkeypatch)
    run = lambda rid: type("Run", (), {"card": {"batch": "J"}, "id": rid, "say": lambda self, text: None})()
    entered, leave, threads = threading.Event(), threading.Event(), []

    def another_episode():
        with sync.download_slot("", run("b")):
            entered.set()
            leave.wait(5)

    class Racy(dict):
        fired = False

        def __contains__(self, job):
            found = super().__contains__(job)
            if job == "J" and not Racy.fired:  # found idle: the other episode starts now
                Racy.fired = True
                threads.append(threading.Thread(target=another_episode, daemon=True))
                threads[-1].start()
                entered.wait(0.3)
            return found
    monkeypatch.setattr(sync, "slot_active", Racy())
    if ends == "pause":
        with sync.slots:
            sync.slot_jobs[""] = ["J"]
        sync.pause_job("J", True)
    else:
        sync.paused_jobs.add("J")
        with sync.download_slot("", run("a")):
            pass
    assert entered.wait(5)
    held = "J" in sync.slot_jobs.get("", [])
    leave.set()
    threads[0].join(5)
    assert held  # still downloading: its slot is not free for the next in line


def test_a_run_whose_end_could_not_be_written_is_no_longer_running(tmp_path, monkeypatch):
    # a full disk at the very end: the save fails, but Activity must not show it running (and refuse Delete) till restart
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RMCP"}, "manual", "S02E05")
    assert run.id in sync.EpisodeRun.active

    def full(self):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(sync.EpisodeRun, "save", full)
    with pytest.raises(OSError):
        run.finish("downloaded")
    assert run.id not in sync.EpisodeRun.active


def test_saving_settings_never_leaves_the_servers_or_sonarrs_missing_meanwhile(tmp_path, monkeypatch):
    # a download starting while Settings are saved finds its server and its Sonarr, not the main ones
    sync = load(tmp_path, monkeypatch)
    settings = {**sync.SETTINGS, "backends": [{"name": "vpn", "url": "http://vpn:8786"}, {"name": "nas", "url": "http://nas:8786"}],
                "sonarrs": [{"name": "4K", "url": "http://4k:8989"}]}
    sync.apply_settings(settings)
    seen = []
    real = sync.Unshackle
    look = lambda: seen.append((sync.backend_named("vpn") is not sync.UNSHACKLE, "4K" in sync.SONARRS))

    def watched(data):  # each server rebuilt: what a download starting now finds
        look()
        return real(data)

    class Watched(dict):  # the Sonarr rebuilt: the same
        def get(self, key, default=None):
            look()
            return super().get(key, default)
    monkeypatch.setattr(sync, "Unshackle", watched)
    sync.apply_settings({**settings, "sonarrs": [Watched(settings["sonarrs"][0])]})
    assert seen and all(s == (True, True) for s in seen)
    assert sorted(sync.BACKENDS) == ["nas", "vpn"] and list(sync.SONARRS) == ["4K"]


def test_two_downloads_muxing_at_once_each_measure_their_own_folder(tmp_path, monkeypatch):
    # another client's download muxes in serve's work folder when this one starts: this one's mux is its new folder,
    # not two candidates (no progress) or the other's
    sync = load(tmp_path, monkeypatch)
    root = tmp_path / "temp"

    def muxing(name, done):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "Video_1.mp4").write_bytes(b"v" * 1000)
        (folder / "Video_1.muxed.1.mkv").write_bytes(b"m" * done)
        return folder
    other = muxing("task_other", 900)
    monkeypatch.setitem(sync.SETTINGS, "unshackle_temp_dir", str(root))
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RMCP"}, "manual", "S02E05")
    mux = []

    def download(payload):
        muxing("task_mine", 400)
        return "job1"
    states = iter([{"status": "downloading", "phase": "muxing"},
                   {"status": "completed", "output_files": ["/downloads/x/Show.S02E05.mkv"]}])

    def job(job_id):
        mux.append(run.card.get("mux"))
        return next(states)
    monkeypatch.setattr(sync.UNSHACKLE, "download", download)
    monkeypatch.setattr(sync.UNSHACKLE, "job", job)
    sync.run_job({}, run, poll=0)
    assert mux[-1] == {"done": 400, "total": 1000} and other not in sync.work_claimed
    run.finish("downloaded")


def test_stop_between_two_tries_or_before_a_later_episode_hands_nothing_more_to_serve(tmp_path, monkeypatch):
    # Stop pressed while the run waits to try again, or while a later episode of the job (its slot already held) is
    # still being checked: no new download is handed to serve, it ends as stopped, and its mark goes with it
    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS["downloads_at_once"] = 1
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RMCP"}, "manual", "S02E05", "J")
    handed = []

    def download(payload):
        handed.append(payload)
        raise sync.UnshackleError("unshackle serve: HTTP 502: bad gateway")
    monkeypatch.setattr(sync.UNSHACKLE, "download", download)
    stop = lambda seconds: sync.stop_waiting.add(run.id)  # pressed during the wait
    with pytest.raises(sync.JobFailed) as stopped:
        sync.run_job_retrying({}, run, sleep=stop)
    assert stopped.value.status == "cancelled" and len(handed) == 1
    with sync.slots:
        sync.slot_jobs[""] = ["J"]  # the job holds its slot: the next episode never waits for one
    sync.stop_waiting.add(run.id)
    with pytest.raises(sync.JobFailed) as stopped:
        sync.run_job({}, run)
    assert stopped.value.status == "cancelled" and len(handed) == 1
    sync.stop_waiting.add(run.id)  # pressed once nothing was left to stop: gone with the run
    run.finish("downloaded")
    assert run.id not in sync.stop_waiting


def test_stop_pressed_as_the_download_was_handed_to_serve_cancels_it(tmp_path, monkeypatch):
    # the job was not yet on the card when Stop read it: the download, followed, cancels it itself
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RMCP"}, "manual", "S02E05")
    cancelled = []

    def download(payload):
        sync.stop_waiting.add(run.id)  # just after the last look
        return "job1"
    monkeypatch.setattr(sync.UNSHACKLE, "download", download)
    monkeypatch.setattr(sync.UNSHACKLE, "cancel", lambda job_id: cancelled.append(job_id))
    polls = iter([{"status": "downloading"}] * 20 + [{"status": "completed", "output_files": []}])  # unstopped: it ends
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: {"status": "cancelled"} if cancelled else next(polls))
    with pytest.raises(sync.JobFailed) as stopped:
        sync.run_job({}, run, poll=0)
    assert stopped.value.status == "cancelled" and cancelled == ["job1"]
    run.finish("stopped")


def test_stop_pressed_as_the_download_was_handed_to_serve_asks_again_when_serve_missed_the_first_cancel(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "RMCP"}, "manual", "S02E05")
    asked = []

    def download(payload):
        sync.stop_waiting.add(run.id)
        return "job1"

    def cancel(job_id):
        asked.append(job_id)
        if len(asked) == 1:
            raise sync.UnshackleError("serve could not be reached")
    monkeypatch.setattr(sync.UNSHACKLE, "download", download)
    monkeypatch.setattr(sync.UNSHACKLE, "cancel", cancel)
    polls = iter([{"status": "downloading"}] * 20 + [{"status": "completed", "output_files": []}])
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: {"status": "cancelled"} if len(asked) > 1 else next(polls))
    with pytest.raises(sync.JobFailed) as stopped:
        sync.run_job({}, run, poll=0)
    assert stopped.value.status == "cancelled" and asked == ["job1", "job1"]
    run.finish("stopped")


def test_a_held_summary_waiting_on_an_address_is_not_pushed_to_devices_again(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    pushed = []
    monkeypatch.setattr(sync.PUSH, "send", lambda title, message: pushed.append(title) or True)
    up = [False]
    monkeypatch.setattr(sync, "send_to", lambda *a, **k: None if up[0] else "503 Service Unavailable")
    settings = {"targets": [{"url": "ntfy://ok", "levels": ["success", "warning", "error"]}]}
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "Failed: Show S01E04"}]))
    assert sync.send_held(settings) is False and sync.send_held(settings) is False  # the address is down: retried
    assert len(pushed) == 1  # the devices have it already
    up[0] = True
    assert sync.send_held(settings) is True and len(pushed) == 1
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "Failed: Show S01E04"}]))
    assert sync.send_held(settings) is True and len(pushed) == 2  # the next night's summary is new, even if the same


def test_a_held_summary_whose_device_push_failed_is_pushed_again(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    pushed = []
    device_up = [False]

    def push(title, message):
        pushed.append(title)
        if not device_up[0]:
            raise OSError("device unreachable")
        return True

    monkeypatch.setattr(sync.PUSH, "send", push)
    monkeypatch.setattr(sync, "send_to", lambda *a, **k: "503 Service Unavailable")
    settings = {"targets": [{"url": "ntfy://ok", "levels": ["success", "warning", "error"]}]}
    sync.write_atomic(sync.HELD_FILE, json.dumps([{"level": "error", "title": "Failed: Show S01E04"}]))
    assert sync.send_held(settings) is False and len(pushed) == 1  # the device was down
    device_up[0] = True
    assert sync.send_held(settings) is False and len(pushed) == 2  # tried again, now it has it
    assert sync.send_held(settings) is False and len(pushed) == 2  # and not a third time


def test_a_labelled_approval_code_is_redacted_in_any_case(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    fragments = sync.approval_fragments({}, {"message": "Enter code: aBcDeF"})
    assert "aBcDeF" in fragments
    assert sync.without_approval("Pairing failed for aBcDeF", fragments) == "Pairing failed for [approval removed]"
    assert "abcd" in sync.approval_fragments({}, {"message": "Approve: abcd"})
    assert "expires" not in sync.approval_fragments({}, {"message": "Your code expires soon"})  # no label colon: a word


def test_a_run_finishes_even_when_the_inbox_cannot_be_written(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: 0)
    monkeypatch.setattr(sync, "notification_urls", lambda settings: [])
    run = sync.EpisodeRun(episode(111, 2, 5), {"service": "DSNP"}, "auto")
    sync.ask_for_input(run, "Enter the code sent to your e-mail")
    original_write = sync.write_atomic

    def full_disk(path, data):
        if path == sync.INBOX_FILE:
            raise OSError("disk full")
        return original_write(path, data)
    monkeypatch.setattr(sync, "write_atomic", full_disk)
    run.finish("failed")  # the bell is behind, the run's own record is not
    assert run.card["outcome"] == "failed" and "prompt" not in run.card


def test_held_messages_that_cannot_be_read_back_after_sending_are_kept(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    pushed = []
    monkeypatch.setattr(sync.PUSH, "send", lambda *a, **k: pushed.append(a) or 0)
    monkeypatch.setattr(sync, "send_to", lambda *a, **k: None)
    monkeypatch.setattr(sync, "in_quiet_hours", lambda s, now=None: False)
    sync.HELD_FILE.parent.mkdir(parents=True, exist_ok=True)
    held = [{"level": "success", "title": "Downloaded: Show S01E01"}]
    sync.HELD_FILE.write_text(json.dumps(held))
    real_read, reads, broken = Path.read_text, [], [True]

    def flaky(self, *a, **k):  # the read before deleting fails (a NAS share gone for a moment)
        if self == sync.HELD_FILE:
            reads.append(1)
            if broken[0] and len(reads) % 2 == 0:
                raise OSError(5, "Input/output error")
        return real_read(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", flaky)
    settings = {"targets": [{"url": "ntfy://ok", "levels": ["success", "warning", "error"]}]}
    assert sync.send_held(settings)  # the error stays here: the hourly checks after it still run
    assert json.loads(real_read(sync.HELD_FILE)) == held  # not deleted unread
    broken[0] = False  # the next minute, the share is back
    sync.send_held(settings)
    assert len(pushed) == 1 and not sync.HELD_FILE.exists()  # the devices had it: not pushed twice


def test_the_audio_add_mark_stays_while_its_audio_could_not_be_removed(tmp_path, monkeypatch):
    # startup cleanup could not delete the audio-only .mkv: the mark must stay, or the next start offers it for import
    sync = load(tmp_path, monkeypatch)
    out = sync.DOWNLOADS / "unshackle-111-S02E05"
    out.mkdir(parents=True)
    (out / "audio.mkv").write_bytes(b"fr")
    (out / sync.AUDIO_ADD).touch()
    real = sync.unlink_inside
    def refuse_audio(folder, files):  # a permission error on the audio alone: the rest goes
        return [f for f in files if f.name == "audio.mkv"] + real(folder, [f for f in files if f.name != "audio.mkv"])
    monkeypatch.setattr(sync, "unlink_inside", refuse_audio)
    sync.remove_partial_merges()
    assert (out / sync.AUDIO_ADD).is_file() and (out / "audio.mkv").is_file()
    monkeypatch.setattr(sync, "unlink_inside", real)
    sync.remove_partial_merges()  # the next start, the file deletable again: all gone
    assert not out.exists()


def test_a_folder_an_audio_add_left_marked_is_never_offered_or_imported(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    out = sync.DOWNLOADS / "unshackle-111-S02E05"
    out.mkdir(parents=True)
    (out / "audio.mkv").write_bytes(b"fr")  # cleanup could not delete it: the mark stayed
    (out / sync.AUDIO_ADD).touch()
    imported = []
    monkeypatch.setattr(sync, "import_into_sonarr", lambda *a: imported.append(a))
    assert sync.leftovers() == []
    with pytest.raises(RuntimeError):
        sync.import_leftover("unshackle-111-S02E05")
    assert imported == []


def test_history_cleanup_never_deletes_a_run_still_going(tmp_path, monkeypatch):
    # Past the number of runs kept, a long download still running keeps its card and its log
    sync = load(tmp_path, monkeypatch)
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sync, "RUNS_KEEP", 2)
    ids = [f"20261122-10000{n}-111-S02E0{n}" for n in range(1, 5)]
    for run_id in ids:
        (sync.RUNS_DIR / f"{run_id}.json").write_text("{}")
        (sync.RUNS_DIR / f"{run_id}.log").write_text("output")
    monkeypatch.setattr(sync.EpisodeRun, "active", {ids[0]})
    sync.prune_runs()
    assert sorted(p.name for p in sync.RUNS_DIR.iterdir()) == sorted(
        f"{i}.{ext}" for i in (ids[0], ids[2], ids[3]) for ext in ("json", "log"))


def test_durable_pause_all_round_trip(tmp_path, monkeypatch):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    for identifier in (2, 1):
        store.admit(jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, identifier),), {}),
                    job_id=str(identifier))
    sync.pause_all()
    assert [job.state for job in store.load()] == ["paused", "paused"]
    sync.resume_all()
    assert sorted(sync.job_order, key=sync.job_order.__getitem__) == ["2", "1"]
    assert [job.state for job in store.load()] == ["waiting", "waiting"]


@pytest.mark.parametrize(("status_code", "answer", "confirmed"), [
    (202, {"job_id": "attempt-1"}, True),
    (202, {}, False),
    (400, {"error": "request refused"}, False),
    (503, {"error": "serve unavailable"}, False),
])
@responses.activate
def test_download_wire_response_controls_attempt_persistence(tmp_path, monkeypatch, status_code, answer, confirmed):
    from unshacklarr import jobs
    from unshacklarr.backend import Unshackle

    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    ep = episode(111, 2, 5)
    item = jobs.episode_item(None, ep["id"])
    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {}), job_id=batch)
    backend = Unshackle(tmp_path)
    backend.configure({"unshackle_url": SERVE})
    responses.get(f"{SERVE}/api/services", json={})
    responses.post(f"{SERVE}/api/download", json=answer, status=status_code)
    run = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual", batch=batch)
    if confirmed:
        def result(_request):
            child = store.get_job(batch).children[0]
            assert child.attempt_job_id == "attempt-1"
            assert child.state == "queued"
            return 200, {}, '{"status":"completed","output_files":["file.mkv"]}'

        responses.add_callback(responses.GET, f"{SERVE}/api/download/jobs/attempt-1", callback=result)
        assert sync.follow_job(backend, {"service": "RTLP"}, run, poll=0) == ["file.mkv"]
        run.finish("downloaded")
        assert store.get_job(batch).state == "completed"
    else:
        with pytest.raises(sync.UnshackleError) as refusal:
            sync.follow_job(backend, {"service": "RTLP"}, run, poll=0)
        assert str(refusal.value).strip()
        assert store.get_job(batch).children[0].attempt_job_id is None
        run.finish("failed", str(refusal.value))


@pytest.mark.parametrize("failure", [
    "Login failed", "No CDM configured", "proxy check failed", "No space left on device",
    "Permission denied writing downloads",
])
def test_shared_failure_holds_sibling_before_next_episode(tmp_path, monkeypatch, failure):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    episodes = [episode(111, 2, number) for number in (5, 6)]
    items = tuple(jobs.episode_item(None, ep["id"]) for ep in episodes)
    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, items, {}), job_id=batch)
    pending = sync.job_episodes(episodes, batch)
    run = sync.EpisodeRun(next(pending), {"service": "RTLP"}, "manual", batch=batch)
    run.finish("failed", failure)
    assert store.get_job(batch).state == "paused"
    assert batch in sync.paused_jobs

    class WaitingForResume(Exception):
        pass

    def wait(_seconds):
        raise WaitingForResume

    monkeypatch.setattr(sync.time, "sleep", wait)
    with pytest.raises(WaitingForResume):
        next(pending)
    assert store.get_job(batch).children[1].attempt_job_id is None


def test_child_local_failure_allows_next_episode(tmp_path, monkeypatch):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    episodes = [episode(111, 2, number) for number in (5, 6)]
    items = tuple(jobs.episode_item(None, ep["id"]) for ep in episodes)
    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, items, {}), job_id=batch)
    pending = sync.job_episodes(episodes, batch)
    sync.EpisodeRun(next(pending), {"service": "RTLP"}, "manual", batch=batch).finish("failed", "mkvmerge failed")
    assert next(pending) == episodes[1]
    sync.EpisodeRun(episodes[1], {"service": "RTLP"}, "manual", batch=batch).finish("downloaded")
    assert store.get_job(batch).state == "completed_with_errors"


@pytest.mark.parametrize(("existing", "interruptions", "reject", "downloads", "state"), [
    (True, 0, False, 0, "completed"),
    (False, 0, False, 1, "completed"),
    (False, 1, False, 0, "failed"),
    (False, 0, True, 1, "failed"),
])
def test_worker_recovers_only_one_missing_serve_attempt(tmp_path, monkeypatch, existing, interruptions, reject, downloads, state):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)
    batch = "20261021-121217-33d6d0"
    item = jobs.episode_item(None, ep["id"])
    request = jobs.NormalizedJobRequest(None, None, (item,), {})
    child = jobs.JobChild(f"{batch}:{item.id}", item, "queued", "old-attempt", interruptions)
    now = datetime.now(timezone.utc)
    store = sync.job_store()
    store.save([jobs.DownstreamJob(jobs.SCHEMA_VERSION, batch, request, (child,), "running", now, now)])
    out = sync.episode_folder(ep)
    offered = []

    def make_output():
        out.mkdir(exist_ok=True)
        (out / "file.mkv").touch()

    class Serve:
        name = ""

        def download(self, payload):
            offered.append(payload)
            if reject:
                raise sync.UnshackleError("502 Bad Gateway")
            make_output()
            return "new-attempt"

        def job(self, attempt_id):
            if attempt_id == "old-attempt" and not existing:
                error = sync.UnshackleError("Job not found")
                error.status = 404
                raise error
            return {"status": "completed", "output_files": ["file.mkv"]}

    if existing:
        make_output()
    serve = Serve()
    monkeypatch.setattr(sync, "backend_named", lambda _name: serve)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: serve)
    monkeypatch.setattr(sync, "download_request", lambda *args, **kwargs: {
        "service": "RTLP", "title_id": "show", "output_dir": str(out), "wanted": ["S02E05"],
    })
    for operation in ("wrong_number", "apply_ladder", "free_space_problem", "library_space_problem",
                      "finalize", "check_audio", "check_subs", "lacks_preferred", "import_episode",
                      "note_upgrade", "after_download", "notify_series", "setup_of", "by_title", "fallback_show"):
        monkeypatch.setattr(sync, operation, lambda *args, **kwargs: None)
    sync.sync(sync.read_file(), {}, [ep], manual=True, batch=batch, kind="manual")
    updated = store.get_job(batch).children[0]
    assert (len(offered), updated.state, updated.attempt_job_id) == (downloads, state, None)
    assert updated.interruption_count == (interruptions if existing else interruptions + 1)


def test_review_retry_stopped_preserves_intentionally_cancelled_sibling(tmp_path, monkeypatch):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    ep, other = [episode(111, 2, n) for n in (5, 6)]
    items = tuple(jobs.episode_item(None, entry["id"]) for entry in (ep, other))
    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, items, {}), job_id=batch)
    store.cancel_child(batch, items[1].id)
    sync.EpisodeRun(ep, {"service": "RTLP"}, "manual", batch=batch).finish("stopped")
    assert [child.state for child in store.retry_failed(batch).children] == ["waiting", "cancelled"]


def test_review_startup_classifies_authentication_and_pauses_siblings(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    items = tuple(jobs.episode_item(None, i) for i in (1, 2))
    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, items, {}), job_id="batch")
    store.start_child_attempt("batch", items[0].id, "attempt")
    backend = SimpleNamespace(job=lambda attempt: {"status": "failed", "error_code": "AUTH_FAILED"})
    monkeypatch.setattr(sync, "backend_named", lambda name: backend)
    job, = store.reconcile_startup(lambda _job, child: sync.probe_attempt(child))
    assert job.children[0].failure == jobs.FailureClassification("shared", "provider_access")
    assert job.state == "paused"


def test_review_resume_all_preserves_retry_priority(tmp_path, monkeypatch):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    for i in (1, 2):
        store.admit(jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, i),), {}), job_id=str(i))
    sync.number_job("2", retry=True)
    order = sync.job_order["2"]
    sync.pause_all()
    sync.resume_all()
    assert sync.job_order["2"] == order < sync.job_order["1"]


def test_review_download_slot_observes_settings_on_wake(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS["downloads_at_once"] = 1
    result = threading.Event()
    waiting = threading.Event()
    original_wait = sync.slots.wait

    def wait(timeout=None):
        waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(sync.slots, "wait", wait)

    def second():
        with sync.download_slot("serve"):
            result.set()

    with sync.download_slot("serve"):
        thread = threading.Thread(target=second)
        thread.start()
        assert waiting.wait(2)
        with sync.slots:
            sync.SETTINGS["downloads_at_once"] = 2
            sync.slots.notify_all()
        acquired = result.wait(0.5)
    thread.join(2)
    assert acquired


@pytest.mark.parametrize("condition", ["unreachable", "auth_failed", "episode_busy", "lost_reply"])
def test_review_worker_resolves_existing_work(tmp_path, monkeypatch, condition):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    ep = episode(111, 2, 5)
    batch = "20261021-121217-33d6d0"
    item = jobs.episode_item(None, ep["id"])
    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {}), job_id=batch)
    out = sync.episode_folder(ep)
    payload = {"service": "RTLP", "title_id": "show", "wanted": ["S02E05"], "output_dir": str(out)}
    offered = []
    pause_seen, lock_waiting = threading.Event(), threading.Event()

    def submit(request):
        offered.append(request)
        if condition == "lost_reply":
            raise KeyboardInterrupt
        out.mkdir(exist_ok=True)
        (out / "file.mkv").touch()
        return "new-attempt"

    def serve_job(attempt):
        if condition == "unreachable" and not pause_seen.is_set():
            raise sync.UnshackleError("unreachable")
        return {"status": "completed", "output_files": ["file.mkv"]}

    backend = SimpleNamespace(name="", job=serve_job, download=submit)
    monkeypatch.setattr(sync, "backend_named", lambda _name: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)
    monkeypatch.setattr(sync, "download_request", lambda *a, **kw: payload)
    for operation in ("wrong_number", "apply_ladder", "free_space_problem", "library_space_problem",
                      "finalize", "check_audio", "check_subs", "lacks_preferred", "import_episode",
                      "note_upgrade", "after_download", "notify_series", "setup_of", "by_title", "fallback_show"):
        monkeypatch.setattr(sync, operation, lambda *args, **kwargs: None)

    if condition == "lost_reply":
        run = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual", batch=batch)
        with pytest.raises(KeyboardInterrupt):
            sync.follow_job(backend, payload, run, poll=0)
        out.mkdir(exist_ok=True)
        (out / "file.mkv").touch()
        backend.jobs = lambda: [{"job_id": "old-attempt", "created_time": datetime.now(timezone.utc).isoformat(),
                                 "status": "completed", "service": "RTLP", "title_id": "show"}]
        backend.job = lambda attempt: {**serve_job(attempt), "parameters": payload}

    if condition in ("unreachable", "auth_failed"):
        store.start_child_attempt(batch, item.id, "old-attempt")
        out.mkdir(exist_ok=True)
        (out / "file.mkv").touch()

    pause = sync.pause_job

    def signal_pause(batch, held):
        pause(batch, held)
        if held:
            pause_seen.set()

    monkeypatch.setattr(sync, "pause_job", signal_pause)
    if condition == "auth_failed":
        def fail(*a, **kw):
            raise sync.JobFailed("Worker failed", cause="Sign in again", error_code="AUTH_FAILED")

        monkeypatch.setattr(sync, "run_job_retrying", fail)

    def work():
        sync.sync(sync.read_file(), {}, [ep], manual=True, batch=batch, kind="manual")

    if condition == "episode_busy":
        from contextlib import contextmanager
        episode_lock = sync.episode_lock

        @contextmanager
        def locked(path, *a, **kw):
            lock_waiting.set()
            with episode_lock(path, *a, **kw) as acquired:
                yield acquired

        with episode_lock(out):
            monkeypatch.setattr(sync, "episode_lock", locked)
            worker = threading.Thread(target=work, daemon=True)
            worker.start()
            assert lock_waiting.wait(2)
            worker.join(0.1)
        worker.join(2)
    elif condition == "unreachable":
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        assert pause_seen.wait(2)
        sync.pause_job(batch, False)
        worker.join(2)
        assert not worker.is_alive()
    else:
        work()

    child = store.get_job(batch).children[0]
    if condition == "auth_failed":
        assert child.failure == jobs.FailureClassification("shared", "provider_access")
        cards = [json.loads(path.read_text()) for path in sync.RUNS_DIR.glob("*.json")]
        assert any(card.get("cause") == "Sign in again" for card in cards)
    else:
        assert child.state == "completed"
    assert len(offered) == (1 if condition in ("episode_busy", "lost_reply") else 0)


@pytest.mark.parametrize("action", ["pause_all", "resume_all"])
def test_review_pause_controls_preserve_legacy_migration(tmp_path, monkeypatch, action):
    sync = load(tmp_path, monkeypatch)
    sync.pause_all_active = action == "resume_all"
    sync.QUEUE_FILE.write_text("invalid queue")
    getattr(sync, action)()
    assert sync.pause_all_active == (action == "pause_all")
    assert not sync.JOBS_FILE.exists()
    batch = "20261021-121217-33d6d0"
    sync.QUEUE_FILE.write_text(json.dumps({batch: {"episodes": [205], "kind": "manual"}}))
    getattr(sync, action)()
    job, = sync.job_store().load()
    assert job.id == batch
    assert job.state == ("paused" if action == "pause_all" else "waiting")


def test_review_recovery_adopts_a_unique_attempt_with_clock_skew(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    item = jobs.episode_item(None, 205)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {}), job_id=batch)
    now = datetime.now(timezone.utc)
    submission = jobs.Submission("", "RTLP", "show", str(tmp_path), ("S02E05",), now)
    store.set_child_submission(batch, item.id, submission)
    parameters = {"wanted": ["S02E05"], "output_dir": str(tmp_path)}
    attempts = [{"job_id": "old", "service": "RTLP", "title_id": "show",
                 "created_time": (now - timedelta(minutes=2)).isoformat()},
                {"job_id": "matching", "service": "RTLP", "title_id": "show",
                 "created_time": (now - timedelta(seconds=1)).isoformat()}]
    backend = SimpleNamespace(jobs=lambda: attempts, job=lambda _: {"status": "queued", "parameters": parameters})
    monkeypatch.setattr(sync, "backend_named", lambda _: backend)
    child = store.get_job(batch).children[0]
    recovered, = store.reconcile_startup(lambda _, entry: sync.probe_attempt(entry))
    adopted, = recovered.children
    assert (adopted.state, adopted.attempt_job_id, adopted.submission) == ("queued", "matching", None)
    attempts.append({**attempts[-1], "job_id": "ambiguous"})
    assert sync.probe_attempt(child).status == "unreachable"


@pytest.mark.parametrize("ranked", [True, False])
def test_review_retry_priority_after_resume_all(tmp_path, monkeypatch, ranked):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    for episode_id, kind in ((1, "manual"), (2, "retry")):
        request = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, episode_id),), {"kind": kind})
        store.admit(request, job_id=kind)
    sync.number_job("manual")
    if ranked:
        sync.number_job("retry", retry=True)
        prior = sync.job_order["retry"]
        sync.pause_job("retry", True)
    sync.resume_all()
    assert sync.job_order["retry"] < sync.job_order["manual"]
    if ranked:
        assert sync.job_order["retry"] == prior


def test_review_resumed_files_refused_keeps_trace_in_log(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    ep = episode(111, 2, 5)
    items = (jobs.episode_item(None, ep["id"]), jobs.episode_item(None, 206))
    store.admit(jobs.NormalizedJobRequest(None, None, items, {}), job_id=batch)
    child = store.start_child_attempt(batch, items[0].id, "attempt").children[0]
    monkeypatch.setattr(sync, "backend_named", lambda _: SimpleNamespace(job=lambda _: {"status": "downloading"}))
    cause = "Download worker failed: 403 authentication required"
    trace = "Traceback sample\nhttps://user:fixture@provider.invalid/"

    def fail(*args, **kwargs):
        raise sync.JobFailed(trace, cause=cause, error_code="AUTH_FAILED")

    monkeypatch.setattr(sync, "run_job_retrying", fail)
    run = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual", batch=batch)
    assert sync.resume_durable_attempt(run, batch, child, "") == "finished"
    log = (sync.RUNS_DIR / f"{run.id}.log").read_text()
    assert run.card["cause"] == cause
    assert "Traceback sample" not in run.card["detail"]
    assert "Traceback sample" in log and "fixture" not in log
    updated = store.get_job(batch)
    assert updated.children[0].failure == jobs.FailureClassification("child", "download")
    assert updated.state == "waiting"


def test_review_recovered_files_refused_does_not_hold_siblings(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    ep = episode(111, 2, 5)
    items = (jobs.episode_item(None, ep["id"]), jobs.episode_item(None, 206))
    store.admit(jobs.NormalizedJobRequest(None, None, items, {}), job_id=batch)
    store.start_child_attempt(batch, items[0].id, "attempt")
    backend = SimpleNamespace(job=lambda _: {"status": "failed", "error_code": "AUTH_FAILED",
                                             "error_message": "Download worker failed: 403 authentication required"})
    monkeypatch.setattr(sync, "backend_named", lambda _: backend)
    recovered, = store.reconcile_startup(lambda _, child: sync.probe_attempt(child))
    assert recovered.children[0].failure == jobs.FailureClassification("child", "download")
    assert recovered.state == "waiting"


def test_review_pending_submission_pause_releases_only_download_slot(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS["downloads_at_once"] = 1
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    ep = episode(111, 2, 5)
    item = jobs.episode_item(None, ep["id"])
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {}), job_id=batch)
    now = datetime.now(timezone.utc)
    store.set_child_submission(batch, item.id, jobs.Submission("", "RTLP", "show", str(tmp_path), ("S02E05",), now))
    parked, reachable, second_slot = (threading.Event() for _ in range(3))
    followed = []

    def attempts():
        if not reachable.is_set():
            raise sync.UnshackleError("Serve unavailable")
        return [{"job_id": "pending", "service": "RTLP", "title_id": "show", "created_time": now.isoformat()}]

    backend = SimpleNamespace(name="", jobs=attempts, job=lambda _: {
        "status": "queued", "parameters": {"wanted": ["S02E05"], "output_dir": str(tmp_path)},
    })
    monkeypatch.setattr(sync, "backend_named", lambda _: backend)
    monkeypatch.setattr(sync, "run_job", lambda *a, job_id=None: followed.append(job_id))
    await_resume = sync.await_job_resume

    def signal_resume_wait(run, batch):
        parked.set()
        return await_resume(run, batch)

    monkeypatch.setattr(sync, "await_job_resume", signal_resume_wait)
    run = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual", batch=batch)
    worker = threading.Thread(target=sync.run_job_retrying, args=({}, run), daemon=True)

    def other_download():
        with sync.download_slot(""):
            second_slot.set()

    other = threading.Thread(target=other_download, daemon=True)
    worker.start()
    try:
        assert parked.wait(2)
        other.start()
        progressed = second_slot.wait(1)
    finally:
        reachable.set()
        sync.pause_job(batch, False)
        worker.join(2)
        sync.release_job(batch)
        if other.ident is not None:
            other.join(2)
        run.finish("downloaded")
    assert progressed
    assert followed == ["pending"]


def test_audio_add_persists_attempt_and_adopts_on_restart(tmp_path, monkeypatch):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda path, **params: {
            "path": "/tv/Show/Season 02/Show - S02E05.mkv",
            "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL",
        },
    )
    out = sync.episode_folder(ep)
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    item = jobs.episode_item(None, ep["id"])
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)

    downloads, imports = [], []

    class Serve:
        name = ""
        settings = {}

        def __init__(self, *, crashed_once: bool) -> None:
            self.crashed_once = crashed_once

        def download(self, payload):
            downloads.append(payload)
            return "audio-job-1"

        def job(self, job_id):
            if not self.crashed_once:
                raise KeyboardInterrupt
            (out / "audio.mka").write_bytes(b"audio")
            return {"status": "completed", "output_files": [str(out / "audio.mka")]}

        def services(self):
            return []

        def dl_config(self):
            return {}

        def jobs(self):
            return []

    monkeypatch.setattr(sync, "backend_named", lambda _name: Serve(crashed_once=False))
    monkeypatch.setattr(sync, "backend_for", lambda *_args: Serve(crashed_once=False))
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync,
        "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv")
        else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )

    def join_audio(cmd, timeout, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(sync, "mkv_run", join_audio)
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)

    sync.current.audio_batch = batch
    try:
        with pytest.raises(KeyboardInterrupt):
            sync.add_track_outcome(205, "fr")
    finally:
        del sync.current.audio_batch

    persisted = store.get_job(batch).children[0]
    assert persisted.attempt_job_id == "audio-job-1"
    assert persisted.state == "queued"

    out.mkdir(parents=True, exist_ok=True)
    (out / "audio.mka").write_bytes(b"audio")
    restarted = load(tmp_path, monkeypatch)
    restarted.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    monkeypatch.setattr(restarted, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(
        restarted,
        "sonarr_get",
        lambda path, **params: {
            "path": "/tv/Show/Season 02/Show - S02E05.mkv",
            "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL",
        },
    )
    monkeypatch.setattr(restarted, "backend_named", lambda _name: Serve(crashed_once=True))
    monkeypatch.setattr(restarted, "backend_for", lambda *_args: Serve(crashed_once=True))
    monkeypatch.setattr(restarted, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        restarted,
        "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv")
        else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(restarted, "mkv_run", join_audio)
    monkeypatch.setattr(restarted, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))
    monkeypatch.setattr(restarted, "notify", lambda *a, **k: None)

    restarted.current.audio_batch = batch
    try:
        assert restarted.add_track_outcome(205, "fr") == "added"
    finally:
        del restarted.current.audio_batch

    assert len(downloads) == 1
    assert imports == [(205, True)]
    assert restarted.job_store().get_job(batch).children[0].state == "completed"


def test_audio_add_outcome_returns_handled_on_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda path, **params: {
            "path": "/tv/Show/Season 02/Show - S02E05.mkv",
            "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL",
        },
    )
    store = sync.job_store()
    batch = "20261021-121218-33d6d0"
    item = jobs.episode_item(None, ep["id"])
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: SimpleNamespace(name=""))
    monkeypatch.setattr(sync, "download_request", lambda *a, **kw: {"service": "RTLP", "title_id": "t", "output_dir": str(sync.episode_folder(ep)), "wanted": ["S02E05"]})
    monkeypatch.setattr(sync, "run_job_retrying", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))

    sync.current.audio_batch = batch
    try:
        assert sync.add_track_outcome(205, "fr") == "handled"
    finally:
        del sync.current.audio_batch

    assert store.get_job(batch).children[0].state == "failed"


@pytest.mark.parametrize("has_card", [True, False])
def test_remove_partial_merges_keeps_retained_audio_attempt_until_resume(tmp_path, monkeypatch, has_card):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(library_sonarr_root="/tv", library_local_root=str(tmp_path / "lib"))
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    if has_card:
        monkeypatch.setattr(sync, "chosen_episodes", lambda _ids: pytest.fail("Should resolve folder from run card"))
    else:
        monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep] if ids == [205] else [])
    batch = "20261021-121219-33d6d0"
    out = sync.episode_folder(ep)
    out.mkdir(parents=True)
    (out / sync.AUDIO_ADD).touch()
    (out / "audio.mka").write_bytes(b"audio")
    (out / "Show - S02E05.mkv.part").write_bytes(b"half")
    stale = sync.DOWNLOADS / "unshackle-999-S01E01"
    stale.mkdir(parents=True)
    (stale / sync.AUDIO_ADD).touch()
    (stale / "stale.mka").write_bytes(b"stale")
    if has_card:
        sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        (sync.RUNS_DIR / "20261021-121219-111-S02E05.json").write_text(json.dumps({
            "id": "20261021-121219-111-S02E05", "batch": batch, "episodeId": 205,
            "tvdbId": 111, "sxxeyy": "S02E05", "job_id": "audio-retained",
        }))
    store = sync.job_store()
    item = jobs.episode_item(None, 205)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, item.id, "audio-retained", state="downloading", backend="")

    assert sync.remove_partial_merges() == 2
    assert not stale.exists()
    assert not (out / "Show - S02E05.mkv.part").exists()
    assert (out / sync.AUDIO_ADD).is_file()
    assert (out / "audio.mka").is_file()

    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda path, **params: {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL"},
    )
    downloads, imports = [], []
    backend = type("Serve", (), {
        "name": "", "settings": {},
        "download": lambda self, payload: downloads.append(payload) or "unexpected",
        "job": lambda self, job_id: {"status": "completed", "output_files": [str(out / "audio.mka")]},
    })()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync, "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), subprocess.CompletedProcess(cmd, 0, stdout="")
    )[1])
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)

    sync.current.audio_batch = batch
    try:
        assert sync.add_track_outcome(205, "fr") == "added"
    finally:
        del sync.current.audio_batch

    assert not downloads
    assert imports == [(205, True)]
    assert store.get_job(batch).children[0].state == "completed"


def test_audio_add_adopts_retained_attempt_when_source_differs_without_anyway(tmp_path, monkeypatch):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    library = tmp_path / "lib" / "Show" / "Season 02"
    library.mkdir(parents=True)
    (library / "Show - S02E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(
        add_track_other_source="ask",
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda path, **params: {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.OTHER.WEB-DL"},
    )
    monkeypatch.setattr(sync, "ask_audio", lambda *a, **kw: pytest.fail("Retained audio attempt must not ask again"))
    out = sync.episode_folder(ep)
    out.mkdir(parents=True)
    (out / "audio.mka").write_bytes(b"audio")
    downloads, imports = [], []
    backend = type("Serve", (), {
        "name": "", "settings": {},
        "download": lambda self, payload: downloads.append(payload) or "unexpected",
        "job": lambda self, job_id: {"status": "completed", "output_files": [str(out / "audio.mka")]},
    })()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync, "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), subprocess.CompletedProcess(cmd, 0, stdout="")
    )[1])
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)

    store = sync.job_store()
    batch = "20261021-121220-33d6d0"
    item = jobs.episode_item(None, 205)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, item.id, "audio-other-source", state="downloading", backend="")

    sync.current.audio_batch = batch
    try:
        assert sync.add_track_outcome(205, "fr", anyway=False) == "added"
    finally:
        del sync.current.audio_batch

    assert not downloads
    assert imports == [(205, True)]
    assert store.get_job(batch).children[0].state == "completed"


@pytest.mark.parametrize("kind", ["manual", "audio_add"])
def test_adopted_attempt_missing_after_unconfirmed_pause_rebuilds_full_payload(tmp_path, monkeypatch, kind):
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    sync.SETTINGS.update(
        downloads_at_once=1,
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    monkeypatch.setattr(sync, "POLL_MISSES", 1)
    monkeypatch.setattr(sync, "SERVE_RETRY_AFTER", ())
    monkeypatch.setattr(sync, "RETRY_AFTER", ())
    monkeypatch.setattr(sync.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    ep = {**episode(111, 2, 5), "episodeFileId": 9}
    out = sync.episode_folder(ep)
    if kind == "audio_add":
        library = tmp_path / "lib" / "Show" / "Season 02"
        library.mkdir(parents=True)
        (library / "Show - S02E05.mkv").write_bytes(b"video")
        monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
        monkeypatch.setattr(
            sync,
            "sonarr_get",
            lambda path, **params: {"path": "/tv/Show/Season 02/Show - S02E05.mkv", "sceneName": "Show.S02E05.1080p.RTLP.WEB-DL"},
        )
        monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
        monkeypatch.setattr(
            sync, "mkv_tracks",
            lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
            if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
        )
        monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), subprocess.CompletedProcess(cmd, 0, stdout="")
        )[1])
    else:
        for operation in ("apply_ladder", "free_space_problem", "library_space_problem", "finalize", "check_audio",
                          "check_subs", "lacks_preferred", "note_upgrade", "after_download", "notify_series",
                          "setup_of", "by_title", "fallback_show", "wrong_number"):
            monkeypatch.setattr(sync, operation, lambda *a, **kw: None)

    imports, downloads = [], []
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))

    parked = threading.Event()
    resumed = threading.Event()
    old_job_calls = 0

    class Serve:
        name = ""
        settings = {}

        def services(self):
            return []

        def dl_config(self):
            return {}

        def jobs(self):
            return []

        def cancel(self, _job_id):
            raise sync.UnshackleError("unshackle serve is unreachable")

        def job(self, job_id):
            nonlocal old_job_calls
            if job_id == "job-lost":
                old_job_calls += 1
                if old_job_calls == 1:
                    return {"status": "downloading"}
                if not resumed.is_set():
                    raise sync.UnshackleError("unshackle serve is unreachable")
                error = sync.UnshackleError("not found")
                error.status = 404
                raise error
            target = out / ("audio.mka" if kind == "audio_add" else "Show.S02E05.mkv")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"media")
            return {"status": "completed", "output_files": [str(target)]}

        def download(self, payload):
            downloads.append(payload)
            return "job-resubmitted"

    backend = Serve()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)

    store = sync.job_store()
    batch = f"20261021-121225-{kind}"
    item = jobs.episode_item(None, 205)
    options = {"kind": "audio_add", "audio": "fr"} if kind == "audio_add" else {"kind": "manual"}
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), options), job_id=batch)
    store.start_child_attempt(batch, item.id, "job-lost", state="downloading", backend="")

    real_pause = sync.pause_job

    def signal_pause(target_batch, held):
        real_pause(target_batch, held)
        if target_batch == batch and held:
            parked.set()

    monkeypatch.setattr(sync, "pause_job", signal_pause)

    def run_work():
        if kind == "audio_add":
            sync.current.audio_batch = batch
            try:
                assert sync.add_track_outcome(205, "fr") == "added"
            finally:
                del sync.current.audio_batch
        else:
            sync.sync(sync.read_file(), {}, [ep], manual=True, kind="manual", batch=batch)

    worker = threading.Thread(target=run_work, daemon=True)
    worker.start()
    try:
        assert parked.wait(5)
        resumed.set()
        sync.pause_job(batch, False)
        worker.join(5)
        assert not worker.is_alive()
    finally:
        resumed.set()
        sync.pause_job(batch, False)
        worker.join(2)

    assert len(downloads) == 1
    assert downloads[0].get("service") == "RTLP"
    assert downloads[0].get("wanted") == ["S02E05"]
    if kind == "audio_add":
        assert downloads[0].get("audio_only") is True and downloads[0].get("a_lang") == ["fr"]
    assert imports == [(205, kind == "audio_add")]
    assert store.get_job(batch).children[0].state == "completed"


def test_audio_add_structural_fallback_abandons_retained_attempt(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import jobs

    sync = load(tmp_path, monkeypatch)
    ep = {**episode(111, 2, 5), "episodeFileId": 0}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    cancelled = []
    backend = SimpleNamespace(
        name="",
        settings={},
        job=lambda job_id: {"status": "downloading"},
        cancel=lambda job_id: cancelled.append(job_id),
    )
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    out = sync.episode_folder(ep)
    out.mkdir(parents=True, exist_ok=True)
    (out / sync.AUDIO_ADD).touch()
    (out / "audio.mkv").write_bytes(b"audio")
    store = sync.job_store()
    batch = "20261021-121235-33d6d0"
    item = jobs.episode_item(None, 205)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, item.id, "audio-stale-file", state="downloading", backend="")

    sync.current.audio_batch = batch
    try:
        assert sync.add_track_outcome(205, "fr") == "fallback"
    finally:
        del sync.current.audio_batch

    assert cancelled == ["audio-stale-file"]
    assert not (out / sync.AUDIO_ADD).exists()
    assert not (out / "audio.mkv").exists()
    child = store.get_job(batch).children[0]
    assert child.state == "waiting"
    assert child.attempt_job_id is None
    assert store.stage_audio_fallback(batch, [205]) == [205]


@pytest.mark.parametrize(("selectors", "failure", "expected"), [
    ([None], "", "completed"), (["S01E01", "S01E02"], "", "completed"),
    (["S01E01", "S01E02"], "manifest", "completed_with_errors"),
    (["S01E01", "S01E02"], "invalid credentials", "paused"),
])
def test_direct_worker_and_restart(tmp_path, monkeypatch, selectors, failure, expected):
    from unshacklarr import jobs
    from unshacklarr import web
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "manual" / "selected"
    req = jobs.DirectDownloadRequest("RTLP", "movie", tuple(
        jobs.DirectItemRequest(str(i), selector, "Selection") for i, selector in enumerate(selectors)
    ), output_dir=str(out)).to_normalized_request(tmp_path)
    store = sync.job_store()
    added = store.admit(req)
    payloads = []
    sync.UNSHACKLE.settings["unshackle_downloads"] = "/mapped"
    monkeypatch.setattr(sync, "no_cdm", lambda *args, **kwargs: "")
    def submit(payload):
        payloads.append(payload)
        return f"attempt-{len(payloads)}"

    def observe(identifier):
        if identifier == "attempt-1" and failure:
            return {"status": "failed", "error_message": failure}
        (out / (identifier + ".mkv")).write_bytes(b"video")
        return {"status": "completed", "output_files": [identifier + ".mkv"]}

    monkeypatch.setattr(sync.UNSHACKLE, "download", submit)
    monkeypatch.setattr(sync.UNSHACKLE, "job", observe)
    for name in ("sonarr_get", "finalize", "import_episode", "note_availability", "learn_release",
                 "library_space_problem", "note_upgrade"):
        monkeypatch.setattr(sync, name, lambda *args, **kwargs: pytest.fail("Direct called Sonarr/library code"))
    assert web.resume_queue() == len(selectors)
    web.sync_threads[-1].join(4)
    assert not web.sync_threads[-1].is_alive()
    job = store.get_job(added.job_id)
    assert job.state == expected
    attempted = selectors[:1] if expected == "paused" else selectors
    assert [p.get("wanted") for p in payloads] == [[s] if s else None for s in attempted]
    if selectors == [None]:
        assert "wanted" not in payloads[0]
    assert all(p["output_dir"] == "/mapped/manual/selected" for p in payloads)
    assert [c.attempt_history for c in job.children[:len(attempted)]] == [(f"attempt-{i+1}",) for i in range(len(attempted))]
    cards = list(web.cards_on_disk())
    assert {c["childId"] for c in cards} == {c.id for c in job.children[:len(attempted)]}
    assert all(c["tvdbId"] is None and c["episodeId"] is None and web.RUN_ID.fullmatch(c["id"]) for c in cards)
    if expected != "paused":
        assert list(out.glob("*.mkv"))


def test_direct_cli_selectors():
    from unshacklarr.options import command_line
    film = {"service": "TEST", "title_id": "movie"}
    assert command_line(film) == "unshackle dl TEST movie"
    assert command_line(film | {"wanted": ["S1E1", "S1E2"]}).endswith("-w S1E1 -w S1E2")


def test_direct_recovery_excludes_sibling_history_run_cards_and_other_selectors(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    store = sync.job_store()
    request = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),))
    batch = store.admit(request.to_normalized_request(tmp_path)).job_id
    store.start_child_attempt(batch, "film", "old")
    store.complete_child(batch, "film")
    sync.RUNS_DIR.mkdir(exist_ok=True)
    (sync.RUNS_DIR / "earlier.json").write_text(json.dumps({"job_id": "other"}))
    submission = jobs.Submission("", "RTLP", "movie", "/out", (), now)
    ids = ["old", "other", "episode", "mine"]
    monkeypatch.setattr(sync.UNSHACKLE, "jobs", lambda: [
        {"service": "RTLP", "title_id": "movie", "created_time": now.isoformat(), "job_id": identifier}
        for identifier in ids])
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda i: {"status": "completed", "parameters":
                        {"wanted": ["S1E1"] if i == "episode" else [], "output_dir": "/out"}})
    assert sync.recover_submission(submission) == jobs.AttemptObservation("completed", attempt_id="mine")
    ids.remove("mine")
    assert sync.recover_submission(submission).status == "missing"


@pytest.mark.parametrize("stage", ["output_path", "storage", "cdm_route"])
def test_direct_runtime_shared_gate(tmp_path, monkeypatch, stage):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    path = tmp_path / "nested"
    req = jobs.DirectDownloadRequest("RTLP", "movie", tuple(
        jobs.DirectItemRequest(str(i), f"S1E{i}", "Episode") for i in (1, 2)
    ), output_dir=str(path)).to_normalized_request(tmp_path)
    store = sync.job_store()
    batch = store.admit(req).job_id
    if stage == "output_path":
        path.symlink_to(tmp_path)
    monkeypatch.setattr(sync, "free_space_problem", lambda: "Low disk" if stage == "storage" else "")
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "Missing device" if stage == "cdm_route" else "")
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda *_: pytest.fail("Shared gate allowed submit"))
    thread = sync.start_direct_worker(batch)
    assert thread is not None
    thread.join(3)
    assert not thread.is_alive()
    job = store.get_job(batch)
    assert job.state == "paused"
    first, second = job.children
    assert first.failure == jobs.FailureClassification("shared", stage)
    assert second.state == "waiting"


def test_direct_submit_rechecks_output_after_waiting_for_slot(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "selected"
    request = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),),
                                         output_dir=str(out)).to_normalized_request(tmp_path)
    store = sync.job_store()
    batch = store.admit(request).job_id
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    def swap_then_submit(payload, run):
        out.rmdir()
        out.symlink_to(tmp_path.parent)
        return [sync.submit_job(sync.UNSHACKLE, payload, run)]
    calls = []
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: calls.append(payload) or "attempt")
    monkeypatch.setattr(sync, "run_job_retrying", swap_then_submit)
    job = store.get_job(batch)
    sync.run_direct_child(job, job.children[0])
    assert not calls
    assert store.get_job(batch).children[0].failure == jobs.FailureClassification("shared", "output_path")


@pytest.mark.parametrize("direct", [True, False])
def test_recover_current_submission_after_retry(tmp_path, monkeypatch, direct):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    store = sync.job_store()
    req = (jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),))
           .to_normalized_request(tmp_path) if direct else
           jobs.NormalizedJobRequest("RTLP", "movie", (jobs.episode_item("Other", 15),), {}, "Other"))
    batch = store.admit(req).job_id
    item = req.items[0].id
    store.start_child_attempt(batch, item, "old")
    store.clear_child_attempt(batch, item, "old")
    submission = jobs.Submission("", "RTLP", "movie", "/out", (), now)
    child = store.set_child_submission(batch, item, submission).children[0]
    sync.RUNS_DIR.mkdir(exist_ok=True)
    card = {"batch": batch, "unconfirmed_job": {"job_id": "mine"}, "job_id": "previous-card"}
    card.update({"childId": child.id} if direct else {"instance": "Other", "episodeId": 15})
    (sync.RUNS_DIR / "card.json").write_text(json.dumps(card))
    monkeypatch.setattr(sync.UNSHACKLE, "jobs", lambda: [
        {"service": "RTLP", "title_id": "movie", "created_time": now.isoformat(), "job_id": identifier}
        for identifier in ("old", "previous-card", "mine")])
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda _: {"status": "queued", "parameters": {"output_dir": "/out"}})
    assert sync.recover_submission(submission, child) == jobs.AttemptObservation("queued", attempt_id="mine")


@pytest.mark.parametrize("scenario", ["resume", "resume-subs-only", "shared", "not-listed", "escape", "disappeared", "unreported", "reported", "subs-only"])
def test_direct_output_attribution(tmp_path, monkeypatch, scenario):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    out = tmp_path if scenario == "shared" else tmp_path / "selected"
    out.mkdir(exist_ok=True)
    subs = scenario in ("subs-only", "resume-subs-only")
    output_file = out / ("film.srt" if subs else "film.mkv")
    if scenario in ("resume", "resume-subs-only"):
        output_file.touch()
    opts = {"--subs-only": True} if subs else {}
    req = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),),
                                     options=opts, output_dir=str(out))
    store = sync.job_store()
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    if scenario in ("resume", "resume-subs-only"):
        store.start_child_attempt(batch, "film", "attempt")
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    submitted = []
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda p: submitted.append(p) or "attempt")
    def observe(_):
        if scenario in ("shared", "not-listed", "unreported", "reported", "subs-only"):
            output_file.touch()
        if scenario == "not-listed":
            return {"status": "failed", "error_message": "No available episodes found"}
        if scenario == "escape":
            outside = tmp_path / "outside.mkv"
            outside.touch()
            output_file.symlink_to(outside)
        reported = [output_file.name] if scenario in ("escape", "disappeared", "reported", "subs-only", "resume-subs-only") else []
        return {"status": "completed", "output_files": reported}
    monkeypatch.setattr(sync.UNSHACKLE, "job", observe)
    job = store.get_job(batch)
    sync.run_direct_child(job, job.children[0])
    assert store.get_job(batch).state == ("completed" if scenario in ("reported", "subs-only", "resume-subs-only") else "failed")
    if scenario == "resume-subs-only":
        assert submitted == []


def test_recover_submission_skips_malformed_run_card(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    store = sync.job_store()
    req = jobs.NormalizedJobRequest("RTLP", "movie", (jobs.episode_item(None, 22),), {}, None)
    batch = store.admit(req).job_id
    submission = jobs.Submission("", "RTLP", "movie", "/out", ("S01E01",), now)
    child = store.set_child_submission(batch, req.items[0].id, submission).children[0]
    sync.RUNS_DIR.mkdir(exist_ok=True)
    (sync.RUNS_DIR / "corrupt.json").write_text("{not-json")
    (sync.RUNS_DIR / "bad-shape.json").write_text(json.dumps({"episodeId": -5, "batch": "b", "unconfirmed_job": {"job_id": "taken"}}))
    monkeypatch.setattr(sync.UNSHACKLE, "jobs", lambda: [
        {"service": "RTLP", "title_id": "movie", "created_time": now.isoformat(), "job_id": identifier}
        for identifier in ("taken", "live-1")])
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda _: {
        "status": "downloading", "parameters": {"output_dir": "/out", "wanted": ["S01E01"]}})
    assert sync.recover_submission(submission, child) == jobs.AttemptObservation("downloading", attempt_id="live-1")


def test_recover_submission_returns_unreachable_for_ambiguous_sibling(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    store = sync.job_store()
    req = jobs.DirectDownloadRequest("RTLP", "show", (
        jobs.DirectItemRequest("a", "S01E01", "Ep 1"),
        jobs.DirectItemRequest("b", "S01E02", "Ep 2"),
    ))
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    shared_submission = jobs.Submission("", "RTLP", "show", "/out", ("S01E01",), now)
    store.set_child_submission(batch, "a", shared_submission)
    job = store.set_child_submission(batch, "b", shared_submission)
    monkeypatch.setattr(sync.UNSHACKLE, "jobs", lambda: [
        {"service": "RTLP", "title_id": "show", "created_time": now.isoformat(), "job_id": "shared-att"}])
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda _: {
        "status": "downloading", "parameters": {"output_dir": "/out", "wanted": ["S01E01"]}})
    assert sync.recover_submission(shared_submission, job.children[0]) == jobs.AttemptObservation("unreachable")


def test_direct_retained_attempt_polls_before_output_path_check(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "selected"
    req = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),),
                                     output_dir=str(out))
    store = sync.job_store()
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    store.start_child_attempt(batch, "film", "retained-1")
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    out.symlink_to(outside)
    polled = []
    def observe(identifier):
        polled.append(identifier)
        return {"status": "failed", "error_message": "manifest error"}
    monkeypatch.setattr(sync.UNSHACKLE, "job", observe)
    job = store.get_job(batch)
    sync.run_direct_child(job, job.children[0])
    assert polled == ["retained-1"]
    assert store.get_job(batch).children[0].failure == jobs.FailureClassification("child", "manifest")


def test_direct_remote_skips_local_cdm_check(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    out = tmp_path / "relayed"
    req = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),),
                                     options={"--remote": True, "--server": "relay"}, output_dir=str(out))
    store = sync.job_store()
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    monkeypatch.setattr(sync, "no_cdm", lambda *args, **kwargs: "Missing local CDM")
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: "remote-1")
    def observe(_):
        (out / "film.mkv").touch()
        return {"status": "completed", "output_files": ["film.mkv"]}
    monkeypatch.setattr(sync.UNSHACKLE, "job", observe)
    job = store.get_job(batch)
    sync.run_direct_child(job, job.children[0])
    assert store.get_job(batch).state == "completed"


def test_direct_display_command_masks_query():
    from unshacklarr.options import command_line
    url = "https://example.test/title?api_key=" + "display-private"
    result = command_line({"service": "RTLP", "title_id": url, "proxy": url})
    assert "display-private" not in result


def test_direct_terminal_release_allows_retry(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    req = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),))
    store = sync.job_store()
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    def paused_then_failed(job, child):
        sync.pause_job(batch, True)
        store.fail_child(batch, child.id, jobs.classify_failure())
    monkeypatch.setattr(sync, "run_direct_child", paused_then_failed)
    sync.start_direct_worker(batch).join(3)
    assert store.get_job(batch).state == "failed"
    assert batch not in sync.paused_jobs
    store.retry_items(batch, ["film"])
    monkeypatch.setattr(sync, "run_direct_child", lambda job, child: store.complete_child(job.id, child.id))
    sync.start_direct_worker(batch).join(3)
    assert store.get_job(batch).state == "completed"


def test_direct_attempt_does_not_hold_audio_cleanup(tmp_path, monkeypatch):
    from unshacklarr import jobs
    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    req = jobs.DirectDownloadRequest("RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),))
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    store.start_child_attempt(batch, "film", "direct-attempt")
    assert sync.retained_audio_folders() == (set(), False)


@pytest.mark.parametrize("restart", [True, False], ids=["crash-between-children", "resume-after-pause"])
def test_direct_remaining_child_waits_for_slot(tmp_path, monkeypatch, restart):
    from types import SimpleNamespace
    from unshacklarr import jobs, web
    sync = load(tmp_path, monkeypatch)
    store = sync.job_store()
    req = jobs.DirectDownloadRequest("RTLP", "movie", tuple(
        jobs.DirectItemRequest(str(i), f"S1E{i}", "Selection") for i in (1, 2)))
    batch = store.admit(req.to_normalized_request(tmp_path)).job_id
    store.start_child_attempt(batch, "1", "first")
    store.complete_child(batch, "1")
    if not restart:
        asyncio.run(web.pause_job(SimpleNamespace(match_info={"batch": batch, "action": "pause"})))
    submitted = []
    waiting = threading.Event()
    original_say = sync.EpisodeRun.say
    def say(run, message):
        original_say(run, message)
        if "Waiting:" in message:
            waiting.set()
    monkeypatch.setattr(sync.EpisodeRun, "say", say)
    monkeypatch.setitem(sync.SETTINGS, "downloads_at_once", 1)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    monkeypatch.setattr(sync.UNSHACKLE, "download", lambda payload: submitted.append(payload["wanted"]) or "second")
    (tmp_path / "episode.mkv").touch()
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda _: {"status": "completed", "output_files": ["episode.mkv"]})
    with sync.download_slot(""):
        if restart:
            assert web.resume_queue() == 1
        else:
            asyncio.run(web.pause_job(SimpleNamespace(match_info={"batch": batch, "action": "resume"})))
        assert waiting.wait(4)
        assert submitted == []
    web.sync_threads[-1].join(4)
    assert submitted == [["S01E02"]]
    assert [c.attempt_history for c in store.get_job(batch).children] == [("first",), ("second",)]
    assert store.get_job(batch).state == "completed"
