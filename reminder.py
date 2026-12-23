"""
내일 수업 리마인드 알림 봇 (GitHub Actions + ntfy)

16시에 실행되면:
  1) 데일리 시트 BL(내일 수업 리마인드)이 이미 체크됐으면 → 종료
  2) 구글 캘린더에서 16~22시 바쁜 시간 확인 → 수업 없는 때로 1~4차 시각 결정
     (22시 전, 알림 사이 30분 이상)
  3) 각 시각까지 기다렸다가 → 시트 다시 확인 → 체크 안 됐으면 ntfy 알림
                                              → 체크됐으면 남은 알림 전부 취소하고 종료

환경 변수(GitHub Secrets):
  GOOGLE_SA_JSON   서비스 계정 키(JSON 전체)
  SPREADSHEET_ID   스프레드시트 ID
  CALENDAR_IDS     확인할 캘린더 ID(쉼표로 여러 개). 보통 내 Gmail 주소
  CLASS_KEYWORDS   (선택) 수업으로 볼 제목 단어, 쉼표 구분. 기본 "수업"
  NTFY_TOPIC       ntfy 토픽 이름(남이 못 맞히게 길고 랜덤하게)
선택:
  NTFY_SERVER      기본 https://ntfy.sh
  NTFY_TOKEN       ntfy 접근 토큰(토픽 보호할 때)
  MODE             run(기본) / dry(계획만 출력) / test(알림 1개 바로 발송)
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

# ---------------- 설정 ----------------
TZ = ZoneInfo("Asia/Seoul")
SHEET_NAME = "데일리"
DATE_COL = "A"           # 26/12/18(금)
CHECK_COL = "BL"         # 내일 수업 리마인드
SHEET_GID = 1759538774   # 데일리 시트 gid (알림 눌렀을 때 바로 열리게)

PLAN_HOUR = 16
END_HOUR = 22            # 이 시각 '전'에 전부 발송
REMINDER_COUNT = 4
MIN_GAP_MIN = 30
SLOT_MIN = 5
BUFFER_MIN = 0           # 수업 앞뒤 여유(분)
# -------------------------------------

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
]


def log(*a):
    print(datetime.now(TZ).strftime("[%H:%M:%S]"), *a, flush=True)


def session():
    info = json.loads(os.environ["GOOGLE_SA_JSON"])
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return AuthorizedSession(creds)


# ---------- 시트 ----------
def find_today_row(s, now):
    sid = os.environ["SPREADSHEET_ID"]
    rng = f"'{SHEET_NAME}'!{DATE_COL}:{DATE_COL}"
    r = s.get(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/{requests.utils.quote(rng)}")
    r.raise_for_status()
    key = now.strftime("%y/%m/%d")
    for i, row in enumerate(r.json().get("values", [])):
        if row and str(row[0]).startswith(key):
            return i + 1
    return None


def is_checked(s, now):
    row = find_today_row(s, now)
    if row is None:
        log(f"⚠️ 시트에 오늘 날짜 행이 없음 — 체크 안 된 것으로 보고 진행")
        return False, None
    sid = os.environ["SPREADSHEET_ID"]
    rng = f"'{SHEET_NAME}'!{CHECK_COL}{row}"
    r = s.get(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/{requests.utils.quote(rng)}")
    r.raise_for_status()
    vals = r.json().get("values", [])
    v = vals[0][0] if vals and vals[0] else ""
    return str(v).strip().upper() == "TRUE", row


# ---------- 캘린더 ----------
def get_busy(s, start, end):
    """제목에 CLASS_KEYWORDS(기본: 수업)가 들어간 일정만 '수업 시간'으로 봄"""
    ids = [c.strip() for c in os.environ["CALENDAR_IDS"].split(",") if c.strip()]
    keywords = [k.strip() for k in (os.environ.get("CLASS_KEYWORDS") or "수업").split(",") if k.strip()]
    busy = []
    for cid in ids:
        r = s.get(
            f"https://www.googleapis.com/calendar/v3/calendars/{requests.utils.quote(cid)}/events",
            params={"timeMin": start.isoformat(), "timeMax": end.isoformat(),
                    "singleEvents": "true", "orderBy": "startTime", "maxResults": 250},
        )
        if r.status_code in (403, 404):
            raise RuntimeError(f"캘린더를 못 읽음({cid}) — 서비스 계정에 '모든 일정 세부정보 보기'로 공유했는지 확인")
        r.raise_for_status()
        for ev in r.json().get("items", []):
            st, en = ev.get("start", {}), ev.get("end", {})
            if "dateTime" not in st:   # 종일 일정 제외
                continue
            if ev.get("status") == "cancelled":
                continue
            title = ev.get("summary", "")
            if not any(k in title for k in keywords):
                continue
            busy.append((datetime.fromisoformat(st["dateTime"].replace("Z", "+00:00")),
                         datetime.fromisoformat(en["dateTime"].replace("Z", "+00:00"))))
    return busy


# ---------- 시간 고르기 ----------
def choose_times(now, busy):
    step = timedelta(minutes=SLOT_MIN)
    gap = timedelta(minutes=MIN_GAP_MIN)
    buf = timedelta(minutes=BUFFER_MIN)

    end = now.replace(hour=END_HOUR, minute=0, second=0, microsecond=0)
    start = now + timedelta(minutes=5)
    # 5분 단위로 올림
    start = start.replace(second=0, microsecond=0)
    if start.minute % SLOT_MIN:
        start += timedelta(minutes=SLOT_MIN - start.minute % SLOT_MIN)

    busy = [(a - buf, b + buf) for a, b in busy]
    cand = []
    t = start
    while t < end:
        if not any(a <= t < b for a, b in busy):
            cand.append(t)
        t += step
    if not cand:
        return []

    # 최대 몇 개 들어가는지
    k, last = 0, None
    for t in cand:
        if k < REMINDER_COUNT and (last is None or t >= last + gap):
            last, k = t, k + 1

    # 각 차수의 가장 늦은 가능 시각 (뒤에서부터)
    latest = [None] * k
    nxt = None
    for i in range(k - 1, -1, -1):
        ok = [t for t in cand if nxt is None or t <= nxt - gap]
        latest[i] = ok[-1]
        nxt = latest[i]

    # 남은 시간에 고르게 퍼지도록
    first, lastc = cand[0], cand[-1]
    res, prev = [], None
    for i in range(k):
        target = first if k == 1 else first + (lastc - first) * i / (k - 1)
        ok = [t for t in cand if (prev is None or t >= prev + gap) and t <= latest[i]]
        best = min(ok, key=lambda t: abs(t - target))
        res.append(best)
        prev = best
    return res


# ---------- ntfy ----------
def notify(n, row, next_time=None):
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    sid = os.environ["SPREADSHEET_ID"]
    url = f"https://docs.google.com/spreadsheets/d/{sid}/edit#gid={SHEET_GID}"
    if row:
        url += f"&range={CHECK_COL}{row}"
    if next_time:
        msg = f"{n+1}차 알림은 {next_time:%H:%M}에 진행할 예정입니다."
    else:
        msg = "마지막 알림입니다."
    payload = {
        "topic": os.environ["NTFY_TOPIC"],
        "title": f"[{n}차] 수업 리마인드",
        "message": msg,
        "priority": 4 if next_time else 5,
        "click": url,
    }
    headers = {}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    r = requests.post(server, data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=30)
    r.raise_for_status()


def notify_done():
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    payload = {
        "topic": os.environ["NTFY_TOPIC"],
        "title": "수업 리마인드 완료",
        "message": "오늘 리마인드 완료하였습니다.",
        "priority": 3,
        "tags": ["white_check_mark"],
    }
    headers = {}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    r = requests.post(server, data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=30)
    r.raise_for_status()


# ---------- 메인 ----------
def main():
    mode = os.environ.get("MODE", "run").strip() or "run"
    s = session()
    now = datetime.now(TZ)

    if mode == "test":
        checked, row = is_checked(s, now)
        log(f"오늘 체크 여부: {checked}")
        notify(1, row, datetime.now(TZ) + timedelta(minutes=30))
        log("테스트 알림 보냄")
        return

    plan_base = now
    if mode == "dry" and now.hour < PLAN_HOUR:
        plan_base = now.replace(hour=PLAN_HOUR, minute=0, second=0, microsecond=0)
    elif mode == "run" and now.hour < PLAN_HOUR:
        start_at = now.replace(hour=PLAN_HOUR, minute=0, second=0, microsecond=0)
        wait = (start_at - now).total_seconds()
        if wait > 20 * 60:
            # 예약 실행이 엉뚱한 시간(새벽 등)에 시작된 경우: 기다리지 않고 종료
            log(f"아직 {PLAN_HOUR}시 전({now:%H:%M}) — 종료")
            return
        log(f"{PLAN_HOUR}시까지 {int(wait)}초 대기")
        time.sleep(max(0, wait))
        plan_base = datetime.now(TZ)

    if plan_base.hour >= END_HOUR:
        log("이미 22시 이후 — 종료")
        return

    checked, _ = is_checked(s, plan_base)
    if checked:
        notify_done()
        log("이미 체크됨 — 완료 알림 보내고 종료")
        return

    end = plan_base.replace(hour=END_HOUR, minute=0, second=0, microsecond=0)
    busy = get_busy(s, plan_base, end)
    times = choose_times(plan_base, busy)
    total = len(times)
    log("오늘 알림 계획:", ", ".join(f"{i+1}차 {t:%H:%M}" for i, t in enumerate(times)) or "빈 시간 없음")
    if total < REMINDER_COUNT:
        log(f"⚠️ 빈 시간이 부족해 {total}개만 잡힘")
    if mode == "dry":
        return

    for i, t in enumerate(times, start=1):
        wait = (t - datetime.now(TZ)).total_seconds()
        if wait > 0:
            time.sleep(wait)
        if datetime.now(TZ).hour >= END_HOUR:
            log("22시 지남 — 종료")
            return
        s = session()  # 토큰 만료 대비 새로 만들기
        checked, row = is_checked(s, datetime.now(TZ))
        if checked:
            notify_done()
            log(f"{i}차 직전 체크 확인 — 완료 알림 보내고 남은 알림 취소")
            return
        notify(i, row, times[i] if i < total else None)
        log(f"{i}차 알림 보냄")
    log("오늘 알림 끝")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("오류:", e)
        sys.exit(1)
