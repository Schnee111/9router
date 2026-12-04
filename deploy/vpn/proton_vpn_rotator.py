#!/usr/bin/env python3
"""
WireGuard ProtonVPN Rotation Manager & Watchdog
Rotates protonvpn-proxy across available .conf files when the OpenCode egress reports a
dirty-IP FreeTierError (403) or the tunnel stops carrying traffic. A quota window
(FreeUsageLimitError 429) does NOT trigger rotation: it was measured to survive exit-IP
changes, so rotating only adds ~25s per switch and ends on an equally refused node.

2026-09-25 rework (root-cause fix):
  * BUG: test_opencode() used plain curl; OpenCode refuses its OpenSSL ClientHello with
    429 FreeUsageLimitError before checking quota/IP. That made every Proton node look
    rate-limited and rotate() churned through the whole pool.
    -> now: wreq-js probe runs inside 9router, matching the production TLS transport.
  * BUG: rotate() re-tested its own starting node as the last attempt.
    -> now: current node is probed first (early exit, zero churn), then every OTHER node.
  * BUG: redacted/placeholder keys (wg-CH-FREE-2 has "*****") were passed to docker.
    -> now: keys are validated and invalid configs are skipped (still kept in the list so
       current_state.json index mapping stays stable).
  * FreeUsageLimitError from a verified wreq-js probe now stops rotation; only a dirty-IP
    FreeTierError, transport error or dead tunnel can trigger a new exit IP.
  * bounded switches so one caller cannot churn the whole Proton config pool.
"""

import glob
import json
import os
import re
import subprocess
import sys
import time

CONFIG_DIR = os.environ.get("VPN_CONFIG_DIR", "/home/ubuntu/vpn-configs")
STATE_FILE = os.path.join(CONFIG_DIR, "current_state.json")
# Written by workspace/wg_egress_classify.py: per-config proof that the tunnel
# actually forwards TCP/443, not merely completes a handshake.
EGRESS_STATUS_FILE = os.path.join(CONFIG_DIR, "egress_status.json")
EGRESS_STALE_SECONDS = 24 * 3600
CONTAINER_NAME = "protonvpn-proxy"
# Verdicts a deep probe can return. Only `ok` means the node is usable end to end;
# `ip_blocked` (403 FreeTierError) is a dirty-exit-IP signal and the one case where a
# new IP is the correct cure. `rate_limited` is an upstream quota window that has been
# measured to survive exit-IP changes (four distinct Proton IPs, same window), so it
# must stop the rotation instead of driving it.
LANE_VERDICTS = ("ok", "rate_limited", "ip_blocked", "unreachable", "error", "unknown")
def _bounded_env_int(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, value))


# How many nodes a single /rotate call may try. The gateway calls /rotate on every
# OpenCode 429/403 and retries three times, so an unbounded loop turned one bad window
# into eight container recreates (~25s each) inside a single chat request.
MAX_SWITCHES_PER_REQUEST = _bounded_env_int("ROTATOR_MAX_SWITCHES", 2, 1, 8)
# A 429 may be bucketed by egress IP, so give one alternate exit a real-lane test.
# If that is also rate-limited, do not churn again for three minutes; the gateway's
# own 3 retries would otherwise rotate several Proton nodes in one request.
RATE_LIMIT_ROTATION_COOLDOWN_SECONDS = _bounded_env_int(
    "ROTATOR_RATE_LIMIT_COOLDOWN", 180, 0, 86400)
PROBE_MODEL = os.environ.get("OPENCODE_PROBE_MODEL", "deepseek-v4.1-flash-free")
# The deep probe must run on the lane's own transport: wreq-js is baked into the
# gateway image, so the rotator execs the probe there instead of curling (a plain
# curl ClientHello is refused with 429 before quota is even considered).
GATEWAY_CONTAINER = os.environ.get("OPENCODE_GATEWAY_CONTAINER", "9router")
LANE_PROBE_HOST = os.environ.get("LANE_PROBE_HOST", "/home/ubuntu/scripts/oc_lane_probe.js")
LANE_PROBE_CONTAINER = "/tmp/oc_lane_probe.js"
NETWORK_NAME = "9router_default"
LOCAL_PROXY_PORT = "28888"
# WireGuard keys are raw 32 bytes -> base64 is 44 chars ending in a SINGLE "="
# (32 % 3 == 2). The previous pattern demanded "==" and therefore flagged all 23
# configs invalid, making rotate() bail out in 11ms without ever probing a node.
# The redacted placeholder in wg-CH-FREE-2 ("*****", len 5) still fails to match.
BASE6444 = re.compile(r"[A-Za-z0-9+/]{43}=")


