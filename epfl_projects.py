#!/usr/bin/env python3
"""Parse the student-project pages of EPFL LMTS and CREATE Lab, which have no SiROP feed.

LMTS lists its projects as collapsible toggles; ones whose Period says NOT AVAILABLE are left out.
CREATE lists some inline and the rest in an embedded PDF booklet, one per page. Needs poppler
(pdftohtml, pdfimages).

The pages give projects no id or date, so a project's url is the page plus #<slug of its title>:
a retitled project counts as removed + new. Whatever the parser cannot place (no project at all, a
booklet page without a title, two contacts in one project) raises: merging or skipping it would
lose a project without anyone noticing.

~/.claude/scripts/epfl_projects.py on the Mac is a copy of this file; change both together.

    python3 epfl_projects.py lmts|create   # list what is parsed right now
    python3 epfl_projects.py --selftest
"""
import collections
import hashlib
import html
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

PAGES = {
    "lmts": "https://www.epfl.ch/labs/lmts/msc-bsc-projects/",
    "create": "https://www.epfl.ch/labs/create/create-lab/student-projects/",
}
TOGGLE = re.compile(r'(?s)<button class="collapse-title[^>]*>(.*?)</button>')
ROW = re.compile(r"(?s)<tr\b.*?</tr>")
CLOSED = re.compile(r"^Period\b.*(\bno(t|\s+longer)\s+available|\bunavailable)", re.I)
HEADING = re.compile(r"(?s)<(h[1-6]|b|strong)\b[^>]*>(.*?)</\1>")
BLOCK = re.compile(r"(?s)<hr\b[^>]*>|<(h1|p)\b[^>]*>(.*?)</\1>")
KIND = re.compile(r"^\([^)]*(master|semester|thesis)[^)]*\)|\([^)]*(master|semester|thesis)[^)]*\)$", re.I)
CONTACT = re.compile(r">\s*Contact\b")  # the label: "Contact" right after a tag, bold or not
BOOKLET = re.compile(r'flipbook/\?pdf=(https://www\.epfl\.ch/labs/create/wp-content/uploads/[^"?&\s]+\.pdf)')
INLINE = re.compile(r"</?(?:a|b|em|i|span|strong|sub|sup|u)\b[^>]*>")  # these do not separate words
EMAIL = re.compile(r"\S+@\S+")


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", INLINE.sub("", fragment)))).strip()


def content(page):
    """The page's own content, without site navigation and scripts."""
    m = re.search(r'(?s)<div class="entry-content[^>]*>(.*)</div>\s*<!-- \.entry-content -->', page)
    if not m:
        raise ValueError("no entry-content block: page layout changed?")
    return re.sub(r"(?s)<(script|style)\b.*?</\1>", "", m[1])


def lmts(page):
    body = content(page)
    marks = list(TOGGLE.finditer(body))
    if not marks:
        raise ValueError("no project toggles: page layout changed?")
    out = []
    for m, nxt in zip(marks, marks[1:] + [None]):
        chunk = body[m.end():nxt.start() if nxt else len(body)]
        chunk = re.split(r"<hr\b", chunk)[0]  # the next topic's <hr> + heading is not part of this project
        if not any(CLOSED.search(text(row)) for row in ROW.findall(chunk)):
            out.append({"title": re.sub(r"^\d+(\.\d+)*\.?\s+", "", text(m[1])), "html": chunk})
    return out


def starts_project(m):
    """Projects are meant to be separated by <hr>, but some only have their title to set them apart:
    an <h1>, or a paragraph that is all bold and says "(Master Thesis)" or the like."""
    if not m[1]:
        return True
    t = text(m[2])
    if m[1] == "h1":
        return bool(t) and not t.lower().endswith("projects")  # "Spring 2027 Projects" heads a section
    bold = "".join(b for _, b in re.findall(r"(?s)<(b|strong)\b[^>]*>(.*?)</\1>", m[2]))
    return bool(KIND.search(t)) and text(bold).replace(" ", "") == t.replace(" ", "")


