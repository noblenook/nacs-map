"""
한국환경공단 전기자동차 충전소 정보 API에서 NACS 충전기만 골라 nacs.json 으로 저장합니다.

사용법:
  1) data.go.kr 에서 "한국환경공단_전기자동차 충전소 정보" 활용신청 → 인증키(Decoding) 복사
  2) 이 폴더에 key.txt 로 저장 (또는 환경변수 DATA_GO_KR_KEY)
  3) python fetch_nacs.py

옵션:
  --codes 09,10   NACS 로 간주할 chgerType 코드 (기본 09,10)
  --types         전체 chgerType 분포만 출력하고 종료 (코드 확인용)
  --status        전체를 다시 받지 않고 nacs.json 의 충전 상태만 최근 변경분으로 갱신 (API 호출 2~3회)
"""
import argparse
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

API = "https://apis.data.go.kr/B552584/EvCharger/"
ROWS = 9999
HERE = os.path.dirname(os.path.abspath(__file__))


EXIT_UNREACHABLE = 75  # 서버 접속 불가(일시적). 워크플로가 새 러너에서 다시 실행합니다.


class Unreachable(Exception):
    """재시도해도 API 서버에 닿지 않음. 인증키·한도 오류와 구분합니다."""


def is_network_error(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (OSError, http.client.HTTPException))


def load_key():
    key = os.environ.get("DATA_GO_KR_KEY")
    path = os.path.join(HERE, "key.txt")
    if not key and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    if not key:
        sys.exit("인증키가 없습니다. key.txt 를 만들거나 DATA_GO_KR_KEY 를 설정하세요.")
    # Encoding 키를 넣어도 동작하도록 한 번 디코딩
    return urllib.parse.unquote(key)


def fetch_page(key, page, op="getChargerInfo", **extra):
    q = urllib.parse.urlencode(
        {"serviceKey": key, "pageNo": page, "numOfRows": ROWS, "dataType": "JSON", **extra}
    )
    timeout = 30 if op == "getChargerStatus" else 60
    for attempt in range(4):
        try:
            with urllib.request.urlopen(f"{API}{op}?{q}", timeout=timeout) as r:
                body = r.read().decode("utf-8")
            return parse(body)
        except Exception as e:  # 네트워크 오류 등은 재시도
            if attempt == 3:
                if is_network_error(e):
                    raise Unreachable(str(e)) from e
                raise
            print(f"  재시도 {attempt + 1}: {e}", flush=True)
            time.sleep(3 * (attempt + 1))


def parse(body):
    body = body.strip()
    if body.startswith("{"):
        d = json.loads(body)
        if d.get("resultCode") not in (None, "00"):
            raise RuntimeError(f"API 오류: {d.get('resultCode')} {d.get('resultMsg')}")
        items = (d.get("items") or {}).get("item") or []
        if isinstance(items, dict):
            items = [items]
        return int(d.get("totalCount") or 0), items
    root = ET.fromstring(body)
    code = root.findtext(".//resultCode") or root.findtext(".//returnReasonCode")
    if code not in (None, "00"):
        msg = root.findtext(".//resultMsg") or root.findtext(".//returnAuthMsg")
        raise RuntimeError(f"API 오류: {code} {msg}")
    total = int(root.findtext(".//totalCount") or 0)
    items = [{c.tag: (c.text or "").strip() for c in it} for it in root.iter("item")]
    return total, items


def now():
    # GitHub Actions(UTC)에서도 한국 시각으로 기록
    from datetime import timedelta, timezone
    return datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")


SC_URL = "https://supercharge.info/service/supercharge/allSites"


def fetch_superchargers():
    """supercharge.info(커뮤니티 데이터)에서 한국의 운영 중인 테슬라 슈퍼차저 목록."""
    req = urllib.request.Request(SC_URL, headers={"User-Agent": "nacs-map-personal"})
    with urllib.request.urlopen(req, timeout=120) as r:
        sites = json.load(r)
    out = []
    for s in sites:
        a = s.get("address") or {}
        g = s.get("gps") or {}
        if a.get("country") != "South Korea" or s.get("status") != "OPEN":
            continue
        out.append(
            {
                "id": "SC" + str(s.get("id")),
                "name": (s.get("name") or "").replace(", South Korea", ""),
                "addr": " ".join(x for x in (a.get("state"), a.get("city"), a.get("street")) if x),
                "lat": round(float(g["latitude"]), 6),
                "lng": round(float(g["longitude"]), 6),
                "stalls": s.get("stallCount") or 0,
                "kw": s.get("powerKilowatt") or 0,
                "otherEVs": bool(s.get("otherEVs")),
            }
        )
    print(f"슈퍼차저 {len(out)}곳")
    return out


SAME_SITE_KM = 0.5  # 두 목록의 좌표가 이 거리 안이면 같은 슈퍼차저로 봄


