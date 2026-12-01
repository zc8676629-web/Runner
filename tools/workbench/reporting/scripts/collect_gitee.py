#!/usr/bin/env python3
"""Read-only Gitee enterprise export. Credentials remain in process memory."""

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener


def get_json(url, token):
    req = Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "User-Agent": "mcp-gitee-ent 0.2.3",
            "Accept": "application/json",
        },
        method="GET",
    )
    with NO_REDIRECT.open(req, timeout=30) as response:
        return json.load(response)


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Redirect rejected")


NO_REDIRECT = build_opener(RejectRedirect())


def collect(
    parent_url,
    enterprise_id,
    token,
    output_dir,
    fetch=get_json,
    *,
    image_fetch=None,
    image_filter=None,
):
    """完整读取父项和子项，分别核验分页、条目归属和图片。"""
    parsed = urlparse(parent_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not (parsed.hostname == "gitee.com" or parsed.hostname.endswith(".gitee.com"))
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Expected HTTPS Gitee parent URL")
    ident = parse_qs(parsed.query).get("issue", [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9]+", ident) or not str(enterprise_id).isdigit():
        raise ValueError("Explicit enterprise ID and parent issue query are required")
    base = f"https://api.gitee.com/enterprises/{enterprise_id}"
    parent = fetch(f"{base}/issues/{ident}?qt=ident", token)
    if parent.get("ident") != ident or not parent.get("id") or not parent.get("created_at"):
        raise ValueError("Parent identity/creation date missing")
    rows, pages, total = [], 0, None
    while total is None or pages * 100 < total:
        page = fetch(f"{base}/issues/{parent['id']}/children?page={pages + 1}&per_page=100", token)
        if total is None:
            total = page["total_count"]
            if type(total) is not int or not 0 <= total <= 100_000:
                raise ValueError("Invalid pagination count")
        if page["total_count"] != total:
            raise ValueError("Pagination total changed")
        batch = page["data"]
        if not isinstance(batch, list) or len(batch) != min(100, total - pages * 100):
            raise ValueError("Incomplete page")
        rows.extend(batch)
        pages += 1
    unique = {r["id"]: r for r in rows}
    if len(unique) != total:
        raise ValueError("Duplicate IDs or incomplete pagination; recollect")

    def detail(row):
        item = fetch(f"{base}/issues/{row['id']}", token)
        if item.get("id") != row["id"] or item.get("parent_id") != parent["id"]:
            raise ValueError("Child identity/parent mismatch")
        for key in ("ident", "title", "description", "issue_state"):
            if key not in item:
                raise ValueError("Incomplete child detail")
        item["url"] = parsed._replace(
            query=urlencode({"issue": item["ident"]}), fragment=""
        ).geturl()
        # Preserve Markdown verbatim; local mapping is separate.
        urls = re.findall(
            r'https://foruda\.gitee\.com/images/[^\s<>"\)]+', item.get("description") or ""
        )
        urls += re.findall(
            r'https://foruda\.gitee\.com/images/[^\s<>"\)]+', item.get("description_html") or ""
        )
        item["image_urls"] = list(dict.fromkeys(urls))
        return item

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        issues = list(pool.map(detail, unique.values()))
    if len({i["ident"] for i in issues}) != len(issues):
        raise ValueError("Duplicate issue identifier")
    images_dir = Path(output_dir) / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    image_map = {}
    from PIL import Image

    active = [item for item in issues if item.get("issue_state", {}).get("title") != "已取消"]
    if image_filter is not None:
        active = [item for item in active if image_filter(item)]
    for url in dict.fromkeys(u for i in active for u in i["image_urls"]):
        if urlparse(url).hostname != "foruda.gitee.com":
            raise ValueError("Invalid image host")
        if image_fetch is None:
            # Deliberately omit Authorization and reject redirects.
            with NO_REDIRECT.open(
                Request(url, headers={"User-Agent": "test-report-generator"}, method="GET"),
                timeout=30,
            ) as response:
                raw = response.read()
        else:
            raw = image_fetch(url)
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            ext = (im.format or "png").lower()
        path = images_dir / (hashlib.sha256(url.encode()).hexdigest() + "." + ext)
        path.write_bytes(raw)
        image_map[url] = {"path": str(path.resolve())}
    for item in issues:
        item["images"] = [
            {"source_url": u, "local_path": image_map[u]["path"]}
            for u in item["image_urls"]
            if u in image_map
        ]
    # No status filtering during collection; renderer excludes cancelled records.
    bugs = [
        i
        for i in issues
        if isinstance(i.get("issue_type"), dict)
        and (
            i["issue_type"].get("category") == "bug"
            or i["issue_type"].get("title") in ("缺陷", "Bug", "bug")
        )
    ]
    unknown = [
        i
        for i in issues
        if not isinstance(i.get("issue_type"), dict) or not i["issue_type"].get("title")
    ]
    if unknown:
        raise ValueError("Unknown work item type")
    return {
        "schemaVersion": "2.0.0",
        "sourceUrl": parent_url,
        "parent": {**parent, "url": parent_url},
        "issues": issues,
        "bugs": bugs,
        "metadata": {
            "complete": True,
            "capturedAt": datetime.now(timezone.utc).isoformat(),
            "atomicSnapshot": False,
            "transport": "python-rest",
        },
        "pagination": {
            "totalCount": total,
            "uniqueChildCount": len(unique),
            "pagesRead": pages,
            "perPage": 100,
        },
        "readAudit": {"transport": "python-rest", "methods": ["GET"]},
        "imageMap": image_map,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--parent-url", required=True)
    p.add_argument("--enterprise-id", required=True)
    p.add_argument("--output-dir", required=True)
    auth = p.add_mutually_exclusive_group(required=True)
    auth.add_argument(
        "--token-env", help="Name of existing token environment variable, never the token itself"
    )
    auth.add_argument("--keychain-service")
    p.add_argument("--keychain-account")
    a = p.parse_args()
    try:
        if a.token_env:
            token = os.environ.get(a.token_env, "").strip()
        else:
            command = ["security", "find-generic-password", "-s", a.keychain_service, "-w"]
            if a.keychain_account:
                command += ["-a", a.keychain_account]
            token = subprocess.run(
                command, capture_output=True, check=True, text=True
            ).stdout.strip()
        if not token:
            raise ValueError("Credential unavailable")
        out = Path(a.output_dir)
        out.mkdir(parents=True, exist_ok=True)
        if (out / "data.json").exists() or (out / "image-map.json").exists():
            raise ValueError("Use a fresh execution directory")
        data = collect(a.parent_url, a.enterprise_id, token, out)
        for name, value in [("data.json", data), ("image-map.json", data["imageMap"])]:
            with tempfile.NamedTemporaryFile("w", dir=out, delete=False, encoding="utf-8") as f:
                json.dump(value, f, ensure_ascii=False, indent=2)
                tmp = f.name
            os.replace(tmp, out / name)
        print(
            json.dumps(
                {
                    "complete": True,
                    "issues": len(data["issues"]),
                    "bugs": len(data["bugs"]),
                    "images": len(data["imageMap"]),
                }
            )
        )
    except Exception as error:
        # Do not print HTTP bodies, command output, headers or credentials.
        print(json.dumps({"complete": False, "errorType": type(error).__name__}))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
