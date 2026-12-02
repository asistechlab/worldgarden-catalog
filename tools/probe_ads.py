#!/usr/bin/env python3
"""
Проба: можно ли на GitHub увидеть рекламную заставку вместо ТВ-канала
(решение пользователя 2026-12-02). Только телеканалы, радио не трогаем.

Берёт опубликованный каталог, все потоки cinerama.uz и случайную выборку
остальных ТВ-потоков, через ffmpeg читает по три кадра и ищет:

  * blank   — чёрный или пустой экран;
  * static  — картинка не меняется;
  * shared  — одна и та же картинка на разных каналах (признак заставки);
  * known   — похоже на уже виденную заставку CINERAMA;
  * failed  — видео получить не удалось.

Кадры уменьшаются до 64x36 серых точек, живут только в памяти и никуда
не сохраняются. В отчёт попадают только названия, адреса и признаки.

    python tools/probe_ads.py --sample 200 --workers 20

Режим ежемесячной сборки: проверить собранную базу и поставить потоки с
заставкой последними (ничего не удаляется). Проверяются только каналы с
несколькими потоками — у остальных переставлять нечего.

    python tools/probe_ads.py --apply app/src/main/assets/databases/catalog.db
"""

import argparse
import collections
import concurrent.futures
import gzip
import json
import os
import random
import sqlite3
import subprocess
import tempfile
import urllib.parse
import urllib.request

MANIFEST = "https://asistechlab.github.io/worldgarden-catalog/manifest.json"

WIDTH, HEIGHT, FRAMES = 64, 36, 3
FRAME_BYTES = WIDTH * HEIGHT

# Отпечаток заставки CINERAMA, снятой с телефона пользователя 2026-12-02.
KNOWN_ADS = {"cinerama": 0x3371c1aecec6a0d4}

BLANK_DEVIATION = 6.0   # разброс яркости меньше — экран пустой
STATIC_DIFFERENCE = 1.5  # кадры различаются меньше — картинка стоит
SHARED_BITS = 4          # отпечатки отличаются не больше — «та же картинка»
SHARED_CHANNELS = 3      # на скольких разных каналах она должна повториться
KNOWN_BITS = 12


def dhash(frame):
    """64-битный отпечаток: где яркость растёт слева направо (сетка 9x8)."""
    cells = []
    for row in range(8):
        y0, y1 = row * HEIGHT // 8, (row + 1) * HEIGHT // 8
        for col in range(9):
            x0, x1 = col * WIDTH // 9, (col + 1) * WIDTH // 9
            total = sum(sum(frame[y * WIDTH + x0:y * WIDTH + x1]) for y in range(y0, y1))
            cells.append(total / ((y1 - y0) * (x1 - x0)))
    value = 0
    for row in range(8):
        for col in range(8):
            value = (value << 1) | (cells[row * 9 + col] < cells[row * 9 + col + 1])
    return value


def distance(a, b):
    return bin(a ^ b).count("1")


def deviation(frame):
    mean = sum(frame) / len(frame)
    return (sum((v - mean) ** 2 for v in frame) / len(frame)) ** 0.5


def difference(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def analyse(frames):
    """Признаки одного потока по его кадрам."""
    if not frames:
        return {"flags": ["failed"], "hashes": [], "known": None}

    visible = [f for f in frames if deviation(f) >= BLANK_DEVIATION]
    if not visible:
        return {"flags": ["blank"], "hashes": [], "known": None}

    flags = []
    if len(frames) > 1 and max(difference(a, b) for a, b in zip(frames, frames[1:])) < STATIC_DIFFERENCE:
        flags.append("static")

    hashes = [dhash(f) for f in visible]
    known = min(distance(h, ad) for h in hashes for ad in KNOWN_ADS.values())
    if known <= KNOWN_BITS:
        flags.append("known")

    return {"flags": flags, "hashes": hashes, "known": known}


def pieces(value):
    """Пять кусков отпечатка: при отличии не больше 4 бит хотя бы один совпадёт."""
    return [(n, (value >> (n * 13)) & 0x1FFF) for n in range(5)]


def mark_shared(results):
    """Помечает потоки, чья картинка повторяется на нескольких разных каналах."""
    index = collections.defaultdict(set)
    for i, result in enumerate(results):
        for h in result["hashes"]:
            for piece in pieces(h):
                index[piece].add((h, i))
    for i, result in enumerate(results):
        for h in result["hashes"]:
            others = {results[j]["itemId"]
                      for piece in pieces(h) for other, j in index[piece]
                      if distance(h, other) <= SHARED_BITS}
            if len(others) >= SHARED_CHANNELS:
                result["flags"].append("shared")
                result["sharedWith"] = len(others)
                break


def grab(stream, timeout):
    command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-rw_timeout", "15000000",
               "-user_agent", stream["userAgent"] or "Mozilla/5.0 (Linux; Android 15)"]
    if stream["referrer"]:
        command += ["-headers", "Referer: %s\r\n" % stream["referrer"]]
    command += ["-i", stream["url"], "-map", "0:v:0", "-t", "24",
                "-vf", "fps=1/8,scale=%d:%d,format=gray" % (WIDTH, HEIGHT),
                "-frames:v", str(FRAMES), "-f", "rawvideo", "-"]
    error = ""
    try:
        done = subprocess.run(command, capture_output=True, timeout=timeout)
        data = done.stdout
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        error = lines[-1][-160:] if lines else ""
    except subprocess.TimeoutExpired as expired:
        data = expired.stdout or b""
        error = "timeout"
    frames = [data[i:i + FRAME_BYTES] for i in range(0, len(data) - FRAME_BYTES + 1, FRAME_BYTES)]
    result = analyse(frames)
    result.update(itemId=stream["itemId"], name=stream["name"], url=stream["url"],
                  error=error if not frames else "")
    return result


