#!/usr/bin/env python3
"""PosePlanner — 儲存後端選擇與私有 DB 客戶端。

PosePlanner 只在 Claude Code（本機）執行，有兩種儲存後端（記在 data/config.json）：

  1) local     — 本機資料夾（預設、零安裝）：指定一個資料夾當圖庫，
                 library.db + images/ + images/thumbs/ 都放在裡面（預設 ~/PosePlanner）。
                 入庫 / 搜尋 / 刪圖走 add_pose.py、search.py。
  2) selfhost  — 私有 DB：直連你網域內自架的 server（server/docker-compose.yml），
                 原圖 + metadata 存在你自己的機器（PostgreSQL + 硬碟）。

沒設定時視同 local（預設資料夾），所以什麼都不裝也能直接入庫。
這支腳本只用 Python 標準庫（urllib），不需要任何 pip 安裝。

設定
────
  python3 scripts/backend.py status                         # 看目前後端
  python3 scripts/backend.py setup                          # 互動式選擇（終端機用）
  python3 scripts/backend.py set --backend local \          # 用本機資料夾
      --path ~/PosePlanner
  python3 scripts/backend.py set --backend selfhost \       # 用私有 DB
      --base-url http://192.168.1.50:8000 --token <token>

私有 DB（selfhost）模式下的入庫 / 搜尋
──────────────────────────────────────
  python3 scripts/backend.py ingest  --manifest /tmp/poseplanner/_ingest.json
      # 把 manifest 裡每張「原圖 + description + tags」POST 到 server /images（去重）。
  python3 scripts/backend.py push --fragment frag-xxx.zip
      # 遷移用：把舊版 Google Drive 模式留下的 fragment zip POST 到 server /fragments。
  python3 scripts/backend.py search "回眸帥氣站姿" --tag framing=半身 --table
      # 對 server /search 粗篩，印 Markdown 表（縮圖用 server URL，內網可直接渲染）。
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 設定檔跟著 skill 走（skill 內的 data/config.json），與圖庫放在哪無關。
CONFIG_PATH = Path(os.environ.get("POSEPLANNER_CONFIG", str(ROOT / "data" / "config.json")))
# local 後端沒指定資料夾時的預設圖庫位置。
DEFAULT_LIBRARY_DIR = Path.home() / "PosePlanner"
BACKENDS = ("local", "selfhost")

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".tiff"}


# ── 設定檔 ──────────────────────────────────────────────────────────
def load_config() -> dict | None:
    if not CONFIG_PATH.exists():
        return None
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已寫入設定：{CONFIG_PATH}")


def library_dir(cfg: dict | None = None) -> Path:
    """local 後端的圖庫資料夾：config 的 local.path，沒設就用預設 ~/PosePlanner。"""
    if cfg is None:
        cfg = load_config()
    path = ((cfg or {}).get("local") or {}).get("path")
    return Path(path).expanduser() if path else DEFAULT_LIBRARY_DIR


def require_selfhost(cfg: dict | None) -> dict:
    if not cfg or cfg.get("backend") != "selfhost":
        raise SystemExit(
            "目前不是 selfhost（私有 DB）模式。\n"
            "先設定：python3 scripts/backend.py set --backend selfhost "
            "--base-url http://<內網IP>:8000 --token <token>"
        )
    sh = cfg.get("selfhost") or {}
    if not sh.get("base_url"):
        raise SystemExit("設定缺 selfhost.base_url，請重新 set。")
    return sh


# ── HTTP（標準庫；含 multipart 編碼）────────────────────────────────
def _auth_headers(sh: dict) -> dict:
    token = (sh.get("token") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _multipart_body(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    """組 multipart/form-data。files 是 (field_name, filename, content) 串列。"""
    boundary = f"----PosePlanner{uuid.uuid4().hex}"
    crlf = b"\r\n"
    out = bytearray()
    for name, value in fields.items():
        if value is None:
            continue
        out += b"--" + boundary.encode() + crlf
        out += f'Content-Disposition: form-data; name="{name}"'.encode() + crlf + crlf
        out += str(value).encode("utf-8") + crlf
    for name, filename, content in files:
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        out += b"--" + boundary.encode() + crlf
        out += f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'.encode() + crlf
        out += f"Content-Type: {ctype}".encode() + crlf + crlf
        out += content + crlf
    out += b"--" + boundary.encode() + b"--" + crlf
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _request(method: str, url: str, *, headers: dict, data: bytes | None = None,
             content_type: str | None = None, timeout: int = 60) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        raise SystemExit(f"連不到 server（{url}）：{e.reason}")


def _get_json(sh: dict, path: str, params: list[tuple[str, str]] | None = None) -> object:
    url = sh["base_url"].rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    status, body = _request("GET", url, headers=_auth_headers(sh))
    if status >= 400:
        raise SystemExit(f"GET {path} 失敗（{status}）：{body.decode(errors='ignore')[:300]}")
    return json.loads(body.decode("utf-8"))


def _post_multipart(sh: dict, path: str, fields: dict, files: list, timeout: int = 120,
                    method: str = "POST") -> tuple[int, object]:
    url = sh["base_url"].rstrip("/") + path
    body, ctype = _multipart_body(fields, files)
    status, raw = _request(method, url, headers=_auth_headers(sh), data=body,
                           content_type=ctype, timeout=timeout)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = raw.decode(errors="ignore")
    return status, parsed


# ── 子指令 ──────────────────────────────────────────────────────────
def _print_local_status(path: Path) -> None:
    db_path = path / "library.db"
    print(f"  圖庫資料夾：{path}")
    if not db_path.exists():
        print("  庫狀態    ：尚未建庫（第一次入庫時自動建立）")
        return
    try:
        # 只數一般表，不碰 vec0 虛擬表，所以不需要載入 sqlite-vec。
        conn = sqlite3.connect(db_path)
        try:
            n_poses = conn.execute("SELECT COUNT(*) FROM poses").fetchone()[0]
            n_tags = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
            n_creators = conn.execute("SELECT COUNT(*) FROM creators").fetchone()[0]
        finally:
            conn.close()
        print(f"  庫狀態    ：poses={n_poses} tags={n_tags} creators={n_creators}")
    except sqlite3.Error as e:
        print(f"  庫狀態    ：✗ 讀不到 library.db（{e}）")


def cmd_status(args) -> None:
    cfg = load_config()
    if not cfg:
        print("尚未設定後端 → 預設用本機資料夾（local）。")
        _print_local_status(library_dir(cfg))
        print("\n要換位置或改用私有 DB：")
        print("  • 本機資料夾：python3 scripts/backend.py set --backend local --path <資料夾>")
        print("  • 私有 DB   ：python3 scripts/backend.py set --backend selfhost "
              "--base-url http://<內網IP>:8000 --token <token>")
        print("  • 互動式    ：python3 scripts/backend.py setup")
        return
    backend = cfg.get("backend")
    print(f"後端：{backend}")
    if backend == "local":
        _print_local_status(library_dir(cfg))
    elif backend not in BACKENDS:
        print(f"  ⚠ 不支援的後端「{backend}」（Google Drive 模式已移除）。")
        print("    請重新設定：python3 scripts/backend.py set --backend local（或 selfhost）")
    if backend == "selfhost":
        sh = cfg.get("selfhost") or {}
        print(f"  base_url：{sh.get('base_url')}")
        print(f"  token   ：{'已設' if sh.get('token') else '（無，純內網信任）'}")
        try:
            health = _get_json(sh, "/health")
            stats = _get_json(sh, "/stats")
            print(f"  連線    ：OK（{health}）")
            print(f"  庫狀態  ：poses={stats.get('poses')} tags={stats.get('tags')} "
                  f"proposed={stats.get('proposed_tags')} creators={stats.get('creators')}")
        except SystemExit as e:
            print(f"  連線    ：✗ {e}")


def cmd_set(args) -> None:
    if args.backend == "local":
        path = Path(args.path).expanduser().resolve() if args.path else DEFAULT_LIBRARY_DIR
        save_config({"backend": "local", "local": {"path": str(path)}})
        path.mkdir(parents=True, exist_ok=True)
        print(f"已設為本機資料夾模式：圖庫在 {path}")
        return
    if args.backend == "selfhost":
        if not args.base_url:
            raise SystemExit("selfhost 需要 --base-url，例如 http://192.168.1.50:8000")
        cfg = {"backend": "selfhost",
               "selfhost": {"base_url": args.base_url.rstrip("/"), "token": args.token or ""}}
        save_config(cfg)
        # 立刻測一下連線（失敗只警告，不擋設定）
        try:
            health = _get_json(cfg["selfhost"], "/health")
            print(f"連線測試 OK：{health}")
        except SystemExit as e:
            print(f"⚠ 設定已存，但連線測試失敗：{e}")
        return
    raise SystemExit("--backend 只能是 local 或 selfhost")


def cmd_setup(args) -> None:
    """互動式（終端機）。Claude 端通常改用 set（先在對話裡問使用者再 set）。"""
    print("PosePlanner 第一次設定 — 選擇庫要存在哪：\n")
    print("  1) 本機資料夾（零安裝，庫和原圖都在這台電腦）")
    print("  2) 私有 DB（自架 server，原圖留在你網域內的機器）\n")
    choice = input("輸入 1 或 2：").strip()
    if choice == "1":
        path = input(f"圖庫資料夾（Enter 用預設 {DEFAULT_LIBRARY_DIR}）：").strip()
        cmd_set(argparse.Namespace(backend="local", path=path or None))
    elif choice == "2":
        base_url = input("server 位址（如 http://192.168.1.50:8000）：").strip()
        token = input("Bearer token（server .env 的 POSEPLANNER_TOKEN，沒設就留空）：").strip()
        ns = argparse.Namespace(backend="selfhost", base_url=base_url, token=token)
        cmd_set(ns)
    else:
        raise SystemExit("沒有有效選擇，未變更設定。")


def _read_manifest(path: Path) -> list[dict]:
    entries = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(entries, dict):
        entries = entries.get("poses") or entries.get("items") or [entries]
    if not isinstance(entries, list):
        raise SystemExit("manifest 應是 JSON 陣列。")
    return entries


def cmd_ingest(args) -> None:
    """selfhost：把 manifest 裡每張原圖 + metadata POST 到 server /images。"""
    sh = require_selfhost(load_config())
    manifest_path = Path(args.manifest).expanduser()
    if not manifest_path.exists():
        raise SystemExit(f"找不到 manifest：{manifest_path}")
    base = manifest_path.parent
    entries = _read_manifest(manifest_path)

    added = dup = errors = 0
    for entry in entries:
        img_field = entry.get("image")
        if not img_field:
            print("  ✗ 略過：缺 image 欄位"); errors += 1; continue
        src = Path(img_field).expanduser()
        if not src.is_absolute():
            src = base / src
        if not src.exists():
            print(f"  ✗ 找不到圖：{img_field}"); errors += 1; continue
        description = (entry.get("description") or "").strip()
        tags = entry.get("tags") or []
        if not description or not tags:
            print(f"  ✗ 略過 {src.name}：description / tags 不可空"); errors += 1; continue

        fields = {
            "description": description,
            "tags": json.dumps(tags, ensure_ascii=False),
            "source": entry.get("source") or src.name,
            "favorite": str(bool(entry.get("favorite"))).lower(),
        }
        if entry.get("creators"):
            fields["creators"] = json.dumps(entry["creators"], ensure_ascii=False)
        if entry.get("rating") is not None:
            fields["rating"] = str(entry["rating"])
        if entry.get("embedding"):
            fields["embedding"] = json.dumps(entry["embedding"])
            if entry.get("embedding_model"):
                fields["embedding_model"] = entry["embedding_model"]

        content = src.read_bytes()
        status, parsed = _post_multipart(sh, "/images", fields, [("file", src.name, content)])
        if status >= 400:
            print(f"  ✗ {src.name} 上傳失敗（{status}）：{parsed}"); errors += 1; continue
        state = parsed.get("status") if isinstance(parsed, dict) else None
        if state == "added":
            added += 1; print(f"  ＋ {src.name} → #{parsed.get('id')}")
        elif state == "dup":
            dup += 1; print(f"  ↻ 重複略過：{src.name}")
        else:
            errors += 1; print(f"  ✗ {src.name}：{parsed}")

    print(f"\n入庫完成（私有 DB）：+{added} 張，重複 {dup}，失敗 {errors}。")
    print(f"  → server：{sh['base_url']}")


def cmd_image(args) -> None:
    """selfhost：單張原圖 + metadata 直接 POST（快速測試 / 手動）。"""
    sh = require_selfhost(load_config())
    src = Path(args.image).expanduser()
    if not src.exists():
        raise SystemExit(f"找不到圖：{src}")
    tags = []
    for kv in args.tag or []:
        if "=" not in kv:
            raise SystemExit(f"--tag 格式要 category=name，收到：{kv}")
        c, n = kv.split("=", 1)
        tags.append({"category": c, "name": n})
    if not args.description or not tags:
        raise SystemExit("需要 --description 與至少一個 --tag。")
    creators = []
    for kv in args.creator or []:
        if "=" in kv:
            name, role = kv.split("=", 1)
            creators.append({"name": name.strip(), "role": role.strip() or "creator"})
        else:
            creators.append({"name": kv.strip(), "role": "creator"})
    fields = {
        "description": args.description,
        "tags": json.dumps(tags, ensure_ascii=False),
        "source": args.source or src.name,
        "favorite": str(bool(args.favorite)).lower(),
    }
    if creators:
        fields["creators"] = json.dumps(creators, ensure_ascii=False)
    if args.rating is not None:
        fields["rating"] = str(args.rating)
    status, parsed = _post_multipart(sh, "/images", fields, [("file", src.name, src.read_bytes())])
    if status >= 400:
        raise SystemExit(f"上傳失敗（{status}）：{parsed}")
    print(f"OK：{parsed}")


def cmd_push(args) -> None:
    """遷移用：把舊版 Google Drive 模式留下的 fragment zip POST 到 selfhost /fragments。"""
    sh = require_selfhost(load_config())
    zip_path = Path(args.fragment).expanduser()
    if not zip_path.exists():
        raise SystemExit(f"找不到 fragment：{zip_path}")
    status, parsed = _post_multipart(sh, "/fragments", {}, [("file", zip_path.name, zip_path.read_bytes())])
    if status >= 400:
        raise SystemExit(f"上傳 fragment 失敗（{status}）：{parsed}")
    print(f"OK（已匯入私有 DB）：{parsed}")


def _parse_ids(chunks: list | None) -> list[int]:
    ids: list[int] = []
    for chunk in chunks or []:
        for tok in chunk.replace("，", ",").split(","):
            tok = tok.strip().lstrip("#")
            if not tok:
                continue
            if not tok.isdigit():
                raise SystemExit(f"--ids 只能是數字 id（逗號分隔），收到：{tok}")
            ids.append(int(tok))
    return ids


def cmd_delete(args) -> None:
    """selfhost：刪一或多張 pose。預設 dry-run（只列出將刪什麼），--confirm 才真的刪。"""
    sh = require_selfhost(load_config())
    ids = _parse_ids(args.ids)
    if not ids:
        raise SystemExit("請用 --ids 指定要刪哪幾張（搜尋表上的 #，逗號分隔）。")
    base = sh["base_url"].rstrip("/")

    # 先抓每張摘要供確認（找不到的就略過並提示）。
    targets: list[dict] = []
    for pid in ids:
        status, raw = _request("GET", f"{base}/poses/{pid}", headers=_auth_headers(sh))
        if status == 404:
            print(f"  ⚠ 找不到 #{pid}，略過"); continue
        if status >= 400:
            raise SystemExit(f"查 #{pid} 失敗（{status}）：{raw.decode(errors='ignore')[:200]}")
        try:
            targets.append(json.loads(raw.decode("utf-8")))
        except (json.JSONDecodeError, UnicodeDecodeError):
            print(f"  ⚠ #{pid} 回傳非預期，略過")
    if not targets:
        raise SystemExit("沒有可刪的目標。")

    print(f"\n將刪除 {len(targets)} 張（私有 DB：原圖 + metadata 永久移除）：")
    for t in targets:
        tag_vals = "、".join(tg.split(":", 1)[-1] for tg in t.get("tags", []))
        print(f"  • #{t['id']}  {(t.get('content_hash') or '')[:12]}  {(t.get('description') or '')[:40]}")
        if tag_vals:
            print(f"      tags: {tag_vals}")

    if not args.confirm:
        print("\n— 這是預覽（dry-run），還沒刪任何東西。")
        print("  請先把上面這些圖渲染給使用者確認；得到明確同意後，再加 --confirm 重跑。")
        return

    deleted = errors = 0
    for t in targets:
        status, raw = _request("DELETE", f"{base}/poses/{t['id']}", headers=_auth_headers(sh))
        if status >= 400:
            errors += 1; print(f"  ✗ 刪 #{t['id']} 失敗（{status}）：{raw.decode(errors='ignore')[:160]}")
        else:
            deleted += 1; print(f"  ✓ 已刪 #{t['id']}（{(t.get('content_hash') or '')[:8]}）")
    print(f"\n刪除完成（私有 DB）：成功 {deleted}，失敗 {errors}。")


def cmd_replace(args) -> None:
    """selfhost：原地換圖（PUT /poses/{id}/image）——pose 的 id 不變、不留空號。
    manifest 每筆要有 pose_id + image + description + tags（creators 選填；不給＝保留原本的）。
    source / favorite / rating / 入庫時間一律沿用原本那筆。預設 dry-run，--confirm 才真的換。"""
    sh = require_selfhost(load_config())
    manifest_path = Path(args.manifest).expanduser()
    if not manifest_path.exists():
        raise SystemExit(f"找不到 manifest：{manifest_path}")
    base_dir = manifest_path.parent
    base = sh["base_url"].rstrip("/")

    jobs: list[tuple[int, Path, dict]] = []
    for entry in _read_manifest(manifest_path):
        pid = entry.get("pose_id")
        img_field = entry.get("image")
        if not isinstance(pid, int) or not img_field:
            raise SystemExit(f"每筆都要有 pose_id（整數）與 image：{entry}")
        src = Path(img_field).expanduser()
        if not src.is_absolute():
            src = base_dir / src
        if not src.exists():
            raise SystemExit(f"找不到圖：{img_field}")
        if not (entry.get("description") or "").strip() or not entry.get("tags"):
            raise SystemExit(f"#{pid}：description / tags 不可空")
        jobs.append((pid, src, entry))
    if len({j[0] for j in jobs}) != len(jobs):
        raise SystemExit("manifest 裡有重複的 pose_id。")

    print(f"將原地換圖 {len(jobs)} 張（id 不變；舊原圖 + 舊縮圖會從 server 移除）：")
    for pid, src, entry in jobs:
        status, raw = _request("GET", f"{base}/poses/{pid}", headers=_auth_headers(sh))
        if status == 404:
            raise SystemExit(f"找不到 #{pid}，整批不執行。")
        if status >= 400:
            raise SystemExit(f"查 #{pid} 失敗（{status}）：{raw.decode(errors='ignore')[:200]}")
        cur = json.loads(raw.decode("utf-8"))
        print(f"  • #{pid}  {(cur.get('description') or '')[:28]}…  →  {src.name}")

    if not args.confirm:
        print("\n— 這是預覽（dry-run），還沒換任何東西。得到使用者明確同意後，再加 --confirm 重跑。")
        return

    done = errors = 0
    for pid, src, entry in jobs:
        fields = {
            "description": entry["description"].strip(),
            "tags": json.dumps(entry["tags"], ensure_ascii=False),
        }
        if isinstance(entry.get("creators"), list):
            fields["creators"] = json.dumps(entry["creators"], ensure_ascii=False)
        if entry.get("embedding"):
            fields["embedding"] = json.dumps(entry["embedding"])
            if entry.get("embedding_model"):
                fields["embedding_model"] = entry["embedding_model"]
        status, parsed = _post_multipart(sh, f"/poses/{pid}/image", fields,
                                         [("file", src.name, src.read_bytes())], method="PUT")
        if status >= 400:
            errors += 1; print(f"  ✗ #{pid} 換圖失敗（{status}）：{parsed}")
            if status == 405:
                raise SystemExit("server 還沒有 PUT /poses/{id}/image——請先把 server 更新到含這支 API 的版本。")
        else:
            done += 1; print(f"  ✓ #{pid} ← {src.name}")
    print(f"\n換圖完成（私有 DB）：成功 {done}，失敗 {errors}。")


def _md_cell(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def _fmt_creators(creators: list) -> str:
    """把創作者清單排成易讀字串，如 'model:小詩、photographer:阿攝'。"""
    return "、".join(f"{c.get('role') or 'creator'}:{c.get('name')}" for c in creators or [])


def cmd_search(args) -> None:
    """selfhost：對 server /search 粗篩候選；--table 印 Markdown 表（縮圖用 server URL）。"""
    sh = require_selfhost(load_config())
    params: list[tuple[str, str]] = []
    if args.query:
        params.append(("q", args.query))
    for kv in args.tag or []:
        params.append(("tag", kv))
    params.append(("limit", str(args.limit)))
    results = _get_json(sh, "/search", params)
    if not isinstance(results, list):
        raise SystemExit(f"server 回傳非預期：{results}")

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return

    base = sh["base_url"].rstrip("/")
    token = (sh.get("token") or "").strip()

    def media_url(rel: str) -> str:
        # 讀取端點有 token 時，縮圖網址要帶 ?t=<token>，對話裡的 <img> 才載得到
        url = f"{base}/{rel}"
        if token:
            url += "?t=" + urllib.parse.quote(token)
        return url

    if not results:
        print("（沒有符合的 pose）")
        return
    if args.table:
        print(f"找到 **{len(results)}** 張相關圖片（私有 DB）：\n")
        print("| 縮圖 | # | 描述 | 標籤 | 創作者 | 訊號 |")
        print("|---|---|---|---|---|---|")
        for r in results:
            thumb = r.get("thumbnail_path")
            cell = f"![#{r['id']}]({media_url(thumb)})" if thumb else "—"
            signals = []
            if r.get("favorite"):
                signals.append("★")
            if r.get("rating"):
                signals.append(f"{r['rating']}/5")
            tag_vals = [t.split(":", 1)[-1] for t in r.get("tags", [])]
            creators_cell = _md_cell(_fmt_creators(r.get("creators", []))) or "—"
            print(f"| {cell} | {r['id']} | {_md_cell(r['description'])} "
                  f"| {_md_cell('、'.join(tag_vals)) or '—'} | {creators_cell} "
                  f"| {_md_cell(' '.join(signals)) or '—'} |")
        print("\n> 以上是粗篩候選；請依使用者描述讀敘述做語意挑選，剔掉不貼近的。")
    else:
        print(f"找到 {len(results)} 筆候選（私有 DB）：\n")
        for r in results:
            head = f"#{r['id']}"
            if r.get("favorite"):
                head += "  ★"
            if r.get("rating"):
                head += f"  {r['rating']}/5"
            print(head)
            print(f"  {r['description']}")
            print(f"  tags: {'、'.join(r.get('tags', [])) or '（無）'}")
            if r.get("creators"):
                print(f"  創作者: {_fmt_creators(r['creators'])}")
            if r.get("thumbnail_path"):
                print(f"  thumb: {media_url(r['thumbnail_path'])}")
            print()
        print("→ 以上是粗篩候選；請依使用者的描述語意挑出最貼近的幾張。")


def main() -> None:
    p = argparse.ArgumentParser(description="PosePlanner 後端選擇與私有 DB 客戶端")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="看目前後端與連線狀態").set_defaults(func=cmd_status)
    sub.add_parser("setup", help="互動式選擇後端（終端機用）").set_defaults(func=cmd_setup)

    ps = sub.add_parser("set", help="設定後端（local / selfhost）")
    ps.add_argument("--backend", required=True, choices=list(BACKENDS))
    ps.add_argument("--path", help=f"local 圖庫資料夾（預設 {DEFAULT_LIBRARY_DIR}）")
    ps.add_argument("--base-url", help="selfhost server 位址，如 http://192.168.1.50:8000")
    ps.add_argument("--token", help="selfhost token：入庫端用『讀寫』token "
                    "（POSEPLANNER_TOKEN）；只搜尋的人用『唯讀』token（POSEPLANNER_READ_TOKEN）")
    ps.set_defaults(func=cmd_set)

    pin = sub.add_parser("ingest", help="selfhost：manifest 裡的原圖逐張 POST /images")
    pin.add_argument("--manifest", required=True)
    pin.set_defaults(func=cmd_ingest)

    pim = sub.add_parser("image", help="selfhost：單張原圖直接 POST /images")
    pim.add_argument("--image", required=True)
    pim.add_argument("--description", required=True)
    pim.add_argument("--tag", action="append", help="category=name，可重複")
    pim.add_argument("--creator", action="append",
                     help="創作者 name=role（role 如 model/photographer），可重複；只給 name 用預設角色")
    pim.add_argument("--source")
    pim.add_argument("--rating", type=int)
    pim.add_argument("--favorite", action="store_true")
    pim.set_defaults(func=cmd_image)

    pp = sub.add_parser("push", help="遷移用：把舊 Drive fragment zip POST 到 selfhost /fragments")
    pp.add_argument("--fragment", required=True)
    pp.set_defaults(func=cmd_push)

    pd = sub.add_parser("delete", help="selfhost：刪一或多張 pose（預設 dry-run，--confirm 才刪）")
    pd.add_argument("--ids", action="append", required=True,
                    help="要刪的 pose id（搜尋表上的 #，逗號分隔，可重複）")
    pd.add_argument("--confirm", action="store_true",
                    help="確認刪除：實際送 DELETE（沒給就只做 dry-run 預覽）")
    pd.set_defaults(func=cmd_delete)

    prp = sub.add_parser("replace", help="selfhost：原地換圖（id 不變、不留空號），預設 dry-run")
    prp.add_argument("--manifest", required=True,
                     help="JSON 陣列，每筆 {pose_id, image, description, tags[, creators]}")
    prp.add_argument("--confirm", action="store_true", help="真的執行（不加＝只預覽）")
    prp.set_defaults(func=cmd_replace)

    psr = sub.add_parser("search", help="selfhost：對 server /search 粗篩候選")
    psr.add_argument("query", nargs="?", default="")
    psr.add_argument("--tag", action="append", help="category=name，可重複（AND）")
    psr.add_argument("--limit", type=int, default=20)
    psr.add_argument("--json", action="store_true")
    psr.add_argument("--table", action="store_true", help="印 Markdown 表（含縮圖 URL）")
    psr.set_defaults(func=cmd_search)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
