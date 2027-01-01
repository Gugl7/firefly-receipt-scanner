"""
jö Bonus Club Nextcloud WebDAV folder poller.

Since jö Bonus Club has no public receipt API or web export, this polls a
Nextcloud folder over standard WebDAV (`PROPFIND` + `GET`) using Basic Auth
(username + Nextcloud App Password) and stages any new receipt files
(.pdf, .jpg, .jpeg, .png, .webp) atomically into `<queue_dir>/joe/`.
"""

import os
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
import xml.etree.ElementTree as ET

import httpx

from .common import AuthExpiredError, PollerDB, sha256_short, stage_bytes

SUPPORTED_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
_DAV_NS = {"d": "DAV:"}


def parse_webdav_propfind(xml_text: str, base_url: str) -> list[dict[str, str]]:
    """Parse a WebDAV PROPFIND (Depth: 1) XML response into downloadable receipt file entries."""
    root = ET.fromstring(xml_text)
    base_path = urlparse(base_url).path.rstrip("/")
    parsed_base = urlparse(base_url)
    origin = f"{parsed_base.scheme}://{parsed_base.netloc}"

    files: list[dict[str, str]] = []
    for resp in root.findall("d:response", _DAV_NS):
        href_el = resp.find("d:href", _DAV_NS)
        if href_el is None or not href_el.text:
            continue
        href = href_el.text.strip()
        decoded_path = unquote(urlparse(href).path).rstrip("/")
        # Skip the folder itself
        if decoded_path == unquote(base_path).rstrip("/"):
            continue

        # Skip sub-collections (directories)
        res_type = resp.find(".//d:resourcetype/d:collection", _DAV_NS)
        if res_type is not None:
            continue

        filename = os.path.basename(decoded_path)
        if not filename or filename.startswith("."):
            continue
        ext = os.path.splitext(filename)[1].lower()
        if ext not in SUPPORTED_EXTS:
            continue

        etag_el = resp.find(".//d:getetag", _DAV_NS)
        etag = (etag_el.text or "").strip().strip('"') if etag_el is not None else ""
        size_el = resp.find(".//d:getcontentlength", _DAV_NS)
        size = (size_el.text or "").strip() if size_el is not None else ""

        file_url = href if href.startswith("http") else urljoin(origin, href)
        files.append(
            {
                "url": file_url,
                "filename": filename,
                "etag": etag,
                "size": size,
                "path": decoded_path,
            }
        )

    return files


def poll_joe_nextcloud(
    db: PollerDB,
    queue_dir: str,
    webdav_url: str,
    username: str,
    password: str,
    delete_after_queue: bool = False,
) -> int:
    """Poll a Nextcloud WebDAV folder and stage new receipts into <queue_dir>/joe/."""
    url = (webdav_url or "").strip().rstrip("/") + "/"
    if not webdav_url or not webdav_url.strip() or not username or not password:
        os.makedirs(os.path.join(queue_dir, "joe"), exist_ok=True)
        print(f"[joe] Nextcloud WebDAV not configured; watching local drop folder {os.path.join(queue_dir, 'joe')}.")
        return 0

    auth = (username.strip(), password.strip())
    propfind_body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:propfind xmlns:d="DAV:">'
        "<d:prop><d:resourcetype/><d:getetag/><d:getcontentlength/></d:prop>"
        "</d:propfind>"
    )

    queued = 0
    with httpx.Client(auth=auth, timeout=30.0, follow_redirects=True) as client:
        resp = client.request(
            "PROPFIND",
            url,
            headers={"Depth": "1", "Content-Type": "application/xml"},
            content=propfind_body,
        )
        if resp.status_code in (401, 403):
            raise AuthExpiredError(f"Nextcloud WebDAV authentication failed (HTTP {resp.status_code}). Check username/App Password.")
        if resp.status_code == 404:
            raise RuntimeError(f"Nextcloud WebDAV folder not found (HTTP 404): {url}")
        resp.raise_for_status()

        entries = parse_webdav_propfind(resp.text, url)
        for entry in entries:
            dedup_id = entry["etag"] or f"{entry['path']}|{entry['size']}"
            key = sha256_short(f"joe_nc|{dedup_id}")
            if db.is_seen("joe", key):
                continue

            dl = client.get(entry["url"])
            if dl.status_code in (401, 403):
                raise AuthExpiredError(f"Nextcloud download unauthorized (HTTP {dl.status_code}).")
            if not dl.is_success or not dl.content:
                print(f"[joe] Failed to download {entry['filename']} (HTTP {dl.status_code}); skipping.")
                continue

            safe_base = os.path.basename(entry["filename"]).replace(" ", "_")
            staged_name = f"joe_{key}_{safe_base}"
            stage_bytes(queue_dir, "joe", staged_name, dl.content)
            db.mark_seen("joe", key, staged_name)
            queued += 1

            if delete_after_queue:
                try:
                    del_resp = client.delete(entry["url"])
                    if del_resp.status_code >= 400:
                        print(f"[joe] Warning: queued {entry['filename']}, but DELETE returned HTTP {del_resp.status_code}")
                except Exception as e:
                    print(f"[joe] Warning: queued {entry['filename']}, but DELETE failed: {e}")

    return queued
