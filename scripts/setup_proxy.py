#!/usr/bin/env python3
"""Start a local mihomo proxy from a Clash/mihomo subscription.

Controlled by repository variable PROXY_MODE (auto / residential / off).
The subscription URL itself comes from the PROXY_SUB_URL secret and is
never printed. On success PROXY_SERVER is written to $GITHUB_ENV so the
restart script (Chrome + Telegram requests) uses the proxy, while other
workflow steps (git push, run cleanup) stay direct.
"""

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import requests
import yaml

MIHOMO_VERSION = "v1.19.36"
MIHOMO_ASSET = "mihomo-linux-amd64-compatible-v1.19.36.gz"
MIHOMO_SHA256 = "fd5dffb1d8b3a9428fc63b42dc31c7620165cb46a76e0fe313eb1d41ef4d0f69"
MIHOMO_URL = (
    "https://github.com/MetaCubeX/mihomo/releases/download/"
    f"{MIHOMO_VERSION}/{MIHOMO_ASSET}"
)

WORKDIR = Path(os.environ.get("PROXY_WORKDIR", "/tmp/mihomo-proxy"))
MIXED_PORT = 7890
CONTROLLER = "127.0.0.1:9090"
PROXY_SERVER = f"http://127.0.0.1:{MIXED_PORT}"

GROUP_LANDING = "🏠 落地选择"
GROUP_SELECT = "🚀 节点选择"
GROUP_AUTO = "⚡ 自动选择"
GROUP_RESIDENTIAL_AUTO = "🏠 住宅自动"


def log(msg):
    print(f"[proxy] {msg}", flush=True)


def fail(msg):
    log(f"ERROR: {msg}")
    sys.exit(1)


def fetch_subscription(url):
    resp = requests.get(
        url,
        headers={"User-Agent": "clash-meta"},
        timeout=60,
    )
    resp.raise_for_status()
    doc = yaml.safe_load(resp.text)
    if not isinstance(doc, dict) or not doc.get("proxies"):
        fail("subscription is not a mihomo/Clash YAML with proxies")
    return doc


def build_config(doc, mode):
    proxies = doc["proxies"]
    groups = doc.get("proxy-groups") or []
    residential = [p["name"] for p in proxies if p.get("type") == "openvpn"]
    if mode == "residential" and not residential:
        fail("PROXY_MODE=residential but subscription has no openvpn nodes")
    if residential:
        # A selector group can only switch to one of its own members, so the
        # residential url-test group must be added to the landing group.
        for group in groups:
            if group.get("name") == GROUP_LANDING:
                members = group.get("proxies") or []
                if GROUP_RESIDENTIAL_AUTO not in members:
                    group["proxies"] = [GROUP_RESIDENTIAL_AUTO] + members
        groups = groups + [
            {
                "name": GROUP_RESIDENTIAL_AUTO,
                "type": "url-test",
                "proxies": residential,
                "url": "https://www.gstatic.com/generate_204",
                "interval": 150,
                "tolerance": 50,
                "lazy": False,
            }
        ]
    # Strip the subscription's rules / rule-providers / geo data: they need
    # extra downloads (GeoIP MMDB, rule sets) and send CN traffic direct.
    # Here everything from the restart script must go through the proxy.
    return {
        "mixed-port": MIXED_PORT,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "info",
        "ipv6": False,
        "unified-delay": True,
        "tcp-concurrent": True,
        "external-controller": CONTROLLER,
        "dns": {
            "enable": True,
            "ipv6": False,
            "enhanced-mode": "redir-host",
            "default-nameserver": ["8.8.8.8", "1.1.1.1"],
            "nameserver": [
                "https://dns.google/dns-query",
                "https://cloudflare-dns.com/dns-query",
            ],
            "proxy-server-nameserver": ["8.8.8.8", "1.1.1.1"],
        },
        "proxies": proxies,
        "proxy-groups": groups,
        "rules": [f"MATCH,{GROUP_LANDING}"],
    }


def download_mihomo():
    binary = WORKDIR / "mihomo"
    if binary.exists():
        return binary
    archive = WORKDIR / MIHOMO_ASSET
    log(f"downloading mihomo {MIHOMO_VERSION}")
    with requests.get(MIHOMO_URL, stream=True, timeout=180) as resp:
        resp.raise_for_status()
        with open(archive, "wb") as fh:
            shutil.copyfileobj(resp.raw, fh)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != MIHOMO_SHA256:
        fail(f"mihomo checksum mismatch: {digest}")
    with gzip.open(archive, "rb") as src, open(binary, "wb") as dst:
        shutil.copyfileobj(src, dst)
    binary.chmod(0o755)
    archive.unlink()
    return binary


def controller(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://{CONTROLLER}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def select_group(group, name):
    try:
        controller(
            "PUT",
            "/proxies/" + urllib.parse.quote(group),
            {"name": name},
        )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:300]
        fail(f"select {group} -> {name} failed: HTTP {exc.code} {body}")
    log(f"group {group} -> {re.sub(r'[0-9.:]+', '#', name)}")


