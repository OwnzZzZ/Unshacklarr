"""DownStream's web page: which Sonarr series Unshackle downloads, and with which options.

It edits config.yaml, runs the syncs in the background and follows the downloads that
unshackle serve makes. A password protects it: set with the first-run setup, then asked
for by a login page.
"""

import asyncio
import base64
import collections
import copy
import dataclasses
import difflib
import functools
import hashlib
import hmac
import itertools
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unicodedata
import weakref
import zlib
import zoneinfo
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode, parse_qs, unquote, urlparse

import apprise
import requests
import yaml
from aiohttp import web

from unshacklarr import __version__, cdm, cookies, files, i18n, jobs, offsite, options, servicecheck
from unshacklarr.files import CREDENTIALS, PRIVATE, no_credentials, read_json, write_atomic
from unshacklarr import sync as sonarr_sync  # the schedule shows the very downloads the sync will ask for
from unshacklarr.backend import UnshackleError

HERE = Path(__file__).parent
SERIES_FILE = sonarr_sync.CONFIG_FILE
UNSHACKLE = sonarr_sync.UNSHACKLE

UNKNOWN_JOB = "This job is no longer available. Reload the page to see its latest state."
JOB_OVER = "This job has already finished. Reload the page to see its result."
UNKNOWN_DOWNLOAD = "This download is no longer available. Reload the page to see its latest state."
ALREADY_SET_UP = "DownStream is already set up. Sign in instead."
WRONG_SETUP_CODE = "Wrong setup code. Find it in DownStream's startup log (docker logs downstream)."


def sonarr_unreachable(error: Exception) -> str:
    return f"Can't reach Sonarr. Check its address in Settings › Connections › Sonarr and that Sonarr is running, then try again. ({no_credentials(error)})"

# Streaming sites, and the codes a service for each goes by in one Unshackle or another (HBO Max is MAX here,
# HMAX there), best first: for a site no installed service names in its help, the first of them installed.
SITES = {
    "hbomax.com": ("MAX", "HMAX"), "max.com": ("MAX", "HMAX"),
    "tv.apple.com": ("ATV", "ATVP"),
    "primevideo.com": ("AMZN",), "amazon.fr": ("AMZN",), "amazon.de": ("AMZN",), "amazon.com": ("AMZN",),
    "disneyplus.com": ("DSNP",), "canalplus.com": ("CanalPlus",), "crave.ca": ("CRAVE",),
    "m6.fr": ("M6",), "m6plus.fr": ("M6",), "channel4.com": ("ALL4", "C4"),
    # JustWatch/TMDB still links 10 Play as 10play.com.au; the Unshackle TEN service uses 10.com.au.
    "10play.com.au": ("TEN",), "10.com.au": ("TEN",),
    # 9Now: JustWatch AU often wraps www.9now.com.au behind 9now.app.link Branch redirects.
    "9now.com.au": ("NINE",),
}
CHANNEL_NAME = re.compile(r"\b(?:amazon\s+channel|apple\s+tv\s+channel|channels)\b", re.IGNORECASE)
# The host a Channel name sells through, and that host's own brand key (provider_brand).
CHANNEL_HOSTS = {r"\bamazon\s+channel\b": "primevideo", r"\bapple\s+tv\s+channel\b": "appletv"}
# Amazon's and Apple's stores sell seasons; Prime Video and Apple TV+ subscriptions are ordinary services.
PURCHASE_NAME = re.compile(r"^(?:amazon\s+video|apple\s+tv\s+store|itunes)$", re.IGNORECASE)
# A network's own catch-up service, by its name's first words (Sonarr's network): what a series TMDB links to
# nowhere is offered, best code first. Extend per country.
NETWORKS = {"bbc": ("iP",), "cbbc": ("iP",), "channel 4": ("ALL4", "C4"), "e4": ("ALL4", "C4"), "more4": ("ALL4", "C4"),
            "itv": ("ITVX", "ITV"), "channel 5": ("MY5",), "u&": ("UKTV",), "abc (au)": ("iView", "AUBC"), "sbs": ("SBS",),
            "abc tv": ("iView", "AUBC"), "seven network": ("7plus", "SEVEN"), "nine network": ("NINE",),
            "network 10": ("TEN",), "tvnz": ("TVNZ",),
            # the same networks under the other names TVDB (Sonarr) and TMDB use: Australia's free-to-air channels and
            # their streaming services ("ABC" alone is TMDB's name for the US network, so not here)
            "abc iview": ("iView", "AUBC"), "abc kids": ("iView", "AUBC"), "sbs on demand": ("SBS",),
            "seven": ("7plus", "SEVEN"), "7plus": ("7plus", "SEVEN"), "7mate": ("7plus", "SEVEN"),
            "9": ("NINE",), "9now": ("NINE",), "10": ("TEN",), "10 play": ("TEN",), "10play": ("TEN",),
            "m6": ("M6",), "w9": ("M6",), "6ter": ("M6",)}
# A network name another country's network also uses, by its first word: the country NETWORKS means by it.
SHARED_NETWORK_NAMES = {"abc": "au", "sbs": "au"}  # ABC (US); SBS (KR), Korea's


def provider_kind(name: str) -> str:
    """How TMDB names a watch offer: a service (Prime Video and Apple TV+ included), a channel inside
    Amazon/Apple, or a purchase from Amazon's or Apple's store."""
    text = str(name or "").strip()
    if CHANNEL_NAME.search(text):
        return "channel"
    if PURCHASE_NAME.fullmatch(text):
        return "purchase"
    return "native"


def provider_brand(name: str) -> str:
    """Collapse 'Paramount Plus' and 'Paramount+ Amazon Channel' to one brand key."""
    bare = CHANNEL_NAME.sub(" ", str(name or ""))
    text = re.sub(r"\b(?:amazon|apple\s*tv|with ads|premium|basic|standard|free)\b", " ", bare, flags=re.IGNORECASE)
    key = lambda t: re.sub(r"[^a-z0-9]+", "", t.replace("+", " plus ").casefold())
    # Apple TV's own name is all host words: "Apple TV", "Apple TV+" and "Apple TV Amazon Channel" share one key.
    return k if (k := key(text)) not in ("", "plus") else key(bare).removesuffix("plus")


def site_name(host: str) -> str:
    """A site's own name, without subdomain or suffix: binge for binge.com.au, stan for play.stan.com.au."""
    parts = host.lower().split(".")
    second_level = len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("com", "co", "net", "org")
    return re.sub(r"[^a-z0-9]", "", parts[-3] if second_level else parts[-2] if len(parts) >= 2 else parts[0])


def service_for_brand(name: str, domains: dict[str, str]) -> tuple[str, str] | None:
    """The installed service, and its site, of the brand a provider row names ("Binge Amazon Channel": BINGE at
    binge.com.au): a site whose own name is the brand, else one the brand starts with (Foxtel Now: foxtel)."""
    brand = provider_brand(name)
    if len(brand.removesuffix("plus")) < 3:  # too short to name a site safely
        return None
    sites = [(host, tag, site_name(host)) for host, tag in domains.items()]
    exact = {brand, brand.removesuffix("plus")}  # RTL+ at rtl.de
    for same in (lambda label: label in exact, lambda label: len(label) >= 4 and brand.startswith(label)):
        if hit := next(((tag, host) for host, tag, label in sites if same(label)), None):
            return hit
    return None


def rank_watch_providers(providers: list[dict], logos: dict[str, dict] | None = None) -> list[dict]:
    """Calendar logos: each service in TMDB's order, never a Channel (a brand sold inside Amazon or Apple).

    A Channel row shows as its brand: dropped beside the brand's own row, else after the services with the brand's
    own logo from `logos` (provider_logos) or, unknown there, its name. Purchase rows never show.
    The schedule UI slices logos to three; this returns every ranked row for the tooltip.
    """
    rows = [{"name": p.get("name") or "", "logo": p.get("logo"), "kind": provider_kind(p.get("name") or ""),
             "brand": provider_brand(p.get("name") or ""), "section": p.get("section")} for p in providers]
    promos = channel_promos(rows)
    natives = [p for p in rows if p["kind"] == "native" and p["brand"] not in promos]
    brands = [{"name": (logos or {}).get(p["brand"], {}).get("name") or CHANNEL_NAME.sub("", p["name"]).strip(),
               "logo": (logos or {}).get(p["brand"], {}).get("logo"), "brand": p["brand"]}
              for p in rows if p["kind"] == "channel"]
    out: list[dict] = []
    seen: set[str] = set()
    for p in natives + brands:  # TMDB order within each; a brand's own row wins over its Channel
        key = p["brand"] or p["name"]
        if key not in seen:
            seen.add(key)
            out.append({"name": p["name"], "logo": p["logo"]})
    return out


def channel_hosts(rows: list[dict]) -> set[str]:
    """The hosts (provider_brand keys: primevideo, appletv) that sell a Channel among these rows (name, kind)."""
    return {brand for r in rows if r["kind"] == "channel"
            for host, brand in CHANNEL_HOSTS.items() if re.search(host, r["name"], re.I)}


def channel_promos(rows: list[dict]) -> set[str]:
    """For the schedule, which has no links: the hosts whose own rows here are a Channel's free episode, Amazon or
    Apple listed only in the free section beside a Channel they host (Stick, Dexter: Resurrection on Prime Video).
    A subscription, an ad-supported tier (Prime Video with Ads) or any Stream listing is the host's own."""
    return {brand for brand in channel_hosts(rows)
            if all(r.get("section") == "free" for r in rows
                   if r["kind"] == "native" and provider_brand(r["name"]) == brand)}


def provider_logos(providers: list[dict]) -> dict[str, dict]:
    """Each brand's own name and logo from TMDB's provider list (/watch/providers/tv), for a Channel-only brand."""
    out: dict[str, dict] = {}
    for p in providers:
        name = str(p.get("provider_name") or "")
        if provider_kind(name) == "native" and (brand := provider_brand(name)):
            out.setdefault(brand, {"name": name, "logo": logo_url(p.get("logo_path"))})
    return out


def prefer_download_links(links: list[dict], network: str = "") -> list[dict]:
    """The suggestions to show: never a Channel (only its brand, see brand_fallbacks), a purchase, or an
    audio-described or Auslan edition (its service is offered to find, see brand_fallbacks).

    TMDB homepage links are kept only when they are the series' network's catch-up service.
    Distinct URLs stay distinct chips, in JustWatch / first-country scrape order (a service linking several titles
    has them together, its series' own first: named_titles).
    """
    tagged = [{**link, "kind": "native"} for link in links
              # by its link too: a cache from before editions were flagged, kept while TMDB cannot be reached
              if link.get("kind") not in ("purchase", "channel") and not link.get("edition")
              and not accessible_edition(str(link.get("url") or ""))]
    # TMDB's homepage is any page of any country's site: trusted only as the series' own network's catch-up.
    tagged = [l for l in tagged if l.get("found_by") != "homepage" or l.get("service") in network_services(network)]
    homes = {l["service"] for l in tagged if l.get("found_by") == "homepage" and not l.get("episode")}
    tagged = [l for l in tagged if not (l.get("episode") and l.get("service") in homes)]
    unique: dict[tuple, dict] = {}
    for link in tagged:
        key = (link.get("service"), link.get("url"))
        seen = unique.setdefault(key, link)
        seen["country"] = joined_countries(seen, link)
    return list(unique.values())


def joined_countries(*links: dict) -> str:
    """Their countries ("AU", "AU, GB"), each once, in first-seen order."""
    return ", ".join(dict.fromkeys(c for l in links for c in str(l.get("country") or "").split(", ") if c))


def brand_fallbacks(links: list[dict], shown: list[dict], domains: dict[str, str]) -> list[str]:
    """Installed services that a Channel row names, or that link only another edition of the show (audio-described,
    Auslan), and that no shown suggestion already covers: offered to find by hand. Resolved against the services
    installed now, so one added later is offered."""
    have = {l["service"] for l in shown}
    found = {b[0] for l in links if l.get("kind") == "channel" and (b := service_for_brand(l.get("provider") or "", domains))}
    # by its link too, as prefer_download_links: a cache from before editions were flagged
    found |= {t for l in links if (l.get("edition") or accessible_edition(str(l.get("url") or ""))) and l.get("site")
              and (t := service_for(f"https://{l['site']}/", domains))}
    return sorted(found - have)


def network_services(network: str) -> tuple[str, ...]:
    """The service codes a network's catch-up may be under (BBC One: iP), by the network's first words."""
    name = str(network or "").lower().strip()
    # TVDB tags a network by country when names clash ("ABC (US)", "Seven (AU)"): matched without its tag, unless the
    # tag is another country than the one a shared name means here
    tagged = re.search(r"\s*\(([a-z]{2})\)$", name)
    base = name[:tagged.start()] if tagged else name

    def fits(key: str) -> bool:
        if name == key:
            return True
        if tagged and SHARED_NETWORK_NAMES.get(key.split()[0], tagged[1]) != tagged[1]:
            return False
        return base == key or base.startswith(key + " ")
    return next((tags for key, tags in NETWORKS.items() if fits(key)), ())


def with_network_service(providers: list[dict], network: str, logos: dict[str, dict],
                         domains: dict[str, str]) -> list[dict]:
    """The schedule's services plus, first, the series' network's own installed catch-up service (Nine Network:
    9Now), as the series page offers it. Its logo is the TMDB provider whose site is that service's (brand_logos)."""
    installed = set(domains.values())
    tag = service_for_network(network, installed)
    if not tag:
        return providers
    # its sites' names: the site's own (abc for iview.abc.net.au) only whole, since ABC News shares it; the host's
    # first label (iview, 9now) also at either end of the provider's name (ABC iview)
    hosts = [host for host, t in domains.items() if t == tag]
    whole = {site_name(host) for host in hosts}
    ends = {re.sub(r"[^a-z0-9]", "", host.removeprefix("www.").split(".")[0]) for host in hosts}

    def fit(brand: str) -> int:  # the longest of its labels the provider's name is, or starts or ends with
        return max((len(label) for label in whole | ends if brand == label or label in ends and len(label) >= 3 and (
            brand.startswith(label) or brand.endswith(label))), default=0)

    # the most specific match: ABC iview by "iview" over ABC News by the generic "abc"
    score, own = max(((fit(brand), p) for brand, p in logos.items()), key=lambda m: m[0], default=(0, None))
    shown = {provider_brand(p.get("name") or "") for p in providers}
    if not score or provider_brand(own["name"]) in shown:
        return providers
    return [{"name": own["name"], "logo": own["logo"]}, *providers]


def service_for_network(network: str, installed: set[str]) -> str | None:
    """The installed service a network's catch-up is on (BBC One: iP)."""
    return next((t for t in network_services(network) if t in installed), None)

sync_threads: list[threading.Thread] = []  # every run_sync still going, for the cap on threads
whole_syncs: list[threading.Thread] = []  # the ones of every missing episode: "a sync is running"
last_sync: datetime | None = None


# A site's streaming brand, for services whose help names only their site (or an old brand). Extend per country.
SERVICE_BRANDS = {
    "netflix.com": "Netflix", "tv.apple.com": "Apple TV+", "primevideo.com": "Prime Video", "disneyplus.com": "Disney+",
    "paramountplus.com": "Paramount+", "hbomax.com": "HBO Max", "max.com": "HBO Max", "hayu.com": "hayu",
    "binge.com.au": "Binge", "stan.com.au": "Stan", "sbs.com.au": "SBS On Demand", "7plus.com.au": "7plus",
    "iview.abc.net.au": "ABC iview", "9now.com.au": "9Now", "10.com.au": "10", "10play.com.au": "10",
    "amazon.com": "Prime Video", "amazon.fr": "Prime Video", "amazon.de": "Prime Video",
}


def service_name(service: dict) -> str:
    """What people call a service: its site's brand ("Apple TV+" for tv.apple.com), else the name in its help
    ("Service code for RMC+ (https://…)"), else its site ("rmcplus.fr"), else its tag."""
    first = (service.get("help") or "").strip().split("\n")[0]
    url = str(service.get("url") or "").split(",")[0].strip() or next(iter(re.findall(r"https?://[^\s,]+", first)), "")
    try:
        site = (urlparse(url.rstrip(").;:")).hostname or "").removeprefix("www.")
    except ValueError:  # a malformed URL ("https://[…]"): named from its help or tag
        site = ""
    m = re.match(r"Service (?:code )?(?:for|pour) (.+?)(?:\s*[(\[—]|\.?$)", first)
    name = re.sub(r"(?:'s)? streaming service$|,? streaming service$", "", m.group(1), flags=re.IGNORECASE).strip() if m else ""
    if not name or name.startswith("http"):
        name = site
    brand = next((b for domain, b in SERVICE_BRANDS.items() if site == domain or site.endswith("." + domain)), "")
    return brand or name or service["tag"]


def service_domains(services: list[dict] | None = None) -> dict[str, str]:
    """Map each site to the installed service for it: what the services name in their help (e.g. "https://crave.ca")
    first, then the SITES the help leaves out, under the code this Unshackle has for them. A site with no installed
    service for it maps to nothing: a suggestion never names a service Unshackle does not have."""
    services = sonarr_sync.all_services() if services is None else services
    installed = {s["tag"] for s in services}
    domains = {}
    for service in sorted(services, key=lambda s: s["tag"]):
        for url in re.findall(r"https?://[^\s,]+", " ".join(filter(None, [service.get("url"), service.get("help")]))):
            try:
                host = (urlparse(url.rstrip(").;:")).hostname or "").removeprefix("www.")  # "(https://max.com)." in a help
            except ValueError:  # a service's help may hold a malformed URL ("https://[…]")
                continue
            if host and service["tag"] != "EXAMPLE":
                domains.setdefault(host, service["tag"])
    for site, tags in SITES.items():
        if site not in domains and (tag := next((t for t in tags if t in installed), None)):
            domains[site] = tag
    return domains


def on_site(url: str, *sites: str) -> bool:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    return any(host == site or host.endswith("." + site) for site in sites)


def service_for(url: str, domains: dict[str, str]) -> str | None:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    return next((tag for domain, tag in domains.items() if host == domain or host.endswith("." + domain)), None)


def series_title(url: str) -> str:
    """What the service accepts as its title argument, when the watch link is not it. By the link's site, whatever
    the code of the service for it (Apple TV+ is ATV here, ATVP there)."""
    query = parse_qs(urlparse(url).query)
    if on_site(url, "tv.apple.com") and query.get("showId"):  # the link opens an episode; the show is in showId
        return query["showId"][0]
    if on_site(url, "tv.apple.com") and (show := re.search(r"/show/[^/]+/(umc\.cmc\.[a-z0-9]+)", url)):
        return show.group(1)  # the same show in every country's store
    if on_site(url, "hbomax.com", "max.com") and (show := re.search(r"/(show|movie)/([0-9a-f-]{36})", url)):
        # …/ch/en/show/<id>/s1/e1-…: HBO Max wants <type>/<id> right after the domain
        return f"https://play.hbomax.com/{show.group(1)}/{show.group(2)}"
    if on_site(url, "canalplus.com"):  # tracking and episode parameters; the /h/<id> path is what counts
        return url.split("?")[0]
    if on_site(url, "disneyplus.com"):  # drop the locale (/fr-fr/, /en-ca/…): one entity, one suggestion
        return re.sub(r"(disneyplus\.com)/[a-z]{2}-[a-z]{2}/", r"\1/", url)
    if on_site(url, "primevideo.com", "amazon.com", "amazon.fr", "amazon.de") and query.get("gti"):  # app.primevideo.com: not parsed
        return query["gti"][0]
    # These sites' links open one episode; the series page is in the path (an iPlayer episode's programme comes from
    # BBC's own programme page). From #12, by mj23au.
    path = urlparse(url).path
    if on_site(url, "bbc.co.uk") and (pid := re.search(r"/iplayer/episode/([a-z0-9]+)", path)):
        programme = bbc_programme(pid.group(1))  # the episode's own when BBC's page can't tell: the link stays an episode's
        return f"https://www.bbc.co.uk/iplayer/episodes/{programme}" if programme != pid.group(1) else url
    if on_site(url, "channel4.com") and (show := re.match(r"/programmes/([a-z0-9-]+)", path)):
        return f"https://www.channel4.com/programmes/{show.group(1)}"
    if on_site(url, "itv.com") and (show := re.match(r"/watch/([a-z0-9-]+)/([a-z0-9]+)", path)):
        return f"https://www.itv.com/watch/{show.group(1)}/{show.group(2)}"
    if on_site(url, "channel5.com") and (show := re.match(r"/(?:show/)?([a-z0-9-]+)", path)):
        return f"https://www.channel5.com/show/{show.group(1)}"
    if on_site(url, "paramountplus.com") and (show := re.match(r"(?:/[a-z]{2})?/shows/(?!video/)([A-Za-z0-9_-]+)", path)):
        return f"https://www.paramountplus.com/shows/{show.group(1)}/"
    if on_site(url, "7plus.com.au") and (show := re.match(r"/([a-z0-9-]+)/?$", path)):
        # ?episode-id= makes SEVEN fetch that one episode; the show is the path alone
        return f"https://7plus.com.au/{show.group(1)}"
    if on_site(url, "iview.abc.net.au") and (show := re.match(r"/show/([A-Za-z0-9_-]+)", path)):
        # …/show/<slug>/series/1/video/<id> opens one episode; AUBC lists the whole show from /show/<slug>
        return f"https://iview.abc.net.au/show/{show.group(1)}"
    if on_site(url, "sbs.com.au") and (show := re.match(r"/ondemand/tv-series/([a-z0-9-]+)", path)):
        return f"https://www.sbs.com.au/ondemand/tv-series/{show.group(1)}"
    if on_site(url, "u.co.uk") and (show := re.match(r"/shows/([a-z0-9-]+)", path)):
        return f"https://u.co.uk/shows/{show.group(1)}/watch-online"
    if on_site(url, "10play.com.au", "10.com.au") and (show := re.match(r"/([a-z0-9-]+)(?:/|$)", path)):
        # JustWatch episode links on 10play.com.au; TEN wants the 10.com.au show page.
        return f"https://10.com.au/{show.group(1)}"
    if on_site(url, "9now.com.au") and (show := re.match(r"/([a-z0-9-]+)(?:/|$)", path)):
        # JustWatch may link a season or episode; NINE wants the show page.
        return f"https://www.9now.com.au/{show.group(1)}"
    return url


bbc_programmes: dict[str, str] = {}  # an iPlayer episode's pid -> its brand's (or its series')


def bbc_programme(pid: str) -> str:
    """The programme an iPlayer episode belongs to, from bbc.co.uk/programmes/<pid>.json: its brand, else its series;
    the episode itself when the page can't tell (then flagged as an episode link: see episode_link)."""
    if pid not in bbc_programmes:
        try:
            node = requests.get(f"https://www.bbc.co.uk/programmes/{pid}.json", timeout=10).json()["programme"]
            top = pid
            while node:
                top = node.get("pid") or top
                node = (node.get("parent") or {}).get("programme")
            if not re.fullmatch(r"[a-z0-9]+", top):
                return pid
            bbc_programmes[pid] = top
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return pid  # not kept: asked again next time
    return bbc_programmes[pid]


def episode_link(url: str) -> bool:
    """A link that still opens one episode once normalised: HBO Max's /video/watch/<id> (its show can't be told
    without logging in), an iPlayer episode whose programme page couldn't be read."""
    path = urlparse(url).path
    return (on_site(url, "hbomax.com", "max.com") and path.startswith("/video/watch/")) or (
        on_site(url, "bbc.co.uk") and path.startswith("/iplayer/episode/"))


def unwrap(url: str) -> str:
    """The service's own URL behind an affiliate redirect.

    Disney+ links go through disneyplus.bn5x.net/c/…?u=<the real URL>, a domain no
    service claims; without this, Disney+ never showed up in the suggestions.
    9Now JustWatch links go through 9now.app.link with $desktop_url / $canonical_url.
    """
    for _ in range(3):
        query = parse_qs(urlparse(url).query)
        # $desktop_url before $canonical_url: Branch's desktop target is the show page we want.
        inner = next((query[k][0] for k in ("u", "url", "murl", "$desktop_url", "$canonical_url")
                      if query.get(k) and query[k][0].startswith("http")), None)
        if not inner:
            break
        url = inner
    return url


TMDB_PAGES = threading.Lock()  # TMDB's site answers 429 to a burst: its pages are fetched one at a time
TMDB_GAP = 0.4  # seconds between two of them
# Its own name: TMDB's site answers 403 to a client calling itself a browser ("Mozilla/5.0") that does not
# talk like one, and lets an honest one through
BUILD = sonarr_sync.env("BUILD").strip()  # a test build of a branch ("features-aed807a"); a release: empty
TMDB_HEADERS = {"User-Agent": f"DownStream/{__version__} (+https://github.com/OwnzZzZ/Unshacklarr)"}
tmdb_last = 0.0


def tmdb_page(url: str, params: dict) -> requests.Response:
    """A page of TMDB's site, politely: one at a time, a short gap between them, and on a
    429 a wait (its Retry-After, else a growing one) before asking again."""
    global tmdb_last
    for attempt in range(4):
        with TMDB_PAGES:
            time.sleep(max(0.0, tmdb_last + TMDB_GAP - time.monotonic()))
            r = requests.get(url, params=params, headers=TMDB_HEADERS, timeout=20)
            tmdb_last = time.monotonic()
            if r.status_code != 429 or attempt == 3:
                r.raise_for_status()
                return r
            wait = r.headers.get("Retry-After", "")
            time.sleep(min(float(wait), 30) if wait.replace(".", "", 1).isdigit() else 2 * (attempt + 1))


CRAVE_LOCK = threading.Lock()
crave_ids: dict[str, str] = {}  # series slug: id, from Crave's sitemap
crave_read = 0.0


def crave_sitemap() -> dict[str, str]:
    """Crave's series, slug to id, from its sitemap: readable from anywhere, unlike its API."""
    global crave_ids, crave_read
    with CRAVE_LOCK:
        if crave_ids and time.monotonic() - crave_read < 86400:
            return crave_ids
        try:
            index = requests.get("https://www.crave.ca/sitemap.xml", timeout=20).text
            found: dict[str, str] = {}
            for part in re.findall(r"<loc>(https://www\.crave\.ca/crave-media-sitemap-\d+\.xml)</loc>", index):
                page = requests.get(part, timeout=20)
                page.raise_for_status()
                for slug, id_ in re.findall(r"/en/series/([a-z0-9-]+)-(\d+)</loc>", page.text):
                    found.setdefault(slug, id_)  # ponytail: two series with one slug take the first; none seen so far
        except requests.RequestException:
            return crave_ids  # the last good list, never an empty one
        if found:
            crave_ids, crave_read = found, time.monotonic()
        return crave_ids


def crave_series(url: str) -> str | None:
    """The series page of a Crave episode link: …/play/<series>/<episode>-<id> names the series."""
    slug = re.search(r"/play/([a-z0-9-]+)/", url)
    series_id = slug and crave_sitemap().get(slug.group(1))
    lang = "fr" if "/fr/" in url else "en"
    return f"https://www.crave.ca/{lang}/series/{slug.group(1)}-{series_id}" if series_id else None


# TMDB's watch page groups JustWatch clicks under <h3>Stream</h3> / Free / Ads vs Buy / Rent.
# Buy and Rent are purchases, not Unshackle subscription downloads; Channel packaging sits under Stream.
STREAM_SECTIONS = frozenset({"stream", "free", "ads"})
# Anchor title="Watch Fire Country on Paramount+ Amazon Channel" (or Buy/Rent/Stream … on …).
CLOCK_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")  # HH:MM, 24-hour
OFFER_ON = re.compile(r"\b(?:Watch|Stream|Buy|Rent)\s+.+\s+on\s+(.+)$", re.IGNORECASE)


def usable_title_url(url: str) -> bool:
    """Drop bare site homes (JustWatch's Apple Channel row often links only tv.apple.com)."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        return False
    path = (parsed.path or "").rstrip("/")
    return bool(path or parsed.query)


def offer_provider_name(title: str) -> str:
    """Provider name from a TMDB JustWatch anchor title, else the whole title."""
    text = str(title or "").strip()
    match = OFFER_ON.search(text)
    return match.group(1).strip() if match else text


def tmdb_links(tmdb_id: int, country: str, domains: dict[str, str]) -> list[dict]:
    """Service URLs from TMDB's "where to watch" page: its JustWatch links carry them in `r`.

    Only Stream / Free / Ads rows: Buy and Rent are ignored (same split as TMDB's watch/providers API).
    Kind comes from the anchor title ("… on Paramount+ Amazon Channel"), falling back to the URL host.
    """
    r = tmdb_page(f"https://www.themoviedb.org/tv/{tmdb_id}/watch", {"locale": country})
    links = []
    sections = re.findall(
        r'<div class="ott_provider">\s*<h3>([^<]+)</h3>(.*?)(?=<div class="ott_provider">|$)',
        r.text, flags=re.S | re.I,
    )
    # No ott_provider headings: skip rather than mix Buy into Stream (markup change).
    for section, body in sections:
        if section.strip().casefold() not in STREAM_SECTIONS:
            continue
        for attrs in re.findall(r"<a\b([^>]*)>", body, flags=re.I):
            href = re.search(r'href="(https://click\.justwatch\.com/[^"]+)"', attrs)
            if not href:
                continue
            url = unwrap(parse_qs(urlparse(href.group(1).replace("&amp;", "&")).query).get("r", [""])[0])
            title_attr = re.search(r'title="([^"]*)"', attrs)
            name = offer_provider_name(title_attr.group(1)) if title_attr else ""
            kind = provider_kind(name) if name else "native"
            if kind == "purchase":
                continue
            if kind == "channel":
                # Amazon/Apple refuse a Channel title without that add-on: never offered, only its brand, which is
                # searched on its own service (searched_in_place) or offered to find (brand_fallbacks)
                link = {"service": service_for(url, domains), "url": series_title(url), "country": country,
                        "site": urlparse(url).hostname, "kind": "channel", "provider": name}
                if brand := service_for_brand(name, domains):
                    link.update(brand_service=brand[0], brand_site=brand[1])
                links.append(link)
                continue
            if not usable_title_url(url):
                continue
            service = service_for(url, domains)
            if service:
                # its site kept: the code for it may change (another Unshackle, a service renamed), the site does not
                link = {"service": service, "url": series_title(url), "country": country, "provider": name,
                        "site": urlparse(url).hostname, "kind": kind, "section": section.strip().casefold()}
                if on_site(url, "crave.ca") and "/play/" in url:
                    # Crave's link opens one episode and holds no series id (…/series/<slug>-<id>)
                    if series := crave_series(url):
                        link["url"] = series
                    else:  # the page asks for the series URL
                        link["needs_series_url"] = True
                elif still_episode(link["url"]):
                    link["episode"] = True  # dropped below when the same service also links the series
                if accessible_edition(url):  # searched by title as an episode link is; never shown (prefer_download_links)
                    link.update(edition=True, episode=True)
                links.append(link)
    # A Channel's free episode listed as its host's own (Stick's as "Amazon Prime Video"): a host title listed only in
    # Free beside a Channel it hosts. Judged per title, as links tell titles apart (Prime's own title in Stream stays),
    # and on this country's page alone so that another country's subscription cannot be mistaken for it.
    hosts = channel_hosts([{**l, "name": l["provider"]} for l in links])
    sections: dict[tuple, set] = {}
    for l in links:
        if l["kind"] == "native":
            sections.setdefault((l["service"], l["url"]), set()).add(l.get("section"))
    links = [l for l in links if not (l["kind"] == "native" and provider_brand(l["provider"]) in hosts
                                      and sections[(l["service"], l["url"])] == {"free"})]
    # TMDB's own Homepage link: often the network's catch-up (Paramedics: 9now.com.au) that JustWatch omits.
    anchor = re.search(r'<a\b[^>]*title="Visit Homepage"[^>]*>', r.text, flags=re.I)
    homepage = re.search(r'href="([^"]+)"', anchor.group(0)) if anchor else None
    try:  # TMDB's users type the homepage: one that will not parse is ignored
        url = unwrap(homepage.group(1).replace("&amp;", "&")) if homepage else ""
        service = service_for(url, domains) if url and usable_title_url(url) else None
    except ValueError:
        service = None
    if service and service not in series_linked([l for l in links if not l.get("needs_series_url")]):
        link = {"service": service, "url": series_title(url), "country": country,
                "site": urlparse(url).hostname, "kind": "native", "found_by": "homepage"}
        if still_episode(link["url"]):
            link["episode"] = True
        if accessible_edition(url):
            link.update(edition=True, episode=True)
        links.append(link)
    return links


# Another edition of the show on its service (Binge's audio-description-<show>, SBS's and iview's <show>-auslan),
# by a whole word of its link: Unshackle would download that edition, so it is never filled in.
ACCESSIBLE_EDITION = re.compile(r"(?:^|[/_-])(?:auslan|audio[_-]descri(?:ption|bed))(?=[/._-]|$)")


def accessible_edition(url: str) -> bool:
    return bool(ACCESSIBLE_EDITION.search(unquote(urlparse(url).path).lower()))  # audio%2Ddescription too


def still_episode(url: str) -> bool:
    """A link that opens one episode even once normalised."""
    return bool(re.search(r"-episode-\d+|episodeId=", url)) or (
        on_site(url, "hayu.com") and bool(re.match(r"/show/episode/\d+", urlparse(url).path))
    ) or episode_link(url)


def merge_countries(found: list[list[dict]]) -> list[dict]:
    """One link per service and URL across the countries' scrapes, listing its countries. A JustWatch listing
    outranks the same URL found only as a TMDB homepage, so the homepage check cannot drop it."""
    unique: dict[tuple, dict] = {}
    for link in (link for links in found for link in links):
        # Channels on one shared link (a bare tv.apple.com) are different brands
        key = (link["service"], link["url"], link.get("provider") if link.get("kind") == "channel" else None)
        seen = unique.setdefault(key, {**link, "country": ""})
        seen["country"] = joined_countries(seen, link)
        if seen.get("found_by") == "homepage" and link.get("found_by") != "homepage":
            unique[key] = {**link, "country": seen["country"]}  # JustWatch's own row: kind, episode flags
    return list(unique.values())


def series_linked(links: list[dict]) -> set[str]:
    """Services that link the series itself. A Channel row links its host, not the series. A TMDB homepage does
    not count: it is trusted only after the network check (prefer_download_links), so an episode link stays to be
    searched until then."""
    return {l["service"] for l in links if not l.get("episode") and l.get("found_by") != "homepage"
            and l.get("kind") != "channel"}


def without_covered_episodes(links: list[dict]) -> list[dict]:
    """Drop an episode link once its service also links the series."""
    covered = series_linked(links)
    return [l for l in links if not (l.get("episode") and l["service"] in covered)]


def series_network(tmdb_id: str, given: str, *, pending: dict | None = None) -> str:
    """Sonarr's network for the series, else the TMDB network the calendar cached."""
    if given:
        return given
    entry = pending if pending is not None else read_json(NETWORKS_CACHE, {}).get(str(tmdb_id))
    return str((entry or {}).get("name") or "")


YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # libyaml's, when PyYAML has it


config_read: tuple[tuple, dict] = ((), {})
_json_cache: dict[Path, tuple[tuple, object]] = {}
_json_cache_lock = threading.Lock()


def read_json_cached(path: Path, default, *, strict: bool = False, invalid_raises: bool = False):
    """Read-only JSON cache keyed by (mtime_ns, size, ino); callers must not mutate the returned value."""
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError as error:
        _invalidate_json_cache(path)
        if strict and not isinstance(error, FileNotFoundError):
            raise
        return default
    with _json_cache_lock:
        hit = _json_cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    parsed = read_json(path, default, strict=strict, invalid_raises=invalid_raises)
    if parsed is not default:
        with _json_cache_lock:
            _json_cache[path] = (stamp, parsed)
    return parsed


def _invalidate_json_cache(path: Path) -> None:
    with _json_cache_lock:
        _json_cache.pop(path, None)


def _merge_json_cache(path: Path, lock: threading.Lock, updates: dict) -> bool:
    """Atomically merge `updates` under `lock`; leave unreadable files intact."""
    with lock:
        try:
            current = read_json(path, {}, strict=True)
        except OSError as error:
            print(f"Could not read {path.name} for cache update: {type(error).__name__}", flush=True)
            return False
        current.update(updates)
        write_atomic(path, json.dumps(current))
        _invalidate_json_cache(path)
        return True


def _load_config_cached() -> dict:
    """Parse SERIES_FILE only when its (mtime_ns, size, ino) stamp changes; returns the shared read-only dict."""
    global config_read
    try:
        st = SERIES_FILE.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        stamp = ()
    before = config_read[0]  # read once: two requests may read the file at the same time
    if not stamp or stamp != before:
        parsed = yaml.load(SERIES_FILE.read_text(encoding="utf8"), Loader=YAML_LOADER) if stamp else None
        edited = bool(before)  # changed outside DownStream (by hand): not at startup, not after its own write
        config_read = (stamp, parsed or {})
        if edited:  # its settings too (another Sonarr removed…), not only its series: no restart needed
            _apply_config_settings(parsed or {})
    return config_read[1]


def _read_config_raw() -> dict:
    """Read-only view of the parsed config without deep-copying every series; honors monkeypatched read_config."""
    if read_config is not _READ_CONFIG_IMPL:
        return read_config()
    return _load_config_cached()


def read_auth() -> dict:
    """Read-only shallow copy of auth settings for per-request middleware without deep-copying all series."""
    return dict(_read_config_raw().get("auth") or {})


def read_config() -> dict:
    """The whole config, secrets included: only for the server's own use. Parsed again only when the
    file changed (every request reads it), a copy each time: callers change what they get."""
    config = copy.deepcopy(_load_config_cached())
    return {
        "settings": config.get("settings") or {},
        "auth": config.get("auth") or {},
        "defaults": config.get("defaults") or {},
        "service_defaults": config.get("service_defaults") or {},
        "series": config.get("series") or {},
        "notifications": config.get("notifications") or {},
        "tmdb_countries": config.get("tmdb_countries") or [sonarr_sync.load_settings(config)["country"]],
        "hidden_series": config.get("hidden_series") or [],
        "quality_ladders": sonarr_sync.ladders(config),  # the built-in ones until some are saved
    }


_READ_CONFIG_IMPL = read_config


SECRET_SETTINGS = ("sonarr_api_key", "tmdb_api_key", "unshackle_api_key", "backup_remote_secret", "backup_passphrase")
MASK = "•••"  # what stands for a secret the browser never gets
OPTION_LEVELS = ("options", "service_options")


# Webhook paths that name the app, not a secret; any other path may be one (an ntfy topic is the whole secret)
PLAIN_WEBHOOK_PATHS = {"discord.com": "api/webhooks/", "discordapp.com": "api/webhooks/", "hooks.slack.com": "services/"}


def masked_url(url: str) -> str:
    """A notification address as the browser gets it: its app still shows (scheme, host, and a known webhook
    path), its tokens never do. Its #ref finds the real one again on save and test."""
    ref = hashlib.sha256(url.encode()).hexdigest()[:10]
    scheme, sep, rest = url.partition("://")
    keep = ""
    if sep and scheme.lower() in ("http", "https"):
        host, _, path = rest.partition("/")
        host = host.rpartition("@")[2]
        name = host.partition(":")[0].lower()
        plain = next((p for h, p in PLAIN_WEBHOOK_PATHS.items() if (name == h or name.endswith("." + h)) and path.startswith(p)), "")
        keep = host + "/" + plain
    return f"{scheme}://{keep}{MASK}#{ref}" if sep else f"{MASK}#{ref}"


def real_url(url: str, saved: list[str]) -> str:
    """The address a masked one stands for, among those saved; a new one as typed."""
    if MASK not in url:
        return url
    found = next((u for u in saved if masked_url(u) == url), None)
    if found is None:
        raise web.HTTPBadRequest(text="A notification address changed meanwhile: reload the page")
    return found


def masked_options(opts: dict) -> dict:
    return {k: options.HIDDEN.sub(f"//{MASK}@", v) if isinstance(v, str) else v for k, v in (opts or {}).items()}


def real_options(opts: dict, saved: dict) -> dict:
    """Options from the browser, a proxy's masked credentials put back from the saved value."""
    out = {}
    for k, v in (opts or {}).items():
        if isinstance(v, str) and f"//{MASK}@" in v:
            old = (saved or {}).get(k)
            if not isinstance(old, str) or masked_options({k: old})[k] != v:
                raise web.HTTPBadRequest(text=f"Type the proxy's credentials of {k} again")
            v = old
        out[k] = v
    return out


def real_config(body: dict, saved: dict) -> None:
    """What the browser sends back, its masked secrets replaced by the saved ones."""
    body["defaults"] = real_options(body.get("defaults"), saved["defaults"])
    for service, levels in (body.get("service_defaults") or {}).items():
        for level in OPTION_LEVELS:
            levels[level] = real_options(levels.get(level), (saved["service_defaults"].get(service) or {}).get(level))
    # each Sonarr's saved name: renamed, it is found by its address; given a new address, by its name. Its name and
    # its address naming two saved Sonarrs (one removed, the other moved onto its name or address in the same edit):
    # no guess, its masked proxy passwords are asked for again rather than another Sonarr's put back
    before_sonarrs = {o.get("name"): o for o in saved["settings"].get("sonarrs") or []}
    was = {}
    given = (body.get("settings") or {}).get("sonarrs") if isinstance(body.get("settings"), dict) else None
    for i in given if isinstance(given, list) else []:  # its shape is checked later, by check_sonarrs
        if not isinstance(i, dict):
            continue
        name, url = str(i.get("name") or "").strip(), str(i.get("url") or "").strip().rstrip("/")
        by_url = next((o for o in before_sonarrs.values() if url and o.get("url") == url), None)
        by_name = before_sonarrs.get(name)
        if by_url and by_name and by_url is not by_name:
            was[name] = None
        elif old := by_url or by_name:
            was[name] = old.get("name")
    for key, show in (body.get("series") or {}).items():
        before = saved["series"].get(int(key)) if str(key).isdigit() else None
        for level in OPTION_LEVELS:
            show[level] = real_options(show.get(level), (before or {}).get(level))
        if isinstance(show.get("fallback"), dict):
            show["fallback"]["service_options"] = real_options(show["fallback"].get("service_options"), ((before or {}).get("fallback") or {}).get("service_options"))
        for name, per in (show.get("sonarrs") or {}).items() if isinstance(show.get("sonarrs"), dict) else ():
            for level in OPTION_LEVELS:  # the options this series adds for another Sonarr's copies
                if isinstance(per, dict) and level in per:
                    per[level] = real_options(per.get(level), (((before or {}).get("sonarrs") or {}).get(was.get(name, name)) or {}).get(level))
    notifications = body.get("notifications") or {}
    urls = [t["url"] for t in sonarr_sync.notification_targets(saved["notifications"])]
    for target in notifications.get("targets") or []:
        target["url"] = real_url(str(target.get("url") or ""), urls)


def public_config(config: dict) -> dict:
    """What the browser gets: no password hash, and API keys only as "set" or not."""
    settings = sonarr_sync.load_settings(config)
    shown = {k: v for k, v in settings.items() if k not in SECRET_SETTINGS}
    shown.update({f"{k}_set": bool(settings.get(k)) for k in SECRET_SETTINGS})
    shown["unshackle_mode"] = UNSHACKLE.mode
    shown["backends"] = [{**{k: v for k, v in b.items() if k != "api_key"}, "api_key_set": bool(b.get("api_key"))} for b in settings.get("backends") or []]
    shown["sonarrs"] = [{**{k: v for k, v in i.items() if k != "api_key"}, "api_key_set": bool(i.get("api_key"))} for i in settings.get("sonarrs") or []]
    notifications = {**config["notifications"], "targets": [{**t, "url": masked_url(t["url"])} for t in sonarr_sync.notification_targets(config["notifications"])]}
    notifications.pop("discord_webhook", None)
    notifications.pop("urls", None)
    # a proxy's credentials in options stay on the server too
    service_defaults = {svc: {**lv, **{level: masked_options(lv.get(level)) for level in OPTION_LEVELS}} for svc, lv in config["service_defaults"].items()}
    series = {key: {**show, **{level: masked_options(show.get(level)) for level in OPTION_LEVELS if level in show},
                    **({"fallback": {**show["fallback"], "service_options": masked_options(show["fallback"].get("service_options"))}} if show.get("fallback") else {}),
                    **({"sonarrs": {name: {**per, **{level: masked_options(per.get(level)) for level in OPTION_LEVELS if level in per}} if isinstance(per, dict) else per
                                    for name, per in show["sonarrs"].items()}} if isinstance(show.get("sonarrs"), dict) else {})}
              for key, show in config["series"].items()}
    public = {**{k: v for k, v in config.items() if k not in ("auth", "settings")}, "settings": shown, "notifications": notifications,
              "defaults": masked_options(config["defaults"]), "service_defaults": service_defaults, "series": series}
    return {**public, "versions": unit_versions(public)}


def config_units(public: dict) -> dict:
    """The parts a page saves on their own: each section, and each series ("series:<tvdb>")."""
    units = {k: v for k, v in public.items() if k not in ("series", "versions")}
    units.update({f"series:{k}": v for k, v in (public.get("series") or {}).items()})
    return units


UNIT_SEEN: dict[str, object] = {}  # the parts as pages got them, by fingerprint: what a later save changed from
UNIT_SEEN_MAX = 5000


def unit_versions(public: dict) -> dict:
    """A short fingerprint of each part as the page got it: a save says which parts it changed and from which version."""
    versions = {}
    for unit, value in config_units(public).items():
        text = json.dumps(value, sort_keys=True, default=str)
        versions[unit] = digest = hashlib.sha256(text.encode()).hexdigest()[:12]
        UNIT_SEEN[digest] = json.loads(text)
    while len(UNIT_SEEN) > UNIT_SEEN_MAX:  # the oldest first (insertion order)
        UNIT_SEEN.pop(next(iter(UNIT_SEEN)))
    return versions


def merge_unit(base, mine, now):
    """A part the page changed while it changed here too: key by key from the version the page started from, the
    page's changes over the saved ones. None when both changed the same key differently (or nothing to go by)."""
    if mine == now:
        return mine
    if not (isinstance(base, dict) and isinstance(mine, dict) and isinstance(now, dict)):
        return None
    out = {}
    for key in {**base, **mine, **now}:
        b, m, n = base.get(key), mine.get(key), now.get(key)
        if m == b:
            v = n
        elif n in (b, m):
            v = m
        else:
            return None
        if v is not None:
            out[key] = v
    return out


def merge_page_changes(body: dict, current: dict) -> None:
    """A page sends its whole config, but only the parts it changed (body["changed"]) are taken from it; the others
    stay as saved, so a tab opened before another change no longer writes old settings back. A part changed both
    here and elsewhere since the page loaded it is merged key by key; the same key changed both ways is a conflict.
    A body without "changed" (an old page script, a client posting its whole copy) is refused: it would write every
    part back, the series and settings another device changed with them."""
    if not isinstance(body.get("changed"), list):
        raise web.HTTPConflict(text="This page is out of date. Reload it, then make your change again.")
    changed, base = {str(u) for u in body.pop("changed")}, body.pop("base", None) or {}
    norm = lambda v: json.loads(json.dumps(v, sort_keys=True, default=str))  # noqa: E731
    now = norm(config_units(current))
    versions = unit_versions(current)
    mine = norm(config_units({**body, "series": {str(k): v for k, v in (body.get("series") or {}).items()}}))
    taken, clash = {}, []
    for unit in changed:
        if unit not in mine and unit not in now:
            continue
        if base.get(unit) == versions.get(unit):
            taken[unit] = mine.get(unit)
        elif (merged := merge_unit(UNIT_SEEN.get(base.get(unit)), mine.get(unit), now.get(unit))) is not None:
            own, saved = mine.get(unit), now.get(unit)
            if unit.startswith("series:") and isinstance(merged, dict) and isinstance(own, dict) and isinstance(saved, dict) \
                    and (merged.get("service"), str(merged.get("title"))) != (saved.get("service"), str(saved.get("title"))):
                for key in ("release_time", "release_day"):  # learnt for the source it had, not the one picked here
                    if key not in own:
                        merged.pop(key, None)
            taken[unit] = merged
        else:  # the same key changed both ways, or a series taken out here and changed elsewhere
            clash.append(unit)
    if clash:
        if all(u.startswith("series:") for u in clash):
            raise web.HTTPConflict(text="This series was changed elsewhere since this page was loaded. Reload the page, then make your change again.")
        raise web.HTTPConflict(text="These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again.")
    for section in [k for k in now if not k.startswith("series:")]:
        body[section] = taken[section] if section in taken else current[section]
    series = {str(k): v for k, v in (current.get("series") or {}).items()}
    for unit, value in taken.items():
        if unit.startswith("series:"):
            if value is None:
                series.pop(unit.split(":", 1)[1], None)  # taken out of DownStream on this page
            else:
                series[unit.split(":", 1)[1]] = value
    body["series"] = series


def tmdb_error(e: requests.RequestException) -> str:
    """A TMDB failure in words, never its URL: TMDB takes the API key in the query, and an error
    message quoting the URL showed it in the page and the logs."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status == 404:
        return "TMDB has no series with this id: Sonarr's TMDB id may be wrong"
    if status == 401:
        return "TMDB refused the API key: check it in Settings › Connections › Sonarr"
    if status:
        return f"TMDB answered {status}"
    return f"TMDB is unreachable ({type(e).__name__})"


def tmdb_key() -> str:
    return sonarr_sync.SETTINGS.get("tmdb_api_key") or ""


CONFIG_LOCK = threading.Lock()  # a Save and the sync's own writes (a learned release time) read and write it whole


def write_config(config: dict) -> None:
    global config_read
    config_read = ((), {})  # read afresh next time, whatever the clock says
    clear_unwritable_cache()
    # the session secret, the password hash and the API keys: its owner only, whatever it was before
    write_atomic(SERIES_FILE, yaml.safe_dump(config, allow_unicode=True, sort_keys=False), PRIVATE)
    _apply_config_settings(config)


def _apply_config_settings(config: dict) -> None:
    with sonarr_sync._sonarr_series_lock:
        previous = (sonarr_sync.SONARR, sonarr_sync.HEADERS)
        sonarr_sync.apply_settings(sonarr_sync.load_settings(config))
        if previous != (sonarr_sync.SONARR, sonarr_sync.HEADERS):
            sonarr_sync._series_by_tvdb.pop("", None)
        clear_sonarr_series_cache()


SONARR_SERIES_TTL = 30.0
_sonarr_series_cache: tuple[tuple[str, str], float, list[dict]] = (("", ""), 0.0, [])


def clear_sonarr_series_cache() -> None:
    global _sonarr_series_cache
    with sonarr_sync._sonarr_series_lock:
        sonarr_sync._sonarr_series_generation += 1
        _sonarr_series_cache = (("", ""), 0.0, [])


def sonarr_series() -> list[dict]:
    global _sonarr_series_cache
    now = time.monotonic()
    with sonarr_sync._sonarr_series_lock:
        generation = sonarr_sync._sonarr_series_generation
        url, headers = sonarr_sync.SONARR, sonarr_sync.HEADERS
        key = (url, headers.get("X-Api-Key", ""))
        c_key, fetched, entries = _sonarr_series_cache
        if c_key == key and fetched and now - fetched < SONARR_SERIES_TTL:
            return list(entries)
    r = requests.get(f"{url}/{sonarr_sync.SONARR_API}/series", headers=headers, timeout=sonarr_sync.SONARR_READ_TIMEOUT)
    r.raise_for_status()
    raw = r.json()
    entries = sorted((series_entry(s) for s in raw), key=lambda s: s["title"].lower())
    done_at = time.monotonic()
    with sonarr_sync._sonarr_series_lock:
        if generation == sonarr_sync._sonarr_series_generation:
            _sonarr_series_cache = (key, done_at, entries)
            sonarr_sync._series_by_tvdb[""] = (done_at, {s["tvdbId"]: s for s in raw if s.get("tvdbId")})
    return list(entries)


def known_order(tvdb: int) -> str:
    """The episode order the main Sonarr numbers a series in, from the library already read (never asked here)."""
    return str((sonarr_sync._series_by_tvdb.get("", (0.0, {}))[1].get(tvdb) or {}).get("seasonType") or "official")


def series_entry(s: dict) -> dict:
    """A Sonarr series as the page lists it."""
    stats = s.get("statistics") or {}
    poster = next((i.get("remoteUrl") for i in s.get("images", []) if i.get("coverType") == "poster"), None)
    return {
            "id": s["id"],
            "tvdbId": s["tvdbId"],
            "tmdbId": s.get("tmdbId"),
            "titleSlug": s.get("titleSlug"),  # its page in Sonarr: /series/<slug>
            "title": s["title"],
            "year": s.get("year"),
            "monitored": s.get("monitored"),
            "status": s.get("status"),  # continuing, ended, upcoming: Suggest services looks at the living ones
            "runtime": s.get("runtime"),  # minutes: the gap between two episodes of an evening, when none is set
            "network": s.get("network"),  # its channel: its catch-up service when TMDB links to none
            "missing": max(0, stats.get("episodeCount", 0) - stats.get("episodeFileCount", 0)),
            "poster": poster,
            # Sonarr 5: the episode order it numbers the series in (aired, DVD, Netflix…), and the ones it has
            "order": str(s.get("seasonType") or "official"),
            "orders": {str(t.get("type")): str(t.get("name") or t.get("type")) for t in s.get("seasonTypes") or [] if t.get("type")},
            **({"language": str(s["language"].get("name") or "")} if isinstance(s.get("language"), dict) else {}),  # its titles' (Sonarr 5)
            **({"originalLanguage": str(s["originalLanguage"].get("name") or "")} if isinstance(s.get("originalLanguage"), dict) else {}),
            # its other titles in Sonarr (TVDB's, in other languages): the search finds the series by them too
            **({"altTitles": alt} if (alt := sorted({str(a["title"]) for a in s.get("alternateTitles") or []
                                                     if a.get("title") and a["title"] != s["title"]})) else {}),
            # a season's own name, where Sonarr has one (Sonarr 5: a documentary strand's, an anime's arcs)
            **({"seasonTitles": titles} if (titles := {str(x["seasonNumber"]): str(x["title"]) for x in s.get("seasons") or []
                                                       if x.get("title")}) else {}),
        }


page_cache: tuple[tuple, str] = ((), "")


def page_html() -> str:
    """index.html with each stylesheet and script at an address of its own content (base.css?v=…): an app on a
    phone that kept the old ones (iOS does, whatever no-cache says) gets the new ones with the new page."""
    global page_cache
    files = [HERE / "static" / "index.html", *(HERE / "static" / p.lstrip("/") for p in sorted(PAGE_FILES))]
    stamp = tuple((f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    if stamp != page_cache[0]:
        html = files[0].read_text(encoding="utf8")
        for path in PAGE_FILES:
            version = hashlib.sha256((HERE / "static" / path.lstrip("/")).read_bytes()).hexdigest()[:10]
            html = html.replace(f'"{path}"', f'"{path}?v={version}"')
        page_cache = (stamp, html)
    return page_cache[1]


async def index(_):
    # Always revalidated: a cached page from before a deploy misreads the new API.
    return web.Response(text=await asyncio.to_thread(page_html), content_type="text/html", headers={"Cache-Control": "no-cache"})


async def static_file(request):
    # Public files: the home-screen icons and the manifest (fetched before anyone logs in), the editor's code.
    return web.FileResponse(HERE / "static" / request.path.lstrip("/"),
                            headers={"Cache-Control": "max-age=86400", "Content-Type": STATIC[request.path]})


async def page_file(request):
    # The page's own style and scripts: public as the page is. Asked for with their content's ?v=, they never change
    # under that address: kept for good, no revalidation per load. Without it, revalidated like the page.
    cache = "max-age=31536000, immutable" if request.query.get("v") else "no-cache"
    return web.FileResponse(HERE / "static" / request.path.lstrip("/"),
                            headers={"Cache-Control": cache, "Content-Type": PAGE_FILES[request.path]})


FAILING_AFTER = 3  # failed downloads in a row


def series_health(cards: list[dict]) -> dict[int, dict]:
    """Series whose last FAILING_AFTER finished tries all failed: a dead URL, a broken service,
    cookies gone. Tries that found nothing yet are not counted (they are not kept)."""
    health: dict[int, dict] = {}
    by_series: dict[int, list[dict]] = {}
    for c in cards:  # newest first
        if c.get("tvdbId") is not None and c.get("ended") and c.get("outcome") in ("downloaded", "failed", "kept", "import") and not c.get("instance"):
            by_series.setdefault(c["tvdbId"], []).append(c)
    for tvdb, runs in by_series.items():
        streak = 0
        for c in runs:
            if c["outcome"] != "failed":
                break
            streak += 1
        if streak >= FAILING_AFTER:
            health[tvdb] = {"failing": streak, "cause": runs[0].get("cause") or "", "since": runs[streak - 1]["started"]}
    return health


async def state(_):
    def unshackle_side():
        try:  # the page still opens without Unshackle, to fix its settings
            entries = sonarr_sync.all_services()
            names = {s["tag"]: service_name(s) for s in entries}
            # a service with none of its own uses the default CDM; a link pasted on a series picks its service
            return sorted(s["tag"] for s in entries), None, names, UNSHACKLE.cdm_config(), service_domains(entries), entries
        except UnshackleError as e:
            return [], no_credentials(e), {}, {}, {}, []
    sonarr_side = asyncio.ensure_future(asyncio.to_thread(sonarr_series))  # both at once: the slower one sets the pace
    services, unshackle_error, names, cdm, domains, service_entries = await asyncio.to_thread(unshackle_side)
    try:
        series = await sonarr_side
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
    authentication_entries = await asyncio.to_thread(authentication_services, service_entries)
    others, only_there = await asyncio.to_thread(sonarrs_of_series, {s["tvdbId"] for s in series})
    series = sorted(series + only_there, key=lambda s: s["title"].lower())
    return web.json_response({
        "series": series,
        "health": {str(k): v for k, v in series_health(cards).items()},
        "config": public_config(read_config()),
        "services": services,
        "service_names": names,
        "authentication": authentication_status(cards, authentication_entries, service_entries),
        "authentication_methods": authentication_methods(authentication_entries),
        "authentication_setups": await asyncio.to_thread(sonarr_sync.authentication_setups),
        "unshackle_error": unshackle_error,
        "version": __version__,
        "build": BUILD,
        "update": update_info(),
        "dl_options": await asyncio.to_thread(dl_options),
        "cdm": {str(k): v for k, v in cdm.items()},
        "service_domains": domains,
        "builtin_ladders": sonarr_sync.BUILTIN_LADDERS,
        "news": read_json(NEWS_FILE, {}),
        "metadata_language": metadata_language(),
        "backups": backups_info(),
        "network_services": {str(s["tvdbId"]): tag for s in series if (tag := service_for_network(s.get("network"), set(services)))},
        "instances": {str(k): v for k, v in (await asyncio.to_thread(instances_of_series)).items()},
        "sonarrs_of": {str(k): v for k, v in others.items()},
    })


def with_remote(tag: str, specs: list[dict]) -> list[dict]:
    """A service's options, plus those its servers in remote_services declare for it (NF's
    --server-identity, say), for a download with --remote; marked with the server's name."""
    have = {s["flag"] for s in specs}
    specs = list(specs)
    for server in UNSHACKLE.remote_services():
        entry = next((s for s in server.get("services") or [] if s.get("tag") == tag), None)
        for spec in options.service_specs(entry) if entry else []:
            if spec["flag"] not in have:
                have.add(spec["flag"])
                specs.append({**spec, "remote": server["name"], "help": f"On {server['name']} (--remote). {spec['help']}".strip()})
    return specs


def specs_of(tag: str) -> list[dict]:
    entry = next((s for s in sonarr_sync.backend_for(tag).services() if s["tag"] == tag), None)
    specs = with_remote(tag, options.service_specs(entry) if entry else [])
    if entry is None and not specs:
        raise web.HTTPNotFound(text="Unknown service. Reload the page or check Settings › Services & Devices › Services.")
    return specs


async def service_options(request):
    try:
        return web.json_response(await asyncio.to_thread(specs_of, request.match_info["tag"]))
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))


def check_series_sonarrs(value, body: dict, dl_specs: list[dict], where: str, service_specs: list[dict] | None = None) -> dict:
    """A series' own settings for each other Sonarr: {name: {"off", "options"}}; its ladder and After the download
    are that Sonarr's, for every series. Only the Sonarrs in Settings; empty ones are left out."""
    if not value:
        return {}
    if not isinstance(value, dict):
        raise web.HTTPBadRequest(text=f"The Sonarr settings of {where} must be an object")
    names = {str(i.get("name") or "") for i in (body.get("settings") or {}).get("sonarrs") or []} | set(sonarr_sync.SONARRS)
    out = {}
    for name, per in value.items():
        if name not in names:  # a Sonarr taken out of Settings: what the series had for it goes with it
            continue
        if not isinstance(per, dict):
            raise web.HTTPBadRequest(text=f"{where}: the settings for Sonarr {name} must be an object")
        own = {}
        if per.get("off") is True:  # its new episodes are not downloaded for that Sonarr
            own["off"] = True
        if opts := check_options(per.get("options") or {}, dl_specs, f"{where} in {name}"):
            own["options"] = opts
        if opts := check_options(per.get("service_options") or {}, service_specs, f"{where} in {name}", free=True):
            own["service_options"] = opts  # the service's own options for that Sonarr's copies (another profile)
        if own:
            out[name] = own
    return out


def check_options(opts: dict, specs: list[dict] | None, where: str, free: bool = False) -> dict:
    """Only options Unshackle defines, with values of their type. None: the service's
    options are not known (Unshackle unreachable), so only their shape is checked. free: a service's own options, any
    flag as written too (-B, a remote server's version of the service may have options this one lacks)."""
    by_flag = {s["flag"]: s for s in specs} if specs is not None else None
    for flag, value in opts.items():
        shape = r"-{1,2}[A-Za-z0-9][A-Za-z0-9-]*" if free else r"--[a-z0-9][a-z0-9-]*"
        if by_flag is not None and flag not in by_flag and not free:
            raise web.HTTPBadRequest(text=f"Unknown option {flag} in {where}")
        if not re.fullmatch(shape, flag) or not isinstance(value, (bool, str, int, float)):
            raise web.HTTPBadRequest(text=f"Invalid option {flag} in {where}")
    try:
        options.to_params(opts, specs or [])
    except ValueError as e:
        raise web.HTTPBadRequest(text=f"{e} in {where}")
    return opts


def known_services() -> dict[str, list[dict]] | None:
    try:
        config = sonarr_sync.read_file()
        return {s["tag"]: with_remote(s["tag"], options.service_specs(sonarr_sync.service_entry(s["tag"], config)))
                for s in sonarr_sync.all_services()}
    except UnshackleError:
        return None


def check_service(service: str, known: dict | None, where: str) -> list[dict] | None:
    if known is None:
        if not re.fullmatch(r"[\w-]+", service):
            raise web.HTTPBadRequest(text=f"Unknown service {service!r} for {where}")
        return None
    if service not in known:
        raise web.HTTPBadRequest(text=f"Unknown service {service!r} for {where}")
    return known[service]


SIGN_IN_OPTIONS = ("profile", "proxy", "no_proxy", "remote", "server")  # what picks the login and the server of a call


def sign_in_params(dl: dict) -> dict:
    """The download options a lookup on a service sends with it: its profile, proxy and server, nothing else."""
    return {k: v for k, v in options.to_params(dl, options.dl_specs()).items() if k in SIGN_IN_OPTIONS}


async def series_search(request):
    """A series looked up by name on its service, with its profile and proxy, for its URL; nothing downloaded."""
    body = await json_object(request)
    show, query = body.get("show") or {}, str(body.get("query") or "").strip()[:200]
    if not show.get("service") or not query:
        raise web.HTTPBadRequest(text="Pick a service and type a name first")
    dl, _ = sonarr_sync.stacked(show, read_config())
    params = sign_in_params(dl)
    try:
        backend = await asyncio.to_thread(sonarr_sync.backend_for, show["service"])
        found = await asyncio.to_thread(backend.call, "POST", "/api/search", json={**params, "service": show["service"], "query": query})
    except UnshackleError as e:
        if re.search(r"not (supported|implemented)|NotImplemented", str(e), re.IGNORECASE):
            raise web.HTTPBadRequest(text=f"{show['service']} can't be searched: paste the series' URL instead") from None
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"results": [
        {"id": str(r.get("id") or ""), "title": str(r.get("title") or ""), "label": str(r.get("label") or ""),
         "description": str(r.get("description") or "")[:240], "url": str(r.get("url") or "")}
        for r in (found.get("results") or [])[:30] if r.get("id") or r.get("url")]})


async def service_profiles(request):
    """The profiles a service can log in with: unshackle.yaml's credentials (as serve lists them) and its cookie files."""
    service = request.match_info["service"]
    found: set[str] = set()
    try:
        backend = await asyncio.to_thread(sonarr_sync.backend_for, service)
        found |= set((await asyncio.to_thread(backend.call, "GET", "/api/profiles")).get("profiles", {}).get(service) or [])
    except UnshackleError:
        pass
    try:
        files = await asyncio.to_thread(lambda: cookies.list_all(cookies_folder()).get(service) or [])
        found |= {f["profile"] for f in files if f["profile"]}
    except (UnshackleError, cdm.CdmError, OSError):
        pass
    return web.json_response({"profiles": sorted(found)})


async def save_config(request):
    body = await json_object(request)
    if reauthed := "password" in body:  # sent only with a change of signing in through a reverse proxy (below)
        await reauth(request, str(body.pop("password") or ""))
    known = await asyncio.to_thread(known_services)  # waited on first: a save from another tab meanwhile is read below
    with CONFIG_LOCK:  # read, merged, checked and written at once: nothing saved in between is written over
        previous = read_config()
        merge_page_changes(body, public_config(previous))
        real_config(body, previous)  # the secrets the browser only saw masked
        sent = {k: (body.get("settings") or {}).get(k) for k in PROXY_AUTH}
        config = checked_config(body, previous, known)
        if all((sent[k] or "") == (previous["settings"].get(k) or "") for k in PROXY_AUTH):  # not edited: kept as written, never rewritten into
            config["settings"].update({k: previous["settings"][k] for k in PROXY_AUTH if k in previous["settings"]})  # a list it trusts
        if proxy_auth_of(config["settings"]) != proxy_auth_of(previous["settings"]) and not reauthed:
            # it lets in whoever sends the header from those addresses: a session alone must not grant lasting access
            raise web.HTTPForbidden(text="Type your password to change signing in through a reverse proxy")
        for key, show in (body.get("series") or {}).items():
            learned, saved = previous["series"].get(int(key)) or {}, config["series"].get(int(key))
            if saved is None or (learned.get("service"), str(learned.get("title"))) != (saved.get("service"), str(saved.get("title"))):
                continue  # another service or page now: what was learnt for the old one is not its
            # learnt after the page loaded: each field the page did not send at all is kept (it sends "" to clear one)
            if "release_time" not in show and learned.get("release_time"):
                saved["release_time"] = learned["release_time"]
            day = int(show["release_day"] or 0) if "release_day" in show else learned.get("release_day") or 0  # checked
            if day and (saved.get("release_time") or day < 0):  # the day after means nothing without a time, as checked
                saved["release_day"] = day
        write_config(config)
        with sonarr_sync.held_lock:  # a release held for its episode order: a save may have fixed its numbering
            sonarr_sync.held_bursts.clear()
    if config["settings"].get("upgrade_check_new"):  # by mj23au: a series just set up, its files already on disk, checked once
        upgrade_pending.update(newly_set_up(config["series"], previous.get("series") or {}))
    return web.json_response(public_config(read_config()))


def checked_config(body: dict, previous: dict, known: dict | None) -> dict:
    """The config a Save writes: the page's, merged and unmasked, each value checked (400 on the first bad one)."""
    dl_specs = options.dl_specs()
    ladders = check_ladders(body.get("quality_ladders"))
    series = {}
    for key, show in (body.get("series") or {}).items():
        service, title = show.get("service") or "", str(show.get("title") or "")
        service_specs = check_service(service, known, str(key))
        if title.startswith("-"):
            raise web.HTTPBadRequest(text=f"The URL of {key} cannot start with '-'")
        series[int(key)] = {
            "service": service,
            "title": title,
            "options": check_options(show.get("options") or {}, dl_specs, str(key)),
            "service_options": check_options(show.get("service_options") or {}, service_specs, str(key), free=True),
        }
        series[int(key)].update(check_numbering(show, str(key)))
        if any(series[int(key)].get(k) for k in sonarr_sync.FALLBACK_NUMBERING):  # the order its numbering was set for
            given = str(show.get("sonarr_order") or "")
            series[int(key)]["sonarr_order"] = given if re.fullmatch(r"[a-z]{1,24}", given) else known_order(int(key))
        # The automatic sync only takes episodes aired from here on: see sonarr_sync.wanted_automatically.
        since = str(show.get("since") or datetime.now(timezone.utc).isoformat(timespec="seconds"))
        try:
            sonarr_sync.parse_time(since)
        except ValueError:
            raise web.HTTPBadRequest(text=f"The start date of {key} must be a date, like 2026-10-01") from None
        series[int(key)]["since"] = since
        try:  # the day the service publishes, from the day it airs: 1 after, -N days before (up to two weeks)
            day = int(show.get("release_day") or 0)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"The release day of {key} must be a whole number") from None
        if not -sonarr_sync.EARLY_DAYS_MAX <= day <= 1:
            raise web.HTTPBadRequest(text=f"The release day of {key} must be from {sonarr_sync.EARLY_DAYS_MAX} days before airing to the day after")
        if release_time := str(show.get("release_time") or "").strip():
            if not CLOCK_TIME.fullmatch(release_time):
                raise web.HTTPBadRequest(text=f"The release time of {key} must look like 23:30")
            series[int(key)]["release_time"] = release_time
        try:  # minutes between two episodes of the same evening
            gap = int(show.get("release_gap") or 0)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"The gap between episodes of {key} must be a whole number of minutes") from None
        if not 0 <= gap <= 600:
            raise web.HTTPBadRequest(text=f"The gap between episodes of {key} must be from 0 to 600 minutes")
        timed = sonarr_sync.release_time(show)  # its own, else its broadcast's: the gap and the day count from it
        if gap and timed:
            series[int(key)]["release_gap"] = gap
        if day and (timed or day < 0):  # the day after means nothing without a time; days before do
            series[int(key)]["release_day"] = day
        if show.get("broadcast"):
            series[int(key)]["broadcast"] = check_broadcast(show["broadcast"], str(key))
        if accept := check_audio_accept(show.get("audio_accept"), str(key)):
            series[int(key)]["audio_accept"] = accept
        if subs := check_audio_accept(show.get("subs_accept"), str(key), "subtitles"):
            series[int(key)]["subs_accept"] = subs
        if prefer := check_prefer(show.get("audio_prefer"), str(key)):
            series[int(key)]["audio_prefer"] = prefer
        profiles = [p for p in re.split(r"[,\s]+", str(show.get("fallback_profiles") or "")) if p]
        if bad := [p for p in profiles if not cookies.NAME.fullmatch(p)]:
            raise web.HTTPBadRequest(text=f"The fallback profiles of {key}: {bad[0]!r} is not a profile name")
        if profiles:
            series[int(key)]["fallback_profiles"] = ", ".join(dict.fromkeys(profiles))
        if (alt := show.get("fallback") or {}) and (alt.get("service") or alt.get("title")):
            series[int(key)]["fallback"] = check_fallback(alt, known, dl_specs, str(key))
        if show.get("notify") in ("failures", "none"):  # absent: every notification, as the settings say
            series[int(key)]["notify"] = show["notify"]
        if isinstance(show.get("spoiler_free"), bool):  # absent: the settings say
            series[int(key)]["spoiler_free"] = show["spoiler_free"]
        if isinstance(show.get("download_only"), bool):  # absent: the settings say
            series[int(key)]["download_only"] = show["download_only"]
        if ladder := check_ladder_name(show.get("ladder"), ladders, str(key)):
            series[int(key)]["ladder"] = ladder
        if show.get("skip_upgrades") is True:  # left out of Activity, Upgrades
            series[int(key)]["skip_upgrades"] = True
        if per := check_series_sonarrs(show.get("sonarrs"), body, dl_specs, str(key), service_specs):
            series[int(key)]["sonarrs"] = per
        if show.get("main_off") is True:  # not downloaded for the main Sonarr, only for the others
            series[int(key)]["main_off"] = True
        if show.get("programmes") is True:  # each episode its own programme on the service: see sonarr_sync.programme_for
            series[int(key)]["programmes"] = True
        if pasted := check_programme_map(show.get("programme_map"), str(key)):
            series[int(key)]["programme_map"] = pasted
        if pages := check_season_pages(show.get("season_pages"), str(key), known):
            series[int(key)]["season_pages"] = pages
    notifications = body.get("notifications") or {}
    targets = check_targets(notifications, [t["url"] for t in sonarr_sync.notification_targets(previous["notifications"])])
    countries = [c for c in body.get("tmdb_countries") or [] if re.fullmatch(r"[A-Z]{2}", c)]
    settings = check_settings(body.get("settings") or {}, previous["settings"])
    service_defaults = {}
    for service, levels in (body.get("service_defaults") or {}).items():
        service_specs = check_service(service, known, "the service defaults")
        opts = check_options(levels.get("options") or {}, dl_specs, service)
        own = check_options(levels.get("service_options") or {}, service_specs, service, free=True)
        picks = {}
        if backend := str(levels.get("backend") or ""):
            if backend not in {b["name"] for b in settings.get("backends") or []}:
                raise web.HTTPBadRequest(text=f"{service} downloads with the Unshackle server {backend}, which is not in Settings › Connections › Unshackle")
            picks["backend"] = backend
        if ladder := check_ladder_name(levels.get("ladder"), ladders, service):
            picks["ladder"] = ladder
        if opts or own or picks:  # a service with nothing set is not worth a line
            service_defaults[service] = {"options": opts, "service_options": own, **picks}
    settings["quality_ladder"] = check_ladder_name(settings.get("quality_ladder"), ladders, "the settings")
    for other in settings["sonarrs"]:  # "" stays as saved (not chosen yet: paused, and said so); "series": each series' own
        if other["quality_ladder"] not in ("", sonarr_sync.SAME_AS_SERIES):
            other["quality_ladder"] = check_ladder_name(other["quality_ladder"], ladders, f"Sonarr {other['name']}")
    config = {
        "settings": settings,
        "auth": previous["auth"],  # never from the browser
        "defaults": check_options(body.get("defaults") or {}, dl_specs, "defaults"),
        "service_defaults": service_defaults,
        "series": series,
        "notifications": {
            "targets": targets,
            **{level: bool(notifications.get(level, True)) for level in ("success", "warning", "error")},
            "quiet": check_quiet(notifications.get("quiet")),
            "events": {k: bool((notifications.get("events") or {}).get(k, True)) for k in EVENTS},
        },
        "tmdb_countries": countries or [sonarr_sync.load_settings(previous)["country"]],
        "hidden_series": previous["hidden_series"],  # saved at once by hide_series, never by Save
        "quality_ladders": ladders,
    }
    return config


def newly_set_up(series: dict, was: dict) -> set[int]:
    """The series given a service and a page at this Save, and not left out of Upgrades (by mj23au)."""
    def ready(show):
        return bool(show and show.get("service") and show.get("title"))
    return {int(k) for k, v in series.items()
            if ready(v) and not v.get("skip_upgrades") and not ready(was.get(k) or was.get(str(k)) or was.get(int(k)))}


def check_season_pages(given, key: str, known: dict | None = None) -> dict:
    """Seasons on a page of their own: {Sonarr season: {"url", "season": its season there, when not 1, "service":
    when the page is on another service}} (by mj23au)."""
    out = {}
    for season, page in (given or {}).items() if isinstance(given, dict) else ():
        url = str((page or {}).get("url") or "").strip() if isinstance(page, dict) else ""
        try:
            season, there = int(season), int((page or {}).get("season") or 1)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"Series {key}, seasons listed as separate series: {season!r} is not a season number.") from None
        if season < 1 or not 1 <= there <= 9999:
            raise web.HTTPBadRequest(text=f"Series {key}, seasons listed as separate series: season {season} or its season {there} on the series' page is not a valid number.")
        if not url or url.startswith("-") or any(c.isspace() for c in url):
            raise web.HTTPBadRequest(text=f"Series {key}, seasons listed as separate series: season {season} needs one URL or ID, without spaces.")
        service = str((page or {}).get("service") or "")
        if service:
            check_service(service, known, f"season {season} of {key}")
        out[season] = {"url": url, **({"season": there} if there != 1 else {}), **({"service": service} if service else {})}
    return out


def check_programme_map(given, key: str) -> dict:
    """Programme URLs pasted for episodes: {"S2026E14": "https://..."}, the code as Sonarr numbers the episode."""
    out = {}
    for code, url in (given or {}).items() if isinstance(given, dict) else ():
        m, url = re.fullmatch(r"S(\d{1,4})E(\d{1,4})", str(code).strip(), re.IGNORECASE), str(url or "").strip()
        if not m:
            raise web.HTTPBadRequest(text=f"The programme URLs of {key}: {code!r} is not an episode like S2026E14")
        if not url or url.startswith("-") or any(c.isspace() for c in url):
            raise web.HTTPBadRequest(text=f"The programme URLs of {key}: give {code} one URL or ID")
        out[f"S{int(m[1]):02}E{int(m[2]):02}"] = url
    return out


def check_fallback(alt: dict, known: dict | None, dl_specs: list[dict], key: str) -> dict:
    """A series' fallback service: its service and URL, its own options and numbering (only the ones set)."""
    service, title = str(alt.get("service") or ""), str(alt.get("title") or "").strip()
    if not service or not title:
        raise web.HTTPBadRequest(text=f"The fallback service of {key} needs both a service and a series URL")
    specs = check_service(service, known, f"the fallback of {key}")
    if title.startswith("-"):
        raise web.HTTPBadRequest(text=f"The fallback URL of {key} cannot start with '-'")
    numbering = {k: v for k, v in check_numbering(alt, f"the fallback of {key}").items() if k in sonarr_sync.FALLBACK_NUMBERING}
    own = check_options(alt.get("service_options") or {}, specs, f"the fallback of {key}", free=True)
    return {"service": service, "title": title, **({"service_options": own} if own else {}), **numbering}


def check_ladders(given) -> list[dict]:
    """Quality ladders: each a name and its steps, in order: a codec and a range (empty: any), a height from min to max (0: no limit),
    a highest bitrate in kbps (0: none)."""
    out = []
    for ladder in given if isinstance(given, list) else sonarr_sync.BUILTIN_LADDERS:
        name = str(ladder.get("name") or "").strip()
        if not name or len(name) > 40 or name == "off":
            raise web.HTTPBadRequest(text="Give each quality ladder a name")
        if name in {o["name"] for o in out}:
            raise web.HTTPBadRequest(text=f"Two quality ladders are named {name}")
        steps = []
        for step in ladder.get("steps") or []:
            codec, dynamic = str(step.get("codec") or ""), str(step.get("range") or "")
            if (codec and codec not in sonarr_sync.CODECS) or (dynamic and dynamic not in sonarr_sync.RANGES):
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: unknown codec or range")
            try:
                low, high, kbps = int(step.get("min") or 0), int(step.get("max") or 0), int(step.get("max_kbps") or 0)
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: heights and bitrates are whole numbers, like 1080") from None
            if not (0 <= low <= 10000 and 0 <= high <= 10000) or (high and low > high):
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: a step's lowest height is above its highest")
            if not 0 <= kbps <= 1_000_000:
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: a step's bitrate is in kbps, like 8000")
            steps.append({"codec": codec, "range": dynamic, "min": low, "max": high, **({"max_kbps": kbps} if kbps else {})})
        if not steps:
            raise web.HTTPBadRequest(text=f"The quality ladder {name} has no step")
        orders = {}
        for kind in ("audio", "subtitles"):  # its language order: which of the episode's tracks to take, first found
            given = ladder.get(kind) or []
            if not isinstance(given, (str, list)):
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: its {kind} order is a list of language codes")
            codes = [str(c).strip() for c in (given.split(",") if isinstance(given, str) else given) if str(c).strip()]
            if bad := [c for c in codes if not LANGUAGE_TAG.fullmatch(c) or c.lower() in ("orig", "all", "best")]:
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: {bad[0]!r} is not a language code like fr or en-AU")
            if codes:
                orders[kind] = list(dict.fromkeys(codes))
        # the service may list fewer codecs than it serves (a listing in H.264 only): a step it lists none of is tried anyway
        out.append({"name": name, "steps": steps, **orders, **({"blind": True} if ladder.get("blind") is True else {})})
    return out


def check_ladder_name(name, ladders: list[dict], where: str) -> str:
    """A ladder picked by name: one of them, off (none), or empty (the level before decides)."""
    name = str(name or "")
    if name and name != "off" and name not in {lad["name"] for lad in ladders}:
        raise web.HTTPBadRequest(text=f"{where} uses the quality ladder {name}, which is not in Settings › Quality & Upgrades › Quality")
    return name


def check_full_path(folder: str) -> None:
    try:
        files.check_full_path(folder)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from error


def check_backends(given, saved) -> list[dict]:
    """Other unshackle serve: a name, its address, its API key (empty keeps the one saved for that name and
    address), and the downloads folder as it sees it."""
    saved = {b.get("name"): b for b in saved or []}
    out = []
    for b in given or []:
        name, url = str(b.get("name") or "").strip(), str(b.get("url") or "").strip().rstrip("/")
        if not re.fullmatch(r"[\w][\w .-]{0,39}", name):
            raise web.HTTPBadRequest(text="Give each other Unshackle server a name, with letters and digits")
        if name in {o["name"] for o in out}:
            raise web.HTTPBadRequest(text=f"Two Unshackle servers are named {name}")
        if not URL.fullmatch(url) or "@" in urlparse(url).netloc:
            raise web.HTTPBadRequest(text=f"The address of {name} must start with http:// or https://, without a user name")
        old = saved.get(name) or next((o for o in saved.values() if o.get("url") == url), {})  # renamed: its key stays
        key = str(b.get("api_key") or "").strip()
        if not key and old.get("api_key"):
            if old.get("url") != url:  # the saved key belongs to the old address: never handed to a new one unasked
                raise web.HTTPBadRequest(text=f"The new address of {name} needs its API key too")
            key = old["api_key"]
        folder = str(b.get("downloads") or "").strip().rstrip("/\\")
        check_full_path(folder)
        out.append({"name": name, "url": url, "api_key": key, "downloads": folder})
    return out


def check_sonarrs(given, saved, main_url: str) -> list[dict]:
    """Other Sonarr instances: a name (it starts the folders of their downloads), the address, its API key (empty keeps
    the one saved for that name and address), the downloads folder as it sees it, and its own ladder and import."""
    saved = {i.get("name"): i for i in saved or []}
    out = []
    for i in given or []:
        name, url = str(i.get("name") or "").strip(), str(i.get("url") or "").strip().rstrip("/")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,23}", name):
            raise web.HTTPBadRequest(text="Name each other Sonarr with a letter, then letters, digits or dashes, like sonarr-2")
        if name in {o["name"] for o in out}:
            raise web.HTTPBadRequest(text=f"Two Sonarr instances are named {name}")
        if not URL.fullmatch(url) or "@" in urlparse(url).netloc:
            raise web.HTTPBadRequest(text=f"The address of {name} must start with http:// or https://, without a user name")
        main = sonarr_sync.load_settings({"settings": {"sonarr_url": main_url}})["sonarr_url"]  # this one, else the environment's
        if url in (main_url.rstrip("/"), str(main or "").rstrip("/")) \
                or url in {o["url"] for o in out}:
            raise web.HTTPBadRequest(text=f"{name} has the address of another Sonarr here: each instance has its own")
        old = saved.get(name) or next((o for o in saved.values() if o.get("url") == url), {})
        key = str(i.get("api_key") or "").strip()
        if not key:
            if old.get("api_key") and old.get("url") != url:
                raise web.HTTPBadRequest(text=f"The new address of {name} needs its API key too")
            key = old.get("api_key") or ""
        if not key:
            raise web.HTTPBadRequest(text=f"Enter the API key of {name}")
        folder = str(i.get("downloads") or "").strip().rstrip("/\\")
        check_full_path(folder)
        if not str(i.get("quality_ladder") or "") and name not in saved:  # a new one: chosen, never a silent default
            raise web.HTTPBadRequest(text=f"Choose a quality ladder for {name}: a ladder, Off, or Same as each series")
        only = i.get("download_only")
        library = check_library(i, name)
        out.append({"name": name, "url": url, "api_key": key, "downloads": folder, "quality_ladder": str(i.get("quality_ladder") or ""),
                    "download_only": only if isinstance(only, bool) else None, **library})
    return out


def check_library(given: dict, who: str) -> dict:
    """A Sonarr's library for Add audio track: its folder as that Sonarr sees it and as DownStream does, both or neither."""
    out = {}
    for name in ("library_sonarr_root", "library_local_root"):
        out[name] = folder = str(given.get(name) or "").strip().rstrip("/\\")
        check_full_path(folder)
    if bool(out["library_sonarr_root"]) != bool(out["library_local_root"]):
        raise web.HTTPBadRequest(text=f"Set the library folder of {who} both as it sees it and as DownStream sees it, or neither")
    return out


NUMBER_SETTINGS = {  # name: (smallest, largest)
    "sync_every_hours": (1, 24), "auto_days": (1, 90), "late_warning_hours": (0, 720),
    "burst_every_seconds": (10, 600), "burst_minutes": (1, 120), "history_keep": (10, 5000), "history_days": (1, 3650),
    "leftovers_days": (0, 365), "min_free_gb": (0, 100000), "upgrade_days": (1, 365), "downloads_at_once": (0, 10),
    "backup_every_days": (0, 30), "backup_keep": (1, 365),
    "upgrade_recheck_days": (0, 3650), "upgrade_max_age_years": (0, 100),
    "upgrade_check_days": (0, 365), "upgrade_recheck_spread": (0, 90),
}


URL = re.compile(r"https?://[^\s/]+(/[^\s]*)?")


def check_urls(urls, saved=()) -> list[str]:
    """Apprise URLs (discord://…, tgram://…, a Discord webhook as is): each new one must be one it knows.
    The message names its kind only: the rest is the address's secret."""
    urls = [str(u).strip() for u in urls or [] if str(u).strip()]
    for url in urls:
        if url not in saved and not apprise.Apprise().add(url):
            raise web.HTTPBadRequest(text=f"Not a notification URL Apprise knows: {url.partition('://')[0] + '://'}…")  # its scheme only
    return urls


def check_targets(notifications: dict, saved=()) -> list[dict]:
    """The addresses and the messages each takes; a list of URLs alone (an older page) takes them all."""
    given = notifications.get("targets")
    if given is None:
        given = [{"url": u} for u in notifications.get("urls") or []]
    urls = check_urls([t.get("url") for t in given], saved)
    levels = [[lv for lv in (sonarr_sync.ALL_LEVELS if t.get("levels") is None else t["levels"]) if lv in sonarr_sync.ALL_LEVELS] for t in given if str(t.get("url") or "").strip()]
    return [{"url": u, "levels": lv} for u, lv in zip(urls, levels)]


def check_quiet(quiet) -> dict | None:
    if not quiet or not quiet.get("from") or not quiet.get("to"):
        return None
    for at in (quiet["from"], quiet["to"]):
        if not CLOCK_TIME.fullmatch(str(at)):
            raise web.HTTPBadRequest(text="Quiet hours look like 23:00")
    return {"from": quiet["from"], "to": quiet["to"]}


EVENTS = ("down", "cookies", "cdm", "precheck", "disk")  # what else is watched and told: Unshackle or Sonarr down, cookies, CDM devices, a check before a release


def check_broadcast(plan: dict, key: str) -> dict:
    """A series' own airing schedule, as sync.broadcast_dates reads it; a clear error for anything off."""
    bad = lambda what: web.HTTPBadRequest(text=f"The broadcast schedule of {key}: {what}")
    first = str(plan.get("from") or "S01E01").upper()
    if not re.fullmatch(r"S\d+E\d+", first):
        raise bad("its first episode must look like S01E01")
    try:
        start = date.fromisoformat(str(plan.get("start")))
    except ValueError:
        raise bad("pick the day of its first episode") from None
    if not CLOCK_TIME.fullmatch(str(plan.get("time") or "")):
        raise bad("its time must look like 20:39")
    every = plan.get("every") if plan.get("every") in ("weekly", "daily") else "weekly"
    days = sorted({int(d) for d in plan.get("days") or [] if str(d).isdigit() and 0 <= int(d) <= 6})
    if every == "weekly" and not days:
        days = [start.weekday()]  # weekly on no day: the day it starts
    per_evening = int(plan.get("per_evening") or 1)
    evenings = {}
    for day, count in (plan.get("evenings") or {}).items():
        try:
            evenings[date.fromisoformat(str(day)).isoformat()] = int(count)
        except (TypeError, ValueError):
            raise bad(f"{day} is not a day with a number of episodes") from None
    if not 1 <= per_evening <= 9 or any(not 0 <= c <= 9 for c in evenings.values()):
        raise bad("an evening has 0 to 9 episodes")
    try:  # minutes between two episodes of the same evening
        gap = int(plan.get("gap") or 0)
    except (TypeError, ValueError):
        raise bad("the next episode comes a whole number of minutes later") from None
    if not 0 <= gap <= 600:
        raise bad("the next episode comes 0 to 600 minutes later")
    return {"from": first, "start": start.isoformat(), "time": str(plan["time"]), "every": every,
            **({"days": days} if every == "weekly" else {}), "per_evening": per_evening, **({"evenings": evenings} if evenings else {}), **({"gap": gap} if gap else {})}


def check_numbering(show: dict, key: str) -> dict:
    """A series' numbering and file names (season and episode maps, offset, parts, names), validated:
    only the ones set, as config.yaml keeps them."""
    numbering = {}
    try:
        season_map = {int(k): int(v) for k, v in (show.get("season_map") or {}).items()}
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text=f"Season numbers of {key} must be whole numbers")
    if season_map:
        numbering["season_map"] = season_map
    if file_name := str(show.get("file_name") or "").strip():
        numbering["file_name"] = file_name
    episode_map = {}
    for sonarr_ep, service_ep in (show.get("episode_map") or {}).items():
        a = re.fullmatch(r"S(\d+)E(\d+)", str(sonarr_ep).strip().upper())
        b = re.fullmatch(r"S(\d+)E(\d+)(\.\d+)?", str(service_ep).strip().upper())
        if not a or not b:
            raise web.HTTPBadRequest(text=f"Episode table of {key}: write S34E06=S29E05 or S34E06=S29E05.2")
        # the sync looks episodes up as S01E06: S1E6 must find it
        episode_map[f"S{int(a[1]):02}E{int(a[2]):02}"] = f"S{int(b[1]):02}E{int(b[2]):02}{b[3] or ''}"
    if episode_map:
        numbering["episode_map"] = episode_map
    try:
        if offset := int(show.get("episode_offset") or 0):
            numbering["episode_offset"] = offset
        if offset := int(show.get("season_offset") or 0):
            numbering["season_offset"] = offset
            if (start := int(show.get("season_offset_from") or 1)) > 1:
                numbering["season_offset_from"] = start
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text=f"The offsets of {key} must be whole numbers")
    if show.get("join_parts") is False:
        numbering["join_parts"] = False
    if parts := show.get("parts"):
        if str(parts) not in ("2", "3", "4"):
            raise web.HTTPBadRequest(text=f"The parts per episode of {key} must be 2, 3 or 4")
        numbering["parts"] = int(parts)
    if (name_mode := show.get("episode_name") or "joined") != "joined":
        if name_mode not in ("keep", "always"):
            raise web.HTTPBadRequest(text=f"Unknown episode name mode {name_mode!r}")
        numbering["episode_name"] = name_mode
    return numbering


LANGUAGE_TAG = re.compile(r"[a-z]{2,3}(-[a-z0-9]{2,8})*", re.IGNORECASE)


def check_audio_accept(value, where: str, what: str = "audio") -> str:
    """The audio (or subtitle, or upgrade) languages of a setting, as "fr, en": language tags, never all or best; the
    accepted audio takes orig too, the series' original language as Sonarr gives it."""
    codes = [c for c in re.split(r"[,\s]+", str(value or "").strip()) if c]
    for code in codes:
        if what == "audio" and code.lower() == "orig":
            continue
        if not LANGUAGE_TAG.fullmatch(code) or code.lower() in ("orig", "all", "best"):
            if what == "subtitles":  # whole sentences, each its own: they are translated as they are
                raise web.HTTPBadRequest(text=f"Required subtitle languages of {where}: {code!r} is not a language code like fr or en-US")
            if what == "upgrade":
                raise web.HTTPBadRequest(text=f"The audio upgrade language of {where}: {code!r} is not a language code like fr or en-US")
            raise web.HTTPBadRequest(text=f"Accepted audio languages of {where}: {code!r} is not a language code like fr or en-US")
    return ", ".join(c.lower() for c in codes)


def check_prefer(value, where: str) -> str:
    """The one audio language an episode is got again in once it comes."""
    code = check_audio_accept(value, where, "upgrade")
    if "," in code:
        raise web.HTTPBadRequest(text=f"The audio upgrade language of {where} must be one language, like fr")
    return code


def check_proxy_auth(header, sources) -> tuple[str, str]:
    """A reverse proxy's addresses, whose X-Real-IP is believed, and the header that names the user, for signing in
    through it. The addresses alone are fine; a header needs them: believed from anywhere, it would let anyone in."""
    header, sources = str(header or "").strip(), str(sources or "").strip()
    if not header and not sources:
        return "", ""
    if header and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", header):
        raise web.HTTPBadRequest(text="The reverse proxy's header is a name like Remote-User")
    networks = []
    for source in [s for s in re.split(r"[,\s]+", sources) if s]:
        try:
            networks.append(str(ipaddress.ip_network(source, strict=False)))
        except ValueError:
            raise web.HTTPBadRequest(text=f"{source!r} is not an address or a range like 172.18.0.0/16") from None
    if not networks:
        raise web.HTTPBadRequest(text="Enter the addresses the reverse proxy connects from. Without them, anyone could send the header")
    return header, ", ".join(networks)


PROXY_AUTH = ("proxy_auth_header", "proxy_auth_from")


def proxy_auth_of(settings: dict) -> tuple[str, frozenset]:
    """Who signing in through a reverse proxy lets in, as from_proxy and proxy_user read it: a hand-written 10.0.0.1
    is the same as 10.0.0.1/32, and a list they refuse trusts no one."""
    return str(settings.get("proxy_auth_header") or ""), frozenset(proxy_networks(settings.get("proxy_auth_from")))


OFFSITE_SETTINGS = ("backup_remote", "backup_remote_url", "backup_remote_user", "backup_remote_secret", "backup_remote_bucket",
                    "backup_remote_region", "backup_passphrase")


def check_offsite(body: dict, previous: dict) -> dict:
    """Where backups are sent: whole (a place, its URL, a passphrase), the saved secrets kept when left empty but
    never following a new URL."""
    settings = {key: str(body.get(key) or "").strip() or previous.get(key, "") for key in ("backup_remote_secret", "backup_passphrase")}
    kind = str(body.get("backup_remote") or "")
    if kind not in ("", "webdav", "s3"):
        raise web.HTTPBadRequest(text="Backups can be sent to WebDAV or S3 only")
    settings["backup_remote"] = kind
    for name in ("backup_remote_url", "backup_remote_user", "backup_remote_bucket", "backup_remote_region"):
        settings[name] = str(body.get(name) or "").strip()
    settings["backup_remote_url"] = settings["backup_remote_url"].rstrip("/")
    if not kind:
        return {**settings, "backup_remote_secret": "", "backup_passphrase": ""}  # off: nothing kept
    url, what = settings["backup_remote_url"], "WebDAV folder" if kind == "webdav" else "S3 endpoint"
    if not URL.fullmatch(url):
        raise web.HTTPBadRequest(text=f"The {what} URL must start with http:// or https://")
    if previous.get("backup_remote_secret") and url != previous.get("backup_remote_url") and not str(body.get("backup_remote_secret") or "").strip():
        raise web.HTTPBadRequest(text=f"A new {what} URL needs its password or secret key too")
    if kind == "s3" and not (settings["backup_remote_bucket"] and settings["backup_remote_user"] and settings["backup_remote_secret"]):
        raise web.HTTPBadRequest(text="Sending backups to S3 needs a bucket, an access key and a secret key")
    if not settings["backup_passphrase"]:
        raise web.HTTPBadRequest(text="Set a passphrase: a backup never leaves the server unencrypted")
    if len(settings["backup_passphrase"]) < 12:
        raise web.HTTPBadRequest(text="The passphrase must be at least 12 characters: a few words are easy to remember")
    if kind == "webdav" and settings["backup_remote_secret"] and not url.startswith("https://"):
        raise web.HTTPBadRequest(text="Use an https:// address: over http://, the WebDAV password would cross the network unencrypted")
    return settings


def check_settings(body: dict, previous: dict) -> dict:
    """Validated settings; an API key left empty keeps the one already saved."""
    settings = {}
    for name, what in (("sonarr_url", "Sonarr"), ("sonarr_public_url", "Sonarr in the browser"), ("unshackle_url", "unshackle serve")):
        url = str(body.get(name) or "").strip().rstrip("/")
        if url and not URL.fullmatch(url):
            raise web.HTTPBadRequest(text=f"The {what} URL must start with http:// or https://")
        if "@" in urlparse(url).netloc:  # it would show in every error message: a proxy's own login stays in the proxy
            raise web.HTTPBadRequest(text=f"The {what} URL cannot hold a user name or password")
        settings[name] = url
    for key in SECRET_SETTINGS:
        settings[key] = str(body.get(key) or "").strip() or previous.get(key, "")
    effective = sonarr_sync.load_settings({"settings": previous})  # with the keys and URLs from the environment
    for name, key, what in (("sonarr_url", "sonarr_api_key", "Sonarr"), ("unshackle_url", "unshackle_api_key", "unshackle serve")):
        url = settings[name]
        if url and effective.get(key) and url != str(effective.get(name) or "").rstrip("/") and not str(body.get(key) or "").strip():
            # The saved key belongs to the old address (or to none, once cleared): never hand it to a new one unasked.
            raise web.HTTPBadRequest(text=f"A new {what} URL needs its API key too")
    for key in OFFSITE_SETTINGS:  # where backups go is changed with the password only (backup_offsite)
        settings[key] = previous.get(key, sonarr_sync.SETTINGS_DEFAULTS[key])
    mode = str(body.get("unshackle_mode") or "")
    if mode not in ("", "local", "remote"):
        raise web.HTTPBadRequest(text="Unshackle runs either here (local) or elsewhere (remote)")
    settings["unshackle_mode"] = mode
    for name in ("unshackle_command", "downloads", "unshackle_downloads", "sonarr_downloads", "cookies_dir", "cache_dir", "unshackle_config_dir"):
        settings[name] = str(body.get(name) or "").strip().rstrip("/\\")
        folder = settings[name]
        if name != "unshackle_command":
            check_full_path(folder)
    country = str(body.get("country") or "US").upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise web.HTTPBadRequest(text="The country must be a two-letter code, like US")
    settings["country"] = country
    zone = str(body.get("timezone") or "UTC")
    try:
        sonarr_sync.ZoneInfo(zone)
    except (KeyError, ValueError):
        raise web.HTTPBadRequest(text=f"Unknown time zone {zone!r}")
    settings["timezone"] = zone
    language = str(body.get("language") or previous.get("language") or "en")
    settings["language"] = language if language in i18n.languages() else "en"
    for key, (low, high) in NUMBER_SETTINGS.items():
        try:
            value = float(body.get(key, sonarr_sync.SETTINGS_DEFAULTS[key]))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"{key} must be a number")
        if not low <= value <= high:
            raise web.HTTPBadRequest(text=f"{key} must be between {low} and {high}")
        settings[key] = int(value) if value.is_integer() else value
    settings["audio_accept"] = check_audio_accept(body.get("audio_accept"), "the settings")
    settings["subs_accept"] = check_audio_accept(body.get("subs_accept"), "the settings", "subtitles")
    settings["audio_prefer"] = check_prefer(body.get("audio_prefer"), "the settings")
    settings["proxy_auth_header"], settings["proxy_auth_from"] = check_proxy_auth(body.get("proxy_auth_header"), body.get("proxy_auth_from"))
    settings["debug"] = body.get("debug") is True
    mode = str(body.get("upgrade_mode") or "redownload")
    if mode not in ("redownload", "add_track"):
        raise web.HTTPBadRequest(text="Choose whether to download the episode again or to add the audio track to the existing file")
    settings["upgrade_mode"] = mode
    other = str(body.get("add_track_other_source") or "ask")
    if other not in ("ask", "add"):
        raise web.HTTPBadRequest(text="For a file from another source, choose to be asked or to add the audio anyway")
    settings["add_track_other_source"] = other
    settings.update(check_library(body, "Sonarr"))
    settings["release_learn"] = body.get("release_learn") is True
    for name in ("download_from", "download_to"):
        at = str(body.get(name) or "").strip()
        if at and not CLOCK_TIME.fullmatch(at):
            raise web.HTTPBadRequest(text="Download window times look like 01:00")
        settings[name] = at
    if bool(settings["download_from"]) != bool(settings["download_to"]):
        raise web.HTTPBadRequest(text="Set both a start and an end time for the download window, or neither")
    settings["download_window_bursts"] = body.get("download_window_bursts") is True
    settings["spoiler_free"] = body.get("spoiler_free") is True
    settings["download_only"] = body.get("download_only") is True
    hook = str(body.get("after_download_url") or "").strip()
    if hook and not URL.fullmatch(hook):
        raise web.HTTPBadRequest(text="The After download address must start with http:// or https://")
    settings["after_download_url"] = hook
    settings["quality_ladder"] = str(body.get("quality_ladder") or "")  # checked against the ladders by save_config
    settings["upgrade_other_groups"] = body.get("upgrade_other_groups") is True
    settings["upgrade_check_new"] = body.get("upgrade_check_new") is True
    every, keep = settings["upgrade_check_days"], settings["upgrade_recheck_days"]
    was = lambda k: previous.get(k, sonarr_sync.SETTINGS_DEFAULTS[k])
    changed = (every, keep) != (was("upgrade_check_days"), was("upgrade_recheck_days"))  # a Save of anything else goes through
    if changed and every and keep and every >= keep:  # by mj23au: else each check would find every answer gone and ask them all
        raise web.HTTPBadRequest(text=f"Check automatically every {every} days is not shorter than Ask again after ({keep} days): "
                                      f"each check would ask the service about every episode again. Use fewer days.")
    settings["backends"] = check_backends(body.get("backends"), previous.get("backends"))
    settings["sonarrs"] = check_sonarrs(body.get("sonarrs"), previous.get("sonarrs"), settings["sonarr_url"])
    name = settings["sonarr_name"] = str(body.get("sonarr_name") or "").strip()
    if name and not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,23}", name):
        raise web.HTTPBadRequest(text="Name the Sonarr with a letter, then letters, digits or dashes, like sonarr-1080p")
    if name and name in {i["name"] for i in settings["sonarrs"]}:
        raise web.HTTPBadRequest(text=f"Two Sonarr instances are named {name}")
    return settings


async def hide_series(request):
    """Hide a series from the Schedule, or show it again: saved at once, no Save needed."""
    body = await json_object(request)
    try:
        tvdb_id = int(body.get("tvdbId"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="tvdbId must be a number")
    with CONFIG_LOCK:  # not between a Save's read and its write
        config = read_config()
        hidden = set(config["hidden_series"])
        hidden.add(tvdb_id) if body.get("hidden") else hidden.discard(tvdb_id)
        config["hidden_series"] = sorted(hidden)
        write_config(config)
    return web.json_response(config["hidden_series"])


async def test_notification(request):
    """A test message to each address given, one by one: what each one said."""
    saved = [t["url"] for t in sonarr_sync.notification_targets(read_config()["notifications"])]
    urls = check_urls([real_url(str(u), saved) for u in (await json_object(request)).get("urls") or []])
    if not urls:
        raise web.HTTPBadRequest(text="Add a notification address first")
    lang = sonarr_sync.SETTINGS.get("language", "en")
    title, message = (i18n.tr_lines(t, lang) for t in ("Test: notifications work", "A downloaded episode will look like this."))

    def one(url):
        return {"app": sonarr_sync.app_of(url), "error": sonarr_sync.send_to(url, "success", title, message,
                                                                             {"service": "RMCP", "size": "1.4 GB", "took": "38 s"})}
    results = await asyncio.gather(*(asyncio.to_thread(one, u) for u in urls))
    await asyncio.to_thread(sonarr_sync.note_sent, "success", title, [{"app": r["app"], "ok": not r["error"], **({"error": r["error"]} if r["error"] else {})} for r in results])
    return web.json_response({"results": [{"ok": not r["error"], "error": r["error"]} for r in results]})


async def sent_notifications(_):
    return web.json_response({"sent": read_json(sonarr_sync.SENT_FILE, []), "held": len(read_json(sonarr_sync.HELD_FILE, []))})


TMDB_CACHE = sonarr_sync.DATA / "tmdb_cache.json"
TMDB_CACHE_DAYS = 7
# Bump when SITES, NETWORKS, unwrap or scrape rules change so week-old caches re-scrape.
SUGGEST_MAP = 9


TMDB_CACHE_LOCK = threading.Lock()


async def suggest(request):
    """TMDB's where-to-watch links, cached a week per series: opening a series costs no request."""
    tmdb_id = request.match_info["tmdb_id"]
    countries = read_config()["tmdb_countries"]
    cache = await asyncio.to_thread(read_json_cached, TMDB_CACHE, {})
    hit = cache.get(tmdb_id)

    def suggest_stale(entry: dict | None) -> bool:
        if not entry or entry.get("countries") != countries:
            return True
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(entry["checked"])
        except (KeyError, TypeError, ValueError):
            return True
        if age >= timedelta(days=TMDB_CACHE_DAYS):
            return True
        if entry.get("map") != SUGGEST_MAP:
            return True  # new site/network/unwrap mapping; re-scrape
        if age >= NAMING_RETRY and any((link or {}).get("naming_retry") for link in entry.get("links") or []):
            return True  # a service's titles couldn't be named then (named_titles)
        # Before Stream/Buy split and kind labels: refresh so Buy rows and unlabelled chips do not linger.
        return any("kind" not in (link or {}) for link in entry.get("links") or [])

    if suggest_stale(hit) or request.query.get("refresh"):
        try:
            domains = await asyncio.to_thread(service_domains)
            found = await asyncio.gather(*(asyncio.to_thread(tmdb_links, int(tmdb_id), c, domains) for c in countries))
        except UnshackleError as e:
            if not hit:
                raise web.HTTPBadGateway(text=no_credentials(e))
            found = None
        except requests.RequestException as e:
            if not hit:
                raise web.HTTPBadGateway(text=tmdb_error(e))
            found = None  # keep the old links rather than show nothing
        if found is not None:
            links = without_covered_episodes(merge_countries(found))
            links = await asyncio.to_thread(searched_in_place, links, int(tmdb_id))
            links = await asyncio.to_thread(named_titles, links, int(tmdb_id))
            # Prefer at read time only: cache keeps Channel rows so a later-uninstalled home still leaves them.
            hit = {"countries": countries, "checked": datetime.now(timezone.utc).isoformat(),
                   "map": SUGGEST_MAP, "links": links}
            # Read and merge off the event loop under lock: concurrent lookups never overwrite each other.
            await asyncio.to_thread(_merge_json_cache, TMDB_CACHE, TMDB_CACHE_LOCK, {tmdb_id: hit})
    try:
        domains = await asyncio.to_thread(service_domains)
    except UnshackleError:
        domains = {}
    lookups = _network_lookups.get(asyncio.get_running_loop())
    pending = lookups.pending.get(tmdb_id) if lookups is not None else None
    shown = await asyncio.to_thread(lambda: prefer_download_links(
        installed_links(hit["links"]), series_network(tmdb_id, request.query.get("network", ""), pending=pending)))
    return web.json_response({"links": shown, "brands": brand_fallbacks(hit["links"], shown, domains),
                              "checked": hit["checked"]})


# Sonarr's qualifier a service's own title may not carry: "WAR (2026)", "Paramedics (AU)".
TITLE_QUALIFIER = re.compile(r"\s*\((?:\d{4}|[A-Z]{2})\)\s*$")


def title_key(title: str) -> str:
    """A title compared without its year, case, accents or punctuation: "WAR (2026)" and "War" match."""
    title = re.sub(r"\s*\(\d{4}\)\s*$", "", unicodedata.normalize("NFKD", title or ""))
    return re.sub(r"[^a-z0-9]+", "", title.casefold().replace("&", "and"))  # Kath & Kim, Kath and Kim


def searched_in_place(links: list[dict], tmdb_id: int) -> list[dict]:
    """A service TMDB links only by an episode (HBO Max's /video/watch/<id>) is searched with
    Sonarr's title; the one result with that title takes the episode link's place. No match, several, or a service
    that can't be searched: the episode link stays.
    A brand listed only as an Amazon/Apple Channel is searched the same way on the brand's own service; what is found
    is added as a home link."""
    linked = series_linked(links)
    alone = {l["service"] for l in links if l.get("episode")} - linked
    channels = {l["brand_service"]: l for l in links if l.get("brand_service") and l["brand_service"] not in linked | alone}
    if not alone and not channels:
        return links
    try:
        series = next((s for s in sonarr_series() if s.get("tmdbId") == tmdb_id), None)
    except requests.RequestException:
        return links
    if not series:
        return links
    out = list(links)
    for service in sorted(alone):
        if url := search_series_url(service, series["title"]):
            episodes = [l for l in out if l["service"] == service and l.get("episode")]
            episode = {**episodes[0], "country": ", ".join(dict.fromkeys(
                country for link in episodes for country in link["country"].split(", ")
            ))}
            out = [l for l in out if not (l["service"] == service and l.get("episode"))]
            out.append({**{k: v for k, v in episode.items() if k not in ("episode", "edition", "needs_series_url")}, "url": url,
                        "found_by": "search"})
    for service, channel in sorted(channels.items()):
        if url := search_series_url(service, series["title"]):
            countries = dict.fromkeys(c for l in links if l.get("brand_service") == service for c in l["country"].split(", "))
            out.append({"service": service, "url": url, "country": ", ".join(countries), "site": channel["brand_site"],
                        "kind": "native", "found_by": "search", "via": channel.get("provider")})
    return out


NAMING_AT_ONCE = 4  # a service's titles listed at once, so several fit the page's wait
NAMING_FAILED = object()
NAMING_RETRY = timedelta(hours=1)  # a suggestion whose titles couldn't be named is scraped again after this


def title_name(service: str, url: str) -> object:
    """A title's name on its service: its episodes' series, else the film's own (a special listed as a film);
    None when it lists neither, NAMING_FAILED when the service can't be asked."""
    try:  # the listing read inside: an answer without a list ("titles": null) is a failure too, asked again
        titles = list_titles({"service": service, "title": url})
        return (next((str(t["series_title"]) for t in titles if t.get("series_title")), None)
                or next((str(t["name"]) for t in titles if t.get("type") == "movie" and t.get("name")), None))
    except (UnshackleError, requests.RequestException, KeyError, TypeError, AttributeError) as e:
        print(f"Naming {service}'s title {url}: {no_credentials(e)}", flush=True)
        return NAMING_FAILED


def named_titles(links: list[dict], tmdb_id: int) -> list[dict]:
    """A service linking several titles (Netflix: Kath & Kim, and its 20th Anniversary Specials): each named by the
    service. The one with Sonarr's title goes first; the others are marked other_title, never picked for the series
    by Suggest services. A service that can't be asked keeps its links as they are."""
    # as prefer_download_links shows them; a TMDB homepage is shown only for its network: not asked about
    shown = lambda l: (l.get("kind") not in ("channel", "purchase") and not l.get("edition") and not l.get("episode")
                       and l.get("found_by") != "homepage")
    urls: dict[str, set[str]] = {}
    for l in filter(shown, links):
        urls.setdefault(l["service"], set()).add(l["url"])
    several = {s for s, u in urls.items() if len(u) > 1}
    if not several:
        return links
    pairs = [(s, u) for s in sorted(several) for u in sorted(urls[s])]
    with ThreadPoolExecutor(max_workers=min(len(pairs), NAMING_AT_ONCE)) as pool:  # each listing may take a minute
        asked = list(pool.map(lambda p: (p, title_name(*p)), pairs))
    failed = {p[0] for p, name in asked if name is NAMING_FAILED}
    names = {p: name for p, name in asked if isinstance(name, str) and p[0] not in failed}
    series = None
    if names:
        try:
            series = next((s for s in sonarr_series() if s.get("tmdbId") == tmdb_id), None)
        except requests.RequestException:
            failed = several  # named, but not which is the series': asked again (naming_retry)
    # a service that couldn't be asked keeps its links, marked to be asked again within the hour, not in a week
    links = [{**l, "naming_retry": True} if shown(l) and l["service"] in failed else l for l in links]
    if not names:
        return links
    wanted = {title_key(series["title"]), title_key(TITLE_QUALIFIER.sub("", series["title"]))} if series else set()
    own = {s for (s, u), n in names.items() if title_key(n) in wanted}
    out = [{**l, "name": names[(l["service"], l["url"])]} if shown(l) and (l["service"], l["url"]) in names else l
           for l in links]
    out = [{**l, "other_title": True} if l.get("name") and l["service"] in own and title_key(l["name"]) not in wanted
           else l for l in out]
    # a service's links together, where its first one was: the series' own title first, its other titles after
    first = {}
    for i, l in enumerate(out):
        first.setdefault(l["service"], i)
    rank = lambda il: (first[il[1]["service"]], bool(il[1].get("other_title")), il[0])
    return [l for _, l in sorted(enumerate(out), key=rank)]


def search_series_url(service: str, title: str, limited_raises: bool = False) -> str | None:
    """The series' address on its service when its search has exactly one result of that title. serve's limit
    raised when asked (a background pass then stops, rather than keep a search that was never made)."""
    show = {"service": service}
    dl, _ = sonarr_sync.stacked(show, read_config())
    params = sign_in_params(dl)
    query = TITLE_QUALIFIER.sub("", title)
    try:
        found = sonarr_sync.backend_for(service).call("POST", "/api/search", json={**params, "service": service, "query": query})
    except UnshackleError as e:
        if limited_raises and getattr(e, "retry_after", 0):
            raise
        print(f"Search {service} for {query!r}: {no_credentials(e)}", flush=True)
        return None
    # Sonarr's "(AU)" may be absent from the service's title; a result's own other tag ("(UK)") is not the same show
    wanted = {title_key(title), title_key(query)}
    same = [r for r in found.get("results") or [] if title_key(str(r.get("title") or "")) in wanted
            and (r.get("url") or r.get("id")) and not accessible_edition(str(r.get("url") or r.get("id")))]
    return str(same[0].get("url") or same[0].get("id")) if len(same) == 1 else None


def installed_links(links: list[dict]) -> list[dict]:
    """Suggestions under the code of the service installed now for their site (one kept under MAX shows as HMAX
    where the service is HMAX), none for a site no service takes any more. Unshackle out of reach: as kept."""
    try:
        domains = service_domains()
    except UnshackleError:
        return links
    out = []
    for link in links:
        site = link.get("site") or (urlparse(link["url"]).hostname if link["url"].startswith("http") else None)
        service = service_for(f"https://{site}/", domains) if site else link["service"]
        if service:
            brand = service_for(f"https://{link['brand_site']}/", domains) if link.get("brand_site") else None
            out.append({**link, "service": service, **({"brand_service": brand} if link.get("brand_site") else {})})
    return out


def next_sync(now: datetime) -> datetime:
    """The next automatic sync: on the hour, every sync_every_hours of the local day, the grid restarting at midnight."""
    every = int(sonarr_sync.SETTINGS["sync_every_hours"])
    local = now.astimezone(sonarr_sync.LOCAL)
    hour = min((local.hour // every + 1) * every, 24)  # an interval that does not divide 24 ends the day at midnight
    due = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=hour - local.hour)
    # compared as instants: two times in the same zone compare by wall clock, blind to which pass of a repeated hour
    utc = timezone.utc
    return due if due.astimezone(utc) > now.astimezone(utc) else due.replace(fold=1)  # already past once: its second time


async def run_automatic_syncs():
    """The automatic sync, on the web container's own clock: no crontab to keep in step."""
    while True:
        due = next_sync(datetime.now(timezone.utc))
        while (left := (due - datetime.now(timezone.utc)).total_seconds()) > 0:
            await asyncio.sleep(min(left, 60))  # a new interval in Settings takes effect within a minute
            if next_sync(datetime.now(timezone.utc)) < due:
                due = next_sync(datetime.now(timezone.utc))
        try:
            if sonarr_sync.SONARR and read_config()["auth"]:  # nothing to sync before the setup is done
                run_sync()
                gone = await asyncio.to_thread(sonarr_sync.clean_leftovers)
                if gone:
                    print(f"Deleted from the downloads folder, waiting too long: {', '.join(gone)}", flush=True)
        except Exception as e:  # one bad round must not end the automatic syncs
            print(f"Automatic sync: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(1)


def first_try(show: dict, ep: dict, aired: datetime | None, now: datetime) -> str | None:
    slot = sonarr_sync.release_slot(show, ep)
    if slot:
        return slot.isoformat() if slot > now else None
    return next_sync(aired).isoformat() if aired and aired > now else None


burst_runs: dict[tuple[str, int], threading.Thread] = {}  # (Sonarr name, "" the main one; episode id): its try


# The release check runs every 30 s and must catch a burst a minute long: it gives up on a busy Sonarr sooner.
RELEASE_CHECK_TIMEOUT = 30


def calendar_episodes(config: dict, start: datetime, end: datetime,
                      timeout: float = sonarr_sync.SONARR_READ_TIMEOUT) -> list[dict]:
    """Sonarr's calendar from start to end, its series' own broadcast schedules put in; reaching as many days
    further as a series publishes before airing."""
    ahead = max([-sonarr_sync.release_day(s) for s in config["series"].values()] + [0])  # a release days before airing
    end = end + timedelta(days=ahead)
    r = requests.get(f"{sonarr_sync.sonarr_url()}/{sonarr_sync.SONARR_API}/calendar", headers=sonarr_sync.sonarr_headers(),  # the Sonarr on now
                     params={"start": start.isoformat(), "end": end.isoformat(), "includeSubresources": "series"},
                     timeout=timeout)
    r.raise_for_status()
    plans = sonarr_sync.broadcast_plans(config)
    dated = sonarr_sync.broadcast_dated(plans)  # dated by its own schedule: Sonarr's date set aside
    return [ep for ep in r.json() if ep["id"] not in dated] + sonarr_sync.broadcast_episodes(config, start, end, plans)


def due_releases(now: datetime, inst: dict | None = None) -> list[int]:
    """Episodes whose release time has just come and which Sonarr still lacks; in another Sonarr (inst), those of the
    series it has, with its ids: its copy comes at the release time too, not at the next sync (#10, by mj23au)."""
    if sonarr_sync.unset_ladder(inst):
        return []  # no ladder chosen for it: nothing downloads for it
    with sonarr_sync.on_instance(inst):
        return due_in(now, inst)


def due_in(now: datetime, inst: dict | None) -> list[int]:
    config = read_config()
    timed = [s for s in config["series"].values() if sonarr_sync.release_time(s)]
    if not timed:
        return []  # no series has a release time: no need to ask Sonarr every 30 s
    due = []
    for ep in calendar_episodes(config, now - timedelta(days=2), now + timedelta(days=1), RELEASE_CHECK_TIMEOUT):
        show = config["series"].get(ep["series"]["tvdbId"])
        if show and inst and sonarr_sync.off_in(inst, show):
            continue  # that library switched off for the series
        slot = show and show.get("service") and sonarr_sync.release_time(show) and sonarr_sync.release_slot(show, ep)  # no time: no burst
        burst_for = timedelta(minutes=float(sonarr_sync.SETTINGS["burst_minutes"]))
        if slot and slot <= now < slot + burst_for and not ep["hasFile"] and not sonarr_sync.episode_folder(ep).exists():
            due.append(ep["id"])
    return due


def burst_failed(episode_id: int, instance: str = "") -> bool:
    """A try of this release burst failed for good (refused, an error: not "not out yet"). The burst is there to
    catch the episode the minute it is out; trying again every 30 s would only fail the same way. The sync
    tries it again later."""
    if not sonarr_sync.RUNS_DIR.exists():
        return False
    since = (datetime.now(timezone.utc) - timedelta(minutes=float(sonarr_sync.SETTINGS["burst_minutes"]))).isoformat()
    card = next((c for c in cards_on_disk() if c.get("episodeId") == episode_id and c.get("instance", "") == instance), None)  # its latest try
    return bool(card and card.get("kind") == "burst" and card.get("outcome") == "failed" and (card.get("ended") or "") >= since)


PRECHECK_AHEAD = timedelta(hours=3)
PRECHECKED_FILE = sonarr_sync.DATA / "prechecked.json"  # episode id -> when it was checked ahead of its release


def precheck(now: datetime) -> list[str]:
    """A few hours before an episode's first try (its release time, else the sync after it airs), its series is
    listed on its service, nothing downloaded: a login refused, no CDM, a series the service no longer lists
    are told then, while there is time to fix them, once per episode. The titles of what was told."""
    config = read_config()
    if not (config["notifications"].get("events") or {}).get("precheck", True):
        return []
    series = config["series"]
    if not any(s.get("service") and s.get("title") for s in series.values()):
        return []
    done = {k: v for k, v in read_json(PRECHECKED_FILE, {}).items() if now - datetime.fromisoformat(v) < timedelta(days=14)}
    coming: dict[tuple[int, int], list[dict]] = {}  # per series and season: a season on a page of its own is checked there
    for ep in calendar_episodes(config, now - timedelta(days=1), now + PRECHECK_AHEAD):
        show = series.get(ep["series"]["tvdbId"])
        if not show or not show.get("service") or not show.get("title") or ep.get("hasFile") or str(ep["id"]) in done:
            continue
        at = first_try(show, ep, sonarr_sync.parse_time(ep["airDateUtc"]) if ep.get("airDateUtc") else None, now)
        if at and datetime.fromisoformat(at) <= now + PRECHECK_AHEAD:
            coming.setdefault((ep["series"]["tvdbId"], ep["seasonNumber"]), []).append(ep | {"first_try": at})
    told = []
    try:
        for (tvdb, season), eps in coming.items():
            show = sonarr_sync.season_page(series[tvdb], season)
            problem = "" if sonarr_sync.stacked(show, config)[0].get("--cdm") else sonarr_sync.no_cdm(show["service"])  # its own device
            if not problem:
                try:
                    premiere = any(e["episodeNumber"] == 1 for e in eps)  # nothing out yet: an empty list is normal
                    if not any(t.get("type") == "episode" for t in list_titles(show)) and not premiere:
                        problem = f"{show['service']} lists no episodes for this series: is its URL still right?"
                except UnshackleError as e:
                    problem = str(e)
            for ep in eps:
                done[str(ep["id"])] = now.isoformat()
            if problem:
                ep = min(eps, key=lambda e: e["first_try"])
                label = f"{ep['series']['title']} S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
                when = datetime.fromisoformat(ep["first_try"]).astimezone(sonarr_sync.LOCAL).strftime("%H:%M")
                title = f"Not ready for its release: {label}"
                sonarr_sync.notify(config["notifications"], "error", title, f"{problem[:1200]}\nIt is first tried at {when}: fix it before then.")
                told.append(title)
    finally:  # kept even when one check failed: what was told is not told again
        write_atomic(PRECHECKED_FILE, json.dumps(done))
    return told


async def watch_prechecks():
    """Every 10 minutes, the series whose new episode comes out within 3 hours: see precheck."""
    while True:
        try:
            if read_config()["auth"] and sonarr_sync.SONARR:
                await asyncio.to_thread(precheck, datetime.now(timezone.utc))
        except Exception as e:  # Sonarr down for a moment: next round
            print(f"Check before release: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(600)


UPGRADE_EVERY = timedelta(hours=20)  # about once a day, whatever the hour the loop started


def check_upgrades(now: datetime) -> list[str]:
    """Each episode waiting for its preferred audio, once a day: listed on its service, nothing downloaded. There now,
    it is got again in place of Sonarr's file; past upgrade_days, the file it has stays, told once. The ones got again."""
    config = read_config()
    days = timedelta(days=float(sonarr_sync.SETTINGS.get("upgrade_days") or 30))
    started, dropped, checked = [], [], []
    authentication_observations: list[tuple[str, str, str, str]] = []
    try:
        for key, w in read_json(sonarr_sync.UPGRADES_FILE, {}).items():
            if w.get("asked"):
                continue  # waiting for the person: add the audio to a file from another source, or not (see add_track)
            show = config["series"].get(int(w["tvdb"])) or {}
            season = w.get("season")
            if type(season) is not int:
                match = re.search(r"\bS(\d+)E\d+\b", str(w.get("label") or ""))
                season = int(match.group(1)) if match else 0
            if season:
                show = sonarr_sync.season_page(show, season)
            if show.get("service") != w["service"] or not show.get("title"):
                dropped.append(key)  # another service, or none now: what was waited for there means nothing
                continue
            if now - datetime.fromisoformat(w["since"]) > days:
                dropped.append(key)
                sonarr_sync.notify(config["notifications"], "warning", f"Kept without {w['want']} audio: {w['label']}",
                                   f"Still no {w['want']} audio on {w['service']} after {days.days} days: the episode keeps the audio it has.")
                continue
            if w.get("checked") and now - datetime.fromisoformat(w["checked"]) < UPGRADE_EVERY:
                continue
            checked.append(key)
            backend = sonarr_sync.backend_for(show["service"], config)
            try:
                request = sonarr_sync.download_request(
                    show,
                    config,
                    w["serviceEpisode"],
                    sonarr_sync.DOWNLOADS / f"upgrade-{key}",
                    backend,
                )
            except ValueError:  # no CDM for it now: tried again tomorrow
                continue
            try:
                tracks = sonarr_sync.tracks_on_service(show, config, request, backend)
            except UnshackleError as error:
                if getattr(error, "error_code", "") != "AUTH_FAILED":
                    raise
                authentication_observations.append(
                    (
                        show["service"],
                        backend.name,
                        "needs_user_action",
                        datetime.now(timezone.utc).isoformat(),
                    )
                )
                continue
            if tracks is not None:
                authentication_observations.append(
                    (
                        show["service"],
                        backend.name,
                        "validated",
                        datetime.now(timezone.utc).isoformat(),
                    )
                )
            if tracks and sonarr_sync.speaks(tracks["audio"], [w["want"]]):
                # its audio only, added to the file, when chosen and possible; else the whole episode again
                if sonarr_sync.SETTINGS.get("upgrade_mode") == "add_track":
                    threading.Thread(target=add_or_download, args=(int(key), w["want"]), daemon=True).start()
                else:
                    if isinstance(run_sync([int(key)], replace=True, kind="upgrade"), jobs.Refused):
                        continue
                started.append(w["label"])
    finally:
        try:
            sonarr_sync.record_authentication_observations(authentication_observations)
        except OSError as error:
            print(f"Could not persist authentication observations: {no_credentials(error)}", flush=True)
        # kept even when one check failed: what was told is not told again, and the ones before it are not asked again
        with sonarr_sync.upgrades_lock:  # read again: a download may have added or taken one meanwhile
            watched = read_json(sonarr_sync.UPGRADES_FILE, {})
            for key in dropped:
                watched.pop(key, None)
            for key in checked:
                if key in watched:
                    watched[key]["checked"] = now.isoformat()
            write_atomic(sonarr_sync.UPGRADES_FILE, json.dumps(watched))
    return started


def normalize_audio_outcome(outcome: sonarr_sync.AudioAddOutcome | bool, episode_id: int) -> sonarr_sync.AudioAddOutcome:
    if outcome is False:
        return "fallback"
    if outcome is True:
        watched = read_json(sonarr_sync.UPGRADES_FILE, {})
        return "asked" if audio_confirmation_pending(watched, episode_id) else "added"
    return outcome


def try_add_audio(episode_id: int, want: str, anyway: bool = False) -> sonarr_sync.AudioAddOutcome:
    try:
        if sonarr_sync.add_track is not sonarr_sync._durable_add_track:
            return normalize_audio_outcome(sonarr_sync.add_track(episode_id, want, anyway), episode_id)
        return sonarr_sync.add_track_outcome(episode_id, want, anyway)
    except jobs.JobStoreError:
        raise
    except Exception as e:
        print(f"Add the audio: {type(e).__name__}: {e}", flush=True)
        return "fallback"


def add_or_download(episode_id: int, want: str, anyway: bool = False) -> None:
    outcome = normalize_audio_outcome(try_add_audio(episode_id, want, anyway), episode_id)
    if outcome not in ("added", "asked"):
        run_sync([episode_id], replace=True, kind="upgrade")


class AudioPass:
    def __init__(self, work: Callable[[], None]) -> None:
        self.pending: collections.deque[tuple[int, str, bool]] = collections.deque()
        self.whole: dict[int, str] = {}
        self.marker: dict = {"episodes": [], "stubs": {}, "closed": True}
        self.thread = threading.Thread(target=work, daemon=True)


audio_passes: dict[str, AudioPass] = {}


def audio_confirmation_pending(watched: dict, episode_id: int) -> bool:
    return bool((watched.get(str(episode_id)) or {}).get("asked"))


def waiting_audio_child(records: tuple[jobs.DownstreamJob, ...], episode_id: int) -> tuple[jobs.DownstreamJob, jobs.JobChild] | None:
    item_id = jobs.episode_item(None, episode_id).id
    return next(((job, child) for job in records if job.state in jobs.ACTIVE_JOB_STATES
                 and job.request.effective_options.get("kind") == "audio_add"
                 for child in job.children if child.request.id == item_id and child.state == "waiting"), None)


def durable_audio_question(owner: jobs.DownstreamJob, child: jobs.JobChild, watched: dict, episode_id: int) -> bool:
    options = owner.request.options_for_item(child.request.id)
    return (options.get("kind") == "audio_add" and options.get("anyway") is not True
            and (options.get("asked") is True or audio_confirmation_pending(watched, episode_id)))


def dismiss_audio_question(watched: dict, episode_id: int) -> None:
    if watched.get(str(episode_id), {}).pop("asked", None) is not None:
        write_atomic(sonarr_sync.UPGRADES_FILE, json.dumps(watched))
    sonarr_sync.close_question(f"audio:{episode_id}")


def add_audio_soon(episode_ids: list[int], lang: str, *, batch: str, anyway: bool = False) -> threading.Thread:
    with sonarr_sync.jobs_lock:
        return start_audio_pass(episode_ids, lang, batch=batch, anyway=anyway)


def start_audio_pass(episode_ids: list[int], lang: str, *, batch: str, anyway: bool) -> threading.Thread:
    """Start or extend a batch's audio pass with jobs_lock held."""
    if existing := audio_passes.get(batch):
        existing.pending.extend((episode_id, lang, anyway) for episode_id in episode_ids)
        return existing.thread

    store = sonarr_sync.job_store()

    def release(*, handoff: bool = False) -> bool:
        del audio_passes[batch]
        others = [job for job in sonarr_sync.batch_jobs.pop(batch, []) if job is not audio.marker]
        if others:
            sonarr_sync.batch_jobs[batch] = others
        with sonarr_sync.capacity_lock:
            if others:
                sonarr_sync.running_jobs[batch] = others[-1]
            else:
                sonarr_sync.running_jobs.pop(batch, None)
                if handoff:
                    sonarr_sync.reserved_starts.add(batch)
        if not others and batch in sonarr_sync.job_order:
            sonarr_sync.release_job(batch, keep_place=True)
        return handoff and not others

    def wait_for_pending_episode(episode_id: int) -> bool:
        def pending() -> bool:
            return sonarr_sync.durable_work_pending(batch, episode_id, None)

        def paused() -> bool:
            return batch in sonarr_sync.paused_jobs or sonarr_sync.pause_all_active

        while True:
            with sonarr_sync.slots:
                sonarr_sync.slots.wait_for(lambda: not paused() or not pending())
            with sonarr_sync.jobs_lock:
                if not pending():
                    return False
                if not paused():
                    return True

    def work() -> None:
        failures: dict[int, str] = {}
        fallback_groups: dict[str, list[int]] = {}
        reserved = False
        try:
            while True:
                with sonarr_sync.jobs_lock:
                    if not audio.pending:
                        staged = store.stage_audio_fallback(batch, failures) if failures else []
                        fallback = {episode_id: failures[episode_id] for episode_id in staged}
                        fallback.update(audio.whole)
                        for episode_id, language in fallback.items():
                            fallback_groups.setdefault(language, []).append(episode_id)
                        reserved = release(handoff=bool(fallback_groups))
                        break
                    episode_id, language, force_add = audio.pending.popleft()
                if not wait_for_pending_episode(episode_id):
                    continue
                sonarr_sync.current.audio_batch = batch
                try:
                    outcome = try_add_audio(episode_id, language, force_add)
                finally:
                    del sonarr_sync.current.audio_batch
                pause_retained = False
                with sonarr_sync.upgrades_lock, sonarr_sync.jobs_lock:
                    item_id = jobs.episode_item(None, episode_id).id
                    outcome = normalize_audio_outcome(outcome, episode_id)
                    record = store.get_job(batch)
                    item = next((child for child in record.children if child.request.id == item_id), None) if record else None
                    if item and item.state in jobs.ACTIVE_CHILD_STATES and (item.attempt_job_id or item.submission):
                        audio.pending.appendleft((episode_id, language, force_add))
                        pause_retained = True
                    elif not force_add:
                        options = record.request.options_for_item(item_id) if record else {}
                        if (options.get("asked") is True or options.get("kind") != "audio_add"
                                or options.get("anyway") is True):
                            continue
                        if outcome == "asked":
                            store.stage_audio_question(batch, episode_id, language)
                            continue
                    if not pause_retained:
                        if outcome == "added":
                            if item and item.state in jobs.ACTIVE_CHILD_STATES:
                                store.complete_child(batch, item_id)
                        elif outcome == "fallback":
                            failures[episode_id] = language
                if pause_retained:
                    sonarr_sync.pause_job(batch, True)
        except jobs.JobStoreError as error:
            print(f"Could not update the audio job: {no_credentials(error)}", flush=True)
        finally:
            with sonarr_sync.jobs_lock:
                if audio_passes.get(batch) is audio:
                    release()
        previous = None
        for language, ids in fallback_groups.items():
            previous = launch_audio_fallback(batch, ids, audio=language, reserved=reserved, after=previous)
            reserved = False

    audio = AudioPass(work)
    audio.pending.extend((episode_id, lang, anyway) for episode_id in episode_ids)
    with sonarr_sync.capacity_lock:
        sonarr_sync.reserved_starts.discard(batch)
        sonarr_sync.running_jobs.setdefault(batch, audio.marker)
        sonarr_sync.batch_jobs.setdefault(batch, []).append(audio.marker)
        audio_passes[batch] = audio
    try:
        audio.thread.start()
    except RuntimeError:
        release()
        raise
    return audio.thread


def launch_audio_fallback(batch: str, episode_ids: list[int], *, audio: str, reserved: bool,
                          after: threading.Thread | None = None) -> threading.Thread | None:
    worker = None
    try:
        worker = run_sync(episode_ids, replace=True, kind="upgrade", audio=audio, batch=batch,
                          reserved_start=batch if reserved else None, after=after)
        if isinstance(worker, jobs.Refused):
            raise admission_refusal(worker)
        return worker
    finally:
        if reserved and not isinstance(worker, threading.Thread):
            sonarr_sync.release_reserved_start(batch)


async def confirm_audio(request):
    """The bell's answer for a file from another source: add the audio to it anyway, or download the whole episode."""
    episode_id = int(request.match_info["episode_id"])
    choice = (await json_object(request)).get("choice")
    if choice not in ("add", "whole"):
        raise web.HTTPBadRequest(text="Choose to add the audio or to download the whole episode")

    def answer():
        store = sonarr_sync.job_store()
        reserved = False
        batch = None
        want = ""
        try:
            with sonarr_sync.upgrades_lock:
                with sonarr_sync.jobs_lock:
                    waiting = waiting_audio_child(store.load(), episode_id)
                    watched = read_json(sonarr_sync.UPGRADES_FILE, {})
                    if waiting is not None:
                        owner, child = waiting
                        if not durable_audio_question(owner, child, watched, episode_id):
                            sonarr_sync.close_question(f"audio:{episode_id}")
                            raise web.HTTPNotFound(text="That episode no longer waits for an answer")
                        options = owner.request.options_for_item(child.request.id)
                        want = options.get("audio") or owner.request.effective_options.get("audio")
                        if not isinstance(want, str) or not (want := want.strip()):
                            raise web.HTTPConflict(text="That episode no longer waits for an answer")
                        batch = owner.id
                        if batch not in sonarr_sync.running_jobs:
                            if not sonarr_sync.reserve_start(batch, ASKED_AT_ONCE):
                                raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
                            reserved = True
                        staged = (store.stage_audio_fallback(batch, [episode_id]) if choice == "whole"
                                  else store.stage_confirmed_audio(batch, episode_id, want))
                        if not staged:
                            raise web.HTTPConflict(text="That episode no longer waits for an answer")
                        dismiss_audio_question(watched, episode_id)
                        if choice == "add":
                            start_audio_pass([episode_id], want, batch=batch, anyway=True)
                            reserved = False
                            return
                        if audio := audio_passes.get(batch):
                            audio.whole[episode_id] = want
                            return
                if batch is None:
                    if not audio_confirmation_pending(watched, episode_id):
                        sonarr_sync.close_question(f"audio:{episode_id}")
                        raise web.HTTPNotFound(text="That episode no longer waits for an answer")
                    want = watched[str(episode_id)]["want"]
                    if choice == "whole":
                        result = run_sync([episode_id], replace=True, kind="upgrade", audio=want)
                        if isinstance(result, jobs.Refused):
                            raise admission_refusal(result)
                    dismiss_audio_question(watched, episode_id)
            if batch is not None:
                launch_audio_fallback(batch, [episode_id], audio=want, reserved=reserved)
                reserved = False
            elif choice == "add":
                threading.Thread(target=add_or_download, args=(episode_id, want, True), daemon=True).start()
        except jobs.JobStoreError:
            raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
        finally:
            if reserved and batch is not None:
                sonarr_sync.release_reserved_start(batch)

    await asyncio.to_thread(answer)
    return web.json_response({"ok": True})


async def watch_upgrades():
    """Every hour, the episodes waiting for their preferred audio: see check_upgrades."""
    while True:
        try:
            if read_config()["auth"] and sonarr_sync.SONARR and sonarr_sync.UPGRADES_FILE.exists():
                await asyncio.to_thread(check_upgrades, datetime.now(timezone.utc))
        except Exception as e:
            print(f"Language upgrades: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(3600)


async def watch_releases():
    """At a series' release time, try its new episode every 30 s for 10 min."""
    while True:
        try:
            if not sonarr_sync.SONARR:
                await asyncio.sleep(30)
                continue  # set up first
            now = datetime.now(timezone.utc)
            for inst in [None, *sonarr_sync.SONARRS.values()]:  # the main Sonarr first, then each other one (#10)
                name = (inst or {}).get("name", "")
                if inst and health.get("sonarrs", {}).get(name, {}).get("ok") is False:
                    continue  # down: the next sync gets its copy
                try:
                    due = await asyncio.to_thread(due_releases, now, inst)
                except requests.RequestException as e:  # one Sonarr down for a moment: the others go on
                    print(f"Release watch{f' ({name})' if name else ''}: {no_credentials(e)}", flush=True)
                    continue
                for episode_id in due:
                    if (held := sonarr_sync.held_bursts.get((name, episode_id))) and \
                            time.time() - held < float(sonarr_sync.SETTINGS["burst_minutes"]) * 60:
                        continue  # held for its episode order: no new try every 30 s, the sync tries again later
                    run = burst_runs.get((name, episode_id))
                    if (run is None or not run.is_alive()) and not await asyncio.to_thread(burst_failed, episode_id, name):  # the previous try is over
                        if sonarr_sync.SETTINGS.get("download_window_bursts") and not sonarr_sync.in_download_window():
                            continue  # chosen in Automation: the release-time tries keep to the window too
                        thread = run_sync([episode_id], kind="burst", sonarr=name)
                        if isinstance(thread, threading.Thread):
                            burst_runs[(name, episode_id)] = thread
        except Exception as e:  # Sonarr down for a moment: try again next round
            print(f"Release watch: {e}", flush=True)
        await asyncio.sleep(float(sonarr_sync.SETTINGS["burst_every_seconds"]))


# ---- Health: Unshackle and Sonarr, checked in the background for the header's lights ----

HEALTH_EVERY = 120  # seconds
health: dict = {"unshackle": {"ok": None}, "sonarr": {"ok": None}}
failures_in_a_row = {"unshackle": 0, "sonarr": 0}


def unshackle_health(full: bool = False, jobs: bool = False) -> dict:
    """Whether Unshackle answers, and what the page shows about it. `full` adds tools;
    `full` or `jobs` adds the queue without rerunning tool diagnostics."""
    local = UNSHACKLE.mode == "local"
    state = {"mode": UNSHACKLE.mode, "ok": False,
             "address": sonarr_sync.SETTINGS.get("unshackle_command") or "unshackle" if local else sonarr_sync.SETTINGS.get("unshackle_url")}
    try:
        h = UNSHACKLE.health()
        update = h.get("update_check") or {}
        state.update(ok=True, version=h.get("version"), latest=update.get("latest_version") if update.get("update_available") else None,
                     services=service_count(UNSHACKLE.services()))
        if local and UNSHACKLE.local.started:
            state["since"] = UNSHACKLE.local.started.isoformat()
        if UNSHACKLE.proxy_refused:  # Unshackle 6 refused its proxies to DownStream's key: Settings offers to allow it
            state["proxy_refused"] = UNSHACKLE.proxy_refused
        if full or jobs:
            current_jobs = UNSHACKLE.jobs()
            state["queue"] = {s: sum(j["status"] == s for j in current_jobs) for s in ("downloading", "queued")}
            state["jobs"] = [{"id": j["job_id"], "service": j.get("service"), "title": j.get("current_title") or j.get("title") or j.get("title_id"),
                              "status": j["status"], "progress": round(float(j.get("progress") or 0))}
                             for j in current_jobs if j["status"] in ("queued", "downloading")]
        if full:
            key = dashboard_key()
            status = UNSHACKLE.dashboard(key) or {}
            state["errors"] = {svc: sum(codes.values()) for svc, codes in (status.get("errors") or {}).items() if isinstance(codes, dict)}
            state["sessions"] = [{k: x.get(k) for k in ("owner", "service", "title", "title_id")}
                                 for x in ((UNSHACKLE.dashboard(key, "sessions") or {}).get("sessions") or [])] if status else []
            state["caps"] = unshackle_caps(h, bool(status), bool(key))
            state["tools"] = UNSHACKLE.tools() + [
                {"name": f"{name} (for DownStream)", "installed": bool(shutil.which(name)), "required": True}
                for name in ("mkvmerge", "mkvpropedit")]
    except UnshackleError as e:
        state["error"] = no_credentials(e)
    return state


def sonarr_health() -> dict:
    if not sonarr_sync.SONARR:
        return {"ok": False, "error": "Sonarr is not set up"}
    try:
        return {"ok": True, "version": sonarr_get_version()}
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "error": sonarr_unreachable(e)}


def sonarr_get_version() -> str:
    return sonarr_status(sonarr_sync.SONARR, sonarr_sync.HEADERS["X-Api-Key"])


def server_health(backend) -> dict:
    """Whether another unshackle serve answers: its version and how many services it has, or why not."""
    try:
        return {"ok": True, "version": backend.health().get("version"), "services": service_count(backend.services())}
    except UnshackleError as e:
        return {"ok": False, "error": no_credentials(e)}


def other_sonarr_health(inst: dict) -> dict:
    """Whether another Sonarr answers: its version, or why not."""
    try:
        return {"ok": True, "version": sonarr_status(inst["url"], inst["api_key"])}
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "error": f"Sonarr {inst['name']} is unreachable: {no_credentials(e)}"}


def check_health() -> None:
    """Refresh every state (Unshackle, Sonarr, the other Unshackle servers); notify once when one goes down (two
    checks in a row, not a blip) and once when it comes back."""
    settings = read_config()["notifications"]
    servers = [(f"server:{name}", server_health(b), f"Unshackle {name}") for name, b in list(sonarr_sync.BACKENDS.items())]
    health["servers"] = {name.split(":", 1)[1]: {**state, "checked": datetime.now(timezone.utc).isoformat()} for name, state, _ in servers}
    sonarrs = [(f"sonarr:{name}", other_sonarr_health(i), f"Sonarr {name}") for name, i in list(sonarr_sync.SONARRS.items())]
    health["sonarrs"] = {name.split(":", 1)[1]: {**state, "checked": datetime.now(timezone.utc).isoformat()} for name, state, _ in sonarrs}
    servers += sonarrs
    for name, state, label in [("unshackle", unshackle_health(), "Unshackle"), ("sonarr", sonarr_health(), "Sonarr"), *servers]:
        was_down = failures_in_a_row.get(name, 0) >= 2
        failures_in_a_row[name] = 0 if state["ok"] else failures_in_a_row.get(name, 0) + 1
        state["checked"] = datetime.now(timezone.utc).isoformat()
        if ":" not in name:
            health[name] = state
        if not (settings.get("events") or {}).get("down", True):
            continue
        if failures_in_a_row[name] == 2:
            sonarr_sync.notify(settings, "error", f"{label} is unreachable", f"{state.get('error')}\nDownloads wait until it is back.")
        elif was_down and state["ok"]:
            sonarr_sync.notify(settings, "success", f"{label} is back", "Downloads carry on.")


async def health_check(request):
    """For Docker's HEALTHCHECK, Uptime Kuma and the like, no login: DownStream answers, and whether Sonarr and
    Unshackle did at the last check (every few minutes, not asked again here). 200 while DownStream runs; with
    ?strict=1, 503 when Sonarr or Unshackle is down. Only yes or no: no address, no error text."""
    parts = {name: health[name].get("ok") for name in ("sonarr", "unshackle")}
    down = any(ok is False for ok in parts.values())
    return web.json_response({"ok": not down, "unshacklarr": True, **parts},
                             status=503 if down and request.query.get("strict") else 200)


async def watch_health():
    while True:
        try:
            if read_config()["auth"]:  # nothing to watch before the setup is done
                await asyncio.to_thread(check_health)
        except Exception as e:
            print(f"Health check: {e}", flush=True)
        await asyncio.sleep(HEALTH_EVERY)


# ---- Updates: a newer release of DownStream, said in the page's header ----

# The site's own page, not GitHub's API: the API allows 60 anonymous calls an hour per address, which a
# home connection shares with every other program; this page redirects to the latest release's tag.
RELEASES = "https://github.com/OwnzZzZ/Unshacklarr/releases/latest"
UPDATE_FILE = sonarr_sync.DATA / "update.json"  # the last answer: {"checked", "version", "url"}
# one small request to github.com an hour: a release shows within the hour (GitHub may still give the one
# before it for a few minutes after a release, which the next check puts right)
UPDATE_EVERY, UPDATE_RETRY = 3600, 15 * 60
UPDATE_HEADERS = {"User-Agent": f"DownStream/{__version__}"}


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def check_update() -> None:
    """The latest release published on GitHub (no draft, no pre-release), kept on disk."""
    r = requests.get(RELEASES, timeout=15, headers=UPDATE_HEADERS, allow_redirects=False)
    tag = re.search(r"/releases/tag/v?([^/?#]+)$", r.headers.get("Location", "")) if r.status_code in (301, 302) else None
    if not tag:  # no release yet (it redirects to the list), or an answer that is not GitHub's
        raise ValueError(f"no release in GitHub's answer ({r.status_code})")
    write_atomic(UPDATE_FILE, json.dumps({"checked": datetime.now(timezone.utc).isoformat(), "version": tag[1], "url": r.headers["Location"]}))


def update_info() -> dict | None:
    """A release newer than this one, for the header; None when this is the latest or none is known."""
    last = read_json(UPDATE_FILE, {})
    newer = last.get("version") and version_key(last["version"]) > version_key(__version__)
    return {"version": last["version"], "url": last.get("url")} if newer else None


async def watch_updates():
    """At start, then every hour; 15 min later when GitHub did not answer (its last answer stands)."""
    while True:
        try:
            await asyncio.to_thread(check_update)
            wait = UPDATE_EVERY
        except Exception as e:
            print(f"Update check: {no_credentials(e)}", flush=True)
            wait = UPDATE_RETRY
        await asyncio.sleep(wait)


ALERTS_FILE = sonarr_sync.DATA / "alerts.json"  # what was told already: {key: state}, told again only when it changes
CDM_TEST_EVERY = timedelta(days=1)


def check_alerts(now: datetime | None = None) -> None:
    """Cookies about to expire or expired, and CDM devices in use that fail their test (tested once a day):
    each told once, told again only if it changes."""
    now = now or datetime.now(timezone.utc)
    settings = read_config()["notifications"]
    events = settings.get("events") or {}
    told, problems = read_json(ALERTS_FILE, {}), {}
    unknown = []  # what could not be checked now: what was told of it stands, never told twice
    if events.get("disk", True) and (full := sonarr_sync.free_space_problem()):
        problems["disk"] = ("error", "The downloads folder is almost full", f"{full}. Make room, or lower the room kept free in Settings › Connections › Unshackle, Folders.")
    if events.get("disk", True) and sonarr_sync.SONARR:  # Sonarr's library folders too: where the files end up
        keep = float(sonarr_sync.SETTINGS.get("min_free_gb") or 0)
        full_roots = [str(r["path"]).rstrip("/") for r in sonarr_sync.root_folders() if keep and r.get("freeSpace") is not None and r["freeSpace"] / 1e9 < keep]
        if full_roots:
            problems["library"] = ("error", "A library folder is almost full",
                                   f"Less than {keep:g} GB free in {', '.join(full_roots)}: nothing is downloaded for its series. Make room, "
                                   "or lower the room kept free in Settings › Connections › Unshackle, Folders.")
    if events.get("precheck", True) and (services := remote_unsupported(read_config())):
        problems["remote"] = ("error", "--remote is not supported", f"Series of {', '.join(services)} use it: their downloads will fail. "
                                                                   "Update Unshackle to a version after 6.0.0.")
    if events.get("cookies", True):
        try:
            state = cookie_state()
        except (UnshackleError, cdm.CdmError, OSError, yaml.YAMLError):  # a broken unshackle.yaml too: the disk alerts still go
            state, unknown = None, unknown + ["cookies:"]
        for service in (state or {}).get("used", []):
            for f in state["files"].get(service, []):
                name = f"{service} {f['profile']}".strip()
                left = (f["expires"] - now.timestamp()) / 86400 if f.get("expires") else None
                if f.get("expired"):
                    problems[f"cookies:{name}"] = ("error", f"{name} cookies have expired", "Its downloads will fail: replace them in Settings › Services & Devices › Services.", service)
                elif left is not None and 0 <= left < 7:
                    days = max(1, math.floor(left + 0.5))  # as cookieStatus (cookies-cdm.js) counts them: Math.round, a half up
                    problems[f"cookies:{name}"] = ("warning", f"{name} cookies expire in {days} days" if days > 1 else f"{name} cookies expire in 1 day",
                                                    "Replace them before they expire, in Settings › Services & Devices › Services.", service)
    if events.get("cdm", True):
        try:
            state = cdm_state()
        except (UnshackleError, cdm.CdmError, OSError, yaml.YAMLError):
            state, unknown = None, unknown + ["cdm:"]
        for d in (state or {}).get("devices", []):
            if not d.get("used_by") or d.get("folder") or (d.get("info") or {}).get("unreadable"):
                continue
            test = d.get("test")
            if not test or now - datetime.fromisoformat(test["at"]) > CDM_TEST_EVERY:
                before_secrets = _current_cdm_secrets()
                try:
                    result = UNSHACKLE.call("POST", "/api/cdm/devices/test", json={"kind": d["kind"].lower(), "name": d["name"]})
                except UnshackleError:
                    unknown.append(f"cdm:{d['kind']}:{d['name']}")
                    continue  # Unshackle down: told apart
                test = {k: result.get(k) for k in ("ok", "revoked", "error", "keys")} | {"at": now.isoformat()}
                if test["error"]:
                    test["error"] = cdm.mask_diagnostic(str(test["error"]), before_secrets | _current_cdm_secrets())
                note_cdm_test(f"{d['kind']}:{d['name']}", test)
            if not test.get("ok"):
                word = "was revoked" if test.get("revoked") else "failed its test"
                problems[f"cdm:{d['kind']}:{d['name']}"] = ("error", f"CDM {d['name']} {word}",
                                                             f"{test.get('error') or 'No license'}. Used by {', '.join(d['used_by'])}: see Settings › Services & Devices › Devices (CDM).")
    for key, (level, title, message, *service) in problems.items():  # a cookie file's: the service it signs in to
        if told.get(key) != title:
            sonarr_sync.notify(settings, level, title, message, key=key, service=service[0] if service else None)
    kept = {key: title for key, title in told.items() if key.startswith(tuple(unknown))} if unknown else {}
    write_atomic(ALERTS_FILE, json.dumps(kept | {key: p[1] for key, p in problems.items()}))


async def watch_alerts():
    """Every minute, what the quiet hours kept; every hour, cookies and CDM devices."""
    last = None
    while True:
        try:
            if read_config()["auth"] and sonarr_sync.SONARR:
                await asyncio.to_thread(sonarr_sync.send_held, read_config()["notifications"])
                if not last or datetime.now(timezone.utc) - last > timedelta(hours=1):
                    last = datetime.now(timezone.utc)
                    await asyncio.to_thread(check_alerts)
        except Exception as e:
            print(f"Alerts: {e}", flush=True)
        await asyncio.sleep(60)


async def status(request):
    """The header's lights; ?full=1 checks Unshackle afresh, tools and queue included."""
    full = request.query.get("full")
    if full:
        health["unshackle"] = {**await asyncio.to_thread(unshackle_health, True), "checked": datetime.now(timezone.utc).isoformat()}
    result = dict(health)
    if request.query.get("auth") and not full:
        result["unshackle"] = await asyncio.to_thread(unshackle_health, jobs=True)
    if full or request.query.get("auth"):
        try:
            main_services = await asyncio.to_thread(sonarr_sync.all_services)
        except UnshackleError:
            main_services = []
        services = await asyncio.to_thread(authentication_services, main_services)
        cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
        result["authentication"] = authentication_status(cards, services, main_services)
        result["authentication_methods"] = authentication_methods(services)
        result["authentication_setups"] = await asyncio.to_thread(sonarr_sync.authentication_setups)
    return web.json_response(result)


async def start_authentication_setup(request):
    body = await json_object(request)
    backend = str(body.get("backend") or "")
    try:
        result = await asyncio.to_thread(
            sonarr_sync.start_authentication_setup, request.match_info["service"], backend
        )
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=f"Could not start sign-in: {no_credentials(e)}. Check that Unshackle is running, then try again.") from None
    return web.json_response(result)


async def answer_authentication_setup(request):
    body = await json_object(request)
    backend = str(body.get("backend") or "")
    response = body.get("response")
    try:
        result = await asyncio.to_thread(
            sonarr_sync.answer_authentication_setup,
            request.match_info["service"],
            response,
            backend,
        )
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=f"Unshackle did not accept the response: {no_credentials(e)}. Check that Unshackle is running, then try again.") from None
    return web.json_response(result)


async def cancel_authentication_setup(request):
    body = await json_object(request)
    backend = str(body.get("backend") or "")
    try:
        result = await asyncio.to_thread(
            sonarr_sync.cancel_authentication_setup, request.match_info["service"], backend
        )
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=f"Could not cancel sign-in: {no_credentials(e)}. Check that Unshackle is running, then try again.") from None
    return web.json_response(result)


def unshackle_caps(health: dict, dashboard: bool, keyed: bool) -> list[dict]:
    """What this Unshackle lets DownStream do, asked to it: each with what is missing when it cannot."""
    after = "Needs Unshackle after 6.0.0"
    try:
        remote = isinstance(UNSHACKLE.config().get("remote_services"), list)
    except UnshackleError:
        remote = False
    try:
        UNSHACKLE.remote_logins()
        logins = True
    except UnshackleError:
        logins = False
    major = re.match(r"(\d+)", str(health.get("version") or ""))
    return [{"name": "Download questions", "ok": bool(major and int(major[1]) >= 6), "why": "Needs Unshackle 6"},
            {"name": "--remote", "ok": remote, "why": after},
            {"name": "Remote logins", "ok": logins, "why": after},
            {"name": "Dashboard", "ok": dashboard, "why": "Wrong serve: dashboard: key:" if keyed else "Needs serve: dashboard: key:"}]


def remote_unsupported(config: dict) -> list[str]:
    """The services whose series are set to --remote while this Unshackle cannot run it (6.0.0)."""
    shows = [s for s in config["series"].values() if s.get("service") and sonarr_sync.stacked(s, config)[0].get("--remote")]
    if not shows:
        return []
    try:
        if isinstance(UNSHACKLE.config().get("remote_services"), list):
            return []
    except UnshackleError:
        return []  # down: told apart
    return sorted({str(s["service"]) for s in shows})


def dashboard_key() -> str:
    """serve.dashboard.key of the unshackle.yaml DownStream sees: its errors and its drain before a restart; "" without."""
    try:
        dashboard = (cdm.read(cdm_paths()[0]).get("serve") or {}).get("dashboard")
    except (UnshackleError, cdm.CdmError, OSError, yaml.YAMLError, AttributeError):
        return ""
    return str(dashboard.get("key") or "") if isinstance(dashboard, dict) else ""


async def restart_unshackle(_):
    try:
        await asyncio.to_thread(UNSHACKLE.restart, await asyncio.to_thread(dashboard_key))
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    health["unshackle"] = {**await asyncio.to_thread(unshackle_health, True), "checked": datetime.now(timezone.utc).isoformat()}
    return web.json_response(health["unshackle"])


# ---- Cookies: Unshackle's cookie files, seen and replaced from the page ----

def cookies_folder() -> Path:
    if sonarr_sync.SETTINGS.get("cookies_dir"):
        return Path(sonarr_sync.SETTINGS["cookies_dir"])
    if sonarr_sync.SETTINGS.get("unshackle_config_dir"):  # next to unshackle.yaml, as its directories: section names it
        return cdm.directory(Path(sonarr_sync.SETTINGS["unshackle_config_dir"]) / "unshackle.yaml", "cookies", "Cookies")
    if UNSHACKLE.mode == "local":
        return UNSHACKLE.local.cookies_dir(str(sonarr_sync.SETTINGS.get("unshackle_command") or ""))
    raise UnshackleError("DownStream cannot see Unshackle's Cookies folder: mount it and set its path "
                         "in Settings › Connections › Unshackle (COOKIES_DIR with Docker)")


def cookie_state() -> dict:
    folder = cookies_folder()
    files = cookies.list_all(folder)
    series = read_config()["series"].values()
    used = sorted({c["service"] for c in series if c.get("service")} | {p["service"] for c in series for p in (c.get("season_pages") or {}).values() if p.get("service")})
    try:
        wants = {s["tag"] for s in UNSHACKLE.services() if "cookies" in (s.get("auth_methods") or [])}
    except UnshackleError:
        wants = set()
    return {"folder": str(folder), "files": files, "used": used, "wants": sorted(wants), "unwritable": cached_unwritable_files(folder)}


UNWRITABLE_TTL = 60.0
_unwritable_lock = threading.Lock()
_unwritable_generation = 0
_unwritable_cache: dict[tuple[str, str, str], tuple[float, list[str]]] = {}


def clear_unwritable_cache() -> None:
    global _unwritable_generation
    with _unwritable_lock:
        _unwritable_generation += 1
        _unwritable_cache.clear()


def cached_unwritable_files(cookies_dir: Path, most: int = 20) -> list[str]:
    key = (
        str(cookies_dir),
        str(sonarr_sync.SETTINGS.get("cache_dir") or ""),
        str(sonarr_sync.SETTINGS.get("unshackle_config_dir") or ""),
    )
    now = time.monotonic()
    with _unwritable_lock:
        generation = _unwritable_generation
        hit = _unwritable_cache.get(key)
        if hit is not None and now - hit[0] < UNWRITABLE_TTL:
            return list(hit[1])
    found = unwritable_files(cookies_dir, most=most)
    with _unwritable_lock:
        if generation == _unwritable_generation:
            _unwritable_cache[key] = (time.monotonic(), list(found))
    return found


def unwritable_files(cookies_dir: Path, most: int = 20) -> list[str]:
    """Files and folders of Unshackle's (cookies, cache and its device tokens, its config folder) that this user cannot
    write: left owned by root after a docker exec, they make a service fail on a cache or token it can't save. Only
    the folders DownStream sees; the first `most` found."""
    folders = [cookies_dir]
    for where in (cache_folder, lambda: Path(sonarr_sync.SETTINGS.get("unshackle_config_dir") or "")):
        try:
            if str(found := where()) not in ("", "."):
                folders.append(found)
        except UnshackleError:
            pass
    out, seen = [], 0
    for folder in dict.fromkeys(folders):
        for path in itertools.chain([folder], folder.rglob("*")) if folder.is_dir() else []:  # lazy: the limit bounds the walk
            seen += 1
            if seen > 20_000 or len(out) >= most:  # ponytail: a bounded walk, a huge cache is not read whole
                return out
            if not os.access(path, os.W_OK):
                out.append(str(path))
    return out


async def list_cookies(_):
    try:
        return web.json_response(await asyncio.to_thread(cookie_state))
    except (UnshackleError, cdm.CdmError) as e:
        return web.json_response({"folder": None, "error": no_credentials(e), "files": {}, "used": [], "wants": []})


async def save_cookies(request):
    body = await json_object(request)
    service, profile, text = (body.get(key, "") for key in ("service", "profile", "text"))
    if not all(isinstance(field, str) for field in (service, profile, text)):
        raise web.HTTPBadRequest(text="Cookie import fields must be strings")
    try:
        folder = await asyncio.to_thread(cookies_folder)
        saved = await asyncio.to_thread(cookies.save, folder, service, profile, text)
    except (cookies.CookieError, cdm.CdmError, UnshackleError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except OSError as e:
        raise web.HTTPBadGateway(text=f"Could not save the cookie file ({no_credentials(e)}). Check that DownStream can write to Unshackle's cookies folder, then try again.")
    clear_unwritable_cache()
    return web.json_response(saved)


async def delete_cookies(request):
    body = await json_object(request)
    try:
        folder = await asyncio.to_thread(cookies_folder)
        await asyncio.to_thread(cookies.delete, folder, str(body.get("service") or ""), str(body.get("profile") or ""))
    except (cookies.CookieError, cdm.CdmError, UnshackleError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    clear_unwritable_cache()
    return web.json_response({"deleted": True})


# ---- CDMs: Unshackle's Widevine and PlayReady devices, and which one each service uses ----

def dl_options() -> list[dict]:
    """The dl options the page offers; --cdm's choices are the CDM devices Unshackle has (its .wvd and .prd files and
    the remote CDMs of unshackle.yaml), when DownStream can see them."""
    try:
        path, wvds, prds = cdm_paths()
        names = [p.stem for p in sorted(wvds.glob("*.wvd"))] + [p.stem for p in sorted(prds.glob("*.prd"))]
        names += [str(r["name"]) for r in cdm.read(path).get("remote_cdm") or [] if isinstance(r, dict) and r.get("name")]
    except (UnshackleError, cdm.CdmError, OSError, yaml.YAMLError):
        names = []
    return [{**spec, "choices": list(dict.fromkeys(names))} if spec["flag"] == "--cdm" and names else spec for spec in options.dl_specs()]


def cdm_paths() -> tuple[Path, Path, Path]:
    """unshackle.yaml, and the WVDs and PRDs folders, as DownStream sees them."""
    if sonarr_sync.SETTINGS.get("unshackle_config_dir"):
        conf = Path(sonarr_sync.SETTINGS["unshackle_config_dir"]) / "unshackle.yaml"
        return (conf, *cdm.folders(conf))
    if UNSHACKLE.mode == "local":
        found = UNSHACKLE.local.paths(str(sonarr_sync.SETTINGS.get("unshackle_command") or ""))
        if str(found["config"]) not in ("", "."):
            return found["config"], found["wvds"], found["prds"]
        raise UnshackleError("This Unshackle has no unshackle.yaml yet")
    raise UnshackleError("DownStream cannot see Unshackle's config: mount its folder (unshackle.yaml, WVDs, PRDs) "
                         "and set its path in Settings › Connections › Unshackle (UNSHACKLE_CONFIG_DIR with Docker)")


def _current_cdm_secrets() -> set[str]:
    with cdm.ROUTE_LOCK:
        try:
            return cdm.file_secrets(cdm_paths()[0])
        except (UnshackleError, cdm.CdmError, yaml.YAMLError, OSError, UnicodeError):
            return set()


CDM_TESTS = sonarr_sync.DATA / "cdm_tests.json"  # each device's last test: "Widevine:name": {at, ok, revoked, error, keys}
cdm_tests_lock = threading.Lock()


def cdm_tests() -> dict:
    return read_json(CDM_TESTS, {})


def note_cdm_test(key: str, result: dict | None) -> None:
    with cdm_tests_lock:
        tests = cdm_tests()
        if result is None:
            tests.pop(key, None)
        else:
            tests[key] = result
        write_atomic(CDM_TESTS, json.dumps(tests))


def cdm_details() -> tuple[dict, str | None]:
    """What each device's certificate says, asked to Unshackle (it has the DRM libraries)."""
    try:
        found = UNSHACKLE.call("GET", "/api/cdm/devices")["devices"]
    except UnshackleError as e:
        if "404" in str(e) or "not found" in str(e).lower():
            return {}, "This Unshackle cannot describe or test its devices: it needs the /api/cdm routes (a newer Unshackle)"
        return {}, no_credentials(e)
    return {(d["kind"], d["name"]): d for d in found}, None


CDM_DEVICE_INFO = {
    "kind", "name", "unreadable", "company", "model", "level", "system_id", "type", "product", "architecture",
    "cdm_version", "patch_level", "vmp", "serial", "created", "expires", "build", "version", "reprovisionable",
    "certificates", "chain", "leaf_id",
}


def cdm_state() -> dict:
    with cdm.ROUTE_LOCK:
        conf, wvds, prds = cdm_paths()
        state, secrets = cdm.state_with_secrets(conf, wvds, prds)
    try:
        services = sorted(s["tag"] for s in UNSHACKLE.services())
    except UnshackleError:
        services = []
    details, details_error = cdm_details()
    tests = cdm_tests()
    diagnostic_secrets = secrets
    if details_error or any(test.get("error") for test in tests.values() if isinstance(test, dict)):
        diagnostic_secrets = secrets | _current_cdm_secrets()
    if details_error:
        details_error = cdm.mask_diagnostic(details_error, diagnostic_secrets)
    for d in state["devices"]:
        info = details.get((d["kind"].lower(), d["name"]))
        d["info"] = ({k: cdm._mask_secrets(v, secrets) if isinstance(v, str) else v
                      for k, v in info.items() if k in CDM_DEVICE_INFO and isinstance(v, (str, int, float))
                      and (isinstance(v, (str, bool)) or not cdm._contains_secret(str(v), secrets))}
                     if info else None)
        test = tests.get(f"{d['kind']}:{d['name']}")
        d["test"] = ({**test, "error": cdm.mask_diagnostic(str(test["error"]), diagnostic_secrets)}
                     if test and test.get("error") else test)
    return {"folder": str(conf.parent), **state, "services": services, "details_error": details_error}


async def cdm_test(request):
    """A test license from the DRM's own test server, remembered for the page."""
    body = await json_object(request)
    kind, name = str(body.get("kind") or ""), str(body.get("name") or "")
    if kind not in ("Widevine", "PlayReady"):
        raise web.HTTPBadRequest(text="The kind is Widevine or PlayReady")

    before_secrets = await asyncio.to_thread(_current_cdm_secrets)
    try:
        result = await asyncio.to_thread(UNSHACKLE.call, "POST", "/api/cdm/devices/test", json={"kind": kind.lower(), "name": name})
    except UnshackleError as e:
        secrets = before_secrets | await asyncio.to_thread(_current_cdm_secrets)
        raise web.HTTPBadGateway(text=cdm.mask_diagnostic(str(e), secrets))
    result = {k: result.get(k) for k in ("ok", "revoked", "error", "keys")} | {"at": datetime.now(timezone.utc).isoformat()}
    if result["error"]:
        secrets = before_secrets | await asyncio.to_thread(_current_cdm_secrets)
        result["error"] = cdm.mask_diagnostic(str(result["error"]), secrets)
    await asyncio.to_thread(note_cdm_test, f"{kind}:{name}", result)
    return web.json_response(result)


async def cdm_reprovision(request):
    body = await json_object(request)
    name = str(body.get("name") or "")
    before_secrets = await asyncio.to_thread(_current_cdm_secrets)
    try:
        done = await asyncio.to_thread(UNSHACKLE.call, "POST", "/api/cdm/devices/reprovision", json={"name": name})
    except UnshackleError as e:
        secrets = before_secrets | await asyncio.to_thread(_current_cdm_secrets)
        raise web.HTTPBadRequest(text=cdm.mask_diagnostic(str(e), secrets))
    await asyncio.to_thread(note_cdm_test, f"PlayReady:{name}", None)  # a new certificate: its old test says nothing now
    return web.json_response({"backup": done.get("backup"), "state": await asyncio.to_thread(cdm_state)})


async def list_cdm(_):
    try:
        return web.json_response(await asyncio.to_thread(cdm_state))
    except (UnshackleError, cdm.CdmError) as e:
        return web.json_response({"folder": None, "error": no_credentials(e)})


def cdm_routes() -> dict:
    with cdm.ROUTE_LOCK:
        state = cdm.state(*cdm_paths())
    return cdm_routes_payload(state)


def cdm_routes_payload(state: dict, *, include_map: bool = False) -> dict:
    try:
        services = sorted(s["tag"] for s in UNSHACKLE.services())
    except UnshackleError:
        services = []
    devices = []
    for remote, group in ((False, state["devices"]), (True, state["remote"])):
        for device in group:
            name = device["name"]
            if (not device.get("routable", True) or not cdm.NAME.fullmatch(name)
                    or name == cdm.NO_CDM or no_credentials(name) != name):
                continue
            level = device.get("security_level", device.get("level", ""))
            if type(level) not in (int, str) or not re.fullmatch(r"(?:L[123]|SL\d{3,4}|\d{1,4})", str(level)):
                level = ""
            devices.append({"name": name, "kind": device["kind"], "system": device["kind"],
                            "remote": remote, "level": level})
    result = {"devices": devices, "routes": state["routes"], "services": services}
    if include_map:
        result["map"] = state["map"]
        remote_usage: dict[str, list[list[str]]] = {}
        for device in state["remote"]:
            remote_usage.setdefault(device["name"], []).append(device["used_by"])
        result["used_by"] = {
            "remote": remote_usage,
            "local": {f"{d['kind']}:{int(d['folder'])}:{d['name']}": d["used_by"] for d in state["devices"]},
        }
    else:
        result["read_only"] = bool(state.get("read_only"))
    return result


async def list_cdm_routes(_):
    try:
        return web.json_response(await asyncio.to_thread(cdm_routes))
    except (UnshackleError, cdm.CdmError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))


async def cdm_action(request):
    body = await json_object(request)
    action = request.match_info["action"]
    folder = body["folder"] if "folder" in body else None

    def mutate() -> tuple[cdm.CdmRoute, dict] | None:
        with cdm.ROUTE_LOCK:
            conf, wvds, prds = cdm_paths()
            before = None
            saved = None
            if action == "add":
                try:
                    content = base64.b64decode(str(body.get("data") or ""), validate=True)
                except ValueError:
                    raise cdm.CdmError("The file did not arrive whole: pick it again") from None
                cdm.add(wvds, prds, str(body.get("filename") or ""), content)
            elif action == "delete":
                cdm.delete(conf, wvds, prds, str(body.get("name") or ""), str(body.get("kind") or ""), folder=folder)
            elif action == "remote-save":
                before = cdm.remote_save(conf, body.get("form") or {}, str(body["was"]) if body.get("was") else None)
            elif action == "remote-delete":
                before = cdm.remote_delete(conf, str(body.get("name") or ""))
            elif action == "route":
                route, before, state = cdm.save_route_state(
                    conf, wvds, prds, body.get("service"),
                    preferred=body.get("preferred"), no_cdm=body.get("no_cdm", False),
                    **{slot: body[slot] for slot in ("widevine", "playready") if slot in body},
                )
                saved = route, state
            else:
                device = body.get("device")
                before = cdm.choose(conf, wvds, prds, str(body.get("service") or ""), str(device) if device else None)
            if before is not None:
                try:
                    keep_unshackle_yaml(before)
                except OSError as e:
                    print(f"Could not keep unshackle.yaml in its history: {no_credentials(e)}", flush=True)
            return saved

    try:
        saved = await asyncio.to_thread(mutate)
        if action == "delete" and not folder:
            await asyncio.to_thread(note_cdm_test, f"{body.get('kind')}:{body.get('name')}", None)
        UNSHACKLE.configure(UNSHACKLE.settings)  # the next download asks serve for the current cdm: section
        if saved is not None:
            saved_route, saved_state = saved
            routes = await asyncio.to_thread(cdm_routes_payload, saved_state, include_map=True)
            return web.json_response({**routes, "route": saved_route.to_dict()})
    except (cdm.CdmError, UnshackleError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except OSError as e:
        raise web.HTTPBadGateway(text=f"Could not save Unshackle's files ({no_credentials(e)}). Check that DownStream can write to Unshackle's config and CDM folders, then try again.")
    return web.json_response(await asyncio.to_thread(cdm_state))


# ---- DownStream's own settings, backed up and restored from the page: the password again ----

BACKUP_KEYS = ("settings", "defaults", "service_defaults", "series", "notifications", "tmdb_countries", "hidden_series", "quality_ladders")
BEFORE_RESTORE = sonarr_sync.DATA / "config-before-restore.yaml"  # the settings a restore replaced, its owner only


def backup_problem(data) -> str | None:
    """Why this is no DownStream backup, or None: its sections of the right kinds, each series a service and a URL."""
    if not isinstance(data, dict) or not set(data) & set(BACKUP_KEYS):
        return "Not a DownStream backup: none of its sections (series, settings…) is in it"
    kinds = {"settings": dict, "defaults": dict, "service_defaults": dict, "series": dict, "notifications": dict,
             "tmdb_countries": list, "hidden_series": list, "quality_ladders": list}
    for key, kind in kinds.items():
        if data.get(key) is not None and not isinstance(data[key], kind):
            return f"Its {key} section is not in the format DownStream writes"
    for key, show in (data.get("series") or {}).items():
        if not re.fullmatch(r"[0-9]+", str(key)) or not isinstance(show, dict):  # not isdigit: it takes "²"
            return f"Its series entry {key!r} is not in the format DownStream writes"
    if len({int(k) for k in data.get("series") or {}}) != len(data.get("series") or {}):  # 71663 and '71663'
        return "It lists the same series twice"
    settings = data.get("settings") or {}
    for key, (low, high) in NUMBER_SETTINGS.items():  # a value a Save refuses would stop the app starting, or divide by zero
        value = settings.get(key)
        if value is None or value == "":  # absent or empty: the default, as load_settings reads it
            continue
        try:
            number = float(value)  # true and false too, as a Save reads them
        except OverflowError:  # an integer of hundreds of digits
            number = float("inf")
        except (TypeError, ValueError):
            number = float("nan")
        if number != number:  # not a number at all
            return f"Its {key} setting must be a number"
        if not low <= number <= high:
            return f"Its {key} setting must be between {low} and {high}"
        settings[key] = int(number) if number.is_integer() else number  # "50" from a hand-edited file: as a Save stores it
    return None


def backup_text(config: dict) -> str:
    """The settings as a backup holds them: every secret in them but the password and the session."""
    return yaml.safe_dump({k: config[k] for k in BACKUP_KEYS if k in config}, allow_unicode=True, sort_keys=False)


async def backup(request):
    """The settings as a file, every secret in them but the password and the session: asked for with the password."""
    await reauth(request, str((await json_object(request)).get("password") or ""))
    return web.json_response({"name": f"downstream-{datetime.now(sonarr_sync.LOCAL):%Y-%m-%d}.yaml", "text": backup_text(read_config())})


def backup_data(text: str, passphrase: str = "") -> dict:
    """A backup's text, read and checked; an encrypted one opened with the passphrase given, else the saved one."""
    if offsite.is_encrypted(text):
        passphrase = passphrase or sonarr_sync.SETTINGS.get("backup_passphrase") or ""
        if not passphrase:
            raise web.HTTPBadRequest(text="This backup is encrypted: type its passphrase")
        try:
            text = offsite.decrypt(text, passphrase)
        except ValueError as e:
            raise web.HTTPBadRequest(text=f"{e}: type the passphrase it was sent with") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise web.HTTPBadRequest(text="Not a DownStream backup: the file is not valid YAML") from None
    if problem := backup_problem(data):
        raise web.HTTPBadRequest(text=problem)
    # series by number, as the sync looks them up: a hand-edited '71663' is the same series (backup_problem checked them)
    data["series"] = {int(k): v for k, v in (data.get("series") or {}).items()}
    # what a Save refuses (a server or a Sonarr without a name, a series' bad value) would stop the app starting:
    # refused here, before anything is written. Services by their name only: it may come from another install's
    restored = {"settings": {}, "auth": {}, "defaults": {}, "service_defaults": {}, "series": {}, "notifications": {},
                "hidden_series": [], **{k: v for k, v in data.items() if v is not None}, "quality_ladders": sonarr_sync.ladders(data)}
    restored["settings"] = {k: v for k, v in restored["settings"].items() if not (k in NUMBER_SETTINGS and v in ("", None))}  # the default, as above
    checked_config(copy.deepcopy(restored), restored, None)
    return data


async def restore(request):
    """A backup in place of the settings, the password and the session kept; the settings before kept aside."""
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    data = await asyncio.to_thread(backup_data, str(body.get("text") or ""), str(body.get("passphrase") or ""))
    with CONFIG_LOCK:  # a sync's write in between would put the old settings back
        current = read_config()
        write_atomic(BEFORE_RESTORE, backup_text(current), PRIVATE)
        write_config({**{k: data[k] for k in BACKUP_KEYS if data.get(k) is not None}, "auth": current["auth"]})
    return web.json_response({"series": len(data.get("series") or {})})


# Automatic backups (#15): the same file as Download a backup, written in the data folder every so many days, the
# newest kept. Listed in Account with a Download behind the password, and offered by the setup of a new install.
BACKUPS_DIR = sonarr_sync.DATA / "backups"
BACKUP_NAME = re.compile(r"(?:downstream|unshacklarr)-\d{4}-\d{2}-\d{2}-\d{4}\.yaml")


def saved_backups() -> list[Path]:
    """The automatic backups, newest first."""
    found = [p for p in BACKUPS_DIR.iterdir() if BACKUP_NAME.fullmatch(p.name)] if BACKUPS_DIR.is_dir() else []
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def make_backup(now: datetime | None = None) -> Path | None:
    """A backup once the newest is backup_every_days old (0: never), then only the newest backup_keep kept. No
    password: the server writes its own file, its owner only."""
    every = float(sonarr_sync.SETTINGS.get("backup_every_days") or 0)
    if not every or not read_config()["auth"].get("password"):  # nothing to keep before the setup
        return None
    now = now or datetime.now(sonarr_sync.LOCAL)
    saved = saved_backups()
    if saved and now.timestamp() - saved[0].stat().st_mtime < every * 86400 - 600:  # slack for the hourly check
        return None
    BACKUPS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = BACKUPS_DIR / f"downstream-{now:%Y-%m-%d-%H%M}.yaml"
    write_atomic(path, backup_text(read_config()), PRIVATE)
    for old in saved_backups()[max(1, int(sonarr_sync.SETTINGS.get("backup_keep") or 14)):]:
        old.unlink(missing_ok=True)
    return path


def backups_info() -> dict:
    """What Account lists: names, times and sizes only (the files hold secrets: the password opens them)."""
    saved = [{"name": p.name, "at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(), "size": p.stat().st_size}
             for p in saved_backups()]
    return {"count": len(saved), "folder": str(BACKUPS_DIR), "latest": saved[0]["at"] if saved else None, "saved": saved,
            "offsite": read_json(OFFSITE_FILE, {})}


OFFSITE_FILE = sonarr_sync.DATA / "backup_offsite.json"  # the last backup sent away: {"at", "ok", "name" or "error"}


def send_offsite(name: str, text: str) -> dict:
    """A backup sent, encrypted, where Settings say; how it went kept for Account, and a failure notified."""
    settings = sonarr_sync.SETTINGS
    try:
        sent = {"ok": True, "name": offsite.send(settings, name, text)}
    except (requests.RequestException, ValueError, KeyError) as e:
        sent = {"ok": False, "error": no_credentials(e)}
        sonarr_sync.notify(read_config()["notifications"], "error", "Remote backup failed", sent["error"])
    sent["at"] = datetime.now(timezone.utc).isoformat()
    write_atomic(OFFSITE_FILE, json.dumps(sent))
    return sent


async def backup_offsite(request):
    """Where backups are sent, saved with the password (they hold every key: a session alone must not send them to
    another place), then a backup sent there at once to test it."""
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    with CONFIG_LOCK:
        config = read_config()
        config["settings"] = {**config["settings"], **check_offsite(body.get("settings") or {}, sonarr_sync.load_settings(config))}
        write_config(config)
    sent = {}
    if config["settings"]["backup_remote"]:
        name = f"downstream-{datetime.now(sonarr_sync.LOCAL):%Y-%m-%d-%H%M}.yaml"
        sent = await asyncio.to_thread(send_offsite, name, backup_text(config))
    return web.json_response({"sent": sent, "settings": public_config(read_config())["settings"]})


def saved_backup(name: str) -> Path:
    """One of the automatic backups, by its name only: never a path."""
    path = BACKUPS_DIR / name
    if not BACKUP_NAME.fullmatch(name) or not path.is_file():
        raise web.HTTPNotFound(text=f"No backup named {name}. Reload the page to refresh the backup list.")
    return path


async def backup_download(request):
    """A saved backup's file, as Download a backup gives it: asked for with the password."""
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    path = saved_backup(str(body.get("name") or ""))
    return web.json_response({"name": path.name, "text": path.read_text(encoding="utf8")})


async def watch_backups():
    """Every hour: a backup when one is due."""
    while True:
        try:
            if path := await asyncio.to_thread(make_backup):
                print(f"Backup: {path.name}", flush=True)
                if sonarr_sync.SETTINGS.get("backup_remote"):
                    await asyncio.to_thread(send_offsite, path.name, path.read_text(encoding="utf8"))
        except Exception as e:
            print(f"Backup: {no_credentials(e)}", flush=True)
        await asyncio.sleep(3600)


# ---- unshackle.yaml, edited from the page: the password again, a check, the versions before ----

CONFIG_HISTORY = sonarr_sync.DATA / "unshackle-yaml-history"  # the file before each save, its owner only
CONFIG_KEEP = 10
VERSION_ID = re.compile(r"\d{8}-\d{6}-\d{6}")


async def reauth(request, password: str) -> None:
    """The password asked again before showing or changing a file full of secrets; login's limit applies."""
    if not await password_try(request, password):
        raise web.HTTPForbidden(text="Wrong password")  # not 401: the page reads that as a lost session


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()[:16]


def config_versions() -> list[dict]:
    return [{"id": p.stem, "at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(), "size": p.stat().st_size}
            for p in sorted(CONFIG_HISTORY.glob("*.yaml"), reverse=True)]


def yaml_problem(text: str) -> str | None:
    """Why this is no unshackle.yaml, or None."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f", line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return f"Not valid YAML{where}: {getattr(e, 'problem', None) or e}"
    if data is not None and not isinstance(data, dict):
        return "unshackle.yaml must hold settings (key: value), not a list or a single value"
    return None


def keep_unshackle_yaml(old: str) -> None:
    """unshackle.yaml as it was before a change, in the editor's history."""
    stamp_format = "%Y%m%d-%H%M%S-%f"
    stamp = datetime.now(timezone.utc).strftime(stamp_format)
    latest = max((p.stem for p in CONFIG_HISTORY.glob("*.yaml") if VERSION_ID.fullmatch(p.stem)), default="")
    if latest >= stamp:
        stamp = (datetime.strptime(latest, stamp_format) + timedelta(microseconds=1)).strftime(stamp_format)
    write_atomic(CONFIG_HISTORY / f"{stamp}.yaml", old, PRIVATE)
    for extra in sorted(CONFIG_HISTORY.glob("*.yaml"), reverse=True)[CONFIG_KEEP:]:
        extra.unlink(missing_ok=True)


def save_unshackle_yaml(path: Path, old: str, new: str) -> dict:
    """Keep the file as it was, then write the new one (with the file's own permissions)."""
    keep_unshackle_yaml(old)
    write_atomic(path, new)
    broken = yaml_problem(old)  # saving over a broken file is how it gets fixed
    before, after = {} if broken else yaml.safe_load(old) or {}, yaml.safe_load(new) or {}
    UNSHACKLE.configure(UNSHACKLE.settings)  # its services, servers and dl: section may have changed: asked afresh
    return {"saved": True, "base": fingerprint(new), "versions": config_versions(),
            "restart": bool(broken) or before.get("serve") != after.get("serve")}  # what serve runs with is unknown then


async def unshackle_yaml(request):
    action = request.match_info["action"]
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    try:
        path = (await asyncio.to_thread(cdm_paths))[0]
    except (yaml.YAMLError, cdm.BrokenYaml):  # the folders are read from the file: a syntax error is what the editor is there to fix
        path = Path(sonarr_sync.SETTINGS["unshackle_config_dir"]) / "unshackle.yaml"
    except (UnshackleError, cdm.CdmError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    if action in ("open", "version"):
        if not path.exists():
            raise web.HTTPNotFound(text=f"No unshackle.yaml in {path.parent}")
        try:
            cdm.regular(path)
        except cdm.CdmError as e:
            raise web.HTTPBadRequest(text=no_credentials(e))
    if action == "open":
        text = await asyncio.to_thread(path.read_text, encoding="utf8")
        return web.json_response({"text": text, "base": fingerprint(text), "path": str(path), "versions": config_versions()})
    if action == "version":
        version = str(body.get("id") or "")
        if not VERSION_ID.fullmatch(version) or not (CONFIG_HISTORY / f"{version}.yaml").exists():
            raise web.HTTPNotFound(text="That saved version is no longer available. Reopen unshackle.yaml to refresh the list.")
        return web.json_response({"text": (CONFIG_HISTORY / f"{version}.yaml").read_text(encoding="utf8")})
    new = str(body.get("text") or "")
    if len(new) > 1_000_000:
        raise web.HTTPBadRequest(text="That is too large for unshackle.yaml")

    def save():
        with cdm.ROUTE_LOCK:
            conflict = "unshackle.yaml changed since you opened it (Settings › Services & Devices › Devices (CDM) writes to it too): open it again"
            try:
                text = cdm.regular(path).read_text(encoding="utf8")
            except cdm.CdmError as e:
                raise web.HTTPBadRequest(text=no_credentials(e)) from e
            except FileNotFoundError as e:
                raise web.HTTPNotFound(text=f"No unshackle.yaml in {path.parent}") from e
            if body.get("base") != fingerprint(text):
                raise web.HTTPConflict(text=conflict)
            if problem := yaml_problem(new):
                raise web.HTTPBadRequest(text=problem)
            if new != text:
                return save_unshackle_yaml(path, text, new)
            return {"saved": False, "base": fingerprint(text), "versions": config_versions(), "restart": False}

    return web.json_response(await asyncio.to_thread(save))


async def allow_proxies(_):
    """Settings › Connections › Unshackle: DownStream's key allowed Unshackle 6's own proxies (serve.users.<key>.server_proxy), in
    unshackle.yaml, the file before kept in the editor's history. serve reads it at its next start."""
    key = str(sonarr_sync.SETTINGS.get("unshackle_api_key") or "")
    if UNSHACKLE.mode == "local" or not key:
        raise web.HTTPBadRequest(text="Local Unshackle already has proxy permission. This action is only needed for a remote Unshackle server.")
    def save():
        with cdm.ROUTE_LOCK:
            path, wvds, prds = cdm_paths()
            text = cdm.regular(path).read_text(encoding="utf8")
            new = cdm.allow_proxies(text, key, sorted(p.stem for p in wvds.glob("*.wvd")), sorted(p.stem for p in prds.glob("*.prd")))
            if new != text:
                save_unshackle_yaml(path, text, new)
            return new != text

    try:
        saved = await asyncio.to_thread(save)
    except (UnshackleError, cdm.CdmError, OSError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    UNSHACKLE.proxy_refused = ""
    return web.json_response({"saved": saved})


MAINTENANCE = {"clear-cache", "clear-temp", "refresh-services", "clear-finished"}  # serve's own maintenance actions


async def unshackle_maintenance(request):
    action = request.match_info["action"]
    if action not in MAINTENANCE:
        raise web.HTTPNotFound(text="Unknown maintenance action. Reload the page and try again.")
    try:
        path = "/api/download/jobs/clear-finished" if action == "clear-finished" else f"/api/maintenance/{action}"
        result = await asyncio.to_thread(UNSHACKLE.call, "POST", path)
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    if action == "refresh-services":
        UNSHACKLE.configure(sonarr_sync.SETTINGS)  # forget the services it listed before
    if action == "clear-cache":
        await asyncio.to_thread(sonarr_sync.record_authentication_clear)
        clear_unwritable_cache()
    elif action == "clear-temp":
        clear_unwritable_cache()
    return web.json_response(result)


def cache_folder() -> Path:
    if sonarr_sync.SETTINGS.get("cache_dir"):
        return Path(sonarr_sync.SETTINGS["cache_dir"])
    if UNSHACKLE.mode == "local":
        return UNSHACKLE.local.paths(str(sonarr_sync.SETTINGS.get("unshackle_command") or ""))["cache"]
    raise UnshackleError("DownStream cannot see Unshackle's Cache folder: mount it and set its path "
                         "in Settings › Connections › Unshackle (CACHE_DIR with Docker)")


def clear_service_cache(tag: str) -> int:
    """Empty one service's folder of Unshackle's cache (its logins, tokens and sessions): the bytes freed."""
    if tag not in {s["tag"] for s in UNSHACKLE.services()}:
        raise web.HTTPNotFound(text="Unknown service. Reload the page or check Settings › Services & Devices › Services.")
    if ((read_config().get("service_defaults") or {}).get(tag) or {}).get("backend"):
        raise web.HTTPBadRequest(text=f"{tag} downloads on another Unshackle server: clear its cache there")
    if any(j.get("service") == tag and j.get("status") in ("queued", "downloading") for j in UNSHACKLE.jobs()):
        raise web.HTTPConflict(text=f"A {tag} download is running: clear its cache once it is done")
    folder = cache_folder() / tag
    freed, deleting, done = 0, False, False
    try:
        for item in folder.iterdir() if folder.is_dir() else []:
            if item.is_dir() and not item.is_symlink():
                freed += sum(f.stat().st_size for f in item.rglob("*") if f.is_file())
                deleting = True
                shutil.rmtree(item)
            else:
                freed += item.lstat().st_size
                deleting = True
                item.unlink()
        done = True
    finally:  # even a part deleted is no longer evidence of a sign-in; nothing deleted leaves it as it was
        if done or deleting:
            sonarr_sync.record_authentication_clear(tag)
    return freed


async def clear_cache_of(request):
    try:
        freed = await asyncio.to_thread(clear_service_cache, request.match_info["tag"])
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=str(e))
    clear_unwritable_cache()
    return web.json_response({"freed_bytes": freed})


async def cancel_job(request):
    job_id = request.match_info["job_id"]
    if not re.fullmatch(r"[0-9a-f-]{8,64}", job_id):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    try:
        await asyncio.to_thread(UNSHACKLE.cancel, job_id)
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"cancelling": True})


async def unshackle_log(_):
    if UNSHACKLE.mode != "remote":
        return web.json_response({"log": UNSHACKLE.local.tail(400, "\n")})
    found = await asyncio.to_thread(UNSHACKLE.dashboard, await asyncio.to_thread(dashboard_key), "logs")
    if found is None:
        raise web.HTTPBadRequest(text="To view a remote Unshackle log, set serve.dashboard.key in unshackle.yaml (requires Unshackle 6.0.1 or newer), then restart Unshackle.")
    lines = [f"{datetime.fromtimestamp(float(r.get('ts') or 0)).strftime('%H:%M:%S')} {r.get('level')} {r.get('logger')}: {r.get('msg')}"
             for r in found.get("records") or [] if not str(r.get("logger") or "").startswith("aiohttp.access")]  # not every request
    return web.json_response({"log": "\n".join(lines[-400:])})


async def stop_run(request):
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    try:
        path = sonarr_sync.RUNS_DIR / f"{run_id}.json"
        card = json.loads(await asyncio.to_thread(path.read_text))
    except (OSError, ValueError):
        card = {}
    job_id = card.get("job_id")
    if run_id not in sonarr_sync.EpisodeRun.active:
        raise web.HTTPConflict(text="This download has already finished. Reload the page to see its result.")
    # marked whatever it does now: it ends where it waits for a slot, or before its next download reaches serve
    # (between two tries, a later episode of its job, a fallback try)
    await asyncio.to_thread(sonarr_sync.stop_waiting_runs, [run_id])
    if not job_id or (card.get("live") or {}).get("status") in sonarr_sync.TERMINAL:  # no job, or an ended try's
        return web.json_response({"stopping": True})
    backend = sonarr_sync.backend_named(card.get("backend"))
    try:
        await asyncio.to_thread(backend.cancel, job_id)
    except UnshackleError as e:
        # the run's own job loop sees the mark too and may have cancelled it first: that is a stop done
        try:
            cancelled = (await asyncio.to_thread(backend.job, job_id)).get("status") in sonarr_sync.TERMINAL
        except UnshackleError:
            cancelled = False
        if not cancelled:
            raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"stopping": True})


async def stop_job(request):
    """Stop a job: the one downloading is cancelled and its queued episodes are, as each one's cross does;
    one being joined, named or imported finishes (half an import in Sonarr is worse than one more episode)."""
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    await asyncio.to_thread(sonarr_sync.pause_job, batch, True)
    for episode_id, card in list(sonarr_sync.waiting.items()):
        if card.get("batch") == batch and (taken := await asyncio.to_thread(sonarr_sync.take_out, episode_id)):
            await asyncio.to_thread(sonarr_sync.cancel_queued, taken)
    cancelled = 0
    active_attempts: set[str] = set()
    failed_attempts: dict[str, web.HTTPBadGateway] = {}
    failed_items: set[str] = set()
    cards = [card for card in await asyncio.to_thread(run_cards)
             if card.get("batch") == batch and card["outcome"] == "running" and not card.get("waiting")]
    stoppable = [card for card in cards if not card.get("job_id") or card.get("step") in ("queued", "downloading")]
    active_items = {jobs.episode_item(card.get("instance"), card["episodeId"]).id for card in stoppable if card.get("episodeId")}
    active_items.update(c["childId"] for c in stoppable if c.get("childId"))
    for c in cards:
        if c.get("job_id"):
            active_attempts.add(c["job_id"])
            if c.get("step") not in ("queued", "downloading"):
                continue
            try:
                await asyncio.to_thread(cancel_stop_attempt, c.get("backend"), c["job_id"])
            except web.HTTPBadGateway as error:
                failed_attempts[c["job_id"]] = error
                if c.get("childId"):
                    failed_items.add(c["childId"])
                if c.get("episodeId"):
                    failed_items.add(jobs.episode_item(c.get("instance"), c["episodeId"]).id)
            else:
                cancelled += 1
    cancelled += await asyncio.to_thread(stop_durable_children, batch, active_items, active_attempts,
                                         failed_attempts, failed_items)
    if failed_attempts:
        raise next(iter(failed_attempts.values()))
    await asyncio.to_thread(sonarr_sync.stop_waiting_runs, [card["id"] for card in stoppable])
    await asyncio.to_thread(sonarr_sync.pause_job, batch, False)
    return web.json_response({"cancelled": cancelled})


def cancel_stop_attempt(backend_name: str | None, attempt_id: str) -> None:
    backend = sonarr_sync.backend_named(backend_name)
    try:
        backend.cancel(attempt_id)
    except UnshackleError as error:
        if error.status == 404:
            return
        try:
            status = backend.job(attempt_id).get("status")
            if status in ("completed", "failed", "cancelled"):
                return
        except UnshackleError as probe_error:
            if probe_error.status == 404:
                return
        raise web.HTTPBadGateway(text=no_credentials(error) or STOP_UNCONFIRMED) from error


STOP_UNCONFIRMED = "Unshackle did not confirm the download stopped"


def finish_stopped_child(store: jobs.JobStore, record: jobs.DownstreamJob, child: jobs.JobChild, *, stopped: bool) -> None:
    finish = store.stop_child if stopped else store.cancel_child
    episode_id = child.request.sonarr_episode_id
    if episode_id is None or record.request.effective_options.get("kind") != "audio_add":
        finish(record.id, child.id)
        return
    with sonarr_sync.upgrades_lock, sonarr_sync.jobs_lock:
        updated = finish(record.id, child.id)
        watched = read_json(sonarr_sync.UPGRADES_FILE, {})
        if durable_audio_question(updated, child, watched, episode_id):
            dismiss_audio_question(watched, episode_id)


def stop_durable_children(batch: str, active_items: set[str], active_attempts: set[str],
                          failed_attempts: dict[str, web.HTTPBadGateway], failed_items: set[str]) -> int:
    store = sonarr_sync.job_store()
    record = store.get_job(batch)
    if not record or record.state not in jobs.ACTIVE_JOB_STATES:
        return 0
    cancelled = 0
    for child in record.children:
        if child.state not in jobs.ACTIVE_CHILD_STATES:
            continue
        if attempt := child.attempt_job_id:
            if attempt in active_attempts:
                continue
            name = child.attempt_backend
            if name is None and sonarr_sync.RUNS_DIR.exists():
                name = next((card.get("backend") for card in cards_on_disk() if card.get("job_id") == attempt), None)
            cancel_stop_attempt(name, attempt)
            finish_stopped_child(store, record, child, stopped=True)
            cancelled += 1
        elif submission := child.submission:
            observed = sonarr_sync.recover_submission(submission, child)
            if observed.status == "unreachable":
                raise web.HTTPBadGateway(text=STOP_UNCONFIRMED)
            if attempt := observed.attempt_id:
                try:
                    store.start_child_attempt(batch, child.id, attempt, backend=submission.backend)
                except jobs.AttemptConflict as error:
                    raise web.HTTPBadGateway(text=STOP_UNCONFIRMED) from error
                if attempt in failed_attempts:
                    continue
                if observed.status in ("queued", "downloading") and attempt not in active_attempts:
                    cancel_stop_attempt(submission.backend, attempt)
                    cancelled += 1
            if child.request.id in failed_items or child.id in failed_items:
                continue
            finish_stopped_child(store, record, child, stopped=True)
        else:
            finish_stopped_child(store, record, child, stopped=child.request.id in active_items or child.id in active_items)
    return cancelled


def unqueue_audio_question(episode_id: int) -> bool:
    store = sonarr_sync.job_store()
    with sonarr_sync.upgrades_lock, sonarr_sync.jobs_lock:
        waiting = waiting_audio_child(store.load(), episode_id)
        if waiting is None:
            return False
        owner, child = waiting
        watched = read_json(sonarr_sync.UPGRADES_FILE, {})
        if not durable_audio_question(owner, child, watched, episode_id):
            return False
        store.cancel_child(owner.id, child.id)
        dismiss_audio_question(watched, episode_id)
        return True


async def unqueue(request):
    """Take an episode out of its job's queue: it is skipped when its turn comes."""
    episode_id = int(request.match_info["episode_id"])
    card = await asyncio.to_thread(sonarr_sync.take_out, episode_id)
    if card is None:
        if not await asyncio.to_thread(unqueue_audio_question, episode_id):
            raise web.HTTPConflict(text="This episode has already started")
    else:
        await asyncio.to_thread(sonarr_sync.cancel_queued, card)
    return web.json_response({"unqueued": episode_id})


def job_base_options(batch: str) -> dict:
    """The options a job's episodes download with before its own: the defaults, its service's, its series' (for another
    Sonarr, with that Sonarr's own); empty when the job is over."""
    job = sonarr_sync.running_jobs.get(batch) or {}
    if not job.get("episodes"):
        return {}
    config = sonarr_sync.read_file()
    inst = sonarr_sync.SONARRS.get(job.get("sonarr") or "")
    config = sonarr_sync.instance_config(inst, config) if inst else config
    show = (config.get("series") or {}).get(job["episodes"][0]["series"]["tvdbId"])
    if not show or not show.get("service"):
        return {}
    dl, own = sonarr_sync.stacked(show, config)
    return {"options": dl, "service_options": own}


async def job_options(request):
    """A job's own download options (GET), or new ones (POST) for its episodes still to come: over the series' options,
    the series left as it is."""
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    def shown(overrides: object) -> dict:
        source = overrides if isinstance(overrides, dict) else {}
        return {key: masked_options(source.get(key)) for key in ("options", "service_options")}

    store = await asyncio.to_thread(sonarr_sync.job_store)
    job = await asyncio.to_thread(store.get_job, batch)
    if job and job.request.direct:
        if request.method == "GET":
            return web.json_response({**shown(job.request.runtime_options()), "base": {}})
        raise web.HTTPConflict(text="Direct download options were set at admission")
    stored = job.request.runtime_options().get("options") if job else None
    if request.method == "GET":  # with the options its episodes have without them, for the dialog to start from
        return web.json_response({**shown(stored if job else sonarr_sync.job_options.get(batch)), "base": shown(await asyncio.to_thread(job_base_options, batch))})
    if (job and job.state not in jobs.ACTIVE_JOB_STATES) or (not job and batch not in sonarr_sync.running_jobs):
        raise web.HTTPConflict(text=JOB_OVER)
    body = await json_object(request)
    service = str(body.get("service") or "")
    was = (stored if isinstance(stored, dict) else sonarr_sync.job_options.get(batch)) or {}
    known = await asyncio.to_thread(known_services)
    opts = check_options(real_options(body.get("options") if isinstance(body.get("options"), dict) else {}, was.get("options")),
                         options.dl_specs(), "this job")
    own = check_options(real_options(body.get("service_options") if isinstance(body.get("service_options"), dict) else {},
                                     was.get("service_options")), (known or {}).get(service) if known is not None else None, "this job", free=True)
    override = {"options": opts, "service_options": own}
    def update():
        with sonarr_sync.jobs_lock:
            if job:
                store.set_job_options(batch, override if opts or own else None)
            if opts or own:
                sonarr_sync.job_options[batch] = override
            else:
                sonarr_sync.job_options.pop(batch, None)
            return shown(sonarr_sync.job_options.get(batch))

    updated = await asyncio.to_thread(update)
    print(f"Job {batch}: its own options for the episodes still to come", flush=True)
    return web.json_response(updated)


async def pause_job(request):
    """Pause a job (the download going on ends, the next one waits) or let it go on."""
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    job = await asyncio.to_thread(lambda: sonarr_sync.job_store().get_job(batch))
    if (job and job.state not in jobs.ACTIVE_JOB_STATES) or (not job and batch not in sonarr_sync.running_jobs):
        raise web.HTTPConflict(text=JOB_OVER)
    pausing = request.match_info["action"] == "pause"

    def apply():
        if pausing or sonarr_sync.pause_all_active:
            sonarr_sync.pause_job(batch, pausing)
            return
        reserved = False
        handoff = False
        try:
            current = sonarr_sync.job_store().get_job(batch)
            if (current is not None and current.state in jobs.ACTIVE_JOB_STATES
                    and not _batch_has_worker_or_reservation(batch)
                    and (current.request.direct or _durable_record_groups(current, None, set())[0])):
                with sonarr_sync.jobs_lock:
                    if not _batch_has_worker_or_reservation(batch):
                        if not sonarr_sync.reserve_start(batch, ASKED_AT_ONCE):
                            raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
                        reserved = True
            sonarr_sync.pause_job(batch, False)
            if not sonarr_sync.pause_all_active:
                updated = sonarr_sync.job_store().get_job(batch)
                if (updated is not None and updated.state in ("waiting", "running")
                        and not _batch_has_worker_or_reservation(batch, allow_reserved=batch if reserved else None)
                        and (updated.request.direct or _durable_record_groups(updated, None, set())[0])):
                    handoff = reserved
                    launch_durable_records((updated,), mark_paused=False, reserved_batch=batch if reserved else None)
        finally:
            if reserved and not handoff:
                sonarr_sync.release_reserved_start(batch)

    await asyncio.to_thread(apply)
    return web.json_response({"paused": batch in sonarr_sync.paused_jobs})


async def pause_all_jobs(request):
    paused = request.path == "/api/jobs/pause-all"

    def apply():
        if paused:
            sonarr_sync.pause_all()
            return
        sonarr_sync.resume_all()
        if not sonarr_sync.pause_all_active:
            pending = [
                record for record in sonarr_sync.job_store().load()
                if record.state in ("waiting", "running")
                and not _batch_has_worker_or_reservation(record.id)
            ]
            if pending:
                launch_durable_records(pending, mark_paused=False)

    await asyncio.to_thread(apply)
    return web.json_response({"paused": paused})


async def join_job(batch: str, episode_id: int, replace: bool = False, sonarr: str = "", first: bool = False) -> bool:
    """The episode at the end of its running job's queue (or in its place, if cancelled before its turn); first: next."""
    if batch not in sonarr_sync.running_jobs:
        return False
    inst = sonarr_sync.SONARRS.get(sonarr) if sonarr else None
    if sonarr and not inst:
        return False

    def chosen():
        with sonarr_sync.on_instance(inst):
            return sonarr_sync.chosen_episodes([episode_id])

    try:
        ep = (await asyncio.to_thread(chosen))[0]
    except (requests.RequestException, IndexError):
        return False
    show = read_config()["series"].get(ep["series"]["tvdbId"]) or {}
    with sonarr_sync.on_instance(inst):
        return bool(show.get("service")) and sonarr_sync.add_to_job(batch, ep, show, replace, first)


async def requeue(request):
    """A cancelled episode queued again: back in its job's queue while the job takes episodes, else it starts
    on its own in that job."""
    episode_id = int(request.match_info["episode_id"])
    body = await json_object(request)
    batch, run_id = str(body.get("batch") or ""), str(body.get("run") or "")
    if not BATCH_ID.fullmatch(batch) or not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    card = sonarr_sync.RUNS_DIR / f"{run_id}.json"
    try:
        cancelled = json.loads(await asyncio.to_thread(card.read_text))
    except (OSError, ValueError):
        raise web.HTTPConflict(text="This episode is no longer cancelled. Reload the page to see its latest state.")
    if cancelled.get("outcome") != "cancelled" or cancelled.get("episodeId") != episode_id or cancelled.get("batch") != batch:
        raise web.HTTPConflict(text="This episode is no longer cancelled. Reload the page to see its latest state.")
    replace = cancelled.get("replace") is True  # picked with Replace anyway: it still replaces
    sonarr = cancelled.get("instance") if isinstance(cancelled.get("instance"), str) else ""
    proxy = cancelled.get("proxy_override") if isinstance(cancelled.get("proxy_override"), str) else ""  # and its own proxy
    video = cancelled.get("video_override") if isinstance(cancelled.get("video_override"), dict) else None  # codec, height
    audio = cancelled.get("audio_override") if isinstance(cancelled.get("audio_override"), str) else ""  # audio language
    store = await asyncio.to_thread(sonarr_sync.job_store)
    if await asyncio.to_thread(store.get_job, batch):
        try:
            await asyncio.to_thread(store.requeue_cancelled, batch, jobs.episode_item(sonarr or None, episode_id).id)
        except jobs.JobStoreError as error:
            if not isinstance(error.__cause__, ValueError):
                raise
            raise web.HTTPConflict(text="This episode is no longer cancelled. Reload the page to see its latest state.") from None
    await asyncio.to_thread(card.unlink, missing_ok=True)
    if not await join_job(batch, episode_id, replace, sonarr):  # its job took its last episode: it starts on its own, in that job
        await run_sync_http([episode_id], kind="manual", batch=batch, **({"replace": True} if replace else {}), **({"proxy": proxy} if proxy else {}),
                 **({"video": video} if video else {}), **({"audio": audio} if audio else {}), **({"sonarr": sonarr} if sonarr else {}))
    return web.json_response({"queued": episode_id})


def forget_runs(keep) -> int:
    """Delete attempts from the history (card and log), all but those `keep` says; never a running one.

    A card with no end that is not running was cut off by a restart: it goes like a finished one.
    """
    gone = 0
    for card in sonarr_sync.RUNS_DIR.glob("*.json"):
        try:
            c = json.loads(card.read_text())
        except (OSError, ValueError):
            continue
        if card.stem in sonarr_sync.EpisodeRun.active or keep(c):
            continue
        for path in sonarr_sync.RUNS_DIR.glob(f"{card.stem}.*"):
            path.unlink(missing_ok=True)
        gone += 1
    return gone


async def answer_run(request):
    """The person's answer to the question a running download asks (its input_prompt), passed to Unshackle."""
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    answer = str((await json_object(request)).get("response") or "").strip()
    if not answer or len(answer) > 200:
        raise web.HTTPBadRequest(text="Type the answer first")
    try:
        card = json.loads((sonarr_sync.RUNS_DIR / f"{run_id}.json").read_text())
    except (OSError, ValueError):
        raise web.HTTPNotFound(text=UNKNOWN_DOWNLOAD) from None
    if run_id not in sonarr_sync.EpisodeRun.active or not card.get("prompt") or not card.get("job_id"):
        raise web.HTTPConflict(text="This download is no longer waiting for input. Reload the page to see its latest state.")
    try:
        await asyncio.to_thread(sonarr_sync.backend_named(card.get("backend")).call, "POST", f"/api/download/jobs/{card['job_id']}/input",
                                json={"response": answer})
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"sent": True})


told_logins: dict[str, str] = {}  # remote login id -> the question told, once each


def check_remote_logins() -> None:
    """What a remote server's login waits on (an OTP, a PIN) while a listing goes through it: in the bell, with a
    field to answer; done once it asks nothing. ponytail: the main Unshackle only, the others' remote servers unseen."""
    if not UNSHACKLE.remote_services():
        return
    try:
        asking = {str(lg["id"]): lg for lg in UNSHACKLE.remote_logins() if lg.get("prompt")}
    except UnshackleError:
        return
    for lid, lg in asking.items():
        if told_logins.get(lid) != lg["prompt"]:
            told_logins[lid] = lg["prompt"]
            service = lg.get("service") or "The service"
            sonarr_sync.notify(read_config()["notifications"], "warning", f"{service} asks you something",
                               f"{lg['prompt']}\nAnswer in DownStream, for the remote server {lg.get('remote')}.",
                               action={"kind": "input", "id": f"rl-{lid}", "text": lg["prompt"], "service": service, "login": lid})
    for lid in [k for k in told_logins if k not in asking]:
        told_logins.pop(lid)
        sonarr_sync.inbox_resolve(f"rl-{lid}")


async def watch_remote_logins():
    while True:
        try:
            if read_config()["auth"]:
                await asyncio.to_thread(check_remote_logins)
        except Exception as e:
            print(f"Remote logins: {e}", flush=True)
        await asyncio.sleep(3)


async def answer_remote_login(request):
    """The person's answer to what a remote server's login asks, passed to Unshackle."""
    login = request.match_info["login"]
    answer = str((await json_object(request)).get("response") or "").strip()
    if not answer or len(answer) > 200:
        raise web.HTTPBadRequest(text="Type the answer first")
    try:
        await asyncio.to_thread(UNSHACKLE.call, "POST", f"/api/remote/logins/{login}/input", json={"response": answer})
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=str(e))
    return web.json_response({"sent": True})


async def delete_run(request):
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    if run_id in sonarr_sync.EpisodeRun.active:
        raise web.HTTPConflict(text="This download is running: stop it first")
    if not await asyncio.to_thread(forget_runs, lambda c: c["id"] != run_id):
        raise web.HTTPNotFound(text="This download is no longer in the history. Reload the page to see the current history.")
    return web.json_response({"deleted": 1})


async def delete_job(request):
    """A job over, out of the history: every attempt of it, as each one's Delete does. One still running or queued in it:
    stop the job first."""
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    record = await asyncio.to_thread(lambda: sonarr_sync.job_store().get_job(batch))
    if (record and record.state in jobs.ACTIVE_JOB_STATES) or any(c.get("batch") == batch for c in sonarr_sync.waiting.values()) or \
            any(c.get("batch") == batch and c["outcome"] == "running" for c in await asyncio.to_thread(run_cards)):
        raise web.HTTPConflict(text="This job is still going on: stop it first")
    deleted = await asyncio.to_thread(forget_runs, lambda c: c.get("batch") != batch)
    if not deleted:
        raise web.HTTPNotFound(text="This job is no longer in the history. Reload the page to see the current history.")
    if record and record.request.effective_options.get("kind") == "audio_add":
        await asyncio.to_thread(dismiss_deleted_audio_questions, record.id)
    return web.json_response({"deleted": deleted})


def dismiss_deleted_audio_questions(batch: str) -> None:
    with sonarr_sync.upgrades_lock, sonarr_sync.jobs_lock:
        records = sonarr_sync.job_store().load()
        record = next((job for job in records if job.id == batch), None)
        if record is None or record.state in jobs.ACTIVE_JOB_STATES:
            return
        watched = read_json(sonarr_sync.UPGRADES_FILE, {})
        for child in record.children:
            if (child.state in ("cancelled", "stopped")
                    and (episode_id := child.request.sonarr_episode_id) is not None
                    and waiting_audio_child(records, episode_id) is None
                    and durable_audio_question(record, child, watched, episode_id)):
                dismiss_audio_question(watched, episode_id)


async def clear_runs(request):
    what = (await json_object(request)).get("what")
    if what not in ("failed", "all"):
        raise web.HTTPBadRequest(text="Clear either the failed downloads or all of them")
    keep = (lambda c: c.get("outcome") != "failed") if what == "failed" else (lambda c: False)
    return web.json_response({"deleted": await asyncio.to_thread(forget_runs, keep)})


def latest_runs() -> dict[tuple[int, str], str]:
    """Each episode's latest download attempt, (tvdbId, "S01E02") -> its id: the Schedule's way to it in Activity."""
    latest: dict[tuple[int, str], str] = {}
    for card in run_cards() if sonarr_sync.RUNS_DIR.exists() else []:  # newest first
        if not card.get("waiting") and card.get("tvdbId") is not None:
            latest.setdefault((card["tvdbId"], card["sxxeyy"]), card["id"])
    return latest


def describe_episode(ep: dict, config: dict, now: datetime, all_series: bool = False, runs: dict | None = None) -> dict | None:
    """An episode as the Schedule shows it; for Unshackle's series, with the command it will run."""
    show = config["series"].get(ep["series"]["tvdbId"])
    base = {
        "episodeId": ep.get("id"),  # for the Schedule's Download now
        "tvdbId": ep["series"]["tvdbId"],
        "series": ep["series"]["title"],
        "sxxeyy": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
        "title": ep.get("title"),
        "airDateUtc": ep.get("airDateUtc"),
        "hasFile": ep.get("hasFile"),
        **({"finale": ep["finaleType"]} if ep.get("finaleType") else {}),  # season, series or midseason, as TVDB has it
    }
    if not show or not show.get("service") or not (show.get("title") or show.get("programmes")):
        # Sonarr's calendar: shown too, so the series can be added to Unshackle from there.
        return {**base, "managed": False} if all_series else None
    show = sonarr_sync.season_page(show, ep["seasonNumber"])  # a season on a page of its own downloads from there
    service_sxxeyy = sonarr_sync.service_episode(show, ep["seasonNumber"], ep["episodeNumber"])
    folder = sonarr_sync.episode_folder(ep)
    aired = sonarr_sync.parse_time(ep["airDateUtc"]) if ep.get("airDateUtc") else None
    return {
        **base,
        "managed": True,
        "service": show["service"],
        "serviceEpisode": service_sxxeyy,
        "waitingImport": folder.exists(),
        "firstTry": first_try(show, ep, aired, now),
        "release": (slot := sonarr_sync.release_slot(show, ep)) and slot.isoformat(),  # past or not: the Schedule's order
        "command": sonarr_sync.unshackle_command(show, config, service_sxxeyy, folder) if service_sxxeyy else None,
        "run": (runs or {}).get((base["tvdbId"], base["sxxeyy"])),  # its latest attempt, to see in Activity
    }


async def schedule(_):
    """When the next sync runs, and the late episodes it will retry."""
    config = read_config()
    now = datetime.now(timezone.utc)
    def wanted():
        plans = sonarr_sync.broadcast_plans(config)
        dated = sonarr_sync.broadcast_dated(plans)  # dated by its own schedule: Sonarr's date set aside
        return [ep for ep in sonarr_sync.missing_episodes() if ep["id"] not in dated] + [
            ep for ep in sonarr_sync.broadcast_episodes(config, now - timedelta(days=sonarr_sync.AUTO_DAYS + 1), now, plans)
            if not ep.get("hasFile") and ep.get("monitored", True) and ep["series"].get("monitored", True)]
    try:
        missing = await asyncio.to_thread(wanted)
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    runs = await asyncio.to_thread(latest_runs)
    return web.json_response({
        "nextSync": next_sync(now).isoformat(),
        "missing": await asyncio.to_thread(lambda: [  # each looks for its folder on the downloads mount
            d for ep in missing
            if sonarr_sync.wanted_automatically(config["series"].get(ep["series"]["tvdbId"]) or {}, ep, now)
            and (d := describe_episode(ep, config, now, runs=runs))
        ]),
    })


async def calendar(request):
    """Sonarr's calendar from a day (local time) for some days: the Schedule pages through it."""
    try:
        first = datetime.fromisoformat(request.query.get("start", "")).date()
        days = min(max(int(request.query.get("days", "14")), 1), 62)
    except ValueError:
        raise web.HTTPBadRequest(text="start must be a YYYY-MM-DD date and days a number")
    start = datetime.combine(first, datetime.min.time(), sonarr_sync.LOCAL)
    config = read_config()
    now = datetime.now(timezone.utc)
    try:
        plans = await asyncio.to_thread(sonarr_sync.broadcast_plans, config)
        # a series with its own schedule shows that one only: its episodes before it are not in the Schedule (the
        # sync still gets them by Sonarr's dates, a release time included)
        own = {serie["tvdbId"] for serie, _, _ in plans}
        episodes = [ep for ep in await asyncio.to_thread(
            sonarr_sync.sonarr_get, "calendar",
            start=start.isoformat(), end=(start + timedelta(days=days)).isoformat(), includeSubresources="series",
        ) if (ep.get("series") or {}).get("tvdbId") not in own]
        episodes += await asyncio.to_thread(sonarr_sync.broadcast_episodes, config, start, start + timedelta(days=days), plans)
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    runs = await asyncio.to_thread(latest_runs)
    return web.json_response(await asyncio.to_thread(lambda: [  # each looks for its folder on the downloads mount
        d for ep in sorted(episodes, key=lambda e: e.get("airDateUtc") or "")
        if (d := describe_episode(ep, config, now, all_series=True, runs=runs))
    ]))


NETWORKS_CACHE = sonarr_sync.DATA / "tmdb_networks.json"
NETWORKS_DAYS = 7  # streaming catalogues move faster than networks


def logo_url(path: str | None) -> str | None:
    return f"https://image.tmdb.org/t/p/w92{path}" if path else None


def tmdb_network(tmdb_id: int) -> dict:
    """The series' original network on TMDB (FX, Apple TV+…) and, per country, the
    subscription services that carry it: one request with append_to_response."""
    r = requests.get(
        f"https://api.themoviedb.org/3/tv/{tmdb_id}",
        params={"api_key": tmdb_key(), "append_to_response": "watch/providers"},
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    first = (data.get("networks") or [{}])[0]
    by_country = (data.get("watch/providers") or {}).get("results") or {}
    return {
        "name": first.get("name"),
        "logo": logo_url(first.get("logo_path")),
        "network_country": first.get("origin_country") or "",  # M6: FR, a channel watched there anyway
        "providers": {
            country: [
                {"name": p["provider_name"], "logo": logo_url(p.get("logo_path")),
                 "kind": provider_kind(p["provider_name"]), "section": section}
                for section in ("flatrate", "free", "ads") for p in offers.get(section) or []
            ]
            for country, offers in by_country.items()
        },
    }


PROVIDERS_CACHE = sonarr_sync.DATA / "tmdb_providers.json"


def brand_logos(country: str) -> dict[str, dict]:
    """Each brand's own name and logo in a country (provider_logos), from TMDB's provider list asked once a week:
    what a Channel-only brand shows in the schedule. TMDB unreachable: the last list, else none."""
    cache = read_json(PROVIDERS_CACHE, {})
    entry = cache.get(country) or {}
    fresh_after = (datetime.now(timezone.utc) - timedelta(days=NETWORKS_DAYS)).isoformat()
    if entry.get("checked", "") >= fresh_after:
        return entry.get("logos") or {}
    try:
        r = requests.get("https://api.themoviedb.org/3/watch/providers/tv",
                         params={"api_key": tmdb_key(), "watch_region": country}, timeout=15)
        r.raise_for_status()
        logos = provider_logos(r.json().get("results") or [])
    except (requests.RequestException, ValueError):
        return entry.get("logos") or {}
    cache[country] = {"checked": datetime.now(timezone.utc).isoformat(), "logos": logos}
    write_atomic(PROVIDERS_CACHE, json.dumps(cache))
    return logos


NETWORKS_LOCK = threading.Lock()
NETWORKS_FLUSH_DELAY = 0.05  # seconds to collect nearby completions before rewriting the cache
NETWORKS_RETRY_DELAY = 30.0
NETWORKS_RETRY_MAX_DELAY = 300.0
TMDB_CONCURRENCY = 8


class _NetworkLookups:
    def __init__(self) -> None:
        self.limit = asyncio.Semaphore(TMDB_CONCURRENCY)
        self.inflight: dict[int, asyncio.Task[tuple[int, dict | None]]] = {}
        self.pending: dict[str, dict] = {}
        self.flush_task: asyncio.Task[None] | None = None
        self.flush_stopping = asyncio.Event()
        self.writes = 0

    async def read_cache(self) -> dict:
        while True:
            writes = self.writes
            cache = await asyncio.to_thread(read_json_cached, NETWORKS_CACHE, {})
            # A disk snapshot taken before a flush can outlive the pending entries it is missing.
            if writes == self.writes:
                return cache | self.pending if self.pending else cache

    def start_flush(self) -> None:
        if self.pending and (self.flush_task is None or self.flush_task.done()):
            self.flush_task = asyncio.create_task(self.flush(NETWORKS_FLUSH_DELAY))

    async def flush(self, delay: float) -> None:
        next_delay = delay
        retry_delay = NETWORKS_RETRY_DELAY
        while self.pending:
            if next_delay:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.flush_stopping.wait(), timeout=next_delay)
                    return
            batch = self.pending.copy()
            try:
                saved = await asyncio.to_thread(_merge_json_cache, NETWORKS_CACHE, NETWORKS_LOCK, batch)
            except Exception as error:
                print(f"TMDB network cache write failed: {type(error).__name__}", flush=True)
                saved = False
            if not saved:
                if self.flush_stopping.is_set():
                    return
                next_delay = retry_delay
                retry_delay = min(retry_delay * 2, NETWORKS_RETRY_MAX_DELAY)
                continue
            self.writes += 1
            for key, entry in batch.items():
                # A lookup may have replaced this result while the write was in progress.
                if self.pending[key] is entry:
                    del self.pending[key]
            next_delay = delay
            retry_delay = NETWORKS_RETRY_DELAY

    async def lookup(self, tmdb_id: int) -> tuple[int, dict | None]:
        async with self.limit:
            try:
                found = await asyncio.to_thread(tmdb_network, tmdb_id)
                entry = {**found, "checked": datetime.now(timezone.utc).isoformat()}
            except requests.RequestException:
                return tmdb_id, None  # try again next time
            except Exception as error:
                print(f"TMDB network lookup {tmdb_id} failed: {type(error).__name__}", flush=True)
                return tmdb_id, None
        # Persist independently of the waiters, and don't hold a TMDB slot for disk I/O.
        self.pending[str(tmdb_id)] = entry
        self.start_flush()
        return tmdb_id, entry


_network_lookups: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _NetworkLookups] = weakref.WeakKeyDictionary()


async def flush_networks_on_cleanup(_app: web.Application) -> AsyncIterator[None]:
    yield
    lookups = _network_lookups.pop(asyncio.get_running_loop(), None)
    if lookups is not None:
        lookups.flush_stopping.set()  # Skip any retry delay without interrupting a write already in progress.
        inflight = tuple(lookups.inflight.values())
        for task in inflight:
            if not task.done():
                task.cancel()
        for task in inflight:
            with suppress(asyncio.CancelledError):
                await task
        if lookups.flush_task is not None:
            await lookups.flush_task
        await lookups.flush(delay=0)


async def networks(request):
    """Network and local services of the series asked for, cached a week: TMDB is asked once per series."""
    try:
        ids = sorted({int(i) for i in request.query.get("tmdb", "").split(",") if i})[:200]
    except ValueError:
        raise web.HTTPBadRequest(text="tmdb must be comma-separated numbers")
    country = sonarr_sync.SETTINGS["country"]
    loop = asyncio.get_running_loop()
    lookups = _network_lookups.get(loop)
    if lookups is None:
        lookups = _network_lookups[loop] = _NetworkLookups()
    cache = await lookups.read_cache()
    lookups.start_flush()
    fresh_after = (datetime.now(timezone.utc) - timedelta(days=NETWORKS_DAYS)).isoformat()

    def stale(entry: dict) -> bool:
        providers = (entry.get("providers") or {}).get(country) or next(iter((entry.get("providers") or {}).values()), [])
        return (
            entry.get("checked", "") < fresh_after
            or "providers" not in entry
            or "network_country" not in entry
            or any("kind" not in (p or {}) or "section" not in (p or {}) for p in providers)  # before kind/section
        )

    todo = [i for i in ids if stale(cache.get(str(i)) or {})]
    if todo and tmdb_key():
        inflight = lookups.inflight
        tasks = []
        for i in todo:
            task = inflight.get(i)
            if task is None or task.done():
                task = asyncio.create_task(lookups.lookup(i))
                inflight[i] = task
                task.add_done_callback(lambda t, k=i, m=inflight: m.pop(k, None) if m.get(k) is t else None)
            tasks.append(asyncio.shield(task))
        results = await asyncio.gather(*tasks)
        cache = {**cache, **{str(tid): data for tid, data in results if data is not None}}
    logos = await asyncio.to_thread(brand_logos, country) if tmdb_key() else {}
    try:
        domains = await asyncio.to_thread(service_domains)
    except UnshackleError:
        domains = {}
    return web.json_response({
        i: {"name": cache[str(i)].get("name"), "logo": cache[str(i)].get("logo"), "country": country,
            "network_country": cache[str(i)].get("network_country") or "",
            "providers": with_network_service(
                rank_watch_providers((cache[str(i)].get("providers") or {}).get(country, []), logos),
                cache[str(i)].get("name") or "", logos, domains)}
        for i in ids if str(i) in cache and "providers" in cache[str(i)]
    })


def running() -> bool:
    """A sync of every missing episode going; a download asked by hand, by the API, a retry or an upgrade is not one."""
    whole_syncs[:] = [t for t in whole_syncs if t.is_alive()]
    return bool(whole_syncs)


ASKED_AT_ONCE = 20  # downloads asked by hand or by the API and not over yet: each is a thread


def fail_unstarted_downloads(batch: str, episode_ids: list[int], sonarr: str, cause: str, error_code: str) -> None:
    store = sonarr_sync.job_store()
    items = {jobs.episode_item(sonarr or None, episode_id).id for episode_id in episode_ids}
    failure = jobs.classify_failure(cause, error_code=error_code)
    with sonarr_sync.jobs_lock:
        if store.get_job(batch) is None:
            return
        updated = store.fail_unstarted_children(batch, items, failure)
        if updated.state in jobs.TERMINAL_JOB_STATES and batch not in sonarr_sync.running_jobs:
            sonarr_sync.paused_jobs.discard(batch)
            sonarr_sync.job_options.pop(batch, None)
            sonarr_sync.release_job(batch)
        elif updated.state == "paused":
            sonarr_sync.paused_jobs.add(batch)


def run_sync(episode_ids: list[int] | None = None, replace: bool = False, kind: str = "manual", numbering: dict | None = None,
             batch: str | None = None, sonarr: str = "", proxy: str = "", video: dict | None = None, audio: str = "",
             extra: dict | None = None, *, after: threading.Thread | None = None,
             reserved_start: str | None = None) -> threading.Thread | jobs.Refused | None:
    """A sync in the background: every missing episode, or the ones given. Each episode has
    its own lock, so these runs never download the same one twice."""
    if episode_ids and not batch and kind in ("manual", "retry", "upgrade"):
        overrides: dict[str, object] = {}
        if proxy:
            overrides["proxy"] = proxy
        if video:
            overrides["video"] = video
        if audio:
            overrides["audio"] = audio
        if extra is not None:
            overrides["extra"] = extra
        store = sonarr_sync.job_store()
        try:
            sonarr_sync.ensure_durable_store_migrated(store)
            request = download_request(episode_ids, sonarr, kind, replace, numbering, **overrides)
            if reserved_start is None:
                result = admit_download(store, request, jobs.generate_job_id())
            else:
                result = store.admit(request, job_id=reserved_start)
        except jobs.LegacyQueueConversionError:
            result = jobs.ADMISSION_MIGRATION_REFUSAL
        except jobs.JobStoreError:
            result = jobs.ADMISSION_PERSISTENCE_FAILURE
        if isinstance(result, jobs.Refused):
            print(f"Download job refused: {result.message}", flush=True)
            return result
        if isinstance(result, jobs.AlreadyQueued):
            return None
        batch = result.job_id

    if batch:
        if sonarr_sync.pause_all_active:
            with sonarr_sync.jobs_lock:
                sonarr_sync.paused_jobs.add(batch)
        sonarr_sync.number_job(batch, kind == "retry")

    def work():
        global last_sync
        try:
            if after is not None:
                after.join()
            sonarr_sync.main(episode_ids, replace=replace, kind=kind, numbering=numbering, batch=batch, sonarr=sonarr, proxy=proxy, video=video,
                             audio=audio, extra=extra)
        except Exception as e:
            cause = no_credentials(e)
            print(f"Sync stopped: {type(e).__name__}: {cause}", flush=True)
            if batch and episode_ids:
                try:
                    fail_unstarted_downloads(batch, episode_ids, sonarr, cause, getattr(e, "error_code", ""))
                except jobs.JobStoreError as error:
                    print(f"Could not record download startup failure: {no_credentials(error)}", flush=True)
        finally:
            if batch:
                sonarr_sync.release_reserved_start(batch)
            last_sync = datetime.now(timezone.utc)
            clear_sonarr_series_cache()

    thread = threading.Thread(target=work, daemon=True)
    try:
        thread.start()
    except RuntimeError:
        if batch:
            sonarr_sync.release_reserved_start(batch)
        raise
    with sonarr_sync.capacity_lock:
        sync_threads[:] = [t for t in sync_threads if t.is_alive()]
        sync_threads.append(thread)
    if episode_ids is None:
        whole_syncs.append(thread)
    return thread


async def start_sync(_):
    if running():
        raise web.HTTPConflict(text="A sync is already running")
    run_sync()
    return web.json_response({"running": True})


CODECS = {"h264": "H.264", "x264": "H.264", "avc": "H.264", "h265": "H.265", "x265": "H.265", "hevc": "H.265",
          "vvc": "H.266", "h266": "H.266", "x266": "H.266",  # Sonarr 5 reads VVC; no service sends it: named, never a step
          "av1": "AV1", "vp9": "VP9", "mpeg2": "MPEG-2", "eac3": "E-AC-3", "ac3": "AC-3", "dts": "DTS", "truehd": "TrueHD"}
def seconds(run_time: str) -> int:
    """Sonarr's run time, "2:03:22" or "43:10", in seconds."""
    total = 0
    for part in (run_time or "").split(":"):
        total = total * 60 + int(part) if part.isdigit() else total
    return total


STANDARD_HEIGHTS = (4320, 2160, 1440, 1080, 720, 576, 480, 360)


def resolution_height(width: int, height: int) -> int | None:
    """The height a picture counts as: a wide one (Apple TV+'s 1920x960, a film's 1920x800) is 1080p all the
    same, as its width says; within 5% of a standard height, that height (1916x1036: 1080)."""
    effective = max(height, round(width * 9 / 16))
    return next((s for s in STANDARD_HEIGHTS if effective >= s * 0.95), effective) or None


def file_summary(f: dict) -> dict:
    """What the page shows under an episode on disk: from Sonarr's media info. Its bitrates are
    often 0 (a tag the MKV lacks), so the file's average bitrate stands in for the video's."""
    mi = f.get("mediaInfo") or {}
    langs = lambda streams: [sonarr_sync.LANGS.get(x.strip().lower(), x.strip().lower()) for x in
                             (str(t.get("language") or "") for t in streams or []) if x.strip() and x.strip().lower() != "und"]
    first = (mi.get("audioStreams") or [{}])[0]  # the primary track, as Sonarr's own codec and channels column reads it
    width, _, height = str(mi.get("resolution") or "").partition("x")
    length = seconds(mi.get("runTime"))
    return {
        "resolution": mi.get("resolution") or "",
        "height": resolution_height(int(width) if width.isdigit() else 0, int(height) if height.isdigit() else 0),  # its class: 1920x960 is 1080
        "video": CODECS.get(str(mi.get("videoCodec") or "").lower(), mi.get("videoCodec") or ""),
        "videoBitrate": mi.get("videoBitrate") or None,
        "averageBitrate": round(f["size"] * 8 / length) if f.get("size") and length else None,
        "audio": CODECS.get(str(first.get("codec") or "").lower(), first.get("codec") or ""),
        "channels": first.get("channels") or None,
        "audioLanguages": list(dict.fromkeys(langs(mi.get("audioStreams")))),
        "subtitles": list(dict.fromkeys(langs(mi.get("subtitleStreams")))),
        "size": f.get("size"),
        "runTime": mi.get("runTime") or "",
        "quality": ((f.get("quality") or {}).get("quality") or {}).get("name", ""),
        "releaseGroup": f.get("releaseGroup") or "",
        "track": ladder_track(mi),  # as a quality ladder reads a track: where the file stands on it
    }


LADDER_CODECS = {"H.264": "AVC", "H.265": "HEVC", "AV1": "AV1", "VP9": "VP9", "VP8": "VP8", "VC-1": "VC1"}


def layers(dynamic: str) -> list[str]:
    """every range a file carries: "DV HDR10PLUS" is a DV layer on an HDR10+ base, so both."""
    d = dynamic.upper()
    out = ["DV"] if "DV" in d else []
    out += ["HDR10P"] if "PLUS" in d else ["HDR10"] if "HDR10" in d or "PQ" in d else []
    out += ["HLG"] if "HLG" in d else []
    return out or ["SDR"]


def ladder_track(mi: dict) -> dict:
    """A file's video, from Sonarr's media info, as a quality ladder reads a track: its height (16:9), codec and range."""
    width, _, height = str(mi.get("resolution") or "").partition("x")
    dynamic = str(mi.get("videoDynamicRangeType") or "").upper()  # "", HDR10, HDR10PLUS, DV, DV HDR10, HLG, PQ…
    return {"height": int(height) if height.isdigit() else 0, "width": int(width) if width.isdigit() else 0,
            "codec": LADDER_CODECS.get(CODECS.get(str(mi.get("videoCodec") or "").lower(), ""), ""),
            "range": "DV" if "DV" in dynamic else "HDR10P" if "PLUS" in dynamic else "HLG" if "HLG" in dynamic
            else "HDR10" if "HDR" in dynamic or "PQ" in dynamic else "SDR",
            "layers": layers(dynamic),  # a hybrid file sits on the earliest step any of its layers fits
            # its video bitrate in kbps (Sonarr gives bits per second), for a step's cap; 0 when Sonarr has none
            "bitrate": int(mi.get("videoBitrate") or 0) // 1000}


LIST_KEEP = 60  # seconds: the Series page reads the other Sonarrs as it reads the main one, a series added there shows
# at the next load (at most one read a minute); the syncs and Upgrades keep their hour


def instances_of_series() -> dict[int, list[dict]]:
    """Each series set up here, in the other Sonarr instances: {tvdb: [{"name", "id" (its series id there), "ladder",
    "download_only"}]}. An instance the health check finds down is skipped: the page opens without waiting for it."""
    managed = {int(k) for k, v in (read_config()["series"] or {}).items() if v.get("service")}
    out: dict[int, list[dict]] = {}
    for inst in list(sonarr_sync.SONARRS.values()):
        if health.get("sonarrs", {}).get(inst["name"], {}).get("ok") is False:
            continue
        try:
            # its library kept an hour, as sonarrs_of_series has it: an instance lacking some series set up here
            # (a 4K one) would otherwise be asked for its whole library again at each page load
            found = on_sonarr(inst, sonarr_sync.sonarr_series, set(), LIST_KEEP)
        except requests.RequestException:
            continue
        for tvdb in managed & set(found):
            stats = found[tvdb].get("statistics") or {}  # as the main Sonarr's "missing" on the Series page
            out.setdefault(tvdb, []).append({"name": inst["name"], "id": found[tvdb]["id"],
                                             "ladder": inst["quality_ladder"], "download_only": inst["download_only"],
                                             "missing": max(0, stats.get("episodeCount", 0) - stats.get("episodeFileCount", 0))})
    return out


def sonarrs_of_series(main: set[int] = frozenset()) -> tuple[dict[int, list[dict]], list[dict]]:
    """Every series of the other Sonarr instances, set up here or not: {tvdb: [{"name", "url", "slug", "missing", "id"}]},
    so a series' page says where it is before it is set up; and the series none of `main` (the main Sonarr's) has, as the
    Series list shows them, without a main Sonarr id (#10, by mj23au). An instance the health check finds down is
    skipped."""
    out: dict[int, list[dict]] = {}
    only: dict[int, dict] = {}
    for inst in list(sonarr_sync.SONARRS.values()):
        if health.get("sonarrs", {}).get(inst["name"], {}).get("ok") is False:
            continue
        try:
            found = on_sonarr(inst, sonarr_sync.sonarr_series, set(), LIST_KEEP)
        except requests.RequestException:
            continue
        for tvdb, serie in found.items():
            stats = serie.get("statistics") or {}
            out.setdefault(tvdb, []).append({"name": inst["name"], "url": inst["url"], "slug": serie.get("titleSlug") or "",
                                             "missing": max(0, stats.get("episodeCount", 0) - stats.get("episodeFileCount", 0)),
                                             "id": serie["id"], "monitored": serie.get("monitored")})
            if tvdb not in main and tvdb not in only:
                only[tvdb] = {**series_entry(serie), "id": None}
    return out, list(only.values())


def sonarr_named(name: str) -> dict | None:
    """The other Sonarr a request names (?sonarr= or "sonarr"); None: the main one."""
    if not name:
        return None
    if name not in sonarr_sync.SONARRS:
        raise web.HTTPBadRequest(text=f"No Sonarr named {name} in Settings › Connections › Sonarr")
    return sonarr_sync.SONARRS[name]


def on_sonarr(inst: dict | None, fn, *args, **kwargs):
    """fn in a worker thread, talking to that Sonarr: the instance is the thread's own."""
    with sonarr_sync.on_instance(inst):
        return fn(*args, **kwargs)


async def episodes(request):
    series_id = request.match_info["series_id"]  # that Sonarr's own series id (?sonarr=)
    inst = sonarr_named(request.query.get("sonarr", ""))
    try:  # each episode with its file in one answer, not the files asked apart
        eps = await asyncio.to_thread(on_sonarr, inst, sonarr_sync.sonarr_get, "episode", seriesId=series_id, includeSubresources="episodeFile")
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    return web.json_response([
        {**{k: e.get(k) for k in ("id", "seasonNumber", "episodeNumber", "title", "airDateUtc", "hasFile", "monitored")},
         "file": file_summary(e["episodeFile"]) if e.get("hasFile") and e.get("episodeFile") else None}
        for e in sorted(eps, key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
    ])


# ---- Test a series: what the service lists, set against Sonarr, before a release night ----

def suggest_season_map(sonarr_eps: list[dict], service_eps: list[dict]) -> dict[int, int]:
    """Sonarr season -> the service's, where they differ. By air dates when the service gives
    them (the season sharing the most dates, within 2 days); else the latest seasons in order."""
    from datetime import date
    def days(eps, key):
        by = {}
        for e in eps:
            try:
                by.setdefault(e["season"], set()).add(date.fromisoformat(str(e[key])[:10]).toordinal())
            except (KeyError, TypeError, ValueError):
                continue
        return by
    ours, theirs = days(sonarr_eps, "air_date"), days(service_eps, "air_date")
    service_seasons = sorted({e["season"] for e in service_eps if e.get("season") is not None})
    found: dict[int, int] = {}
    if theirs:
        for season, dates in ours.items():
            scores = {t: sum(any(abs(d - x) <= 2 for x in xs) for d in dates) for t, xs in theirs.items()}
            best = max(scores, key=scores.get, default=None)
            if best is not None and scores[best] >= min(2, len(dates)) and best != season:
                found[season] = best
    if not found and service_seasons:
        mine = sorted({e["season"] for e in sonarr_eps if e["season"] > 0 and e.get("air_date")})
        if mine and mine[-1] not in service_seasons:  # numbered apart: pair the latest ones, newest first
            for a, b in zip(reversed(mine), reversed(service_seasons)):
                if a != b:
                    found[a] = b
    return found


# ponytail: the main language where you watch; a country missing here reads its services' titles in English
SONARR_LANGUAGES = {"fr": "French", "de": "German", "es": "Spanish", "it": "Italian", "nl": "Dutch", "pt": "Portuguese",
                    "pl": "Polish", "sv": "Swedish", "da": "Danish", "no": "Norwegian", "fi": "Finnish", "ja": "Japanese", "ko": "Korean"}


def metadata_language() -> str:
    """The language Sonarr's titles are best in, where you watch: the name Sonarr gives it (French); empty: none known."""
    return SONARR_LANGUAGES.get(COUNTRY_LANGUAGE.get(sonarr_sync.SETTINGS.get("country", ""), ""), "")


def set_series_language(tvdb: int, name: str) -> None:
    """The series' metadata language in the main Sonarr (Sonarr 5): its titles come in it, Sonarr refreshing it at once."""
    serie = sonarr_sync.sonarr_series({tvdb}).get(tvdb)
    lang = next((l for l in sonarr_sync.sonarr_get("language") if l.get("name") == name), None)
    if not serie or not lang:
        raise web.HTTPNotFound(text=f"Sonarr has no {'language ' + name if serie else 'such series'}")
    full = sonarr_sync.sonarr_get(f"series/{serie['id']}")
    full["language"] = {"id": lang["id"], "name": lang["name"]}
    requests.put(f"{sonarr_sync.sonarr_url()}/{sonarr_sync.SONARR_API}/series/{serie['id']}", json=full, headers=sonarr_sync.sonarr_headers(),
                 timeout=60).raise_for_status()
    serie["language"] = full["language"]  # the library kept here says so too
    clear_sonarr_series_cache()


async def series_fresh(request):
    """One series of the main Sonarr as the page lists it, asked again: its title in its new language, say."""
    try:
        s = await asyncio.to_thread(sonarr_sync.sonarr_get, f"series/{int(request.match_info['series_id'])}")
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e)) from None
    kept = sonarr_sync._series_by_tvdb.get("", (0.0, {}))[1]
    if s.get("tvdbId") in kept:
        kept[s["tvdbId"]] = s  # the library kept here: the sync's labels say its new title too
    clear_sonarr_series_cache()
    return web.json_response(series_entry(s))


async def series_language(request):
    """A series' page, Sonarr 5: its titles in the language where you watch, as its service names its episodes."""
    tvdb, name = int(request.match_info["tvdb"]), metadata_language()
    if not name:
        raise web.HTTPBadRequest(text="Set your country in Settings › General › Region first: the language comes from it")
    try:
        await asyncio.to_thread(set_series_language, tvdb, name)
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=f"Sonarr did not change it: {no_credentials(e)}. Check that Sonarr is running, then try again.") from None
    return web.json_response({"language": name})


COUNTRY_LANGUAGE = {"FR": "fr", "BE": "fr", "CH": "fr", "LU": "fr", "CA": "fr", "DE": "de", "AT": "de", "ES": "es",
                    "MX": "es", "AR": "es", "IT": "it", "NL": "nl", "PT": "pt", "BR": "pt", "PL": "pl", "SE": "sv",
                    "DK": "da", "NO": "no", "FI": "fi", "JP": "ja", "KR": "ko"}


def tmdb_episodes(tmdb_id: int) -> list[dict]:
    """The series' episodes on TMDB, each named in every language that may meet: the series' own, the one where
    you watch (a service names episodes in it: Disney+ France gives Futurama French titles) and English
    (Sonarr's). [{"names": [...], "air_date", "season", "number"}]: TMDB's episode ties its names together, its date
    (and, for two aired the same day, its number) to Sonarr's."""
    get = lambda **params: requests.get(f"https://api.themoviedb.org/3/tv/{tmdb_id}", params={"api_key": tmdb_key(), **params}, timeout=20)
    r = get()
    r.raise_for_status()
    show = r.json()
    seasons = [x["season_number"] for x in show.get("seasons") or []]
    languages = dict.fromkeys([show.get("original_language") or "en", COUNTRY_LANGUAGE.get(sonarr_sync.SETTINGS.get("country", ""), "en"), "en"])
    episodes: dict[tuple, dict] = {}
    for language in languages:
        for i in range(0, len(seasons), 20):  # TMDB appends 20 seasons at most to one request
            r = get(language=language, append_to_response=",".join(f"season/{n}" for n in seasons[i:i + 20]))
            r.raise_for_status()
            for n in seasons[i:i + 20]:
                for e in (r.json().get(f"season/{n}") or {}).get("episodes") or []:
                    ep = episodes.setdefault((n, e.get("episode_number")), {"names": [], "air_date": e.get("air_date"),
                                                                            "season": n, "number": e.get("episode_number")})
                    if e.get("name") and e["name"] not in ep["names"]:
                        ep["names"].append(e["name"])
    return list(episodes.values())


def plain_title(text: str) -> str:
    """A title to compare: no accents, case, punctuation or "(1/2)"; TVDB's part "(2)" as the services write it, "part 2"
    (one or two digits: "Special (2023)" is a year, left as it is)."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    text = re.sub(r"\(\s*(\d{1,2})\s*\)\s*$", r" part \1", re.sub(r"\(\s*\d+\s*/\s*\d+\s*\)", "", text).rstrip())
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


GENERIC_TITLE = re.compile(r"(tba|tbd|tbc|episode|episodio|folge|aflevering|emission)( \d+)?")  # MyTF1's "Émission 7" too


def usable_title(text: str | None) -> str:
    """A title worth comparing, plain; "" for none, a placeholder ("TBA", "Episode 3") or one written mostly
    in another alphabet (TMDB's Japanese title of an anime, before its translations). An episode number
    ahead of the name goes (Molotov's "E6 Franck Dubosc", TVDB's "PAGE 14 Donjon" for Netflix's "Donjon")."""
    letters = [c for c in text or "" if c.isalpha()]
    latin = sum(unicodedata.normalize("NFKD", c).encode("ascii", "ignore").isalpha() for c in letters)
    if letters and latin * 2 < len(letters):  # another alphabet: "修行DEディナー" is not a title "de"
        return ""
    plain = plain_title(text or "")
    if GENERIC_TITLE.fullmatch(plain):
        return ""
    return re.sub(r"^(e|ep|episode|page|chapter|chapitre|capitulo|kapitel) ?\d+ (?=\w)", "", plain)


PART_MARKER = re.compile(r"\(\s*\d+\s*/\s*\d+\s*\)")  # "(1 / 2)": a part of an episode, its slash joins no stories


def first_story(text: str | None) -> str:
    """The first of the stories a title joins with "/", plain: 9Now's "Ep 166 Pretty Little Penny/Passed in Not
    Passed Out" is "pretty little penny"; "" for a title of one story ("24/7" and "(1/2)" join none)."""
    stories = re.split(r"(?<!\d)/(?!\d)", text or "")
    return usable_title(stories[0]) if len(stories) > 1 else ""


def stories(text: str | None) -> tuple[str, ...]:
    """The stories a title joins with "/", plain: ("night shift", "mobbed") for "Night Shift / Mobbed"; () for a title
    of one story."""
    # cut at the slashes that join stories: not one between two digits ("24/7", "(1/2)"), nor a part marker's ("(1 / 2)")
    marked = PART_MARKER.sub(lambda m: m[0].replace("/", "\0"), text or "")
    plain = tuple(usable_title(part.replace("\0", "/")) for part in re.split(r"(?<!\d)/|/(?!\d)", marked))
    return plain if len(plain) > 1 and all(plain) else ()  # a part that names no story ("Episode 3"): its stories are not known


TVDB_TITLES = sonarr_sync.DATA / "tvdb_titles.json"
TVDB_TITLES_DAYS = 7
TVDB_LANGUAGES = {"fr": "fra", "de": "deu", "es": "spa", "it": "ita", "nl": "nld", "pt": "por", "pl": "pol", "sv": "swe",
                  "da": "dan", "no": "nor", "fi": "fin", "ja": "jpn", "ko": "kor"}
SKYHOOK = "https://skyhook.sonarr.tv/v2/tvdb/shows"  # Sonarr's own metadata service: TheTVDB's titles in each language


def tvdb_titles(tvdb_id: int) -> dict[str, str]:
    """The episode titles TheTVDB has in the language where you watch ("S04E04": "Orelsan"), kept a week, as Sonarr 5
    reads them for a series set to that language (SkyHook, Sonarr's metadata service; no key). TheTVDB's website now
    shows its English titles whatever language is asked. Sonarr's own come in the series' language: English, unless set
    otherwise in Sonarr 5. Nothing found, or SkyHook unreachable: nothing, never worse than without."""
    language = TVDB_LANGUAGES.get(COUNTRY_LANGUAGE.get(sonarr_sync.SETTINGS.get("country", ""), ""))
    if not language:
        return {}
    cache = read_json(TVDB_TITLES, {})
    key = f"{tvdb_id}:{language}:skyhook"  # since the website stopped giving translations
    hit = cache.get(key)
    if hit and datetime.now(timezone.utc) - datetime.fromisoformat(hit["checked"]) < timedelta(days=TVDB_TITLES_DAYS):
        return hit["titles"]

    def read(lang: str) -> dict[str, str]:
        r = requests.get(f"{SKYHOOK}/{lang}/{int(tvdb_id)}/official", timeout=20, headers={"User-Agent": f"DownStream/{__version__}"})
        r.raise_for_status()
        return {f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}": re.sub(r"\s+", " ", str(e["title"])).strip()
                for e in r.json().get("episodes") or [] if e.get("title") and e.get("seasonNumber") is not None}
    titles = read(language)
    if not titles:  # SkyHook sometimes answers a series without its titles (fetching them): asked once more, never kept
        time.sleep(2)
        if not (titles := read(language)):
            return {}
    # An episode not translated yet may come with its English title: kept, it would read as a French title and
    # contradict the service's own (Ted Lasso's new season on a French Apple TV+); only true translations stay
    if language != "eng":
        english = read("eng")
        titles = {code: name for code, name in titles.items() if name.casefold() != english.get(code, "").casefold()}
    cache[key] = {"checked": datetime.now(timezone.utc).isoformat(), "titles": titles}
    write_atomic(TVDB_TITLES, json.dumps(cache))
    return titles


TITLE_NUMBER = re.compile(r"(?:^|\D)(\d+)$")  # a plain title's last number: "… part 2", "… episode 2", "… 2"
NUMBER_WORDS = ("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
                "seventeen eighteen nineteen twenty").split()
# "… part two" ends a number too; after a tens word ("twenty one", 21) it is no number of its own
TITLE_NUMBER_WORD = re.compile(rf"(?:^|\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety) | )({'|'.join(NUMBER_WORDS)})$")


@functools.lru_cache(maxsize=1 << 16)  # the same pairs again at the "enough" count, each probe
def same_title(a: str, b: str) -> bool:
    """Two plain titles naming the same episode: a longer one when close (accents, a typo) or one holds the
    other; a short one (a country, under 8 letters) when the same, or spelt alike from the same start (Serbie,
    Serbia) but never merely close (Mali, Malibu; Chili, Chine)."""
    numbers = [last_number(a), last_number(b)]
    if None not in numbers and numbers[0] != numbers[1]:
        # "the ambush part 1" is never "the ambush part 2", nor "rape on trial episode 1" "… episode 2" (0.96
        # alike: each fitted both Sonarr episodes, so neither was matched), however close the rest (by mj23au)
        return False
    if a == b:
        return True
    # compared for every pair of the service's and Sonarr's episodes: the cheap bounds first, before building a
    # matcher (its constructor indexes b, the cost of a long series: 1000 episodes asked a million pairs)
    short = min(len(a), len(b)) < 8
    if short and a[:4] != b[:4]:
        return False
    if not short and (a in b or b in a):
        return True
    at = 0.82 if short else 0.85
    if 2 * min(len(a), len(b)) / (len(a) + len(b)) < at:  # real_quick_ratio(): the lengths alone rule it out
        return False
    if 2 * sum((letters(a) & letters(b)).values()) / (len(a) + len(b)) < at:  # quick_ratio(): the letters they share
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= at


def same_stories(a: tuple[str, ...], b: tuple[str, ...], like) -> bool:
    """Two titles joining the same stories, in any order: as many, each story of one answering one story of the other
    (`like` says when two stories are one), none answering two."""
    if len(a) != len(b):
        return False
    answers: dict[int, int] = {}  # a story of b -> the story of a it answers

    def place(i: int, tried: set[int]) -> bool:
        """Give a's story i one of b's: a free one, or one whose story of a can take another. Each of b's is tried
        once a story, not once an order: many stories alike cost their square, not their factorial."""
        for j, story in enumerate(b):
            if j not in tried and like(a[i], story):
                tried.add(j)
                if j not in answers or place(answers[j], tried):
                    answers[j] = i
                    return True
        return False

    return all(place(i, set()) for i in range(len(a)))


def spelt_alike(a: str, b: str) -> bool:
    """Two stories that are one once their spaces are set aside: "runaround" is "the run around"."""
    return same_title(a, b) or last_number(a) == last_number(b) and same_title(a.replace(" ", ""), b.replace(" ", ""))


def not_another(a: str, b: str) -> bool:
    """Whether two plain titles under the same number can be one episode's. A weaker question than same_title's,
    which finds a title's episode anywhere in a series: here a title that is the other's first or last words says
    no other episode ("wedding" and "the wedding", "cactus" and "cactus hour"), nor one spelt with other spaces
    ("sea dog", "seadog"). One with another number does ("the ambush", "the ambush part 2")."""
    if same_title(a, b) or spelt_alike(a, b):
        return True
    few, many = sorted((a.split(), b.split()), key=len)
    return bool(few) and last_number(a) == last_number(b) and few in (many[:len(few)], many[-len(few):])


@functools.lru_cache(maxsize=1 << 14)
def letters(title: str) -> collections.Counter:
    return collections.Counter(title)


@functools.lru_cache(maxsize=1 << 14)
def last_number(title: str) -> int | None:
    if m := TITLE_NUMBER.search(title):
        return int(m[1])
    return NUMBER_WORDS.index(m[2]) + 1 if (m := TITLE_NUMBER_WORD.search(title)) and not m[1] else None


def titles_of(sonarr_eps: list[dict], tmdb_eps: list[dict], own: bool = True, plain=usable_title) -> dict[int, set]:
    """Every title a Sonarr episode goes by, plain (or as `plain` makes it, `stories` for their stories): Sonarr's
    (unless own is false), and TMDB's in each language for the episode TMDB airs that day; two aired the same day
    (Futurama's S11E01 and E02) are told apart by TMDB's number."""
    by_date: dict[str, list[dict]] = {}
    for e in sonarr_eps:
        if e.get("airDate"):
            by_date.setdefault(e["airDate"], []).append(e)
    titles = {e["id"]: {plain(e.get("title"))} if own else set() for e in sonarr_eps}
    for t in tmdb_eps:
        if t.get("episodeId") in titles:  # a title for that very episode (TVDB's website, in your language)
            titles[t["episodeId"]] |= {plain(n) for n in t.get("names") or []}
            continue
        same_day = by_date.get(t.get("air_date") or "") or []
        if len(same_day) > 1:
            same_day = [e for e in same_day if (e.get("seasonNumber"), e.get("episodeNumber")) == (t.get("season"), t.get("number"))]
        if len(same_day) == 1:
            titles[same_day[0]["id"]] |= {plain(n) for n in t.get("names") or [t.get("name")]}
    return {id_: {t for t in names if t} for id_, names in titles.items()}


def match_by_title(service_eps: list[dict], sonarr_eps: list[dict], tmdb_eps: list[dict]) -> dict[str, dict]:
    """The service's episodes found in Sonarr by their title: service episode ("S26E11", or "S26E12" for all
    its parts) -> {"episodeId", "name"}, and "added" for one only the two last rules below found. The title is looked for in Sonarr's own titles (TVDB's) and in TMDB's,
    whose air date gives the episode in Sonarr. A title that fits two episodes, or that two of the service's
    episodes share, finds nothing; of several that fit a title joining stories with "/", the one its first story
    names is taken. Two more rules then name an episode for a title that found none so, among the episodes still
    free, so they only add to what the whole titles find. A title that is exactly what Sonarr itself calls one
    episode names it, when the others fit only through a title TMDB dates to them (#321). And a title that joins
    stories is looked for by them, by the most exact evidence there is: the same stories in any order, else stories
    that are alike, else stories spelt with other spaces (#322)."""
    named = [(title, id_) for id_, titles in titles_of(sonarr_eps, tmdb_eps).items() for title in titles]
    key = lambda t: f"S{t['season']:02}E{t['number']:02}"
    keys_by_name: dict[str, set] = {}
    for t in service_eps:
        keys_by_name.setdefault(usable_title(t.get("name")), set()).add(key(t))
    exact: dict[int, set] = {}  # a Sonarr episode -> the service's names that are its very title
    for title, id_ in named:
        if title in keys_by_name:
            exact.setdefault(id_, set()).add(title)
    elsewhere = lambda id_, name: bool(exact.get(id_)) and name not in exact[id_]

    def one_of(t: dict, name: str, ids: set[int]) -> set[int]:
        """Of several episodes a title fits, the one it names, when it names one."""
        if len(ids) > 1:
            # one that has its very title elsewhere on the service is that one, not this: iPlayer's "Back on the
            # Psych Ward" fits Sonarr's "Back in the Psych Ward" and "On the Psych Ward", the latter its own S01E17
            # (by mj23au)
            ids = {i for i in ids if not elsewhere(i, name)}
        if len(ids) > 1 and (first := first_story(t.get("name"))):
            # stories joined by "/" hold both their titles: the first names the episode (9Now's RBT Ep 166 is
            # "Pretty Little Penny", its second story a 2024 episode's); none so named, nothing is picked as before.
            # An episode titled with the whole of it comes first: it is that one, not an older one named by a story
            ids = next((pick for want in (name, first) if (pick := {i for title, i in named if title == want and i in ids})), ids)
        return ids

    def agreed(found: dict[str, list]) -> dict[str, dict]:
        """The service episodes found: every part of one names the same Sonarr episode, which no other one names."""
        matches = {k: {"episodeId": hits[0][1], "name": re.sub(r"\s*\(\s*\d+\s*/\s*\d+\s*\)$", "", (hits[0][2] or "")[:300].rstrip())}
                   for k, hits in found.items() if len({h[1] for h in hits}) == 1}
        claims = collections.Counter(m["episodeId"] for m in matches.values())
        return {k: m for k, m in matches.items() if claims[m["episodeId"]] == 1}  # one Sonarr episode, two of theirs: neither

    def found_in(ids_by_title) -> dict[str, list]:
        found: dict[str, list] = {}
        for t, ids in ids_by_title:
            if len(ids) == 1:
                found.setdefault(key(t), []).append((t.get("part"), next(iter(ids)), t.get("name")))
        return found

    listed = [(t, name) for t in service_eps if (name := usable_title(t.get("name"))) and len(keys_by_name[name]) == 1]
    fits = [[(other, id_) for other, id_ in named if same_title(name, other)] for _, name in listed]
    whole = [one_of(t, name, {id_ for _, id_ in hits}) for (t, name), hits in zip(listed, fits)]
    matches = agreed(found_in((t, ids) for (t, _), ids in zip(listed, whole)))
    # Left over: Sonarr's title as the last part of the service's ("Brazil" for iPlayer's "Investigates: Sex in
    # Strange Places: Brazil"), when that part is the whole of one Sonarr title still unmatched, no number in it, and
    # no other service title ends so (by mj23au)
    taken = {m["episodeId"] for m in matches.values()}
    tails: dict[int, list] = {}
    for t in service_eps:
        if key(t) in matches or ":" not in str(t.get("name") or ""):
            continue
        tail = usable_title(str(t["name"]).rsplit(":", 1)[1])
        if not tail or re.search(r"\d", tail):
            continue
        ids = {id_ for title, id_ in named if title == tail and id_ not in taken}
        if len(ids) == 1:
            tails.setdefault(ids.pop(), []).append(t)
    for id_, ts in tails.items():
        if len({key(t) for t in ts}) == 1:
            matches[key(ts[0])] = {"episodeId": id_, "name": str(ts[0].get("name") or "")[:300].rstrip()}

    # What follows only adds to the above: for a service episode none of whose parts named an episode, and never an
    # episode already named, even by a title that lost it to another
    settled = set(matches) | {key(t) for (t, _), ids in zip(listed, whole) if len(ids) == 1}
    taken = {m["episodeId"] for m in matches.values()} | {next(iter(ids)) for ids in whole if len(ids) == 1}
    open_ = [i for i, ((t, _), ids) in enumerate(zip(listed, whole)) if len(ids) != 1 and key(t) not in settled]
    # what Sonarr itself calls an episode: its title, and TVDB's for that very episode, never TMDB's guess by air date
    own = titles_of(sonarr_eps, [t for t in tmdb_eps if t.get("episodeId")])
    for i in open_:  # the one fit through Sonarr's own title, when that title is the name itself (#321)
        name, sure = listed[i][1], whole[i] & {id_ for other, id_ in fits[i] if other in own[id_]}
        if len(sure) == 1 and name in own[next(iter(sure))] and not sure & taken:
            whole[i] = sure
    taken |= {next(iter(whole[i])) for i in open_ if len(whole[i]) == 1}
    told = [(story, id_) for id_, titles in titles_of(sonarr_eps, tmdb_eps, plain=stories).items() for story in titles]
    by_stories: dict[tuple, list] = {}
    for story, id_ in told:
        by_stories.setdefault(tuple(sorted(story)), []).append(id_)
    for i in open_:
        (t, name), mine = listed[i], stories(listed[i][0].get("name"))
        if len(whole[i]) != 1 and mine:
            # by its stories, at the first level that finds any: an alike spelling never replaces an exact one, even
            # one that is not free (already named, or its very title another of the service's: both claiming it would
            # lose it for both). Then nothing is taken in its place
            levels = (
                lambda: by_stories.get(tuple(sorted(mine)), []),
                lambda: [id_ for story, id_ in told if same_stories(mine, story, same_title)],
                lambda: [id_ for story, id_ in told if same_stories(mine, story, spelt_alike)],
            )
            best = next((hits for level in levels if (hits := level())), [])
            whole[i] = one_of(t, name, {id_ for id_ in best if id_ not in taken and not elsewhere(id_, name)})
    # marked, so the caller can tell what it knew before from what was added
    return {**matches, **{k: {**m, "added": True} for k, m in agreed(found_in((listed[i][0], whole[i]) for i in open_)).items()}}


def list_titles(show: dict) -> list[dict]:
    """The series' titles on its service, with its profile, proxy and service options: nothing downloaded."""
    dl, own = sonarr_sync.stacked(show, read_config())
    params = sign_in_params(dl)
    if service := options.to_params(own, options.service_specs(sonarr_sync.service_entry(show["service"]))):
        params["service_params"] = service
    return sonarr_sync.backend_for(show["service"]).call("POST", "/api/list-titles", json={**params, "service": show["service"], "title_id": str(show["title"])})["titles"]


SEASON_MAP_FROM = 3  # episodes listed, at least, for a season map to be suggested


def season_map_holds(season: int, theirs: int, every: list[dict], available: dict) -> bool:
    """A suggested map (Sonarr's `season` as the service's `theirs`) worth offering: Sonarr's season has aired, and
    the service's season isn't already where another Sonarr season's episodes are found. Without dates, the latest
    seasons are paired in order: a season Sonarr announces and the service hasn't got yet shifted every one by one
    (Silo's 4 as 3, 3 as 2, 2 as 1, though its seasons 1 to 3 are found under their own numbers)."""
    now = datetime.now(timezone.utc).isoformat()
    if not any(e["seasonNumber"] == season and (e.get("airDateUtc") or "9") <= now for e in every):
        return False
    owner = {e["id"]: e["seasonNumber"] for e in every}
    return all(owner.get(i) == season for i, m in available.items() if int(m["service"][1:].split("E")[0]) == theirs)



def titled_elsewhere(season: int, theirs: int, every: list[dict], available: dict) -> bool:
    """A suggested map (Sonarr's `season` as the service's `theirs`) that the titles contradict: an episode of that
    season found by its very title under another number than the map would ask. A flat page (iPlayer's Stacey
    Dooley: 27 unnumbered one-offs as S01, three as S02, no dates) had the latest seasons paired in order, 9 as 1 and
    10 as 2, while S10E01's title is its S01E27 and S09E03's its S01E26, not S01E03 (by mj23au)."""
    for e in every:
        m = available.get(e["id"]) if e["seasonNumber"] == season else None
        if m and m.get("match") == "title" and m.get("same") and m["service"].split(".")[0] != f"S{theirs:02}E{e['episodeNumber']:02}":
            return True
    return False


SEASON_STEM = re.compile(r"\s*[-:,]?\s*(?:\(\s*(?:part\s*)?\d+\s*\)|(?:part|episode|ep\.?|chapter)\s*\d+|\d+)\s*$", re.IGNORECASE)


def season_stem(titles: list) -> str:
    """The show's own name in a season's episode titles, when most of them share it once numbered off: "Apollo Has
    Fallen (3)" -> "Apollo Has Fallen". "" when no name stands out (titles of their own, "Pilot", "The Ride")."""
    stems = [SEASON_STEM.sub("", str(t or "")).strip(" -:,") for t in titles]
    stems = [s for s, t in zip(stems, titles) if s and s != str(t or "").strip()]  # only titles that had a number
    if not stems:
        return ""
    best = max(set(stems), key=stems.count)
    return best if stems.count(best) * 2 > len(titles) and len(best) >= 4 and usable_title(best) else ""


def page_of_season(show: dict, name: str, aired: int) -> dict | None:
    """A show of its own on the series' service for one of its seasons: one search result of that very name, not the
    series' own page, whose listing holds at least half of the season's aired episodes in one of its seasons."""
    dl, _ = sonarr_sync.stacked(show, read_config())  # as search_series_url: the series' profile and proxy
    params = sign_in_params(dl)
    try:
        found = sonarr_sync.backend_for(show["service"]).call("POST", "/api/search", json={**params, "service": show["service"], "query": name})
    except UnshackleError as e:
        print(f"Search {show['service']} for {name!r}: {no_credentials(e)}", flush=True)
        return None
    same = [r for r in found.get("results") or [] if title_key(str(r.get("title") or "")) == title_key(name)
            and (r.get("url") or r.get("id")) and str(r.get("url") or r.get("id")) != str(show.get("title"))]
    if len(same) != 1:
        return None
    url = str(same[0].get("url") or same[0].get("id"))
    try:
        listed = [t for t in list_titles({**show, "title": url}) if t.get("type") == "episode"]
    except (UnshackleError, requests.RequestException):
        return None
    counts: dict[int, int] = {}
    for t in listed:
        counts[int(t.get("season") or 0)] = counts.get(int(t.get("season") or 0), 0) + 1
    if not counts:
        return None
    season, count = max(counts.items(), key=lambda kv: kv[1])
    return {"url": url, "name": str(same[0].get("title") or name), "count": count, **({"season": season} if season != 1 else {})} \
        if count * 2 >= aired else None


def suggest_pages(show: dict, series_id: int, found: dict, pages: dict) -> dict:
    """Sonarr seasons aired and found nowhere on the page, with the show of their own the service has for them, by
    their episode titles' name (Has Fallen's S02, "Apollo Has Fallen (1)…(8)", is SBS's "Apollo Has Fallen"): the
    Episodes tab offers it. Only when asked from the page: a search and a listing for each such season (by mj23au)."""
    now = datetime.now(timezone.utc).isoformat()
    seasons: dict[int, list] = {}
    for e in sonarr_sync.sonarr_get("episode", seriesId=series_id) if series_id else []:
        if e["seasonNumber"] > 0 and e.get("airDateUtc") and e["airDateUtc"] <= now:
            seasons.setdefault(e["seasonNumber"], []).append(e)
    out = {}
    missing = [(s, eps) for s, eps in sorted(seasons.items()) if s not in pages and not any(e["id"] in found["available"] for e in eps)]
    for season, eps in missing[-2:]:  # ponytail: the latest two only, a long series the service has little of asks no more
        if (name := season_stem([e.get("title") for e in eps])) and (page := page_of_season(show, name, len(eps))):
            out[str(season)] = page
    return out


def probe_series(show: dict, series_id: int, title: str = "", discover: bool = False) -> dict:
    """List the series on its service (nothing downloaded) and check the next episodes against Sonarr. A season on a
    page of its own (season_pages) is checked against that page alone, and the main page against the rest (by mj23au)."""
    pages = {int(k): v for k, v in (show.get("season_pages") or {}).items() if (v or {}).get("url")}
    if show.get("page_of"):
        return probe_one(show, series_id, title, None)
    if not pages:
        found = probe_one(show, series_id, title, None)
        if discover:
            found["page_suggest"] = suggest_pages(show, series_id, found, pages)
        return found
    found = probe_one(show, series_id, title, {"not": set(pages)})
    found["pages"] = {}
    for season in sorted(pages):
        try:
            part = probe_one(sonarr_sync.season_page(show, season), series_id, title, {"only": {season}})
        except (UnshackleError, requests.RequestException, ValueError) as e:
            if getattr(e, "retry_after", 0):
                raise  # serve's limit: no other page asked now
            found["pages"][str(season)] = {"url": pages[season]["url"], "error": no_credentials(e)[:200]}
            continue
        found["available"].update(part["available"])
        found["titles"] += [{**t, "page": season} for t in part["titles"]]  # by the page's own numbering, for the page's preview
        found["checks"] = sorted(found["checks"] + part["checks"], key=lambda c: c.get("air") or "")[-4:]
        found["pages"][str(season)] = {"url": pages[season]["url"], "count": part["count"], "series": part.get("series")}
    if discover:
        found["page_suggest"] = suggest_pages(show, series_id, found, pages)
    return found


def probe_one(show: dict, series_id: int, title: str, seasons: dict | None) -> dict:
    """probe_series for one page: Sonarr's episodes all, or {"only": seasons} or {"not": seasons}."""
    titles = list_titles(show)
    service_eps = [t for t in titles if t.get("type") == "episode"]
    by_key = {}
    for t in service_eps:
        key = f"S{t['season']:02}E{t['number']:02}" + (f".{t['part']}" if t.get("part") else "")
        by_key[key] = t
        by_key.setdefault(f"S{t['season']:02}E{t['number']:02}", t)  # a split episode answers to its plain number too
    every = sonarr_sync.sonarr_get("episode", seriesId=series_id) if series_id else []
    if seasons:  # a season on a page of its own is looked for there only
        keep = (lambda n: n in seasons["only"]) if "only" in seasons else (lambda n: n not in seasons["not"])
        every = [e for e in every if keep(e["seasonNumber"])]
    sonarr = [e for e in every if e["seasonNumber"] > 0]
    sonarr_eps = [{"season": e["seasonNumber"], "air_date": (e.get("airDateUtc") or "")[:10] or None} for e in sonarr]
    now = datetime.now(timezone.utc).isoformat()
    aired = sorted((e for e in sonarr if e.get("airDateUtc") and e["airDateUtc"] <= now), key=lambda e: e["airDateUtc"])
    coming = sorted((e for e in sonarr if e.get("airDateUtc") and e["airDateUtc"] > now), key=lambda e: e["airDateUtc"])
    name = show.get("file_name") or title
    dots = lambda text: re.sub(r"[^\w-]+", ".", text).strip(".")
    checked = aired[-3:] + coming[:1]  # checked below, once the titles are matched
    seasons = {}
    for t in service_eps:
        seasons[t["season"]] = seasons.get(t["season"], 0) + 1
    tmdb_eps = []  # with a TMDB key, its titles too; Sonarr's own always count
    info = sonarr_sync.sonarr_get(f"series/{series_id}") if series_id else {}
    if tmdb_key() and (tmdb_id := info.get("tmdbId")):
        try:
            tmdb_eps = tmdb_episodes(tmdb_id)
        except requests.RequestException as e:
            print(f"TMDB: no titles for {title}: {tmdb_error(e)}", flush=True)
    local = {}  # TVDB's titles in your language, by Sonarr's episode: its own numbering, so no date is needed
    if info.get("tvdbId"):
        try:
            names = tvdb_titles(info["tvdbId"])
            local = {e["id"]: names[k] for e in every if (k := f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}") in names}
        except (requests.RequestException, ValueError) as e:  # SkyHook down or answering otherwise: without them
            print(f"TVDB: no titles for {title}: {type(e).__name__}", flush=True)
    tmdb_eps = tmdb_eps + [{"episodeId": i, "names": [n]} for i, n in local.items()]
    found = match_by_title(service_eps, every, tmdb_eps)  # the service's episodes found by their title, whatever their number
    # the titles its two last rules added are laid over the result at the end: until then every episode is found as
    # before them, so an added title names its own episode and changes how no other is found
    added = {key: m for key, m in found.items() if m.get("added")}
    by_title = {key: m for key, m in found.items() if key not in added}
    titled = {m["episodeId"]: key for key, m in by_title.items()}
    # The service's titles meet ours often enough (a language in common): one that meets none of an episode's
    # titles then says another episode, whatever its number (RMC+'s S01E03 "France" is not TVDB's "Mali").
    names = [n for t in service_eps if (n := usable_title(t.get("name")))]
    enough = lambda hits: hits >= 3 and hits >= len(names) / 4
    # ...and they say so where both number an episode alike: most of those pairs then bear the same title. Words
    # alike in two languages (Jimmy, Danger, Surprise) meet often enough on a French Disney+ against English titles
    # (Shifting Gears), yet its "Aménagements" is Sonarr's "Accommodations" under the very same number
    pairs = [(a, b) for e in every if (a := usable_title((by_key.get(sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]) or "") or {}).get("name")))
             and (b := usable_title(e.get("title")))]
    # ...unless the titles that do meet sit mostly under other numbers: then the numbering differs, not the language
    # (RMC+'s J'irai dormir chez vous: "Mali" is Sonarr's S01E03 and its S17E02), and a title still says another episode
    own_key = {e["id"]: sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]) for e in every}
    moved = sum(key.split(".")[0] != (own_key.get(m["episodeId"]) or "").split(".")[0] for key, m in by_title.items())
    agreeing = not pairs or 2 * sum(same_title(a, b) for a, b in pairs) >= len(pairs) or 2 * moved > len(by_title)
    comparable = enough(len(by_title)) and agreeing
    # Sonarr's own titles weigh only in the service's language (French, J'irai dormir), not in English against
    # a French Disney+ (Futurama): there, an episode with no French title from TMDB has nothing to contradict.
    ours = {usable_title(e.get("title")) for e in every} - {""}
    known = titles_of(every, tmdb_eps, own=agreeing and enough(sum(any(same_title(n, o) for o in ours) for n in names)))
    own_titles = titles_of(every, tmdb_eps)  # for "same": a title match that is the episode's very title, once plain
    own_stories = titles_of(every, tmdb_eps, plain=lambda name: tuple(sorted(stories(name))))  # and its very stories, in any order
    mapped = show.get("episode_map") or {}
    available = {}  # every Sonarr episode the service has, for the Episodes tab: by number and title, by title, by number

    def by_its_title(key: str, match: dict) -> dict:
        # "same": not merely close (by mj23au, #12); the first of its stories counts as its very title too, and so do
        # the same stories in another order (stories only alike do not)
        theirs_name, id_ = match["name"], match["episodeId"]
        same = bool({usable_title(theirs_name), first_story(theirs_name)} & own_titles.get(id_, set())
                    or tuple(sorted(stories(theirs_name))) in own_stories.get(id_, set()))
        return {"service": key, "name": theirs_name, "match": "title", **({"same": True} if same else {})}

    # A season of the service the numbering gives another Sonarr season (Koh-Lanta's S34 as MyTF1's S29) is that one's:
    # Sonarr's own S29 (2023) is not asked there by its number
    claimed = {}
    for k in {e["seasonNumber"] for e in every if e["seasonNumber"] > 0}:
        if (first := sonarr_sync.service_episode(show, k, 1)) and int(first[1:].split("E")[0]) != k:
            claimed[int(first[1:].split("E")[0])] = k
    for e in every:
        sxxeyy = f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
        theirs = sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"])
        hit = by_key.get(theirs or "")
        if e["id"] in titled:
            key = titled[e["id"]]
            available[e["id"]] = by_its_title(key, by_title[key])
        elif hit and (theirs or "").split(".")[0] not in by_title \
                and claimed.get(int(theirs[1:].split("E")[0]), e["seasonNumber"]) == e["seasonNumber"]:  # nor another season's
            theirs_name = usable_title(hit.get("name"))
            clash = comparable and theirs_name and known[e["id"]] and not any(not_another(theirs_name, t) for t in known[e["id"]])
            if sxxeyy in mapped or not clash:
                available[e["id"]] = {"service": theirs, "name": hit.get("name")}
    # Numbered from the series' first episode (Netflix's anime: Sonarr's S02E01, the 13th, is its S02E13; a single
    # season on 6play): by Sonarr's absolute number, in the episode's season, else in the first. Only a number no
    # other episode has there, and whose title doesn't say another episode.
    taken = {a["service"] for a in available.values()}
    for e in every:
        absolute = e.get("absoluteEpisodeNumber")
        if e["id"] in available or not absolute or e["seasonNumber"] < 1 or f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}" in mapped:
            continue
        for key in dict.fromkeys((f"S{e['seasonNumber']:02}E{absolute:02}", f"S01E{absolute:02}")):
            hit = by_key.get(key)
            theirs_name = usable_title((hit or {}).get("name"))
            # the number here is worked out, not the episode's own: the title must be the episode's (same_title)
            clash = comparable and theirs_name and known[e["id"]] and not any(same_title(theirs_name, t) for t in known[e["id"]])
            if hit and key not in taken and key not in by_title and not clash:
                available[e["id"]] = {"service": key, "name": hit.get("name"), "match": "absolute"}
                taken.add(key)
                break
    by_hand = {e["id"] for e in every if f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}" in mapped}
    for key, match in added.items():  # its service episode is that Sonarr episode's now, and no other's by its number
        had = [id_ for id_, have in available.items() if have["service"].split(".")[0] == key]
        if by_hand & {match["episodeId"], *had}:
            continue  # a number given by hand stands: an added title does not take it, nor move that episode
        for id_ in had:
            del available[id_]
        available[match["episodeId"]] = by_its_title(key, match)
    checks = []
    for e in checked:  # as the sync and the Episodes tab find them: by title too, not by number alone (by mj23au)
        sxxeyy = f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
        theirs = sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"])
        if have := available.get(e["id"]):
            theirs, hit = have["service"], by_key.get(have["service"]) or {"name": have.get("name")}
        else:
            hit = by_key.get(theirs or "")
        checks.append({
            "sxxeyy": sxxeyy, "service": theirs, "aired": e["airDateUtc"] <= now, "air": e["airDateUtc"], "hasFile": e.get("hasFile"),
            "found": bool(hit), "name": (hit or {}).get("name"), "file": f"{dots(name)}.{sxxeyy}….mkv" if name else None,
        })
    suggested = {k: v for k, v in suggest_season_map(sonarr_eps, service_eps).items()
                 if not titled_elsewhere(k, v, every, available)}
    return {
        "available": available,
        # whether the service's titles and Sonarr's agree where both number an episode alike: when they don't, the
        # page offers Sonarr's titles in your language (Sonarr 5)
        "titlesAgree": agreeing,
        # the service's numbers some Sonarr episode's title points to
        "titled": sorted(set(by_title) | {a["service"].split(".")[0] for a in available.values() if a.get("match") == "title"}),
        "local_titles": local,  # TVDB's titles in your language, for the page to show over Sonarr's "TBA"
        # everything the service lists, as it numbers it: what a download's own numbering can ask for
        "titles": [{"key": f"S{t['season']:02}E{t['number']:02}", "part": t.get("part"), "name": t.get("name")} for t in service_eps],
        "series": service_eps[0].get("series_title") if service_eps else None,
        "count": len(service_eps),
        "seasons": [{"season": k, "episodes": v} for k, v in sorted(seasons.items())],
        "checks": checks,
        # never from a listing of one or two episodes: a link to one episode (iPlayer's /episode/) would send a whole
        # Sonarr season to that episode's season
        "season_map": {str(k): v for k, v in suggested.items()
                       if (show.get("season_map") or {}).get(k) != v and season_map_holds(k, v, every, available)}
        if len(service_eps) >= SEASON_MAP_FROM else {},
    }


SERVICE_LISTS = sonarr_sync.DATA / "service_lists.json"  # the last "What's on <service>?" of each series
SERVICE_LIST_EVERY = timedelta(days=7)  # each series' listing is asked again in the background after this
SERVICE_LIST_PAUSE = 2.0  # seconds between two series asked of their services


SERVICE_LIST_FORMAT = 2  # 2: title matches say whether they are the episode's very title ("same", 1.5.0)
service_lists_lock = threading.Lock()  # the sync's threads and the page's checks write it at once


def keep_service_list(tvdb: int, show: dict, found: dict, qualities: dict | None = None, elsewhere: dict | None = None,
                      expected_checked: str | None = None) -> str | None:
    """The listing, each season's best quality there (season_qualities) and the seasons found on other services
    (seasons_elsewhere): a listing without them keeps the last ones for the same service and URL."""
    with service_lists_lock:
        lists = read_json(SERVICE_LISTS, {})
        now = datetime.now(timezone.utc).isoformat()
        was = lists.get(str(tvdb))
        if expected_checked is not None and (not same_listing(was, show) or was.get("checked") != expected_checked):
            return None  # a newer refresh owns the listing now
        kept = {k: was[k] for k in ("qualities", "qualities_checked", "elsewhere", "elsewhere_checked")
                if k in was} if same_listing(was, show) else {}
        if qualities is not None:
            kept.update(qualities=qualities, qualities_checked=now)
        if elsewhere is not None:
            kept.update(elsewhere=elsewhere, elsewhere_checked=now)
        lists[str(tvdb)] = {"checked": expected_checked or now, "service": show["service"], "title": str(show["title"]),
                            "numbering": listing_numbering(show),
                            "pages": {k: {"url": v["url"], "count": v["count"]} for k, v in (found.get("pages") or {}).items() if "count" in v},  # listed, even empty
                            "available": found["available"], "titles": found["titles"], "local_titles": found.get("local_titles") or {},
                            "titlesAgree": found.get("titlesAgree", True), "v": SERVICE_LIST_FORMAT, **kept}
        write_atomic(SERVICE_LISTS, json.dumps(lists))
        return lists[str(tvdb)]["checked"]


def title_matches(show: dict, ep: dict) -> dict:
    """For the sync, before a download: where the service has each Sonarr episode (by number, title or absolute
    number: Sonarr id -> {"service", "match"}) and every number it lists, the list kept for the page too."""
    found = probe_series(show, ep["seriesId"], ep["series"]["title"])
    if not sonarr_sync.instance() and not show.get("page_of"):  # the page's list holds the main Sonarr's episode ids
        keep_service_list(ep["series"]["tvdbId"], show, found)
    titles = [t for t in found["titles"] if not t.get("page")]  # a season page's numbers are not the main page's
    listed = {t["key"] + (f".{t['part']}" if t.get("part") else "") for t in titles} | {t["key"] for t in titles}
    return {"available": {int(i): m for i, m in found["available"].items()}, "listed": listed,
            "titled": set(found.get("titled") or ())}  # the numbers another episode's title gives


sonarr_sync.find_by_title = title_matches


def release_learned(tvdb: int, at: str, day: int) -> bool:
    """A release time the sync learnt (release_learn): in the series' settings, as if typed on its page. Whether it wrote it."""
    with CONFIG_LOCK:
        config = read_config()
        show = config["series"].get(tvdb)
        if not show or show.get("release_time"):
            return False  # gone, or set meanwhile: never over one set by hand
        show["release_time"] = at
        if day:
            show["release_day"] = day
        write_config(config)
    return True


sonarr_sync.on_release_learned = release_learned


def listing_numbering(show: dict) -> str:
    """The settings a listing matched Sonarr's episodes by: changed, the listing no longer holds."""
    picked = {k: show[k] for k in (*sonarr_sync.FALLBACK_NUMBERING, "season_pages") if show.get(k)}
    return json.dumps(json.loads(json.dumps(picked)), sort_keys=True)  # season numbers as text, as read back from the file


def same_listing(hit: dict | None, show: dict) -> bool:
    """A kept listing that is of the service, URL and numbering the series has now."""
    return bool(hit) and hit.get("service") == show.get("service") and hit.get("title") == str(show.get("title")) \
        and hit.get("numbering", "{}") == listing_numbering(show)


async def service_list(request):
    """The series' last check of what its service has, whatever its age (the page says it), for the service and
    URL it has now: the weekly refresh keeps it current."""
    tvdb = request.match_info["tvdb"]
    lists = await asyncio.to_thread(read_json_cached, SERVICE_LISTS, {})
    hit = lists.get(tvdb)
    show = (_read_config_raw().get("series") or {}).get(int(tvdb)) or {}
    return web.json_response(hit if same_listing(hit, show) else None)


EVERY_TRACK = {"name": "every track", "steps": [{"codec": "", "range": ""}]}  # list_tracks asks every range for it


def season_qualities(show: dict, serie: dict, found: dict, before: dict | None = None) -> dict | None:
    """Each season's best video and audio on the service, {season: {"video", "audio"}}: the tracks of its latest
    episode the listing found, one list-tracks a season (a login each), as a service has a season in one quality.
    A season that fails keeps its answer from before; None when every season asked failed (asked again next hour)."""
    config, latest = sonarr_sync.read_file(), {}
    available = {str(k): v for k, v in found["available"].items()}  # Sonarr's ids: numbers until read back from the file
    for e in sonarr_sync.sonarr_get("episode", seriesId=serie["id"]):
        if e["seasonNumber"] > 0 and str(e["id"]) in available and e["episodeNumber"] > latest.get(e["seasonNumber"], {}).get("episodeNumber", 0):
            latest[e["seasonNumber"]] = e
    out, asked, failed = {}, 0, 0
    for season, e in sorted(latest.items()):
        page = sonarr_sync.season_page(show, season)
        try:
            request = sonarr_sync.download_request(page, config, available[str(e["id"])]["service"],
                                                   sonarr_sync.episode_folder({**e, "series": serie}))
            if request.get("remote"):
                continue  # a --remote download lists no tracks
            asked += 1
            parts = sonarr_sync.list_tracks(page, config, request, EVERY_TRACK)
        except (UnshackleError, ValueError) as err:
            if getattr(err, "retry_after", 0):
                raise  # serve's limit: the pass stops (refresh_service_lists)
            print(f"Qualities on {page['service']}: {serie['title']} S{season:02}: {err}", flush=True)
            failed += 1
            if str(season) in (before or {}):
                out[str(season)] = before[str(season)]
            continue
        finally:
            time.sleep(SERVICE_LIST_PAUSE)
        video = [t for p in parts for t in p.get("video") or []]
        audio = [t for p in parts for t in p.get("audio") or []]
        layout = lambda c: tuple(int(n) for n in str(c or 0).split(".") if n.isdigit())  # 2.0, 5.1, or "5.1.4" (immersive)
        best_audio = max(audio, key=lambda t: (layout(t.get("channels")), bool(t.get("atmos")), int(t.get("bitrate") or 0)), default=None)
        best_video = max(video, key=lambda t: (sonarr_sync.eq_height(t), (t.get("range") or "SDR") != "SDR", int(t.get("bitrate") or 0)), default=None)
        out[str(season)] = {
            "video": sonarr_sync.track_label(best_video) if best_video else "",
            "audio": " ".join(filter(None, [best_audio.get("codec_display") or best_audio.get("codec"), str(best_audio["channels"]) if best_audio.get("channels") else "",
                                            "Atmos" if best_audio.get("atmos") else ""])) if best_audio else ""}
    return None if asked and failed == asked else out


def refresh_service_lists(now: datetime) -> int:
    """List again each series whose listing is a week old, missing, or of another service or URL: the main Sonarr's
    series only, as the page's listings hold its episode ids. A failed one is asked again at the next hourly look.
    How many were listed."""
    ready = lambda show: bool(show and show.get("service") and show.get("title"))
    series, lists = read_config()["series"], read_json(SERVICE_LISTS, {})
    fresh = lambda hit, key: bool(hit.get(key)) and now - datetime.fromisoformat(hit[key]) < SERVICE_LIST_EVERY
    # a sync's listing before each download keeps "checked" new: the qualities have their own
    due = [tvdb for tvdb in sorted(sonarr_sync.sonarr_series({k for k, v in series.items() if ready(v)}))
           if ready(show := series.get(tvdb)) and not (same_listing(hit := lists.get(str(tvdb)), show)
                                                    and fresh(hit, "checked") and fresh(hit, "qualities_checked")
                                                    and fresh(hit, "elsewhere_checked"))]
    library, done = sonarr_sync.sonarr_series(set(due)), 0
    for tvdb in due:  # the whole library was looked at: its series without a service were passed over
        show = read_config()["series"].get(tvdb)  # as it is now: one changed during a long pass is listed as changed
        if not ready(show):
            continue
        serie = library[tvdb]
        try:
            found = probe_series(show, serie["id"], serie["title"])
            if failed := [p["error"] for p in (found.get("pages") or {}).values() if p.get("error")]:
                print(f"What's on {show['service']}: {serie['title']}: a season's page failed ({failed[0]}), asked again next hour", flush=True)
            else:  # a season's page failed: the last whole listing stays
                keep_service_list(tvdb, show, found)  # kept first: a failure asking the qualities keeps the listing
                hit = lists.get(str(tvdb))  # its qualities only for the same service, URL and numbering
                if (qualities := season_qualities(show, serie, found, hit.get("qualities") if same_listing(hit, show) else None)) is not None:
                    keep_service_list(tvdb, show, found, qualities)
                if not (same_listing(hit, show) and fresh(hit, "elsewhere_checked")):
                    keep_service_list(tvdb, show, found, elsewhere=seasons_elsewhere(show, serie, found))
                done += 1
        except (UnshackleError, requests.RequestException, ValueError) as e:
            print(f"What's on {show['service']}: {serie['title']}: {e}", flush=True)
            if getattr(e, "retry_after", 0):  # serve's limit, shared with the downloads: the rest next hour
                break
        time.sleep(SERVICE_LIST_PAUSE)
    return done


def seasons_elsewhere(show: dict, serie: dict, found: dict) -> dict:
    """The seasons missing from the series' service found on another one, offered on its page: {season: {"service",
    "url", "count"}}. Only aired seasons with none of their episodes on the service and no page of
    their own; asked of each other service that searches, by the one result of the series' title whose listing holds
    at least half of the season's aired episodes under that season's number."""
    now = datetime.now(timezone.utc).isoformat()
    available, pages = {str(k) for k in found["available"]}, {int(k) for k in show.get("season_pages") or {}}
    seasons: dict[int, list] = {}
    for e in sonarr_sync.sonarr_get("episode", seriesId=serie["id"]):
        if e["seasonNumber"] > 0 and e.get("airDateUtc") and e["airDateUtc"] <= now:
            seasons.setdefault(e["seasonNumber"], []).append(e)
    wanted = {s: {e["episodeNumber"] for e in eps} for s, eps in seasons.items() if s not in pages
              and not any(str(e["id"]) in available for e in eps)}
    out: dict[str, dict] = {}
    for service in sonarr_sync.all_services() if wanted else []:
        if service["tag"] == show["service"] or not service.get("has_search"):
            continue
        if not (url := search_series_url(service["tag"], serie["title"], limited_raises=True)):
            continue
        try:
            listed = [t for t in list_titles({"service": service["tag"], "title": url}) if t.get("type") == "episode"]
        except (UnshackleError, requests.RequestException) as e:
            if getattr(e, "retry_after", 0):
                raise  # serve's limit: the rest next hour
            print(f"What's on {service['tag']}: {serie['title']}: {e}", flush=True)
            continue
        for season, aired in wanted.items():  # shortcut: by the season's own numbers; a service numbering it otherwise is not found
            held = len(aired & {t.get("number") for t in listed if int(t.get("season") or 0) == season})  # a split episode once
            if str(season) not in out and held * 2 >= len(aired):
                out[str(season)] = {"service": service["tag"], "url": url, "count": held, **({"season": season} if season != 1 else {})}
        time.sleep(SERVICE_LIST_PAUSE)
    return out


async def watch_service_lists():
    """Every hour, the series whose listing is due (refresh_service_lists)."""
    while True:
        await asyncio.sleep(600)  # not at start: Sonarr and the services settle first
        try:
            if read_config()["auth"] and sonarr_sync.SONARR:
                await asyncio.to_thread(refresh_service_lists, datetime.now(timezone.utc))
        except Exception as e:
            print(f"Weekly service listings: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(3000)


async def in_daemon_thread(work):
    """work()'s result, from a thread the shutdown does not wait for (to_thread's are joined: a check of every
    service, stage timeouts and all, would hold the exit)."""
    loop, done = asyncio.get_running_loop(), asyncio.get_running_loop().create_future()

    def settle(result, error) -> None:
        if not done.done():
            done.set_exception(error) if error else done.set_result(result)

    def run() -> None:
        try:
            result, error = work(), None
        except Exception as e:
            result, error = None, e
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            pass  # the loop closed meanwhile: nobody waits for the answer
    threading.Thread(target=run, name="service-check", daemon=True).start()
    return await done


async def watch_service_checks():
    """Once a day, the check of each service (servicecheck.run_if_due)."""
    await asyncio.sleep(600)  # not at start: Sonarr and the services settle first
    while True:
        wait = servicecheck.RETRY_AFTER
        try:
            if read_config()["auth"] and sonarr_sync.SONARR:
                wait = await in_daemon_thread(servicecheck.run_if_due)
        except Exception as e:
            print(f"Service check: {type(e).__name__}: {no_credentials(e)}", flush=True)
        await asyncio.sleep(wait)


async def service_checks(_):
    return web.json_response(servicecheck.state())


async def start_service_check(_):
    if reason := servicecheck.start():
        raise web.HTTPConflict(text=reason)
    return web.json_response(servicecheck.state(), status=202)


async def probe(request):
    body = await json_object(request)
    show = body.get("show") or {}
    if not show.get("service") or not show.get("title"):
        raise web.HTTPBadRequest(text="Pick a service and its URL first")
    show = {**show, "season_map": {int(k): int(v) for k, v in (show.get("season_map") or {}).items()}}
    try:
        inst = sonarr_named(str(body.get("sonarr") or ""))  # a series in another Sonarr only: its episodes there
        found = await asyncio.to_thread(on_sonarr, inst, probe_series, show, int(body.get("seriesId") or 0), str(body.get("title") or ""), True)
        if body.get("tvdbId"):
            checked = await asyncio.to_thread(keep_service_list, int(body["tvdbId"]), show, found)
            try:
                found["elsewhere"] = await asyncio.to_thread(on_sonarr, inst, seasons_elsewhere, show,
                                                           {"id": int(body.get("seriesId") or 0), "title": str(body.get("title") or "")}, found)
            except (UnshackleError, requests.RequestException, ValueError) as err:
                found["elsewhere_error"] = no_credentials(err)
                found["elsewhere"] = read_json(SERVICE_LISTS, {}).get(str(body["tvdbId"]), {}).get("elsewhere", {})
            else:
                await asyncio.to_thread(keep_service_list, int(body["tvdbId"]), show, found, elsewhere=found["elsewhere"], expected_checked=checked)
        return web.json_response({**found, "checked": datetime.now(timezone.utc).isoformat()})
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))


async def release_seen(request):
    """When this series' episodes were seen coming out on the service, and the time that suggests."""
    tvdb = int(request.match_info["tvdb"])
    seen = await asyncio.to_thread(read_json_cached, sonarr_sync.SEEN_FILE, {})
    entries = [e for e in seen.values() if e.get("tvdbId") == tvdb]
    return web.json_response({"suggestion": sonarr_sync.suggest_release(entries), "seen": len(entries)})


async def list_leftovers(_):
    """What waits in the downloads folder, with why: the last run of that episode says it."""
    items = await asyncio.to_thread(sonarr_sync.leftovers)
    config = read_config()
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
    for item in items:
        last = next((c for c in cards if c.get("tvdbId") == item["tvdbId"] and c.get("sxxeyy") == item["sxxeyy"] and c.get("ended")
                     and c.get("instance", "") == item["instance"]), None)
        item.update(series=(last or {}).get("series"), outcome=(last or {}).get("outcome"), cause=(last or {}).get("cause"),
                    sonarr_path=sonarr_sync.seen_by("sonarr_downloads", sonarr_sync.DOWNLOADS / item["folder"],
                                                     {"sonarr_downloads": sonarr_sync.SONARRS[item["instance"]]["downloads"]} if item["instance"] in sonarr_sync.SONARRS else None),
                    by_hand=sonarr_sync.waits_for_hand(item["tvdbId"], config, item["instance"]))
    return web.json_response({"items": items, "days": sonarr_sync.SETTINGS.get("leftovers_days")})


async def leftover_action(request):
    body = await json_object(request)
    folder = str(body.get("folder") or "")
    delete = request.match_info["action"] == "delete"

    def act() -> bool:
        """False: a download uses the folder now (Sonarr emptied it, a new one started into it): left alone."""
        path = sonarr_sync.leftover_path(folder)
        with sonarr_sync.episode_lock(path) as mine:
            if not mine:
                return False
            if delete:
                sonarr_sync.shutil.rmtree(path, True)
            else:
                sonarr_sync.import_leftover(folder)
        return True
    try:
        done = await asyncio.to_thread(act)
    except (RuntimeError, requests.RequestException) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    if not done:
        raise web.HTTPConflict(text="This episode is downloading now: try again once it is done")
    return web.json_response({"done": True})


# ---- Web Push: this device's notifications ----

async def push_key(_):
    return web.json_response({"key": await asyncio.to_thread(sonarr_sync.PUSH.public_key),
                              "devices": len(sonarr_sync.PUSH.subscriptions())})


async def push_subscribe(request):
    body = await json_object(request)
    try:
        await asyncio.to_thread(sonarr_sync.PUSH.subscribe, body.get("subscription") or {}, str(body.get("label") or ""))
    except ValueError as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except OSError as e:
        raise web.HTTPServiceUnavailable(text=f"Could not read the list of devices: {no_credentials(e)}")
    return web.json_response({"devices": len(sonarr_sync.PUSH.subscriptions())})


async def push_unsubscribe(request):
    try:
        await asyncio.to_thread(sonarr_sync.PUSH.unsubscribe, str((await json_object(request)).get("endpoint") or ""))
    except OSError as e:
        raise web.HTTPServiceUnavailable(text=f"Could not read the list of devices: {no_credentials(e)}")
    return web.json_response({"devices": len(sonarr_sync.PUSH.subscriptions())})


# ---- The bell: every notification, the actions waiting for the person first ----

async def inbox(_):
    box = await asyncio.to_thread(sonarr_sync.read_inbox)
    read_at = box.get("read_at") or ""
    return web.json_response({"items": box["items"], "read_at": read_at, "unread": sum(1 for i in box["items"] if i["at"] > read_at)})


async def inbox_action(request):
    if request.match_info["action"] == "read":
        change = lambda box: box.update(read_at=datetime.now(timezone.utc).isoformat())
    else:  # clear
        change = lambda box: box.update(items=[i for i in box["items"] if (i.get("action") and not i["action"].get("done"))])
    await asyncio.to_thread(sonarr_sync.change_inbox, change)
    return await inbox(request)


async def push_test(request):
    endpoint = str((await json_object(request)).get("endpoint") or "")
    sent = await asyncio.to_thread(sonarr_sync.PUSH.send, "DownStream test", "Notifications will show up here.", endpoint or None)
    if not sent:
        raise web.HTTPBadGateway(text=f"The message did not go through ({sonarr_sync.PUSH.last_error or 'this device is no longer subscribed'}): turn notifications off and on again")
    return web.json_response({"sent": sent})


def last_attempts(ids: list[int], batch: str, instance: str):
    """The cards of the episodes' last attempts in that Sonarr ("" the main one; its episode ids are its own),
    newest first: each episode's last one decides."""
    if not sonarr_sync.RUNS_DIR.exists():
        return
    seen = set()
    for card in cards_on_disk():
        episode = card.get("episodeId")
        if episode not in ids or episode in seen or card.get("instance", "") != instance or (batch and card.get("batch") != batch):
            continue
        seen.add(episode)
        yield card


def retried_numbering(ids: list[int], batch: str, instance: str) -> dict | None:
    """The numbering a download was given for itself (from the page: by title, or set for it), which a retry
    of it repeats; None when its last attempt used the series' own. The episodes of one retry come from one
    job, given one numbering: the first found stands for them all."""
    numbering = next((card["numbering"] for card in last_attempts(ids, batch, instance) if card.get("numbering") is not None), None)
    return None if numbering is None else check_numbering(numbering, "the retried download")  # JSON made its season numbers text


def retried_replace(ids: list[int], batch: str, instance: str) -> bool:
    """Whether the attempts a retry repeats were picked with Replace anyway: the retry replaces too (an attempt
    the library kept the same file for is otherwise kept again)."""
    return any(card.get("replace") is True for card in last_attempts(ids, batch, instance))


def retried_audio(ids: list[int], batch: str, instance: str) -> str:
    """The audio language a download was asked in (the API's "audio"), which a retry of it asks again; "" for the series' own."""
    return next((card["audio_override"] for card in last_attempts(ids, batch, instance) if isinstance(card.get("audio_override"), str)), "")


def retried_alike(ids: list[int], instance: str) -> tuple[dict | None, bool, str] | None:
    """The numbering, Replace anyway and audio language an API retry repeats: its episodes' own last attempts',
    None when they differ (episodes of different jobs: one's numbering can't stand for another's)."""
    picks = [(retried_numbering([i], "", instance), retried_replace([i], "", instance), retried_audio([i], "", instance)) for i in ids]
    return picks[0] if all(p == picks[0] for p in picks) else None


def cdm_refusal(ids: list[int]) -> str:
    """Why these episodes can't be downloaded: a service among theirs has no CDM at all. Sonarr is asked
    which series they belong to only when a series' service lacks one."""
    config = read_config()
    shows = {tvdb: s for tvdb, s in config["series"].items() if s.get("service")}
    services = {s["service"] for s in shows.values()} | {p["service"] for s in shows.values() for p in (s.get("season_pages") or {}).values() if p.get("service")}
    lacking = {svc: why for svc in services if (why := sonarr_sync.no_cdm(svc, config))}
    if not lacking:
        return ""
    try:
        episodes = sonarr_sync.chosen_episodes(ids)
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    pages = [sonarr_sync.season_page(show, ep["seasonNumber"]) for ep in episodes if (show := shows.get(ep["series"]["tvdbId"]))]
    return next((lacking[p["service"]] for p in pages  # a device named for the season's service needs no mapping
                 if p["service"] in lacking and not sonarr_sync.stacked(p, config)[0].get("--cdm")), "")


ADMISSION_TIMEOUT = 10.0
ADMISSION_ERRORS: dict[jobs.RefusalCode, tuple[type[web.HTTPException], str]] = {
    "invalid_request": (web.HTTPBadRequest, "Invalid download request"),
    "active_failed_child": (web.HTTPConflict, "Retry the failed item in Activity"),
    "partial_overlap": (web.HTTPConflict, "Episodes already belong to an active job"),
    "retry_conflict": (web.HTTPConflict, "Review the job in Activity"),
    "persistence_failed": (web.HTTPServiceUnavailable, "The download job could not be saved"),
    "reconciliation_failed": (web.HTTPServiceUnavailable, "The download job could not be confirmed"),
    "timeout": (web.HTTPGatewayTimeout, "The download request timed out"),
    "capacity_full": (web.HTTPTooManyRequests, "Too many downloads requested at once"),
    "legacy_queue_invalid": (web.HTTPServiceUnavailable, "Could not restore the legacy download queue"),
}


def admission_refusal(result: jobs.Refused) -> web.HTTPException:
    headers = {"X-Admission-Outcome": result.outcome, "X-Admission-Code": result.code}
    if result.job_id:
        headers["X-Admission-Job-Id"] = result.job_id
    if result.child_id:
        headers["X-Admission-Child-Id"] = result.child_id
    error, fallback = ADMISSION_ERRORS[result.code]
    return error(text=result.message or fallback, headers=headers)


def download_request(ids: list[int], sonarr_name: str, kind: str, replace: bool, numbering: dict | None,
                     **overrides: object) -> jobs.NormalizedJobRequest:
    items = tuple(jobs.episode_item(sonarr_name or None, episode_id) for episode_id in dict.fromkeys(ids))
    effective: dict[str, object] = {"kind": kind, **overrides}
    if kind != "audio_add":
        effective["replace"] = replace
    if numbering is not None:
        effective["numbering"] = numbering
    return jobs.NormalizedJobRequest(None, None, items, effective, sonarr_name or None)


def admit_download(store: jobs.JobStore, request: jobs.NormalizedJobRequest, candidate: str, *,
                   now: datetime | None = None, deadline: float | None = None,
                   cancel_event: threading.Event | None = None,
                   check_new_job: Callable[[], None] | None = None) -> jobs.AdmissionResult:
    refusal = None
    if check_new_job is not None:
        if prior := store.check_admission(request):
            return prior
        try:
            check_new_job()
        except web.HTTPException as error:
            refusal = error

    def refuse_new_job() -> None:
        if refusal is not None:
            raise refusal

    return store.admit(request, job_id=candidate, now=now, deadline=deadline, cancel_event=cancel_event,
                       reserve_slot=lambda: sonarr_sync.reserve_start(candidate, ASKED_AT_ONCE),
                       release_slot=lambda: sonarr_sync.release_reserved_start(candidate),
                       before_write=refuse_new_job if refusal is not None else None)


def start_admitted_direct_download(result: jobs.Added) -> None:
    try:
        thread = sonarr_sync.start_direct_worker(result.job_id)
        if thread is not None:
            with sonarr_sync.capacity_lock:
                sync_threads[:] = [t for t in sync_threads if t.is_alive()]
                sync_threads.append(thread)
    finally:
        sonarr_sync.release_reserved_start(result.job_id)


def start_admitted_download(result: jobs.Added, ids: list[int], **options) -> None:
    thread = None
    try:
        if options.get("kind") == "audio_add":
            thread = add_audio_soon(ids, options["audio"], batch=result.job_id)
        else:
            thread = run_sync(ids, batch=result.job_id, **options)
        if isinstance(thread, jobs.Refused):
            raise admission_refusal(thread)
    finally:
        if not isinstance(thread, threading.Thread):
            sonarr_sync.release_reserved_start(result.job_id)


async def request_admission(store: jobs.JobStore, normalized: jobs.NormalizedJobRequest, batch: str,
                            ids: list[int], *, check_new_job: Callable[[], None], **options) -> jobs.AdmissionResult:
    launch = start_admitted_direct_download if normalized.direct else functools.partial(start_admitted_download, ids=ids, **options)
    started_at = datetime.now(timezone.utc)
    candidate = batch or jobs.generate_job_id(started_at)
    cancelled = threading.Event()
    deadline = time.monotonic() + ADMISSION_TIMEOUT
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(admit_download, store, normalized, candidate, now=started_at,
                              deadline=deadline, cancel_event=cancelled, check_new_job=check_new_job),
            timeout=ADMISSION_TIMEOUT,
        )
    except (asyncio.TimeoutError, TimeoutError, requests.Timeout):
        cancelled.set()
        result = await asyncio.to_thread(store.reconcile_admission, normalized, job_id=candidate, not_before=started_at)
    except asyncio.CancelledError:
        cancelled.set()
        result = await asyncio.to_thread(store.reconcile_admission, normalized, job_id=candidate, not_before=started_at)
        if isinstance(result, jobs.Added):
            await asyncio.to_thread(launch, result)
        raise
    if isinstance(result, jobs.Added):
        await asyncio.to_thread(launch, result)
    return result


async def run_sync_http(ids: list[int], **options) -> None:
    result = await asyncio.to_thread(run_sync, ids, **options)
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)


_durable_run_sync = run_sync
_durable_add_audio_soon = add_audio_soon


def v1_download_request(ids: list[int], options: dict) -> jobs.NormalizedJobRequest:
    overrides = {key: options[key] for key in ("proxy", "video", "audio") if key in options}
    return download_request(ids, options.get("sonarr", ""), options.get("kind", "manual"),
                            options.get("replace", False), options.get("numbering"), **overrides)


async def admit_v1_download(ids: list[int], check_new_job: Callable[[], None], **options) -> dict[str, str]:
    normalized = v1_download_request(ids, options)
    try:
        store = await asyncio.to_thread(sonarr_sync.job_store)
        await asyncio.to_thread(sonarr_sync.ensure_durable_store_migrated, store)
        if run_sync is _durable_run_sync:
            result = await request_admission(store, normalized, "", ids, check_new_job=check_new_job, **options)
        else:
            result = await asyncio.to_thread(store.check_admission, normalized)
            if result is None:
                await asyncio.to_thread(check_new_job)
                result = await asyncio.to_thread(run_sync, ids, **options)
    except jobs.LegacyQueueConversionError:
        raise admission_refusal(jobs.ADMISSION_MIGRATION_REFUSAL) from None
    except jobs.JobStoreError:
        raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)
    if isinstance(result, (jobs.Added, jobs.AlreadyQueued)):
        return {"outcome": result.outcome, "job_id": result.job_id}
    return {}


def admit_v1_grouped_downloads(groups: list[tuple[list[int], dict]], check_new_job: Callable[[], None],
                               deadline: float, cancelled: threading.Event,
                               audio_add: tuple[list[int], str] | None = None) -> dict:
    if audio_add is not None and add_audio_soon is _durable_add_audio_soon:
        ids, audio = audio_add
        groups = [*groups, (ids, {"kind": "audio_add", "audio": audio})]
        audio_add = None
    requests = [v1_download_request(ids, options) for ids, options in groups]
    results: list[jobs.Added | jobs.AlreadyQueued] = []
    pending: set[str] = set()
    audio_batch = f"audio-{secrets.token_hex(16)}" if audio_add else None

    def check(records: tuple[jobs.DownstreamJob, ...]) -> list[jobs.AlreadyQueued | None]:
        active = [record for record in records if record.state in jobs.ACTIVE_JOB_STATES]
        prior = []
        for request in requests:
            result = jobs._existing_admission(active, request)
            if isinstance(result, jobs.Refused):
                raise admission_refusal(result)
            prior.append(result)
        return prior

    refusal = None

    def merge(document: jobs.StoreDocument) -> jobs.StoreDocument:
        results.clear()
        records = list(document.jobs)
        identifiers = {record.id for record in records}
        timestamp = datetime.now(timezone.utc)
        for request, prior in zip(requests, check(document.jobs)):
            if prior is not None:
                results.append(prior)
                continue
            identifier = jobs.generate_job_id(timestamp, identifiers)
            identifiers.add(identifier)
            children = tuple(jobs.JobChild(f"{identifier}:{item.id}", item) for item in request.items)
            state = "paused" if document.paused_all else "waiting"
            records.append(jobs.DownstreamJob(jobs.SCHEMA_VERSION, identifier, request, children,
                                              state, timestamp, timestamp))
            results.append(jobs.Added(identifier))
        return document._replace(jobs=tuple(records))

    def reserve() -> None:
        if refusal is not None:
            raise refusal
        slots = {result.job_id for result in results if isinstance(result, jobs.Added)}
        if audio_batch is not None:
            slots.add(audio_batch)
        with sonarr_sync.capacity_lock:
            occupied = len(sonarr_sync.running_jobs) + len(sonarr_sync.reserved_starts)
            if occupied + len(slots) > ASKED_AT_ONCE or slots & sonarr_sync.reserved_starts:
                raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise admission_refusal(jobs.ADMISSION_TIMEOUT_REFUSAL)
            sonarr_sync.reserved_starts.update(slots)
            pending.update(slots)

    try:
        store = sonarr_sync.job_store() if requests else None
        if store is not None:
            snapshot = sonarr_sync.ensure_durable_store_migrated(store)
            results.extend(result for result in check(snapshot) if result is not None)
        if audio_add or len(results) != len(requests):
            try:
                check_new_job()
            except web.HTTPException as error:
                refusal = error
        with sonarr_sync.jobs_lock:
            if store is not None and len(results) != len(requests):
                store._update(merge, before_write=reserve)
            if audio_batch is not None and audio_batch not in pending:
                reserve()
        for (ids, options), result in zip(groups, results):
            if isinstance(result, jobs.Added):
                pending.remove(result.job_id)
                start_admitted_download(result, ids, **options)
        if audio_add is not None and audio_batch is not None:
            add_audio_soon(*audio_add, batch=audio_batch)
    except jobs.LegacyQueueConversionError:
        raise admission_refusal(jobs.ADMISSION_MIGRATION_REFUSAL) from None
    except jobs.JobStoreError:
        raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
    finally:
        for job_id in pending:
            sonarr_sync.release_reserved_start(job_id)

    if len(results) <= 1:
        return {"outcome": results[0].outcome, "job_id": results[0].job_id} if results else {}
    return {"outcome": "added" if any(isinstance(result, jobs.Added) for result in results) else "already_queued",
            "job_ids": [result.job_id for result in results],
            "jobs": [{"outcome": result.outcome, "job_id": result.job_id} for result in results]}


async def admit_v1_audio_groups(groups: list[tuple[list[int], dict]], check_new_job: Callable[[], None],
                                audio_add: tuple[list[int], str] | None = None) -> dict:
    durable = run_sync is _durable_run_sync and add_audio_soon is _durable_add_audio_soon
    if audio_add or (len(groups) > 1 and run_sync is _durable_run_sync):
        cancelled = threading.Event()
        deadline = time.monotonic() + ADMISSION_TIMEOUT
        operation = asyncio.create_task(asyncio.to_thread(admit_v1_grouped_downloads, groups, check_new_job,
                                                           deadline, cancelled, audio_add))
        try:
            result = await asyncio.wait_for(asyncio.shield(operation), ADMISSION_TIMEOUT)
        except asyncio.TimeoutError:
            cancelled.set()
            result = await operation
        except asyncio.CancelledError:
            cancelled.set()
            with suppress(web.HTTPException):
                await operation
            raise
        return result if durable else {}
    results = [await admit_v1_download(ids, check_new_job, **options) for ids, options in groups]
    return results[0] if len(results) == 1 else {}


async def download(request):
    try:
        return await _download(request)
    except web.HTTPException as error:
        error.text = no_credentials(error.text or error.reason)
        error.headers.setdefault("X-Admission-Outcome", "refused")
        error.headers.setdefault("X-Admission-Code", {
            400: "invalid_request", 409: "still_on_serve", 429: "capacity", 502: "upstream_unavailable",
        }.get(error.status, "refused"))
        raise
    except jobs.LegacyQueueConversionError:
        raise admission_refusal(jobs.ADMISSION_MIGRATION_REFUSAL) from None
    except jobs.JobStoreError:
        raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
    except (requests.RequestException, UnshackleError) as error:
        raise web.HTTPBadGateway(text=no_credentials(error) or "Unshackle could not be reached",
                                 headers={"X-Admission-Outcome": "refused", "X-Admission-Code": "upstream_unavailable"}) from error


DIRECT_FIELDS = {"service", "titleId", "items", "options", "serviceOptions", "outputDir"}
DIRECT_ONLY_KEYS = {"titleId", "title_id", "items", "serviceOptions", "outputDir", "output_dir", "itemIds", "item_ids"}
DIRECT_KEYS = DIRECT_FIELDS | DIRECT_ONLY_KEYS | {"service_options"}
SONARR_KEYS = {"episodeIds", "tvdbId", "episodes", "sonarr", "numbering", "replace"}
RESERVED_FLAGS = {"--wanted", "-w", "--output", "--output-dir", "-o", "--help", "-h", "--version"}


def direct_options(raw: object, specs: list[dict]) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise web.HTTPBadRequest(text="Expected an options object")
    known = {flag: spec for spec in specs for flag in (spec["flag"], spec.get("short")) if flag}
    result: dict[str, object] = {}
    for flag, value in raw.items():
        spec = known.get(flag)
        if not spec or RESERVED_FLAGS.intersection((flag, spec["flag"], spec.get("short"))):
            raise web.HTTPBadRequest(text="Unsupported download option")
        kind = spec["kind"]
        match kind:
            case "flag":
                valid = isinstance(value, bool)
            case "int":
                valid = type(value) is int
            case "number":
                valid = type(value) is int or isinstance(value, float) and math.isfinite(value)
            case "list" | "int_list":
                valid = isinstance(value, list) and bool(value) and all(
                    type(v) is int if kind == "int_list" else isinstance(v, str) and v.isprintable() and bool(v.strip()) for v in value
                )
            case _:
                valid = isinstance(value, str) and value.isprintable() and bool(value.strip())
        choices = spec.get("choices")
        if not valid or (choices and any(str(v) not in choices for v in (value if isinstance(value, list) else [value]))):
            raise web.HTTPBadRequest(text=f"Invalid value for {flag}")
        canonical = options.flag_of(spec["name"]) if "name" in spec else spec["flag"]
        if canonical in result or canonical in RESERVED_FLAGS:
            raise web.HTTPBadRequest(text="Duplicate or reserved download option")
        result[canonical] = value
    return result


def direct_request(body: dict) -> jobs.NormalizedJobRequest:
    if body.keys() - DIRECT_FIELDS:
        raise web.HTTPBadRequest(text="Unknown direct request field")
    service, title, raw = body.get("service"), body.get("titleId"), body.get("items")
    if not isinstance(service, str) or not isinstance(title, str) or not isinstance(raw, list):
        raise web.HTTPBadRequest(text="Expected service, titleId and items")
    items = []
    for item in raw:
        if not isinstance(item, dict) or item.keys() - {"id", "selector", "label"}:
            raise web.HTTPBadRequest(text="Invalid direct item")
        identifier, selector, label = item.get("id"), item.get("selector"), item.get("label")
        if not isinstance(identifier, str) or not isinstance(label, str) or not (selector is None or isinstance(selector, str)):
            raise web.HTTPBadRequest(text="Invalid direct item")
        items.append(jobs.DirectItemRequest(identifier, selector, label))
    try:
        selected = jobs.DirectDownloadRequest(service, title, tuple(items), output_dir=body.get("outputDir"))
        normalized = selected.to_normalized_request(sonarr_sync.DOWNLOADS)
    except jobs.DirectRequestValidationError as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    dl = direct_options(body.get("options", {}), options.dl_specs())
    if "--server" in dl and dl.get("--remote") is not True:
        raise web.HTTPBadRequest(text="--server requires --remote")
    backend = sonarr_sync.backend_for(service.strip())
    if dl.get("--remote") is True:
        try:
            target = backend.relayed({"remote": True, **({"server": dl["--server"]} if "--server" in dl else {})})["remote"]
        except UnshackleError as error:
            if not str(error).startswith("--remote needs "):
                raise
            raise web.HTTPBadRequest(text=str(error)) from error
        names = backend.config().get("remote_services")
        configured = names if isinstance(names, list) else []
        if target not in configured:
            raise web.HTTPBadRequest(text="Unknown remote server")
        server = next((s for s in backend.remote_services() if s.get("name") == target), None)
        if server is None:
            raise UnshackleError(f"Remote server {target} could not be reached")
        dl = {**dl, "--server": target}
        catalog = server.get("services") or []
    else:
        catalog = backend.services()
    matched = next((s for s in catalog if s.get("tag") == normalized.service), None)
    if matched is None:
        raise web.HTTPBadRequest(text="Unknown service")
    return dataclasses.replace(normalized, effective_options={
        **normalized.effective_options, "options": dl,
        "service_options": direct_options(body.get("serviceOptions", {}), options.service_specs(matched)),
    })


def check_direct_job(request: jobs.NormalizedJobRequest) -> None:
    dl = request.effective_options["options"]
    if request.service and isinstance(dl, Mapping) and "--cdm" not in dl and dl.get("--remote") is not True:
        if why := sonarr_sync.no_cdm(request.service):
            raise web.HTTPBadRequest(text=why)
    if why := still_on_serve([], direct=request):
        raise web.HTTPConflict(text=why)


def direct_retry(body: dict) -> jobs.Added | jobs.AlreadyQueued:
    batch = body.get("batch")
    if body.keys() - {"batch", "retry", "itemIds"} or not isinstance(batch, str) or not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text="Invalid direct retry")
    store = sonarr_sync.job_store()
    record = store.get_job(batch)
    if not record or not record.request.direct:
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    ids = body.get("itemIds")
    if "itemIds" in body and (not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids)
                              or len(set(ids)) != len(ids)):
        raise web.HTTPBadRequest(text="Invalid itemIds")
    if ids is None:
        children = [c for c in record.children if c.state in ("failed", "stopped")]
    else:
        children = [child for identifier in ids if (child := record.find_child(identifier)) is not None]
        if len({c.id for c in children}) != len(ids):
            raise web.HTTPBadRequest(text="Invalid itemIds")
    if not children:
        raise web.HTTPBadRequest(text="No matching items to retry")
    normalized = dataclasses.replace(record.request, items=tuple(c.request for c in children))
    if jobs.activity_retry_duplicate(record, normalized):
        return jobs.AlreadyQueued(batch)
    check_direct_job(normalized)
    staged = stage_activity_retry(store, batch, normalized)
    if isinstance(staged, jobs.AlreadyQueued):
        return staged
    reserved, before, updated = staged
    added = jobs.Added(batch)
    try:
        start_admitted_direct_download(added)
    except Exception:
        rollback_activity_retry(store, before, updated, {i.id for i in normalized.items})
        raise
    finally:
        if reserved:
            sonarr_sync.release_reserved_start(batch)
    return added


async def direct_download(body: dict) -> web.Response:
    if body.get("retry") is True:
        result = await asyncio.to_thread(direct_retry, body)
    else:
        normalized = await asyncio.to_thread(direct_request, body)
        store = await asyncio.to_thread(sonarr_sync.job_store)
        await asyncio.to_thread(sonarr_sync.ensure_durable_store_migrated, store)
        result = await request_admission(store, normalized, "", [], check_new_job=functools.partial(check_direct_job, normalized))
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)
    return web.json_response({"running": True, "outcome": result.outcome, "job_id": result.job_id})


async def _download(request):
    body = await json_object(request)
    if DIRECT_ONLY_KEYS.intersection(body) and SONARR_KEYS.intersection(body):
        raise web.HTTPBadRequest(text="Choose a direct or a Sonarr download")
    if not SONARR_KEYS.intersection(body) and (DIRECT_KEYS.intersection(body) or body.get("retry") is True):
        return await direct_download(body)
    ids = body.get("episodeIds")
    if not isinstance(ids, list) or not ids or not all(type(i) is int and i > 0 for i in ids):
        raise web.HTTPBadRequest(text="Pick at least one episode")
    ids = list(dict.fromkeys(ids))
    raw_numbering = body.get("numbering")
    if raw_numbering is not None and (not isinstance(raw_numbering, dict) or any(
        key in raw_numbering and not isinstance(raw_numbering[key], dict) for key in ("season_map", "episode_map")
    )):
        raise web.HTTPBadRequest(text="Download numbering must be an object with episode and season maps")
    try:
        numbering = check_numbering(raw_numbering, "this download") if raw_numbering is not None else None
    except OverflowError as error:
        raise web.HTTPBadRequest(text="Download numbering must contain finite whole numbers") from error
    replace = body.get("replace") is True
    batch = body.get("batch", "")
    if not isinstance(batch, str) or (batch and not BATCH_ID.fullmatch(batch)):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    sonarr_name = body.get("sonarr", "")
    if not isinstance(sonarr_name, str):
        raise web.HTTPBadRequest(text="Choose a Sonarr instance by name")
    raw_options, raw_service_options = body.get("options"), body.get("service_options")
    if (raw_options is not None and not isinstance(raw_options, dict)) or (
        raw_service_options is not None and not isinstance(raw_service_options, dict)
    ):
        raise web.HTTPBadRequest(text="Expected an options object")
    extra = None
    if isinstance(raw_options, dict) or isinstance(raw_service_options, dict):  # Retry with options: this download's own
        raw_service = body.get("service")
        if raw_service is not None and not isinstance(raw_service, str):
            raise web.HTTPBadRequest(text="Expected a service name")
        known = await asyncio.to_thread(known_services)
        extra = {
            "options": check_options(real_options(raw_options or {}, {}), options.dl_specs(), "this download"),
            "service_options": check_options(
                real_options(raw_service_options or {}, {}),
                (known or {}).get(raw_service or "") if known is not None else None,
                "this download",
                free=True,
            ),
        }
    store = await asyncio.to_thread(sonarr_sync.job_store)
    await asyncio.to_thread(sonarr_sync.ensure_durable_store_migrated, store)
    previous = await asyncio.to_thread(store.get_job, batch) if batch else None
    if previous and previous.request.direct:
        raise web.HTTPBadRequest(text="Use itemIds to retry a direct download")
    inst = sonarr_named(sonarr_name)

    def check_new_job() -> None:
        if why := on_sonarr(inst, cdm_refusal, ids):
            raise web.HTTPBadRequest(text=why)
        if why := still_on_serve(ids, sonarr_name):
            raise web.HTTPConflict(text=why)

    retry = body.get("retry") is True
    if retry and numbering is None:
        numbering = await asyncio.to_thread(retried_numbering, ids, batch, sonarr_name)
    if retry and not replace:
        replace = await asyncio.to_thread(retried_replace, ids, batch, sonarr_name)
    audio = await asyncio.to_thread(retried_audio, ids, batch, sonarr_name) if retry else ""
    kind = "retry" if retry else "manual"
    normalized = download_request(
        ids, sonarr_name, kind, replace, numbering,
        **({"audio": audio} if audio else {}),
        **({"extra": extra} if extra is not None else {}),
    )
    if retry and previous:
        if jobs.activity_retry_duplicate(previous, normalized):
            return web.json_response({"running": True, "outcome": "already_queued", "job_id": batch})
        await asyncio.to_thread(check_new_job)
        task = asyncio.create_task(retry_download(store, normalized, batch, ids, replace, numbering, sonarr_name, audio, extra))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    result = await request_admission(store, normalized, batch if previous is None else "", ids,
                                     check_new_job=check_new_job,
                                     replace=replace, kind=kind, numbering=numbering, sonarr=sonarr_name, audio=audio,
                                     **({"extra": extra} if extra is not None else {}))
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)
    return web.json_response({"running": True, "outcome": result.outcome, "job_id": result.job_id})


async def retry_download(store: jobs.JobStore, normalized: jobs.NormalizedJobRequest, batch: str, ids: list[int],
                         replace: bool, numbering: dict | None, sonarr_name: str, audio: str,
                         extra: dict | None = None) -> web.Response:
    staged = await asyncio.to_thread(stage_activity_retry, store, batch, normalized)
    if isinstance(staged, jobs.AlreadyQueued):
        return web.json_response({"running": True, "outcome": staged.outcome, "job_id": batch})
    reserved, before, updated = staged
    unstarted = {item.id for item in normalized.items}
    try:
        remaining = []
        for i in reversed(ids):
            if extra is None and await join_job(batch, i, replace, sonarr_name, first=True):
                unstarted.discard(jobs.episode_item(sonarr_name or None, i).id)
            else:
                remaining.append(i)
        if remaining:
            if not reserved:
                reserved = await asyncio.to_thread(reserve_activity_retry, batch)
            reserved = False
            await asyncio.to_thread(start_admitted_download, jobs.Added(batch), list(reversed(remaining)),
                                    replace=replace, kind="retry", numbering=numbering, sonarr=sonarr_name, audio=audio,
                                    **({"extra": extra} if extra is not None else {}))
    except Exception:
        await asyncio.to_thread(rollback_activity_retry, store, before, updated, unstarted)
        raise
    finally:
        if reserved:
            sonarr_sync.release_reserved_start(batch)
    return web.json_response({"running": True, "outcome": "added", "job_id": batch})


def reserve_activity_retry(batch: str) -> bool:
    with sonarr_sync.jobs_lock:
        if batch in sonarr_sync.running_jobs:
            return False
        if not sonarr_sync.reserve_start(batch, ASKED_AT_ONCE):
            raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
        return True


def stage_activity_retry(store: jobs.JobStore, batch: str, normalized: jobs.NormalizedJobRequest
                         ) -> tuple[bool, jobs.DownstreamJob, jobs.DownstreamJob] | jobs.AlreadyQueued:
    reserved = False

    def reserve() -> None:
        nonlocal reserved
        if batch not in sonarr_sync.running_jobs:
            if not sonarr_sync.reserve_start(batch, ASKED_AT_ONCE):
                raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
            reserved = True

    with sonarr_sync.jobs_lock:
        try:
            staged = store.stage_activity_retry(batch, normalized, reserve=reserve)
        except Exception as error:
            if reserved:
                sonarr_sync.release_reserved_start(batch)
            if not isinstance(error, jobs.JobStoreError) or not isinstance(error.__cause__, ValueError):
                raise
            raise admission_refusal(jobs.Refused("retry_conflict",
                "Only failed items in this job can be retried. Reload Activity to see their current state.", batch)) from None
        if isinstance(staged, jobs.AlreadyQueued):
            return staged
        if isinstance(staged, jobs.Refused):
            raise admission_refusal(staged)
        before, updated = staged
        if updated.state == "paused":
            sonarr_sync.paused_jobs.add(batch)
        return reserved, before, updated


def rollback_activity_retry(store: jobs.JobStore, before: jobs.DownstreamJob,
                            staged: jobs.DownstreamJob, item_ids: set[str]) -> None:
    with sonarr_sync.jobs_lock:
        restored = store.rollback_activity_retry(before, staged, item_ids)
        if restored is not None and restored.state in jobs.TERMINAL_JOB_STATES:
            sonarr_sync.paused_jobs.discard(restored.id)


MISSING_SERIES_TTL = 15.0  # statistics fresh enough to skip episode fetches for complete series


def _has_no_missing_episodes(series: dict) -> bool:
    """True only when fresh Sonarr statistics prove zero monitored aired non-special episodes lack a file."""
    stats = series.get("statistics")
    if not isinstance(stats, dict):
        return False
    ep_count, file_count = stats.get("episodeCount"), stats.get("episodeFileCount")
    if not isinstance(ep_count, int) or not isinstance(file_count, int) or ep_count > file_count:
        return False
    for season in series.get("seasons") or ():
        if (season.get("seasonNumber") or 0) < 1:
            continue
        sstats = season.get("statistics")
        if not isinstance(sstats, dict):
            continue
        sc, sf = sstats.get("episodeCount"), sstats.get("episodeFileCount")
        if isinstance(sc, int) and isinstance(sf, int) and sc > sf:
            return False
    return True


def missing_of_managed(days: int | None, now: datetime | None = None) -> list[dict]:
    """The episodes DownStream could catch up on: monitored, aired, without a file, of the series it downloads (not
    Sonarr's whole wanted list: other series there are for other download clients), none already waiting in the
    downloads folder; aired within `days` when given. Oldest first."""
    config, now = sonarr_sync.read_file(), now or datetime.now(timezone.utc)
    managed = {int(k) for k, v in (config.get("series") or {}).items() if v.get("service") and v.get("title")}
    key = (sonarr_sync.instance() or {}).get("name", "")
    cached = sonarr_sync._series_by_tvdb.get(key)
    if cached and time.monotonic() - cached[0] > MISSING_SERIES_TTL:
        sonarr_sync._series_by_tvdb.pop(key, None)
    out = []
    for tvdb, series in sonarr_sync.sonarr_series(managed).items():
        if tvdb not in managed or not series.get("monitored", True) or _has_no_missing_episodes(series):
            continue
        for ep in sonarr_sync.sonarr_get("episode", seriesId=series["id"]):
            aired = ep.get("airDateUtc") and sonarr_sync.parse_time(ep["airDateUtc"])
            if (not ep.get("monitored", True) or ep.get("hasFile") or ep.get("seasonNumber", 0) < 1 or not aired or aired > now
                    or (days and now - aired > timedelta(days=days))
                    or sonarr_sync.episode_folder({**ep, "series": series}).exists()):
                continue
            out.append({"episodeId": ep["id"], "tvdbId": tvdb, "series": series["title"], "aired": ep["airDateUtc"],
                        "sxxeyy": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}", "title": ep.get("title")})
    return sorted(out, key=lambda e: (e["aired"], e["series"]))


# Upgrades: the files of the series with a quality ladder that are not on its first step, checked against the
# service's tracks, a series' episodes UPGRADE_BATCH at a time. A list-tracks logs in to the service: a pause between two, and only
# when asked (Activity, Upgrades).
UPGRADES_FILE = sonarr_sync.DATA / "upgrades_found.json"  # the last check's finds: {"checked", "items"}; another Sonarr's apart


def upgrades_file(name: str = "") -> Path:
    return UPGRADES_FILE.with_name(f"upgrades_found-{name}.json") if name else UPGRADES_FILE
UPGRADE_PAUSE = 2.0  # seconds between two episodes asked of a service
upgrade_scan = {"running": False, "done": 0, "total": 0, "series": "", "errors": 0, "stop": False, "sonarr": ""}
upgrade_pending: set[int] = set()  # series set up since, to check once (upgrade_check_new), by mj23au


def kept_days(episode_id, keep_days: float) -> float:
    """How long this episode's answer is kept: upgrade_recheck_days, less up to upgrade_recheck_spread % fixed per
    episode, so answers got on one day come due over several checks, not all at once (by mj23au)."""
    spread = float(sonarr_sync.SETTINGS.get("upgrade_recheck_spread", 25) or 0) / 100
    return keep_days * (1 - spread * (zlib.crc32(str(episode_id).encode()) % 1000) / 1000)


def upgrade_candidates(config: dict, only: set | None = None) -> list[tuple]:
    """Every file of a series with a ladder that is not on its first step, or, with upgrade_other_groups, from another
    release group than the series' downloads carry: (series, show, ladder, episode, track, step). track["ours"] is that
    group, track["group"] the file's other one. only: just those series (tvdb ids); the others' files aren't asked of Sonarr."""
    other_groups = bool(sonarr_sync.SETTINGS.get("upgrade_other_groups"))
    shows = {int(k): v for k, v in (config.get("series") or {}).items() if v.get("service") and v.get("title")}
    work = []
    for tvdb, serie in sonarr_sync.sonarr_series(set(shows)).items():
        if only and tvdb not in only:
            continue
        show = shows.get(tvdb)
        if not show or show.get("skip_upgrades"):
            continue
        pages = {n: sonarr_sync.season_page(show, int(n)) for n in show.get("season_pages") or {}}
        if not any(sonarr_sync.ladder_of(p, config) for p in [show, *pages.values()]):
            continue  # no ladder for any of its services: Sonarr not asked
        every = sonarr_sync.sonarr_get("episode", seriesId=serie["id"], includeSubresources="episodeFile")  # one call, not two
        files = {e["episodeFile"]["id"]: e["episodeFile"] for e in every if e.get("episodeFile")}
        for e in every:
            if not e.get("hasFile") or e.get("seasonNumber", 0) < 1 or e.get("episodeFileId") not in files:
                continue
            years = float(sonarr_sync.SETTINGS.get("upgrade_max_age_years") or 0)
            if years and e.get("airDateUtc") and \
                    datetime.now(timezone.utc) - sonarr_sync.parse_time(e["airDateUtc"]) > timedelta(days=365.25 * years):
                continue
            page = sonarr_sync.season_page(show, e["seasonNumber"])  # its own page, maybe on another service
            if not (ladder := sonarr_sync.ladder_of(page, config)):
                continue
            ours = sonarr_sync.release_group_of(page, config)[0] if other_groups else ""
            file = files[e["episodeFileId"]]
            track = ladder_track(file.get("mediaInfo") or {})
            track["added"] = file.get("dateAdded") or ""  # a download's own answer is for a file added after it
            if ours:
                track["ours"] = ours
                if str(file.get("releaseGroup") or "").lower() != ours.lower():
                    track["group"] = file.get("releaseGroup") or "no group"  # not ours: the same step from the service replaces it
            if (step := sonarr_sync.step_of(ladder, track)) > 0 or track.get("group"):
                work.append((serie, page, ladder, e, track, step))
    return work


def scan_upgrades(name: str = "", only: set | None = None) -> bool:
    """Ask each candidate's service which step it has; keep those it has on an earlier step than the file. For
    another Sonarr (name), its files, placed on its own ladder. only: just those series (tvdb ids), asked afresh,
    the other series' finds left as they were."""
    inst = sonarr_sync.SONARRS.get(name) if name else None
    with sonarr_sync.on_instance(inst):
        return scan_upgrades_in(inst, name, only)


UPGRADE_BATCH = 10  # episodes of one series asked in one list-tracks: one login for them


def upgrades_seen_file(name: str = "") -> Path:
    """Each episode's last answer, kept upgrade_recheck_days: {episode id: {"checked", "file", "item"}}. Another Sonarr's apart."""
    return sonarr_sync.DATA / (f"upgrades_seen-{name}.json" if name else "upgrades_seen.json")


def file_label(track: dict) -> str:
    return sonarr_sync.track_label(track) + (f" from {track['group']}" if track.get("group") else "")


def upgrade_item(serie: dict, ladder: dict, e: dict, track: dict, step: int, best) -> dict | None:
    """The episode as Upgrades lists it, when the service has it on an earlier step than its file (on the same step
    too, for a file from another release group than ours)."""
    if not best or best[0] - 1 > step or best[0] - 1 == step and not track.get("group"):
        return None
    number, have = best
    label = file_label(track)
    return {"episodeId": e["id"], "tvdbId": serie["tvdbId"], "series": serie["title"], "ladder": ladder["name"],
            "sxxeyy": f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}", "title": e.get("title"),
            "file": label, "group": track.get("group"), "fileStep": step + 1 if step < len(ladder["steps"]) else None,
            "better": sonarr_sync.track_label(have), "betterStep": number}


def upgrade_number(lists: dict, serie: dict, show: dict, e: dict) -> str | None:
    """The episode's number on the service, for Upgrades: where the series' last listing there found it by its title
    (24 Hours in Police Custody's S05E01 is Channel 4's S02E10); None when that listing gives its own number to
    another episode's title (Channel 4's S04E01 is another episode); else the series' numbering, as before."""
    own = sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"])
    hit = lists.get(str(serie["tvdbId"]))
    if not hit or hit.get("service") != show.get("service") or hit.get("title") != str(show.get("title")) \
            or hit.get("v") != SERVICE_LIST_FORMAT:  # a 1.4.0 listing can't tell a very title from a close one
        return own  # no listing, or one of another service or URL: nothing to go by
    available = hit.get("available") or {}
    found = available.get(str(e["id"]))
    if found and (found.get("match") != "title" or found.get("same")):  # a title only when the very title (#12)
        return found["service"]
    if own and any(m.get("match") == "title" and m["service"].split(".")[0] == own.split(".")[0] for m in available.values()):
        return None
    listed = {str(t.get("key") or "").split(".")[0] for t in hit.get("titles") or [] if not t.get("page")}  # the main page's
    if own and listed and own.split(".")[0] not in listed:
        return None  # by mj23au: not in the service's last listing (a long series, its old seasons gone): not asked
    return own


def scan_upgrades_in(inst: dict | None, name: str, only: set | None = None) -> bool:
    """an answer younger than upgrade_recheck_days is reused for the same file; the rest is asked
    per series, UPGRADE_BATCH episodes in one list-tracks (each answer names its season and number). False when
    Sonarr or a service could not be asked: the check is then tried again at the next hourly look."""
    config, found, failed = sonarr_sync.read_file(), [], set()
    config = sonarr_sync.instance_config(inst, config) if inst else config
    upgrade_scan.update(running=True, done=0, total=0, series="", errors=0, stop=False, sonarr=name)
    now = datetime.now(timezone.utc)
    keep_days = float(sonarr_sync.SETTINGS.get("upgrade_recheck_days", 30) or 0)
    seen = read_json(upgrades_seen_file(name), {})
    lists = {} if inst else read_json(SERVICE_LISTS, {})  # kept with the main Sonarr's episode ids only
    try:
        work = upgrade_candidates(config, only)
        if only:
            seen = {k: v for k, v in seen.items() if k not in {str(w[3]["id"]) for w in work}}  # asked afresh
        upgrade_scan["total"] = len(work)
        ask: dict[int, list] = {}
        for w in work:
            e = w[3]
            hit = seen.get(str(e["id"]))
            if hit and hit.get("download") and download_answer_fits(hit, w[4].get("added")):  # by mj23au
                hit = seen[str(e["id"])] = {k: v for k, v in hit.items() if k != "download"} | {"file": e.get("episodeFileId")}
            if keep_days and hit and hit.get("file") == e.get("episodeFileId") and hit.get("groups", "") == w[4].get("ours", "") \
                    and now - datetime.fromisoformat(hit["checked"]) < timedelta(days=kept_days(e["id"], keep_days)):
                upgrade_scan["done"] += 1  # answered lately, for this very file: not asked again
                if hit.get("item"):
                    found.append({**hit["item"], "file": file_label(w[4])})  # labelled as the file is labelled now
            else:
                ask.setdefault((w[0]["id"], w[1]["service"], str(w[1].get("title"))), []).append(w)  # per series, service and page: one listing
        for chunks in ask.values():
            show = chunks[0][1]
            size = 1 if int(show.get("parts") or 0) > 1 else UPGRADE_BATCH  # parts: one episode at a time, as before
            for start in range(0, len(chunks), size):
                if upgrade_scan["stop"]:
                    break
                chunk = chunks[start:start + size]
                serie, show, ladder = chunk[0][:3]
                upgrade_scan["series"] = serie["title"]
                wanted, asked = {}, False
                for w in chunk:
                    if key := upgrade_number(lists, serie, show, w[3]):
                        wanted[key] = w
                try:
                    if not wanted:
                        continue
                    first = next(iter(wanted.values()))[3]
                    request = sonarr_sync.download_request(show, config, next(iter(wanted)), sonarr_sync.episode_folder({**first, "series": serie}))
                    if request.get("remote"):
                        continue  # a --remote download lists no tracks
                    request["wanted"] = list(wanted)
                    asked = True
                    listed = sonarr_sync.list_tracks(show, config, request, ladder) or []
                except (UnshackleError, ValueError) as err:
                    upgrade_scan["errors"] += 1
                    failed.update(w[3]["id"] for w in wanted.values())  # their last finds stay until they are asked
                    print(f"Upgrades: {serie['title']} {', '.join(wanted)}: {err}", flush=True)
                    continue
                finally:
                    upgrade_scan["done"] += len(chunk)
                    if asked:  # a pause between two asks of a service, none when nothing was asked
                        time.sleep(UPGRADE_PAUSE)
                by_key: dict[str, list] = {}
                for ep in listed:
                    t = ep.get("title") or {}
                    if t.get("season") is not None and t.get("number") is not None:
                        by_key.setdefault(f"S{int(t['season']):02}E{int(t['number']):02}", []).append(ep)
                if len(wanted) == 1 and listed and not by_key:  # one episode asked, its answer without a title
                    by_key[next(iter(wanted))] = listed
                for key, (serie_, show_, ladder_, e, track, step) in wanted.items():
                    parts = by_key.get(key.split(".")[0])
                    if parts is None:  # left out of the answer, not on the service now: kept as such, asked
                        seen[str(e["id"])] = {"checked": now.isoformat(), "file": e.get("episodeFileId"), "item": None,
                                              "groups": track.get("ours", ""), "absent": True}  # again once due (by mj23au)
                        continue
                    item = upgrade_item(serie, ladder, e, track, step, sonarr_sync.climb(ladder, parts, bool(request.get("generate_dv"))))
                    seen[str(e["id"])] = {"checked": now.isoformat(), "file": e.get("episodeFileId"), "item": item, "groups": track.get("ours", "")}
                    if item:
                        found.append(item)
        with sonarr_sync.upgrades_lock:  # a download's own answer noted while this check ran stays (by mj23au)
            for k, v in read_json(upgrades_seen_file(name), {}).items():
                if v.get("download") and v.get("checked", "") > (seen.get(k) or {}).get("checked", ""):
                    seen[k] = v
            write_atomic(upgrades_seen_file(name), json.dumps(seen))
        with sonarr_sync.upgrades_lock:  # with drop_upgrade_find: a replace that ended during the check stays done
            last = read_json(upgrades_file(name), {})
            before = last if only else {}
            if only:  # the checked series replace their own finds; the rest, and when it was checked, stay
                found = [i for i in before.get("items") or [] if i.get("tvdbId") not in only] + found
            got = {i.get("episodeId") for i in found}
            found += [i for i in last.get("items") or [] if i.get("episodeId") in failed and i.get("episodeId") not in got]
            # a series checked on its own keeps its own date, shown on its card; a full check starts them afresh
            alone = {**(before.get("series_checked") or {}), **{str(t): now.isoformat() for t in only}} if only else {}
            # the series checked (those with a file the ladder could better): Episodes then goes by what was found for them
            scanned = sorted({w[0]["tvdbId"] for w in work} | (set(before.get("scanned") or []) if only else set()))
            # a full check is dated from its start: a replace that ended during it is hidden as done. One a service
            # failed keeps the last date, so the scheduled check tries again at the next hourly look
            checked = before.get("checked") if only else last.get("checked") if failed else now.isoformat()
            write_atomic(upgrades_file(name), json.dumps({"checked": checked or (now.isoformat() if only else None),
                                                    "items": found, "stopped": upgrade_scan["stop"] or bool(before.get("stopped")),
                                                    "series_checked": alone, "scanned": scanned}))
        return not failed
    except requests.RequestException as err:
        upgrade_scan["errors"] += 1
        print(f"Upgrades: Sonarr is unreachable: {no_credentials(err)}", flush=True)
        return False
    finally:
        upgrade_scan.update(running=False, series="")


async def upgrade_groups(_):
    """Settings › Quality & Upgrades › Upgrades: the release group each set-up series' downloads carry, grouped, and where it is set."""
    config = read_config()

    def found():
        out, none = {}, []
        for key, show in (config.get("series") or {}).items():
            if not show.get("service"):
                continue
            tag, where = sonarr_sync.release_group_of(show, config)
            if tag:
                out.setdefault((tag, where), []).append(int(key))
            else:
                none.append(int(key))
        return [{"group": t, "where": w, "series": ids} for (t, w), ids in sorted(out.items(), key=lambda x: -len(x[1]))], none
    groups, none = await asyncio.to_thread(found)
    return web.json_response({"groups": groups, "none": none})


# ---- Languages (Sonarr 5): the library's files without an accepted or the preferred audio, from Sonarr's own tracks ----
LANGUAGES_FILE = sonarr_sync.DATA / "languages_found.json"  # the last check: {"checked", "items", "stopped"}
language_scan = {"running": False, "done": 0, "total": 0, "series": "", "errors": 0, "stop": False}


def file_languages(f: dict) -> tuple[list[str], list[str]]:
    """A file's audio languages and its forced subtitles' (fr, en), from Sonarr 5's tracks; "und" (no tag) left out."""
    info = f.get("mediaInfo") or {}
    # its region kept (pt-PT is not pt-BR): speaks() already takes a plain fr for fr-FR or fr-CA
    def lang(tag) -> str:  # each part on its own: eng-US is en-us, as speaks() reads it
        code, _, region = str(tag).strip(" '[]").lower().partition("-")
        code = sonarr_sync.LANGS.get(code, code)
        return f"{code}-{region}" if region else code
    audio = [lang(a["language"]) for a in info.get("audioStreams") or [] if a.get("language") and a["language"] != "und"]
    forced = [lang(x["language"]) for x in info.get("subtitleStreams") or [] if x.get("forced") and x.get("language")]
    return list(dict.fromkeys(audio)), list(dict.fromkeys(forced))


def scan_languages() -> None:
    """Each set-up series' files, as Sonarr 5 reads their tracks: those with none of the accepted audio languages, or
    without the preferred one. One episode list and one file list per series; nothing downloaded."""
    config, found = read_config(), []
    language_scan.update(running=True, done=0, total=0, series="", errors=0, stop=False)
    try:
        shows = {int(k): v for k, v in (config.get("series") or {}).items() if v.get("service") and v.get("title")}
        series = [(tvdb, s) for tvdb, s in sonarr_sync.sonarr_series(set(shows)).items() if tvdb in shows]
        language_scan["total"] = len(series)
        for tvdb, serie in series:
            if language_scan["stop"]:
                break
            show, language_scan["series"] = shows[tvdb], serie["title"]
            try:
                pages = [show, *(sonarr_sync.season_page(show, int(n)) for n in show.get("season_pages") or {})]
                if any(sonarr_sync.accepted_audio(s, config, serie) or sonarr_sync.preferred_audio(s, config) for s in pages):
                    episodes: dict[int, list[dict]] = {}  # a file holding two episodes (a double) is each one's
                    for e in sonarr_sync.sonarr_get("episode", seriesId=serie["id"]):
                        if e.get("hasFile"):
                            episodes.setdefault(e["episodeFileId"], []).append(e)
                    for f in sonarr_sync.sonarr_get("episodefile", seriesId=serie["id"]):
                        audio, forced = file_languages(f)
                        if not audio:
                            continue  # untagged tracks say nothing either way
                        for e in episodes.get(f.get("id")) or []:
                            own = sonarr_sync.season_page(show, e["seasonNumber"])  # a season on a page of its own downloads from there
                            accepted, prefer = sonarr_sync.accepted_audio(own, config, serie), sonarr_sync.preferred_audio(own, config)  # orig: its own
                            lacks = "accepted" if accepted and not sonarr_sync.speaks(audio, accepted) else \
                                "preferred" if prefer and not sonarr_sync.speaks(audio, [prefer]) else ""
                            if not lacks:
                                continue
                            found.append({"tvdbId": tvdb, "series": serie["title"], "episodeId": e["id"],
                                          "season": e["seasonNumber"], "number": e["episodeNumber"],
                                          "sxxeyy": f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}",
                                          "file": Path(str(f.get("relativePath") or f.get("path") or "")).name,
                                          "audio": audio, "forced": forced, "lacks": lacks,
                                          "want": prefer if lacks == "preferred" else ", ".join(accepted)})
            except (requests.RequestException, ValueError, KeyError) as err:
                language_scan["errors"] += 1
                print(f"Languages: {serie['title']}: {no_credentials(err)}", flush=True)
            language_scan["done"] += 1
        write_atomic(LANGUAGES_FILE, json.dumps({"checked": datetime.now(timezone.utc).isoformat(), "items": found,
                                                 "stopped": language_scan["stop"]}))
    except requests.RequestException as err:
        language_scan["errors"] += 1
        print(f"Languages: Sonarr is unreachable: {no_credentials(err)}", flush=True)
    finally:
        language_scan.update(running=False, series="")


async def languages(request):
    """Activity, Languages: the last check's files, each said waiting when its preferred audio is watched for."""
    last = await asyncio.to_thread(read_json, LANGUAGES_FILE, {})
    watched = await asyncio.to_thread(read_json, sonarr_sync.UPGRADES_FILE, {})
    items = [{**i, "waiting": str(i["episodeId"]) in watched} for i in last.get("items") or []]
    return web.json_response({"scan": {k: v for k, v in language_scan.items() if k != "stop"}, "checked": last.get("checked"),
                              "items": items, "stopped": bool(last.get("stopped"))})


async def languages_action(request):
    """Start a check of the files' tracks, or stop the one going on."""
    if request.match_info["action"] == "stop":
        language_scan["stop"] = True
    elif not language_scan["running"]:
        language_scan["running"] = True  # before the wait below: a second click meanwhile (another tab) is not a second check
        try:  # its answer at once, not a scan that fails out of sight
            await asyncio.to_thread(sonarr_sync.sonarr_get, "system/status")
        except requests.RequestException as e:
            language_scan["running"] = False
            raise web.HTTPBadGateway(text=sonarr_unreachable(e)) from None
        threading.Thread(target=scan_languages, daemon=True).start()
    return web.json_response({"running": language_scan["running"]})


async def languages_wait(request):
    """The episodes picked in Languages, watched for their preferred audio: the hourly check gets it (added, or the
    episode again) once their service has it."""
    body = await json_object(request)
    ids = {int(x) for x in body.get("episodeIds") or [] if re.fullmatch(r"\d{1,9}", str(x))}
    config = read_config()
    picked = [i for i in (await asyncio.to_thread(read_json, LANGUAGES_FILE, {})).get("items") or []
              if i["episodeId"] in ids and i["lacks"] == "preferred"]
    for i in picked:
        show = sonarr_sync.season_page(config["series"].get(i["tvdbId"]) or {}, i["season"])  # as check_upgrades asks it
        if not show.get("service"):
            continue
        ep = {"id": i["episodeId"], "seasonNumber": i["season"], "episodeNumber": i["number"], "series": {"tvdbId": i["tvdbId"], "title": i["series"]}}
        sonarr_sync.note_upgrade(ep, show, sonarr_sync.service_episode(show, i["season"], i["number"]) or i["sxxeyy"], i["want"])
    return web.json_response({"watched": len(picked)})


LIBRARY_DIRS = 500  # folders listed at most in one place


def local_dirs(path: str) -> dict:
    """The folders in a folder of DownStream's own (its container's): names only, never a file."""
    path = path or "/"
    if not posixpath.isabs(path) or ".." in path.split("/"):
        raise web.HTTPBadRequest(text=f"{path} must be a full path, from /, without ..")
    here = Path(path)
    try:
        names = sorted((e.name for e in os.scandir(here) if e.is_dir() and not e.name.startswith(".")), key=str.lower)
    except OSError as e:
        raise web.HTTPBadRequest(text=f"{path}: {e.strerror or e}") from None
    return {"path": str(here), "parent": None if str(here) == "/" else str(here.parent), "dirs": [str(here / n) for n in names][:LIBRARY_DIRS]}


def sonarr_dirs(path: str) -> dict:
    """The folders in a folder as the main Sonarr sees it, from its own folder browser (that of Add Root Folder)."""
    # "path" is sonarr_get's own first argument: Sonarr's is put in the address
    found = sonarr_sync.sonarr_get(f"filesystem?{urlencode({'path': path})}", includeFiles="false", allowFoldersWithoutTrailingSlashes="true")
    trim = lambda p: str(p or "").rstrip("/\\") or str(p or "")
    dirs = [trim(d.get("path")) for d in found.get("directories") or [] if d.get("path")]
    return {"path": trim(path), "parent": trim(found.get("parent")) or None if path not in ("", "/") else None, "dirs": dirs[:LIBRARY_DIRS]}


async def library_browse(request):
    """Settings › Downloading › Download options › Audio upgrade: the folders to pick the library from, as Sonarr (side=sonarr) or DownStream sees them."""
    side, path = request.query.get("side"), request.query.get("path", "").strip()[:1024]
    inst = sonarr_named(request.query.get("sonarr", ""))  # another Sonarr's folders, as it sees them
    if side == "local":
        return web.json_response(await asyncio.to_thread(local_dirs, path))
    if side != "sonarr":
        raise web.HTTPBadRequest(text="side is sonarr or local")
    try:
        return web.json_response(await asyncio.to_thread(on_sonarr, inst, sonarr_dirs, path))
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=f"Sonarr did not list {path or 'its folders'}: {no_credentials(e)}. Check that Sonarr is running, then try again.") from None


LIBRARY_GUESSES = ["/library", "/media", "/tv", "/mnt"]  # where a library is usually mounted, besides the container's mounts


def library_guess(sonarr_path: str) -> dict | None:
    """Both folders, found: the mounted folder holding the end of a real file's path as Sonarr names it (/Syno/Dessins
    Animés/… is /library/Dessins Animés/…: /Syno as Sonarr sees it, /library as DownStream does). None when none does."""
    skip = ("/proc", "/sys", "/dev", "/run", "/etc", "/boot", "/data", "/tmp", "/unshackle-config")  # the system's, ours
    try:  # the container's own mounts: a library bound in at any name
        mounts = [line.split()[1].replace("\\040", " ") for line in Path("/proc/self/mounts").read_text().splitlines()]
    except OSError:
        mounts = []
    parts = PurePosixPath(sonarr_path.replace("\\", "/")).parts
    for top in dict.fromkeys([*LIBRARY_GUESSES, *(m for m in mounts if m != "/" and not m.startswith(skip))]):
        for k in range(2, len(parts) - 1):  # the shortest Sonarr folder first: it holds the most series
            try:
                found = Path(top, *parts[k:]).is_file()
            except OSError:  # a mount it may not read (/boot/efi): not there
                found = False
            if found:
                if re.match(r"[A-Za-z]:[\\/]", sonarr_path):  # a Windows Sonarr: its drive and separators, so the root is a prefix of its paths
                    sep = "\\" if "\\" in sonarr_path else "/"
                    return {"sonarr_root": sep.join(parts[:k]), "local_root": top}
                return {"sonarr_root": "/" + "/".join(parts[1:k]), "local_root": top}
    return None


def library_check(root: str, local: str) -> dict:
    """Sonarr's root folders, and whether DownStream finds a real episode file of Sonarr's with these two folders."""
    out = {"roots": [], "ok": None, "sonarr_path": "", "local_path": "", "why": ""}
    try:
        out["roots"] = [str(r["path"]).rstrip("/\\") or r["path"] for r in sonarr_sync.sonarr_get("rootfolder") if r.get("path")]
        # several root folders: the one setting converts a single folder, their common one holds them all
        common = posixpath.commonpath(out["roots"]) if len(out["roots"]) > 1 and all(r.startswith("/") for r in out["roots"]) else ""
        out["common"] = common if common not in ("", "/") else ""
        root = root.rstrip("/\\")
        under = lambda p: not root or p == root or p.startswith(root + "/") or p.startswith(root + "\\")
        serie = next((s for s in sonarr_sync.sonarr_series(set()).values()
                      if (s.get("statistics") or {}).get("episodeFileCount") and under(str(s.get("path") or ""))), None)
        if not serie:
            out["why"] = f"Sonarr has no series with a file in {root}" if root else "Sonarr has no episode file to try"
            return out
        files = sonarr_sync.sonarr_get("episodefile", seriesId=serie["id"])
    except requests.RequestException as e:
        out["why"] = sonarr_unreachable(e)
        return out
    if not files:
        out["why"] = "Sonarr has no episode file to try"
        return out
    out["sonarr_path"] = str(files[0].get("path") or "")
    found = sonarr_sync.library_file(out["sonarr_path"], (root, local))
    out["local_path"], out["ok"] = str(found), found.is_file()
    if not out["ok"]:
        out["guess"] = library_guess(out["sonarr_path"])
    return out


async def library_test(request):
    q = request.query
    inst = sonarr_named(q.get("sonarr", ""))  # another Sonarr's roots and files
    return web.json_response(await asyncio.to_thread(on_sonarr, inst, library_check, q.get("sonarr_root", "").strip()[:1024], q.get("local_root", "").strip()[:1024]))


async def upgrades(request):
    """Activity, Upgrades: the last check's finds, and the check going on; another Sonarr's with ?sonarr=."""
    name = (sonarr_named(request.query.get("sonarr", "")) or {}).get("name", "")
    last = await asyncio.to_thread(read_json, upgrades_file(name), {})
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
    # replaced since the check: gone from the list; being replaced now: said so
    mine = [c for c in cards if c.get("instance", "") == name]  # that Sonarr's copies only
    done = {(c.get("tvdbId"), c.get("sxxeyy")) for c in mine if c.get("outcome") == "downloaded" and (c.get("ended") or "") > (last.get("checked") or "")}
    busy = {(c.get("tvdbId"), c.get("sxxeyy")) for c in mine if c.get("outcome") == "running"}
    items = [{**i, "running": (i["tvdbId"], i["sxxeyy"]) in busy} for i in last.get("items") or [] if (i["tvdbId"], i["sxxeyy"]) not in done]
    if (tvdb := request.query.get("tvdb", "")).isascii() and tvdb.isdigit():  # a series' Episodes: its finds only, and
        tvdb = int(tvdb)                                                       # whether the check covered it at all
        return web.json_response({"items": [i for i in items if i["tvdbId"] == tvdb],
                                  "scanned": tvdb in (last.get("scanned") or []) or str(tvdb) in (last.get("series_checked") or {})})
    return web.json_response({"scan": {**{k: v for k, v in upgrade_scan.items() if k != "stop"}, "stopping": upgrade_scan["running"] and upgrade_scan["stop"]},
                              "checked": last.get("checked"), "items": items, "stopped": bool(last.get("stopped")),
                              "seriesChecked": last.get("series_checked") or {}})


async def upgrades_action(request):
    """Start a check (in the background: it takes a pause per episode), or stop the one going on."""
    if request.match_info["action"] == "stop":
        upgrade_scan["stop"] = True
    elif upgrade_scan["running"]:  # by mj23au: said, not dropped without a word (a scheduled check may have started)
        raise web.HTTPConflict(text=f"A check of {upgrade_scan.get('sonarr') or 'Sonarr'} is running"
                                    f"{': ' + upgrade_scan['series'] if upgrade_scan.get('series') else ''}. Try again once it ends.")
    else:
        body = await json_object(request) if request.can_read_body else {}
        inst = sonarr_named(str(body.get("sonarr") or "")) if request.can_read_body else None
        listed = body.get("series") if isinstance(body.get("series"), list) else []
        only = {int(x) for x in listed if re.fullmatch(r"\d{1,9}", str(x))}  # "²" is a digit int() refuses
        if sonarr_sync.unset_ladder(inst):
            raise web.HTTPBadRequest(text=f"Choose a quality ladder for Sonarr {inst['name']} in Settings › Connections › Sonarr first")
        upgrade_scan["running"] = True  # at once: a second click before the thread starts is not a second check
        threading.Thread(target=scan_upgrades, args=((inst or {}).get("name", ""), only), daemon=True).start()
    return web.json_response({"running": upgrade_scan["running"]})


def download_answer_fits(hit: dict, added: str | None) -> bool:
    """A download's own answer (sonarr_sync.note_download_answer) is the file's when Sonarr added that file within two
    days after it: the one it brought, not an older file nor one from elsewhere much later (by mj23au)."""
    try:
        at, then = sonarr_sync.parse_time(added), datetime.fromisoformat(hit["checked"])
    except (TypeError, ValueError, KeyError):
        return False
    return then <= at <= then + timedelta(days=2)


def upgrade_check_due(now: datetime) -> list[tuple[str, set]]:
    """What the scheduled checks have to do now: each Sonarr whose last full check is upgrade_check_days old (or
    never was), and the series set up since that are waiting for theirs. [(Sonarr name, series or empty: all)]."""
    due = []
    every = float(sonarr_sync.SETTINGS.get("upgrade_check_days") or 0)
    for inst in [None, *sonarr_sync.SONARRS.values()]:
        if sonarr_sync.unset_ladder(inst):
            continue
        name = (inst or {}).get("name", "")
        last = read_json(upgrades_file(name), {}).get("checked")
        if every and (not last or now - datetime.fromisoformat(last) >= timedelta(days=every)):
            due.append((name, set()))
        elif upgrade_pending:
            due.append((name, set(upgrade_pending)))
    return due


def run_scheduled_upgrades(now: datetime) -> None:
    pending, ok = set(upgrade_pending), True
    for name, only in upgrade_check_due(now):
        if upgrade_scan["running"]:  # one clicked meanwhile: the rest next hour
            return
        upgrade_scan["running"] = True
        print(f"Upgrades: a scheduled check of {name or 'Sonarr'}" + (f", {len(only)} series just set up" if only else ""), flush=True)
        ok = scan_upgrades(name, only or None) is not False and ok
        if upgrade_scan["stop"]:  # Stop clicked: no other Sonarr after it, the series set up still waiting
            return
    if ok:  # a full check covered them, or their own did; a failed one leaves them for the next hourly look
        upgrade_pending.difference_update(pending)


async def watch_upgrade_checks():
    """Every hour: the scheduled Upgrades check when it is due, and the series set up since (by mj23au)."""
    while True:
        await asyncio.sleep(300)  # not at start: Sonarr and the services settle first
        try:
            if read_config()["auth"] and sonarr_sync.SONARR and not upgrade_scan["running"]:
                await asyncio.to_thread(run_scheduled_upgrades, datetime.now(timezone.utc))
        except Exception as e:
            print(f"Scheduled upgrades check: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(3300)


async def missing(request):
    """Activity's catch-up: what missing_of_managed finds, aired within ?days= when given, in ?sonarr= when given."""
    days = request.query.get("days", "")
    if days and not (days.isascii() and days.isdigit()):
        raise web.HTTPBadRequest(text="days is a number of days")
    inst = sonarr_named(request.query.get("sonarr", ""))
    try:
        items = await asyncio.to_thread(on_sonarr, inst, missing_of_managed, int(days) if days else None)
    except requests.RequestException as e:
        raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    return web.json_response({"items": items})


RUN_ID = re.compile(r"\d{8}-\d{6}-\d{6}-(?:\d+-S\d+E\d+|direct-[a-f0-9]{32})")
# What a diagnostic never shows: a URL's query (tokens, license contexts), long keys and hashes, e-mail addresses
# the query optional: each URL then matches once, where requiring it made every https:// of a long run of URLs
# without one scan to the run's end and fail
SECRET_LIKE = [(re.compile(r"(https?://[^\s\"'?]+)(\?[^\s\"']+)?"), lambda m: m[1] + ("?…" if m[2] else "")), (re.compile(r"[A-Za-z0-9_+/=-]{32,}"), "…"),
               # an address starts where a word does (each start inside a long token tried again was quadratic), and its
               # name takes token characters too, so a secret glued to it before the @ goes with it
               (re.compile(r"(?<![\w.+/=-])[\w.+/=-]+@[\w-]+\.[\w.]+"), "…@…")]


WORD_END = re.compile(r"\s|$")  # whitespace only: a password match may cross a quote, never whitespace, so none
# that starts in a hidden part ends past it


def mask_passwords(text: str) -> str:
    """Each address's password masked; one that took a ? or # took the start of a query
    (http://u:p@host?mail=a@b.com/x&token=…), so what is left of it can no longer be told from the query and goes too,
    up to the next space (addresses inside it with it). One pass: linear."""
    out, at = [], 0
    for m in CREDENTIALS.finditer(text):  # as no_credentials: through the last @ before a path
        if m.start() < at:
            continue  # inside a part already gone
        out.append(text[at:m.start()])
        if re.search(r"[?#]", m[0]):
            at = WORD_END.search(text, m.end()).start()
            out.append("//***@…")
        else:
            at = m.end()
            out.append("//***@")
    return "".join(out) + text[at:]


def scrubbed(text: str, hosts: set[str] = frozenset()) -> str:
    text = mask_passwords(text)
    text = SECRET_LIKE[0][0].sub(SECRET_LIKE[0][1], text)  # URL queries first: an address in a URL's path takes its "//"
    text = SECRET_LIKE[-1][0].sub(SECRET_LIKE[-1][1], text)  # then e-mail addresses: masking their domain would leave the name
    for host in sorted(hosts, key=len, reverse=True):  # before the token rule: a long host label would hide the rest
        name = re.escape(host)
        text = re.sub(rf"host=(['\"]){name}\1(?:, port=\d+)?", "host=…", text, flags=re.I)  # urllib3's HTTPConnectionPool(host='nas', port=8786)
        if ":" in host:  # IPv6, written in brackets
            name = rf"\[{name}\]"
        # a name alone ("nas", also a server's name) is masked only as an address: after // or @, with its port, or
        # quoted in an error ("Failed to resolve 'nas'")
        pattern = rf"(?<![\w.-]){name}(?::\d+)?(?![\w-]|\.[\w-])" if "." in host or ":" in host \
            else rf"(?:(?<=//)|(?<=@)){name}(?::\d+)?(?![\w.-])|(?<![\w.-]){name}:\d+|(?<='){name}(?=')"
        text = re.sub(pattern, "…", text, flags=re.I)  # host names are case-insensitive
    for pattern, by in SECRET_LIKE:
        text = pattern.sub(by, text)
    return text


PROXY_OPTIONS = ("--proxy", "--proxy-download")


def host_of(address: str) -> str | None:
    try:
        return urlparse(address.strip("\"',")).hostname
    except ValueError:  # not an address after all: a passphrase may look like one (https://[x)
        return None


def hosts_in(value) -> set[str]:
    """The host of every address (http://user:pw@host:3128) in a value, at any depth."""
    if isinstance(value, str):
        return {h.lower() for v in value.split() if "://" in v and (h := host_of(v))}
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return set().union(*map(hosts_in, items))


def proxy_hosts(value) -> set[str]:
    """The hosts of the proxies given as addresses, at any depth (as no_proxy_host finds them)."""
    if isinstance(value, dict):
        return set().union(*[hosts_in(v) if k in PROXY_OPTIONS else proxy_hosts(v) for k, v in value.items()])
    return set()


def no_proxy_host(value):
    """A proxy given as an address (http://host:3128) shows as "…" at any depth (the series' options, per service,
    per Sonarr, its fallback); a provider and region (nordvpn:fr) stays: it names no machine of the user's."""
    if isinstance(value, dict):
        return {k: "…" if k in PROXY_OPTIONS and isinstance(v, str) and "://" in v else no_proxy_host(v) for k, v in value.items()}
    return value


def diagnostic(run_id: str) -> str:
    """One attempt, as an issue needs it: versions, the series' settings and the settings (secrets masked, as the
    page gets them), what was up, then the attempt's card and the end of its log, scrubbed of tokens and keys."""
    card = json.loads((sonarr_sync.RUNS_DIR / f"{run_id}.json").read_text())
    log = sonarr_sync.RUNS_DIR / f"{run_id}.log"
    tail = log.read_text(encoding="utf8", errors="replace").splitlines()[-300:] if log.exists() else []
    config = public_config(read_config())
    show = config["series"].get(card.get("tvdbId")) or config["series"].get(str(card.get("tvdbId"))) or {}
    # pasted in a public issue: no address, folder, bucket or account of the user's, the other Sonarrs' and servers' names only
    private = re.compile(r".*_url$|.*downloads.*|backup_remote_.*|library_.*_root|proxy_auth_from|cookies_dir|cache_dir|unshackle_config_dir")
    settings = {k: v for k, v in config["settings"].items() if not private.fullmatch(k)}
    for key in ("sonarrs", "backends"):
        if isinstance(settings.get(key), list):
            settings[key] = [{k: v for k, v in i.items() if k not in ("url", "public_url", "downloads", "api_key") and not private.fullmatch(k)}
                             for i in settings[key] if isinstance(i, dict)]
    show = no_proxy_host(show)
    # no host of the user's anywhere: the settings' addresses and the proxies the attempt went through
    setup = card.get("setup") or {}
    private_hosts = hosts_in(sonarr_sync.load_settings(read_config())) | proxy_hosts(config) | hosts_in([card.get("proxy"), setup.get("proxy")]) \
        | hosts_in(re.findall(r"--proxy(?:-download)? (\S+)", f"{setup.get('command') or ''} {card.get('command') or ''}"))
    via = str((card.get("setup") or {}).get("via") or "")
    if via and via != "this computer" and not via.startswith("remote server"):  # another serve's host: its name only
        card = {**card, "setup": {**card["setup"], "via": via.split(" (")[0] if " (" in via else "another computer"}}
    parts = [
        f"# DownStream diagnostic: {card.get('series')} {card.get('sxxeyy')}",
        f"DownStream {__version__}{f' ({BUILD})' if BUILD else ''} · Unshackle {health['unshackle'].get('version') or '?'} · Python {sys.version.split()[0]}",
        f"Sonarr up: {health['sonarr'].get('ok')} · Unshackle up: {health['unshackle'].get('ok')}",
        "## The series' settings", "```json", json.dumps(show, indent=1, ensure_ascii=False), "```",
        "## Settings", "```json", json.dumps(settings, indent=1, ensure_ascii=False), "```",
        "## The attempt", "```json", json.dumps({k: v for k, v in card.items() if k != "live"}, indent=1, ensure_ascii=False), "```",
        f"## Its log (last {len(tail)} lines)", "```", *tail, "```",
    ]
    return scrubbed("\n".join(parts), private_hosts) + "\n"


async def run_diagnostic(request):
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id) or not (sonarr_sync.RUNS_DIR / f"{run_id}.json").exists():
        raise web.HTTPNotFound(text=UNKNOWN_DOWNLOAD)
    text = await asyncio.to_thread(diagnostic, run_id)
    return web.Response(text=text, content_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="downstream-diagnostic-{run_id}.md"'})


cards_read: tuple[int, list[dict]] = (0, [])


def cards_on_disk() -> list[dict]:
    """Every card in the history, newest first. Read again only once the folder changed (each card is
    written whole and renamed in, which changes it), and always within 2 s of a change: a coarse clock
    may not tell two saves apart. The page and the job terminal ask for them every few seconds."""
    global cards_read
    try:
        stamp = sonarr_sync.RUNS_DIR.stat().st_mtime_ns
    except FileNotFoundError:
        return []
    if stamp != cards_read[0] or time.time_ns() - stamp < 2_000_000_000:
        cards = []
        for path in sorted(sonarr_sync.RUNS_DIR.glob("*.json"), reverse=True):
            try:
                cards.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                continue  # gone meanwhile
        cards_read = (stamp, cards)
    return cards_read[1]


def still_on_serve(ids: list[int], instance: str = "", *, direct: jobs.NormalizedJobRequest | None = None) -> str | None:
    """An unconfirmed cancellation can leave an earlier download running or completed in the same folder."""
    latest: dict[int | str | None, dict] = {}
    targets = {i.selector for i in direct.items} if direct else set()
    title_prefix = direct.items[0].id.rsplit(":", 1)[0] + ":" if direct else ""
    for c in cards_on_disk() if sonarr_sync.RUNS_DIR.exists() else []:  # newest first: keep the latest attempt per item
        if direct and (c.get("childId") or "").startswith(f"{c.get('batch')}:{title_prefix}"):
            selector = c.get("selector")
            if selector is not None:
                try:
                    selector = jobs.direct_selector(selector)
                except (jobs.DirectRequestValidationError, TypeError):
                    continue
            if selector in targets:
                latest.setdefault(selector, c)
        elif c.get("episodeId") in ids and c.get("instance", "") == instance:
            latest.setdefault(c["episodeId"], c)
    for c in latest.values():
        if not (u := c.get("unconfirmed_job")):
            continue
        label = c.get("sxxeyy") or c.get("series") or "title"
        try:
            status = sonarr_sync.backend_named(u.get("backend") or None).job(u["job_id"]).get("status")
        except UnshackleError as e:
            if e.status != 404:  # unreachable, busy (429) or any other refusal says nothing of it, as in unconfirmed_still_on
                return f"Unshackle doesn't answer yet: the last try of {label} may still be downloading there"
            continue  # serve answered 404 (no such job): nothing of it can still be running (by mj23au, #10)
        if status in ("queued", "downloading"):
            return f"{label} is still downloading from its last try"
        if status == "completed":
            if direct:
                return "The previous download completed. Check the output folder."
            return f"{label} finished after all: import it from Activity, Waiting in downloads"
    return None


def run_cards() -> list[dict]:
    """Download attempts, newest first; one without an end that no run follows was cut off."""
    cards = [card if card.get("ended") else {**card, "outcome": "running" if card["id"] in sonarr_sync.EpisodeRun.active else "interrupted"}
             for card in cards_on_disk()]
    return list(sonarr_sync.waiting.values()) + cards  # picked with others, waiting their turn


_RUN_CARDS_IMPL = run_cards


def authentication_status(
    cards: list[dict], services: list[dict], main_services: list[dict] | None = None
) -> dict[str, dict]:
    """Read-only login evidence from service metadata, durable observations and local run cards."""
    service_methods = {
        (service["tag"], str(service.get("backend") or "")): service.get("auth_methods")
        for service in [*(main_services or []), *services]
    }
    observations = sonarr_sync.read_authentication_observations()
    clears = sonarr_sync.read_authentication_clears()
    identities = {(service["tag"], str(service.get("backend") or "")) for service in services}
    successes_by_identity = collections.defaultdict(list)
    explicit_successes_by_identity = collections.defaultdict(list)
    failures_by_identity = collections.defaultdict(list)
    for card in cards:
        failures = sonarr_sync.authentication_failures(card)
        validations = sonarr_sync.authentication_validations(card, failures)
        card_identity = (card.get("service"), str(card.get("backend") or ""))
        if not validations and not failures and card_identity in service_methods:
            identities.add(card_identity)
        for tag, validation in validations.items():
            identity = (tag, validation["backend"])
            identities.add(identity)
            successes_by_identity[identity].append(validation["observed_at"])
            if isinstance(card.get("auth_validations"), dict) and tag in card["auth_validations"]:
                explicit_successes_by_identity[identity].append(validation["observed_at"])
        failure_backends = sonarr_sync.authentication_failure_backends(card, failures)
        for tag, observed_at in failures.items():
            identity = (tag, failure_backends.get(tag, ""))
            identities.add(identity)
            failures_by_identity[identity].append(observed_at)
    identities.update(
        (tag, str(backend))
        for backend, backend_observations in observations.items()
        if isinstance(backend_observations, dict)
        for tag in backend_observations
    )
    result = {}
    for tag, backend in sorted(identities):
        methods = service_methods.get((tag, backend))
        stored = (observations.get(backend) or {}).get(tag) or {}
        cleared = max((clears.get(backend) or {}).get(tag, ""), (clears.get(backend) or {}).get(sonarr_sync.ALL_SERVICES, ""))
        if stored.get("observed_at", "") <= cleared:
            stored = {}
        elif (stored.get("validated_at") or "") <= cleared:
            stored = {**stored, "validated_at": None}
        status = {"state": "unknown", "validated_at": None, "observed_at": None, "needs_user_action": None}
        successes = [at for at in successes_by_identity[tag, backend] if at > cleared]
        failures = [at for at in failures_by_identity[tag, backend] if at > cleared]
        if methods is None and not stored and not failures:
            successes = [at for at in explicit_successes_by_identity[tag, backend] if at > cleared]
        if methods == []:
            status.update(state="anonymous", needs_user_action=False)
        elif methods is not None or stored or successes or failures:
            status["validated_at"] = max(
                successes + ([stored["validated_at"]] if stored.get("validated_at") else []),
                default=None,
            )
            observed = [(failure, True) for failure in failures]
            observed.extend((success, False) for success in successes)
            if stored.get("observed_at"):
                observed.append((stored["observed_at"], stored.get("state") == "needs_user_action"))
            if observed:
                observed_at, needs_user_action = max(observed, key=lambda entry: entry[0])
                status.update(
                    state="needs_user_action" if needs_user_action else "validated",
                    observed_at=observed_at,
                    needs_user_action=needs_user_action,
                )
        key = tag if not backend else f"{tag}@{backend}"
        if backend:
            status.update(service=tag, backend=backend)
        stored_is_current = stored.get("observed_at") == status["observed_at"] and (
            (stored.get("state") == "needs_user_action") == status["needs_user_action"]
        )
        if stored_is_current and stored.get("authentication"):
            status["authentication"] = stored["authentication"]
        if stored_is_current and stored.get("fallback"):
            status["fallback"] = stored["fallback"]
        result[key] = status
    return result


def authentication_services(services: list[dict]) -> list[dict]:
    """Use each configured backend's own service contract when it is available."""
    defaults = read_config().get("service_defaults") or {}
    inventories = {}
    entries = []
    for service in services:
        selected = (defaults.get(service["tag"]) or {}).get("backend")
        if selected not in sonarr_sync.BACKENDS:
            entries.append(service)
            continue
        if selected not in inventories:
            try:
                inventories[selected] = sonarr_sync.BACKENDS[selected].services()
            except UnshackleError:
                inventories[selected] = None
        inventory = inventories[selected]
        selected_service = next((entry for entry in inventory or [] if entry.get("tag") == service["tag"]), None)
        entries.append({**(selected_service or {"tag": service["tag"]}), "backend": selected})
    return entries


def authentication_methods(services: list[dict]) -> dict[str, list[str]]:
    """The fixed authentication methods each live service declares, by backend identity."""
    return {
        service["tag"] if not service.get("backend") else f"{service['tag']}@{service['backend']}": [
            method
            for method in service.get("auth_methods") or []
            if method in ("pairing", "cookies", "credentials")
        ]
        for service in services
        if isinstance(service, dict) and isinstance(service.get("tag"), str)
    }


def stats_of(cards: list[dict], now: datetime) -> dict:
    """What the history adds up to: the last 30 days, 8 weeks of downloads, and each service."""
    def when(c):
        return datetime.fromisoformat(c["started"])
    ended = [c for c in cards if c.get("ended") and c.get("outcome") in ("downloaded", "failed", "kept", "import")]
    recent = [c for c in ended if now - when(c) <= timedelta(days=30)]
    took = lambda c: (datetime.fromisoformat(c["ended"]) - when(c)).total_seconds()
    local = now.astimezone(sonarr_sync.LOCAL)  # weeks start on Monday where the user is, not in UTC
    week0 = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    weeks = []
    for i in range(7, -1, -1):
        start = week0 - timedelta(weeks=i)
        these = [c for c in ended if start <= when(c) < start + timedelta(weeks=1)]
        weeks.append({"start": start.date().isoformat(), **{o: sum(c["outcome"] == o or (o == "kept" and c["outcome"] == "import") for c in these) for o in ("downloaded", "failed", "kept")}})
    services = {}
    for c in ended:
        sv = services.setdefault(c["service"], {"service": c["service"], "downloaded": 0, "failed": 0, "kept": 0, "last_success": None, "took": []})
        sv["kept" if c["outcome"] == "import" else c["outcome"]] += 1  # downloaded, not imported: with kept
        if c["outcome"] == "downloaded":
            sv["took"].append(took(c))
            sv["last_success"] = max(sv["last_success"] or "", c["ended"])
    for sv in services.values():
        tries = sv["downloaded"] + sv["failed"]
        sv["success"] = round(100 * sv["downloaded"] / tries) if tries else None
        sv["average"] = round(sum(sv["took"]) / len(sv["took"])) if sv["took"] else None
        del sv["took"]
    done = [c for c in recent if c["outcome"] == "downloaded"]
    tries = sum(c["outcome"] in ("downloaded", "failed") for c in recent)
    return {
        "month": {"downloaded": len(done), "failed": sum(c["outcome"] == "failed" for c in recent),
                  "kept": sum(c["outcome"] in ("kept", "import") for c in recent),
                  "success": round(100 * len(done) / tries) if tries else None,
                  "average": round(sum(map(took, done)) / len(done)) if done else None},
        "weeks": weeks,
        "services": sorted(services.values(), key=lambda v: -(v["downloaded"] + v["failed"] + v["kept"])),
        "since": min((c["started"] for c in ended), default=None),
    }


async def stats(_):
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
    return web.json_response(stats_of(cards, datetime.now(timezone.utc)))


async def busy(_):
    """How many downloads run and wait now: the menu's Activity says so, whatever page is open."""
    remote_logins, setups = await asyncio.gather(
        asyncio.to_thread(UNSHACKLE.logins),
        asyncio.to_thread(sonarr_sync.authentication_setups),
    )
    remote_approvals = [
        {"service": login["service"], "message": login["approval"]["message"]}
        for login in remote_logins
        if login.get("approval")
    ]
    setup_approvals = [
        {"service": setup["service"], "message": setup["approval"]["message"]}
        for setup in setups
        if setup.get("approval")
    ]
    approvals = sonarr_sync.EpisodeRun.approvals() + remote_approvals + setup_approvals
    authentication = sonarr_sync.EpisodeRun.authentications() + [
        {"service": login["service"], "observation": login["authentication"]}
        for login in remote_logins
        if login.get("authentication")
    ]
    return web.json_response({"running": len(sonarr_sync.EpisodeRun.active), "queued": len(sonarr_sync.waiting),
                              "approvals": approvals, "authentication": authentication,
                              "authentication_setups": setups})


async def health_of_series(_):
    """The failing series alone, as /api/state has them: a series' page asks again once one of its downloads ends."""
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
    return web.json_response({str(k): v for k, v in series_health(cards).items()})


def live_run_cards() -> list[dict]:
    """Queued and active running cards only, without reading completed history files."""
    queued = [c for c in list(sonarr_sync.waiting.values()) if c.get("outcome") == "running"]
    active = []
    if sonarr_sync.RUNS_DIR.exists():
        for run_id in sorted(sonarr_sync.EpisodeRun.active, reverse=True):
            try:
                card = json.loads((sonarr_sync.RUNS_DIR / f"{run_id}.json").read_text())
            except (OSError, ValueError):
                continue
            if card.get("ended"):
                if card.get("outcome") == "running":
                    active.append(card)
            else:
                active.append({**card, "outcome": "running"})
    return queued + active


async def runs(request):
    """The history's cards; ?live=1: only those going on (a series' page asks every few seconds)."""
    if request.query.get("live") and run_cards is _RUN_CARDS_IMPL:
        if not sonarr_sync.EpisodeRun.active and not sonarr_sync.waiting:
            return web.json_response([])
        return web.json_response(await asyncio.to_thread(live_run_cards))
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else []
    if request.query.get("live"):
        cards = [c for c in cards if c.get("outcome") == "running"]
    return web.json_response(cards)


async def runs_live(request):
    """The downloads going on now, pushed as they change (server-sent events): Activity's bars move in real time."""
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})  # a reverse proxy must not hold it back
    await response.prepare(request)
    last, quiet = None, 0.0
    try:
        while True:
            live = await asyncio.to_thread(live_cards) if sonarr_sync.EpisodeRun.active else []  # idle: no thread
            data = json.dumps(live)
            if data != last:
                await response.write(f"data: {data}\n\n".encode())
                last, quiet = data, 0.0
            elif quiet >= 15:
                await response.write(b": still here\n\n")  # keeps proxies from closing an idle stream
                quiet = 0.0
            await asyncio.sleep(0.5)
            quiet += 0.5
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return response


def live_cards() -> list[dict]:
    cards = []
    for run_id in sorted(sonarr_sync.EpisodeRun.active, reverse=True):
        try:
            cards.append({**json.loads((sonarr_sync.RUNS_DIR / f"{run_id}.json").read_text()), "outcome": "running"})
        except (OSError, ValueError):
            continue  # being written: the next tick
    return cards


async def send_log(ws, run_id: str) -> None:
    """One attempt's log down the socket, raw ANSI and all: live while it runs, whole once done."""
    log, card = sonarr_sync.RUNS_DIR / f"{run_id}.log", sonarr_sync.RUNS_DIR / f"{run_id}.json"
    pos = max(0, log.stat().st_size - 3_000_000) if log.exists() else 0  # a long progress log: its end
    while not ws.closed:
        size = log.stat().st_size if log.exists() else 0
        if size > pos:
            with log.open("rb") as f:
                f.seek(pos)
                data = f.read(min(size - pos, 1_000_000))
            pos += len(data)
            await ws.send_bytes(data)
            continue
        try:
            ended = json.loads(card.read_text()).get("ended")
        except (OSError, ValueError):
            ended = None
        if ended or not log.exists() or run_id not in sonarr_sync.EpisodeRun.active:
            return  # all of it sent (an attempt cut off by a restart never ends: its log is all there is)
        await asyncio.sleep(0.25)


BATCH_ID = jobs.BATCH_ID_PATTERN


async def terminal(request):
    """Stream an attempt's log (?run=), or a job's: the logs of the episodes picked together (?batch=),
    one after the other as they come, until the last is done."""
    origin = urlparse(request.headers.get("Origin", "")).netloc
    if origin != request.host:  # other sites open in the browser must not read it
        raise web.HTTPForbidden(text="Terminal connection refused because the request came from another site. Open DownStream directly and try again.")
    run_id, batch = request.query.get("run", ""), request.query.get("batch", "")
    if not (RUN_ID.fullmatch(run_id) or BATCH_ID.fullmatch(batch)):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    try:
        if run_id:
            await send_log(ws, run_id)
        sent: set[str] = set()
        over = False  # the job seen ended: one more read, its last card may have come since the one before
        while batch and not ws.closed:
            cards = sorted((c for c in await asyncio.to_thread(run_cards) if c.get("batch") == batch and not c.get("waiting") and c["outcome"] != "cancelled"), key=lambda c: c["id"])
            todo = [c for c in cards if c["id"] not in sent]
            if todo:
                c = todo[0]
                await ws.send_bytes(f"\r\n\x1b[1;36m━━━ {c['series']} {c['sxxeyy']} ━━━\x1b[0m\r\n".encode())
                await send_log(ws, c["id"])
                sent.add(c["id"])
            elif batch in sonarr_sync.running_jobs or any(w.get("batch") == batch for w in list(sonarr_sync.waiting.values())):
                await asyncio.sleep(0.5)  # the next one has not started yet (out of the queue, its log not yet made)
            elif not over:
                over = True
            else:
                break
        await ws.close()
    except ConnectionResetError:
        # A viewer can disconnect after ws.closed was checked; its job still runs.
        pass
    return ws


async def sync_log(_):
    return web.json_response({"running": running(), "updated": last_sync.isoformat() if last_sync else None})


# ---- Password, session and first-run setup ----

SESSION_COOKIE = "unshackle_session"
SESSION_DAYS = 30
STATIC = {"/apple-touch-icon.png": "image/png", "/icon-192.png": "image/png", "/icon-512.png": "image/png",
          "/icon-maskable-192.png": "image/png", "/icon-maskable-512.png": "image/png",
          "/icon-32.png": "image/png", "/icon-16.png": "image/png",  # the browser tab's favicon, pixel-fitted cuts
          "/manifest.webmanifest": "application/manifest+json", "/sw.js": "text/javascript",  # what a phone fetches to install the app, logged in or not
          "/codemirror.js": "text/javascript", "/unshackle-keys.json": "application/json",  # the unshackle.yaml editor: public code and docs
          "/xterm.js": "text/javascript", "/xterm-fit.js": "text/javascript", "/xterm.css": "text/css"}  # Activity's terminal, served here: no CDN
STATIC |= {f"/i18n/{f.name}": "application/json" for f in (HERE / "static" / "i18n").glob("*.json")}  # the page's languages, the login's too
PAGE_FILES = {
    **{f"/css/{f.name}": "text/css" for f in (HERE / "static" / "css").glob("*.css")},
    **{f"/js/{f.name}": "text/javascript" for f in (HERE / "static" / "js").glob("*.js")},
}
OPEN_PATHS = {"/", "/health", "/api/session", "/api/login", "/api/logout", *STATIC, *PAGE_FILES}
SETUP_PATHS = {"/api/setup", "/api/setup/found", "/api/setup/backups", "/api/setup/restore", "/api/sonarr/test", "/api/unshackle/test"}  # open only until a password exists
failed_logins: dict[str, list[float]] = {}


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex()
    return f"scrypt${salt}${digest}"


def password_ok(password: str, stored: str) -> bool:
    try:
        salt = stored.split("$")[1]
    except IndexError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def session_value(auth: dict) -> str:
    signed = f"{int(time.time()) + SESSION_DAYS * 86400}.{secrets.token_hex(8)}"  # the nonce: two sessions never share a signature
    return f"{signed}.{hmac.new(auth['secret'].encode(), signed.encode(), 'sha256').hexdigest()}"


def read_session(value: str) -> tuple[int, str, str] | None:
    """(expires, what was signed, signature) of "expires.nonce.signature", or of the older "expires.signature"."""
    signed, _, signature = value.rpartition(".")
    expires = signed.partition(".")[0]
    if not (expires.isascii() and expires.isdigit() and signature):
        return None
    return int(expires), signed, signature


def from_proxy(request) -> bool:
    """Whether the connection comes from one of the reverse proxy's addresses: the peer itself, never X-Real-IP or
    X-Forwarded-For, which anyone writes."""
    try:
        peer = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    return any(peer in n for n in proxy_networks(sonarr_sync.SETTINGS.get("proxy_auth_from")) if n.version == peer.version)


def proxy_networks(sources) -> list:
    """The proxy's addresses as saved, comma-separated; none when one of them can't be read."""
    try:
        return [ipaddress.ip_network(s.strip(), strict=False) for s in str(sources or "").split(",") if s.strip()]
    except ValueError:
        return []


def proxy_user(request) -> str:
    """The user a reverse proxy vouches for: its header, only on a connection from the proxy. Empty otherwise."""
    header = sonarr_sync.SETTINGS.get("proxy_auth_header")
    return request.headers.get(header, "").strip()[:200] if header and from_proxy(request) else ""


def logged_in(request, auth: dict) -> bool:
    session = read_session(request.cookies.get(SESSION_COOKIE, ""))
    if not session or session[0] < time.time() or not auth.get("secret"):
        return False
    _, signed, signature = session
    expected = hmac.new(auth["secret"].encode(), signed.encode(), "sha256").hexdigest()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        return False
    revoked = revoked_sessions()
    return revoked is not None and signature not in revoked  # a list it can't read: no session is trusted


def revoked_sessions() -> dict | None:
    """The sessions closed before their end, or None when the list can't be read or makes no sense: then none is
    trusted (logged_in), and the next login with the password starts afresh (login)."""
    try:
        return read_json_cached(LOGGED_OUT_FILE, {}, strict=True, invalid_raises=True)
    except OSError:
        return None


def setup_code_ok(body: dict) -> bool:
    """Bytes compared: compare_digest raises on non-ASCII text, which would be a 500 instead of a wrong code."""
    return hmac.compare_digest(str(body.get("setup_code") or "").strip().encode(), SETUP_CODE.encode())


LOGGED_OUT_FILE = sonarr_sync.DATA / "logged_out.json"  # sessions closed before their end: {signature: expires}
LOGGED_OUT_LOCK = threading.Lock()  # two logouts at once each read, then write the whole list: one would drop the other


def forget_session(value: str) -> None:
    """Log out for good: the cookie, copied before, is refused until it would have expired."""
    session = read_session(value)
    if not session:
        return
    expires, _, signature = session
    with LOGGED_OUT_LOCK:
        closed = {sig: until for sig, until in read_json(LOGGED_OUT_FILE, {}, strict=True, invalid_raises=True).items()
                  if until > time.time()}  # the expired ones go
        write_atomic(LOGGED_OUT_FILE, json.dumps({**closed, signature: expires}), PRIVATE)
        _invalidate_json_cache(LOGGED_OUT_FILE)


def with_session(request, response, auth: dict):
    https = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
    response.set_cookie(SESSION_COOKIE, session_value(auth), max_age=SESSION_DAYS * 86400,
                        httponly=True, samesite="Strict", secure=https, path="/")
    return response


LOGIN_TRIES = 5  # per address, in 5 minutes


def recent_failures(ip: str, now: float) -> list[float]:
    """This address's wrong passwords of the last 5 minutes, or a 429 when there were too many. Per address only:
    a cap on all addresses together would let anyone lock the owner out."""
    for key in [k for k, times in failed_logins.items() if not any(now - t < 300 for t in times)]:
        failed_logins.pop(key, None)  # forgotten after 5 minutes: the table never grows
    recent = [t for t in failed_logins.get(ip, []) if now - t < 300]
    if len(recent) >= LOGIN_TRIES:
        raise web.HTTPTooManyRequests(text="Too many wrong passwords: wait 5 minutes")
    return recent


password_slots = asyncio.Semaphore(2)  # scrypt takes 16 MiB and a thread: a burst of tries waits its turn on the loop


async def password_try(request, password: str) -> bool:
    """One password check under login's limits. The try is counted before scrypt runs, so tries sent all at
    once count all the same, and a right password forgives this address's tries."""
    ip, now = client_ip(request), time.time()
    recent_failures(ip, now)  # 429 when there were too many
    failed_logins.setdefault(ip, []).append(now)  # no await since the check: nothing slips in between
    stored = read_config()["auth"].get("password")
    async with password_slots:
        ok = bool(stored) and await asyncio.to_thread(password_ok, password, stored)
    if ok:
        failed_logins.pop(ip, None)
    return ok


def client_ip(request) -> str:
    """Who is trying to log in. X-Real-IP is believed only from the proxy's listed addresses, as the proxy sets it
    itself; X-Forwarded-For never: its first entry is the client's to write, which would let anyone dodge the limit."""
    remote = request.remote or "?"
    ip = (request.headers.get("X-Real-IP", "").strip() if from_proxy(request) else "") or remote
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 6 and address.ipv4_mapped:  # an IPv4 client on a dual-stack socket: its own address
        return str(address.ipv4_mapped)
    # an IPv6 client holds a whole /64: counted per address, it would get a fresh limit for every try
    return str(ipaddress.ip_network(f"{address}/64", strict=False)) if address.version == 6 else ip


# ---- The API for other programs: /api/v1, with an API key; its answers keep their shape (docs/API.md) ----

API_KEY_HEADER = "X-Api-Key"


def api_key_ok(request, auth: dict) -> bool:
    """The key opens /api/v1 only: the password, cookies, CDM and unshackle.yaml stay behind the login.
    Only its hash is kept, so the config file never holds it."""
    given = request.headers.get(API_KEY_HEADER, "")
    return bool(given and auth.get("api_key") and request.path.startswith("/api/v1/")
                and hmac.compare_digest(hashlib.sha256(given.encode()).hexdigest(), auth["api_key"]))


async def json_object(request) -> dict:
    """The request's JSON body, an object, or a 400 saying so."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Send a JSON object")
    return body


async def api_key_action(request):
    """A new key (shown this once, the old one stops working) or none at all. A new one needs the password
    again: a session left open somewhere must not be enough to mint lasting access."""
    if request.match_info["action"] == "new":
        await reauth(request, str((await json_object(request)).get("password") or ""))
    with CONFIG_LOCK:  # a sync's write in between would bring a revoked key back
        config = read_config()
        for k in ("api_key", "api_key_created"):
            config["auth"].pop(k, None)
        key = None
        if request.match_info["action"] == "new":
            key = secrets.token_urlsafe(32)
            config["auth"].update(api_key=hashlib.sha256(key.encode()).hexdigest(), api_key_created=datetime.now(timezone.utc).isoformat())
        write_config(config)
    return web.json_response({"key": key, "created": config["auth"].get("api_key_created")})


def v1_download(card: dict) -> dict:
    state = "queued" if card.get("waiting") else card.get("outcome") or "running"
    return {"id": card["id"], "series": card["series"], "tvdbId": card["tvdbId"], "episode": card["sxxeyy"],
            "episodeId": card.get("episodeId"), "service": card.get("service"), "state": state,
            "step": card.get("step") if state == "running" else None,
            "question": (card.get("prompt") or {}).get("text") if state == "running" else None,
            "started": card.get("started"), "ended": card.get("ended"), "error": card.get("cause") or None}


async def v1_status(_):
    box = await asyncio.to_thread(sonarr_sync.read_inbox)
    read_at = box.get("read_at") or ""
    return web.json_response({
        "version": __version__,
        **{name: {"ok": health[name].get("ok"), "error": health[name].get("error")} for name in ("sonarr", "unshackle")},
        "sync": {"running": running(), "last": last_sync.isoformat() if last_sync else None},
        "downloads": {"running": len(sonarr_sync.EpisodeRun.active), "queued": len(sonarr_sync.waiting)},
        "unread": sum(1 for i in box["items"] if i["at"] > read_at),
    })


def limit_of(request, default: int = 50) -> int:
    value = request.query.get("limit", str(default))
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 500:
        raise web.HTTPBadRequest(text="limit must be from 1 to 500")
    return int(value)


async def v1_downloads(request):
    limit = limit_of(request)
    cards = await asyncio.to_thread(run_cards) if sonarr_sync.RUNS_DIR.exists() else list(sonarr_sync.waiting.values())
    return web.json_response([v1_download(c) for c in cards[:limit]])


def episode_ids_of(tvdb: int, episodes: list[str]) -> list[int]:
    """Sonarr's ids for a series' episodes named S01E02."""
    series = sonarr_sync.sonarr_get("series", tvdbId=tvdb)
    if not series:
        raise web.HTTPNotFound(text=f"Sonarr has no series with TVDB id {tvdb}")
    known = {f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}": e["id"] for e in sonarr_sync.sonarr_get("episode", seriesId=series[0]["id"])}
    missing = [x for x in episodes if x not in known]
    if missing:
        raise web.HTTPNotFound(text=f"Sonarr has no {', '.join(missing)} for this series")
    return [known[x] for x in episodes]


def sonarr_codes_of_service(tvdb: int, codes: list[str]) -> tuple[dict[str, str], list[str]]:
    """The service's own episode codes (Disney+'s S04E05) as the main Sonarr numbers them (S17E45): by the series' last
    listing on the service first (an episode found there by its very title), else by its numbering read backwards.
    ({service code: Sonarr code}, the codes no Sonarr episode answers to, or more than one)."""
    show = read_config()["series"].get(tvdb) or {}
    series = sonarr_sync.sonarr_get("series", tvdbId=tvdb)
    if not series:
        raise web.HTTPNotFound(text=f"Sonarr has no series with TVDB id {tvdb}")
    eps = [e for e in sonarr_sync.sonarr_get("episode", seriesId=series[0]["id"]) if e["seasonNumber"] > 0 or e.get("episodeNumber")]
    code_of = {e["id"]: f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}" for e in eps}
    hit = read_json(SERVICE_LISTS, {}).get(str(tvdb)) or {}
    # of the series' service, URL and numbering now: a listing kept from before a numbering change maps the old way
    listed = hit.get("available") or {} if same_listing(hit, show) and hit.get("v") == SERVICE_LIST_FORMAT else {}
    found, missing = {}, []
    for code in codes:
        by_list = {int(i) for i, m in listed.items() if str(m.get("service") or "").split(".")[0] == code
                   and (m.get("match") != "title" or m.get("same")) and int(i) in code_of}
        if len(by_list) == 1:
            found[code] = code_of[by_list.pop()]
            continue
        # the numbering backwards, an episode the listing puts under another number left out (it is that one, not this)
        by_number = [e for e in eps if (sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]) or "").split(".")[0] == code
                     and str((listed.get(str(e["id"])) or {}).get("service") or code).split(".")[0] == code]
        if len(by_number) == 1 and not by_list:
            found[code] = code_of[by_number[0]["id"]]
        else:
            missing.append(code)
    return found, missing


def file_speaks(ep: dict, lang: str) -> bool | None:
    """Whether the episode's file has audio in this language, from Sonarr's media info; None: no file."""
    if not ep.get("hasFile"):
        return None
    streams = ((ep.get("episodeFile") or {}).get("mediaInfo") or {}).get("audioStreams") or []
    tags = [str(t["language"]).strip() for t in streams if str(t.get("language") or "").strip()]
    return sonarr_sync.speaks(tags, [lang])


# A download's own proxy, as Unshackle's --proxy takes a provider's region: nordvpn:fr, surfshark:tw, protonvpn:us:ny
PROXY_OVERRIDE = re.compile(r"[a-z]+:[a-z]{2}[a-z0-9:-]{0,30}(?:@-?[\w.-]{1,40})?", re.IGNORECASE)  # @: a network or IP (after 6.0.0)
# A download's own video codec, by its usual names, as the quality ladders call it
VCODEC_OVERRIDE = {"h.264": "AVC", "avc": "AVC", "h.265": "HEVC", "hevc": "HEVC"}


def video_override(body: dict) -> dict:
    """{"vcodec", "quality"} asked for this download, over the series' ladder; {} when neither is."""
    vcodec, quality = body.get("vcodec"), body.get("quality")
    if vcodec not in (None, "") and (not isinstance(vcodec, str) or vcodec.strip().lower() not in VCODEC_OVERRIDE):
        raise web.HTTPBadRequest(text='"vcodec" is "H.264" or "H.265"')
    if quality not in (None, "") and (type(quality) is not int or not 480 <= quality <= 4320):
        raise web.HTTPBadRequest(text='"quality" is a height from 480 to 4320, such as 1080 or 2160')
    return {**({"vcodec": VCODEC_OVERRIDE[vcodec.strip().lower()]} if vcodec else {}), **({"quality": quality} if quality else {})}


async def v1_start_download(request):
    """Episodes by Sonarr's ids, or by the series' TVDB id and S01E02: downloaded as the page's Download does,
    a file Sonarr has replaced only by a better one. "sonarr": for another Sonarr (its ids), "retry": as a retry,
    "replace": Replace anyway, as the page's button, "proxy": this download's own proxy (nordvpn:fr) over the series',
    "vcodec" (H.264, H.265) and "quality" (1080): its own video, over the series' quality ladder.
    "numbering": "service": "episodes" as the series' service numbers them (Disney+'s S04E05), found in Sonarr by its
    last listing there or the series' numbering. "audio": "fr", that language just came on the service: an episode with no
    file is downloaded, one whose file has it downloaded again (the service's is better), one whose file lacks it gets
    it as the audio upgrade setting says (the track added, or the episode again)."""
    body = await json_object(request)
    replace = body.get("replace") is True
    audio = str(body.get("audio") or "").strip().lower()
    if audio and not LANGUAGE_TAG.fullmatch(audio):
        raise web.HTTPBadRequest(text='"audio" is one language code, such as "fr"')
    head, dash, region = audio.partition("-")  # fre as fr, as speaks reads a file's tags: the same language either way
    audio = sonarr_sync.LANGS.get(head, head) + dash + region
    by_service = body.get("numbering") == "service"
    if body.get("numbering") not in (None, "", "sonarr", "service"):
        raise web.HTTPBadRequest(text='"numbering" is "service" (the service\'s own episode codes) or "sonarr"')
    proxy = body.get("proxy") or ""
    if not isinstance(proxy, str) or (proxy and not PROXY_OVERRIDE.fullmatch(proxy)):
        raise web.HTTPBadRequest(text='"proxy" is a proxy provider and a region, such as "nordvpn:fr"')
    video = video_override(body)
    ids, tvdb = body.get("episodeIds"), body.get("tvdbId")
    inst = sonarr_named(str(body.get("sonarr") or ""))  # None: the main Sonarr (by mj23au, #10)
    names = [str(x).upper() for x in body.get("episodes") or []] if isinstance(body.get("episodes"), list) else []
    if type(tvdb) is int and names and all(re.fullmatch(r"S\d+E\d+", x) for x in names):
        if not (read_config()["series"].get(tvdb) or {}).get("service"):
            raise web.HTTPNotFound(text=f"DownStream downloads no series with TVDB id {tvdb}: set it up on its page first")
        names = [f"S{int(m[1]):02}E{int(m[2]):02}" for m in (re.fullmatch(r"S(\d+)E(\d+)", x) for x in names)]
        try:
            if by_service:  # the service's codes, as the main Sonarr numbers them (its listing holds the main one's ids)
                found, missing = await asyncio.to_thread(sonarr_codes_of_service, tvdb, names)
                if missing:
                    svc = (read_config()["series"].get(tvdb) or {}).get("service") or "the service"
                    raise web.HTTPNotFound(text=f"No episode of Sonarr is {svc}'s {', '.join(missing)} for this series")
                names = [found[x] for x in names]
            ids = await asyncio.to_thread(on_sonarr, inst, episode_ids_of, tvdb, names)
        except requests.RequestException as e:
            raise web.HTTPBadGateway(text=sonarr_unreachable(e))
    if not ids or not isinstance(ids, list) or not all(type(i) is int and i > 0 for i in ids):
        raise web.HTTPBadRequest(text='Give "episodeIds", or "tvdbId" and "episodes" such as ["S01E02"]')
    if len(ids) > 100:
        raise web.HTTPBadRequest(text="At most 100 episodes at a time")
    sonarr_name = inst["name"] if inst else ""

    @functools.cache
    def check_new_job() -> None:
        if why := on_sonarr(inst, cdm_refusal, ids):
            raise web.HTTPBadRequest(text=no_credentials(why))
        if why := still_on_serve(ids, sonarr_name):
            raise web.HTTPConflict(text=no_credentials(why))

    numbering = None
    if body.get("retry") is True:  # the same numbering, and Replace anyway, as the attempt it retries: as the page's Retry
        if not (alike := await asyncio.to_thread(retried_alike, ids, sonarr_name)):
            raise web.HTTPBadRequest(text="These episodes were last tried with different numbering, Replace anyway, or audio language. Retry them separately.")
        numbering, replace, audio = alike[0], replace or alike[1], audio or alike[2]
    common = {**({"kind": "retry"} if body.get("retry") is True else {}), **({"sonarr": sonarr_name} if inst else {}),
              **({"proxy": proxy} if proxy else {}), **({"video": video} if video else {}),
              **({"numbering": numbering} if numbering is not None else {})}
    if not audio:
        result = await admit_v1_download(ids, check_new_job, **common, **({"replace": True} if replace else {}))
        return web.json_response({"queued": len(ids), **result})
    # that language just came on the service: DownStream decides per episode from the file Sonarr has
    eps = await asyncio.to_thread(on_sonarr, inst, lambda: sonarr_sync.sonarr_get("episode", episodeIds=ids, includeSubresources="episodeFile"))
    kinds = {e["id"]: file_speaks(e, audio) for e in eps}
    fresh, again, lacking = ([i for i in ids if kinds.get(i) is k] for k in (None, True, False))
    common["audio"] = audio  # each download asks it first, the series' own after it, and accepts it
    groups = []
    if fresh:
        groups.append((fresh, common))
    if again:
        groups.append((again, {**common, "replace": True}))
    add_track = lacking and sonarr_sync.SETTINGS.get("upgrade_mode") == "add_track" and not inst and not video and not proxy
    if lacking and not add_track:
        kind = "retry" if body.get("retry") is True else "upgrade"
        groups.append((lacking, {**common, "replace": True, "kind": kind}))
    admission = await admit_v1_audio_groups(groups, check_new_job, (lacking, audio) if add_track else None)
    return web.json_response({"queued": len(ids), "downloaded": len(fresh), "replaced": len(again), "audio_added": len(lacking),
                              **admission})


async def v1_stop(request):
    """Stop a download: one running is cancelled, one still queued leaves the queue."""
    if m := re.fullmatch(r"waiting-(\d+)", request.match_info["run_id"]):
        card = await asyncio.to_thread(sonarr_sync.take_out, int(m[1]))
        if card is None:
            raise web.HTTPConflict(text="This download has already started")
        await asyncio.to_thread(sonarr_sync.cancel_queued, card)
        return web.json_response({"stopping": True})
    return await stop_run(request)


async def v1_notifications(request):
    limit = limit_of(request)
    box = await asyncio.to_thread(sonarr_sync.read_inbox)
    read_at = box.get("read_at") or ""
    return web.json_response({"unread": sum(1 for i in box["items"] if i["at"] > read_at), "items": [
        {k: i.get(k) for k in ("id", "at", "level", "title", "message")} | {"unread": i["at"] > read_at} for i in box["items"][:limit]]})


@web.middleware
async def password_required(request, handler):
    auth = read_auth()
    if request.path in OPEN_PATHS or (request.path in SETUP_PATHS and not auth.get("password")):
        return await handler(request)
    if not auth.get("password"):
        raise web.HTTPForbidden(text="Set Unshackle up first")
    if not (logged_in(request, auth) or proxy_user(request) or api_key_ok(request, auth)):
        raise web.HTTPUnauthorized(text="Sign in first")
    return await handler(request)


async def session(request):
    """What the page must show first: the setup, the login, or the app."""
    config = read_config()
    auth, settings = config["auth"], sonarr_sync.load_settings(config)
    by_proxy = proxy_user(request) if auth.get("password") else ""  # the setup comes first, whatever the proxy says
    body = {"configured": bool(auth.get("password")), "logged_in": logged_in(request, auth) or bool(by_proxy)}
    if by_proxy:
        body["proxy_user"] = by_proxy
    if body["logged_in"]:  # for Settings › General › Account & Backups: until when, and since when the password is the same
        body["expires"] = read_session(request.cookies[SESSION_COOKIE])[0] if logged_in(request, auth) else None
        body["password_changed"] = auth.get("changed")
        body["api_key"] = {"set": bool(auth.get("api_key")), "created": auth.get("api_key_created")}
    if not body["configured"]:  # what the setup starts from; addresses and paths only with the setup code
        body["setup"] = {"country": settings["country"], "timezone": settings["timezone"], "unshackle_mode": UNSHACKLE.mode}
        if not (config.get("settings") or {}).get("country"):  # not chosen yet: the page takes the time zone's country
            body["setup"]["zone_countries"] = zone_countries()
    return web.json_response(body)


def zone_countries() -> dict[str, str]:
    """Each time zone's country ("Australia/Melbourne": "AU"), from the system's tz database."""
    for folder in zoneinfo.TZPATH:
        try:
            lines = (Path(folder) / "zone.tab").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        rows = (line.split("\t") for line in lines if line and not line.startswith("#"))
        return {row[2]: row[0] for row in rows if len(row) >= 3}
    return {}  # shortcut: no zone.tab on this system (Windows), the setup keeps US until picked; ship one if that matters


async def setup_found(request):
    """What the environment already says for the setup (a key only as "found"), once the setup code is
    given: before, anyone who reaches a fresh install would learn its addresses and folders."""
    body = await json_object(request)
    if read_config()["auth"].get("password"):
        raise web.HTTPForbidden(text=ALREADY_SET_UP)
    if not trusted(request, body):
        raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
    settings = sonarr_sync.load_settings(read_config())
    return web.json_response({
        **{k: settings[k] for k in ("sonarr_url", "sonarr_downloads", "unshackle_url", "unshackle_command", "downloads", "unshackle_downloads")},
        "sonarr_api_key_set": bool(settings["sonarr_api_key"]),
        "unshackle_api_key_set": bool(settings["unshackle_api_key"]),
    })


# What's new: the new options a person has seen (their "New" badges gone), for the account, on every device.
# A new install sees nothing as new: its options are all new to it, so none is pointed at.
NEWS_FILE = sonarr_sync.DATA / "news_seen.json"  # {"seen": [ids], "installed": the version set up with}
NEWS_ID = re.compile(r"[a-z0-9-]{1,40}")


def news_installed() -> None:
    write_atomic(NEWS_FILE, json.dumps({**read_json(NEWS_FILE, {}), "installed": __version__}))


async def news_seen(request):
    """Mark news items seen ({"ids": [...]})."""
    body = await json_object(request)
    ids = [i for i in body.get("ids") or [] if isinstance(i, str) and NEWS_ID.fullmatch(i)][:50]
    news = read_json(NEWS_FILE, {})
    news["seen"] = sorted(set(news.get("seen") or []) | set(ids))
    write_atomic(NEWS_FILE, json.dumps(news))
    return web.json_response(news)


# The release notes, from the CHANGELOG shipped in the package (the repository's root when run from a checkout)
CHANGELOG_FILES = (Path(__file__).with_name("CHANGELOG.md"), Path(__file__).parent.parent / "CHANGELOG.md")
CHANGE_KINDS = {"added": "new", "changed": "improved", "fixed": "fix", "security": "security"}


def changelog() -> list[dict]:
    """[{"version", "date", "changes": [{"kind": new|improved|fix|security|note, "text": markdown}]}], newest first."""
    path = next((p for p in CHANGELOG_FILES if p.is_file()), None)
    releases, kind, cur = [], "note", None
    for line in path.read_text(encoding="utf-8").splitlines() if path else []:
        if m := re.match(r"## \[([^\]]+)\](?: - (\S+))?", line):
            releases.append({"version": m[1], "date": m[2], "changes": []})
            kind, cur = "note", None
        elif not releases or line.startswith("[") and "]: " in line:
            continue
        elif line.startswith("### "):
            kind, cur = CHANGE_KINDS.get(line[4:].strip().lower(), "note"), None
        elif not line.strip() or re.fullmatch(r"\*\*[^*]+\*\*", line.strip()):  # a gap, or a group's name
            cur = None
        elif line.startswith("- "):
            cur = {"kind": kind, "text": line[2:].strip()}
            releases[-1]["changes"].append(cur)
        elif cur:  # the next line of a change
            cur["text"] += " " + line.strip()
        else:  # a paragraph of its own: a note
            cur = {"kind": "note", "text": line.strip()}
            releases[-1]["changes"].append(cur)
    return [r for r in releases if r["changes"]]


async def release_notes(request):
    return web.json_response({"installed": __version__, "releases": changelog()})


async def setup_backups(request):
    """The setup of a new install: the backups found in its data folder, once the setup code is given."""
    body = await json_object(request)
    if read_config()["auth"].get("password"):
        raise web.HTTPForbidden(text=ALREADY_SET_UP)
    if not trusted(request, body):
        raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
    return web.json_response({"saved": backups_info()["saved"]})


async def setup_restore(request):
    """The setup of a new install from a backup (one found in backups/, or a file): the setup code, a new password
    (a backup never holds one), then the backup's settings. Sonarr and Unshackle are tested with the addresses it
    brings, and said how it went, but the restore is done either way: in a rebuild, one may not be back yet."""
    config = read_config()
    if config["auth"].get("password"):
        raise web.HTTPForbidden(text=ALREADY_SET_UP)
    body = await json_object(request)
    if not setup_code_ok(body):
        raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
    password = str(body.get("password") or "")
    if len(password) < 8:
        raise web.HTTPBadRequest(text="Password must be at least 8 characters")
    text = saved_backup(str(body["name"])).read_text(encoding="utf8") if body.get("name") else str(body.get("text") or "")
    data = await asyncio.to_thread(backup_data, text, str(body.get("passphrase") or ""))
    auth = {"password": hash_password(password), "secret": secrets.token_hex(32), "changed": datetime.now(timezone.utc).isoformat()}
    write_config({**{k: data[k] for k in BACKUP_KEYS if data.get(k) is not None}, "auth": auth})
    news_installed()
    settings = sonarr_sync.load_settings(read_config())
    checks = {}
    try:
        await asyncio.to_thread(sonarr_status, settings["sonarr_url"], settings["sonarr_api_key"])
        checks["sonarr"] = {"ok": True}
    except (requests.RequestException, ValueError) as e:
        checks["sonarr"] = {"ok": False, "error": sonarr_unreachable(e)}
    try:
        await asyncio.to_thread(check_unshackle, settings)
        checks["unshackle"] = {"ok": True}
    except UnshackleError as e:
        checks["unshackle"] = {"ok": False, "error": no_credentials(e)}
    return with_session(request, web.json_response({"logged_in": True, "series": len(data.get("series") or {}), **checks}), auth)


async def login(request):
    password = str((await json_object(request)).get("password") or "")
    if not await password_try(request, password):
        raise web.HTTPUnauthorized(text="Wrong password")
    if revoked_sessions() is None:  # the list of revoked sessions is lost: a new secret ends every old session, then an empty list
        await asyncio.to_thread(restart_sessions)
    return with_session(request, web.json_response({"logged_in": True}), read_config()["auth"])


def restart_sessions() -> None:
    with CONFIG_LOCK:
        config = read_config()
        config["auth"] = {**config["auth"], "secret": secrets.token_hex(32)}
        write_config(config)
    with LOGGED_OUT_LOCK:
        write_atomic(LOGGED_OUT_FILE, "{}", PRIVATE)
        _invalidate_json_cache(LOGGED_OUT_FILE)


async def logout(request):
    if logged_in(request, read_config()["auth"]):
        try:
            await asyncio.to_thread(forget_session, request.cookies[SESSION_COOKIE])
        except OSError:
            pass  # the list can't be written now: the cookie still goes from this browser
    response = web.json_response({"logged_in": False})
    response.del_cookie(SESSION_COOKIE, path="/")
    return response


def sonarr_status(url: str, key: str) -> str:
    r = requests.get(f"{url.rstrip('/')}/{sonarr_sync.SONARR_API}/system/status", headers={"X-Api-Key": key}, timeout=10)
    if r.status_code == 401:
        raise ValueError("Sonarr refused the API key")
    if r.status_code == 404:
        raise ValueError("Sonarr has no /api/v5 at this address: check its URL base, or update it to Sonarr 5")
    r.raise_for_status()
    return r.json().get("version", "?")


def stored_key_for(url: str, what: str = "sonarr") -> str:
    """The saved (or environment) key of Sonarr or unshackle serve, but only for the address it
    belongs to: a key is never sent to a URL someone typed, or the first request to a test
    could carry it off to any server."""
    settings = sonarr_sync.load_settings()
    saved = str(settings[f"{what}_url"]).strip().rstrip("/")
    if saved and url.strip().rstrip("/") == saved:
        return settings[f"{what}_api_key"]
    others = settings["backends"] if what == "unshackle" else settings.get("sonarrs") or []
    other = next((b for b in others if b["url"] == url.strip().rstrip("/")), {})
    return other.get("api_key") or ""


def trusted(request, body: dict) -> bool:
    """Signed in, as password_required accepts it, or holding the setup code. The proxy counts only once a
    password exists: the setup comes first, whatever the proxy says."""
    auth = read_config()["auth"]
    return logged_in(request, auth) or bool(auth.get("password") and proxy_user(request)) or setup_code_ok(body)


async def test_sonarr(request):
    body = await json_object(request)
    if not trusted(request, body):  # before the setup, no stranger makes this server fetch URLs
        raise web.HTTPForbidden(text="Enter the setup code first")
    url = str(body.get("sonarr_url") or "").strip()
    if not URL.fullmatch(url.rstrip("/")):
        raise web.HTTPBadRequest(text="The address must start with http:// or https://")
    key = str(body.get("sonarr_api_key") or "").strip() or stored_key_for(url)
    if not key:
        raise web.HTTPBadRequest(text="Enter the API key to test this Sonarr")
    try:
        version = await asyncio.to_thread(sonarr_status, url, key)
    except (requests.RequestException, ValueError) as e:
        raise web.HTTPBadGateway(text=f"Can't reach Sonarr. Check its address and API key, and that Sonarr is running, then try again. ({no_credentials(e)})")
    return web.json_response({"version": version})


def service_count(services: list[dict]) -> int:
    """The services a series can use: Unshackle's EXAMPLE left out, as the setup's test and Settings both count them."""
    return sum(s["tag"] != "EXAMPLE" for s in services)


def check_unshackle(settings: dict) -> int:
    """Reach Unshackle with these settings (starting a local serve if need be): its service
    count, its EXAMPLE left out. A connection of its own, so downloads and syncs on the saved one never meet the test."""
    from unshacklarr.backend import Unshackle
    probe = Unshackle(sonarr_sync.DATA)
    probe.configure({**sonarr_sync.SETTINGS, **settings})
    try:
        return service_count(probe.services())
    finally:
        probe.stop()  # a local serve started for the test only


async def test_unshackle(request):
    body = await json_object(request)
    if not trusted(request, body):  # a local test starts a program: never for a stranger before the setup
        raise web.HTTPForbidden(text="Enter the setup code first")
    settings = {k: str(body.get(k) or "").strip() for k in ("unshackle_mode", "unshackle_command", "unshackle_url", "unshackle_api_key")}
    if settings["unshackle_mode"] == "remote":
        if not URL.fullmatch(settings["unshackle_url"]):
            raise web.HTTPBadRequest(text="Enter the address of unshackle serve, like http://unshackle:8786")
        if not settings["unshackle_api_key"]:
            settings["unshackle_api_key"] = stored_key_for(settings["unshackle_url"], "unshackle")
    try:
        count = await asyncio.to_thread(check_unshackle, settings)
    except UnshackleError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    if not count:
        raise web.HTTPBadGateway(text="Unshackle answers, but has no services: add yours to its services folder")
    return web.json_response({"services": count})


# First-run setup needs this code, so whoever finds the page before its owner cannot claim
# it. From SETUP_TOKEN, else made at start and printed to the container's log.
SETUP_CODE = os.environ.get("SETUP_TOKEN") or secrets.token_urlsafe(9)


def announce_setup_code() -> None:
    if not read_config()["auth"].get("password") and not os.environ.get("SETUP_TOKEN"):
        print(f"DownStream is not set up yet. Setup code: {SETUP_CODE}", flush=True)


async def setup(request):
    """First run: the password, Unshackle and Sonarr, in one go."""
    config = read_config()
    if config["auth"].get("password"):
        raise web.HTTPForbidden(text=ALREADY_SET_UP)
    body = await json_object(request)
    if not setup_code_ok(body):
        raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
    password = str(body.get("password") or "")
    if len(password) < 8:
        raise web.HTTPBadRequest(text="Password must be at least 8 characters")
    typed = {k: str(body.get(k) or "").strip() for k in ("sonarr_api_key", "unshackle_api_key")}
    settings = check_settings({**sonarr_sync.load_settings(config), **body, **typed}, {})
    settings["sonarr_api_key"] = typed["sonarr_api_key"] or stored_key_for(settings["sonarr_url"])
    settings["unshackle_api_key"] = typed["unshackle_api_key"] or stored_key_for(settings["unshackle_url"], "unshackle")
    if not settings["sonarr_api_key"]:
        raise web.HTTPBadRequest(text="Enter Sonarr's API key")
    try:
        await asyncio.to_thread(check_unshackle, settings)
    except UnshackleError as e:
        raise web.HTTPBadRequest(text=f"Could not reach Unshackle with these settings: {no_credentials(e)}")
    try:
        await asyncio.to_thread(sonarr_status, settings["sonarr_url"], settings["sonarr_api_key"])
    except (requests.RequestException, ValueError) as e:
        raise web.HTTPBadRequest(text=f"Could not reach Sonarr with these settings: {no_credentials(e)}")
    if not settings["sonarr_downloads"]:
        raise web.HTTPBadRequest(text="Enter the downloads folder as Sonarr sees it")
    config["settings"] = settings
    config["auth"] = {"password": hash_password(password), "secret": secrets.token_hex(32), "changed": datetime.now(timezone.utc).isoformat()}
    write_config(config)
    news_installed()  # a new install: nothing is "new" to it
    return with_session(request, web.json_response({"logged_in": True}), config["auth"])


async def set_language(request):
    """The page's language, chosen in a browser, for the notifications too."""
    lang = str((await json_object(request)).get("language") or "")
    if lang not in i18n.languages():
        raise web.HTTPBadRequest(text=f"No translation for {lang!r}")
    with CONFIG_LOCK:
        config = read_config()
        config.setdefault("settings", {})["language"] = lang
        write_config(config)
    return web.json_response({"ok": True})


async def change_password(request):
    body = await json_object(request)
    try:
        await reauth(request, str(body.get("current") or ""))  # login's limit on tries
    except web.HTTPForbidden:
        raise web.HTTPForbidden(text="Wrong password") from None  # not 401: the page reads that as a lost session
    new = str(body.get("new") or "")
    if len(new) < 8:
        raise web.HTTPBadRequest(text="Password must be at least 8 characters")
    hashed = hash_password(new)  # scrypt before the lock: the sync's writes do not wait for it
    with CONFIG_LOCK:  # a sync's write in between would bring the old password back
        config = read_config()
        # A new secret too: every other open session is logged out. The API key stays.
        config["auth"].update(password=hashed, secret=secrets.token_hex(32), changed=datetime.now(timezone.utc).isoformat())
        write_config(config)
    await asyncio.to_thread(sonarr_sync.PUSH.unsubscribe_all)  # a device added by someone else stops listening too
    return with_session(request, web.json_response({"ok": True}), config["auth"])


async def logout_others(request):
    """A new session secret, the password kept: every device but this one logs in again."""
    with CONFIG_LOCK:
        config = read_config()
        config["auth"] = {**config["auth"], "secret": secrets.token_hex(32)}
        write_config(config)
    await asyncio.to_thread(sonarr_sync.PUSH.unsubscribe_all)  # their push notifications too: turn them on again on yours
    return with_session(request, web.json_response({"ok": True}), config["auth"])


COMPRESSED = re.compile(r"text/|application/(json|javascript|manifest\+json)|image/svg")


@web.middleware
async def compress(request, handler):
    """Text answers gzipped (or deflated) when the browser takes it: the page's files and the JSON shrink 4 to 20
    times. Streams (the live feed, the terminal) are left as they are."""
    response = await handler(request)
    if (isinstance(response, (web.Response, web.FileResponse)) and not response.prepared
            and COMPRESSED.match(response.content_type or "") and "Content-Encoding" not in response.headers):
        response.enable_compression()
    return response


@web.middleware
async def same_origin_only(request, handler):
    # A custom header cannot be sent cross-site without a CORS preflight, which this
    # server never grants: other pages open in the browser cannot change anything. X-Api-Key is one too.
    if request.method not in ("GET", "HEAD") and request.headers.get("X-Unshackle") != "1" and API_KEY_HEADER not in request.headers:
        raise web.HTTPForbidden(text="Missing X-Unshackle header")
    return await handler(request)


async def stop_unshackle(app):
    yield
    await asyncio.to_thread(UNSHACKLE.stop)  # a local serve goes with us


SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",  # never inside another site's frame: no clickjacking
    "Content-Security-Policy": "frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


async def security_headers(request, response):
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)


def _batch_has_worker_or_reservation(batch: str, *, allow_reserved: str | None = None) -> bool:
    with sonarr_sync.capacity_lock:
        if batch in sonarr_sync.running_jobs or batch in audio_passes:
            return True
        return batch in sonarr_sync.reserved_starts and batch != allow_reserved


def _durable_record_groups(record: jobs.DownstreamJob, watched: dict | None,
                           answered_audio: set[int]) -> tuple[list[tuple[dict, list[int]]], dict | None]:
    effective = record.request.runtime_options()
    per_item = effective.pop("item_options", {})
    groups: list[tuple[dict, list[int]]] = []
    for child in record.children:
        if child.state not in jobs.ACTIVE_CHILD_STATES or (episode_id := child.request.sonarr_episode_id) is None:
            continue
        override = per_item.get(child.request.id) if isinstance(per_item, dict) else None
        group = {"sonarr": record.request.sonarr, **(override if isinstance(override, dict) else effective)}
        if effective.get("kind") == "audio_add":
            if group.get("asked") is True:
                continue
            if watched is None:
                with sonarr_sync.upgrades_lock:
                    loaded = read_json(sonarr_sync.UPGRADES_FILE, {})
                    watched = loaded if isinstance(loaded, dict) else {}
            if audio_confirmation_pending(watched, episode_id):
                if group.get("kind") == "audio_add" and group.get("anyway") is not True:
                    continue
                if group.get("kind") == "upgrade" or group.get("anyway") is True:
                    answered_audio.add(episode_id)
        if groups and groups[-1][0] == group:
            groups[-1][1].append(episode_id)
        else:
            groups.append((group, [episode_id]))
    return groups, watched


def launch_durable_records(records: Sequence[jobs.DownstreamJob], *, mark_paused: bool = True,
                           reserved_batch: str | None = None) -> int:
    count = 0
    grouped_jobs = []
    watched = None
    answered_audio: set[int] = set()
    pending_reservation = reserved_batch
    try:
        for record in records:
            if record.state not in jobs.ACTIVE_JOB_STATES:
                continue
            if mark_paused and (record.state == "paused" or sonarr_sync.pause_all_active):
                sonarr_sync.paused_jobs.add(record.id)
            if _batch_has_worker_or_reservation(record.id, allow_reserved=reserved_batch):
                continue
            if record.request.direct:
                start_admitted_direct_download(jobs.Added(record.id))
                count += sum(c.state in jobs.ACTIVE_CHILD_STATES for c in record.children)
                continue
            effective = record.request.runtime_options()
            if isinstance(override := effective.get("options"), dict):
                sonarr_sync.job_options[record.id] = override
            groups, watched = _durable_record_groups(record, watched, answered_audio)
            if groups:
                first_kind = groups[0][0].get("kind")
                if first_kind != "audio_add":
                    sonarr_sync.number_job(record.id, first_kind == "retry")
                grouped_jobs.append((record.id, groups))
        if answered_audio:
            with sonarr_sync.upgrades_lock:
                watched = read_json(sonarr_sync.UPGRADES_FILE, {})
                for episode_id in answered_audio:
                    (watched.get(str(episode_id)) or {}).pop("asked", None)
                write_atomic(sonarr_sync.UPGRADES_FILE, json.dumps(watched))
            for episode_id in answered_audio:
                sonarr_sync.close_question(f"audio:{episode_id}")
        for batch, groups in grouped_jobs:
            holds_reservation = batch == pending_reservation
            if holds_reservation:
                pending_reservation = None
            previous = None
            try:
                if _batch_has_worker_or_reservation(batch, allow_reserved=batch if holds_reservation else None):
                    continue
                audio_groups = [(group, ids) for group, ids in groups if group.get("kind") == "audio_add"]
                if audio_groups:
                    with sonarr_sync.jobs_lock:
                        if _batch_has_worker_or_reservation(batch, allow_reserved=batch if holds_reservation else None):
                            continue
                        for group, ids in audio_groups:
                            previous = start_audio_pass(ids, group["audio"], batch=batch, anyway=group.get("anyway") is True)
                            holds_reservation = False
                            count += len(ids)
                        whole_group = {"sonarr": None, "kind": "upgrade", "replace": True}
                        remaining_groups = []
                        for group, ids in groups:
                            language = group.get("audio") or ""
                            if group == whole_group or group == {**whole_group, "audio": language}:
                                audio_passes[batch].whole.update(dict.fromkeys(ids, language))
                                count += len(ids)
                            else:
                                remaining_groups.append((group, ids))
                        groups = remaining_groups
                for group, ids in groups:
                    if group.get("kind") == "audio_add":
                        continue
                    if previous is None and not holds_reservation:
                        with sonarr_sync.jobs_lock, sonarr_sync.capacity_lock:
                            if (batch in sonarr_sync.running_jobs or batch in audio_passes
                                    or batch in sonarr_sync.reserved_starts):
                                break
                            sonarr_sync.reserved_starts.add(batch)
                            holds_reservation = True
                    extra_kw = {"extra": extra} if isinstance(extra := group.get("extra"), dict) else {}
                    if previous is not None:
                        started = run_sync(ids, replace=group.get("replace") is True, kind=group.get("kind") or "manual",
                                           numbering=group.get("numbering"), batch=batch, sonarr=group.get("sonarr") or "",
                                           proxy=group.get("proxy") or "", video=group.get("video"), audio=group.get("audio") or "",
                                           after=previous, **extra_kw)
                    else:
                        started = run_sync(ids, replace=group.get("replace") is True, kind=group.get("kind") or "manual",
                                           numbering=group.get("numbering"), batch=batch, sonarr=group.get("sonarr") or "",
                                           proxy=group.get("proxy") or "", video=group.get("video"), audio=group.get("audio") or "",
                                           **extra_kw)
                    if holds_reservation and run_sync is _durable_run_sync and isinstance(started, threading.Thread):
                        holds_reservation = False
                    previous = started if isinstance(started, threading.Thread) else None
                    count += len(ids)
            finally:
                if holds_reservation:
                    sonarr_sync.release_reserved_start(batch)
    finally:
        if pending_reservation:
            sonarr_sync.release_reserved_start(pending_reservation)
    return count


def resume_queue() -> int:
    store = sonarr_sync.job_store()
    backends: dict[str, str] | None = None

    def probe(_job: jobs.DownstreamJob, child: jobs.JobChild) -> jobs.AttemptObservation:
        nonlocal backends
        if backends is None:
            backends = {}
            for card in cards_on_disk():
                entry = card.get("unconfirmed_job") or card
                if entry.get("job_id"):
                    backends.setdefault(entry["job_id"], entry.get("backend") or "")
        return sonarr_sync.probe_attempt(child, backends.get(child.attempt_job_id or ""))

    try:
        records = sonarr_sync.ensure_durable_store_migrated(store)
        if any(child.attempt_job_id or child.submission or child.state in ("queued", "downloading", "interrupted")
               for record in records if record.state in jobs.ACTIVE_JOB_STATES for child in record.children):
            records = store.reconcile_startup(probe)
        sonarr_sync.pause_all_active, held = store.pause_state()
        sonarr_sync.paused_jobs.update(held)
    except (jobs.LegacyQueueConversionError, jobs.JobStoreError) as error:
        print(f"Could not restore the download queue: {no_credentials(error)}", flush=True)
        return 0

    return launch_durable_records(records, mark_paused=True)


async def restore_queue(_app):
    await asyncio.to_thread(resume_queue)


async def watch_queue():
    last = None
    while True:
        try:
            last = await asyncio.to_thread(sonarr_sync.save_queue, last)
        except (OSError, jobs.LegacyQueueConversionError) as e:
            print(f"Could not keep the queue: {no_credentials(e)}", flush=True)
        await asyncio.sleep(5)


def background(loop):
    """A loop that runs for as long as the server does, as aiohttp's cleanup context."""
    async def context(app):
        task = asyncio.create_task(loop())
        yield
        task.cancel()
    return context


async def configure_executor(_app):
    """Give asyncio.to_thread enough workers that slow upstream lookups cannot starve fast routes."""
    loop = asyncio.get_running_loop()
    prev = getattr(loop, "_default_executor", None)
    executor = ThreadPoolExecutor(max_workers=max(16, (os.cpu_count() or 2) * 4), thread_name_prefix="unshacklarr-io")
    loop.set_default_executor(executor)
    try:
        yield
    finally:
        loop._default_executor = prev
        executor.shutdown(wait=False)


app = web.Application(middlewares=[compress, same_origin_only, password_required])
app.on_response_prepare.append(security_headers)
app.cleanup_ctx.append(configure_executor)
app.cleanup_ctx.append(flush_networks_on_cleanup)
app.cleanup_ctx.append(background(watch_releases))
app.cleanup_ctx.append(background(run_automatic_syncs))
app.cleanup_ctx.append(stop_unshackle)
app.cleanup_ctx.append(background(watch_health))
app.cleanup_ctx.append(background(watch_alerts))
app.cleanup_ctx.append(background(watch_remote_logins))
app.cleanup_ctx.append(background(watch_prechecks))
app.cleanup_ctx.append(background(watch_upgrades))
app.cleanup_ctx.append(background(watch_upgrade_checks))
app.cleanup_ctx.append(background(watch_service_lists))
app.cleanup_ctx.append(background(watch_service_checks))
app.cleanup_ctx.append(background(watch_updates))
app.cleanup_ctx.append(background(watch_backups))
app.on_startup.append(restore_queue)
app.cleanup_ctx.append(background(watch_queue))
app.add_routes([
    web.get("/", index),
    *[web.get(path, static_file) for path in STATIC],
    *[web.get(path, page_file) for path in PAGE_FILES],
    web.get("/api/state", state),
    web.get("/api/services/{tag}", service_options),
    web.get(r"/api/suggest/{tmdb_id:\d+}", suggest),
    web.put("/api/config", save_config),
    web.post("/api/hidden", hide_series),
    web.post("/api/notifications/test", test_notification),
    web.get("/api/notifications/sent", sent_notifications),
    web.post("/api/sync", start_sync),
    web.get(r"/api/series/{series_id:\d+}/episodes", episodes),
    web.get(r"/api/series/{series_id:\d+}", series_fresh),
    web.post("/api/download", download),
    web.get("/api/missing", missing),
    web.get("/api/upgrades", upgrades),
    web.get("/api/languages", languages),
    web.post(r"/api/series/{tvdb:\d{1,9}}/language", series_language),
    web.post(r"/api/languages/{action:check|stop}", languages_action),
    web.post("/api/languages/wait", languages_wait),
    web.get("/api/library/browse", library_browse),
    web.get("/api/library/check", library_test),
    web.get("/api/upgrades/groups", upgrade_groups),
    web.post(r"/api/upgrades/{action:check|stop}", upgrades_action),
    web.post("/api/probe", probe),
    web.get(r"/api/probe/{tvdb:\d+}", service_list),
    web.get("/api/push/key", push_key),
    web.post("/api/push/subscribe", push_subscribe),
    web.post("/api/push/unsubscribe", push_unsubscribe),
    web.post("/api/push/test", push_test),
    web.get("/api/leftovers", list_leftovers),
    web.post(r"/api/leftovers/{action:import|delete}", leftover_action),
    web.get(r"/api/series/{tvdb:\d+}/release", release_seen),
    web.get("/api/log", sync_log),
    web.get("/api/terminal", terminal),
    web.get("/api/runs", runs),
    web.get("/api/health", health_of_series),
    web.get("/api/busy", busy),
    web.get("/api/runs/live", runs_live),
    web.get("/api/stats", stats),
    web.get("/api/networks", networks),
    web.get("/api/schedule", schedule),
    web.get("/api/calendar", calendar),
    web.get("/health", health_check),
    web.get("/api/session", session),
    web.post("/api/login", login),
    web.post("/api/logout", logout),
    web.post("/api/setup", setup),
    web.post("/api/setup/found", setup_found),
    web.post("/api/sonarr/test", test_sonarr),
    web.post("/api/unshackle/test", test_unshackle),
    web.get("/api/status", status),
    web.get("/api/service-checks", service_checks),
    web.post("/api/service-checks", start_service_check),
    web.post("/api/unshackle/restart", restart_unshackle),
    web.get("/api/unshackle/log", unshackle_log),
    web.post(r"/api/unshackle/maintenance/{action}", unshackle_maintenance),
    web.post(r"/api/unshackle/cache/{tag}/clear", clear_cache_of),
    web.post("/api/unshackle/allow-proxies", allow_proxies),
    web.post(r"/api/unshackle/authentication/{service:[A-Za-z0-9_-]+}", start_authentication_setup),
    web.post(r"/api/unshackle/authentication/{service:[A-Za-z0-9_-]+}/input", answer_authentication_setup),
    web.delete(r"/api/unshackle/authentication/{service:[A-Za-z0-9_-]+}", cancel_authentication_setup),
    web.post(r"/api/unshackle/jobs/{job_id}/cancel", cancel_job),
    web.get("/api/cookies", list_cookies),
    web.get("/api/profiles/{service}", service_profiles),
    web.post("/api/series/search", series_search),
    web.post("/api/backup", backup),
    web.post("/api/restore", restore),
    web.post("/api/backups/download", backup_download),
    web.post("/api/backup/offsite", backup_offsite),
    web.post("/api/setup/backups", setup_backups),
    web.post("/api/setup/restore", setup_restore),
    web.post("/api/news/seen", news_seen),
    web.get("/api/changelog", release_notes),
    web.post("/api/cookies", save_cookies),
    web.post("/api/cookies/delete", delete_cookies),
    web.post(r"/api/unshackle/config-file/{action:open|version|save}", unshackle_yaml),
    web.get("/api/cdm", list_cdm),
    web.get("/api/cdm/routes", list_cdm_routes),
    web.post(r"/api/cdm/{action:add|delete|choose|route|remote-save|remote-delete}", cdm_action),
    web.post("/api/cdm/test", cdm_test),
    web.post("/api/cdm/reprovision", cdm_reprovision),
    web.get("/api/inbox", inbox),
    web.post(r"/api/inbox/{action:read|clear}", inbox_action),
    web.post(r"/api/runs/{run_id}/stop", stop_run),
    web.post("/api/jobs/pause-all", pause_all_jobs),
    web.post("/api/jobs/resume-all", pause_all_jobs),
    web.post(r"/api/jobs/{batch}/stop", stop_job),
    web.delete(r"/api/jobs/{batch}", delete_job),
    web.post(r"/api/jobs/{batch}/{action:pause|resume}", pause_job),
    web.get(r"/api/jobs/{batch}/options", job_options),
    web.post(r"/api/jobs/{batch}/options", job_options),
    web.post(r"/api/queue/{episode_id:\d+}/remove", unqueue),
    web.post(r"/api/queue/{episode_id:\d+}/add", requeue),
    web.delete(r"/api/runs/{run_id}", delete_run),
    web.get(r"/api/runs/{run_id}/diagnostic", run_diagnostic),
    web.post(r"/api/runs/{run_id}/input", answer_run),
    web.post(r"/api/remote-logins/{login:[\w-]+}/input", answer_remote_login),
    web.post(r"/api/audio-upgrade/{episode_id:\d{1,9}}", confirm_audio),
    web.post("/api/runs/clear", clear_runs),
    web.post("/api/password", change_password),
    web.post("/api/logout-others", logout_others),
    web.post("/api/language", set_language),
    web.post(r"/api/api-key/{action:new|delete}", api_key_action),
    web.get("/api/v1/status", v1_status),
    web.post("/api/v1/sync", start_sync),
    web.get("/api/v1/downloads", v1_downloads),
    web.post("/api/v1/downloads", v1_start_download),
    web.post("/api/v1/downloads/{run_id}/stop", v1_stop),
    web.post("/api/v1/downloads/{run_id}/answer", answer_run),
    web.get("/api/v1/notifications", v1_notifications),
])

def reset_password(password: str) -> None:
    """A new password, from the command line: the lost one cannot be read back, only replaced.
    Every open session is logged out; settings and series stay as they are."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    hashed = hash_password(password)
    with CONFIG_LOCK:  # as the server's own writes: only within this process
        config = read_config()
        config["auth"].update(password=hashed, secret=secrets.token_hex(32), changed=datetime.now(timezone.utc).isoformat())
        write_config(config)
    sonarr_sync.PUSH.unsubscribe_all()


def main() -> None:
    if sys.argv[1:] == ["reset-password"]:  # downstream reset-password (docker exec -it downstream …)
        import getpass
        new = getpass.getpass("New password: ")
        if new != getpass.getpass("Again: "):
            sys.exit("The two passwords differ; nothing changed.")
        try:
            reset_password(new)
        except ValueError as e:
            sys.exit(f"{e}; nothing changed.")
        print("Password changed. Sign in again on every device.")
        return
    cleaned = sonarr_sync.clean_approval_history()
    if any(cleaned.values()):
        counts = ", ".join(f"{name}={count}" for name, count in cleaned.items())
        print(f"Removed retained device-approval data: {counts}", flush=True)
    if partial := sonarr_sync.remove_partial_merges():
        print(f"Removed {partial} audio merge(s) cut short by the last stop", flush=True)
    announce_setup_code()
    print(f"DownStream keeps its settings in {sonarr_sync.DATA}", flush=True)
    web.run_app(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8788")), print=None)


if __name__ == "__main__":
    main()