def merge_tesla(stations, superchargers):
    """공공데이터의 테슬라 충전소를 NACS 목록에서 빼서 슈퍼차저 목록에 합칩니다.

    공공데이터(한글 이름·주소)를 우선하고, supercharge.info 에만 있는 곳은 그대로 둡니다.
    테슬라는 실시간 상태를 제공하지 않아(모두 상태미확인) NACS 충전가능 집계에서 제외합니다.
    """
    tesla = [s for s in stations if "테슬라" in s["busi"]]
    if not tesla:
        return stations, superchargers

    def km(a, b):
        kx = 111.32 * math.cos(math.radians(a["lat"]))
        return math.hypot((a["lat"] - b["lat"]) * 110.57, (a["lng"] - b["lng"]) * kx)

    near = sorted(
        (d, i, j)
        for i, t in enumerate(tesla)
        for j, c in enumerate(superchargers)
        if (d := km(t, c)) <= SAME_SITE_KM
    )
    match, used = {}, set()
    for _, i, j in near:  # 가까운 것부터 1:1 로 짝지음
        if i not in match and j not in used:
            match[i] = superchargers[j]
            used.add(j)

    merged = []
    for i, t in enumerate(tesla):
        c = match.get(i, {})
        kws = [float(x["kw"]) for x in t["chargers"] if str(x["kw"]).replace(".", "", 1).isdigit()]
        merged.append(
            {
                "id": t["id"],
                "name": t["name"].strip(),
                "addr": t["addr"],
                "lat": t["lat"],
                "lng": t["lng"],
                "stalls": len(t["chargers"]),
                "kw": int(max(kws, default=0)) or c.get("kw", 0),
                "otherEVs": c.get("otherEVs"),  # None = 알 수 없음
            }
        )
    covered = {j for _, _, j in near}
    only_community = [c for j, c in enumerate(superchargers) if j not in covered]
    print(f"슈퍼차저 합치기: 공공데이터 {len(tesla)}곳 + supercharge.info 에만 {len(only_community)}곳")
    return [s for s in stations if "테슬라" not in s["busi"]], merged + only_community


def update_status(key):
    path = os.path.join(HERE, "nacs.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    index = {(s["id"], c["id"]): c for s in data["stations"] for c in s["chargers"]}
    total, items = fetch_page(key, 1, "getChargerStatus", period=10)
    for p in range(2, max(1, -(-total // ROWS)) + 1):
        items.extend(fetch_page(key, p, "getChargerStatus", period=10)[1])
    changed = 0
    for it in items:
        c = index.get((it.get("statId"), it.get("chgerId")))
        if c and (c["stat"], c["upd"]) != (str(it.get("stat")), it.get("statUpdDt", "")):
            c["stat"], c["upd"] = str(it.get("stat")), it.get("statUpdDt", "")
            changed += 1
    data["stations"], data["superchargers"] = merge_tesla(data["stations"], data.get("superchargers", []))
    data["generatedAt"] = now()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"최근 10분 변경 {len(items):,}건 중 NACS {changed}건 반영")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="09,10")
    ap.add_argument("--types", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    if args.status:
        return update_status(load_key())
    nacs_codes = {c.strip().zfill(2) for c in args.codes.split(",") if c.strip()}

    key = load_key()
    total, items = fetch_page(key, 1)
    pages = max(1, -(-total // ROWS))
    print(f"전체 충전기 {total:,}대, {pages}페이지")
    all_items = list(items)
    for p in range(2, pages + 1):
        print(f"  {p}/{pages} 페이지 받는 중...")
        all_items.extend(fetch_page(key, p)[1])

    hist = {}
    for it in all_items:
        t = str(it.get("chgerType", "")).zfill(2)
        hist[t] = hist.get(t, 0) + 1
    print("chgerType 분포:", ", ".join(f"{k}={v:,}" for k, v in sorted(hist.items())))
    if args.types:
        return

    stations = {}
    for it in all_items:
        if str(it.get("chgerType", "")).zfill(2) not in nacs_codes:
            continue
        try:
            lat, lng = float(it["lat"]), float(it["lng"])
        except (KeyError, ValueError, TypeError):
            continue
        sid = it.get("statId")
        s = stations.get(sid)
        if not s:
            s = stations[sid] = {
                "id": sid,
                "name": it.get("statNm", ""),
                "addr": it.get("addr", ""),
                "loc": it.get("location", ""),
                "lat": round(lat, 6),
                "lng": round(lng, 6),
                "useTime": it.get("useTime", ""),
                "busi": it.get("busiNm", ""),
                "call": it.get("busiCall", ""),
                "parkingFree": it.get("parkingFree", ""),
                "limit": it.get("limitDetail", "") if it.get("limitYn") == "Y" else "",
                "note": it.get("note", ""),
                "chargers": [],
            }
        s["chargers"].append(
            {
                "id": it.get("chgerId", ""),
                "type": str(it.get("chgerType", "")).zfill(2),
                "stat": str(it.get("stat", "")),
                "kw": it.get("output", ""),
                "upd": it.get("statUpdDt", ""),
            }
        )

    try:
        sc = fetch_superchargers()
    except Exception as e:  # 슈퍼차저 실패 시 기존 목록 유지
        print(f"슈퍼차저 목록 실패, 기존 값 유지: {e}")
        try:
            with open(os.path.join(HERE, "nacs.json"), encoding="utf-8") as f:
                sc = json.load(f).get("superchargers", [])
        except Exception:
            sc = []

    nacs, sc = merge_tesla(list(stations.values()), sc)
    out = {
        "generatedAt": now(),
        "codes": sorted(nacs_codes),
        "stations": nacs,
        "superchargers": sc,
    }
    with open(os.path.join(HERE, "nacs.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    n = sum(len(s["chargers"]) for s in out["stations"])
    print(f"NACS 충전소 {len(out['stations']):,}곳 / 충전기 {n:,}대 → nacs.json 저장")
    if not out["stations"]:
        print("NACS 가 0건입니다. 위 chgerType 분포를 보고 --codes 를 조정하세요.")


if __name__ == "__main__":
    try:
        main()
    except Unreachable as e:
        print(f"공공데이터 서버에 접속하지 못했습니다: {e}")
        sys.exit(EXIT_UNREACHABLE)
