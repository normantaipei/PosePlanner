#!/usr/bin/env python3
"""拍攝清單（制式文件）：必拍 → 可拍 → 其餘參考圖分單人／雙人 → 棚景現場。

流程（兩段式）：
  1. Claude 從 pose 庫挑一大批候選，寫進 shotlist.json 的 candidates。
     python3 make_shotlist.py --spec shotlist.json --pick
     → 產出「<output>_候選.pdf」：每張圖大字標圖號，給使用者挑。
  2. 使用者回覆哪些「必拍」、哪些「可拍」（圖號），Claude 把它們寫進 must / may
     並補上動作說明，再跑一次：
     python3 make_shotlist.py --spec shotlist.json
     → 產出「<output>.pdf」：必拍卡片 → 可拍卡片 → 沒選到的候選當動作參考（分單人／雙人）
       → 棚景現場圖（有給 venue 才有）。

spec 格式見 --skeleton。圖片寫法：
  - 純數字（"772"）＝ pose 庫圖號，讀 <poselib>/p772.jpg；本地沒有會自動從 selfhost 抓縮圖。
  - 其他字串＝相對 spec 的本地圖路徑（同人圖、使用者丟的圖等）。
排版 CSS／圖片內嵌／PDF 輸出共用 make_plan.py。
"""
import argparse
import html
import importlib.util
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("make_plan", os.path.join(HERE, "make_plan.py"))
mp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mp)

MUST_H, MAY_H, REF_H, PICK_H, VENUE_H = 260, 170, 120, 135, 128
DUO = ("雙人", "團cos", "多人")

CSS = mp.CSS + """
  .cover-meta { color: #666; margin: -12px 0 18px; }
  .shot { display: flex; gap: 16px; border: 1px solid #dcdcdc; border-radius: 4px; padding: 12px;
          margin: 0 0 14px; page-break-inside: avoid; break-inside: avoid; }
  .shot .imgs { display: flex; gap: 6px; flex: 0 0 auto; }
  .shot .imgs img { display: block; height: %dpx; max-width: 360px; object-fit: contain; border-radius: 2px; }
  .shot.pair .imgs img { max-width: 200px; }
  .shot.may { padding: 9px; margin-bottom: 10px; border-style: dashed; }
  .shot.may .imgs img { height: %dpx; max-width: 260px; }
  .shot.may.pair .imgs img { max-width: 150px; }
  .shot .txt { flex: 1 1 auto; min-width: 0; }
  .shot .no { font-size: 13pt; font-weight: 800; margin: 0 0 2px; }
  .shot .id { color: #999; font-size: 9pt; margin-left: 6px; }
  .shot .chk { margin-top: 10px; color: #999; font-size: 9pt; }
  .refs { gap: 8px; }
  .refbox { padding: 4px; break-inside: avoid; page-break-inside: avoid; }
  .refbox .cap { font-size: 7.5pt; margin: 0 0 3px; }
  .sec-note { color: #777; font-size: 9.5pt; margin: -4px 0 8px; }
  .pick { display: flex; flex-wrap: wrap; gap: 8px; }
  .pk { border: 1px solid #dcdcdc; border-radius: 3px; padding: 5px; width: 127px;
        break-inside: avoid; page-break-inside: avoid; }
  .pk .pid { font-size: 13pt; font-weight: 800; margin: 0; }
  .pk img { display: block; height: %dpx; max-width: 115px; object-fit: contain; margin: 3px 0; }
  .pk .cap { font-size: 7.5pt; color: #666; margin: 0; line-height: 1.35; height: 2.7em; overflow: hidden; }
  .pk .box { font-size: 8pt; color: #999; margin: 3px 0 0; }
""" % (MUST_H, MAY_H, PICK_H)

SKELETON = {
    "title": "拍攝名稱（例：達管給給棚拍）",
    "subtitle": "拍攝清單 Shot List",
    "meta": "2026/01/01（六）13:00–16:00｜某某棚｜Coser A（角色）× Coser B（角色）",
    "output": "拍攝名稱",
    "poselib": "reference/poselib",
    "must": [
        {"imgs": ["772"], "desc": "兩人合作戰鬥照。"},
        {"imgs": ["15", "16"], "desc": "兩張一起看的組合：**粗體**可強調道具或重點。"},
    ],
    "may": [
        {"imgs": ["reference/extra/某張圖.png"], "label": "使用者提供", "desc": "時間夠再拍的鏡頭。"},
    ],
    "candidates": [
        {"id": "2423", "cap": "簡短圖說（8～14 字）", "people": "單人"},
        {"id": "2221", "cap": "簡短圖說", "people": "雙人"},
    ],
    "venue": {"note": "某某棚，棚方官方照片。",
              "items": [{"img": "reference/venue/a48.jpg", "cap": "暖光全景"}]},
}


