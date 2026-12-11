"""Failover notices: planned runs e-mail nothing, unplanned runs one notice per event."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "wpops"))
from wpops import __main__ as cli, failover, notify, state  # noqa: E402


class NoticeCase(unittest.TestCase):
    """Isolated state/ and no real e-mail or webhook: the mail path is recorded only."""

    window = 21600

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.mails, self.hooks = [], []
        cfg = {"node": "standby", "notify": {"email_to": ["ops@example.com"], "repeat_window_seconds": self.window},
               "failover": {}}
        for p in (
            patch.object(state, "STATE_DIR", root), patch.object(state, "LOCK_DIR", root / "locks"),
            patch.object(state, "OVERRIDES_FILE", root / "overrides.json"),
            patch.object(state, "AUDIT_LOG", root / "audit.log"),
            patch.object(notify, "EVENTS_FILE", root / "events.jsonl"),
            patch.object(notify, "NOTICES_FILE", root / "notify-sent.json"),
            patch.object(notify, "node_config", return_value=cfg),
            patch("wpops.config.node_config", return_value=cfg),
            patch.object(notify, "send_email", side_effect=lambda s, b, to=None: self.mails.append(s) or {"sent": True}),
            patch.object(notify, "post_webhook", side_effect=lambda ev: self.hooks.append(ev) or {"posted": False}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.events_file = root / "events.jsonl"

    def kinds(self):
        if not self.events_file.exists():
            return []
        return [json.loads(line)["kind"] for line in self.events_file.read_text().splitlines()]

    def notice(self, mode, alert, key="failover.applied:standby", kind="failover.applied"):
        return notify.failover_notice(kind, key, mode, alert, "[wpops] subject", "body",
                                      {"domains": ["a.example.com", "b.example.com"], "failed": [], "actor": "t"})


class Modes(NoticeCase):
    def test_default_is_planned(self):
        self.assertEqual(notify.check_mode(None), "planned")
        self.assertEqual(notify.check_mode(""), "planned")
        self.assertEqual(notify.check_mode("Unplanned"), "unplanned")

    def test_unknown_mode_refused(self):
        with self.assertRaises(ValueError):
            notify.check_mode("event")

    def test_job_kinds_are_not_mailed_by_the_bot(self):
        # The bot e-mails every finished job whose kind starts with "failover".
        for action in ("apply", "rollback"):
            for mode in notify.MODES:
                kind = failover.job_kind(action, mode)
                self.assertFalse(kind.startswith("failover"), kind)
                self.assertEqual(kind, f"{mode}.failover.{action}")

    def test_cli_default_planned_and_flags(self):
        p = cli.build_parser()
        self.assertFalse(p.parse_args(["failover", "rollback", "--sites", "a"]).unplanned)
        self.assertFalse(p.parse_args(["failover", "rollback", "--sites", "a", "--planned"]).unplanned)
        self.assertTrue(p.parse_args(["failover", "apply", "--sites", "a", "--unplanned", "--yes"]).unplanned)
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            p.parse_args(["failover", "apply", "--planned", "--unplanned"])


class Notices(NoticeCase):
    def test_planned_is_listed_never_mailed(self):
        out = self.notice("planned", alert=False)
        self.assertFalse(out["notified"])
        self.assertEqual(self.mails, [])
        self.assertEqual(self.kinds(), ["failover.applied.planned"])

    def test_unplanned_mails_every_invocation_once(self):
        for _ in range(3):
            out = notify.failover_notice("failover.applied", "failover.applied:standby", "unplanned", True,
                                         "[wpops] s", "b", {"domains": ["a.example.com"]}, every_time=True)
            self.assertTrue(out["notified"])
        self.assertEqual(len(self.mails), 3)
        self.assertEqual(self.kinds(), ["failover.applied"] * 3)

    def test_failure_mails_once_per_key_in_window(self):
        key = "failover.applied:standby:failed"
        self.assertTrue(self.notice("planned", alert=True, key=key)["notified"])
        self.assertFalse(self.notice("planned", alert=True, key=key)["notified"])
        self.assertFalse(self.notice("unplanned", alert=True, key=key)["notified"])
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.kinds(), ["failover.applied", "failover.applied.repeat", "failover.applied.repeat"])

    def test_other_key_is_another_event(self):
        self.notice("unplanned", alert=True)
        self.notice("unplanned", alert=True, key="failover.applied:standby:failed")
        self.assertEqual(len(self.mails), 2)

    def test_window_expires(self):
        self.assertTrue(notify.claim_notice("k", now=1000))
        self.assertFalse(notify.claim_notice("k", now=1000 + self.window - 1))
        self.assertTrue(notify.claim_notice("k", now=1000 + self.window + 1))

    def test_event_carries_mode(self):
        self.notice("planned", alert=False)
        ev = json.loads(self.events_file.read_text().splitlines()[0])
        self.assertEqual(ev["mode"], "planned")
        self.assertEqual(ev["domains"], ["a.example.com", "b.example.com"])


class FakeCf:
    def __init__(self):
        self.created = []

    def dns_records(self, zone_id, name=None):
        return [{"id": "r1", "type": "CNAME", "content": "tunnel.example.net"}]

    def delete_record(self, zone_id, rid):
        pass

    def create_record(self, zone_id, rec):
        self.created.append(rec)
        return {"id": "r2"}

    def remove_tunnel_ingress_hosts(self, tid, hosts):
        pass


class Rollback(NoticeCase):
    """A switch-back in several --sites batches: no mail, one listed event per batch."""

    def overrides(self, to="standby"):
        return {f"{s}.example.com": {"site": s, "from": "prod", "to": to, "stack": "main", "cf_account": "acct",
                                     "zone_id": "z", "tunnel_id": "t", "status": "active",
                                     "original_records": [{"type": "A", "name": f"{s}.example.com", "content": "192.0.2.1"}]}
                for s in ("one", "two", "three")}

    def run_rollback(self, sites, mode=None):
        inv = SimpleNamespace(site=lambda slug: SimpleNamespace(domains=[f"{slug}.example.com"]))
        cf = FakeCf()
        with patch.object(failover, "_cf_for", return_value=cf), patch.object(failover, "write_aliases"):
            return failover.rollback(inv, "cli:test", "standby", sites=sites, accounts={}, log=lambda s: None, mode=mode)

    def test_planned_batches_send_nothing(self):
        state.save_overrides(self.overrides())
        for batch in (["one"], ["two"], ["three"]):
            r = self.run_rollback(batch)
            self.assertEqual(r["mode"], "planned")
            self.assertFalse(r["notified"])
            self.assertEqual(r["failed"], [])
        self.assertEqual(self.mails, [])
        self.assertEqual(self.kinds(), ["failover.rolledback.planned"] * 3)
        self.assertEqual(state.overrides(), {})

    def test_unplanned_rollback_without_failure_sends_nothing(self):
        state.save_overrides(self.overrides())
        r = self.run_rollback(["one", "two"], mode="unplanned")
        self.assertFalse(r["notified"])
        self.assertEqual(self.mails, [])

    def test_failures_mail_once(self):
        state.save_overrides(self.overrides(to="elsewhere"))
        r1 = self.run_rollback(["one"])
        r2 = self.run_rollback(["two"])
        self.assertTrue(r1["notified"])
        self.assertFalse(r2["notified"])
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.kinds(), ["failover.rolledback", "failover.rolledback.repeat"])



class ApplyCf(FakeCf):
    def __init__(self, fail=()):
        super().__init__()
        self.fail = set(fail)

    def backup_zone(self, domain):
        pass

    def backup_tunnel(self, tid):
        pass

    def merge_tunnel_ingress(self, tid, rules):
        pass

    def dns_records(self, zone_id, name=None):
        if name in self.fail:
            raise RuntimeError("cloudflare said no")
        return [{"id": "r1", "type": "A", "content": "192.0.2.1"}]


class Apply(NoticeCase):
    """failover apply end to end (Cloudflare and the stacks faked, mail mocked)."""

    def plan(self, sites):
        changes = [failover.Change(site=s, domain=f"{s}.example.com", cf_account="acct", zone_id="z",
                                   from_origin="prod", to_origin="standby", stack="main", service="http://nginx:80",
                                   tunnel_id="t", original_records=[{"type": "A", "content": "192.0.2.1"}],
                                   create={"type": "CNAME", "content": "t.cfargotunnel.com"})
                   for s in sites]
        return failover.Plan(to_origin="standby", changes=changes)

    def run_apply(self, sites, mode=None, fail=()):
        origin = SimpleNamespace(stacks={"main": {"managed": True}})
        inv = SimpleNamespace(origin=lambda n: origin,
                              site=lambda slug: SimpleNamespace(domains=[f"{slug}.example.com"]))
        running = [{"service": "wordpress", "state": "running", "health": "healthy"},
                   {"service": "nginx", "state": "running", "health": ""}]
        with patch.object(failover, "_cf_for", return_value=ApplyCf(fail)), patch.object(failover, "write_aliases"), \
             patch("wpops.stacks.ps", return_value=running):
            return failover.apply(inv, self.plan(sites), "cli:test", "standby", accounts={}, log=lambda s: None, mode=mode)

    def test_planned_apply_sends_nothing(self):
        r = self.run_apply(["one", "two", "three"])
        self.assertEqual((r["mode"], r["notified"], r["failed"]), ("planned", False, []))
        self.assertEqual(self.mails, [])
        self.assertEqual([h["kind"] for h in self.hooks], ["failover.applied.planned"])   # listed only
        self.assertEqual(self.kinds(), ["failover.applied.planned"])

    def test_unplanned_apply_one_notice_per_invocation(self):
        r1 = self.run_apply(["one", "two"], mode="unplanned")
        r2 = self.run_apply(["three"], mode="unplanned")
        self.assertTrue(r1["notified"] and r2["notified"])
        self.assertEqual(len(self.mails), 2)
        self.assertEqual(self.kinds(), ["failover.applied", "failover.applied"])
        self.assertIn("2 domain(s) switched", self.mails[0])
        # Re-running the same sites switches nothing: no notice at all.
        self.assertFalse(self.run_apply(["one", "two"], mode="unplanned")["notified"])
        self.assertEqual(len(self.mails), 2)

    def test_planned_failure_mails_once_per_window(self):
        r1 = self.run_apply(["one"], fail={"one.example.com"})
        state.save_overrides({})
        r2 = self.run_apply(["two"], fail={"two.example.com"})
        self.assertTrue(r1["notified"])
        self.assertFalse(r2["notified"])
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.kinds(), ["failover.applied", "failover.applied.repeat"])


class RollbackPrimaryCron(Rollback):
    """A rollback with cron_follows_traffic: the primary's wp-cron is started or listed, never silent."""

    def setUp(self):
        super().setUp()
        cfg = {"node": "standby", "notify": {"email_to": ["ops@example.com"]},
               "failover": {"cron_follows_traffic": True, "peer_agents": {}}}
        for p in (patch.object(notify, "node_config", return_value=cfg),
                  patch("wpops.config.node_config", return_value=cfg),
                  patch.object(failover, "_set_cron", return_value=[])):
            p.start()
            self.addCleanup(p.stop)

    def run_rollback(self, sites, mode=None, log=None):
        origins = {"prod": SimpleNamespace(kind="node", agent="http://192.0.2.1:8787", stacks={})}
        inv = SimpleNamespace(
            site=lambda slug: SimpleNamespace(domains=[f"{slug}.example.com"],
                                              host_on=lambda o: {"stack": f"st-{slug}"} if o == "prod" else None),
            origin=lambda n: origins[n])
        with patch.object(failover, "_cf_for", return_value=FakeCf()), patch.object(failover, "write_aliases"):
            return failover.rollback(inv, "cli:test", "standby", sites=sites, accounts={},
                                     log=log or (lambda s: None), mode=mode)

    def test_no_channel_lists_commands_and_warns(self):
        state.save_overrides(self.overrides())
        lines = []
        r = self.run_rollback(["one", "two"], log=lines.append)
        self.assertEqual([(c["stack"], c["sites"], c["status"]) for c in r["primary_cron"]],
                         [("st-one", ["one"], "not_started"), ("st-two", ["two"], "not_started")])
        self.assertEqual(r["primary_cron_pending"], 2)
        self.assertEqual(r["primary_cron"][0]["command"], "wpops stack compose st-one up -d --no-deps wp-cron")
        self.assertEqual(sum(1 for line in lines if line.startswith("WARNING wp-cron NOT started on prod/")), 2)
        self.assertEqual(self.mails, [])
        audit = (Path(state.AUDIT_LOG)).read_text()
        self.assertIn("not_started", audit)

    def test_started_via_agent(self):
        state.save_overrides(self.overrides())
        started = [{"node": "prod", "stack": "st-one", "sites": ["one"], "status": "started",
                    "command": failover.cron_command("st-one")}]
        with patch.object(failover, "start_primary_cron", return_value=started) as spc:
            r = self.run_rollback(["one"])
        self.assertEqual(spc.call_args.args[1][0]["stack"], "st-one")
        self.assertEqual((r["primary_cron"], r["primary_cron_pending"]), (started, 0))

    def test_cli_prints_unstarted_cron(self):
        import contextlib
        import io
        result = {"done": [], "failed": [], "mode": "planned", "notified": False, "primary_cron_pending": 1,
                  "primary_cron": [{"node": "prod", "stack": "st-one", "sites": ["one"], "status": "not_started",
                                    "error": "no channel", "command": failover.cron_command("st-one")}]}
        args = cli.build_parser().parse_args(["--json", "failover", "rollback", "--sites", "one", "--yes"])
        job = SimpleNamespace(status="succeeded", result=result, error=None, as_dict=lambda: {"result": result})
        err, out = io.StringIO(), io.StringIO()
        with patch.object(cli, "load_inventory"), patch.object(cli, "node_config", return_value={"node": "standby"}), \
                patch.object(cli, "_run_inline", return_value=job) as run, \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_failover(args), 0)
        self.assertEqual(run.call_args.args[0], "planned.failover.rollback")
        self.assertIn("WARNING wp-cron not started on prod/st-one (sites: one): no channel", err.getvalue())
        self.assertIn("run on prod: ./scripts/wpops/bin/wpops stack compose st-one up -d --no-deps wp-cron", err.getvalue())
        json.loads(out.getvalue())   # stdout stays valid JSON for callers that parse it


