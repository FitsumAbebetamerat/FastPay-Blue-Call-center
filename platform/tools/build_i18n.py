"""Builds web/i18n/<lang>.json from tools/i18n_keys.txt + tools/i18n/<lang>.txt (same line order), and web/i18n/_source.json:
every English string found in the pages, for translators (System settings > Languages > download CSV).
Run: python tools/build_i18n.py"""
import glob
import json
import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "web" / "i18n"
REVIEW = {"fr": "draft", "ar": "draft", "sw": "draft", "am": "draft"}   # every catalog still needs a native speaker's review


class P(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, t, a):
        self.skip += t in ("script", "style")
        for k, v in a:
            if k in ("placeholder", "title", "aria-label") and v and re.search("[A-Za-z]{2}", v) and "${" not in v and "{{" not in v:
                self.out.append(v.strip())

    def handle_endtag(self, t):
        self.skip -= t in ("script", "style")

    def handle_data(self, d):
        d = " ".join(d.split())
        if not self.skip and d and re.search("[A-Za-z]{2}", d) and "{{" not in d and len(d) < 300:
            self.out.append(d)


def main():
    OUT.mkdir(exist_ok=True)
    keys = (ROOT / "tools" / "i18n_keys.txt").read_text(encoding="utf-8").splitlines()
    src = list(keys)
    for f in sorted(glob.glob(str(ROOT / "web" / "*.html"))):
        if f.endswith("_src.html"):
            continue
        p = P()
        p.feed(Path(f).read_text(encoding="utf-8"))
        src += p.out
    for f in sorted(glob.glob(str(ROOT / "web" / "*.html")) + glob.glob(str(ROOT / "web" / "*.js"))):
        if "jssip" in f or f.endswith("_src.html"):
            continue
        for m in re.finditer(r">([^<>${}`]{3,160})<", Path(f).read_text(encoding="utf-8")):
            t = " ".join(m.group(1).split())
            if re.search("[A-Za-z]{3}", t) and not re.search(r"[;=(){}]", t):
                src.append(t)
    src = list(dict.fromkeys(src))
    (OUT / "_source.json").write_text(json.dumps({"strings": src}, ensure_ascii=False, indent=0), encoding="utf-8")
    for f in sorted((ROOT / "tools" / "i18n").glob("*.txt")):
        lang = f.stem
        lines = f.read_text(encoding="utf-8").splitlines()
        assert len(lines) == len(keys), f"{lang}: {len(lines)} lines, {len(keys)} keys"
        strings = {k: v for k, v in zip(keys, lines) if v.strip()}
        (OUT / f"{lang}.json").write_text(json.dumps({"language": lang, "status": REVIEW.get(lang, "draft"),
                                                      "note": "Draft translation: have a native speaker review it (System settings > Languages).",
                                                      "strings": strings}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(keys)} core strings x {len(list((ROOT / 'tools' / 'i18n').glob('*.txt')))} languages; {len(src)} strings in the pages")


if __name__ == "__main__":
    main()
