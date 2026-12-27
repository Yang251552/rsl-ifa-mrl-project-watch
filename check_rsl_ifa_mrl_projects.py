#!/usr/bin/env python3
"""Daily check of ETH RSL / IfA / MRL / SRL and EPFL LMTS / CREATE available student projects —
GitHub Actions edition.

Fetches the lab's JSON feed (RSL: its page's rssreader feed; IfA, MRL, SRL: the SiROP feed their
student-project pages embed) or parses its web page (LMTS, CREATE: epfl_projects.py), diffs it against state/<lab>/seen.json, and writes the
outcome to state/<lab>/latest_run.json, which the 07:00 local task reads through
raw.githubusercontent.com. The snapshot is overwritten ONLY on a successful, non-empty
fetch, so a network blip or endpoint change can't flood the next run with false "new"
entries. Every run that gets a feed also regenerates summary/<lab>-new-projects.md, the
human-readable list of every detection, from state/<lab>/history.jsonl.

    python3 check_rsl_ifa_mrl_projects.py [ifa|mrl|srl|lmts|create]  # run the check for RSL (default) or that lab
    python3 check_rsl_ifa_mrl_projects.py --selftest # run the logic self-check
"""
import datetime
import json
import os
import re
import sys
import urllib.request

import epfl_projects

SIROP = "https://feeds.sirop.org/{0[0]}{0[1]}/{0[2]}{0[3]}/{0}/{0}.json"
LABS = {  # lab: (name, feed or None for a page epfl_projects parses, page)
    "rsl": ("ETH RSL",
            "https://rsl.ethz.ch/education-students/student-projects0/available-projects/_jcr_content/par/rssreader.rssfeed.json",
            "https://rsl.ethz.ch/education-students/student-projects0/available-projects.html"),
    "ifa": ("ETH IfA", SIROP.format("7be87bdc-90cb-4684-b532-655c2edc75c9"),
            "https://control.ee.ethz.ch/education/sa-ma-projects.html"),
    "mrl": ("ETH MRL", SIROP.format("c44dcc20-71f4-4260-9718-cd716be33097"),
            "https://mrl.ethz.ch/education/student-projects.html"),
    "srl": ("ETH SRL", SIROP.format("2377f179-9336-47ea-bd42-8f66403b7637"),
            "https://srl.ethz.ch/education/student-projects.html"),
    "lmts": ("EPFL LMTS", None, epfl_projects.PAGES["lmts"]),
    "create": ("EPFL CREATE", None, epfl_projects.PAGES["create"]),
}
_pos = [a for a in sys.argv[1:] if not a.startswith("-")]
LAB = _pos[0] if _pos else "rsl"
if len(_pos) > 1 or LAB not in LABS:
    sys.exit(f"usage: check_rsl_ifa_mrl_projects.py [--selftest] [one of {', '.join(LABS)}]")
NAME, FEED_URL, PAGE_URL = LABS[LAB]
ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(ROOT, "state", LAB)
STATE = os.path.join(STATE_DIR, "seen.json")
HISTORY = os.path.join(STATE_DIR, "history.jsonl")
LATEST = os.path.join(STATE_DIR, "latest_run.json")
SUMMARY = os.path.join(ROOT, "summary", f"{LAB}-new-projects.md")
PUSH_HOUR = 7  # local hour the Cowork task reads LATEST; keep in sync with its schedule
# A detection this close to the read waits for the next day's read: covers job runtime, git push
# and the raw.githubusercontent.com cache (max-age=300), so a read never misses an item dated today.
MARGIN = datetime.timedelta(minutes=20)
KEEP_DAYS = 7  # detections stay in `new` this long; SUMMARY keeps every one for good
FIELDS = ("url", "title", "date", "desc", "push_date")
SURROGATES = re.compile(r"[\ud800-\udfff]")
MD_SPECIAL = re.compile(r"([\\`*_\[\]<>])")


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _s(value):
    # json.loads keeps lone UTF-16 surrogates (a pair split upstream); they crash print and the
    # UTF-8 json.dump, so drop them here at the trust boundary.
    return SURROGATES.sub("", value or "").strip()


def _clean(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _s(html))).strip()


def parse(raw, sirop=LAB != "rsl"):
    if sirop:  # SiROP feed: {"items": [...]}; map its fields and dates (YYYY-MM-DD) onto RSL's shape
        raw = [{"url": e.get("url"), "title": e.get("title"), "description": e.get("abstract"),
                "dateFormatted": ".".join(reversed(_s(e.get("publishedSince")).split("-")))}
               for e in raw.get("items") or []]
    out = {}
    for e in raw:
        url = _s(e.get("url"))
        if not url or url in out:  # url is the identity; keep the first of any duplicates
            continue
        out[url] = {
            "url": url,
            "title": re.sub(r"\s+", " ", _s(e.get("title"))),
            "date": _s(e.get("dateFormatted")),
            "desc": _clean(e.get("description"))[:220],
        }
    return list(out.values())