def esc(s):
    return html.escape(str(s))


def is_id(x):
    return bool(re.fullmatch(r"\d+", str(x)))


# ------------------------------------------------------------------ selfhost 自動補圖／補資料
_backend = None


def backend():
    global _backend
    if _backend is None:
        try:
            sys.path.insert(0, HERE)
            import backend as b
            cfg = b.load_config()
            _backend = (b, b.require_selfhost(cfg)) if cfg and cfg.get("backend") == "selfhost" else False
        except BaseException:
            _backend = False
    return _backend


_info_cache = {}


def pose_info(pid):
    """從 selfhost 拿 {description, tags, image_path}；連不到回 None。"""
    if pid in _info_cache:
        return _info_cache[pid]
    be = backend()
    info = None
    if be:
        try:
            info = be[0]._get_json(be[1], "/poses/%s" % pid)
        except BaseException as e:
            sys.stderr.write("⚠ 讀不到 #%s：%s\n" % (pid, e))
    _info_cache[pid] = info
    return info


def ensure_thumb(pid, poselib_dir):
    path = os.path.join(poselib_dir, "p%s.jpg" % pid)
    if os.path.exists(path):
        return path
    info, be = pose_info(pid), backend()
    if not info or not be:
        sys.stderr.write("⚠ 本地沒有 #%s 的圖，也無法從 server 補抓\n" % pid)
        return path
    b, sh = be
    h = os.path.basename(info.get("image_path") or "").rsplit(".", 1)[0]
    url = "%s/thumbs/%s.jpg?t=%s" % (sh["base_url"].rstrip("/"), h, sh.get("token", ""))
    try:
        data = urllib.request.urlopen(urllib.request.Request(url, headers=b._auth_headers(sh)),
                                      timeout=30).read()
        os.makedirs(poselib_dir, exist_ok=True)
        open(path, "wb").write(data)
        print("  已抓 #%s 縮圖" % pid)
    except BaseException as e:  # 錯誤訊息不含 token
        sys.stderr.write("⚠ #%s 縮圖下載失敗：%s\n" % (pid, type(e).__name__))
    return path


def people_of(c):
    if c.get("people"):
        return c["people"]
    info = pose_info(c["id"]) or {}
    for t in info.get("tags", []):
        name = t if isinstance(t, str) else "%s:%s" % (t.get("category"), t.get("name"))
        if name.startswith("people_count:"):
            return name.split(":", 1)[1]
    return ""


def cap_of(c):
    if c.get("cap"):
        return c["cap"]
    d = (pose_info(c["id"]) or {}).get("description", "")
    return re.split(r"[。（(]", d)[0][:16]


