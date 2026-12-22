#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
アイカツ！アンコール 公式「取扱店舗」ページから、全国47都道府県の
店舗・住所・台数・各台のカード状態を取得する。

取得元（公式・一次情報のみ。推測や捏造はしない）:
  https://dcd.aikatsu.com/encore/shoplist/list.php?pref=01&p=1

使い方:
  python3 fetch_shops.py                  # 取得して data/shops.json を更新（ローカル）
  python3 fetch_shops.py --geocode        # 取得 + 座標取得（geocache.json を更新）
  python3 fetch_shops.py --sync           # 取得 → 本番 /api/sync へ送信（D1を更新）
  python3 fetch_shops.py --sync --dry-run # 送信内容だけ表示

環境変数:
  AIKATSU_SYNC_URL   例: https://aikatsu-shopguide.pages.dev
  AIKATSU_SYNC_TOKEN 同期APIの秘密トークン（--sync で必須）

出力:
  data/shops.json     店舗一覧（id / 都道府県 / 店舗名 / 住所 / 台数 / 各台の状態 / 座標）
  data/geocache.json  住所→座標のキャッシュ（国土地理院）
  data/changes.json   前回取得（data/shops.json の前版）との差分
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import secrets
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
JST = timezone(timedelta(hours=9))

LIST_URL = "https://dcd.aikatsu.com/encore/shoplist/list.php?pref={pref}&p={page}"
GSI_URL = "https://msearch.gsi.go.jp/address-search/AddressSearch?q={q}"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")

PREFECTURES = [
    "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
    "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県",
    "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県",
    "静岡県", "愛知県", "三重県", "滋賀県", "京都府", "大阪府", "兵庫県",
    "奈良県", "和歌山県", "鳥取県", "島根県", "岡山県", "広島県", "山口県",
    "徳島県", "香川県", "愛媛県", "高知県", "福岡県", "佐賀県", "長崎県",
    "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
]


# ---------------------------------------------------------------- utilities

def log(*a):
    print(*a, file=sys.stderr, flush=True)


def now_jst():
    return datetime.now(JST).replace(microsecond=0)