def current():
    if FEED_URL:
        return parse(fetch(FEED_URL))
    return [{"url": p["url"], "title": _s(p["title"]), "date": "", "desc": _s(p["desc"])}  # the pages carry no date
            for p in epfl_projects.projects(LAB)]


def diff_new(old_urls, entries):
    """New entries = url not seen before. old_urls is None on the first ever run."""
    if old_urls is None:
        return None  # first-run sentinel
    return [e for e in entries if e["url"] not in old_urls]


def push_date(detected_at):
    """Local date (ISO) of the first PUSH_HOUR read sure to see a detection made at detected_at."""
    day = (detected_at + MARGIN - datetime.timedelta(hours=PUSH_HOUR)).date()
    return (day + datetime.timedelta(days=1)).isoformat()


def merge(pending, found):
    urls = {e["url"] for e in pending}
    return pending + [e for e in found if e["url"] not in urls]


def carry(items, cutoff):
    """Published detections still inside the KEEP_DAYS window (push_date >= cutoff). Carrying them
    into every run means a re-run or a late cron extends the list instead of wiping it before
    the read on its push_date. A read that never happens is caught by SUMMARY, not by `new`."""
    try:
        return [e for e in items if isinstance(e, dict)
                and all(isinstance(e.get(k), str) for k in FIELDS) and e["push_date"] >= cutoff]
    except TypeError:  # items is not a list at all
        return []


def load_pending(run_at):
    cutoff = (run_at.date() - datetime.timedelta(days=KEEP_DAYS - 1)).isoformat()
    try:
        with open(LATEST, encoding="utf-8") as f:
            return carry(json.load(f)["new"], cutoff)
    except (OSError, ValueError, KeyError, TypeError):
        return []


def load_state():
    # Missing, unreadable OR structurally wrong snapshot -> None (first-run / self-healing
    # reseed), never a crash that would swallow the whole report.
    # Returns {url: title} so removals can be logged with a readable name.
    try:
        with open(STATE, encoding="utf-8") as f:
            seen = json.load(f).get("seen")
    except (OSError, ValueError, AttributeError):
        return None
    return seen if isinstance(seen, dict) else None


