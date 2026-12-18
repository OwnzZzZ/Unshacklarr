import asyncio
import importlib
import json
import re
from types import SimpleNamespace

import pytest
import responses
from aiohttp import client_exceptions


def test_unreachable_is_notified_once_after_two_checks_then_back(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sent = []
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda settings, level, title, message: sent.append((level, title)))
    monkeypatch.setattr(web, "sonarr_health", lambda: {"ok": True})
    states = iter([{"ok": False, "error": "x"}] * 3 + [{"ok": True}, {"ok": True}])
    monkeypatch.setattr(web, "unshackle_health", lambda: next(states))

    web.check_health()
    assert sent == []  # one failed check could be a blip
    web.check_health()
    assert sent == [("error", "Unshackle is unreachable")]
    web.check_health()
    web.check_health()
    web.check_health()
    assert sent == [("error", "Unshackle is unreachable"), ("success", "Unshackle is back")]


def test_the_unshackle_test_needs_the_setup_code_before_the_setup(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("SETUP_TOKEN", "code")
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    started = []
    monkeypatch.setattr(web, "check_unshackle", lambda settings: started.append(settings) or 3)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            headers = {"X-Unshackle": "1"}
            body = {"unshackle_mode": "local", "unshackle_command": "/bin/anything"}
            r1 = await client.post("/api/unshackle/test", json=body, headers=headers)
            r2 = await client.post("/api/unshackle/test", json={**body, "setup_code": "code"}, headers=headers)
            return r1.status, r2.status

    assert asyncio.run(go()) == (403, 200)
    assert len(started) == 1  # nothing ran for the request without the code


def test_service_sites_come_from_url_and_help_and_survive_odd_urls(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [
        {"tag": "CRAVE", "url": "https://www.crave.ca", "help": "See https://[broken and https://help.crave.ca/x"},
        {"tag": "EXAMPLE", "url": "https://example.com"},
    ])
    domains = web.service_domains()
    assert domains["crave.ca"] == "CRAVE" and domains["help.crave.ca"] == "CRAVE"
    assert "example.com" not in domains
    assert web.service_for("https://www.crave.ca/fr/series/x", domains) == "CRAVE"


def test_a_lost_password_is_replaced_and_sessions_end(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "series": {1: {"service": "X", "title": "t"}},
                      "auth": {"password": web.hash_password("old-password"), "secret": "s1"}})
    try:
        web.reset_password("short")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    web.reset_password("new-password")
    config = web.read_config()
    assert web.password_ok("new-password", config["auth"]["password"])
    assert not web.password_ok("old-password", config["auth"]["password"])
    assert config["auth"]["secret"] != "s1"  # every session signed with the old secret is over
    assert config["series"] == {1: {"service": "X", "title": "t"}}  # the rest stays


