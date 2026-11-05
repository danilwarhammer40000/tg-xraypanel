"""
Subscription publishing for the Xray backend (core/xray.py).

Instead of one raw vless:// link per user, every Xray client gets a secret
SUBSCRIPTION TOKEN. For each token this module writes a file

    <dir>/<token>            base64 of newline-separated vless:// links

(one link per CDN entry point, see "endpoints" below). The files are served
as /s/<token> by nginx on a separate subscription host and are delivered there
with rsync ("push"), so the subscription keeps working even when the VPN
server itself (its port 443 is usually taken) cannot host it.

Configuration lives in xray.json under "subscription" (so it rides along in
the bot's backup) and can be overridden by environment variables:

    {
      "domain":        "config.example.net",      # SUB_DOMAIN  (required to enable)
      "dir":           "/opt/xraypanel/data/sub-out",   # SUB_DIR  (optional)
      "push":          ["sub@host:/var/www/sub/s/"],     # SUB_PUSH (space separated)
      "endpoints": [
        {"label": "yandex",   "host": "cdn.example.net", "mode": "resolve"},
        {"label": "yandex-d", "host": "cdn.example.net", "mode": "domain"},
        {"label": "pool",     "host": "cdn.example.net", "mode": "1.2.3.4,5.6.7.8"}
      ],
      "max_ips": 2, "dns_resolvers": ["8.8.8.8", "1.1.1.1"], "ecs_subnets": [],
      "xmux": false, "uplink_get": false, "sess_key": "",
      "json": true,                                     # SUB_JSON_DIR / SUB_JSON_PUSH override the two below
      "json_dir":  "/opt/xraypanel/data/sub-json",      # optional
      "json_push": ["sub@host:/var/www/sub/json/"],     # optional: derived from "push" (".../s/" -> ".../json/")
      "direct": ["geosite:private", "domain:yandex.ru"],# optional: replaces the built-in list of RU domains
      "block_quic": true                                # optional: drop UDP/443 (QUIC) inside the profile
    }

Entry point modes: "domain" (the domain itself goes into the link), "resolve"
(CDN node IPs found with dig, last known IPs are reused if DNS is silent, the
domain is the last resort so an EMPTY subscription is never published) or a
fixed IPv4 / comma-separated list. Without "endpoints" a single entry built
from the server section of xray.json (edge_addr + domain) is used.

With "json": true the same publish() also writes, per client,

    <json_dir>/<token>.json  JSON array of FULL Xray configs for INCY (docs.incy.cc/full-xray-config):
                             "⚡ Авто" (leastLoad balancer + burstObservatory over all entry points)
                             followed by one config per entry point; RU domains go direct, UDP/443 is dropped.

The nginx of the subscription host serves it on /s/<token> to INCY only (User-Agent "INCY/…"),
other apps keep getting the base64 links (see sub-host/sub-https.conf.example). The JSON folder
is separate from <dir> on purpose: rsync --delete of <dir> would wipe foreign files in it.

Nothing here touches the Xray config; core/xray.py decides WHO gets a
subscription (`desired`) and calls publish().
"""
import base64
import json
import logging
import os
import re
import secrets
import subprocess
import tempfile
from collections import Counter
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

log = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
STATE_NAME = "xray_sub_state.json"


class SubscriptionError(RuntimeError):
    """Subscription files could not be delivered to the subscription host."""


# ---------------- tokens and settings ----------------

def new_token() -> str:
    return secrets.token_hex(16)


def valid_token(token) -> bool:
    return isinstance(token, str) and bool(TOKEN_RE.match(token))


def ensure_tokens(clients: Dict[str, Dict]) -> bool:
    """Gives every client that has a UUID but no valid token one. True if changed."""
    changed = False
    for client in clients.values():
        if client.get("uuid") and not valid_token(client.get("token")):
            client["token"] = new_token()
            changed = True
    return changed


def _split(value) -> List[str]:
    if isinstance(value, str):
        return value.split()
    return [str(v).strip() for v in (value or []) if str(v).strip()]