def wait_egress(deadline_s=150):
    """Wait until traffic really leaves through the proxy; return masked IP."""
    proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}
    start = time.time()
    last_err = ""
    while time.time() - start < deadline_s:
        try:
            resp = requests.get(
                "https://api.ipify.org", proxies=proxies, timeout=20
            )
            ip = resp.text.strip()
            if resp.ok and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip):
                return re.sub(r"(\d+\.\d+)\..*", r"\1.*.*", ip)
            last_err = f"ipify HTTP {resp.status_code}"
        except Exception as exc:  # node still handshaking / url-test pending
            last_err = f"{type(exc).__name__}: {exc}"[:160]
        time.sleep(5)
    log_path = WORKDIR / "mihomo.log"
    if log_path.exists():
        tail = log_path.read_text(errors="replace").splitlines()[-30:]
        print("\n".join(re.sub(r"\b\d+\.\d+\.\d+\.\d+\b", "<ip>", l) for l in tail))
    fail(f"proxy egress not working after {deadline_s}s ({last_err})")


def main():
    mode = (os.environ.get("PROXY_MODE") or "residential").strip().lower()
    if mode in ("off", "warp"):
        log(f"PROXY_MODE={mode}, mihomo proxy disabled")
        return
    if mode not in ("auto", "residential"):
        fail(f"unknown PROXY_MODE={mode!r} (expected auto/residential/warp/off)")
    sub_url = os.environ.get("PROXY_SUB_URL", "").strip()
    if not sub_url:
        fail("PROXY_SUB_URL secret is not set")

    WORKDIR.mkdir(parents=True, exist_ok=True)
    doc = fetch_subscription(sub_url)
    config = build_config(doc, mode)
    config_path = WORKDIR / "config.yaml"
    with open(config_path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(config, fh, allow_unicode=True)
    config_path.chmod(0o600)
    log(
        f"subscription ok: {len(config['proxies'])} nodes, mode={mode}"
    )
    if os.environ.get("PROXY_CONFIG_ONLY") == "1":
        log(f"config written to {config_path} (config-only mode)")
        return

    binary = download_mihomo()
    test = subprocess.run(
        [str(binary), "-t", "-d", str(WORKDIR), "-f", str(config_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if test.returncode != 0:
        print((test.stdout + test.stderr)[-2000:])
        fail("mihomo config test failed")

    log_file = open(WORKDIR / "mihomo.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(binary), "-d", str(WORKDIR), "-f", str(config_path)],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    (WORKDIR / "mihomo.pid").write_text(str(proc.pid))

    for _ in range(30):
        if proc.poll() is not None:
            print((WORKDIR / "mihomo.log").read_text(errors="replace")[-2000:])
            fail(f"mihomo exited early with code {proc.returncode}")
        try:
            controller("GET", "/version")
            break
        except Exception:
            time.sleep(1)
    else:
        fail("mihomo controller did not come up")

    select_group(GROUP_SELECT, GROUP_AUTO)
    if mode == "residential":
        select_group(GROUP_LANDING, GROUP_RESIDENTIAL_AUTO)
    else:
        select_group(GROUP_LANDING, GROUP_SELECT)

    masked_ip = wait_egress()
    log(f"proxy egress ok, exit IP {masked_ip}")

    try:
        resp = requests.get(
            "https://wispbyte.com/",
            proxies={"http": PROXY_SERVER, "https": PROXY_SERVER},
            timeout=30,
        )
        log(f"wispbyte.com reachable via proxy: HTTP {resp.status_code}")
    except Exception as exc:
        fail(f"wispbyte.com not reachable via proxy: {exc}")

    # Turnstile widget script must load through the proxy, otherwise the
    # login page shows "Verification failed" even though the site opens.
    for url in (
        "https://challenges.cloudflare.com/turnstile/v0/api.js",
        "https://wispbyte.com/client",
    ):
        try:
            started = time.time()
            resp = requests.get(
                url,
                proxies={"http": PROXY_SERVER, "https": PROXY_SERVER},
                timeout=30,
            )
            log(
                f"check {url}: HTTP {resp.status_code}, "
                f"{len(resp.content)} bytes, {time.time() - started:.1f}s"
            )
        except Exception as exc:
            log(f"check {url}: FAILED {type(exc).__name__}: {exc}"[:220])

    github_env = os.environ.get("GITHUB_ENV")
    if github_env:
        with open(github_env, "a", encoding="utf-8") as fh:
            fh.write(f"PROXY_SERVER={PROXY_SERVER}\n")
            fh.write(f"PROXY_MODE_ACTIVE={mode}\n")
    log(f"PROXY_SERVER={PROXY_SERVER} exported for the restart script")


if __name__ == "__main__":
    main()
