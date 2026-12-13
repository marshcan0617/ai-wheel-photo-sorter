#!/usr/bin/env python3
"""
AI Photo & Video Visual Sorter (100% Zero-Delete, Open-Source Ready)
- 真实多模态视觉 API 逐张看图/视频抽帧分类（兼容阿里云百炼 / 豆包 / 任意 OpenAI Vision 兼容接口）
- 支持断点续传：自动读写 _已整理/整理进度表.csv，中断后无缝接着跑
- 支持纯离线回放模式：直接读取已有 整理进度表.csv 重播飞轮动画（0 额外 API 费用）
- 严格 0 误删：全程无任何删除源文件调用，模糊/重复/异常统一隔离进 _Review_待复查隔离区
"""
import argparse
import base64
import csv
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

APP_DIR = Path(__file__).resolve().parent
THUMB_CACHE = APP_DIR / ".thumb_cache"
THUMB_CACHE.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".tiff"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}

DISCOVER_SYSTEM_PROMPT = """你是一个专业的个人相册与素材库整理专家。用户会发给你某个文件夹中均匀抽样的若干张缩略图。
请你完全依据这批真实画面中实际出现的内容主题，为该文件夹归纳出最精准的 6 个中文分类名称（画面里主要是什么，就归纳什么，绝不凭空编造未出现过的品类，也不套用任何固定预设模板）。

严格只输出一行合法 JSON（不要 markdown 代码块，不要任何多余解释）：
{"categories":["分类1","分类2","分类3","分类4","分类5","分类6"]}

规则：
1. 必须严格输出 6 个互不重叠、语义清晰、4到9个字的中文分类名，100% 来自抽样图片的真实内容；
2. 同类合并、异类分开，避免笼统模糊的大词；
3. 最后一个分类可设为“其他日常与随拍”作为兜底类，保证文件夹中剩余图片都有归宿。"""

VISION_SYSTEM_PROMPT = """你是一个严谨的相册与视频素材视觉分类助手。请仔细看用户发来的这张图片（或视频首帧），判断它的真实画面内容。

严格只返回一行合法 JSON（不要 markdown 代码块，不要多余解释）：
{"category":"中文分类名","is_blurry_or_bad":false,"summary":"10字以内真实画面描述"}

规则：
1. 优先从用户提供的「已有分类列表」中选择最贴合画面真实内容的一项（一字不差）；
2. 只有在用户明确提示「允许新增分类」且这张图的真实题材与已有分类完全不搭边（例如已有分类里完全没有美食/发票/宠物等对应大类）时，才允许新起一个 4 到 8 字的精准中文大类名；如果提示「已达分类上限」，则必须从已有分类列表中选最接近的一项；
3. 只有在画面严重模糊、黑屏、纯白过曝、完全看不清内容或明显误拍废片时，才把 is_blurry_or_bad 设为 true，并将 category 设为 "模糊与废片_待复查"；
4. 只输出纯 JSON 对象。"""


def file_md5_fast(path: Path) -> str:
    h = hashlib.md5()
    st = path.stat()
    h.update(str(st.st_size).encode())
    with open(path, "rb") as f:
        h.update(f.read(65536))
    return h.hexdigest()


def make_thumb(src: Path, max_dim: int = 240) -> Path:
    """生成图片或视频首帧的 JPEG 缩略图（macOS 原生 sips + qlmanage，不依赖第三方库，绝不改原文件）。"""
    ext = src.suffix.lower()
    st = src.stat()
    key = hashlib.md5(f"{src}:{st.st_size}:{st.st_mtime_ns}:{max_dim}".encode()).hexdigest()
    out = THUMB_CACHE / f"{key}.jpg"
    if out.exists() and out.stat().st_size > 0:
        return out

    if ext in IMAGE_EXTS:
        try:
            subprocess.run(
                ["sips", "-s", "format", "jpeg", "-Z", str(max_dim), str(src), "--out", str(out)],
                capture_output=True,
                timeout=10,
                check=False,
            )
            if out.exists() and out.stat().st_size > 0:
                return out
        except Exception:
            pass
        return src

    if ext in VIDEO_EXTS:
        tmp_dir = THUMB_CACHE / f"ql_{key}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(
                ["qlmanage", "-t", "-s", str(max_dim), "-o", str(tmp_dir), str(src)],
                capture_output=True,
                timeout=12,
                check=False,
            )
            pngs = list(tmp_dir.glob("*.png"))
            if pngs:
                subprocess.run(
                    ["sips", "-s", "format", "jpeg", str(pngs[0]), "--out", str(out)],
                    capture_output=True,
                    timeout=8,
                    check=False,
                )
        except Exception:
            pass
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if out.exists() and out.stat().st_size > 0:
            return out
    return src


