#!/usr/bin/env python3
"""旅行の写真を、しおりに入れるために扱う。

  python3 photos.py list <フォルダ>
      フォルダ直下の写真・動画の撮影時刻を古い順に一覧する（タブ区切り）。
      列: 撮影時刻 / 時刻の出どころ / 種類・向き / ファイル名
      出どころが「不明」のものは、時刻を本文に使わない。

  python3 photos.py place <しおり.html> <枠のID> <写真> [--alt 説明] [--position "50% 20%"]
      しおりの中の <img data-editable-image="<枠のID>">（写真の枠か、前に入れた写真）の
      画像を、縮小した写真に替えて上書き保存する。クラスなどほかの属性は残す。
      表紙（class に cover を含む枠）は横1280pxにする。写真のデータは画面に出さない。

  python3 photos.py embed <写真> [--width 640] [--quality 75]
      縮小した JPEG の data URI を標準出力に書く（place が使えないときだけ）。

写真は向きを直して横640pxに縮小し、位置情報・撮影機器などのメタデータを落とす。
メタデータを確実に落とすため、place と embed には Pillow（pip install pillow）が要る。
HEIC は Pillow で開けないことがあるので、macOS では sips で JPEG に変換してから縮小する。

撮影時刻は exiftool があれば exiftool で読む。無ければ Pillow で JPEG の EXIF だけ読む
（HEIC と動画の時刻は exiftool が無いと読めない）。
動画の時刻は、時間帯つきの CreationDate を優先し、無ければ UTC で記録された CreateDate を
このパソコンの時間帯に直して出す。旅行先とパソコンの時間帯が違うときは、出どころ欄を見て補正する。
"""
import argparse
import base64
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}
VIDEO_EXT = {".mov", ".mp4", ".m4v"}


def fail(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def _fmt(v):
    return v[:19].replace(":", "-", 2)


def _exiftool_meta(paths):
    """exiftool でまとめて読む。{path: (時刻, 出どころ, 幅, 高さ)}"""
    if not shutil.which("exiftool") or not paths:
        return {}
    cmd = ["exiftool", "-json", "-n", "-api", "QuickTimeUTC",
           "-DateTimeOriginal", "-CreationDate", "-CreateDate",
           "-ImageWidth", "-ImageHeight", "-Orientation", "-Rotation", *paths]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=False).stdout
        rows = json.loads(out or "[]")
    except (OSError, json.JSONDecodeError):
        return {}
    result = {}
    for r in rows:
        path = r.get("SourceFile")
        is_video = os.path.splitext(path or "")[1].lower() in VIDEO_EXT
        t, src = None, "不明"
        keys = ("CreationDate", "DateTimeOriginal", "CreateDate") if is_video else \
               ("DateTimeOriginal", "CreateDate")
        for key in keys:
            v = r.get(key)
            if isinstance(v, str) and v[:4].isdigit() and not v.startswith("0000"):
                t = _fmt(v)
                if is_video and key == "CreateDate":
                    src = "動画:CreateDate（UTCをこのパソコンの時間帯に変換）"
                else:
                    src = f"exif:{key}"
                break
        w, h = r.get("ImageWidth"), r.get("ImageHeight")
        if r.get("Orientation") in (5, 6, 7, 8) or r.get("Rotation") in (90, 270):
            w, h = h, w
        result[path] = (t, src, w, h)
    return result


def _pillow_meta(path):
    try:
        from PIL import Image
    except ImportError:
        return None, "不明", None, None
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            w, h = im.size
            if exif.get(274) in (5, 6, 7, 8):
                w, h = h, w
            v = exif.get_ifd(0x8769).get(36867) or exif.get(306)
            if v:
                return _fmt(v), "exif", w, h
            return None, "不明", w, h
    except Exception:
        return None, "不明", None, None


def cmd_list(folder):
    if not os.path.isdir(folder):
        fail(f"フォルダが見つかりません: {folder}")
    files = sorted(
        os.path.join(folder, f) for f in os.listdir(folder)
        if not f.startswith(".") and os.path.splitext(f)[1].lower() in PHOTO_EXT | VIDEO_EXT
    )
    if not files:
        fail(f"写真・動画が見つかりません（フォルダ直下だけを見ます）: {folder}")
    meta = _exiftool_meta(files)
    rows = []
    for p in files:
        t, src, w, h = meta.get(p) or _pillow_meta(p)
        kind = "動画" if os.path.splitext(p)[1].lower() in VIDEO_EXT else "写真"
        shape = ("縦長" if h > w else "横長" if w > h else "正方形") if (w and h) else "?"
        rows.append((t or "", src, f"{kind}・{shape}", os.path.basename(p)))
    rows.sort(key=lambda r: (r[0] == "", r[0], r[3]))
    print("撮影時刻\t出どころ\t種類・向き\tファイル名")
    for r in rows:
        print("\t".join([r[0] or "-", *r[1:]]))
    unknown = sum(1 for r in rows if not r[0])
    if unknown:
        hint = "" if shutil.which("exiftool") else "（exiftool を入れると HEIC と動画の時刻も読めます）"
        print(f"撮影時刻が読めなかったもの: {unknown}件{hint}")
    return 0