def create_inline(body):
    """(what precedes the first project, projects)"""
    cuts = [m.start() for m in BLOCK.finditer(body) if starts_project(m)] + [len(body)]
    out = []
    for a, b in zip(cuts, cuts[1:]):
        chunk = re.sub(r"^<hr\b[^>]*>", "", body[a:b])
        if len(CONTACT.findall(chunk)) > 1:
            raise ValueError("two projects run together after: " + text(chunk)[:80])
        title = next((t for t in (text(m[2]) for m in HEADING.finditer(chunk)) if t), None)
        if title:
            out.append({"title": title, "html": chunk})
        elif text(chunk):
            raise ValueError("project without a heading: " + text(chunk)[:80])
    return body[:cuts[0]], out


def booklet_pages(xml):
    """pdftohtml -xml output -> [(page number, title or None, text)]; title None: no heading."""
    sizes, out = {}, []
    for p in re.finditer(r'(?s)<page number="(\d+)"[^>]*>(.*?)</page>', xml):
        sizes.update((i, int(s)) for i, s in re.findall(r'<fontspec id="(\d+)" size="(-?\d+)"', p[2]))
        lines = [(int(top), int(left), sizes[font], "<b>" in s, text(s)) for top, left, font, s in
                 re.findall(r'<text top="(-?\d+)" left="(-?\d+)"[^>]*font="(\d+)">(.*?)</text>', p[2])]
        lines = [x for x in lines if x[4]]
        chars = collections.Counter()
        for x in lines:
            chars[x[2]] += len(x[4])
        body = chars.most_common(1)[0][0] if chars else 0
        # Title: bold lines in a size above the body text's, down to the "Description" label. Parts of
        # one visual line may differ by a few px in `top`, so order by coarse row, then left to right.
        end = min((x[0] for x in lines if x[4].startswith("Description")), default=10 ** 6)
        head = sorted((x for x in lines if x[3] and x[2] > body and x[0] < end), key=lambda x: (x[0], x[1]))
        rows = []
        for x in head:
            if rows and x[0] - rows[-1][0][0] <= 8:
                rows[-1].append(x)
            else:
                rows.append([x])
        title = " ".join(x[4] for r in rows for x in sorted(r, key=lambda x: x[1]))
        out.append((int(p[1]), title or None, " ".join(x[4] for x in lines)))
    return out