def append_history(events):
    """Append-only event log (new/removed, with publish dates). Best-effort:
    a write failure never breaks the daily report."""
    if not events:
        return
    try:
        with open(HISTORY, "a", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except OSError:
        pass


def render_summary(lines):
    """Markdown of every `new` event in the history lines, grouped by detection day, newest first."""
    days = {}
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue  # a torn line must not take the whole summary down
        if (isinstance(ev, dict) and ev.get("event") == "new"
                and all(isinstance(ev.get(k), str) for k in ("ts", "url", "title"))):
            days.setdefault(ev["ts"][:10], []).append(ev)
    out = [f"# {NAME} 新增在招项目汇总", "",
           f"共 {sum(map(len, days.values()))} 个，按检出日期（瑞士时间）分组，新的在上。"
           f"每次检查后由 GitHub Actions 从 `{os.path.relpath(HISTORY, ROOT)}` 重新生成，请勿手改。", "",
           f"当前在挂列表：{PAGE_URL}", ""]
    for day in sorted(days, reverse=True):
        out += [f"## {day}", ""]
        out += ["- [" + MD_SPECIAL.sub(r"\\\1", e["title"]) + "](" + e["url"] + ")" for e in days[day]]
        out.append("")
    return "\n".join(out)


def write_summary():
    """Regenerate SUMMARY from HISTORY. Best-effort like append_history; an unreadable
    history leaves the old summary in place instead of blanking it."""
    try:
        with open(HISTORY, encoding="utf-8") as f:
            text = render_summary(f)
        os.makedirs(os.path.dirname(SUMMARY), exist_ok=True)
        with open(SUMMARY, "w", encoding="utf-8") as f:
            f.write(text)
    except (OSError, ValueError) as ex:  # ValueError: undecodable history bytes
        print(f"WARN: summary not written: {ex}")


def save_state(entries, run_at):
    """Return True on success. A write failure is non-fatal: the report is already out."""
    try:
        data = {
            "updated": run_at.isoformat(timespec="seconds"),
            "seen": {e["url"]: e["title"] for e in entries},
        }
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        return True
    except OSError:
        return False


def publish(run_at, status, new, listed=None, error=None):
    """Write LATEST, the contract the Cowork task reads (fields documented in README)."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(LATEST, "w", encoding="utf-8") as f:
        json.dump({"run_at": run_at.isoformat(timespec="seconds"), "status": status,
                   "listed": listed, "new": new, "error": error},
                  f, ensure_ascii=False, indent=1)


def fmt(entries):
    return "\n".join(f"• {e['title']}  [{e['date']}]\n  {e['url']}\n  {e['desc']}" for e in entries)


def selftest():
    es = [{"url": "a", "title": "A", "date": "", "desc": ""},
          {"url": "b", "title": "B", "date": "", "desc": ""}]
    assert diff_new(None, es) is None            # first run
    assert diff_new(set(), es) == es             # empty snapshot -> all new
    assert diff_new({"a"}, es) == es[1:]         # only b is new
    assert diff_new({"a", "b"}, es) == []        # nothing new
    assert merge(es[:1], es) == es               # a re-detected pending item is not duplicated
    cest = datetime.timezone(datetime.timedelta(hours=2))
    at = lambda day, hour, minute=0: datetime.datetime(2026, 9, day, hour, minute, tzinfo=cest)
    assert push_date(at(14, 5, 23)) == "2026-09-14"   # scheduled run: that morning's read
    assert push_date(at(14, 6, 39)) == "2026-09-14"   # still published and past the raw cache by 07:00
    assert push_date(at(14, 6, 40)) == "2026-09-15"   # too close to the read: next morning
    assert push_date(at(13, 12)) == "2026-09-14"      # daytime run: next morning
    stale, recent = dict(es[0], push_date="2026-09-07"), dict(es[1], push_date="2026-09-08")
    assert carry([stale, recent, {"url": "x"}, None], "2026-09-08") == [recent]  # out of window / malformed
    assert carry(None, "2026-09-08") == []
    feed = [{"url": "u", "title": "T\ud83d\n x "}, {"url": "u", "title": "dup"}]
    assert [e["title"] for e in parse(feed, sirop=False)] == ["T x"]  # lone surrogate dropped, duplicate url dropped
    sirop = {"items": [{"url": "s", "title": "S", "publishedSince": "2026-09-24", "abstract": "<p>x</p>"}]}
    assert parse(sirop, sirop=True) == [{"url": "s", "title": "S", "date": "24.09.2026", "desc": "x"}]
    assert parse({"items": None}, sirop=True) == []  # -> empty feed, not a crash
    try:
        parse({"items": []}, sirop=False)  # RSL feed turning into an object must stay FETCH_FAILED, not look empty
        assert False
    except AttributeError:
        pass
    hist = ['{"ts": "2026-09-13T06:05:13", "event": "new", "url": "u1", "title": "A [x]"}\n',
            '{"ts": "2026-09-16T00:18:34+02:00", "event": "new", "url": "u2", "title": "B"}\n',
            '{"ts": "2026-09-16T05:23:00+02:00", "event": "removed", "url": "u1", "title": "A [x]"}\n',
            '{"ts": "2026-09-17T05:23:00+02:00", "event": "new", "url": "u3"', "\n", "[1]\n"]
    md = render_summary(hist)
    assert "共 2 个" in md and md.index("## 2026-09-16") < md.index("## 2026-09-13")  # newest day first
    assert "- [A \\[x\\]](u1)" in md and md.count("](u") == 2  # title escaped; removed/torn/junk skipped
    print("selftest ok")


def main():
    if "--selftest" in sys.argv:
        return selftest()
    run_at = datetime.datetime.now().astimezone()  # TZ from env; the workflow pins Europe/Zurich
    pending = load_pending(run_at)
    try:
        entries = current()
    except Exception as ex:
        print(f"FETCH_FAILED: {ex}\nPage: {PAGE_URL}")
        publish(run_at, "FETCH_FAILED", pending, error=str(ex))
        sys.exit(1)
    if not entries and FEED_URL:  # an EPFL page without a single project raises above; [] there means all closed
        # ponytail: an empty feed is a normal NONE (listed=0, exit 0; small labs do run dry), but the
        # snapshot stays untouched so a soft failure can't re-report every project as new once it
        # recovers. Ceiling: projects dropped meanwhile are logged as removed only when the feed lists
        # something again.
        print(f"NONE: feed lists 0 projects; snapshot left unchanged.\nPage: {PAGE_URL}")
        publish(run_at, "NONE", pending, 0)
        return
    old = load_state()
    new = diff_new(old, entries)
    if new is None:
        print(f"BASELINE: first run, now tracking {len(entries)} current projects (not reported as new):\n{fmt(entries)}")
        publish(run_at, "BASELINE", pending, len(entries))
    else:
        if new:
            print(f"NEW ({len(new)}) of {len(entries)} listed — {PAGE_URL}\n{fmt(new)}")
        else:
            print(f"NONE: no new projects since last check ({len(entries)} currently listed).")
        found = [dict(e, push_date=push_date(run_at)) for e in new]
        publish(run_at, "NEW" if new else "NONE", merge(pending, found), len(entries))
    # History and snapshot only after publishing: if anything above dies, the next run
    # re-detects these projects instead of finding them already marked seen but never published.
    ts = run_at.isoformat(timespec="seconds")
    if old is None:
        append_history([{"ts": ts, "event": "baseline", "url": e["url"], "title": e["title"],
                         "date": e["date"]} for e in entries])
    else:
        cur = {e["url"] for e in entries}
        append_history(
            [{"ts": ts, "event": "removed", "url": u, "title": t}
             for u, t in old.items() if u not in cur]
            + [{"ts": ts, "event": "new", "url": e["url"], "title": e["title"],
                "date": e["date"]} for e in new]
        )
    if not save_state(entries, run_at):
        print("WARN: snapshot not saved (write failed); tomorrow may re-report these as new.")
    write_summary()  # last, so nothing here can keep the snapshot from being saved


if __name__ == "__main__":
    main()