def download(url):
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def is_cinerama(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == "cinerama.uz" or host.endswith(".cinerama.uz")


def load_streams(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "SELECT s.itemId, s.url, s.userAgent, s.referrer, c.name FROM streams s "
        "JOIN tv_channels c ON c.id = s.itemId WHERE s.kind = 'tv' ORDER BY s.id").fetchall()
    db.close()
    return [dict(r) for r in rows]


# С такими признаками поток уходит в конец списка своего канала. Просто
# неподвижная картинка (static) бывает и у настоящих каналов — не наказываем.
# Не открывшийся с GitHub (failed) тоже: у пользователя он может играть.
DEMOTE = {"known", "shared", "blank"}


def probe_all(streams, workers, timeout):
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(grab, s, timeout): s for s in streams}
        for future in concurrent.futures.as_completed(futures):
            source = futures[future]
            results.append(dict(future.result(), id=source.get("id"), group=source.get("group")))
            if len(results) % 250 == 0:
                print("  %d / %d" % (len(results), len(streams)), flush=True)
    mark_shared(results)
    return results


def reorder(db, flagged):
    """Переставляет потоки с id из flagged в конец; возвращает число каналов."""
    rows = db.execute("SELECT id, itemId FROM streams WHERE kind = 'tv' "
                      "ORDER BY itemId, position, id").fetchall()
    channels = collections.defaultdict(list)
    for stream_id, item in rows:
        channels[item].append(stream_id)
    changed = 0
    for ids in channels.values():
        wanted = sorted(ids, key=lambda i: i in flagged)  # сортировка устойчивая
        if wanted != ids:
            changed += 1
            db.executemany("UPDATE streams SET position = ? WHERE id = ?",
                           [(position, i) for position, i in enumerate(wanted)])
    db.commit()
    return changed


def apply(path, workers, timeout):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    streams = [dict(r) for r in db.execute(
        "SELECT s.id, s.itemId, s.url, s.userAgent, s.referrer, c.name FROM streams s "
        "JOIN tv_channels c ON c.id = s.itemId WHERE s.kind = 'tv' AND s.itemId IN "
        "(SELECT itemId FROM streams WHERE kind = 'tv' GROUP BY itemId HAVING COUNT(*) > 1)")]
    db.row_factory = None
    print("checking %d TV streams for ad screens" % len(streams), flush=True)
    results = probe_all(streams, workers, timeout)
    flagged = {r["id"] for r in results if DEMOTE & set(r["flags"])}
    changed = reorder(db, flagged)
    db.close()
    counts = collections.Counter(f for r in results for f in r["flags"])
    text = ("# Реклама в ТВ-потоках\n\nПроверено потоков: %d. Признаки: %s. "
            "Переставлен порядок у каналов: %d.\n" % (len(results), dict(counts), changed))
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)


def report(results):
    lines = ["# Проба: реклама в ТВ-потоках", ""]
    lines += ["| Группа | Всего | failed | blank | static | shared | known |",
              "|---|---|---|---|---|---|---|"]
    for group in ("cinerama", "sample"):
        part = [r for r in results if r["group"] == group]
        counts = collections.Counter(f for r in part for f in r["flags"])
        lines.append("| %s | %d | %d | %d | %d | %d | %d |" % (
            group, len(part), counts["failed"], counts["blank"], counts["static"],
            counts["shared"], counts["known"]))
    for group in ("cinerama", "sample"):
        lines += ["", "## Отмеченные: %s" % group, ""]
        for r in results:
            if r["group"] == group and set(r["flags"]) - {"failed"}:
                lines.append("- %s — %s (known=%s) %s" % (
                    r["name"], ", ".join(r["flags"]), r["known"], r["url"]))
    closest = collections.Counter(
        "%s" % ("none" if r["known"] is None else min(r["known"] // 4 * 4, 40))
        for r in results if r["group"] == "cinerama")
    lines += ["", "Расстояние до известной заставки у cinerama (бит): %s" % dict(closest)]
    errors = collections.Counter(
        r["error"].split(": ")[-1] for r in results if r["group"] == "cinerama" and r["error"])
    lines += ["", "Частые ошибки cinerama: %s" % errors.most_common(5)]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sample", type=int, default=200)
    parser.add_argument("--workers", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--apply", metavar="catalog.db")
    args = parser.parse_args()

    if args.apply:
        apply(args.apply, args.workers, args.timeout)
        return

    manifest = json.loads(download(MANIFEST))
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "catalog.db")
        with open(path, "wb") as f:
            f.write(gzip.decompress(download(urllib.parse.urljoin(MANIFEST, manifest["file"]))))
        streams = load_streams(path)

    cinerama = [dict(s, group="cinerama") for s in streams if is_cinerama(s["url"])]
    others = [s for s in streams if not is_cinerama(s["url"])]
    random.seed(manifest["version"])
    chosen = cinerama + [dict(s, group="sample") for s in random.sample(others, min(args.sample, len(others)))]
    print("catalog %s: probing %d cinerama + %d others" % (
        manifest["version"], len(cinerama), len(chosen) - len(cinerama)), flush=True)

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(grab, s, args.timeout): s["group"] for s in chosen}
        for future in concurrent.futures.as_completed(futures):
            results.append(dict(future.result(), group=futures[future]))
            if len(results) % 50 == 0:
                print("  %d / %d" % (len(results), len(chosen)), flush=True)

    mark_shared(results)
    results.sort(key=lambda r: (r["group"], r["name"]))
    text = report(results)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