def load_configs():
    """Return ALL configs in stable sorted order (index == current_state.json index).

    Each entry gains a 'valid' flag so callers can skip redacted/placeholder keys without
    shifting indices.
    """
    configs = []
    files = sorted(glob.glob(os.path.join(CONFIG_DIR, "*.conf")))
    for f in files:
        with open(f, "r") as fp:
            content = fp.read()

        priv_m = re.search(r"PrivateKey\s*=\s*([^\s]+)", content)
        addr_m = re.search(r"Address\s*=\s*([^\s]+)", content)
        pub_m = re.search(r"PublicKey\s*=\s*([^\s]+)", content)
        end_m = re.search(r"Endpoint\s*=\s*([^\s:]+):(\d+)", content)
        srv_m = re.search(r"#\s*([A-Z]{2}-FREE#?\d+)", content)

        if priv_m and pub_m and end_m:
            server_name = srv_m.group(1).replace(" ", "") if srv_m else os.path.basename(f)
            priv = priv_m.group(1)
            pub = pub_m.group(1)
            valid = bool(BASE6444.match(priv) and BASE6444.match(pub))
            configs.append({
                "file": f,
                "server": server_name,
                "private_key": priv,
                "address": addr_m.group(1).split(",")[0] if addr_m else "10.2.0.2/32",
                "public_key": pub,
                "endpoint_ip": end_m.group(1),
                "endpoint_port": end_m.group(2),
                "valid": valid,
            })
    return configs


def get_current_index():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as fp:
                data = json.load(fp)
                return int(data.get("current_index", 0))
        except Exception:
            pass
    return 0


def save_current_index(idx, server_name):
    payload = {
        "current_index": idx,
        "server": server_name,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    temp = f"{STATE_FILE}.{os.getpid()}.tmp"
    try:
        with open(temp, "w") as fp:
            json.dump(payload, fp, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp, STATE_FILE)
    finally:
        try:
            os.remove(temp)
        except FileNotFoundError:
            pass


# Cooldown marker for quota-shaped rotations. Kept in its own file because
# save_current_index() rewrites state wholesale and would drop a nested key.
RATE_LIMIT_MARKER = os.path.join(CONFIG_DIR, "rate_limit_rotation.json")


def get_last_rate_limit_rotation():
    try:
        with open(RATE_LIMIT_MARKER, "r") as fp:
            return float(json.load(fp).get("at") or 0)
    except Exception:
        return 0.0


def save_last_rate_limit_rotation():
    temp = f"{RATE_LIMIT_MARKER}.{os.getpid()}.tmp"
    try:
        payload = {"at": time.time(),
                   "at_human": time.strftime("%Y-%m-%d %H:%M:%S")}
        with open(temp, "w") as fp:
            json.dump(payload, fp)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp, RATE_LIMIT_MARKER)
    except Exception as e:
        print(f"[!] cannot persist rate-limit cooldown: {e}")
    finally:
        try:
            os.remove(temp)
        except FileNotFoundError:
            pass


def clear_last_rate_limit_rotation():
    try:
        os.remove(RATE_LIMIT_MARKER)
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[!] cannot clear rate-limit cooldown: {e}")