def booklet(pdf):
    """Projects of the PDF booklet, each with its (first, last) page."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "b.pdf")
        with open(path, "wb") as f:
            f.write(pdf)
        run = lambda *a: subprocess.run(a, check=True, capture_output=True, timeout=120).stdout
        pages = booklet_pages(run("pdftohtml", "-xml", "-i", "-stdout", path).decode("utf-8", "replace"))
        out = []
        for n, title, body in pages:
            if not body:
                # An image-only page has no text to read a title from. Name it by its picture, which
                # stays the same when pages move; the local task reads the real title off the page.
                d = os.path.join(tmp, str(n))
                os.mkdir(d)
                run("pdfimages", "-all", "-f", str(n), "-l", str(n), path, os.path.join(d, "i"))
                h = hashlib.sha1()
                for name in sorted(os.listdir(d)):
                    with open(os.path.join(d, name), "rb") as f:
                        h.update(f.read())
                out.append({"title": f"CREATE booklet image-only page {h.hexdigest()[:8]}", "image": True,
                            "body": f"Page {n} of the PDF booklet is a picture; open it to read the title.",
                            "pages": (n, n)})
            elif title:
                out.append({"title": title, "body": body, "pages": (n, n)})
            elif n > 1:  # page 1 is the cover
                raise ValueError(f"PDF booklet page {n} has no recognisable title: " + body[:80])
    if not out:
        raise ValueError("PDF booklet lists no project: layout changed?")
    return out


def create(page):
    body = content(page)
    intro, inline = create_inline(body)
    urls = list(dict.fromkeys(BOOKLET.findall(body)))
    if not urls and re.search(r"flipbook|\.pdf", intro, re.I):
        raise ValueError("the PDF booklet is embedded in a new way")
    out = [dict(p, pdf=url) for url in urls for p in booklet(get(url))] + inline
    if not out:
        raise ValueError("no booklet and no inline project: page layout changed?")
    return out


def projects(lab):
    """[{url, title, desc, html | pdf + pages}] of everything the lab lists as open right now."""
    page = get(PAGES[lab]).decode("utf-8")
    out, used = [], set()
    for p in {"lmts": lmts, "create": create}[lab](page):
        slug = base = re.sub(r"[^a-z0-9]+", "-", p["title"].lower()).strip("-")[:100]
        n = 1
        while slug in used:
            n += 1
            slug = f"{base}-{n}"
        used.add(slug)
        body = p.pop("body", None) or text(p["html"])
        if "pdf" in p:  # skip author, date and captions above the text
            body = re.sub(r"^.*?\bDescription\b", "", body)
        elif body.startswith(p["title"]):
            body = body[len(p["title"]):]
        # The state is published in a public repo: keep contact addresses out of it.
        out.append(dict(p, url=f"{PAGES[lab]}#{slug}", desc=EMAIL.sub("", body).strip(" :—-")[:220]))
    return out


def selftest():
    wrap = lambda s: f'<div class="entry-content x">{s}</div> <!-- .entry-content -->'
    tog = lambda t, period: (f'<button class="collapse-title x" type="button">{t}</button><div><p>About {t}</p>'
                             f"<table><tr><td>Period:</td><td><strong>{period}</strong></td></tr></table></div>")
    got = lmts(wrap(tog("1.1 Alpha &amp; co", "Spring 2027") + "<hr><h4>2. NEXT</h4>" + tog("2.10 Beta", "NOT AVAILABLE")
                    + tog("3D Gamma", "Spring 2027")))
    assert [p["title"] for p in got] == ["Alpha & co", "3D Gamma"]  # number stripped, closed one skipped
    assert "NEXT" not in got[0]["html"]
    assert lmts(wrap(tog("X", "Spring 2027 (not available)"))) == [] != lmts(wrap(tog("Period: not available", "Fall")))
    intro, got = create_inline("<h1>Spring Projects</h1><hr /><h1> </h1><h1><b>One (</b><b>Master)</b></h1><p>x</p>"
                        "<p><b>Contact</b> x, contact me</p>"
                               "<p><strong>(Semester) Two</strong></p><p><b>Context</b></p><p>(Master) plain</p>"
                               "<hr><p><b>Three</b><br>text</p><h1>Four</h1><hr>")
    assert text(intro) == "Spring Projects"
    assert [p["title"] for p in got] == ["One (Master)", "(Semester) Two", "Three", "Four"]  # <hr> or not
    for bad in (lambda: lmts(wrap("<p>redesigned</p>")), lambda: content("<main></main>"),
                lambda: create_inline("<hr><p>no heading</p>"),
                lambda: create_inline("<h1>A</h1><p>x<br><b>Contact:</b> x</p><p><b>Untagged title</b></p><p><b>Contact</b></p>"),
                lambda: create(wrap('<a href="https://x/new.pdf">booklet</a><hr><h1>A</h1>'))):
        try:
            bad()
        except ValueError:
            continue
        raise AssertionError("a layout change must raise")
    ln = lambda top, left, font, s: f'<text top="{top}" left="{left}" width="1" height="1" font="{font}">{s}</text>'
    xml = ('<page number="1" x="1"><fontspec id="0" size="30" /><fontspec id="1" size="15" />' + ln(9, 9, 0, "Cover")
           + '</page><page number="2" x="1">' + ln(107, 90, 0, "<b>(Semester)</b>") + ln(109, 5, 0, "<b>Yarn</b>")
           + ln(161, 5, 1, "<b>Description:</b>") + ln(180, 5, 1, "Long body text") + ln(300, 5, 0, "<b>Later</b>")
           + '</page><page number="3" x="1">' + ln(20, 5, 1, "continued") + '</page><page number="4" x="1"></page>')
    assert booklet_pages(xml) == [(1, None, "Cover"), (2, "Yarn (Semester)", "(Semester) Yarn Description: Long body text Later"),
                                  (3, None, "continued"), (4, None, "")]
    print("selftest ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    elif len(sys.argv) == 2 and sys.argv[1] in PAGES:
        for p in projects(sys.argv[1]):
            print(f"• {p['title']}  {p.get('pages', '')}\n  {p['url']}\n  {p['desc']}")
    else:
        sys.exit("usage: epfl_projects.py lmts|create|--selftest")