# ------------------------------------------------------------------ 渲染
class Doc:
    def __init__(self, spec, base):
        self.spec, self.base = spec, base
        self.poselib = os.path.join(base, spec.get("poselib", "reference/poselib"))
        self.labels = spec.get("labels", {})

    def path(self, i):
        i = str(i)
        return ensure_thumb(i, self.poselib) if is_id(i) else os.path.join(self.base, i)

    def src(self, i):
        s, ok = mp.resolve_img(self.path(i), self.base, True, 900)
        return s if ok else ""

    def label(self, shot):
        if shot.get("label"):
            return shot["label"]
        return "＋".join(self.labels.get(i, "#" + i if is_id(i) else "參考圖") for i in map(str, shot["imgs"]))

    def cover(self, heading, note):
        s = self.spec
        out = ['<h1 class="cover">%s</h1>' % esc(s.get("title", "")),
               '<div class="subtitle">%s</div>' % esc(s.get("subtitle", "拍攝清單 Shot List"))]
        if s.get("meta"):
            out.append('<p class="cover-meta">%s</p>' % mp.rich(s["meta"]))
        out.append('<h2>%s</h2><p class="sec-note">%s</p>' % (heading, note))
        return out

    def cards(self, shots, start, cls):
        out = []
        for n, shot in enumerate(shots, start):
            ids = [str(x) for x in shot["imgs"]]
            imgs = "".join('<img src="%s">' % self.src(i) for i in ids)
            out.append(
                '<div class="shot %s%s"><div class="imgs">%s</div><div class="txt">'
                '<p class="no">%02d<span class="id">%s</span></p><p>%s</p>'
                '<p class="chk">□ 已拍</p></div></div>'
                % (cls, " pair" if len(ids) > 1 else "", imgs, n, esc(self.label(shot)),
                   mp.rich(shot.get("desc", ""))))
        return out

    def groups(self, cands):
        solo = [c for c in cands if people_of(c) not in DUO]
        duo = [c for c in cands if people_of(c) in DUO]
        return (("單人", solo), ("雙人／多人", duo))

    def venue_page(self):
        v = self.spec.get("venue")
        if not v or not v.get("items"):
            return None
        items = [{"cap": it.get("cap", ""), "img": it["img"], "h": VENUE_H} for it in v["items"]]
        return ('<h2>棚景現場 Studio（%d 張）</h2><p class="sec-note">%s</p>%s'
                % (len(items), esc(v.get("note", "")), mp.render_refs(items, self.base, True, 900)))

    def shotlist(self):
        must, may = self.spec.get("must", []), self.spec.get("may", [])
        chosen = {str(i) for s in must + may for i in s["imgs"]}
        parts = self.cover("必拍 Must-shoot（%d 組）" % len(must), "確定要拍的鏡頭，拍完在右下打勾。")
        parts += self.cards(must, 1, "must")
        pages = ["".join(parts)]
        if may:
            pages.append("".join(
                ['<h2>可拍 Nice-to-have（%d 組）</h2><p class="sec-note">%s</p>'
                 % (len(may), "時間夠、狀態好再拍；現場可依進度增減。")]
                + self.cards(may, len(must) + 1, "may")))
        rest = [c for c in self.spec.get("candidates", []) if str(c["id"]) not in chosen]
        for name, cs in self.groups(rest):
            if not cs:
                continue
            items = [{"cap": "%s #%s" % (cap_of(c), c["id"]), "img": self.path(c["id"]), "h": REF_H}
                     for c in cs]
            pages.append('<h2>動作參考：%s（%d 張）</h2><p class="sec-note">%s</p>%s'
                         % (name, len(items), "其餘的圖只當動作參考，現場看情況挑。",
                            mp.render_refs(items, self.base, True, 700)))
        vp = self.venue_page()
        if vp:
            pages.append(vp)
        return pages

    def pick(self):
        cands = self.spec.get("candidates", [])
        parts = self.cover("候選參考圖（%d 張）" % len(cands),
                           "看完後回覆圖號，分成「必拍」和「可拍」兩種；沒選到的會留在文件後面當動作參考。")
        pages = []
        for k, (name, cs) in enumerate(self.groups(cands)):
            if not cs:
                continue
            cells = "".join(
                '<div class="pk"><p class="pid">#%s</p><img src="%s"><p class="cap">%s</p>'
                '<p class="box">□ 必拍　□ 可拍</p></div>' % (esc(c["id"]), self.src(c["id"]), esc(cap_of(c)))
                for c in cs)
            head = '<h2>%s（%d 張）</h2>' % (name, len(cs))
            body = head + '<div class="pick">%s</div>' % cells
            pages.append(("".join(parts) + body) if not pages else body)
        return pages or ["".join(parts)]


def write(pages, out):
    doc = ('<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><style>%s</style></head>'
           '<body>%s</body></html>') % (CSS, "".join('<div class="page">%s</div>' % p for p in pages))
    with open(out + ".html", "w", encoding="utf-8") as f:
        f.write(doc)
    ok = mp.to_pdf(out + ".html", out + ".pdf")
    print("HTML:", out + ".html")
    print("PDF :", out + ".pdf" if ok else "（失敗，請用瀏覽器開 HTML 列印成 PDF）")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", help="shotlist.json")
    ap.add_argument("--pick", action="store_true", help="輸出候選挑圖單（<output>_候選.pdf）")
    ap.add_argument("--out", help="輸出檔名（不含副檔名），預設用 spec 的 output 或 title")
    ap.add_argument("--skeleton", action="store_true", help="印出 spec 範本")
    a = ap.parse_args()
    if a.skeleton:
        print(json.dumps(SKELETON, ensure_ascii=False, indent=2))
        return
    if not a.spec:
        ap.error("需要 --spec（或用 --skeleton 產範本）")
    spec = json.load(open(a.spec, encoding="utf-8"))
    base = os.path.dirname(os.path.abspath(a.spec))
    out = a.out or os.path.join(base, spec.get("output") or spec.get("title") or "拍攝清單")
    d = Doc(spec, base)
    write(d.pick() if a.pick else d.shotlist(), out + ("_候選" if a.pick else ""))


if __name__ == "__main__":
    main()