def switch_to_config(cfg, idx):
    if not cfg.get("valid"):
        print(f"[-] Skipping {cfg['server']}: invalid/redacted key.")
        return False
    print(f"[*] Switching VPN to {cfg['server']} ({cfg['endpoint_ip']}:{cfg['endpoint_port']})...")
    subprocess.run(["sudo", "docker", "rm", "-f", CONTAINER_NAME],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    cmd = [
        "sudo", "docker", "run", "-d",
        # Without an explicit policy the recreated container defaults to
        # "no": a host reboot or Docker daemon restart would then leave the
        # egress dead while 9router keeps routing zen through it (fail-open
        # to the datacenter IP, which FreeUsageLimitError/429 then punishes).
        "--restart", "unless-stopped",
        "--name", CONTAINER_NAME,
        "--network", NETWORK_NAME,
        "--cap-add=NET_ADMIN",
        "--device=/dev/net/tun",
        "-p", f"127.0.0.1:{LOCAL_PROXY_PORT}:8888",
        "-e", "VPN_SERVICE_PROVIDER=custom",
        "-e", "VPN_TYPE=wireguard",
        "-e", f"WIREGUARD_PRIVATE_KEY={cfg['private_key']}",
        "-e", f"WIREGUARD_ADDRESSES={cfg['address']}",
        "-e", f"VPN_ENDPOINT_IP={cfg['endpoint_ip']}",
        "-e", f"VPN_ENDPOINT_PORT={cfg['endpoint_port']}",
        "-e", f"WIREGUARD_PUBLIC_KEY={cfg['public_key']}",
        "-e", "HTTPPROXY=on",
        "-e", "HTTPPROXY_STEALTH=on",
        # blocklist download is a non-essential DNS dependency during startup
        "-e", "BLOCK_MALICIOUS=off",
        "-e", "UPDATER_PERIOD=0",
        "--label", "shorekeeper.managed-by=proton-vpn-rotator",
        "--label", "shorekeeper.resource-class=egress-tunnel",
        # Proton free egress resets TCP 853, so gluetun's default DoT upstream can
        # never resolve -> startup check fails -> VPN restart loop -> egress dead.
        # Plaintext upstream: Proton's own in-tunnel resolver first, public fallback
        # (gluetun requires ip:port, a bare IP is rejected as "missing port").
        "-e", "DNS_UPSTREAM_RESOLVER_TYPE=plain",
        "-e", "DNS_UPSTREAM_PLAIN_ADDRESSES=10.2.0.1:53,1.1.1.1:53",
        # Healthcheck dials raw IPs on 443 -> no DNS needed, so a dead resolver can
        # never declare a working tunnel unhealthy.
        "-e", "HEALTH_TARGET_ADDRESSES=1.1.1.1:443,1.0.0.1:443",
        "-e", "HEALTH_RESTART_VPN=off",
        # PMTUD probing failed and reverted to 1320 anyway; pin it and skip the 6s
        # probe on every reconnect.
        "-e", "WIREGUARD_MTU=1320",
        "qmcgaw/gluetun:latest",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"[!] Error running container: {res.stderr}")
        return False

    # Fast-fail: Gluetun only needs ~5s with plain DNS to answer.
    for _ in range(8):
        time.sleep(1)
        chk = subprocess.run([
            "curl", "-s", "-x", f"http://127.0.0.1:{LOCAL_PROXY_PORT}",
            "--max-time", "2", "https://api.ipify.org?format=json",
        ], capture_output=True, text=True)
        if "ip" in chk.stdout:
            print(f"[+] VPN Connected! Public Egress IP: {chk.stdout.strip()}")
            save_current_index(idx, cfg["server"])
            return True

    print(f"[!] Timeout waiting for VPN connection on {cfg['server']}.")
    return False


def _install_lane_probe():
    """Copy the wreq probe into the gateway container (idempotent, cheap).

    The container's /tmp does not survive a recreate, so this runs before every
    deep probe instead of once at boot.
    """
    if not os.path.exists(LANE_PROBE_HOST):
        return False
    try:
        res = subprocess.run(
            ["sudo", "docker", "cp", LANE_PROBE_HOST, f"{GATEWAY_CONTAINER}:{LANE_PROBE_CONTAINER}"],
            capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        print("[!] timed out copying the lane probe into the gateway container")
        return False
    if res.returncode != 0:
        print(f"[!] unable to install lane probe: {(res.stderr or '').strip()[:120]}")
        return False
    return True


def probe_lane(model=PROBE_MODEL, timeout=60):
    """Deep probe with the transport the lane requires (wreq-js inside 9router).

    Returns 'ok' | 'rate_limited' | 'ip_blocked' | 'unreachable' | 'error' | 'unknown'.

    This is the only verdict worth rotating on. A plain-curl probe cannot answer
    'ok' at all: upstream refuses a non-BoringSSL ClientHello with
    429 FreeUsageLimitError before it looks at quota or IP reputation, which is
    how the old probe managed to report every node as rate_limited forever.
    """
    if not _install_lane_probe():
        print("[!] lane probe script unavailable; falling back to reachability only")
        return "unknown"
    try:
        res = subprocess.run(
            ["sudo", "docker", "exec", "-e", "NODE_PATH=/app/node_modules",
             GATEWAY_CONTAINER, "node", LANE_PROBE_CONTAINER, model],
            capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"[!] lane probe timed out after {timeout}s")
        return "unreachable"
    out = (res.stdout or "").strip().splitlines()
    for line in reversed(out):
        line = line.strip()
        if line.startswith("{"):
            try:
                verdict = json.loads(line).get("status") or "error"
            except Exception:
                continue
            return verdict if verdict in LANE_VERDICTS else "error"
    if res.returncode != 0:
        # The probe never ran (container gone, node module missing, exec denied).
        # That is a probe failure, not a verdict about the exit IP.
        print(f"[!] lane probe could not run (exit {res.returncode}): "
              f"{(res.stderr or '').strip()[:120]}")
        return "unknown"
    return "error"


def test_opencode(model=PROBE_MODEL):
    """Tunnel + upstream verdict for the current node (see probe_lane)."""
    if not health_ok():
        return "unreachable"
    return probe_lane(model)


def health_ok(timeout=8):
    """Cheap tunnel health: can the proxy fetch a public IP at all? (no OpenCode quota)

    api.ipify.org answers with a bare IPv4 (e.g. "138.199.22.101"), so the old
    `"ip" in stdout` check never matched and reported a healthy tunnel as dead.
    """
    try:
        res = subprocess.run([
            "curl", "-s", "-x", f"http://127.0.0.1:{LOCAL_PROXY_PORT}",
            "--max-time", str(timeout), "https://api.ipify.org",
        ], capture_output=True, text=True, timeout=timeout + 5)
        return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", (res.stdout or "").strip()))
    except Exception:
        return False


def load_egress_status():
    """Map conf basename -> raw record from the egress classifier.

    Returns {} when the file is absent so rotation degrades to the old
    try-everything order instead of refusing to run.
    """
    try:
        with open(EGRESS_STATUS_FILE, "r") as fp:
            raw = json.load(fp)
        return {k: v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        return {}


def _fresh(status_ts, now=None):
    """True if the classifier ran within EGRESS_STALE_SECONDS."""
    if not status_ts:
        return False
    try:
        stamp = time.mktime(time.strptime(status_ts, "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return False
    return ((now or time.time()) - stamp) < EGRESS_STALE_SECONDS


def rotate():
    configs = load_configs()
    if not configs:
        print("[!] No WireGuard configurations found in", CONFIG_DIR)
        return False

    current_idx = get_current_index()
    if not 0 <= current_idx < len(configs):
        current_idx = 0

    # A previous real-lane probe already confirmed an alternate exit is rate-limited.
    # Honor that short cooldown before spending another ~2s probing the current node;
    # the gateway calls /rotate up to three times per chat request.
    last_rotated = get_last_rate_limit_rotation()
    elapsed = time.time() - last_rotated if last_rotated else None
    if elapsed is not None and elapsed < RATE_LIMIT_ROTATION_COOLDOWN_SECONDS:
        remaining = int(RATE_LIMIT_ROTATION_COOLDOWN_SECONDS - elapsed)
        print(f"[i] rate-limit rotation cooldown active ({remaining}s left); no probe or churn.")
        return False

    # 1. Judge the node we are already on with the lane's own transport.
    cur = configs[current_idx]
    current_status = "unknown"
    if cur.get("valid"):
        current_status = test_opencode()
        print(f"[i] current node {cur['server']}: {current_status}")

        if current_status == "ok":
            print("[i] current node already serves the lane; nothing to rotate.")
            return True

        if current_status == "rate_limited":
            last_rotated = get_last_rate_limit_rotation()
            elapsed = time.time() - last_rotated if last_rotated else None
            if elapsed is not None and elapsed < RATE_LIMIT_ROTATION_COOLDOWN_SECONDS:
                remaining = int(RATE_LIMIT_ROTATION_COOLDOWN_SECONDS - elapsed)
                print(f"[i] rate-limit rotation cooldown active ({remaining}s left); no churn.")
                return False
            # FreeUsageLimitError may be bucketed by egress IP. Give one alternate
            # node a real lane probe; if it also hits 429, stop and cache the cooldown.
            print("[i] quota-shaped 429; probing one alternate exit before deciding.")

        if current_status == "unknown":
            # No verdict was possible (probe script missing, gateway container down,
            # docker exec blocked). An unjudged node is not evidence of a bad exit IP,
            # so keep it instead of churning tunnels on a blind guess.
            print("[i] lane probe unavailable (unknown); keeping the current node.")
            return False

        if current_status in ("unreachable", "error"):
            print("[i] tunnel is not carrying the lane; rotating.")
        elif current_status == "ip_blocked":
            print("[i] 403 FreeTierError (dirty exit IP); rotating for a clean one.")

    # 2. Candidates, ORDERED (never hard-excluded) by egress proof:
    #      tier 0 = classified EGRESS_OK, fresh -> try first
    #      tier 1 = unknown, stale, or dead-but-old verdict
    #      tier 2 = classified no-egress, fresh -> try LAST
    # No tier is ever dropped: Proton free nodes demonstrably flip between
    # healthy and dead across minutes (MX-FREE-10 went OK -> NO_EGRESS between
    # two runs minutes apart), so a hard 24h lockout would strand good nodes.
    # Ordering still saves the 25s switch timeout dead nodes would otherwise cost.
    egress = load_egress_status()
    now = time.time()
    tiers = [[], [], []]

    for idx in range(len(configs)):
        if idx == current_idx:
            continue
        cfg = configs[idx]
        if not cfg.get("valid"):
            print(f"[-] skipping {cfg['server']}: invalid key")
            continue

        rec = egress.get(os.path.basename(cfg["file"]))
        if rec is None:
            tiers[1].append((idx, cfg))              # never classified
        elif rec.get("ok"):
            tiers[0].append((idx, cfg))              # proven data path
        elif _fresh(rec.get("at"), now):
            tiers[2].append((idx, cfg))              # freshly seen dead
        else:
            tiers[1].append((idx, cfg))              # stale verdict, retry

    print(f"[i] egress tiers: {len(tiers[0])} proven / "
          f"{len(tiers[1])} unproven / {len(tiers[2])} dead-last")

    ordered = tiers[0] + tiers[1] + tiers[2]

    # On quota-shaped 429, test exactly one alternate exit. For tunnel failure or
    # 403 FreeTierError, use the normal bounded switch budget.
    switch_budget = min(len(ordered), 1 if current_status == "rate_limited" else MAX_SWITCHES_PER_REQUEST)
    switches = 0
    attempts = 0
    for idx, cfg in ordered:
        if attempts >= switch_budget:
            print(f"[i] attempt budget ({switch_budget}) spent; stopping.")
            break
        attempts += 1
        print(f"Trying config [{idx + 1}/{len(configs)}]: {cfg['server']}")
        if not switch_to_config(cfg, idx):
            continue
        switches += 1
        status = test_opencode()
        print(f"OpenCode test result on {cfg['server']}: {status}")
        if status == "ok":
            clear_last_rate_limit_rotation()
            print(f"[SUCCESS] Rotated to a node that serves the lane: {cfg['server']}")
            return True
        if status == "rate_limited":
            save_last_rate_limit_rotation()
            print(f"[i] {cfg['server']} is healthy but the quota window is closed; "
                  "keeping it and stopping for the cooldown period.")
            return False
        if status == "unknown":
            print(f"[i] verdict unknown on {cfg['server']}; keeping it and stopping.")
            return False
        print(f"[WARN] {cfg['server']} verdict {status}; trying next...")

    # switch_to_config() already persisted every successful switch, so current_state.json
    # names the node the container is actually running. Re-saving the starting index
    # would point the next rotation at a node that is no longer deployed.
    if switches == 0:
        print(f"[i] no switch performed; {cur['server']} remains the active node.")
    print("[!] No configuration reached an 'ok' verdict.")
    return False


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "rotate":
        sys.exit(0 if rotate() else 1)
    elif len(sys.argv) > 1 and sys.argv[1] == "health":
        ok = health_ok()
        print("healthy" if ok else "unhealthy")
        sys.exit(0 if ok else 1)
    elif len(sys.argv) > 1 and sys.argv[1] == "probe":
        print(test_opencode(sys.argv[2] if len(sys.argv) > 2 else PROBE_MODEL))
    elif len(sys.argv) > 1 and sys.argv[1] == "status":
        configs = load_configs()
        idx = get_current_index()
        print(f"Total configs: {len(configs)}")
        print(f"Current active config index: {idx} "
              f"({configs[idx]['server'] if idx < len(configs) else 'unknown'})")
        print(f"Valid configs: {sum(1 for c in configs if c['valid'])}/{len(configs)}")
        print(f"Tunnel health: {'healthy' if health_ok() else 'unhealthy'}")
        print(f"Lane probe (wreq via {GATEWAY_CONTAINER}): {test_opencode()}")
    else:
        status = test_opencode()
        print(f"Lane probe status: {status}")
        if status in ("unreachable", "error", "ip_blocked"):
            print("[*] Node cannot carry the lane; triggering rotation...")
            rotate()
        elif status == "rate_limited":
            print("[i] Upstream quota window closed; rotation would not help.")
