#!/usr/bin/env python3
"""
Ищет в открытых списках (iptv-org, Free-TV) адреса телеканалов страны вне
cinerama.uz и проверяет, что по ним идёт видео, а не заставка
(просьба пользователя 2026-12-02). Каталог не меняет: только отчёт.

    python tools/find_sources.py --country UZ --playlist uzbekistan
"""

import argparse
import json
import os

from probe_ads import download, is_cinerama, probe_all

IPTV = "https://iptv-org.github.io/api/%s.json"
FREE_TV = "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_%s.m3u8"


def stream(name, url, source, agent=None, referrer=None):
    return {"itemId": name.lower(), "name": name, "url": url, "group": source,
            "userAgent": agent, "referrer": referrer}


def from_iptv(country):
    names = {c["id"]: c["name"] for c in json.loads(download(IPTV % "channels")) if c["country"] == country}
    found = [stream(names[s["channel"]], s["url"], "iptv-org", s.get("user_agent"), s.get("referrer"))
             for s in json.loads(download(IPTV % "streams")) if s.get("channel") in names]
    return len(names), found


def from_free_tv(playlist):
    found, name = [], None
    for line in download(FREE_TV % playlist).decode("utf-8", "replace").splitlines():
        if line.startswith("#EXTINF"):
            name = line.rsplit(",", 1)[-1].strip()
        elif line.startswith("http") and name:
            found.append(stream(name, line.strip(), "Free-TV"))
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--country", default="UZ")
    parser.add_argument("--playlist", default="uzbekistan")
    args = parser.parse_args()

    lines = ["# Другие источники: %s" % args.country, ""]
    candidates = []
    try:
        total, found = from_iptv(args.country)
        candidates += found
        lines.append("iptv-org: каналов страны %d, адресов %d, из них cinerama.uz %d." % (
            total, len(found), sum(is_cinerama(s["url"]) for s in found)))
    except Exception as error:
        lines.append("iptv-org не прочитан: %s" % error)
    try:
        found = from_free_tv(args.playlist)
        candidates += found
        lines.append("Free-TV: адресов %d, из них cinerama.uz %d." % (
            len(found), sum(is_cinerama(s["url"]) for s in found)))
    except Exception as error:
        lines.append("Free-TV не прочитан: %s" % error)

    others = list({s["url"]: s for s in candidates if not is_cinerama(s["url"])}.values())
    lines += ["Проверено адресов вне cinerama.uz: %d." % len(others), ""]
    results = probe_all(others, 12, 60) if others else []
    for r in sorted(results, key=lambda r: r["name"]):
        state = ", ".join(r["flags"]) or "ВИДЕО ИДЁТ"
        lines.append("- %s | %s | %s | %s %s" % (r["name"], r["group"], state, r["url"], r["error"]))

    text = "\n".join(lines) + "\n"
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