# Direct (not tunnelled) domains of the JSON profile; replaced by xray.json["subscription"]["direct"].
DEFAULT_DIRECT = (
    "geosite:private domain:mail.ru domain:imgsmail.ru domain:vk.ru domain:vk.com domain:userapi.com "
    "domain:vk-portal.net domain:cdn-vk.ru domain:ok.ru domain:okcdn.ru domain:yandex.ru domain:yandex.net "
    "domain:yandex.com domain:ya.ru domain:yastatic.net domain:auto.ru domain:kinopoisk.ru domain:ozon.ru "
    "domain:wildberries.ru domain:wb.ru domain:avito.ru domain:avito.st domain:sberbank.ru domain:sber.ru "
    "domain:vtb.ru domain:tbank.ru domain:cdn-tinkoff.ru domain:alfabank.ru domain:gosuslugi.ru domain:gov.ru "
    "domain:kremlin.ru domain:rzd.ru domain:tutu.ru domain:pochta.ru domain:2gis.com domain:2gis.ru "
    "domain:rutube.ru domain:dzen.ru domain:rbc.ru domain:rambler.ru domain:gazeta.ru domain:kp.ru "
    "domain:max.ru domain:t2.ru domain:lenta.ru domain:lemanapro.ru domain:ofd.ru"
).split()
AUTO_REMARK = "\u26a1 \u0410\u0432\u0442\u043e"          # "⚡ Авто"
AUTO_DESCRIPTION = "Сам выбирает лучший вход и уходит с упавшего"


def _derive_json_push(push: List[str]) -> List[str]:
    """".../s/" -> ".../json/" for every push target that ends in the subscription folder."""
    out = []
    for target in push:
        m = re.search(r"/s/?$", target)
        if m:
            out.append(target[:m.start()] + "/json/")
    return out


def sub_settings(sub: Optional[Dict], base_dir: str, environ=None) -> Dict:
    """Normalised settings: xray.json["subscription"] + env overrides."""
    environ = os.environ if environ is None else environ
    sub = sub if isinstance(sub, dict) else {}

    def env(name: str) -> str:
        return (environ.get(name) or "").strip()

    domain = env("SUB_DOMAIN") or str(sub.get("domain") or "").strip()
    directory = env("SUB_DIR") or str(sub.get("dir") or "").strip()
    push = _split(env("SUB_PUSH")) or _split(sub.get("push"))
    json_dir = env("SUB_JSON_DIR") or str(sub.get("json_dir") or "").strip()
    json_push = _split(env("SUB_JSON_PUSH")) or _split(sub.get("json_push")) or _derive_json_push(push)

    endpoints = []
    for ep in sub.get("endpoints") or []:
        if isinstance(ep, dict) and ep.get("label") and ep.get("host") and ep.get("mode"):
            endpoints.append({k: str(ep[k]).strip() for k in ("label", "host", "mode")})

    try:
        max_ips = max(1, int(sub.get("max_ips") or 2))
    except (TypeError, ValueError):
        max_ips = 2

    return {
        "enabled": bool(domain),
        "domain": domain,
        "dir": directory or os.path.join(base_dir, "sub-out"),
        "push": push,
        "endpoints": endpoints,
        "max_ips": max_ips,
        "dns_resolvers": _split(sub.get("dns_resolvers")) or ["8.8.8.8", "1.1.1.1"],
        "ecs_subnets": _split(sub.get("ecs_subnets")),
        "xmux": sub.get("xmux") is True,
        "uplink_get": sub.get("uplink_get") is True,
        "sess_key": str(sub.get("sess_key") or "").strip(),
        "json": sub.get("json") is True,
        "json_dir": json_dir or os.path.join(base_dir, "sub-json"),
        "json_push": json_push,
        "direct": _split(sub.get("direct")) or list(DEFAULT_DIRECT),
        "block_quic": sub.get("block_quic") is not False,
    }


def subscription_url(cfg: Dict, token: str) -> str:
    return f"https://{cfg['domain']}/s/{token}"


def join_url(cfg: Dict, token: str) -> str:
    """Page with one-tap buttons (join.html on the subscription host); the token stays in the #fragment."""
    return f"https://{cfg['domain']}/join.html#{token}"


# ---------------- link building ----------------

def build_extra(server: Dict, cfg: Dict) -> Dict:
    """The client-side XHTTP "extra" block. `server` is xray.settings()."""
    extra: Dict = {
        "scMaxEachPostBytes": 65536,
        "xPaddingObfsMode": True,
        "xPaddingKey": server["padding_key"],
        "xPaddingPlacement": server["padding_placement"],
    }
    if cfg["sess_key"]:
        extra.update({"sessionPlacement": "cookie", "sessionKey": cfg["sess_key"]})
    if cfg["xmux"]:
        extra["xmux"] = {"cMaxReuseTimes": "0", "maxConnections": "1", "hKeepAlivePeriod": 0,
                         "hMaxRequestTimes": "400-600", "hMaxReusableSecs": "120-180"}
    if cfg["uplink_get"]:
        extra.update({"uplinkHTTPMethod": "GET", "uplinkDataPlacement": "header",
                      "uplinkDataKey": "X-Upload-Token", "uplinkChunkSize": 4096,
                      "scMaxEachPostBytes": 16384, "scMinPostsIntervalMs": "10"})
    return extra


