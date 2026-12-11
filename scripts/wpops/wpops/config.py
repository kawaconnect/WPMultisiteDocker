"""Configuration: repo paths, .env secrets, node config and the site inventory.

Files (all relative to the repo root, which is the directory holding
docker-compose.yml):

  .env                     CF_ACCOUNT_n_*, SMTP_*, WPOPS_*; secret values are op:// references
                           to 1Password, resolved at runtime (never returned by the API)
  config/wpops.json        this node: name, agent bind/port, backup schedule, retention, notify
  config/inventory.json    origins and sites (per node, gitignored; same file on every node)
  state/                   overrides.json, jobs/, audit.log, token hash, schedule state
  backups/<source>/<set>/  pulled backup sets
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_DIR = Path(os.environ.get("WPOPS_REPO_DIR") or Path(__file__).resolve().parents[3])
CONFIG_DIR = REPO_DIR / "config"
STATE_DIR = REPO_DIR / "state"
BACKUPS_DIR = REPO_DIR / "backups"
ENV_FILE = REPO_DIR / ".env"
NODE_CONFIG_FILE = CONFIG_DIR / "wpops.json"
INVENTORY_FILE = CONFIG_DIR / "inventory.json"



class ConfigError(Exception):
    pass


def _parse_env(path: Path) -> dict[str, str]:
    """Parse a docker-compose style .env (KEY=VALUE, optional quotes, # comments)."""
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key] = value
    return env


# ------------------------------------------------------------------ 1Password
#
# A .env value of the form op://<vault>/<item>/<field> is a 1Password secret
# reference. 1Password limits service accounts to a small number of reads per
# hour and per day, so references are NOT read on every command: one batched
# `op inject` call resolves every reference of this node's .env files into a
# root-only cache on tmpfs (CACHE_FILE; memory, cleared on reboot, never on
# disk). Every wpops process reads the cache. It is refilled only when a .env
# file changes, a reference is missing, or `wpops secrets refresh` runs. When
# 1Password cannot be reached, the cached values keep working and new attempts
# back off (BACKOFF_MIN doubling to BACKOFF_MAX), so nothing hammers the API.

OP_REF_PREFIX = "op://"
OP_TOKEN_FILE = Path(os.environ.get("WPOPS_OP_TOKEN_FILE") or "/etc/wpops/op-service-account-token")
OP_BIN = os.environ.get("WPOPS_OP_BIN") or "op"
RUNTIME_DIR = Path(os.environ.get("WPOPS_RUNTIME_DIR") or "/run/wpops")
BACKOFF_MIN = 600           # seconds after a failed read before the next automatic attempt
BACKOFF_MAX = 3600
_op_lock = threading.Lock()
_warned: set[str] = set()


class SecretError(ConfigError):
    """A 1Password reference could not be resolved."""


def is_op_ref(value: str) -> bool:
    return isinstance(value, str) and value.startswith(OP_REF_PREFIX)


