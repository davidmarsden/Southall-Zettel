#!/usr/bin/env python3
"""Synchronise the Southall-Zettel post corpus from live Micro.blog via Micropub.

Existing exported posts keep their original front matter byte-for-byte; only the
post body is replaced when the live Micropub source differs. New live posts get
minimal compatible front matter so the research corpus can ingest them without
waiting for a manual Micro.blog export.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import yaml

ENDPOINT = "https://micro.blog/micropub"
PAGE_SIZE = 100
FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
DEFAULT_HOSTS = {"southallstories.uk", "www.southallstories.uk", "southall.micro.blog"}


def first(properties: dict, key: str, default=None):
    value = properties.get(key, default)
    if isinstance(value, list):
        return value[0] if value else default
    return value


def host_from_urlish(value: str) -> str:
    """Return a lowercase hostname for URL/hostname-shaped text, else empty."""
    value = value.strip()
    if not value:
        return ""
    candidate = value if "://" in value else f"https://{value}"
    try:
        return (urlparse(candidate).hostname or "").lower()
    except ValueError:
        return ""


def fetch_json(token: str, params: dict[str, object]) -> dict:
    query = urlencode(params)
    request = Request(
        f"{ENDPOINT}?{query}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "Southall-Zettel/1.0 (+https://southallstories.uk)",
        },
    )
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected Micropub response: root is not an object")
    return payload


def configured_destinations(token: str, allowed_hosts: set[str]) -> list[str]:
    """Return Micropub destination UIDs whose canonical or display host is allowed."""
    payload = fetch_json(token, {"q": "config"})
    destinations = payload.get("destination", [])
    if not isinstance(destinations, list):
        raise RuntimeError("Unexpected Micropub q=config response: destination is not a list")

    matches: list[str] = []
    available: list[str] = []
    for destination in destinations:
        if not isinstance(destination, dict):
            continue
        uid = str(destination.get("uid") or "").strip()
        name = str(destination.get("name") or "").strip()
        if not uid:
            continue

        uid_host = host_from_urlish(uid)
        name_host = host_from_urlish(name)
        available.append(f"{name or uid} [{uid}]")
        if uid_host in allowed_hosts or name_host in allowed_hosts:
            if uid not in matches:
                matches.append(uid)

    if not matches:
        detail = ", ".join(available) if available else "none returned"
        raise RuntimeError(
            f"No Micro.blog destination matched hosts {sorted(allowed_hosts)}; configured destinations: {detail}"
        )
    return matches


def fetch_page(token: str, destination: str, offset: int) -> list[dict]:
    payload = fetch_json(
        token,
        {
            "q": "source",
            "limit": PAGE_SIZE,
            "offset": offset,
            "mp-destination": destination,
        },
    )
    items = payload.get("items", [])
    if not isinstance(items, list):
        raise RuntimeError("Unexpected Micropub q=source response: items is not a list")
    return items


def live_posts(token: str, allowed_hosts: set[str]) -> list[dict]:
    result: list[dict] = []
    seen_urls: set[str] = set()

    for destination in configured_destinations(token, allowed_hosts):
        offset = 0
        while True:
            page = fetch_page(token, destination, offset)
            if not page:
                break
            for item in page:
                props = item.get("properties") or {}
                url = str(first(props, "url", "") or "")
                host = (urlparse(url).hostname or "").lower()
                status = str(first(props, "post-status", "published") or "published")
                key = url.rstrip("/")
                if host in allowed_hosts and status == "published" and key not in seen_urls:
                    result.append(item)
                    seen_urls.add(key)
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
    return result


def existing_index(repo: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    by_url: dict[str, Path] = {}
    by_uid: dict[str, Path] = {}
    for path in repo.glob("posts/**/*.md"):
        text = path.read_text(encoding="utf-8")
        match = FRONT_MATTER_RE.match(text)
        if not match:
            continue
        metadata = yaml.safe_load(match.group(1)) or {}
        url = str(metadata.get("url") or "")
        if url:
            by_url[url.rstrip("/")] = path
            if url.startswith("/"):
                by_url[("https://southallstories.uk" + url).rstrip("/")] = path
        guid = str(metadata.get("guid") or "")
        if guid:
            by_url[guid.rstrip("/")] = path
        post_id = metadata.get("post_id")
        if post_id is not None:
            by_uid[str(post_id)] = path
    return by_url, by_uid


def source_summary(item: dict) -> str:
    props = item.get("properties") or {}
    value = first(props, "summary", "")
    if isinstance(value, dict):
        value = value.get("value") or value.get("html") or ""
    return " ".join(str(value or "").split())


def with_summary(prefix: str, summary: str) -> str:
    """Set or replace the summary line in a front-matter block, leaving other lines untouched."""
    lines = prefix.split("\n")
    new_line = yaml.safe_dump({"summary": summary}, allow_unicode=True, width=100000).rstrip() if summary else None
    out, replaced = [], False
    skip_continuation = False
    for line in lines:
        if skip_continuation:
            if line.startswith((" ", "\t")):
                continue
            skip_continuation = False
        if line.startswith("summary:"):
            replaced = True
            skip_continuation = True
            if new_line:
                out.append(new_line)
            continue
        out.append(line)
    if not replaced and new_line:
        # insert before the closing '---' of the front matter
        for i in range(len(out) - 1, 0, -1):
            if out[i].strip() == "---":
                out.insert(i, new_line)
                break
    return "\n".join(out)


def source_body(item: dict) -> str:
    props = item.get("properties") or {}
    content = first(props, "content", "")
    if isinstance(content, dict):
        content = content.get("markdown") or content.get("html") or content.get("value") or ""
    return str(content or "").replace("\r\n", "\n").rstrip() + "\n"


def path_for_new_post(repo: Path, item: dict) -> Path:
    props = item.get("properties") or {}
    published = str(first(props, "published", "") or "")
    url = str(first(props, "url", "") or "")
    if published:
        dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
        year, month, day = dt.strftime("%Y"), dt.strftime("%m"), dt.strftime("%d")
    else:
        parts = [p for p in urlparse(url).path.split("/") if p]
        if len(parts) < 4 or not all(part.isdigit() for part in parts[:3]):
            raise RuntimeError(f"Cannot derive date for new post {url}")
        year, month, day = parts[:3]
    slug = [p for p in urlparse(url).path.split("/") if p]
    slug = slug[-1] if slug else f"post-{first(props, 'uid', 'unknown')}"
    return repo / "posts" / year / month / day / f"{slug}.md"


def new_post_text(item: dict) -> str:
    props = item.get("properties") or {}
    uid = first(props, "uid")
    title = str(first(props, "name", "") or "")
    published = str(first(props, "published", "") or "")
    url = str(first(props, "url", "") or "")
    parsed = urlparse(url)
    relative_url = parsed.path or url
    categories = props.get("category") or []
    if not isinstance(categories, list):
        categories = [categories]
    metadata = {
        "layout": "post",
        "title": title,
        "microblog": not bool(title),
        "post_id": uid,
        "date": published,
        "type": "post",
        "categories": [str(c) for c in categories if str(c).strip()],
        "url": relative_url,
    }
    summary = source_summary(item)
    if summary:
        metadata["summary"] = summary
    front = yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True).rstrip()
    return f"---\n{front}\n---\n{source_body(item)}"


def main() -> None:
    token = os.environ.get("MICROBLOG_TOKEN", "").strip()
    if not token:
        raise SystemExit("MICROBLOG_TOKEN is required")
    repo = Path.cwd()
    configured = os.environ.get("MICROBLOG_HOSTS", "")
    allowed_hosts = {h.strip().lower() for h in configured.split(",") if h.strip()} or DEFAULT_HOSTS

    posts = live_posts(token, allowed_hosts)
    if not posts:
        raise SystemExit(f"Micropub returned no published posts for {sorted(allowed_hosts)}; refusing to modify corpus")

    by_url, by_uid = existing_index(repo)
    updated = created = unchanged = 0
    seen_paths: set[Path] = set()

    for item in posts:
        props = item.get("properties") or {}
        uid = str(first(props, "uid", "") or "")
        url = str(first(props, "url", "") or "")
        path = by_uid.get(uid) if uid else None
        if path is None:
            path = by_url.get(url.rstrip("/"))
        if path is None:
            parsed = urlparse(url)
            path = by_url.get(parsed.path.rstrip("/"))

        if path is None:
            path = path_for_new_post(repo, item)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                raise RuntimeError(f"New-post path collision: {path}")
            path.write_text(new_post_text(item), encoding="utf-8")
            created += 1
            seen_paths.add(path)
            continue

        seen_paths.add(path)
        old = path.read_text(encoding="utf-8")
        match = FRONT_MATTER_RE.match(old)
        if not match:
            raise RuntimeError(f"Existing corpus post has no YAML front matter: {path}")
        prefix = old[:match.end()]
        live_summary = source_summary(item)
        current_summary = " ".join(str((yaml.safe_load(match.group(1)) or {}).get("summary") or "").split()) if match.groups() else None
        if live_summary and live_summary != current_summary:
            prefix = with_summary(prefix, live_summary)
        live_body = source_body(item)
        current_body = old[match.end():].replace("\r\n", "\n").rstrip() + "\n"
        if current_body == live_body and prefix == old[:match.end()]:
            unchanged += 1
            continue
        path.write_text(prefix + live_body, encoding="utf-8")
        updated += 1

    print(f"Micro.blog sync: {len(posts)} live posts; {updated} updated; {created} created; {unchanged} unchanged")
    print("Live deletions are intentionally not removed automatically; the corpus remains an archive.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Micro.blog sync failed: {exc}", file=sys.stderr)
        raise