def make_link(xray_uuid: str, addr: str, host: str, server: Dict, extra: Dict, remark: str) -> str:
    q = lambda s: quote(str(s), safe="")  # noqa: E731
    return (
        f"vless://{xray_uuid}@{addr}:{server['port']}"
        f"?encryption={q(server['encryption'])}&security=tls&sni={host}&fp=chrome&alpn=h2"
        f"&type=xhttp&host={host}&path={q(server['path'])}&mode=packet-up"
        f"&extra={q(json.dumps(extra, separators=(',', ':')))}"
        f"#{q(remark)}"
    )


# ---------------- entry points ----------------

def _dig(host: str, resolver: str, subnet: Optional[str]) -> List[str]:
    cmd = ["dig", "+short", "+time=3", "+tries=1"]
    if subnet:
        cmd.append(f"+subnet={subnet}")
    cmd += [f"@{resolver}", "A", host]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    return [ln.strip() for ln in out.splitlines() if IPV4_RE.match(ln.strip())]


def _resolve(host: str, cfg: Dict, dig: Callable) -> List[str]:
    seen: Counter = Counter()
    for resolver in cfg["dns_resolvers"]:
        for subnet in (cfg["ecs_subnets"] or [None]):
            for ip in dig(host, resolver, subnet):
                seen[ip] += 1
    return [ip for ip, _ in seen.most_common()]


def default_endpoints(server: Dict) -> List[Dict]:
    """One entry from xray.json["server"] when no endpoints are configured."""
    return [{"label": "", "host": server["domain"], "mode": "literal:" + str(server["edge_addr"])}]


def resolve_endpoints(endpoints: List[Dict], cfg: Dict, state: Dict,
                      dig: Callable = _dig) -> Dict[str, List[Tuple[str, str]]]:
    """
    label -> [(remark suffix, address)]. Updates `state` (last known IPs per
    host) in place; the caller persists it.
    """
    addrs: Dict[str, List[Tuple[str, str]]] = {}
    for ep in endpoints:
        label, host, mode = ep["label"], ep["host"], ep["mode"]
        if mode.startswith("literal:"):
            addrs[label] = [("", mode[len("literal:"):])]
        elif mode == "domain":
            addrs[label] = [("dom", host)]
        elif mode == "resolve":
            ips = _resolve(host, cfg, dig)[:cfg["max_ips"]]
            if ips:
                state[host] = ips
            else:
                ips = list(state.get(host) or [])
                log.warning("subscription: DNS gave nothing for %s, using last known %s", host, ips)
            addrs[label] = [(f"ip{i + 1}", ip) for i, ip in enumerate(ips)] or [("dom", host)]
        elif all(IPV4_RE.match(x) for x in mode.split(",")):
            addrs[label] = [(f"ip{i + 1}", ip) for i, ip in enumerate(mode.split(","))]
        else:
            log.warning("subscription: unknown endpoint mode %r (label %s), skipped", mode, label)
    return addrs


def endpoint_entries(endpoints: List[Dict], addrs: Dict) -> List[Tuple[str, str, str]]:
    """[(remark, address, host)] in endpoint order; the remark is the name shown in the app."""
    entries = []
    for ep in endpoints:
        for suffix, addr in addrs.get(ep["label"], []):
            remark = "-".join(p for p in (ep["label"], suffix) if p) or "xray"
            entries.append((remark, addr, ep["host"]))
    return entries


def build_links(xray_uuid: str, endpoints: List[Dict], addrs: Dict, server: Dict, extra: Dict) -> List[str]:
    return [make_link(xray_uuid, addr, host, server, extra, remark)
            for remark, addr, host in endpoint_entries(endpoints, addrs)]


# ---------------- full Xray configs for INCY ----------------