def test_an_episode_file_is_summed_up_from_sonarr_media_info(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    f = {"size": 4093382561, "releaseGroup": "YGG", "quality": {"quality": {"name": "HDTV-1080p"}},
         "mediaInfo": {"audioBitrate": 0, "audioChannels": 2, "audioCodec": "AAC", "audioLanguages": "fre/eng/und",
                       "videoBitrate": 0, "videoCodec": "h264", "videoDynamicRangeType": "", "resolution": "1440x1080",
                       "runTime": "2:03:22", "subtitles": "fre"}}
    s = web.file_summary(f)
    assert (s["height"], s["video"], s["audio"], s["channels"]) == (1080, "H.264", "AAC", 2)
    assert s["audioLanguages"] == ["fr", "en"] and s["subtitles"] == ["fr"]
    assert s["videoBitrate"] is None and s["averageBitrate"] == round(4093382561 * 8 / 7402)  # 2:03:22
    assert web.seconds("43:10") == 2590 and web.seconds("") == 0
    assert [web.resolution_height(w, h) for w, h in [(1920, 960), (1920, 800), (1916, 1036), (1280, 536), (720, 576), (0, 0)]] \
        == [1080, 1080, 1080, 720, 576, None]  # the width says a wide picture's class


def test_maintenance_only_runs_serve_actions_and_jobs_are_checked(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    calls = []
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **kw: calls.append((method, path)) or {"cleared": True})
    monkeypatch.setattr(web.UNSHACKLE, "cancel", lambda job_id: calls.append(("DELETE", job_id)))
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            h = {"X-Unshackle": "1"}
            return [(await client.post(path, headers=h)).status for path in (
                "/api/unshackle/maintenance/clear-temp", "/api/unshackle/maintenance/rm-rf",
                "/api/unshackle/jobs/0f1e2d3c-aaaa-bbbb/cancel", "/api/unshackle/jobs/..%2F..%2Fx/cancel")]

    assert asyncio.run(go()) == [200, 404, 200, 400]
    assert calls == [("POST", "/api/maintenance/clear-temp"), ("DELETE", "0f1e2d3c-aaaa-bbbb")]


def test_clear_cache_empties_one_service_only(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    cache = tmp_path / "Cache"
    for f in ("NF/ESN.json", "NF/MSL/msl.json", "DSNP/tokens.json"):
        (cache / f).parent.mkdir(parents=True, exist_ok=True)
        (cache / f).write_text("x" * 10)
    web.sonarr_sync.SETTINGS["cache_dir"] = str(cache)
    jobs = []
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [{"tag": "NF"}, {"tag": "DSNP"}])
    monkeypatch.setattr(web.UNSHACKLE, "jobs", lambda: jobs)
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            async def post(tag):
                r = await client.post(f"/api/unshackle/cache/{tag}/clear", headers={"X-Unshackle": "1"})
                return r.status, (await r.json() if r.status == 200 else None)
            out = [(await post("XX"))[0]]
            jobs.append({"service": "NF", "status": "downloading"})
            out.append((await post("NF"))[0])
            out.append((cache / "NF" / "ESN.json").exists())
            jobs.clear()
            out.append(await post("NF"))
            return out

    assert asyncio.run(go()) == [404, 409, True, (200, {"freed_bytes": 20})]
    assert list((cache / "NF").iterdir()) == [] and (cache / "DSNP" / "tokens.json").exists()


def test_stats_add_up_the_history(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    now = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
    card = lambda days, service, outcome, secs=60: {"started": (now - timedelta(days=days)).isoformat(),
        "ended": (now - timedelta(days=days) + timedelta(seconds=secs)).isoformat(), "service": service, "outcome": outcome}
    cards = [card(1, "MLT", "downloaded", 100), card(2, "MLT", "failed"), card(3, "ATV", "downloaded", 200),
             card(40, "MLT", "downloaded"), card(1, "ATV", "unavailable"), {"started": now.isoformat(), "ended": None, "service": "ATV", "outcome": "running"}]
    s = web.stats_of(cards, now)
    assert s["month"] == {"downloaded": 2, "failed": 1, "kept": 0, "success": 67, "average": 150}
    mlt = next(v for v in s["services"] if v["service"] == "MLT")
    assert (mlt["downloaded"], mlt["failed"], mlt["success"]) == (2, 1, 67)
    assert len(s["weeks"]) == 8 and sum(w["downloaded"] for w in s["weeks"]) == 3  # the one 40 days ago is 6 weeks back


def test_the_page_script_parses(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    page = (static / "index.html").read_text()
    scripts = re.findall(r'<script src="/js/([\w-]+\.js)"></script>', page)
    assert sorted(scripts) == sorted(f.name for f in (static / "js").glob("*.js"))  # each file loaded, none forgotten
    for name in scripts:
        check = subprocess.run(["node", "--check", str(static / "js" / name)], capture_output=True, text=True)
        assert check.returncode == 0, f"{name}: {check.stderr}"
    whole = tmp_path / "page.js"  # in their order, one scope as the browser runs them: no name declared twice
    whole.write_text("".join((static / "js" / name).read_text() for name in scripts))
    check = subprocess.run(["node", "--check", str(whole)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_season_maps_are_suggested_by_dates_else_by_order(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    ours = [{"season": 34, "air_date": f"2026-09-{d:02}"} for d in (1, 8, 15)] + [{"season": 33, "air_date": "2025-09-02"}]
    dated = [{"season": 29, "number": n, "air_date": f"2026-09-{d:02}"} for n, d in ((1, 2), (2, 9), (3, 15))]
    assert web.suggest_season_map(ours, dated) == {34: 29}  # the dates match, a day off at most
    undated = [{"season": s, "number": 1} for s in (27, 28, 29)]
    assert web.suggest_season_map(ours, undated) == {34: 29, 33: 28}  # the latest seasons, in order
    same = [{"season": s, "number": 1} for s in (33, 34)]
    assert web.suggest_season_map(ours, same) == {}  # numbered alike: nothing to map


def test_a_series_is_failing_after_three_failures_in_a_row(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    card = lambda tvdb, outcome, n, cause="": {"tvdbId": tvdb, "outcome": outcome, "ended": "x", "started": f"2026-09-{n:02}", "cause": cause}
    cards = [card(1, "failed", 9, "401 Unauthorized"), card(1, "failed", 8), card(1, "failed", 7), card(1, "downloaded", 6),
             card(2, "failed", 9), card(2, "failed", 8), card(2, "downloaded", 7),
             card(3, "failed", 9), card(3, "unavailable", 8), card(3, "failed", 7), card(3, "failed", 6)]
    health = web.series_health(cards)  # newest first
    assert health == {1: {"failing": 3, "cause": "401 Unauthorized", "since": "2026-09-07"},
                      3: {"failing": 3, "cause": "", "since": "2026-09-06"}}  # unfinished tries do not break a streak


def test_push_devices_come_and_go(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import push
    p = push.Push(tmp_path)
    assert len(p.public_key()) > 80 and (tmp_path / "vapid.pem").stat().st_mode & 0o077 == 0
    try:
        p.subscribe({"endpoint": "http://evil", "keys": {"p256dh": "x"}})
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    p.subscribe({"endpoint": "https://push.example/a", "keys": {"p256dh": "k", "auth": "a"}}, "iPhone")
    p.subscribe({"endpoint": "https://push.example/b", "keys": {"p256dh": "k", "auth": "a"}})
    sent = []

    def fake_webpush(subscription_info, **kw):
        if subscription_info["endpoint"].endswith("/b"):
            raise push.WebPushException("gone", response=SimpleNamespace(status_code=410))
        sent.append((subscription_info["endpoint"], kw["data"]))

    monkeypatch.setattr(push, "webpush", fake_webpush)
    assert p.send("Downloaded: Show S01E01", "From MLT") == 1
    assert '"title": "Downloaded: Show S01E01"' in sent[0][1]
    assert [s["endpoint"] for s in p.subscriptions()] == ["https://push.example/a"]  # the gone one is dropped



def test_crave_series_from_the_sitemap(monkeypatch):
    from types import SimpleNamespace
    from unshacklarr import web
    pages = {
        "https://www.crave.ca/sitemap.xml": "<loc>https://www.crave.ca/crave-content-sitemap-1.xml</loc><loc>https://www.crave.ca/crave-media-sitemap-1.xml</loc>",
        "https://www.crave.ca/crave-media-sitemap-1.xml": "<loc>https://www.crave.ca/en/series/the-rainmaker-58525</loc><loc>https://www.crave.ca/en/movie/weapons-58903</loc>",
    }
    monkeypatch.setattr(web, "crave_ids", {})
    monkeypatch.setattr(web.requests, "get", lambda url, **kw: SimpleNamespace(text=pages[url], raise_for_status=lambda: None))
    assert web.crave_series("https://www.crave.ca/fr/play/the-rainmaker/episode-1-s1e1-3162951") == "https://www.crave.ca/fr/series/the-rainmaker-58525"
    assert web.crave_series("https://www.crave.ca/en/play/weapons/weapons-1") is None  # a movie, not a series


def test_a_saved_key_never_follows_a_new_url(tmp_path, monkeypatch):
    import pytest
    from unshacklarr import web
    saved = {**web.sonarr_sync.SETTINGS_DEFAULTS, "sonarr_url": "http://sonarr:8989", "sonarr_api_key": "k"}
    cleared = web.check_settings({"sonarr_url": ""}, saved)
    assert cleared["sonarr_api_key"] == "k"  # clearing the URL keeps the key…
    with pytest.raises(web.web.HTTPBadRequest):  # …but it goes to no new address unless typed again
        web.check_settings({"sonarr_url": "http://evil:1"}, cleared)
    assert web.check_settings({"sonarr_url": "http://evil:1", "sonarr_api_key": "new"}, cleared)["sonarr_api_key"] == "new"
    monkeypatch.setattr(web, "SERIES_FILE", tmp_path / "config.yaml")
    monkeypatch.setattr(web.sonarr_sync, "apply_settings", lambda s: None)
    web.write_config({"settings": {}})
    assert (tmp_path / "config.yaml").stat().st_mode & 0o077 == 0


def test_clearing_the_history_spares_running_downloads(tmp_path, monkeypatch):
    import json
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    for rid, outcome, ended in (("a", "failed", 1), ("b", "downloaded", 1), ("c", "failed", 1), ("d", "running", None)):
        (tmp_path / f"{rid}.json").write_text(json.dumps({"id": rid, "outcome": outcome, "ended": ended}))
        (tmp_path / f"{rid}.log").write_text("x")
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {"c"})  # still finishing
    assert web.forget_runs(lambda c: c.get("outcome") != "failed") == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.json", "b.log", "c.json", "c.log", "d.json", "d.log"]
    assert web.forget_runs(lambda c: False) == 1  # b; c is active, d has not ended


def test_one_version_everywhere():
    import re
    from pathlib import Path
    import unshacklarr
    root = Path(__file__).resolve().parent.parent
    project = re.search(r'^version = "([^"]+)"', (root / "pyproject.toml").read_text(), re.M).group(1)
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}$", (root / "CHANGELOG.md").read_text(), re.M)
    badge = re.search(r"badge/version-(\d+\.\d+\.\d+)-", (root / "README.md").read_text()).group(1)
    assert unshacklarr.__version__ == project == released[0] == badge  # pyproject, the package, the changelog and the README agree


def test_remote_and_server_reach_serve_as_its_parameters():
    from unshacklarr import options
    params = options.to_params({"--remote": True, "--server": "community", "--require-audio": "fr,en"}, options.dl_specs())
    assert params == {"remote": True, "server": "community", "require_audio": ["fr", "en"]}


def test_a_service_offers_the_options_its_remote_servers_declare(monkeypatch):
    from unshacklarr import web
    local = {"tag": "NF", "cli_params": [{"name": "profile", "kind": "option", "opts": ["-p", "--profile"]}]}
    remote = [{"name": "community", "services": [{"tag": "NF", "cli_params": [
        {"name": "profile", "kind": "option", "opts": ["--profile"]},
        {"name": "server_identity", "kind": "option", "opts": ["--server-identity"], "is_flag": True, "help": "Use the server's device."}]}]}]
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [local])
    monkeypatch.setattr(web.UNSHACKLE, "remote_services", lambda: remote)
    specs = web.specs_of("NF")
    assert [s["flag"] for s in specs] == ["--profile", "--server-identity"]  # the local one kept, the remote one added
    assert specs[1]["remote"] == "community" and specs[1]["help"].startswith("On community (--remote).")
    assert web.check_options({"--server-identity": True}, web.known_services()["NF"], "NF") == {"--server-identity": True}


def test_unshackle_yaml_is_checked_kept_and_saved_with_its_permissions(tmp_path, monkeypatch):
    import os
    import stat
    from unshacklarr import web
    assert "line 2" in web.yaml_problem("a: 1\n  b: [\n")
    assert web.yaml_problem("- a\n- b\n").startswith("unshackle.yaml must hold settings")
    assert web.yaml_problem("") is None and web.yaml_problem("cdm:\n  default: x\n") is None
    monkeypatch.setattr(web, "CONFIG_HISTORY", tmp_path / "history")
    conf = tmp_path / "unshackle.yaml"
    conf.write_text("serve:\n  api_secret: a\n")
    os.chmod(conf, 0o664)
    text = conf.read_text()
    for i in range(12):
        new = f"serve:\n  api_secret: a\ntag: T{i}\n"
        answer = web.save_unshackle_yaml(conf, text, new)
        text = new
    assert conf.read_text().endswith("tag: T11\n") and stat.S_IMODE(conf.stat().st_mode) == 0o664  # its own permissions
    assert len(answer["versions"]) == 10 and answer["restart"] is False  # ten kept; serve untouched
    kept = tmp_path / "history" / f"{answer['versions'][0]['id']}.yaml"
    assert kept.read_text().endswith("tag: T10\n") and stat.S_IMODE(kept.stat().st_mode) == 0o600  # a secret: owner only
    assert web.save_unshackle_yaml(conf, text, "serve:\n  api_secret: b\n")["restart"] is True


def test_the_yaml_editor_files_are_served_and_know_unshackle_keys():
    import json
    from pathlib import Path
    from unshacklarr import web
    static = Path(web.__file__).parent / "static"
    assert {"/codemirror.js", "/unshackle-keys.json"} <= set(web.STATIC)
    assert (static / "codemirror.js").read_text().startswith("/* CodeMirror 6")
    keys = json.loads((static / "unshackle-keys.json").read_text())
    assert "network" in keys and "browser" in keys["network"]["keys"] and keys["cdm"]["info"]


def test_a_service_is_named_as_people_know_it():
    from unshacklarr.web import service_name
    name = lambda tag, help_="", url="": service_name({"tag": tag, "help": help_, "url": url})
    assert name("RMCP", "Service code for RMC+ (https://www.rmcplus.fr)") == "RMC+"
    assert name("DSNP", "Service code for Disney+ Streaming Service (https://disneyplus.com).") == "Disney+"
    assert name("MAX", "Service code for MAX's streaming service (https://max.com).") == "MAX"
    assert name("NF", "Service for https://netflix.com", "https://netflix.com") == "netflix.com"  # no name: its site
    assert name("DSCP", "", "https://discoveryplus.com") == "discoveryplus.com"
    assert name("EXAMPLE") == "EXAMPLE"


def test_a_service_list_is_kept_12_hours_for_the_series_as_it_is(tmp_path, monkeypatch):
    import asyncio
    import json
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    show = {"service": "RMCP", "title": "https://rmc/x"}
    monkeypatch.setattr(web, "read_config", lambda: {"series": {84095: show}})
    web.keep_service_list(84095, show, {"available": {"2701": {"service": "S26E11"}}, "titles": []})

    class Request:
        match_info = {"tvdb": "84095"}
    kept = lambda: json.loads(asyncio.run(web.service_list(Request())).text)
    assert kept()["available"] == {"2701": {"service": "S26E11"}}
    show["title"] = "https://rmc/y"  # another URL: another list
    assert kept() is None
    show["title"] = "https://rmc/x"
    lists = json.loads(web.SERVICE_LISTS.read_text())
    lists["84095"]["checked"] = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
    web.SERVICE_LISTS.write_text(json.dumps(lists))
    assert kept() is None  # too old


def test_a_services_episodes_are_found_in_sonarr_by_their_title():
    from unshacklarr.web import match_by_title
    # Faites entrer l'accusé: RMC+ numbers on its own, TMDB has the French titles and dates, Sonarr the dates.
    service = [{"season": 26, "number": 11, "name": "Les démembreuses de Rouen"},
               {"season": 26, "number": 6, "name": "Éric Galo, le double meutre de la rue Gamot"},  # RMC+'s typo
               {"season": 26, "number": 12, "part": 1, "name": "Le tueur (1/2)"}, {"season": 26, "number": 12, "part": 2, "name": "Le tueur (2/2)"},
               {"season": 26, "number": 7, "name": "Les disparus de Mirepoix"},
               {"season": 26, "number": 9, "name": "Episode 9"}]
    tmdb = [{"name": "Les démembreuses de Rouen", "air_date": "2026-09-20"},
            {"name": "Eric Galo, le double meurtre de la rue Gamot", "air_date": "2026-09-27"},
            {"name": "Le tueur", "air_date": "2026-10-04"},
            {"name": "Les disparus de Mirepoix", "air_date": "2026-03-08"},
            {"name": "Épisode 9", "air_date": "2026-05-24"}]
    sonarr = [{"id": 2701, "airDate": "2026-09-20"}, {"id": 2702, "airDate": "2026-09-27"}, {"id": 2703, "airDate": "2026-10-04"},
              {"id": 2606, "airDate": "2026-03-08"}, {"id": 2607, "airDate": "2026-03-08"}, {"id": 2609, "airDate": "2026-05-24"}]
    found = match_by_title(service, sonarr, tmdb)
    assert found["S26E11"]["episodeId"] == 2701
    assert found["S26E06"]["episodeId"] == 2702  # accents and a typo don't matter
    assert found["S26E12"] == {"episodeId": 2703, "name": "Le tueur"}  # its two parts, taken whole
    assert "S26E07" not in found  # two Sonarr episodes that day: none is picked
    assert "S26E09" not in found  # "Episode 9" names nothing


def test_a_country_title_finds_its_episode_and_a_number_saying_another_finds_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # J'irai dormir chez vous: RMC+ has 17 seasons of its own, TVDB 3 here; the titles are countries
    service = [{"type": "episode", "season": 1, "number": 1, "name": "Japon"}, {"type": "episode", "season": 1, "number": 3, "name": "France"},
               {"type": "episode", "season": 2, "number": 1, "name": "Ghana"}, {"type": "episode", "season": 2, "number": 2, "name": "Chili"},
               {"type": "episode", "season": 3, "number": 1, "name": "Pérou"}, {"type": "episode", "season": 17, "number": 2, "name": "Mali"},
               {"type": "episode", "season": 3, "number": 2, "name": "Episode 2"}]
    sonarr = [{"id": 11, "seasonNumber": 1, "episodeNumber": 1, "title": "Japon"}, {"id": 13, "seasonNumber": 1, "episodeNumber": 3, "title": "Mali"},
              {"id": 21, "seasonNumber": 2, "episodeNumber": 1, "title": "Ghana"}, {"id": 22, "seasonNumber": 2, "episodeNumber": 2, "title": "Chili"},
              {"id": 31, "seasonNumber": 3, "episodeNumber": 1, "title": "Pérou"}, {"id": 32, "seasonNumber": 3, "episodeNumber": 2, "title": "TBA"},
              {"id": 99, "seasonNumber": 1, "episodeNumber": 9, "title": "France"}, {"id": 98, "seasonNumber": 2, "episodeNumber": 9, "title": "France"}]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "RMCP", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    found = web.probe_series({"service": "RMCP", "title": "x"}, 1)["available"]
    assert found[13] == {"service": "S17E02", "name": "Mali", "match": "title", "same": True}  # same title, whatever the number
    assert found[11]["service"] == "S01E01"  # "Japon" both sides
    assert found[32]["service"] == "S03E02"  # no title to say otherwise: its number
    assert not ({99, 98} & set(found))  # "France" names two of Sonarr's: none is picked
    assert web.same_title("mali", "mali") and not web.same_title("mali", "malibu")  # a short title only when the same


def test_the_schedule_knows_each_episodes_latest_download(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    for id_ in ("20260927-100000-1-S01E02", "20260928-100000-1-S01E02", "20260928-110000-1-S01E03"):
        (web.sonarr_sync.RUNS_DIR / f"{id_}.json").write_text(json.dumps(
            {"id": id_, "tvdbId": 1, "sxxeyy": id_[-6:], "ended": "2026-09-28T10:01:00+00:00", "outcome": "downloaded"}))
    assert web.latest_runs() == {(1, "S01E02"): "20260928-100000-1-S01E02", (1, "S01E03"): "20260928-110000-1-S01E03"}


def test_a_service_naming_episodes_in_another_language_is_matched_through_tmdb(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # Futurama: Disney+ France names it in French and has seasons of its own after S11; Sonarr names it in English
    service = [{"type": "episode", "season": 2, "number": n, "name": name} for n, name in
               [(1, "Titanic 2"), (2, "L'Université martienne"), (3, "Omicron Persei 8 attaque"), (4, "Buvez du Slurm")]]
    service += [{"type": "episode", "season": 11, "number": 1, "name": "Le Seul Amigo"}]
    sonarr = [{"id": 200 + n, "seasonNumber": 2, "episodeNumber": n, "title": t, "airDate": f"1999-10-0{n}"} for n, t in
              [(1, "A Flight to Remember"), (2, "Mars University"), (3, "When Aliens Attack"), (4, "Fry & the Slurm Factory")]]
    sonarr += [{"id": 801, "seasonNumber": 8, "episodeNumber": 1, "title": "The One Amigo", "airDate": "2023-07-24"}]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "DSNP", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {"tmdbId": 615})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    show = {"service": "DSNP", "title": "x", "season_offset": 3, "season_offset_from": 8}
    found = web.probe_series(show, 1)["available"]
    assert {found[i]["service"] for i in (201, 202, 203, 204)} == {"S02E01", "S02E02", "S02E03", "S02E04"}  # titles never meet: numbers
    assert found[801]["service"] == "S11E01"  # the season offset, from S08 on
    tmdb = [{"names": [en, fr], "air_date": f"1999-10-0{n}"} for n, en, fr in
            [(1, "A Flight to Remember", "Titanic 2"), (2, "Mars University", "L'Université martienne"),
             (3, "When Aliens Attack", "Omicron Persei 8 attaque"), (4, "Fry & the Slurm Factory", "Buvez du Slurm")]]
    monkeypatch.setattr(web, "tmdb_key", lambda: "key")
    monkeypatch.setattr(web, "tmdb_episodes", lambda tmdb_id: tmdb)
    found = web.probe_series(show, 1)["available"]
    assert found[202] == {"service": "S02E02", "name": "L'Université martienne", "match": "title", "same": True}  # its French name on TMDB
    swapped = [{**t, "number": 5 - t["number"]} if t["season"] == 2 else t for t in service]  # the service's order reversed
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": swapped, "services": [{"tag": "DSNP", "cli_params": []}]})
    found = web.probe_series(show, 1)["available"]
    assert found[202]["service"] == "S02E03" and found[204]["service"] == "S02E01"  # the title wins over the number


def test_two_episodes_aired_the_same_day_keep_their_number_and_their_titles(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # Futurama S11E01 and E02 came out together; Disney+ France has them as S14E01 and E02, in French
    pairs = [(1, "Beef", "Embrouille et barbaque"), (2, "Catfish Hunter", "Arnaque-moi si tu peux"),
             (3, "Our Flag Means Medical Coverage", "Pirates des Galaxies"), (4, "Lords of the Ring", "Les Seigneurs de l'anneau")]
    service = [{"type": "episode", "season": 14, "number": n, "name": fr} for n, _, fr in pairs]
    sonarr = [{"id": 1100 + n, "seasonNumber": 11, "episodeNumber": n, "title": en, "airDate": "2026-08-03" if n < 3 else f"2026-08-1{n}"}
              for n, en, _ in pairs]
    tmdb = [{"names": [en, fr], "air_date": e["airDate"], "season": 11, "number": n} for (n, en, fr), e in zip(pairs, sonarr)]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "DSNP", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {"tmdbId": 615})
    monkeypatch.setattr(web, "tmdb_key", lambda: "key")
    monkeypatch.setattr(web, "tmdb_episodes", lambda tmdb_id: tmdb)
    found = web.probe_series({"service": "DSNP", "title": "x", "season_offset": 3, "season_offset_from": 8}, 1)["available"]
    assert [found[1100 + n]["service"] for n in (1, 2, 3, 4)] == ["S14E01", "S14E02", "S14E03", "S14E04"]
    assert found[1101]["name"] == "Embrouille et barbaque"  # TMDB's number told the two apart


def test_the_menu_counts_the_downloads_going_on(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {"a", "b"})
    monkeypatch.setattr(web.sonarr_sync, "waiting", {7: {}})
    r = asyncio.run(web.busy(None))
    assert json.loads(r.body) == {"running": 2, "queued": 1, "sign_in": None}


def test_a_broadcast_schedule_is_checked_on_save(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    plan = web.check_broadcast({"from": "s01e02", "start": "2026-09-30", "time": "20:39", "every": "weekly", "days": [],
                                "per_evening": "1", "evenings": {"2026-10-07": "2"}}, "Cat's Eyes")
    assert plan == {"from": "S01E02", "start": "2026-09-30", "time": "20:39", "every": "weekly", "days": [2],  # its start day
                    "per_evening": 1, "evenings": {"2026-10-07": 2}}
    assert web.check_broadcast({"start": "2026-09-30", "time": "20:39", "gap": "43"}, "x")["gap"] == 43
    for bad in ({"start": "", "time": "20:39"}, {"start": "2026-09-30", "time": "8pm"}, {"start": "2026-09-30", "time": "20:39", "per_evening": 12},
                {"start": "2026-09-30", "time": "20:39", "gap": 700}, {"start": "2026-09-30", "time": "20:39", "gap": "soon"}):
        try:
            web.check_broadcast(bad, "x")
            raise AssertionError(bad)
        except web.web.HTTPBadRequest:
            pass


def test_a_tmdb_error_never_shows_its_url(tmp_path, monkeypatch):
    import requests
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    response = requests.Response()
    response.status_code, response.url = 404, "https://api.themoviedb.org/3/tv/1?api_key=SECRET"
    error = requests.HTTPError("404 Client Error: Not Found for url: https://api.themoviedb.org/3/tv/1?api_key=SECRET", response=response)
    assert "SECRET" not in web.tmdb_error(error) and "no series" in web.tmdb_error(error)
    assert "SECRET" not in web.tmdb_error(requests.ConnectionError("https://api.themoviedb.org/?api_key=SECRET"))



def test_tvdbs_own_titles_in_your_language_match_a_service_that_numbers_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # Les Rencontres du Papotin: Molotov numbers nothing, Sonarr's titles are all "TBA", TVDB's website names the guests
    service = [{"type": "episode", "season": 0, "number": n, "name": name} for n, name in
               [(1, "E1 Kad Merad"), (2, "Orelsan"), (3, "E6 Franck Dubosc"), (4, "Omar Sy")]]
    sonarr = [{"id": i, "seasonNumber": s, "episodeNumber": e, "title": "TBA", "airDate": f"2025-0{e}-01"}
              for i, (s, e) in enumerate([(4, 4), (4, 6), (5, 1), (3, 6)], start=10)]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "MLT", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {"tvdbId": 425943})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {"S04E04": "Orelsan", "S04E06": "Frank Dubosc", "S05E01": "Kad Mérad", "S03E06": "Omar Sy"})
    probe = web.probe_series({"service": "MLT", "title": "x"}, 1)
    assert {i: a["service"] for i, a in probe["available"].items()} == {10: "S00E02", 11: "S00E03", 12: "S00E01", 13: "S00E04"}
    assert probe["local_titles"][10] == "Orelsan"
    assert web.usable_title("E2025 Catherine Deneuve") == "catherine deneuve" and web.usable_title("Episode 3") == ""
    # Ranma 1/2's S03E01 on TMDB before its translations: no title "de" to contradict Netflix's
    assert web.usable_title("修行DEディナー") == "" and web.usable_title("Ранма") == ""
    assert web.usable_title("TBC") == "" and web.usable_title("TBA") == ""
    assert web.usable_title("PAGE 14 Donjon") == "donjon" and web.same_title(web.usable_title("PAGE 14 Donjon"), web.usable_title("Donjon"))  # Black Clover
    assert web.usable_title("Chapitre 3 La fuite") == "la fuite" and web.usable_title("Page 7") == "page 7"  # nothing after it: kept  # Cat's Eyes S02E08: "TBC" until its title comes
    assert web.usable_title("Été à Tokyo") == "ete a tokyo" and web.usable_title("Ranma ½") != ""


def test_a_series_network_says_its_country(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    answer = {"networks": [{"name": "M6", "logo_path": "/m6.png", "origin_country": "FR"}], "watch/providers": {"results": {}}}
    monkeypatch.setattr(web.requests, "get", lambda *a, **k: type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: answer})())
    found = web.tmdb_network(1)
    assert (found["name"], found["network_country"], found["providers"]) == ("M6", "FR", {})


def test_the_api_key_opens_api_v1_only_and_its_answers_keep_their_shape(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"},
                      "series": {123: {"service": "M6", "title": "t"}}})
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, replace=False: started.append((ids, replace)))
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: [{"id": 7}] if path == "series" else
                        [{"id": 70, "seasonNumber": 1, "episodeNumber": 2}, {"id": 71, "seasonNumber": 1, "episodeNumber": 3}])
    web.sonarr_sync.inbox_add("error", "Not imported: X S01E02", "disk full")

    async def go():
        async with TestClient(TestServer(web.app)) as browser, TestClient(TestServer(web.app)) as script:
            page = {"X-Unshackle": "1"}
            assert (await script.get("/api/v1/status")).status == 401
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            assert (await browser.post("/api/api-key/new", json={"password": "wrong-one"}, headers=page)).status == 403
            key = (await (await browser.post("/api/api-key/new", json={"password": "password1"}, headers=page)).json())["key"]
            assert key not in (tmp_path / "config.yaml").read_text()  # only its hash is kept
            assert (await (await browser.get("/api/session")).json())["api_key"]["set"]
            api = {"X-Api-Key": key}
            assert (await script.get("/api/v1/status", headers={"X-Api-Key": "wrong"})).status == 401
            assert (await script.get("/api/state", headers=api)).status == 401  # the rest stays behind the login
            assert (await script.post("/api/api-key/new", headers=api)).status == 401
            status = await (await script.get("/api/v1/status", headers=api)).json()
            assert set(status) == {"version", "sonarr", "unshackle", "sync", "downloads", "unread"} and status["unread"] >= 1
            notes = await (await script.get("/api/v1/notifications?limit=5", headers=api)).json()
            note = next(i for i in notes["items"] if i["title"] == "Not imported: X S01E02")  # the health checks add theirs
            assert set(note) == {"id", "at", "level", "title", "message", "unread"} and note["unread"] is True
            assert (await script.get("/api/v1/notifications?limit=0", headers=api)).status == 400
            assert (await script.get("/api/v1/notifications?limit=²", headers=api)).status == 400
            assert (await script.post("/api/v1/downloads", json=[1], headers=api)).status == 400
            assert (await script.post("/api/v1/downloads", json={"episodeIds": [True]}, headers=api)).status == 400
            assert (await script.post("/api/v1/downloads", json={"tvdbId": 999, "episodes": ["S01E01"]}, headers=api)).status == 404
            r = await script.post("/api/v1/downloads", json={"tvdbId": 123, "episodes": ["s1e3", "S01E02"]}, headers=api)  # no X-Unshackle needed
            assert (r.status, await r.json()) == (200, {"queued": 2}) and started == [([71, 70], False)]
            assert (await script.post("/api/v1/downloads", json={"tvdbId": 123, "episodes": ["S02E01"]}, headers=api)).status == 404
            assert await (await script.get("/api/v1/downloads", headers=api)).json() == []
            await browser.post("/api/password", json={"current": "password1", "new": "password2"}, headers=page)
            assert (await script.get("/api/v1/status", headers=api)).status == 200  # a new password keeps the key
            await browser.post("/api/api-key/delete", headers=page)
            assert (await script.get("/api/v1/status", headers=api)).status == 401

    asyncio.run(go())
    card = {"id": "waiting-70", "series": "X", "tvdbId": 123, "sxxeyy": "S01E02", "service": "M6", "waiting": True,
            "started": "t", "ended": None, "outcome": "running", "episodeId": 70, "step": "queued"}
    assert web.v1_download(card) == {"id": "waiting-70", "series": "X", "tvdbId": 123, "episode": "S01E02", "episodeId": 70,
                                     "service": "M6", "state": "queued", "step": None, "question": None,
                                     "started": "t", "ended": None, "error": None}


def test_an_episode_table_is_kept_as_the_sync_looks_it_up(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    numbering = web.check_numbering({"episode_map": {"s1e6": "S2E5.2"}}, "x")
    assert numbering["episode_map"] == {"S01E06": "S02E05.2"}
    assert web.sonarr_sync.service_episode(numbering, 1, 6) == "S02E05.2"


def test_wrong_passwords_sent_all_at_once_are_all_counted(tmp_path, monkeypatch):
    import asyncio
    import time
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    checked = []
    monkeypatch.setattr(web, "password_ok", lambda pw, stored: checked.append(pw) or time.sleep(0.05) or False)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            tries = [client.post("/api/login", json={"password": f"guess{i}"}, headers={"X-Unshackle": "1"}) for i in range(20)]
            return sorted(r.status for r in await asyncio.gather(*tries))

    statuses = asyncio.run(go())
    assert statuses.count(401) == 5 and statuses.count(429) == 15 and len(checked) == 5  # not one scrypt more than the limit


def test_notification_tokens_and_proxy_passwords_never_reach_the_browser(tmp_path, monkeypatch):
    import copy
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    hook = "https://discord.com/api/webhooks/123/SECRETTOKEN"
    web.write_config({**web.read_config(), "defaults": {"--proxy": "http://user:pw123@proxy:8080"},
                      "series": {1: {"service": "X", "title": "t", "options": {"--proxy": "http://u:pw456@p:1"},
                                     "sonarrs": {"4k": {"options": {"--proxy": "http://u:pw789@p:2"}}}}},
                      "notifications": {"targets": [{"url": hook, "levels": ["error"]}, {"url": "tgram://BOTTOKEN/42", "levels": ["error"]}]}})
    shown = web.public_config(web.read_config())
    text = json.dumps(shown)
    assert not any(secret in text for secret in ("SECRETTOKEN", "BOTTOKEN", "pw123", "pw456", "pw789"))  # per Sonarr too
    assert shown["notifications"]["targets"][0]["url"].startswith("https://discord.com/api/webhooks/")  # the page still knows the app
    back = copy.deepcopy(shown)
    web.real_config(back, web.read_config())  # the page sends what it got: the real values come back
    assert [t["url"] for t in back["notifications"]["targets"]] == [hook, "tgram://BOTTOKEN/42"]
    assert back["defaults"]["--proxy"] == "http://user:pw123@proxy:8080" and back["series"][1]["options"]["--proxy"] == "http://u:pw456@p:1"
    assert back["series"][1]["sonarrs"]["4k"]["options"]["--proxy"] == "http://u:pw789@p:2"
    try:
        web.real_url("tgram://•••#0000000000", [hook])
        raise AssertionError("an unknown masked address was accepted")
    except web.web.HTTPBadRequest:
        pass


def test_a_new_password_or_logging_out_others_forgets_every_push_device(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    plant = lambda: web.sonarr_sync.PUSH.subscribe({"endpoint": "https://push.example/hidden", "keys": {"p256dh": "k", "auth": "a"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)
            plant()
            await client.post("/api/logout-others", headers=page)
            after_logout = len(web.sonarr_sync.PUSH.subscriptions())
            plant()
            await client.post("/api/password", json={"current": "password1", "new": "password2"}, headers=page)
            return after_logout, len(web.sonarr_sync.PUSH.subscriptions())

    assert asyncio.run(go()) == (0, 0)


def test_every_answer_refuses_frames_and_the_api_replaces_only_when_asked(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append((ids, kw)))

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page, denied = await client.get("/"), await client.get("/api/state")
            await client.post("/api/login", json={"password": "password1"}, headers={"X-Unshackle": "1"})
            key = (await (await client.post("/api/api-key/new", json={"password": "password1"}, headers={"X-Unshackle": "1"})).json())["key"]
            api = {"X-Api-Key": key}
            r1 = await client.post("/api/v1/downloads", json={"episodeIds": [5], "replace": True}, headers=api)
            r2 = await client.post("/api/v1/downloads", json={"episodeIds": list(range(1, 102))}, headers=api)
            await client.post("/api/v1/downloads", json={"episodeIds": [6]}, headers=api)
            return page.headers, denied.headers, r1.status, r2.status

    page, denied, ok, too_many = asyncio.run(go())
    for headers in (page, denied):
        assert headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
    assert ok == 200 and started == [([5], {"replace": True}), ([6], {})]  # Replace anyway only when asked
    assert too_many == 400


def test_the_api_takes_a_download_s_own_proxy_and_refuses_a_malformed_one(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append((ids, kw)))

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            await client.post("/api/login", json={"password": "password1"}, headers={"X-Unshackle": "1"})
            key = (await (await client.post("/api/api-key/new", json={"password": "password1"}, headers={"X-Unshackle": "1"})).json())["key"]
            api = {"X-Api-Key": key}
            ok = (await client.post("/api/v1/downloads", json={"episodeIds": [5], "proxy": "nordvpn:fr"}, headers=api)).status
            region = (await client.post("/api/v1/downloads", json={"episodeIds": [6], "proxy": "protonvpn:us:ny"}, headers=api)).status
            bad = [(await client.post("/api/v1/downloads", json={"episodeIds": [7], "proxy": p}, headers=api)).status
                   for p in ("fr", "http://u:p@host:8080", "nordvpn:", 3, "nord vpn:fr", "x:" + "a" * 60)]
            await client.post("/api/v1/downloads", json={"episodeIds": [8], "proxy": ""}, headers=api)
            return ok, region, bad

    ok, region, bad = asyncio.run(go())
    assert ok == region == 200 and bad == [400] * 6
    assert started == [([5], {"proxy": "nordvpn:fr"}), ([6], {"proxy": "protonvpn:us:ny"}), ([8], {})]  # empty: the series' own
    assert all(web.PROXY_OVERRIDE.fullmatch(p) for p in ("nordvpn:fr@187.14.108.15", "nordvpn:ca@-datacamp"))  # a network or IP


def test_the_api_takes_a_download_s_own_codec_and_height_and_refuses_others(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append((ids, kw)))

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            await client.post("/api/login", json={"password": "password1"}, headers={"X-Unshackle": "1"})
            key = (await (await client.post("/api/api-key/new", json={"password": "password1"}, headers={"X-Unshackle": "1"})).json())["key"]
            api = {"X-Api-Key": key}
            ok = [(await client.post("/api/v1/downloads", json={"episodeIds": [5], **b}, headers=api)).status
                  for b in ({"vcodec": "H.264", "quality": 1080}, {"vcodec": "hevc"}, {"quality": 2160}, {"vcodec": "", "quality": None})]
            bad = [(await client.post("/api/v1/downloads", json={"episodeIds": [7], **b}, headers=api)).status
                   for b in ({"vcodec": "AV1"}, {"vcodec": 264}, {"quality": "1080"}, {"quality": 1080.0}, {"quality": 360},
                             {"quality": 8000}, {"quality": True})]
            return ok, bad

    ok, bad = asyncio.run(go())
    assert ok == [200] * 4 and bad == [400] * 7
    assert [kw for _, kw in started] == [{"video": {"vcodec": "AVC", "quality": 1080}}, {"video": {"vcodec": "HEVC"}},
                                        {"video": {"quality": 2160}}, {}]


def test_paths_must_be_full_an_environment_key_never_follows_a_new_url_and_the_example_key_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "envkey")
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    refused = lambda body: _raises(lambda: web.check_settings(body, {}))
    assert refused({"downloads": "downloads/../etc"}) and refused({"cookies_dir": "relative/cookies"})
    assert not refused({"downloads": "/srv/downloads", "sonarr_downloads": "D:\\\\Downloads", "unshackle_command": "unshackle"})
    assert refused({"sonarr_url": "http://evil.example"})  # the key from the environment belongs to http://sonarr:8989
    assert not refused({"sonarr_url": "http://sonarr:8989"})
    from unshacklarr.backend import Unshackle, UnshackleError
    u = Unshackle(tmp_path)
    u.configure({"unshackle_mode": "remote", "unshackle_url": "http://unshackle:8786", "unshackle_api_key": "change-me-to-a-long-random-string"})
    assert _raises(u.endpoint, UnshackleError)


def _raises(call, kind=Exception) -> bool:
    try:
        call()
    except kind:
        return True
    return False


def test_a_fresh_install_shows_its_addresses_and_folders_only_with_the_setup_code(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("SETUP_TOKEN", "code")
    monkeypatch.setenv("SONARR_URL", "http://sonarr.lan:8989")
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            session = await (await client.get("/api/session")).json()
            wrong = await client.post("/api/setup/found", json={"setup_code": "nope"}, headers=page)
            right = await client.post("/api/setup/found", json={"setup_code": "code"}, headers=page)
            return session, wrong.status, await right.json()

    session, wrong, found = asyncio.run(go())
    assert "sonarr.lan" not in json.dumps(session) and wrong == 403
    assert found["sonarr_url"] == "http://sonarr.lan:8989"


def test_a_session_cookie_copied_before_logging_out_is_refused_after(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            await client.post("/api/login", json={"password": "password1"}, headers={"X-Unshackle": "1"})
            copied = client.session.cookie_jar.filter_cookies(client.make_url("/"))[web.SESSION_COOKIE].value
            await client.post("/api/logout", headers={"X-Unshackle": "1"})
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: copied})
            return (await (await client.get("/api/session")).json())["logged_in"]

    assert asyncio.run(go()) is False


def test_a_refused_notification_address_is_not_echoed_whole(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    try:
        web.check_urls(["tgram://NOTAVALIDTOKEN/42"])
        raise AssertionError("accepted")
    except web.web.HTTPBadRequest as e:
        assert "NOTAVALIDTOKEN" not in e.text and "tgram://" in e.text
    assert web.check_urls(["tgram://saved-before/1"], saved=["tgram://saved-before/1"]) == ["tgram://saved-before/1"]  # not checked again


def test_a_retry_asks_the_service_what_its_attempt_asked(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    by_title = {"episode_map": {"S02E01": "S01E07"}}  # found by its title on the page, for that download only
    for run_id, episode, numbering in (("20261003-093229-000001-442345-S02E01", 70, by_title),
                                       ("20261003-093000-000001-442345-S02E02", 71, None)):
        card = {"id": run_id, "episodeId": episode, "tvdbId": 442345, "sxxeyy": run_id[-6:], "outcome": "failed",
                "started": "2026-10-03T09:32:29+00:00", "ended": "2026-10-03T09:33:00+00:00"}
        if numbering:
            card["numbering"] = numbering
        (web.sonarr_sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps(card))
    asked = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: asked.append((ids, kw.get("numbering"))))
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")

    async def go():
        async with TestClient(TestServer(web.app)) as browser:
            page = {"X-Unshackle": "1"}
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            for ids in ([70], [71]):
                assert (await browser.post("/api/download", json={"episodeIds": ids, "retry": True}, headers=page)).status == 200
            # a download asked anew, not a retry, uses the series' numbering
            assert (await browser.post("/api/download", json={"episodeIds": [70]}, headers=page)).status == 200

    asyncio.run(go())
    assert asked == [([70], by_title), ([71], None), ([70], None)]


def test_a_retry_with_options_downloads_with_them_this_once(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    asked = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: asked.append(kw.get("extra")))
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "known_services", lambda: None)
    monkeypatch.setattr(web.options, "dl_specs", lambda: [{"flag": "--quality", "kind": "text"}, {"flag": "--no-proxy", "kind": "flag"}])

    async def go():
        async with TestClient(TestServer(web.app)) as browser:
            page = {"X-Unshackle": "1"}
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            ok = await browser.post("/api/download", headers=page, json={"episodeIds": [70], "retry": True, "service": "DSNP",
                                                                     "options": {"--quality": "720"}, "service_options": {"-B": True}})
            assert ok.status == 200
            bad = await browser.post("/api/download", headers=page, json={"episodeIds": [70], "retry": True, "options": {"--nope": True}})
            assert bad.status == 400
            assert (await browser.post("/api/download", json={"episodeIds": [70], "retry": True}, headers=page)).status == 200

    asyncio.run(go())
    assert asked == [{"options": {"--quality": "720"}, "service_options": {"-B": True}}, None]
    show = {"service": "DSNP", "options": {"--quality": "1080", "--no-proxy": True}}
    assert web.sonarr_sync.with_options(show, {"options": {"--quality": "720", "--no-proxy": False}})["options"] == {"--quality": "720", "--no-proxy": False}


def test_a_newer_release_is_told_and_github_out_of_reach_keeps_the_last_answer(tmp_path, monkeypatch):
    import requests
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web, "__version__", "1.9.0")
    assert web.update_info() is None  # nothing asked yet

    class Answer:  # GitHub's latest-release page: a redirect to its tag
        status_code = 302
        def __init__(self, tag): self.headers = {"Location": f"https://github.com/o/r/releases/tag/{tag}"}

    for tag, told in (("v1.9.0", None), ("v1.8.3", None), ("v1.10.0", "1.10.0")):
        monkeypatch.setattr(web.requests, "get", lambda *a, tag=tag, **k: Answer(tag))
        web.check_update()
        assert (web.update_info() or {}).get("version") == told, tag
    def down(*a, **k):
        raise requests.ConnectionError("no network")
    no_release = type("NoRelease", (), {"status_code": 302, "headers": {"Location": "https://github.com/o/r/releases"}})()
    for answer in (down, lambda *a, **k: no_release):
        monkeypatch.setattr(web.requests, "get", answer)
        try:
            web.check_update()
            raise AssertionError("an answer with no release was taken")
        except (requests.RequestException, ValueError):
            pass  # watch_updates logs it and asks again in an hour
    assert web.update_info() == {"version": "1.10.0", "url": "https://github.com/o/r/releases/tag/v1.10.0"}


def test_an_anime_numbered_from_its_first_episode_is_found_by_its_absolute_number(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # Ranma 1/2 on Netflix: season 2 numbered on from season 1 (S02E13), its titles in French and Sonarr's in English
    service = [{"type": "episode", "season": s, "number": n, "name": f"Épisode français {n}"} for s, n in
               [(1, 1), (1, 2), (2, 3), (2, 4)]]
    sonarr = [{"id": i, "seasonNumber": s, "episodeNumber": e, "absoluteEpisodeNumber": a, "title": f"English {a}"}
              for i, (s, e, a) in enumerate([(1, 1, 1), (1, 2, 2), (2, 1, 3), (2, 2, 4), (3, 1, 5)], start=10)]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "NF", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {"tvdbId": 451479})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})
    probe = web.probe_series({"service": "NF", "title": "x"}, 1)
    found = {i: (a["service"], a.get("match")) for i, a in probe["available"].items()}
    assert found == {10: ("S01E01", None), 11: ("S01E02", None), 12: ("S02E03", "absolute"), 13: ("S02E04", "absolute")}
    # 14 (S03E01, the 5th): the service has nothing as S03E05 or S01E05, so nothing is guessed

    # A single season on the service (6play): S01E<absolute>, but never a number another episode has
    service[:] = [{"type": "episode", "season": 1, "number": n, "name": f"É{n}"} for n in (1, 2, 3, 4)]
    probe = web.probe_series({"service": "NF", "title": "x"}, 1)
    assert {i: a["service"] for i, a in probe["available"].items()} == {10: "S01E01", 11: "S01E02", 12: "S01E03", 13: "S01E04"}
    probe = web.probe_series({"service": "NF", "title": "x", "episode_map": {"S01E02": "S01E03"}}, 1)
    assert 12 not in probe["available"]  # S01E03 is S01E02's here, by the series' own table


def test_a_release_burst_stops_at_a_failure_not_at_not_out_yet(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()

    def card(outcome, kind="burst", ended=now):
        (web.sonarr_sync.RUNS_DIR / "20261005-000100-000001-440843-S02E05.json").write_text(json.dumps(
            {"id": "20261005-000100-000001-440843-S02E05", "episodeId": 9, "kind": kind, "outcome": outcome,
             "started": ended, "ended": ended}))
        web.cards_read = (0, [])  # read afresh

    assert not web.burst_failed(9)  # no try yet
    card("unavailable")
    assert not web.burst_failed(9)  # not out yet: the burst goes on
    card("failed")
    assert web.burst_failed(9)  # refused: the next tries would fail the same way
    card("failed", ended="2026-01-01T00:00:00+00:00")
    assert not web.burst_failed(9)  # a failure from another day says nothing of this burst
    card("failed", kind="manual")
    assert not web.burst_failed(9)


def test_a_streaming_site_maps_to_the_code_this_unshackle_has_for_it(tmp_path, monkeypatch):
    """HBO Max is MAX in one Unshackle, HMAX in another; Apple TV+ ATV or ATVP (cases from PR #3, by Artic0din)."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    def installed(*tags, help_site=None):
        services = [{"tag": t, "url": "", "help": ""} for t in tags]
        if help_site:
            services.append({"tag": "HBO", "url": "", "help": f"Service code for HBO ({help_site})."})
        monkeypatch.setattr(web.UNSHACKLE, "services", lambda: services)
        return web.service_domains()

    assert installed("HMAX", "ATVP")["hbomax.com"] == "HMAX" and installed("HMAX", "ATVP")["tv.apple.com"] == "ATVP"
    assert installed("MAX", "HMAX")["hbomax.com"] == "MAX"  # both: the first the table names
    assert "hbomax.com" not in installed("DSNP")  # none installed: never a suggestion Unshackle cannot take
    assert installed("MAX", help_site="https://www.hbomax.com")["hbomax.com"] == "HBO"  # a service naming the site wins
    assert "hbomax.com" in installed(help_site="https://www.hbomax.com") and "hbomax.com)." not in installed(help_site="https://www.hbomax.com")

    # A link is put right by its site, whatever the code: an Apple TV+ episode becomes its show, an HBO Max one its series
    assert web.series_title("https://tv.apple.com/us/episode/pilot/umc.cmc.1?showId=umc.cmc.show") == "umc.cmc.show"
    assert web.series_title("https://play.hbomax.com/ch/en/show/8931dfbf-d113-43de-8ee2-43bb594330d1/s1/e1-test") \
        == "https://play.hbomax.com/show/8931dfbf-d113-43de-8ee2-43bb594330d1"

    # Suggestions kept under MAX show under the code installed now, and go when no service takes their site
    kept = [{"service": "MAX", "url": "https://play.hbomax.com/show/x", "country": "AU", "site": "play.hbomax.com"},
            {"service": "ATV", "url": "umc.cmc.show", "country": "AU", "site": "tv.apple.com"}]
    installed("HMAX", "ATVP")
    assert [l["service"] for l in web.installed_links(kept)] == ["HMAX", "ATVP"]
    installed("DSNP")
    assert web.installed_links(kept) == []
    def down():
        raise web.UnshackleError("unreachable")
    monkeypatch.setattr(web, "service_domains", down)
    assert web.installed_links(kept) == kept  # Unshackle out of reach: as kept
    assert web.TMDB_HEADERS["User-Agent"].startswith("Unshacklarr/")  # TMDB's site refuses a fake browser (PR #2)


def test_accepted_audio_languages_are_language_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    assert web.check_audio_accept(" FR,en-US  de ", "x") == "fr, en-us, de" and web.check_audio_accept(None, "x") == ""
    for bad in ("all", "fr;en", "français", "e"):  # orig is taken: the series' original language (Sonarr's)
        try:
            web.check_audio_accept(bad, "x")
            raise AssertionError(f"expected {bad!r} to be refused")
        except web.web.HTTPBadRequest as e:
            assert "language code" in e.text


def test_a_series_is_checked_hours_before_its_release_and_told_once(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    now = datetime(2026, 10, 5, 18, tzinfo=timezone.utc)
    series = {1: {"service": "TF1", "title": "a", "release_time": "21:00"}, 2: {"service": "MAX", "title": "b", "release_time": "20:30"},
              3: {"service": "NF", "title": "c", "release_time": "20:00"}, 4: {"service": "ATV", "title": "d", "release_time": "23:59"}}
    config = {"auth": {"password": "x"}, "series": series, "notifications": {}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web.sonarr_sync, "LOCAL", timezone.utc)
    ep = lambda i, tvdb: {"id": i, "seasonNumber": 1, "episodeNumber": i, "airDateUtc": "2026-10-05T19:00:00Z", "hasFile": False,
                          "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"}}
    monkeypatch.setattr(web, "calendar_episodes", lambda config, start, end: [ep(1, 1), ep(2, 2), ep(3, 3), ep(4, 4)])
    monkeypatch.setattr(web.sonarr_sync, "no_cdm", lambda tag, config=None: "No CDM for MAX" if tag == "MAX" else "")

    def titles(show):
        if show["service"] == "TF1":
            raise web.UnshackleError("unshackle serve: login refused")
        return [{"type": "episode"}]
    listed = []
    monkeypatch.setattr(web, "list_titles", lambda show: listed.append(show["service"]) or titles(show))
    sent = []
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda settings, level, title, message, **k: sent.append((title, message)))
    assert web.precheck(now) == ["Not ready for its release: Show1 S01E01", "Not ready for its release: Show2 S01E02"]
    assert "login refused" in sent[0][1] and "at 21:00" in sent[0][1] and "No CDM" in sent[1][1]
    assert sorted(listed) == ["NF", "TF1"]  # ATV comes out at 23:59: later; MAX has no CDM: not listed for nothing
    assert web.precheck(now + timedelta(minutes=10)) == [] and sorted(listed) == ["NF", "TF1"]  # each checked once
    config["notifications"]["events"] = {"precheck": False}
    assert web.precheck(now + timedelta(hours=3)) == []  # turned off


def test_an_empty_listing_is_told_only_once_episodes_are_out(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    now = datetime(2026, 10, 5, 18, tzinfo=timezone.utc)
    series = {1: {"service": "ATV", "title": "a", "release_time": "20:00"}, 2: {"service": "ATV", "title": "b", "release_time": "20:00"}}
    config = {"auth": {"password": "x"}, "series": series, "notifications": {}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web.sonarr_sync, "LOCAL", timezone.utc)
    ep = lambda i, tvdb, n: {"id": i, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": "2026-10-05T19:00:00Z", "hasFile": False,
                             "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"}}
    monkeypatch.setattr(web, "calendar_episodes", lambda config, start, end: [ep(1, 1, 1), ep(2, 2, 4)])
    monkeypatch.setattr(web.sonarr_sync, "no_cdm", lambda tag, config=None: "")
    monkeypatch.setattr(web, "list_titles", lambda show: [])
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda *a, **k: None)
    assert web.precheck(now) == ["Not ready for its release: Show2 S01E04"]  # Show1 S01E01: nothing can be listed yet


def test_a_reverse_proxy_lets_in_only_from_its_own_address(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    assert web.check_proxy_auth(" Remote-User ", "172.18.0.5/16, 10.0.0.1") == ("Remote-User", "172.18.0.0/16, 10.0.0.1/32")
    assert web.check_proxy_auth("", "") == ("", "")
    for header, sources in (("Remote-User", ""), ("Remote User", "10.0.0.1"), ("Remote-User", "anywhere")):
        try:
            web.check_proxy_auth(header, sources)
            raise AssertionError(f"expected {header!r}, {sources!r} to be refused")
        except web.web.HTTPBadRequest:
            pass

    def proxied(sources):
        web.sonarr_sync.SETTINGS.update(proxy_auth_header="Remote-User", proxy_auth_from=sources)

    user = {"Remote-User": "alice"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:  # the test client connects from 127.0.0.1
            async def visit(headers):
                session = await (await client.get("/api/session", headers=headers)).json()
                return session.get("logged_in"), session.get("proxy_user"), (await client.get("/api/inbox", headers=headers)).status

            proxied("127.0.0.1/32")
            assert (await visit(user))[2] == 403  # not set up yet: the proxy opens nothing before the password exists
            web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
            proxied("127.0.0.1/32")  # writing the config read the settings again
            assert await visit(user) == (True, "alice", 200)  # from the proxy's address, with its header: in
            assert (await visit({}))[2] == 401  # from the proxy, without the header: who is it? out
            proxied("10.0.0.0/8")
            assert (await visit({**user, "X-Real-IP": "10.0.0.2", "X-Forwarded-For": "10.0.0.2"}))[2] == 401  # anyone else: out, whatever it claims
            proxied("")
            assert (await visit(user))[2] == 401  # turned off

    asyncio.run(go())


def test_the_page_style_and_scripts_are_served_like_the_page(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:  # not logged in: the page itself is public too
            got = {}
            html = await (await client.get("/")).text()
            got["page"] = html
            for path in ("/app.css", "/js/core.js", "/js/setup.js", "/js/nope.js", "/js/../web.py", "/app.css?v=abc"):
                r = await client.get(path)
                got[path] = (r.status, r.headers.get("Cache-Control"), r.headers.get("Content-Type", "").split(";")[0])
            return got

    got = asyncio.run(go())
    assert got["/app.css"] == (200, "no-cache", "text/css") and got["/js/core.js"] == (200, "no-cache", "text/javascript")
    assert got["/js/setup.js"][0] == 200 and got["/js/nope.js"][0] in (401, 404) and got["/js/../web.py"][0] in (401, 404)
    import re
    assert re.search(r'href="/app\.css\?v=[0-9a-f]{10}"', got["page"]) and re.search(r'src="/js/core\.js\?v=[0-9a-f]{10}"', got["page"])
    assert got["/app.css?v=abc"][0] == 200  # the version is for the browser's cache only: any serves the file


def test_the_settings_are_backed_up_and_restored_but_never_the_password(tmp_path, monkeypatch):
    import asyncio
    import yaml
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    auth = {"password": web.hash_password("password1"), "secret": "s1"}
    web.write_config({**web.read_config(), "auth": auth, "series": {111: {"service": "TF1", "title": "https://tf1/a"}},
                      "settings": {"sonarr_api_key": "sonarr-secret"}})
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test
    h = {"X-Unshackle": "1"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            wrong = (await client.post("/api/backup", json={"password": "nope"}, headers=h)).status
            r = await client.post("/api/backup", json={"password": "password1"}, headers=h)
            saved = await r.json()
            data = yaml.safe_load(saved["text"])
            assert "auth" not in data and "scrypt" not in saved["text"] and data["settings"]["sonarr_api_key"] == "sonarr-secret"
            data["series"] = {222: {"service": "MAX", "title": "https://max/b"}}
            bad = [(await client.post("/api/restore", json={"password": "password1", "text": text}, headers=h)).status
                   for text in ("- a list", "series: [1, 2]", "series: {abc: {}}", "{unclosed", "other: 1")]
            ok = await client.post("/api/restore", json={"password": "password1", "text": yaml.safe_dump(data)}, headers=h)
            return wrong, bad, ok.status, await ok.json()

    wrong, bad, status, body = asyncio.run(go())
    assert wrong == 403 and bad == [400] * 5 and status == 200 and body == {"series": 1}
    config = web.read_config()
    assert list(config["series"]) == [222] and config["auth"] == auth  # restored, the password and session kept
    assert "111" in (tmp_path / "config-before-restore.yaml").read_text()  # what it replaced, kept aside


def test_an_episode_without_its_preferred_audio_is_got_again_once_it_comes(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {"series": {111: {"service": "TF1", "title": "a", "audio_prefer": "fr"}, 222: {"service": "MAX", "title": "b"}}, "notifications": {}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    ep = lambda i, tvdb: {"id": i, "seasonNumber": 1, "episodeNumber": i, "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"}}
    assert sync.preferred_audio(config["series"][111], config) == "fr" and sync.preferred_audio(config["series"][222], config) == ""
    sync.note_upgrade(ep(1, 111), config["series"][111], "S01E01", "fr")  # imported in English: watched
    sync.note_upgrade(ep(2, 222), config["series"][222], "S01E02", "fr")
    now = datetime.now(timezone.utc)
    later = now + timedelta(days=1)
    monkeypatch.setattr(web.sonarr_sync, "download_request", lambda show, config, wanted, out: {"service": show["service"], "wanted": [wanted]})
    monkeypatch.setattr(web.sonarr_sync, "tracks_on_service", lambda show, config, request: {"audio": {"fr"} if request["service"] == "TF1" else {"en"}, "subtitles": set()})
    started, told = [], []
    monkeypatch.setattr(web, "run_sync", lambda ids, replace=False, kind="manual": started.append((ids, replace, kind)))
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    assert web.check_upgrades(now) == [] and started == []  # checked at its download, a day ago at most: not again yet
    assert web.check_upgrades(later) == ["Show111 S01E01"] and started == [([1], True, "upgrade")]  # French on TF1: got again, in place
    assert web.check_upgrades(later + timedelta(hours=1)) == []  # once a day
    sync.note_upgrade(ep(1, 111), config["series"][111], "S01E01", "")  # imported in French: off the list
    assert list(json.loads(sync.UPGRADES_FILE.read_text())) == ["2"]
    web.check_upgrades(now + timedelta(days=31))
    assert told == ["Kept without fr audio: Show222 S01E02"] and json.loads(sync.UPGRADES_FILE.read_text()) == {}  # past its days: kept, told once


def test_a_series_is_found_by_name_on_its_service(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    asked = []

    def serve(method, path, json=None, **_):
        asked.append(json)
        if json["service"] == "NF":
            raise web.UnshackleError("unshackle serve: Search is not supported by NF")
        return {"results": [{"id": "123", "title": "Show", "label": "SERIES", "description": "x" * 500, "url": "https://tf1/show"}, {"title": "no id"}]}
    monkeypatch.setattr(web.UNSHACKLE, "call", serve)
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            async def find(show, query="Show"):
                r = await client.post("/api/series/search", json={"show": show, "query": query}, headers={"X-Unshackle": "1"})
                return r.status, await (r.json() if r.status == 200 else r.text())
            return [await find({"service": "TF1", "options": {"--profile": "alt"}}), await find({"service": "NF"}), await find({"service": "TF1"}, "")]

    found, unsupported, empty = asyncio.run(go())
    assert found[0] == 200 and found[1]["results"] == [{"id": "123", "title": "Show", "label": "SERIES", "description": "x" * 240, "url": "https://tf1/show"}]
    assert asked[0] == {"profile": "alt", "service": "TF1", "query": "Show"}  # the series' own profile
    assert unsupported == (400, "NF can't be searched: paste the series' URL instead") and empty[0] == 400


def test_other_servers_keep_their_key_hidden_and_ladders_are_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    from aiohttp import web as aioweb
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    saved = [{"name": "vpn", "url": "http://vpn:8786", "api_key": "secret-key", "downloads": "/dl"}]
    kept = web.check_backends([{"name": "vpn", "url": "http://vpn:8786/", "downloads": "/dl/"}], saved)
    assert kept == saved  # an empty key keeps the saved one, for the same address
    for bad in ([{"name": "vpn", "url": "http://elsewhere:8786"}],  # a new address never gets the old key
                [{"name": "", "url": "http://vpn:8786"}], [{"name": "a", "url": "ftp://x"}],
                [{"name": "a", "url": "http://x"}, {"name": "a", "url": "http://y"}]):
        try:
            web.check_backends(bad, saved)
            raise AssertionError(bad)
        except aioweb.HTTPBadRequest:
            pass
    shown = web.public_config({**web.read_config(), "settings": {"backends": saved}})["settings"]["backends"]
    assert shown == [{"name": "vpn", "url": "http://vpn:8786", "downloads": "/dl", "api_key_set": True}]
    assert web.stored_key_for("http://vpn:8786", "unshackle") == "" and "secret-key" not in json.dumps(shown)

    assert [lad["name"] for lad in web.check_ladders(None)] == ["1080p", "4K, then 1080p", "Archival"]  # the built-in ones
    ladders = web.check_ladders([{"name": "Mine", "steps": [{"codec": "HEVC", "range": "DV", "min": "2160", "max": ""}]}])
    assert ladders == [{"name": "Mine", "steps": [{"codec": "HEVC", "range": "DV", "min": 2160, "max": 0}]}]
    assert web.check_ladder_name("off", ladders, "x") == "off" and web.check_ladder_name("", ladders, "x") == ""
    for bad in ([{"name": "A", "steps": []}], [{"name": "A", "steps": [{"codec": "MPEG2"}]}],
                [{"name": "A", "steps": [{"min": 1080, "max": 720}]}], [{"name": "off", "steps": [{}]}]):
        try:
            web.check_ladders(bad)
            raise AssertionError(bad)
        except aioweb.HTTPBadRequest:
            pass
    try:
        web.check_ladder_name("Gone", ladders, "S")
        raise AssertionError("a deleted ladder")
    except aioweb.HTTPBadRequest:
        pass


# From #4, by Artic0din: a viewer closing the terminal mid-write
RESET_ERRORS = [ConnectionResetError]
if hasattr(client_exceptions, "ClientConnectionResetError"):
    RESET_ERRORS.append(client_exceptions.ClientConnectionResetError)


@pytest.mark.parametrize("mode", ["run", "batch"])
@pytest.mark.parametrize("failure", [*RESET_ERRORS, RuntimeError, asyncio.CancelledError, None])
def test_a_viewer_closing_the_terminal_leaves_the_download_running(tmp_path, monkeypatch, mode, failure):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    run_id = "20261005-000000-123456-1-S01E01"
    batch = "20261005-000000-abcdef"
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (web.sonarr_sync.RUNS_DIR / f"{run_id}.log").write_bytes(b"fixture progress\n")
    (web.sonarr_sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({"ended": "fixture"}))
    active = {run_id: object()}
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", active)
    monkeypatch.setattr(web, "run_cards", lambda: [{"id": run_id, "batch": batch,
        "series": "Fixture", "sxxeyy": "S01E01", "outcome": "completed"}])

    class Socket:
        closed = False

        def __init__(self):
            self.sent = []

        async def prepare(self, request):
            pass

        async def send_bytes(self, data):
            if failure:
                raise failure("fixture transport or application failure")
            self.sent.append(data)

        async def close(self):
            self.closed = True

    socket = Socket()
    monkeypatch.setattr(web.web, "WebSocketResponse", lambda **kwargs: socket)
    request = SimpleNamespace(headers={"Origin": "http://localhost"}, host="localhost",
                              query={"run": run_id} if mode == "run" else {"batch": batch})
    if failure in (RuntimeError, asyncio.CancelledError):
        with pytest.raises(failure):
            asyncio.run(web.terminal(request))
    else:
        assert asyncio.run(web.terminal(request)) is socket
        if failure is None:
            assert b"fixture progress\n" in socket.sent
            assert socket.closed
    assert web.sonarr_sync.EpisodeRun.active is active
    assert run_id in active


def test_ladder_languages_networks_and_the_catch_up_list(tmp_path, monkeypatch):
    # From #11 and #12, by mj23au
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    from aiohttp import web as aioweb
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    steps = [{"codec": "", "range": "SDR", "min": 1080, "max": 1080}]
    assert web.check_ladders([{"name": "A", "steps": steps, "audio": "en-AU, en", "subtitles": []}])[0] == \
        {"name": "A", "steps": steps, "audio": ["en-AU", "en"]}
    try:
        web.check_ladders([{"name": "A", "steps": steps, "audio": ["orig"]}])
        raise AssertionError("orig is not a language")
    except aioweb.HTTPBadRequest:
        pass
    assert web.service_for_network("Channel 4", {"ALL4"}) == "ALL4" and web.service_for_network("E4", {"C4"}) == "C4"
    assert web.service_for_network("BBC One", {"iP"}) == "iP" and web.service_for_network("BBC One", set()) is None
    assert web.service_for_network("Channel 45", {"ALL4"}) is None  # a first word, not any prefix

    now = web.datetime(2026, 10, 7, tzinfo=web.timezone.utc)
    (tmp_path / "config.yaml").write_text("series:\n  1: {service: X, title: t}\n")
    series = {1: {"id": 7, "tvdbId": 1, "title": "Show", "monitored": True}, 2: {"id": 8, "tvdbId": 2, "title": "Other"}}
    ep = lambda i, s, n, aired, **k: {"id": i, "seasonNumber": s, "episodeNumber": n, "airDateUtc": aired, "monitored": True, "hasFile": False, **k}  # noqa: E731
    episodes = [ep(1, 1, 1, "2026-01-01T20:00:00Z"), ep(2, 1, 2, "2026-10-01T20:00:00Z"), ep(3, 1, 3, "2026-10-01T20:00:00Z", hasFile=True),
                ep(4, 1, 4, "2026-12-01T20:00:00Z"), ep(5, 0, 1, "2026-10-01T20:00:00Z"), ep(6, 1, 6, "2026-10-02T20:00:00Z", monitored=False)]
    monkeypatch.setattr(web.sonarr_sync, "sonarr_series", lambda wanted: series)
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: episodes if p.get("seriesId") == 7 else [ep(9, 1, 1, "2026-10-01T20:00:00Z")])
    assert [e["episodeId"] for e in web.missing_of_managed(None, now)] == [1, 2]  # aired, monitored, no file, series managed here
    assert [e["episodeId"] for e in web.missing_of_managed(30, now)] == [2]
    (web.sonarr_sync.DOWNLOADS / "unshackle-1-S01E02").mkdir(parents=True)
    assert [e["episodeId"] for e in web.missing_of_managed(30, now)] == []  # already waiting in the downloads folder


def test_upgrades_find_the_files_a_service_has_on_an_earlier_step(tmp_path, monkeypatch):
    # From #11, by mj23au: judged by the ladder, H.264 to H.265 at the same height included
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    assert web.ladder_track({"resolution": "1920x800", "videoCodec": "x265", "videoDynamicRangeType": "DV HDR10"}) == \
        {"height": 800, "width": 1920, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10"]}
    assert web.ladder_track({"resolution": "1280x720", "videoCodec": "h264", "videoDynamicRangeType": ""})["range"] == "SDR"
    hevc_first = {"name": "HEVC first", "steps": [{"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
                                                  {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]}
    assert sync.step_of(hevc_first, {"height": 1080, "codec": "AVC", "range": "SDR"}) == 1
    assert sync.step_of(hevc_first, {"height": 720, "codec": "AVC", "range": "SDR"}) == 2  # outside it

    (tmp_path / "config.yaml").write_text("series:\n  1: {service: X, title: t, ladder: HEVC first}\n  2: {service: X, title: u}\n")
    config = sync.read_file()
    config["quality_ladders"] = [hevc_first]
    monkeypatch.setattr(sync, "read_file", lambda: config)
    series = {1: {"id": 7, "tvdbId": 1, "title": "Show"}, 2: {"id": 8, "tvdbId": 2, "title": "No ladder"}}
    avc = {"resolution": "1920x1080", "videoCodec": "h264"}
    files = [{"id": 70, "mediaInfo": avc}, {"id": 71, "mediaInfo": {**avc, "videoCodec": "hevc"}}, {"id": 72, "mediaInfo": avc}]
    eps = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "hasFile": True, "episodeFileId": 69 + n} for n in (1, 2, 3)]
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: series)
    with_files = lambda: [{**e, **({"episodeFile": f} if (f := next((f for f in files if f["id"] == e.get("episodeFileId")), None)) else {})} for e in eps]
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: with_files() if p.get("seriesId") == 7 else [])  # episodes with their files
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out: {"service": "X", "title_id": "t", "wanted": [wanted]})
    asked = []
    on_service = {"S01E01": [{"height": 1080, "codec": "HEVC", "range": "SDR"}], "S01E03": [{"height": 1080, "codec": "AVC", "range": "SDR"}]}

    def list_tracks(show, config, request, ladder):  # one call for the series, each answer titled
        asked.append(request["wanted"])
        return [{"title": {"season": 1, "number": int(w[-2:])}, "video": on_service[w]} for w in request["wanted"]]
    monkeypatch.setattr(sync, "list_tracks", list_tracks)
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    web.scan_upgrades()
    assert asked == [["S01E01", "S01E03"]]  # S01E02 is on the first step already; the series without a ladder is not asked
    found = web.read_json(web.UPGRADES_FILE, {})["items"]
    assert [(i["sxxeyy"], i["fileStep"], i["betterStep"]) for i in found] == [("S01E01", 2, 1)]  # S01E03: nothing better there
    assert not web.upgrade_scan["running"] and web.upgrade_scan["done"] == 2

    # answers are kept upgrade_recheck_days for the same file, then asked again
    web.scan_upgrades()
    assert len(asked) == 1 and [i["sxxeyy"] for i in web.read_json(web.UPGRADES_FILE, {})["items"]] == ["S01E01"]
    files[0] = {**files[0], "id": 80}
    eps[0] = {**eps[0], "episodeFileId": 80}  # a new file for S01E01
    web.scan_upgrades()
    assert asked[-1] == ["S01E01"]
    monkeypatch.setitem(sync.SETTINGS, "upgrade_recheck_days", 0)
    web.scan_upgrades()
    assert asked[-1] == ["S01E01", "S01E03"]
    config["series"][1]["skip_upgrades"] = True  # left out on its page, or in Settings, Quality, Upgrades
    web.scan_upgrades()
    assert len(asked) == 3 and web.read_json(web.UPGRADES_FILE, {})["items"] == []
    del config["series"][1]["skip_upgrades"]
    monkeypatch.setitem(sync.SETTINGS, "upgrade_max_age_years", 1)
    eps[:] = [{**e, "airDateUtc": "2001-01-01T00:00:00Z"} for e in eps]  # aired too long ago
    web.scan_upgrades()
    assert len(asked) == 3

    # Your release group: a file from another is replaced by the same step too, an empty setting ignores the group
    monkeypatch.setitem(sync.SETTINGS, "upgrade_max_age_years", 0)
    monkeypatch.setitem(sync.SETTINGS, "upgrade_recheck_days", 30)
    on_service["S01E02"] = [{"height": 1080, "codec": "HEVC", "range": "SDR"}]
    files[:] = [{**f, "releaseGroup": "unshackle" if f["id"] == 71 else "NTb"} for f in files]
    monkeypatch.setitem(sync.SETTINGS, "upgrade_other_groups", True)
    monkeypatch.setattr(sync, "backend_for", lambda service, config=None: (_ for _ in ()).throw(sync.UnshackleError("down")))
    asked_before = len(asked)
    web.scan_upgrades()
    assert len(asked) == asked_before  # no group set anywhere (nor in an Unshackle): the switch changes nothing
    config["defaults"] = {"--tag": "Unshackle"}  # Download options, Group Tag, for every series
    assert sync.release_group_of(config["series"][1], config) == ("Unshackle", "Download options")
    web.scan_upgrades()
    assert asked[-1] == ["S01E01", "S01E03"]  # S01E02 is ours on step 1; the rule changed, so nothing kept is reused
    found = web.read_json(web.UPGRADES_FILE, {})["items"]
    assert [(i["sxxeyy"], i["group"], i["fileStep"], i["betterStep"]) for i in found] == [("S01E01", "NTb", 2, 1), ("S01E03", "NTb", 2, 2)]
    assert found[1]["file"] == "1080p AVC SDR from NTb"
    files[1] = {**files[1], "releaseGroup": "RAWR"}
    web.scan_upgrades()
    assert asked[-1] == ["S01E02"]  # E01 and E03 kept, E02 now from another group, the same step on the service
    assert [i["sxxeyy"] for i in web.read_json(web.UPGRADES_FILE, {})["items"]] == ["S01E01", "S01E03", "S01E02"]
    monkeypatch.setattr(web, "read_config", lambda: config)
    groups = asyncio.run(web.upgrade_groups(None))
    assert json.loads(groups.text) == {"groups": [{"group": "Unshackle", "where": "Download options", "series": [1, 2]}], "none": []}


def test_automatic_backups_are_kept_listed_and_restore_a_new_install(tmp_path, monkeypatch):
    # From #15, by mj23au
    import asyncio
    import os
    import yaml
    from datetime import datetime, timedelta, timezone
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("SETUP_TOKEN", "code")
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    ladders = [{"name": "Mine", "steps": [{"codec": "", "range": "SDR", "min": 1080, "max": 1080}]}]
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"},
                      "series": {111: {"service": "iP", "title": "x"}}, "settings": {"sonarr_api_key": "sonarr-secret"},
                      "quality_ladders": ladders})
    sync = web.sonarr_sync
    assert web.make_backup() is None and not (tmp_path / "backups").exists()  # off by default
    sync.SETTINGS.update(backup_every_days=1, backup_keep=3)
    start = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
    first = web.make_backup(start)
    saved = yaml.safe_load(first.read_text())
    assert saved["series"] and saved["quality_ladders"] == ladders and "auth" not in saved  # the ladders too, never the password
    assert web.backup_problem(saved) is None and oct(first.stat().st_mode & 0o777) == "0o600"
    os.utime(first, (start.timestamp(), start.timestamp()))
    assert web.make_backup(start + timedelta(hours=12)) is None  # not due yet
    for day in range(1, 6):
        at = start + timedelta(days=day)
        os.utime(web.make_backup(at), (at.timestamp(), at.timestamp()))
    names = [p.name for p in web.saved_backups()]
    assert names == ["unshacklarr-2026-10-06-0900.yaml", "unshacklarr-2026-10-05-0900.yaml", "unshacklarr-2026-10-04-0900.yaml"]
    for bad in ("../config.yaml", "unshacklarr-2026-01-01-0000.yaml", ""):
        try:
            web.saved_backup(bad)
            raise AssertionError(bad)
        except web.web.HTTPNotFound:
            pass

    # a rebuild: no password yet, the backup in the data folder
    web.write_config({"auth": {}})
    monkeypatch.setattr(web, "sonarr_status", lambda url, key: "4.0")
    monkeypatch.setattr(web, "check_unshackle", lambda settings: (_ for _ in ()).throw(web.UnshackleError("not back yet")))
    h = {"X-Unshackle": "1"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            listed = (await client.post("/api/setup/backups", json={"setup_code": "nope"}, headers=h)).status
            found = await (await client.post("/api/setup/backups", json={"setup_code": "code"}, headers=h)).json()
            sneaky = (await client.post("/api/setup/restore", json={"setup_code": "code", "password": "password2", "name": "../config.yaml"}, headers=h)).status
            short = (await client.post("/api/setup/restore", json={"setup_code": "code", "password": "short", "name": names[0]}, headers=h)).status
            r = await client.post("/api/setup/restore", json={"setup_code": "code", "password": "password2", "name": names[0]}, headers=h)
            again = (await client.post("/api/setup/restore", json={"setup_code": "code", "password": "password3", "name": names[0]}, headers=h)).status
            return listed, found, sneaky, short, r.status, await r.json(), again

    listed, found, sneaky, short, status, body, again = asyncio.run(go())
    assert listed == 403 and [b["name"] for b in found["saved"]] == names  # only with the setup code
    assert sneaky == 404 and short == 400
    assert status == 200 and body["series"] == 1 and body["sonarr"] == {"ok": True}
    assert body["unshackle"] == {"ok": False, "error": "not back yet"}  # restored all the same
    assert again == 403  # set up now: the setup routes are closed
    config = web.read_config()
    assert list(config["series"]) == [111] and config["quality_ladders"] == ladders and web.password_ok("password2", config["auth"]["password"])


def test_episode_links_are_taken_back_to_their_series(tmp_path, monkeypatch):
    # From #12, by mj23au
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    cases = {
        "https://www.channel4.com/programmes/taskmaster/on-demand/71670-001": "https://www.channel4.com/programmes/taskmaster",
        "https://www.itv.com/watch/bay-of-fires/10a5270/10a5270a0001": "https://www.itv.com/watch/bay-of-fires/10a5270",
        "https://www.channel5.com/show/cause-of-death/season-1/episode-1": "https://www.channel5.com/show/cause-of-death",
        "https://www.paramountplus.com/shows/mobland/video/abc/x": "https://www.paramountplus.com/shows/mobland/",
        "https://www.sbs.com.au/ondemand/tv-series/blue-lights/season-1/x": "https://www.sbs.com.au/ondemand/tv-series/blue-lights",
        "https://u.co.uk/shows/blue-lights/watch-online/6388360695112": "https://u.co.uk/shows/blue-lights/watch-online",
    }
    for given, series in cases.items():
        assert web.series_title(given) == series, given

    class Page:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data
    tree = {"programme": {"pid": "p0f2cz7f", "parent": {"programme": {"pid": "p0f2cxs1", "parent": {"programme": {"pid": "p0f2cxpr"}}}}}}
    monkeypatch.setattr(web.requests, "get", lambda url, timeout: Page(tree))
    assert web.series_title("https://www.bbc.co.uk/iplayer/episode/p0f2cz7f/blue-lights") == "https://www.bbc.co.uk/iplayer/episodes/p0f2cxpr"

    def down(url, timeout):
        raise web.requests.ConnectionError("offline")
    monkeypatch.setattr(web.requests, "get", down)
    kept = web.series_title("https://www.bbc.co.uk/iplayer/episode/b0abc123")
    assert kept == "https://www.bbc.co.uk/iplayer/episode/b0abc123" and "b0abc123" not in web.bbc_programmes  # asked again next time
    assert web.episode_link(kept)  # still one episode: a series link of the same service is preferred
    assert web.episode_link("https://play.hbomax.com/video/watch/7656258d-aaaa/x") and web.episode_link("https://www.bbc.co.uk/iplayer/episode/b0abc123")
    assert not web.episode_link("https://play.hbomax.com/show/86bc816f-aaaa")


def test_news_seen_is_kept_for_the_account_and_a_new_install_starts_with_none(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test
    h = {"X-Unshackle": "1"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            a = await (await client.post("/api/news/seen", json={"ids": ["download-window", "../bad", 5]}, headers=h)).json()
            b = await (await client.post("/api/news/seen", json={"ids": ["fallback-service"], "list": True}, headers=h)).json()
            return a, b

    a, b = asyncio.run(go())
    assert a["seen"] == ["download-window"]  # only ids, never anything else
    assert b["seen"] == ["download-window", "fallback-service"] and b["list_read"] == web.__version__
    web.news_installed()
    assert web.read_json(web.NEWS_FILE, {})["installed"] == web.__version__ and web.read_json(web.NEWS_FILE, {})["seen"]


def test_the_release_notes_come_from_the_changelog(tmp_path, monkeypatch):
    from unshacklarr import web
    log = tmp_path / "CHANGELOG.md"
    log.write_text("# Changelog\n\nIntro.\n\n## [1.1.0] - 2026-10-07\n\nA note of its own,\non two lines.\n\n### Added\n\n"
                   "**Group**\n\n- **New thing.** It does\n  this.\n\n### Fixed\n\n- **Bug.** Gone.\n\n## [1.0.0] - 2026-09-30\n\n"
                   "### Security\n\n- Safe.\n\n[1.1.0]: https://example.com\n")
    monkeypatch.setattr(web, "CHANGELOG_FILES", (log,))
    assert web.changelog() == [
        {"version": "1.1.0", "date": "2026-10-07", "changes": [{"kind": "note", "text": "A note of its own, on two lines."},
                                                                {"kind": "new", "text": "**New thing.** It does this."},
                                                                {"kind": "fix", "text": "**Bug.** Gone."}]},
        {"version": "1.0.0", "date": "2026-09-30", "changes": [{"kind": "security", "text": "Safe."}]}]


def test_no_spoilers_is_kept_only_when_asked():
    from unshacklarr import web
    saved = {**web.sonarr_sync.SETTINGS_DEFAULTS}
    assert web.check_settings({"spoiler_free": True}, saved)["spoiler_free"] is True
    assert web.check_settings({"spoiler_free": "yes"}, saved)["spoiler_free"] is False  # only a real true turns it on


def test_an_encrypted_backup_is_restored_with_its_passphrase():
    import pytest
    from unshacklarr import offsite, web
    sealed = offsite.encrypt("series: {}\nsettings: {}\n", "pass phrase")
    assert web.backup_data(sealed, "pass phrase") == {"series": {}, "settings": {}}
    with pytest.raises(web.web.HTTPBadRequest):
        web.backup_data(sealed, "wrong")
    saved = {**web.sonarr_sync.SETTINGS_DEFAULTS}
    with pytest.raises(web.web.HTTPBadRequest):  # never sent away unencrypted
        web.check_offsite({"backup_remote": "webdav", "backup_remote_url": "https://dav.example/backups"}, saved)
    ok = web.check_offsite({"backup_remote": "webdav", "backup_remote_url": "https://dav.example/backups/", "backup_passphrase": "a long phrase"}, saved)
    assert ok["backup_remote_url"] == "https://dav.example/backups" and ok["backup_passphrase"] == "a long phrase"
    with pytest.raises(web.web.HTTPBadRequest):  # a short passphrase is refused
        web.check_offsite({"backup_remote": "s3", "backup_remote_url": "https://s3.example", "backup_passphrase": "short"}, saved)
    with pytest.raises(web.web.HTTPBadRequest):  # the saved secret never follows a new address
        web.check_offsite({"backup_remote": "webdav", "backup_remote_url": "https://evil.example"}, {**saved, **ok, "backup_remote_secret": "s"})
    # the settings' own Save never changes where backups go: that takes the password (backup_offsite)
    kept = web.check_settings({"backup_remote": "webdav", "backup_remote_url": "https://evil.example", "backup_passphrase": "x"}, {**saved, **ok})
    assert kept["backup_remote_url"] == "https://dav.example/backups" and kept["backup_passphrase"] == "a long phrase"


def test_the_page_files_come_compressed_and_kept_for_good(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            versioned = await client.get("/app.css?v=1", headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
            plain = await client.get("/app.css")
            return versioned.headers.get("Content-Encoding"), versioned.headers["Cache-Control"], plain.headers["Cache-Control"], len(await plain.text())

    encoding, versioned, plain, size = asyncio.run(go())
    assert encoding == "gzip" and "immutable" in versioned and plain == "no-cache" and size > 10000


def test_an_episode_only_link_gives_way_to_the_series_found_by_its_title(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    episode = {"service": "HMAX", "url": "https://play.hbomax.com/video/watch/4d269596-6871/x", "country": "US",
               "site": "play.hbomax.com", "episode": True}

    class Backend:
        def __init__(self, results=None, error=None):
            self.results, self.error, self.asked = results or [], error, []

        def call(self, method, path, json=None, **_):
            self.asked.append(json)
            if self.error:
                raise self.error
            return {"results": self.results}

    def use(backend):
        monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 55, "title": "WAR (2026)", "year": 2026}])
        monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: backend)

    backend = Backend([{"title": "War", "url": "/show/abc-123"}, {"title": "War of the Worlds", "url": "/show/zzz"}])
    use(backend)
    links = web.searched_in_place([episode, {"service": "ATV", "url": "umc.cmc.x", "country": "US"}], 55)
    assert backend.asked[0]["query"] == "WAR" and backend.asked[0]["service"] == "HMAX"
    hmax = [link for link in links if link["service"] == "HMAX"]
    assert hmax == [{"service": "HMAX", "url": "/show/abc-123", "country": "US", "site": "play.hbomax.com", "found_by": "search"}]
    assert any(link["service"] == "ATV" for link in links)

    # the episode link stays without exactly one result of that title
    for backend in (Backend([{"title": "War", "url": "/show/a"}, {"title": "WAR", "url": "/show/b"}]),  # two of that title
                    Backend([{"title": "War Games", "url": "/show/c"}]),  # none
                    Backend(error=web.UnshackleError("HMAX can't be searched"))):
        use(backend)
        assert web.searched_in_place([episode], 55) == [episode]
    series_link = {"service": "HMAX", "url": "https://play.hbomax.com/show/x", "country": "AU"}
    use(Backend([{"title": "War", "url": "/show/abc"}]))
    assert web.searched_in_place([series_link], 55) == [series_link]  # a series link already: nothing searched


def test_health_answers_without_login_and_says_only_yes_or_no(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.health.update(sonarr={"ok": False, "error": "http://secret@sonarr:8989 refused"}, unshackle={"ok": True})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            plain, strict = await client.get("/health"), await client.get("/health?strict=1")
            return plain.status, await plain.json(), strict.status

    status, body, strict = asyncio.run(go())
    assert status == 200 and strict == 503 and body == {"ok": False, "unshacklarr": True, "sonarr": False, "unshackle": True}


def test_a_diagnostic_keeps_no_token_key_or_address():
    from unshacklarr import web
    text = web.scrubbed("GET https://api.netflix.com/license?playbackContextId=abc123&esn=NFCDIE key=" + "a" * 40 + " mail me@example.com")
    assert "playbackContextId" not in text and "a" * 40 not in text and "me@example.com" not in text
    assert "https://api.netflix.com/license?…" in text


def test_the_main_sonarr_can_be_named():
    from unshacklarr import web
    saved = {**web.sonarr_sync.SETTINGS_DEFAULTS}
    assert web.check_settings({"sonarr_name": " sonarr-1080p "}, saved)["sonarr_name"] == "sonarr-1080p"
    assert web.check_settings({}, saved)["sonarr_name"] == ""  # empty: shown as Sonarr
    assert _raises(lambda: web.check_settings({"sonarr_name": "1080p sonarr"}, saved))
    other = {"name": "sonarr-4k", "url": "http://sonarr-4k:8989", "api_key": "k", "quality_ladder": "4K"}
    assert _raises(lambda: web.check_settings({"sonarr_name": "sonarr-4k", "sonarrs": [other]}, saved))  # each name once
def test_a_job_serve_never_confirmed_stopped_is_asked_about_first(monkeypatch):
    # serve too slow to take the cancel: that job may go on and finish; a second download would share its folder (#10)
    from unshacklarr import web
    from unshacklarr.backend import UnshackleError
    cards = [{"episodeId": 5, "sxxeyy": "S01E05", "unconfirmed_job": {"backend": "", "job_id": "j1"}},
             {"episodeId": 6, "sxxeyy": "S01E06"}]
    monkeypatch.setattr(web, "cards_on_disk", lambda: cards)
    monkeypatch.setattr(web.sonarr_sync.RUNS_DIR.__class__, "exists", lambda self: True)
    status = {"s": "downloading"}

    class Serve:
        def job(self, job_id):
            if status["s"] is None:
                raise UnshackleError("unshackle serve is unreachable at http://serve:8786: Read timed out")
            if status["s"] == "gone":
                raise UnshackleError("unshackle serve: Job not found")
            return {"status": status["s"]}
    monkeypatch.setattr(web.sonarr_sync, "backend_named", lambda name: Serve())
    assert "still downloading" in web.still_on_serve([5])
    status["s"] = "completed"
    assert "finished after all" in web.still_on_serve([5])
    status["s"] = None
    assert "doesn't answer" in web.still_on_serve([5])
    status["s"] = "failed"
    assert web.still_on_serve([5]) is None  # it ended there: a new download is fine
    status["s"] = "gone"
    assert web.still_on_serve([5]) is None  # serve answered it has no such job: not running, a new download is fine
    assert web.still_on_serve([6]) is None  # nothing left unconfirmed


def test_a_sign_in_code_is_read_from_our_own_serve_log(tmp_path):
    # MAX's device linking only writes its link and code to the log: local mode reads them while they wait
    from unshacklarr.backend import Local
    local = Local(tmp_path / "serve.log")

    class Alive:
        def poll(self): return None
    local.process = Alive()
    box = " ║  Go to: https://www.hbomax.com/signin  ║\n ║  Enter code: 798933  ║\n + Waiting for device to be linked...\n"
    local.log_file.write_text("+ Bootstrapping API endpoints...\n" + box + "GET /api/health 200\n")
    assert local.sign_in() == {"url": "https://www.hbomax.com/signin", "code": "798933"}
    local.log_file.write_text(box + " + Device linked successfully!\n")
    assert local.sign_in() is None  # signed in: nothing waits
    local.log_file.write_text(box)
    local.codes_seen["798933"] -= 601
    assert local.sign_in() is None  # MAX stops waiting after 10 minutes
    local.process = None
    assert local.sign_in() is None  # no serve of our own


def test_replace_anyway_holds_for_a_retry_and_an_episode_queued_again(monkeypatch, tmp_path):
    # Picked with Replace anyway, stopped, then retried or queued again: it still replaces the library's file,
    # instead of being kept again for the same quality
    import asyncio, json
    from unshacklarr import web
    cards = [{"episodeId": 5, "batch": "20261012-070357-6b5682", "replace": True}, {"episodeId": 6, "batch": "20261012-070357-6b5682"}]
    monkeypatch.setattr(web, "cards_on_disk", lambda: cards)
    monkeypatch.setattr(web.sonarr_sync.RUNS_DIR.__class__, "exists", lambda self: True)
    assert web.retried_replace([5], "20261012-070357-6b5682") is True
    assert web.retried_replace([6], "20261012-070357-6b5682") is False
    assert web.retried_replace([5], "20261012-080000-aaaaaa") is False  # another job's attempt

    # a cancelled episode queued again keeps it
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    run_id = "20261012-070430-000001-433161-S02E02"
    (tmp_path / f"{run_id}.json").write_text(json.dumps({"outcome": "cancelled", "episodeId": 6, "batch": "20261012-070357-6b5682", "replace": True}))
    joined, started = [], []

    async def join(batch, episode_id, replace=False):
        joined.append(replace)
        return False
    monkeypatch.setattr(web, "join_job", join)
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append(kw))

    class Request:
        match_info = {"episode_id": "6"}
        async def json(self): return {"batch": "20261012-070357-6b5682", "run": run_id}
        can_read_body = True
    monkeypatch.setattr(web, "json_object", lambda request: request.json())
    asyncio.run(web.requeue(Request()))
    assert joined == [True] and started[0].get("replace") is True


def test_a_series_with_its_own_schedule_shows_that_one_only(monkeypatch):
    # Cat's Eyes, own schedule from S02E05: Sonarr's dates for S02E01 and S02E02 (aired on TV today) are left out of
    # the Schedule; another series keeps Sonarr's
    import asyncio, json
    from unshacklarr import web
    sonarr = [{"id": 1, "airDateUtc": "2026-10-12T19:15:00Z", "series": {"tvdbId": 433161}},
              {"id": 2, "airDateUtc": "2026-10-12T20:09:00Z", "series": {"tvdbId": 433161}},
              {"id": 3, "airDateUtc": "2026-10-12T20:00:00Z", "series": {"tvdbId": 999}}]
    own = [{"id": 5, "airDateUtc": "2026-10-12T07:00:00Z", "series": {"tvdbId": 433161}}]
    monkeypatch.setattr(web, "read_config", lambda: {"series": {}})
    monkeypatch.setattr(web.sonarr_sync, "broadcast_plans", lambda config: [({"tvdbId": 433161}, [], {5: None})])
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: sonarr)
    monkeypatch.setattr(web.sonarr_sync, "broadcast_episodes", lambda config, start, end, plans: own)
    monkeypatch.setattr(web, "latest_runs", lambda: {})
    monkeypatch.setattr(web, "describe_episode", lambda ep, *a, **k: {"id": ep["id"]})

    class Request:
        query = {"start": "2026-10-12", "days": "1"}
    shown = json.loads(asyncio.run(web.calendar(Request())).body)
    assert sorted(e["id"] for e in shown) == [3, 5]
def test_a_check_of_chosen_series_leaves_the_others_finds(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    ladder = {"name": "HEVC first", "steps": [{"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
                                              {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]}
    (tmp_path / "config.yaml").write_text("series:\n  1: {service: X, title: a, ladder: HEVC first}\n  2: {service: X, title: b, ladder: HEVC first}\n")
    config = sync.read_file()
    config["quality_ladders"] = [ladder]
    monkeypatch.setattr(sync, "read_file", lambda: config)
    series = {1: {"id": 7, "tvdbId": 1, "title": "One"}, 2: {"id": 8, "tvdbId": 2, "title": "Two"}}
    avc = {"resolution": "1920x1080", "videoCodec": "h264"}
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: series)
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: [{"id": p["seriesId"], "seasonNumber": 1, "episodeNumber": 1, "hasFile": True,
                        "episodeFileId": 70 + p["seriesId"], "episodeFile": {"id": 70 + p["seriesId"], "mediaInfo": avc}}])
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out: {"service": "X", "title_id": "t", "wanted": [wanted]})
    asked = []
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder: asked.append(show["title"]) or
                        [{"title": {"season": 1, "number": 1}, "video": [{"height": 1080, "codec": "HEVC", "range": "SDR"}]}])
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    web.scan_upgrades()
    first = web.read_json(web.UPGRADES_FILE, {})
    assert asked == ["a", "b"] and {i["tvdbId"] for i in first["items"]} == {1, 2}
    web.scan_upgrades("", {2})  # asked afresh although the answer is kept; series 1 is not asked and stays listed
    after = web.read_json(web.UPGRADES_FILE, {})
    assert asked == ["a", "b", "b"] and {i["tvdbId"] for i in after["items"]} == {1, 2} and after["checked"] == first["checked"]
    assert list(after["series_checked"]) == ["2"]  # its card says when it was checked on its own
    assert first["scanned"] == [1, 2] and after["scanned"] == [1, 2]  # Episodes goes by Upgrades for these only
    web.scan_upgrades()
    assert web.read_json(web.UPGRADES_FILE, {})["series_checked"] == {}  # a full check: the header's date holds for all


def test_tvdb_titles_keep_only_true_translations(tmp_path, monkeypatch):
    # TheTVDB's titles in French, as Sonarr 5 reads them (SkyHook): an episode not translated yet comes in English
    # (Ted Lasso's new season): kept, it would contradict a French service's own title and the episode would be taken
    # for another one
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.sonarr_sync.SETTINGS["country"] = "FR"
    episode = lambda s, n, title: {"seasonNumber": s, "episodeNumber": n, "title": title}
    shows = {"fra": [episode(1, 1, "Le pilote"), episode(4, 1, "Home"), episode(4, 2, None)],
             "eng": [episode(1, 1, "Pilot"), episode(4, 1, "Home"), episode(4, 2, "Away")]}
    asked = []

    class Answer:
        def __init__(self, lang): self.lang = lang
        def raise_for_status(self): pass
        def json(self): return {"episodes": shows[self.lang]}
    monkeypatch.setattr(web.requests, "get", lambda url, **k: asked.append(url) or Answer(url.split("/")[-3]))
    assert web.tvdb_titles(383203) == {"S01E01": "Le pilote"}  # Home is English on both: not a French title
    assert asked[0] == "https://skyhook.sonarr.tv/v2/tvdb/shows/fra/383203/official"
    assert web.tvdb_titles(383203) == {"S01E01": "Le pilote"} and len(asked) == 2  # kept a week
    monkeypatch.setattr(web.time, "sleep", lambda s: None)
    shows["fra"] = [episode(1, 1, None)]  # SkyHook answering without its titles: asked once more, nothing kept
    assert web.tvdb_titles(447183) == {} and asked[-2:] == [asked[-1]] * 2 and "447183:fra:skyhook" not in web.read_json(web.TVDB_TITLES, {})


def test_upgrades_ask_the_service_for_the_episode_its_title_found():
    from unshacklarr import web
    # 24 Hours in Police Custody: Channel 4 numbers apart, its listing kept by Episodes (or the sync)
    show = {"service": "ALL4", "title": "https://c4/24-hours"}
    serie = {"tvdbId": 286362}
    lists = {"286362": {"service": "ALL4", "title": "https://c4/24-hours", "available": {
        "501": {"service": "S02E10", "name": "A Moment of Madness", "match": "title", "same": True},     # Sonarr's S05E01
        "13": {"service": "S04E01", "name": "The Murder of Rikki Neave - Part 1", "match": "title", "same": True},  # Sonarr's S00E13
        "601": {"service": "S06E01", "name": "Sex and Corruption", "match": "title", "same": True},
        "801": {"service": "S03E02", "name": "The Secret Network: Part One", "match": "title"}}, "v": 2}}  # close, not the very title
    ep = lambda id_, s, n: {"id": id_, "seasonNumber": s, "episodeNumber": n}
    assert web.upgrade_number(lists, serie, show, ep(501, 5, 1)) == "S02E10"  # found by its title, under another number
    assert web.upgrade_number(lists, serie, show, ep(801, 8, 1)) == "S08E01"  # a close title only: by its number (#12)
    assert web.upgrade_number(lists, serie, show, ep(401, 4, 1)) is None  # its number is another episode's: not asked
    assert web.upgrade_number(lists, serie, show, ep(601, 6, 1)) == "S06E01"
    assert web.upgrade_number(lists, serie, show, ep(701, 7, 2)) == "S07E02"  # nothing says otherwise: its number
    assert web.upgrade_number({}, serie, show, ep(401, 4, 1)) == "S04E01"  # no listing: as before
    other = {"286362": {**lists["286362"], "title": "https://c4/another"}}
    assert web.upgrade_number(other, serie, show, ep(401, 4, 1)) == "S04E01"  # a listing of another URL: as before
    # by mj23au: a long series whose old seasons the service no longer has: not in its last listing, not asked
    titled = {"286362": {**lists["286362"], "titles": [{"key": "S06E01"}, {"key": "S07E02"}, {"key": "S08E01"}]}}
    assert web.upgrade_number(titled, serie, show, ep(301, 3, 1)) is None
    assert web.upgrade_number(titled, serie, show, ep(701, 7, 2)) == "S07E02"
    assert web.upgrade_number({"286362": {**titled["286362"], "titles": []}}, serie, show, ep(301, 3, 1)) == "S03E01"  # none listed
    # a listing kept by 1.4.0 (no "v"): its title matches can't tell a very title, so the episode goes by its number
    old = {"286362": {k: v for k, v in lists["286362"].items() if k != "v"}}
    assert web.upgrade_number(old, serie, show, ep(401, 4, 1)) == "S04E01"
    assert web.upgrade_number(old, serie, show, ep(501, 5, 1)) == "S05E01"


def test_a_diagnostic_shows_no_address_folder_or_account(tmp_path, monkeypatch):
    # Pasted in a public issue: the other Sonarrs' and servers' addresses, the S3 account and folders stay out
    import json
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    (tmp_path / "r1.json").write_text(json.dumps({"tvdbId": 1, "series": "Show", "sxxeyy": "S01E01",
                                                   "setup": {"via": "nas (10.0.0.5)"}}))
    config = {"series": {1: {"service": "X", "options": {"--proxy": "http://***@10.0.0.9:3128"},
                             "sonarrs": {"sonarr-4k": {"options": {"--proxy": "http://10.0.0.9:3129"}}}}},
              "settings": {"sonarrs": [{"name": "sonarr-4k", "url": "https://sonarr4k.example.org",
                                        "library_sonarr_root": "/PrivateNAS/TV", "library_local_root": "/library"}],
                                         "backends": [{"name": "nas", "url": "http://10.0.0.5:8786"}],
                                         "backup_remote_user": "AKIAIOSFODNN7EXAMPLE", "backup_remote_bucket": "my-bucket",
                                         "downloads": "/data/downloads", "library_4k_root": "/media/4k", "country": "GB"}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web, "public_config", lambda c: c)
    text = web.diagnostic("r1")
    for private in ("sonarr4k.example.org", "10.0.0.5", "AKIA", "my-bucket", "/data/downloads", "/media/4k",
                    "/PrivateNAS", "/library", "10.0.0.9"):  # another Sonarr's library folders, a proxy's host
        assert private not in text, private
    assert "sonarr-4k" in text and '"nas"' in text and "GB" in text



def test_an_unreachable_serve_is_said_at_once_for_a_minute(tmp_path):
    from unshacklarr.backend import Unshackle, UnshackleError
    serve, asked = Unshackle(tmp_path), []

    def call(method, path, **kw):
        asked.append(path)
        raise UnshackleError("unshackle serve is unreachable at http://nas:8786: timed out")
    serve.call = call
    for _ in range(3):  # the page's state asks three times: the connection is waited for once
        assert _raises(serve.services, UnshackleError)
    assert asked == ["/api/services"]
    serve.configure({})  # settings saved: asked again at once
    assert _raises(serve.services, UnshackleError) and len(asked) == 2


def test_sonarr_specials_are_found_in_the_services_seasons_by_title_and_part():
    from unshacklarr.web import match_by_title, same_title
    # 24 Hours in Police Custody: TVDB keeps the new episodes as specials, "(1)" and "(2)"; Channel 4 numbers them
    # in seasons of its own, "- Part 1" and "- Part 2"
    service = [{"season": 4, "number": 21, "name": "The Ambush - Part 1"}, {"season": 4, "number": 22, "name": "The Ambush - Part 2"},
               {"season": 5, "number": 9, "name": "Burying Horror"}, {"season": 4, "number": 16, "name": "The Secret Network"}]
    sonarr = [{"id": 45, "seasonNumber": 0, "episodeNumber": 45, "title": "The Ambush (1)", "airDate": "2026-08-30"},
              {"id": 46, "seasonNumber": 0, "episodeNumber": 46, "title": "The Ambush (2)", "airDate": "2026-09-06"},
              {"id": 42, "seasonNumber": 0, "episodeNumber": 42, "title": "Burying Horror", "airDate": "2026-01-27"},
              {"id": 40, "seasonNumber": 0, "episodeNumber": 40, "title": "The Secret Network", "airDate": "2026-01-13"}]
    found = match_by_title(service, sonarr, [])
    assert {k: m["episodeId"] for k, m in found.items()} == {"S04E21": 45, "S04E22": 46, "S05E09": 42, "S04E16": 40}
    assert not same_title("a family vendetta part 2", "a family vendetta part 1")  # close, but another part


def test_a_year_in_brackets_is_not_a_part():
    from unshacklarr.web import plain_title, same_title
    assert plain_title("The Ambush (2)") == "the ambush part 2"
    assert plain_title("Christmas Special (2023)") == "christmas special 2023"  # a year, not part 2023
    assert same_title(plain_title("Christmas Special (2023)"), plain_title("Christmas Special 2023"))


def test_the_library_folders_are_browsed_and_checked(tmp_path, monkeypatch):
    # Add audio track: folders listed (names only, no file), and a real file of Sonarr's looked for with the two roots
    from unshacklarr import web
    (tmp_path / "tv" / "Show").mkdir(parents=True)
    (tmp_path / "tv" / "Show" / "S01E01.mkv").write_bytes(b"x")
    (tmp_path / "tv" / ".hidden").mkdir()
    listed = web.local_dirs(str(tmp_path / "tv"))
    assert listed["dirs"] == [str(tmp_path / "tv" / "Show")] and listed["parent"] == str(tmp_path)
    assert _raises(lambda: web.local_dirs("tv")) and _raises(lambda: web.local_dirs("/a/../b"))
    series = {1: {"id": 7, "path": "/data/tv/Show", "statistics": {"episodeFileCount": 1}}}
    monkeypatch.setattr(web.sonarr_sync, "sonarr_series", lambda wanted: series)
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: [{"path": "/data/tv/"}] if path == "rootfolder"
                        else [{"path": "/data/tv/Show/S01E01.mkv"}])
    asked = []
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: asked.append((path, p)) or
                        {"parent": "/", "directories": [{"name": "tv", "path": "/data/tv/"}]})
    assert web.sonarr_dirs("/data") == {"path": "/data", "parent": "/", "dirs": ["/data/tv"]}
    assert asked[0][0] == "filesystem?path=%2Fdata"  # Sonarr's own folder browser, as it sees them
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: [{"path": "/data/tv/"}] if path == "rootfolder"
                        else [{"path": "/data/tv/Show/S01E01.mkv"}])
    ok = web.library_check("/data/tv", str(tmp_path / "tv"))
    assert ok["roots"] == ["/data/tv"] and ok["ok"] is True and ok["local_path"] == str(tmp_path / "tv" / "Show" / "S01E01.mkv")
    missed = web.library_check("/data/tv", "/nowhere")
    assert missed["ok"] is False and missed["guess"] is None  # nowhere mounted holds it
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)  # a mount it may not read (/boot/efi on a CI runner): passed over, not an error
    monkeypatch.setattr(web, "LIBRARY_GUESSES", [str(locked)])
    assert web.library_check("/data/tv", "/nowhere")["guess"] is None
    locked.chmod(0o700)
    monkeypatch.setattr(web, "LIBRARY_GUESSES", [str(tmp_path / "tv")])  # the library mounted there: both folders found
    assert web.library_check("/data/tv", "/nowhere")["guess"] == {"sonarr_root": "/data/tv", "local_root": str(tmp_path / "tv")}
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: [{"path": "/Syno/Séries/"}, {"path": "/Syno/Dessins Animés/"}]
                        if path == "rootfolder" else [{"path": "/data/tv/Show/S01E01.mkv"}])
    assert web.library_check("", "")["common"] == "/Syno"  # several root folders: the one holding them all
    assert "has no series with a file" in web.library_check("/other", "/x")["why"]


def test_another_sonarr_reads_its_own_library(monkeypatch):
    from unshacklarr import web
    sync = web.sonarr_sync
    monkeypatch.setitem(sync.SETTINGS, "library_sonarr_root", "/tv")
    monkeypatch.setitem(sync.SETTINGS, "library_local_root", "/mnt/tv")
    four_k = {"name": "sonarr-4k", "library_sonarr_root": "/tv4k", "library_local_root": "/mnt/tv4k"}
    assert str(sync.library_file("/tv/Show/a.mkv")) == "/mnt/tv/Show/a.mkv"
    with sync.on_instance(four_k):
        assert str(sync.library_file("/tv4k/Show/a.mkv")) == "/mnt/tv4k/Show/a.mkv"
    with sync.on_instance({"name": "sonarr-2", "library_sonarr_root": "", "library_local_root": ""}):
        assert str(sync.library_file("/tv/Show/a.mkv")) == "/mnt/tv/Show/a.mkv"  # none of its own: the main one's
    assert _raises(lambda: web.check_library({"library_sonarr_root": "/tv4k"}, "sonarr-4k"))  # both or neither


def test_the_bell_answers_for_audio_from_another_source(tmp_path, monkeypatch):
    # Add audio track, a file from another source: added anyway, or the whole episode; once, then nothing waits
    import asyncio, json
    from unshacklarr import web
    sync = web.sonarr_sync
    monkeypatch.setattr(sync, "UPGRADES_FILE", tmp_path / "upgrades.json")
    monkeypatch.setattr(sync, "inbox_resolve", lambda key: None)
    started, threads = [], []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append((ids, kw)))
    monkeypatch.setattr(web.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: threads.append(args)})())

    class Request:
        def __init__(self, choice): self.match_info, self.choice = {"episode_id": "205"}, choice
        async def json(self): return {"choice": self.choice}
        can_read_body = True
    monkeypatch.setattr(web, "json_object", lambda request: request.json())
    sync.UPGRADES_FILE.write_text(json.dumps({"205": {"want": "fr", "asked": "2026-10-13T10:00:00+00:00"}}))
    asyncio.run(web.confirm_audio(Request("add")))
    assert threads == [(205, "fr", True)] and "asked" not in json.loads(sync.UPGRADES_FILE.read_text())["205"]
    assert _raises(lambda: asyncio.run(web.confirm_audio(Request("whole"))))  # answered already: nothing waits
    sync.UPGRADES_FILE.write_text(json.dumps({"205": {"want": "fr", "asked": "x"}}))
    asyncio.run(web.confirm_audio(Request("whole")))
    assert started == [([205], {"replace": True, "kind": "upgrade"})]


def test_a_flat_brand_page_is_matched_by_title_and_offered_no_season_map(tmp_path, monkeypatch):
    # By mj23au: Stacey Dooley on iPlayer (b048vy8l) is one flat page, 27 unnumbered one-offs as S01 and three as S02,
    # with no dates; Sonarr has ten seasons. The two-part titles differ only by their number (0.96 alike), the latest
    # seasons paired in order (9 as 1, 10 as 2) would send S10E01 to a 2014 programme, and the Source checks looked
    # by number only
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    names = {1: "Rape on Trial: Episode 1", 2: "Rape on Trial: Episode 2", 3: "Border Wars", 21: "Stalkers: Episode 1",
             22: "Stalkers: Episode 2", 26: "Meet the Shoplifters", 27: "Fallen Women"}
    service = [{"type": "episode", "season": 1, "number": n, "name": t, "date": None} for n, t in names.items()]
    service += [{"type": "episode", "season": 2, "number": n, "name": t, "date": None}
                for n, t in ((1, "Giving Up My Baby"), (2, "Young, Bright and on the Right"), (3, "Kids Selling Sex"))]
    ep = lambda id_, s, n, title, aired: {"id": id_, "seasonNumber": s, "episodeNumber": n, "title": title, "airDateUtc": aired, "hasFile": False}
    sonarr = [ep(81, 8, 1, "Stalkers: Episode 1", "2025-02-01T21:00:00Z"), ep(82, 8, 2, "Stalkers: Episode 2", "2025-02-08T21:00:00Z"),
              ep(91, 9, 1, "Rape on Trial: Episode 1", "2025-11-01T21:00:00Z"), ep(92, 9, 2, "Rape on Trial: Episode 2", "2025-11-08T21:00:00Z"),
              ep(93, 9, 3, "Meet the Shoplifters", "2026-01-10T21:00:00Z"), ep(101, 10, 1, "Fallen Women", "2026-09-20T21:00:00Z")]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "iP", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    found = web.probe_series({"service": "iP", "title": "https://www.bbc.co.uk/iplayer/episodes/b048vy8l"}, 1)
    av = found["available"]
    assert {i: av[i]["service"] for i in (81, 82, 91, 92, 93, 101)} == {81: "S01E21", 82: "S01E22", 91: "S01E01", 92: "S01E02",
                                                                       93: "S01E26", 101: "S01E27"}
    assert found["season_map"] == {}  # 9 as 1 and 10 as 2 is what the titles say it isn't
    assert web.suggest_season_map([{"season": 9, "air_date": "2025-11-01"}, {"season": 10, "air_date": "2026-09-20"}],
                                  service) == {10: 2, 9: 1}  # what was offered: the order fallback, kept for others
    checks = {c["sxxeyy"]: (c["service"], c["found"]) for c in found["checks"]}
    assert checks["S10E01"] == ("S01E27", True) and checks["S09E02"] == ("S01E02", True)  # by title, as the Episodes tab
    assert not web.same_title("rape on trial episode 1", "rape on trial episode 2")
    assert not web.same_title("christmas special 2023", "christmas special 2024")
    assert web.same_title("the ambush part 2", "the ambush part 2") and web.same_title("fallen women", "fallen women")


def test_a_season_on_a_page_of_its_own_is_listed_from_there(tmp_path, monkeypatch):
    # By mj23au: Has Fallen on SBS. Each page is listed for its own season; S02 isn't looked for on Paris's page (nor
    # offered a season map for it), and is found on Apollo's as its S01
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    listing = {"https://sbs/paris-has-fallen": [{"type": "episode", "season": 1, "number": n, "name": f"Episode {n}"} for n in range(1, 9)],
               "https://sbs/apollo-has-fallen": [{"type": "episode", "season": 1, "number": n, "name": f"Episode {n}"} for n in range(1, 9)]}
    monkeypatch.setattr(web, "list_titles", lambda show: listing[show["title"]])
    ep = lambda s, n: {"id": s * 100 + n, "seasonNumber": s, "episodeNumber": n, "title": f"{'Paris' if s == 1 else 'Apollo'} Has Fallen ({n})",
                       "airDateUtc": f"202{4 + s}-0{n % 9 + 1}-01T20:00:00Z", "hasFile": False}
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: [ep(s, n) for s in (1, 2) for n in range(1, 9)] if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    show = {"service": "SBS", "title": "https://sbs/paris-has-fallen", "season_pages": {2: {"url": "https://sbs/apollo-has-fallen"}}}
    found = web.probe_series(show, 1, "Has Fallen")
    assert found["available"][103]["service"] == "S01E03" and found["available"][203]["service"] == "S01E03"
    assert found["season_map"] == {} and found["pages"]["2"]["count"] == 8
    alone = web.probe_series({k: v for k, v in show.items() if k != "season_pages"}, 1, "Has Fallen")
    assert 203 not in alone["available"]  # without it, S02 was looked for on Paris's page: not there
    assert web.check_season_pages({"2": {"url": " https://sbs/apollo "}, 3: {"url": "u", "season": "1"}}, "x") == \
        {2: {"url": "https://sbs/apollo"}, 3: {"url": "u"}}
    import pytest
    with pytest.raises(web.web.HTTPBadRequest):
        web.check_season_pages({2: {"url": "two words"}}, "x")


def test_a_season_missing_from_the_page_is_offered_the_show_its_titles_name(tmp_path, monkeypatch):
    # By mj23au: Has Fallen's S02 is titled "Apollo Has Fallen (1)…(8)" in Sonarr and isn't on Paris's page; SBS has
    # "Apollo Has Fallen" as a show of its own, which the Episodes check offers. A season whose titles share no name
    # (each its own) is offered nothing, and the series' own page is never offered back
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    assert web.season_stem([f"Apollo Has Fallen ({n})" for n in range(1, 9)]) == "Apollo Has Fallen"
    assert web.season_stem(["Stalkers: Episode 1", "Stalkers: Episode 2", "Other"]) == "Stalkers"
    assert web.season_stem(["Pilot", "The Ride", "Homecoming"]) == ""  # titles of their own
    assert web.season_stem(["Episode 1", "Episode 2"]) == ""  # nothing left once numbered off
    listing = {"https://sbs/paris-has-fallen": [{"type": "episode", "season": 1, "number": n, "name": f"Episode {n}"} for n in range(1, 9)],
               "https://sbs/apollo-has-fallen": [{"type": "episode", "season": 1, "number": n, "name": f"Episode {n}"} for n in range(1, 9)]}
    searched = []

    class Serve:
        def call(self, method, path, json=None):
            searched.append(json["query"])
            return {"results": [{"id": "x", "url": "https://sbs/apollo-has-fallen", "title": "Apollo Has Fallen"},
                                {"id": "y", "url": "https://sbs/olympus", "title": "Olympus Has Fallen"}]}
    monkeypatch.setattr(web, "list_titles", lambda show: listing[show["title"]])
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: Serve())
    ep = lambda s, n, t: {"id": s * 100 + n, "seasonNumber": s, "episodeNumber": n, "title": t, "airDateUtc": f"202{4 + s}-01-0{n}T20:00:00Z", "hasFile": False}
    every = [ep(1, n, f"Paris Has Fallen ({n})") for n in range(1, 9)] + [ep(2, n, f"Apollo Has Fallen ({n})") for n in range(1, 9)]
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: every if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    show = {"service": "SBS", "title": "https://sbs/paris-has-fallen"}
    found = web.probe_series(show, 1, "Has Fallen", discover=True)
    assert found["page_suggest"] == {"2": {"url": "https://sbs/apollo-has-fallen", "name": "Apollo Has Fallen", "count": 8}}
    assert searched == ["Apollo Has Fallen"]  # S01, found on its page, is not searched for
    assert "page_suggest" not in web.probe_series(show, 1, "Has Fallen")  # the sync's own look: no searching
    with_page = web.probe_series({**show, "season_pages": {2: {"url": "https://sbs/apollo-has-fallen"}}}, 1, "Has Fallen", discover=True)
    assert with_page["page_suggest"] == {} and with_page["available"][203]["service"] == "S01E03"


def test_a_title_close_to_two_is_the_one_without_its_own_and_a_last_part_finds_a_short_title():
    # By mj23au: Stacey Dooley on iPlayer. "Back on the Psych Ward" fits Sonarr's "Back in the Psych Ward" and "On the
    # Psych Ward", but the latter is iPlayer's own "On the Psych Ward": the former it is. "Investigates: Sex in Strange
    # Places: Brazil" is Sonarr's "Brazil" by its last part; a numbered last part ("Episode 2") never is
    from unshacklarr.web import match_by_title
    service = [{"season": 1, "number": 17, "name": "On the Psych Ward"}, {"season": 1, "number": 18, "name": "Back on the Psych Ward"},
               {"season": 1, "number": 5, "name": "Investigates: Sex in Strange Places: Brazil"},
               {"season": 1, "number": 6, "name": "Investigates: Sex in Strange Places: Russia"},
               {"season": 1, "number": 9, "name": "Rape on Trial: Episode 2"}]
    sonarr = [{"id": 25, "seasonNumber": 0, "episodeNumber": 25, "title": "On the Psych Ward"},
              {"id": 26, "seasonNumber": 0, "episodeNumber": 26, "title": "Back in the Psych Ward"},
              {"id": 72, "seasonNumber": 7, "episodeNumber": 2, "title": "Brazil"}, {"id": 73, "seasonNumber": 7, "episodeNumber": 3, "title": "Russia"},
              {"id": 99, "seasonNumber": 9, "episodeNumber": 9, "title": "Episode 2"}]
    found = {k: m["episodeId"] for k, m in match_by_title(service, sonarr, []).items()}
    assert found == {"S01E17": 25, "S01E18": 26, "S01E05": 72, "S01E06": 73}  # nothing for "Episode 2"


def test_season_titles_and_finales_reach_the_page():
    from datetime import datetime, timezone
    from unshacklarr import web
    s = {"id": 1, "tvdbId": 2, "title": "Docs", "seasons": [{"seasonNumber": 2026, "title": "Storyville"}, {"seasonNumber": 2025}]}
    assert web.series_entry(s)["seasonTitles"] == {"2026": "Storyville"}
    assert "seasonTitles" not in web.series_entry({**s, "seasons": [{"seasonNumber": 1}]})  # none named: nothing sent
    ep = {"id": 5, "series": {"tvdbId": 2, "title": "Docs"}, "seasonNumber": 1, "episodeNumber": 8, "finaleType": "season"}
    shown = web.describe_episode(ep, {"series": {}}, datetime.now(timezone.utc), all_series=True)
    assert shown["finale"] == "season"


def test_words_alike_in_two_languages_do_not_make_a_service_speak_ours(tmp_path, monkeypatch):
    # Shifting Gears on a French Disney+, English titles in Sonarr: Jimmy, Danger, Surprise meet on both sides, yet
    # under the same numbers most titles differ; each episode is then there by its number, not "another episode"
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    fr = ["Restauration", "Aménagements", "Travail", "Deuil", "Jimmy", "La Saint-Valentin", "Pique-nique", "Carrière", "Oursons", "Baiser"]
    en = ["Restoration", "Accommodations", "Job", "Grief", "Jimmy", "Valentine's", "Picnic", "Career", "Gummies", "Kiss"]
    fr2 = ["Secret", "Rivalité", "Passion", "Danger", "Retraite", "Voisins", "Fierté", "Dette", "Courses", "Mariage", "Héritage", "Oncle Sam", "Surprise"]
    en2 = ["Secret", "Rivalry", "Passion", "Danger", "Retirement", "Neighbors", "Pride", "Debt", "Errands", "Wedding", "Legacy", "Uncle Sam", "Surprise"]
    service = [{"type": "episode", "season": s, "number": i + 1, "name": n} for s, names in ((1, fr), (2, fr2)) for i, n in enumerate(names)]
    sonarr = [{"id": s * 100 + i + 1, "seasonNumber": s, "episodeNumber": i + 1, "title": n} for s, names in ((1, en), (2, en2)) for i, n in enumerate(names)]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "DSNP", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})
    found = web.probe_series({"service": "DSNP", "title": "x"}, 1)["available"]
    assert found[102] == {"service": "S01E02", "name": "Aménagements"}  # by its number: no longer "not on Disney+"
    assert len(found) == 23


def test_upgrades_are_checked_by_themselves_their_answers_spread_and_a_new_series_checked_once(tmp_path, monkeypatch):
    # by mj23au: a full check every upgrade_check_days, answers kept up to upgrade_recheck_spread % less, so they come due
    # over several checks; a series set up with files on disk checked once at its Save (upgrade_check_new)
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync

    monkeypatch.setitem(sync.SETTINGS, "upgrade_recheck_spread", 0)
    assert web.kept_days(5, 30) == 30
    monkeypatch.setitem(sync.SETTINGS, "upgrade_recheck_spread", 25)
    kept = [web.kept_days(i, 30) for i in range(200)]
    assert all(22.5 <= k <= 30 for k in kept) and kept == [web.kept_days(i, 30) for i in range(200)]  # fixed per episode
    assert min(kept) < 24 and max(kept) > 29  # spread over the range, not all the same day

    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 10, 14, tzinfo=timezone.utc)
    monkeypatch.setattr(sync, "SONARRS", {"sonarr-4k": {"name": "sonarr-4k", "quality_ladder": "4K"},
                                          "unset": {"name": "unset", "quality_ladder": ""}})
    monkeypatch.setitem(sync.SETTINGS, "upgrade_check_days", 7)
    assert web.upgrade_check_due(now) == [("", set()), ("sonarr-4k", set())]  # never checked; a Sonarr without a ladder waits
    web.write_atomic(web.upgrades_file(""), json.dumps({"checked": now.isoformat(), "items": []}))
    web.write_atomic(web.upgrades_file("sonarr-4k"), json.dumps({"checked": (now - timedelta(days=6)).isoformat(), "items": []}))
    assert web.upgrade_check_due(now) == []
    assert web.upgrade_check_due(now + timedelta(days=1)) == [("sonarr-4k", set())]
    web.upgrade_pending.add(42)
    assert web.upgrade_check_due(now) == [("", {42}), ("sonarr-4k", {42})]  # the series set up, in each Sonarr
    monkeypatch.setitem(sync.SETTINGS, "upgrade_check_days", 0)
    assert web.upgrade_check_due(now + timedelta(days=99)) == [("", {42}), ("sonarr-4k", {42})]  # 0: only when clicked

    scans = []
    monkeypatch.setattr(web, "scan_upgrades", lambda name="", only=None: (scans.append((name, only)), web.upgrade_scan.update(running=False)))
    web.run_scheduled_upgrades(now)
    assert scans == [("", {42}), ("sonarr-4k", {42})] and not web.upgrade_pending
    web.run_scheduled_upgrades(now)
    assert len(scans) == 2  # nothing due, nothing asked

    # Settings: checked more often than answers are kept, else each check would ask every episode again
    assert _raises(lambda: web.check_settings({"upgrade_check_days": 30, "upgrade_recheck_days": 30}, {}))
    saved = web.check_settings({"upgrade_check_days": 7, "upgrade_recheck_days": 90, "upgrade_recheck_spread": 40,
                                "upgrade_check_new": True}, {})
    assert (saved["upgrade_check_days"], saved["upgrade_recheck_days"], saved["upgrade_recheck_spread"], saved["upgrade_check_new"]) == (7, 90, 40, True)
    assert web.check_settings({"upgrade_check_days": 0, "upgrade_recheck_days": 30}, {})["upgrade_check_days"] == 0
    assert _raises(lambda: web.check_settings({"upgrade_recheck_spread": 95}, {}))
    # answers kept 5 days from before the setting existed: a Save of anything else still goes through
    assert web.check_settings({"upgrade_recheck_days": 5}, {"upgrade_recheck_days": 5})["upgrade_check_days"] == 7
    assert _raises(lambda: web.check_settings({"upgrade_recheck_days": 5, "upgrade_check_days": 6}, {"upgrade_recheck_days": 5}))

    # the series set up at this Save: a service and a page now, not before, and not left out of Upgrades
    was = {1: {"service": "X", "title": "t"}, 2: {"service": "X", "title": ""}}
    now_series = {1: {"service": "X", "title": "t"}, 2: {"service": "X", "title": "u"}, 3: {"service": "Y", "title": "v"},
                  4: {"service": "Y", "title": "w", "skip_upgrades": True}, 5: {"service": "", "title": ""}}
    assert web.newly_set_up(now_series, was) == {2, 3}


def test_a_ladder_picks_the_video_over_the_bitrate_options(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    sync = importlib.reload(unshacklarr.sync)
    ladder = {"name": "L", "steps": [{"codec": "HEVC", "range": "DV", "min": 2160, "max": 0},
                                     {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080, "max_kbps": 6000}]}
    config = {"quality_ladders": [ladder], "settings": {}}
    show = {"service": "ATV", "title": "t", "ladder": "L"}
    tracks = [{"height": 1080, "codec": "HEVC", "range": "SDR", "bitrate": b} for b in (5100, 5900, 9000)]
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None: [{"video": tracks}])
    request = {"service": "ATV", "title_id": "t", "wanted": ["S01E01"], "quality": [1080], "vbitrate_range": "5000-5200"}
    assert sync.apply_ladder(show, config, request) == 2  # no 4K: the 1080p step, 9000 kbps over its cap
    assert request["vbitrate_range"] == "0-6000" and request["quality"] == [1080]
    tracks.append({"height": 2160, "codec": "HEVC", "range": "DV", "bitrate": 16000})
    request = {"service": "ATV", "title_id": "t", "wanted": ["S01E01"], "vbitrate_range": "5000-5200"}
    assert sync.apply_ladder(show, config, request) == 1 and "vbitrate_range" not in request  # 4K: the options' cap would keep it out
    assert sync.step_label(ladder["steps"][1]) == "1080p HEVC SDR up to 6000 kbps"


def test_a_download_keeps_the_services_best_as_its_upgrades_answer(tmp_path, monkeypatch):
    # by mj23au: what the ladder just read for a download is the episode's answer; the file Sonarr adds after it
    # takes it, so Upgrades doesn't ask the service again for upgrade_recheck_days; an older file doesn't
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    from datetime import datetime, timedelta, timezone

    ladder = {"name": "L", "steps": [{"codec": "HEVC", "min": 1080, "max": 1080}, {"codec": "AVC", "min": 1080, "max": 1080}]}
    (tmp_path / "config.yaml").write_text("series:\n  1: {service: X, title: t, ladder: L}\n")
    config = sync.read_file()
    config["quality_ladders"] = [ladder]
    monkeypatch.setattr(sync, "read_file", lambda: config)
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None: [{"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]}])
    request = {"service": "X", "title_id": "t", "wanted": ["S01E01"]}
    assert sync.apply_ladder(config["series"][1], config, {**request, "remote": True}) == 2  # --remote lists its tracks too
    assert sync.apply_ladder(config["series"][1], config, request) == 2  # the service's best now: step 2
    sync.note_download_answer(11, config["series"][1], config)
    seen = web.read_json(web.upgrades_seen_file(), {})["11"]
    assert seen["download"] and seen["file"] is None and seen["item"] is None

    then = datetime.fromisoformat(seen["checked"])
    assert web.download_answer_fits(seen, (then + timedelta(minutes=40)).isoformat().replace("+00:00", "Z"))
    assert not web.download_answer_fits(seen, (then - timedelta(days=3)).isoformat())  # the file it had before
    assert not web.download_answer_fits(seen, (then + timedelta(days=5)).isoformat())  # one from elsewhere, later
    assert not web.download_answer_fits(seen, "")

    series = {1: {"id": 7, "tvdbId": 1, "title": "Show"}}
    added = (then + timedelta(minutes=40)).isoformat()
    files = [{"id": 70, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}, "dateAdded": added},
             {"id": 71, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}, "dateAdded": "2020-01-01T00:00:00Z"}]
    eps = [{"id": 11, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 70},
           {"id": 12, "seasonNumber": 1, "episodeNumber": 2, "hasFile": True, "episodeFileId": 71}]
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: series)
    by_id = lambda: {f["id"]: f for f in files}  # Sonarr's episodes with their files, in one call
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: files if path == "episodefile" else
                        [{**e, "episodeFile": by_id().get(e["episodeFileId"])} for e in eps])
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out: {"service": "X", "title_id": "t", "wanted": [wanted]})
    asked = []
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None: asked.append(request["wanted"]) or
                        [{"title": {"season": 1, "number": int(w[-2:])}, "video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]} for w in request["wanted"]])
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    web.scan_upgrades()
    assert asked == [["S01E02"]]  # S01E01 is answered by its download; S01E02, an old file, is asked
    kept = web.read_json(web.upgrades_seen_file(), {})["11"]
    assert kept["file"] == 70 and "download" not in kept  # now the file's own answer, gone with a new file as any other

    # an episode the service leaves out of its answer is kept as such, not asked at every check
    files.append({"id": 72, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}, "dateAdded": "2020-01-01T00:00:00Z"})
    eps.append({"id": 13, "seasonNumber": 1, "episodeNumber": 3, "hasFile": True, "episodeFileId": 72})
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None: asked.append(request["wanted"]) or [])
    web.scan_upgrades()
    assert asked[-1] == ["S01E03"] and web.read_json(web.upgrades_seen_file(), {})["13"]["absent"]
    web.scan_upgrades()
    assert asked[-1] == ["S01E03"] and len(asked) == 2  # kept: not asked again


def test_a_replaced_episode_leaves_upgrades_for_good_and_a_check_asked_while_one_runs_is_refused(tmp_path, monkeypatch):
    # by mj23au: Slow Horses' 4K finds stayed listed after their replace, once the history no longer held it
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    items = [{"tvdbId": 372264, "sxxeyy": "S02E05"}, {"tvdbId": 372264, "sxxeyy": "S02E06"}]
    web.write_atomic(web.upgrades_file("sonarr-4k"), json.dumps({"checked": "2026-10-08T00:55:36+00:00", "items": items}))
    web.write_atomic(web.upgrades_file(""), json.dumps({"checked": "2026-10-08T00:55:36+00:00", "items": items}))
    sync.drop_upgrade_find("sonarr-4k", 372264, "S02E05")
    assert web.read_json(web.upgrades_file("sonarr-4k"), {})["items"] == items[1:]
    assert web.read_json(web.upgrades_file(""), {})["items"] == items  # the main Sonarr's own finds stay
    assert web.read_json(web.upgrades_file("sonarr-4k"), {})["checked"] == "2026-10-08T00:55:36+00:00"

    run = sync.EpisodeRun.__new__(sync.EpisodeRun)  # a run's end: downloaded takes the find off, a failure doesn't
    dropped = []
    monkeypatch.setattr(sync, "drop_upgrade_find", lambda *a: dropped.append(a))
    run.id, run.card = "x", {"instance": "sonarr-4k", "tvdbId": 372264, "sxxeyy": "S02E06"}
    run.log = type("L", (), {"close": lambda self: None})()
    monkeypatch.setattr(run, "fold_checks", lambda: None, raising=False)
    monkeypatch.setattr(run, "save", lambda: None, raising=False)
    monkeypatch.setattr(sync, "prune_runs", lambda: None)
    run.finish("failed")
    run.finish("downloaded")
    assert dropped == [("sonarr-4k", 372264, "S02E06")]

    import asyncio
    class Req:
        match_info, can_read_body = {"action": "check"}, False
    monkeypatch.setitem(web.upgrade_scan, "running", True)
    monkeypatch.setitem(web.upgrade_scan, "series", "Bake Off")
    assert _raises(lambda: asyncio.run(web.upgrades_action(Req())), web.web.HTTPConflict)


def test_an_upgrades_check_with_serve_down_keeps_its_finds_and_is_tried_again(tmp_path, monkeypatch):
    # a check while unshackle serve is down: the episode's last find stays listed, the check isn't dated (the
    # scheduled one tries again at the next hourly look), and a series set up since stays waiting for its own
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    from datetime import datetime, timedelta, timezone
    (tmp_path / "config.yaml").write_text("series:\n  1: {service: X, title: t, ladder: L}\n")
    config = sync.read_file()
    config["quality_ladders"] = [{"name": "L", "steps": [{"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
                                                         {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]}]
    monkeypatch.setattr(sync, "read_file", lambda: config)
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: {1: {"id": 7, "tvdbId": 1, "title": "Show"}})
    eps = [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 70,
            "episodeFile": {"id": 70, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}}}]
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: eps)
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out: {"service": "X", "title_id": "t", "wanted": [wanted]})
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    monkeypatch.setattr(sync, "list_tracks", lambda *a: [{"title": {"season": 1, "number": 1}, "video": [{"height": 1080, "codec": "HEVC", "range": "SDR"}]}])
    assert web.scan_upgrades() is True
    first = web.read_json(web.upgrades_file(""), {})
    assert [i["sxxeyy"] for i in first["items"]] == ["S01E01"]
    seen = web.read_json(web.upgrades_seen_file(""), {})
    seen["1"]["checked"] = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()  # its answer is due again
    web.write_atomic(web.upgrades_seen_file(""), json.dumps(seen))

    def down(*a):
        raise sync.UnshackleError("unshackle serve is unreachable at http://serve: Connection refused")
    monkeypatch.setattr(sync, "list_tracks", down)
    monkeypatch.setitem(sync.SETTINGS, "upgrade_check_days", 7)
    web.upgrade_pending.add(1)
    web.run_scheduled_upgrades(datetime.now(timezone.utc) + timedelta(days=8))
    last = web.read_json(web.upgrades_file(""), {})
    assert [i["sxxeyy"] for i in last["items"]] == ["S01E01"] and last["checked"] == first["checked"]
    assert web.upgrade_pending == {1}  # not forgotten: nothing could be asked
    web.upgrade_pending.clear()


def test_another_sonarr_gets_its_copy_at_the_release_time_too(tmp_path, monkeypatch):
    # By mj23au's #10 list ("release-time bursts ... main Sonarr only"): at a series' release time, a 4K Sonarr that
    # has the series and misses the episode gets its own try, with its own episode id, not at the next sync. A Sonarr
    # with no ladder chosen, or a library switched off for the series, gets nothing; a failed 4K try leaves the main's
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 10, 16, 21, 5, tzinfo=timezone.utc)
    four_k = {"name": "4k", "url": "http://4k", "api_key": "", "quality_ladder": "4K"}
    monkeypatch.setitem(sync.SONARRS, "4k", four_k)
    show = {"service": "X", "title": "t", "release_time": "21:00"}
    monkeypatch.setattr(web, "read_config", lambda: {"series": {7: show}})
    ids = {"": 501, "4k": 9501}  # the same episode, each Sonarr its own id

    def calendar(config, start, end):
        name = (sync.instance() or {}).get("name", "")
        return [{"id": ids[name], "series": {"tvdbId": 7, "title": "S"}, "seasonNumber": 1, "episodeNumber": 1,
                 "hasFile": False, "airDateUtc": "2026-10-16T21:00:00Z"}]
    monkeypatch.setattr(web, "calendar_episodes", calendar)
    monkeypatch.setattr(sync, "release_slot", lambda show, ep: now - timedelta(minutes=2))
    assert web.due_releases(now) == [501] and web.due_releases(now, four_k) == [9501]
    assert web.due_releases(now, {**four_k, "quality_ladder": ""}) == []  # no ladder chosen: nothing for it
    show["sonarrs"] = {"4k": {"off": True}}
    assert web.due_releases(now, four_k) == []  # that library switched off for the series
    sync.RUNS_DIR.mkdir(parents=True)
    (sync.RUNS_DIR / "20261016-210100-000001-7-S01E01.json").write_text(json.dumps(
        {"id": "20261016-210100-000001-7-S01E01", "episodeId": 9501, "instance": "4k", "kind": "burst", "outcome": "failed",
         "started": datetime.now(timezone.utc).isoformat(), "ended": datetime.now(timezone.utc).isoformat()}))
    web.cards_read = (0, [])
    assert web.burst_failed(9501, "4k") and not web.burst_failed(9501)  # the 4K copy's failure is its own


def test_unshacklarrs_key_is_allowed_unshackle_6s_proxies_in_its_yaml(tmp_path):
    # Unshackle 6: serve.users.<key>.server_proxy; a key serve listed by itself gets what serve gives it (its devices);
    # the rest of the file stays as it was, and Unshackle 5 reads it as before (users with devices, an extra field)
    from unshacklarr import cdm
    import yaml
    text = "# my config\ncdm:\n  default: l3  # a comment kept\nserve:\n  api_secret: abc\n  host: 0.0.0.0\ndl:\n  sub_format: srt\n"
    new = cdm.allow_proxies(text, "abc", ["l3"], ["sl2000"])
    after = yaml.safe_load(new)
    assert after["serve"]["users"]["abc"] == {"devices": ["l3"], "playready_devices": ["sl2000"], "username": "api_user", "admin": True,
                                              "server_cdm": True, "server_vault": True, "server_accounts": True, "server_proxy": True}
    assert after["serve"]["api_secret"] == "abc" and after["dl"] == {"sub_format": "srt"}
    assert new.startswith("# my config\ncdm:\n  default: l3  # a comment kept\n")  # the other lines as they were
    again = cdm.allow_proxies(new, "abc", ["l3", "new"], [])
    assert yaml.safe_load(again) == after  # an entry already there keeps its devices, only server_proxy set
    mine = "serve:\n  users:\n    abc:\n      devices: [l1]\n      username: me\n"
    assert yaml.safe_load(cdm.allow_proxies(mine, "abc", ["l3"], []))["serve"]["users"]["abc"] == {"devices": ["l1"], "username": "me", "server_proxy": True}


def test_the_cdm_option_offers_the_devices_unshackle_has(tmp_path, monkeypatch):
    # --cdm (Unshackle 6) names a device: the page offers those Unshackle has, its files and its remote CDMs; the
    # options serve alone takes stay out of the command shown
    from unshacklarr import web, options
    (tmp_path / "WVDs").mkdir()
    (tmp_path / "PRDs").mkdir()
    (tmp_path / "WVDs" / "my_l3.wvd").write_bytes(b"x")
    (tmp_path / "PRDs" / "my_sl2000.prd").write_bytes(b"x")
    (tmp_path / "unshackle.yaml").write_text("remote_cdm:\n  - name: decrypt_labs\n    host: https://x\n")
    monkeypatch.setattr(web, "cdm_paths", lambda: (tmp_path / "unshackle.yaml", tmp_path / "WVDs", tmp_path / "PRDs"))
    cdm_spec = next(s for s in web.dl_options() if s["flag"] == "--cdm")
    assert cdm_spec["choices"] == ["my_l3", "my_sl2000", "decrypt_labs"]
    monkeypatch.setattr(web, "cdm_paths", lambda: (_ for _ in ()).throw(web.UnshackleError("not mounted")))
    assert next(s for s in web.dl_options() if s["flag"] == "--cdm")["choices"] == []  # unseen: typed by hand
    line = options.command_line({"service": "NF", "title_id": "1", "wanted": ["S01E01"], "skip_subtitle_errors": True, "cdm": "my_l3"})
    assert line == "unshackle dl --cdm my_l3 NF 1 -w S01E01"


def test_orig_is_taken_in_the_accepted_audio_only():
    from unshacklarr import web
    assert web.check_audio_accept("orig, fr", "x") == "orig, fr"
    assert _raises(lambda: web.check_audio_accept("orig", "x", "subtitles"))
    assert _raises(lambda: web.check_audio_accept("all", "x"))


def test_the_api_takes_the_services_own_numbering_and_decides_the_audio_upgrade(tmp_path, monkeypatch):
    # Disney-Watch sends Disney+'s S04E05 ("Te défendre"), Bleach's S17E45 in Sonarr; Sonarr's own S04E05 is another
    # episode. "numbering": "service" finds S17E45 by the series' last listing; "audio": "fr" lets Unshacklarr decide:
    # no file, a download; a file with French, the service's again; a file without, the audio upgrade setting
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    show = {"service": "DSNP", "title": "https://dsnp/bleach"}
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}, "series": {74796: show}})
    web.write_atomic(web.SERVICE_LISTS, json.dumps({"74796": {"service": "DSNP", "title": "https://dsnp/bleach", "v": 2, "available": {
        "84659": {"service": "S04E05", "name": "TE DÉFENDRE", "match": "title", "same": True},
        "84700": {"service": "S04E06", "name": "X", "match": "title"}}}}))  # a close title only: not taken
    eps = {45063: {"id": 45063, "seasonNumber": 4, "episodeNumber": 5, "hasFile": False},
           84659: {"id": 84659, "seasonNumber": 17, "episodeNumber": 45, "hasFile": True, "episodeFile": {"mediaInfo": {"audioLanguages": "jpn"}}},
           84660: {"id": 84660, "seasonNumber": 17, "episodeNumber": 46, "hasFile": True, "episodeFile": {"mediaInfo": {"audioLanguages": "jpn/fre"}}},
           84661: {"id": 84661, "seasonNumber": 17, "episodeNumber": 47, "hasFile": False}}
    show["episode_map"] = {"S17E46": "S04E06", "S17E47": "S04E07"}
    web.write_config({**web.read_config(), "series": {74796: show}})

    def sonarr_get(path, **p):
        if path == "series":
            return [{"id": 9}]
        if "episodeIds" in p:
            return [eps[i] for i in p["episodeIds"]]
        return list(eps.values())
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", sonarr_get)
    started, added = [], []
    monkeypatch.setattr(web, "run_sync", lambda ids, **k: started.append((ids, k.get("replace", False), k.get("kind"))))
    monkeypatch.setattr(web, "add_audio_soon", lambda i, lang: added.append((i, lang)))
    found, missing = web.sonarr_codes_of_service(74796, ["S04E05", "S04E06", "S04E07", "S09E09"])
    assert found == {"S04E05": "S17E45", "S04E06": "S17E46", "S04E07": "S17E47"} and missing == ["S09E09"]

    async def go():
        async with TestClient(TestServer(web.app)) as browser:
            page = {"X-Unshackle": "1"}
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            key = (await (await browser.post("/api/api-key/new", json={"password": "password1"}, headers=page)).json())["key"]
            api = {"X-Api-Key": key}
            r = await browser.post("/api/v1/downloads", headers=api, json={"tvdbId": 74796, "episodes": ["S04E05", "S04E06", "S04E07"],
                                                                           "numbering": "service", "audio": "fr"})
            assert r.status == 200 and (await r.json())["queued"] == 3
            r = await browser.post("/api/v1/downloads", headers=api, json={"tvdbId": 74796, "episodes": ["S09E09"], "numbering": "service"})
            assert r.status == 404 and "DSNP's S09E09" in await r.text()  # the code it was sent, as the service numbers it
            assert (await browser.post("/api/v1/downloads", headers=api, json={"tvdbId": 74796, "episodes": ["S04E05"], "audio": "français"})).status == 400
            assert ([84661], False, None) in started and ([84660], True, None) in started  # no file: a download; French already: again
            assert ([84659], True, "upgrade") in started  # no French: the whole episode again (upgrade_mode redownload)
            assert not any(45063 in ids for ids, *_ in started)  # Sonarr's own S04E05 is never touched
            monkeypatch.setitem(web.sonarr_sync.SETTINGS, "upgrade_mode", "add_track")
            started.clear()
            await browser.post("/api/v1/downloads", headers=api, json={"tvdbId": 74796, "episodes": ["S04E05"], "numbering": "service", "audio": "fr"})
            assert added == [(84659, "fr")] and not started  # the French track added to the file it has
    asyncio.run(go())


def test_a_job_over_is_deleted_whole_and_one_going_on_is_not(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    batch = "20261016-234210-000001"
    for n, outcome in enumerate(["failed", "stopped", "cancelled"], 1):
        rid = f"20261016-2342{n:02}-000001-1-S01E0{n}"
        (web.sonarr_sync.RUNS_DIR / f"{rid}.json").write_text(json.dumps({"id": rid, "batch": batch, "tvdbId": 1, "sxxeyy": f"S01E0{n}",
                                                                         "outcome": outcome, "started": "t", "ended": "t"}))
    other = "20261016-234300-000001-2-S01E01"
    (web.sonarr_sync.RUNS_DIR / f"{other}.json").write_text(json.dumps({"id": other, "tvdbId": 2, "sxxeyy": "S01E01", "outcome": "downloaded", "started": "t", "ended": "t"}))
    web.cards_read = (0, [])

    async def go():
        async with TestClient(TestServer(web.app)) as browser:
            page = {"X-Unshackle": "1"}
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            web.sonarr_sync.waiting[99] = {"batch": batch}  # one of it still queued: not deleted
            assert (await browser.delete(f"/api/jobs/{batch}", headers=page)).status == 409
            web.sonarr_sync.waiting.pop(99)
            r = await browser.delete(f"/api/jobs/{batch}", headers=page)
            assert (r.status, (await r.json())["deleted"]) == (200, 3)
            assert (await browser.delete(f"/api/jobs/{batch}", headers=page)).status == 404
    asyncio.run(go())
    assert [p.stem for p in web.sonarr_sync.RUNS_DIR.glob("*.json")] == [other]  # another download kept


def test_a_jobs_queue_is_kept_on_disk_and_picked_up_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    eps = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "series": {"title": "Smallville", "tvdbId": 1}} for n in (1, 2, 3, 4)]
    job = {"episodes": eps, "stubs": {}, "closed": False, "replace": False, "kind": "manual", "sonarr": "", "proxy": "", "video": None, "numbering": None}
    for ep in eps[2:]:  # 1 done, 2 downloading, 3 and 4 queued
        sync.waiting[ep["id"]] = job["stubs"][ep["id"]] = sync.queued_card(ep, {"service": "NF"}, "manual", "20261018-194616-f77846")
    sync.running_jobs["20261018-194616-f77846"] = job
    sync.paused_jobs.add("20261018-194616-f77846")
    sync.save_queue()
    assert json.loads(sync.QUEUE_FILE.read_text()) == {"20261018-194616-f77846": {"episodes": [3, 4], "paused": True, "kind": "manual"}}

    sync.running_jobs.clear(); sync.waiting.clear(); sync.paused_jobs.clear()  # a restart
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append((ids, kw["batch"], kw["kind"])))
    assert web.resume_queue() == 2
    assert started == [([3, 4], "20261018-194616-f77846", "manual")] and "20261018-194616-f77846" in sync.paused_jobs  # still paused


def test_a_job_has_its_own_options_for_the_episodes_still_to_come(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    batch = "20261018-194616-f77846"
    monkeypatch.setattr(web, "known_services", lambda: None)  # serve down: the service's options checked by their shape

    class Req:
        def __init__(self, method, body=None): self.method, self.match_info, self._body = method, {"batch": batch}, body
        async def json(self): return self._body

    run = lambda req: json.loads(asyncio.run(web.job_options(req)).text)
    assert _raises(lambda: asyncio.run(web.job_options(Req("POST", {"options": {}}))), web.web.HTTPConflict)  # no such job running
    sync.running_jobs[batch] = {"episodes": [], "stubs": {}, "closed": False}
    body = {"service": "AMZN", "options": {"--quality": "720", "--no-subs": False}, "service_options": {"-B": True}}
    assert run(Req("POST", body)) == {"options": {"--quality": "720", "--no-subs": False}, "service_options": {"-B": True}}
    got = run(Req("GET"))
    assert {k: got[k] for k in ("options", "service_options")} == {"options": body["options"], "service_options": body["service_options"]}
    assert got["base"] == {"options": {}, "service_options": {}}  # no episode known here: nothing under it
    assert _raises(lambda: asyncio.run(web.job_options(Req("POST", {"options": {"--quality": "high"}}))), web.web.HTTPBadRequest)

    show = {"service": "AMZN", "options": {"--quality": "1080", "--no-subs": True}, "service_options": {"--atmos": True}}
    mixed = sync.with_job_options(show, batch)
    assert mixed["options"] == {"--quality": "720", "--no-subs": False} and mixed["service_options"] == {"--atmos": True, "-B": True}
    assert sync.with_job_options(show, None) is show and show["options"]["--quality"] == "1080"  # the series unchanged


def test_a_jobs_proxy_credentials_are_never_sent_back_to_the_page(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    batch = "20261018-194616-f77846"
    monkeypatch.setattr(web, "known_services", lambda: None)
    sync.running_jobs[batch] = {"episodes": [], "stubs": {}, "closed": False}

    class Req:
        def __init__(self, method, body=None): self.method, self.match_info, self._body = method, {"batch": batch}, body
        async def json(self): return self._body

    run = lambda req: json.loads(asyncio.run(web.job_options(req)).text)
    shown = run(Req("POST", {"options": {"--proxy": "http://user:secret@host:8080"}}))
    assert "secret" not in json.dumps(shown) and "secret" not in json.dumps(run(Req("GET")))
    run(Req("POST", {"options": shown["options"]}))  # sent back masked, as the dialog does: the saved one is kept
    assert sync.job_options[batch]["options"]["--proxy"] == "http://user:secret@host:8080"


def test_a_job_that_could_not_be_picked_up_again_is_kept_for_the_next_start(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import threading
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    entry = {"episodes": [3, 3, 4], "paused": True, "kind": "manual", "replace": True}  # a retried episode twice
    sync.QUEUE_FILE.write_text(json.dumps({"20261021-121217-33d6d0": entry}))
    asked = []
    def run_sync(ids, **kw):  # Sonarr down: the job never starts
        asked.append(ids)
        t = threading.Thread(target=lambda: None); t.start(); t.join()
        return t
    monkeypatch.setattr(web, "run_sync", run_sync)
    web.resume_queue()
    assert asked == [[3, 4]]  # each episode once
    sync.save_queue()
    assert json.loads(sync.QUEUE_FILE.read_text()) == {"20261021-121217-33d6d0": entry}  # not written empty: kept
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [{"id": i, "seriesId": 1, "seasonNumber": 1, "episodeNumber": i} for i in kw["episodeIds"]])
    assert [e["id"] for e in sync.chosen_episodes([5, 5, 6])] == [5, 6]


def test_a_jobs_dialog_starts_from_the_options_its_episodes_have(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {"defaults": {"--quality": "1080", "--vcodec": "H.264"}, "service_defaults": {"NF": {"options": {"--proxy": "nordvpn:fr"}, "service_options": {}}},
              "series": {331753: {"service": "NF", "title": "x", "options": {"--vcodec": "H.265"}, "service_options": {"--server-identity": True}}}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    sync.running_jobs["20261021-121217-33d6d0"] = {"episodes": [{"id": 1, "series": {"tvdbId": 331753}}], "stubs": {}, "closed": False}
    assert web.job_base_options("20261021-121217-33d6d0") == {"options": {"--quality": "1080", "--vcodec": "H.265", "--proxy": "nordvpn:fr"},
                                                             "service_options": {"--server-identity": True}}
    assert web.job_base_options("20261021-000000-aaaaaa") == {}  # over: nothing to start from


def test_series_on_remote_are_told_when_unshackle_cannot_run_it(tmp_path, monkeypatch):
    # 6.0.0 has no remote_services in /api/config: the services whose series use --remote are named; none after 6.0.0
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {"defaults": {}, "service_defaults": {"NF": {"options": {"--remote": True}, "service_options": {}}},
              "series": {"1": {"service": "NF", "title": "x"}, "2": {"service": "MAX", "title": "y"}}}
    monkeypatch.setattr(web.UNSHACKLE, "config", lambda: {"dl": {}})
    assert web.remote_unsupported(config) == ["NF"]
    monkeypatch.setattr(web.UNSHACKLE, "config", lambda: {"dl": {}, "remote_services": ["box"]})
    assert web.remote_unsupported(config) == []


def test_a_page_saves_only_what_it_changed_and_a_clash_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    loaded = {"settings": {"sonarrs": [{"name": "4K"}], "language": "en"}, "defaults": {},
              "series": {1: {"service": "A", "title": "x"}, 2: {"service": "B", "title": "y"}}}
    versions = web.unit_versions(loaded)
    # meanwhile another tab took the 4K Sonarr out and changed series 2; the server learned a release time for series 1
    now = {"settings": {"sonarrs": [], "language": "en"}, "defaults": {},
           "series": {1: {"service": "A", "title": "x", "release_time": "21:00"}, 2: {"service": "B", "title": "z"}}}
    # this old tab changed series 1 only, and sends its old settings with it
    body = {**loaded, "series": {"1": {"service": "A", "title": "x2"}, "2": {"service": "B", "title": "y"}},
            "changed": ["series:1"], "base": {"series:1": versions["series:1"]}}
    web.merge_page_changes(body, now)
    assert body["settings"]["sonarrs"] == [], "the other tab's settings stay"
    assert body["series"]["2"]["title"] == "z", "the other tab's series stays"
    assert body["series"]["1"] == {"service": "A", "title": "x2", "release_time": "21:00"}, "merged key by key"
    # the same key changed both ways: refused
    body = {**loaded, "series": {"2": {"service": "B", "title": "w"}}, "changed": ["series:2"], "base": {"series:2": versions["series:2"]}}
    with pytest.raises(web.web.HTTPConflict):
        web.merge_page_changes(body, now)
    # a page that says nothing of its changes saves everything, as before
    body = {**loaded}
    web.merge_page_changes(body, now)
    assert body["settings"]["sonarrs"] == [{"name": "4K"}]


def test_settings_edited_by_hand_apply_without_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({"settings": {"sonarrs": [{"name": "4K", "url": "http://x"}]}})
    web.read_config()
    assert "4K" in web.sonarr_sync.SONARRS
    import os, time
    web.SERIES_FILE.write_text("settings:\n  sonarrs: []\n", encoding="utf8")
    os.utime(web.SERIES_FILE, ns=(time.time_ns() + 10**9,) * 2)
    web.read_config()
    assert "4K" not in web.sonarr_sync.SONARRS, "the Sonarr taken out of the file is gone"


def test_a_series_other_titles_reach_the_page_for_the_search():
    from unshacklarr import web
    s = {"id": 1, "tvdbId": 2, "title": "Money Heist", "alternateTitles": [{"title": "La casa de papel"}, {"title": "Money Heist"}]}
    assert web.series_entry(s)["altTitles"] == ["La casa de papel"]
    assert "altTitles" not in web.series_entry({**s, "alternateTitles": []})


def test_a_series_service_options_for_another_sonarr_are_checked_and_a_removed_sonarr_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    body = {"settings": {"sonarrs": [{"name": "4K"}]}}
    got = web.check_series_sonarrs({"4K": {"service_options": {"--profile-name": "uhd"}}, "Gone": {"off": True}}, body, [], "x", None)
    assert got == {"4K": {"service_options": {"--profile-name": "uhd"}}}
    shown = web.public_config({**web.read_config(), "series": {1: {"service": "A", "sonarrs": {"4K": {"service_options": {"--proxy": "http://u:secret@h"}}}}}})
    assert "secret" not in json.dumps(shown["series"])


def test_files_unshackle_cannot_write_are_listed(tmp_path, monkeypatch):
    import os
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    cookies_dir, cache = tmp_path / "Cookies", tmp_path / "cache"
    (cookies_dir / "AMZN").mkdir(parents=True)
    (cache / "AMZN").mkdir(parents=True)
    (cookies_dir / "AMZN" / "default.txt").write_text("x")
    locked = cache / "AMZN" / "titles_1.json"
    locked.write_text("{}")
    locked.chmod(0o444)
    web.sonarr_sync.SETTINGS["cache_dir"] = str(cache)
    if os.access(locked, os.W_OK):  # root writes anything: nothing to see
        return
    assert web.unwritable_files(cookies_dir) == [str(locked)]


def test_sonarr_webhook_needs_its_token_and_drops_an_episode_imported_from_elsewhere(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = web.read_config()
    config["auth"]["hook_token"] = "tok"
    web.write_config(config)
    sync.waiting.update({11: {"id": "waiting-11", "tvdbId": 1, "sxxeyy": "S01E01"},  # the main Sonarr's
                         12: {"id": "waiting-12", "tvdbId": 1, "sxxeyy": "S01E02", "replace": True}})  # queued to replace
    cancelled, swept = [], []
    monkeypatch.setattr(sync, "cancel_queued", lambda card: cancelled.append(card["id"]))
    monkeypatch.setattr(web, "sweep_soon", lambda: swept.append(1))
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {1: {"service": "M6"}}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            post = lambda body, token="tok", q="": client.post(f"/api/sonarr/webhook{q}", json=body, headers={web.HOOK_HEADER: token})
            refused = (await post({"eventType": "Test"}, token="nope")).status
            imported = (await post({"eventType": "Download", "episodes": [{"id": 11}, {"id": 12}]})).status
            other = (await post({"eventType": "Download", "episodes": [{"id": 11}]}, q="?sonarr=4K")).status
            await post({"eventType": "EpisodeFileDelete", "deleteReason": "upgrade", "series": {"tvdbId": 1}})
            await post({"eventType": "SeriesAdd", "series": {"tvdbId": 2}})  # not set up here: no sync
            await post({"eventType": "EpisodeFileDelete", "deleteReason": "manual", "series": {"tvdbId": 1}})
            return refused, imported, other

    refused, imported, other = asyncio.run(go())
    assert refused == 401 and imported == other == 200
    assert cancelled == ["waiting-11"] and 11 not in sync.waiting and 12 in sync.waiting  # Replace keeps its place
    assert swept == [1] and set(web.hook_heard) == {"", "4K"}


@responses.activate
def test_connecting_sonarr_adds_the_webhook_with_its_token(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync.SONARRS["4K"] = {"name": "4K", "url": "http://sonarr4k:8989", "api_key": "k"}
    schema = [{"implementation": "Webhook", "fields": [{"name": "url"}, {"name": "method", "value": 1}, {"name": "headers", "value": []}]}]
    responses.get("http://sonarr4k:8989/api/v3/notification/schema", json=schema)
    responses.get("http://sonarr4k:8989/api/v3/notification", json=[])
    responses.post("http://sonarr4k:8989/api/v3/notification", json={"id": 3})
    web.connect_sonarr("4K", "http://unshacklarr:8788/")
    sent = json.loads(responses.calls[-1].request.body)
    fields = {f["name"]: f["value"] for f in sent["fields"]}
    assert fields["url"] == "http://unshacklarr:8788/api/sonarr/webhook?sonarr=4K"
    assert fields["headers"] == [{"key": web.HOOK_HEADER, "value": web.read_config()["auth"]["hook_token"]}]
    assert sent["name"] == "Unshacklarr" and sent["onDownload"] and sent["onSeriesAdd"] and sent["onEpisodeFileDelete"]
    sync.SONARRS["4K"] = {"name": "4K", "url": "http://sonarr4k:8989", "api_key": "k"}  # saving the token reloaded them
    responses.post("http://sonarr4k:8989/api/v3/notification", status=400, json=[{"errorMessage": "Unable to send test message"}])
    with pytest.raises(ValueError, match="Unable to send test message"):
        web.connect_sonarr("4K", "http://unshacklarr:8788")


def test_a_retry_goes_through_the_proxy_its_download_was_given(monkeypatch):
    # Sent by the API with "proxy": proxyvpn:au (a season only Australia has), failed: Retry asks Australia again
    from unshacklarr import web
    cards = [{"episodeId": 7, "proxy_override": "proxyvpn:au"}, {"episodeId": 8}, {"episodeId": 7, "proxy_override": "nordvpn:fr"}]
    monkeypatch.setattr(web, "cards_on_disk", lambda: cards)
    monkeypatch.setattr(web.sonarr_sync.RUNS_DIR.__class__, "exists", lambda self: True)
    assert web.retried_proxy([7], "") == "proxyvpn:au"  # its last attempt's, not an older one's
    assert web.retried_proxy([8], "") == ""  # the series' own: nothing to repeat


def test_a_season_out_at_once_is_one_job_per_series(tmp_path, monkeypatch):
    # 14 episodes of one series out at 08:00 at once: one job for them, not 14 (each its own card and notification)
    import importlib
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 18, 8, 1, tzinfo=timezone.utc)
    timed = {"service": "X", "title": "t", "release_time": "08:00"}
    monkeypatch.setattr(web, "read_config", lambda: {"series": {7: timed, 8: dict(timed)}})
    monkeypatch.setattr(web, "calendar_episodes", lambda config, start, end: [
        {"id": i, "series": {"tvdbId": tvdb, "title": "S"}, "seasonNumber": 1, "episodeNumber": i, "hasFile": False}
        for tvdb, i in ((7, 1), (8, 20), (7, 2), (7, 3))])
    monkeypatch.setattr(web.sonarr_sync, "release_slot", lambda show, ep: now - timedelta(minutes=1))
    monkeypatch.setattr(web.sonarr_sync, "episode_folder", lambda ep: tmp_path / "none")
    assert web.due_by_series(now) == [[1, 2, 3], [20]]
    assert web.due_releases(now) == [1, 2, 3, 20]
