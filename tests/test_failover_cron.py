"""failover.cron_follows_traffic: wp-cron starts with traffic and stops after rollback."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "wpops"))
from wpops import failover  # noqa: E402


class FakeOrigin:
    stacks = {"shop": {"managed": True}, "legacy": {"managed": False}}


class FakeInv:
    def origin(self, name):
        return FakeOrigin()


class CronFollowsTraffic(unittest.TestCase):
    def run_cron(self, enabled, start, stacks):
        calls = []
        def fake_compose(origin, st, *args, **kw):
            calls.append((st, args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch("wpops.config.node_config", return_value={"failover": {"cron_follows_traffic": enabled}}), \
             patch("wpops.stacks.compose", side_effect=fake_compose):
            changed = failover._set_cron(FakeInv(), "standby", stacks, start, log=lambda s: None)
        return changed, calls

    def test_off_by_default(self):
        changed, calls = self.run_cron(False, True, {"shop"})
        self.assertEqual((changed, calls), ([], []))

    def test_start_on_failover_managed_stacks_only(self):
        changed, calls = self.run_cron(True, True, {"shop", "legacy", "unknown"})
        self.assertEqual(changed, ["shop"])
        self.assertEqual(calls, [("shop", ("up", "-d", "--no-deps", "wp-cron"))])

    def test_stop_on_rollback(self):
        changed, calls = self.run_cron(True, False, {"shop"})
        self.assertEqual(calls, [("shop", ("stop", "wp-cron"))])


class PrimaryCronAfterRollback(unittest.TestCase):
    """Rollback stops wp-cron here and says where to start it again."""

    def inv(self):
        sites = {"shop": SimpleNamespace(host_on=lambda o: {"prod": {"stack": "shop"}}.get(o)),
                 "news": SimpleNamespace(host_on=lambda o: {"prod": {"stack": "net"}}.get(o)),
                 "ext": SimpleNamespace(host_on=lambda o: None)}
        origins = {"prod": SimpleNamespace(kind="node"), "hosting": SimpleNamespace(kind="external")}
        return SimpleNamespace(site=lambda slug: sites[slug], origin=lambda n: origins[n])

    def run_primary(self, enabled, done):
        with patch("wpops.config.node_config", return_value={"failover": {"cron_follows_traffic": enabled}}):
            return failover.primary_cron(self.inv(), "standby", done)

    def test_off_without_cron_follows_traffic(self):
        self.assertEqual(self.run_primary(False, [{"status": "restored", "to": "prod", "site": "shop"}]), [])

    def test_one_command_per_primary_stack(self):
        done = [{"status": "restored", "to": "prod", "site": "shop", "domain": "shop.example.com"},
                {"status": "restored", "to": "prod", "site": "shop", "domain": "www.shop.example.com"},
                {"status": "restored", "to": "prod", "site": "news", "domain": "news.example.com"},
                {"status": "restored", "to": "hosting", "site": "ext", "domain": "ext.example.com"},
                {"status": "already-active", "to": "prod", "site": "shop"}]
        self.assertEqual(self.run_primary(True, done), [
            {"node": "prod", "stack": "net", "sites": ["news"], "command": "wpops stack compose net up -d --no-deps wp-cron"},
            {"node": "prod", "stack": "shop", "sites": ["shop"], "command": "wpops stack compose shop up -d --no-deps wp-cron"},
        ])


class _PeerAgent:
    """A local stand-in for the primary's agent: records calls, answers per the test."""

    def __init__(self, token="peer-test-token", status=200, answer=None):
        import http.server
        import threading
        self.calls = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                code = status if self.headers.get("Authorization") == f"Bearer {token}" else 401
                data = json.dumps(answer(body) if (answer and code == 200) else {"error": "x"}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class StartPrimaryCron(unittest.TestCase):
    """Rollback starts the primary's wp-cron through its agent, or says per stack and site why not."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token_file = Path(tmp.name) / "peer-prod.token"
        self.token_file.write_text("peer-test-token\n")
        self.lines = []

    def entries(self):
        return [{"node": "prod", "stack": "net", "sites": ["news"], "command": failover.cron_command("net")},
                {"node": "prod", "stack": "shop", "sites": ["shop", "shop2"], "command": failover.cron_command("shop")}]

    def run_start(self, peer_agents, agent_url=""):
        inv = SimpleNamespace(origin=lambda n: SimpleNamespace(kind="node", agent=agent_url))
        cfg = {"failover": {"cron_follows_traffic": True, "peer_agents": peer_agents}}
        with patch("wpops.config.node_config", return_value=cfg):
            return failover.start_primary_cron(inv, self.entries(), log=self.lines.append)

    def test_no_channel_lists_commands_per_site(self):
        out = self.run_start({}, agent_url="http://192.0.2.1:8787")
        self.assertEqual([e["status"] for e in out], ["not_started", "not_started"])
        self.assertIn("peer_agents.prod.token_file", out[0]["error"])
        self.assertEqual(out[1]["command"], "wpops stack compose shop up -d --no-deps wp-cron")
        warn = [line for line in self.lines if line.startswith("WARNING wp-cron NOT started on prod/")]
        self.assertEqual(len(warn), 2)
        self.assertIn("sites: shop, shop2", warn[1])
        self.assertIn("Run on prod: wpops stack compose shop up -d --no-deps wp-cron", warn[1])

    def test_unreadable_token_file_is_not_started(self):
        out = self.run_start({"prod": {"token_file": str(self.token_file) + ".missing"}}, agent_url="http://192.0.2.1:8787")
        self.assertEqual({e["status"] for e in out}, {"not_started"})
        self.assertNotIn("peer-test-token", json.dumps(out) + "".join(self.lines))

    def test_started_through_the_agent(self):
        peer = _PeerAgent(answer=lambda b: {"results": [{"stack": s, "status": "started"} for s in b["stacks"]]})
        self.addCleanup(peer.close)
        out = self.run_start({"prod": {"token_file": str(self.token_file), "url": peer.url}})
        self.assertEqual([e["status"] for e in out], ["started", "started"])
        self.assertEqual([c["body"] for c in peer.calls], [{"stacks": ["net"]}, {"stacks": ["shop"]}])
        self.assertEqual({c["path"] for c in peer.calls}, {"/v1/cron/start"})
        self.assertEqual({c["auth"] for c in peer.calls}, {"Bearer peer-test-token"})
        self.assertIn("wp-cron started on prod/shop (sites: shop, shop2)", self.lines)
        self.assertNotIn("peer-test-token", json.dumps(out) + "".join(self.lines))

    def test_inventory_agent_url_is_the_default(self):
        peer = _PeerAgent(answer=lambda b: {"results": [{"stack": s, "status": "started"} for s in b["stacks"]]})
        self.addCleanup(peer.close)
        out = self.run_start({"prod": {"token_file": str(self.token_file)}}, agent_url=peer.url)
        self.assertEqual([e["status"] for e in out], ["started", "started"])

    def test_per_stack_failure_is_reported(self):
        def answer(b):
            st = b["stacks"][0]
            return {"results": [{"stack": st, "status": "started"} if st == "net" else
                                {"stack": st, "status": "failed", "error": "no such service: wp-cron"}]}
        peer = _PeerAgent(answer=answer)
        self.addCleanup(peer.close)
        out = self.run_start({"prod": {"token_file": str(self.token_file), "url": peer.url}})
        self.assertEqual([(e["stack"], e["status"]) for e in out], [("net", "started"), ("shop", "failed")])
        self.assertIn("no such service", out[1]["error"])
        self.assertTrue(any(line.startswith("WARNING wp-cron NOT started on prod/shop") for line in self.lines))

    def test_old_agent_and_bad_token_fail_visibly(self):
        peer = _PeerAgent(status=404, answer=lambda b: {})
        self.addCleanup(peer.close)
        out = self.run_start({"prod": {"token_file": str(self.token_file), "url": peer.url}})
        self.assertEqual({e["status"] for e in out}, {"failed"})
        self.assertIn("HTTP 404", out[0]["error"])
        self.token_file.write_text("wrong\n")
        out = self.run_start({"prod": {"token_file": str(self.token_file), "url": peer.url}})
        self.assertIn("HTTP 401", out[0]["error"])

    def test_unreachable_agent_fails_visibly(self):
        out = self.run_start({"prod": {"token_file": str(self.token_file), "url": "http://127.0.0.1:9"}})
        self.assertEqual({e["status"] for e in out}, {"failed"})
        self.assertIn("not reachable", out[0]["error"])


class StartCronHere(unittest.TestCase):
    """The primary's side (agent POST /v1/cron/start): wp-cron only, known stacks only."""

    def test_starts_known_stacks_only(self):
        calls = []

        def fake_compose(origin, st, *args, **kw):
            calls.append((st, args))
            return SimpleNamespace(returncode=0 if st == "shop" else 1, stdout="", stderr="boom")
        inv = SimpleNamespace(origin=lambda n: SimpleNamespace(stacks={"shop": {}, "net": {}}))
        with patch("wpops.stacks.compose", side_effect=fake_compose):
            out = failover.start_cron_here(inv, "prod", ["shop", "net", "nope"], log=lambda s: None)
        self.assertEqual(calls, [("shop", ("up", "-d", "--no-deps", "wp-cron")), ("net", ("up", "-d", "--no-deps", "wp-cron"))])
        self.assertEqual([(r["stack"], r["status"]) for r in out], [("shop", "started"), ("net", "failed"), ("nope", "failed")])

    def test_agent_route(self):
        from wpops import agent
        a = agent.Agent.__new__(agent.Agent)
        a.cfg, a.inv = {"node": "prod"}, SimpleNamespace(origin=lambda n: SimpleNamespace(stacks={"shop": {}}))
        a.reload = lambda: None
        with patch.object(failover, "start_cron_here", return_value=[{"stack": "shop", "status": "started"}]) as sc, \
             patch.object(agent.state, "audit"):
            r = a.route("POST", "/v1/cron/start", {}, {"stacks": ["shop"]}, "peer-rollback@x")
        self.assertEqual(r, {"results": [{"stack": "shop", "status": "started"}]})
        self.assertEqual(sc.call_args.args[1:3], ("prod", ["shop"]))
        for bad in ({}, {"stacks": []}, {"stacks": "shop"}, {"stacks": [1]}):
            with self.assertRaises(agent.ApiError):
                a.route("POST", "/v1/cron/start", {}, bad, "x")


class WpCliWithCronStopped(unittest.TestCase):
    def wp_args(self, running):
        from wpops import stacks
        seen = []
        def fake_compose(origin, name, *args, **kw):
            seen.append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        services = [{"service": "nginx", "state": "running"}] + ([{"service": "wp-cron", "state": "running"}] if running else [])
        origin = SimpleNamespace(stacks={"shop": {}})
        with patch("wpops.stacks.ps", return_value=services), patch("wpops.stacks.compose", side_effect=fake_compose):
            stacks.wp(origin, "shop", "option", "get", "home")
        return seen[-1]

    def test_exec_when_running(self):
        self.assertEqual(self.wp_args(True)[:4], ("exec", "-T", "wp-cron", "wp"))

    def test_one_off_container_when_stopped(self):
        self.assertEqual(self.wp_args(False)[:7], ("run", "--rm", "--no-deps", "-T", "--entrypoint", "wp", "wp-cron"))


class AutoApplyTarget(unittest.TestCase):
    def inv(self):
        from wpops import config
        site = SimpleNamespace(slug="shop", host_on=lambda o: {"prod": {"stack": "shop"}, "standby": {"stack": "shop"}}.get(o))
        net = SimpleNamespace(slug="news", host_on=lambda o: {"prod": {"stack": "net"}, "standby": {"stack": "main", "blog_id": 2}}.get(o))
        origins = {"prod": SimpleNamespace(stacks={"shop": {"mode": "single"}, "net": {"mode": "multisite"}}),
                   "standby": SimpleNamespace(stacks={"shop": {"mode": "single"}, "main": {"mode": "multisite"}})}
        return SimpleNamespace(
            backup_sources={"prod-shop": config.BackupSource("prod-shop", "prod", "https://shop.example.com", "shop"),
                            "prod-net": config.BackupSource("prod-net", "prod", "https://net.example.com", "net"),
                            "prod-any": config.BackupSource("prod-any", "prod", "https://x.example.com", "")},
            sites=[site, net], origin=lambda n: origins[n])

    def test_single_stack_maps_to_the_site_stack_here(self):
        from wpops import backup
        self.assertEqual(backup.auto_apply_target(self.inv(), "prod-shop", "standby"), ("shop", "shop"))

    def test_no_target_for_blogs_profiles_without_stack_or_own_node(self):
        from wpops import backup
        inv = self.inv()
        self.assertIsNone(backup.auto_apply_target(inv, "prod-net", "standby"))
        self.assertIsNone(backup.auto_apply_target(inv, "prod-any", "standby"))
        self.assertIsNone(backup.auto_apply_target(inv, "prod-shop", "prod"))
        self.assertIsNone(backup.auto_apply_target(inv, "unknown", "standby"))


if __name__ == "__main__":
    unittest.main()