def _proxy_outbound(tag: str, xray_uuid: str, addr: str, host: str, server: Dict, extra: Dict) -> Dict:
    # No "level" on purpose: the user then gets Xray's default policy, not the app's own one.
    return {
        "tag": tag, "protocol": "vless",
        "settings": {"vnext": [{"address": addr, "port": int(server["port"]),
                                "users": [{"id": xray_uuid, "encryption": server["encryption"]}]}]},
        "streamSettings": {
            "network": "xhttp", "security": "tls",
            "tlsSettings": {"serverName": host, "fingerprint": "firefox", "alpn": ["h2", "http/1.1"]},
            "xhttpSettings": {"path": server["path"], "host": host, "mode": "packet-up",
                              "extra": json.loads(json.dumps(extra))},
        },
    }


def _full_config(remarks: str, outbounds: List[Dict], auto: bool, cfg: Dict) -> Dict:
    sniffing = {"enabled": True, "destOverride": ["http", "tls", "quic"]}
    rules: List[Dict] = [{"type": "field", "ip": ["77.88.8.8/32"], "outboundTag": "direct"}]
    if cfg["direct"]:
        rules.append({"type": "field", "domain": list(cfg["direct"]), "outboundTag": "direct"})
    rules.append({"type": "field", "ip": ["geoip:private"], "outboundTag": "direct"})
    if cfg["block_quic"]:
        rules.append({"type": "field", "network": "udp", "port": "443", "outboundTag": "block"})
    last: Dict = {"type": "field", "network": "tcp,udp"}
    if auto:
        last["balancerTag"] = "auto"
    else:
        last["outboundTag"] = outbounds[0]["tag"]
    rules.append(last)

    routing: Dict = {"domainStrategy": "AsIs", "rules": rules}
    conf: Dict = {
        "remarks": remarks,
        "log": {"loglevel": "warning"},
        "stats": {},
        "inbounds": [
            {"tag": "socks", "protocol": "socks", "listen": "127.0.0.1", "port": 10808,
             "settings": {"udp": True, "auth": "noauth"}, "sniffing": sniffing},
            {"tag": "http", "protocol": "http", "listen": "127.0.0.1", "port": 10809,
             "settings": {"allowTransparent": False}, "sniffing": dict(sniffing)},
        ],
        "outbounds": outbounds + [{"tag": "direct", "protocol": "freedom"},
                                  {"tag": "block", "protocol": "blackhole"}],
        "routing": routing,
    }
    if auto:
        routing["balancers"] = [{
            "tag": "auto", "selector": ["proxy-"], "fallbackTag": outbounds[0]["tag"],
            "strategy": {"type": "leastLoad",
                         "settings": {"expected": 1, "tolerance": 0.25, "maxRTT": "2s"}}}]
        conf["burstObservatory"] = {
            "subjectSelector": ["proxy-"],
            "pingConfig": {"destination": "http://www.gstatic.com/generate_204",
                           "interval": "3m", "sampling": 5, "timeout": "3s"}}
        conf["meta"] = {"serverDescription": AUTO_DESCRIPTION}
    return conf


def build_full_configs(xray_uuid: str, entries: List[Tuple[str, str, str]], server: Dict,
                       extra: Dict, cfg: Dict) -> List[Dict]:
    """
    Array for INCY: "⚡ Авто" (only when there are 2+ entry points) and one config per entry point.
    Entry points are the same ones the vless:// links use, so both subscriptions always agree.
    """
    outbounds = [_proxy_outbound(f"proxy-{i + 1}", xray_uuid, addr, host, server, extra)
                 for i, (_, addr, host) in enumerate(entries)]
    if not outbounds:
        return []
    confs = []
    if len(outbounds) > 1:
        confs.append(_full_config(AUTO_REMARK, outbounds, True, cfg))
    for (remark, _, _), ob in zip(entries, outbounds):
        confs.append(_full_config(remark, [ob], False, cfg))
    return confs


def encode_body(links: List[str]) -> str:
    return base64.b64encode("\n".join(links).encode()).decode()


# ---------------- files ----------------