def cache_dir() -> Path:
    return RUNTIME_DIR / "cache"


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _read_cache_json(name: str) -> dict[str, Any]:
    try:
        return json.loads((cache_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_cache_json(name: str, data: dict[str, Any]) -> None:
    d = _private_dir(cache_dir())
    _private_dir(RUNTIME_DIR)
    tmp = d / f".{name}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, d / name)


def load_cache() -> dict[str, Any]:
    """{"values": {ref: secret}, "sources": {env file: sha256}, "filled_at", "origin"}."""
    c = _read_cache_json("secrets.json")
    c.setdefault("values", {})
    c.setdefault("sources", {})
    return c


def backoff_state() -> dict[str, Any]:
    return _read_cache_json("backoff.json")


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def node_env_files() -> list[Path]:
    """The .env files whose references this node resolves: the root .env and
    every stacks/<name>/.env (not stacks/_removed)."""
    files = [ENV_FILE] if ENV_FILE.exists() else []
    stacks = REPO_DIR / "stacks"
    if stacks.is_dir():
        files += sorted(p for p in stacks.glob("*/.env") if not p.parent.name.startswith("_"))
    return files


def file_refs(path: Path) -> dict[str, str]:
    """KEY -> reference for the op:// values of a .env file."""
    return {k: v for k, v in _parse_env(path).items() if is_op_ref(v)}


def cache_fresh(path: Path, cache: dict[str, Any] | None = None) -> bool:
    cache = cache if cache is not None else load_cache()
    refs = set(file_refs(path).values())
    return (cache["sources"].get(str(path)) == _file_digest(path)
            and refs <= set(cache["values"]))


def _op_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OP_")}
    token = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN", "").strip()
    if not token:
        try:
            token = OP_TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SecretError(f"1Password: cannot read the service account token {OP_TOKEN_FILE}: "
                              f"{exc.strerror or exc}") from None
    if not token:
        raise SecretError(f"1Password: {OP_TOKEN_FILE} is empty")
    env["OP_SERVICE_ACCOUNT_TOKEN"] = token
    try:
        # op keeps its configuration here, which also works in the agent's sandbox.
        env["OP_CONFIG_DIR"] = str(_private_dir(_private_dir(RUNTIME_DIR) / "op"))
    except OSError:
        pass
    env["OP_CACHE"] = "false"
    return env


def _op_error(stderr: str) -> str:
    # op's messages name the reference, never its value; keep the last line only.
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    msg = (lines[-1] if lines else "unknown error")[:300]
    if "Too many requests" in msg or "rate-limit" in msg:
        msg += " (1Password rate limit; `op service-account ratelimit` shows when it resets)"
    return msg


def _op_read(refs: list[str]) -> dict[str, str]:
    """Resolve references with ONE `op inject` call (never one call per value)."""
    env = _op_env()
    marker = "@@wpops-op-value@@"   # op inject drops control characters
    template = "".join(f"{marker}{{{{ {r} }}}}\n" for r in refs)
    try:
        r = subprocess.run([OP_BIN, "inject"], input=template, env=env, capture_output=True,
                           text=True, timeout=120)
    except FileNotFoundError:
        raise SecretError(f"1Password: the op CLI ({OP_BIN}) is not installed") from None
    except subprocess.TimeoutExpired:
        raise SecretError("1Password: op inject timed out (is 1Password reachable?)") from None
    if r.returncode != 0:
        raise SecretError(f"1Password: {_op_error(r.stderr)}")
    parts = r.stdout.split(marker)[1:]
    if len(parts) != len(refs) or not all(p.endswith("\n") for p in parts):
        raise SecretError("1Password: unexpected op inject output (a value with a line break?)")
    return {ref: p[:-1] for ref, p in zip(refs, parts)}


def refresh_cache(files: list[Path] | None = None) -> dict[str, Any]:
    """Read every reference of this node's .env files from 1Password in one
    batched call and replace the cache. Raises SecretError (and records the
    failure for the backoff) when 1Password cannot be read."""
    files = files if files is not None else node_env_files()
    with _op_lock:
        refs_by_file = {p: file_refs(p) for p in files}
        wanted = sorted({r for refs in refs_by_file.values() for r in refs.values()})
        try:
            values = _op_read(wanted) if wanted else {}
        except SecretError as exc:
            b = backoff_state()
            failures = int(b.get("failures") or 0) + 1
            delay = min(BACKOFF_MAX, BACKOFF_MIN * 2 ** (failures - 1))
            _write_cache_json("backoff.json", {**b, "failures": failures, "error": str(exc),
                                               "failed_at": time.time(), "next_try": time.time() + delay})
            raise
        cache = {"values": values, "sources": {str(p): _file_digest(p) for p in files},
                 "filled_at": time.time(), "origin": "1password", "refs": len(wanted)}
        _write_cache_json("secrets.json", cache)
        b = backoff_state()
        _write_cache_json("backoff.json", {"alerted": False, "was_alerted": bool(b.get("alerted"))}
                          if b.get("alerted") else {})
        return {"files": len(files), "refs": len(wanted), "filled_at": cache["filled_at"]}


def _values_for(path: Path, refs: set[str]) -> tuple[dict[str, str], set[str]]:
    """Cached values for these references of `path`; refills the cache when it
    is stale (respecting the backoff). Returns (values, missing refs)."""
    cache = load_cache()
    if refs and not cache_fresh(path, cache):
        b = backoff_state()
        if time.time() >= float(b.get("next_try") or 0):
            try:
                refresh_cache()
                cache = load_cache()
            except SecretError as exc:
                _warn_once(str(exc))
        else:
            _warn_once(f"1Password: not retried before {time.strftime('%H:%M:%S', time.localtime(b['next_try']))} "
                       f"(last error: {b.get('error', '')[:200]}); using cached values")
    values = {r: cache["values"][r] for r in refs if r in cache["values"]}
    return values, refs - set(values)


def _warn_once(msg: str) -> None:
    if msg not in _warned:
        _warned.add(msg)
        print(f"warning: {msg}", file=sys.stderr)


def resolve_refs(refs: list[str] | set[str], path: Path = ENV_FILE) -> dict[str, str]:
    """Resolve references through the cache; SecretError if any is unavailable."""
    values, missing = _values_for(path, set(refs))
    if missing:
        raise SecretError(_missing_message(missing))
    return values


def _missing_message(missing: set[str]) -> str:
    b = backoff_state()
    why = f" (last error: {b['error']})" if b.get("error") else ""
    return (f"1Password: {len(missing)} secret(s) not available: {', '.join(sorted(missing))}{why}. "
            "Run `wpops secrets refresh` once 1Password is reachable.")


def load_env(path: Path = ENV_FILE, resolve: bool = True) -> dict[str, str]:
    """Parse a docker-compose style .env (KEY=VALUE, optional quotes, # comments).

    With resolve=True, op://... values are replaced by their secrets from the
    cache (see above). A secret that is not available at all is left out of the
    result with a warning, so callers that do not need it keep working (a
    failover needs only the Cloudflare tokens). resolve=False returns the
    references as written, for callers that only need non-secret keys."""
    env = _parse_env(path)
    if not resolve:
        return env
    refs = {v for v in env.values() if is_op_ref(v)}
    if not refs:
        return env
    values, missing = _values_for(path, refs)
    if missing:
        _warn_once(_missing_message(missing))
    return {k: values[v] if is_op_ref(v) else v for k, v in env.items()
            if not is_op_ref(v) or v in values}


def secret_env(path: Path, needed: set[str] | None = None) -> dict[str, str]:
    """The keys of a .env file that are 1Password references, resolved.

    Passed as process environment to `docker compose`, where it takes precedence
    over the file's op:// strings during interpolation. `needed` is the set of
    variables the compose files use (None: all); a needed secret that is not
    available raises SecretError instead of letting compose use the op:// text."""
    refs = file_refs(path)
    if not refs:
        return {}
    values, missing = _values_for(path, set(refs.values()))
    missing_keys = {k for k, r in refs.items() if r in missing and (needed is None or k in needed)}
    if missing_keys:
        raise SecretError(_missing_message({refs[k] for k in missing_keys}) +
                          f" Needed by compose: {', '.join(sorted(missing_keys))}.")
    return {k: values[r] for k, r in refs.items() if r in values}


# Cloudflare API base URL. CF_API_URL (environment, else .env) points wpops at
# a test double such as tests/e2e/fake_cloudflare.py; leave it unset in production.
CF_API = (os.environ.get("CF_API_URL") or load_env(resolve=False).get("CF_API_URL")
          or "https://api.cloudflare.com/client/v4").rstrip("/")


@dataclass
class CfAccount:
    index: int
    name: str
    account_id: str
    token: str
    standby: bool = False
    domains: list[str] = field(default_factory=list)


def cf_accounts(env: dict[str, str] | None = None) -> dict[str, CfAccount]:
    """CF_ACCOUNT_n_* from .env, keyed by account name."""
    env = env if env is not None else load_env()
    out: dict[str, CfAccount] = {}
    n = 1
    while env.get(f"CF_ACCOUNT_{n}_NAME"):
        name = env[f"CF_ACCOUNT_{n}_NAME"]
        out[name] = CfAccount(
            index=n,
            name=name,
            account_id=env.get(f"CF_ACCOUNT_{n}_ID", ""),
            token=env.get(f"CF_ACCOUNT_{n}_TOKEN", ""),
            standby=env.get(f"CF_ACCOUNT_{n}_STANDBY", "false").lower() == "true",
            domains=[d.strip() for d in env.get(f"CF_ACCOUNT_{n}_DOMAINS", "").split(",") if d.strip()],
        )
        n += 1
    return out


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc


NODE_DEFAULTS: dict[str, Any] = {
    # cloudflared transport: "" or "auto" (QUIC, falling back to HTTP/2), "http2" or "quic".
    # Use "http2" on nodes whose network drops idle UDP flows (QUIC connections keep timing out).
    "tunnels": {"protocol": ""},
    "node": "",                      # this node's origin name in the inventory (required)
    "agent": {
        "bind": ["127.0.0.1"],       # extra addresses are added at start (docker gateway)
        "port": 8787,
        "public_url": "",            # e.g. https://ops.standby.example.net (informational)
        "rate_limit_per_min": 120,
        # CF-Connecting-IP is believed only from these peers (CIDRs), e.g. the
        # docker network cloudflared sits on. Empty = always use the TCP peer.
        "trusted_proxies": [],
    },
    "backup": {
        "schedule": "weekly:sun:03:30",   # weekly:<day>:<HH:MM> | daily:<HH:MM> | off
        "retain_sets": 4,                 # per source, plus any set marked keep
        "sources": [],                    # names of origins with sync_api to pull from; [] = all
        "pull_timeout_min": 180,
        "max_set_gb": 50,
        "delete_on_source": True,         # remove a set we created on the source once verified here (or if the pull fails)                 # refuse to pull a set larger than this, whatever the source claims
        # File entities every pull asks the source for (plus the database) so the
        # set is complete regardless of the source's own SiteGuard settings.
        # Subset of plugins, themes, uploads, others, wpcore; [] = source defaults.
        "entities": ["plugins", "themes", "uploads", "others"],
        "auto_apply": False,              # never applied automatically unless true (per design)
        "paused": [],                     # sources temporarily skipped by scheduled pulls (e.g. while editing a standby copy); resume to re-enable
    },
    "disk": {
        "min_free_gb": 10,                # alert + refuse pulls/restores below this much free space
        "min_free_pct": 10,               # ... or below this percent free
        "paths": [],                      # extra paths to watch besides backups/ and each stack's data/
    },
    "notify": {
        "email_to": [],                   # [] = e-mail disabled on the node (the bot still e-mails)
        "email_from": "",
        "webhook_url": "",                # optional: POST JSON events here (the bot's /wpops/events)
        "repeat_window_seconds": 21600,   # a failover failure notice with the same key is e-mailed once in this window
    },
    "failover": {
        "default_to": "",                 # origin to use when a caller does not say --to
        "tunnel_service": "http://nginx:80",
        # Standby node: wp-cron stays stopped while the node holds no traffic.
        # true = failover apply starts wp-cron on each stack it switches to,
        # rollback stops it again once no domain of that stack is served here.
        "cron_follows_traffic": False,
        # Rollback starts the primary node's wp-cron through that node's agent
        # (POST /v1/cron/start) when a channel is set up here, per node origin:
        # {"<node>": {"token_file": "/etc/wpops/peer-<node>.token", "url": "..."}}.
        # token_file: that node's agent token (root only, never in the repo);
        # url: optional, default the inventory's agent URL. Without a channel the
        # rollback result lists primary_cron with the command to run there.
        "peer_agents": {},
    },
    # Admin gate: WordPress admin and login only after an Authentik outpost accepts the request
    # (docs/admin-gate.md). Per stack, the inventory flag `admin_gate` (true/false) overrides `default`.
    "admin_gate": {
        "enabled": False,                 # false = no stack is gated and existing gate files are removed
        "auth_url": "",                   # https://<Authentik host> whose embedded outpost answers forward auth
        "default": True,                  # managed stacks without their own flag: gated (true) or not (false)
        "check_interval_min": 10,         # the agent rewrites a missing or outdated gate file this often
    },
    "registry": {
        "enabled": True,                  # keep the site registry (GET /v1/registry) up to date
        "facts_interval_min": 360,        # WP/PHP/plugin versions, blogs and disk usage (WP-CLI, du)
        "health_timeout": 15,             # seconds per local health request
        # Give SiteGuard on each stack a node key so the agent can read its
        # health API: "auto" (node key; the site's own key is never replaced)
        # or "off" (direct HTTP checks only, or keys set with wpops siteguard enroll).
        "siteguard_enroll": "auto",
        "stale_after_min": 30,            # SiteGuard data older than this: ask for a fresh check
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def node_config() -> dict[str, Any]:
    cfg = _merge(NODE_DEFAULTS, _read_json(NODE_CONFIG_FILE, {}))
    if not cfg.get("node"):
        raise ConfigError(f"{NODE_CONFIG_FILE}: 'node' (this node's origin name) is required")
    return cfg


def save_node_config(cfg: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = NODE_CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, NODE_CONFIG_FILE)


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")


@dataclass
class Origin:
    name: str
    kind: str                                   # external | node
    targets: list[dict[str, str]] = field(default_factory=list)   # external: DNS records that mean "here"
    sync_api: str = ""                          # SiteGuard sync API base URL (https://site)
    agent: str = ""                             # node: agent URL for the bot
    standby_domain: str = ""                    # node: zone that carries its staging names
    staging_suffix: str = ""                    # node: label suffix of its staging names (default: node name)
    stacks: dict[str, dict[str, Any]] = field(default_factory=dict)   # node: name -> {path, mode, service}
    tunnels: dict[str, str] = field(default_factory=dict)             # node: cf account name -> tunnel id

    def suffix(self) -> str:
        return (self.staging_suffix or self.name).lower()

    def default_host(self, domain: str) -> str:
        """Default staging name of a site whose production domain is `domain`:
        domain without "www.", dots removed, "-<suffix>", in the standby zone.
        example-store.com on a node with suffix "node1" and standby domain
        standby.example.net -> examplestorecom-node1.standby.example.net."""
        if not self.standby_domain or not domain:
            return ""
        d = domain.lower().rstrip(".")
        if d.startswith("www."):
            d = d[4:]
        return f"{d.replace('.', '')}-{self.suffix()}.{self.standby_domain.lower().rstrip('.')}"

    def tunnel_target(self, account: str) -> str | None:
        tid = self.tunnels.get(account)
        return f"{tid}.cfargotunnel.com" if tid else None

    def matches_record(self, rec: dict[str, Any]) -> bool:
        """Does this DNS record point at this origin?"""
        rtype = rec.get("type", "").upper()
        content = rec.get("content", "").rstrip(".").lower()
        if self.kind == "node":
            return rtype == "CNAME" and content.endswith(".cfargotunnel.com") and \
                content.split(".")[0] in {t.lower() for t in self.tunnels.values()}
        for t in self.targets:
            if t.get("type", "").upper() == rtype and t.get("content", "").rstrip(".").lower() == content:
                return True
        return False


@dataclass
class Site:
    slug: str
    name: str
    primary: str
    cf_account: str
    domains: list[str]
    hosts: dict[str, dict[str, Any]]            # origin -> {host, stack?, blog_id?, site_host?, host_default?}
    failover_to: str = ""                       # preferred node for this site (optional)
    enabled: bool = True

    def host_on(self, origin: str) -> dict[str, Any] | None:
        return self.hosts.get(origin)

    def site_host_on(self, origin: str) -> str:
        """The hostname the stack's WordPress uses for itself (its siteurl) on `origin`.

        `host` is the name the node publishes the site under. When that is a
        staging name and WordPress keeps its production siteurl, the inventory
        sets `site_host` to the siteurl host and `host` is served as an alias."""
        h = self.hosts.get(origin) or {}
        return str(h.get("site_host") or h.get("host") or "").lower()


@dataclass
class BackupSource:
    name: str
    origin: str
    sync_api: str
    stack: str = ""


@dataclass
class Inventory:
    origins: dict[str, Origin]
    sites: list[Site]
    raw: dict[str, Any]
    backup_sources: dict[str, BackupSource] = field(default_factory=dict)

    def sources(self) -> dict[str, BackupSource]:
        sources = {n: BackupSource(n, n, o.sync_api) for n, o in self.origins.items() if o.sync_api}
        sources.update(self.backup_sources)
        return sources

    def site(self, slug: str) -> Site:
        for s in self.sites:
            if s.slug == slug:
                return s
        raise ConfigError(f"unknown site '{slug}'")

    def origin(self, name: str) -> Origin:
        try:
            return self.origins[name]
        except KeyError:
            raise ConfigError(f"unknown origin '{name}'") from None

    def site_for_domain(self, domain: str) -> Site | None:
        d = domain.lower().rstrip(".")
        for s in self.sites:
            if d in [x.lower() for x in s.domains]:
                return s
        return None

    def nodes(self) -> list[Origin]:
        return [o for o in self.origins.values() if o.kind == "node"]


def _checked_sync_api(origin: str, url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ConfigError(f"origin {origin}: sync_api must be https:// (got {url}); the sync key travels in a header")
    return url


def _validate_inventory(inv: Inventory) -> None:
    domains: set[str] = set()
    single_sites: set[tuple[str, str]] = set()
    for o in inv.origins.values():
        if o.kind not in ("node", "external"):
            raise ConfigError(f"origin '{o.name}': kind must be node or external")
        for name, st in o.stacks.items():
            if not _SLUG_RE.fullmatch(name) or st.get("mode", "multisite") not in ("single", "multisite"):
                raise ConfigError(f"origin '{o.name}': invalid stack name or mode: {name}")
            if not st.get("path") or not Path(st["path"]).is_absolute():
                raise ConfigError(f"stack '{name}': path must be absolute")
            if "admin_gate" in st and not isinstance(st["admin_gate"], bool):
                raise ConfigError(f"stack '{name}': admin_gate must be true or false")
        if o.staging_suffix and not _SLUG_RE.fullmatch(o.staging_suffix.lower()):
            raise ConfigError(f"origin '{o.name}': staging_suffix must be a lower-case slug")
        if o.standby_domain and not _HOST_RE.fullmatch(o.standby_domain.lower()):
            raise ConfigError(f"origin '{o.name}': invalid standby_domain '{o.standby_domain}'")
    for name, src in inv.backup_sources.items():
        if not _SLUG_RE.fullmatch(name) or name in inv.origins:
            raise ConfigError(f"backup source '{name}': use a unique slug distinct from origins")
        origin = inv.origin(src.origin)
        if src.stack and src.stack not in origin.stacks:
            raise ConfigError(f"backup source '{name}': unknown stack '{src.stack}'")
        if not src.sync_api:
            raise ConfigError(f"backup source '{name}': sync_api is required")
    seen: set[str] = set()
    published: dict[tuple[str, str], str] = {}
    for s in inv.sites:
        if not _SLUG_RE.match(s.slug):
            raise ConfigError(f"site slug '{s.slug}' is invalid")
        if s.slug in seen:
            raise ConfigError(f"duplicate site slug '{s.slug}'")
        seen.add(s.slug)
        if s.primary not in inv.origins:
            raise ConfigError(f"site '{s.slug}': primary origin '{s.primary}' is not defined")
        if s.failover_to and s.failover_to not in inv.origins:
            raise ConfigError(f"site '{s.slug}': failover_to origin '{s.failover_to}' is not defined")
        for d in s.domains:
            if not _HOST_RE.match(d.lower()):
                raise ConfigError(f"site '{s.slug}': domain '{d}' is invalid")
            if d in domains:
                raise ConfigError(f"domain '{d}' belongs to multiple sites")
            domains.add(d)
        for oname, h in s.hosts.items():
            if oname not in inv.origins:
                raise ConfigError(f"site '{s.slug}': hosts.{oname} is not a defined origin")
            o = inv.origins[oname]
            if o.kind == "node":
                stack = h.get("stack")
                if not stack or stack not in o.stacks:
                    raise ConfigError(f"site '{s.slug}': hosts.{oname}.stack '{stack}' is not a stack of node '{oname}'")
                if o.stacks[stack].get("mode", "multisite") == "multisite" and not h.get("blog_id"):
                    raise ConfigError(f"site '{s.slug}': hosts.{oname} needs blog_id (multisite stack)")
                if o.stacks[stack].get("mode", "multisite") == "single":
                    key = (oname, stack)
                    if key in single_sites:
                        raise ConfigError(f"single-site stack '{oname}/{stack}' has multiple sites")
                    single_sites.add(key)
                    if h.get("blog_id") not in (None, 1):
                        raise ConfigError(f"single-site stack '{stack}': blog_id must be omitted or 1")
                elif isinstance(h.get("blog_id"), bool) or not isinstance(h.get("blog_id"), int) or h['blog_id'] < 1:
                    raise ConfigError(f"site '{s.slug}': blog_id must be a positive integer")
            if not h.get("host"):
                raise ConfigError(f"site '{s.slug}': hosts.{oname}.host is required (node '{oname}' has no "
                                  "standby_domain to derive the default staging name from, or the site has no domains)")
            label = h['host'].lower().split(".")[0]
            if len(label) > 63:
                what = "default staging name" if h.get("host_default") else "host"
                raise ConfigError(f"site '{s.slug}': {what} label '{label}' is longer than 63 characters; "
                                  f"set hosts.{oname}.host explicitly")
            if not _HOST_RE.fullmatch(h['host'].lower()):
                raise ConfigError(f"site '{s.slug}': invalid host '{h['host']}'")
            if o.kind == "node":
                pkey = (oname, h['host'].lower())
                if pkey in published:
                    raise ConfigError(f"site '{s.slug}': host '{h['host']}' on '{oname}' collides with site "
                                      f"'{published[pkey]}'; set hosts.{oname}.host explicitly on one of them")
                published[pkey] = s.slug
            if h.get("site_host") is not None and not _HOST_RE.fullmatch(str(h['site_host']).lower()):
                raise ConfigError(f"site '{s.slug}': invalid site_host '{h['site_host']}'")


def _with_default_hosts(origins: dict[str, Origin], s: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Host entries of a site, with the default staging name filled in on nodes
    where the inventory gives none. The raw inventory is not changed, so an
    explicit `host` stays an override and a missing one follows the rule."""
    domains = [d.lower().rstrip(".") for d in s.get("domains", [])]
    out: dict[str, dict[str, Any]] = {}
    for oname, h in (s.get("hosts") or {}).items():
        h = dict(h) if isinstance(h, dict) else {}
        o = origins.get(oname)
        if not h.get("host") and o is not None and o.kind == "node" and domains:
            default = o.default_host(domains[0])
            if default:
                h["host"] = default
                h["host_default"] = True
        out[oname] = h
    return out


def load_inventory(path: Path = INVENTORY_FILE) -> Inventory:
    raw = _read_json(path, None)
    if raw is None:
        raise ConfigError(f"{path} not found; see config/inventory.example.json")
    origins: dict[str, Origin] = {}
    for name, o in (raw.get("origins") or {}).items():
        origins[name] = Origin(
            name=name,
            kind=o.get("kind", "external"),
            targets=o.get("targets", []),
            sync_api=_checked_sync_api(name, o.get("sync_api", "")),
            agent=o.get("agent", "").rstrip("/"),
            standby_domain=o.get("standby_domain", ""),
            staging_suffix=o.get("staging_suffix", ""),
            stacks=o.get("stacks", {}),
            tunnels=o.get("tunnels", {}),
        )
    sites = [
        Site(
            slug=s["slug"],
            name=s.get("name", s["slug"]),
            primary=s["primary"],
            cf_account=s["cf_account"],
            domains=[d.lower().rstrip(".") for d in s.get("domains", [])],
            hosts=_with_default_hosts(origins, s),
            failover_to=s.get("failover_to", ""),
            enabled=s.get("enabled", True),
        )
        for s in raw.get("sites", [])
    ]
    sources = {name: BackupSource(name, src['origin'], _checked_sync_api(name, src.get('sync_api', '')),
                                  src.get('stack', '')) for name, src in raw.get('backup_sources', {}).items()}
    inv = Inventory(origins=origins, sites=sites, raw=raw, backup_sources=sources)
    _validate_inventory(inv)
    return inv


def save_inventory(raw: dict[str, Any], path: Path | None = None) -> Inventory:
    """Validate and atomically replace the inventory. Raises ConfigError (and
    leaves the file untouched) when the new content is invalid."""
    path = path or INVENTORY_FILE
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    try:
        inv = load_inventory(tmp)
    except (ConfigError, KeyError, TypeError) as exc:
        tmp.replace(path.with_name(path.name + ".rejected"))
        raise ConfigError(f"inventory change rejected: {exc}") from None
    tmp.replace(path)
    return inv


def public_inventory(inv: Inventory) -> dict[str, Any]:
    """Inventory as returned by the API (no secrets are in it, but keep it explicit)."""
    return {
        "origins": {
            n: {
                "kind": o.kind, "targets": o.targets, "sync_api": bool(o.sync_api), "agent": o.agent,
                "standby_domain": o.standby_domain, "staging_suffix": o.suffix() if o.kind == "node" else "",
                "stacks": o.stacks, "tunnels": o.tunnels,
            } for n, o in inv.origins.items()
        },
        "backup_sources": {n: {"origin": src.origin, "stack": src.stack, "sync_api": bool(src.sync_api)}
                           for n, src in inv.sources().items()},
        "sites": [
            {
                "slug": s.slug, "name": s.name, "primary": s.primary, "cf_account": s.cf_account,
                "domains": s.domains, "hosts": s.hosts, "failover_to": s.failover_to, "enabled": s.enabled,
            } for s in inv.sites
        ],
    }