def _jpeg_bytes(path, width, quality):
    """向きを直して縮小し、メタデータを落とした JPEG のバイト列を返す。"""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        fail("写真を縮小してメタデータを落とすには Pillow が要ります: python3 -m pip install pillow")
    if not os.path.isfile(path):
        fail(f"写真が見つかりません: {path}")

    def load(p):
        with Image.open(p) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or "transparency" in im.info:
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.getchannel("A"))
                return bg
            return im.convert("RGB")

    try:
        im = load(path)
    except Exception:
        # HEIC など Pillow で開けないものは、macOS なら sips で JPEG にしてから開く
        if not shutil.which("sips"):
            fail(f"開けない画像です: {path}（HEIC なら python3 -m pip install pillow-heif を試してください）")
        with tempfile.TemporaryDirectory() as d:
            tmp = os.path.join(d, "tmp.jpg")
            r = subprocess.run(["sips", "-s", "format", "jpeg", path, "--out", tmp],
                               capture_output=True)
            if r.returncode != 0 or not os.path.exists(tmp):
                fail(f"開けない画像です: {path}")
            im = load(tmp)
    if im.width > width:
        im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
    buf = io.BytesIO()
    # exif を渡さずに保存するので、位置情報や撮影機器の情報は残らない
    im.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue(), im.size


def data_uri(path, width, quality):
    data, size = _jpeg_bytes(path, width, quality)
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"), len(data), size


def cmd_embed(path, width, quality):
    uri, n, _ = data_uri(path, width, quality)
    sys.stdout.write(uri)
    print(f"{os.path.basename(path)}: {n // 1024} KB", file=sys.stderr)
    return 0


def cmd_place(booklet, slot, photo, alt, position, width, quality):
    if not os.path.isfile(booklet):
        fail(f"しおりが見つかりません: {booklet}")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slot):
        fail(f"枠のIDは英数字・ハイフン・下線だけにしてください: {slot}")
    with open(booklet, encoding="utf-8") as f:
        doc = f.read()
    # コメントの中の見本は対象にしない。いったん退避して、最後に戻す
    comments = []

    def stash(m):
        comments.append(m.group(0))
        return f"\x00COMMENT{len(comments) - 1}\x00"

    doc = re.sub(r"<!--.*?-->", stash, doc, flags=re.S)
    pat = re.compile(r'<img\b[^>]*\bdata-editable-image="' + re.escape(slot) + r'"[^>]*>')
    found = pat.findall(doc)
    if not found:
        fail(f'data-editable-image="{slot}" の写真の枠が見つかりません')
    if len(found) > 1:
        fail(f'data-editable-image="{slot}" の枠が{len(found)}個あります。IDを重ならないようにしてください')
    old = found[0]
    # 表紙のように全面に出す枠は、横幅を1280pxにして粗く見えないようにする
    if re.search(r'\bclass="[^"]*\bcover', old):
        width = max(width, 1280)
    uri, n, (w, h) = data_uri(photo, width, quality)
    tag = re.sub(r'\bsrc="[^"]*"', lambda _m: f'src="{uri}"', old, count=1)
    alt_attr = f'alt="{html.escape(alt or "", quote=True)}"'
    tag = re.sub(r'\balt="[^"]*"', lambda _m: alt_attr, tag, count=1) if re.search(r'\balt="', tag) \
        else tag.replace("<img", f"<img {alt_attr}", 1)
    # 見える位置（object-position）だけを入れ替え、ほかの style は残す
    sm = re.search(r'\bstyle="([^"]*)"', tag)
    rules = [r.strip() for r in (sm.group(1).split(";") if sm else []) if r.strip()]
    rules = [r for r in rules if not r.lower().startswith("object-position")]
    if position:
        rules.append(f"object-position:{html.escape(position, quote=True)}")
    style = f'style="{";".join(rules)}"' if rules else ""
    if sm:
        tag = tag.replace(sm.group(0), style).replace("  ", " ")
    elif style:
        tag = tag.replace("<img", f"<img {style}", 1)
    doc = doc.replace(old, tag, 1)
    doc = re.sub(r"\x00COMMENT(\d+)\x00", lambda m: comments[int(m.group(1))], doc)
    with open(booklet, "w", encoding="utf-8") as f:
        f.write(doc)
    shape = "縦長" if h > w else ("横長" if w > h else "正方形")
    print(f'{slot} ← {os.path.basename(photo)}（{w}x{h}・{shape}・{n // 1024} KB）。'
          f'しおりは {os.path.getsize(booklet) // 1024} KB になりました')
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("folder")
    p = sub.add_parser("place")
    p.add_argument("booklet")
    p.add_argument("slot")
    p.add_argument("photo")
    p.add_argument("--alt", default="")
    p.add_argument("--position", default="", help='見せる位置。例: "50%% 20%%"（上寄り）')
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--quality", type=int, default=75)
    p = sub.add_parser("embed")
    p.add_argument("photo")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--quality", type=int, default=75)
    a = ap.parse_args()
    if a.cmd == "list":
        return cmd_list(a.folder)
    if a.cmd == "place":
        return cmd_place(a.booklet, a.slot, a.photo, a.alt, a.position, a.width, a.quality)
    return cmd_embed(a.photo, a.width, a.quality)


if __name__ == "__main__":
    sys.exit(main())
