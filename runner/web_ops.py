"""A screenshot of a built site, so a page can be looked at after it deploys."""
import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse

import params as P
from registry import ToolError, tool

BLOCKED_NAMES = ("localhost", "localhost.localdomain", "metadata.google.internal", "metadata.goog")
_resolved = {}


def _is_public(host):
    """True only when every address behind the name is a public one."""
    host = (host or "").strip().lower().strip("[]")
    if not host or host in BLOCKED_NAMES:
        return False
    if host.endswith((".local", ".internal", ".localhost", ".home.arpa", ".lan", ".corp")):
        return False
    if host in _resolved:
        return _resolved[host]
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except Exception:
        _resolved[host] = False
        return False
    ok = True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            ok = False
            break
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified):
            ok = False
            break
    _resolved[host] = ok
    return ok


@tool("site_screenshot")
def site_screenshot(p, inputs, outdir):
    url = P.text(p, "url", None, 2000).strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ToolError("the address has to start with http:// or https://")
    if parsed.username or parsed.password:
        raise ToolError("that address carries a login; give a plain public address")
    if not _is_public(parsed.hostname):
        raise ToolError("that address is not a public site")
    width = int(P.num(p, "width", default=1280, lo=320, hi=2560, integer=True))
    height = int(P.num(p, "height", default=900, lo=320, hi=2000, integer=True))
    mobile = P.flag(p, "mobile", False)
    full_page = P.flag(p, "full_page", True)
    wait_ms = int(P.num(p, "wait_ms", default=1200, lo=0, hi=15000, integer=True))
    max_height = int(P.num(p, "max_height", default=6000, lo=400, hi=20000, integer=True))

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ToolError("the browser is not installed in this job")

    shots = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])

        def guard(route):
            # Every request the page makes is checked, not only the first one, so a
            # redirect or a subresource cannot reach a private address.
            try:
                target = urlparse(route.request.url)
            except Exception:
                route.abort()
                return
            if target.scheme not in ("http", "https") or not _is_public(target.hostname):
                route.abort()
                return
            route.continue_()

        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=2 if mobile else 1,
            is_mobile=mobile,
        )
        page = context.new_page()
        page.route("**/*", guard)
        try:
            page.goto(url, wait_until="networkidle", timeout=45_000)
        except Exception as e:  # noqa: BLE001
            browser.close()
            raise ToolError("could not load that page: %s" % str(e)[:200])
        page.wait_for_timeout(wait_ms)
        title = (page.title() or "")[:200]
        view = outdir / "viewport.png"
        page.screenshot(path=str(view))
        shots.append({"path": view, "name": "viewport.png", "mime": "image/png"})
        if full_page:
            measured = page.evaluate("document.body ? document.body.scrollHeight : 0")
            clip_h = max(400, min(int(measured or height), max_height))
            full = outdir / "full-page.png"
            page.screenshot(path=str(full), full_page=True,
                            clip={"x": 0, "y": 0, "width": width, "height": clip_h})
            shots.append({"path": full, "name": "full-page.png", "mime": "image/png"})
        context.close()
        browser.close()

    meta = {"url": url, "title": title, "viewport": "%dx%d" % (width, height), "mobile": mobile}
    for s in shots:
        meta[s["name"] + "_bytes"] = Path(s["path"]).stat().st_size
    return {"outputs": shots, "meta": meta}
