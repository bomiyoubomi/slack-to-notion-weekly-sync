import os
import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo  # Python 3.9+
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from notion_client import Client as NotionClient
import schedule
from dotenv import load_dotenv

# -----------------------
# 환경 변수 로드 (.env 사용 시)
# -----------------------
load_dotenv()

SLACK_TOKEN = os.environ["SLACK_TOKEN"]          # xoxb-... (Bot User OAuth Token)
SLACK_CHANNEL = os.environ["SLACK_CHANNEL"]      # 채널 ID: 예) C01M3SBTATU
NOTION_TOKEN = os.environ["NOTION_TOKEN"]        # Notion secret_...
NOTION_DB_ID = os.environ["NOTION_DB_ID"]        # Notion DB ID

KST = ZoneInfo("Asia/Seoul")
PROCESSED_FILE = "processed_ids.json"            # 중복 방지용 로컬 캐시 파일

# 규칙(필요 시 수정)
PRIORITY_MAP = {"high": "1", "medium": "2", "low": "4"}  # 텍스트→노션 select 이름
DOMAIN_KEYWORDS = ["기획전", "선별로직", "쿠폰", "카테고리"]

# -----------------------
# 유틸
# -----------------------
def load_processed():
    if not os.path.exists(PROCESSED_FILE):
        return set()
    try:
        with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()

def save_processed(s):
    with open(PROCESSED_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(s)), f, ensure_ascii=False)

def last_week_range_kst():
    """
    지난주 월요일 00:00:00 ~ 지난주 일요일 23:59:59 (KST)
    Slack API는 epoch(UTC) 기준이므로 변환 필요
    """
    now = datetime.now(KST)
    this_monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    last_monday = this_monday - timedelta(days=7)
    last_sunday_end = this_monday - timedelta(seconds=1)
    oldest = last_monday.astimezone(timezone.utc).timestamp()
    latest = last_sunday_end.astimezone(timezone.utc).timestamp()
    return oldest, latest, last_monday.date(), last_sunday_end.date()

def extract_priority(text: str):
    t = text.lower()
    for k, v in PRIORITY_MAP.items():
        if k in t:
            return v
    return None

def extract_domain(text: str):
    for w in DOMAIN_KEYWORDS:
        if w in text:
            return w
    return None

def parse_fields(text: str):
    """
    규칙
      - 제목: "제목 :" 다음 텍스트 (없으면 본문 앞 30자)
      - 우선순위: High/Medium/Low → 1/2/4
      - 요청 내용: "요청 내용 :" 이후 전체
      - Person: "님의 문의" 앞 단어
    """
    lines = text.splitlines()
    title = None
    content = None
    person = None

    for line in lines:
        if "제목 :" in line:
            title = line.split("제목 :", 1)[1].strip()
            break

    for i, line in enumerate(lines):
        if "요청 내용 :" in line:
            content = "\n".join(lines[i + 1:]).strip()
            break
    if not content:
        content = text.strip()

    for line in lines:
        if "님의 문의" in line:
            tokens = line.split()
            if tokens:
                person = tokens[0]
            break

    priority = extract_priority(text)
    domain = extract_domain(text)

    if not title:
        title = (text.strip().replace("\n", " "))[:30]

    return title, priority, domain, content[:2000], (person or "")

def build_notion_properties(title, priority, domain, content, person, permalink, slack_channel, ts_kst_str, status_name):
    props = {
        "Name": {"title": [{"text": {"content": f"[슬랙] {title}"}}]},
        "Status": {"status": {"name": status_name}},
        "MD 코멘트": {"rich_text": [{"text": {"content": content}}]},
        "Person": {"rich_text": [{"text": {"content": person}}]},
        "관련 논의": {"rich_text": [{"text": {"content": f"{permalink} ({slack_channel}, {ts_kst_str})"}}]},
    }
    if priority in {"1", "2", "4"}:
        props["우선순위"] = {"select": {"name": priority}}
    if domain:
        props["도메인"] = {"select": {"name": domain}}
    return props

# -----------------------
# Slack 헬퍼
# -----------------------
def fetch_messages_with_scale_reaction(slack: WebClient, channel: str, oldest: float, latest: float):
    """
    지정 구간에서 :스케일scale: 리액션이 달린 메시지만 반환
    """
    cursor = None
    picked = []
    while True:
        try:
            res = slack.conversations_history(
                channel=channel,
                oldest=oldest,
                latest=latest,
                limit=200,
                cursor=cursor,
                inclusive=True
            )
        except SlackApiError as e:
            print(f"[Slack Error] conversations_history: {e}")
            break

        for m in res.get("messages", []):
            reactions = m.get("reactions", [])
            if any(r.get("name") == "스케일scale" for r in reactions):
                picked.append(m)

        cursor = res.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return picked

def get_permalink(slack: WebClient, channel: str, ts: str) -> str:
    try:
        r = slack.chat_getPermalink(channel=channel, message_ts=ts)
        return r.get("permalink", "")
    except SlackApiError:
        return ""

def determine_status(reactions: list[dict]) -> str:
    """
    기본: #제품팀-기능-개발-요청
    예외: 같은 메시지에 :done: 리액션이 있으면 done
    """
    if any(r.get("name") == "done" for r in reactions):
        return "done"
    return "#제품팀-기능-개발-요청"

# -----------------------
# 주간 동기화
# -----------------------
def weekly_sync():
    print(f"[START] 주간 동기화: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S %Z')}")
    oldest, latest, lw_mon, lw_sun = last_week_range_kst()
    print(f"대상 주: {lw_mon} ~ {lw_sun}")

    slack = WebClient(token=SLACK_TOKEN)
    notion = NotionClient(auth=NOTION_TOKEN)
    processed = load_processed()

    msgs = fetch_messages_with_scale_reaction(slack, SLACK_CHANNEL, oldest, latest)
    print(f":스케일scale: 반응 메시지 수: {len(msgs)}")

    created = 0
    for m in msgs:
        ts = m.get("ts")
        if not ts or ts in processed:
            continue

        text = m.get("text", "")
        title, priority, domain, content, person = parse_fields(text)
        reactions = m.get("reactions", [])
        status_value = determine_status(reactions)

        permalink = get_permalink(slack, SLACK_CHANNEL, ts)
        ts_kst = datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(KST)
        ts_kst_str = ts_kst.strftime("%Y-%m-%d %H:%M")

        props = build_notion_properties(
            title=title,
            priority=priority,
            domain=domain,
            content=content,
            person=person,
            permalink=permalink,
            slack_channel=SLACK_CHANNEL,
            ts_kst_str=ts_kst_str,
            status_name=status_value
        )

        try:
            notion.pages.create(parent={"database_id": NOTION_DB_ID}, properties=props)
            processed.add(ts)
            created += 1
            print(f"[OK] 노션 추가: {title} (status={status_value})")
        except Exception as e:
            print(f"[ERROR] Notion pages.create 실패: {e}")

    save_processed(processed)
    print(f"[DONE] 생성 {created}건, 누적 처리 {len(processed)}건")

# -----------------------
# 스케줄러(로컬 실행용)
# -----------------------
def main():
    # 매주 월요일 09:00 (KST) 실행
    schedule.every().monday.at("09:00").do(weekly_sync)

    # 점검용으로 즉시 실행하고 싶으면 아래 주석 해제
    # weekly_sync()

    while True:
        schedule.run_pending()
        time.sleep(30)

if __name__ == "__main__":
    main()