# Mirror of the Uptime-Discord-Bot's mail rules (src/services/wpopsAlerts.ts):
# handleEvent e-mails these exact event kinds, and jobFinished e-mails every
# finished job whose kind starts with "failover". Update both if the bot changes.
BOT_MAILED_EVENTS = {"failover.applied", "failover.rolledback", "backup.run_failed", "disk.low", "disk.ok"}


def bot_mails_event(kind):
    return kind in BOT_MAILED_EVENTS


def bot_mails_job(kind):
    return kind.startswith("failover")


class BotRules(Rollback):
    """Planned runs create no event or job kind the bot e-mails."""

    def test_planned_kinds_do_not_match(self):
        for action in ("apply", "rollback"):
            for mode in notify.MODES:
                self.assertFalse(bot_mails_job(failover.job_kind(action, mode)))
        for kind in ("failover.applied.planned", "failover.rolledback.planned", "failover.applied.repeat",
                     "failover.rolledback.repeat", "failover.applied.unplanned", "failover.rolledback.unplanned"):
            self.assertFalse(bot_mails_event(kind), kind)

    def test_planned_rollback_events_are_not_mailed_by_the_bot(self):
        state.save_overrides(self.overrides())
        self.run_rollback(["one"])
        self.run_rollback(["two", "three"], mode="unplanned")
        self.assertTrue(self.kinds())
        self.assertFalse(any(bot_mails_event(k) for k in self.kinds()), self.kinds())


if __name__ == "__main__":
    unittest.main()
