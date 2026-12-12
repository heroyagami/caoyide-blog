#!/usr/bin/env python3
"""Sync Markdown articles from a Google Drive outbox folder into content/.

Phase 1 (default): download/export files, write to content/, record pending archive list.
Phase 2 (--archive): after the workflow has pushed successfully, move files into the
`synced` subfolder of the outbox so they are not processed again.

Filename rules (".md" suffix optional for Google Docs):
  daily__YYYY-MM-DD.md          -> content/daily/YYYY/MM/YYYY-MM-DD.md
  posts__YYYY-MM-DD-<slug>.md   -> content/posts/YYYY/MM/YYYY-MM-DD-<slug>.md
  hotspot__YYYY-MM-DD.md        -> content/hotspot-daily/YYYY/MM/YYYY-MM-DD.md

Env: GDRIVE_SERVICE_ACCOUNT_JSON (required), GDRIVE_OUTBOX_FOLDER_ID (required),
     DRIVE_PENDING_FILE (default: $RUNNER_TEMP or tmp / drive-pending.json)
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

ROOT = Path(__file__).resolve().parents[1]
SCOPES = ["https://www.googleapis.com/auth/drive"]
GDOC = "application/vnd.google-apps.document"
FOLDER = "application/vnd.google-apps.folder"
SYNCED_NAME = "synced"
MAX_BYTES = 500_000

RULES = [
    (re.compile(r"^daily__(\d{4})-(\d{2})-(\d{2})(?:\.md)?$"),
     lambda m, n: f"content/daily/{m[1]}/{m[2]}/{m[1]}-{m[2]}-{m[3]}.md"),
    (re.compile(r"^posts__((\d{4})-(\d{2})-\d{2}-[A-Za-z0-9][A-Za-z0-9_\-]*)(?:\.md)?$"),
     lambda m, n: f"content/posts/{m[2]}/{m[3]}/{m[1]}.md"),
    (re.compile(r"^hotspot__((\d{4})-(\d{2})-\d{2}(?:-[A-Za-z0-9][A-Za-z0-9_\-]*)?)(?:\.md)?$"),
     lambda m, n: f"content/hotspot-daily/{m[2]}/{m[3]}/{m[1]}.md"),
]


def pending_path() -> Path:
    default = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "drive-pending.json"
    return Path(os.environ.get("DRIVE_PENDING_FILE", default))


def service():
    info = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def map_name(name: str) -> str | None:
    for rx, fn in RULES:
        m = rx.match(name.strip())
        if m:
            return fn(m, name)
    return None


def clean(raw: bytes) -> str:
    text = raw.decode("utf-8-sig").replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    return text.strip("\n") + "\n"


def validate(rel: str, text: str) -> None:
    if len(text.encode()) > MAX_BYTES or len(text.strip()) < 50:
        raise ValueError("empty or oversized")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError("missing YAML front matter")
    fm = text[4:].split("\n---\n", 1)[0]
    for field in ("title", "date", "draft"):
        if not re.search(rf"(?m)^{field}:\s*\S+", fm):
            raise ValueError(f"front matter missing {field}")
    stem_date = re.match(r"\d{4}-\d{2}-\d{2}", Path(rel).stem).group(0)
    if stem_date not in re.search(r"(?m)^date:\s*(.+)$", fm).group(1):
        raise ValueError(f"front matter date does not match filename date {stem_date}")


def get_content(svc, f) -> str:
    if f["mimeType"] == GDOC:
        raw = svc.files().export(fileId=f["id"], mimeType="text/plain").execute()
    else:
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, svc.files().get_media(fileId=f["id"]))
        done = False
        while not done:
            _, done = dl.next_chunk()
        raw = buf.getvalue()
    return clean(raw)


def ensure_synced_folder(svc, folder_id: str) -> str:
    q = (f"'{folder_id}' in parents and name='{SYNCED_NAME}' and mimeType='{FOLDER}' and trashed=false")
    res = svc.files().list(q=q, fields="files(id)", supportsAllDrives=True,
                           includeItemsFromAllDrives=True).execute()
    if res["files"]:
        return res["files"][0]["id"]
    meta = {"name": SYNCED_NAME, "mimeType": FOLDER, "parents": [folder_id]}
    return svc.files().create(body=meta, fields="id", supportsAllDrives=True).execute()["id"]


def sync(svc, folder_id: str) -> int:
    q = f"'{folder_id}' in parents and mimeType!='{FOLDER}' and trashed=false"
    files, token = [], None
    while True:
        r = svc.files().list(q=q, fields="nextPageToken, files(id,name,mimeType)", pageToken=token,
                             supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        files += r["files"]
        token = r.get("nextPageToken")
        if not token:
            break

    pending, changed, errors = [], 0, 0
    for f in sorted(files, key=lambda x: x["name"]):
        rel = map_name(f["name"])
        if rel is None:
            print(f"SKIP  {f['name']}: name does not match any rule")
            continue
        if f["mimeType"] != GDOC and f["mimeType"] not in ("text/markdown", "text/plain", "application/octet-stream"):
            print(f"SKIP  {f['name']}: unsupported mimeType {f['mimeType']}")
            continue
        try:
            text = get_content(svc, f)
            validate(rel, text)
        except Exception as e:  # leave in outbox so it is retried / fixed
            print(f"ERROR {f['name']}: {e}")
            errors += 1
            continue
        dest = ROOT / rel
        old = dest.read_text(encoding="utf-8") if dest.exists() else None
        if old != text:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8", newline="\n")
            changed += 1
            print(f"WRITE {f['name']} -> {rel}")
        else:
            print(f"SAME  {f['name']} (already in repo)")
        pending.append({"id": f["id"], "name": f["name"], "path": rel})

    pending_path().write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"changed={'true' if changed else 'false'}\npending={len(pending)}\n")
    print(f"done: {changed} written, {len(pending)} to archive, {errors} errors")
    return 1 if errors and not pending else 0


def archive(svc, folder_id: str) -> int:
    p = pending_path()
    if not p.exists():
        print("nothing to archive")
        return 0
    items = json.loads(p.read_text(encoding="utf-8"))
    if not items:
        return 0
    synced = ensure_synced_folder(svc, folder_id)
    for it in items:
        svc.files().update(fileId=it["id"], addParents=synced, removeParents=folder_id,
                           fields="id", supportsAllDrives=True).execute()
        print(f"ARCHIVED {it['name']}")
    p.unlink()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", action="store_true", help="move processed files into synced/")
    args = ap.parse_args()
    folder_id = os.environ["GDRIVE_OUTBOX_FOLDER_ID"]
    svc = service()
    return archive(svc, folder_id) if args.archive else sync(svc, folder_id)


if __name__ == "__main__":
    sys.exit(main())