def load_csv_progress(folder: Path) -> dict:
    """读取已有 _已整理/整理进度表.csv（用于断点续传或 0 费用重播飞轮）。"""
    csv_path = folder / "_已整理" / "整理进度表.csv"
    if not csv_path.exists():
        # 也兼容根目录直接放的 整理进度表.csv（路线 A 桌面 AI 生成）
        csv_path = folder / "整理进度表.csv"
    if not csv_path.exists():
        return {}
    done = {}
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                name = (row.get("原文件名") or row.get("文件名") or "").strip()
                if not name:
                    continue
                done[name] = {
                    "group": (row.get("分组") or "photo").strip(),
                    "category": (row.get("分类目录") or row.get("分类") or "未分类").strip(),
                    "summary": (row.get("画面描述") or "").strip(),
                    "status": (row.get("状态") or "已归类").strip(),
                }
    except Exception:
        pass
    return done


def save_csv_progress(folder: Path, records: list, batch_size: int = 50) -> Path:
    out_root = folder / "_已整理"
    out_root.mkdir(parents=True, exist_ok=True)
    csv_path = out_root / "整理进度表.csv"
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["批次", "序号", "原文件名", "分组", "分类目录", "画面描述", "状态"])
        for idx, rec in enumerate(records, 1):
            batch_no = (idx - 1) // batch_size + 1
            writer.writerow([
                f"第{batch_no}批",
                idx,
                rec["name"],
                rec["group"],
                rec["category"],
                rec.get("summary", ""),
                rec.get("status", "已识别"),
            ])
    return csv_path