def fetch(url, tries=4, timeout=25):
    """GET with retry. Returns bytes, or raises."""
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept": "text/html,application/json,*/*",
            "Accept-Encoding": "gzip",
            "Accept-Language": "ja,en;q=0.8",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 + 3 * i)
                continue
            raise
        except Exception as e:  # noqa: BLE001 - network errors are retried
            last = e
            time.sleep(2 + 3 * i)
    raise last


def norm(text):
    """全角英数→半角など、表示ゆれをそろえる（元の文字列は保持しない用途で使う）。"""
    if text is None:
        return ""
    t = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", "", t)


def clean(text):
    """HTML 由来のテキストを整える（表示用。全角はそのまま）。"""
    if text is None:
        return ""
    t = re.sub(r"<[^>]+>", "", text)
    t = t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    return t.strip()


def shop_id(pref, name, address):
    key = "|".join([pref, norm(name), norm(address)])
    return "s" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------- parsing

STORE_RE = re.compile(
    r'<a href="javascript:void\(0\);"[^>]*class="storeCol js-modal_storeDetail"[^>]*'
    r'data-src="#(store_\d+)"[^>]*>(.*?)</a>', re.S)
NAME_RE = re.compile(r'<h3 class="storeColName">(.*?)</h[34]>', re.S)
ADDR_RE = re.compile(r'<p class="storeColAddress">(.*?)</p>', re.S)
NUM_RE = re.compile(r'<span class="storeColNum">\s*(\d+)\s*台設置', re.S)
MODAL_RE = re.compile(r'<div class="modal detail[^"]*" id="(store_\d+)">(.*?)(?=<div class="modal detail|</main>)', re.S)
ITEM_SPLIT = '<li class="runningItem">'
CARD_ROW_RE = re.compile(r'<div class="runningCardRow">(.*?)</div>\s*</li>', re.S)
STOPPED_RE = re.compile(r'<div class="runningCard stopped">(.*?)</div>', re.S)
CARDITEM_RE = re.compile(r'<li class="runningCardItem[^"]*">\s*(.*?)\s*</li>', re.S)
MACHINE_NO_RE = re.compile(r'<span class="num">\s*(\d+)\s*</span><span class="text">台目')


def parse_machine(block, index):
    """1台分の状態。cards / stopped / none のいずれか。"""
    no_m = MACHINE_NO_RE.search(block)
    no = int(no_m.group(1)) if no_m else index
    stopped = STOPPED_RE.search(block)
    if stopped:
        label = clean(stopped.group(1))
        if not label:
            label = "停止中"
        return {"i": no, "state": "stopped", "label": label}
    items = [clean(x) for x in CARDITEM_RE.findall(block)]
    items = [x for x in items if x]
    if items:
        return {"i": no, "state": "cards", "cards": items}
    return {"i": no, "state": "none", "label": "-:-"}


def badge(m):
    """カード欄のバッジ文字列（例: 1弾:1弾 / オフライン / -:-）。"""
    if m["state"] == "cards":
        return ":".join(norm(c) for c in m["cards"])
    return m.get("label") or "-:-"


def normalize_machine(m):
    """比較用に安定した形へ（台番号は 1..n に振り直す）。"""
    if m["state"] == "cards":
        return {"state": "cards", "cards": [norm(c) for c in m["cards"]]}
    return {"state": m["state"], "label": norm(m.get("label", ""))}


def parse_page(html, pref):
    stores = []
    blocks = STORE_RE.findall(html)
    details = dict(MODAL_RE.findall(html))
    for src, body in blocks:
        name = clean((NAME_RE.search(body) or [None, ""])[1] if NAME_RE.search(body) else "")
        addr = clean((ADDR_RE.search(body) or [None, ""])[1] if ADDR_RE.search(body) else "")
        num = NUM_RE.search(body)
        listed = int(num.group(1)) if num else None
        modal = details.get(src, "")
        machines = []
        # 各台は <li class="runningItem"> で始まり、中にカードの <li> が入れ子になる。
        # 単純な </li> では切れないので、次の runningItem までを1台分として扱う。
        for idx, item in enumerate(modal.split(ITEM_SPLIT)[1:], start=1):
            machines.append(parse_machine(item, idx))
        if not machines and listed:
            # 詳細が取れないときは台数だけ公式の表示を残す（状態は不明 = -:-）
            machines = [{"i": i, "state": "none", "label": "-:-"} for i in range(1, listed + 1)]
        if not name:
            continue
        sid = shop_id(pref, name, addr)
        sig = "|".join(f'{m["i"]}:{badge(m)}' for m in machines)
        stores.append({
            "id": sid,
            "pref": pref,
            "name": name,
            "address": addr,
            "machines": machines,
            "machineCount": len(machines),
            "listedCount": listed,
            "badges": [badge(m) for m in machines],
            "hasCards": any(m["state"] == "cards" for m in machines),
            "hasStopped": any(m["state"] == "stopped" for m in machines),
            "hasNone": any(m["state"] == "none" for m in machines),
            "stateKey": hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16],
        })
    return stores


def fetch_pref(pref_code, delay=0.35, max_pages=40):
    pref_name = PREFECTURES[int(pref_code) - 1]
    out, page, seen = [], 1, set()
    while page <= max_pages:
        url = LIST_URL.format(pref=pref_code, page=page)
        html = fetch(url).decode("utf-8", "replace")
        stores = parse_page(html, pref_name)
        new = 0
        for s in stores:
            if s["id"] in seen:
                continue
            seen.add(s["id"])
            out.append(s)
            new += 1
        if not stores or not new:
            break
        page += 1
        time.sleep(delay)
    return out


# ---------------------------------------------------------------- geocoding

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def gsi_search(q, delay=0.25):
    url = GSI_URL.format(q=urllib.parse.quote(q))
    raw = fetch(url, tries=3, timeout=20).decode("utf-8", "replace")
    time.sleep(delay)
    try:
        rows = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    geom = rows[0].get("geometry", {}).get("coordinates")
    if not geom or len(geom) < 2:
        return None
    lng, lat = float(geom[0]), float(geom[1])
    if not (20 < lat < 46 and 122 < lng < 154):
        return None
    return {"lat": round(lat, 6), "lng": round(lng, 6), "q": q,
            "level": "address", "title": rows[0].get("properties", {}).get("title", "")}


def city_part(address):
    """住所から市区町村までを取り出す（座標フォールバック用）。"""
    a = norm(address)
    m = re.match(r'(.+?(?:都|道|府|県))(.+?[市郡])(.*)', a)
    if m:
        pref, city, rest = m.groups()
        m2 = re.match(r'(.+?区)', rest)
        if m2 and city.endswith("市"):
            return pref + city + m2.group(1)
        return pref + city
    m = re.match(r'(.+?[都道府県])', a)
    return m.group(1) if m else a


def fix_address(address):
    """公式ページで都道府県が二重になっている住所を1つに戻す。"""
    a = address.strip()
    m = re.match(r'^(.+?[都道府県])\1', a)
    if m:
        a = a[len(m.group(1)):]
    return a


def address_variants(address):
    """住所の照合用パターン（建物名を落とした形も試す）。"""
    a = fix_address(address)
    out = [a]
    head = re.split(r'[\s　]', a)[0]
    if head and head not in out:
        out.append(head)
    # 「...イオン○○2階」のように建物名が続く場合、末尾の階数を落とす
    trimmed = re.sub(r'[0-9０-９]+[FＦ階].*$', '', head)
    if trimmed and trimmed not in out:
        out.append(trimmed)
    return out


def geocode_store(store, cache, level="address", delay=0.25):
    if level == "address":
        keys = address_variants(store["address"])
    else:
        keys = [city_part(store["address"])]
    keys = [k for k in keys if k]
    if not keys:
        return None
    for k in keys:
        if k in cache and cache[k]:
            return cache[k]
    for k in keys:
        if k in cache:  # 失敗済み
            continue
        k2 = fix_address(k)
        if k2 != k:
            k = k2
        try:
            res = gsi_search(k, delay=delay)
        except Exception as e:  # noqa: BLE001
            log("geocode failed:", k, e)
            res = None
        cache[k] = res
        if res:
            if level == "city":
                res = dict(res, level="city")
                cache[k] = res
            return res
    return None


def pref_centroid(pref, cache, delay=0.2):
    key = "PREF:" + pref
    if key in cache:
        return cache[key]
    try:
        res = gsi_search(pref, delay=delay)
    except Exception:  # noqa: BLE001
        res = None
    if res:
        res = dict(res, level="pref")
    cache[key] = res
    return res


def attach_geo(stores, cache_path=None, delay=0.25, limit=None):
    cache_path = cache_path or os.path.join(DATA, "geocache.json")
    cache = load_json(cache_path, {})
    todo = [s for s in stores if not s.get("lat")]
    if limit:
        todo = todo[:limit]
    log(f"geocoding {len(todo)} stores (cache {len(cache)} keys)")
    done = 0
    for s in todo:
        res = geocode_store(s, cache, "address", delay=delay)
        if not res:
            res = geocode_store(s, cache, "city", delay=delay)
        if not res:
            res = pref_centroid(s["pref"], cache, delay=delay)
        if res:
            s["lat"], s["lng"] = res["lat"], res["lng"]
            s["geoLevel"] = res.get("level", "address")
        done += 1
        if done % 25 == 0:
            save_json(cache_path, cache)
            log(f"  {done}/{len(todo)}")
    save_json(cache_path, cache)
    for s in stores:
        s.setdefault("geoLevel", "none" if not s.get("lat") else s.get("geoLevel", "address"))
    return stores


# ---------------------------------------------------------------- change detection

def diff_stores(prev, cur, at):
    """前回取得との差（店舗の追加・削除・状態変化）。"""
    p = {s["id"]: s for s in prev}
    c = {s["id"]: s for s in cur}
    changes, added, removed = [], [], []
    for sid, s in c.items():
        if sid not in p:
            added.append({"id": sid, "name": s["name"], "pref": s["pref"]})
            continue
        old = p[sid]
        if old.get("stateKey") != s.get("stateKey") or old.get("machineCount") != s.get("machineCount"):
            changes.append({
                "id": sid, "name": s["name"], "pref": s["pref"],
                "before": old.get("badges", []), "after": s.get("badges", []),
                "at": at,
            })
    for sid, s in p.items():
        if sid not in c:
            removed.append({"id": sid, "name": s["name"], "pref": s["pref"]})
    return {"changedAt": at, "changes": changes, "added": added, "removed": removed}


# ---------------------------------------------------------------- main

def build_snapshot(geocode=True, delay=0.35, geo_delay=0.25):
    started = now_jst()
    all_stores = []
    summary = {}
    for i in range(1, 48):
        code = f"{i:02d}"
        stores = fetch_pref(code, delay=delay)
        summary[PREFECTURES[i - 1]] = len(stores)
        all_stores.extend(stores)
        log(f"{code} {PREFECTURES[i-1]}: {len(stores)}")
    if geocode:
        attach_geo(all_stores, delay=geo_delay)
    shops = sorted(all_stores, key=lambda s: (PREFECTURES.index(s["pref"]), s["name"]))
    snap = {
        "generatedAt": started.isoformat(),
        "source": "https://dcd.aikatsu.com/encore/shoplist/",
        "prefCounts": summary,
        "total": len(shops),
        "withCards": sum(1 for s in shops if s["hasCards"]),
        "shops": shops,
    }
    return snap


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--sync", action="store_true", help="本番 /api/sync へ送信してD1を更新")
    ap.add_argument("--dry-run", action="store_true", help="--sync の送信内容を表示するだけ")
    ap.add_argument("--no-geocode", action="store_true", help="座標取得をしない（既存値を使用）")
    ap.add_argument("--delay", type=float, default=0.35, help="公式サイトへのアクセス間隔（秒）")
    ap.add_argument("--limit-geo", type=int, default=0, help="座標取得を先頭N件だけ（テスト用）")
    ap.add_argument("--geocode-only", action="store_true", help="既存の shops.json に座標だけ足す")
    ap.add_argument("--from-file", action="store_true", help="取得せず data/shops.json をそのまま送る")
    ap.add_argument("--force", action="store_true", help="取得件数が大きく減っても続行する")
    args = ap.parse_args(argv)

    os.makedirs(DATA, exist_ok=True)
    shops_path = os.path.join(DATA, "shops.json")
    prev = load_json(shops_path, {"shops": []})

    if args.geocode_only:
        snap = load_json(shops_path, {"shops": []})
        attach_geo(snap["shops"], delay=args.delay, limit=args.limit_geo or None)
        save_json(shops_path, snap)
        log("geocoded", sum(1 for s in snap["shops"] if s.get("lat")), "/", len(snap["shops"]))
        return 0

    if args.from_file:
        snap = load_json(shops_path, {})
        if not snap.get("shops"):
            log("data/shops.json がありません"); return 2
        diff = {"changedAt": snap.get("generatedAt"), "changes": [], "added": [], "removed": []}
        log(f"from file: total={len(snap['shops'])} generatedAt={snap.get('generatedAt')}")
    else:
        snap = build_snapshot(geocode=not args.no_geocode, delay=args.delay)
    if args.no_geocode:
        old = {s["id"]: s for s in prev.get("shops", [])}
        for s in snap["shops"]:
            o = old.get(s["id"])
            if o and o.get("lat"):
                s["lat"], s["lng"] = o["lat"], o["lng"]
                s["geoLevel"] = o.get("geoLevel", "address")
            else:
                s["geoLevel"] = "none"

    prev_total = len(prev.get("shops", []))
    if not args.force and prev_total > 500 and len(snap["shops"]) < prev_total * 0.95:
        log(f"ABORT: 取得件数が大きく減っています（前回 {prev_total} → 今回 {len(snap['shops'])}）。"
            f"公式サイトの一時的な失敗の可能性があるため、データは更新していません。--force で続行できます。")
        return 3

    diff = diff_stores(prev.get("shops", []), snap["shops"], snap["generatedAt"])
    save_json(shops_path, snap)
    save_json(os.path.join(DATA, "changes.json"), diff)
    log(f"total={snap['total']} withCards={snap['withCards']} "
        f"changed={len(diff['changes'])} added={len(diff['added'])} removed={len(diff['removed'])}")

    if args.sync:
        url = os.environ.get("AIKATSU_SYNC_URL", "").rstrip("/")
        token = os.environ.get("AIKATSU_SYNC_TOKEN", "")
        if not url:
            log("AIKATSU_SYNC_URL が未設定です"); return 2
        shops = [{
            "id": s["id"], "pref": s["pref"], "name": s["name"], "address": s["address"],
            "machines": [normalize_machine(m) for m in s["machines"]],
            "lat": s.get("lat"), "lng": s.get("lng"), "geoLevel": s.get("geoLevel"),
        } for s in snap["shops"]]
        CHUNK = 100
        chunks = [shops[i:i + CHUNK] for i in range(0, len(shops), CHUNK)] or [[]]
        # 同期1回ごとに一意な runId（例: sync_20261222T043857Z_a1b2c3）。
        # サーバーは seen を run_seen:<runId> に分けて保存するので、同時に走った別の同期と混ざらない。
        run_id = "sync_%s_%s" % (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
            secrets.token_hex(3),
        )
        # サーバー側の急減・異常値ガード用に、今回の取得全体の店舗数・弾名あり数を毎チャンクに添える
        run_total = len(shops)
        run_with_cards = snap.get("withCards")
        if run_with_cards is None:
            run_with_cards = sum(1 for s in snap["shops"] if s.get("hasCards"))
        post_url = url + "/api/sync" + ("?force=1" if args.force else "")

        if args.dry_run:
            sizes = [len(json.dumps({
                "runId": run_id, "generatedAt": run_id, "source": snap["source"],
                "chunk": i, "chunks": len(chunks), "shops": g,
                "total": run_total, "withCards": run_with_cards, "force": bool(args.force)
            }, ensure_ascii=False).encode("utf-8")) for i, g in enumerate(chunks)]
            print(json.dumps({"url": post_url, "chunks": len(chunks),
                              "shops": len(shops), "bytesTotal": sum(sizes),
                              "maxChunkBytes": max(sizes)}, ensure_ascii=False))
            return 0
        if not token:
            log("AIKATSU_SYNC_TOKEN が未設定です"); return 2

        results = []
        for i, group in enumerate(chunks):
            payload = json.dumps({
                "runId": run_id, "generatedAt": snap["generatedAt"], "source": snap["source"],
                "chunk": i, "chunks": len(chunks), "shops": group,
                "total": run_total, "withCards": run_with_cards, "force": bool(args.force),
            }, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(post_url, data=payload, method="POST", headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
                "User-Agent": "aikatsu-shopguide-sync/1.0",
            })
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    results.append(json.loads(r.read().decode("utf-8", "replace")))
            except urllib.error.HTTPError as e:
                log(f"sync chunk {i} failed", e.code, e.read().decode("utf-8", "replace")[:2000])
                return 1
            log(f"  chunk {i + 1}/{len(chunks)}")

        final = results[-1] if results else {}
        recovered = final.get("recovered_shops") or []
        summary = {
            "ok": all(r.get("ok") for r in results),
            "runId": final.get("runId"),
            "skipped": final.get("skipped", False),
            "reason": final.get("reason"),
            "syncedAt": final.get("syncedAt"),
            "total": final.get("total"),
            "withCards": final.get("withCards"),
            "added": final.get("added"),
            "changed": final.get("changed"),
            "removed": final.get("removed"),
            "offline": final.get("offline"),
            "offline_shops": final.get("offline_shops"),
            "offline_guard": final.get("offline_guard"),
            "recovered": final.get("recovered", len(recovered)),
            "recovered_shops": recovered,
            # LINE通知の結果（定期実行の報告で使う。最終チャンクが通知を送る）
            "line_configured": final.get("line_configured"),
            "line_targets": final.get("line_targets"),
            "line_notified": final.get("line_notified"),
            "line_errors": final.get("line_errors"),
            # ブラウザプッシュ通知の結果（2026-12-18 追加。LINEの通数を使わない）
            "push_configured": final.get("push_configured"),
            "push_targets": final.get("push_targets"),
            "push_notified": final.get("push_notified"),
            "push_errors": final.get("push_errors"),
            "push_gone": final.get("push_gone"),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