def _write_atomic(path: str, text: str, mode: int) -> None:
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _load_state(path: str) -> Dict:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _push_dir(src: str, targets: List[str], run: Callable) -> List[str]:
    errors = []
    for target in targets:
        try:
            result = run(
                ["rsync", "-a", "--delete", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10",
                 src.rstrip("/") + "/", target],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode != 0:
                errors.append(f"{target}: rsync код {result.returncode} {(result.stderr or '').strip()[-200:]}")
        except Exception as e:  # missing rsync, timeout, ...
            errors.append(f"{target}: {e}")
    return errors


def _push(cfg: Dict, run: Callable) -> List[str]:
    return _push_dir(cfg["dir"], cfg["push"], run)


def _json_name(token: str) -> str:
    return token + ".json"


def _publish_json(cfg: Dict, keep_tokens: Dict[str, List[Dict]], run: Callable) -> Tuple[int, int, List[str]]:
    """
    Writes <json_dir>/<token>.json for every token in `keep_tokens` (token -> configs), removes the
    .json files of everyone else and pushes the folder. Returns (written, removed, push errors).
    Disabled ("json": false) behaves as an empty `keep_tokens`: leftovers are cleaned up, but only
    if the folder exists, so a setup that never used it stays untouched.
    """
    directory = cfg["json_dir"]
    if not keep_tokens and not os.path.isdir(directory):
        return 0, 0, []
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o755)

    written = 0
    for token, confs in keep_tokens.items():
        body = json.dumps(confs, ensure_ascii=False, indent=2)
        path = os.path.join(directory, _json_name(token))
        try:
            with open(path, encoding="utf-8") as f:
                same = f.read() == body
        except OSError:
            same = False
        if not same:
            _write_atomic(path, body, 0o644)
            written += 1

    removed = 0
    for name in os.listdir(directory):
        if name.endswith(".json") and valid_token(name[:-5]) and name[:-5] not in keep_tokens:
            os.remove(os.path.join(directory, name))
            removed += 1

    errors = _push_dir(directory, cfg["json_push"], run)
    if not cfg["json_push"]:
        log.info("subscription: json files written to %s, no json_push target (not delivered anywhere)", directory)
    return written, removed, errors


def publish(clients: Dict[str, Dict], desired: Dict[str, str], server: Dict, sub: Optional[Dict],
            base_dir: str, *, dig: Callable = _dig, run: Callable = subprocess.run,
            environ=None) -> Dict:
    """
    Writes one file per client in `desired` (username -> uuid), deletes files
    of everyone else, then pushes the folder to the subscription host(s).

    Returns {"enabled", "written", "removed", "kept"} (plus "json_written" and "json_removed"
    when "json" is on). Raises SubscriptionError when files were written locally but a push failed.
    """
    cfg = sub_settings(sub, base_dir, environ)
    if not cfg["enabled"]:
        return {"enabled": False, "written": 0, "removed": 0, "kept": 0}

    endpoints = cfg["endpoints"] or default_endpoints(server)
    state_path = os.path.join(base_dir, STATE_NAME)
    state = _load_state(state_path)
    addrs = resolve_endpoints(endpoints, cfg, state, dig)
    extra = build_extra(server, cfg)

    os.makedirs(cfg["dir"], exist_ok=True)
    os.chmod(cfg["dir"], 0o755)

    entries = endpoint_entries(endpoints, addrs)
    json_keep: Dict[str, List[Dict]] = {}
    keep, written = set(), 0
    for username, xray_uuid in desired.items():
        token = (clients.get(username) or {}).get("token")
        if not valid_token(token):
            log.warning("subscription: %s has no valid token, skipped", username)
            continue
        links = build_links(xray_uuid, endpoints, addrs, server, extra)
        if not links:
            continue  # never publish an empty subscription
        if cfg["json"]:
            json_keep[token] = build_full_configs(xray_uuid, entries, server, extra, cfg)
        body = encode_body(links)
        path = os.path.join(cfg["dir"], token)
        try:
            with open(path) as f:
                same = f.read() == body
        except OSError:
            same = False
        if not same:
            _write_atomic(path, body, 0o644)
            written += 1
        keep.add(token)

    removed = 0
    for name in os.listdir(cfg["dir"]):
        if valid_token(name) and name not in keep:
            os.remove(os.path.join(cfg["dir"], name))
            removed += 1

    _write_atomic(state_path, json.dumps(state), 0o600)

    errors = _push(cfg, run)
    json_written, json_removed, json_errors = _publish_json(cfg, json_keep, run)
    errors += json_errors
    if errors:
        raise SubscriptionError("подписки не доставлены на хост: " + "; ".join(errors))
    log.info("subscription: %d written, %d removed, %d kept", written, removed, len(keep))
    result = {"enabled": True, "written": written, "removed": removed, "kept": len(keep)}
    if cfg["json"]:
        result.update({"json_written": json_written, "json_removed": json_removed})
    return result