def scan_folder(folder_str: str, limit: int = 500) -> dict:
    cleaned = folder_str.strip().strip('"').strip("'").replace("\\ ", " ")
    if not cleaned:
        raise ValueError("请先选择或粘贴本地文件夹路径")
    folder = Path(cleaned).expanduser().resolve()
    if not folder.exists() or not folder.is_dir():
        raise ValueError(f"文件夹不存在：{folder}")

    existing = load_csv_progress(folder)
    seen_hashes = {}
    items = []

    for entry in sorted(folder.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.is_dir():
            continue
        ext = entry.suffix.lower()
        if ext not in IMAGE_EXTS and ext not in VIDEO_EXTS:
            continue
        if len(items) >= limit:
            break

        media_type = "photo" if ext in IMAGE_EXTS else "video"
        st = entry.stat()
        size = st.st_size
        is_dup = False
        # 扫描阶段仅用文件大小+修改时间做极速去重，绝不触发坚果云/iCloud按需下载卡死
        sig = (size, int(st.st_mtime))
        if size > 0 and sig in seen_hashes:
            is_dup = True
        else:
            seen_hashes[sig] = entry.name

        prev = existing.get(entry.name)
        items.append({
            "index": len(items) + 1,
            "name": entry.name,
            "path": str(entry),
            "ext": ext,
            "size": size,
            "media_type": media_type,
            "is_duplicate": is_dup,
            "thumb_url": f"/api/thumb?path={urllib.parse.quote(str(entry))}",
            "classified": bool(prev),
            "group": prev["group"] if prev else ("review" if is_dup else media_type),
            "category": prev["category"] if prev else ("重复文件_待复查" if is_dup else ""),
            "summary": prev["summary"] if prev else ("检测到重复副本" if is_dup else ""),
        })

    return {
        "folder": str(folder),
        "total": len(items),
        "already_done": sum(1 for x in items if x["classified"]),
        "photo_count": sum(1 for x in items if x["media_type"] == "photo"),
        "video_count": sum(1 for x in items if x["media_type"] == "video"),
        "items": items,
    }


def discover_taxonomy(folder_str: str, media_type: str, api_base: str, api_key: str, model: str, sample_size: int = 12) -> list:
    """第一阶段：均匀抽样文件夹里的真实画面，让视觉 AI 为本文件夹定制专属 6 个中文分类（绝不套用死板预设）。"""
    cleaned = folder_str.strip().strip('"').strip("'").replace("\\ ", " ")
    folder = Path(cleaned).expanduser().resolve()
    exts = IMAGE_EXTS if media_type == "photo" else VIDEO_EXTS
    files = [p for p in sorted(folder.iterdir(), key=lambda x: x.name) if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in exts]
    if not files:
        return []

    step = max(1, len(files) // sample_size)
    samples = files[::step][:sample_size]
    content_parts = [
        {
            "type": "text",
            "text": f"以下是用户文件夹里均匀抽样的 {len(samples)} 个{'照片' if media_type == 'photo' else '视频首帧'}，请根据它们真实画面主题归纳出 6 个最精准、贴合该文件夹内容的中文分类名，只输出纯 JSON。",
        }
    ]
    for sp in samples:
        thumb = make_thumb(sp, max_dim=320)
        if thumb.exists() and thumb.stat().st_size > 100:
            b64 = base64.b64encode(thumb.read_bytes()).decode("ascii")
            content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    url = api_base.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"

    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 220,
        "messages": [
            {"role": "system", "content": DISCOVER_SYSTEM_PROMPT},
            {"role": "user", "content": content_parts},
        ],
    }
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=60) as resp:
            data = json.load(resp)
    except HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")[:240]
        raise RuntimeError(f"抽样归纳分类失败 HTTP {e.code}：{err_body}")
    except (URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"抽样归纳分类连接失败：{e}")

    content = data["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    m = re.search(r"\{[\s\S]*?\}", content)
    if not m:
        raise RuntimeError(f"抽样归纳返回格式异常：{content[:180]}")
    parsed = json.loads(m.group(0))
    cats = [str(c).strip().replace("/", "_")[:12] for c in parsed.get("categories", []) if str(c).strip()]
    return cats[:6]


def call_vision_api(path: Path, media_type: str, api_base: str, api_key: str, model: str, allowed_categories: list, max_categories: int = 9) -> dict:
    """第二阶段：锁定本文件夹专属分类表 + 允许遇到全新题材动态扩充（上限 9 类），调视觉模型逐张精准归类。"""
    thumb = make_thumb(path, max_dim=448)
    if not thumb.exists() or thumb.stat().st_size < 100:
        return {"group": "review", "category": "无法读取_待复查", "summary": "文件无法生成预览"}

    b64 = base64.b64encode(thumb.read_bytes()).decode("ascii")
    cat_list_str = "、".join(allowed_categories) if allowed_categories else "暂无"
    can_expand = len(allowed_categories) < max_categories
    expand_rule = (
        f"当前共 {len(allowed_categories)}/{max_categories} 个分类，【允许新增分类】：仅当画面属于已有分类完全装不下的全新题材时，可新起一个 4到8字精准中文大类。"
        if can_expand
        else f"当前已达 {max_categories} 个分类上限，【严禁新增分类】：必须从已有分类列表中选最贴合的一项（一字不差）。"
    )
    user_text = (
        f"这是{'一张照片' if media_type == 'photo' else '一段视频的画面首帧'}（文件名：{path.name}）。\n"
        f"已有分类列表：[{cat_list_str}]。\n"
        f"{expand_rule}\n"
        f"请仔细看真实画面内容并归类，只输出纯 JSON。"
    )

    url = api_base.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"

    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
    }

    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=45) as resp:
            data = json.load(resp)
    except HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        raise RuntimeError(f"视觉 API 返回 HTTP {e.code}：{err_body}")
    except (URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"视觉 API 网络超时或连接失败：{e}")

    content = ""
    try:
        content = data["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError(f"视觉 API 返回格式异常：{str(data)[:200]}")

    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    m = re.search(r"\{[\s\S]*?\}", content)
    if not m:
        return {"group": "review", "category": "不确定_待复查", "summary": content.strip()[:20]}
    try:
        parsed = json.loads(m.group(0))
    except Exception:
        return {"group": "review", "category": "不确定_待复查", "summary": "JSON解析异常"}

    is_bad = bool(parsed.get("is_blurry_or_bad", False))
    cat = str(parsed.get("category") or "其他素材").strip().replace("/", "_")[:14]
    summary = str(parsed.get("summary") or "").strip()[:30]
    group = "review" if (is_bad or "待复查" in cat or "模糊" in cat) else media_type
    return {"group": group, "category": cat, "summary": summary}


def execute_copy_archive(folder_str: str, items: list, batch_size: int = 50) -> dict:
    """安全复制归档到 _已整理/ 目录，并写出最终 整理进度表.csv（严格 0 误删）。"""
    folder = Path(folder_str).expanduser().resolve()
    out_root = folder / "_已整理"
    out_root.mkdir(parents=True, exist_ok=True)

    copied = 0
    saved_rows = []
    for idx, it in enumerate(items, 1):
        if not it.get("category"):
            continue
        src = Path(it["path"])
        if not src.exists():
            continue
        group = it.get("group", "photo")
        cat = str(it["category"]).replace("/", "_")
        if group == "review":
            target_dir = out_root / "_Review_待复查隔离区" / cat
        elif group == "video":
            target_dir = out_root / "02_视频分类" / cat
        else:
            target_dir = out_root / "01_照片分类" / cat
        target_dir.mkdir(parents=True, exist_ok=True)

        dst = target_dir / src.name
        if dst.exists():
            dst = target_dir / f"{src.stem}_{idx}{src.suffix}"
        shutil.copy2(src, dst)
        copied += 1
        saved_rows.append({
            "name": src.name,
            "group": group,
            "category": cat,
            "summary": it.get("summary", ""),
            "status": "已安全归档(原件未动)",
        })

    csv_path = save_csv_progress(folder, saved_rows, batch_size=batch_size)
    return {
        "ok": True,
        "copied": copied,
        "output_dir": str(out_root),
        "csv_path": str(csv_path),
        "deleted": 0,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            html = (APP_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/local-config":
            cfg_path = APP_DIR / ".local_config.json"
            if cfg_path.exists():
                try:
                    cfg = json.loads(cfg_path.read_text("utf-8"))
                    self.send_json({"ok": True, "config": cfg})
                    return
                except Exception:
                    pass
            self.send_json({"ok": True, "config": {}})
            return

        if parsed.path == "/api/thumb":
            qs = urllib.parse.parse_qs(parsed.query)
            p = Path(qs.get("path", [""])[0])
            if not p.exists() or not p.is_file():
                self.send_response(404)
                self.end_headers()
                return
            t = make_thumb(p, max_dim=220)
            mime, _ = mimetypes.guess_type(str(t))
            data = t.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime or "image/jpeg")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        try:
            if self.path == "/api/pick-folder":
                proc = subprocess.run(
                    [
                        "osascript",
                        "-e",
                        'tell application "System Events" to activate',
                        "-e",
                        'POSIX path of (choose folder with prompt "请选择要整理的照片/视频副本文件夹")',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                picked = (proc.stdout or "").strip()
                if proc.returncode != 0 or not picked:
                    self.send_json({"ok": False, "cancelled": True, "error": "已取消选择文件夹"})
                else:
                    self.send_json({"ok": True, "folder": picked.rstrip("/")})
                return

            if self.path == "/api/scan":
                res = scan_folder(body.get("folder", ""), int(body.get("limit", 500)))
                self.send_json({"ok": True, "data": res})
                return

            if self.path == "/api/discover-taxonomy":
                photo_cats = discover_taxonomy(
                    body.get("folder", ""),
                    "photo",
                    body["api_base"],
                    body["api_key"],
                    body["model"],
                    int(body.get("sample_size", 12)),
                )
                video_cats = discover_taxonomy(
                    body.get("folder", ""),
                    "video",
                    body["api_base"],
                    body["api_key"],
                    body["model"],
                    6,
                )
                self.send_json({"ok": True, "photo_categories": photo_cats, "video_categories": video_cats})
                return

            if self.path == "/api/clear-progress":
                cleaned = body.get("folder", "").strip().strip('"').strip("'").replace("\\ ", " ")
                folder = Path(cleaned).expanduser().resolve()
                for p in [folder / "_已整理" / "整理进度表.csv", folder / "整理进度表.csv"]:
                    if p.exists():
                        p.unlink()
                self.send_json({"ok": True})
                return

            if self.path == "/api/classify-one":
                p = Path(body["path"])
                if body.get("is_duplicate"):
                    res = {"group": "review", "category": "重复文件_待复查", "summary": "检测到重复副本，绝不自动删除"}
                elif p.stat().st_size < 1024:
                    res = {"group": "review", "category": "异常与极小文件", "summary": "体积过小，隔离待查"}
                else:
                    res = call_vision_api(
                        p,
                        body.get("media_type", "photo"),
                        body["api_base"],
                        body["api_key"],
                        body["model"],
                        body.get("allowed_categories", []),
                        int(body.get("max_categories", 9)),
                    )
                self.send_json({"ok": True, "data": res})
                return

            if self.path == "/api/save-progress":
                folder = Path(body["folder"]).expanduser().resolve()
                csv_path = save_csv_progress(folder, body.get("records", []), int(body.get("batch_size", 50)))
                self.send_json({"ok": True, "csv_path": str(csv_path)})
                return

            if self.path == "/api/execute":
                res = execute_copy_archive(body.get("folder", ""), body.get("items", []), int(body.get("batch_size", 50)))
                self.send_json(res)
                return
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)}, status=400)
            return

        self.send_response(404)
        self.end_headers()


def main():
    parser = argparse.ArgumentParser(description="AI 相册/视频自动归类与巨型胶片飞轮可视化工具")
    parser.add_argument("--port", type=int, default=53900)
    args = parser.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(json.dumps({"url": f"http://127.0.0.1:{args.port}", "status": "running"}, ensure_ascii=False), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
