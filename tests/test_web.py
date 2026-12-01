import asyncio
import hashlib
import importlib
import json
import re
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import responses
from aiohttp import client_exceptions

from css_assets import STATIC, STYLESHEET_LINK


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


def test_state_and_cdm_details_redact_unshackle_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    error = web.UnshackleError("X-Secret-Key: example-sensitive-value")
    monkeypatch.setattr(web.sonarr_sync, "all_services", lambda: (_ for _ in ()).throw(error))
    monkeypatch.setattr(web, "sonarr_series", lambda: [])
    monkeypatch.setattr(web, "sonarrs_of_series", lambda ids: ({}, []))
    monkeypatch.setattr(web, "read_config", lambda: {})
    monkeypatch.setattr(web, "public_config", lambda config: {})
    monkeypatch.setattr(web, "update_info", lambda: None)
    monkeypatch.setattr(web, "dl_options", lambda: [])
    monkeypatch.setattr(web, "backups_info", lambda: None)
    monkeypatch.setattr(web, "instances_of_series", lambda: {})
    response = asyncio.run(web.state(None))
    assert json.loads(response.text)["unshackle_error"] == "X-Secret-Key: ***"
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda *args, **kwargs: (_ for _ in ()).throw(error))
    assert web.cdm_details() == ({}, "X-Secret-Key: ***")


def test_a_local_unshackle_that_cannot_start_is_down_and_the_other_states_still_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    command = tmp_path / ".venv" / "bin" / "unshackle"
    command.parent.mkdir(parents=True)
    command.write_text(f"#!{tmp_path}/no-such-python\n")  # its Python is gone
    command.chmod(0o755)
    web.UNSHACKLE.configure({"unshackle_mode": "local", "unshackle_command": str(command)})
    monkeypatch.setattr(web, "sonarr_health", lambda: {"ok": True, "version": "4.0"})

    web.check_health()

    assert web.health["unshackle"]["ok"] is False
    assert "no-such-python" in web.health["unshackle"]["error"]
    assert web.health["sonarr"]["ok"] is True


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


def test_testing_a_local_unshackle_command_leaves_the_shared_connection_alone(tmp_path, monkeypatch):
    # #211: the test used to configure the global UNSHACKLE with the edited command, for anything else using it to read
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.backend as backend
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    saved = {"unshackle_mode": "local", "unshackle_command": "/saved/unshackle"}
    web.UNSHACKLE.configure(saved)
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_command", "/saved/unshackle")
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {"a download going"})  # no longer a reason to refuse
    seen, stopped = [], []

    def services(self):
        seen.append((self is web.UNSHACKLE, self.settings["unshackle_command"], web.UNSHACKLE.settings["unshackle_command"]))
        return [{"tag": "EXAMPLE"}, {"tag": "ALL4"}]

    monkeypatch.setattr(backend.Unshackle, "services", services)
    monkeypatch.setattr(backend.Unshackle, "stop", lambda self: stopped.append(self))

    assert web.check_unshackle({"unshackle_mode": "local", "unshackle_command": "/edited/unshackle"}) == 1

    assert seen == [(False, "/edited/unshackle", "/saved/unshackle")]  # the shared one kept its command throughout
    assert len(stopped) == 1 and stopped[0] is not web.UNSHACKLE  # the throwaway's serve stopped, the shared one's left running
    assert web.UNSHACKLE.settings == saved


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
         "mediaInfo": {"audioStreams": [{"language": "fre", "codec": "AAC", "channels": 2, "bitrate": 0},
                                        {"language": "eng", "codec": "EAC3", "channels": 5.1}, {"language": "und"}],
                       "videoBitrate": 0, "videoCodec": "h264", "videoDynamicRangeType": "", "resolution": "1440x1080",
                       "runTime": "2:03:22", "subtitleStreams": [{"language": "fre", "forced": False}]}}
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


def test_authentication_setup_routes_start_answer_and_cancel(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer

    web = reloaded_web(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        web.sonarr_sync,
        "start_authentication_setup",
        lambda service, backend="": calls.append(("start", service, backend))
        or {"service": service, "backend": backend, "state": "authenticating"},
    )
    monkeypatch.setattr(
        web.sonarr_sync,
        "answer_authentication_setup",
        lambda service, response, backend="": calls.append(("answer", service, backend, response))
        or {"status": "accepted"},
    )
    monkeypatch.setattr(
        web.sonarr_sync,
        "cancel_authentication_setup",
        lambda service, backend="": calls.append(("cancel", service, backend))
        or {"service": service, "backend": backend, "state": "cancelled"},
    )
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            headers = {"X-Unshackle": "1"}
            started = await client.post(
                "/api/unshackle/authentication/RTLP",
                headers=headers,
                json={"backend": "vpn"},
            )
            answered = await client.post(
                "/api/unshackle/authentication/RTLP/input",
                headers=headers,
                json={"backend": "vpn", "response": "123456"},
            )
            cancelled = await client.delete(
                "/api/unshackle/authentication/RTLP",
                headers=headers,
                json={"backend": "vpn"},
            )
            return started.status, answered.status, cancelled.status

    assert asyncio.run(go()) == (200, 200, 200)
    assert calls == [
        ("start", "RTLP", "vpn"),
        ("answer", "RTLP", "vpn", "123456"),
        ("cancel", "RTLP", "vpn"),
    ]


def test_authentication_status_uses_only_classified_run_evidence(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    services = [
        {"tag": "OPEN", "auth_methods": []},
        {"tag": "PAIRED", "auth_methods": ["pairing"]},
        {"tag": "RECOVERED", "auth_methods": ["cookies"]},
        {"tag": "LEGACY"},
    ]
    cards = [
        {"service": "PAIRED", "outcome": "failed", "ended": "2026-11-14T05:00:00+00:00", "cause": "No licence"},
        {"service": "RECOVERED", "outcome": "downloaded", "ended": "2026-11-14T04:00:00+00:00"},
        {"service": "PAIRED", "outcome": "failed", "ended": "2026-11-14T03:00:00+00:00", "auth_failure": True},
        {"service": "RECOVERED", "outcome": "failed", "ended": "2026-11-14T02:00:00+00:00", "auth_failure": True},
        {"service": "PAIRED", "outcome": "downloaded", "ended": "2026-11-14T01:00:00+00:00"},
    ]

    assert web.authentication_status(cards, services) == {
        "LEGACY": {"state": "unknown", "validated_at": None, "observed_at": None, "needs_user_action": None},
        "OPEN": {"state": "anonymous", "validated_at": None, "observed_at": None, "needs_user_action": False},
        "PAIRED": {
            "state": "needs_user_action",
            "validated_at": "2026-11-14T01:00:00+00:00",
            "observed_at": "2026-11-14T03:00:00+00:00",
            "needs_user_action": True,
        },
        "RECOVERED": {
            "state": "validated",
            "validated_at": "2026-11-14T04:00:00+00:00",
            "observed_at": "2026-11-14T04:00:00+00:00",
            "needs_user_action": False,
        },
    }


def test_authentication_status_uses_run_evidence_without_live_service_metadata(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)

    status = web.authentication_status(
        [
            {"service": "PAIRED", "outcome": "downloaded", "ended": "2026-11-14T01:00:00+00:00"},
            {
                "service": "PAIRED",
                "outcome": "failed",
                "ended": "2026-11-14T02:00:00+00:00",
                "auth_failure": True,
            },
        ],
        [],
    )

    assert status["PAIRED"] == {
        "state": "needs_user_action",
        "validated_at": "2026-11-14T01:00:00+00:00",
        "observed_at": "2026-11-14T02:00:00+00:00",
        "needs_user_action": True,
    }


def test_authentication_status_does_not_treat_legacy_offline_success_as_login(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)

    status = web.authentication_status(
        [{"service": "OPEN", "outcome": "downloaded", "ended": "2026-11-14T01:00:00+00:00"}],
        [],
    )

    assert status["OPEN"] == {
        "state": "unknown",
        "validated_at": None,
        "observed_at": None,
        "needs_user_action": None,
    }


def test_authentication_status_reads_each_card_evidence_once(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    cards = [
        {"service": "FIRST", "outcome": "downloaded", "ended": "2026-11-14T01:00:00+00:00"},
        {"service": "SECOND", "outcome": "downloaded", "ended": "2026-11-14T02:00:00+00:00"},
    ]
    validation_calls = []
    failure_calls = []
    original_validations = web.sonarr_sync.authentication_validations
    original_failures = web.sonarr_sync.authentication_failures
    monkeypatch.setattr(
        web.sonarr_sync,
        "authentication_validations",
        lambda card, failures=None: validation_calls.append(card) or original_validations(card, failures),
    )
    monkeypatch.setattr(
        web.sonarr_sync,
        "authentication_failures",
        lambda card: failure_calls.append(card) or original_failures(card),
    )

    web.authentication_status(
        cards,
        [{"tag": "FIRST", "auth_methods": ["pairing"]}, {"tag": "SECOND", "auth_methods": []}],
    )

    assert validation_calls == cards
    assert failure_calls == cards


@pytest.mark.parametrize("outcome", ["downloaded", "kept", "import"])
def test_every_completed_download_validates_authentication(tmp_path, monkeypatch, outcome):
    web = reloaded_web(tmp_path, monkeypatch)
    ended = "2026-11-14T04:00:00+00:00"
    [status] = web.authentication_status(
        [{"service": "PAIRED", "outcome": outcome, "ended": ended}],
        [{"tag": "PAIRED", "auth_methods": ["pairing"]}],
    ).values()
    assert status == {"state": "validated", "validated_at": ended, "observed_at": ended, "needs_user_action": False}


def test_authentication_status_orders_evidence_by_observation_time(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    [status] = web.authentication_status(
        [
            {
                "service": "PAIRED",
                "outcome": "failed",
                "ended": "2026-11-14T03:00:00+00:00",
                "auth_failure": True,
                "auth_failure_at": "2026-11-14T01:00:00+00:00",
            },
            {"service": "PAIRED", "outcome": "downloaded", "ended": "2026-11-14T02:00:00+00:00"},
        ],
        [{"tag": "PAIRED", "auth_methods": ["pairing"]}],
    ).values()

    assert status == {
        "state": "validated",
        "validated_at": "2026-11-14T02:00:00+00:00",
        "observed_at": "2026-11-14T02:00:00+00:00",
        "needs_user_action": False,
    }


def test_authentication_status_omits_lifecycle_older_than_run_evidence(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    web.sonarr_sync.write_atomic(
        web.sonarr_sync.AUTHENTICATION_FILE,
        json.dumps(
            {
                "": {
                    "PAIRED": {
                        "state": "validated",
                        "observed_at": "2026-11-14T01:00:00+00:00",
                        "validated_at": "2026-11-14T01:00:00+00:00",
                        "authentication": {"state": "authenticated", "method": "pairing"},
                        "fallback": {
                            "state": "fallback",
                            "method": "pairing",
                            "next_method": "cookies",
                            "failure": "authentication_rejected",
                        },
                    }
                }
            }
        ),
    )

    [status] = web.authentication_status(
        [
            {
                "service": "PAIRED",
                "outcome": "failed",
                "ended": "2026-11-14T02:00:00+00:00",
                "auth_failure": True,
            }
        ],
        [{"tag": "PAIRED", "auth_methods": ["pairing", "cookies"]}],
    ).values()

    assert status == {
        "state": "needs_user_action",
        "validated_at": "2026-11-14T01:00:00+00:00",
        "observed_at": "2026-11-14T02:00:00+00:00",
        "needs_user_action": True,
    }


def test_authentication_status_uses_the_failure_service_before_fallback(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    status = web.authentication_status(
        [
            {
                "service": "SECOND",
                "outcome": "failed",
                "ended": "2026-11-14T03:00:00+00:00",
                "auth_failures": {"FIRST": "2026-11-14T01:00:00+00:00"},
            }
        ],
        [
            {"tag": "FIRST", "auth_methods": ["pairing"]},
            {"tag": "SECOND", "auth_methods": ["pairing"]},
        ],
    )

    assert status["FIRST"]["state"] == "needs_user_action"
    assert status["SECOND"]["state"] == "unknown"


def test_authentication_status_keeps_inherited_failure_during_active_retry(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)

    status = web.authentication_status(
        [
            {
                "service": "PAIRED",
                "outcome": None,
                "ended": None,
                "auth_failures": {"PAIRED": "2026-11-14T01:00:00+00:00"},
            }
        ],
        [{"tag": "PAIRED", "auth_methods": ["pairing"]}],
    )

    assert status["PAIRED"]["state"] == "needs_user_action"


def test_authentication_status_survives_pruned_cards_and_separates_backends(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    web.sonarr_sync.write_atomic(
        web.sonarr_sync.AUTHENTICATION_FILE,
        json.dumps(
            {
                "": {
                    "PAIRED": {
                        "state": "validated",
                        "observed_at": "2026-11-14T02:00:00+00:00",
                        "validated_at": "2026-11-14T02:00:00+00:00",
                    }
                },
                "vpn": {
                    "PAIRED": {
                        "state": "needs_user_action",
                        "observed_at": "2026-11-14T03:00:00+00:00",
                        "validated_at": None,
                    }
                },
            }
        ),
    )

    status = web.authentication_status([], [])  # durable evidence still renders while serve is unavailable

    assert status["PAIRED"]["state"] == "validated"
    assert status["PAIRED@vpn"] == {
        "state": "needs_user_action",
        "validated_at": None,
        "observed_at": "2026-11-14T03:00:00+00:00",
        "needs_user_action": True,
        "service": "PAIRED",
        "backend": "vpn",
    }


def test_state_exposes_authentication_from_local_history_without_extra_service_reads(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    calls = []
    monkeypatch.setattr(web.sonarr_sync, "all_services", lambda: calls.append("services") or [
        {"tag": "PAIRED", "auth_methods": ["pairing"]},
    ])
    monkeypatch.setattr(web.UNSHACKLE, "cdm_config", lambda: {})
    monkeypatch.setattr(web, "sonarr_series", lambda: [])
    monkeypatch.setattr(web, "sonarrs_of_series", lambda ids: ({}, []))
    monkeypatch.setattr(web, "run_cards", lambda: [
        {"service": "PAIRED", "outcome": "downloaded", "tvdbId": 1,
         "started": "2026-11-14T03:59:00+00:00", "ended": "2026-11-14T04:00:00+00:00"},
    ])
    monkeypatch.setattr(web, "update_info", lambda: None)
    monkeypatch.setattr(web, "dl_options", lambda: [])
    monkeypatch.setattr(web, "backups_info", lambda: {})
    monkeypatch.setattr(web, "instances_of_series", lambda: {})

    payload = json.loads(asyncio.run(web.state(None)).text)

    assert calls == ["services"]
    assert payload["authentication"]["PAIRED"] == {
        "state": "validated",
        "validated_at": "2026-11-14T04:00:00+00:00",
        "observed_at": "2026-11-14T04:00:00+00:00",
        "needs_user_action": False,
    }


def test_full_status_refreshes_authentication_from_current_history(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    monkeypatch.setattr(web, "unshackle_health", lambda full=False: {"ok": True})
    monkeypatch.setattr(
        web.sonarr_sync,
        "all_services",
        lambda: [{"tag": "PAIRED", "auth_methods": ["pairing"]}],
    )
    monkeypatch.setattr(
        web,
        "run_cards",
        lambda: [
            {
                "service": "PAIRED",
                "outcome": "failed",
                "ended": "2026-11-14T05:00:00+00:00",
                "auth_failure": True,
            }
        ],
    )

    payload = json.loads(asyncio.run(web.status(SimpleNamespace(query={"full": "1"}))).text)

    assert payload["authentication"]["PAIRED"]["state"] == "needs_user_action"


def test_authentication_status_refresh_skips_full_diagnostics(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    checked = []
    monkeypatch.setitem(
        web.sonarr_sync.BACKENDS,
        "vpn",
        SimpleNamespace(name="vpn", services=lambda: [{"tag": "PAIRED", "auth_methods": ["pairing"]}]),
    )
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {"service_defaults": {"PAIRED": {"backend": "vpn"}}},
    )
    monkeypatch.setattr(
        web,
        "unshackle_health",
        lambda full=False, jobs=False: checked.append((full, jobs)) or {"ok": True, "queue": {"downloading": 1}},
    )
    monkeypatch.setattr(web.sonarr_sync, "all_services", lambda: [{"tag": "PAIRED", "auth_methods": ["pairing"]}])
    monkeypatch.setattr(web, "run_cards", lambda: [])
    monkeypatch.setattr(
        web.sonarr_sync,
        "authentication_setups",
        lambda: [{"service": "PAIRED", "backend": "", "state": "waiting", "method": "pairing"}],
    )

    payload = json.loads(asyncio.run(web.status(SimpleNamespace(query={"auth": "1"}))).text)

    assert "authentication" in payload
    assert payload["authentication_methods"] == {"PAIRED@vpn": ["pairing"]}
    assert payload["authentication"]["PAIRED@vpn"]["backend"] == "vpn"
    assert payload["authentication_setups"] == [
        {"service": "PAIRED", "backend": "", "state": "waiting", "method": "pairing"}
    ]
    assert payload["unshackle"]["queue"] == {"downloading": 1}
    assert checked == [(False, True)]


def test_authentication_services_uses_the_selected_backends_own_authentication_contract(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    main = {"tag": "PAIRED", "url": "https://main.invalid", "auth_methods": ["pairing"]}
    vpn = {"tag": "PAIRED", "url": "https://vpn.invalid", "auth_methods": ["cookies"]}
    monkeypatch.setitem(web.sonarr_sync.BACKENDS, "vpn", SimpleNamespace(services=lambda: [vpn]))
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {"service_defaults": {"PAIRED": {"backend": "vpn"}}},
    )

    services = web.authentication_services([main])

    assert services == [{**vpn, "backend": "vpn"}]
    assert web.authentication_methods(services) == {"PAIRED@vpn": ["cookies"]}


def test_selected_anonymous_backend_does_not_reclassify_main_authentication_failure(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    main = {"tag": "PAIRED", "auth_methods": ["pairing"]}
    vpn = {"tag": "PAIRED", "auth_methods": []}
    monkeypatch.setitem(web.sonarr_sync.BACKENDS, "vpn", SimpleNamespace(services=lambda: [vpn]))
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {"service_defaults": {"PAIRED": {"backend": "vpn"}}},
    )
    services = web.authentication_services([main])

    status = web.authentication_status(
        [
            {
                "service": "PAIRED",
                "outcome": "failed",
                "ended": "2026-11-14T05:00:00+00:00",
                "auth_failure": True,
            }
        ],
        services,
    )

    assert web.authentication_methods(services) == {"PAIRED@vpn": []}
    assert status["PAIRED"] == {
        "state": "needs_user_action",
        "validated_at": None,
        "observed_at": "2026-11-14T05:00:00+00:00",
        "needs_user_action": True,
    }
    assert status["PAIRED@vpn"] == {
        "state": "anonymous",
        "validated_at": None,
        "observed_at": None,
        "needs_user_action": False,
        "service": "PAIRED",
        "backend": "vpn",
    }


def test_selected_backend_keeps_main_success_contract_without_duplicating_method_rows(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    main = {"tag": "PAIRED", "auth_methods": ["pairing"]}
    vpn = {"tag": "PAIRED", "auth_methods": ["cookies"]}
    monkeypatch.setitem(web.sonarr_sync.BACKENDS, "vpn", SimpleNamespace(services=lambda: [vpn]))
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {"service_defaults": {"PAIRED": {"backend": "vpn"}}},
    )
    selected = web.authentication_services([main])

    status = web.authentication_status(
        [
            {
                "service": "PAIRED",
                "outcome": "downloaded",
                "ended": "2026-11-14T05:00:00+00:00",
            }
        ],
        selected,
        [main],
    )

    assert web.authentication_methods(selected) == {"PAIRED@vpn": ["cookies"]}
    assert status == {
        "PAIRED": {
            "state": "validated",
            "validated_at": "2026-11-14T05:00:00+00:00",
            "observed_at": "2026-11-14T05:00:00+00:00",
            "needs_user_action": False,
        },
        "PAIRED@vpn": {
            "state": "unknown",
            "validated_at": None,
            "observed_at": None,
            "needs_user_action": None,
            "service": "PAIRED",
            "backend": "vpn",
        },
    }


def test_authentication_services_preserves_selected_backend_when_its_inventory_is_unavailable(
    tmp_path, monkeypatch
):
    web = reloaded_web(tmp_path, monkeypatch)
    main = {"tag": "PAIRED", "url": "https://main.invalid", "auth_methods": ["pairing"]}
    unavailable = web.UnshackleError("temporarily unavailable")
    monkeypatch.setitem(
        web.sonarr_sync.BACKENDS,
        "vpn",
        SimpleNamespace(services=lambda: (_ for _ in ()).throw(unavailable)),
    )
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {"service_defaults": {"PAIRED": {"backend": "vpn"}}},
    )

    services = web.authentication_services([main])

    assert services == [{"tag": "PAIRED", "backend": "vpn"}]
    assert web.authentication_methods(services) == {"PAIRED@vpn": []}


def test_authentication_services_keeps_selected_backend_unknown_when_inventory_omits_the_service(
    tmp_path, monkeypatch
):
    web = reloaded_web(tmp_path, monkeypatch)
    main = {"tag": "PAIRED", "url": "https://main.invalid", "auth_methods": ["pairing"]}
    monkeypatch.setitem(web.sonarr_sync.BACKENDS, "vpn", SimpleNamespace(services=lambda: []))
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {"service_defaults": {"PAIRED": {"backend": "vpn"}}},
    )

    assert web.authentication_services([main]) == [{"tag": "PAIRED", "backend": "vpn"}]


def test_authentication_state_and_status_resolve_selected_backend_inventory_off_the_event_loop(
    tmp_path, monkeypatch
):
    import threading

    web = reloaded_web(tmp_path, monkeypatch)
    main_thread = threading.get_ident()
    inventory_threads = []
    main = {"tag": "PAIRED", "url": "https://main.invalid", "auth_methods": ["pairing"]}
    vpn = {"tag": "PAIRED", "url": "https://vpn.invalid", "auth_methods": ["cookies"]}

    def selected_services():
        inventory_threads.append(threading.get_ident())
        return [vpn]

    monkeypatch.setitem(web.sonarr_sync.BACKENDS, "vpn", SimpleNamespace(services=selected_services))
    monkeypatch.setattr(web.sonarr_sync, "all_services", lambda: [main])
    monkeypatch.setattr(web.sonarr_sync, "authentication_setups", lambda: [])
    monkeypatch.setattr(
        web,
        "read_config",
        lambda: {
            "series": {},
            "settings": {},
            "service_defaults": {"PAIRED": {"backend": "vpn"}},
        },
    )
    monkeypatch.setattr(web.UNSHACKLE, "cdm_config", lambda: {})
    monkeypatch.setattr(web, "sonarr_series", lambda: [])
    monkeypatch.setattr(web, "sonarrs_of_series", lambda ids: ({}, []))
    monkeypatch.setattr(web, "update_info", lambda: None)
    monkeypatch.setattr(web, "dl_options", lambda: [])
    monkeypatch.setattr(web, "backups_info", lambda: {})
    monkeypatch.setattr(web, "instances_of_series", lambda: {})
    monkeypatch.setattr(web, "public_config", lambda config: {})
    monkeypatch.setattr(web, "unshackle_health", lambda full=False, jobs=False: {"ok": True})

    state = json.loads(asyncio.run(web.state(None)).text)
    status = json.loads(asyncio.run(web.status(SimpleNamespace(query={"auth": "1"}))).text)

    assert inventory_threads and all(thread != main_thread for thread in inventory_threads)
    assert state["authentication_methods"] == {"PAIRED@vpn": ["cookies"]}
    assert status["authentication_methods"] == {"PAIRED@vpn": ["cookies"]}


def test_lightweight_authentication_refresh_repaints_visible_status():
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node is not installed")
    source = (Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "schedule.js").read_text()
    render = re.search(r"^function renderHealth\(h\) \{.*?^\}", source, re.M | re.S).group()
    render += "\n" + re.search(r"^function paintLights\(h\) \{.*?^\}", source, re.M | re.S).group()
    details = re.search(r"^let unshackleDetails = .*;$", source, re.M).group()
    harness = f"""
const vm = require("vm");
const renders = [], services = [];
const button = {{ querySelector: () => ({{ className: "" }}), title: "", ariaLabel: "", dataset: {{}} }};
const box = {{
  S: {{ authentication: {{}} }}, document: {{ querySelector: () => button }},
  renderUnshackleStatus: (status) => renders.push(status), renderServices: () => services.push(1), renderSonarrState() {{}},
  renderUnshackleState() {{}}, paintServers() {{}}, paintSonarrs() {{}},
}};
vm.createContext(box);
vm.runInContext({json.dumps(details + chr(10) + render)}, box);
box.renderHealth({{ unshackle: {{ ok: true, tools: [{{ name: "ffmpeg" }}] }}, authentication: {{ PAIRED: {{ state: "validated" }} }} }});
box.renderHealth({{ unshackle: {{ ok: false, error: "offline" }}, authentication: {{ PAIRED: {{ state: "validated" }} }} }});
box.renderHealth({{ unshackle: {{ ok: true }}, authentication: {{ PAIRED: {{ state: "needs_user_action" }} }} }});
console.log(JSON.stringify({{
  renders: renders.length, services: services.length, last: box.S.authentication.PAIRED.state,
  recovered: renders.at(-1).ok, staleError: "error" in renders.at(-1), tools: renders.at(-1).tools.length,
}}));
"""

    done = subprocess.run(["node", "-e", harness], capture_output=True, text=True)

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "renders": 3,
        "services": 3,
        "last": "needs_user_action",
        "recovered": True,
        "staleError": False,
        "tools": 1,
    }


def test_saved_authentication_status_remains_visible_while_unshackle_is_offline():
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node is not installed")
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    source = (static / "js" / "services.js").read_text()
    render = "\n".join(
        re.search(pattern, source, re.M | re.S).group()
        for pattern in (
            r"^const AUTH_METHOD_LABELS = .*?;$", r"^const AUTH_METHOD_NAMES = .*?;$", r"^const AUTH_FAILURE_LABELS = .*?;$",
            r"^function authenticationLabel\(.*?^\}", r"^function signInCounts\(.*?^\}", r"^function signInSummary\(.*?^\}",
            r"^const SERVICE_COLUMNS = .*?;$", r"^let servicesCookies = .*?;", r"^let servicesDrawn = .*?;", r"^let servicesAsked = .*?;",
            r"^const SIGN_IN_FAILED = .*?;$", r"^function serviceModels\(.*?^\}", r"^function renderServices\(.*?^\}",
            r"^function revealService\(.*?^\}", r"^function needingText\(.*?^\}", r"^function paintServicesBadge\(.*?^\}",
        )
    )
    harness = f"""
const vm = require("vm");
const nodes = {{}};
for (const name of ["#sv-list", "#sv-state", "#sv-folder", "#sv-note"])
  nodes[name] = {{ replaceChildren(...children) {{ this.children = children; }}, querySelector: () => ({{}}) }};
const box = {{
  settingsJump: null,
  S: {{ authentication: {{ PAIRED: {{ state: "needs_user_action", service: "PAIRED" }} }}, config: {{ settings: {{}}, series: {{}} }} }},
  document: {{ activeElement: null, querySelector: () => null }},
  $: (selector) => nodes[selector],
  el: (tag, props = {{}}, ...children) => ({{ tag, ...props, children }}),
  svcName: (name) => name,
  usesService: (conf, tag) => conf?.service === tag || Object.values(conf?.season_pages || []).some((page) => page.service === tag),
  ago: () => "now",
}};
vm.createContext(box);
vm.runInContext({json.dumps(render)}, box);
box.renderServices();
const texts = [];
const visit = (node) => {{
  if (!node || typeof node !== "object") return;
  if (node.textContent) texts.push(node.textContent);
  (node.children || []).forEach(visit);
}};
nodes["#sv-list"].children.forEach(visit);
console.log(JSON.stringify(texts));
"""

    done = subprocess.run(["node", "-e", harness], capture_output=True, text=True)

    assert done.returncode == 0, done.stderr
    assert "Sign-in needed" in json.loads(done.stdout)


AUTHENTICATION_UI_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const root = process.argv[1], scenario = JSON.parse(process.argv[2]);
const read = (name) => fs.readFileSync(root + "/js/" + name, "utf8");
const pick = (source, pattern) => {
  const match = source.match(pattern);
  if (!match) throw new Error("Missing page function: " + pattern);
  return match[0];
};
const services = read("services.js"), cookies = read("cookies-cdm.js"), schedule = read("schedule.js"), navigation = read("navigation.js");
const source = [
  navigation.slice(0, navigation.indexOf("function loadSettingsSec")),
  'settingsSec = "services-devices";',
  pick(cookies, /^const ago_days = .*$/m),
  pick(cookies, /^function cookieStatus\(.*?^\}/ms),
  pick(services, /^const AUTH_METHOD_LABELS = .*?;$/m),
  pick(services, /^const AUTH_METHOD_NAMES = .*?;$/m),
  pick(services, /^const AUTH_FAILURE_LABELS = .*?;$/m),
  pick(services, /^function authenticationLabel\(.*?^\}/ms),
  pick(services, /^async function startServiceAuthentication\(.*?^\}/ms),
  pick(services, /^async function cancelServiceAuthentication\(.*?^\}/ms),
  pick(services, /^function signInCounts\(.*?^\}/ms),
  pick(services, /^function signInSummary\(.*?^\}/ms),
  pick(services, /^const CHECK_STAGES = .*?;$/m),
  pick(services, /^const SERVICE_COLUMNS = .*?;$/m),
  pick(services, /^let servicesCookies = .*?;/m),
  pick(services, /^let servicesDrawn = .*?;/m),
  pick(services, /^let servicesAsked = .*?;/m),
  pick(services, /^const SIGN_IN_FAILED = .*?;$/m),
  pick(services, /^function serviceModels\(.*?^\}/ms),
  pick(services, /^function renderServices\(.*?^\}/ms),
  pick(services, /^function revealService\(.*?^\}/ms),
  pick(services, /^function needingText\(.*?^\}/ms),
  pick(services, /^function paintServicesBadge\(.*?^\}/ms),
  pick(services, /^let servicesCookiesAsked = .*$/m),
  pick(services, /^function loadServiceCookies\(.*?^\}/ms),
  pick(services, /^async function pollServiceCheck\(.*?^\}/ms),
  pick(services, /^\$\("#sv-check"\)\.onclick = .*?^\};/ms),
  pick(schedule, /^async function refreshBusy\(.*?^\}/ms),
  pick(schedule, /^async function refreshHealth\(.*?^\}/ms),
  pick(schedule, /^function renderHealth\(.*?^\}/ms),
].join("\n");

const document = { hidden: false, activeElement: null };
const contains = (rootNode, wanted) => rootNode === wanted || (rootNode.children || []).some((child) => contains(child, wanted));
class FakeNode {
  constructor(tag = "div", props = {}, children = []) {
    this.tag = tag;
    this.children = children;
    this.dataset = {};
    this.hidden = false;
    this.value = "";
    this.classList = { toggle() {} };
    Object.assign(this, props);
  }
  replaceChildren(...children) {
    if (document.activeElement && contains(this, document.activeElement)) document.activeElement = null;
    this.children = children;
  }
  focus() { document.activeElement = this; }
}
const nodes = {
  "#sv-list": new FakeNode(),
  "#sv-state": new FakeNode("div", { querySelector: () => new FakeNode() }),
  "#sv-folder": new FakeNode(),
  "#sv-note": new FakeNode(),
  "#nav-busy": new FakeNode(),
  "#sv-check": new FakeNode("button", { disabled: false }),
};
const healthButtons = Object.fromEntries(["unshackle", "sonarr"].map((name) => {
  const dot = new FakeNode();
  return [name, { querySelector: () => dot, title: "", ariaLabel: "" }];
}));
document.querySelector = (selector) => healthButtons[selector.match(/^\[data-health=(.+)\]$/)?.[1]];
const find = (rootNode, predicate) => {
  if (predicate(rootNode)) return rootNode;
  for (const child of rootNode.children || []) {
    const match = find(child, predicate);
    if (match) return match;
  }
  return null;
};
const findAll = (rootNode, predicate, matches = []) => {
  if (predicate(rootNode)) matches.push(rootNode);
  for (const child of rootNode.children || []) findAll(child, predicate, matches);
  return matches;
};
const rowName = (row) => ["sv-name", "sv-backend"].map((className) => find(row, (node) => node.className === className)?.textContent).filter(Boolean).join(" · ");
const setup = { service: "PAIRED", backend: "", state: "waiting", method: "pairing", prompt: "Approval response" };
const box = {
  S: {
    authentication: { PAIRED: { service: "PAIRED", state: "needs_user_action" } },
    authenticationMethods: { PAIRED: ["pairing"] },
    authenticationLive: [],
    authenticationSetups: [setup],
    config: { settings: {}, series: {} },
  },
  document,
  $: (selector) => nodes[selector],
  el: (tag, props = {}, ...children) => new FakeNode(tag, props, children),
  svcName: (name) => name,
  usesService: (conf, tag) => conf?.service === tag || Object.values(conf?.season_pages || []).some((page) => page.service === tag),
  ago: () => "now",
  currentTab: "settings",
  unshackleDetails: { ok: false, mode: "remote" },
  renderUnshackleStatus() {},
  hoverTip: (node) => node,
  openCookieDialog() {},
  SCROLL: "auto",
  showApprovals() {},
  setTimeout() {},
  clearTimeout() {},
  healthTimer: null,
  toast() {},
  renderSonarrState() {},
  renderUnshackleState() {},
  paintServers() {},
  paintSonarrs() {},
  api: async () => ({ running: 0, queued: 0, authentication: [], authentication_setups: [setup] }),
};
vm.createContext(box);
vm.runInContext(source, box);

const focusPrompt = () => {
  box.renderServices();
  const input = find(nodes["#sv-list"], (node) => node.tag === "input");
  input.value = "partly typed";
  input.focus();
  return input;
};
const promptState = (input) => {
  const current = find(nodes["#sv-list"], (node) => node.tag === "input");
  return { sameNode: current === input, value: current?.value, focused: document.activeElement === input };
};

(async () => {
  if (scenario === "unchanged_prompt_refresh") {
    const input = focusPrompt();
    await box.refreshBusy();
    console.log(JSON.stringify(promptState(input)));
  }
  if (scenario === "unrelated_service_refresh") {
    const input = focusPrompt();
    box.api = async () => ({
      running: 0,
      queued: 0,
      authentication: [{ service: "OTHER", backend: "", observation: { state: "waiting", method: "pairing" } }],
      authentication_setups: [setup],
    });
    await box.refreshBusy();
    console.log(JSON.stringify(promptState(input)));
  }
  if (scenario === "health_refresh") {
    const input = focusPrompt();
    box.api = async () => ({
      authentication: {
        PAIRED: { service: "PAIRED", state: "needs_user_action" },
        OTHER: { service: "OTHER", state: "validated", validated_at: "2026-11-15T00:00:00Z" },
      },
      authentication_methods: { PAIRED: ["pairing"], OTHER: ["cookies"] },
      authentication_setups: [setup],
      unshackle: { ok: false },
      sonarr: {},
      servers: [],
      sonarrs: [],
    });
    await box.refreshHealth();
    console.log(JSON.stringify(promptState(input)));
  }
  if (scenario === "changed_and_terminal_prompt") {
    const input = focusPrompt();
    const responses = [
      { ...setup, prompt: "Different question" },
      { service: "PAIRED", backend: "", state: "cancelled", method: "pairing" },
    ];
    box.api = async () => ({ running: 0, queued: 0, authentication: [], authentication_setups: [responses.shift()] });
    await box.refreshBusy();
    const changed = find(nodes["#sv-list"], (node) => node.tag === "input");
    const changedState = { sameNode: changed === input, value: changed?.value, focused: document.activeElement === changed };
    await box.refreshBusy();
    console.log(JSON.stringify({ changed: changedState, terminalHasInput: !!find(nodes["#sv-list"], (node) => node.tag === "input") }));
  }
  if (scenario === "classified_status") {
    box.S.authenticationSetups = [];
    box.renderServices();
    const firstRow = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    const needsAction = find(firstRow, (node) => node.className === "sv-label").textContent;
    box.S.authentication.PAIRED = { service: "PAIRED", state: "validated", validated_at: "2026-11-15T00:00:00Z" };
    box.renderServices();
    const secondRow = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    const validated = find(secondRow, (node) => node.className === "sv-label").textContent;
    console.log(JSON.stringify({ needsAction, validated }));
  }
  if (scenario === "selected_backend_actions") {
    box.S.authentication = {
      PAIRED: { service: "PAIRED", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z" },
      "PAIRED@vpn": { service: "PAIRED", backend: "vpn", state: "needs_user_action" },
      OPEN: { service: "OPEN", backend: "", state: "anonymous" },
    };
    box.S.authenticationMethods = { "PAIRED@vpn": [] };
    box.S.authenticationSetups = [];
    box.renderServices();
    const rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row").map((row) => ({
      name: rowName(row),
      label: find(row, (node) => node.className === "sv-label").textContent,
      controls: findAll(row, (node) => node.tag === "button").map((button) => button.textContent),
    }));
    console.log(JSON.stringify(rows));
  }
  if (scenario === "sign_in_states") {  // one row per state in the Services table, as the person reads it
    box.S.authentication = {
      READY: { service: "READY", backend: "", state: "unknown" },
      CORE_READY: { service: "CORE_READY", backend: "", state: "unknown" },
      LIVE: { service: "LIVE", backend: "", state: "unknown" },
      CONFIRMED: { service: "CONFIRMED", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z" },
      NEEDED: { service: "NEEDED", backend: "", state: "needs_user_action" },
    };
    box.S.authenticationMethods = { READY: ["pairing", "cookies"], CORE_READY: ["pairing"], LIVE: ["pairing"], CONFIRMED: ["pairing"], NEEDED: ["pairing"] };
    box.S.authenticationLive = [{ service: "LIVE", backend: "", observation: { state: "authenticated", method: "pairing" } },
      { service: "CORE_READY", backend: "", observation: { state: "ready", available_methods: ["pairing"] } }];
    box.S.authenticationSetups = [];
    box.renderServices();
    const rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row").map((row) => [
      rowName(row),
      find(row, (node) => node.className === "sv-label").textContent,
      findAll(row, (node) => node.tag === "button").map((button) => button.textContent).filter((t) => /Sign|Reauth/.test(t)),
    ]);
    console.log(JSON.stringify(rows));
  }
  if (scenario === "setup_without_status") {
    box.S.authentication = {};
    box.S.authenticationMethods = { "PAIRED@vpn": [] };
    box.S.authenticationSetups = [{
      service: "PAIRED", backend: "vpn", state: "waiting", method: "pairing", prompt: "Approval response",
    }];
    box.renderServices();
    let rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row");
    const waiting = rows[0] ? {
      name: rowName(rows[0]),
      label: find(rows[0], (node) => node.className === "sv-label").textContent,
      prompt: find(rows[0], (node) => node.tag === "input")?.placeholder,
      controls: findAll(rows[0], (node) => node.tag === "button").map((button) => button.textContent),
    } : null;
    const input = rows[0] ? find(rows[0], (node) => node.tag === "input") : null;
    if (input) input.value = "temporary response";
    box.S.authentication = { "PAIRED@vpn": { service: "PAIRED", backend: "vpn", state: "needs_user_action" } };
    box.renderServices();
    const matchingStatusRows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row").length;
    box.S.authentication = {};
    box.S.authenticationSetups = [{ service: "PAIRED", backend: "vpn", state: "cancelled", method: "pairing" }];
    box.renderServices();
    rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row");
    const terminal = rows[0] ? {
      label: find(rows[0], (node) => node.className === "sv-label").textContent,
      hasInput: !!find(rows[0], (node) => node.tag === "input"),
    } : null;
    box.S.authenticationSetups = [];
    box.renderServices();
    const reloadedRows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row").length;
    console.log(JSON.stringify({ waiting, matchingStatusRows, terminal, reloadedRows }));
  }
  if (scenario === "setup_after_backend_change") {
    box.S.authentication = {
      PAIRED: { service: "PAIRED", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z" },
    };
    box.S.authenticationMethods = { "PAIRED@new": [] };
    box.S.authenticationSetups = [{
      service: "PAIRED", backend: "old", state: "waiting", method: "pairing", prompt: "Approval response",
    }];
    box.renderServices();
    let rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row");
    const waiting = rows.map((row) => ({
      name: rowName(row),
      controls: findAll(row, (node) => node.tag === "button").map((button) => button.textContent),
    }));
    box.S.authenticationMethods = {};
    box.S.authenticationSetups = [{ service: "PAIRED", backend: "old", state: "error", failure: "network" }];
    box.renderServices();
    rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row");
    const errored = rows.map((row) => ({
      name: rowName(row),
      controls: findAll(row, (node) => node.tag === "button").map((button) => button.textContent),
    }));
    console.log(JSON.stringify({ waiting, errored }));
  }
  if (scenario === "cancelled_then_refreshed") {
    box.api = async (path, options = {}) => {
      if (options.method === "DELETE") return { service: "PAIRED", backend: "", state: "cancelled", method: "pairing" };
      if (path === "/api/busy") return { running: 0, queued: 0, authentication: [], authentication_setups: [] };
      throw new Error("Unexpected request: " + path);
    };
    await box.cancelServiceAuthentication("PAIRED", "");
    let row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    const cancelled = find(row, (node) => node.className === "sv-label").textContent;
    await box.refreshBusy();
    row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    const refreshed = find(row, (node) => node.className === "sv-label").textContent;
    console.log(JSON.stringify({ cancelled, refreshed }));
  }
  if (scenario === "cookies_per_service") {
    box.S.authentication = {
      HULU: { service: "HULU", backend: "", state: "needs_user_action" },
      "HULU@vpn": { service: "HULU", backend: "vpn", state: "validated", validated_at: "2026-11-15T00:00:00Z" },
      OPEN: { service: "OPEN", backend: "", state: "anonymous" },
      FALL: { service: "FALL", backend: "", state: "anonymous" },
      PROG: { service: "PROG", backend: "", state: "anonymous" },
      GONE: { service: "GONE", backend: "", state: "anonymous" },
      MOVED: { service: "MOVED", backend: "", state: "anonymous" },
      "FAR@vpn": { service: "FAR", backend: "vpn", state: "anonymous" },
    };
    box.S.authenticationMethods = { HULU: ["cookies", "credentials"], "HULU@vpn": ["cookies"], OPEN: [], ATVP: ["cookies"], ZONE: ["cookies"], FALL: [], "FAR@vpn": [] };
    box.S.authenticationSetups = [];
    box.S.config.series = { 1: { service: "HULU" }, 2: { service: "HULU" }, 3: { service: "OPEN" }, 4: { service: "EXTRA" }, 5: { service: "ATVP", fallback: { service: "FALL" } },
      6: { service: "PROG", programmes: true }, 7: { service: "MOVED" }, 8: { service: "FAR" } };
    box.S.serviceChecks = { services: {
      MOVED: { checked: "2026-11-19T03:00:00Z", ok: true, failed: [], backend: "vpn", stages: { search: { ok: true, count: 1, found: true },
        list: { ok: true, count: 3 }, tracks: { ok: true, episode: "S01E03", video: 1, audio: 1 } } },
      PROG: { checked: "2026-11-19T03:00:00Z", ok: null, failed: [], skipped: "programmes", stages: {} },
      FAR: { checked: "2026-11-19T03:00:00Z", ok: null, failed: [], skipped: "relay", backend: "vpn", stages: {} },
      GONE: { checked: "2026-11-18T03:00:00Z", ok: false, failed: ["list"], stages: { search: { ok: true, count: 1, found: true },
        list: { ok: false, code: "ERROR", message: "boom" }, tracks: { ok: false, code: "NOT_RUN", message: "none" } } },
      FALL: { checked: "2026-11-19T03:00:00Z", ok: true, failed: [], stages: { search: { ok: true, count: 2, found: true }, list: { ok: true, count: 3 },
        tracks: { ok: true, episode: "S01E03", video: 1, audio: 1 } } },
      OPEN: { checked: "2026-11-19T03:00:00Z", ok: null, failed: [], skipped: "relay", stages: {} },
      HULU: { checked: "2026-11-19T03:00:00Z", ok: false, failed: ["tracks"], stages: {
        search: { ok: true, count: 4, found: false }, list: { ok: true, count: 9 }, tracks: { ok: false, code: "AUTH_FAILED", message: "Sign-in expired" } } },
      EXTRA: { checked: "2026-11-19T03:00:00Z", ok: true, failed: [], stages: { search: { ok: null, code: "SKIPPED", message: "Not run: the series' name is unknown" },
        list: { ok: true, count: 3 }, tracks: { ok: true, episode: "S01E03", video: 1, audio: 0 } } } } };
    const now = Math.floor(Date.now() / 1000);
    vm.runInContext(`servicesCookies = { folder: "/cookies", files: {
      HULU: [{ profile: "", count: 1, expired: true, expires: ${now - 86400}, updated: ${now} }, { profile: "kids", count: 3, expires: ${now + 90 * 86400}, updated: ${now} }],
      ZONE: [{ profile: "", count: 1, expired: true, expires: ${now - 86400}, updated: ${now} }, { profile: "kids", count: 3, expires: ${now + 90 * 86400}, updated: ${now} }],
      EXTRA: [{ profile: "", count: 2, expires: ${now + 90 * 86400}, updated: ${now} }],
      ATVP: [{ profile: "", count: 15, expires: ${now + 90 * 86400}, updated: ${now} }] } }`, box);
    box.renderServices();
    const words = (cell) => findAll(cell, (node) => node.textContent && node.className !== "sv-k" && !(node.children || []).some((c) => c.textContent))
      .map((node) => node.textContent);
    const rows = findAll(nodes["#sv-list"], (node) => node.className === "sv-row").map((row) => {
      const label = find(row, (node) => node.className === "sv-label");
      const cell = (heading) => row.children.find((n) => n.tag === "td" && n.children[0]?.textContent === heading);
      return { name: rowName(row), label: label.textContent, tone: label.dataset.tone || "",
        signIn: words(cell("Sign-in status")), cookies: words(cell("Cookies")), used: words(cell("Used by")), attention: !!row.dataset.attention };
    });
    const local = find(nodes["#sv-list"], (node) => node.id === "sv-HULU");
    const remote = find(nodes["#sv-list"], (node) => node.id === "sv-HULU@vpn");
    const header = find(nodes["#sv-list"], (node) => node.tag === "thead");
    const primary = (row) => findAll(row, (node) => node.tag === "button" && node.className.split(" ").includes("primary")).map((node) => node.textContent);
    console.log(JSON.stringify({ rows, state: nodes["#sv-state"].className, headers: words(header),
      localService: words(local.children[0]), remoteService: words(remote.children[0]),
      primary: [local, remote, find(nodes["#sv-list"], (node) => node.id === "sv-ATVP"), find(nodes["#sv-list"], (node) => node.id === "sv-ZONE")].map(primary),
      spare: (() => {  // a cookie-only service no series uses, with no cookie file: nothing to fix, so no lime Add
        box.S.authentication.SPARE = { service: "SPARE", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z" };
        box.S.authenticationMethods.SPARE = ["cookies"];
        box.renderServices();
        const row = find(nodes["#sv-list"], (node) => node.id === "sv-SPARE");
        return [primary(row), findAll(row, (node) => node.tag === "button").map((node) => node.textContent)];
      })(),
      expiring: (() => {  // a used cookie-only service whose only file runs out in 3 days: renewing it is the thing to do
        box.S.authentication.SOON = { service: "SOON", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z" };
        box.S.authenticationMethods.SOON = ["cookies"];
        box.S.config.series[9] = { service: "SOON" };
        vm.runInContext(`servicesCookies.files.SOON = [{ profile: "", count: 3, expires: ${now + 3 * 86400}, updated: ${now} }]`, box);
        box.renderServices();
        return primary(find(nodes["#sv-list"], (node) => node.id === "sv-SOON"));
      })() }));
  }
  if (scenario === "check_now") {
    const asked = [], timers = [];
    const passed = { checked: "2026-11-19T03:00:00Z", ok: true, failed: [], stages: { search: { ok: true, count: 2, found: true }, list: { ok: true, count: 3 },
      tracks: { ok: true, episode: "S01E03", video: 1, audio: 1 } } };
    const answers = [{ running: true, services: {} }, { running: true, services: {} }, { running: false, services: { HULU: passed } }];
    box.api = async (path, options = {}) => { asked.push(`${options.method || "GET"} ${path}`); return answers.shift(); };
    box.setTimeout = (fn) => { timers.push(fn); };
    box.S.authentication = { HULU: { service: "HULU", backend: "", state: "anonymous" } };
    box.S.authenticationMethods = { HULU: [] };
    box.S.authenticationSetups = [];
    box.S.config.series = { 1: { service: "HULU" } };
    vm.runInContext(`servicesCookies = { folder: "/cookies", files: {} }`, box);
    const button = nodes["#sv-check"], shown = () => findAll(nodes["#sv-list"], (node) => node.className === "sv-check").map((node) => node.textContent);
    await button.onclick();
    const clicked = { disabled: button.disabled, asked: [...asked], timers: timers.length };
    await timers.shift()();
    const running = { disabled: button.disabled, timers: timers.length, shown: shown() };
    await timers.shift()();
    const done = { disabled: button.disabled, asked: [...asked], timers: timers.length, shown: shown() };
    let told = "";
    box.toast = (message) => { told = message; };
    box.api = async () => { throw new Error("A download is running: check again when it ends"); };
    await button.onclick();
    console.log(JSON.stringify({ clicked, running, done, refused: { disabled: button.disabled, told, timers: timers.length } }));
  }
  if (scenario === "validated_cookie_only_missing") {
    box.S.authentication = {
      HULU: { service: "HULU", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z" },
    };
    box.S.authenticationMethods = { HULU: ["cookies"] };
    box.S.authenticationSetups = [];
    box.S.config.series = { 1: { service: "HULU" } };
    vm.runInContext('servicesCookies = { folder: "/cookies", files: { HULU: [] } }', box);
    box.renderServices();
    const row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    console.log(JSON.stringify({
      attention: !!row.dataset.attention,
      cookieStatus: find(row, (node) => node.className === "ck-pill bad")?.textContent,
    }));
  }
  if (scenario === "unreadable_cookie_file") {
    box.S.authentication = {};
    box.S.authenticationMethods = { HULU: ["cookies"] };
    box.S.authenticationSetups = [];
    box.S.config.series = { 1: { service: "HULU" } };
    vm.runInContext('servicesCookies = { folder: "/cookies", files: { HULU: [{ profile: "", count: 0, updated: null, expires: null, session: 0, expired: false, unreadable: true }] } }', box);
    box.renderServices();
    const row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    console.log(JSON.stringify({
      attention: !!row.dataset.attention,
      cookies: findAll(row.children.find((cell) => cell.children[0]?.textContent === "Cookies"), (node) => node.textContent && node.className !== "sv-k" && !(node.children || []).some((c) => c.textContent)).map((node) => node.textContent),
    }));
  }
  if (scenario === "validated_pairing_without_cookies") {
    box.S.authentication = {
      HULU: {
        service: "HULU", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z",
        authentication: { state: "authenticated", method: "pairing" },
      },
    };
    box.S.authenticationMethods = { HULU: ["pairing", "cookies"] };
    box.S.authenticationSetups = [];
    box.S.config.series = { 1: { service: "HULU" } };
    vm.runInContext('servicesCookies = { folder: "/cookies", files: { HULU: [] } }', box);
    box.renderServices();
    const row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    const pill = find(row, (node) => node.className?.split(" ").includes("ck-pill"));
    console.log(JSON.stringify({
      attention: !!row.dataset.attention,
      cookieStatus: pill?.textContent,
      cookieClass: pill?.className,
    }));
  }
  if (scenario === "validated_cookies_with_pairing_support_missing") {
    box.S.authentication = {
      HULU: {
        service: "HULU", backend: "", state: "validated", validated_at: "2026-11-15T00:00:00Z",
        authentication: { state: "authenticated", method: "cookies" },
      },
    };
    box.S.authenticationMethods = { HULU: ["pairing", "cookies"] };
    box.S.authenticationSetups = [];
    box.S.config.series = { 1: { service: "HULU" } };
    vm.runInContext('servicesCookies = { folder: "/cookies", files: { HULU: [] } }', box);
    box.renderServices();
    const row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    console.log(JSON.stringify({
      attention: !!row.dataset.attention,
      cookieStatus: find(row, (node) => node.className === "ck-pill bad")?.textContent,
    }));
  }
  if (scenario === "polling_follows_the_section") {
    const asked = [], painted = [];
    box.api = async (path) => { asked.push(path); return { running: 0, queued: 0, authentication: [], authentication_setups: [] }; };
    nodes["#sv-list"].replaceChildren = (...children) => painted.push(children.length);
    box.S.authenticationSetups = [setup];
    vm.runInContext('settingsSec = "connections"', box);
    await box.refreshBusy();
    await box.refreshHealth();
    vm.runInContext('settingsSec = "services-devices"', box);
    box.S.authenticationSetups = [];
    await box.refreshBusy();
    await box.refreshHealth();
    vm.runInContext('settingsSec = "downloading"', box);
    await box.refreshHealth();
    console.log(JSON.stringify({ asked: asked.filter((path) => path.startsWith("/api/status")), repaintedOnUnshackle: painted.length > 1 ? "more" : painted.length }));
  }
  if (scenario === "retry_retained_error") {
    box.S.authenticationSetups = [{ service: "PAIRED", backend: "", state: "error", failure: "network" }];
    const requests = [];
    box.api = async (_path, options = {}) => {
      requests.push(options.method);
      if (options.method === "POST") return { service: "PAIRED", backend: "", state: "authenticating" };
      throw new Error("Unexpected request");
    };
    box.renderServices();
    const row = find(nodes["#sv-list"], (node) => node.className === "sv-row");
    const buttons = findAll(row, (node) => node.tag === "button");
    await buttons.find((button) => button.textContent === "Retry").onclick();
    console.log(JSON.stringify({ controls: buttons.map((button) => button.textContent),
      primary: buttons.filter((button) => button.className.includes("primary")).map((button) => button.textContent), requests }));
  }
})().catch((error) => { console.error(error); process.exit(1); });
"""


def run_authentication_ui(scenario):
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node is not installed")
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    result = subprocess.run(
        ["node", "-e", AUTHENTICATION_UI_HARNESS, "--", str(static), json.dumps(scenario)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_unchanged_authentication_refresh_preserves_the_active_prompt():
    assert run_authentication_ui("unchanged_prompt_refresh") == {
        "sameNode": True,
        "value": "partly typed",
        "focused": True,
    }


def test_unrelated_authentication_refresh_preserves_the_active_prompt():
    assert run_authentication_ui("unrelated_service_refresh") == {
        "sameNode": True,
        "value": "partly typed",
        "focused": True,
    }


def test_health_refresh_preserves_the_active_prompt():
    assert run_authentication_ui("health_refresh") == {
        "sameNode": True,
        "value": "partly typed",
        "focused": True,
    }


def test_changed_or_terminal_prompt_state_replaces_the_active_input():
    assert run_authentication_ui("changed_and_terminal_prompt") == {
        "changed": {"sameNode": False, "value": "", "focused": False},
        "terminalHasInput": False,
    }


def test_supported_methods_do_not_hide_classified_authentication_status():
    assert run_authentication_ui("classified_status") == {
        "needsAction": "Sign-in needed",
        "validated": "Confirmed now",
    }


def test_only_the_selected_backend_authentication_row_is_actionable():
    assert run_authentication_ui("selected_backend_actions") == [
        {"name": "PAIRED · vpn", "label": "Sign-in needed", "controls": ["Sign in again"]},
        {"name": "OPEN", "label": "No sign-in required", "controls": []},
        {"name": "PAIRED", "label": "Confirmed now", "controls": []},
    ]


def test_active_named_backend_setup_remains_visible_without_status_history():
    assert run_authentication_ui("setup_without_status") == {
        "waiting": {
            "name": "PAIRED · vpn",
            "label": "Waiting for pairing approval",
            "prompt": "Approval response",
            "controls": ["Submit", "Cancel"],
        },
        "matchingStatusRows": 1,
        "terminal": {"label": "Sign-in cancelled", "hasInput": False},
        "reloadedRows": 0,
    }


def test_existing_setup_controls_survive_backend_selection_changes():
    assert run_authentication_ui("setup_after_backend_change") == {
        "waiting": [
            {"name": "PAIRED", "controls": []},
            {"name": "PAIRED · old", "controls": ["Submit", "Cancel"]},
        ],
        "errored": [  # a failed sign-in needs attention: its row comes first
            {"name": "PAIRED · old", "controls": ["Cancel"]},
            {"name": "PAIRED", "controls": []},
        ],
    }


def test_cancelled_authentication_is_rendered_until_the_next_refresh():
    assert run_authentication_ui("cancelled_then_refreshed") == {
        "cancelled": "Sign-in cancelled",
        "refreshed": "Sign-in needed",
    }


def test_service_identity_keeps_sign_in_methods_and_marks_a_primary_action_only_where_something_is_wrong():
    result = run_authentication_ui("cookies_per_service")
    assert result["headers"] == ["Service", "Sign-in status", "Cookies", "Used by"]
    assert result["localService"] == ["HULU", "Cookies", "Credentials"]
    assert result["remoteService"] == ["HULU", "vpn", "Cookies"]
    # an expired cookie in use, two healthy rows, an expired cookie no series uses
    assert result["primary"] == [["Sign in again"], [], [], ["Replace"]]
    assert result["spare"] == [[], ["Add"]]
    assert result["expiring"] == ["Replace"]


def test_each_service_row_joins_its_sign_in_and_its_cookie_files():
    result = run_authentication_ui("cookies_per_service")
    rows = {row["name"]: row for row in result["rows"]}
    assert [row["name"] for row in result["rows"]] == ["HULU", "ATVP", "EXTRA", "FAR · vpn", "MOVED", "OPEN", "PROG", "FALL", "GONE", "HULU · vpn", "ZONE"]
    assert rows["HULU"] == {
        "name": "HULU", "label": "Sign-in needed", "tone": "bad", "attention": True, "used": ["2 series", "Show series"],
        # the daily check: its result, the stage that failed, and the search shown (not alerted) even when it missed the series
        "signIn": ["Sign-in needed", "Sign in again", "Daily check: sign-in failed now", "Tracks: Sign-in expired", "Search results: 4, series not among them"],
        "cookies": ["HULU.txt", "Expired", "1 cookie · updated today", "Replace", "Delete",
                    "kids.txt", "Valid · 90 days left", "3 cookies · updated today", "Replace", "Delete"],
    }
    # another backend's row never gets the main Unshackle's cookie files, nor its series count
    assert rows["HULU · vpn"] == {
        "name": "HULU · vpn", "label": "Confirmed now", "tone": "ok", "signIn": ["Confirmed now"], "attention": False, "used": ["—"],
        "cookies": ["—", "Managed on that server", "Check"],
    }
    # a cookie-only sign-in only tests its cookie file: no sign-in button, a Check beside the file
    assert rows["ATVP"]["signIn"][0] == "Not checked yet" and rows["ATVP"]["tone"] == ""
    assert rows["ATVP"]["cookies"] == ["ATVP.txt", "Valid · 90 days left", "15 cookies · updated today", "Check", "Replace", "Delete"]
    # several files: the check uses its series' profile, so Check sits under them all, not beside one
    assert rows["ZONE"]["cookies"] == ["ZONE.txt", "Expired", "1 cookie · updated today", "Replace", "Delete",
                                       "kids.txt", "Valid · 90 days left", "3 cookies · updated today", "Replace", "Delete", "Check"]
    assert rows["EXTRA"]["cookies"] == ["EXTRA.txt", "Valid · 90 days left", "2 cookies · updated today", "Replace", "Delete"]  # its file is there: Replace, not Add
    assert rows["OPEN"]["cookies"] == ["Not needed"] and rows["OPEN"]["used"] == ["1 series", "Show series"]
    assert rows["OPEN"]["signIn"][-1] == "Daily check skipped: relayed through another server"  # a relay-only service has no stages
    assert rows["EXTRA"]["signIn"][-2:] == ["Not checked yet", "Daily check passed now"]  # a skipped search shows no line
    assert rows["PROG"]["signIn"][-1] == "Daily check skipped: its programmes are found one episode at a time"
    assert rows["ATVP"]["signIn"][-1] == "Daily check: not run yet"
    # a service only a fallback uses counts no series, yet it is checked: its result shows; unchecked, it shows nothing
    assert rows["FALL"]["used"] == ["No series"] and rows["FALL"]["signIn"][-2:] == ["Daily check passed now", "Search results: 2"]
    assert not [line for line in rows["ZONE"]["signIn"] if line.startswith("Daily check")]
    # a result kept from another backend (the service was moved to this one since) is not this backend's
    assert rows["MOVED"]["signIn"][-1] == "Daily check: not run yet"
    # and one kept on this very backend shows on its row, a skipped one too
    assert rows["FAR · vpn"]["signIn"][-1] == "Daily check skipped: relayed through another server"
    # the last series of a service is gone: its kept result is no longer shown (the next run drops it)
    assert rows["GONE"]["used"] == ["No series"] and not [line for line in rows["GONE"]["signIn"] if "check" in line or "Listing" in line]
    assert result["state"] == "sx-state down"


def test_check_now_starts_a_run_and_follows_it_until_it_ends():
    result = run_authentication_ui("check_now")
    assert result["clicked"] == {"disabled": True, "asked": ["POST /api/service-checks"], "timers": 1}
    assert result["running"] == {"disabled": True, "timers": 1, "shown": ["Daily check: not run yet"]}  # asked again while it runs
    assert result["done"] == {"disabled": False, "asked": ["POST /api/service-checks", "GET /api/service-checks", "GET /api/service-checks"],
                              "timers": 0, "shown": ["Daily check passed now", "Search results: 2"]}
    # refused (a download runs, or a check already does): said, and the button is free again
    assert result["refused"] == {"disabled": False, "told": "A download is running: check again when it ends", "timers": 0}


def test_validated_cookie_only_service_still_reports_a_deleted_cookie_file():
    assert run_authentication_ui("validated_cookie_only_missing") == {
        "attention": True,
        "cookieStatus": "Missing",
    }


def test_an_unreadable_cookie_file_is_shown_as_such():
    # the server lists a file it can't read instead of failing the whole list; the row says so and asks for attention
    assert run_authentication_ui("unreadable_cookie_file") == {
        "attention": True,
        "cookies": ["HULU.txt", "Unreadable", "Replace", "Delete"],  # its file is there: Replace, not Add
    }


def test_validated_pairing_service_does_not_require_a_cookie_file():
    assert run_authentication_ui("validated_pairing_without_cookies") == {
        "attention": False,
        "cookieStatus": "No cookie file",
        "cookieClass": "ck-pill absent",
    }


def test_validated_cookie_session_still_requires_its_file_when_pairing_is_only_supported():
    assert run_authentication_ui("validated_cookies_with_pairing_support_missing") == {
        "attention": True,
        "cookieStatus": "Missing",
    }


@pytest.mark.parametrize("counts, summary", [
    ({"confirmed": 2, "needs": 0, "unchecked": 12}, "2 services confirmed · 12 not checked yet"),
    ({"confirmed": 1, "needs": 1, "unchecked": 1}, "1 service confirmed · 1 needs sign-in · 1 not checked yet"),
    ({"confirmed": 0, "needs": 3, "unchecked": 0}, "3 need sign-in"),
    ({"confirmed": 0, "needs": 0, "unchecked": 0}, ""),
])
def test_sign_in_counts_are_worded_with_their_own_singular_and_plural(counts, summary):
    assert run_page_function("signInSummary", counts) == summary


def test_sign_in_polling_follows_the_services_section():
    result = run_authentication_ui("polling_follows_the_section")
    assert result == {"asked": ["/api/status?auth=1", "/api/status?auth=1", "/api/status"], "repaintedOnUnshackle": 1}


def test_retained_authentication_error_keeps_cancel_and_posts_retry_directly():
    assert run_authentication_ui("retry_retained_error") == {
        "controls": ["Retry", "Cancel"],
        "primary": ["Retry"],  # its sign-in failed: Retry is the thing to do
        "requests": ["POST"],
    }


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


def test_stats_weeks_start_on_monday_in_the_app_s_time_zone(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web.sonarr_sync, "LOCAL", ZoneInfo("Asia/Tokyo"))
    now = datetime(2026, 11, 9, 3, tzinfo=timezone.utc)  # Monday 12:00 in Tokyo
    card = lambda started: {"started": started, "ended": started, "service": "MLT", "outcome": "downloaded"}
    # Monday 08:00 and Sunday 23:00 in Tokyo: both still Sunday in UTC
    s = web.stats_of([card("2026-11-08T23:00:00+00:00"), card("2026-11-08T14:00:00+00:00")], now)
    assert [(w["start"], w["downloaded"]) for w in s["weeks"][-2:]] == [("2026-11-02", 1), ("2026-11-09", 1)]


# Runs one of the page's own functions, so its previews are held to what the server does.
PREVIEW_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const js = (name) => fs.readFileSync(process.argv[1] + "/js/" + name, "utf8");
const pick = (src, re) => { const m = src.match(re); if (!m) throw new Error("not found: " + re); return m[0]; };
const { fn, args } = JSON.parse(process.argv[2]);
const quality = () => [
  pick(js("quality.js"), /^const HEIGHTS = .*$/m),
  pick(js("quality.js"), /^const heightClass = .*$/m),
  pick(js("quality.js"), /^const eqHeight = .*?^\};$/ms),
  pick(js("quality.js"), /^const ranges = .*$/m),
  pick(js("quality.js"), /^const fitsStep = .*?;$/ms),
  pick(js("quality.js"), /^const stepOf = .*$/m),
];
const code = {
  serviceEpisode: () => [pick(js("series.js"), /^const pad2 = .*$/m), pick(js("series.js"), /^function serviceEpisode\(.*?^\}/ms)],
  nextSyncAt: () => [pick(js("settings-services.js"), /^function nextSyncAt\(.*?^\}/ms)],
  authenticationLabel: () => [
    pick(js("services.js"), /^const AUTH_METHOD_LABELS = .*?;$/m),
    pick(js("services.js"), /^const AUTH_FAILURE_LABELS = .*?;$/m),
    pick(js("services.js"), /^function authenticationLabel\(.*?^\}/ms),
  ],
  signInSummary: () => [pick(js("services.js"), /^function signInSummary\(.*?^\}/ms)],
  broadcastDates: () => [
    pick(js("schedule.js"), /^const isoDay = .*$/m),
    pick(js("series.js"), /^const weekday = .*$/m),
    pick(js("series.js"), /^function broadcastCount\(.*?^\}/ms),
    pick(js("series.js"), /^function broadcastDates\(.*?^\}/ms),
  ],
  stepOf: quality,
  fitsStep: quality,
}[fn]().join("\n");
const box = { Intl, Date, Number, String };
vm.createContext(box);
vm.runInContext(code + `\nthis.out = ${fn};`, box);
const [first, ...rest] = args;
const result = fn === "nextSyncAt" ? box.out(new Date(first), ...rest).toISOString()
  : fn === "broadcastDates" ? [...box.out(first, ...rest)].map(([id, at]) => [id, at.getTime() / 1000])
  : box.out(first, ...rest);
console.log(JSON.stringify(result));
"""


def run_page_function(fn, *args):
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    out = subprocess.run(["node", "-e", PREVIEW_HARNESS, "--", str(static), json.dumps({"fn": fn, "args": args})], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def reloaded_web(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    return importlib.reload(unshacklarr.web)


def test_the_page_preview_skips_episode_zero_as_the_server_does(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    for conf, number in (({"episode_offset": -1}, 1), ({}, 0), ({"episode_offset": -3}, 3)):
        assert run_page_function("serviceEpisode", conf, 1, number) is None
        assert web.sonarr_sync.service_episode(conf, 1, number) is None
    assert run_page_function("serviceEpisode", {"episode_offset": -1}, 1, 2) == "S01E01"


def test_the_page_next_sync_is_the_servers_in_the_apps_zone(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    web = reloaded_web(tmp_path, monkeypatch)
    noon = datetime(2026, 11, 11, 12, 30, tzinfo=timezone.utc)  # the browser (the suite runs in Paris) and the app differ
    cases = [(noon, "Australia/Melbourne", 4), (noon, "Asia/Kolkata", 2), (noon, "America/St_Johns", 3), (noon, "UTC", 24),
             (datetime(2026, 10, 3, 14, 30, tzinfo=timezone.utc), "Australia/Melbourne", 4),  # Melbourne's clocks go forward that night
             (datetime(2026, 4, 4, 14, 30, tzinfo=timezone.utc), "Australia/Melbourne", 4),  # and back
             (datetime(2026, 10, 3, 15, 30, tzinfo=timezone.utc), "Australia/Melbourne", 2),  # 02:00 is skipped that night
             (datetime(2026, 4, 4, 14, 30, tzinfo=timezone.utc), "Australia/Melbourne", 1),  # 02:00 comes twice that night
             (datetime(2026, 4, 4, 14, 30, tzinfo=timezone.utc), "Australia/Melbourne", 2),
             (datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc), "Antarctica/Troll", 1),  # clocks go back two hours
             (datetime(2026, 10, 5, 19, 30, tzinfo=timezone.utc), "Europe/Paris", 5)]  # 21:30: the grid starts again at midnight
    for now, zone, every in cases:
        monkeypatch.setattr(web.sonarr_sync, "LOCAL", ZoneInfo(zone))
        monkeypatch.setitem(web.sonarr_sync.SETTINGS, "sync_every_hours", every)
        server = web.next_sync(now).astimezone(timezone.utc)
        assert server > now, zone  # a sync already past would run again every second
        given_local = web.next_sync(now.astimezone(ZoneInfo(zone))).astimezone(timezone.utc)
        assert given_local == server, zone  # given in the app's zone: the same instant
        page = run_page_function("nextSyncAt", now.isoformat(), every, zone)
        assert datetime.fromisoformat(page.replace("Z", "+00:00")) == server, zone


@pytest.mark.parametrize(
    ("observation", "label"),
    [
        ({"state": "ready", "available_methods": ["pairing", "cookies"]}, "Not signed in"),  # the methods have their own column
        ({"state": "session_present", "method": "cookies"}, "Cookies session available"),
        ({"state": "session_expired", "method": "pairing"}, "Pairing session expired"),
        ({"state": "session_rejected", "method": "pairing"}, "Pairing session rejected"),
        ({"state": "repairing", "method": "cookies"}, "Repairing cookies session"),
        ({"state": "renewing", "method": "pairing"}, "Renewing pairing session"),
        (
            {
                "state": "fallback",
                "method": "pairing",
                "next_method": "cookies",
                "failure": "authentication_rejected",
            },
            "Pairing rejected · trying cookies",
        ),
        (
            {"state": "fallback", "method": "pairing", "next_method": "cookies", "failure": "network"},
            "Pairing failed · network · trying cookies",
        ),
        ({"state": "waiting", "method": "pairing"}, "Waiting for pairing approval"),
        ({"state": "authenticated", "method": "cookies"}, "Signed in with cookies"),
        ({"state": "timed_out", "method": "pairing"}, "Pairing timed out"),
        ({"state": "cancelled", "method": "pairing"}, "Sign-in cancelled"),
        ({"state": "error", "method": "pairing", "failure": "network"}, "Sign-in failed · network"),
        ({"state": "authenticating", "method": "pairing"}, "Signing in"),
    ],
)
def test_authentication_lifecycle_labels_are_fixed_and_redacted(observation, label):
    assert run_page_function("authenticationLabel", observation) == label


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


def test_browser_response_errors_lead_with_the_cause_and_use_translations():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    source = (Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "core.js").read_text()
    function = source[source.index("async function responseError"):source.index("async function api")]
    script = r'''
const translated = [];
const tr = (text) => { translated.push(text); return `translated: ${text}`; };
''' + function + r'''
const response = (body) => ({ status: 503, statusText: "Service Unavailable", text: async () => body });
Promise.all([responseError(response("Wrong password: try again")), responseError(response("<html>down</html>"))])
  .then(([plain, html]) => console.log(JSON.stringify({
    plain: { message: plain.message, detail: plain.detail },
    html: { message: html.message, detail: html.detail },
    control: errorDetail(plain),
    translated,
  })));
'''
    run = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    context = "DownStream answered HTTP 503: Service Unavailable. Try again."
    # the server's own words alone: "answered HTTP 503" ahead of them pushes the cause out of a narrow field
    assert result["plain"] == {"message": "translated: Wrong password: try again", "detail": "Wrong password: try again"}
    assert result["html"] == {"message": f"translated: {context}", "detail": ""}
    assert result["control"] == "Wrong password: try again"
    assert result["translated"] == ["Wrong password: try again", context]


def test_browser_response_errors_redact_sensitive_detail():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    source = (Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "core.js").read_text()
    function = source[source.index("async function responseError"):source.index("async function api")]
    script = r'''
const tr = (text) => text;
''' + function + r'''
const privateValue = "not-for-display-123";
const body = `Wrong password: retry\nGET /callback?access_token=${privateValue}\nX-Secret-Key: ${privateValue}\nhttp://:${privateValue}@example.invalid`;
const response = { status: 401, statusText: "Unauthorized", text: async () => body };
responseError(response).then((error) => console.log(JSON.stringify({
  message: error.message,
  detail: error.detail,
  control: errorDetail(error),
  privateValue,
})));
'''
    run = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["privateValue"] not in result["message"]
    assert result["privateValue"] not in result["detail"]
    assert "access_token=***" in result["detail"]
    assert "X-Secret-Key: ***" in result["detail"]
    assert "http://***@example.invalid" in result["detail"]
    assert result["control"].startswith("Wrong password: retry")


def test_browser_response_error_redaction_is_linear():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    source = (Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "core.js").read_text()
    function = source[source.index("async function responseError"):source.index("async function api")]
    script = r'''
const tr = (text) => text;
''' + function + r'''
const body = "//" + ":".repeat(100000);
const response = { status: 500, statusText: "Error", text: async () => body };
responseError(response).then((error) => console.log(error.detail.length));
'''
    run = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=1)
    assert run.returncode == 0, run.stderr
    assert int(run.stdout) == 100002


# Runs the page's real fetchDays against a /api/calendar that, like the route, answers by air date only.
CALENDAR_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const line = (name) => src.match(new RegExp(`^const ${name} = .*$`, "m"))[0];
const scenario = JSON.parse(process.argv[2]);
const at = (offset) => new Date(2026, 0, 1 + offset, 12);  // local noon, offset days from the first loaded day
const episode = { tvdbId: 1, sxxeyy: "S01E01", airDateUtc: at(scenario.aired).toISOString(), release: at(scenario.released).toISOString() };
const ctx = { cal: { byDay: new Map(), fetched: new Set(), placed: new Map() }, requests: 0, fetchNetworks() {}, Date, Set, Map };
ctx.api = async (url) => {
  ctx.requests++;
  const [, start, days] = url.match(/start=([\d-]+)&days=(\d+)/);
  const from = new Date(start + "T00:00"), to = new Date(from); to.setDate(to.getDate() + Number(days));
  const air = new Date(episode.airDateUtc);
  return air >= from && air < to ? [episode] : [];
};
vm.createContext(ctx);
vm.runInContext(["startOfDay", "addDays", "isoDay"].map(line).join("\n") + "\n" + (src.match(/^const EARLY_DAYS_MAX = .*$/m) || [""])[0] + "\n" + grab("fetchDays"), ctx);
(async () => {
  for (const [from, days] of scenario.fetches) await ctx.fetchDays(at(from), days);
  const found = [...ctx.cal.byDay].filter(([, list]) => list.length).map(([day, list]) => [day, list.length]);
  console.log(JSON.stringify({ found, requests: ctx.requests }));
})();
"""


def calendar_fetches(aired: int, released: int, fetches: list[list[int]]) -> dict:
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "schedule.js"
    scenario = {"aired": aired, "released": released, "fetches": fetches}
    out = subprocess.run(["node", "-e", CALENDAR_HARNESS, "--", str(script), json.dumps(scenario)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_calendar_shows_an_early_release_whose_airing_is_after_the_loaded_range():
    # a month grid of 42 days from day 0; out on its last day, airing 3 days after it
    shown = calendar_fetches(aired=45, released=41, fetches=[[0, 42]])
    assert shown["found"] == [["2026-02-11", 1]]
    assert shown["requests"] == 1


def test_calendar_shows_an_early_release_once_after_the_next_month_is_opened():
    shown = calendar_fetches(aired=45, released=41, fetches=[[0, 42], [42, 42]])
    assert shown["found"] == [["2026-02-11", 1]]  # on its release day, not also on the day it airs
    assert shown["requests"] == 2


def test_calendar_moves_an_early_release_to_its_release_day_when_the_earlier_month_loads_second():
    shown = calendar_fetches(aired=45, released=41, fetches=[[42, 42], [0, 42]])
    assert shown["found"] == [["2026-02-11", 1]]


# Runs the Schedule's real week, month and details helpers in Europe/Paris: DST ended 2026-10-25 and began 2026-03-29.
SCHEDULE_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const line = (name) => src.match(new RegExp(`^const ${name} = .*$`, "m"))[0];
const grab = (name) => {  // a function, to its closing brace
  const start = src.search(new RegExp(`^function ${name}\\b`, "m"));
  let depth = 0, i = src.indexOf("{", src.indexOf(")", start));
  for (let j = i; j < src.length; j++) { depth += src[j] === "{" ? 1 : src[j] === "}" ? -1 : 0; if (!depth) return src.slice(start, j + 1); }
};
const scenario = process.argv[2];
const at = (y, m, d, h = 12) => new Date(y, m - 1, d, h);
const mk = (extra = {}) => ({ hidden: true, attrs: {}, isConnected: true, setAttribute(k, v) { this.attrs[k] = String(v); }, replaceChildren() {},
  focus() { ctx.focused = this; }, ...extra });
const ctx = { Date, Map, Set, Object, Boolean, Math, innerWidth: 1280, innerHeight: 800, loads: [], phone: false, focused: null,
  loadWeek() { ctx.loads.push("week"); }, loadMonth() { ctx.loads.push("month"); }, detailsNode: () => ({}), phoneLayout: () => ctx.phone };
vm.createContext(ctx);
vm.runInContext(["startOfDay", "addDays", "isoDay", "weekStartOf", "monthStartOf", "inMonth", "dayOfKey", "cal", "det", "shellQuote"].map(line).join("\n") + "\n"
  + ["moveWeek", "moveMonth", "pickDay", "switchView", "detailsPlan", "popoverPlace", "placeDetails", "openDetails", "closeDetails", "detailsKey"].map(grab).join("\n"), ctx);
const run = (code) => vm.runInContext(code, ctx);
const cal = run("cal");
const week = (start) => run(`Array.from({ length: 7 }, (_, i) => isoDay(addDays(new Date(${start.getTime()}), i)))`);
const out = {};
if (scenario === "weeks") {
  for (const [name, date, step] of [["month", at(2026, 10, 28), 1], ["monthBack", at(2026, 10, 28), -2], ["dstEnd", at(2026, 10, 19, 0), 1], ["dstEndBack", at(2026, 10, 26, 0), -1],
      ["dstStart", at(2026, 3, 23, 0), 1], ["dstStartBack", at(2026, 4, 6, 0), -1], ["year", at(2026, 12, 31), 1]]) {
    cal.date = date; run(`moveWeek(${step})`);
    const start = run("weekStartOf(cal.date)");
    out[name] = { date: run("isoDay(cal.date)"), start: run(`isoDay(weekStartOf(cal.date))`), days: week(start), weekday: start.getDay() };
  }
  out.loads = ctx.loads;
} else if (scenario === "views") {
  cal.date = at(2026, 10, 28); cal.month = null;
  run('switchView("month")'); out.toMonth = run("({ month: isoDay(cal.month), pick: cal.pick })");
  run('pickDay("2026-11-02")'); out.pickedOut = run("({ month: isoDay(cal.month), date: isoDay(cal.date), pick: cal.pick })");  // a day of the next month, shown in October's grid
  run('switchView("week")'); out.toWeek = run("({ start: isoDay(weekStartOf(cal.date)), pick: cal.pick })");
  run('switchView("month")'); out.backToMonth = run("({ month: isoDay(cal.month), pick: cal.pick })");
  cal.month = at(2026, 1, 1, 0); cal.date = at(2026, 1, 31, 0); run("moveMonth(1)");
  out.shortMonth = run("({ month: isoDay(cal.month), date: isoDay(cal.date), pick: cal.pick })");
  run("moveMonth(-1)"); out.back = run("({ month: isoDay(cal.month), date: isoDay(cal.date) })");
  run("moveMonth(0)"); out.today = run("({ month: isoDay(cal.month), same: cal.pick === isoDay(cal.date) && cal.pick === isoDay(new Date()) })");
  out.loads = ctx.loads;
} else if (scenario === "plan") {
  const cmd = ["unshackle", "dl", "-w", "S01E02", "it's here"];
  const plan = (d) => run(`detailsPlan(${JSON.stringify(d)})`);
  out.unmanaged = plan({ managed: false, command: cmd, episodeId: 5 });
  out.onDisk = plan({ managed: true, hasFile: true, command: cmd, episodeId: 5 });
  out.skipped = plan({ managed: true, command: null, episodeId: 5 });
  out.todo = plan({ managed: true, command: cmd, episodeId: 5 });
  out.noEpisodeId = plan({ managed: true, command: cmd });
} else if (scenario === "place") {
  const place = (a, w, h, vw, vh) => run(`popoverPlace(${JSON.stringify(a)}, ${w}, ${h}, ${vw}, ${vh})`);
  out.right = place({ left: 100, right: 268, top: 300 }, 380, 300, 1280, 800);
  out.left = place({ left: 1000, right: 1168, top: 700 }, 380, 300, 1280, 800);
  out.narrow = place({ left: 300, right: 468, top: 100 }, 380, 300, 720, 800);
  out.tall = place({ left: 100, right: 268, top: 300 }, 380, 2000, 1280, 800);
} else {
  const pop = mk({ offsetWidth: 380, scrollHeight: 300, style: {} }), dlg = mk({ open: false, showModal() { this.open = true; }, close() { this.open = false; } });
  const card = { getBoundingClientRect: () => ({ left: 100, right: 268, top: 300 }) };
  const trigger = mk({ closest: () => card });
  ctx.$ = (sel) => sel === "#sched-pop" ? pop : dlg;
  const escape = () => { const e = { key: "Escape", prevented: false, preventDefault() { this.prevented = true; } }; ctx.detailsKey(e); return e.prevented; };
  const state = () => ({ expanded: trigger.attrs["aria-expanded"], popHidden: pop.hidden, dialogOpen: dlg.open, focus: ctx.focused === trigger ? "trigger" : ctx.focused === pop ? "popover" : ctx.focused === null ? "none" : "other", open: run("det.trigger !== null") });
  out.idle = escape();  // nothing open: Escape is not taken
  ctx.openDetails(trigger, { tvdbId: 1 }, "k"); out.opened = state(); out.placed = { left: pop.style.left, top: pop.style.top, maxHeight: pop.style.maxHeight };
  ctx.focused = null; out.escaped = escape(); out.afterEscape = state();
  ctx.focused = null; ctx.phone = true;  // a phone: a dialog, closed by the browser's own Escape, which comes back as "close"
  ctx.openDetails(trigger, { tvdbId: 1 }, "k"); out.phoneOpened = state(); out.phoneEscapeTaken = escape();
  dlg.open = false; ctx.closeDetails(); out.phoneClosed = state();
  ctx.phone = false; ctx.focused = null;
  ctx.openDetails(trigger, { tvdbId: 1 }, "k"); trigger.isConnected = false; ctx.focused = null; ctx.closeDetails();  // its card was redrawn away
  out.gone = ctx.focused;
}
console.log(JSON.stringify(out));
"""


def schedule_run(scenario: str) -> dict:
    import os
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "schedule.js"
    out = subprocess.run(["node", "-e", SCHEDULE_HARNESS, "--", str(script), scenario], capture_output=True, text=True,
                         env={**os.environ, "TZ": "Europe/Paris"})
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def week_of(first: str, last: str) -> list[str]:
    from datetime import date, timedelta
    start = date.fromisoformat(first)
    assert (date.fromisoformat(last) - start).days == 6
    return [(start + timedelta(days=i)).isoformat() for i in range(7)]


def test_the_week_board_moves_by_whole_weeks_across_month_and_year_boundaries():
    weeks = schedule_run("weeks")
    assert weeks["month"]["date"] == "2026-11-04" and weeks["month"]["days"] == week_of("2026-11-02", "2026-11-08")  # Wed 28 Oct, next week
    assert weeks["monthBack"]["days"] == week_of("2026-10-12", "2026-10-18")
    assert weeks["year"]["days"] == week_of("2027-01-04", "2027-01-10")
    assert {w["weekday"] for w in weeks.values() if isinstance(w, dict)} == {1}  # always from a Monday
    assert weeks["loads"] == ["week"] * 7


def test_the_week_board_keeps_seven_distinct_days_across_a_clock_change():
    weeks = schedule_run("weeks")
    # Mon 19 Oct, a week on: Sunday 25 Oct has 25 hours, a plain 7 x 24 h would stop on Sunday 23:00
    assert weeks["dstEnd"]["date"] == "2026-10-26" and weeks["dstEnd"]["days"] == week_of("2026-10-26", "2026-11-01")
    assert weeks["dstEndBack"]["days"] == week_of("2026-10-19", "2026-10-25")
    assert weeks["dstStart"]["days"] == week_of("2026-03-30", "2026-04-05")  # Sunday 29 March has 23 hours
    assert weeks["dstStartBack"]["days"] == week_of("2026-03-30", "2026-04-05")


def test_week_and_month_share_the_chosen_date():
    views = schedule_run("views")
    assert views["toMonth"] == {"month": "2026-10-01", "pick": "2026-10-28"}  # Week's day is Month's picked day
    assert views["pickedOut"] == {"month": "2026-10-01", "date": "2026-11-02", "pick": "2026-11-02"}  # the grid stays on October
    assert views["toWeek"] == {"start": "2026-11-02", "pick": None}  # Week shows the week of the day Month picked
    assert views["backToMonth"] == {"month": "2026-11-01", "pick": "2026-11-02"}
    assert views["shortMonth"] == {"month": "2026-02-01", "date": "2026-02-28", "pick": None}  # 31 January, a month on
    assert views["back"] == {"month": "2026-01-01", "date": "2026-01-28"}
    assert views["today"] == {"month": views["today"]["month"], "same": True}
    assert views["loads"] == ["month"] * 3


def test_a_week_or_month_left_before_its_load_failed_does_not_replace_the_one_shown():
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const line = (name) => src.match(new RegExp(`^const ${name} = .*$`, "m"))[0];
const grab = (name) => {
  const start = src.search(new RegExp(`^async function ${name}\\b`, "m"));
  let depth = 0; const i = src.indexOf("{", src.indexOf(")", start));
  for (let j = i; j < src.length; j++) { depth += src[j] === "{" ? 1 : src[j] === "}" ? -1 : 0; if (!depth) return src.slice(start, j + 1); }
};
const shown = {}, pending = [];
const ctx = { Date, Map, Set, view: "week", drawn: [],
  $: (sel) => ({ replaceChildren: (...c) => { shown[sel] = c.length ? c[0] : "empty"; } }),
  loading: () => "loading", failed: () => "failed", renderRange() {}, schedView: () => ctx.view,
  renderWeek() { ctx.drawn.push("week"); }, renderMonth() { ctx.drawn.push("month"); },
  fetchDays: () => new Promise((resolve, reject) => pending.push({ resolve, reject })) };
vm.createContext(ctx);
vm.runInContext(["startOfDay", "addDays", "isoDay", "weekStartOf", "cal"].map(line).join("\n") + "\n" + grab("loadWeek") + "\n" + grab("loadMonth"), ctx);
(async () => {
  const cal = vm.runInContext("cal", ctx), tick = () => new Promise((r) => setTimeout(r));
  cal.date = new Date(2026, 10, 18); const old = ctx.loadWeek();
  cal.date = new Date(2026, 10, 25); const now = ctx.loadWeek();
  pending[1].resolve(); await now; pending[0].reject(new Error("timed out")); await old; await tick();
  const week = { board: shown["#week-board"], drawn: ctx.drawn.slice() };
  ctx.view = "month"; ctx.drawn = []; shown["#cal-day"] = "a day's cards";
  cal.month = new Date(2026, 9, 1); const oldMonth = ctx.loadMonth();
  const cleared = shown["#cal-day"];
  cal.month = new Date(2026, 10, 1); const nowMonth = ctx.loadMonth();
  pending[3].resolve(); await nowMonth; pending[2].reject(new Error("timed out")); await oldMonth;
  console.log(JSON.stringify({ week, month: { grid: shown["#cal-grid"], drawn: ctx.drawn, dayCleared: cleared } }));
})();
"""
    path = Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "schedule.js"
    out = subprocess.run(["node", "-e", script, "--", str(path)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"week": {"board": "loading", "drawn": ["week"]},
                                      "month": {"grid": "loading", "drawn": ["month"], "dayCleared": "empty"}}


def test_schedule_details_offer_the_command_for_yours_and_download_only_while_not_on_disk():
    plan = schedule_run("plan")
    nothing = {"command": "", "skipped": False, "download": False}
    assert plan["unmanaged"] == nothing  # another series: nothing to run
    assert plan["onDisk"]["command"] and plan["onDisk"]["download"] is False  # the command, as the list row showed it
    assert plan["skipped"] == {"command": "", "skipped": True, "download": False}  # the offset note instead
    assert plan["todo"] == {"command": "unshackle dl -w S01E02 'it'\\''s here'", "skipped": False, "download": True}
    assert plan["noEpisodeId"]["command"] and plan["noEpisodeId"]["download"] is False


def test_the_details_popover_stays_inside_the_window():
    place = schedule_run("place")
    assert place["right"] == {"left": 276, "top": 300, "maxHeight": 784}  # beside its card, on the right
    assert place["left"] == {"left": 612, "top": 492, "maxHeight": 784}  # no room on the right: the left; lifted to fit
    assert place["narrow"]["left"] == 8  # neither side fits: against the window's edge
    assert place["tall"] == {"left": 276, "top": 8, "maxHeight": 784}  # taller than the window: it scrolls inside


def test_escape_closes_the_details_and_returns_to_the_cards_name():
    out = schedule_run("escape")
    assert out["idle"] is False  # Escape with nothing open is left to the page
    assert out["opened"] == {"expanded": "true", "popHidden": False, "dialogOpen": False, "focus": "popover", "open": True}
    assert out["placed"] == {"left": "276px", "top": "300px", "maxHeight": "784px"}
    assert out["escaped"] is True
    assert out["afterEscape"] == {"expanded": "false", "popHidden": True, "dialogOpen": False, "focus": "trigger", "open": False}
    assert out["phoneOpened"] == {"expanded": "true", "popHidden": True, "dialogOpen": True, "focus": "none", "open": True}  # a modal dialog on a phone
    assert out["phoneEscapeTaken"] is False  # the dialog's own Escape closes it ...
    assert out["phoneClosed"] == {"expanded": "false", "popHidden": True, "dialogOpen": False, "focus": "trigger", "open": False}  # ... and focus comes back
    assert out["gone"] is None  # its card was redrawn away: nothing to focus


# Runs the page's real liveTick and openActivity with a /api/runs that answers only when the test says so.
ACTIVITY_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const ctx = {
  scenario: process.argv[2],
  pending: [],  // one resolver per /api/runs request not answered yet
  drawn: [],
  api: (url) => new Promise((resolve) => { if (url === "/api/runs") ctx.pending.push(resolve); else resolve({ items: [] }); }),
  $: () => ({ hidden: false, textContent: "", replaceChildren() {} }),
  failed: () => ({}), clearTimeout() {}, setTimeout() {}, setImmediate, console, activityLater() {}, followLive() {}, liveFeed: null,
};
vm.createContext(ctx);
vm.runInContext(`
let runsSeq = 0, runCards = [], runsTimer = null;
const isLive = (c) => c.outcome === "running";
const renderConsole = () => drawn.push(runCards.map((c) => c.id));
${grab("further")}
const speedLog = {}, muxLog = {}, barWidths = new Map(), thumbs = new Map(), tracksOpen = new Set();
${grab("forgetGoneRuns")}
${grab("openActivity")}
${src.slice(src.indexOf("let feedReloading"), src.indexOf("function liveTick"))}
${grab("liveTick")}
const tick = (ids) => liveTick(JSON.stringify(ids.map((id) => ({ id }))));
const card = (id, outcome, p) => ({ id, outcome, p });
const settle = () => new Promise((r) => setImmediate(r));
(async () => {
  if (scenario === "feed") {
    tick([1]); tick([1]); tick([1]);  // a download started: every message still sees a mismatch
    const inFlight = pending.length;
    pending[0]([card(1, "running")]); await settle();
    console.log(JSON.stringify({ inFlight, asked: pending.length, drawn }));
  } else if (scenario === "missed") {
    tick([1]);  // the feed's reload
    tick([1, 2]);  // another started while it was on its way: the feed says so once, and no more while nothing moves
    pending[0]([card(1, "running")]); await settle();  // an answer from before the second one started
    const asked = pending.length;
    pending[1]([card(1, "running"), card(2, "running")]); await settle();
    console.log(JSON.stringify({ asked, drawn }));
  } else if (scenario === "brief") {
    tick([1]); pending[0]([card(1, "running")]); await settle();  // one download, drawn
    tick([1, 2]);  // a second starts: the feed's reload
    tick([1, 2, 3]);  // a third starts while it is on its way: kept
    tick([1, 2]);  // and ends at once: this one matches nothing new on its own
    pending[1]([card(1, "running"), card(2, "running")]); await settle();  // an answer from before the third
    const asked = pending.length;
    pending[2]([card(1, "running", 90), card(2, "running", 90), card(3, "downloaded", 90)]); await settle();
    console.log(JSON.stringify({ asked, progress: runCards.map((c) => c.p) }));  // the follow-up's answer, not the older tick
  } else if (scenario === "newer") {
    tick([1]); pending[0]([card(1, "running", 0)]); await settle();
    tick([1, 2]);  // a second starts: the feed's reload
    liveTick(JSON.stringify([{ id: 1, outcome: "running", p: 10 }]));  // the second ended; the first at 10
    pending[1]([card(1, "running", 60), card(2, "downloaded", 100)]); await settle();  // newer: the first at 60
    console.log(JSON.stringify({ asked: pending.length, progress: runCards.map((c) => c.p) }));
  } else if (scenario === "ended") {
    tick([1]); pending[0]([card(1, "running")]); await settle();
    tick([1, 2]);  // a second starts: the feed's reload
    tick([1]);  // and ends while it is on its way
    pending[1]([card(1, "running"), card(2, "running")]); await settle();  // an answer from before it ended
    console.log(JSON.stringify({ asked: pending.length }));
  } else if (scenario === "progress") {
    const at = (p) => liveTick(JSON.stringify([{ id: 1, outcome: "running", p }, { id: 2, outcome: "running", p }]));
    tick([1]);  // the feed's reload
    at(10);  // another started while it was on its way: kept for after it
    openActivity();  // Reload pressed meanwhile: its answer brings both
    pending[1]([card(1, "running"), card(2, "running")]); await settle();
    at(60);  // newer progress, the cards now match: drawn at once
    pending[0]([card(1, "running")]); await settle();  // the feed's own reload ends last, and replays what it kept
    console.log(JSON.stringify({ progress: runCards.map((c) => c.p) }));
  } else {
    tick([1]);  // the feed's reload
    openActivity();  // Stop pressed meanwhile
    pending[1]([card(2, "stopped")]); await settle();
    pending[0]([card(1, "running")]); await settle();  // the older answer arrives last
    console.log(JSON.stringify({ drawn }));
  }
})();
`, ctx);
"""


def run_activity(scenario):
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "activity.js"
    out = subprocess.run(["node", "-e", ACTIVITY_HARNESS, "--", str(script), scenario], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_live_feed_has_one_history_reload_in_flight_and_draws_its_answer():
    result = run_activity("feed")
    assert result["inFlight"] == 1  # a slow /api/runs is not asked again by every message
    assert result["asked"] == 1 and result["drawn"][-1] == [1]  # its answer is used, and nothing asked again


def test_a_change_the_feed_said_during_its_reload_is_reloaded_after():
    result = run_activity("missed")
    assert result["asked"] == 2 and result["drawn"][-1] == [1, 2]


def test_a_download_that_starts_and_ends_during_the_feeds_reload_is_asked_for_after():
    result = run_activity("brief")
    assert result["asked"] == 3  # its history card: the history asked again after the reload
    assert result["progress"] == [90, 90, 90]  # and that newer answer is not drawn over by an older message


def test_the_feed_never_draws_older_progress_over_its_reloads_answer():
    assert run_activity("newer") == {"asked": 2, "progress": [60, 100]}


def test_a_download_that_ends_during_the_feeds_reload_is_not_left_running():
    assert run_activity("ended")["asked"] == 3  # the newest message differs from the answer: asked again


def test_a_manual_reload_meanwhile_keeps_the_newer_progress():
    assert run_activity("progress")["progress"] == [60, 60]  # never the older 10 drawn over the newer 60


def test_a_reload_after_stop_still_wins_over_the_feeds_older_one():
    assert run_activity("stop")["drawn"] == [[2]]


SAVE_BAR_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const js = (name) => fs.readFileSync(process.argv[2] + "/js/" + name, "utf8");
const pick = (src, re) => { const m = src.match(re); if (!m) throw new Error("not found: " + re); return m[0]; };
const core = js("core.js"), options = js("settings-options.js");
const code = [
  pick(core, /^let unsaved = false;$/m), pick(core, /^let savedConfig = "";/m), pick(core, /^const stableJSON = .*$/m), pick(core, /^const NUMBERED = .*$/m), pick(core, /^function cleanSeries\(.*?^\}/ms), pick(core, /^const configKey = .*$/m), pick(core, /^let savedUnits = \{\};$/m), pick(core, /^const configUnits = .*?\]\);$/ms),
  pick(core, /^function dirty\(\) \{.*?^\}/ms),
  pick(core, /^\/\/ Each other Sonarr's name as the server knows it.*?^const savedSonarr = [^\n]*$/ms),
  pick(options, /^async function save\(\) \{.*?^\}/ms),
  pick(options, /^\$\("#bo-send"\)\.onclick = async \(e\) => \{.*?^\};/ms),
].join("\n");
const bars = { "#savebar": { hidden: true }, "#d-save": { hidden: true } };
let release, offsiteReply;
const box = {
  JSON, Object, console, current: null, currentTab: "series", boKind: null, drawerSnapshot: null,
  $: (sel) => bars[sel] || (bars[sel] = { value: "a long enough phrase", hidden: true, replaceChildren() {} }),
  api: (url, opts) => url === "/api/config" ? (box.sentBody = opts.body, new Promise((resolve) => { release = resolve; })) : Promise.resolve(offsiteReply),
  renderCommands() {}, renderInherited() {}, renderServiceFilter() {}, renderWall() {}, loadSchedule() {}, renderOffsite() {},
  boWrong() {}, toast() {}, el: () => ({}), S: null, renderReleaseNext() { box.previews = (box.previews || 0) + 1; },
  renderSettings() { box.redrawn = (box.redrawn || 0) + 1; },
};
vm.createContext(box);
vm.runInContext(code + "\nthis.api_ = { save, send: $('#bo-send').onclick, dirty, state: () => ({ unsaved, savedConfig }), baseline: (c) => { savedConfig = configKey(c); }, savedSonarr, keepSonarrNames, sonarrNames };", box);
const page = box.api_;
const fresh = () => {
  box.S = { config: { settings: { timezone: "Australia/Melbourne", backup_remote: "", backup_remote_url: "" }, series: {} } };
  page.baseline(box.S.config);
  bars["#savebar"].hidden = bars["#d-save"].hidden = true;
};
(async () => {
  const out = {};
  fresh(); box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  let saving = page.save(); release(); await saving;
  out.plainSaveHides = bars["#savebar"].hidden && bars["#d-save"].hidden;
  fresh(); box.S.config.settings.timezone = "Europe/Berlin"; page.dirty();  // a change the save before did not send
  saving = page.save(); release({ versions: { settings: "v2" } }); await saving;  // the server's new fingerprints
  out.newVersionsStaySaved = bars["#savebar"].hidden && !page.state().unsaved;
  fresh(); box.S.config.hidden_series = [7]; box.S.config.settings.timezone = "America/Toronto"; page.dirty();  // hidden at once by /api/hidden
  saving = page.save(); release(); await saving;
  out.hiddenListNotSentAsChanged = !JSON.parse(box.sentBody).changed.includes("hidden_series");

  fresh(); box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); box.S.config.settings.timezone = "Asia/Tokyo"; page.dirty(); release(); await saving;
  out.editDuringSaveKeepsBar = !bars["#savebar"].hidden && !bars["#d-save"].hidden && page.state().unsaved;
  box.S.config.settings.timezone = "Europe/Paris"; page.dirty();  // put back as it was sent
  out.revertToSentHides = bars["#savebar"].hidden;

  fresh(); box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  offsiteReply = { settings: { backup_remote: "webdav", backup_remote_url: "https://x", backup_remote_secret_set: true, backup_passphrase_set: true }, sent: {} };
  await page.send({ target: {} });
  page.dirty();
  out.offsiteKeepsOtherEdit = page.state().unsaved && !bars["#savebar"].hidden;
  box.S.config.settings.timezone = "Australia/Melbourne"; page.dirty();
  out.offsiteFieldsAreSaved = !page.state().unsaved;

  fresh(); box.S.config.series = { 7: { service: "iV", title: "https://example.com/show" } }; page.dirty();  // a series just added
  saving = page.save(); release({ series: { 7: { service: "iV", title: "https://example.com/show", since: "2026-11-11T00:00:00+00:00" } } });
  await saving;
  out.sinceLearnt = box.S.config.series[7].since === "2026-11-11T00:00:00+00:00" && bars["#savebar"].hidden && !page.state().unsaved;
  saving = page.save(); release({ series: {} }); await saving;  // the next Save sends it back: the server keeps it
  out.sinceSentBack = JSON.parse(box.sentBody).series[7].since === "2026-11-11T00:00:00+00:00";

  fresh(); box.S.config.series = { 7: { service: "iV", title: "https://example.com/show" } }; page.dirty();
  saving = page.save();
  box.S.config.series[7].service = ""; delete box.S.config.series[7].since;  // Stop pressed while the Save runs
  release({ series: { 7: { service: "iV", title: "https://example.com/show", since: "2026-11-11T00:00:00+00:00" } } });
  await saving;
  out.stopKeepsDateCleared = box.S.config.series[7].since === undefined;

  fresh(); box.S.config.series = { 7: { service: "iV", title: "https://example.com/show" } }; page.dirty();
  saving = page.save();
  box.current = { tvdbId: 7 }; box.drawerSnapshot = { id: 7, existed: true, conf: JSON.stringify(box.S.config.series[7]) };  // opened meanwhile
  release({ series: { 7: { service: "iV", title: "https://example.com/show", since: "2026-11-11T00:00:00+00:00" } } });
  await saving;
  out.drawerOpenedMeanwhileSeesNoChange = JSON.stringify(box.S.config.series[7]) === box.drawerSnapshot.conf;
  box.current = null; box.drawerSnapshot = null;

  // a release time the sync learnt after the page loaded: the server kept it for a series sent without one (#29)
  const show = { service: "iV", title: "https://example.com/show", since: "2026-11-01T00:00:00+00:00" };
  fresh(); box.S.config.series = { 7: { ...show } }; page.baseline(box.S.config);
  box.current = { tvdbId: 7 }; box.drawerSnapshot = { id: 7, existed: true, conf: JSON.stringify(box.S.config.series[7]) };
  box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); release({ series: { 7: { ...show, release_time: "21:00", release_day: 1 } } }); await saving;
  const seven = box.S.config.series[7];
  out.learntTimeShown = seven.release_time === "21:00" && seven.release_day === 1 && bars["#d-release"].value === "21:00"
    && bars["#d-release-day"].value === "1" && !page.state().unsaved && JSON.parse(box.drawerSnapshot.conf).release_time === "21:00";
  fresh(); box.S.config.series = { 7: { ...show } }; page.baseline(box.S.config); box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); box.S.config.series[7].release_time = "";  // cleared while the Save ran: stays cleared, and unsaved
  release({ series: { 7: { ...show, release_time: "21:00" } } }); await saving;
  out.clearedMeanwhileStays = box.S.config.series[7].release_time === "" && page.state().unsaved;
  fresh(); box.S.config.series = { 7: { ...show } }; page.baseline(box.S.config); box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); Object.assign(box.S.config.series[7], { service: "7P", title: "https://7plus.example/show" });  // moved meanwhile
  release({ series: { 7: { ...show, release_time: "21:00", release_day: 1 } } }); await saving;
  out.otherSourceTakesNothing = !("release_time" in box.S.config.series[7]) && !("release_day" in box.S.config.series[7]);
  fresh(); box.S.config.series = { 7: { ...show } }; page.baseline(box.S.config); box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  box.current = null; box.drawerSnapshot = null;  // its panel closed when the Save starts
  saving = page.save(); Object.assign(box.S.config.series[7], { service: "7P", title: "https://7plus.example/show" });
  box.current = { tvdbId: 7 }; box.drawerSnapshot = { id: 7, existed: true, conf: JSON.stringify(box.S.config.series[7]) };  // opened meanwhile
  release({ series: { 7: { ...show, release_time: "21:00", release_day: 1 } } }); await saving;
  out.otherSourceSnapshotTakesNothing = !("release_time" in JSON.parse(box.drawerSnapshot.conf));
  box.current = null; box.drawerSnapshot = null;
  fresh(); box.S.config.series = { 7: { ...show, release_time: "20:00" } }; page.baseline(box.S.config);
  box.current = { tvdbId: 7 }; box.drawerSnapshot = { id: 7, existed: true, conf: JSON.stringify(box.S.config.series[7]) };
  bars["#d-release-day"] = { value: "0", hidden: false }; box.previews = 0;
  box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); release({ series: { 7: { ...show, release_time: "20:00", release_day: 1 } } }); await saving;  // only the day learnt
  out.learntDayShown = bars["#d-release-day"].value === "1" && box.previews === 1;
  box.current = null; box.drawerSnapshot = null;

  // another tab saved the language meanwhile; the server kept both: this page takes it, in the same object (#184)
  const tabB = () => {
    box.S = { config: { settings: { timezone: "Australia/Melbourne", language: "en", debug: false }, series: {} } };
    page.baseline(box.S.config);
    vm.runInContext("savedUnits = configUnits(S.config)", box);
  };
  tabB(); box.redrawn = 0; let held = box.S.config.settings; held.debug = true; page.dirty();
  saving = page.save(); release({ settings: { timezone: "Australia/Melbourne", language: "fr", debug: true }, versions: { settings: "v2" } }); await saving;
  out.mergedTaken = box.S.config.settings === held && held.language === "fr" && !page.state().unsaved && bars["#savebar"].hidden
    && box.redrawn === 1;
  held.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); release({}); await saving;
  out.nextSaveSendsMerged = JSON.parse(box.sentBody).settings.language === "fr";
  // a Sonarr's editor holds its entry: the key the server keeps (masked as api_key_set) changes that entry, not another
  box.S = { config: { settings: { sonarrs: [{ name: "4K", url: "http://a" }] }, series: {} } }; page.baseline(box.S.config);
  vm.runInContext("savedUnits = configUnits(S.config)", box);
  const entry = box.S.config.settings.sonarrs[0]; entry.api_key = "k"; page.dirty();
  saving = page.save(); release({ settings: { sonarrs: [{ name: "4K", url: "http://a", api_key_set: true }] } }); await saving;
  out.listEntryKept = box.S.config.settings.sonarrs[0] === entry && entry.api_key_set === true && !("api_key" in entry)
    && !page.state().unsaved;
  // a series just saved is saved: the next Save, for something else, does not send it as changed again (#335)
  box.S = { config: { settings: { timezone: "Australia/Melbourne" }, series: { 7: { service: "iV", title: "https://example.com/show" } } } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box);
  box.S.config.series[7].file_name = "Alias"; page.dirty();
  saving = page.save(); release({ series: { 7: { service: "iV", title: "https://example.com/show", file_name: "Alias" } } }); await saving;
  box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  saving = page.save(); release({}); await saving;
  out.savedSeriesNotResent = !JSON.parse(box.sentBody).changed.includes("series:7");
  tabB(); held = box.S.config.settings; held.debug = true; page.dirty();
  saving = page.save(); held.language = "de"; page.dirty();  // changed here while the save ran
  release({ settings: { timezone: "Australia/Melbourne", language: "fr", debug: true }, versions: { settings: "v2" } }); await saving;
  out.editMeanwhileWins = held.language === "de" && page.state().unsaved;
  saving = page.save(); release({}); await saving;
  out.editMeanwhileSent = JSON.parse(box.sentBody).changed.includes("settings") && JSON.parse(box.sentBody).settings.language === "de";
  const seen = { service: "iV", title: "https://example.com/show", since: "2026-11-01T00:00:00+00:00" };
  box.S = { config: { settings: {}, series: { 7: { ...seen } } } }; page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box);
  box.current = { tvdbId: 7 }; box.drawerSnapshot = { id: 7, existed: true, conf: JSON.stringify(box.S.config.series[7]) };
  box.S.config.series[7].episode_offset = 2; page.dirty();
  saving = page.save(); release({ series: { 7: { ...seen, episode_offset: 2, title: "https://example.com/show-2" } } }); await saving;
  out.seriesMergedAndPanelClean = box.S.config.series[7].title === "https://example.com/show-2" && !page.state().unsaved
    && JSON.parse(box.drawerSnapshot.conf).title === "https://example.com/show-2";
  box.current = null; box.drawerSnapshot = null;
  // another tab moved the series to a new address with its time; this page saved the offset: both are taken
  box.S = { config: { settings: {}, series: { 7: { ...seen, release_time: "20:00" } } } }; page.baseline(box.S.config);
  vm.runInContext("savedUnits = configUnits(S.config)", box);
  box.S.config.series[7].episode_offset = 2; page.dirty();
  saving = page.save();
  release({ series: { 7: { ...seen, episode_offset: 2, title: "https://example.com/show-2", release_time: "21:00" } } }); await saving;
  out.mergedSourceTakesItsTime = box.S.config.series[7].title === "https://example.com/show-2" && box.S.config.series[7].release_time === "21:00"
    && !page.state().unsaved;

  // a Sonarr renamed on the page: requests name it as the server knows it until the Save is done (#181)
  box.S = { config: { settings: { sonarrs: [{ name: "4K", url: "http://a" }, { name: "kids", url: "http://b" }] }, series: {} } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.sonarrs[0].name = "UHD"; page.dirty();
  out.renamedAsSaved = page.savedSonarr("UHD") === "4K" && page.savedSonarr("kids") === "kids" && page.savedSonarr("") === "";
  saving = page.save(); box.S.config.settings.sonarrs[1].name = "children";  // renamed again while the Save runs: not sent
  release({}); await saving;
  out.renameSavedIsUsed = page.savedSonarr("UHD") === "UHD" && page.savedSonarr("children") === "kids";
  // another tab chose a Sonarr's ladder while this one saved debug and edited that Sonarr's folder: both stay, key by key
  box.S = { config: { settings: { debug: false, sonarrs: [{ name: "4K", url: "http://a", downloads: "", quality_ladder: "" }] }, series: {} } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.debug = true; page.dirty();
  saving = page.save(); box.S.config.settings.sonarrs[0].downloads = "/dl";
  release({ settings: { debug: true, sonarrs: [{ name: "4K", url: "http://a", downloads: "", quality_ladder: "hd" }] } }); await saving;
  const four = box.S.config.settings.sonarrs[0];
  out.nestedEditKeepsOthersChange = four.quality_ladder === "hd" && four.downloads === "/dl" && page.state().unsaved;
  // another tab renamed a Sonarr: each series' settings and libraries name it, so the page asks for a reload instead
  box.S = { config: { settings: { debug: false, sonarrs: [{ name: "old", url: "http://a" }] }, series: { 7: { service: "IV", sonarrs: { old: { off: true } } } } },
    sonarrsOf: { 7: [{ name: "old", id: 3 }] } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.debug = true; box.S.config.series[7].sonarrs.old.off = false; page.dirty();
  saving = page.save(); release({ settings: { debug: true, sonarrs: [{ name: "new", url: "http://a" }] },
    series: { 7: { service: "IV", sonarrs: { new: { off: true } } } } });
  const reloadAsked = await saving.then(() => "", (e) => (e.saved ? "saved:" : "") + e.message);  // it did save: said so
  box.sentBody = null;
  const second = page.save().then(() => "", (e) => e.message); release({});  // sent today: answered, not left waiting
  const refused = await second;
  out.othersRenameAsksReload = reloadAsked.startsWith("saved:Saved.") && reloadAsked.includes("reload") && refused.includes("Reload") && box.sentBody === null
    && page.state().unsaved && box.S.config.settings.sonarrs[0].name === "old" && box.S.sonarrsOf[7][0].name === "old";
  // an address edited while the Save runs, to another Sonarr's: the unchanged answer is no rename
  box.S = { config: { settings: { debug: false, sonarrs: [{ name: "a", url: "http://a" }, { name: "b", url: "http://b" }] }, series: {} } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.debug = true; page.dirty();
  saving = page.save(); box.S.config.settings.sonarrs[0].url = "http://b";
  release({ settings: { debug: true, sonarrs: [{ name: "a", url: "http://a" }, { name: "b", url: "http://b" }] } });
  out.addressEditIsNoRename = await saving.then(() => true, () => false) && !box.S.outOfDate;
  // one Sonarr removed and another added while the Save runs: each keeps its own saved name
  box.S = { config: { settings: { debug: false, sonarrs: [{ name: "first", url: "http://a" }, { name: "second", url: "http://b" }] }, series: {} } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.debug = true; page.dirty();
  saving = page.save(); box.S.config.settings.sonarrs.splice(0, 1); box.S.config.settings.sonarrs.push({ name: "third", url: "http://c" });
  release({ settings: { debug: true, sonarrs: [{ name: "first", url: "http://a" }, { name: "second", url: "http://b" }] } }); await saving;
  out.listEditedMeanwhileKeepsNames = page.savedSonarr("second") === "second" && page.savedSonarr("third") === "third";
  // another tab changed first's folder while this page removed first and added third: by index, second would get it
  box.S = { config: { settings: { debug: false, sonarrs: [{ name: "first", url: "http://a", downloads: "" }, { name: "second", url: "http://b", downloads: "" }] },
    versions: { settings: "v1" }, series: {} } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.debug = true; page.dirty();
  saving = page.save(); box.S.config.settings.sonarrs.splice(0, 1); box.S.config.settings.sonarrs.push({ name: "third", url: "http://c", downloads: "" });
  release({ settings: { debug: true, sonarrs: [{ name: "first", url: "http://a", downloads: "/first" }, { name: "second", url: "http://b", downloads: "" }] },
    versions: { settings: "v2" } }); await saving;
  const left = box.S.config.settings.sonarrs;
  out.listEntriesMatchedByIdentity = left.map((i) => i.name + i.downloads).join() === "second,third" && box.S.config.versions.settings === "v1";
  // another tab added a Sonarr: the list is taken whole, and its entries still know their saved names
  box.S = { config: { settings: { debug: false, sonarrs: [{ name: "first", url: "http://a" }] }, series: {} } };
  page.baseline(box.S.config); vm.runInContext("savedUnits = configUnits(S.config)", box); page.keepSonarrNames(page.sonarrNames());
  box.S.config.settings.debug = true; page.dirty();
  saving = page.save(); release({ settings: { debug: true, sonarrs: [{ name: "first", url: "http://a" }, { name: "second", url: "http://b" }] } }); await saving;
  box.S.config.settings.sonarrs[0].name = "renamed";
  out.takenListKeepsSavedNames = box.S.config.settings.sonarrs.length === 2 && page.savedSonarr("renamed") === "first";
  console.log(JSON.stringify(out));
})();
"""


def test_an_edit_made_while_a_save_is_in_flight_is_not_marked_saved(tmp_path):
    import json
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(SAVE_BAR_HARNESS)
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    run = subprocess.run(["node", str(harness), str(static)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        "plainSaveHides": True,  # nothing changed meanwhile: the bar goes as before
        "newVersionsStaySaved": True,  # the fingerprints a save answers with are no edit
        "hiddenListNotSentAsChanged": True,  # hiding saves at once, never through Save: no clash with another tab's
        "editDuringSaveKeepsBar": True,  # it was never sent
        "revertToSentHides": True,  # back to what was sent is saved
        "offsiteKeepsOtherEdit": True,  # the off-site save only saved its own fields
        "offsiteFieldsAreSaved": True,
        "sinceLearnt": True,  # the date the server stamped a new series with, kept on the page (#27)
        "sinceSentBack": True,  # so a later Save does not stamp it again
        "stopKeepsDateCleared": True,  # a Stop made while the Save ran is not undone by its answer
        "drawerOpenedMeanwhileSeesNoChange": True,  # closing it does not ask to discard the stamped date
        "learntTimeShown": True,  # a release time the server kept is shown and counts as saved (#29)
        "clearedMeanwhileStays": True,
        "otherSourceTakesNothing": True,  # moved to another service while the Save ran: the old one's time is not its
        "otherSourceSnapshotTakesNothing": True,  # nor its panel's snapshot, so closing it asks nothing
        "learntDayShown": True,  # a day kept alone shows too, and the next-episode line follows
        "mergedTaken": True,  # another tab's change the server kept is taken, in the object the editors hold (#184)
        "listEntryKept": True,  # an open Sonarr editor's entry is updated in place, not replaced
        "savedSeriesNotResent": True,  # #335: a saved series is not sent as changed by the next Save
        "nextSaveSendsMerged": True,  # so a later Save no longer sends the older copy back
        "editMeanwhileWins": True,  # an edit made while the Save ran is not overwritten by its answer
        "editMeanwhileSent": True,
        "seriesMergedAndPanelClean": True,  # a series too, and its open panel does not ask to discard
        "mergedSourceTakesItsTime": True,  # another tab's new source comes with its release time
        "renamedAsSaved": True,  # an unsaved rename is not a name the server knows (#181)
        "renameSavedIsUsed": True,  # once saved, the new name; a rename made while the Save ran still is not
        "nestedEditKeepsOthersChange": True,  # an edit inside a list entry does not block another tab's change beside it
        "addressEditIsNoRename": True,  # an address edited during the Save does not block the next one
        "othersRenameAsksReload": True,  # another tab's Sonarr rename is not followed: reload, and no Save until then
        "listEditedMeanwhileKeepsNames": True,  # Sonarrs removed or added while the Save ran: no name moves to another
        "listEntriesMatchedByIdentity": True,  # and no other tab's change lands on another entry: the next Save asks to reload
        "takenListKeepsSavedNames": True,  # a list taken whole from another tab: its renamed entry is still named as saved
    }


# Runs the page's real numbering handlers and hideSeries against the save bar.
NUMBERING_BAR_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const js = (name) => fs.readFileSync(process.argv[2] + "/js/" + name, "utf8");
const pick = (src, re) => { const m = src.match(re); if (!m) throw new Error("not found: " + re); return m[0]; };
const core = js("core.js"), series = js("series.js"), schedule = js("schedule.js");
const code = [
  pick(core, /^let unsaved = false;$/m), pick(core, /^let savedConfig = "";/m), pick(core, /^const stableJSON = .*$/m), pick(core, /^const NUMBERED = .*$/m), pick(core, /^function cleanSeries\(.*?^\}/ms), pick(core, /^const configKey = .*$/m), pick(core, /^let savedUnits = \{\};$/m), pick(core, /^const configUnits = .*?\]\);$/ms),
  pick(core, /^function dirty\(\) \{.*?^\}/ms),
  pick(core, /^let drawerSnapshot = null;$/m), pick(core, /^const drawerChanged = .*$/m),
  pick(series, /^let oneOff = null;.*?(?=^\$\("#d-join"\))/ms),
  pick(series, /^\$\("#d-join"\)\.onchange = .*$/m),
  pick(series, /^\$\("#d-epname"\)\.onchange = .*$/m),
  pick(series, /^\$\("#d-filename"\)\.oninput = .*$/m),
  pick(series, /^\$\("#d-seasons"\)\.oninput = .*?^\};$/ms),
  pick(schedule, /^async function hideSeries\(.*?^\}/ms),
  pick(schedule, /^function focusFirstEpisode\(.*?^\}/ms),
].join("\n");
const nodes = {};
// a browser still gives a button in a closed <details> a box, but it cannot take focus
const focused = [], opener = (name, inClosedList) => ({ getClientRects: () => [{}], closest: () => (inClosedList ? {} : null), focus: () => focused.push(name) });
const openers = [opener("late episode, its list closed", true), opener("first episode shown", false)];
const bars = { "#savebar": { hidden: true }, "#d-save": { hidden: true }, "#tab-schedule": { hidden: false } };
const box = {
  JSON, Object, Math, parseInt, Number, console, structuredClone, current: { tvdbId: 7 },
  $: (sel) => bars[sel] || nodes[sel] || (nodes[sel] = { value: "", hidden: true, replaceChildren() {} }),
  api: () => Promise.resolve(box.hiddenAfter),
  renderCommands() {}, renderInherited() {}, renderPreview() {}, renderHideToggle() {}, renderWall() {}, rerenderSchedule() {},
  renderHiddenButton() {}, toast() {}, S: null,
  document: { body: {}, active: null, get activeElement() { return this.active || this.body; },  // the pressed Hide went with its cards
    querySelectorAll: (sel) => (sel === "#tab-schedule .sc-open" ? openers : []) },
};
vm.createContext(box);
vm.runInContext(code + "\nthis.page = { dirty, hideSeries, input: (id, value) => $(id).oninput({ target: { value } }), change: (id, props) => $(id).onchange({ target: props }), baseline: () => { savedConfig = configKey(S.config); }, snapshot: () => { drawerSnapshot = { id: 7, existed: true, conf: JSON.stringify(S.config.series[7]) }; }, drawerChanged };", box);
const page = box.page;
const fresh = () => {
  box.S = { config: { settings: { timezone: "Australia/Melbourne" }, hidden_series: [], series: { 7: { service: "iV", title: "https://example.com/show" } } } };
  page.baseline();
  bars["#savebar"].hidden = bars["#d-save"].hidden = true;
};
(async () => {
  const out = {};
  for (const [name, id, typed] of [["episodeOffset", "#d-offset", "5"], ["seasonOffset", "#d-soffset", "2"],
      ["seasonFrom", "#d-sfrom", "3"], ["episodeTable", "#d-epmap", "S01E01=S01E02"],
      ["fileName", "#d-filename", "Alias"], ["seasonMap", "#d-seasons", "1=2"]]) {
    fresh(); page.snapshot(); page.input(id, typed);
    if (id === "#d-seasons") box.S.config.series[7].sonarr_order = "official";  // #d-adv listener stamps sonarr_order
    const shown = !bars["#savebar"].hidden;
    page.input(id, "");
    out[name] = shown && bars["#savebar"].hidden && bars["#d-save"].hidden && !page.drawerChanged();
  }
  fresh(); page.snapshot(); page.change("#d-join", { checked: false });
  const joinShown = !bars["#savebar"].hidden;
  page.change("#d-join", { checked: true });
  out.joinParts = joinShown && bars["#savebar"].hidden && bars["#d-save"].hidden && !page.drawerChanged();
  fresh(); page.snapshot(); page.change("#d-epname", { value: "keep" });
  const epNameShown = !bars["#savebar"].hidden;
  page.change("#d-epname", { value: "joined" });
  out.episodeName = epNameShown && bars["#savebar"].hidden && bars["#d-save"].hidden && !page.drawerChanged();
  fresh(); Object.assign(box.S.config.series[7], { season_offset: 2 }); page.baseline(); page.snapshot();
  page.input("#d-sfrom", "1");  // Math.max(1, 1): a season offset from season 1 is the default, as the server keeps it
  out.seasonFromOne = bars["#savebar"].hidden && !page.drawerChanged();
  fresh(); Object.assign(box.S.config.series[7], { episode_offset: 5, season_offset: 2 }); page.baseline();
  page.input("#d-offset", ""); page.input("#d-offset", "5");  // cleared and typed again: it comes back after season_offset
  out.restoredOffsetBarHidden = bars["#savebar"].hidden;
  fresh(); Object.assign(box.S.config.series[7], { episode_offset: 5, season_offset: 2 }); page.baseline(); page.snapshot();
  page.input("#d-offset", ""); page.input("#d-offset", "5");
  out.restoredOffsetDrawerUnchanged = !page.drawerChanged();
  fresh(); const before = box.S.config.hidden_series; box.S.config.hidden_series = [7]; page.dirty();
  out.hiddenListIsNoPendingChange = bars["#savebar"].hidden;  // a Save that ran meanwhile marked the old list saved
  box.S.config.hidden_series = before;
  fresh(); box.hiddenAfter = [7];
  await page.hideSeries({ tvdbId: 7, series: "Show" }, true);
  out.hidingLeavesBarHidden = bars["#savebar"].hidden;
  box.S.config.settings.timezone = "Europe/Paris"; page.dirty();
  const shown = !bars["#savebar"].hidden;
  box.S.config.settings.timezone = "Australia/Melbourne"; page.dirty();
  out.changeThenUndoAfterHiding = shown && bars["#savebar"].hidden;
  box.hiddenAfter = [];
  await page.hideSeries({ tvdbId: 7, series: "Show" }, false);
  out.showingLeavesBarHidden = bars["#savebar"].hidden;
  out.focusAfterHiding = focused.slice();  // hiding moves the keyboard to the first episode left; showing again moves nothing
  box.document.active = { name: "Hide in the series drawer" };  // hidden from elsewhere: the keyboard is not on the Schedule
  box.hiddenAfter = [7];
  await page.hideSeries({ tvdbId: 7, series: "Show" }, true);
  out.focusLeftAlone = focused.length === out.focusAfterHiding.length;
  console.log(JSON.stringify(out));
})();
"""


def test_the_save_bar_hides_when_a_numbering_field_is_cleared_or_a_series_is_hidden(tmp_path):
    import json
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(NUMBERING_BAR_HARNESS)
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    run = subprocess.run(["node", str(harness), str(static)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        "episodeOffset": True, "seasonOffset": True, "seasonFrom": True, "episodeTable": True,  # typed, then cleared: nothing to save
        "fileName": True, "seasonMap": True, "joinParts": True, "episodeName": True,  # #335: cleared or back to default
        "seasonFromOne": True,  # from season 1 is the default
        "hidingLeavesBarHidden": True,  # saved at once, so it is not a pending change
        "changeThenUndoAfterHiding": True,
        "showingLeavesBarHidden": True,
        "restoredOffsetBarHidden": True,  # the same settings, whatever the order of their keys
        "restoredOffsetDrawerUnchanged": True,  # and closing the series asks nothing
        "hiddenListIsNoPendingChange": True,  # saved at once by itself, never by Save
        "focusAfterHiding": ["first episode shown"],  # not one inside a closed Late list
        "focusLeftAlone": True,
    }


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


def test_push_devices_are_kept_when_their_list_cannot_be_read(tmp_path):
    # A list it cannot read (a NAS share gone for a moment, a damaged file) is never written over with one device
    import pytest
    from unshacklarr import push
    p = push.Push(tmp_path)
    p.subscribe({"endpoint": "https://push.example/a", "keys": {"p256dh": "k", "auth": "a"}})
    saved = (tmp_path / "push.json").read_text()
    (tmp_path / "push.json").write_text(saved[:-3])  # damaged
    damaged = (tmp_path / "push.json").read_text()
    with pytest.raises(OSError):
        p.subscribe({"endpoint": "https://push.example/b", "keys": {"p256dh": "k", "auth": "a"}})
    with pytest.raises(OSError):
        p.unsubscribe("https://push.example/a")
    assert (tmp_path / "push.json").read_text() == damaged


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
    p.subscribe({"endpoint": "https://push.example/c", "keys": {"p256dh": "k", "auth": "a"}})
    p.subscribe({"endpoint": "https://push.example/a", "keys": {"p256dh": "k", "auth": "a"}}, "iPhone")
    p.subscribe({"endpoint": "https://push.example/b", "keys": {"p256dh": "k", "auth": "a"}})
    sent = []

    def fake_webpush(subscription_info, **kw):
        if subscription_info["endpoint"].endswith("/b"):
            raise push.WebPushException("gone", response=SimpleNamespace(status_code=410))
        if subscription_info["endpoint"].endswith("/c"):
            raise push.WebPushException(
                "refused",
                response=SimpleNamespace(status_code=500, text="<html>proxy details</html>?token=private"),
            )
        sent.append((subscription_info["endpoint"], kw["data"]))

    monkeypatch.setattr(push, "webpush", fake_webpush)
    assert p.send("Downloaded: Show S01E01", "From MLT") == 1
    assert '"title": "Downloaded: Show S01E01"' in sent[0][1]
    assert '"body": "From MLT"' in sent[0][1]  # an earlier device failure did not replace the message
    assert [s["endpoint"] for s in p.subscriptions()] == ["https://push.example/c", "https://push.example/a"]  # only the gone one is dropped
    assert p.last_error == "push.example refused it: HTTP 500: The push service refused the message"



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
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {"c", "d"})  # c still finishing, d running
    assert web.forget_runs(lambda c: c.get("outcome") != "failed") == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.json", "b.log", "c.json", "c.log", "d.json", "d.log"]
    assert web.forget_runs(lambda c: False) == 1  # b; c and d are active


def test_an_interrupted_download_can_be_deleted_and_cleared(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {"live"})

    def cards(*ids):
        for rid in ids:
            (tmp_path / f"{rid}.json").write_text(json.dumps({"id": rid, "outcome": None, "ended": None}))
            (tmp_path / f"{rid}.log").write_text("x")

    cards("cut", "live")  # cut: a restart ended its run without an end time
    request = SimpleNamespace(match_info={"run_id": "20260101-000000-000000-1-S01E01"})
    cards("20260101-000000-000000-1-S01E01")
    assert json.loads(asyncio.run(web.delete_run(request)).text) == {"deleted": 1}
    assert not list(tmp_path.glob("20260101-*"))
    assert web.forget_runs(lambda c: False) == 1  # Clear all takes "cut", spares "live"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live.json", "live.log"]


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


def test_a_broken_unshackle_yaml_still_opens_and_saves_in_its_editor_and_the_alerts_still_go(tmp_path, monkeypatch):
    """A syntax error in unshackle.yaml answered 500 from the editor, the one tool that fixes it, and stopped the hourly
    check before the disk alert went out."""
    import asyncio
    from datetime import datetime, timezone
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path / "data"))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    conf = tmp_path / "unshackle.yaml"
    broken = "serve:\n  api_secret: [a\ncdm:\n"
    conf.write_text(broken)
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_config_dir", str(tmp_path))
    monkeypatch.setattr(web, "CONFIG_HISTORY", tmp_path / "history")
    monkeypatch.setattr(web.UNSHACKLE, "configure", lambda settings: None)

    async def right_password(request, password):
        return True

    monkeypatch.setattr(web, "password_try", right_password)
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    told = []
    monkeypatch.setattr(web.sonarr_sync, "free_space_problem", lambda: "Only 1.0 GB free in the downloads folder")
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda settings, level, title, message, *a, **kw: told.append(title))
    web.check_alerts(datetime(2026, 11, 11, 12, tzinfo=timezone.utc))
    assert told == ["The downloads folder is almost full"]

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            async def ask(action, **body):
                answer = await client.post(f"/api/unshackle/config-file/{action}", json=body, headers={"X-Unshackle": "1"})
                return answer.status, await answer.text()

            opened = await ask("open")
            saved = await ask("save", text="dl:\n  sub_format: srt\n", base=json.loads(opened[1])["base"])
            conf.write_text("directories:\n  wvds: ..\n")  # not a folder next to the file
            return opened, saved, await ask("open")

    opened, saved, bad_folder = asyncio.run(go())
    assert opened[0] == 200 and json.loads(opened[1])["text"] == broken
    assert saved[0] == 200 and json.loads(saved[1])["saved"] is True
    assert json.loads(saved[1])["restart"] is True  # what serve runs with was unknown: a restart is asked for
    assert bad_folder[0] == 400 and "is not a folder next to it" in bad_folder[1]
    assert [f.read_text() for f in (tmp_path / "history").glob("*.yaml")] == [broken]  # the broken file kept in the history


def test_every_icon_the_page_and_manifest_name_is_served_before_login(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.reset_password("a-password")  # set up: anything not open now needs a session
    html = (STATIC / "index.html").read_text()
    manifest = json.loads((STATIC / "manifest.webmanifest").read_text())
    icons = set(re.findall(r'<link rel="(?:icon|apple-touch-icon)"[^>]*href="(/[^"]+)"', html)) | {i["src"] for i in manifest["icons"]}
    assert {"/icon-16.png", "/icon-32.png", "/apple-touch-icon.png", "/icon-maskable-512.png"} <= icons
    assert {i["purpose"] for i in manifest["icons"]} == {"any", "maskable"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            assert (await client.get("/api/status")).status == 401  # no session: a closed path is refused
            return {path: (r.status, r.content_type, await r.read()) for path in sorted(icons) for r in [await client.get(path)]}

    served = asyncio.run(go())
    assert {path: (status, kind) for path, (status, kind, _) in served.items()} == {path: (200, "image/png") for path in icons}
    assert all(body == (STATIC / path.lstrip("/")).read_bytes() for path, (_, _, body) in served.items())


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
    assert name("MAX", "Service code for MAX's streaming service (https://max.com).") == "HBO Max"  # renamed back in 2025
    assert name("NF", "Service for https://netflix.com", "https://netflix.com") == "Netflix"  # its site's brand
    assert name("ATVP", "Service for https://tv.apple.com", "https://tv.apple.com") == "Apple TV+"
    assert name("SBS", "", "https://www.sbs.com.au/ondemand") == "SBS On Demand"
    assert name("HMAX", "Service code for MAX's streaming service", "https://hbomax.com") == "HBO Max"  # the brand beats an old help
    assert name("DSCP", "", "https://discoveryplus.com") == "discoveryplus.com"
    assert name("HMAX", "", "https://play.hbomax.com") == "HBO Max"  # a subdomain of the brand's site
    assert name("AMZN", "", "https://www.amazon.de") == "Prime Video"  # Amazon's regional sites
    assert name("AMZN", "https://www.primevideo.com") == "Prime Video"  # the site only in its help
    assert name("XYZ", "", "https://notnetflix.com") == "notnetflix.com"  # a suffix is not a subdomain
    assert name("BAD", "Service code for Bad+", "https://[bad") == "Bad+"  # a malformed URL breaks nothing
    assert name("EXAMPLE") == "EXAMPLE"


def test_a_service_list_is_kept_for_the_series_as_it_is(tmp_path, monkeypatch):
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
    web.keep_service_list(84095, show, {"available": {"2701": {"service": "S26E11"}}, "titles": [],
                                        "pages": {"2": {"url": "p", "count": 0}, "3": {"url": "q", "error": "timed out"}}})

    class Request:
        match_info = {"tvdb": "84095"}
    kept = lambda: json.loads(asyncio.run(web.service_list(Request())).text)
    assert kept()["available"] == {"2701": {"service": "S26E11"}}
    assert kept()["pages"] == {"2": {"url": "p", "count": 0}}  # a page listed empty is known; a failed one is not
    show["title"] = "https://rmc/y"  # another URL: another list
    assert kept() is None
    show["title"] = "https://rmc/x"
    show["episode_offset"] = 2  # another numbering: the listing matched episodes otherwise
    assert kept() is None
    del show["episode_offset"]
    lists = json.loads(web.SERVICE_LISTS.read_text())
    lists["84095"]["checked"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    web.SERVICE_LISTS.write_text(json.dumps(lists))
    assert kept()["available"] == {"2701": {"service": "S26E11"}}  # old, still shown, with its age


@pytest.mark.parametrize("other_sonarr", [False, True])
@pytest.mark.parametrize("failure", [None, "limited", "invalid"])
def test_manual_refresh_searches_other_services_and_returns_suggestions(tmp_path, monkeypatch, other_sonarr, failure):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    show = {"service": "IV", "title": "https://iview/show"}
    found = {"available": {}, "titles": []}
    suggestion = {"2": {"service": "SBS", "url": "https://sbs/show", "count": 8}}
    old = {"4": {"service": "NF", "url": "https://nf/show", "count": 6}}
    inst = {"name": "other"} if other_sonarr else None
    monkeypatch.setattr(web.sonarr_sync, "SONARRS", {"other": inst} if other_sonarr else {})
    calls = []
    monkeypatch.setattr(web, "on_sonarr", lambda target, fn, *args: calls.append((target, fn)) or fn(*args))
    monkeypatch.setattr(web, "probe_series", lambda *args: dict(found))
    def search(conf, serie, listing):
        assert (conf, serie, listing) == ({**show, "season_map": {}}, {"id": 10, "title": "Show"}, found)
        if failure:
            err = ValueError("bad season") if failure == "invalid" else web.UnshackleError("Too many requests")
            if failure == "limited":
                err.retry_after = 60
            raise err
        return suggestion
    monkeypatch.setattr(web, "seasons_elsewhere", search)
    web.keep_service_list(1, show, found, elsewhere=old)
    before = json.loads(web.SERVICE_LISTS.read_text())["1"]["elsewhere_checked"]

    class Request:
        async def json(self):
            return {"show": show, "seriesId": 10, "tvdbId": 1, "title": "Show", "sonarr": "other" if other_sonarr else ""}

    result = json.loads(asyncio.run(web.probe(Request())).text)
    assert result["elsewhere"] == (old if failure else suggestion)
    assert result["available"] == found["available"]
    assert result.get("elsewhere_error") == {None: None, "limited": "Too many requests", "invalid": "bad season"}[failure]
    assert (inst, web.seasons_elsewhere) in calls
    assert json.loads(web.SERVICE_LISTS.read_text())["1"]["elsewhere"] == (old if failure else suggestion)
    if failure:
        assert json.loads(web.SERVICE_LISTS.read_text())["1"]["elsewhere_checked"] == before


def test_a_manual_search_does_not_overwrite_a_listing_refreshed_while_it_ran(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    show = {"service": "IV", "title": "https://iview/show"}
    monkeypatch.setattr(web, "probe_series", lambda *args: {"available": {}, "titles": []})
    newer = {"available": {"77": {"service": "S02E01"}}, "titles": []}
    saved = []

    def search(*args):
        web.keep_service_list(1, show, newer, elsewhere={})
        saved.append(json.loads(web.SERVICE_LISTS.read_text())["1"])
        return {"2": {"service": "SBS", "url": "https://sbs/show", "count": 8}}
    monkeypatch.setattr(web, "seasons_elsewhere", search)

    class Request:
        async def json(self):
            return {"show": show, "seriesId": 10, "tvdbId": 1, "title": "Show"}

    asyncio.run(web.probe(Request()))
    assert json.loads(web.SERVICE_LISTS.read_text())["1"] == saved[0]


def test_service_lists_are_refreshed_weekly_one_series_at_a_time(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    now = datetime(2026, 11, 12, 9, tzinfo=timezone.utc)
    series = {1: {"service": "IV", "title": "https://iview/fresh"}, 2: {"service": "IV", "title": "https://iview/old"},
              3: {"service": "IV", "title": "https://iview/new"}, 4: {"service": "IV", "title": "https://iview/moved"},
              5: {"title": "no service"}, 6: {"service": "IV", "title": "https://iview/not-in-sonarr"}}
    monkeypatch.setattr(web, "read_config", lambda: {"series": series})
    library = {t: {"id": t * 10, "title": f"S{t}"} for t in (99, 5, 4, 3, 2, 1)}  # the whole library, 99 in no config
    monkeypatch.setattr(web.sonarr_sync, "sonarr_series", lambda wanted: library)
    monkeypatch.setattr(web.time, "sleep", lambda s: None)
    web.SERVICE_LISTS.write_text(json.dumps({
        "1": {"checked": (now - timedelta(days=6)).isoformat(), "service": "IV", "title": "https://iview/fresh",
              "qualities": {}, "qualities_checked": (now - timedelta(days=6)).isoformat(), "elsewhere_checked": (now - timedelta(days=6)).isoformat()},
        "2": {"checked": (now - timedelta(days=8)).isoformat(), "service": "IV", "title": "https://iview/old"},
        "4": {"checked": (now - timedelta(days=1)).isoformat(), "service": "IV", "title": "https://iview/before", "qualities": {"1": "old URL's"}}}))
    asked = []

    def probe(show, series_id, title):
        asked.append(series_id)
        if series_id == 30:
            raise web.UnshackleError("iview is down")
        return {"available": {str(series_id): {"service": "S01E01"}}, "titles": []}
    monkeypatch.setattr(web, "probe_series", probe)
    befores = {}
    monkeypatch.setattr(web, "season_qualities", lambda show, serie, found, before: befores.update({serie["id"]: before}) or {})
    elsewhere = []
    monkeypatch.setattr(web, "seasons_elsewhere", lambda show, serie, found: elsewhere.append(serie["id"]) or {"2": {"service": "NF"}})
    assert web.refresh_service_lists(now) == 2  # the old one and the moved one; the new one failed
    assert asked == [20, 30, 40]  # due: older than a week, never checked, or for another URL
    assert befores[40] is None  # the old URL's qualities are not kept for a season that fails on the new one
    lists = json.loads(web.SERVICE_LISTS.read_text())
    assert lists["2"]["available"] == {"20": {"service": "S01E01"}} and lists["4"]["title"] == "https://iview/moved"
    assert "3" not in lists  # failed: asked again next hour
    assert elsewhere == [20, 40] and lists["2"]["elsewhere"] == {"2": {"service": "NF"}}  # the others, with their listing

    def limited(show, series_id, title):
        asked.append(series_id)
        err = web.UnshackleError("too many requests")
        err.retry_after = 60
        raise err
    monkeypatch.setattr(web, "probe_series", limited)
    asked.clear()
    series[7] = {"service": "IV", "title": "https://iview/later"}
    library[7] = {"id": 70, "title": "S7"}
    assert web.refresh_service_lists(now) == 0
    assert asked == [30]  # serve's limit reached: the rest waits for the next hour

    def partial(show, series_id, title):  # a season's own page failed: not kept, asked again next hour
        return {"available": {}, "titles": [], "pages": {"2": {"url": "p", "error": "timed out"}}}
    monkeypatch.setattr(web, "probe_series", partial)
    assert web.refresh_service_lists(now) == 0 and "3" not in json.loads(web.SERVICE_LISTS.read_text())


def test_a_season_missing_from_its_service_is_found_on_another_and_kept(tmp_path, monkeypatch):
    import json
    import pytest
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    show = {"service": "BINGE", "title": "https://binge/x", "season_pages": {"4": {"url": "https://stan/s4", "service": "STAN"}}}
    aired = "2020-01-01T00:00:00Z"
    eps = [{"id": i, "seasonNumber": s, "episodeNumber": n, "airDateUtc": aired, "hasFile": f}
           for i, (s, n, f) in enumerate([(1, 1, False), (2, 1, False), (2, 2, False), (3, 1, True), (4, 1, False), (5, 1, False), (5, 2, False)], 1)]
    eps.append({"id": 99, "seasonNumber": 6, "episodeNumber": 1, "airDateUtc": "2999-01-01T00:00:00Z", "hasFile": False})
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **q: eps)
    monkeypatch.setattr(sync, "all_services", lambda: [{"tag": "BINGE", "has_search": True}, {"tag": "NOSEARCH"},
                                                       {"tag": "STAN", "has_search": True}, {"tag": "NF", "has_search": True}])
    searched, search = [], web.search_series_url
    monkeypatch.setattr(web, "search_series_url", lambda tag, title, limited_raises: searched.append(tag) or f"https://{tag.lower()}/x")
    listings = {"STAN": [(2, 1), (2, 2), (5, 1), (5, 1), (5, 9)], "NF": [(5, 1), (5, 2), (1, 1), (3, 1)]}  # S05E01 in two parts, E09 never aired
    monkeypatch.setattr(web, "list_titles", lambda show: [{"type": "episode", "season": s, "number": n} for s, n in listings[show["service"]]])
    monkeypatch.setattr(web.time, "sleep", lambda s: None)
    found = {"available": {1: {"service": "S01E01"}}}  # S01 is on BINGE
    got = web.seasons_elsewhere(show, {"id": 8, "title": "X"}, found)
    assert searched == ["STAN", "NF"]  # never the series' own service, nor one that cannot search
    # S03 is also found even though it is on disk; S04 has a page and S06 has not aired.
    assert got == {"2": {"service": "STAN", "url": "https://stan/x", "count": 2, "season": 2},
                   "5": {"service": "STAN", "url": "https://stan/x", "count": 1, "season": 5},
                   "3": {"service": "NF", "url": "https://nf/x", "count": 1, "season": 3}}
    # accepted as the page saves it: the season is asked of that service under its own number
    accepted = {**show, "season_pages": {"2": {k: got["2"][k] for k in ("url", "service", "season")}}}
    assert sync.season_page(accepted, 2)["season_map"] == {2: 2} and sync.season_page(accepted, 2)["service"] == "STAN"
    web.keep_service_list(1, show, {"available": {}, "titles": []}, elsewhere=got)
    web.keep_service_list(1, show, {"available": {}, "titles": []}, {"1": {"video": "1080p"}})  # the qualities after keep it
    kept = json.loads(web.SERVICE_LISTS.read_text())["1"]
    assert kept["elsewhere"] == got and kept["elsewhere_checked"] and kept["qualities"] == {"1": {"video": "1080p"}}
    web.keep_service_list(1, {**show, "service": "STAN"}, {"available": {}, "titles": []})  # another service: dropped
    assert "elsewhere" not in json.loads(web.SERVICE_LISTS.read_text())["1"]

    def limited(show):
        err = web.UnshackleError("too many requests")
        err.retry_after = 60
        raise err
    monkeypatch.setattr(web, "list_titles", limited)
    with pytest.raises(web.UnshackleError):
        web.seasons_elsewhere(show, {"id": 8, "title": "X"}, found)

    class Limited:  # the search itself at serve's limit: the pass stops, nothing kept as searched
        def call(self, *a, **k):
            limited(None)
    monkeypatch.setattr(web, "search_series_url", search)
    monkeypatch.setattr(sync, "backend_for", lambda tag, config=None: Limited())
    with pytest.raises(web.UnshackleError):
        web.seasons_elsewhere(show, {"id": 8, "title": "X"}, found)
    assert web.search_series_url("STAN", "X") is None  # elsewhere (a page's suggestions): no result, as before
    monkeypatch.setattr(web, "search_series_url", lambda tag, title, limited_raises: searched.append(tag) or f"https://{tag.lower()}/x")
    searched.clear()
    eps[:] = [e for e in eps if e["seasonNumber"] in (1, 6)]  # available or not aired: no search at all
    assert web.seasons_elsewhere(show, {"id": 8, "title": "X"}, found) == {} and searched == []


def test_a_season_pages_rate_limit_stops_the_listing(monkeypatch):
    from unshacklarr import web
    import pytest

    def one(show, series_id, title, seasons):
        if show.get("page_of"):
            err = web.UnshackleError("too many requests")
            err.retry_after = 60
            raise err
        return {"available": {}, "checks": [], "count": 0}
    monkeypatch.setattr(web, "probe_one", one)
    with pytest.raises(web.UnshackleError):
        web.probe_series({"service": "IV", "title": "t", "season_pages": {2: {"url": "p"}}}, 1)


def test_a_seasons_best_quality_is_asked_of_one_episode_and_kept_with_the_listing(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    show = {"service": "IV", "title": "https://iview/x"}
    eps = [{"id": i, "seasonNumber": s, "episodeNumber": n, "seriesId": 8} for i, (s, n) in enumerate([(0, 1), (1, 1), (1, 2), (2, 1), (3, 1)], 1)]
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **q: eps)
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {}})
    monkeypatch.setattr(sync, "download_request", lambda show, config, sxxeyy, out: {"wanted": [sxxeyy]})
    asked = []
    tracks = {"S01E02": {"video": [{"height": 720, "codec": "AVC", "range": "SDR"}, {"height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 9}],
                     "audio": [{"codec_display": "AAC", "channels": 2.0}]},
              "S02E01": {"video": [{"height": 1080, "codec": "HEVC", "range": "HDR10"}],
                      "audio": [{"codec_display": "AAC", "channels": 2.0}, {"codec_display": "EC3", "channels": "5.1.4", "atmos": True},
                                {"codec_display": "EC3", "channels": 5.1}]}}
    ladders = []

    def list_tracks(show, config, request, ladder=None):
        asked.append(request["wanted"])
        ladders.append(ladder)
        if request["wanted"][0] in failing:
            raise web.UnshackleError("timed out")
        return [tracks[request["wanted"][0]]]
    failing = set()
    monkeypatch.setattr(sync, "list_tracks", list_tracks)
    monkeypatch.setattr(web.time, "sleep", lambda s: None)
    found = {"available": {2: {"service": "S01E01"}, 3: {"service": "S01E02"}, 4: {"service": "S02E01"}}}  # as probe_series has them  # S00 and S03: not on it
    got = web.season_qualities(show, {"id": 8, "tvdbId": 1, "title": "Split"}, found)
    assert asked == [["S01E02"], ["S02E01"]]
    assert ladders[0]["steps"] == [{"codec": "", "range": ""}]  # every range asked: a service lists only those asked  # one episode a season, its latest on the service
    assert got == {"1": {"video": "1080p AVC SDR", "audio": "AAC 2.0"}, "2": {"video": "1080p HEVC HDR10", "audio": "EC3 5.1.4 Atmos"}}
    web.keep_service_list(1, show, {"available": {}, "titles": []}, got)
    web.keep_service_list(1, show, {"available": {}, "titles": []})  # a listing asked on the page keeps them
    kept = json.loads(web.SERVICE_LISTS.read_text())["1"]
    assert kept["qualities"] == got and kept["qualities_checked"]
    failing.add("S02E01")  # one season failed: its last answer stays
    assert web.season_qualities(show, {"id": 8, "tvdbId": 1, "title": "Split"}, found, got) == got
    failing.add("S01E02")  # all failed: nothing to keep as a new check, asked again next hour
    assert web.season_qualities(show, {"id": 8, "tvdbId": 1, "title": "Split"}, found, got) is None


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
    probed = web.probe_series({"service": "RMCP", "title": "x"}, 1)
    assert probed["titlesAgree"] is True  # the same language: nothing offered
    found = probed["available"]
    assert found[13] == {"service": "S17E02", "name": "Mali", "match": "title", "same": True}  # same title, whatever the number
    assert found[11]["service"] == "S01E01"  # "Japon" both sides
    assert found[32]["service"] == "S03E02"  # no title to say otherwise: its number
    assert not ({99, 98} & set(found))  # "France" names two of Sonarr's: none is picked
    assert web.same_title("mali", "mali") and not web.same_title("mali", "malibu")  # a short title only when the same


def test_an_episode_named_by_the_first_of_its_stories_is_available_by_its_very_title(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # RBT on 9Now lists one episode, two stories, no date
    service = [{"type": "episode", "season": 5, "number": 166, "name": "Ep 166 Pretty Little Penny/Passed in Not Passed Out"}]
    sonarr = [{**e, "airDateUtc": f"{e['airDate']}T09:30:00Z"} for e in RBT_SONARR]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "NINE", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    probed = web.probe_series({"service": "NINE", "title": "x"}, 1)
    assert probed["available"] == {87018: {"service": "S05E166", "name": "Ep 166 Pretty Little Penny/Passed in Not Passed Out",
                                           "match": "title", "same": True}}  # neither S19E07 (2024) nor S21E07
    assert probed["titled"] == ["S05E166"]


def test_the_same_stories_in_another_order_are_the_episodes_very_title_and_alike_ones_are_not(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # The First 48 on Binge: the same two stories the other way round, and two stories spelt a little differently
    service = [{"type": "episode", "season": 12, "number": 17, "name": "Night Shift / Mobbed"},
               {"type": "episode", "season": 4, "number": 9, "name": "Runaround / The Night Cap"}]
    sonarr = [{"id": 1, "seasonNumber": 12, "episodeNumber": 13, "title": "Mobbed/Night Shift", "airDate": "2012-06-28", "airDateUtc": "2012-06-28T09:00:00Z"},
              {"id": 2, "seasonNumber": 4, "episodeNumber": 7, "title": "The Run Around/Night Cap", "airDate": "2006-08-24", "airDateUtc": "2006-08-24T09:00:00Z"}]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "BINGE", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    probed = web.probe_series({"service": "BINGE", "title": "x"}, 1)
    # an upgrade or an unlisted number may trust the first (its very stories); the second is found, yet only alike
    assert probed["available"] == {1: {"service": "S12E17", "name": "Night Shift / Mobbed", "match": "title", "same": True},
                                   2: {"service": "S04E09", "name": "Runaround / The Night Cap", "match": "title"}}


def test_a_title_added_by_its_stories_does_not_change_how_the_other_episodes_are_found(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # two titles meet ours: too few to say a title that differs under the same number is another episode, so the
    # third is found by its number. A fourth found only by its stories must not tip that over
    service = [{"type": "episode", "season": 1, "number": n, "name": name} for n, name in
               [(1, "Opening Night"), (2, "Last Call"), (3, "Case Closed"), (4, "Night Shift / Mobbed")]]
    sonarr = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "title": name, "airDate": f"2020-01-0{n}", "airDateUtc": f"2020-01-0{n}T09:00:00Z"}
              for n, name in [(1, "Opening Night"), (2, "Last Call"), (3, "The Long Goodbye"), (4, "Mobbed/Night Shift")]]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "BINGE", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {"tmdbId": 5})
    monkeypatch.setattr(web, "tmdb_key", lambda: "key")
    monkeypatch.setattr(web, "tmdb_episodes", lambda tmdb_id: [{"names": ["The Long Goodbye"], "air_date": "2020-01-03", "season": 1, "number": 3}])
    probed = web.probe_series({"service": "BINGE", "title": "x"}, 1)
    assert probed["available"][3] == {"service": "S01E03", "name": "Case Closed"}  # by its number, as before
    assert probed["available"][4] == {"service": "S01E04", "name": "Night Shift / Mobbed", "match": "title", "same": True}


def test_a_title_added_by_its_stories_does_not_hand_its_old_number_to_another_episode(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # Sonarr's S02E13 is the service's S02E15 by its stories, no longer its S02E13 by number. That number, now free,
    # is not given to Sonarr's S02E01 (the 13th episode), which stays where it was found before
    service = [{"type": "episode", "season": s, "number": n, "name": name} for s, n, name in
               [(1, 13, "The New Case"), (2, 13, "Fire on the Waterfront"), (2, 15, "Night Shift / Mobbed")]]
    sonarr = [{"id": 1, "seasonNumber": 2, "episodeNumber": 1, "absoluteEpisodeNumber": 13, "title": "The New Investigation",
               "airDate": "2020-01-01", "airDateUtc": "2020-01-01T09:00:00Z"},
              {"id": 2, "seasonNumber": 2, "episodeNumber": 13, "absoluteEpisodeNumber": 25, "title": "Mobbed / Night Shift",
               "airDate": "2020-04-01", "airDateUtc": "2020-04-01T09:00:00Z"}]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "BINGE", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    probed = web.probe_series({"service": "BINGE", "title": "x"}, 1)
    assert probed["available"] == {1: {"service": "S01E13", "name": "The New Case", "match": "absolute"},
                                   2: {"service": "S02E15", "name": "Night Shift / Mobbed", "match": "title", "same": True}}
    assert probed["titled"] == ["S02E15"]
    # the service's S01E04 is Sonarr's S01E09 by its stories: Sonarr's own S01E04, another title, no longer has it
    service = [{"type": "episode", "season": 1, "number": 4, "name": "Night Shift / Mobbed"}]
    sonarr[:] = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "title": name, "airDate": f"2020-01-0{n}", "airDateUtc": f"2020-01-0{n}T09:00:00Z"}
                 for n, name in [(4, "Something Else"), (5, "Another Thing"), (9, "Mobbed/Night Shift")]]
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "BINGE", "cli_params": []}]})
    moved = {9: {"service": "S01E04", "name": "Night Shift / Mobbed", "match": "title", "same": True}}
    assert web.probe_series({"service": "BINGE", "title": "x"}, 1)["available"] == moved
    # unless an episode was given that number by hand: then all stays as it was found before, and the title adds nothing
    by_hand = web.probe_series({"service": "BINGE", "title": "x", "episode_map": {"S01E05": "S01E04"}}, 1)
    assert by_hand["available"] == {4: {"service": "S01E04", "name": "Night Shift / Mobbed"}, 5: {"service": "S01E04", "name": "Night Shift / Mobbed"}}
    assert by_hand["titled"] == []  # the title that was not added is not told as one
    # nor does it move an episode whose own number was given by hand
    own = web.probe_series({"service": "BINGE", "title": "x", "episode_map": {"S01E09": "S01E07"}}, 1)
    assert own["available"] == {4: {"service": "S01E04", "name": "Night Shift / Mobbed"}} and own["titled"] == []


def test_an_episode_at_its_own_number_is_kept_when_its_title_only_differs_a_little(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    # Kath & Kim on Netflix: the titles meet Sonarr's, so a title that says another episode refuses its number. An
    # article more, a word less or other spaces do not say another episode; another title does.
    pairs = [("Sex", "Sex"), ("Gay", "Gay"), ("Sport", "Sport"), ("Fat", "Fat"), ("Old", "Old"), ("Money", "Money"), ("Party", "Party"),
             ("The Wedding", "Wedding"), ("Cactus", "Cactus Hour"), ("Sea Dog", "Seadog"), ("Vegas", "Las Vegas"),
             ("France", "Mali"), ("The Ambush (1)", "The Ambush (2)"), ("Malibu", "Mali")]
    service = [{"type": "episode", "season": 1, "number": n, "name": theirs} for n, (theirs, _) in enumerate(pairs, 1)]
    sonarr = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "title": ours, "airDate": f"2002-05-{n:02}", "airDateUtc": f"2002-05-{n:02}T09:00:00Z"}
              for n, (_, ours) in enumerate(pairs, 1)]
    # the 12th episode of the series, numbered S02E01 by Sonarr: the service's S01E12 "France" is free, and nearly its title
    sonarr.append({"id": 20, "seasonNumber": 2, "episodeNumber": 1, "absoluteEpisodeNumber": 12, "title": "La France",
                   "airDate": "2003-05-01", "airDateUtc": "2003-05-01T09:00:00Z"})
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **k: {"titles": service, "services": [{"tag": "NF", "cli_params": []}]})
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **q: sonarr if path == "episode" else {})
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    available = web.probe_series({"service": "NF", "title": "x"}, 1)["available"]
    for n, name in [(8, "The Wedding"), (9, "Cactus"), (10, "Sea Dog"), (11, "Vegas")]:
        assert available[n] == {"service": f"S01E{n:02}", "name": name}  # by its number
    assert not {12, 13, 14} & set(available)  # another title, another part, a longer word: still another episode
    # a number worked out from the series' first episode is a guess: there the title must be the episode's, as before
    assert 20 not in available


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
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "approvals", lambda: [
        {"run": "a", "service": "DSNP", "message": "Approve FIRST-CODE"}
    ])
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "authentications", lambda: [
        {"run": "a", "service": "DSNP", "observation": {"state": "waiting", "method": "pairing"}}
    ])
    monkeypatch.setattr(web.sonarr_sync, "waiting", {7: {}})
    monkeypatch.setattr(web.UNSHACKLE, "logins", lambda: [
        {
            "service": "HMAX",
            "approval": {"message": "Approve SECOND-CODE"},
            "authentication": {"state": "waiting", "method": "pairing"},
        }
    ])
    monkeypatch.setattr(web.sonarr_sync, "authentication_setups", lambda: [])
    r = asyncio.run(web.busy(None))
    assert json.loads(r.body) == {"running": 2, "queued": 1, "approvals": [
        {"run": "a", "service": "DSNP", "message": "Approve FIRST-CODE"},
        {"service": "HMAX", "message": "Approve SECOND-CODE"},
    ], "authentication": [
        {"run": "a", "service": "DSNP", "observation": {"state": "waiting", "method": "pairing"}},
        {"service": "HMAX", "observation": {"state": "waiting", "method": "pairing"}},
    ], "authentication_setups": []}


def test_a_calendar_day_click_cycle_reaches_the_usual_number_of_episodes(tmp_path):
    import json
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "series.js"
    harness = tmp_path / "harness.js"
    harness.write_text(
        'const src = require("fs").readFileSync(process.argv[2], "utf8");'
        'const next = eval(src.match(/const nextBroadcastCount = [^\\n]*/)[0].replace("const nextBroadcastCount = ", "").replace(/;.*$/, ""));'
        'const cycle = (usual) => { const seen = []; let n = 0; do { n = next(n, usual); seen.push(n); } while (n !== 0 && seen.length < 12); return seen; };'
        "console.log(JSON.stringify({ one: cycle(1), four: cycle(4), none: cycle(0) }));"
    )
    run = subprocess.run(["node", str(harness), str(script)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        "one": [1, 2, 3, 0],  # as before
        "four": [1, 2, 3, 4, 0],  # the usual 4 is reachable, so the changed day can be put back (#62)
        "none": [1, 2, 3, 0],  # a day off keeps the cycle of 3
    }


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


def login_limit_app(tmp_path, monkeypatch, proxy_from):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    web.sonarr_sync.SETTINGS.update(proxy_auth_header="", proxy_auth_from=proxy_from)  # the proxy listed, no proxy sign-in
    monkeypatch.setattr(web, "password_ok", lambda pw, stored: pw == "password1")
    return web


def test_a_forged_client_address_from_a_peer_that_is_not_the_proxy_gains_no_tries(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    web = login_limit_app(tmp_path, monkeypatch, "10.9.9.9/32")  # the test client connects from 127.0.0.1: not the proxy

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            return [(await client.post("/api/login", json={"password": "guess"},
                                       headers={"X-Unshackle": "1", "X-Real-IP": f"203.0.113.{i}"})).status for i in range(6)]

    assert asyncio.run(go()) == [401] * 5 + [429]  # counted by the peer's own address, whatever X-Real-IP says


def test_behind_the_listed_proxy_each_client_has_its_own_tries_and_none_can_lock_out_another(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    web = login_limit_app(tmp_path, monkeypatch, "127.0.0.1/32")  # the test client is the proxy

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            async def login(client_address, password):
                return (await client.post("/api/login", json={"password": password},
                                          headers={"X-Unshackle": "1", "X-Real-IP": client_address})).status

            attacker = [await login(f"203.0.113.{i // 6}", "guess") for i in range(42)]  # 7 clients, 6 tries each
            return attacker, await login("198.51.100.7", "password1")

    attacker, owner = asyncio.run(go())
    assert attacker == ([401] * 5 + [429]) * 7  # each client stopped after its own 5
    assert owner == 200  # 35 wrong passwords in all, and the owner still signs in


def test_the_proxy_addresses_can_be_saved_without_proxy_sign_in(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    assert web.check_proxy_auth("", " 172.18.0.5/16 ") == ("", "172.18.0.0/16")  # trusted for X-Real-IP only


def test_check_targets_keeps_an_empty_level_list_and_defaults_only_a_missing_one(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    saved = ["ntfy://none", "ntfy://old", "ntfy://some"]
    got = web.check_targets({"targets": [{"url": "ntfy://none", "levels": []}, {"url": "ntfy://old"}, {"url": "ntfy://some", "levels": ["error", "bogus"]}]}, saved)
    assert got == [{"url": "ntfy://none", "levels": []}, {"url": "ntfy://old", "levels": ["success", "warning", "error"]}, {"url": "ntfy://some", "levels": ["error"]}]
    assert web.check_targets({"urls": ["ntfy://old"]}, saved) == [{"url": "ntfy://old", "levels": ["success", "warning", "error"]}]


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


def as_page_sends(web, body: dict, versions: dict | None = None) -> dict:
    """A Save as the page sends it: the parts it changed (here, every part it sends) and the versions it loaded them
    at, by default the config as it is now."""
    versions = versions or web.public_config(web.read_config())["versions"]
    units = [f"series:{k}" for k in body.get("series") or {}] + [k for k in body if k != "series"]
    return {**body, "changed": units, "base": {u: versions.get(u) for u in units}}


def test_a_save_refuses_a_start_date_that_is_not_a_date(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web, "known_services", lambda: None)
    show = {"service": "iV", "title": "https://example.com/show"}

    def save(since):
        async def body():
            return as_page_sends(web, {"series": {"7": {**show, "since": since}}})
        asyncio.run(web.save_config(SimpleNamespace(json=body)))
    with pytest.raises(web.web.HTTPBadRequest) as refused:
        save("soon")
    assert "start date of 7" in refused.value.text
    save("2026-10-01T00:00:00+00:00")
    assert web.read_config()["series"][7]["since"] == "2026-10-01T00:00:00+00:00"


def test_a_save_keeps_what_the_server_changed_since_the_page_loaded(tmp_path, monkeypatch):
    # a password changed during the wait on Unshackle, and a release time learnt after the page loaded (#29)
    import asyncio
    import threading
    from types import SimpleNamespace
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    old, new = {"password": "old-hash", "secret": "s1"}, {"password": "new-hash", "secret": "s2"}
    show = {"service": "iV", "title": "https://example.com/show", "since": "2026-10-01T00:00:00+00:00"}
    web.write_config({**web.read_config(), "auth": old, "series": {7: dict(show), 8: dict(show)}})

    def unshackle_slow():  # the password changes from another tab meanwhile, and the sync learns a release time
        web.write_config({**web.read_config(), "auth": new})
        web.release_learned(7, "21:00", 1)
        web.release_learned(8, "21:00", 1)
    monkeypatch.setattr(web, "known_services", unshackle_slow)

    async def body():  # the page's copy, from before both: neither series touched there
        return as_page_sends(web, {"series": {"7": dict(show), "8": dict(show)}})
    asyncio.run(web.save_config(SimpleNamespace(json=body)))
    saved = web.read_config()
    assert saved["auth"] == new
    assert (saved["series"][7].get("release_time"), saved["series"][7].get("release_day")) == ("21:00", 1)
    assert (saved["series"][8].get("release_time"), saved["series"][8].get("release_day")) == ("21:00", 1)
    monkeypatch.setattr(web, "known_services", lambda: None)
    # a time cleared on a page loaded before it was learnt: the same field changed both ways, refused
    stale = web.unit_versions(web.public_config({**web.read_config(), "series": {7: dict(show), 8: dict(show)}}))

    async def cleared_unseen():
        return as_page_sends(web, {"series": {"8": {**show, "release_time": ""}}}, stale)
    with pytest.raises(web.web.HTTPConflict):
        asyncio.run(web.save_config(SimpleNamespace(json=cleared_unseen)))
    assert web.read_config()["series"][8]["release_time"] == "21:00"

    async def cleared():  # cleared on a page that showed it: cleared
        return as_page_sends(web, {"series": {"8": {**show, "release_time": ""}}})
    asyncio.run(web.save_config(SimpleNamespace(json=cleared)))
    assert "release_time" not in web.read_config()["series"][8]
    # each field on its own: a day the page sent stays as sent, one it did not send stays as stored
    web.write_config({**web.read_config(), "series": {7: {**show, "release_time": "21:00", "release_day": 1}, 8: {**show, "release_day": -2}}})

    async def edits():
        return as_page_sends(web, {"series": {"7": {**show, "release_day": 0}, "8": dict(show)}})
    asyncio.run(web.save_config(SimpleNamespace(json=edits)))
    saved = web.read_config()["series"]
    assert (saved[7].get("release_time"), saved[7].get("release_day")) == ("21:00", None) and saved[8].get("release_day") == -2

    async def new_time():
        return as_page_sends(web, {"series": {"7": {**show, "release_time": "22:00"}, "8": dict(show)}})
    web.write_config({**web.read_config(), "series": {7: {**show, "release_time": "21:00", "release_day": 1}, 8: dict(show)}})
    asyncio.run(web.save_config(SimpleNamespace(json=new_time)))
    assert (web.read_config()["series"][7]["release_time"], web.read_config()["series"][7].get("release_day")) == ("22:00", 1)

    async def new_day():  # the day after, sent alone: the learnt time makes it count
        return as_page_sends(web, {"series": {"7": {**show, "release_day": 1}, "8": dict(show)}})
    web.write_config({**web.read_config(), "series": {7: {**show, "release_time": "21:00"}, 8: dict(show)}})
    asyncio.run(web.save_config(SimpleNamespace(json=new_day)))
    assert (web.read_config()["series"][7]["release_time"], web.read_config()["series"][7].get("release_day")) == ("21:00", 1)

    async def other_source():  # moved to another service: the old one's learnt time is not its
        return as_page_sends(web, {"series": {"7": {**show, "service": "7P", "title": "https://7plus.example/show"}, "8": dict(show)}})
    web.write_config({**web.read_config(), "series": {7: {**show, "release_time": "21:00", "release_day": 1}, 8: dict(show)}})
    asyncio.run(web.save_config(SimpleNamespace(json=other_source)))
    assert "release_time" not in web.read_config()["series"][7] and "release_day" not in web.read_config()["series"][7]
    web.write_config({**web.read_config(), "hidden_series": [7]})  # hidden from the Schedule while the Save ran

    async def stale_hidden():  # the page's list from before, sent as changed: a Save still never writes it
        return as_page_sends(web, {"series": {"7": dict(show), "8": dict(show)}, "hidden_series": []})
    asyncio.run(web.save_config(SimpleNamespace(json=stale_hidden)))
    assert web.read_config()["hidden_series"] == [7]
    with web.CONFIG_LOCK:  # the sync's write waits for a Save's read and write
        learner = threading.Thread(target=web.release_learned, args=(8, "22:00", 0))
        learner.start()
        learner.join(0.2)
        assert learner.is_alive()
    learner.join(2)
    assert web.read_config()["series"][8]["release_time"] == "22:00"


def test_saving_the_config_as_the_page_got_it_changes_nothing_and_leaks_no_secret(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web, "known_services", lambda: None)  # Unshackle out of reach: only the options' shape is checked
    secrets = {"sonarr": "sonarr-key-1", "tmdb": "tmdb-key-2", "unshackle": "serve-key-3", "backup": "backup-secret-4", "passphrase": "pass-5",
               "backend": "backend-key-6", "other": "other-key-7", "hook": "hook-token-8"}
    proxy = lambda name: f"http://user{name}:pw-{name}@proxy.lan:3128"
    config = {
        "settings": {"sonarr_url": "http://sonarr:8989", "sonarr_api_key": secrets["sonarr"], "tmdb_api_key": secrets["tmdb"],
                     "unshackle_url": "http://serve:8786", "unshackle_api_key": secrets["unshackle"],
                     "backup_remote_secret": secrets["backup"], "backup_passphrase": secrets["passphrase"],
                     "backends": [{"name": "second", "url": "http://serve2:8786", "api_key": secrets["backend"]}],
                     "sonarrs": [{"name": "other", "url": "http://sonarr2:8989", "api_key": secrets["other"], "quality_ladder": ""}]},
        "auth": {"password": web.hash_password("password1"), "secret": "s1"},
        "defaults": {"--proxy": proxy("defaults")},
        "service_defaults": {"NF": {"options": {"--proxy": proxy("service")}, "service_options": {"--proxy": proxy("own")}}},
        "series": {1: {"service": "NF", "title": "https://nf/show", "options": {"--proxy": proxy("series")}, "service_options": {},
                       "since": "2026-10-01T00:00:00+00:00",
                       "fallback": {"service": "MAX", "title": "https://max/show", "service_options": {"--proxy": proxy("fallback")}},
                       "sonarrs": {"other": {"options": {"--proxy": proxy("sonarr")}}}}},
        "notifications": {"targets": [{"url": f"json://notify.lan/hook/{secrets['hook']}", "levels": ["success", "warning", "error"]}],
                          "success": True, "warning": True, "error": True, "quiet": {}, "events": {}},
        "tmdb_countries": ["US"],
        "hidden_series": [],
    }
    web.write_config(config)

    async def save():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)
            replies = []
            for _ in range(2):  # the first Save fills in the defaults a hand-made file lacks; the second must change nothing
                public = web.public_config(web.read_config())  # as /api/state gives it, every part sent back
                reply = await client.put("/api/config", json={**public, "changed": list(public["versions"]), "base": public["versions"]}, headers=page)
                replies.append((reply.status, await reply.text(), web.read_config()))
            return replies

    (first_status, first_answer, first), (status, answer, second) = asyncio.run(save())
    assert first_status == status == 200, answer
    assert first["auth"] == second["auth"] == config["auth"]  # never from the browser
    assert second == first

    def kept(saved, given, where="config"):  # all the file held is still there; a Save may only add the defaults it lacked
        if isinstance(given, dict):
            for key, value in given.items():
                assert key in saved, f"{where}.{key} gone"
                kept(saved[key], value, f"{where}.{key}")
        elif isinstance(given, list):
            assert len(saved) == len(given), where
            for i, (s, g) in enumerate(zip(saved, given)):
                kept(s, g, f"{where}[{i}]")
        else:
            assert saved == given, f"{where}: {saved!r} != {given!r}"
    kept(first, config)
    # the secrets the browser never saw are still stored, whole
    assert [first["settings"][k] for k in ("sonarr_api_key", "tmdb_api_key", "unshackle_api_key", "backup_remote_secret", "backup_passphrase")] == [
        secrets[k] for k in ("sonarr", "tmdb", "unshackle", "backup", "passphrase")]
    assert first["settings"]["backends"][0]["api_key"] == secrets["backend"] and first["settings"]["sonarrs"][0]["api_key"] == secrets["other"]
    assert first["defaults"] == config["defaults"] and first["service_defaults"] == config["service_defaults"]
    assert first["series"][1]["options"] == config["series"][1]["options"]
    assert first["series"][1]["fallback"] == config["series"][1]["fallback"]
    assert first["series"][1]["sonarrs"] == config["series"][1]["sonarrs"]
    assert first["notifications"]["targets"] == config["notifications"]["targets"]
    hidden = [*secrets.values(), *(f"pw-{n}" for n in ("defaults", "service", "own", "series", "fallback", "sonarr"))]
    assert not [s for s in hidden if s in first_answer or s in answer]
    assert not [s for s in (config["auth"]["password"], '"s1"', '"auth"') if s in first_answer or s in answer]  # the login stays on the server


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


def test_a_session_cookie_with_a_non_ascii_digit_is_refused_not_a_500(tmp_path, monkeypatch):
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
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: "\u00b2.abc"})
            answer = await client.get("/api/session")
            return answer.status, await answer.json()

    status, session = asyncio.run(go())
    assert status == 200 and session["logged_in"] is False  # refused, not a 500, and not let in


def test_two_sessions_made_in_the_same_second_log_out_separately(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    monkeypatch.setattr(web.time, "time", lambda: 1_800_000_000.0)

    async def go():
        async with TestClient(TestServer(web.app)) as first, TestClient(TestServer(web.app)) as second:
            for client in (first, second):
                await client.post("/api/login", json={"password": "password1"}, headers={"X-Unshackle": "1"})
            await first.post("/api/logout", headers={"X-Unshackle": "1"})
            return [(await (await c.get("/api/session")).json())["logged_in"] for c in (first, second)]

    assert asyncio.run(go()) == [False, True]


def test_a_session_cookie_made_before_the_nonce_is_still_accepted_until_it_expires(tmp_path, monkeypatch):
    import hmac
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    auth = {"secret": "s1"}
    expires = int(web.time.time()) + 3600
    old = f"{expires}.{hmac.new(b's1', str(expires).encode(), 'sha256').hexdigest()}"

    class Request:
        def __init__(self, value):
            self.cookies = {web.SESSION_COOKIE: value}

    assert web.logged_in(Request(old), auth) is True
    assert web.logged_in(Request(web.session_value(auth)), auth) is True
    assert web.logged_in(Request(old[:-1] + ("1" if old.endswith("0") else "0")), auth) is False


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
    def run(ids, **kwargs):
        asked.append((ids, kwargs.get("numbering")))
        store = web.sonarr_sync.job_store()
        job = store.get_job(kwargs["batch"])
        store.complete_child(job.id, job.children[0].id)

    monkeypatch.setattr(web, "run_sync", run)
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
    def run(ids, **kw):
        asked.append(kw.get("extra"))
        store = web.sonarr_sync.job_store()
        job = store.get_job(kw["batch"])
        store.complete_child(job.id, job.children[0].id)

    monkeypatch.setattr(web, "run_sync", run)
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


def test_retry_with_options_survives_running_job_and_restart_and_keeps_direct_boundary(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "known_services", lambda: None)
    monkeypatch.setattr(web.options, "dl_specs", lambda: [{"flag": "--quality", "kind": "text"}, {"flag": "--no-proxy", "kind": "flag"}])
    store = sync.job_store()
    batch = store.admit(web.download_request([70, 71], "", "manual", False, None)).job_id
    store.fail_child(batch, "sonarr:70", jobs.classify_failure())
    # Parent job is still running: retry-with-options must NOT join_job into the running loop
    running_job = {"episodes": [], "stubs": {}, "closed": False, "replace": False, "extra": None}
    sync.running_jobs[batch] = running_job
    joined = Mock(return_value=True)
    monkeypatch.setattr(web, "join_job", AsyncMock(side_effect=joined))
    launched = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: launched.append((ids, kw.get("batch"), kw.get("extra"))))

    def post(body):
        return asyncio.run(web.download(SimpleNamespace(json=AsyncMock(return_value=body))))

    extra_body = {"episodeIds": [70], "retry": True, "batch": batch, "service": "DSNP",
                  "options": {"--quality": "720"}, "service_options": {"-B": True}}
    assert json.loads(post(extra_body).body)["outcome"] == "added"
    joined.assert_not_called()
    expected_extra = {"options": {"--quality": "720"}, "service_options": {"-B": True}}
    assert launched == [([70], batch, expected_extra)]
    assert store.get_job(batch).request.options_for_item("sonarr:70")["extra"] == expected_extra

    # Restart restores extra onto the retried episode group
    sync.running_jobs.clear()
    launched.clear()
    assert web.resume_queue() == 2
    assert ([70], batch, expected_extra) in launched
    assert ([71], batch, None) in launched

    # add_to_job refuses to append normal work onto an extra-overridden job
    sync.running_jobs[batch] = {"episodes": [], "stubs": {}, "closed": False, "replace": False, "extra": expected_extra}
    assert sync.add_to_job(batch, {"id": 72}, {"service": "DSNP"}, False) is False

    # Direct-only keys mixed with episodeIds or malformed option types are refused
    for bad in (
        {"episodeIds": [70], "titleId": "abc"},
        {"episodeIds": [70], "serviceOptions": {"-B": True}},
        {"episodeIds": [70], "options": "bad"},
        {"episodeIds": [70], "service_options": ["bad"]},
        {"episodeIds": [70], "options": {"--quality": "720"}, "service": 123},
    ):
        with pytest.raises(web.web.HTTPBadRequest):
            post(bad)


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


def test_the_backup_and_update_loops_go_on_after_any_error_and_stop_when_cancelled(tmp_path, monkeypatch, capsys):
    import yaml
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise asyncio.CancelledError  # shutdown

    monkeypatch.setattr(web.asyncio, "sleep", sleep)
    passes = []

    def make_backup():
        passes.append("backup")
        raise yaml.YAMLError("bad yaml")

    def check_update():
        passes.append("update")
        raise OSError("disk full")

    for loop, name, fail, text, wait in ((web.watch_backups, "make_backup", make_backup, "bad yaml", 3600),
                                         (web.watch_updates, "check_update", check_update, "disk full", web.UPDATE_RETRY)):
        passes.clear()
        waits.clear()
        monkeypatch.setattr(web, name, fail)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(loop())
        assert len(passes) == 2 and waits == [wait, wait], name  # asked again after the wait
        assert text in capsys.readouterr().out, name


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

    # Fire Country on JustWatch AU links 10play.com.au; TEN only speaks 10.com.au.
    assert installed("TEN")["10play.com.au"] == "TEN"
    assert web.series_title("https://10play.com.au/fire-country/episodes/season-2/episode-6/tpv241203imzjy") \
        == "https://10.com.au/fire-country"
    assert web.service_for("https://10play.com.au/fire-country/episodes/season-2/episode-6/tpv241203imzjy",
                           installed("TEN")) == "TEN"

    # Travel Guides on JustWatch AU wraps 9now.com.au behind 9now.app.link Branch params.
    desktop = "https://9now.app.link/?$desktop_url=https%3A%2F%2Fwww.9now.com.au%2Ftravel-guides%2Fseason-1"
    assert web.unwrap(desktop) == "https://www.9now.com.au/travel-guides/season-1"
    # Desktop wins over a different canonical (Branch sometimes points canonical at an app-only path).
    both = ("https://9now.app.link/?$canonical_url=https%3A%2F%2Fwww.9now.com.au%2Ftravel-guides%2Fseason-9%2Fepisode-10"
            "&$desktop_url=https%3A%2F%2Fwww.9now.com.au%2Ftravel-guides%2Fseason-1")
    assert web.unwrap(both) == "https://www.9now.com.au/travel-guides/season-1"
    assert web.series_title(web.unwrap(desktop)) == "https://www.9now.com.au/travel-guides"
    assert installed("NINE")["9now.com.au"] == "NINE"
    assert web.service_for(web.unwrap(desktop), installed("NINE")) == "NINE"
    assert web.service_for_network("Nine Network", {"NINE"}) == "NINE"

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
    assert web.TMDB_HEADERS["User-Agent"].startswith("DownStream/")  # TMDB's site refuses a fake browser (PR #2)


def test_prime_video_and_apple_tv_are_ordinary_services_and_purchases_never_show(tmp_path, monkeypatch):
    """Prime Video and Apple TV+ subscriptions rank like any service; Amazon Video and Apple TV Store purchases
    never appear; a Channel row stays labelled and gives way to its brand's own row."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    assert web.provider_kind("Paramount Plus") == "native"
    assert web.provider_kind("Paramount+ Amazon Channel") == "channel"
    assert web.provider_kind("Paramount Plus Apple TV channel") == "channel"
    for name in ("Amazon Prime Video", "Amazon Prime Video with Ads", "Amazon Prime Video Free with Ads",
                 "Amazon MX Player", "Apple TV", "Apple TV Plus"):
        assert web.provider_kind(name) == "native", name
    for name in ("Amazon Video", "Apple TV Store", "iTunes"):
        assert web.provider_kind(name) == "purchase", name
    assert web.provider_brand("Paramount Plus") == web.provider_brand("Paramount+ Amazon Channel")
    assert {web.provider_brand(n) for n in ("Apple TV", "Apple TV+", "Apple TV Plus", "Apple TV Amazon Channel")} == {"appletv"}

    # Calendar: Prime Video and Apple TV keep their TMDB place among the services; a purchase row never shows.
    ranked = web.rank_watch_providers([
        {"name": "Paramount+ Amazon Channel", "logo": "ch"},
        {"name": "Paramount Plus", "logo": "home"},
        {"name": "Amazon Prime Video", "logo": "amzn"},
        {"name": "Amazon Video", "logo": "buy"},
        {"name": "BINGE", "logo": "binge"},
        {"name": "Apple TV", "logo": "atv"},
    ])
    assert [p["name"] for p in ranked] == ["Paramount Plus", "Amazon Prime Video", "BINGE", "Apple TV"]

    # Apple TV's own Channel row gives way to Apple TV, as any brand's does (both once had an empty brand key).
    assert [p["name"] for p in web.rank_watch_providers([
        {"name": "Apple TV Amazon Channel", "logo": "ch"}, {"name": "Apple TV", "logo": "atv"},
    ])] == ["Apple TV"]

    # Suggestions: AMZN and ATVP stay beside another home service; purchases are dropped even if listed.
    links = web.prefer_download_links([
        {"service": "NINE", "url": "https://www.9now.com.au/x", "country": "AU", "kind": "native"},
        {"service": "AMZN", "url": "amzn1.dv.gti.rop", "country": "AU"},
        {"service": "ATVP", "url": "umc.cmc.x", "country": "AU"},
        {"service": "AMZN", "url": "amzn1.dv.gti.buy", "country": "AU", "kind": "purchase"},
    ])
    assert [(l["service"], l["url"], l["kind"]) for l in links] == [
        ("NINE", "https://www.9now.com.au/x", "native"), ("AMZN", "amzn1.dv.gti.rop", "native"),
        ("ATVP", "umc.cmc.x", "native"),
    ]

    # Channel chips still hide beside a usable home (Fire Country keeps NF/PMTP/TEN only).
    with_channel = web.prefer_download_links([
        {"service": "PMTP", "url": "https://www.paramountplus.com/shows/x/", "country": "AU", "kind": "native"},
        {"service": "AMZN", "url": "amzn1.dv.gti.channel", "country": "AU", "kind": "channel"},
    ])
    assert [(l["service"], l["kind"]) for l in with_channel] == [("PMTP", "native")]

    # Stable sort keeps first-country / scrape order (TEN before NF), not alphabetical service tags.
    ordered = web.prefer_download_links([
        {"service": "TEN", "url": "https://10.com.au/x", "country": "AU", "kind": "native"},
        {"service": "NF", "url": "https://www.netflix.com/title/1", "country": "GB", "kind": "native"},
    ])
    assert [l["service"] for l in ordered] == ["TEN", "NF"]


def test_tmdb_watch_scrape_keeps_stream_channels_and_skips_buy(tmp_path, monkeypatch):
    """TMDB's JustWatch embed splits Stream/Ads from Buy; titles label Channel vs home."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    html = """
    <div class="ott_provider"><h3>Stream</h3><ul class="providers">
      <li><a title="Watch Fire Country on Paramount Plus"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fwww.paramountplus.com%2Fshows%2Ffire-country%2F"></a>
          <span class="wrapper flatrate"></span></li>
      <li><a title="Watch Fire Country on Paramount+ Amazon Channel"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fapp.primevideo.com%2Fdetail%3Fgti%3Damzn1.dv.gti.channel"></a>
          <span class="wrapper flatrate"></span></li>
      <li><a title="Watch Fire Country on Amazon Prime Video Free with Ads"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fwatch.amazon.de%2Fdetail%3Fgti%3Damzn1.dv.gti.ads"></a>
          <span class="wrapper flatrate"></span></li>
      <li><a title="Watch Fire Country on Amazon MX Player"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fwww.amazon.de%2Fgp%2Fvideo%2Fdetail%3Fgti%3Damzn1.dv.gti.mx"></a>
          <span class="wrapper flatrate"></span></li>
      <li><a title="Watch Fire Country on Paramount Plus Apple TV channel"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Ftv.apple.com"></a>
          <span class="wrapper flatrate"></span></li>
      <li><a title="Watch Fire Country on Netflix"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fwww.netflix.com%2Ftitle%2F81640603"></a>
          <span class="wrapper flatrate"></span></li>
    </ul></div>
    <div class="ott_provider"><h3>Ads</h3><ul class="providers">
      <li><a title="Watch Fire Country on 10"
          href="https://click.justwatch.com/a?r=https%3A%2F%2F10play.com.au%2Ffire-country%2Fepisodes%2Fs1%2Fe1"></a>
          <span class="wrapper ads"></span></li>
    </ul></div>
    <div class="ott_provider"><h3>Buy</h3><ul class="providers">
      <li><a title="Buy Fire Country on Apple TV Store"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Ftv.apple.com%2Fau%2Fshow%2Ffire-country%2Fumc.cmc.buy"></a>
          <span class="wrapper buy"></span></li>
      <li><a title="Buy Fire Country on Amazon Video"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fapp.primevideo.com%2Fdetail%3Fgti%3Damzn1.dv.gti.buy"></a>
          <span class="wrapper buy"></span></li>
    </ul></div>
    """
    class FakeResp:
        text = html
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: FakeResp())
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [
        {"tag": "PMTP", "url": "", "help": "https://www.paramountplus.com"},
        {"tag": "AMZN", "url": "", "help": "https://www.primevideo.com"},
        {"tag": "ATVP", "url": "", "help": "https://tv.apple.com"},
        {"tag": "NF", "url": "", "help": "https://www.netflix.com"},
        {"tag": "TEN", "url": "", "help": "https://10.com.au"},
    ])
    domains = web.service_domains()
    found = web.tmdb_links(202297, "AU", domains)
    by_kind = {(l["service"], l["kind"]): l for l in found}
    assert {l["service"] for l in found if l["kind"] != "channel"} == {"PMTP", "AMZN", "NF", "TEN"}  # Buy gone
    # Channel rows stay for routing to their brand, the bare tv.apple.com one included; they are never offered.
    assert {l["provider"] for l in found if l["kind"] == "channel"} == {
        "Paramount+ Amazon Channel", "Paramount Plus Apple TV channel"}
    assert by_kind[("PMTP", "native")]["url"].startswith("https://www.paramountplus.com/")
    assert by_kind[("NF", "native")]
    assert by_kind[("TEN", "native")]["url"] == "https://10.com.au/fire-country"
    assert by_kind[("AMZN", "channel")]  # title names Paramount+ Amazon Channel
    assert by_kind[("AMZN", "native")]  # Free with Ads / MX Player are Prime Video, an ordinary service
    assert web.offer_provider_name("Watch Fire Country on Paramount+ Amazon Channel") == "Paramount+ Amazon Channel"
    preferred = web.prefer_download_links(found)
    assert {l["service"] for l in preferred} == {"PMTP", "NF", "TEN", "AMZN"}  # Channel AMZN hidden; Prime Video stays
    assert web.usable_title_url("https://tv.apple.com") is False
    assert web.usable_title_url("https://app.primevideo.com/detail?gti=x") is True


def test_tmdb_homepage_is_a_home_link_when_justwatch_lists_only_channels(tmp_path, monkeypatch):
    """Paramedics (AU): JustWatch has Foxtel Now and the BINGE Amazon Channel; TMDB's homepage is 9now.com.au."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    html = """
    <div class="ott_provider"><h3>Stream</h3><ul class="providers">
      <li><a title="Watch Paramedics on Foxtel Now"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fwww.foxtel.com.au%2Fwatch%2Ftv-shows%2Fparamedics.html"></a></li>
      <li><a title="Watch Paramedics on Binge Amazon Channel"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fapp.primevideo.com%2Fdetail%3Fgti%3Damzn1.dv.gti.46b0"></a></li>
    </ul></div>
    <div class="homepage">
      <a class="social_link" title="Visit JustWatch" href="https://www.justwatch.com/au/tv-show/paramedics"></a>
    </div>
    <div class="homepage">
      <a class="social_link" title="Visit Homepage" href="https://www.9now.com.au/paramedics" target="_blank"></a>
    </div>
    """
    class FakeResp:
        text = html
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: FakeResp())
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [
        {"tag": "AMZN", "url": "", "help": "https://www.primevideo.com"},
        {"tag": "NINE", "url": "", "help": "https://www.9now.com.au"},
    ])
    found = web.tmdb_links(102348, "AU", web.service_domains())
    assert [(l["service"], l["kind"], l["url"]) for l in found] == [
        ("AMZN", "channel", "amzn1.dv.gti.46b0"),
        ("NINE", "native", "https://www.9now.com.au/paramedics"),
    ]
    assert found[1]["found_by"] == "homepage"
    # The network's home URL hides the BINGE Amazon Channel chip (Amazon refuses it without that add-on).
    assert [l["service"] for l in web.prefer_download_links(found, network="Nine Network")] == ["NINE"]
    # Another network's series: the homepage is not trusted, and the Channel is never offered either.
    assert web.prefer_download_links(found, network="Prime Video") == []
    assert web.prefer_download_links(found) == []

    # A homepage on a service JustWatch already links adds no second chip.
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [
        {"tag": "AMZN", "url": "", "help": "https://www.primevideo.com"},
        {"tag": "NINE", "url": "", "help": "https://www.9now.com.au"},
        {"tag": "FOXTEL", "url": "", "help": "https://www.foxtel.com.au"},
    ])
    FakeResp.text = html.replace("www.9now.com.au/paramedics", "www.foxtel.com.au/paramedics")
    found = web.tmdb_links(102348, "AU", web.service_domains())
    assert [l["service"] for l in found] == ["FOXTEL", "AMZN"]

    # A homepage TMDB's users typed badly is ignored, not fatal to the lookup.
    FakeResp.text = html.replace("https://www.9now.com.au/paramedics", "http://[9now")
    assert [l["service"] for l in web.tmdb_links(102348, "AU", web.service_domains())] == ["FOXTEL", "AMZN"]

    # A homepage that opens one episode is marked like any episode link.
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [{"tag": "HMAX", "url": "", "help": "https://play.hbomax.com"}])
    FakeResp.text = html.replace("https://www.9now.com.au/paramedics", "https://play.hbomax.com/video/watch/abc-1")
    homepage = web.tmdb_links(102348, "AU", web.service_domains())[-1]
    assert (homepage["service"], homepage["found_by"], homepage.get("episode")) == ("HMAX", "homepage", True)

    # Before the network check, a homepage does not stand in for the series: the episode link stays to be searched.
    episode = {"service": "NINE", "url": "https://www.9now.com.au/x/season-1/episode-1", "country": "AU", "episode": True}
    home = {"service": "NINE", "url": "https://www.9now.com.au/x", "country": "AU", "found_by": "homepage"}
    direct = {"service": "NINE", "url": "https://www.9now.com.au/x", "country": "AU"}
    assert web.without_covered_episodes([episode, home]) == [episode, home]
    assert web.without_covered_episodes([episode, direct]) == [direct]
    # A trusted homepage then replaces that service's episode link; an untrusted one leaves it.
    assert [l.get("found_by") for l in web.prefer_download_links([episode, home], network="Nine Network")] == ["homepage"]
    assert [l.get("episode") for l in web.prefer_download_links([episode, home], network="Prime Video")] == [True]


def test_an_episode_link_is_still_searched_beside_a_homepage_of_its_service(tmp_path, monkeypatch):
    """A homepage is trusted only after the network check, so it must not stop the title search."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    episode = {"service": "TEN", "url": "https://10.com.au/x/episodes/s1/e1", "country": "AU", "episode": True}
    home = {"service": "TEN", "url": "https://10.com.au/press/x", "country": "AU", "found_by": "homepage"}

    class Backend:
        def call(self, method, path, json=None, **_):
            return {"results": [{"title": "FBI True", "url": "https://10.com.au/fbi-true"}]}

    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 7, "title": "FBI True"}])
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: Backend())
    links = web.searched_in_place([episode, home], 7)
    assert [(l["service"], l["url"], l.get("found_by")) for l in links] == [
        ("TEN", "https://10.com.au/press/x", "homepage"), ("TEN", "https://10.com.au/fbi-true", "search"),
    ]


def test_country_merge_keeps_justwatch_provenance_over_a_homepage(tmp_path, monkeypatch):
    """AU contributes only TMDB's homepage; GB's JustWatch lists the same link: the merged link is JustWatch's,
    so the homepage network check cannot drop an independently listed offer."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    url = "https://www.bbc.co.uk/iplayer/episodes/x"
    au = [{"service": "iP", "url": url, "country": "AU", "kind": "native", "found_by": "homepage"}]
    gb = [{"service": "iP", "url": url, "country": "GB", "kind": "native"}]
    merged = web.merge_countries([au, gb])
    assert [(l["country"], l.get("found_by")) for l in merged] == [("AU, GB", None)]
    # JustWatch's whole row wins, not just its provenance: a Channel stays a Channel, an episode an episode.
    gb_channel = [{**gb[0], "kind": "channel", "episode": True}]
    assert [(l["kind"], l.get("episode"), l.get("found_by")) for l in web.merge_countries([au, gb_channel])] == [
        ("channel", True, None)]
    assert [l["service"] for l in web.prefer_download_links(merged, network="PBS")] == ["iP"]


def test_suggest_network_falls_back_to_the_cached_tmdb_network(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.NETWORKS_CACHE.write_text(json.dumps({"102348": {"name": "Nine Network"}}))
    assert web.series_network("102348", "Seven Network") == "Seven Network"  # Sonarr's network wins
    assert web.series_network("102348", "") == "Nine Network"
    assert web.series_network("1", "") == ""


def suggest_module(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web, "service_domains", lambda: {})
    monkeypatch.setattr(web, "searched_in_place", lambda links, tmdb_id: links)
    monkeypatch.setattr(web, "named_titles", lambda links, tmdb_id: links)
    return web


def ask_suggest(web, tmdb_id):
    from types import SimpleNamespace
    return web.suggest(SimpleNamespace(match_info={"tmdb_id": str(tmdb_id)}, query={}))


def test_suggestions_looked_up_at_once_all_stay_cached(tmp_path, monkeypatch):
    import threading
    web = suggest_module(tmp_path, monkeypatch)
    both_asking = threading.Barrier(2, timeout=5)  # each waits inside its TMDB request for the other

    def tmdb_links(tmdb_id, country, domains):
        both_asking.wait()
        return [{"service": "TEN", "url": f"https://10.com.au/{tmdb_id}", "country": country, "kind": "native"}]

    monkeypatch.setattr(web, "tmdb_links", tmdb_links)
    monkeypatch.setattr(web, "read_config", lambda: {"tmdb_countries": ["AU"]})

    async def go():
        await asyncio.gather(ask_suggest(web, 1), ask_suggest(web, 2))

    asyncio.run(go())
    assert sorted(json.loads(web.TMDB_CACHE.read_text())) == ["1", "2"]


def test_a_failed_suggestion_lookup_keeps_the_cached_entry(tmp_path, monkeypatch):
    web = suggest_module(tmp_path, monkeypatch)
    old = {"countries": ["AU"], "checked": "2020-01-01T00:00:00+00:00", "map": web.SUGGEST_MAP,
           "links": [{"service": "TEN", "url": "https://10.com.au/1", "country": "AU", "kind": "native"}]}
    web.TMDB_CACHE.write_text(json.dumps({"1": old}))
    monkeypatch.setattr(web, "read_config", lambda: {"tmdb_countries": ["AU"]})

    def tmdb_links(tmdb_id, country, domains):
        raise web.requests.ConnectionError("down")

    monkeypatch.setattr(web, "tmdb_links", tmdb_links)
    reply = asyncio.run(ask_suggest(web, 1))
    assert json.loads(reply.text)["checked"] == old["checked"]
    assert json.loads(web.TMDB_CACHE.read_text()) == {"1": old}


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


def test_the_sync_grid_restarts_at_local_midnight_every_day(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    paris = ZoneInfo("Europe/Paris")
    monkeypatch.setattr(web.sonarr_sync, "LOCAL", paris)

    def next_at(every, *when):
        monkeypatch.setitem(web.sonarr_sync.SETTINGS, "sync_every_hours", every)
        return web.next_sync(datetime(*when, tzinfo=paris)).strftime("%m-%d %H:%M")

    assert next_at(5, 2026, 10, 5, 21, 30) == "10-06 00:00"  # the last gap is short: midnight, not 01:00
    assert next_at(5, 2026, 10, 5, 20, 0) == "10-06 00:00" and next_at(5, 2026, 10, 5, 4, 59) == "10-05 05:00"
    assert next_at(23, 2026, 10, 5, 22, 0) == "10-05 23:00" and next_at(23, 2026, 10, 5, 23, 30) == "10-06 00:00"
    assert next_at(2, 2026, 10, 5, 21, 30) == "10-05 22:00" and next_at(2, 2026, 10, 5, 23, 30) == "10-06 00:00"
    assert next_at(24, 2026, 10, 5, 0, 0) == "10-06 00:00" and next_at(24, 2026, 10, 5, 23, 59) == "10-06 00:00"

    for every, slots in ((2, 12), (5, 5), (23, 2)):  # a clock change leaves no slot of the day without its sync
        monkeypatch.setitem(web.sonarr_sync.SETTINGS, "sync_every_hours", every)
        for day in ((2026, 3, 29), (2026, 10, 25), (2026, 10, 5)):
            now, end, runs = datetime(*day, tzinfo=paris), datetime(*day, tzinfo=paris) + timedelta(days=1), 0
            while (now := web.next_sync(now)) < end:
                runs += 1
            assert runs == slots - 1, (every, day)


def test_a_check_before_release_that_fails_keeps_what_it_told(tmp_path, monkeypatch):
    # Show1 told (no CDM), then Show2's check fails: the next round must not tell Show1 again
    from datetime import datetime, timezone
    web = reloaded_web(tmp_path, monkeypatch)
    now = datetime(2026, 10, 5, 18, tzinfo=timezone.utc)
    series = {1: {"service": "MAX", "title": "a", "release_time": "20:00"}, 2: {"service": "NF", "title": "b", "release_time": "20:00"}}
    config = {"auth": {"password": "x"}, "series": series, "notifications": {}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web.sonarr_sync, "LOCAL", timezone.utc)
    ep = lambda i: {"id": i, "seasonNumber": 1, "episodeNumber": 2, "airDateUtc": "2026-10-05T19:00:00Z", "hasFile": False,
                    "series": {"tvdbId": i, "title": f"Show{i}"}}
    monkeypatch.setattr(web, "calendar_episodes", lambda config, start, end: [ep(1), ep(2)])
    monkeypatch.setattr(web.sonarr_sync, "no_cdm", lambda tag, config=None: "No CDM for MAX" if tag == "MAX" else "")
    monkeypatch.setattr(web, "list_titles", lambda show: (_ for _ in ()).throw(ValueError("bad option")))
    sent = []
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda settings, level, title, message, **k: sent.append(title))
    for _ in range(2):
        with pytest.raises(ValueError):
            web.precheck(now)
    assert sent == ["Not ready for its release: Show1 S01E02"]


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
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:  # not logged in: the page itself is public too
            async with client.get("/api/session") as response:
                assert await response.json() == {"configured": True, "logged_in": False}
            html = await (await client.get("/")).text()
            assert 'id="gate"' in html
            links = STYLESHEET_LINK.findall(html)
            assert len(links) > 1
            expected = STYLESHEET_LINK.findall((STATIC / "index.html").read_text())
            assert [path for path, _ in links] == [path for path, _ in expected]
            for path, version in links:
                async with client.get(f"{path}?v={version}") as response:
                    assert response.status == 200
                    assert response.content_type == "text/css"
                    content = await response.read()
                    assert version == hashlib.sha256(content).hexdigest()[:10]

            got = {}
            for path in ("/js/core.js", "/js/setup.js", "/js/nope.js", "/js/../web.py"):
                r = await client.get(path)
                got[path] = (r.status, r.headers.get("Cache-Control"), r.headers.get("Content-Type", "").split(";")[0])
            assert re.search(r'src="/js/core\.js\?v=[0-9a-f]{10}"', html)
            return got

    got = asyncio.run(go())
    assert got["/js/core.js"] == (200, "no-cache", "text/javascript")
    assert got["/js/setup.js"][0] == 200 and got["/js/nope.js"][0] in (401, 404) and got["/js/../web.py"][0] in (401, 404)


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



def test_a_restore_refuses_what_a_save_would_refuse(tmp_path, monkeypatch):
    # an Unshackle server or a Sonarr without a name was written, then every start raised KeyError on its name
    import asyncio
    import yaml
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test
    h = {"X-Unshackle": "1"}
    before = (tmp_path / "config.yaml").read_text()
    bad = [
        {"settings": {"backends": [{"url": "http://serve2:8786"}]}},
        {"settings": {"sonarrs": [{"url": "http://sonarr2:8989"}]}},
        {"series": {1: {"service": "NF", "title": "https://nf/show", "release_day": 5}}},
    ]

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            refused = [await client.post("/api/restore", json={"password": "password1", "text": yaml.safe_dump(b)}, headers=h) for b in bad]
            return [(r.status, await r.text()) for r in refused]

    answers = asyncio.run(go())
    assert [status for status, _ in answers] == [400] * 3, answers
    assert "name" in answers[0][1].lower() and "name" in answers[1][1].lower() and "release day" in answers[2][1]
    assert (tmp_path / "config.yaml").read_text() == before  # nothing written: the app still starts


def test_a_restore_takes_a_null_number_setting_as_its_default(tmp_path, monkeypatch):
    # a hand-edited config may say history_days: null, which the app reads as the default: its backup restores
    import asyncio
    import yaml
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])
    backup = yaml.safe_dump({"settings": {"history_days": None}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            r = await client.post("/api/restore", json={"password": "password1", "text": backup}, headers={"X-Unshackle": "1"})
            return r.status, await r.text()

    status, text = asyncio.run(go())
    assert status == 200, text


def test_a_restore_reads_series_numbers_written_as_text(tmp_path, monkeypatch):
    # a hand-edited backup with '71663': its series is found by the sync, which looks series up by number
    import yaml
    web = reloaded_web(tmp_path, monkeypatch)
    data = web.backup_data(yaml.safe_dump({"series": {"71663": {"service": "TF1", "title": "t"}}}))
    assert list(data["series"]) == [71663]
    for series, said in (({"²": {}}, "Its series entry '²' is not in the format DownStream writes"),
                         ({71663: {}, "71663": {}}, "It lists the same series twice")):
        with pytest.raises(web.web.HTTPBadRequest) as refused:
            web.backup_data(yaml.safe_dump({"series": series}, allow_unicode=True))
        assert refused.value.text == said


def test_a_restore_checks_other_sonarrs_against_the_backups_own_main_one(tmp_path, monkeypatch):
    # the backup's main Sonarr replaces this install's: an other Sonarr at this install's main address is fine
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "settings": {"sonarr_url": "http://a:8989", "sonarr_api_key": "ka",
                                                         "sonarrs": [{"name": "kids", "url": "http://b:8989", "api_key": "kb", "quality_ladder": ""}]}})
    text = web.backup_text(web.read_config())
    web.write_config({**web.read_config(), "settings": {"sonarr_url": "http://b:8989", "sonarr_api_key": "kb"}})
    assert web.backup_data(text)["settings"]["sonarrs"][0]["url"] == "http://b:8989"
    with pytest.raises(web.web.HTTPBadRequest):  # its own main and other at one address: refused
        web.backup_data(text.replace("http://a:8989", "http://b:8989"))

def test_a_restore_refuses_a_number_setting_a_save_would_refuse(tmp_path, monkeypatch):
    import asyncio
    import yaml
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"},
                      "settings": {"history_keep": 50}})
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test
    h = {"X-Unshackle": "1"}
    before = (tmp_path / "config.yaml").read_text()

    async def restore(client, settings):
        text = yaml.safe_dump({"settings": settings})
        return await client.post("/api/restore", json={"password": "password1", "text": text}, headers=h)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            refused = [await restore(client, s) for s in ({"history_keep": "lots"}, {"sync_every_hours": 0}, {"history_days": 10 ** 400})]
            texts = [await r.text() for r in refused]
            unchanged = (tmp_path / "config.yaml").read_text()
            own = await (await client.post("/api/backup", json={"password": "password1"}, headers=h)).json()
            ok = await client.post("/api/restore", json={"password": "password1", "text": own["text"]}, headers=h)
            quoted = await restore(client, {"history_keep": "60", "history_days": "", "backup_every_days": False})  # hand-edited: a number in quotes, an empty default
            return [r.status for r in refused], texts, unchanged, ok.status, quoted.status

    statuses, texts, unchanged, ok, quoted = asyncio.run(go())
    assert statuses == [400] * 3 and unchanged == before and ok == 200  # nothing written, the app's own backup restored
    assert quoted == 200 and web.read_config()["settings"]["history_keep"] == 60  # stored as the number a Save would
    assert web.read_config()["settings"]["backup_every_days"] == 0  # false: off, as a Save reads it
    assert "history_keep" in texts[0] and "sync_every_hours" in texts[1] and "history_days" in texts[2]


def test_an_episode_without_its_preferred_audio_is_got_again_once_it_comes(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {
        "series": {
            111: {"service": "TF1", "title": "a", "audio_prefer": "fr", "season_pages": {2: {"url": "season-two"}}},
            222: {"service": "MAX", "title": "b"},
        },
        "notifications": {},
    }
    monkeypatch.setattr(web, "read_config", lambda: config)
    ep = lambda i, tvdb: {"id": i, "seasonNumber": 2 if tvdb == 111 else 1, "episodeNumber": i, "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"}}
    assert sync.preferred_audio(config["series"][111], config) == "fr" and sync.preferred_audio(config["series"][222], config) == ""
    sync.note_upgrade(ep(1, 111), config["series"][111], "S01E01", "fr")  # imported in English: watched
    sync.note_upgrade(ep(2, 222), config["series"][222], "S01E02", "fr")
    now = datetime.now(timezone.utc)
    later = now + timedelta(days=1)
    requested = []

    def download_request(show, config, wanted, out, backend=None):
        requested.append((show["title"], wanted))
        return {"service": show["service"], "wanted": [wanted]}

    monkeypatch.setattr(web.sonarr_sync, "download_request", download_request)
    monkeypatch.setattr(web.sonarr_sync, "tracks_on_service", lambda show, config, request, backend=None: {"audio": {"fr"} if request["service"] == "TF1" else {"en"}, "subtitles": set()})
    started, told = [], []
    monkeypatch.setattr(web, "run_sync", lambda ids, replace=False, kind="manual": started.append((ids, replace, kind)))
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda settings, level, title, *a, **k: told.append(title))
    assert web.check_upgrades(now) == [] and started == []  # checked at its download, a day ago at most: not again yet
    assert web.check_upgrades(later) == ["Show111 S02E01"] and started == [([1], True, "upgrade")]  # French on TF1: got again, in place
    assert ("season-two", "S01E01") in requested
    assert web.check_upgrades(later + timedelta(hours=1)) == []  # once a day
    sync.note_upgrade(ep(1, 111), config["series"][111], "S01E01", "")  # imported in French: off the list
    assert list(json.loads(sync.UPGRADES_FILE.read_text())) == ["2"]
    web.check_upgrades(now + timedelta(days=31))
    assert told == ["Kept without fr audio: Show222 S01E02"] and json.loads(sync.UPGRADES_FILE.read_text()) == {}  # past its days: kept, told once


def test_upgrade_auth_failure_is_recorded_without_stopping_later_checks(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web

    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {
        "series": {
            111: {"service": "FIRST", "title": "first"},
            222: {"service": "SECOND", "title": "second"},
        },
        "notifications": {},
    }
    monkeypatch.setattr(web, "read_config", lambda: config)
    now = datetime.now(timezone.utc)
    episodes = {}
    for episode_id, tvdb in ((1, 111), (2, 222)):
        episodes[episode_id] = {
            "id": episode_id,
            "seasonNumber": 1,
            "episodeNumber": episode_id,
            "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"},
        }
        sync.note_upgrade(
            episodes[episode_id],
            config["series"][tvdb],
            f"S01E0{episode_id}",
            "fr",
        )
    backends = {tag: type("Backend", (), {"name": tag.lower()})() for tag in ("FIRST", "SECOND")}
    error = sync.UnshackleError("Authentication failed")
    error.error_code = "AUTH_FAILED"
    provider_results = iter(
        (
            now + timedelta(days=1, seconds=1),
            now + timedelta(days=1, seconds=2),
            now + timedelta(days=2, seconds=1),
        )
    )

    class ProviderClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.current

    ProviderClock.current = now + timedelta(days=1)
    monkeypatch.setattr(web, "datetime", ProviderClock)
    monkeypatch.setattr(sync, "backend_for", lambda tag, current_config=None: backends[tag])
    monkeypatch.setattr(
        sync,
        "download_request",
        lambda show, current_config, wanted, out, backend=None: {
            "service": show["service"],
            "wanted": [wanted],
        },
    )

    reject_first = [True]

    def tracks(show, current_config, request, backend=None):
        ProviderClock.current = next(provider_results)
        if show["service"] == "FIRST" and reject_first[0]:
            raise error
        return {"audio": {"fr"} if show["service"] == "SECOND" else {"en"}, "subtitles": set()}

    monkeypatch.setattr(sync, "tracks_on_service", tracks)
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, replace=False, kind="manual": started.append(ids))
    authentication_writes = []
    write_atomic = sync.write_atomic

    def count_authentication_writes(path, content):
        if path == sync.AUTHENTICATION_FILE:
            authentication_writes.append(content)
        write_atomic(path, content)

    monkeypatch.setattr(sync, "write_atomic", count_authentication_writes)

    assert web.check_upgrades(now + timedelta(days=1)) == ["Show222 S01E02"]
    assert started == [[2]]
    observations = sync.read_authentication_observations()
    assert len(authentication_writes) == 1
    assert observations["first"]["FIRST"] == {
        "state": "needs_user_action",
        "observed_at": (now + timedelta(days=1, seconds=1)).isoformat(),
        "validated_at": None,
    }
    assert observations["second"]["SECOND"] == {
        "state": "validated",
        "observed_at": (now + timedelta(days=1, seconds=2)).isoformat(),
        "validated_at": (now + timedelta(days=1, seconds=2)).isoformat(),
    }
    reject_first[0] = False
    sync.note_upgrade(episodes[2], config["series"][222], "S01E02", "")

    assert web.check_upgrades(now + timedelta(days=2)) == []
    assert sync.read_authentication_observations()["first"]["FIRST"]["state"] == "validated"


def test_an_upgrade_check_that_fails_keeps_what_it_told_and_checked(tmp_path, monkeypatch):
    # A past its days is told and dropped; B's service then fails: A must not be told again at the next check
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web

    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {"series": {111: {"service": "TF1", "title": "a"}, 222: {"service": "TF1", "title": "b"}}, "notifications": {}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    for episode_id, tvdb in ((1, 111), (2, 222)):
        sync.note_upgrade({"id": episode_id, "seasonNumber": 1, "episodeNumber": episode_id,
                           "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"}}, config["series"][tvdb], f"S01E0{episode_id}", "fr")
    watched = json.loads(sync.UPGRADES_FILE.read_text())
    watched["1"]["since"] = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    sync.UPGRADES_FILE.write_text(json.dumps(watched))
    told = []
    monkeypatch.setattr(sync, "notify", lambda settings, level, title, message: told.append(title))
    monkeypatch.setattr(sync, "backend_for", lambda tag, current_config=None: type("Backend", (), {"name": "b"})())
    monkeypatch.setattr(sync, "download_request", lambda show, current_config, wanted, out, selected_backend=None: {})
    monkeypatch.setattr(sync, "tracks_on_service", lambda *a, **k: (_ for _ in ()).throw(sync.UnshackleError("Provider unavailable")))
    now = datetime.now(timezone.utc) + timedelta(days=2)
    with pytest.raises(sync.UnshackleError):
        web.check_upgrades(now)
    assert web.check_upgrades(now + timedelta(hours=1)) == []  # B checked once: not asked again within the day
    assert told == ["Kept without fr audio: Show111 S01E01"]
    assert "1" not in json.loads(sync.UPGRADES_FILE.read_text())


def test_upgrade_scan_flushes_completed_authentication_evidence_on_later_error(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web

    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = {
        "series": {
            111: {"service": "SHARED", "title": "first"},
            222: {"service": "SHARED", "title": "second"},
            333: {"service": "LATER", "title": "later"},
        },
        "notifications": {},
    }
    monkeypatch.setattr(web, "read_config", lambda: config)
    scan_started = datetime.now(timezone.utc)
    for episode_id, tvdb in ((1, 111), (2, 222), (3, 333)):
        sync.note_upgrade(
            {
                "id": episode_id,
                "seasonNumber": 1,
                "episodeNumber": episode_id,
                "series": {"tvdbId": tvdb, "title": f"Show{tvdb}"},
            },
            config["series"][tvdb],
            f"S01E0{episode_id}",
            "fr",
        )
    backend = type("Backend", (), {"name": "shared"})()
    monkeypatch.setattr(sync, "backend_for", lambda tag, current_config=None: backend)
    monkeypatch.setattr(
        sync,
        "download_request",
        lambda show, current_config, wanted, out, selected_backend=None: {"service": show["service"]},
    )
    results = iter(
        (
            scan_started + timedelta(seconds=1),
            scan_started + timedelta(seconds=2),
            scan_started + timedelta(seconds=3),
        )
    )

    class ProviderClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.current

    ProviderClock.current = scan_started
    monkeypatch.setattr(web, "datetime", ProviderClock)
    auth_error = sync.UnshackleError("Authentication failed")
    auth_error.error_code = "AUTH_FAILED"
    later_error = sync.UnshackleError("Provider unavailable")
    track_calls = 0

    def tracks(show, current_config, request, selected_backend=None):
        nonlocal track_calls
        track_calls += 1
        ProviderClock.current = next(results)
        if track_calls == 2:
            raise auth_error
        if track_calls == 3:
            raise later_error
        return {"audio": {"en"}, "subtitles": set()}

    monkeypatch.setattr(sync, "tracks_on_service", tracks)
    authentication_writes = []
    write_atomic = sync.write_atomic

    def count_authentication_writes(path, content):
        if path == sync.AUTHENTICATION_FILE:
            authentication_writes.append(content)
        write_atomic(path, content)

    monkeypatch.setattr(sync, "write_atomic", count_authentication_writes)

    with pytest.raises(sync.UnshackleError, match="Provider unavailable"):
        web.check_upgrades(scan_started + timedelta(days=1))

    observation = sync.read_authentication_observations()["shared"]["SHARED"]
    assert len(authentication_writes) == 1
    assert observation == {
        "state": "needs_user_action",
        "observed_at": (scan_started + timedelta(seconds=2)).isoformat(),
        "validated_at": (scan_started + timedelta(seconds=1)).isoformat(),
    }


def test_upgrade_scan_keeps_bookkeeping_when_authentication_evidence_write_fails(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web

    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    show = {"service": "RTLP", "title": "show"}
    config = {"series": {111: show}, "notifications": {}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    sync.note_upgrade(
        {
            "id": 1,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "series": {"tvdbId": 111, "title": "Show"},
        },
        show,
        "S01E01",
        "fr",
    )
    backend = type("Backend", (), {"name": "local"})()
    monkeypatch.setattr(sync, "backend_for", lambda *args: backend)
    monkeypatch.setattr(sync, "download_request", lambda *args: {})
    monkeypatch.setattr(sync, "tracks_on_service", lambda *args: {"audio": {"en"}, "subtitles": set()})
    monkeypatch.setattr(
        sync,
        "record_authentication_observations",
        lambda observations: (_ for _ in ()).throw(OSError("disk full")),
    )
    checked_at = datetime.now(timezone.utc) + timedelta(days=1)

    assert web.check_upgrades(checked_at) == []
    watched = sync.read_json(sync.UPGRADES_FILE, {})
    assert watched["1"]["checked"] == checked_at.isoformat()
    assert "Could not persist authentication observations: disk full" in capsys.readouterr().out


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
        {"height": 800, "width": 1920, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10"], "bitrate": 0}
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
    config["series"][1]["skip_upgrades"] = True  # left out on its page, or in Settings › Quality & Upgrades › Upgrades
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
    assert names == ["downstream-2026-10-06-0900.yaml", "downstream-2026-10-05-0900.yaml", "downstream-2026-10-04-0900.yaml"]
    for bad in ("../config.yaml", "downstream-2026-01-01-0000.yaml", "unshacklarr-2026-01-01-0000.yaml", ""):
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
        # Dustfall: JustWatch links episode 1; AUBC lists only that video unless given the show page
        "https://iview.abc.net.au/show/dustfall/series/1/video/DR2501Q001S00": "https://iview.abc.net.au/show/dustfall",
        "https://iview.abc.net.au/show/bad-company": "https://iview.abc.net.au/show/bad-company",
        # 7plus: SEVEN fetches just the ?episode-id= episode; the show is the path
        "https://7plus.com.au/9-1-1?episode-id=NINO09-001": "https://7plus.com.au/9-1-1",
        "https://7plus.com.au/highway-patrol": "https://7plus.com.au/highway-patrol",
        # Amazon's sites all reduce to the title id, so one title found on two of them is one suggestion
        "https://www.amazon.de/gp/video/detail?gti=amzn1.dv.gti.x": "amzn1.dv.gti.x",
        "https://www.amazon.com/gp/video/detail?gti=amzn1.dv.gti.x": "amzn1.dv.gti.x",
        "https://www.amazon.fr/gp/video/detail?gti=amzn1.dv.gti.x": "amzn1.dv.gti.x",
        "https://www.primevideo.com/detail?gti=amzn1.dv.gti.x": "amzn1.dv.gti.x",
    }
    for given, series in cases.items():
        assert web.series_title(given) == series, given
    de, com = ({"service": "AMZN", "url": web.series_title(f"https://www.amazon.{tld}/gp/video/detail?gti=amzn1.dv.gti.x"),
                "country": country, "kind": "native"} for tld, country in (("de", "DE"), ("com", "US")))
    assert len(web.merge_countries([[de], [com]])) == 1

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
            b = await (await client.post("/api/news/seen", json={"ids": ["fallback-service"]}, headers=h)).json()
            return a, b

    a, b = asyncio.run(go())
    assert a["seen"] == ["download-window"]  # only ids, never anything else
    assert b["seen"] == ["download-window", "fallback-service"]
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
            html = await (await client.get("/")).text()
            path, version = STYLESHEET_LINK.findall(html)[-1]
            versioned = await client.get(f"{path}?v={version}", headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
            plain = await client.get(path)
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


def test_a_hayu_episode_link_gives_way_to_the_show_found_by_its_title(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    class Response:
        text = """
        <div class="ott_provider"><h3>Stream</h3><ul class="providers">
          <li><a title="Watch The Real Housewives of London on Hayu"
              href="https://click.justwatch.com/a?r=https%3A%2F%2Fwww.hayu.com%2Fshow%2Fepisode%2F630032936136"></a></li>
        </ul></div>
        """

    class Backend:
        def call(self, method, path, json=None, **_):
            return {"results": [{"title": "The Real Housewives of London", "url": "https://www.hayu.com/show/630020136307"}]}

    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: Response())
    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 55, "title": "The Real Housewives of London"}])
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: Backend())

    links = web.tmdb_links(55, "AU", {"hayu.com": "HAYU"})
    links.append({**links[0], "url": "https://www.hayu.com/show/episode/630032936137", "country": "GB"})
    assert web.searched_in_place(links, 55) == [{
        "service": "HAYU", "url": "https://www.hayu.com/show/630020136307", "country": "AU, GB",
        "provider": "Hayu", "site": "www.hayu.com", "kind": "native", "section": "stream", "found_by": "search",
    }]


def test_a_channel_listing_routes_to_the_brands_own_service(tmp_path, monkeypatch):
    """Paramedics (AU): JustWatch has only the Binge Amazon Channel. Any brand's Channel row names its own service,
    found by the brand's site among the installed services, and its series URL is searched there by title."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    domains = {"primevideo.com": "AMZN", "tv.apple.com": "ATVP", "binge.com.au": "BINGE", "foxtel.com.au": "FOXTEL",
               "paramountplus.com": "PMTP", "max.com": "MAX", "10.com.au": "TEN"}
    assert web.service_for_brand("Binge Amazon Channel", domains) == ("BINGE", "binge.com.au")
    assert web.service_for_brand("Paramount+ Amazon Channel", domains) == ("PMTP", "paramountplus.com")
    assert web.service_for_brand("Paramount Plus Apple TV channel", domains) == ("PMTP", "paramountplus.com")
    assert web.service_for_brand("Max Amazon Channel", domains) == ("MAX", "max.com")
    assert web.service_for_brand("Foxtel Now", domains) == ("FOXTEL", "foxtel.com.au")  # brand name longer than its site
    assert web.service_for_brand("Apple TV Amazon Channel", domains) == ("ATVP", "tv.apple.com")  # Apple TV+ on Prime
    assert web.service_for_brand("Hayu Amazon Channel", domains) is None  # not installed
    # Only a site's own name counts, never a subdomain (play., video., plus.) or what is left of "Apple TV+".
    subdomains = {"plus.rtl.de": "RTLP", "video.sky.it": "SKY", "play.stan.com.au": "STAN"}
    assert web.service_for_brand("Apple TV Plus Amazon Channel", subdomains) is None
    assert web.service_for_brand("Videoland Amazon Channel", subdomains) is None
    assert web.service_for_brand("Playkids Amazon Channel", subdomains) is None
    assert web.service_for_brand("Stan Amazon Channel", subdomains) == ("STAN", "play.stan.com.au")
    assert web.service_for_brand("RTL+ Amazon Channel", subdomains) == ("RTLP", "plus.rtl.de")

    html = """
    <div class="ott_provider"><h3>Stream</h3><ul class="providers">
      <li><a title="Watch Paramedics on Binge Amazon Channel"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fapp.primevideo.com%2Fdetail%3Fgti%3Damzn1.dv.gti.46b0"></a></li>
    </ul></div>
    """
    class FakeResp:
        text = html
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: FakeResp())
    channel = web.tmdb_links(102348, "AU", {"primevideo.com": "AMZN", "binge.com.au": "BINGE"})[0]
    assert (channel["kind"], channel["brand_service"], channel["brand_site"]) == ("channel", "BINGE", "binge.com.au")

    class Backend:
        def __init__(self, results):
            self.results, self.asked = results, []

        def call(self, method, path, json=None, **_):
            self.asked.append(json)
            return {"results": self.results}

    backend = Backend([{"title": "Paramedics", "url": "https://binge.com.au/shows/paramedics"}])
    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 102348, "title": "Paramedics (AU)"}])
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: backend)
    links = web.searched_in_place([channel], 102348)
    assert (backend.asked[0]["service"], backend.asked[0]["query"]) == ("BINGE", "Paramedics")  # Sonarr's "(AU)" off
    assert links[1] == {"service": "BINGE", "url": "https://binge.com.au/shows/paramedics", "country": "AU",
                        "site": "binge.com.au", "kind": "native", "found_by": "search",
                        "via": "Binge Amazon Channel"}
    # Found on the brand's own service: the Channel chip (Amazon refuses it without that add-on) gives way.
    assert [l["service"] for l in web.prefer_download_links(links)] == ["BINGE"]

    # Another country's show of the same name is not this one.
    monkeypatch.setattr(web.sonarr_sync, "backend_for",
                        lambda tag, config=None: Backend([{"title": "Paramedics (UK)", "url": "/uk"}]))
    assert web.searched_in_place([channel], 102348) == [channel]
    # Not found by its title: the Channel row stays, still naming the brand service for a "Find it on" button.
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: Backend([]))
    assert web.searched_in_place([channel], 102348) == [channel]
    # The brand already linked directly: nothing searched.
    direct = {"service": "BINGE", "url": "https://binge.com.au/shows/x", "country": "AU", "kind": "native"}
    monkeypatch.setattr(web, "sonarr_series", lambda: pytest.fail("searched"))
    assert web.searched_in_place([channel, direct], 102348) == [channel, direct]


def test_audio_described_and_auslan_editions_are_never_filled_in(tmp_path, monkeypatch):
    """Binge's "audio-description-strife" and SBS's "code-of-silence-auslan" are other editions of the show, not it:
    never offered as its link, only searched by title or offered to find on that service."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    from urllib.parse import quote
    jw = lambda url: '<li><a title="Watch it on X" href="https://click.justwatch.com/a?r=' + quote(url, safe="") + '"></a></li>'
    edition_urls = ["https://binge.com.au/en-AU/show-detail/audio-description-strife/ArticleId:c0z81/c0z81",
                    "https://www.sbs.com.au/ondemand/tv-series/code-of-silence-auslan",
                    "https://iview.abc.net.au/show/bluey-auslan/series/1/video/CZ1702Q001S00"]
    html = '<div class="ott_provider"><h3>Stream</h3><ul>' + "".join(map(jw, edition_urls)) + "</ul></div>"

    class FakeResp:
        text = html
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: FakeResp())
    domains = {"binge.com.au": "BINGE", "sbs.com.au": "SBS", "iview.abc.net.au": "AUBC"}
    found = web.tmdb_links(1, "AU", domains)
    assert [(l["service"], l.get("edition"), l.get("episode")) for l in found] == [
        ("BINGE", True, True), ("SBS", True, True), ("AUBC", True, True)]
    # Never a chip, so never filled in; each service is offered to find the show by hand instead.
    assert web.prefer_download_links(found) == []
    assert web.brand_fallbacks(found, [], domains) == ["AUBC", "BINGE", "SBS"]
    # The same service linking the show itself covers it: no edition kept, nothing extra to find.
    main = {"service": "SBS", "url": "https://www.sbs.com.au/ondemand/tv-series/code-of-silence", "country": "AU",
            "kind": "native"}
    kept = web.without_covered_episodes([found[1], main])
    assert kept == [main] and web.brand_fallbacks(kept, kept, domains) == []
    # A service that can search finds the show itself by its title: that link is shown, as a normal suggestion.
    class Backend:
        def call(self, method, path, json=None, **_):
            return {"results": [{"title": "Strife", "url": "https://binge.com.au/en-AU/show-detail/strife/ArticleId:9/9"}]}
    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 1, "title": "Strife"}])
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: Backend())
    searched = web.searched_in_place([{**found[0], "needs_series_url": True}], 1)
    assert [(l["url"], l.get("edition"), l.get("needs_series_url"), l.get("found_by"))
            for l in web.prefer_download_links(searched)] == [
        ("https://binge.com.au/en-AU/show-detail/strife/ArticleId:9/9", None, None, "search")]
    # Words that only contain the edition's name are not it: a show called "Auslander", "padded" slugs.
    assert not web.accessible_edition("https://www.sbs.com.au/ondemand/tv-series/auslander")
    assert web.accessible_edition("https://binge.com.au/en-AU/show-detail/audio-described-x/ArticleId:1/1")
    assert web.accessible_edition("https://example.com/show/bluey_auslan.html")
    # A cache written before editions were flagged, served while TMDB is down: still never shown, still offered to find.
    old = {k: v for k, v in found[0].items() if k not in ("edition", "episode")}
    assert web.prefer_download_links([old]) == [] and web.brand_fallbacks([old], [], domains) == ["BINGE"]
    assert web.accessible_edition("https://binge.com.au/en-AU/show-detail/audio%2Ddescription-strife/ArticleId:1/1")
    # A title search that also finds the edition under the same title still picks the show itself.
    class Both:
        def call(self, method, path, json=None, **_):
            return {"results": [{"title": "Strife", "url": "https://binge.com.au/en-AU/show-detail/audio-description-strife/A:1/1"},
                                {"title": "Strife", "url": "https://binge.com.au/en-AU/show-detail/strife/A:9/9"}]}
    monkeypatch.setattr(web.sonarr_sync, "backend_for", lambda tag, config=None: Both())
    assert web.search_series_url("BINGE", "Strife") == "https://binge.com.au/en-AU/show-detail/strife/A:9/9"


def test_channels_never_show_only_their_brand(tmp_path, monkeypatch):
    """A Channel (a brand sold inside Amazon or Apple) is never offered or shown: only its brand is."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)

    html = """
    <div class="ott_provider"><h3>Stream</h3><ul class="providers">
      <li><a title="Watch Paramedics on Binge Amazon Channel"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Fapp.primevideo.com%2Fdetail%3Fgti%3Damzn1.dv.gti.46b0"></a></li>
      <li><a title="Watch Paramedics on Paramount Plus Apple TV channel"
          href="https://click.justwatch.com/a?r=https%3A%2F%2Ftv.apple.com"></a></li>
    </ul></div>
    """
    class FakeResp:
        text = html
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: FakeResp())
    # Neither host (Amazon, Apple) is installed, and Apple's row links only tv.apple.com: both brands are still kept.
    found = web.tmdb_links(102348, "AU", {"binge.com.au": "BINGE", "paramountplus.com": "PMTP"})
    assert [(l["kind"], l["provider"], l.get("brand_service")) for l in found] == [
        ("channel", "Binge Amazon Channel", "BINGE"), ("channel", "Paramount Plus Apple TV channel", "PMTP"),
    ]

    # Two Channels on one bare link stay two brands through the country merge.
    apple = [{"service": None, "url": "https://tv.apple.com", "country": "AU", "kind": "channel", "provider": p}
             for p in ("Paramount Plus Apple TV channel", "Stan Apple TV channel")]
    assert web.brand_fallbacks(web.merge_countries([apple]), [], {"paramountplus.com": "PMTP", "stan.com.au": "STAN"}) == [
        "PMTP", "STAN"]

    # Suggestions: a Channel chip never shows, home link or not.
    channel = {"service": "AMZN", "url": "amzn1.dv.gti.46b0", "country": "AU", "kind": "channel",
               "provider": "Binge Amazon Channel"}
    nine = {"service": "NINE", "url": "https://www.9now.com.au/paramedics", "country": "AU", "kind": "native"}
    assert web.prefer_download_links([channel]) == []
    assert [l["service"] for l in web.prefer_download_links([channel, nine])] == ["NINE"]
    # Its brand is offered to find on its own service, resolved against what is installed now, unless already shown.
    domains = {"binge.com.au": "BINGE", "9now.com.au": "NINE"}
    assert web.brand_fallbacks([channel, nine], [nine], domains) == ["BINGE"]
    assert web.brand_fallbacks([channel], [{**nine, "service": "BINGE"}], domains) == []
    assert web.brand_fallbacks([channel], [], {"9now.com.au": "NINE"}) == []  # brand not installed: nothing to offer

    # Schedule: a Channel-only brand shows as the brand, with its own TMDB logo or its name.
    logos = {"paramountplus": {"name": "Paramount Plus", "logo": "pp"}, "appletv": {"name": "Apple TV", "logo": "atv"}}
    ranked = web.rank_watch_providers([
        {"name": "Paramount+ Amazon Channel", "logo": "ch"},
        {"name": "Hayu Amazon Channel", "logo": "ch2"},
        {"name": "Apple TV Amazon Channel", "logo": "ch3"},
        {"name": "9Now", "logo": "nine"},
    ], logos)
    assert ranked == [
        {"name": "9Now", "logo": "nine"}, {"name": "Paramount Plus", "logo": "pp"},
        {"name": "Hayu", "logo": None}, {"name": "Apple TV", "logo": "atv"},
    ]
    assert web.rank_watch_providers([{"name": "Paramount+ Amazon Channel", "logo": "ch"}]) == [
        {"name": "Paramount+", "logo": None}]  # no TMDB logo known: the brand's name, never the Channel's logo
    assert web.rank_watch_providers([{"name": "Apple TV Amazon Channel", "logo": "ch"}, {"name": "Apple TV", "logo": "a"}],
                                    logos) == [{"name": "Apple TV", "logo": "a"}]
    assert web.provider_logos([
        {"provider_name": "Paramount Plus", "logo_path": "/pp.jpg"},
        {"provider_name": "Paramount+ Amazon Channel", "logo_path": "/ch.jpg"},
        {"provider_name": "Amazon Video", "logo_path": "/buy.jpg"},
    ]) == {"paramountplus": {"name": "Paramount Plus", "logo": web.logo_url("/pp.jpg")}}


def test_brand_logos_are_asked_once_a_week_per_country(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    asked = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"provider_name": "Paramount Plus", "logo_path": "/pp.jpg"}]}

    def get(url, params=None, **_):
        asked.append(params["watch_region"])
        return Resp()

    monkeypatch.setattr(web.requests, "get", get)
    monkeypatch.setattr(web, "tmdb_key", lambda: "k")
    assert web.brand_logos("AU") == {"paramountplus": {"name": "Paramount Plus", "logo": web.logo_url("/pp.jpg")}}
    assert web.brand_logos("AU")["paramountplus"]["name"] == "Paramount Plus" and asked == ["AU"]  # cached

    def down(*a, **k):
        raise web.requests.ConnectionError("down")

    monkeypatch.setattr(web.requests, "get", down)
    assert web.brand_logos("GB") == {}  # TMDB unreachable, nothing cached: names only


def test_a_channel_title_listed_as_prime_video_is_still_the_channel(tmp_path, monkeypatch):
    """Stick: JustWatch lists the Apple TV Amazon Channel title, and the same Amazon title's free episode as plain
    "Amazon Prime Video". It is the Channel, so it never shows as Prime Video."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    from urllib.parse import quote

    nothing = ""  # quote() keeps no character unescaped; a name, as f-strings before 3.12 cannot reuse their quote

    def page(*rows):  # a TMDB watch page: (section, provider, url)
        html = "".join(f'<div class="ott_provider"><h3>{sec}</h3><ul class="providers">'
                       f'<li><a title="Watch Stick on {name}" '
                       f'href="https://click.justwatch.com/a?r={quote(url, safe=nothing)}"></a></li></ul></div>'
                       for sec, name, url in rows)
        return type("Page", (), {"text": html})()

    domains = {"primevideo.com": "AMZN", "tv.apple.com": "ATVP"}
    stick = "https://app.primevideo.com/detail?gti=amzn1.dv.gti.b2472cf3"
    apple = "https://tv.apple.com/au/show/stick/umc.cmc.52w04"
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: page(
        ("Stream", "Apple TV", apple), ("Stream", "Apple TV Amazon Channel", stick),
        ("Free", "Amazon Prime Video", stick)))
    found = web.tmdb_links(248830, "AU", domains)
    assert [l["service"] for l in web.prefer_download_links(found)] == ["ATVP"]
    assert "AMZN" not in web.series_linked(found)  # nothing left that could hide an AMZN episode link

    # Cross, Fargo, Chicago P.D.: the same Amazon title is included with Prime (Stream) and sold as a Channel.
    cross = "https://app.primevideo.com/detail?gti=amzn1.dv.gti.cross"
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: page(
        ("Stream", "Paramount+ Amazon Channel", cross), ("Stream", "Amazon Prime Video", cross),
        ("Free", "Amazon Prime Video", cross)))
    assert [(l["service"], l["url"]) for l in web.prefer_download_links(web.tmdb_links(1, "AU", domains))] == [
        ("AMZN", "amzn1.dv.gti.cross")]

    # Dexter: Resurrection: the free episode is another Amazon title than the Channel's, still the Channel's promo.
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: page(
        ("Stream", "Paramount+ Amazon Channel", "https://app.primevideo.com/detail?gti=amzn1.dv.gti.s1"),
        ("Free", "Amazon Prime Video", "https://app.primevideo.com/detail?gti=amzn1.dv.gti.s2")))
    assert web.prefer_download_links(web.tmdb_links(2, "AU", domains)) == []

    # Judged per title: Prime's own title in Stream stays, the Channel's other title listed only in Free does not.
    monkeypatch.setattr(web, "tmdb_page", lambda *a, **k: page(
        ("Stream", "Paramount+ Amazon Channel", "https://app.primevideo.com/detail?gti=amzn1.dv.gti.s1"),
        ("Stream", "Amazon Prime Video", "https://app.primevideo.com/detail?gti=amzn1.dv.gti.own"),
        ("Free", "Amazon Prime Video", "https://app.primevideo.com/detail?gti=amzn1.dv.gti.s2")))
    assert [l["url"] for l in web.prefer_download_links(web.tmdb_links(3, "AU", domains))] == ["amzn1.dv.gti.own"]

    # Each country is judged on its own page before merging: an AU promo cannot pass for GB's subscription.
    gb = [{"service": "AMZN", "url": "amzn1.dv.gti.b2472cf3", "country": "GB", "kind": "native"}]
    merged = web.merge_countries([found, gb])
    assert [(l["service"], l["country"]) for l in web.prefer_download_links(merged)] == [("ATVP", "AU"), ("AMZN", "GB")]

    # Schedule (TMDB's API has no links): Prime Video only free beside an Amazon Channel is that Channel's promo.
    stick = [{"name": "Apple TV", "logo": "atv"}, {"name": "Apple TV Amazon Channel", "logo": "ch"},
             {"name": "Amazon Prime Video", "logo": "pv", "section": "free"},
             {"name": "Apple TV", "logo": "atv", "section": "free"}]
    assert [p["name"] for p in web.rank_watch_providers(stick)] == ["Apple TV"]
    # Prime Video as a subscription, or free with no Amazon Channel beside it, is Prime Video.
    assert [p["name"] for p in web.rank_watch_providers([
        {"name": "Amazon Prime Video"}, {"name": "Binge Amazon Channel"}])] == ["Amazon Prime Video", "Binge"]
    assert [p["name"] for p in web.rank_watch_providers([{"name": "Amazon Prime Video", "section": "free"}])] == [
        "Amazon Prime Video"]
    # Prime Video's own ad-supported tier beside a Channel (Fire Country) is Prime Video, not a promo.
    assert [p["name"] for p in web.rank_watch_providers([
        {"name": "Paramount+ Amazon Channel"}, {"name": "Amazon Prime Video with Ads", "section": "ads"}])] == [
        "Amazon Prime Video with Ads", "Paramount+"]

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"networks": [], "watch/providers": {"results": {"AU": {
                "flatrate": [{"provider_name": "Apple TV"}], "free": [{"provider_name": "Amazon Prime Video"}]}}}}

    monkeypatch.setattr(web.requests, "get", lambda *a, **k: Resp())
    au = web.tmdb_network(248830)["providers"]["AU"]
    assert [(p["name"], p["section"]) for p in au] == [("Apple TV", "flatrate"), ("Amazon Prime Video", "free")]


def test_schedule_shows_the_networks_own_catch_up_service(tmp_path, monkeypatch):
    """Paramedics (AU): TMDB lists Foxtel Now and the Binge Channel; its network, Nine, streams it on 9Now. The
    schedule shows 9Now too, as the series page does, with 9Now's own logo found by its site, not by a list."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    logos = {"9now": {"name": "9Now", "logo": "nine"}, "abciview": {"name": "ABC iview", "logo": "iv"},
             "binge": {"name": "BINGE", "logo": "binge"}}
    domains = {"9now.com.au": "NINE", "iview.abc.net.au": "AUBC", "binge.com.au": "BINGE"}
    shown = [{"name": "Foxtel Now", "logo": "fox"}, {"name": "BINGE", "logo": "binge"}]
    assert web.with_network_service(shown, "Nine Network", logos, domains) == [
        {"name": "9Now", "logo": "nine"}, *shown]
    # ABC News shares only the generic "abc" label; ABC iview matches the longer "iview": iview wins in either order.
    for first in ({"abcnews": {"name": "ABC News", "logo": "news"}}, {}):
        assert web.with_network_service([], "ABC (AU)", {**first, **logos}, domains) == [
            {"name": "ABC iview", "logo": "iv"}]
    # TVDB's name for the Australian ABC
    assert web.with_network_service([], "ABC TV", logos, domains) == [{"name": "ABC iview", "logo": "iv"}]
    # Each network under both names: Sonarr's "Seven" and TMDB's "Seven Network", Sonarr's "Network 10" and TMDB's "10".
    names = {"SEVEN": ("Seven", "Seven Network", "7plus", "7mate"), "TEN": ("Network 10", "10", "10 Play", "10play"),
             "NINE": ("Nine Network", "9", "9Now"), "AUBC": ("ABC TV", "ABC iview", "ABC Kids", "ABC (AU)"),
             "SBS": ("SBS", "SBS On Demand")}
    for tag, aliases in names.items():
        for name in aliases:
            assert tag in web.network_services(name), name
    assert web.network_services("ABC") == ()  # TMDB's name for the US network
    # A network another country tags as its own is not the Australian one of the same name.
    assert web.network_services("ABC Kids (US)") == () and web.network_services("ABC (US)") == ()
    assert web.network_services("SBS (KR)") == () and web.network_services("SBS Plus (KR)") == ()
    # Its own country's tag, or any tag on a name no other country shares, is the same network.
    for name, tag in (("Seven (AU)", "SEVEN"), ("ABC Kids (AU)", "AUBC"), ("BBC One (UK)", "iP")):
        assert tag in web.network_services(name), name
    # Without ABC iview's logo, ABC News (the bare "abc" at the front) is not taken for the catch-up service.
    assert web.with_network_service([], "ABC TV", {"abcnews": {"name": "ABC News", "logo": "news"}}, domains) == []
    # Already listed, not installed, a network with no catch-up rule, or no logo known: unchanged.
    assert web.with_network_service([{"name": "9Now", "logo": "n"}], "Nine Network", logos, domains) == [
        {"name": "9Now", "logo": "n"}]
    assert web.with_network_service(shown, "Nine Network", logos, {"binge.com.au": "BINGE"}) == shown
    assert web.with_network_service(shown, "Prime Video", logos, domains) == shown
    assert web.with_network_service(shown, "Nine Network", {}, domains) == shown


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


def test_a_diagnostic_masks_a_token_glued_to_an_address_and_long_lines_fast():
    import time
    from unshacklarr import web
    glued = web.scrubbed("token " + "A" * 30 + "/" + "B" * 10 + "name@x.io")
    assert "A" * 8 not in glued and "name" not in glued  # the address rule must not leave the start of a secret
    blob = "Q" * 200_000  # a license or a key dumped in Unshackle's output, no @ in it
    start = time.monotonic()
    assert web.scrubbed(blob) == "…"
    assert time.monotonic() - start < 1  # was minutes: the address rule tried every start inside the word
    assert web.scrubbed("see /users/alice@x.io and bob@nas.lan") == "see …@… and …@…"
    in_url = web.scrubbed("GET https://example.com/users/alice@x.io?token=secret")
    assert "secret" not in in_url and "alice" not in in_url  # an address in a URL's path leaves its query masked


def test_a_diagnostic_masks_url_queries_fast_on_a_long_run_of_urls():
    import time
    from unshacklarr import web
    urls = ",".join(f"https://h{i}.example/p" for i in range(4000))  # no query in any, no space between
    start = time.monotonic()
    assert web.scrubbed(urls) == urls
    assert time.monotonic() - start < 0.5  # was 1.6 s: each https:// scanned to the end of the run
    assert web.scrubbed("a https://h.example/p?token=x,https://g.example/q b") == "a https://h.example/p?… b"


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
            if status["s"] in ("gone", "busy"):
                error = UnshackleError("unshackle serve: Job not found" if status["s"] == "gone" else
                                       "unshackle serve is busy: its limit of requests for this key is reached")
                error.status = 404 if status["s"] == "gone" else 429
                raise error
            return {"status": status["s"]}
    monkeypatch.setattr(web.sonarr_sync, "backend_named", lambda name: Serve())
    assert "still downloading" in web.still_on_serve([5])
    status["s"] = "completed"
    assert "finished after all" in web.still_on_serve([5])
    status["s"] = None
    assert "doesn't answer" in web.still_on_serve([5])
    status["s"] = "busy"
    assert "doesn't answer" in web.still_on_serve([5])  # busy says nothing of it: only a 404 means it's gone
    status["s"] = "failed"
    assert web.still_on_serve([5]) is None  # it ended there: a new download is fine
    status["s"] = "gone"
    assert web.still_on_serve([5]) is None  # serve answered it has no such job: not running, a new download is fine
    assert web.still_on_serve([6]) is None  # nothing left unconfirmed


def test_remote_login_approvals_come_from_the_caller_owned_core_route(monkeypatch, tmp_path):
    from unshacklarr.backend import Unshackle, UnshackleError

    backend = Unshackle(tmp_path)
    backend.configure({"unshackle_mode": "remote", "unshackle_url": "http://core.invalid"})
    called = []

    def call(method, path, **kwargs):
        called.append((method, path, kwargs))
        return {"logins": [
            {"id": "one", "service": "HMAX", "approval": {"message": "Open the provider page and enter PAIR-CODE"}},
            {"id": "two", "service": "DSNP", "approval": None},
            {"id": "three", "service": "AMZN", "approval": {"message": "Approve SECOND-CODE"}},
        ]}

    monkeypatch.setattr(backend, "call", call)
    assert backend.approvals() == [
        {"service": "HMAX", "message": "Open the provider page and enter PAIR-CODE"},
        {"service": "AMZN", "message": "Approve SECOND-CODE"},
    ]
    assert called == [("GET", "/api/remote/logins", {"timeout": (2, 4)})]

    monkeypatch.setattr(backend, "call", lambda method, path, **kwargs: (_ for _ in ()).throw(UnshackleError("older core")))
    assert backend.approvals() == []


def test_remote_login_authentication_is_redacted_and_strictly_allowlisted(monkeypatch, tmp_path):
    from unshacklarr.backend import Unshackle

    backend = Unshackle(tmp_path)
    backend.configure({"unshackle_mode": "remote", "unshackle_url": "http://core.invalid"})
    monkeypatch.setattr(
        backend,
        "call",
        lambda method, path, **kwargs: {
            "logins": [
                {
                    "id": "one",
                    "service": "HMAX",
                    "authentication": {
                        "state": "fallback",
                        "method": "pairing",
                        "next_method": "cookies",
                        "failure": "authentication_rejected",
                    },
                },
                {
                    "id": "two",
                    "service": "AMZN",
                    "authentication": {"state": "waiting", "method": "pairing", "provider_text": "do not retain"},
                },
            ]
        },
    )

    assert backend.logins() == [
        {
            "id": "one",
            "service": "HMAX",
            "authentication": {
                "state": "fallback",
                "method": "pairing",
                "next_method": "cookies",
                "failure": "authentication_rejected",
            },
        }
    ]


@pytest.mark.parametrize(
    "value",
    [
        {"state": "waiting", "method": "token"},
        {"state": "provider_message", "method": "pairing"},
        {"state": "error", "method": "pairing", "failure": "provider_text"},
        {"state": "ready", "available_methods": ["pairing", "pairing"]},
        {"state": "waiting", "method": "pairing", "message": "provider supplied"},
        {"state": ["waiting"], "method": "pairing"},
        {"state": "ready", "available_methods": [["pairing"]]},
    ],
)
def test_authentication_observation_rejects_unknown_or_free_text_fields(value):
    from unshacklarr.backend import authentication_observation

    assert authentication_observation(value) is None


def test_replace_anyway_holds_for_a_retry_and_an_episode_queued_again(monkeypatch, tmp_path):
    # Picked with Replace anyway, stopped, then retried or queued again: it still replaces the library's file,
    # instead of being kept again for the same quality
    import asyncio, json
    from unshacklarr import web
    cards = [{"episodeId": 5, "batch": "20261012-070357-6b5682", "replace": True}, {"episodeId": 6, "batch": "20261012-070357-6b5682"}]
    monkeypatch.setattr(web, "cards_on_disk", lambda: cards)
    monkeypatch.setattr(web.sonarr_sync.RUNS_DIR.__class__, "exists", lambda self: True)
    assert web.retried_replace([5], "20261012-070357-6b5682", "") is True
    assert web.retried_replace([6], "20261012-070357-6b5682", "") is False
    assert web.retried_replace([5], "20261012-080000-aaaaaa", "") is False  # another job's attempt

    # a cancelled episode queued again keeps it
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    run_id = "20261012-070430-000001-433161-S02E02"
    (tmp_path / f"{run_id}.json").write_text(json.dumps({"outcome": "cancelled", "episodeId": 6, "batch": "20261012-070357-6b5682", "replace": True, "instance": "sonarr-4k"}))
    joined, started = [], []

    async def join(batch, episode_id, replace=False, sonarr=""):
        joined.append((replace, sonarr))
        return False
    monkeypatch.setattr(web, "join_job", join)
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append(kw))

    class Request:
        match_info = {"episode_id": "6"}
        async def json(self): return {"batch": "20261012-070357-6b5682", "run": run_id}
        can_read_body = True
    monkeypatch.setattr(web, "json_object", lambda request: request.json())
    asyncio.run(web.requeue(Request()))
    assert joined == [(True, "sonarr-4k")]
    assert started[0].get("replace") is True and started[0].get("sonarr") == "sonarr-4k"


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


def test_a_season_on_another_service_is_upgraded_and_refused_by_that_services_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    hevc_first = {"name": "HEVC first", "steps": [{"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080}]}
    config = {"series": {2: {"service": "X", "title": "u", "season_pages": {2: {"url": "s", "service": "Y"}}}},
              "quality_ladders": [hevc_first], "service_defaults": {"Y": {"ladder": "HEVC first"}, "X": {"options": {"--cdm": "own"}}}}
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: {2: {"id": 8, "tvdbId": 2, "title": "Split"}})
    avc = {"id": 70, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}}
    eps = [{"id": n, "seasonNumber": n, "episodeNumber": 1, "hasFile": True, "episodeFileId": 70, "episodeFile": avc} for n in (1, 2)]
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: eps)
    work = web.upgrade_candidates(config)
    assert [(w[1]["service"], w[3]["seasonNumber"]) for w in work] == [("Y", 2)]  # Y's ladder, for Y's season only
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(sync, "no_cdm", lambda svc, conf=None: f"{svc} has no CDM")
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [{**eps[i - 1], "series": {"tvdbId": 2}} for i in ids])
    assert web.cdm_refusal([1]) == ""  # X's own device
    assert web.cdm_refusal([2]) == "Y has no CDM"  # X's device is not Y's


def test_upgrades_ask_each_seasons_service_apart_even_under_one_id(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    hevc_first = {"name": "HEVC first", "steps": [{"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080}]}
    config = {"series": {2: {"service": "X", "title": "123", "ladder": "HEVC first", "season_pages": {2: {"url": "123", "service": "Y"}}}},
              "quality_ladders": [hevc_first]}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: {2: {"id": 8, "tvdbId": 2, "title": "Split"}})
    avc = {"id": 70, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}}
    eps = [{"id": n, "seasonNumber": n, "episodeNumber": 1, "hasFile": True, "episodeFileId": 70, "episodeFile": avc} for n in (1, 2)]
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: eps)
    monkeypatch.setattr(sync, "download_request", lambda show, config, wanted, out: {"service": show["service"]})
    asked = []
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder: asked.append((show["service"], request["wanted"])) or [])
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    web.scan_upgrades()
    assert sorted(asked) == [("X", ["S01E01"]), ("Y", ["S01E01"])]  # one ID on two services: two asks, each its own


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
    paged = {"286362": {**titled["286362"], "titles": titled["286362"]["titles"] + [{"key": "S03E01", "page": 9}]}}
    assert web.upgrade_number(paged, serie, show, ep(301, 3, 1)) is None  # a season page's S03E01 is not the main page's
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


def test_a_diagnostic_holds_no_host_in_the_card_the_command_the_cause_or_the_log(tmp_path, monkeypatch):
    # The card keeps the proxy's host (user and password masked), the cause and the log name the servers' addresses (#36)
    import json
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    card = {"tvdbId": 1, "series": "Show", "sxxeyy": "S01E01", "proxy": "http://***@proxy.lan:3128",
            "cause": "unshackle serve is unreachable at http://serve.lan:8786: timed out",
            "setup": {"via": "this computer", "proxy": "http://***@10.0.0.9:3128",
                      "command": "unshackle dl --proxy http://***@10.0.0.9:3128 ALL4 https://c4/show -w S01E01"}}
    (tmp_path / "r1.json").write_text(json.dumps(card))
    (tmp_path / "r1.log").write_text("Sonarr at http://sonarr.lan:8989 answered 500\nthrough nas:8786 and 10.0.0.9:3128\n"
                                       "HTTPConnectionPool(host='nas', port=8786): Max retries exceeded; HTTPConnectionPool(host='serve.lan', port=8786)\n")
    config = {"series": {1: {"service": "ALL4", "title": "https://c4/show", "options": {"--proxy": "nordvpn:fr"}}},
              "settings": {"sonarr_url": "http://sonarr.lan:8989", "unshackle_url": "http://serve.lan:8786",
                           "backends": [{"name": "nas", "url": "http://nas:8786"}], "backup_remote_url": "https://s3.backup.example.org"}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web, "public_config", lambda c: c)
    text = web.diagnostic("r1")
    for host in ("proxy.lan", "serve.lan", "sonarr.lan", "10.0.0.9", "nas:8786", "8786", "8989", "3128"):
        assert host not in text, host
    assert "unreachable at" in text and "answered 500" in text and "https://c4/show" in text and "Max retries" in text  # the rest stays
    assert '"--proxy": "nordvpn:fr"' in text  # a provider and region names no machine of the user's
    card["setup"]["proxy"] = "nordvpn:fr"
    (tmp_path / "r1.json").write_text(json.dumps(card))
    assert '"proxy": "nordvpn:fr"' in web.diagnostic("r1")



def test_a_diagnostic_masks_hosts_whatever_their_case_ipv6_and_download_proxies(tmp_path, monkeypatch):
    import json
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    card = {"tvdbId": 1, "series": "Show", "sxxeyy": "S01E01", "cause": "Failed to resolve 'nas' ([Errno 8] nodename nor servname)",
            "setup": {"via": "this computer", "proxy": "nordvpn:fr", "command": "unshackle dl --proxy-download http://dl.proxy.lan:8080 ALL4 x"}}
    (tmp_path / "r1.json").write_text(json.dumps(card))
    (tmp_path / "r1.log").write_text("Sonarr at http://SONARR.LAN:8989 answered 500\nserve at http://[fd00::1234]:8786 timed out\n"
                                     "Cannot reach sonarr.lan. Retrying, mail alice@sonarr.lan\nat http://a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6.example.org:9443/x\n")
    config = {"series": {1: {"service": "ALL4", "title": "https://c4/show", "options": {"--proxy-download": "http://dl.proxy.lan:8080"}}},
              "settings": {"sonarr_url": "http://sonarr.lan:8989", "unshackle_url": "http://[fd00::1234]:8786", "backup_passphrase": "https://[broken",
                           "backends": [{"name": "nas", "url": "http://nas:8786"},
                                        {"name": "far", "url": "https://a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6.example.org:9443"}]}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web, "public_config", lambda c: c)
    text = web.diagnostic("r1")  # a passphrase that looks like a broken address does not stop it
    assert "alice" not in text  # an e-mail address on a private domain is masked whole
    for host in ("SONARR.LAN", "sonarr.lan", "fd00::1234", "dl.proxy.lan", "'nas'", "example.org", "8786", "8989", "8080", "9443"):
        assert host not in text, host
    assert '"proxy": "nordvpn:fr"' in text and "Failed to resolve" in text  # the provider and the words stay


def test_the_downloads_list_is_the_queued_then_every_download_newest_first(tmp_path, monkeypatch):
    # docs/API.md promised the running ones before the history; a running download that started before a finished one stays below it (#60)
    from aiohttp.test_utils import make_mocked_request
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "RUNS_DIR", tmp_path)
    started = {"20261001-090000-000001-1-S01E01": "2026-10-01T09:00:00+00:00", "20261001-100000-000001-1-S01E02": "2026-10-01T10:00:00+00:00"}
    for run_id, when in started.items():
        card = {"id": run_id, "series": "Show", "tvdbId": 1, "sxxeyy": run_id[-6:], "started": when}
        if run_id.endswith("E02"):
            card |= {"outcome": "downloaded", "ended": "2026-10-01T10:05:00+00:00"}
        (tmp_path / f"{run_id}.json").write_text(json.dumps(card))
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {"20261001-090000-000001-1-S01E01"})
    queued = {"id": "waiting-9", "series": "Show", "tvdbId": 1, "sxxeyy": "S01E09", "waiting": True, "started": "2026-10-01T08:00:00+00:00"}  # older than both: still first
    monkeypatch.setitem(web.sonarr_sync.waiting, 9, queued)

    async def ask():
        return json.loads((await web.v1_downloads(make_mocked_request("GET", "/api/v1/downloads"))).text)
    assert [(d["id"], d["state"]) for d in asyncio.run(ask())] == [
        ("waiting-9", "queued"), ("20261001-100000-000001-1-S01E02", "downloaded"), ("20261001-090000-000001-1-S01E01", "running")]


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


RBT_SONARR = [{"id": 86998, "seasonNumber": 19, "episodeNumber": 7, "title": "Passed in Not Passed Out", "airDate": "2024-05-15"},
              {"id": 87018, "seasonNumber": 21, "episodeNumber": 6, "title": "Pretty Little Penny", "airDate": "2026-11-12"},
              {"id": 87019, "seasonNumber": 21, "episodeNumber": 7, "title": "Not Old and Silly", "airDate": "2026-11-19"}]


def test_two_stories_joined_by_a_slash_are_the_episode_the_first_names():
    from unshacklarr.web import first_story, match_by_title
    assert first_story("24/7") == first_story("Le tueur (1/2)") == first_story("Pretty Little Penny") == ""  # one story each
    # RBT on 9Now: its Ep 166 is Sonarr's S21E06, its second story an older episode's (S19E07, 2024)
    found = lambda name: {k: m["episodeId"] for k, m in match_by_title([{"season": 5, "number": 166, "name": name}], RBT_SONARR, []).items()}
    assert found("Ep 166 Pretty Little Penny/Passed in Not Passed Out") == {"S05E166": 87018}  # not the 2024 S19E07
    assert found("Ep 166 Passed in Not Passed Out/Pretty Little Penny") == {"S05E166": 86998}  # the first story, whichever
    assert found("Ep 3 Brand New/Pretty Little Penny/Passed in Not Passed Out") == {}  # the first names neither: no guess
    # an episode Sonarr titles with the whole of it is that one, not an older episode one of its stories names
    whole = [*RBT_SONARR, {"id": 87030, "seasonNumber": 22, "episodeNumber": 1, "title": "Pretty Little Penny/Passed in Not Passed Out", "airDate": "2027-02-04"}]
    match = match_by_title([{"season": 22, "number": 1, "name": "Pretty Little Penny/Passed in Not Passed Out"}], whole, [])
    assert {k: m["episodeId"] for k, m in match.items()} == {"S22E01": 87030}


def test_stories_joined_by_a_slash_are_found_in_any_order_and_spelling():
    from unshacklarr.web import match_by_title, stories
    assert stories("24/7") == stories("Le tueur (1/2)") == stories("Pretty Little Penny") == ()  # one story each
    assert stories("The 24/7 Diner/Ep 3 Night Shift") == ("the 24 7 diner", "night shift")  # a slash between digits joins none
    # The First 48 on Binge: Sonarr S12E13 "Mobbed/Night Shift" is the service's "Night Shift / Mobbed"; S04E07 is spelt
    # "The Run Around/Night Cap" there; S11E15 is the service's "One Shot / The Chase" the other way round
    sonarr = [{"id": 1, "seasonNumber": 12, "episodeNumber": 13, "title": "Mobbed/Night Shift", "airDate": "2012-06-28"},
              {"id": 2, "seasonNumber": 4, "episodeNumber": 7, "title": "The Run Around/Night Cap", "airDate": "2006-08-24"},
              {"id": 3, "seasonNumber": 11, "episodeNumber": 15, "title": "The Chase/One Shot", "airDate": "2011-10-20"},
              {"id": 4, "seasonNumber": 10, "episodeNumber": 23, "title": "Night Out/One Gram", "airDate": "2011-04-07"},
              {"id": 5, "seasonNumber": 12, "episodeNumber": 14, "title": "House of Pain/Into the Night", "airDate": "2012-06-28"}]
    found = lambda name, eps=sonarr: {k: m["episodeId"] for k, m in match_by_title([{"season": 3, "number": 9, "name": name}], eps, []).items()}
    assert found("Night Shift / Mobbed") == {"S03E09": 1}  # the stories the other way round
    assert found("Runaround / The Night Cap") == {"S03E09": 2}  # one story spelt a little differently
    assert found("One Shot / The Chase") == {"S03E09": 3}
    assert found("Night Shift / One Gram") == {}  # one story from each of two episodes is neither
    three = [{"id": 6, "seasonNumber": 1, "episodeNumber": 8, "title": "Hells Angels/Fishy Drivers/A Race Against Time", "airDate": "2012-01-01"},
             {"id": 7, "seasonNumber": 1, "episodeNumber": 9, "title": "Hells Angels/Fishy Drivers", "airDate": "2012-01-08"}]
    assert found("Fishy Drivers/A Race Against Time/Hells Angels", three) == {"S03E09": 6}  # three stories, in any order
    # the first story of the service's name names an older episode (RBT): it stays the one, as before, though another
    # is titled with both stories the other way round. The stories only add to what the whole titles find
    older = [*RBT_SONARR, {"id": 87030, "seasonNumber": 22, "episodeNumber": 1, "title": "Pretty Little Penny/Passed in Not Passed Out", "airDate": "2027-02-04"}]
    assert found("Ep 166 Passed in Not Passed Out/Pretty Little Penny", older) == {"S03E09": 86998}
    digits = [{"id": 8, "seasonNumber": 1, "episodeNumber": 1, "title": "Night Shift/The 24/7 Diner", "airDate": "2012-01-01"}]
    assert found("The 24/7 Diner / Night Shift", digits) == {"S03E09": 8}  # the 24/7 is one story, not two
    assert found("Night Shift/24/7", digits) == {}  # no slash here joins two stories: it is one title, and not that one


def test_the_most_exact_evidence_names_the_episode():
    from unshacklarr.web import match_by_title, same_stories, same_title, stories
    ep = lambda i, title, date=None: {"id": i, "seasonNumber": 1, "episodeNumber": i, "title": title, "airDate": date or f"2012-01-{i:02}"}
    found = lambda name, eps, tmdb=(): {k: m["episodeId"] for k, m in match_by_title([{"season": 3, "number": 9, "name": name}], eps, list(tmdb)).items()}
    # an episode titled with the whole name, exactly, is not replaced by one that joins the same stories
    assert found("The Long Night Shift / Mobbed", [ep(1, "The Long Night Shift Mobbed"), ep(2, "Mobbed / Long Night Shift")]) == {"S03E09": 1}
    # the same stories exactly outrank stories that are only alike, and those outrank a spelling with other spaces
    assert found("Now Here / Long Night Shift", [ep(1, "Long Night Shift / Nowhere"), ep(2, "Long Night Shift / Now Here")]) == {"S03E09": 2}
    assert found("Now Here / Long Night Shift", [ep(1, "Long Night Shift / Nowhere"), ep(2, "The Long Night Shift / Now Here!")]) == {"S03E09": 2}
    # each story answers one story of the other title: two alike do not share one, and the counts are the same
    assert not same_stories(("the long night shift", "long night shift", "murder at dawn"), ("murder at dawn", "the murder at dawn", "long night shift"), same_title)
    assert not same_stories(("mobbed", "night shift"), ("mobbed", "mobbed", "night shift"), same_title)
    assert same_stories(("mobbed", "night shift"), ("night shift", "mobbed"), same_title)
    # a part that names no story ("Episode 3") leaves the stories unknown: none is dropped to make two titles agree
    assert stories("Long Night Shift / Episode 3 / Mobbed") == ()
    assert found("Long Night Shift / Episode 3 / Mobbed", [ep(1, "Mobbed / Long Night Shift")]) == {}
    # a name TMDB gives exactly (to the episode of that date) outranks an episode whose own title is only alike
    alias = [{"names": ["Long Night Shift / Mobbed"], "air_date": "2012-01-02", "season": 9, "number": 9}]
    assert found("Long Night Shift / Mobbed", [ep(1, "The Long Night Shift / Mobbed"), ep(2, "Something Else")], alias) == {"S03E09": 2}
    # an episode whose very title is on the service is not also the one a reordered name finds: both would claim it, and lose it
    twice = match_by_title([{"season": 1, "number": 1, "name": "Mobbed / Night Shift"}, {"season": 1, "number": 2, "name": "Night Shift / Mobbed"}],
                           [ep(1, "Mobbed/Night Shift")], [])
    assert {k: m["episodeId"] for k, m in twice.items()} == {"S01E01": 1}
    # a slash beside one digit joins stories ("The First 48/Mobbed"); between two digits it does not ("24/7")
    assert stories("The First 48/Mobbed") == ("the first 48", "mobbed") and stories("Mobbed/48 Hours") == ("mobbed", "48 hours")
    assert found("Mobbed / The First 48", [ep(1, "The First 48/Mobbed")]) == {"S03E09": 1}
    # stories are found through the titles TMDB and TVDB give too: TVDB's for that very episode, TMDB's by its air date
    by_id = [{"episodeId": 1, "names": ["Mobbed/Night Shift"]}]
    by_date = [{"names": ["Mobbed/Night Shift"], "air_date": "2012-01-02", "season": 9, "number": 9}]
    assert found("Night Shift / Mobbed", [ep(1, "Episode 1"), ep(2, "Episode 2")], by_id) == {"S03E09": 1}
    assert found("Night Shift / Mobbed", [ep(1, "Episode 1"), ep(2, "Episode 2")], by_date) == {"S03E09": 2}
    # a part marker written with spaces is not a join: "(1 / 2)" is "(1/2)"
    assert stories("Night Shift (1 / 2) / Mobbed") == stories("Night Shift (1/2)/Mobbed") != ()
    assert found("Night Shift (1 / 2) / Mobbed", [ep(1, "Mobbed / Night Shift (1/2)")]) == {"S03E09": 1}
    # an own title that is only alike does not outrank the episode a TMDB title names exactly (iPlayer's Psych Ward): the
    # service lists both, each is its own episode
    ward = [ep(1, "On the Psych Ward"), ep(2, "Episode 2")]
    dated = [{"names": ["Back on the Psych Ward"], "air_date": "2012-01-02", "season": 9, "number": 9}]
    both = match_by_title([{"season": 1, "number": 17, "name": "On the Psych Ward"}, {"season": 1, "number": 18, "name": "Back on the Psych Ward"}], ward, dated)
    assert {k: m["episodeId"] for k, m in both.items()} == {"S01E17": 1, "S01E18": 2}
    # a title of one story is found as before: an exact title does not outrank another that holds it (a special's)
    assert found("Cap-Vert", [ep(1, "Cap-Vert"), ep(2, "Spéciale - Cap-Vert")]) == {}


def test_the_episode_titled_with_the_name_outranks_one_that_has_it_through_tmdb():
    from unshacklarr.web import match_by_title
    # The First 48 on Binge: Sonarr's S15E08 is "Killer Connection/Bloody Birthday"; TMDB gives the same name to the episode
    # it airs on 2014-05-01, which Sonarr's S15E06 "Million Dollar Question" aired on
    sonarr = [{"id": 24969, "seasonNumber": 15, "episodeNumber": 6, "title": "Million Dollar Question", "airDate": "2014-05-01"},
              {"id": 24971, "seasonNumber": 15, "episodeNumber": 8, "title": "Killer Connection/Bloody Birthday", "airDate": "2014-05-29"}]
    alias = lambda name: [{"names": [name], "air_date": "2014-05-01", "season": 13, "number": 34}]
    found = lambda name, eps, tmdb: {k: m["episodeId"] for k, m in match_by_title([{"season": 16, "number": 16, "name": name}], eps, tmdb).items()}
    assert found("Killer Connection / Bloody Birthday", sonarr, alias("Killer Connection/Bloody Birthday")) == {"S16E16": 24971}
    one_story = [sonarr[0], {**sonarr[1], "title": "Killer Connection"}]
    assert found("Killer Connection", one_story, alias("Killer Connection")) == {"S16E16": 24971}
    # a name only TMDB gives (to S15E06) is still found there
    assert found("Bloody Birthday", sonarr[:1], alias("Bloody Birthday")) == {"S16E16": 24969}


def test_a_tmdb_date_that_loses_a_title_does_not_keep_its_episode_from_another_name():
    from unshacklarr.web import match_by_title
    # TMDB dates "Killer Connection/Bloody Birthday" to the day of another episode: that one is still found by its own name
    sonarr = [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Killer Connection/Bloody Birthday", "airDate": "2020-01-01"},
              {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "title": "Night Shifts/Mobbed", "airDate": "2020-01-08"}]
    tmdb = [{"names": ["Killer Connection/Bloody Birthday"], "air_date": "2020-01-08", "season": 1, "number": 2}]
    service = [{"season": 9, "number": 1, "name": "Killer Connection / Bloody Birthday"}, {"season": 9, "number": 2, "name": "Night Shift / Mobbed"}]
    assert {k: m["episodeId"] for k, m in match_by_title(service, sonarr, tmdb).items()} == {"S09E01": 1, "S09E02": 2}


def test_a_title_tmdb_dates_to_an_episode_is_not_its_when_another_is_itself_titled_so():
    from unshacklarr.web import match_by_title
    ep = lambda id_, title, date: {"id": id_, "seasonNumber": 1, "episodeNumber": id_, "title": title, "airDate": date}
    got = lambda names, sonarr, tmdb: {k: m["episodeId"] for k, m in match_by_title(
        [{"season": 9, "number": n, "name": name} for n, name in enumerate(names, 1)], sonarr, tmdb).items()}
    dated = lambda name: [{"names": [name], "air_date": "2020-01-08", "season": 1, "number": 2}]  # to episode 2's day
    # a one-story name that is only like Sonarr's own title is still the episode TMDB names, when its own is elsewhere
    ward = [ep(1, "On the Psych Ward", "2020-01-01"), ep(2, "Episode 2", "2020-01-08")]
    assert got(["On the Psych Ward", "Back on the Psych Ward"], ward, dated("Back in the Psych Ward")) == {"S09E01": 1, "S09E02": 2}
    # TMDB dates one episode's very title to another: that other is not found by it, in any order of its stories
    shift = [ep(1, "Night Shift/Mobbed", "2020-01-01"), ep(2, "Something Else", "2020-01-08")]
    assert got(["Night Shift / Mobbed", "Mobbed / Night Shift"], shift, dated("Night Shift/Mobbed")) == {"S09E01": 1}
    # a title only TMDB gives is the episode's: it keeps it from the same stories in another order
    assert got(["Night Shift / Mobbed", "Mobbed / Night Shift"], shift[1:], dated("Night Shift/Mobbed")) == {"S09E01": 2}


def test_the_story_rules_never_replace_what_the_whole_title_finds():
    from unshacklarr.web import match_by_title, stories
    ep = lambda id_, title, date=None: {"id": id_, "seasonNumber": 1, "episodeNumber": id_, "title": title, "airDate": date}
    got = lambda names, sonarr, tmdb=(): {k: m["episodeId"] for k, m in match_by_title(
        [{"season": 9, "number": n, "name": name} for n, name in enumerate(names, 1)], sonarr, list(tmdb)).items()}
    # the whole title is like one episode's: a follow-up with the same stories in another order does not contest it
    assert got(["Night Shift / Mobbed"], [ep(1, "The Night Shift/Mobbed"), ep(2, "Mobbed/Night Shift Revisited")]) == {"S09E01": 1}
    # a slash with spaces joins stories even between two numbers; only a part marker, "(1 / 2)", joins none
    assert got(["Flight 182 / 48 Hours"], [ep(1, "Flight 182"), ep(2, "48 Hours")]) == {"S09E01": 1}
    assert stories("Flight 182 / 48 Hours") == ("flight 182", "48 hours") and stories("Night Shift (1 / 2)") == ()
    assert got(["Night Shift (1 / 2) / Mobbed"], [ep(1, "Mobbed/Night Shift (1/2)")]) == {"S09E01": 1}
    # RBT: a title TMDB dates to another day, with the same stories the other way round, does not take the name
    rbt = [ep(1, "Passed in Not Passed Out", "2024-05-01"), ep(2, "Pretty Little Penny", "2026-11-05"), ep(3, "Not Old and Silly", "2026-11-12")]
    turned = [{"names": ["Passed in Not Passed Out / Pretty Little Penny"], "air_date": "2026-11-12", "season": 21, "number": 7}]
    assert got(["Pretty Little Penny/Passed in Not Passed Out"], rbt, turned) == {"S09E01": 2}
    # a title TMDB dates to an episode still names it where the whole titles settle it, though another is titled so
    late = [ep(1, "A Late Call", "2020-01-01"), ep(2, "Night Shift", "2020-01-08")]
    names = [{"names": ["Night Shift"], "air_date": "2020-01-01", "season": 1, "number": 1}, {"episodeId": 2, "names": ["Overtime"]}]
    assert got(["The Night Shift", "Overtime"], late, names) == {"S09E01": 1, "S09E02": 2}
    # an exact title of Sonarr's own names its episode when the only rival has a title TMDB dates to it that is alike
    cold = [ep(1, "Cold Betrayal", "2014-07-10"), ep(2, "Betrayed", "2026-01-08")]
    assert got(["Cold Betrayal"], cold, [{"names": ["Betrayal"], "air_date": "2026-01-08", "season": 29, "number": 2}]) == {"S09E01": 1}
    assert got(["Cold Betrayal"], [cold[0], ep(2, "A Cold Betrayal")]) == {}  # two of Sonarr's own titles fit: neither, as before
    # a title found by its last part, after a colon, keeps its episode from the same stories the other way round
    assert got(["Documentary: Hit/Run", "Run/Hit"], [ep(1, "Hit/Run")]) == {"S09E01": 1}
    assert got(["Night Shift / True Crime: Mobbed"], [ep(1, "Mobbed"), ep(2, "True Crime Mobbed / Night Shift")]) == {"S09E01": 1}
    # the episode with the very same stories is already found: a follow-up that is only alike is not taken in its place
    again = [ep(1, "Night Shift/Mobbed"), ep(2, "Night Shift Revisited/Mobbed")]
    assert got(["Night Shift / Mobbed", "Mobbed / Night Shift"], again) == {"S09E01": 1}
    # one part of a service episode is found by its whole title: its other part adds no episode by its stories
    parts = [{"season": 9, "number": 1, "name": "Alpha Road", "part": 1}, {"season": 9, "number": 1, "name": "Bravo Lane / Charlie Hill", "part": 2}]
    two = match_by_title(parts, [ep(1, "Alpha Road"), ep(2, "Charlie Hill/Bravo Lane")], [])
    assert {k: m["episodeId"] for k, m in two.items()} == {"S09E01": 1}
    # an exact title of Sonarr's own does not take an episode another title already found
    port = [ep(1, "The Long Night Shift", "2020-01-01"), ep(2, "Episode 2", "2020-01-08")]
    names = [{"episodeId": 1, "names": ["Le Port Nord"]}, {"names": ["Long Night Shift"], "air_date": "2020-01-08", "season": 1, "number": 2}]
    assert got(["Le Port du Nord", "The Long Night Shift"], port, names) == {"S09E01": 1}


def test_many_stories_that_are_alike_are_paired_without_trying_every_order():
    import time
    from unshacklarr.web import same_stories, same_title
    alike, start = ("night watch",) * 10, time.monotonic()
    assert not same_stories(alike + ("alpha",), alike + ("zulu bravo",), same_title)
    assert time.monotonic() - start < 1  # was 3.6 s, ten times more for each story added
    # each story answers one of the other title, none two: the pairing may have to be undone to find it
    like = lambda a, b: (a, b) in {("x", "p"), ("x", "q"), ("y", "p")}
    assert same_stories(("x", "y"), ("p", "q"), like) and not same_stories(("x", "y"), ("p", "p"), lambda a, b: a == "x")


def test_tvdbs_title_for_the_very_episode_outranks_a_tmdb_date():
    from unshacklarr.web import match_by_title
    # Sonarr's title says nothing ("Episode 1"); TVDB's website names that very episode, TMDB dates the name to another
    sonarr = [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Episode 1", "airDate": "2020-01-01"},
              {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "title": "Episode 2", "airDate": "2020-01-08"}]
    tmdb = [{"episodeId": 1, "names": ["Le Port"]}, {"names": ["Le Port"], "air_date": "2020-01-08", "season": 1, "number": 2}]
    found = match_by_title([{"season": 9, "number": 1, "name": "Le Port"}], sonarr, tmdb)
    assert {k: m["episodeId"] for k, m in found.items()} == {"S09E01": 1}


def test_a_year_in_brackets_is_not_a_part():
    from unshacklarr.web import plain_title, same_title
    assert plain_title("The Ambush (2)") == "the ambush part 2"
    assert plain_title("Christmas Special (2023)") == "christmas special 2023"  # a year, not part 2023
    assert same_title(plain_title("Christmas Special (2023)"), plain_title("Christmas Special 2023"))


def test_a_spelled_out_part_number_counts_as_the_digit():
    from unshacklarr.web import last_number, same_title
    assert not same_title("the ambush part two", "the ambush part 1")
    assert same_title("the ambush part two", "the ambush part 2")
    assert not same_title("the ambush part one", "the ambush part two")
    assert last_number("the ambush part twenty") == 20
    assert last_number("twenty one") is None  # a compound number is not "1": "21" must still match it
    assert last_number("murder in the city two") == 2 and not same_title("murder in the city two", "murder in the city 1")
    assert last_number("fallen women") is None and same_title("fallen women", "fallen woman")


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


def test_the_library_guess_keeps_the_drive_of_a_windows_sonarr(tmp_path, monkeypatch):
    from unshacklarr import web
    sync = web.sonarr_sync
    (tmp_path / "tv" / "Show" / "Season 01").mkdir(parents=True)
    (tmp_path / "tv" / "Show" / "Season 01" / "file.mkv").write_bytes(b"x")
    monkeypatch.setattr(web, "LIBRARY_GUESSES", [str(tmp_path / "tv")])
    windows = "D:\\TV\\Show\\Season 01\\file.mkv"
    guess = web.library_guess(windows)
    assert guess == {"sonarr_root": "D:\\TV", "local_root": str(tmp_path / "tv")}
    assert windows.startswith(guess["sonarr_root"] + "\\")  # a prefix of the path as Sonarr reports it
    monkeypatch.setitem(sync.SETTINGS, "library_sonarr_root", guess["sonarr_root"])
    monkeypatch.setitem(sync.SETTINGS, "library_local_root", guess["local_root"])
    assert sync.library_file(windows).is_file()
    assert web.library_guess("/data/tv/Show/Season 01/file.mkv") == {"sonarr_root": "/data/tv", "local_root": str(tmp_path / "tv")}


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
    monkeypatch.setattr(web, "threading", SimpleNamespace(
        Thread=lambda target, args, daemon: SimpleNamespace(start=lambda: threads.append(args))))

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
    assert started == [([205], {"replace": True, "kind": "upgrade", "audio": "fr"})]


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
    assert [t["key"] for t in found["titles"] if t.get("page") == 2] == [f"S01E0{n}" for n in range(1, 9)]  # Apollo's own, for the page
    assert len([t for t in found["titles"] if not t.get("page")]) == 8  # Paris's
    monkeypatch.setattr(web, "keep_service_list", lambda *a: None)
    listed = web.title_matches(show, {"seriesId": 1, "series": {"title": "Has Fallen", "tvdbId": 9}})["listed"]
    assert listed == {f"S01E0{n}" for n in range(1, 9)}  # the sync's numbers are the main page's only
    alone = web.probe_series({k: v for k, v in show.items() if k != "season_pages"}, 1, "Has Fallen")
    assert 203 not in alone["available"]  # without it, S02 was looked for on Paris's page: not there
    assert web.check_season_pages({"2": {"url": " https://sbs/apollo "}, 3: {"url": "u", "season": "1"}}, "x") == \
        {2: {"url": "https://sbs/apollo"}, 3: {"url": "u"}}
    import pytest
    with pytest.raises(web.web.HTTPBadRequest):
        web.check_season_pages({2: {"url": "two words"}}, "x")
    assert web.check_season_pages({2: {"url": "u", "service": "SBS"}}, "x", {"SBS": []}) == {2: {"url": "u", "service": "SBS"}}
    with pytest.raises(web.web.HTTPBadRequest):
        web.check_season_pages({2: {"url": "u", "service": "NOPE"}}, "x", {"SBS": []})


def test_a_season_on_another_service_is_refused_without_that_services_cdm(monkeypatch):
    from unshacklarr import web
    config = {"series": {1: {"service": "IV", "title": "iv", "season_pages": {2: {"url": "sbs", "service": "SBS"}}}}}
    monkeypatch.setattr(web, "read_config", lambda: config)
    monkeypatch.setattr(web.sonarr_sync, "no_cdm", lambda svc, conf=None: "SBS has no CDM" if svc == "SBS" else "")
    ep = lambda i, season: {"id": i, "seasonNumber": season, "series": {"tvdbId": 1}}
    monkeypatch.setattr(web.sonarr_sync, "chosen_episodes", lambda ids: [ep(i, i) for i in ids])
    assert web.cdm_refusal([1]) == ""  # season 1: iview's
    assert web.cdm_refusal([2]) == "SBS has no CDM"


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
    probed = web.probe_series({"service": "DSNP", "title": "x"}, 1)
    found = probed["available"]
    assert found[102] == {"service": "S01E02", "name": "Aménagements"}  # by its number: no longer "not on Disney+"
    assert probed["titlesAgree"] is False  # the page then offers Sonarr's titles in French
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
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None, backend=None: [{"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]}])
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
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None, backend=None: asked.append(request["wanted"]) or
                        [{"title": {"season": 1, "number": int(w[-2:])}, "video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]} for w in request["wanted"]])
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    web.scan_upgrades()
    assert asked == [["S01E02"]]  # S01E01 is answered by its download; S01E02, an old file, is asked
    kept = web.read_json(web.upgrades_seen_file(), {})["11"]
    assert kept["file"] == 70 and "download" not in kept  # now the file's own answer, gone with a new file as any other

    # an episode the service leaves out of its answer is kept as such, not asked at every check
    files.append({"id": 72, "mediaInfo": {"resolution": "1920x1080", "videoCodec": "h264"}, "dateAdded": "2020-01-01T00:00:00Z"})
    eps.append({"id": 13, "seasonNumber": 1, "episodeNumber": 3, "hasFile": True, "episodeFileId": 72})
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None, backend=None: asked.append(request["wanted"]) or [])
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

    def calendar(config, start, end, timeout=None):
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


def test_rewriting_serve_or_remote_cdm_keeps_the_comments_that_follow_it(tmp_path):
    # the blank line and the note after a section belong to the next key: only the section itself is regenerated (#33)
    from unshacklarr import cdm
    import yaml
    text = "serve:\n  api_secret: abc\n\n# note\ndl:\n  sub_format: srt\n"
    new = cdm.allow_proxies(text, "abc", ["l3"], [])
    assert new.endswith("\n\n# note\ndl:\n  sub_format: srt\n") and yaml.safe_load(new)["serve"]["users"]["abc"]["server_proxy"] is True
    conf = tmp_path / "unshackle.yaml"
    conf.write_text("remote_cdm:\n  - name: FAR\n    secret: s\n\n# note\ndl:\n  sub_format: srt\n")
    cdm.remote_save(conf, {"name": "wv_api", "type": "widevine", "host": "https://cdm.example/", "secret": "k", "device_name": "l1"}, None)
    assert conf.read_text().endswith("\n\n# note\ndl:\n  sub_format: srt\n")
    assert [e["name"] for e in cdm.read(conf)["remote_cdm"]] == ["FAR", "wv_api"]
    # a section at the end of the file, with and without a trailing blank line: rewritten as before
    assert cdm.allow_proxies("dl:\n  a: 1\nserve:\n  api_secret: abc\n", "abc", [], []).startswith("dl:\n  a: 1\nserve:\n  api_secret: abc\n  users:")
    conf.write_text("dl:\n  a: 1\nremote_cdm:\n  - name: FAR\n    secret: s\n\n")
    cdm.remote_delete(conf, "FAR")
    assert conf.read_text() == "dl:\n  a: 1\nremote_cdm: []\n\n"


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


@pytest.mark.parametrize("action, body", [
    ("choose", {"service": "NF", "device": "my_l3"}),
    ("delete", {"name": "my_l3", "kind": "Widevine"}),
    ("route", {"service": "NF", "widevine": "my_l3"}),
])
@responses.activate
def test_a_cdm_action_makes_the_next_download_read_unshackles_config_again(tmp_path, monkeypatch, action, body):
    # sync.no_cdm reads serve's config kept for 10 minutes: picking a device must not leave "No CDM" standing for that long
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    (tmp_path / "WVDs").mkdir()
    (tmp_path / "PRDs").mkdir()
    (tmp_path / "WVDs" / "my_l3.wvd").write_bytes(b"WVD\x02\x02\x01" + b"k" * 40)
    (tmp_path / "unshackle.yaml").write_text("cdm:\n  default: other\n" if action == "delete" else "")
    monkeypatch.setattr(web, "cdm_paths", lambda: (tmp_path / "unshackle.yaml", tmp_path / "WVDs", tmp_path / "PRDs"))
    web.UNSHACKLE.configure({"unshackle_url": "http://backend:8786", "unshackle_api_key": "test-api-secret"})
    config = responses.get("http://backend:8786/api/config", json={"config": {"cdm": {}}})
    assert web.UNSHACKLE.cdm_config() == {} and web.UNSHACKLE.cdm_config() == {}
    assert config.call_count == 1  # kept

    cdm_routes_payload = web.cdm_routes_payload

    def read_config():
        assert web.UNSHACKLE.cdm_config() == {}
        assert config.call_count == 2
        return {}

    def read_routes(state, *, include_map):
        read_config()
        return cdm_routes_payload(state, include_map=include_map)

    monkeypatch.setattr(web, "cdm_state", read_config)
    monkeypatch.setattr(web, "cdm_routes_payload", read_routes)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)
            return (await client.post(f"/api/cdm/{action}", json=body, headers=page)).status

    assert asyncio.run(go()) == 200
    web.UNSHACKLE.cdm_config()
    assert config.call_count == 2  # asked again


def test_sonarr_reads_wait_as_long_as_a_busy_sonarr_answers(tmp_path, monkeypatch):
    """Sonarr importing a batch of downloads took 43 s to list its series; the page gave up at 30 s and said
    Sonarr was unreachable. The series list and the calendar wait as long as every other Sonarr read."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    waited = []

    class Answer:
        status_code, content = 200, b"[]"

        def raise_for_status(self):
            pass

        def json(self):
            return []

    def get(url, timeout=None, **_):
        waited.append(timeout)
        return Answer()
    monkeypatch.setattr(web.requests, "get", get)
    monkeypatch.setattr(web.sonarr_sync.requests, "get", get)
    web.sonarr_series()
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    web.calendar_episodes({"series": {}}, now, now)
    web.sonarr_sync.sonarr_get("series")
    assert waited == [web.sonarr_sync.SONARR_READ_TIMEOUT] * 3 and web.sonarr_sync.SONARR_READ_TIMEOUT >= 60
    # The release check, every 30 s for a burst a minute long, does not wait two minutes on it.
    waited.clear()
    monkeypatch.setattr(web, "read_config", lambda: {"series": {1: {"service": "NINE", "release_time": "06:00"}}})
    assert web.due_in(now, None) == []
    assert waited == [web.RELEASE_CHECK_TIMEOUT] and web.RELEASE_CHECK_TIMEOUT < 60


def test_a_service_linking_several_titles_names_each(tmp_path, monkeypatch):
    """Kath & Kim: TMDB links two Netflix titles, the series and its 20th Anniversary Specials. Each is named from
    the service; the one with the series' own title comes first, the other is marked as another title."""
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    names = {"https://www.netflix.com/title/81014647": "Kath and Kim",
             "https://www.netflix.com/title/81663074": "Kath & Kim: 20th Anniversary Specials"}
    asked = []

    def list_titles(show):
        asked.append(show["title"])
        return [{"type": "episode", "series_title": names[show["title"]]}]
    monkeypatch.setattr(web, "list_titles", list_titles)
    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 7, "title": "Kath & Kim"}])
    link = lambda url, service="NF": {"service": service, "url": url, "country": "AU", "kind": "native"}
    specials, series = link("https://www.netflix.com/title/81663074"), link("https://www.netflix.com/title/81014647")
    iview = link("https://iview.abc.net.au/show/kath-and-kim", "AUBC")
    # Listed specials first: the series' own title comes first and the specials right after it, both named.
    assert web.named_titles([specials, iview, series], 7) == [
        {**series, "name": "Kath and Kim"},
        {**specials, "name": "Kath & Kim: 20th Anniversary Specials", "other_title": True}, iview]
    assert "AUBC" not in str(asked)  # one link on its service: nothing asked
    # A TMDB homepage link (shown only for the network's own service) is not one of the service's titles to name.
    asked.clear()
    assert web.named_titles([series, {**specials, "found_by": "homepage"}], 7) == [series, {**specials, "found_by": "homepage"}]
    assert asked == []
    # No title matches Sonarr's: named, nothing marked, order kept.
    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 7, "title": "Something Else"}])
    assert [l.get("other_title") for l in web.named_titles([specials, series], 7)] == [None, None]
    # A special the service lists as a film is named by the film's own name.
    names["https://www.netflix.com/title/81663074"] = None
    monkeypatch.setattr(web, "sonarr_series", lambda: [{"tmdbId": 7, "title": "Kath & Kim"}])
    monkeypatch.setattr(web, "list_titles", lambda show: [{"type": "movie", "name": "Kath & Kim: Specials"}]
                        if show["title"].endswith("81663074") else list_titles(show))
    assert [(l.get("name"), l.get("other_title")) for l in web.named_titles([specials, series], 7)] == [
        ("Kath and Kim", None), ("Kath & Kim: Specials", True)]
    # The service can't be asked: as it was, marked to be asked again soon rather than kept a week.
    def refused(show):
        raise web.UnshackleError("no credentials")
    monkeypatch.setattr(web, "list_titles", refused)
    assert web.named_titles([specials, series, iview], 7) == [
        {**specials, "naming_retry": True}, {**series, "naming_retry": True}, iview]
    # An answer without a list of titles fails the same way, not the whole suggestion.
    monkeypatch.setattr(web, "list_titles", lambda show: None)
    assert web.named_titles([specials, series], 7) == [
        {**specials, "naming_retry": True}, {**series, "naming_retry": True}]
    assert web.title_key("Kath & Kim") == web.title_key("Kath and Kim")


def test_two_logouts_at_once_both_stay_logged_out(tmp_path, monkeypatch):
    # each reads the list of closed sessions, then writes it back with its own: one must not drop the other's
    import threading
    web = reloaded_web(tmp_path, monkeypatch)
    auth = {"secret": "s1"}
    first, second = web.session_value(auth), web.session_value(auth)
    both_read = threading.Barrier(2, timeout=0.5)
    real_read = web.read_json

    def read_then_wait(path, empty, strict=False, **kwargs):
        value = real_read(path, empty, strict=strict, **kwargs)
        if path == web.LOGGED_OUT_FILE:
            try:
                both_read.wait()  # the two reads before either write, if nothing keeps them apart
            except threading.BrokenBarrierError:
                pass
        return value
    monkeypatch.setattr(web, "read_json", read_then_wait)
    threads = [threading.Thread(target=web.forget_session, args=(v,)) for v in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    closed = real_read(web.LOGGED_OUT_FILE, {})
    assert {first.rpartition(".")[2], second.rpartition(".")[2]} <= set(closed)


def test_a_sonarr_removed_from_settings_drops_its_series_settings_instead_of_refusing_the_save(monkeypatch):
    # Renamed or removed in Settings › Connections › Sonarr: the series' own settings for it went with it, never a Save refused
    # until config.yaml was edited by hand
    import pytest
    from aiohttp import web as aioweb
    from unshacklarr import web
    monkeypatch.setattr(web.sonarr_sync, "SONARRS", {"sonarr-4k": {}})
    body = {"settings": {"sonarrs": [{"name": "sonarr-4k"}]}}
    kept = web.check_series_sonarrs({"sonarr-4k": {"off": True}, "sonarr-2": {"off": True}}, body, [], "Show")
    assert kept == {"sonarr-4k": {"off": True}}
    with pytest.raises(aioweb.HTTPBadRequest) as refused:
        web.check_series_sonarrs({"sonarr-4k": "off"}, body, [], "Show")
    assert refused.value.text == "Show: the settings for Sonarr sonarr-4k must be an object"


def test_renaming_a_sonarr_in_the_page_keeps_each_series_settings_for_it(tmp_path):
    # The server drops a name no longer in Settings: a rename must carry the series' own settings (off) across first,
    # or that Sonarr starts downloading the series switched off for it; a removal takes them away
    import json
    import re
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    src = (Path(__file__).parents[1] / "unshacklarr" / "static" / "js" / "quality.js").read_text()
    code = re.search(r"^function moveSonarrRefs\(.*?^\}$", src, re.M | re.S).group(0)
    harness = code + """
const S = { config: { series: { 1: { sonarrs: { "sonarr-2": { off: true } } }, 2: { sonarrs: { "sonarr-4k": { off: true } } }, 3: {},
  4: { sonarrs: { "sonarr-u": { off: true }, "sonarr-9": { off: true } } } } },  // 4: a removed Sonarr's leftovers
  sonarrsOf: { 1: [{ name: "sonarr-2", id: 7 }, { name: "sonarr-4k", id: 8 }], 2: [{ name: "sonarr-4k", id: 9 }] } };
let name = "sonarr-2";
for (const typed of ["sonarr-", "sonarr-u", "sonarr-uhd"]) { moveSonarrRefs(name, typed); name = typed; }
const renamed = JSON.parse(JSON.stringify(S.config.series));
moveSonarrRefs("sonarr-4k", "");
moveSonarrRefs("", "sonarr-9");  // added under a leftover's name
console.log(JSON.stringify([renamed, S.config.series, S.sonarrsOf]));
"""
    done = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    renamed, after, libraries = json.loads(done.stdout)
    assert renamed["1"] == {"sonarrs": {"sonarr-uhd": {"off": True}}}  # each keystroke's name, the last one kept
    assert renamed["2"] == {"sonarrs": {"sonarr-4k": {"off": True}}} and renamed["3"] == {}
    assert renamed["4"] == {"sonarrs": {"sonarr-9": {"off": True}}}  # passing over a leftover's name never takes it
    assert after["2"] == {"sonarrs": {}}  # removed
    assert after["4"] == {"sonarrs": {}}  # a new Sonarr starts clean
    # the libraries read at load follow too, so the series page finds its switches under the new name
    assert libraries == {"1": [{"name": "sonarr-uhd", "id": 7}], "2": []}


def test_a_renamed_sonarr_keeps_the_proxy_passwords_its_series_set_for_it(tmp_path, monkeypatch):
    # The page moves a series' settings to the new name; its masked proxy password is found by the Sonarr's address,
    # the way check_sonarrs keeps its API key, not asked for again on every series
    import copy
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    config = web.read_config()
    web.write_config({**config, "settings": {**config["settings"], "sonarrs": [{"name": "sonarr-2", "url": "http://s2:8989"}]},
                      "series": {1: {"service": "X", "title": "t", "sonarrs": {"sonarr-2": {"options": {"--proxy": "http://u:pw789@p:2"}}}}}})
    back = copy.deepcopy(web.public_config(web.read_config()))
    back["settings"]["sonarrs"][0]["name"] = "sonarr-uhd"
    back["series"][1]["sonarrs"] = {"sonarr-uhd": back["series"][1]["sonarrs"].pop("sonarr-2")}
    web.real_config(back, web.read_config())
    assert back["series"][1]["sonarrs"]["sonarr-uhd"]["options"]["--proxy"] == "http://u:pw789@p:2"

    # sonarr-a removed in the same edit as sonarr-b took its name, or its address: never sonarr-a's password put back
    import pytest
    two = {**config, "settings": {**config["settings"], "sonarrs": [{"name": "sonarr-a", "url": "http://a:8989"},
                                                                    {"name": "sonarr-b", "url": "http://b:8989"}]},
           "series": {1: {"service": "X", "title": "t", "sonarrs": {"sonarr-a": {"options": {"--proxy": "http://u:pwA@p:2"}},
                                                                    "sonarr-b": {"options": {"--proxy": "http://u:pwB@p:2"}}}}}}
    for change in ({"name": "sonarr-a"}, {"url": "http://a:8989"}):
        web.write_config(two)
        back = copy.deepcopy(web.public_config(web.read_config()))
        moved = {**back["settings"]["sonarrs"][1], **change}
        back["settings"]["sonarrs"] = [moved]
        back["series"][1]["sonarrs"] = {moved["name"]: back["series"][1]["sonarrs"]["sonarr-b"]}
        with pytest.raises(web.web.HTTPBadRequest) as asked:  # ambiguous: asked again
            web.real_config(back, web.read_config())
        assert asked.value.text.startswith("Type the proxy's credentials"), change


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


def test_languages_lists_files_without_an_accepted_or_the_preferred_audio(tmp_path, monkeypatch):
    # Sonarr 5 reads each file's tracks: the library is checked without opening a file
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    (tmp_path / "config.yaml").write_text("settings: {audio_accept: 'fr,en', audio_prefer: fr}\nseries:\n  1: {service: X, title: a}\n")
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: {1: {"id": 7, "tvdbId": 1, "title": "Show"}})
    eps = [{"id": 11, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 101},
           {"id": 12, "seasonNumber": 1, "episodeNumber": 2, "hasFile": True, "episodeFileId": 102},
           {"id": 13, "seasonNumber": 1, "episodeNumber": 3, "hasFile": True, "episodeFileId": 103},
           {"id": 14, "seasonNumber": 1, "episodeNumber": 4, "hasFile": True, "episodeFileId": 104}]
    track = lambda *langs: {"audioStreams": [{"language": l} for l in langs], "subtitleStreams": [{"language": "fre", "forced": True}]}
    files = [{"id": 101, "relativePath": "S1/a.mkv", "mediaInfo": track("fre", "eng")},  # fine
             {"id": 102, "relativePath": "S1/b.mkv", "mediaInfo": track("eng")},  # English only: not the preferred French
             {"id": 103, "relativePath": "S1/c.mkv", "mediaInfo": track("ger")},  # none accepted
             {"id": 104, "relativePath": "S1/d.mkv", "mediaInfo": track("und")}]  # untagged: says nothing
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: files if path == "episodefile" else eps)
    web.scan_languages()
    found = {i["episodeId"]: i for i in web.read_json(web.LANGUAGES_FILE, {})["items"]}
    assert set(found) == {12, 13}
    assert found[12]["lacks"] == "preferred" and found[12]["want"] == "fr" and found[12]["audio"] == ["en"] and found[12]["forced"] == ["fr"]
    assert found[13]["lacks"] == "accepted" and found[13]["audio"] == ["de"]
    # a double episode: one file, two episodes of Sonarr's, each listed
    eps.append({"id": 15, "seasonNumber": 1, "episodeNumber": 5, "hasFile": True, "episodeFileId": 102})
    web.scan_languages()
    assert {i["episodeId"] for i in web.read_json(web.LANGUAGES_FILE, {})["items"]} == {12, 13, 15}


def test_languages_judges_a_season_on_another_service_by_that_services_audio(tmp_path, monkeypatch):
    # Season 2 has a page of its own on Y, whose downloads are English: its English files are right, not missing French
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync = web.sonarr_sync
    (tmp_path / "config.yaml").write_text(
        "service_defaults: {X: {options: {--a-lang: fr}}, Y: {options: {--a-lang: en}}}\n"
        "series:\n  1: {service: X, title: a, season_pages: {2: {url: 'https://y/season-two', service: Y}}}\n")
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: {1: {"id": 7, "tvdbId": 1, "title": "Show"}})
    eps = [{"id": 11, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFileId": 101},
           {"id": 12, "seasonNumber": 1, "episodeNumber": 2, "hasFile": True, "episodeFileId": 102},
           {"id": 21, "seasonNumber": 2, "episodeNumber": 1, "hasFile": True, "episodeFileId": 201},
           {"id": 22, "seasonNumber": 2, "episodeNumber": 2, "hasFile": True, "episodeFileId": 202}]
    track = lambda *langs: {"audioStreams": [{"language": l} for l in langs]}
    files = [{"id": 101, "relativePath": "S1/a.mkv", "mediaInfo": track("fre")},  # season 1, X: French, right
             {"id": 102, "relativePath": "S1/b.mkv", "mediaInfo": track("eng")},  # season 1, X: lacks its French
             {"id": 201, "relativePath": "S2/a.mkv", "mediaInfo": track("eng")},  # season 2, Y: English, right
             {"id": 202, "relativePath": "S2/b.mkv", "mediaInfo": track("ger")}]  # season 2, Y: lacks its English
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: files if path == "episodefile" else eps)
    web.scan_languages()
    found = {i["episodeId"]: i for i in web.read_json(web.LANGUAGES_FILE, {})["items"]}
    assert set(found) == {12, 22}
    assert found[12]["lacks"] == "accepted" and found[12]["want"] == "fr"
    assert found[22]["lacks"] == "accepted" and found[22]["want"] == "en"


def test_a_series_titles_are_asked_of_sonarr_in_your_language(monkeypatch):
    # Sonarr 5: the series' metadata language set to the one where you watch (French for France); Sonarr refreshes it
    from unshacklarr import web
    sync = web.sonarr_sync
    monkeypatch.setitem(sync.SETTINGS, "country", "FR")
    assert web.metadata_language() == "French"
    serie = {"id": 974, "tvdbId": 447183, "title": "Shifting Gears", "language": {"id": 1, "name": "English"}}
    assert web.series_entry({**serie, "images": [], "originalLanguage": {"id": 2, "name": "French"}})["originalLanguage"] == "French"
    assert web.series_entry({**serie, "images": []})["language"] == "English"
    monkeypatch.setattr(sync, "sonarr_series", lambda wanted: {447183: serie})
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: [{"id": 1, "name": "English"}, {"id": 2, "name": "French"}] if path == "language" else dict(serie))
    put = []

    class Answer:
        def raise_for_status(self): pass
    monkeypatch.setattr(web.requests, "put", lambda url, json=None, **k: put.append((url, json)) or Answer())
    web.set_series_language(447183, "French")
    assert put[0][0].endswith("/api/v5/series/974") and put[0][1]["language"] == {"id": 2, "name": "French"}
    assert serie["language"]["name"] == "French"  # the library kept here says so too


def test_one_series_is_asked_again_with_its_new_title(monkeypatch):
    # After its titles were asked in French, the page asks the series again: its title in French too
    import asyncio, json
    from unshacklarr import web
    sync = web.sonarr_sync
    fresh = {"id": 974, "tvdbId": 447183, "title": "Famille en Réparation", "images": [], "language": {"id": 2, "name": "French"}}
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **p: fresh if path == "series/974" else {})
    monkeypatch.setitem(sync._series_by_tvdb, "", (0.0, {447183: {"id": 974, "tvdbId": 447183, "title": "Shifting Gears"}}))

    class Request:
        match_info = {"series_id": "974"}
    shown = json.loads(asyncio.run(web.series_fresh(Request())).body)
    assert shown["title"] == "Famille en Réparation" and shown["language"] == "French"
    assert sync._series_by_tvdb[""][1][447183]["title"] == "Famille en Réparation"  # the sync's labels follow


def test_a_ladder_picks_the_video_over_the_bitrate_options(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    sync = importlib.reload(unshacklarr.sync)
    ladder = {"name": "L", "steps": [{"codec": "HEVC", "range": "DV", "min": 2160, "max": 0},
                                     {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080, "max_kbps": 6000}]}
    config = {"quality_ladders": [ladder], "settings": {}}
    show = {"service": "ATV", "title": "t", "ladder": "L"}
    tracks = [{"height": 1080, "codec": "HEVC", "range": "SDR", "bitrate": b} for b in (5100, 5900, 9000)]
    monkeypatch.setattr(sync, "list_tracks", lambda show, config, request, ladder=None, backend=None: [{"video": tracks}])
    request = {"service": "ATV", "title_id": "t", "wanted": ["S01E01"], "quality": [1080], "vbitrate_range": "5000-5200"}
    assert sync.apply_ladder(show, config, request) == 2  # no 4K: the 1080p step, 9000 kbps over its cap
    assert request["vbitrate_range"] == "0-6000" and request["quality"] == [1080]
    tracks.append({"height": 2160, "codec": "HEVC", "range": "DV", "bitrate": 16000})
    request = {"service": "ATV", "title_id": "t", "wanted": ["S01E01"], "vbitrate_range": "5000-5200"}
    assert sync.apply_ladder(show, config, request) == 1 and "vbitrate_range" not in request  # 4K: the options' cap would keep it out
    assert sync.step_label(ladder["steps"][1]) == "1080p HEVC SDR up to 6000 kbps"


def test_orig_is_taken_in_the_accepted_audio_only():
    from unshacklarr import web
    assert web.check_audio_accept("orig, fr", "x") == "orig, fr"
    assert _raises(lambda: web.check_audio_accept("orig", "x", "subtitles"))
    assert _raises(lambda: web.check_audio_accept("all", "x"))


def test_the_api_takes_the_services_own_numbering_and_decides_the_audio_upgrade(tmp_path, monkeypatch):
    # Disney-Watch sends Disney+'s S04E05 ("Te défendre"), Bleach's S17E45 in Sonarr; Sonarr's own S04E05 is another
    # episode. "numbering": "service" finds S17E45 by the series' last listing; "audio": "fr" lets DownStream decide:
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
           84659: {"id": 84659, "seasonNumber": 17, "episodeNumber": 45, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "jpn"}]}}},
           84660: {"id": 84660, "seasonNumber": 17, "episodeNumber": 46, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "jpn"}, {"language": "fre"}]}}},
           84661: {"id": 84661, "seasonNumber": 17, "episodeNumber": 47, "hasFile": False}}
    show["episode_map"] = {"S17E46": "S04E06", "S17E47": "S04E07"}
    web.write_config({**web.read_config(), "series": {74796: show}})
    listing = json.loads(web.SERVICE_LISTS.read_text())
    listing["74796"]["numbering"] = web.listing_numbering(show)  # the listing is of the numbering the series has now
    web.write_atomic(web.SERVICE_LISTS, json.dumps(listing))

    def sonarr_get(path, **p):
        if path == "series":
            return [{"id": 9}]
        if "episodeIds" in p:  # Sonarr 5 attaches the file only when asked by its v5 name
            filed = p.get("includeSubresources") == "episodeFile"
            return [eps[i] if filed else {k: v for k, v in eps[i].items() if k != "episodeFile"} for i in p["episodeIds"]]
        return list(eps.values())
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", sonarr_get)
    started, added = [], []
    monkeypatch.setattr(web, "run_sync", lambda ids, **k: started.append((ids, k.get("replace", False), k.get("kind"))))
    monkeypatch.setattr(web, "add_audio_soon", lambda ids, lang, *, batch: added.extend((i, lang) for i in ids))
    found, missing = web.sonarr_codes_of_service(74796, ["S04E05", "S04E06", "S04E07", "S09E09"])
    assert found == {"S04E05": "S17E45", "S04E06": "S17E46", "S04E07": "S17E47"} and missing == ["S09E09"]
    # its numbering changed since that listing: the listing's S04E05 = S17E45 no longer holds, only the numbering does
    web.write_config({**web.read_config(), "series": {74796: {**show, "episode_map": {**show["episode_map"], "S04E05": "S04E05"}}}})
    found_after, _ = web.sonarr_codes_of_service(74796, ["S04E05"])
    assert found_after == {"S04E05": "S04E05"}
    web.write_config({**web.read_config(), "series": {74796: show}})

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
    legacy = {"20261018-194616-f77846": [{"episodes": [3, 4], "paused": True, "kind": "manual"}]}
    sync.QUEUE_FILE.write_text(json.dumps(legacy))
    sync.save_queue()
    assert json.loads(sync.QUEUE_FILE.read_text()) == legacy
    record, = sync.job_store().load()
    assert [child.request.sonarr_episode_id for child in record.children] == [3, 4]
    assert record.state == "paused"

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
    assert json.loads(sync.QUEUE_FILE.read_text()) == {"20261021-121217-33d6d0": entry}
    assert web.resume_queue() == 2 and asked == [[3, 4], [3, 4]]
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
    body = {**loaded, "series": {"1": {"service": "A", "title": "x", "episode_offset": 2}, "2": {"service": "B", "title": "y"}},
            "changed": ["series:1"], "base": {"series:1": versions["series:1"]}}
    web.merge_page_changes(body, now)
    assert body["settings"]["sonarrs"] == [], "the other tab's settings stay"
    assert body["series"]["2"]["title"] == "z", "the other tab's series stays"
    assert body["series"]["1"] == {"service": "A", "title": "x", "episode_offset": 2, "release_time": "21:00"}, "merged key by key"
    # moved to another source on this page: the time learnt for the old one is not its
    for moved in ({"service": "A", "title": "x2"}, {"service": "C", "title": "x"}):
        body = {**loaded, "series": {"1": moved, "2": {"service": "B", "title": "y"}},
                "changed": ["series:1"], "base": {"series:1": versions["series:1"]}}
        web.merge_page_changes(body, now)
        assert body["series"]["1"] == moved, moved
    # another tab moved it and set its time; this old tab changed something else: both stay
    moved = {"settings": loaded["settings"], "defaults": {}, "series": {
        1: {"service": "A", "title": "x2", "release_time": "21:00", "release_day": -3}, 2: {"service": "B", "title": "y"}}}
    body = {**loaded, "series": {"1": {"service": "A", "title": "x", "episode_offset": 2}, "2": {"service": "B", "title": "y"}},
            "changed": ["series:1"], "base": {"series:1": versions["series:1"]}}
    web.merge_page_changes(body, moved)
    assert body["series"]["1"] == {"service": "A", "title": "x2", "release_time": "21:00", "release_day": -3, "episode_offset": 2}
    # the same key changed both ways: refused
    body = {**loaded, "series": {"2": {"service": "B", "title": "w"}}, "changed": ["series:2"], "base": {"series:2": versions["series:2"]}}
    with pytest.raises(web.web.HTTPConflict):
        web.merge_page_changes(body, now)
    # a page that says nothing of its changes (an old page script, a client posting its whole copy) is told to reload:
    # it would write every part back, another device's series and settings with them
    body = {**loaded}
    with pytest.raises(web.web.HTTPConflict) as refused:
        web.merge_page_changes(body, now)
    assert "Reload" in refused.value.text



def test_a_save_merges_against_the_config_as_it_is_when_written(tmp_path, monkeypatch):
    # another tab's save lands while this one waits on Unshackle: the merge must see it, not the config read before
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "series": {1: {"service": "A", "title": "x"}, 2: {"service": "B", "title": "y"}}})
    loaded = json.loads(json.dumps(web.public_config(web.read_config())))  # as the page gets it

    def unshackle_slow():  # meanwhile another tab renames series 2's page
        config = web.read_config()
        web.write_config({**config, "series": {**config["series"], 2: {**config["series"][2], "title": "z"}}})
    monkeypatch.setattr(web, "known_services", unshackle_slow)

    async def body():  # this tab changed series 1 only
        page = {k: v for k, v in loaded.items() if k != "versions"}
        return {**page, "series": {**page["series"], "1": {**page["series"]["1"], "episode_offset": 2}},
                "changed": ["series:1"], "base": {"series:1": loaded["versions"]["series:1"]}}
    asyncio.run(web.save_config(SimpleNamespace(json=body)))
    saved = web.read_config()["series"]
    assert saved[2]["title"] == "z", "the other tab's save stays"
    assert saved[1].get("episode_offset") == 2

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


def test_a_service_whose_options_are_not_listed_still_offers_its_options_editor(tmp_path):
    # A remote server's service: Unshackle lists none of its options, so the first flag is typed by hand (AMZN's -B)
    import json
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[2] + "/js/settings-options.js", "utf8");
const code = src.match(/^async function renderServiceDefaults\(\) \{.*?^\}/ms)[0];
const node = (tag, props, ...kids) => ({ tag, ...(props || {}), kids: kids.flat().filter(Boolean) });
const shown = {};
const box = {
  S: { config: { service_defaults: { AMZN: {} }, settings: {} }, dlOptions: [], services: ["AMZN"] },
  el: node, field: (label, input) => node("field", { textContent: label }, input), svcName: (t) => t,
  trWith: (template, label) => template.replace("{0}", label),
  COUNT: { option: (n) => `${n} options` }, loadServiceOptions: async () => [], optionsEditor() {},
  ladderChips: () => node("chips"), ladderClash() {}, ladderNamed() {}, renderCommands() {}, dirty() {}, api() {}, toast() {},
  $: (sel) => ({ replaceChildren: (...kids) => { shown[sel] = kids; } }),
};
vm.createContext(box);
vm.runInContext(code + "\nthis.run = renderServiceDefaults;", box);
const texts = (n) => [n.textContent || "", ...(n.kids || []).flatMap(texts)];
box.run().then(() => console.log(JSON.stringify(shown["#svc-defaults"].flatMap(texts).filter(Boolean))));
""")
    static = Path(__file__).parents[1] / "unshacklarr" / "static"
    run = subprocess.run(["node", str(harness), str(static)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert "Options of AMZN" in json.loads(run.stdout)


def test_a_job_picked_up_again_that_runs_at_once_is_not_kept_for_the_next_start(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    batch = "20261021-121217-33d6d0"
    legacy = json.dumps({batch: {"episodes": [3], "kind": "manual"}})
    sync.QUEUE_FILE.write_text(legacy)

    def run_sync(ids, **kwargs):
        record = sync.job_store().get_job(kwargs["batch"])
        sync.job_store().complete_child(record.id, record.children[0].id)

    monkeypatch.setattr(web, "run_sync", run_sync)
    assert web.resume_queue() == 1
    sync.save_queue()
    assert web.resume_queue() == 0
    assert sync.QUEUE_FILE.read_text() == legacy


def test_a_restart_while_a_retry_of_a_job_runs_keeps_every_queued_episode_of_the_job(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    batch = "20261021-121217-33d6d0"
    legacy = {batch: [{"episodes": [2, 3, 4], "paused": False, "kind": "manual", "proxy": "nordvpn:fr"},
                      {"episodes": [9], "paused": False, "replace": True, "kind": "retry"}]}
    sync.QUEUE_FILE.write_text(json.dumps(legacy))
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: started.append((ids, kw["replace"], kw["kind"], kw["proxy"])))
    assert web.resume_queue() == 4
    assert started == [([2, 3, 4], False, "manual", "nordvpn:fr"), ([9], True, "retry", "")]
    parent, = sync.job_store().load()
    sync.job_store().complete_child(parent.id, parent.children[-1].id)
    sync.save_queue()
    assert json.loads(sync.QUEUE_FILE.read_text()) == legacy
    started.clear()
    assert web.resume_queue() == 3
    assert started == [([2, 3, 4], False, "manual", "nordvpn:fr")]
    assert [child.id for child in sync.job_store().load()[0].children] == [child.id for child in parent.children]


def test_a_queue_file_written_by_the_previous_release_loads_whole_and_is_saved_in_the_new_layout(tmp_path, monkeypatch):
    # queue.json as the release before held it, one entry per job: nothing of it lost, the next save in the new layout
    import threading
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    sync.QUEUE_FILE.write_text(
        '{"20261021-121217-33d6d0": {"episodes": [3, 4], "paused": true, "options": {"options": {"--a-lang": ["fr"]}},'
        ' "replace": true, "kind": "retry", "sonarr": "4K", "proxy": "nordvpn:fr", "video": {"vcodec": "H.265", "quality": 2160},'
        ' "numbering": {"season_map": {"2": 1}}},'
        ' "20261021-121218-44d6d0": {"episodes": [7], "paused": false, "kind": "manual", "numbering": {}}}')
    old = json.loads(sync.QUEUE_FILE.read_text())
    started = []

    def run_sync(ids, **kw):  # Sonarr down: neither starts, both kept as they were
        started.append((ids, kw))
        t = threading.Thread(target=lambda: None); t.start(); t.join()
        return t
    monkeypatch.setattr(web, "run_sync", run_sync)
    assert web.resume_queue() == 3
    assert [(ids, {k: kw[k] for k in ("batch", "replace", "kind", "numbering", "sonarr", "proxy", "video")}) for ids, kw in started] == [
        ([3, 4], {"batch": "20261021-121217-33d6d0", "replace": True, "kind": "retry", "numbering": {"season_map": {2: 1}},
                  "sonarr": "4K", "proxy": "nordvpn:fr", "video": {"vcodec": "H.265", "quality": 2160}}),
        ([7], {"batch": "20261021-121218-44d6d0", "replace": False, "kind": "manual", "numbering": {},
               "sonarr": "", "proxy": "", "video": None})]
    assert sync.paused_jobs == {"20261021-121217-33d6d0"}
    assert sync.job_options == {"20261021-121217-33d6d0": {"options": {"--a-lang": ["fr"]}}}
    sync.save_queue()
    assert json.loads(sync.QUEUE_FILE.read_text()) == old
    records = sync.job_store().load()
    assert web.resume_queue() == 3
    assert sync.job_store().load() == records


def test_an_episode_watched_from_languages_is_watched_on_its_seasons_own_page(tmp_path, monkeypatch):
    # A season with its own page (another service, its own numbering): the hourly check resolves season_page and
    # drops a watch recorded for the main page's service, so it must be recorded as that page asks
    import asyncio
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    (tmp_path / "config.yaml").write_text("series:\n  1: {service: X, title: a, season_pages: {2: {url: b, service: Y}}}\n")
    web.write_atomic(web.LANGUAGES_FILE, json.dumps({"items": [
        {"episodeId": 21, "tvdbId": 1, "series": "Show", "season": 2, "number": 1, "sxxeyy": "S02E01", "lacks": "preferred", "want": "fr"}]}))

    class Request:
        async def json(self):
            return {"episodeIds": [21]}
    asyncio.run(web.languages_wait(Request()))
    watched = web.read_json(web.sonarr_sync.UPGRADES_FILE, {})["21"]
    assert (watched["service"], watched["serviceEpisode"]) == ("Y", "S01E01")


def test_an_audio_request_for_many_episodes_starts_one_download_not_one_each(tmp_path, monkeypatch):
    # The API takes 100 episodes at a time: the ones whose file lacks the language go in one job, as a plain
    # request's do, not 100 syncs (each a thread, past ASKED_AT_ONCE); the track added goes one after the other too
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    eps = [{"id": i, "seasonNumber": 1, "episodeNumber": i, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "jpn"}]}}}
           for i in range(1, 31)]
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: [e for e in eps if e["id"] in p.get("episodeIds", [])])
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    started, added = [], []
    monkeypatch.setattr(web, "run_sync", lambda ids, **k: started.append(list(ids)))
    monkeypatch.setattr(web, "add_audio_soon", lambda ids, lang, *, batch: added.append(list(ids)))

    async def go():
        async with TestClient(TestServer(web.app)) as browser:
            page = {"X-Unshackle": "1"}
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            key = (await (await browser.post("/api/api-key/new", json={"password": "password1"}, headers=page)).json())["key"]
            body = {"episodeIds": [e["id"] for e in eps], "audio": "fr"}
            assert (await browser.post("/api/v1/downloads", headers={"X-Api-Key": key}, json=body)).status == 200
            assert started == [list(range(1, 31))]
            monkeypatch.setitem(web.sonarr_sync.SETTINGS, "upgrade_mode", "add_track")
            started.clear()
            assert (await browser.post("/api/v1/downloads", headers={"X-Api-Key": key}, json=body)).status == 200
            assert added == [list(range(1, 31))] and not started
            assert not web.sonarr_sync.reserved_starts
    asyncio.run(go())


def test_an_audio_request_asks_every_download_it_starts_in_that_language(tmp_path, monkeypatch):
    # "audio": "fr" for a series set to English: the episode with no file, the one whose file has French and the one
    # whose file lacks it are each downloaded asking for French; a request without it asks as before
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    eps = [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": False},
           {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "fre"}]}}},
           {"id": 3, "seasonNumber": 1, "episodeNumber": 3, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "eng"}]}}}]
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **p: [e for e in eps if e["id"] in p.get("episodeIds", [])])
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **k: started.append((list(ids), k)))

    async def go():
        async with TestClient(TestServer(web.app)) as browser:
            page = {"X-Unshackle": "1"}
            await browser.post("/api/login", json={"password": "password1"}, headers=page)
            key = (await (await browser.post("/api/api-key/new", json={"password": "password1"}, headers=page)).json())["key"]
            api = {"X-Api-Key": key}
            answer = await browser.post("/api/v1/downloads", headers=api, json={"episodeIds": [1, 2, 3], "audio": "FR"})
            assert await answer.json() == {"queued": 3, "downloaded": 1, "replaced": 1, "audio_added": 1}
            assert [(ids, k.get("audio"), k.get("replace", False)) for ids, k in started] == [
                ([1], "fr", False), ([2], "fr", True), ([3], "fr", True)]
            started.clear()
            assert (await browser.post("/api/v1/downloads", headers=api, json={"episodeIds": [1, 2, 3]})).status == 200
            assert started == [([1, 2, 3], {})]
            bad = await browser.post("/api/v1/downloads", headers=api, json={"episodeIds": [1], "audio": "fr en"})
            assert bad.status == 400 and await bad.text() == '"audio" is one language code, such as "fr"'
            # a three-letter code is the same language as the file's: French as "fre" finds the French file
            started.clear()
            answer = await browser.post("/api/v1/downloads", headers=api, json={"episodeIds": [2], "audio": "fre"})
            assert await answer.json() == {"queued": 1, "downloaded": 0, "replaced": 1, "audio_added": 0}
            assert [(ids, k.get("audio"), k.get("replace", False)) for ids, k in started] == [([2], "fr", True)]
    asyncio.run(go())


def test_a_retry_keeps_the_audio_language_of_the_attempt_it_retries(tmp_path, monkeypatch):
    # Asked in French, failed, then retried from Activity once its job was over: the retry asks French again
    web = reloaded_web(tmp_path, monkeypatch)
    cards = [{"episodeId": 5, "audio_override": "fr"}, {"episodeId": 6}]
    monkeypatch.setattr(web, "cards_on_disk", lambda: cards)
    web.sonarr_sync.RUNS_DIR.mkdir()
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    started = []
    def run(ids, **kwargs):
        started.append((list(ids), kwargs.get("audio", "")))
        store = web.sonarr_sync.job_store()
        job = store.get_job(kwargs["batch"])
        store.complete_child(job.id, job.children[0].id)

    monkeypatch.setattr(web, "run_sync", run)

    class Request:
        def __init__(self, body): self.body = body
        async def json(self): return self.body
    for ids, retry in (([5], True), ([6], True), ([5], False)):
        asyncio.run(web.download(Request({"episodeIds": ids, "retry": retry})))
    assert started == [([5], "fr"), ([6], ""), ([5], "")]


def test_a_retry_keeps_the_season_map_of_the_attempt_it_retries(tmp_path, monkeypatch):
    # The card's numbering comes back from JSON with its season numbers as text: the retry must still map S02 to S01
    web = reloaded_web(tmp_path, monkeypatch)
    cards = [{"episodeId": 5, "numbering": {"season_map": {"2": 1}}}]
    monkeypatch.setattr(web, "cards_on_disk", lambda: cards)
    web.sonarr_sync.RUNS_DIR.mkdir()
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **k: started.append(k["numbering"]))

    class Request:
        def __init__(self, body): self.body = body
        async def json(self): return self.body
    asyncio.run(web.download(Request({"episodeIds": [5], "retry": True})))
    assert started == [{"season_map": {2: 1}}]
    assert web.sonarr_sync.service_episode(started[0], 2, 5) == "S01E05"


def test_failed_episodes_retried_in_an_active_job_keep_their_order(tmp_path, monkeypatch):
    from unshacklarr import jobs
    web = reloaded_web(tmp_path, monkeypatch)
    batch = "20261012-070357-6b5682"
    store = web.sonarr_sync.job_store()
    normalized = web.download_request([1, 2, 3, 4], "", "manual", False, None)
    store.admit(normalized, job_id=batch)
    for item in normalized.items[:3]:
        store.fail_child(batch, item.id, jobs.FailureClassification("child", "title"))
    web.sonarr_sync.running_jobs[batch] = {}
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    queued = []

    async def join(job_id, episode_id, replace=False, sonarr="", first=False):
        assert job_id == batch and first
        queued.insert(0, episode_id)
        return True

    monkeypatch.setattr(web, "join_job", join)
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")

    class Request:
        async def json(self):
            return {"episodeIds": [1, 2, 3], "batch": batch, "retry": True}

    answer = asyncio.run(web.download(Request()))
    assert json.loads(answer.text) == {"running": True, "outcome": "added", "job_id": batch}
    assert queued == [1, 2, 3]
    assert [child.state for child in store.get_job(batch).children] == ["waiting"] * 4


def test_the_unwritable_files_check_stops_walking_at_its_limit(monkeypatch):
    # A huge cache is never listed whole: the walk ends with the check, not after reading the entire tree
    from pathlib import Path
    from unshacklarr import web

    class Huge:
        def is_dir(self): return True
        def __fspath__(self): return "/nowhere"
        def __hash__(self): return 1
        def __eq__(self, other): return other is self
        def rglob(self, pattern):
            for n in range(25):
                yield Path(f"/nowhere/{n}")  # not writable: each one found
            raise RuntimeError("walked past the limit")
    monkeypatch.setattr(web, "cache_folder", lambda: (_ for _ in ()).throw(web.UnshackleError("no serve")))
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_config_dir", "")
    assert len(web.unwritable_files(Huge(), most=20)) == 20


def test_a_library_file_over_a_steps_bitrate_cap_does_not_fit_that_step():
    # A 9000 kbps 1080p HEVC file and a first step capped at 6000 kbps: outside it, so Upgrades still looks for one
    from unshacklarr import web
    track = web.ladder_track({"resolution": "1920x1080", "videoCodec": "x265", "videoBitrate": 9_000_000, "videoDynamicRangeType": ""})
    assert track["bitrate"] == 9000
    capped = {"codec": "", "range": "", "min": 1080, "max_kbps": 6000}
    assert not web.sonarr_sync.fits(capped, track)
    assert web.sonarr_sync.fits({**capped, "max_kbps": 10000}, track)
    assert web.ladder_track({"resolution": "1920x1080", "videoCodec": "x265"})["bitrate"] == 0  # none known: no cap applies


def test_a_files_regional_audio_tag_is_kept_for_the_language_scan():
    # pt-PT is not pt-BR: cut to a plain pt it would count as maybe Brazilian, and the file would be left out of Languages
    from unshacklarr import web
    audio, _ = web.file_languages({"mediaInfo": {"audioStreams": [{"language": "pt-PT"}, {"language": "eng"}]}})
    assert audio == ["pt-pt", "en"]
    assert not web.sonarr_sync.speaks(audio[:1], ["pt-br"]) and web.sonarr_sync.speaks(audio[:1], ["pt"])
    audio, _ = web.file_languages({"mediaInfo": {"audioStreams": [{"language": "eng-US"}, {"language": "fre"}]}})
    assert audio == ["en-us", "fr"] and web.sonarr_sync.speaks(audio[:1], ["en"])  # a three-letter code with its region


def test_include_sample_is_not_offered_while_joining_and_importing_would_take_its_samples():
    # Unshackle puts a sample next to each muxed file, Part.N in its name too: the join would add them to the episode
    from unshacklarr import options
    assert "--include-sample" not in {s["flag"] for s in options.dl_specs()}


def test_a_save_lets_a_release_held_for_its_episode_order_be_tried_again(tmp_path, monkeypatch):
    # A burst held because Sonarr numbers the series in another order: the numbering corrected and saved, the release
    # watch tries it at its next round instead of waiting out the rest of the burst window
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    show = {"service": "iV", "title": "https://example.com/show", "since": "2026-10-01T00:00:00+00:00"}
    web.write_config({**web.read_config(), "series": {7: dict(show)}})
    monkeypatch.setattr(web, "known_services", lambda: None)
    web.sonarr_sync.held_bursts[("", 1)] = 0.0

    async def body():
        return as_page_sends(web, {"series": {"7": {**show, "season_map": {"2": 3}}}})
    asyncio.run(web.save_config(SimpleNamespace(json=body)))
    assert web.sonarr_sync.held_bursts == {}


def test_a_ladder_prefers_an_exact_language_to_an_earlier_base_match():
    # en-US then fr, with en-GB and fr listed: fr matches exactly, as first_language picks for one part
    from unshacklarr import sync
    parts = [[{"language": "en-GB"}, {"language": "fr"}], [{"language": "en-GB"}, {"language": "fr"}]]
    assert sync.common_language(["en-US", "fr"], parts) == "fr"
    assert sync.common_language(["en-US"], parts) == "en-US"  # no exact one anywhere: by its base language
    assert sync.common_language(["de"], parts) is None


def test_a_queued_jobs_own_season_map_is_read_back_as_the_sync_reads_it(tmp_path, monkeypatch):
    # JSON turns the map's season numbers into text; passed on as is, service_episode would not find season 2
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    sync = importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    sync.QUEUE_FILE.write_text(json.dumps({"20261021-121217-33d6d0": {"episodes": [3], "kind": "manual", "numbering": {"season_map": {2: 1}}}}))
    got = {}
    monkeypatch.setattr(web, "run_sync", lambda ids, numbering=None, **kw: got.update(numbering=numbering))
    web.resume_queue()
    assert sync.service_episode({"service": "X", **got["numbering"]}, 2, 5) == "S01E05"
    # a damaged numbering: not downloaded, and still in the file after the next save
    got.clear()
    damaged = {"20261021-121218-44d6d0": {"episodes": [4], "kind": "manual", "numbering": {"episode_offset": "x"}}}
    sync.JOBS_FILE.unlink()
    sync.QUEUE_FILE.write_text(json.dumps(damaged))
    assert web.resume_queue() == 0
    assert got == {}
    with pytest.raises(sync.jobs.LegacyQueueConversionError):
        sync.save_queue()
    assert not sync.JOBS_FILE.exists()
    assert json.loads(sync.QUEUE_FILE.read_text()) == damaged


def test_a_queued_episode_taken_out_is_never_handed_to_the_job_loop_as_well(tmp_path, monkeypatch):
    # the job loop reaches the episode between the card leaving the queue and its "taken out" mark: it must still see
    # the mark, whichever of the cross, the API's stop or Stop job took it out
    import threading
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setattr(sync, "cancel_queued", lambda card: None)
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    seen, turns = [], []

    class Racy(dict):
        def pop(self, key, *default):
            card = super().pop(key, *default)

            def loop_turn():  # the job loop's turn for that episode, as it takes it
                with sync.jobs_lock:
                    seen.append((batch, key) in sync.unqueued)
                    sync.unqueued.discard((batch, key))
            turns.append(threading.Thread(target=loop_turn))
            turns[-1].start()
            turns[-1].join(0.3)
            return card
    batch = "20261116-120000-abcdef"
    monkeypatch.setattr(sync, "waiting", Racy({n: {"batch": batch, "tvdbId": 1, "sxxeyy": f"S02E0{n - 200}"} for n in (205, 206, 207)}))
    asyncio.run(web.unqueue(SimpleNamespace(match_info={"episode_id": "205"})))
    asyncio.run(web.v1_stop(SimpleNamespace(match_info={"run_id": "waiting-206"})))
    asyncio.run(web.stop_job(SimpleNamespace(match_info={"batch": batch})))
    for t in turns:
        t.join(5)
    assert seen == [True, True, True] and not sync.waiting and not sync.unqueued


@pytest.mark.parametrize("ends", ["after", "during"])
def test_a_jobs_terminal_waits_for_the_episode_that_left_the_queue_but_has_no_log_yet(tmp_path, monkeypatch, ends):
    # the job's last episode is out of the queue and its run not yet made: the terminal is not done, it shows it,
    # even when the job ends between the terminal's read of the cards and its look at the job
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    run_id, batch = "20261116-000000-123456-1-S01E02", "20261116-000000-abcdef"
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (sync.RUNS_DIR / f"{run_id}.log").write_bytes(b"last episode\n")
    (sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({"ended": "now"}))
    monkeypatch.setitem(sync.running_jobs, batch, {"episodes": [], "stubs": {}})
    calls = []

    def run_cards():
        calls.append(1)
        if len(calls) == 1:
            if ends == "during":  # read before its card was written, the job over before the terminal looks
                sync.running_jobs.pop(batch, None)
            return []  # in between: nothing queued, nothing started
        sync.running_jobs.pop(batch, None)
        return [{"id": run_id, "batch": batch, "series": "Show", "sxxeyy": "S01E02", "outcome": "downloaded"}]
    monkeypatch.setattr(web, "run_cards", run_cards)

    class Socket:
        closed = False

        def __init__(self):
            self.sent = []

        async def prepare(self, request):
            pass

        async def send_bytes(self, data):
            self.sent.append(data)

        async def close(self):
            self.closed = True
    socket = Socket()
    monkeypatch.setattr(web.web, "WebSocketResponse", lambda **kwargs: socket)
    request = SimpleNamespace(headers={"Origin": "http://localhost"}, host="localhost", query={"batch": batch})
    asyncio.run(web.terminal(request))
    assert b"last episode\n" in socket.sent and socket.closed


@pytest.mark.parametrize("action", ["delete", "import"])
def test_a_waiting_folder_a_new_download_now_uses_is_neither_deleted_nor_imported(tmp_path, monkeypatch, action):
    # Sonarr emptied the folder and a new download started into it: a click on the list shown before refuses
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    folder = "unshackle-111-S02E05"
    monkeypatch.setattr(sync, "DOWNLOADS", tmp_path)
    (tmp_path / folder).mkdir()
    (tmp_path / folder / "Show.S02E05.mkv").write_bytes(b"x")
    imported = []
    monkeypatch.setattr(sync, "import_leftover", lambda f: imported.append(f))

    class Request:
        match_info = {"action": action}

        async def json(self):
            return {"folder": folder}
    with sync.episode_lock(tmp_path / folder):  # the new download
        with pytest.raises(web.web.HTTPConflict):
            asyncio.run(web.leftover_action(Request()))
    assert (tmp_path / folder / "Show.S02E05.mkv").exists() and not imported
    asyncio.run(web.leftover_action(Request()))  # done downloading: it goes
    assert imported == [folder] if action == "import" else not (tmp_path / folder).exists()


def test_stop_ignores_the_job_of_a_try_that_ended_and_still_stops_the_run(tmp_path, monkeypatch):
    # between two tries the card still names the last try's job, over on serve: that one is not cancelled, the run is
    # marked stopped instead, which its next try sees
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    run_id = "20261116-000000-123456-1-S01E02"
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({"id": run_id, "job_id": "old", "live": {"status": "failed"}}))
    monkeypatch.setattr(sync.EpisodeRun, "active", {run_id})
    cancelled = []
    monkeypatch.setattr(sync.UNSHACKLE, "cancel", lambda job_id: cancelled.append(job_id))
    request = SimpleNamespace(match_info={"run_id": run_id})
    assert json.loads(asyncio.run(web.stop_run(request)).text) == {"stopping": True}
    assert cancelled == [] and run_id in sync.stop_waiting
    (sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({"id": run_id, "job_id": "live", "live": {"status": "downloading"}}))
    asyncio.run(web.stop_run(request))  # a job going on: cancelled as before
    assert cancelled == ["live"]


def test_stop_is_done_when_the_job_loop_already_cancelled_the_job_but_not_when_serve_still_runs_it(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    run_id = "20261116-000000-123456-1-S01E02"
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({"id": run_id, "job_id": "live", "live": {"status": "downloading"}}))
    monkeypatch.setattr(sync.EpisodeRun, "active", {run_id})

    def refused(job_id):
        raise sync.UnshackleError("no such job")
    monkeypatch.setattr(sync.UNSHACKLE, "cancel", refused)
    request = SimpleNamespace(match_info={"run_id": run_id})
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: {"status": "cancelled"})  # the job loop got there first
    assert json.loads(asyncio.run(web.stop_run(request)).text) == {"stopping": True}
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda job_id: {"status": "downloading"})  # still going: Stop failed
    with pytest.raises(web.web.HTTPBadGateway):
        asyncio.run(web.stop_run(request))


def test_a_post_without_the_x_unshackle_header_is_refused_before_it_runs(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    web = reloaded_web(tmp_path, monkeypatch)
    ran = []
    monkeypatch.setattr(web.sonarr_sync, "import_leftover", lambda folder: ran.append(folder))
    assert web.same_origin_only in web.app._middlewares  # the real app runs it, not only this test
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            body = {"folder": "unshackle-111-S02E05"}
            return [
                (await client.post("/api/leftovers/import", json=body)).status,  # a page on another site cannot send the header
                (await client.post("/api/leftovers/import", json=body, headers={"X-Unshackle": "0"})).status,
                (await client.post("/api/leftovers/import", json=body, headers={"X-Unshackle": "1"})).status,
            ]

    assert asyncio.run(go()) == [403, 403, 200]
    assert ran == ["unshackle-111-S02E05"]  # only the request with the header reached the handler


def test_a_leftover_is_imported_or_deleted_by_the_endpoints_and_only_if_it_is_ours(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setenv("DOWNLOADS", str(tmp_path / "downloads"))
    web = reloaded_web(tmp_path, monkeypatch)
    folder = web.sonarr_sync.DOWNLOADS / "unshackle-111-S02E05"
    folder.mkdir(parents=True)
    (folder / "Show.mkv").write_bytes(b"x")
    (web.sonarr_sync.DOWNLOADS / "elsewhere").mkdir()
    (web.sonarr_sync.DOWNLOADS / "elsewhere" / "Film.mkv").write_bytes(b"x")
    (web.sonarr_sync.DOWNLOADS / "unshackle-111-S02E08").symlink_to(web.sonarr_sync.DOWNLOADS / "elsewhere", target_is_directory=True)
    imported = []
    monkeypatch.setattr(web.sonarr_sync, "import_leftover", lambda name: imported.append(name))
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])
    headers = {"X-Unshackle": "1"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            async def post(action, body):
                r = await client.post(f"/api/leftovers/{action}", json=body, headers=headers)
                return r.status
            return [
                await post("import", {"folder": "unshackle-111-S02E05"}),
                await post("import", {"folder": "../elsewhere"}),  # not one of ours
                await post("delete", {"folder": "unshackle-111-S02E08"}),  # a link named like ours
                await post("delete", {"folder": "unshackle-111-S02E05"}),
                await post("delete", {}),  # no folder at all
            ]

    assert asyncio.run(go()) == [200, 400, 400, 200, 400]
    assert imported == ["unshackle-111-S02E05"]  # the refused names never reached the import
    assert not folder.exists()  # deleted
    assert (web.sonarr_sync.DOWNLOADS / "elsewhere" / "Film.mkv").exists()  # and the link's target is untouched


def test_the_page_dates_a_broadcast_schedule_as_the_server_does(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    monkeypatch.setenv("TZ", "Europe/Paris")  # the page's zone (node reads it); the server's follows
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web.sonarr_sync, "LOCAL", ZoneInfo("Europe/Paris"))
    episodes = [{"id": 100 * season + number, "seasonNumber": season, "episodeNumber": number}
                for season in (0, 1, 2) for number in range(1, 7)][::-1]  # specials, and out of order
    plans = [
        {"start": "2026-10-20", "time": "20:39", "days": [1], "per_evening": 1, "from": "S01E02", "evenings": {"2026-10-27": 2, "2026-11-03": 0}},
        {"start": "2026-10-22", "time": "07:05", "every": "daily", "per_evening": 2},  # across the clocks going back, 25 October
        {"start": "2026-03-27", "time": "23:30", "days": [0, 4, 5], "per_evening": 3, "from": "S02E03"},  # and forward, 29 March
        {"start": "2026-10-20", "time": "20:39", "days": [], "evenings": {"2026-10-21": 1}},  # only its first evening, and one more
        {"start": "2026-10-20", "time": "20:39", "from": "S09E01"},  # nothing after it
        {"start": "2026-10-20", "time": "20:39", "from": "garbage"},  # read as the start
        {"start": "2026-10-20"},  # no time: no dates
        {},
    ]
    for plan in plans:
        expected = sorted([ep_id, at.timestamp()] for ep_id, at in web.sonarr_sync.broadcast_dates({"broadcast": plan}, episodes).items())
        assert sorted(run_page_function("broadcastDates", plan, episodes)) == expected, plan
    assert len(web.sonarr_sync.broadcast_dates({"broadcast": plans[0]}, episodes)) == 11  # the check is not comparing two empty answers


def test_the_page_fits_and_ranks_tracks_on_a_ladder_as_the_server_does(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    steps = [
        {"min": 2160, "codec": "HEVC", "range": "HYBRID"},
        {"min": 2160, "codec": "HEVC", "range": "DV"},
        {"min": 1080, "max": 1080, "codec": "HEVC", "range": "HDR10"},
        {"min": 1080, "max": 1440, "codec": "AVC", "max_kbps": 6000},
        {"min": 720, "range": "SDR"},
        {"max": 576},
        {},
    ]
    ladder = {"name": "test", "steps": steps}
    tracks = [
        {"width": 3840, "height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10"]},
        {"width": 3840, "height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10P"]},
        {"width": 3840, "height": 2160, "codec": "HEVC", "range": "DV"},
        {"width": 3840, "height": 2160, "codec": "HEVC", "range": "HDR10"},
        {"width": 1920, "height": 1080, "codec": "HEVC", "range": "HDR10"},
        {"width": 1920, "height": 800, "codec": "HEVC", "range": "HDR10"},  # a cropped 1080p
        {"width": 1920, "height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 5000},
        {"width": 1920, "height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 9000},
        {"width": 1920, "height": 1080, "codec": "AVC", "range": "SDR"},
        {"width": 1280, "height": 720, "codec": "AVC", "range": "SDR"},
        {"width": 1280, "height": 720, "codec": "HEVC", "range": "HDR10"},
        {"width": 1024, "height": 576, "codec": "AVC", "range": "SDR"},
        {"width": 640, "height": 360, "codec": "AVC", "range": "SDR"},
        {"height": 0},
    ]
    reached = set()
    for track in tracks:
        # A listed track has no layers: the server lets one DV or HDR10 track pass a HYBRID step (climb then wants both
        # among the parts' tracks), the page wants both layers of a file. They only mean the same for a file.
        own = [st for st in steps if track.get("layers") or st.get("range") != "HYBRID"]
        reached.add(sync.step_of({**ladder, "steps": own}, track))
        assert run_page_function("stepOf", {**ladder, "steps": own}, track) == sync.step_of({**ladder, "steps": own}, track), track
        for step in own:
            assert run_page_function("fitsStep", step, track) == sync.fits(step, track), (step, track)
    assert len(reached) >= 5  # the cases reach most steps, not one


def seed_confirmed_sign_ins(web):
    """PAIRED and OTHER confirmed on the main server, PAIRED on the server "vpn", all before any clear."""
    confirmed = {"state": "validated", "observed_at": "2026-11-14T02:00:00+00:00", "validated_at": "2026-11-14T02:00:00+00:00"}
    web.sonarr_sync.write_atomic(web.sonarr_sync.AUTHENTICATION_FILE, json.dumps(
        {"": {"PAIRED": confirmed, "OTHER": confirmed}, "vpn": {"PAIRED": confirmed}}))
    card = {"service": "PAIRED", "outcome": "downloaded", "ended": "2026-11-14T04:00:00+00:00"}  # a run card says so too
    services = [{"tag": "PAIRED", "auth_methods": ["pairing"]}, {"tag": "OTHER", "auth_methods": ["cookies"]}]
    return [card], services


def test_a_cleared_cache_leaves_no_sign_in_confirmed(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    cards, services = seed_confirmed_sign_ins(web)
    states = lambda: {key: status["state"] for key, status in web.authentication_status(cards, services).items()}
    assert states() == {"PAIRED": "validated", "OTHER": "validated", "PAIRED@vpn": "validated"}

    web.sonarr_sync.record_authentication_clear()  # every service of the main server

    status = web.authentication_status(cards, services)
    assert states() == {"PAIRED": "unknown", "OTHER": "unknown", "PAIRED@vpn": "validated"}  # the other server is not cleared
    assert status["PAIRED"]["validated_at"] is None and status["PAIRED"]["observed_at"] is None

    newer = [{"service": "PAIRED", "outcome": "downloaded", "ended": "2999-01-01T00:00:00+00:00"}]
    assert {k: s["state"] for k, s in web.authentication_status(newer, services).items()}["PAIRED"] == "validated"  # a sign-in after it
    assert {k: s["state"] for k, s in web.authentication_status(newer, services).items()}["OTHER"] == "unknown"


def test_clearing_one_service_unconfirms_only_that_service(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    cards, services = seed_confirmed_sign_ins(web)

    web.sonarr_sync.record_authentication_clear("PAIRED")

    states = {key: status["state"] for key, status in web.authentication_status(cards, services).items()}
    assert states == {"PAIRED": "unknown", "OTHER": "validated", "PAIRED@vpn": "validated"}


def test_a_failed_clear_leaves_the_sign_ins_as_they_were(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    web = reloaded_web(tmp_path, monkeypatch)
    cards, services = seed_confirmed_sign_ins(web)
    answers = [web.UnshackleError("no answer"), {"cleared": True}]

    def call(method, path, **kw):
        if isinstance(answers[0], Exception):
            raise answers.pop(0)
        return answers.pop(0)

    monkeypatch.setattr(web.UNSHACKLE, "call", call)
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            post = lambda: client.post("/api/unshackle/maintenance/clear-cache", headers={"X-Unshackle": "1"})
            failed = (await post()).status
            after_failure = web.authentication_status(cards, services)["PAIRED"]["state"]
            return failed, after_failure, (await post()).status, web.authentication_status(cards, services)["PAIRED"]["state"]

    assert asyncio.run(go()) == (502, "validated", 200, "unknown")


def test_recording_a_cache_clear_does_not_block_the_event_loop(tmp_path, monkeypatch):
    import threading
    from aiohttp.test_utils import TestClient, TestServer
    web = reloaded_web(tmp_path, monkeypatch)
    ran_on = []
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda method, path, **kw: {"cleared": True})
    monkeypatch.setattr(web.sonarr_sync, "record_authentication_clear", lambda *a, **kw: ran_on.append(threading.current_thread()))
    web.app._middlewares = type(web.app._middlewares)([web.same_origin_only])  # logged in, for this test

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            loop_thread = threading.current_thread()
            status = (await client.post("/api/unshackle/maintenance/clear-cache", headers={"X-Unshackle": "1"})).status
            return status, loop_thread

    status, loop_thread = asyncio.run(go())
    assert status == 200 and ran_on and ran_on[0] is not loop_thread  # its lock and fsync would stall every request


def test_clearing_one_services_cache_folder_unconfirms_it(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    cards, services = seed_confirmed_sign_ins(web)
    web.sonarr_sync.SETTINGS["cache_dir"] = str(tmp_path / "Cache")
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [{"tag": "PAIRED"}, {"tag": "OTHER"}])
    monkeypatch.setattr(web.UNSHACKLE, "jobs", lambda: [])

    web.clear_service_cache("PAIRED")

    states = {key: status["state"] for key, status in web.authentication_status(cards, services).items()}
    assert states == {"PAIRED": "unknown", "OTHER": "validated", "PAIRED@vpn": "validated"}


def test_a_cache_clear_that_fails_partway_still_unconfirms_the_service(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    cards, services = seed_confirmed_sign_ins(web)
    web.sonarr_sync.SETTINGS["cache_dir"] = str(tmp_path / "Cache")
    (tmp_path / "Cache" / "PAIRED").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Cache" / "PAIRED" / "a").write_text("x")
    (tmp_path / "Cache" / "PAIRED" / "b").write_text("x")
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [{"tag": "PAIRED"}, {"tag": "OTHER"}])
    monkeypatch.setattr(web.UNSHACKLE, "jobs", lambda: [])
    from pathlib import Path
    real_unlink, calls = Path.unlink, []

    def unlink(self, *a, **k):
        calls.append(self)
        if len(calls) > 1:
            raise PermissionError("locked")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", unlink)

    with pytest.raises(PermissionError):
        web.clear_service_cache("PAIRED")

    states = {key: status["state"] for key, status in web.authentication_status(cards, services).items()}
    assert states["PAIRED"] == "unknown"  # part of its sign-in was deleted: no longer evidence


def test_a_cache_clear_that_fails_before_deleting_anything_keeps_the_sign_in(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    cards, services = seed_confirmed_sign_ins(web)
    web.sonarr_sync.SETTINGS["cache_dir"] = str(tmp_path / "Cache")
    (tmp_path / "Cache" / "PAIRED").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Cache" / "PAIRED" / "a").write_text("x")
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [{"tag": "PAIRED"}, {"tag": "OTHER"}])
    monkeypatch.setattr(web.UNSHACKLE, "jobs", lambda: [])
    from pathlib import Path

    def lstat(self):
        raise PermissionError("cannot look")
    monkeypatch.setattr(Path, "lstat", lstat)

    with pytest.raises(PermissionError):
        web.clear_service_cache("PAIRED")

    states = {key: status["state"] for key, status in web.authentication_status(cards, services).items()}
    assert states["PAIRED"] == "validated"  # nothing was deleted
def test_a_non_ascii_setup_code_or_session_signature_is_refused_not_a_500(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("SETUP_TOKEN", "code")
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    page = {"X-Unshackle": "1"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            before = [(await client.post(path, json={"setup_code": "é", "password": "password1"}, headers=page)).status
                      for path in ("/api/setup", "/api/setup/restore", "/api/sonarr/test")]
            web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: f"{int(web.time.time()) + 3600}.x.é"})
            answer = await client.get("/api/session")
            return before, answer.status, (await answer.json())["logged_in"]

    assert asyncio.run(go()) == ([403, 403, 403], 200, False)


def test_someone_the_reverse_proxy_signed_in_can_use_the_test_buttons(tmp_path, monkeypatch):
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web, "sonarr_status", lambda url, key: "4.0")
    monkeypatch.setattr(web, "check_unshackle", lambda settings: 3)
    headers = {"X-Unshackle": "1", "Remote-User": "alice"}

    async def go():
        async with TestClient(TestServer(web.app)) as client:  # the test client connects from 127.0.0.1
            async def tests():
                sonarr = await client.post("/api/sonarr/test", json={"sonarr_url": "http://sonarr:8989", "sonarr_api_key": "k"}, headers=headers)
                unshackle = await client.post("/api/unshackle/test", json={"unshackle_mode": "local"}, headers=headers)
                return sonarr.status, unshackle.status

            web.sonarr_sync.SETTINGS.update(proxy_auth_header="Remote-User", proxy_auth_from="127.0.0.1/32")
            before = await tests()  # not set up: the proxy's word is no setup code
            web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
            web.sonarr_sync.SETTINGS.update(proxy_auth_header="Remote-User", proxy_auth_from="127.0.0.1/32")
            return before, await tests()

    assert asyncio.run(go()) == ((403, 403), (200, 200))


def test_missing_with_a_superscript_digit_in_days_is_a_400_not_a_500(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    monkeypatch.setattr(web, "on_sonarr", lambda inst, fn, days: [])
    with pytest.raises(web.web.HTTPBadRequest):
        asyncio.run(web.missing(SimpleNamespace(query={"days": "²"})))


def test_a_masked_notification_address_hides_an_ntfy_topic_and_keeps_known_webhook_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    shown = lambda url: web.masked_url(url).partition("#")[0]
    assert shown("https://ntfy.sh/familyalerts") == "https://ntfy.sh/•••"  # the topic is the whole secret
    assert shown("https://user:pw@ntfy.example/alerts/more") == "https://ntfy.example/•••"
    assert shown("https://discord.com/api/webhooks/123/SECRET") == "https://discord.com/api/webhooks/•••"
    assert shown("https://hooks.slack.com/services/T0/B0/SECRET") == "https://hooks.slack.com/services/•••"
    assert shown("tgram://BOTTOKEN/42") == "tgram://•••"


def test_password_key_language_and_restore_writes_read_and_write_the_config_under_its_lock(tmp_path, monkeypatch):
    # a sync thread that read the config just before would otherwise write the old password or key back
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def no_reauth(request, password):
        return None
    monkeypatch.setattr(web, "reauth", no_reauth)
    monkeypatch.setattr(web, "backup_data", lambda text, passphrase: {"series": {}})
    events = []
    real_read, real_write = web.read_config, web.write_config
    monkeypatch.setattr(web, "read_config", lambda: events.append(("read", web.CONFIG_LOCK.locked())) or real_read())
    monkeypatch.setattr(web, "write_config", lambda config: events.append(("write", web.CONFIG_LOCK.locked())) or real_write(config))

    def request(body, action=""):
        async def json():
            return body
        return SimpleNamespace(json=json, match_info={"action": action}, secure=False, headers={}, cookies={})

    calls = {
        "set_language": lambda: web.set_language(request({"language": "en"})),
        "change_password": lambda: web.change_password(request({"current": "password1", "new": "password2"})),
        "logout_others": lambda: web.logout_others(request({})),
        "api_key_action": lambda: web.api_key_action(request({"password": "password2"}, "new")),
        "restore": lambda: web.restore(request({"password": "password2", "text": "x"})),
        "backup_offsite": lambda: web.backup_offsite(request({"password": "password2", "settings": {}})),
    }
    unlocked = []
    for name, call in [*calls.items(), ("reset_password", None)]:
        events.clear()
        asyncio.run(call()) if call else web.reset_password("password3")
        writes = [i for i, (kind, _) in enumerate(events) if kind == "write"]
        if not writes or not all(events[i][1] and events[i - 1] == ("read", True) for i in writes):
            unlocked.append(name)
    assert unlocked == []


def test_an_api_retry_repeats_the_numbering_and_replace_of_the_attempt_it_retries(tmp_path, monkeypatch):
    import asyncio
    import hashlib
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1",
                                                    "api_key": hashlib.sha256(b"key").hexdigest()}})
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    by_title = {"episode_map": {"S02E01": "S01E07"}}  # found by its title on the page, for that download only
    for run_id, episode, extra in (("20261003-093229-000001-442345-S02E01", 70, {"numbering": by_title}),
                                   ("20261003-093000-000001-442345-S02E02", 71, {"replace": True}),
                                   ("20261003-092900-000001-442345-S02E03", 72, {})):
        card = {"id": run_id, "episodeId": episode, "tvdbId": 442345, "sxxeyy": run_id[-6:], "outcome": "failed",
                "started": "2026-10-03T09:32:29+00:00", "ended": "2026-10-03T09:33:00+00:00", **extra}
        (web.sonarr_sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps(card))
    asked = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: asked.append((ids, kw.get("numbering"), kw.get("replace", False))))
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")

    async def go():
        async with TestClient(TestServer(web.app)) as script:
            key = {web.API_KEY_HEADER: "key"}
            for ids in ([70], [71], [72]):
                assert (await script.post("/api/v1/downloads", json={"episodeIds": ids, "retry": True}, headers=key)).status == 200
            # asked anew, not as a retry: the series' numbering, no Replace
            assert (await script.post("/api/v1/downloads", json={"episodeIds": [70]}, headers=key)).status == 200

    asyncio.run(go())
    assert asked == [([70], by_title, False), ([71], None, True), ([72], None, False), ([70], None, False)]


def api_retries(tmp_path, monkeypatch, cards, *bodies):
    """The status of each API retry asked, and what each asked run_sync for, with these attempts on disk."""
    import asyncio
    import hashlib
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1",
                                                    "api_key": hashlib.sha256(b"key").hexdigest()}})
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    for run_id, episode, extra in cards:
        card = {"id": run_id, "episodeId": episode, "tvdbId": 442345, "sxxeyy": run_id[-6:], "outcome": "failed",
                "started": "2026-10-03T09:32:29+00:00", "ended": "2026-10-03T09:33:00+00:00", **extra}
        (web.sonarr_sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps(card))
    asked = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: asked.append((ids, kw.get("numbering"), kw.get("replace", False))))
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")

    async def go():
        async with TestClient(TestServer(web.app)) as script:
            return [(await script.post("/api/v1/downloads", json={**body, "retry": True},
                                       headers={web.API_KEY_HEADER: "key"})).status for body in bodies]

    return asyncio.run(go()), asked


def test_an_api_retry_reads_only_the_attempts_of_its_own_sonarr(tmp_path, monkeypatch):
    # Episode ids overlap between Sonarr instances: the newest attempt of 70 is the 4K Sonarr's, not this one's
    by_title = {"episode_map": {"S02E01": "S01E07"}}
    cards = [("20261003-093229-000001-442345-S02E01", 70, {"numbering": by_title, "replace": True, "instance": "sonarr-4k"}),
             ("20261003-093000-000001-442345-S02E02", 70, {})]
    assert api_retries(tmp_path, monkeypatch, cards, {"episodeIds": [70]}) == ([200], [([70], None, False)])


def test_an_api_retry_of_episodes_tried_differently_is_refused(tmp_path, monkeypatch):
    # From different jobs: one episode's numbering and Replace anyway can't stand for the other's
    by_title = {"episode_map": {"S02E01": "S01E07"}}
    cards = [("20261003-093229-000001-442345-S02E01", 70, {"numbering": by_title}),
             ("20261003-093000-000001-442345-S02E02", 71, {"replace": True}),
             ("20261003-092900-000001-442345-S02E03", 72, {"replace": True})]
    statuses, asked = api_retries(tmp_path, monkeypatch, cards, {"episodeIds": [70, 71]}, {"episodeIds": [71, 72]})
    assert (statuses, asked) == ([400, 200], [([71, 72], None, True)])

def test_an_api_retry_repeats_the_audio_language_of_the_attempt_it_retries(tmp_path, monkeypatch):
    # A French replacement stopped, retried by the API without "audio": French again, replacing only with it;
    # episodes last tried in different languages are refused together, as for numbering
    import asyncio
    import hashlib
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1",
                                                    "api_key": hashlib.sha256(b"key").hexdigest()}})
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True)
    for run_id, episode, extra in (("20261003-093229-000001-442345-S02E01", 70, {"replace": True, "audio_override": "fr"}),
                                   ("20261003-093000-000001-442345-S02E02", 71, {"replace": True, "audio_override": "de"})):
        card = {"id": run_id, "episodeId": episode, "tvdbId": 442345, "sxxeyy": run_id[-6:], "outcome": "stopped",
                "started": "2026-10-03T09:32:29+00:00", "ended": "2026-10-03T09:33:00+00:00", **extra}
        (web.sonarr_sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps(card))
    asked = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: asked.append((ids, kw.get("audio"), kw.get("replace", False))))
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path, **kw: [
        {"id": 70, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "eng"}]}}}])

    async def go():
        async with TestClient(TestServer(web.app)) as script:
            key = {web.API_KEY_HEADER: "key"}
            return [(await script.post("/api/v1/downloads", json={"episodeIds": ids, "retry": True}, headers=key)).status
                    for ids in ([70], [70, 71])]

    assert asyncio.run(go()) == [200, 400]
    assert asked == [([70], "fr", True)]


def test_a_single_download_is_not_a_sync_running(tmp_path, monkeypatch):
    import asyncio
    import threading
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    release = threading.Event()
    monkeypatch.setattr(web.sonarr_sync, "main", lambda *args, **kwargs: release.wait(5))
    try:
        download = web.run_sync([1], kind="manual")
        assert web.running() is False  # one episode asked by hand: Sync now still starts
        assert json.loads(asyncio.run(web.start_sync(None)).text) == {"running": True}
        assert web.running() is True
        with pytest.raises(web.web.HTTPConflict):
            asyncio.run(web.start_sync(None))
        assert len(web.sync_threads) == 2  # both still count toward the cap on threads
    finally:
        release.set()
    download.join(2)


def test_the_sign_in_column_says_where_it_stands_once_and_offers_the_fitting_action():
    rows = {name: (label, controls) for name, label, controls in run_authentication_ui("sign_in_states")}
    # not "Ready · pairing, cookies": the chips already say it. Nothing has checked it (its cookies may work): not checked
    assert rows["READY"] == ("Not checked yet", ["Sign in"])
    # Unshackle says no session now: not "yet", which would say never, though it may have been confirmed before a restart
    assert rows["CORE_READY"] == ("Not signed in", ["Sign in"])
    assert rows["LIVE"] == ("Signed in with pairing", ["Sign in again"])  # signed in: no plain "Sign in" to puzzle over
    assert rows["CONFIRMED"] == ("Confirmed now", ["Sign in again"])
    assert rows["NEEDED"] == ("Sign-in needed", ["Sign in again"])  # signed in before: again, not "Reauthenticate"


@responses.activate
def test_the_sonarr_check_reads_api_v5_and_names_a_sonarr_too_old_for_it(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    responses.get("http://five:8989/api/v5/system/status", json={"version": "5.0.0.2997"})
    assert web.sonarr_status("http://five:8989/", "k") == "5.0.0.2997"
    responses.get("http://four:8989/api/v5/system/status", status=404)  # Sonarr 4 has no /api/v5
    with pytest.raises(ValueError, match="no /api/v5 at this address"):
        web.sonarr_status("http://four:8989", "k")


@responses.activate
def test_a_languages_check_against_a_sonarr_without_api_v5_says_so_at_once(tmp_path, monkeypatch):
    # the scan runs out of sight: a Sonarr address with no /api/v5 must fail the click, not leave "Not checked yet"
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    monkeypatch.setenv("SONARR_URL", "http://four:8989")
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    responses.get("http://four:8989/api/v5/system/status", status=404)
    monkeypatch.setattr(web, "scan_languages", lambda: (_ for _ in ()).throw(AssertionError("no scan")))

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)
            r = await client.post("/api/languages/check", headers=page)
            return r.status, await r.text()

    status, text = asyncio.run(go())
    assert status == 502 and "/api/v5/system/status" in text and not web.language_scan["running"]


def test_signing_in_through_a_proxy_is_changed_with_the_password_only(tmp_path, monkeypatch):
    # A session alone (a stolen cookie) must not turn on header sign-in from anywhere: that access would outlive the
    # password and "log out others". Other settings still save without it.
    from aiohttp.test_utils import TestClient, TestServer
    web = reloaded_web(tmp_path, monkeypatch)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)

            async def put(settings, **extra):
                public = web.public_config(web.read_config())
                body = {**public, "settings": {**public["settings"], **settings}, "changed": ["settings"],
                        "base": {"settings": public["versions"]["settings"]}, **extra}
                reply = await client.put("/api/config", json=body, headers=page)
                return reply.status, await reply.text()
            backdoor = {"proxy_auth_header": "X-Me", "proxy_auth_from": "0.0.0.0/0, ::/0"}
            refused = [await put(backdoor), await put(backdoor, password="wrong-one")]
            assert not web.read_config()["settings"].get("proxy_auth_header")  # nothing written by a refused Save
            return [*refused, await put({"country": "FR"}), await put(backdoor, password="password1")]
    (refused, status_wrong, other, allowed) = asyncio.run(go())
    assert refused == (403, "Type your password to change signing in through a reverse proxy")
    assert status_wrong == (403, "Wrong password")
    assert other[0] == 200 and allowed[0] == 200
    assert web.read_config()["settings"]["proxy_auth_header"] == "X-Me"


@pytest.mark.parametrize("sent", [None, "10.0.0.1/32"])  # sent back as written, or as a Save writes it
def test_a_proxy_address_written_by_hand_does_not_need_the_password_for_other_changes(tmp_path, monkeypatch, sent):
    # 10.0.0.1 in config.yaml is saved as 10.0.0.1/32: the same proxy, not a change asking for the password
    from aiohttp.test_utils import TestClient, TestServer
    web = reloaded_web(tmp_path, monkeypatch)
    config = web.read_config()
    config["settings"].update(proxy_auth_header="Remote-User", proxy_auth_from="10.0.0.1")
    web.write_config({**config, "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)
            public = web.public_config(web.read_config())
            body = {**public, "settings": {**public["settings"], "country": "FR", **({"proxy_auth_from": sent} if sent else {})}, "changed": ["settings"],
                    "base": {"settings": public["versions"]["settings"]}}
            reply = await client.put("/api/config", json=body, headers=page)
            return reply.status, await reply.text()
    status, text = asyncio.run(go())
    assert status == 200, text


def test_wrong_passwords_are_counted_per_ipv6_network_not_per_address(tmp_path, monkeypatch):
    # an IPv6 client holds a whole /64: a fresh address per try must not get a fresh limit; IPv4 (mapped too) as before
    web = reloaded_web(tmp_path, monkeypatch)
    ip = lambda remote: web.client_ip(SimpleNamespace(remote=remote, headers={}))
    assert ip("2001:db8:1:2::1") == ip("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert ip("2001:db8:1:3::1") != ip("2001:db8:1:2::1")
    assert ip("::ffff:192.0.2.7") == "192.0.2.7" and ip("::ffff:192.0.2.8") == "192.0.2.8"
    assert ip("192.0.2.7") == "192.0.2.7" and ip(None) == "?"


def test_a_proxy_list_that_trusted_no_one_is_not_turned_on_by_another_change(tmp_path, monkeypatch):
    # "10.0.0.1 10.0.0.2" by hand: from_proxy refuses it, so no one is trusted; a Save would write it as a valid list
    web = reloaded_web(tmp_path, monkeypatch)
    old = {"proxy_auth_header": "Remote-User", "proxy_auth_from": "10.0.0.1 10.0.0.2"}
    new = {"proxy_auth_header": "Remote-User", "proxy_auth_from": "10.0.0.1/32, 10.0.0.2/32"}
    assert web.proxy_auth_of(old) != web.proxy_auth_of(new)
    assert web.proxy_auth_of({**old, "proxy_auth_from": "10.0.0.1"}) == web.proxy_auth_of({**new, "proxy_auth_from": "10.0.0.1/32"})


@pytest.mark.parametrize("header", ["Remote-User", None])  # None: no header in config.yaml, the page sends ""
def test_a_proxy_list_that_trusted_no_one_stays_so_through_an_unrelated_save(tmp_path, monkeypatch, header):
    # the page sends it back untouched: saved as it was (still trusting no one), with no password asked
    from aiohttp.test_utils import TestClient, TestServer
    web = reloaded_web(tmp_path, monkeypatch)
    config = web.read_config()
    config["settings"].pop("proxy_auth_header", None)
    config["settings"].update(proxy_auth_from="10.0.0.1 10.0.0.2", **({"proxy_auth_header": header} if header else {}))
    web.write_config({**config, "auth": {"password": web.hash_password("password1"), "secret": "s1"}})

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            await client.post("/api/login", json={"password": "password1"}, headers=page)
            public = web.public_config(web.read_config())
            body = {**public, "settings": {**public["settings"], "country": "FR"}, "changed": ["settings"],
                    "base": {"settings": public["versions"]["settings"]}}
            reply = await client.put("/api/config", json=body, headers=page)
            return reply.status, await reply.text()
    status, text = asyncio.run(go())
    assert status == 200, text
    saved = web.read_config()["settings"]
    assert saved["country"] == "FR" and saved["proxy_auth_from"] == "10.0.0.1 10.0.0.2"
    assert web.proxy_networks(saved["proxy_auth_from"]) == []


def test_a_broken_unshackle_yaml_is_named_in_the_cookies_and_devices_panes(tmp_path, monkeypatch):
    # A syntax error in unshackle.yaml: the panes say so (not a bare 500), and the editor still opens it to fix
    web = reloaded_web(tmp_path, monkeypatch)
    folder = tmp_path / "unshackle"
    folder.mkdir()
    (folder / "unshackle.yaml").write_text("directories: [cookies: x\n")
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_config_dir", str(folder))
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "cookies_dir", "")

    async def reauth(request, password):
        return None
    monkeypatch.setattr(web, "reauth", reauth)

    class Request:
        def __init__(self, action, body=None):
            self.match_info, self.body = {"action": action}, body or {}
        async def json(self): return self.body
    for handler in (web.list_cookies, web.list_cdm):
        assert "unshackle.yaml" in json.loads(asyncio.run(handler(None)).text)["error"]
    with pytest.raises(web.web.HTTPBadRequest) as refused:
        asyncio.run(web.cdm_action(Request("remote-delete", {"name": "x"})))
    assert refused.value.text == "unshackle.yaml has a syntax error at line 2: fix it in Settings or in the file"
    opened = json.loads(asyncio.run(web.unshackle_yaml(Request("open"))).text)
    assert opened["text"] == "directories: [cookies: x\n"


@pytest.mark.parametrize("broken", [False, True])
def test_mounted_multi_document_cdm_config_is_read_only(tmp_path, monkeypatch, broken):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    original = b"dl: {}\n---\n[\n" if broken else b"dl: {}\n---\nbrowse: {}\n"
    conf.write_bytes(original)
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_config_dir", str(tmp_path))
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [])
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "CDM_TESTS", tmp_path / "cdm-tests.json")
    cdm.add(tmp_path / "WVDs", tmp_path / "PRDs", "local.wvd", b"WVD")
    app = aiohttp_web.Application()
    app.router.add_get("/api/cdm", web.list_cdm)
    app.router.add_get("/api/cdm/routes", web.list_cdm_routes)
    app.router.add_post("/api/cdm/{action:route}", web.cdm_action)

    async def go():
        async with TestClient(TestServer(app)) as client:
            routes = await client.get("/api/cdm/routes")
            state = await client.get("/api/cdm")
            assert state.status == 200
            inventory = await state.json()
            if broken:
                error = "unshackle.yaml has a syntax error at line 4: fix it in Settings or in the file"
                assert routes.status == 400 and await routes.text() == error
                assert inventory["error"] == error
            else:
                error = cdm.UNSAFE_EDIT
                assert routes.status == 200, await routes.text()
                assert (await routes.json())["read_only"] is True
                assert inventory["read_only"] is True and "error" not in inventory
                assert [(device["name"], device["used_by"]) for device in inventory["devices"]] == [("local", [])]
            save = await client.post("/api/cdm/route", json={"service": "NF", "widevine": "local"})
            assert save.status == 400 and await save.text() == error

    asyncio.run(go())
    assert conf.read_bytes() == original


def test_a_devices_pane_change_keeps_unshackle_yaml_as_it_was_in_its_history(tmp_path, monkeypatch):
    # A remote CDM deleted from the Devices pane rewrites its block, comments included: the file before is kept
    web = reloaded_web(tmp_path, monkeypatch)
    folder = tmp_path / "unshackle"
    folder.mkdir()
    before = "remote_cdm:\n  - name: a\n    type: decrypt_labs\n  # - name: old\n  #   secret: keep-me\n"
    (folder / "unshackle.yaml").write_text(before)
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_config_dir", str(folder))
    monkeypatch.setattr(web, "cdm_state", lambda: {})

    class Request:
        match_info = {"action": "remote-delete"}
        async def json(self): return {"name": "a"}
    asyncio.run(web.cdm_action(Request()))
    assert "keep-me" not in (folder / "unshackle.yaml").read_text()
    assert [p.read_text() for p in web.CONFIG_HISTORY.glob("*.yaml")] == [before]

    # the history can't be written: the change is made all the same, the cache refreshed, and the log says so
    (folder / "unshackle.yaml").write_text(before)
    monkeypatch.setattr(web, "keep_unshackle_yaml", lambda old: (_ for _ in ()).throw(OSError("read-only")))
    configured = []
    monkeypatch.setattr(web.UNSHACKLE, "configure", lambda settings: configured.append(True))
    asyncio.run(web.cdm_action(Request()))
    assert configured == [True] and "keep-me" not in (folder / "unshackle.yaml").read_text()


def test_two_language_checks_asked_at_once_start_one_scan(tmp_path, monkeypatch):
    # Two tabs click Check while Sonarr's answer is on its way: one scan, not two on the same progress
    import threading
    web = reloaded_web(tmp_path, monkeypatch)
    gate, started = threading.Event(), []
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path: gate.wait(5))
    monkeypatch.setattr(web, "scan_languages", lambda: started.append(True))

    class Request:
        match_info = {"action": "start"}

    async def both():
        first = asyncio.create_task(web.languages_action(Request()))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(web.languages_action(Request()))
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.gather(first, second)
    asyncio.run(both())
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(1)
    assert started == [True]


def test_a_language_check_sonarr_refuses_can_be_asked_again(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web.sonarr_sync, "sonarr_get", lambda path: (_ for _ in ()).throw(web.requests.ConnectionError("down")))

    class Request:
        match_info = {"action": "start"}
    with pytest.raises(web.web.HTTPBadGateway):
        asyncio.run(web.languages_action(Request()))
    assert web.language_scan["running"] is False


def test_interface_audit_error_messages_and_legacy_backup_names(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    msg = web.sonarr_unreachable(RuntimeError("timed out"))
    assert "Can't reach Sonarr" in msg and "timed out" in msg and "Settings › Connections › Sonarr" in msg
    assert web.BACKUP_NAME.match("downstream-2026-10-06-0900.yaml")
    assert web.BACKUP_NAME.match("unshacklarr-2026-10-06-0900.yaml")
    assert "Reload the page" in web.UNKNOWN_JOB and "Reload the page" in web.JOB_OVER and "Reload the page" in web.UNKNOWN_DOWNLOAD
    assert "sign in" in web.ALREADY_SET_UP.lower() and "startup log" in web.WRONG_SETUP_CODE


def test_download_admits_once_before_starting_worker(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    started = []

    def run(ids, *, batch, **kwargs):
        record, = web.sonarr_sync.job_store().load()
        assert record.id == batch
        assert [child.request.sonarr_episode_id for child in record.children] == ids == [2, 1]
        assert all(child.attempt_job_id is None for child in record.children)
        started.append(batch)

    monkeypatch.setattr(web, "run_sync", run)

    class Request:
        async def json(self):
            return {"episodeIds": [2, 1, 2]}

    async def check():
        added = json.loads((await web.download(Request())).text)
        duplicate = json.loads((await web.download(Request())).text)
        assert started == [added["job_id"]]
        assert added == {"running": True, "outcome": "added", "job_id": started[0]}
        assert duplicate == {**added, "outcome": "already_queued"}

    asyncio.run(check())


@pytest.mark.parametrize(("persisted", "corrupt", "expected"), [
    (True, False, "added"), (False, False, "timeout"), (False, True, "reconciliation_failed"),
])
def test_admission_timeout_reconciles_with_durable_request(tmp_path, monkeypatch, persisted, corrupt, expected):
    from unshacklarr import jobs
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kwargs: started.append(kwargs["batch"]))
    admit = jobs.JobStore.admit

    def lost_response(store, request, **kwargs):
        if persisted:
            assert isinstance(admit(store, request, **kwargs), jobs.Added)
        elif corrupt:
            store.path.write_text("corrupt")
        raise TimeoutError

    monkeypatch.setattr(jobs.JobStore, "admit", lost_response)

    class Request:
        async def json(self):
            return {"episodeIds": [1]}

    if persisted:
        response = asyncio.run(web.download(Request()))
        assert json.loads(response.text) == {"running": True, "outcome": expected, "job_id": started[0]}
        assert len(started) == 1
    else:
        with pytest.raises(web.web.HTTPException) as refusal:
            asyncio.run(web.download(Request()))
        assert refusal.value.headers["X-Admission-Code"] == expected
        assert refusal.value.headers["X-Admission-Outcome"] == "refused"
        assert refusal.value.text and started == []


def test_admission_refuses_invalid_episode_ids_and_redacts_upstream_error(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web, "run_sync", lambda *args, **kwargs: pytest.fail("Refusal started a worker"))
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "Cannot access https://alice:fixture@provider.invalid/title")

    class Request:
        def __init__(self, ids):
            self.ids = ids

        async def json(self):
            return {"episodeIds": self.ids}

    for value in (1, "1", [True], [0], [], [1]):
        with pytest.raises(web.web.HTTPBadRequest) as refusal:
            asyncio.run(web.download(Request(value)))
        assert refusal.value.text
        assert "fixture" not in refusal.value.text
        assert refusal.value.headers["X-Admission-Outcome"] == "refused"
    assert not web.sonarr_sync.JOBS_FILE.exists()


def review_download_setup(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    monkeypatch.setattr(web, "still_on_serve", lambda ids, name: "")
    return web


def review_download_request(*ids):
    from types import SimpleNamespace

    return SimpleNamespace(json=AsyncMock(return_value={"episodeIds": list(ids)}))


def test_review_timeout_cannot_leave_a_late_job(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    entered, release, reconciling = threading.Event(), threading.Event(), threading.Event()
    read = jobs._read_bytes
    reconcile = jobs.JobStore.reconcile_admission
    reads = 0
    monkeypatch.setattr(web, "ADMISSION_TIMEOUT", 0.05)
    monkeypatch.setattr(web, "run_sync", lambda *args, **kw: pytest.fail("Worker started"))

    def blocked_before_write(path):
        nonlocal reads
        raw = read(path)
        reads += 1
        if reads == 2:
            entered.set()
            assert release.wait(2)
        return raw

    def reconcile_after_timeout(store, normalized, **kwargs):
        reconciling.set()
        return reconcile(store, normalized, **kwargs)

    monkeypatch.setattr(jobs, "_read_bytes", blocked_before_write)
    monkeypatch.setattr(jobs.JobStore, "reconcile_admission", reconcile_after_timeout)

    async def request():
        task = asyncio.create_task(web.download(review_download_request(1)))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert await asyncio.to_thread(reconciling.wait, 2)
            completed_while_locked = task.done()
        finally:
            release.set()
        with pytest.raises(web.web.HTTPGatewayTimeout):
            await task
        assert not completed_while_locked

    asyncio.run(request())
    assert web.sonarr_sync.job_store().load() == ()


def test_review_capacity_reserves_last_slot_and_allows_duplicate(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    limit = web.ASKED_AT_ONCE
    sync.running_jobs.update({str(i): {} for i in range(limit - 1)})
    entered, release = threading.Event(), threading.Event()
    started = []

    def start(ids, *, batch, **kw):
        started.append(ids)
        if ids == [1]:
            entered.set()
            assert release.wait(2)
        with sync.jobs_lock:
            sync.running_jobs[batch] = {}

    monkeypatch.setattr(web, "run_sync", start)

    async def request():
        first = asyncio.create_task(web.download(review_download_request(1)))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            with pytest.raises(web.web.HTTPTooManyRequests):
                await web.download(review_download_request(2))
        finally:
            release.set()
            await first
        assert started == [[1]]
        duplicate = await web.download(review_download_request(1))
        assert json.loads(duplicate.text)["outcome"] == "already_queued"

    asyncio.run(request())
    assert len(jobs.JobStore(sync.JOBS_FILE).load()) == 1


def test_review_invalid_migration_refuses_http_and_background(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    original = b"invalid queue"
    sync.QUEUE_FILE.write_bytes(original)
    monkeypatch.setattr(sync, "main", lambda *a, **kw: pytest.fail("Worker started"))
    with pytest.raises(web.web.HTTPServiceUnavailable) as refusal:
        asyncio.run(web.download(review_download_request(1)))
    assert refusal.value.headers["X-Admission-Outcome"] == "refused" and refusal.value.text
    assert isinstance(web.run_sync([1], kind="upgrade"), jobs.Refused)
    assert not sync.JOBS_FILE.exists() and sync.QUEUE_FILE.read_bytes() == original


def test_review_background_run_migrates_before_admitting(tmp_path, monkeypatch):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    batch = "20261021-121217-33d6d0"
    sync.QUEUE_FILE.write_text(json.dumps({batch: {"episodes": [7], "kind": "manual"}}))
    monkeypatch.setattr(sync, "main", lambda *a, **kw: None)
    thread = web.run_sync([1])
    assert isinstance(thread, threading.Thread)
    thread.join()
    assert [job.children[0].request.sonarr_episode_id for job in sync.job_store().load()] == [7, 1]


def test_review_stop_marks_a_parked_run(tmp_path, monkeypatch):
    from types import SimpleNamespace

    web = reloaded_web(tmp_path, monkeypatch)
    batch = "20261021-121217-33d6d0"
    run_id = "parked"
    monkeypatch.setattr(web, "run_cards", lambda: [
        {"id": run_id, "batch": batch, "outcome": "running", "step": "queued"},
    ])
    asyncio.run(web.stop_job(SimpleNamespace(match_info={"batch": batch})))
    assert run_id in web.sonarr_sync.stop_waiting


def test_review_unqueue_does_store_work_off_the_event_loop(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    caller = threading.get_ident()

    def take_out(episode_id):
        assert threading.get_ident() != caller
        return {"episodeId": episode_id}

    monkeypatch.setattr(web.sonarr_sync, "take_out", take_out)
    monkeypatch.setattr(web.sonarr_sync, "cancel_queued", lambda card: None)
    request = SimpleNamespace(match_info={"episode_id": "1"})
    assert asyncio.run(web.unqueue(request)).status == 200


@pytest.mark.parametrize(("case", "expected"), [
    ("exact", "already_queued"), ("overlap", "partial_overlap"),
    ("failed", "active_failed_child"), ("new", "still_on_serve"),
])
@pytest.mark.parametrize("gate", ["serve", "cdm"])
def test_review_durable_admission_precedes_new_job_checks(tmp_path, monkeypatch, case, expected, gate):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    store = web.sonarr_sync.job_store()
    batch = "20261021-121217-33d6d0"
    request = web.download_request([1, 2], "", "manual", False, None)
    assert store.admit(request, job_id=batch, paused=True) == jobs.Added(batch)
    if case == "failed":
        store.fail_child(batch, request.items[0].id, jobs.FailureClassification("child", "download"))
    checks = []

    def refuse(ids, *_):
        checks.append(ids)
        return "Serve has an unconfirmed attempt" if gate == "serve" else "Provider has no CDM"

    monkeypatch.setattr(web, "still_on_serve" if gate == "serve" else "cdm_refusal", refuse)
    monkeypatch.setattr(web, "run_sync", lambda *a, **kw: pytest.fail("Worker started"))
    ids = {"exact": [1, 2], "overlap": [2, 3], "failed": [1], "new": [3]}[case]
    if expected == "already_queued":
        response = asyncio.run(web.download(review_download_request(*ids)))
        assert response.status == 200
        assert json.loads(response.text) == {"running": True, "outcome": expected, "job_id": batch}
    else:
        status = web.web.HTTPBadRequest if case == "new" and gate == "cdm" else web.web.HTTPConflict
        with pytest.raises(status) as refusal:
            asyncio.run(web.download(review_download_request(*ids)))
        assert refusal.value.headers["X-Admission-Code"] == ("invalid_request" if status == web.web.HTTPBadRequest else expected)
    assert checks == ([ids] if case == "new" else [])


@pytest.mark.parametrize("case", ["added", "exact", "overlap", "failed", "no_cdm"])
def test_v1_download_returns_durable_admission_before_checking_cdm(tmp_path, monkeypatch, case):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    started = []
    monkeypatch.setattr(sync, "main", lambda ids, **kwargs: started.append((ids, kwargs["batch"])))
    if case != "added":
        monkeypatch.setattr(web, "cdm_refusal", lambda ids: "Provider has no CDM")
    if case in ("exact", "overlap", "failed"):
        prior = web.download_request([1, 2], "", "manual", False, None)
        assert store.admit(prior, job_id=batch, paused=True) == jobs.Added(batch)
        if case == "failed":
            store.fail_child(batch, prior.items[0].id, jobs.FailureClassification("child", "download"))
    ids = {"added": [1, 2], "exact": [1, 2], "overlap": [2, 3], "failed": [1], "no_cdm": [3]}[case]
    request = review_download_request(*ids)

    if case in ("added", "exact"):
        response = asyncio.run(web.v1_start_download(request))
        assert response.status == 200
        body = json.loads(response.text)
        if case == "added":
            record, = store.load()
            for thread in web.sync_threads:
                thread.join()
            assert started == [(ids, record.id)]
            assert body == {"queued": 2, "outcome": "added", "job_id": record.id}
        else:
            assert body == {"queued": 2, "outcome": "already_queued", "job_id": batch}
            assert not started
        return
    error = web.web.HTTPBadRequest if case == "no_cdm" else web.web.HTTPConflict
    with pytest.raises(error) as refusal:
        asyncio.run(web.v1_start_download(request))
    if case == "no_cdm":
        assert refusal.value.text == "Provider has no CDM"
        assert not store.load()
    else:
        codes = {"overlap": "partial_overlap", "failed": "active_failed_child"}
        assert refusal.value.headers["X-Admission-Code"] == codes[case]
    assert not started


@pytest.fixture
def grouped_v1_audio(tmp_path, monkeypatch):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    episodes = [
        {"id": 1, "hasFile": False},
        {"id": 2, "hasFile": True, "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "fre"}]}}},
    ]
    monkeypatch.setattr(sync, "sonarr_get", lambda *args, **kwargs: episodes)
    workers = []
    finished = threading.Event()

    def work(ids, **options):
        workers.append((ids, options["batch"]))
        finished.wait()

    monkeypatch.setattr(sync, "main", work)

    def submit():
        finished.clear()
        request = review_download_request(1, 2)
        request.json.return_value["audio"] = "fr"
        try:
            return asyncio.run(web.v1_start_download(request))
        finally:
            finished.set()
            for thread in web.sync_threads:
                thread.join()

    return web, sync.job_store(), workers, submit


@pytest.mark.parametrize("episode_ids", [(2,), (1, 2)], ids=["audio_only", "mixed"])
def test_v1_add_track_refuses_when_all_requested_workers_do_not_fit(tmp_path, monkeypatch, episode_ids):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setitem(sync.SETTINGS, "upgrade_mode", "add_track")
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    if len(episode_ids) == 1:
        monkeypatch.setitem(sync.running_jobs, "occupied", {})
    episodes = {1: {"id": 1, "hasFile": False}, 2: {"id": 2, "hasFile": True}}
    monkeypatch.setattr(sync, "sonarr_get", lambda *args, **kwargs: [episodes[i] for i in episode_ids])
    download_workers, audio_workers = [], []
    monkeypatch.setattr(sync, "main", lambda ids, **options: download_workers.append(ids))
    monkeypatch.setattr(web, "add_audio_soon", lambda ids, lang, **options: audio_workers.append((ids, lang)))
    request = review_download_request(*episode_ids)
    request.json.return_value["audio"] = "fr"

    with pytest.raises(web.web.HTTPTooManyRequests) as refusal:
        asyncio.run(web.v1_start_download(request))

    assert refusal.value.headers["X-Admission-Code"] == "capacity_full"
    assert store.load() == ()
    assert not download_workers and not audio_workers
    assert not sync.reserved_starts


def test_v1_add_track_persists_before_acknowledgment_and_deduplicates(tmp_path, monkeypatch):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setitem(sync.SETTINGS, "upgrade_mode", "add_track")
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    monkeypatch.setattr(sync, "sonarr_get", lambda *args, **kwargs: [{"id": 2, "hasFile": True}])
    entered, finish, fallback = threading.Event(), threading.Event(), threading.Event()
    workers = []

    def add_track(episode_id, language, anyway):
        workers.append(threading.current_thread())
        entered.set()
        assert finish.wait(2)
        return False

    monkeypatch.setattr(sync, "add_track", add_track)
    monkeypatch.setattr(sync, "main", lambda ids, **options: fallback.set())

    def submit():
        request = review_download_request(2)
        request.json.return_value["audio"] = "fr"
        return asyncio.run(web.v1_start_download(request))

    try:
        response = submit()
        assert response.status == 200
        job, = store.load()
        counts = {"queued": 1, "downloaded": 0, "replaced": 0, "audio_added": 1}
        assert json.loads(response.text) == {**counts, "outcome": "added", "job_id": job.id}
        assert job.request.effective_options == {"kind": "audio_add", "audio": "fr"}
        assert entered.wait(2)
        assert not sync.reserved_starts
        assert len(sync.running_jobs) == 1
        monkeypatch.setattr(web, "cdm_refusal", lambda ids: "Provider has no CDM")
        assert json.loads(submit().text) == {**counts, "outcome": "already_queued", "job_id": job.id}
    finally:
        finish.set()
        for worker in workers:
            worker.join(2)

    assert fallback.wait(2)
    job, = store.load()
    assert job.request.items[0].sonarr_episode_id == 2
    assert job.request.runtime_options()["item_options"] == {
        job.children[0].request.id: {"kind": "upgrade", "replace": True, "audio": "fr"}}


def audio_confirmation_setup(tmp_path, monkeypatch, episode_id, watched_language):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    episode = {"id": episode_id, "hasFile": True, "episodeFileId": 20, "seasonNumber": 1, "episodeNumber": episode_id,
               "series": {"tvdbId": 7, "title": "Show"}}
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    monkeypatch.setitem(sync.SETTINGS, "upgrade_mode", "add_track")
    monkeypatch.setitem(sync.SETTINGS, "add_track_other_source", "ask")
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [episode])
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST"}}})
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: (
        {"path": "/tv/Show/episode.mkv", "sceneName": "Show.S01E02.OTHER.WEB-DL"}
        if path == "episodefile/20" else [episode]))
    if watched_language is not None:
        sync.UPGRADES_FILE.write_text(json.dumps({str(episode_id): {"want": watched_language, "tvdb": 7}}))
    return web


@pytest.mark.parametrize("choice", ["add", "whole"])
@pytest.mark.parametrize(("episode_id", "watched_language"), [(2, "fr"), (1, None), (2, "en")])
def test_v1_audio_confirmation_survives_queue_restore(tmp_path, monkeypatch, choice, episode_id, watched_language):
    from aiohttp.test_utils import TestClient, TestServer

    web = audio_confirmation_setup(tmp_path, monkeypatch, episode_id, watched_language)
    sync = web.sonarr_sync
    store = sync.job_store()
    key = str(episode_id)
    url = f"/api/audio-upgrade/{episode_id}"
    attempted, audio_workers, downloads = [], [], []
    asked, answered = threading.Event(), threading.Event()
    add_track = sync.add_track
    requested_tracks, imports = [], []
    if watched_language == "en" and choice == "add":
        library = tmp_path / "episode.mkv"
        library.touch()
        output = tmp_path / "audio-add"
        monkeypatch.setattr(sync, "library_file", lambda _: library)
        monkeypatch.setattr(sync, "episode_folder", lambda _: output)
        monkeypatch.setattr(sync, "backend_for", lambda *_: SimpleNamespace(name="test"))
        monkeypatch.setattr(sync, "download_request", lambda *_: {})
        monkeypatch.setattr(sync, "duration_of", lambda _: 60.0)
        monkeypatch.setattr(sync, "mkv_tracks", lambda _: [{"type": "audio", "id": 0}])
        monkeypatch.setattr(sync, "notify", lambda *_: None)

        def download_audio(payload, run):
            requested_tracks.append(payload["a_lang"])
            (output / "audio.mka").touch()

        def join_audio(cmd, *args, **kwargs):
            (output / "episode.mkv.part").touch()
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(sync, "run_job_retrying", download_audio)
        monkeypatch.setattr(sync, "mkv_run", join_audio)
        monkeypatch.setattr(sync, "import_episode", lambda ep, out, *, replace: imports.append((ep["id"], replace)))

    def add_audio(episode_id, language, anyway):
        attempted.append((episode_id, language, anyway))
        audio_workers.append(threading.current_thread())
        if anyway:
            answered.set()
            return add_track(episode_id, language, anyway) if watched_language == "en" else True
        try:
            return add_track(episode_id, language, anyway)
        finally:
            asked.set()

    def download(ids, *, batch, kind, replace, audio, **options):
        downloads.append((ids, batch, kind, replace, audio))
        store.complete_child(batch, web.jobs.episode_item(None, ids[0]).id)

    monkeypatch.setattr(sync, "add_track", add_audio)
    monkeypatch.setattr(sync, "main", download)
    app = web.web.Application()
    app.router.add_post("/api/v1/downloads", web.v1_start_download)
    app.router.add_post("/api/audio-upgrade/{episode_id}", web.confirm_audio)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            body = {"episodeIds": [episode_id], "audio": "fr"}
            response = await client.post("/api/v1/downloads", json=body)
            assert response.status == 200
            admitted = await response.json()
            batch = admitted["job_id"]
            assert await asyncio.to_thread(asked.wait, 5)
            await asyncio.to_thread(audio_workers[0].join, 5)
            assert not audio_workers[0].is_alive()
            assert web.read_json(sync.UPGRADES_FILE, {}).get(key, {}).get("asked") or watched_language is None
            job = store.get_job(batch)
            assert job.children[0].state == "waiting"
            if watched_language is None:
                assert key not in web.read_json(sync.UPGRADES_FILE, {})
                assert job.request.runtime_options()["item_options"][job.children[0].request.id] == {
                    "kind": "audio_add", "audio": "fr", "asked": True}
            assert job.state in web.jobs.ACTIVE_JOB_STATES
            assert not sync.running_jobs and not sync.reserved_starts
            repeat = await client.post("/api/v1/downloads", json=body)
            assert repeat.status == 200
            assert await repeat.json() == {**admitted, "outcome": "already_queued"}

            assert await asyncio.to_thread(web.resume_queue) == 0
            assert store.get_job(batch).children[0].state == "waiting"
            assert attempted == [(episode_id, "fr", False)]
            assert not sync.running_jobs and not sync.reserved_starts

            sync.running_jobs["occupied"] = {}
            try:
                refused = await client.post(url, json={"choice": choice})
                assert refused.status == 429
                assert refused.headers["X-Admission-Code"] == "capacity_full"
                if watched_language is not None:
                    assert web.read_json(sync.UPGRADES_FILE, {})[key]["asked"]
                assert store.get_job(batch) == job
                assert not sync.reserved_starts
            finally:
                del sync.running_jobs["occupied"]

            answer = await client.post(url, json={"choice": choice})
            assert answer.status == 200
            assert await answer.json() == {"ok": True}
            if choice == "add":
                assert await asyncio.to_thread(answered.wait, 5)
            for worker in [*audio_workers, *web.sync_threads]:
                await asyncio.to_thread(worker.join, 5)
                assert not worker.is_alive()
            finished, = store.load()
            assert finished.id == batch
            assert finished.children[0].id == job.children[0].id
            assert finished.children[0].state == finished.state == "completed"
            assert web.read_json(sync.UPGRADES_FILE, {}).get(key, {}) == (
                {} if watched_language is None else {"want": watched_language, "tvdb": 7})
            assert not sync.running_jobs and not sync.reserved_starts
            if choice == "add":
                assert attempted == [(episode_id, "fr", False), (episode_id, "fr", True)]
                assert not downloads
                if watched_language == "en":
                    assert requested_tracks == [["fr"]]
                    assert imports == [(episode_id, True)]
            else:
                assert attempted == [(episode_id, "fr", False)]
                assert downloads == [([episode_id], batch, "upgrade", True, "fr")]
                assert finished.request.options_for_item(finished.children[0].request.id) == {
                    "kind": "upgrade", "replace": True, "audio": "fr"}

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", ["stop", "unqueue", "delete"])
@pytest.mark.parametrize("watched_language", ["en", None])
def test_v1_audio_cancellation_dismisses_confirmation(tmp_path, monkeypatch, cancel, watched_language):
    from aiohttp.test_utils import TestClient, TestServer

    web = audio_confirmation_setup(tmp_path, monkeypatch, 1, watched_language)
    sync = web.sonarr_sync
    store = sync.job_store()
    prompted = threading.Event()
    workers = []
    episode_lookup = sync.chosen_episodes

    def find_episode(ids):
        workers.append(threading.current_thread())
        prompted.set()
        return episode_lookup(ids)

    monkeypatch.setattr(sync, "chosen_episodes", find_episode)
    app = web.web.Application()
    app.router.add_post("/api/v1/downloads", web.v1_start_download)
    app.router.add_post("/api/audio-upgrade/{episode_id}", web.confirm_audio)
    app.router.add_post("/api/jobs/{batch}/stop", web.stop_job)
    app.router.add_post("/api/unqueue/{episode_id}", web.unqueue)
    app.router.add_delete("/api/jobs/{batch}", web.delete_job)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/v1/downloads", json={"episodeIds": [1], "audio": "fr"})
            assert response.status == 200
            batch = (await response.json())["job_id"]
            assert await asyncio.to_thread(prompted.wait, 5)
            await asyncio.to_thread(workers[0].join, 5)
            assert not workers[0].is_alive()
            action, = [i["action"] for i in web.read_json(sync.INBOX_FILE, {})["items"]]
            assert action["id"] == "audio:1" and not action.get("done")

            if cancel == "delete":
                job = store.get_job(batch)
                store.cancel_child(batch, job.children[0].id)
                sync.RUNS_DIR.mkdir(exist_ok=True)
                (sync.RUNS_DIR / "cancelled.json").write_text(json.dumps({
                    "id": "cancelled", "batch": batch, "episodeId": 1, "outcome": "cancelled", "ended": "2026-11-26"}))
                assert (await client.delete(f"/api/jobs/{batch}")).status == 200
            else:
                url = f"/api/jobs/{batch}/stop" if cancel == "stop" else "/api/unqueue/1"
                assert (await client.post(url)).status == 200
            child = store.get_job(batch).children[0]
            assert child.state in ("cancelled", "stopped")
            action, = [i["action"] for i in web.read_json(sync.INBOX_FILE, {})["items"]]
            assert action["id"] == "audio:1" and action.get("done")
            started = []
            monkeypatch.setattr(web, "run_sync", lambda *args, **kwargs: started.append("whole"))
            monkeypatch.setattr(sync, "add_track", lambda *args: started.append("add"))
            for choice in ("whole", "add"):
                response = await client.post("/api/audio-upgrade/1", json={"choice": choice})
                assert response.status == 404
                assert await response.text() == "That episode no longer waits for an answer"
            assert not started
            assert not web.read_json(sync.UPGRADES_FILE, {}).get("1", {}).get("asked")

    asyncio.run(scenario())


@pytest.mark.parametrize("choice", ["add", "whole"])
@pytest.mark.parametrize("watched", [True, False])
def test_v1_audio_confirmation_during_the_audio_pass(tmp_path, monkeypatch, choice, watched):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    monkeypatch.setitem(sync.SETTINGS, "upgrade_mode", "add_track")
    monkeypatch.setattr(sync, "sonarr_get", lambda *args, **kwargs: [{"id": i, "hasFile": True} for i in (1, 2)])
    if watched:
        sync.UPGRADES_FILE.write_text(json.dumps({"1": {"want": "fr"}}))
    prompted, proceed = threading.Event(), threading.Event()
    attempted, workers, downloaded = [], [], []

    def add_track(episode_id, language, anyway):
        attempted.append((episode_id, language, anyway))
        if episode_id == 1 and not anyway:
            workers.append(threading.current_thread())
            episode = {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "series": {"title": "Show"}}
            sync.ask_audio(episode, {"service": "TEST"}, language, {"path": "/tv/episode.mkv"})
            prompted.set()
            assert proceed.wait(5)
        return True

    def download(ids, *, batch, kind, replace, audio, **options):
        downloaded.append((ids, batch, kind, replace, audio))
        for episode_id in ids:
            store.complete_child(batch, web.jobs.episode_item(None, episode_id).id)

    monkeypatch.setattr(sync, "add_track", add_track)
    monkeypatch.setattr(sync, "main", download)
    request = review_download_request(1, 2)
    request.json.return_value["audio"] = "fr"
    response = asyncio.run(web.v1_start_download(request))
    batch = json.loads(response.text)["job_id"]
    try:
        assert prompted.wait(5)
        request = SimpleNamespace(match_info={"episode_id": "1"}, json=AsyncMock(return_value={"choice": choice}))
        assert asyncio.run(web.confirm_audio(request)).status == 200
        job = store.get_job(batch)
        assert job.children[0].state == "waiting"
        options = {"kind": "audio_add", "audio": "fr", "anyway": True} if choice == "add" else {
            "kind": "upgrade", "replace": True, "audio": "fr"}
        assert job.request.runtime_options()["item_options"] == {job.children[0].request.id: options}
        assert list(sync.running_jobs) == [batch]
        assert not sync.reserved_starts
    finally:
        proceed.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
        for worker in web.sync_threads:
            worker.join(5)
            assert not worker.is_alive()

    assert store.get_job(batch).state == "completed"
    assert not sync.running_jobs and not sync.reserved_starts
    if choice == "add":
        assert attempted == [(1, "fr", False), (2, "fr", False), (1, "fr", True)]
        assert not downloaded
    else:
        assert attempted == [(1, "fr", False), (2, "fr", False)]
        assert downloaded == [([1], batch, "upgrade", True, "fr")]


def test_confirm_watched_audio_whole_keeps_language_on_admission_and_restore(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    sync.UPGRADES_FILE.write_text(json.dumps({"1": {"want": "fr", "asked": True}}))
    assert not sync.JOBS_FILE.exists()
    worker = Mock()
    monkeypatch.setattr(sync, "main", worker)
    app = web.web.Application()
    app.router.add_post("/api/audio-upgrade/{episode_id}", web.confirm_audio)

    async def confirm():
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/audio-upgrade/1", json={"choice": "whole"})
            assert response.status == 200

    asyncio.run(confirm())
    for thread in web.sync_threads:
        thread.join(5)
        assert not thread.is_alive()
    job, = store.load()
    assert worker.call_count == 1 and worker.call_args.args == ([1],)
    assert worker.call_args.kwargs["audio"] == "fr"
    assert worker.call_args.kwargs["batch"] == job.id
    assert job.request.runtime_options() == {"kind": "upgrade", "replace": True, "audio": "fr"}

    restored = Mock(return_value=None)
    monkeypatch.setattr(web, "run_sync", restored)
    assert web.resume_queue() == 1
    assert restored.call_count == 1 and restored.call_args.args == ([1],)
    assert restored.call_args.kwargs["batch"] == job.id
    assert restored.call_args.kwargs["kind"] == "upgrade"
    assert restored.call_args.kwargs["audio"] == "fr"
    assert "after" not in restored.call_args.kwargs


def test_restore_audio_batch_runs_only_unblocked_and_confirmed_children(tmp_path, monkeypatch):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    request = web.download_request([1, 2, 3, 4, 5], "", "audio_add", False, None, audio="fr")
    batch = store.admit(request).job_id
    assert store.stage_confirmed_audio(batch, 3, "fr")
    assert store.stage_confirmed_audio(batch, 5, "de")
    assert store.stage_audio_fallback(batch, [4, 5]) == [4, 5]
    sync.UPGRADES_FILE.write_text(json.dumps({str(i): {"want": "en", "asked": "pending"} for i in (1, 3, 4, 5)}))
    attempted, workers, downloaded = [], [], []
    started = threading.Event()

    def add_track(episode_id, language, anyway):
        attempted.append((episode_id, language, anyway))
        workers.append(threading.current_thread())
        started.set()
        return True

    def download(ids, *, batch, kind, replace, audio, **options):
        downloaded.append((ids, batch, kind, replace, audio))
        for episode_id in ids:
            store.complete_child(batch, web.jobs.episode_item(None, episode_id).id)

    monkeypatch.setattr(sync, "add_track", add_track)
    monkeypatch.setattr(sync, "main", download)
    assert web.resume_queue() == 4
    assert started.wait(5)
    workers[0].join(5)
    assert not workers[0].is_alive()
    for worker in web.sync_threads:
        worker.join(5)
        assert not worker.is_alive()

    job = store.get_job(batch)
    assert [child.state for child in job.children] == ["waiting", "completed", "completed", "completed", "completed"]
    assert attempted == [(2, "fr", False), (3, "fr", True)]
    assert downloaded == [([4], batch, "upgrade", True, "fr"), ([5], batch, "upgrade", True, "de")]
    assert web.read_json(sync.UPGRADES_FILE, {}) == {
        "1": {"want": "en", "asked": "pending"}, "3": {"want": "en"}, "4": {"want": "en"}, "5": {"want": "en"}}
    assert not sync.running_jobs and not sync.reserved_starts


def test_v1_add_track_stop_cancels_pending_episodes_and_prevents_fallback(tmp_path, monkeypatch):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setitem(sync.SETTINGS, "upgrade_mode", "add_track")
    monkeypatch.setattr(sync, "sonarr_get", lambda *a, **kw: [{"id": i, "hasFile": True} for i in (1, 2)])
    entered, release = threading.Event(), threading.Event()
    attempted, fallback, workers = [], [], []

    def add_track(episode_id, *_):
        attempted.append(episode_id)
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(sync, "add_track", add_track)
    monkeypatch.setattr(sync, "main", lambda ids, **kw: fallback.extend(ids))
    sync.pause_all()
    request = review_download_request(1, 2)
    request.json.return_value["audio"] = "fr"
    response = asyncio.run(web.v1_start_download(request))
    batch = json.loads(response.text)["job_id"]
    store = sync.job_store()
    try:
        assert store.get_job(batch).state == "paused"
        assert not attempted
        sync.resume_all()
        assert entered.wait(5)
        assert asyncio.run(web.stop_job(SimpleNamespace(match_info={"batch": batch}))).status == 200
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    assert attempted == [1]
    assert not fallback
    assert store.get_job(batch).state == "cancelled"
    assert not sync.running_jobs and not sync.reserved_starts


@pytest.mark.parametrize("competing", [False, True], ids=["grouped", "competing-request"])
def test_v1_add_track_hands_off_both_whole_episode_fallbacks(tmp_path, monkeypatch, competing):
    from aiohttp.test_utils import TestClient, TestServer

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    key = web.secrets.token_urlsafe()
    config = web.read_config()
    config["auth"].update(password=web.hash_password(key), api_key=hashlib.sha256(key.encode()).hexdigest())
    web.write_config(config)
    monkeypatch.setitem(sync.SETTINGS, "upgrade_mode", "add_track")
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    monkeypatch.setattr(sync, "sonarr_get", lambda *a, **kw: [{"id": i, "hasFile": True} for i in (1, 2)])
    audio_started, entering_handoff, continue_handoff, finish_download = (threading.Event() for _ in range(4))
    audio_attempts, audio_workers, downloads = [], [], []

    def add_track(episode_id, language, anyway):
        audio_attempts.append((episode_id, language, anyway))
        audio_workers.append(threading.current_thread())
        audio_started.set()
        return False

    def download(ids, *, batch, replace, audio, **options):
        downloads.append((ids, batch, replace, audio))
        entering_handoff.set()
        assert continue_handoff.wait(5)
        assert finish_download.wait(5)

    monkeypatch.setattr(sync, "add_track", add_track)
    monkeypatch.setattr(sync, "main", download)

    async def submit():
        async with TestClient(TestServer(web.app)) as client:
            headers = {web.API_KEY_HEADER: key}
            response = await client.post("/api/v1/downloads", json={"episodeIds": [1, 2], "audio": "fr"}, headers=headers)
            assert response.status == 200
            body = await response.json()
            assert body == {"queued": 2, "downloaded": 0, "replaced": 0, "audio_added": 2,
                            "outcome": "added", "job_id": store.load()[0].id}
            assert await asyncio.to_thread(audio_started.wait, 5)
            if competing:
                assert await asyncio.to_thread(entering_handoff.wait, 5)
                monkeypatch.setattr(web, "cdm_refusal", lambda ids: "Provider has no CDM")
                repeat = await client.post("/api/v1/downloads", json={"episodeIds": [1, 2], "audio": "fr"}, headers=headers)
                assert repeat.status == 200
                assert await repeat.json() == {**body, "outcome": "already_queued"}
                monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
                other = await client.post("/api/v1/downloads", json={"episodeIds": [3]}, headers=headers)
                return other.status, other.headers.get("X-Admission-Code")

    try:
        try:
            refusal = asyncio.run(submit())
        finally:
            continue_handoff.set()
            if audio_workers:
                audio_workers[0].join(5)
                assert not audio_workers[0].is_alive()
    finally:
        finish_download.set()
        for worker in web.sync_threads:
            worker.join(5)
            assert not worker.is_alive()

    if competing:
        assert refusal == (429, "capacity_full")
    assert audio_attempts == [(1, "fr", False), (2, "fr", False)]
    job, = store.load()
    assert [child.request.sonarr_episode_id for child in job.children] == [1, 2]
    assert job.request.runtime_options()["item_options"] == {
        child.request.id: {"kind": "upgrade", "replace": True, "audio": "fr"} for child in job.children
    }
    assert downloads == [([1, 2], job.id, True, "fr")]
    assert not sync.running_jobs and not sync.reserved_starts


@pytest.mark.parametrize(("checkpoint", "waiting"), [("admission", [1, 2]), ("partial", [2]), ("handoff", [1, 2])])
def test_v1_add_track_resumes_after_process_exit(tmp_path, monkeypatch, checkpoint, waiting):
    import subprocess
    import sys
    from pathlib import Path

    web = review_download_setup(tmp_path, monkeypatch)
    script = """
import asyncio
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

from unshacklarr import sync, web

checkpoint = sys.argv[1]
acknowledged = threading.Event()
sync.SETTINGS["upgrade_mode"] = "add_track"
sync.sonarr_get = lambda *args, **kwargs: [{"id": i, "hasFile": True} for i in (1, 2)]
web.cdm_refusal = lambda ids: ""
web.still_on_serve = lambda ids, name: ""

def add_track(episode_id, *_):
    assert acknowledged.wait(5)
    if checkpoint == "admission" or (checkpoint == "partial" and episode_id == 2):
        os._exit(0)
    return checkpoint == "partial"

sync.add_track = add_track
sync.main = lambda *args, **kwargs: os._exit(0)
request = SimpleNamespace(json=AsyncMock(return_value={"episodeIds": [1, 2], "audio": "fr"}))
response = asyncio.run(web.v1_start_download(request))
assert response.status == 200
print(response.text, flush=True)
acknowledged.set()
threading.Event().wait(5)
raise AssertionError("Crash checkpoint did not run")
"""
    process = subprocess.run([sys.executable, "-c", script, checkpoint], capture_output=True, text=True, timeout=15)
    assert process.returncode == 0, process.stdout + process.stderr
    sync = web.sonarr_sync
    store = sync.job_store()
    record, = store.load()
    assert json.loads(process.stdout.splitlines()[0])["job_id"] == record.id
    assert [child.request.sonarr_episode_id for child in record.children if child.state == "waiting"] == waiting
    attempted, downloaded, imported, workers = [], [], [], []
    finished = threading.Event()

    def add_track(episode_id, language, _):
        workers.append(threading.current_thread())
        attempted.append((episode_id, language))
        finished.set()
        return True

    def submit_download(payload):
        downloaded.append(payload)
        output = Path(payload["output_dir"])
        output.mkdir(exist_ok=True)
        (output / "episode.mkv").touch()
        return f"download-{len(downloaded)}"

    def download_request(show, _config, episode, out, _backend):
        assert show["asked_audio"] == "fr"
        return {"service": "TEST", "title_id": "show", "output_dir": str(out), "wanted": [episode]}

    def list_tracks(method, path, **_):
        assert (method, path) == ("POST", "/api/list-tracks")
        return {"episodes": [{"audio": [{"language": "fr"}]}]}

    backend = SimpleNamespace(name="", download=submit_download, call=list_tracks,
                              job=lambda _: {"status": "completed", "output_files": ["episode.mkv"]})
    episodes = [{"id": i, "seriesId": 7, "seasonNumber": 1, "episodeNumber": i, "hasFile": True,
                 "series": {"tvdbId": 7, "title": "Show"}} for i in [1, 2]]
    config = {"series": {7: {"service": "TEST", "title": "https://example.com/show"}}}
    monkeypatch.setattr(sync, "read_file", lambda: config)
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep for ep in episodes if ep["id"] in ids])
    monkeypatch.setattr(sync, "backend_named", lambda _: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_: backend)
    monkeypatch.setattr(sync, "download_request", download_request)
    monkeypatch.setattr(sync, "episode_folder", lambda ep: tmp_path / str(ep["id"]))
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace: imported.append((ep["id"], replace)))
    for operation in ("apply_ladder", "free_space_problem", "library_space_problem", "finalize", "check_audio",
                      "check_subs", "lacks_preferred", "note_upgrade", "after_download", "notify_series",
                      "setup_of", "by_title", "fallback_show", "wrong_number"):
        monkeypatch.setattr(sync, operation, lambda *args, **kwargs: None)

    monkeypatch.setattr(sync, "add_track", add_track)
    assert web.resume_queue() == len(waiting)
    if checkpoint != "handoff":
        assert finished.wait(5)
    for worker in [*workers, *web.sync_threads]:
        worker.join(5)
        assert not worker.is_alive()
    if checkpoint == "handoff":
        assert [payload["wanted"] for payload in downloaded] == [["S01E01"], ["S01E02"]]
        assert imported == [(1, True), (2, True)]
        assert not attempted
    else:
        assert attempted == [(episode_id, "fr") for episode_id in waiting]
        assert not downloaded
    assert store.get_job(record.id).state == "completed"
    assert not sync.running_jobs and not sync.reserved_starts


@pytest.mark.parametrize("existing", [None, 1, 2])
def test_v1_grouped_audio_returns_every_durable_outcome(grouped_v1_audio, monkeypatch, existing):
    from unshacklarr import jobs

    web, store, workers, submit = grouped_v1_audio
    if existing is not None:
        prior = web.download_request([existing], "", "manual", existing == 2, None, audio="fr")
        assert isinstance(store.admit(prior), jobs.Added)
        monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    counts = {"queued": 2, "downloaded": 1, "replaced": 1, "audio_added": 0}
    response = submit()
    assert response.status == 200
    records = {job.request.items[0].sonarr_episode_id: job for job in store.load()}
    assert set(records) == {1, 2}
    job_ids = [records[episode].id for episode in (1, 2)]
    assert json.loads(response.text) == {
        **counts, "outcome": "added", "job_ids": job_ids,
        "jobs": [{"outcome": "already_queued" if episode == existing else "added", "job_id": job_id}
                 for episode, job_id in zip((1, 2), job_ids)],
    }
    assert sorted(workers) == [([episode], records[episode].id) for episode in (1, 2) if episode != existing]

    def refuse_cdm(ids):
        pytest.fail("Duplicate request checked CDM availability")

    for cdm_refusal in (lambda ids: "Provider has no CDM", refuse_cdm):
        monkeypatch.setattr(web, "cdm_refusal", cdm_refusal)
        workers.clear()
        response = submit()
        assert response.status == 200
        assert json.loads(response.text) == {
            **counts, "outcome": "already_queued", "job_ids": job_ids,
            "jobs": [{"outcome": "already_queued", "job_id": job_id} for job_id in job_ids],
        }
        assert store.load() == tuple(records.values())
        assert not workers


@pytest.mark.parametrize("case", ["partial_overlap", "active_failed_child", "capacity_full", "racing_overlap"])
def test_v1_grouped_audio_refusal_does_not_partially_admit(grouped_v1_audio, monkeypatch, case):
    from unshacklarr import jobs

    web, store, workers, submit = grouped_v1_audio
    competing = web.download_request([2, 3], "", "manual", True, None, audio="fr")
    if case == "capacity_full":
        monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    elif case == "racing_overlap":
        def race(ids):
            assert isinstance(store.admit(competing), jobs.Added)
            return ""

        monkeypatch.setattr(web, "cdm_refusal", race)
    else:
        result = store.admit(competing)
        assert isinstance(result, jobs.Added)
        if case == "active_failed_child":
            store.fail_child(result.job_id, competing.items[0].id, jobs.FailureClassification("child", "download"))
    before = store.load()

    error = web.web.HTTPTooManyRequests if case == "capacity_full" else web.web.HTTPConflict
    with pytest.raises(error) as refusal:
        submit()
    assert refusal.value.headers["X-Admission-Code"] == ("partial_overlap" if case == "racing_overlap" else case)
    if case == "racing_overlap":
        record, = store.load()
        assert record.request == competing
    else:
        assert store.load() == before
    assert not workers
    assert not web.sonarr_sync.reserved_starts


@pytest.mark.parametrize("activity", [False, True])
def test_activity_retry_repeats_the_existing_admission(tmp_path, monkeypatch, activity):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    store = web.sonarr_sync.job_store()
    started = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **_: started.append(ids))
    added = asyncio.run(web.download(review_download_request(1, 2)))
    batch = json.loads(added.text)["job_id"]
    store.fail_child(batch, jobs.episode_item(None, 1).id, jobs.FailureClassification("child", "manifest"))
    retry = review_download_request(1)
    retry.json.return_value.update(batch=batch, retry=True)
    assert json.loads(asyncio.run(web.download(retry)).text)["outcome"] == "added"

    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "Provider has no CDM")
    response = asyncio.run(web.download(retry if activity else review_download_request(1, 2)))
    assert response.status == 200
    assert json.loads(response.text) == {"running": True, "outcome": "already_queued", "job_id": batch}

    monkeypatch.setattr(web, "cdm_refusal", lambda ids: "")
    retry.json.return_value["replace"] = True
    with pytest.raises(web.web.HTTPConflict) as refusal:
        asyncio.run(web.download(retry))
    assert refusal.value.headers["X-Admission-Code"] == "retry_conflict"
    store.complete_child(batch, jobs.episode_item(None, 1).id)
    store.cancel_child(batch, jobs.episode_item(None, 2).id)
    retry.json.return_value.pop("replace")
    for ids in ([1], [2]):
        retry.json.return_value["episodeIds"] = ids
        with pytest.raises(web.web.HTTPConflict) as refusal:
            asyncio.run(web.download(retry))
        assert refusal.value.headers["X-Admission-Code"] == "retry_conflict"
    assert started == [[1, 2], [1]]


@pytest.mark.parametrize(("other_child_state", "code"), [
    ("completed", "partial_overlap"), ("failed", "active_failed_child"),
])
def test_activity_retry_refuses_overlap_with_another_active_job(tmp_path, monkeypatch, other_child_state, code):
    from aiohttp.test_utils import TestClient, TestServer

    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    batch, other = "20261021-121217-33d6d0", "20261021-121218-44d6d0"
    first = jobs.episode_item(None, 1)
    failure = jobs.FailureClassification("child", "download")
    assert store.admit(web.download_request([1], "", "manual", False, None), job_id=batch) == jobs.Added(batch)
    failed = store.fail_child(batch, first.id, failure)
    assert store.admit(web.download_request([1, 2], "", "manual", False, None), job_id=other) == jobs.Added(other)
    active = (store.complete_child(other, first.id) if other_child_state == "completed"
              else store.fail_child(other, first.id, failure))
    assert [child.state for child in active.children] == [other_child_state, "waiting"]
    worker = Mock()
    reserve = Mock(wraps=sync.reserve_start)
    monkeypatch.setattr(web, "run_sync", worker)
    monkeypatch.setattr(sync, "reserve_start", reserve)
    app = web.web.Application()
    app.router.add_post("/api/download", web.download)

    async def retry():
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/download", json={"episodeIds": [1], "batch": batch, "retry": True})
            assert response.status == 409
            assert response.headers["X-Admission-Code"] == code
            assert other in await response.text()

    asyncio.run(retry())
    assert failed.children[0].state == "failed"
    assert store.load() == (failed, active)
    reserve.assert_not_called()
    worker.assert_not_called()


@pytest.mark.parametrize("route", ["stop_job", "job_options", "pause_job", "delete_job", "requeue", "download"])
def test_review_http_constructs_job_store_off_loop(tmp_path, monkeypatch, route):
    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    caller = threading.get_ident()
    constructor_threads = []
    job_store = sync.job_store
    batch = "20261021-121217-33d6d0"
    run_id = "20261021-121219-000001-111-S02E05"

    def tracked_store():
        constructor_threads.append(threading.get_ident())
        return job_store()

    monkeypatch.setattr(sync, "job_store", tracked_store)
    monkeypatch.setattr(web, "run_sync", lambda *a, **kw: None)
    monkeypatch.setattr(web, "forget_runs", lambda *a: 1)
    sync.running_jobs[batch] = {}
    sync.RUNS_DIR.mkdir(exist_ok=True)
    (sync.RUNS_DIR / f"{run_id}.json").write_text(json.dumps({"id": run_id, "outcome": "cancelled", "episodeId": 1, "batch": batch}))
    body = {"episodeIds": [1], "batch": batch, "run": run_id}
    request = SimpleNamespace(match_info={"batch": batch, "episode_id": "1", "action": "pause"}, method="GET",
                              json=AsyncMock(return_value=body))
    assert asyncio.run(getattr(web, route)(request)).status == 200
    assert constructor_threads and caller not in constructor_threads


@pytest.mark.parametrize("lookup", ["matched", "missing", "unreachable"])
def test_review_stop_resolves_submission_written_during_cancellation(tmp_path, monkeypatch, lookup):
    from datetime import datetime, timezone

    from unshacklarr import jobs

    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    request = web.download_request([1, 2], "", "manual", False, None)
    store.admit(request, job_id=batch)
    first, second = request.items
    now = datetime.now(timezone.utc)
    store.start_child_attempt(batch, first.id, "registered", backend="serve")
    submission = jobs.Submission("serve", "RTLP", "show", str(tmp_path), ("S02E05",), now)
    cancelled = []

    def cancel(attempt_id):
        cancelled.append(attempt_id)
        if attempt_id == "registered":
            store.stop_child(batch, first.id)
            store.set_child_submission(batch, second.id, submission)

    def attempts():
        if lookup == "unreachable":
            raise sync.UnshackleError("Serve unavailable")
        if lookup == "missing":
            return []
        return [{"service": "RTLP", "title_id": "show", "job_id": "pending", "created_time": now.isoformat()}]

    backend = SimpleNamespace(cancel=cancel, jobs=attempts, job=lambda _: {
        "status": "queued", "parameters": {"wanted": ["S02E05"], "output_dir": str(tmp_path)},
    })
    monkeypatch.setattr(sync, "backend_named", lambda _: backend)
    monkeypatch.setattr(web, "run_cards", lambda: [
        {"id": "running", "batch": batch, "outcome": "running", "step": "downloading",
         "episodeId": 1, "job_id": "registered", "backend": "serve"},
    ])
    stop = SimpleNamespace(match_info={"batch": batch})
    if lookup == "unreachable":
        with pytest.raises(web.web.HTTPBadGateway) as refusal:
            asyncio.run(web.stop_job(stop))
        assert refusal.value.text == "Unshackle did not confirm the download stopped"
        assert cancelled == ["registered"]
        updated = store.get_job(batch)
        assert updated.children[1].submission == submission
        assert batch in store.pause_state()[1]
        return
    response = asyncio.run(web.stop_job(stop))
    assert response.status == 200
    assert cancelled == (["registered", "pending"] if lookup == "matched" else ["registered"])
    assert json.loads(response.text) == {"cancelled": len(cancelled)}
    updated = store.get_job(batch)
    assert [child.state for child in updated.children] == ["stopped", "stopped"]
    assert all(child.submission is None for child in updated.children)


@pytest.mark.parametrize("source", ["registered", "pending", "live_card"])
@pytest.mark.parametrize("after_cancel", ["downloading", "unreachable", "completed", "gone"])
def test_stop_preserves_attempt_until_cancellation_is_confirmed(tmp_path, monkeypatch, source, after_cancel):
    from datetime import datetime, timezone

    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    normalized = web.download_request([1], "", "manual", False, None)
    store.admit(normalized, job_id=batch)
    item, = normalized.items
    now = datetime.now(timezone.utc)
    if source == "pending":
        store.set_child_submission(batch, item.id, jobs.Submission("serve", "RTLP", "show", str(tmp_path), ("S02E05",), now))
    else:
        store.start_child_attempt(batch, item.id, "remote", backend="serve")
    cards = ([{"id": "running", "batch": batch, "outcome": "running", "step": "downloading",
               "episodeId": 1, "job_id": "remote", "backend": "serve"}] if source == "live_card" else [])
    monkeypatch.setattr(web, "run_cards", lambda: cards)
    error = sync.UnshackleError("Cancel failed at https://alice:fixture@provider.invalid/download")
    if after_cancel == "gone":
        error.status = 404

    def detail(_):
        status = after_cancel if backend.cancel.called else "downloading"
        if status == "unreachable":
            raise sync.UnshackleError("Status unavailable")
        return {"status": status, "parameters": {"wanted": ["S02E05"], "output_dir": str(tmp_path)}}

    backend = SimpleNamespace(cancel=Mock(side_effect=error), jobs=lambda: [
        {"service": "RTLP", "title_id": "show", "job_id": "remote", "created_time": now.isoformat()},
    ], job=detail)
    monkeypatch.setattr(sync, "backend_named", lambda _: backend)
    stop = SimpleNamespace(match_info={"batch": batch})
    if after_cancel in ("completed", "gone"):
        response = asyncio.run(web.stop_job(stop))
        assert response.status == 200 and json.loads(response.text) == {"cancelled": 1}
        assert batch not in store.pause_state()[1]
        if source != "live_card":
            child, = store.get_job(batch).children
            assert child.state == "stopped" and child.attempt_job_id is None and child.submission is None
        backend.cancel.assert_called_once_with("remote")
        return
    with pytest.raises(web.web.HTTPBadGateway) as refusal:
        asyncio.run(web.stop_job(stop))
    assert refusal.value.content_type == "text/plain"
    assert "Cancel failed" in refusal.value.text and "fixture" not in refusal.value.text
    assert batch in store.pause_state()[1]
    assert "running" not in sync.stop_waiting
    after = jobs.JobStore(store.path).get_job(batch)
    child, = after.children
    assert child.state in ("queued", "downloading") and child.attempt_job_id == "remote"
    assert child.attempt_backend == "serve" and child.submission is None
    backend.cancel.assert_called_once_with("remote")

    monkeypatch.setattr(web, "run_sync", lambda *a, **kw: pytest.fail("Retry started a duplicate"))
    retry = review_download_request(1)
    retry.json.return_value.update(batch=batch, retry=True)
    with pytest.raises(web.web.HTTPConflict):
        asyncio.run(web.download(retry))


@pytest.mark.parametrize("concurrent_change", [False, True])
def test_activity_retry_restores_child_when_worker_exits_and_capacity_is_claimed(tmp_path, monkeypatch, concurrent_change):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    batch = "20261021-121217-33d6d0"
    normalized = web.download_request([1, 2], "", "manual", False, None)
    store.admit(normalized, job_id=batch)
    first, second = normalized.items
    before = store.fail_child(batch, first.id, jobs.FailureClassification("child", "manifest"))
    sync.running_jobs[batch] = {}
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    monkeypatch.setattr(web, "run_sync", lambda *a, **kw: pytest.fail("Refusal started a worker"))

    def chosen(_ids):
        with sync.jobs_lock:
            sync.running_jobs.pop(batch)
            sync.running_jobs["other"] = {}
        if concurrent_change:
            store.complete_child(batch, second.id)
        return [{"id": 1, "series": {"tvdbId": 7}}]

    monkeypatch.setattr(sync, "chosen_episodes", chosen)
    monkeypatch.setattr(web, "read_config", lambda: {"series": {7: {"service": "RTLP"}}})
    retry = review_download_request(1)
    retry.json.return_value.update(batch=batch, retry=True)

    with pytest.raises(web.web.HTTPTooManyRequests) as refusal:
        asyncio.run(web.download(retry))
    assert refusal.value.headers["X-Admission-Code"] == "capacity_full"
    after = jobs.JobStore(store.path).get_job(batch)
    assert after.request == before.request and after.children[0] == before.children[0]
    if concurrent_change:
        assert after.children[1].state == "completed" and after.state == "completed_with_errors"
    else:
        assert after == before
    assert sync.reserved_starts == set()


def test_review_activity_retries_reserve_last_worker_slot(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    batches = [f"20261021-12121{i}-33d6d0" for i in (1, 2)]
    for i, batch in enumerate(batches, 1):
        request = web.download_request([i], "", "manual", False, None)
        store.admit(request, job_id=batch)
        store.fail_child(batch, request.items[0].id, jobs.FailureClassification("child", "download"))
    entered, release = threading.Event(), threading.Event()
    calls = []

    def start(ids, **kwargs):
        calls.append(ids)
        if ids == [1]:
            entered.set()
            assert release.wait(2)

    monkeypatch.setattr(web, "run_sync", start)

    def retry(i):
        return web.download(SimpleNamespace(json=AsyncMock(return_value={
            "episodeIds": [i], "batch": batches[i - 1], "retry": True,
        })))

    async def check():
        first = asyncio.create_task(retry(1))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            with pytest.raises(web.web.HTTPTooManyRequests) as refusal:
                await retry(2)
            assert refusal.value.headers["X-Admission-Code"] == "capacity_full"
        finally:
            release.set()
            assert (await first).status == 200

    asyncio.run(check())
    assert calls == [[1]]
    assert store.get_job(batches[1]).state == "failed"
    assert sync.reserved_starts == set()


@pytest.mark.parametrize("retry", [False, True])
def test_review_worker_setup_failure_ends_admission_and_releases_capacity(tmp_path, monkeypatch, capsys, retry):
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    monkeypatch.setattr(sync, "notify", lambda *a, **kw: None)

    def unavailable(_ids):
        raise web.requests.ConnectionError("Sonarr unavailable at https://user:fixture@sonarr.invalid")

    monkeypatch.setattr(sync, "chosen_episodes", unavailable)

    def download_and_wait(request):
        response = asyncio.run(web.download(request))
        for worker in web.sync_threads:
            worker.join(2)
            assert not worker.is_alive()
        return json.loads(response.text)

    first = download_and_wait(review_download_request(1, 2))
    updated = store.get_job(first["job_id"])
    assert updated.state == "failed"
    assert [child.failure for child in updated.children] == [jobs.FailureClassification("child", "download")] * 2
    assert sync.reserved_starts == set()
    output = capsys.readouterr().out
    assert "Sonarr unavailable" in output and "fixture" not in output
    request = review_download_request(1, 2)
    if retry:
        request.json.return_value.update(batch=first["job_id"], retry=True)
    second = download_and_wait(request)
    assert second["outcome"] == "added"
    assert (second["job_id"] == first["job_id"]) == retry
    assert store.get_job(second["job_id"]).state == "failed"
    assert sync.reserved_starts == set()


def test_unconfirmed_attempt_resumes_in_place_and_when_workerless(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    sync.SETTINGS["downloads_at_once"] = 1
    monkeypatch.setattr(sync, "POLL_MISSES", 1)
    monkeypatch.setattr(sync, "SERVE_RETRY_AFTER", ())
    monkeypatch.setattr(sync, "RETRY_AFTER", ())
    monkeypatch.setattr(sync.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)

    paused_with_unconfirmed = threading.Event()
    resumed_after_pause = threading.Event()
    downloads = []

    class LiveBackend:
        name = ""

        def download(self, payload):
            downloads.append(payload)
            return "job-u1"

        def job(self, job_id):
            if not resumed_after_pause.is_set():
                raise sync.UnshackleError("unshackle serve is unreachable")
            return {"status": "completed", "output_files": []}

        def cancel(self, job_id):
            raise sync.UnshackleError("unshackle serve is unreachable")

    backend = LiveBackend()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    ep = {"id": 1, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": False,
          "series": {"tvdbId": 1, "title": "Show", "path": "/tv/Show"}}
    payload = {"service": "TEST", "title_id": "t", "wanted": ["S01E01"], "output_dir": str(sync.episode_folder(ep))}
    batch = "20261021-121220-33d6d0"
    item = jobs.episode_item(None, 1)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {}), job_id=batch)
    run = sync.EpisodeRun(ep, {"service": "TEST"}, "manual", "S01E01", batch=batch)
    worker_errors = []

    pause = sync.pause_job

    def observe_pause(target_batch, held):
        pause(target_batch, held)
        if target_batch == batch and held and "unconfirmed_job" in run.card:
            paused_with_unconfirmed.set()

    monkeypatch.setattr(sync, "pause_job", observe_pause)

    def run_worker():
        sync.running_jobs[batch] = {}
        try:
            sync.run_job_retrying(payload, run)
            run.finish("downloaded")
        except Exception as error:
            worker_errors.append(error)
            run.finish("failed", str(error))
        finally:
            sync.running_jobs.pop(batch, None)
            sync.release_job(batch)

    worker = threading.Thread(target=run_worker, daemon=True)

    def make_app():
        application = web.web.Application()
        application.router.add_post("/api/jobs/{batch}/{action:pause|resume}", web.pause_job)
        application.router.add_post("/api/jobs/resume-all", web.pause_all_jobs)
        return application

    async def drive_live():
        async with TestClient(TestServer(make_app())) as client:
            worker.start()
            assert await asyncio.to_thread(paused_with_unconfirmed.wait, 5)
            slot_free = threading.Event()

            def take_slot():
                with sync.download_slot(""):
                    slot_free.set()

            competitor = threading.Thread(target=take_slot, daemon=True)
            competitor.start()
            assert await asyncio.to_thread(slot_free.wait, 2)
            competitor.join(2)
            assert store.get_job(batch).state == "paused"
            assert store.get_job(batch).children[0].attempt_job_id == "job-u1"
            resumed_after_pause.set()
            response = await client.post(f"/api/jobs/{batch}/resume")
            assert response.status == 200
            assert (await response.json()) == {"paused": False}

    asyncio.run(drive_live())
    worker.join(5)
    assert not worker.is_alive()
    assert not worker_errors
    assert len(downloads) == 1
    assert store.get_job(batch).state == "completed"

    relaunched = []
    started_workerless = threading.Event()

    def track_launch(ids, **kwargs):
        relaunched.append((ids, kwargs.get("batch")))
        store.complete_child(kwargs["batch"], jobs.episode_item(None, ids[0]).id)
        started_workerless.set()
        return None

    monkeypatch.setattr(web, "run_sync", track_launch)
    for idx, use_resume_all in enumerate((False, True), 1):
        workerless_batch = f"20261021-12122{idx}-33d6d0"
        req = web.download_request([10 + idx], "", "manual", False, None)
        store.admit(req, job_id=workerless_batch)
        store.start_child_attempt(workerless_batch, req.items[0].id, f"job-workerless-{idx}", backend="")
        sync.pause_job(workerless_batch, True)
        assert store.get_job(workerless_batch).state == "paused"
        assert workerless_batch not in sync.running_jobs

        async def drive_workerless(route="/api/jobs/resume-all" if use_resume_all else f"/api/jobs/{workerless_batch}/resume"):
            async with TestClient(TestServer(make_app())) as client:
                resp = await client.post(route)
                assert resp.status == 200

        asyncio.run(drive_workerless())
        assert started_workerless.wait(2)
        started_workerless.clear()
        assert store.get_job(workerless_batch).state == "completed"
        assert sync.reserved_starts == set()

    assert relaunched == [([11], "20261021-121221-33d6d0"), ([12], "20261021-121222-33d6d0")]


def test_v1_audio_add_adopts_retained_attempt_through_resume_queue(tmp_path, monkeypatch):
    from pathlib import Path
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    library = tmp_path / "lib" / "Show" / "Season 01"
    library.mkdir(parents=True)
    (library / "Show - S01E05.mkv").write_bytes(b"video")
    sync.SETTINGS.update(
        upgrade_mode="add_track",
        add_track_other_source="add",
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    ep = {"id": 5, "seriesId": 1, "episodeFileId": 9, "seasonNumber": 1, "episodeNumber": 5,
          "series": {"tvdbId": 7, "title": "Show"}}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: {"path": "/tv/Show/Season 01/Show - S01E05.mkv", "sceneName": ""})
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync,
        "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv")
        else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    out = sync.episode_folder(ep)
    out.mkdir(parents=True, exist_ok=True)
    (out / "audio.mka").write_bytes(b"audio")
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"),
        SimpleNamespace(returncode=0, stdout=""),
    )[1])
    imports = []
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))

    downloads = []

    class Serve:
        name = ""
        settings = {}

        def download(self, payload):
            downloads.append(payload)
            return "unexpected-second-download"

        def job(self, job_id):
            return {"status": "completed", "output_files": [str(out / "audio.mka")]}

        def jobs(self):
            return []

    serve = Serve()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: serve)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: serve)

    batch = "20261021-121229-33d6d0"
    item = jobs.episode_item(None, 5)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, item.id, "audio-retained-1", state="downloading", backend="")

    assert web.resume_queue() == 1
    assert batch in web.audio_passes
    thread = web.audio_passes[batch].thread
    thread.join(5)
    assert not thread.is_alive()
    assert not downloads
    assert imports == [(5, True)]
    assert store.get_job(batch).state == "completed"


@pytest.mark.parametrize("kind", ["manual", "audio_add"])
def test_single_job_resume_at_capacity_refuses_without_deadlock(tmp_path, monkeypatch, kind):
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    sync.running_jobs["occupant"] = {}
    batch = "20261021-121230-33d6d0"
    options = {"kind": "audio_add", "audio": "fr"} if kind == "audio_add" else {"kind": "manual"}
    request = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 5),), options)
    store.admit(request, job_id=batch)
    sync.pause_job(batch, True)
    assert store.get_job(batch).state == "paused"

    started = []
    if kind == "audio_add":
        monkeypatch.setattr(web, "try_add_audio", lambda ep_id, lang, force: (started.append((ep_id, lang, force)), "added")[1])
    else:
        monkeypatch.setattr(web, "run_sync", lambda ids, **kw: (started.append((ids, kw.get("batch"))), store.complete_child(batch, request.items[0].id))[0] and None)

    def make_app():
        application = web.web.Application()
        application.router.add_post("/api/jobs/{batch}/{action:pause|resume}", web.pause_job)
        return application

    async def drive():
        async with TestClient(TestServer(make_app())) as client:
            refused = await asyncio.wait_for(client.post(f"/api/jobs/{batch}/resume"), timeout=3)
            assert refused.status == 429
            assert refused.headers["X-Admission-Code"] == "capacity_full"
            assert store.get_job(batch).state == "paused"
            assert batch in sync.paused_jobs
            assert not sync.reserved_starts
            assert not started

            sync.running_jobs.pop("occupant")
            allowed = await asyncio.wait_for(client.post(f"/api/jobs/{batch}/resume"), timeout=3)
            assert allowed.status == 200
            assert await allowed.json() == {"paused": False}

    asyncio.run(drive())
    if kind == "audio_add" and (audio_pass := web.audio_passes.get(batch)) is not None:
        audio_pass.thread.join(5)
        assert not audio_pass.thread.is_alive()
    assert started
    assert store.get_job(batch).state == "completed"
    assert not sync.reserved_starts


def test_resume_all_launches_workerless_audio_add_at_asked_capacity(tmp_path, monkeypatch):
    from pathlib import Path
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    monkeypatch.setattr(web, "ASKED_AT_ONCE", 1)
    sync.SETTINGS.update(
        downloads_at_once=1,
        add_track_other_source="add",
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    library = tmp_path / "lib" / "Show" / "Season 01"
    library.mkdir(parents=True)
    (library / "Show - S01E05.mkv").write_bytes(b"video")
    ep = {"id": 5, "seriesId": 1, "episodeFileId": 9, "seasonNumber": 1, "episodeNumber": 5,
          "series": {"tvdbId": 7, "title": "Show"}}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: {"path": "/tv/Show/Season 01/Show - S01E05.mkv", "sceneName": ""})
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync, "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), SimpleNamespace(returncode=0, stdout="")
    )[1])
    imports = []
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))

    out = sync.episode_folder(ep)
    backend = type("Serve", (), {
        "name": "", "settings": {},
        "services": lambda self: [],
        "dl_config": lambda self: {},
        "jobs": lambda self: [],
        "download": lambda self, payload: (out.mkdir(parents=True, exist_ok=True), (out / "audio.mka").write_bytes(b"audio"), "audio-job")[2],
        "job": lambda self, job_id: {"status": "completed", "output_files": [str(out / "audio.mka")]},
    })()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)

    sync.running_jobs["occupant"] = {}
    slot_held, slot_release = threading.Event(), threading.Event()

    def occupy_slot():
        with sync.download_slot(""):
            slot_held.set()
            assert slot_release.wait(5)

    occupant = threading.Thread(target=occupy_slot, daemon=True)
    occupant.start()
    assert slot_held.wait(2)

    batch = "20261021-121231-audio"
    item = jobs.episode_item(None, 5)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    sync.pause_job(batch, True)

    try:
        async def resume_all():
            from aiohttp.test_utils import TestClient, TestServer
            app = web.web.Application()
            app.router.add_post("/api/jobs/resume-all", web.pause_all_jobs)
            async with TestClient(TestServer(app)) as client:
                resp = await asyncio.wait_for(client.post("/api/jobs/resume-all"), timeout=3)
                assert resp.status == 200
                assert await resp.json() == {"paused": False}

        asyncio.run(resume_all())
        assert batch in web.audio_passes
        thread = web.audio_passes[batch].thread
        sync.running_jobs.pop("occupant", None)
    finally:
        slot_release.set()
        occupant.join(2)

    thread.join(5)
    assert not thread.is_alive()
    assert imports == [(5, True)]
    assert store.get_job(batch).state == "completed"
    assert not sync.reserved_starts


@pytest.mark.parametrize("resume_all_first", [False, True])
def test_concurrent_resume_and_resume_all_do_not_duplicate_worker(tmp_path, monkeypatch, resume_all_first):
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    ep = {"id": 5, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 5, "hasFile": False,
          "series": {"tvdbId": 7, "title": "Show", "path": "/tv/Show"}}
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    for operation in ("apply_ladder", "free_space_problem", "library_space_problem", "finalize", "check_audio",
                      "check_subs", "lacks_preferred", "note_upgrade", "after_download", "notify_series",
                      "setup_of", "by_title", "fallback_show", "wrong_number"):
        monkeypatch.setattr(sync, operation, lambda *a, **kw: None)

    out = sync.episode_folder(ep)
    backend = type("Serve", (), {
        "name": "", "settings": {},
        "services": lambda self: [],
        "dl_config": lambda self: {},
        "jobs": lambda self: [],
        "download": lambda self, payload: (out.mkdir(parents=True, exist_ok=True), (out / "Show.S01E05.mkv").write_bytes(b"video"), "job-1")[2],
        "job": lambda self, job_id: {"status": "completed", "output_files": [str(out / "Show.S01E05.mkv")]},
    })()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: None)

    entered_chosen = threading.Event()
    release_chosen = threading.Event()
    chosen_calls = []

    def slow_chosen(ids):
        chosen_calls.append(list(ids))
        entered_chosen.set()
        assert release_chosen.wait(5)
        return [ep]

    monkeypatch.setattr(sync, "chosen_episodes", slow_chosen)

    main_calls = 0
    orig_main = sync.main

    def track_main(*args, **kwargs):
        nonlocal main_calls
        main_calls += 1
        return orig_main(*args, **kwargs)

    monkeypatch.setattr(sync, "main", track_main)

    batch = "20261021-121232-33d6d0"
    request = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 5),), {"kind": "manual"})
    store.admit(request, job_id=batch)
    sync.pause_job(batch, True)

    def make_app():
        application = web.web.Application()
        application.router.add_post("/api/jobs/{batch}/{action:pause|resume}", web.pause_job)
        application.router.add_post("/api/jobs/resume-all", web.pause_all_jobs)
        return application

    async def drive():
        async with TestClient(TestServer(make_app())) as client:
            first_route = "/api/jobs/resume-all" if resume_all_first else f"/api/jobs/{batch}/resume"
            second_route = f"/api/jobs/{batch}/resume" if resume_all_first else "/api/jobs/resume-all"
            first = await asyncio.wait_for(client.post(first_route), timeout=3)
            assert first.status == 200
            assert await asyncio.to_thread(entered_chosen.wait, 5)
            assert batch not in sync.running_jobs
            assert batch in sync.reserved_starts
            second = await asyncio.wait_for(client.post(second_route), timeout=3)
            assert second.status == 200
            release_chosen.set()

    try:
        asyncio.run(drive())
    finally:
        release_chosen.set()

    for worker in list(web.sync_threads):
        worker.join(5)
        assert not worker.is_alive()
    assert main_calls == 1
    assert len(chosen_calls) == 1
    assert store.get_job(batch).state == "completed"
    assert not sync.reserved_starts


def test_audio_add_retained_attempt_pauses_when_library_file_unavailable(tmp_path, monkeypatch):
    from pathlib import Path
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    library_file = tmp_path / "lib" / "Show" / "Season 01" / "Show - S01E05.mkv"
    sync.SETTINGS.update(
        add_track_other_source="add",
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    ep = {"id": 5, "seriesId": 1, "episodeFileId": 9, "seasonNumber": 1, "episodeNumber": 5,
          "series": {"tvdbId": 7, "title": "Show"}}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: {"path": "/tv/Show/Season 01/Show - S01E05.mkv", "sceneName": ""})
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync, "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), SimpleNamespace(returncode=0, stdout="")
    )[1])
    imports, downloads, polls = [], [], []
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))

    out = sync.episode_folder(ep)
    out.mkdir(parents=True, exist_ok=True)
    (out / "audio.mka").write_bytes(b"audio")
    backend = type("Serve", (), {
        "name": "", "settings": {},
        "download": lambda self, payload: downloads.append(payload) or "unexpected",
        "job": lambda self, job_id: (polls.append(job_id), {"status": "completed", "output_files": [str(out / "audio.mka")]})[1],
        "jobs": lambda self: [],
    })()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)

    paused_event = threading.Event()
    real_pause = sync.pause_job

    def observe_pause(target_batch, held):
        real_pause(target_batch, held)
        if target_batch == batch and held:
            paused_event.set()

    monkeypatch.setattr(sync, "pause_job", observe_pause)

    batch = "20261021-121233-33d6d0"
    item = jobs.episode_item(None, 5)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, item.id, "audio-retained-1", state="downloading", backend="")

    assert web.resume_queue() == 1
    assert paused_event.wait(5)
    assert polls and set(polls) == {"audio-retained-1"}
    before_resume_polls = len(polls)
    assert batch in sync.paused_jobs
    assert batch in store.pause_state()[1]
    assert (out / "audio.mka").is_file()
    assert not imports

    library_file.parent.mkdir(parents=True, exist_ok=True)
    library_file.write_bytes(b"video")

    async def resume_after_mount():
        from aiohttp.test_utils import TestClient, TestServer
        app = web.web.Application()
        app.router.add_post("/api/jobs/{batch}/{action:pause|resume}", web.pause_job)
        async with TestClient(TestServer(app)) as client:
            resp = await asyncio.wait_for(client.post(f"/api/jobs/{batch}/resume"), timeout=3)
            assert resp.status == 200
            assert await resp.json() == {"paused": False}

    audio_pass = web.audio_passes[batch]
    asyncio.run(resume_after_mount())
    audio_pass.thread.join(5)
    assert not audio_pass.thread.is_alive()
    assert not downloads
    assert len(polls) == before_resume_polls
    assert imports == [(5, True)]
    assert store.get_job(batch).state == "completed"


def test_audio_add_retained_attempt_pauses_on_transient_sonarr_error(tmp_path, monkeypatch):
    from pathlib import Path
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    library = tmp_path / "lib" / "Show" / "Season 01"
    library.mkdir(parents=True)
    for ep_num in (5, 6):
        (library / f"Show - S01E{ep_num:02}.mkv").write_bytes(b"video")
    sync.SETTINGS.update(
        add_track_other_source="add",
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    episodes = {
        ep_num: {"id": ep_num, "seriesId": 1, "episodeFileId": 8 + ep_num, "seasonNumber": 1, "episodeNumber": ep_num,
                 "series": {"tvdbId": 7, "title": "Show"}}
        for ep_num in (5, 6)
    }
    sonarr_ready = threading.Event()
    paused_event = threading.Event()
    real_pause = sync.pause_job

    def observe_pause(target_batch, held):
        real_pause(target_batch, held)
        if target_batch == batch and held:
            paused_event.set()

    monkeypatch.setattr(sync, "pause_job", observe_pause)

    def fetch_episodes(ids):
        if not sonarr_ready.is_set():
            raise web.requests.ConnectionError("sonarr down")
        return [episodes[ep_id] for ep_id in ids]

    monkeypatch.setattr(sync, "chosen_episodes", fetch_episodes)
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda path, **_: {"path": f"/tv/Show/Season 01/Show - S01E0{int(path.rsplit('/', 1)[1]) - 8:01}.mkv", "sceneName": ""},
    )
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync, "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), SimpleNamespace(returncode=0, stdout="")
    )[1])
    imports, downloads = [], []
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: imports.append((e["id"], replace)))

    out5 = sync.episode_folder(episodes[5])
    out6 = sync.episode_folder(episodes[6])
    out5.mkdir(parents=True, exist_ok=True)
    (out5 / "audio.mka").write_bytes(b"audio")
    backend = type("Serve", (), {
        "name": "", "settings": {},
        "services": lambda self: [],
        "dl_config": lambda self: {},
        "jobs": lambda self: [],
        "download": lambda self, payload: (
            downloads.append(payload),
            Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True),
            (Path(payload["output_dir"]) / "audio.mka").write_bytes(b"audio"),
            "audio-ep6",
        )[3],
        "job": lambda self, job_id: {
            "status": "completed",
            "output_files": [str((out5 if job_id == "audio-retained-2" else out6) / "audio.mka")],
        },
    })()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)

    batch = "20261021-121234-33d6d0"
    items = (jobs.episode_item(None, 5), jobs.episode_item(None, 6))
    store.admit(jobs.NormalizedJobRequest(None, None, items, {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, items[0].id, "audio-retained-2", state="downloading", backend="")

    assert web.resume_queue() == 2
    assert paused_event.wait(5)
    assert batch in sync.paused_jobs
    assert batch in store.pause_state()[1]
    assert batch in web.audio_passes
    audio_pass = web.audio_passes[batch]

    sonarr_ready.set()

    async def resume_after_sonarr():
        from aiohttp.test_utils import TestClient, TestServer
        app = web.web.Application()
        app.router.add_post("/api/jobs/{batch}/{action:pause|resume}", web.pause_job)
        async with TestClient(TestServer(app)) as client:
            resp = await asyncio.wait_for(client.post(f"/api/jobs/{batch}/resume"), timeout=3)
            assert resp.status == 200
            assert await resp.json() == {"paused": False}

    asyncio.run(resume_after_sonarr())
    audio_pass.thread.join(5)
    assert not audio_pass.thread.is_alive()
    assert len(downloads) == 1 and downloads[0]["wanted"] == ["S01E06"]
    assert imports == [(5, True), (6, True)]
    assert store.get_job(batch).state == "completed"


def test_audio_add_structural_fallback_clears_marked_mkv_and_completes_whole_download(tmp_path, monkeypatch):
    from pathlib import Path
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    ep = {"id": 5, "seriesId": 1, "episodeFileId": 0, "seasonNumber": 1, "episodeNumber": 5, "hasFile": False,
          "series": {"tvdbId": 7, "title": "Show", "path": "/tv/Show"}}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep])
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    for operation in ("apply_ladder", "free_space_problem", "library_space_problem", "finalize", "check_audio",
                      "check_subs", "lacks_preferred", "note_upgrade", "after_download", "notify_series",
                      "setup_of", "by_title", "fallback_show", "wrong_number"):
        monkeypatch.setattr(sync, operation, lambda *a, **kw: None)

    out = sync.episode_folder(ep)
    out.mkdir(parents=True, exist_ok=True)
    (out / sync.AUDIO_ADD).touch()
    (out / "audio.mkv").write_bytes(b"audio-in-mkv")

    cancelled, downloads, imports = [], [], []

    class Serve:
        name = ""
        settings = {}

        def services(self):
            return []

        def dl_config(self):
            return {}

        def jobs(self):
            return []

        def call(self, method, path, **_):
            return {"episodes": [{"audio": [{"language": "fr"}]}]}

        def job(self, job_id):
            return {"status": "completed", "output_files": [str(out / "audio.mkv")]}

        def cancel(self, job_id):
            cancelled.append(job_id)

        def download(self, payload):
            downloads.append(payload)
            target = Path(payload["output_dir"]) / "Show.S01E05.mkv"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"whole-video")
            return "whole-job-1"

    backend = Serve()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: (
        sync.shutil.rmtree(folder, ignore_errors=True),
        imports.append((e["id"], replace)),
    ))

    batch = "20261021-121236-33d6d0"
    item = jobs.episode_item(None, 5)
    store.admit(jobs.NormalizedJobRequest(None, None, (item,), {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, item.id, "audio-completed-mkv", state="downloading", backend="")

    assert web.resume_queue() == 1
    if (audio_pass := web.audio_passes.get(batch)) is not None:
        audio_pass.thread.join(5)
        assert not audio_pass.thread.is_alive()
    for worker in list(web.sync_threads):
        worker.join(5)
        assert not worker.is_alive()

    assert not cancelled
    assert len(downloads) == 1
    assert downloads[0].get("audio_only") is not True
    assert downloads[0].get("wanted") == ["S01E05"]
    assert imports == [(5, True)]
    assert store.get_job(batch).state == "completed"


def test_audio_add_structural_fallback_requeues_retained_attempt_after_unreachable_probe(tmp_path, monkeypatch):
    from pathlib import Path
    from unshacklarr import jobs

    web = review_download_setup(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    store = sync.job_store()
    library = tmp_path / "lib" / "Show" / "Season 01"
    library.mkdir(parents=True)
    (library / "Show - S01E06.mkv").write_bytes(b"video")
    sync.SETTINGS.update(
        add_track_other_source="add",
        library_sonarr_root="/tv",
        library_local_root=str(tmp_path / "lib"),
    )
    ep5 = {"id": 5, "seriesId": 1, "episodeFileId": 0, "seasonNumber": 1, "episodeNumber": 5, "hasFile": False,
           "series": {"tvdbId": 7, "title": "Show", "path": "/tv/Show"}}
    ep6 = {"id": 6, "seriesId": 1, "episodeFileId": 14, "seasonNumber": 1, "episodeNumber": 6, "hasFile": True,
           "series": {"tvdbId": 7, "title": "Show", "path": "/tv/Show"}}
    episodes = {5: ep5, 6: ep6}
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [episodes[ep_id] for ep_id in ids])
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **_: {"path": "/tv/Show/Season 01/Show - S01E06.mkv", "sceneName": ""})
    monkeypatch.setattr(sync, "read_file", lambda: {"series": {7: {"service": "TEST", "title": "Show"}}})
    monkeypatch.setattr(sync, "notify", lambda *a, **k: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    monkeypatch.setattr(sync, "duration_of", lambda _path: 2400.0)
    monkeypatch.setattr(
        sync, "mkv_tracks",
        lambda path: [{"id": 0, "type": "video", "properties": {"language": "und"}}]
        if str(path).endswith(".mkv") else [{"id": 0, "type": "audio", "properties": {"language": "fre"}}],
    )
    monkeypatch.setattr(sync, "mkv_run", lambda cmd, *a, **kw: (
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"joined"), SimpleNamespace(returncode=0, stdout="")
    )[1])
    for operation in ("apply_ladder", "free_space_problem", "library_space_problem", "finalize", "check_audio",
                      "check_subs", "lacks_preferred", "note_upgrade", "after_download", "notify_series",
                      "setup_of", "by_title", "fallback_show", "wrong_number"):
        monkeypatch.setattr(sync, operation, lambda *a, **kw: None)

    backend_ready = threading.Event()
    paused_event = threading.Event()
    pause_calls: list[bool] = []
    real_pause = sync.pause_job

    def observe_pause(target_batch, held):
        if target_batch == batch:
            if held:
                assert list(web.audio_passes[batch].pending) == [(5, "fr", False), (6, "fr", False)]
            pause_calls.append(held)
        real_pause(target_batch, held)
        if target_batch == batch and held:
            paused_event.set()

    monkeypatch.setattr(sync, "pause_job", observe_pause)

    cancelled, downloads, imports = [], [], []
    out5 = sync.episode_folder(ep5)
    out6 = sync.episode_folder(ep6)

    class Serve:
        name = ""
        settings = {}

        def services(self):
            return []

        def dl_config(self):
            return {}

        def jobs(self):
            return []

        def call(self, method, path, **_):
            return {"episodes": [{"audio": [{"language": "fr"}]}]}

        def cancel(self, job_id):
            cancelled.append(job_id)

        def job(self, job_id):
            if job_id == "old":
                if not backend_ready.is_set():
                    raise sync.UnshackleError("unshackle serve is unreachable")
                return {"status": "downloading"}
            if job_id == "ep6-audio":
                return {"status": "completed", "output_files": [str(out6 / "audio.mka")]}
            return {"status": "completed", "output_files": [str(out5 / "Show.S01E05.mkv")]}

        def download(self, payload):
            downloads.append(payload)
            out = Path(payload["output_dir"])
            out.mkdir(parents=True, exist_ok=True)
            if payload.get("audio_only"):
                (out / "audio.mka").write_bytes(b"audio")
                return "ep6-audio"
            (out / "Show.S01E05.mkv").write_bytes(b"whole-video")
            return "ep5-whole"

    backend = Serve()
    monkeypatch.setattr(sync, "backend_named", lambda _name=None: backend)
    monkeypatch.setattr(sync, "backend_for", lambda *_args: backend)
    monkeypatch.setattr(sync, "import_episode", lambda e, folder, replace=False: (
        sync.shutil.rmtree(folder, ignore_errors=True),
        imports.append((e["id"], replace)),
    ))

    batch = "20261021-121237-33d6d0"
    items = (jobs.episode_item(None, 5), jobs.episode_item(None, 6))
    store.admit(jobs.NormalizedJobRequest(None, None, items, {"kind": "audio_add", "audio": "fr"}), job_id=batch)
    store.start_child_attempt(batch, items[0].id, "old", state="downloading", backend="")

    assert web.resume_queue() == 2
    assert paused_event.wait(5)
    assert batch in sync.paused_jobs
    assert batch in store.pause_state()[1]
    assert batch in web.audio_passes
    audio_pass = web.audio_passes[batch]
    child5 = store.get_job(batch).children[0]
    assert (child5.state, child5.attempt_job_id) == ("downloading", "old")

    backend_ready.set()

    async def resume_after_backend():
        from aiohttp.test_utils import TestClient, TestServer
        app = web.web.Application()
        app.router.add_post("/api/jobs/{batch}/{action:pause|resume}", web.pause_job)
        async with TestClient(TestServer(app)) as client:
            resp = await asyncio.wait_for(client.post(f"/api/jobs/{batch}/resume"), timeout=3)
            assert resp.status == 200
            assert await resp.json() == {"paused": False}

    asyncio.run(resume_after_backend())
    audio_pass.thread.join(5)
    assert not audio_pass.thread.is_alive()
    for worker in list(web.sync_threads):
        worker.join(5)
        assert not worker.is_alive()

    assert pause_calls == [True, False]
    assert cancelled == ["old"]
    assert [(payload.get("wanted"), payload.get("audio_only") is True) for payload in downloads] == [
        (["S01E06"], True),
        (["S01E05"], False),
    ]
    assert imports == [(6, True), (5, True)]
    assert store.get_job(batch).state == "completed"


def _blank_cookie_http_cases(marker):
    blank = {"domain": ".x.tv", "name": "sid", "value": "   "}
    good = {**blank, "domain": ".X.TV", "value": marker}
    for rows in ([blank], [good, blank]):
        yield json.dumps(rows), "No usable login"
        yield "\n".join("{domain}\tTRUE\t/\tFALSE\t0\t{name}\t{value}".format(**row) for row in rows), "No usable login"


def test_cookie_import_http_handles_decoder_failure(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    folder = tmp_path / "Cookies"
    auth = {"password": "synth-hash", "secret": "synth-signing"}
    web.write_config({**web.read_config(), "auth": auth})
    marker = "synth-never-echo-99"
    row = ".x.tv\tTRUE\t/\tFALSE\t0\tsid\tsynth-valid-1"

    async def run():
        async with TestClient(TestServer(web.app)) as client:
            monkeypatch.setitem(web.sonarr_sync.SETTINGS, "cookies_dir", str(folder))
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})

            async def post(text):
                return await client.post("/api/cookies", headers={"X-Unshackle": "1"},
                                         json={"service": "NF", "profile": "default", "text": text})

            assert (await post(row)).status == 200
            path = folder / "NF" / "default.txt"
            before = path.read_bytes()
            invalid = marker + "&#" + "9" * (getattr(sys, "get_int_max_str_digits", lambda: 4300)() + 1) + ";"
            cookie = {"domain": ".x.tv", "name": "sid", "value": "present"}
            for text, reason in [(row + "\n" + row.rsplit("\t", 1)[0] + "\t" + invalid, "Line 2:"),
                                 (json.dumps([cookie, {**cookie, "value": invalid}]), "Cookie #2:")]:
                response = await post(text)
                assert response.status == 400
                body = await response.text()
                assert body.startswith(reason) and marker not in body
                assert path.read_bytes() == before and path.stat().st_mode & 0o777 == 0o600

    asyncio.run(run())


def test_cookie_import_http_preserves_saved_login(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    import unshacklarr.sync
    import unshacklarr.web
    importlib.reload(unshacklarr.sync)
    web = importlib.reload(unshacklarr.web)
    folder = tmp_path / "Cookies"
    auth = {"password": "synth-hash", "secret": "synth-signing"}
    web.write_config({**web.read_config(), "auth": auth})
    marker = "synth-never-echo-99"
    row = ".x.tv\tTRUE\t/\tFALSE\t0\tsid\tsynth-valid-1"
    expired = row.replace("\t0\t", "\t1000\t")

    async def run():
        async with TestClient(TestServer(web.app)) as client:
            monkeypatch.setitem(web.sonarr_sync.SETTINGS, "cookies_dir", str(folder))
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})

            async def post(text):
                return await client.post("/api/cookies", headers={"X-Unshackle": "1"},
                                         json={"service": "NF", "profile": "default", "text": text})

            invalid = json.dumps([{"domain": ".x.tv", "name": "sid", "value": "\ud800"}])
            for malformed in (invalid, row + "\ud800"):
                assert (await post(malformed)).status == 400
                assert not folder.exists()
            assert (await post(row)).status == 200
            path = folder / "NF" / "default.txt"
            before = path.read_bytes()
            for text, reason in [
                *_blank_cookie_http_cases(marker),
                ("# comment\n" + row + "\n" + marker, "Line 3"),
                ("[1,", "JSON"), (json.dumps([{"domain": ".x.tv", "name": "sid", "value": marker}, marker]), "Cookie #2"),
                (invalid, "JSON"), (row + "\ud800", "Line 1"),
                ("# Netscape HTTP Cookie File\n" + row + "\n" + row + "\ud800", "Line 3"),
                (expired, "expired"), (row.replace("sid", "__cf_bm"), "No usable login"), ([marker], "strings"),
            ]:
                response = await post(text)
                assert response.status == 400
                message = await response.text()
                assert reason in message and marker not in message
                assert path.read_bytes() == before and path.stat().st_mode & 0o777 == 0o600
            inode = path.stat().st_ino
            fresh = row.replace("sid", "fresh")
            assert (await post(fresh + "\n" + expired)).status == 200
            assert path.read_text() == "# Netscape HTTP Cookie File\n" + fresh + "\n"
            assert path.stat().st_ino != inode and path.stat().st_mode & 0o777 == 0o600

    asyncio.run(run())


def test_cookie_import_form_keeps_server_error_visible():
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = """
    const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
    const nodes = new Map();
    const $ = id => {
      if (!nodes.has(id)) nodes.set(id, {value: 'synth-input'});
      return nodes.get(id);
    };
    let open = true;
    $('#cookie-dialog').close = () => { open = false; };
    $('#ck-error').replaceChildren = message => { $('#ck-error').message = message; };
    const message = 'Line 3: expected 7 tab-separated fields';
    const api = async (url, options) => {
      assert.equal(url, '/api/cookies');
      assert.equal(options.method, 'POST');
      throw Object.assign(new Error(message), {status: 400});
    };
    vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
      $, api, failed: text => text, document: {addEventListener() {}}, addEventListener() {}
    });
    let settled = false;
    $('#ck-form').onsubmit({submitter: {value: 'save'}, preventDefault() {}}).then(() => {
      assert.equal($('#ck-error').message, message);
      assert.equal(open, true);
      settled = true;
    });
    process.on('beforeExit', () => assert.equal(settled, true));
    """
    subprocess.run(["node", "-e", script, str(STATIC / "js" / "cookies-cdm.js")], check=True)


def test_cdm_routes_api_reads_and_saves_only_route_and_device_metadata(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, sync, web

    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    importlib.reload(sync)
    importlib.reload(web)
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("password1"), "secret": "s1"}})
    conf = tmp_path / "unshackle.yaml"
    wvds, prds = cdm.folders(conf)
    cdm.add(wvds, prds, "l3.wvd", b"WVD device payload fixture")
    cdm.add(wvds, prds, "tv.prd", b"PRD device payload fixture")
    (wvds / "fallback.PRD").write_bytes(b"PRD device payload fixture")
    conf.write_text(
        "cdm:\n  default: l3\n  NF:\n    widevine: l3\n    playready: tv\n"
        "  AMZN:\n    alt: tv\n  YT: none\n"
        "remote_cdm:\n  - {name: labs, type: decrypt_labs, device_name: SL3000, host: https://example-user:example-pass@cdm.invalid, security_level: {secret: inline fixture}, secret: remote fixture}\n"
        "# private config fixture\n"
    )
    monkeypatch.setattr(web, "cdm_paths", lambda: (conf, wvds, prds))
    monkeypatch.setattr(web, "cdm_details", lambda: ({
        ("widevine", "l3"): {"level": "L3", "private_key": "certificate fixture"},
    }, None))
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [{"tag": "NF"}, {"tag": "AMZN"}, {"tag": "YT"}])
    test_error = "Rejected https://example-user:example-pass@cdm.invalid"
    monkeypatch.setattr(web, "cdm_tests", lambda: {"Widevine:l3": {"error": test_error}})
    monkeypatch.setattr(web, "note_cdm_test", lambda *_: None)
    monkeypatch.setattr(web.UNSHACKLE, "call", lambda *_, **__: {"ok": False, "error": test_error})
    history = []
    monkeypatch.setattr(web, "keep_unshackle_yaml", history.append)

    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-Unshackle": "1"}
            assert (await client.post("/api/login", json={"password": "password1"}, headers=page)).status == 200

            async def safe_json(response):
                body = await response.text()
                for value in ("device payload fixture", "remote fixture", "private config fixture", "inline fixture", "certificate fixture", "example-user", "example-pass"):
                    assert value not in body
                assert response.status == 200, body
                return json.loads(body)

            tested = await safe_json(await client.post("/api/cdm/test", json={"kind": "Widevine", "name": "l3"}, headers=page))
            assert tested["error"] == "Rejected https://***@cdm.invalid"
            state = await safe_json(await client.get("/api/cdm", headers=page))
            assert state["devices"][0]["info"] == {"level": "L3"}
            assert state["devices"][0]["test"]["error"] == tested["error"]
            assert [(d["name"], d["kind"]) for d in state["devices"]] == [
                ("l3", "Widevine"), ("tv", "PlayReady"), ("fallback", "PlayReady"),
            ]
            assert state["remote"][0]["host"] == "https://***@cdm.invalid"
            assert state["map"]["NF"] == {"widevine": "l3", "playready": "tv", "preferred": "widevine"}
            assert state["routes"]["AMZN"]["advanced"]
            routes = await safe_json(await client.get("/api/cdm/routes", headers=page))
            assert routes["routes"] == state["routes"]
            assert routes["routes"]["YT"]["no_cdm"]
            assert routes["services"] == ["AMZN", "NF", "YT"]
            assert [(d["name"], d["system"]) for d in routes["devices"]] == [
                ("l3", "Widevine"), ("tv", "PlayReady"),
                *([("fallback", "PlayReady")] if (wvds / "fallback.prd").is_file() else []),
                ("labs", "PlayReady"),
            ]
            assert "used_by" not in routes
            assert all(set(d) == {"name", "kind", "system", "remote", "level"} for d in routes["devices"])
            before = conf.read_bytes()
            for body in (
                {"service": "NF", "widevine": "tv"}, {"service": "NF", "playready": "l3"},
                {"service": "NF", "widevine": ["l3"]}, {"service": ["NF"], "widevine": "l3"},
                {"service": "NF", "no_cdm": "false"}, {"service": "NF", "preferred": False},
                {"service": "NF", "widevine": "l3", "playready": None, "preferred": "playready"},
                {"service": "YT"}, {"service": "default"}, {"service": "default", "no_cdm": True},
                {"service": "AMZN", "widevine": "l3"},
            ):
                response = await client.post("/api/cdm/route", json=body, headers=page)
                assert response.status == 400, (body, await response.text())
                assert conf.read_bytes() == before
            assert history == []
            saved = await safe_json(await client.post("/api/cdm/route", json={
                "service": "NF", "widevine": "l3", "playready": "labs", "preferred": "playready",
            }, headers=page))
            assert set(saved) == {"devices", "routes", "services", "map", "route", "used_by"}
            assert saved["devices"] == routes["devices"]
            assert saved["route"] == saved["routes"]["NF"]
            assert saved["route"]["devices"] == ["labs", "l3"]
            assert list(cdm.read(conf)["cdm"]["NF"]) == ["playready", "widevine"]
            assert history == [before.decode()]
            intervening = conf.read_text()
            changed = await safe_json(await client.post("/api/cdm/route", json={
                "service": "NF", "widevine": None,
            }, headers=page))
            assert changed["route"]["devices"] == ["labs"]
            assert history == [before.decode(), intervening]

    asyncio.run(go())


@pytest.mark.parametrize("action", ["raw", "proxies"])
def test_unshackle_yaml_writers_read_after_acquiring_the_route_lock(tmp_path, monkeypatch, action):
    from aiohttp.web import HTTPConflict
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    paths = (conf, tmp_path / "WVDs", tmp_path / "PRDs")
    before = "cdm:\n  NF: old\n"
    intervening = "cdm:\n  NF: new\n"
    conf.write_text(before)
    thread = threading.get_ident()
    lock = cdm._ROUTE_LOCK
    history = []

    class InterveningRouteEdit:
        def __enter__(self):
            assert threading.get_ident() != thread
            with lock:
                conf.write_text(intervening)
            lock.acquire()

        def __exit__(self, *_):
            lock.release()

    async def body():
        return {"base": web.fingerprint(before), "text": "cdm: {}\n"}

    async def reauth(*_):
        pass

    monkeypatch.setattr(cdm, "ROUTE_LOCK", InterveningRouteEdit(), raising=False)
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "reauth", reauth)
    monkeypatch.setattr(web, "keep_unshackle_yaml", history.append)
    request = SimpleNamespace(match_info={"action": "save"}, json=body)
    if action == "raw":
        with pytest.raises(HTTPConflict):
            asyncio.run(web.unshackle_yaml(request))
        assert conf.read_text() == intervening
        assert not history
    else:
        monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_api_key", "fixture")
        monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(mode="remote", proxy_refused="",
                                                             configure=lambda _: None, settings={}))
        response = asyncio.run(web.allow_proxies(request))
        assert json.loads(response.text) == {"saved": True}
        assert history == [intervening]
        assert cdm.read(conf)["cdm"] == {"NF": "new"}


def test_cdm_action_resolves_directories_after_raw_yaml_save(tmp_path, monkeypatch):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    before = "directories:\n  wvds: old_devices\ncdm:\n  NF: old\n"
    intervening = before.replace("old_devices", "new_devices")
    conf.write_text(before)
    cdm.add(tmp_path / "new_devices", tmp_path / "PRDs", "new.wvd", b"WVD")
    lock = cdm.ROUTE_LOCK
    raw_saved = False

    async def raw_body():
        return {"base": web.fingerprint(before), "text": intervening}

    async def route_body():
        return {"service": "NF", "widevine": "new"}

    async def reauth(*_):
        pass

    class RawSaveGoesFirst:
        def __enter__(self):
            nonlocal raw_saved
            if not raw_saved:
                raw_saved = True
                request = SimpleNamespace(match_info={"action": "save"}, json=raw_body)
                assert json.loads(asyncio.run(web.unshackle_yaml(request)).text)["saved"]
            lock.acquire()

        def __exit__(self, *_):
            lock.release()

    monkeypatch.setattr(cdm, "ROUTE_LOCK", RawSaveGoesFirst())
    monkeypatch.setattr(web, "cdm_paths", lambda: (conf, *cdm.folders(conf)))
    monkeypatch.setattr(web, "reauth", reauth)
    monkeypatch.setattr(web, "keep_unshackle_yaml", lambda _: None)
    monkeypatch.setattr(web, "config_versions", list)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(configure=lambda _: None, settings={}, services=lambda: []))

    response = asyncio.run(web.cdm_action(SimpleNamespace(match_info={"action": "route"}, json=route_body)))
    assert json.loads(response.text)["route"]["widevine"] == "new"
    assert conf.read_text() == intervening.replace("NF: old", "NF: new")


@pytest.mark.parametrize("symlink", [True, False], ids=["symlink", "missing"])
def test_raw_yaml_save_reports_file_errors_after_lock_acquisition(tmp_path, monkeypatch, symlink):
    from aiohttp import web as aiohttp_web
    from unshacklarr import cdm, web

    conf, target = tmp_path / "unshackle.yaml", tmp_path / "target.yaml"
    original = "cdm: {}\n"
    conf.write_text(original)
    target.write_text(original)
    lock = cdm.ROUTE_LOCK

    class ReplaceFileBeforeSave:
        def __enter__(self):
            lock.acquire()
            conf.unlink()
            if symlink:
                conf.symlink_to(target)

        def __exit__(self, *_):
            lock.release()

    async def body():
        return {"base": web.fingerprint(original), "text": "cdm: {NF: new}\n"}

    async def reauth(*_):
        pass

    monkeypatch.setattr(cdm, "ROUTE_LOCK", ReplaceFileBeforeSave())
    monkeypatch.setattr(web, "cdm_paths", lambda: (conf, *cdm.folders(conf)))
    monkeypatch.setattr(web, "reauth", reauth)
    request = SimpleNamespace(match_info={"action": "save"}, json=body)
    with pytest.raises(aiohttp_web.HTTPBadRequest if symlink else aiohttp_web.HTTPNotFound):
        asyncio.run(web.unshackle_yaml(request))
    assert target.read_text() == original


@pytest.mark.parametrize("endpoint", ["/api/cdm", "/api/cdm/routes", "/api/cdm/route"])
def test_cdm_api_hides_config_credentials_aliased_into_routes(tmp_path, monkeypatch, endpoint):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    wvds, prds = cdm.folders(conf)
    cdm.add(wvds, prds, "old.wvd", b"WVD")
    conf.write_text(
        "decrypt_labs_api_key: &labs fixture-labs\n"
        "provider_password: &provider fixture-provider\n"
        "remote_cdm:\n  - name: sample\n    secret: ''\n    Secret: &remote fixture-remote\n"
        "    auth: {token: &auth fixture-auth, enabled: true}\n"
        "    headers: {group: [{Authorization: &header fixture-header}]}\n"
        "  - {name: *labs, type: widevine}\n"
        "  - {name: display, type: *labs, host: *remote, device_type: *auth, device_name: *header}\n"
        "serve:\n  api_secret: &api fixture-api\n  dashboard: {key: &dashboard fixture-dashboard}\n"
        "  users: {&user fixture-user: {nested: {api_key: &user_key fixture-user-key}}}\n"
        "credentials: {NF: [&login fixture-login]}\n"
        "key_vaults: [{API_Key: &vault fixture-vault}]\n"
        "remote_services: {hosted: {Auth: {value: &service 'fixture-user:fixture-pass'}}}\n"
        "cdm:\n  NF: old\n  AMZN:\n    profile: {labs: *labs, remote: *remote, auth: *auth, user: *user}\n"
        "    quality: {standard: old, disable: none, invalid: ' leading-space'}\n"
        "  YT: *labs\n  DSNP: *api\n  ATVP: {widevine: *dashboard, playready: old}\n"
        "  OTHER: {profile: *provider, header: *header, user_key: *user_key}\n"
        "  SCALAR: *remote\n  TWO: {widevine: *vault, playready: old}\n"
        "  NESTED: {profile: {standard: *login, premium: *service, fallback: old}}\n"
        "  INVALID: {widevine: 'fixture-user:unlisted-pass', playready: old}\n"
        "  URL: 'https://example-user:example-pass@cdm.invalid'\n"
        "  *labs: old\n"
        "  'https://example-user:example-pass@service.invalid': old\n"
    )
    config = cdm.read(conf)
    (wvds / f"{config['cdm']['YT']}.wvd").write_bytes(b"WVD")
    monkeypatch.setattr(web, "cdm_paths", lambda: (conf, wvds, prds))
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "cdm_tests", dict)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(configure=lambda _: None, settings={}, services=lambda: []))
    app = aiohttp_web.Application()
    app.router.add_get("/api/cdm", web.list_cdm)
    app.router.add_get("/api/cdm/routes", web.list_cdm_routes)
    app.router.add_post("/api/cdm/{action:route}", web.cdm_action)

    async def go():
        async with TestClient(TestServer(app)) as client:
            response = (await client.post(endpoint, json={"service": "NF", "widevine": "old"})
                        if endpoint == "/api/cdm/route" else await client.get(endpoint))
            assert response.status == 200
            body = await response.text()
            assert not any(f"fixture-{name}" in body for name in (
                "labs", "remote", "auth", "user", "provider", "header", "api", "dashboard", "login", "vault", "pass",
            ))
            assert "example-pass" not in body
            assert "unlisted-pass" not in body
            result = json.loads(body)
            if endpoint == "/api/cdm":
                assert result["remote"][0]["has_secret"] is True
                display = next(device for device in result["remote"] if device["name"] == "display")
                assert not display["editable"]
                assert not {"host", "device_name", "device_type"} & display.keys()
            expected = {
                "AMZN": ["old"], "YT": [], "DSNP": [], "ATVP": ["old"], "OTHER": [], "URL": [],
                "SCALAR": [], "TWO": ["old"], "NESTED": ["old"], "INVALID": ["old"],
            }
            for service, devices in expected.items():
                assert result["routes"][service] == {
                    "service": service, "advanced": True, "no_cdm": False, "widevine": None,
                    "playready": None, "preferred": None, "devices": devices,
                }
                if endpoint != "/api/cdm/routes":
                    assert result["map"][service] == {"rule": devices}

    asyncio.run(go())


def test_cdm_route_response_uses_the_written_snapshot_even_if_yaml_changes_again(tmp_path, monkeypatch):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "beta.wvd", b"WVD")
    cdm.add(*paths[1:], "alpha.wvd", b"WVD")
    conf.write_text(
        "cdm:\n  NF: beta\n  AMZN: {profile: ' leading-space', remote: '@lab'}\n"
        "remote_cdm:\n  - {name: '@lab', type: widevine}\n  - {name: '@lab', type: playready}\n"
    )
    (paths[1] / " leading-space.wvd").write_bytes(b"WVD")
    (paths[2] / "alpha").mkdir(parents=True)
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(configure=lambda _: None, settings={}, services=lambda: []))
    def keep_history(_):
        assert cdm.ROUTE_LOCK._is_owned()
        cdm.set_route(*paths, "NF", widevine="beta")

    monkeypatch.setattr(web, "keep_unshackle_yaml", keep_history)

    async def body():
        return {"service": "NF", "widevine": "alpha"}

    response = asyncio.run(web.cdm_action(SimpleNamespace(match_info={"action": "route"}, json=body)))
    result = json.loads(response.text)
    assert cdm.get_route(*paths, "NF").widevine == "beta"
    assert result["route"] == result["routes"]["NF"]
    assert result["route"]["widevine"] == result["map"]["NF"] == "alpha"
    assert result["routes"]["AMZN"]["devices"] == []
    assert result["used_by"] == {
        "remote": {"@lab": [["AMZN"], []]},
        "local": {"Widevine:0: leading-space": ["AMZN"], "Widevine:0:alpha": ["NF"],
                  "Widevine:0:beta": [], "PlayReady:1:alpha": []},
    }
    assert [d["name"] for d in result["devices"]] == ["alpha", "beta"]


def test_cdm_history_preserves_serialized_edits_during_same_clock_tick(tmp_path, monkeypatch):
    from datetime import datetime
    from unshacklarr import cdm, web

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 26, 12, 0, 0, 42, tzinfo=tz)

    conf = tmp_path / "unshackle.yaml"
    initial = "cdm:\n  default: old\n"
    conf.write_text(initial)
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "old.wvd", b"WVD")
    monkeypatch.setattr(web, "CONFIG_HISTORY", tmp_path / "history")
    monkeypatch.setattr(web, "datetime", FrozenClock)
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(configure=lambda _: None, settings={}, services=lambda: []))

    async def post(service):
        async def body():
            return {"service": service, "widevine": "old"}

        return await web.cdm_action(SimpleNamespace(match_info={"action": "route"}, json=body))

    for service in ("NF", "AMZN", "YT"):
        assert asyncio.run(post(service)).status == 200

    versions = [entry["id"] for entry in web.config_versions()]
    assert versions == [f"20261126-120000-{stamp:06d}" for stamp in (44, 43, 42)]
    assert [(web.CONFIG_HISTORY / f"{stamp}.yaml").read_text() for stamp in versions] == [
        initial + "  NF: old\n  AMZN: old\n", initial + "  NF: old\n", initial,
    ]


@pytest.mark.parametrize("handler", ["list_cdm", "list_cdm_routes"])
@pytest.mark.parametrize("readonly", [False, True])
def test_cdm_api_reports_section_read_only_even_without_service_overrides(tmp_path, monkeypatch, handler, readonly):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    conf.write_text("cdm: &routes {}\ncopy: *routes\n" if readonly else "cdm: {}\n")
    monkeypatch.setattr(web, "cdm_paths", lambda: (conf, *cdm.folders(conf)))
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "cdm_tests", dict)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(services=lambda: [{"tag": "NF"}]))

    response = asyncio.run(getattr(web, handler)(None))
    assert response.status == 200
    result = json.loads(response.text)
    assert result["routes"] == {} and result["services"] == ["NF"]
    assert result["read_only"] is readonly


@pytest.mark.parametrize("handler", ["list_cdm", "list_cdm_routes"])
def test_cdm_get_holds_the_route_lock_through_paths_and_state(tmp_path, monkeypatch, handler):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    paths = (conf, *cdm.folders(conf))
    conf.write_text("cdm: {NF: none}\n")
    seen = []
    read_bytes, read_text = type(conf).read_bytes, type(conf).read_text

    def observe_paths():
        seen.append(("paths", cdm.ROUTE_LOCK._is_owned()))
        return paths

    def observe_read(read):
        def observed(path, *args, **kwargs):
            if path == conf:
                seen.append(("config read", cdm.ROUTE_LOCK._is_owned()))
            return read(path, *args, **kwargs)
        return observed

    monkeypatch.setattr(web, "cdm_paths", observe_paths)
    monkeypatch.setattr(type(conf), "read_bytes", observe_read(read_bytes))
    monkeypatch.setattr(type(conf), "read_text", observe_read(read_text))
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "cdm_tests", dict)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(services=lambda: []))
    response = asyncio.run(getattr(web, handler)(None))
    assert response.status == 200
    assert seen == [("paths", True), ("config read", True)]


def test_playready_certificate_folder_is_only_shown_in_management_inventory(tmp_path, monkeypatch):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    conf.write_text("cdm: {}\n")
    paths = (conf, *cdm.folders(conf))
    (paths[2] / "certificates").mkdir(parents=True)
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [])
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "cdm_tests", dict)

    management = json.loads(asyncio.run(web.list_cdm(None)).text)
    assert [(d["name"], d["folder"], d["routable"]) for d in management["devices"]] == [
        ("certificates", True, False),
    ]
    assert json.loads(asyncio.run(web.list_cdm_routes(None)).text)["devices"] == []


def test_cdm_route_picker_inventory_excludes_invalid_names(tmp_path, monkeypatch):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    conf.write_text("remote_cdm:\n  - {name: '@lab'}\n  - {name: none}\n  - {name: lab}\n")
    paths = (conf, *cdm.folders(conf))
    paths[1].mkdir()
    (paths[1] / " leading-space.wvd").write_bytes(b"WVD")
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [])

    assert [d["name"] for d in web.cdm_routes()["devices"]] == ["lab"]


@pytest.mark.parametrize(("endpoint", "case"), [
    ("/api/cdm", "host"), ("/api/cdm", "short-path-and-query"), ("/api/cdm", "info"),
    ("/api/cdm", "short-info"),
    ("/api/cdm", "numeric-info"), ("/api/cdm", "encoded-host"),
    ("/api/cdm", "auth-schema"), ("/api/cdm/routes", "auth-schema"),
    ("/api/cdm", "numeric"), ("/api/cdm/routes", "numeric"), ("/api/cdm/route", "numeric"),
    ("/api/cdm", "names"), ("/api/cdm/routes", "names"), ("/api/cdm/route", "names"),
    ("/api/cdm", "types"), ("/api/cdm/routes", "types"), ("/api/cdm/route", "types"),
    ("/api/cdm", "booleans"),
    ("/api/cdm", "invalid-inventory"), ("/api/cdm/routes", "invalid-inventory"),
    ("/api/cdm/route", "invalid-inventory"),
])
def test_cdm_endpoints_filter_remote_config_metadata(tmp_path, monkeypatch, endpoint, case):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    marker = "fixture-route-" + "credential"
    encoded = "%66" + marker[1:]
    double_encoded = "%25" + encoded[1:]
    cases = {
        "host": f"auth: {{header: {marker}}}\nremote_cdm:\n"
                f"  - {{name: lab, host: https://cdm.invalid/prefix-{marker}/playready}}\n",
        "short-path-and-query": "credentials: {value: abc}\nremote_cdm:\n"
                                "  - {name: lab, host: 'https://cdm.invalid/abc/abcd?device=abc&safe=abcd'}\n",
        "info": f"credentials: {{value: {marker}}}\n",
        "short-info": "credentials: {value: abc}\n",
        "numeric-info": "serve: {users: {2750: {pin: 2845}}}\n",
        "encoded-host": f"auth: {{value: {marker}, pin: abc}}\nremote_cdm:\n"
                        f"  - {{name: lab, host: 'https://cdm.invalid/prefix-{encoded}/playready?"
                        f"device={double_encoded}&pin=%61bc&safe=abcd#{double_encoded}'}}\n"
                        f"  - {{name: '{encoded}'}}\n",
        "auth-schema": "auth: {type: widevine, Header_Name: alpha, method: bearer, value: fixture-hidden}\n"
                       "remote_cdm:\n  - {name: alpha, type: widevine, device_name: bearer}\n"
                       "  - {name: fixture-hidden, type: widevine}\n",
        "numeric": "serve: {users: {2750: {pin: &pin 2845}}}\nremote_cdm:\n"
                   "  - {name: lab, security_level: *pin, system_id: 2750}\n",
        "names": f"auth: {{value: &labs {marker}}}\nremote_cdm:\n"
                 "  - {name: lab}\n  - {name: [*labs]}\n  - {name: {secret: inline}}\n  - {name: 789}\n",
        "types": f"auth: {{value: &labs {marker}}}\nremote_cdm:\n"
                 "  - {name: lab, type: [*labs]}\n  - {name: other, type: {secret: inline}}\n",
        "booleans": "remote_cdm:\n  - {name: lab, host: true, device_name: true, device_type: false}\n",
        "invalid-inventory": "remote_cdm: 17\n",
    }
    conf = tmp_path / "unshackle.yaml"
    conf.write_text(cases[case])
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "old.wvd", b"WVD")
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    info = {"info": {"company": f"https://fixture-user:fixture-pass@cdm.invalid/{marker}"},
            "short-info": {"serial": "abc"},
            "numeric-info": {"system_id": 2750, "serial": 2845, "level": 3,
                             "reprovisionable": True, "vmp": True, "unreadable": False},
            "encoded-host": {"company": double_encoded}}
    monkeypatch.setattr(web, "cdm_details", lambda: ({("widevine", "old"): info[case]} if case in info else {}, None))
    monkeypatch.setattr(web, "cdm_tests", dict)
    monkeypatch.setattr(web, "keep_unshackle_yaml", lambda _: None)
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(configure=lambda _: None, settings={}, services=lambda: []))
    app = aiohttp_web.Application()
    app.router.add_get("/api/cdm", web.list_cdm)
    app.router.add_get("/api/cdm/routes", web.list_cdm_routes)
    app.router.add_post("/api/cdm/{action:route}", web.cdm_action)

    async def go():
        async with TestClient(TestServer(app)) as client:
            response = (await client.post(endpoint, json={"service": "NF", "widevine": "old"})
                        if endpoint.endswith("/route") else await client.get(endpoint))
            assert response.status == 200
            return await response.text()

    body = asyncio.run(go())
    assert marker not in body and "inline" not in body
    result = json.loads(body)
    if case == "auth-schema":
        group = result["remote"] if endpoint == "/api/cdm" else result["devices"]
        assert [device["name"] for device in group if device["name"] != "old"] == ["alpha"]
        if endpoint == "/api/cdm":
            assert group[0]["type"] == "widevine"
            assert group[0]["device_name"] == "bearer"
    elif case == "numeric-info":
        info = result["devices"][0]["info"]
        assert set(info) == {"level", "reprovisionable", "vmp", "unreadable"}
        assert info["level"] == 3
        assert info["reprovisionable"] is True
        assert info["vmp"] is True
        assert info["unreadable"] is False
    elif case == "info":
        assert result["devices"][0]["info"] == {"company": "https://***@cdm.invalid/***"}
    elif case == "short-info":
        assert result["devices"][0]["info"] == {"serial": "***"}
    elif endpoint == "/api/cdm":
        remote = result["remote"]
        assert [d["name"] for d in remote] == ({"invalid-inventory": [], "types": ["lab", "other"]}.get(case, ["lab"]))
        if case == "host":
            assert remote[0]["host"] == "https://cdm.invalid/prefix-***/playready"
        elif case == "short-path-and-query":
            assert remote[0]["host"] == "https://cdm.invalid/***/abcd?device=***&safe=abcd"
        elif case == "encoded-host":
            assert remote[0]["host"] == "https://cdm.invalid/***/playready?device=***&pin=***&safe=abcd#***"
            assert result["devices"][0]["info"] == {"company": "***"}
        elif case == "types":
            assert all(d["type"] == d["label"] == "" and not d["editable"] for d in remote)
        elif case == "booleans":
            assert not {"host", "device_name", "device_type"} & remote[0].keys()
    else:
        remote = [d for d in result["devices"] if d["remote"]]
        assert [d["name"] for d in remote] == ({"invalid-inventory": [], "types": ["lab", "other"]}.get(case, ["lab"]))
        assert all(d["level"] == "" for d in remote)
    if case == "numeric":
        assert "2750" not in body and "2845" not in body


@pytest.mark.parametrize("kind", ["*marker", "[*marker]", "{}"])
def test_cdm_remote_save_error_masks_credential_name_and_unsupported_type(tmp_path, monkeypatch, kind):
    from aiohttp import web as aiohttp_web
    from unshacklarr import cdm, web

    marker = "fixture-route-" + "credential"
    conf = tmp_path / "unshackle.yaml"
    source = f"auth: {{value: &marker {marker}}}\nremote_cdm:\n  - {{name: *marker, type: {kind}}}\n"
    conf.write_text(source)
    monkeypatch.setattr(web, "cdm_paths", lambda: (conf, *cdm.folders(conf)))

    async def body():
        return {"was": marker, "form": {"name": "lab", "type": "decrypt_labs"}}

    with pytest.raises(aiohttp_web.HTTPBadRequest) as error:
        asyncio.run(web.cdm_action(SimpleNamespace(match_info={"action": "remote-save"}, json=body)))
    assert error.value.text == "*** is a custom remote CDM: change it in unshackle.yaml"
    assert conf.read_text() == source


@pytest.mark.parametrize("folder", [True, False, "false"])
def test_cdm_delete_api_targets_the_selected_playready_device(tmp_path, monkeypatch, folder):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    conf.write_text("cdm: {}\n")
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "play.prd", b"PRD")
    file, directory = paths[2] / "play.prd", paths[2] / "play"
    directory.mkdir()
    tests = tmp_path / "cdm-tests.json"
    tests.write_text(json.dumps({"PlayReady:play": {"ok": True}}))
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "CDM_TESTS", tests)
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(configure=lambda _: None, settings={}, services=lambda: []))
    app = aiohttp_web.Application()
    app.router.add_post("/api/cdm/{action:delete}", web.cdm_action)

    async def go():
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/cdm/delete", json={"name": "play", "kind": "PlayReady", "folder": folder})
            return response.status, await response.text()

    code, body = asyncio.run(go())
    if folder == "false":
        assert (code, body) == (400, "No such device")
        assert file.is_file() and directory.is_dir()
    else:
        assert code == 200
        assert file.is_file() is folder
        assert directory.is_dir() is (not folder)
        assert json.loads(body)["devices"][0]["folder"] is (not folder)
    assert json.loads(tests.read_text()) == ({} if folder is False else {"PlayReady:play": {"ok": True}})


def test_cdm_route_and_remote_metadata_only_expose_drm_levels(tmp_path, monkeypatch):
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    conf.write_text(
        "label: &label private setting value\n"
        "remote_cdm:\n"
        "  - {name: alias, system_id: *label, security_level: *label}\n"
        "  - {name: boolean, system_id: true, security_level: false}\n"
        "  - {name: numeric, system_id: 26830, security_level: 3000}\n"
        "  - {name: too_large, security_level: 12345}\n"
    )
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "valid.wvd", b"WVD\x02\x02\x03")
    cdm.add(*paths[1:], "out_of_range.wvd", b"WVD\x02\x02\x0a")
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: [])

    levels = {d["name"]: d["level"] for d in web.cdm_routes()["devices"]}
    assert levels == {"alias": "", "boolean": "", "numeric": 3000, "too_large": "", "valid": "L3", "out_of_range": ""}
    remote = {d["name"]: d for d in cdm.state(*paths)["remote"]}
    for name in ("alias", "boolean"):
        assert "system_id" not in remote[name] and "security_level" not in remote[name]
    assert remote["numeric"]["system_id"] == 26830
    assert remote["numeric"]["security_level"] == 3000


@pytest.mark.parametrize("source", ["result", "exception", "cache"])
@pytest.mark.parametrize("rotate", [False, True])
@pytest.mark.parametrize(("query", "config_shape"), [
    ("q7", "single"),
    ("%71%37", "single"),
    ("%71%37", "multiple"),
])
def test_cdm_api_masks_config_credentials_in_device_test_errors(tmp_path, monkeypatch, source, rotate, query, config_shape):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    marker = "fixture-device-" + "credential"
    current = ("updated-device-" + "credential") if rotate else marker
    latest = "z82" if rotate else "q4"
    error = (
        f"Rejected [q4] [{latest}] [at]. Upstream rejected q4. "
        f"Rejected {marker} with {current} using k19 and q7 at https://example-user:example-pass@cdm.invalid "
        f"for tv_sl3000 k19.prd v1.k19 at-1. GET https://cdm.invalid/playready?key={query}."
    )
    masked = (
        "Rejected [***] [***] [***]. Upstream rejected ***. "
        "Rejected *** with *** using *** *** *** *** https://***@cdm.invalid "
        "for tv_sl3000 k19.prd v1.k19 at-1. GET https://cdm.invalid/playready?key=***."
    )
    conf = tmp_path / "unshackle.yaml"
    prefix = "dl: {}\n---\n" if config_shape == "multiple" else ""
    initial = f"{prefix}auth: {{headers: [{marker}, k19, q7, and, at, q4]}}\ncdm: {{NF: old}}\n"
    conf.write_text(initial)
    cdm.add(tmp_path / "WVDs", tmp_path / "PRDs", "old.wvd", b"WVD")
    cache = tmp_path / "cdm_tests.json"
    monkeypatch.setattr(web, "CDM_TESTS", cache)
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "unshackle_config_dir", str(tmp_path))
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))

    def call(*args, **kwargs):
        if rotate:
            conf.write_text(f"{prefix}auth: {{headers: [{current}, z82]}}\ncdm: {{NF: old}}\n")
        if source == "exception":
            raise web.UnshackleError(error)
        return {"ok": False, "error": error}

    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(call=call, services=lambda: []))
    if source == "cache":
        if rotate:
            conf.write_text(initial.replace(marker, f"{marker}, {current}, z82"))
        web.note_cdm_test("Widevine:old", {"ok": False, "error": error})
    app = aiohttp_web.Application()
    app.router.add_post("/api/cdm/test", web.cdm_test)
    app.router.add_get("/api/cdm", web.list_cdm)

    async def go():
        async with TestClient(TestServer(app)) as client:
            if source != "cache":
                response = await client.post("/api/cdm/test", json={"kind": "Widevine", "name": "old"})
                if source == "exception":
                    assert response.status == 502
                    assert await response.text() == masked
                    assert not cache.exists()
                else:
                    assert response.status == 200
                    assert (await response.json())["error"] == masked
                    assert web.cdm_tests()["Widevine:old"]["error"] == masked
            response = await client.get("/api/cdm")
            assert response.status == 200
            device = (await response.json())["devices"][0]
            if source == "exception":
                assert device["test"] is None
            else:
                assert device["test"]["error"] == masked

    asyncio.run(go())


@pytest.mark.parametrize("source", ["result", "exception"])
def test_cdm_api_masks_single_char_rotated_credentials(tmp_path, monkeypatch, source):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    error = "Rejected [x] and [z] at https://127.0.0.1:8786/v1.2 for device-x."
    masked = "Rejected [***] and [***] at https://127.0.0.1:8786/v1.2 for device-x."
    conf = tmp_path / "unshackle.yaml"
    conf.write_text("auth: {headers: [x]}\ncdm: {NF: old}\n")
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "old.wvd", b"WVD")
    cache = tmp_path / "cdm_tests.json"
    monkeypatch.setattr(web, "CDM_TESTS", cache)
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))

    def call(*args, **kwargs):
        conf.write_text("auth: {headers: [z]}\ncdm: {NF: old}\n")
        if source == "exception":
            raise web.UnshackleError(error)
        return {"ok": False, "error": error}

    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(call=call, services=lambda: []))
    app = aiohttp_web.Application()
    app.router.add_post("/api/cdm/test", web.cdm_test)
    app.router.add_get("/api/cdm", web.list_cdm)

    async def go():
        async with TestClient(TestServer(app)) as client:
            posted = await client.post("/api/cdm/test", json={"kind": "Widevine", "name": "old"})
            listed = await client.get("/api/cdm")
            assert listed.status == 200
            device = (await listed.json())["devices"][0]
            if source == "exception":
                assert posted.status == 502
                assert await posted.text() == masked
                assert device["test"] is None
            else:
                assert posted.status == 200
                assert (await posted.json())["error"] == masked
                assert web.cdm_tests()["Widevine:old"]["error"] == masked
                assert device["test"]["error"] == masked

    asyncio.run(go())


@pytest.mark.parametrize(("credential", "error", "masked"), [
    ("q7", "GET https://[::1]/playready?key=%71%37.", "GET https://[::1]/playready?key=***."),
    ("q7", "GET https://[::1]:8786/playready?key=%71%37.", "GET https://[::1]:8786/playready?key=***."),
    ("q7", "GET https://[::1]/%71%37/playready.", "GET https://[::1]/***/playready."),
    (
        "q7",
        "GET https://user:pass@[::1]/playready?key=%71%37.",
        "GET https://***@[::1]/playready?key=***.",
    ),
    ("secret", "GET https://[::1]/playready?key=%73%65%63%72%65%74.", "GET https://[::1]/playready?key=***."),
    ("q7", "[https://[::1]:8786/playready?key=%71%37]", "[https://[::1]:8786/playready?key=***]"),
    ("q7", "[https://cdm.invalid/playready?key=%71%37].", "[https://cdm.invalid/playready?key=***]."),
], ids=["query", "port", "path", "userinfo", "prose", "bracketed-ipv6", "bracketed-hostname"])
def test_cdm_api_masks_url_credentials_in_prose(tmp_path, monkeypatch, credential, error, masked):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    conf.write_text(f"auth: {{headers: [{credential}]}}\n")
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "old.wvd", b"WVD")
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "CDM_TESTS", tmp_path / "cdm_tests.json")
    monkeypatch.setattr(web, "cdm_details", lambda: ({}, None))
    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(
        call=lambda *args, **kwargs: {"ok": False, "error": error},
        services=lambda: [],
    ))
    app = aiohttp_web.Application()
    app.router.add_post("/api/cdm/test", web.cdm_test)
    app.router.add_get("/api/cdm", web.list_cdm)

    async def go():
        async with TestClient(TestServer(app)) as client:
            posted = await client.post("/api/cdm/test", json={"kind": "Widevine", "name": "old"})
            listed = await client.get("/api/cdm")
            assert (posted.status, listed.status) == (200, 200)
            posted_error = (await posted.json())["error"]
            listed_error = (await listed.json())["devices"][0]["test"]["error"]
            assert (posted_error, listed_error) == (masked, masked)

    asyncio.run(go())


@pytest.mark.parametrize("source", ["details", "reprovision", "alert"])
def test_cdm_diagnostic_paths_mask_short_credentials(tmp_path, monkeypatch, source):
    from aiohttp import web as aiohttp_web
    from aiohttp.test_utils import TestClient, TestServer
    from unshacklarr import cdm, web

    conf = tmp_path / "unshackle.yaml"
    initial = "auth: {headers: [q4, q7, at]}\ncdm: {NF: tv_sl3000}\n"
    conf.write_text(initial)
    paths = (conf, *cdm.folders(conf))
    cdm.add(*paths[1:], "tv_sl3000.prd", b"PRD")
    error = (
        "Rejected [q4] [z82] [at]. Upstream rejected q4. "
        "GET https://cdm.invalid/playready?key=q7. "
        "GET https://cdm.invalid/%61%74/?key=%71%37#%71%34! "
        "While testing for tv_sl3000 and /at/."
    )
    masked = (
        "Rejected [***] [***] [***]. Upstream rejected ***. "
        "GET https://cdm.invalid/playready?key=***. "
        "GET https://cdm.invalid/***/?key=***#***! "
        "While testing for tv_sl3000 and /***/."
    )
    monkeypatch.setattr(web, "cdm_paths", lambda: paths)
    monkeypatch.setattr(web, "CDM_TESTS", tmp_path / "cdm_tests.json")

    def call(method, path, **kwargs):
        if method == "GET" and source == "alert":
            return {"devices": []}
        conf.write_text(initial.replace("q4, q7, at", "z82"))
        if source == "alert":
            return {"error": error, "ok": False}
        raise web.UnshackleError(error)

    monkeypatch.setattr(web, "UNSHACKLE", SimpleNamespace(call=call, services=lambda: []))
    if source == "alert":
        sent = []
        settings = {"events": {"disk": False, "cookies": False, "precheck": False, "cdm": True}}
        monkeypatch.setattr(web, "read_config", lambda: {"notifications": settings})
        monkeypatch.setattr(web, "ALERTS_FILE", tmp_path / "alerts.json")
        monkeypatch.setattr(web.sonarr_sync, "notify", lambda _, level, title, message, **kwargs: sent.append(message))
        web.check_alerts()
        assert len(sent) == 1 and sent[0].startswith(masked + ". Used by NF")
        assert web.cdm_tests()["PlayReady:tv_sl3000"]["error"] == masked
        return

    app = aiohttp_web.Application()
    app.router.add_get("/api/cdm", web.list_cdm)
    app.router.add_post("/api/cdm/reprovision", web.cdm_reprovision)

    async def go():
        async with TestClient(TestServer(app)) as client:
            if source == "reprovision":
                response = await client.post("/api/cdm/reprovision", json={"name": "tv_sl3000"})
                assert response.status == 400
                assert await response.text() == masked
            else:
                response = await client.get("/api/cdm")
                assert response.status == 200
                state = await response.json()
                assert state["details_error"] == masked
                assert state["devices"][0]["name"] == "tv_sl3000"

    asyncio.run(go())


@pytest.mark.parametrize("route", [{}, {"widevine": None, "playready": ""}, {"PlayReady": None, "Widevine": "old"}])
def test_empty_cdm_routes_do_not_satisfy_download_preflight(route):
    from unshacklarr.sync import no_cdm

    backend = SimpleNamespace(cdm_config=lambda: {"default": route, "NF": route})
    assert no_cdm("NF", backend=backend).startswith("No CDM for NF")
    backend.cdm_config = lambda: {"default": route, "NF": "none"}
    assert not no_cdm("NF", backend=backend)


@pytest.mark.parametrize(("entry", "missing"), [
    ({"widevine": None, "playready": ""}, True),
    ({"PlayReady": None, "Widevine": "old"}, True),
    ({"Widevine": None, "PlayReady": "tv"}, False),
    ({"PlayReady": "tv", "Widevine": "old"}, False),
    ({"widevine": ""}, True),
    ({"widevine": "none"}, True),
    ({"widevine": " ", "playready": "none"}, True),
    ({"profile": {"widevine": "local"}}, False),
    ({"widevine": "old"}, False),
    ("none", False),
    ({}, False),
    ("", False),
    (None, False),
])
def test_download_cdm_preflight_uses_service_override_before_default(entry, missing):
    from unshacklarr.sync import no_cdm

    backend = SimpleNamespace(cdm_config=lambda: {"DeFaUlT": {"widevine": "fallback"}, "nF": entry})
    assert bool(no_cdm("NF", backend=backend)) is missing


@pytest.mark.parametrize(("mapping", "missing"), [
    ({"default": "browser", "NF": {"example": None}}, False),
    ({"default": {}, "NF": {"example": None}}, True),
    ({"nf": {"playready": None, "widevine": "old"}, "NF": "browser"}, False),
    ({"DEFAULT": "none", "default": "browser", "NF": {}}, False),
    ({"default": "browser", "NF": {"playready": None, "widevine": "old", "example": None}}, True),
])
def test_download_cdm_preflight_matches_upstream_lookup_and_profile_fallback(mapping, missing):
    from unshacklarr.sync import no_cdm

    backend = SimpleNamespace(cdm_config=lambda: mapping)
    assert bool(no_cdm("NF", backend=backend)) is missing


@pytest.mark.parametrize(("mapping", "allowed"), [
    ({"default": "browser", "NF": {"playready": None, "1080": "tv"}}, True),
    ({"default": "browser", "NF": {"playready": None, "1080": None}}, False),
    ({"default": "none"}, False),
    ({"default": "browser", "NF": ["old"]}, False),
], ids=["quality-device", "empty-quality", "default-none", "list-override"])
def test_download_cdm_preflight_matches_quality_and_override_rules(tmp_path, mapping, allowed):
    from unshacklarr import sync

    backend = SimpleNamespace(cdm_config=lambda: mapping, dl_config=lambda: {}, services=lambda: [], settings={})
    show = {"service": "NF", "title": "example"}
    reason = sync.no_cdm("NF", backend=backend)
    if allowed:
        assert sync.download_request(show, {}, "S01E01", tmp_path, backend) == {
            "service": "NF", "title_id": "example", "wanted": ["S01E01"], "output_dir": str(tmp_path),
        }
        assert reason == ""
    else:
        with pytest.raises(ValueError, match="No CDM for NF"):
            sync.download_request(show, {}, "S01E01", tmp_path, backend)
        assert reason.startswith("No CDM for NF")


@pytest.mark.parametrize("availability", ["missing", "shadowed"])
def test_cdm_read_only_route_alert_has_no_device_picker(availability):
    from test_ui_misc import node

    alerts = node(r"""
const src = read(process.argv[1]);
const device = (kind) => ({ name: "unavailable", kind, used_by: [] });
const shadowed = process.argv[2] === "shadowed";
let alerts;
const ctx = sandbox({
  $: (sel) => sel === "#cdm-alerts" ? { replaceChildren: (...kids) => { alerts = kids; } } : any,
  keepFocus: (_box, draw) => draw(), svcName: String,
  S: { config: { series: {}, settings: {} } },
  cdmData: {
    folder: "/cdm", services: [], routes: {
      AMZN: { widevine: "unavailable", advanced: true }, NF: { widevine: "unavailable" },
    },
    devices: shadowed ? [device("Widevine")] : [],
    remote: shadowed ? [device("PlayReady")] : [],
  },
  cdmFilter: "all", cdmQuery: "", cdmShowUnused: false, cdmRunning: new Set(),
  COUNT: { device: String, moreDevice: String, problem: String },
});
vm.runInContext(grab(src, /const cdmCard = [\s\S]*?\.\.\.body\);\n/)
  + grab(src, /^const cdmUsageName = .*$/m) + "\n"
  + ["cdmTitle", "cdmStatus", "cdmShort", "renderCdm", "remoteRow"].map((name) =>
    grab(src, new RegExp(`function ${name}\\b[\\s\\S]*?\\n}\\n`))).join("\n"), ctx);
ctx.renderCdm();
const text = (node) => typeof node === "string" ? node : node.textContent ?? node.kids.map(text).join("");
console.log(JSON.stringify(alerts.map((alert) => [text(alert.kids[0]), ...alert.kids.slice(1).map(text)])));
""", str(STATIC / "js" / "cookies-cdm.js"), availability)
    assert alerts == [
        ["AMZN uses unavailable, which is not in the CDM folder"],
        ["NF uses unavailable, which is not in the CDM folder", "Pick a device"],
    ]


def test_cdm_management_submits_the_selected_playready_file_or_folder():
    from test_ui_misc import node

    calls = node(r"""
const src = read(process.argv[1]);
const devices = [false, true].map((folder) => ({ name: "play", kind: "PlayReady", folder, used_by: [] }));
let cards, menu;
const calls = [];
const data = { folder: "/cdm", services: [], devices, remote: [], routes: {} };
const ctx = sandbox({
  $: (sel) => sel === "#cdm-list" ? { replaceChildren: (...kids) => { cards = kids; } } : any,
  keepFocus: (_box, draw) => draw(), COUNT: { device: String, moreDevice: String, problem: String },
  cdmData: data, cdmFilter: "all", cdmQuery: "", cdmShowUnused: true, cdmRunning: new Set(),
  S: { config: { series: {}, settings: {} } },
  cdmPopAt: (_anchor, _title, box) => { menu = box; }, confirmClick: () => true,
  api: async (path, { method, body }) => { calls.push([path, method, JSON.parse(body)]); return data; },
});
vm.runInContext(grab(src, /const cdmCard = [\s\S]*?\.\.\.body\);\n/)
  + grab(src, /^const cdmUsageName = .*$/m) + "\n"
  + ["cdmTitle", "cdmStatus", "cdmShort", "renderCdm"].map((name) =>
    grab(src, new RegExp(`function ${name}\\b[\\s\\S]*?\\n}\\n`))).join("\n"), ctx);
const walk = (n) => [n, ...(n?.kids || []).flatMap(walk)];
(async () => {
  for (const shown of ["play.prd", "play/"]) {
    ctx.renderCdm();
    const row = walk(cards[1]).find((n) => n?.className?.startsWith("cdm-dev ")
      && walk(n).some((kid) => kid?.textContent === shown));
    walk(row).find((n) => n?.title === "Actions").onclick({ currentTarget: any });
    await menu.kids.find((b) => b?.kids?.[0]?.textContent === "Delete").onclick({ currentTarget: any });
  }
  console.log(JSON.stringify(calls));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", str(STATIC / "js" / "cookies-cdm.js"))
    assert calls == [
        ["/api/cdm/delete", "POST", {"name": "play", "kind": "PlayReady", "folder": False}],
        ["/api/cdm/delete", "POST", {"name": "play", "kind": "PlayReady", "folder": True}],
    ]


@pytest.mark.parametrize("usage_format", ["keyed", "omitted"])
def test_cdm_route_controls_filter_slots_and_render_the_saved_readback(usage_format):
    from test_ui_misc import node

    shown = node(r"""
const src = read(process.argv[1]);
const keyed = process.argv[2] === "keyed";
const device = (name, kind) => ({ name, kind, used_by: [] });
const data = {
  folder: "/cdm", services: ["NF", "AMZN", "YT", "FLOW"], map: { default: "beta", YT: "none" },
  routes: {
    default: { widevine: "alpha", preferred: "widevine" },
    NF: { widevine: "alpha", playready: "beta", preferred: "widevine" },
    AMZN: { advanced: true, devices: ["alpha"] }, YT: { no_cdm: true }, FLOW: { advanced: true, no_cdm: true },
  },
  devices: [device("alpha", "Widevine"), device("beta", "PlayReady"), device("beta", "Widevine"), device("wv-api", "PlayReady"),
    { ...device("alpha", "PlayReady"), routable: false },
    { ...device("certificates", "PlayReady"), folder: true, routable: false }],
  remote: [device("wv-api", "Widevine"), device("pr-api", "PlayReady"),
    device("wv-api", "Widevine"),
    device("outside/device", "Widevine"), device("@lab", "PlayReady"), device("none", "PlayReady")],
};
let drawn, list;
const calls = [];
const ctx = sandbox({
  $: (sel) => sel === "#cdm-list" ? { replaceChildren: (...kids) => { drawn = kids[0]; } } : any,
  el: (tag, props, ...kids) => ({ ...el(tag, { value: "", ...props }, ...kids),
    replaceChildren(...k) { this.kids = k; }, append(...k) { this.kids.push(...k); }, get children() { return this.kids; } }),
  keepFocus: (_box, draw) => draw(), COUNT: { device: String, moreDevice: String, problem: String },
  cdmData: data, cdmFilter: "all", cdmQuery: "", cdmTesting: false, cdmShowUnused: false,
  cdmRunning: new Set(), S: { config: { series: {}, settings: {} } },
  svcName: String, trWith: (s, v) => s.replace("{0}", v),
  cdmPopAt: (_anchor, _title, _q, box) => { list = box; }, closeCdmPop() {},
  api: async (path, { method, body }) => {
    const sent = JSON.parse(body);
    calls.push([path, method, sent]);
    const routes = { ...data.routes };
    if (sent.widevine === null && sent.playready === null) delete routes[sent.service];
    else routes[sent.service] = {
      ...routes[sent.service], widevine: "alpha", playready: "beta", preferred: "playready", devices: ["beta", "alpha"],
    };
    const used_by = sent.service === "default" && keyed ? {
      remote: { "wv-api": [["HIDDEN"], []], "pr-api": [[]] },
      local: { "Widevine:0:alpha": ["AMZN", "HIDDEN", "NF", "default"], "PlayReady:0:beta": ["NF", "default"],
        "Widevine:0:beta": [], "PlayReady:0:wv-api": [], "PlayReady:0:alpha": [] },
    } : undefined;
    return { devices: [{ name: "safe metadata only" }], map: { ...data.map, [sent.service]: routes[sent.service] }, routes, used_by };
  },
});
vm.runInContext(grab(src, /const cdmCard = [\s\S]*?\.\.\.body\);\n/)
  + grab(src, /^const cdmUsageName = .*$/m) + "\n"
  + ["cdmTitle", "cdmStatus", "cdmShort", "renderCdm", "cdmPicker"].map((name) =>
    grab(src, new RegExp(`function ${name}\\b[\\s\\S]*?\\n}\\n`))).join("\n"), ctx);
const walk = (n) => [n, ...(n?.kids || []).flatMap(walk)];
const row = (label) => walk(drawn).find((n) => n?.className?.split(" ").includes("cdm-grp")
  && n.kids[0]?.textContent === label);
const buttons = (n) => walk(n).filter((k) => k?.tag === "button");
const readText = (n) => walk(n).map((k) => k?.textContent || "").join(" ");
const labeled = (n, label) => buttons(n).find((b) => (b.ariaLabel || readText(b).trim()).startsWith(label));
const optionNames = () => buttons(list).map((b) => b.kids[0].textContent);
(async () => {
  ctx.renderCdm();
  const def = row("Default"), nf = row("NF"), advanced = row("AMZN"), none = row("YT");
  const widevine = labeled(def, "Widevine"), playready = labeled(def, "PlayReady");
  const report = {
    defaultSlots: !!widevine && !!playready, serviceSlots: !!labeled(nf, "Widevine") && !!labeled(nf, "PlayReady"),
    preferred: !!labeled(nf, "Preferred DRM"),
    readOnly: readText(advanced).includes("Read-only") && !buttons(advanced).length,
    noCdm: readText(none).includes("No CDM") && !readText(def).includes("No CDM"),
    readOnlyNoCdm: readText(row("FLOW")).includes("No CDM") && !buttons(row("FLOW")).length,
    widevineAvailable: widevine?.title === "Change default device",
  };
  if (widevine && playready) {
    widevine.onclick({ currentTarget: widevine });
    report.widevineOptions = optionNames();
    playready.onclick({ currentTarget: playready });
    report.playreadyOptions = optionNames();
    await buttons(list).find((b) => b.kids[0].textContent.startsWith("pr-api"))?.onclick();
    report.inventoryPreserved = ctx.cdmData.folder === "/cdm" && ctx.cdmData.devices === data.devices && ctx.cdmData.remote === data.remote;
    report.usage = ctx.cdmData.devices.map((d) => d.used_by);
    report.remoteUsage = ctx.cdmData.remote.map((d) => d.used_by);
    report.readback = readText(row("Default")).includes("beta") && !readText(row("Default")).includes("pr-api");
    const preferred = labeled(row("NF"), "Preferred DRM");
    await preferred.onclick({ currentTarget: preferred });
    const inherit = labeled(row("NF"), "Use default");
    await inherit.onclick({ currentTarget: inherit });
    report.inherited = !ctx.cdmData.routes.NF && ctx.cdmData.devices[1].used_by.join() === "default";
    ctx.cdmData.read_only = true;
    playready.onclick({ currentTarget: playready });
    await buttons(list).find((b) => b.kids[0].textContent.startsWith("pr-api"))?.onclick();
    if (keyed) {
      data.devices = [data.devices[2]];
      ctx.renderCdm(false, { routes: data.routes, used_by: {
        remote: { "wv-api": [["NF"], []], "pr-api": [[]] },
        local: { "Widevine:0:alpha": ["NF"], "Widevine:0:beta": [] },
      } });
      report.staleLocalUsage = data.devices[0].used_by;
      report.duplicateRemoteUsage = data.remote.filter((d) => d.name === "wv-api").map((d) => d.used_by);
    }
  }
  console.log(JSON.stringify({ ...report, calls }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", str(STATIC / "js" / "cookies-cdm.js"), usage_format)
    assert shown == {
        "defaultSlots": True, "serviceSlots": True, "preferred": True, "readOnly": True, "noCdm": True,
        "readOnlyNoCdm": True, "widevineAvailable": True,
        "widevineOptions": ["alpha · WV", "wv-api · Remote WV"],
        "playreadyOptions": ["beta · PR", "pr-api · Remote PR"], "readback": True,
        "inventoryPreserved": True,
        "usage": [["AMZN", "HIDDEN", "NF", "default"] if usage_format == "keyed" else ["AMZN", "NF", "default"],
                  ["NF", "default"], [], [], [], []],
        "remoteUsage": [["HIDDEN"] if usage_format == "keyed" else [], [], [], [], [], []], "inherited": True,
        **({"staleLocalUsage": [], "duplicateRemoteUsage": [["NF"], []]} if usage_format == "keyed" else {}),
        "calls": [
            ["/api/cdm/route", "POST", {"service": "default", "playready": "pr-api"}],
            ["/api/cdm/route", "POST", {"service": "NF", "preferred": "playready"}],
            ["/api/cdm/route", "POST", {"service": "NF", "widevine": None, "playready": None}],
        ],
    }


def direct_body():
    return {"service": "TEST", "titleId": "title", "items": [{"id": "film", "label": "My film"}]}


@pytest.mark.parametrize("changes", [
    {"episodeIds": [1]}, {"replace": False}, {"unknown": True}, {"service": "MISSING"}, {"items": []},
    {"items": [{"id": 1, "label": "Film"}]}, {"items": [{"id": "f", "label": "<Film>"}]},
    {"items": [{"id": "f", "label": "Film", "extra": 1}]}, {"options": {"--wanted": "S01E01"}},
    {"options": {"--quality": True}}, {"serviceOptions": {"--other": False}}, {"outputDir": "/outside"},
])
def test_direct_http_refused_before_admission(tmp_path, monkeypatch, changes):
    web = review_download_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(web.sonarr_sync.UNSHACKLE, "services", lambda: [{"tag": "TEST"}])
    request = SimpleNamespace(json=AsyncMock(return_value=direct_body() | changes))
    with pytest.raises(web.web.HTTPBadRequest) as refusal:
        asyncio.run(web.download(request))
    assert refusal.value.headers["X-Admission-Code"] == "invalid_request"
    assert not web.sonarr_sync.job_store().load()


def test_direct_http_admission_and_duplicate(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setattr(sync, "DOWNLOADS", tmp_path)
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: [{"tag": "TEST"}])
    monkeypatch.setattr(sync, "no_cdm", lambda *args: "")
    launch = Mock()
    monkeypatch.setattr(web, "start_admitted_direct_download", launch, raising=False)
    request = SimpleNamespace(json=AsyncMock(return_value=direct_body()))
    response = json.loads(asyncio.run(web.download(request)).body)
    assert response["outcome"] == "added"
    monkeypatch.setattr(sync, "no_cdm", lambda *args: "Missing CDM")
    assert json.loads(asyncio.run(web.download(request)).body)["outcome"] == "already_queued"
    launch.assert_called_once()
    assert sync.job_store().get_job(response["job_id"]).request.sonarr is None


def test_direct_service_failure_and_retry(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setattr(sync, "DOWNLOADS", tmp_path)
    worker = Mock()
    monkeypatch.setattr(web, "start_admitted_direct_download", worker)
    monkeypatch.setattr(sync.UNSHACKLE, "services", Mock(side_effect=web.UnshackleError("Unavailable")))
    def post(body):
        return json.loads(asyncio.run(web.download(SimpleNamespace(json=AsyncMock(return_value=body)))).body)
    with pytest.raises(web.web.HTTPBadGateway) as refused:
        post(direct_body())
    assert refused.value.headers["X-Admission-Outcome"] == "refused"
    assert not sync.job_store().load()
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: [{"tag": "TEST"}])
    monkeypatch.setattr(sync, "no_cdm", lambda *args: "Missing CDM")
    with pytest.raises(web.web.HTTPBadRequest):
        post(direct_body())
    assert not sync.job_store().load()
    response = post(direct_body() | {"options": {"--cdm": "configured"}})
    batch = response["job_id"]
    sync.release_reserved_start(batch)
    store = sync.job_store()
    store.fail_child(batch, "film", jobs.classify_failure())
    retry = {"retry": True, "batch": batch}
    for extra in ({"itemIds": []}, {"itemIds": None}, {"unknown": True}, {"itemIds": [1]}, {"itemIds": ["wrong"]},
                  {"episodeIds": [1]}):
        with pytest.raises(web.web.HTTPBadRequest):
            post(retry | extra)
        assert store.get_job(batch).state == "failed"
    assert post(retry | {"itemIds": ["film"]}) == response
    assert post(retry | {"itemIds": ["film"]}) == response | {"outcome": "already_queued"}
    assert worker.call_count == 2


def test_direct_resume_follows_attempt_then_stop_cancels_only_live_child(tmp_path, monkeypatch):
    from unshacklarr import jobs

    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setattr(sync, "DOWNLOADS", tmp_path)
    items = tuple(jobs.DirectItemRequest(str(i), f"S1E{i}", "Episode") for i in (1, 2))
    store = sync.job_store()
    batch = store.admit(jobs.DirectDownloadRequest("TEST", "title", items).to_normalized_request(tmp_path)).job_id
    store.start_child_attempt(batch, "1", "retained", backend="")
    checked, cancelled = threading.Event(), threading.Event()
    probes = []
    def observe(identifier):
        probes.append(identifier)
        if len(probes) > 2:
            checked.set()
            assert cancelled.wait(5)
            return {"status": "cancelled"}
        return {"status": "downloading"}
    def cancel(identifier):
        assert identifier == "retained"
        cancelled.set()
    monkeypatch.setattr(sync.UNSHACKLE, "job", observe)
    monkeypatch.setattr(sync.UNSHACKLE, "cancel", cancel)
    monkeypatch.setattr(sync.UNSHACKLE, "download", Mock(side_effect=AssertionError("Unexpected new submission")))
    assert web.resume_queue() == 2
    assert checked.wait(5)
    result = asyncio.run(web.stop_job(SimpleNamespace(match_info={"batch": batch})))
    assert json.loads(result.body)["cancelled"] >= 1
    web.sync_threads[-1].join(5)
    assert not web.sync_threads[-1].is_alive()
    assert set(probes) == {"retained"}
    assert [c.state for c in store.get_job(batch).children] == ["stopped", "cancelled"]


@pytest.mark.parametrize(("field", "flag", "value"), [
    ("options", "--vcodec", ["unknown"]), ("options", "--vbitrate", True), ("options", "--channels", float("nan")),
    ("options", "--channels", float("inf")), ("options", "--remote", 1), ("options", "--lang", [4]),
    ("serviceOptions", "-w", "S1E1"), ("serviceOptions", "--wanted", "S1E1"), ("serviceOptions", "--level", "high"),
    ("serviceOptions", "--level", False), ("serviceOptions", "-o", "elsewhere"), ("serviceOptions", "--help", True),
])
def test_direct_option_schema_refusals(tmp_path, monkeypatch, field, flag, value):
    web = reloaded_web(tmp_path, monkeypatch)
    params = [{"name": "level", "opts": ["--level"], "type": "text", "choices": ["low"]},
              {"name": "wanted", "opts": ["--wanted", "-w"]}, {"name": "output", "opts": ["--output", "-o"]},
              {"name": "help", "opts": ["--help", "-h"], "is_flag": True}]
    monkeypatch.setattr(web.sonarr_sync.UNSHACKLE, "services", lambda: [{"tag": "TEST", "cli_params": [
        p | {"kind": "option"} for p in params]}])
    with pytest.raises(web.web.HTTPBadRequest) as refusal:
        asyncio.run(web.download(SimpleNamespace(json=AsyncMock(return_value=direct_body() | {field: {flag: value}}))))
    assert refusal.value.headers["X-Admission-Code"] == "invalid_request"
    assert not web.sonarr_sync.job_store().load()


@pytest.mark.parametrize(("kind", "value"), [("text", "a\nb"), ("list", ["a\tb"])])
def test_direct_rejects_option_controls(tmp_path, monkeypatch, kind, value):
    web = reloaded_web(tmp_path, monkeypatch)
    with pytest.raises(web.web.HTTPBadRequest):
        web.direct_options({"--test": value}, [{"flag": "--test", "kind": kind}])


def test_direct_schema_follows_backend_route(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    def service(name):
        return [{"tag": "TEST", "cli_params": [{"kind": "option", "name": name, "opts": ["--" + name], "type": "text"}]}]
    monkeypatch.setattr(sync, "DOWNLOADS", tmp_path)
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: service("main"))
    backend = Mock()
    backend.services.return_value = service("other")
    monkeypatch.setattr(sync, "BACKENDS", {"other": backend})
    monkeypatch.setattr(sync, "read_file", lambda: {"service_defaults": {"TEST": {"backend": "other"}}})
    assert web.direct_request(direct_body() | {"serviceOptions": {"--other": "v"}}).effective_options["service_options"] == {"--other": "v"}
    with pytest.raises(web.web.HTTPBadRequest):
        web.direct_request(direct_body() | {"serviceOptions": {"--main": "v"}})


def test_direct_film_activity_from_disk(tmp_path, monkeypatch):
    from unshacklarr import jobs
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    req = jobs.DirectDownloadRequest("TEST", "title", (jobs.DirectItemRequest("film", None, "My film"),)).to_normalized_request(tmp_path)
    store = sync.job_store()
    batch = store.admit(req).job_id
    child = store.complete_child(batch, "film").children[0]
    run = sync.EpisodeRun({}, {"title": "https://example.test/movie?key=" + "private-value", "service": "TEST"},
                          "direct", batch=batch, direct_child=child)
    run.card.update(command="unshackle dl --proxy http://private.example:8080 TEST title",
                    unconfirmed_job={"job_id": "uncertain"})
    run.finish("downloaded")
    request = SimpleNamespace(query={}, method="GET", match_info={"batch": batch})
    assert web.latest_runs() == {}
    assert web.series_health(web.cards_on_disk()) == {}
    assert json.loads(asyncio.run(web.runs(request)).body)[0]["id"] == run.id
    assert json.loads(asyncio.run(web.v1_downloads(request)).body)[0]["state"] == "downloaded"
    assert json.loads(asyncio.run(web.job_options(request)).body)["options"] == {}
    assert "private.example" not in web.diagnostic(run.id)
    assert "private-value" not in json.dumps(web.cards_on_disk())
    run.card["unconfirmed_job"] = {"job_id": "previous"}
    run.save()
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda _: {"status": "downloading"})
    assert web.still_on_serve([], direct=req) == "My film is still downloading from its last try"
    assert json.loads(asyncio.run(web.delete_job(request)).body)["deleted"] == 1


def test_direct_failed_cancel_preserves_pending_submission(tmp_path, monkeypatch):
    from unshacklarr import jobs
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    req = jobs.DirectDownloadRequest("TEST", "title", (jobs.DirectItemRequest("film", None, "Film"),)).to_normalized_request(tmp_path)
    store = sync.job_store()
    batch = store.admit(req).job_id
    submission = jobs.Submission("", "TEST", "title", str(tmp_path), (), web.datetime.now(web.timezone.utc))
    child = store.set_child_submission(batch, "film", submission).children[0]
    card = {"id": "run", "batch": batch, "childId": child.id, "job_id": "remote", "outcome": "running", "step": "downloading"}
    monkeypatch.setattr(web, "run_cards", lambda: [card])
    monkeypatch.setattr(web, "cancel_stop_attempt", Mock(side_effect=web.web.HTTPBadGateway()))
    monkeypatch.setattr(sync, "recover_submission", lambda *_: jobs.AttemptObservation("missing"))
    with pytest.raises(web.web.HTTPBadGateway):
        asyncio.run(web.stop_job(SimpleNamespace(match_info={"batch": batch})))
    assert store.get_job(batch).children[0].submission == submission


def test_direct_legacy_selector_blocks_second_download(tmp_path, monkeypatch):
    from unshacklarr import jobs
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    req = jobs.DirectDownloadRequest("TEST", "title", (jobs.DirectItemRequest("new", "S01E01", "Episode"),))
    request = req.to_normalized_request(tmp_path)
    sync.RUNS_DIR.mkdir(exist_ok=True)
    card = {"batch": "batch", "childId": "batch:direct:TEST:title:old", "selector": "S1E1",
            "sxxeyy": "S1E1", "unconfirmed_job": {"job_id": "running"}}
    (sync.RUNS_DIR / "direct.json").write_text(json.dumps(card))
    monkeypatch.setattr(sync.UNSHACKLE, "job", lambda _: {"status": "downloading"})
    assert web.still_on_serve([], direct=request) == "S1E1 is still downloading from its last try"


def test_direct_remote_schema_validation(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    monkeypatch.setattr(sync, "DOWNLOADS", tmp_path)
    monkeypatch.setattr(sync.UNSHACKLE, "services", lambda: [{"tag": "TEST", "cli_params": []}])
    remote = [{"name": "relay", "services": [{"tag": "TEST", "cli_params": [
        {"kind": "option", "name": "server_identity", "opts": ["--server-identity"], "type": "text"}]}]}]
    monkeypatch.setattr(sync.UNSHACKLE, "remote_services", lambda: remote)
    monkeypatch.setattr(sync.UNSHACKLE, "config", lambda: {"remote_services": ["relay", "down"]})
    parsed = web.direct_request(direct_body() | {
        "options": {"--remote": True, "--server": "relay"},
        "serviceOptions": {"--server-identity": "id-1"},
    })
    assert parsed.effective_options["service_options"] == {"--server-identity": "id-1"}
    monkeypatch.setattr(sync, "no_cdm", lambda *args, **kwargs: "Missing local CDM")
    web.check_direct_job(parsed)
    with pytest.raises(web.web.HTTPBadRequest):
        web.direct_request(direct_body() | {"options": {"--remote": True}})
    with pytest.raises(web.UnshackleError):
        web.direct_request(direct_body() | {"options": {"--remote": True, "--server": "down"}})
    monkeypatch.setattr(sync.UNSHACKLE, "config", lambda: {"remote_services": ["relay"]})
    inferred = web.direct_request(direct_body() | {
        "options": {"--remote": True}, "serviceOptions": {"--server-identity": "id-1"},
    })
    assert inferred.effective_options["service_options"] == {"--server-identity": "id-1"}
    assert inferred.effective_options["options"] == {"--remote": True, "--server": "relay"}
    with pytest.raises(web.web.HTTPBadRequest):
        web.direct_request(direct_body() | {"options": {"--remote": True, "--server": "missing"}})
    with pytest.raises(web.web.HTTPBadRequest):
        web.direct_request(direct_body() | {"options": {"--server": "relay"}})
