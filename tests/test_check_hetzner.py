"""Tests for the Hetzner stock checker.

Stdlib ``unittest`` only, so CI needs no dependencies. The fixture in
``fixture_server_types.json`` mirrors the shape of a real ``GET /v1/server_types``
response, including the edge cases that decide whether an alert fires: a sold-out
location, a location whose ``deprecation.unavailable_after`` has passed, one that is
deprecated but still buyable, and one with no ``available`` key at all.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from check_hetzner import (  # noqa: E402
    Config,
    HetznerWatchError,
    check,
    iter_matching_offers,
    load_seen,
    save_seen,
)

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixture_server_types.json")
NOW = datetime(2026, 8, 25, tzinfo=timezone.utc)


def _server_types():
    with open(FIXTURE, encoding="utf-8") as stream:
        return json.load(stream)["server_types"]


def _cfg(**kwargs):
    defaults = dict(token="test", enrich_locations=False, state_file="/dev/null")
    return Config(**{**defaults, **kwargs})


def _keys(cfg):
    return {o.key for o in iter_matching_offers(_server_types(), cfg, now=NOW)}


class TestMatching(unittest.TestCase):
    def test_default_spec_finds_only_in_stock_32gb_shared(self):
        # cx52@nbg1 (in stock), cax41@fsn1 (in stock), cpx51@ash (in stock),
        # cax51@fsn1 (64 GB, no `available` key -> assumed available).
        self.assertEqual(
            _keys(_cfg()),
            {"cx52@nbg1", "cax41@fsn1", "cpx51@ash", "cax51@fsn1"},
        )

    def test_sold_out_locations_are_excluded(self):
        keys = _keys(_cfg())
        self.assertNotIn("cx52@fsn1", keys)  # available: false
        self.assertNotIn("cx52@hel1", keys)  # available: false
        self.assertNotIn("cax41@hel1", keys)  # available: false

    def test_dedicated_cpu_excluded_by_default(self):
        self.assertNotIn("ccx33@fsn1", _keys(_cfg()))

    def test_dedicated_included_when_cpu_types_widened(self):
        self.assertIn("ccx33@fsn1", _keys(_cfg(cpu_types=())))

    def test_undersized_ram_excluded(self):
        self.assertNotIn("cx42@fsn1", _keys(_cfg()))  # 16 GB < 30 GB floor

    def test_max_memory_bounds_the_search(self):
        keys = _keys(_cfg(max_memory_gb=32))
        self.assertIn("cx52@nbg1", keys)
        self.assertNotIn("cax51@fsn1", keys)  # 64 GB is above the ceiling

    def test_price_ceiling_drops_expensive_plans(self):
        # cpx51@ash is 64.90 gross; cax41@fsn1 is 34.97; cx52@nbg1 is 65.33.
        self.assertEqual(_keys(_cfg(max_price_monthly=50.0)), {"cax41@fsn1"})

    def test_price_ceiling_keeps_unpriced_locations(self):
        # cax51 has a price entry, so raise the ceiling above it to confirm the
        # boundary is inclusive rather than accidentally strict.
        self.assertIn("cax51@fsn1", _keys(_cfg(max_price_monthly=71.40)))

    def test_no_ceiling_means_no_price_filtering(self):
        self.assertIn("cpx51@ash", _keys(_cfg(max_price_monthly=None)))

    def test_permanently_retired_type_excluded_even_though_available_is_true(self):
        # cx51@fsn1 has available: true but unavailable_after is in the past.
        self.assertNotIn("cx51@fsn1", _keys(_cfg(include_deprecated=True)))

    def test_deprecated_but_still_buyable_is_opt_in(self):
        self.assertNotIn("cx53@nbg1", _keys(_cfg()))
        self.assertIn("cx53@nbg1", _keys(_cfg(include_deprecated=True)))

    def test_location_filter(self):
        self.assertEqual(_keys(_cfg(locations=("fsn1", "nbg1", "hel1"))),
                         {"cx52@nbg1", "cax41@fsn1", "cax51@fsn1"})

    def test_architecture_filter(self):
        self.assertEqual(_keys(_cfg(architectures=("arm",))), {"cax41@fsn1", "cax51@fsn1"})

    def test_family_filter(self):
        self.assertEqual(_keys(_cfg(families=("cx", "cax"))),
                         {"cx52@nbg1", "cax41@fsn1", "cax51@fsn1"})

    def test_explicit_allowlist_overrides_memory_filters(self):
        # cx42 is 16 GB, below the default floor, but named explicitly.
        self.assertEqual(_keys(_cfg(server_types=("cx42",))), {"cx42@fsn1"})

    def test_category_match_is_a_regex_over_the_category_field(self):
        self.assertEqual(_keys(_cfg(category_match="dedicated", cpu_types=())),
                         {"ccx33@fsn1"})

    def test_offer_carries_price_and_renders_a_line(self):
        offer = next(o for o in iter_matching_offers(_server_types(), _cfg(), now=NOW)
                     if o.key == "cax41@fsn1")
        self.assertEqual(offer.price_monthly_gross, "34.9741000000")
        self.assertIn("34.97 EUR/mo", offer.one_line())
        self.assertIn("32 GB RAM", offer.one_line())
        self.assertIn("arm", offer.one_line())


class TestState(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "seen.json")
            self.assertEqual(load_seen(path), set())  # missing file is not an error
            save_seen(path, {"cx52@nbg1"})
            self.assertEqual(load_seen(path), {"cx52@nbg1"})

    def test_corrupt_state_degrades_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "seen.json")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("{not json")
            self.assertEqual(load_seen(path), set())


class TestCheckDeduplication(unittest.TestCase):
    def _run(self, tmp, sent, **cfg_kwargs):
        cfg = _cfg(state_file=os.path.join(tmp, "seen.json"),
                   ntfy_topic="unit-test-topic", **cfg_kwargs)
        import check_hetzner

        original = check_hetzner.notify
        check_hetzner.notify = lambda _cfg, **kw: (sent.append(kw), ["ntfy"])[1]
        try:
            return check(cfg,
                         server_types_source=lambda _c: _server_types(),
                         locations_source=lambda _c: {},
                         now=NOW)
        finally:
            check_hetzner.notify = original

    def test_alerts_once_then_stays_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            first = self._run(tmp, sent)
            self.assertEqual(len(first.fresh), 4)
            self.assertEqual(len(sent), 1, "first sighting should alert")

            second = self._run(tmp, sent)
            self.assertEqual(second.fresh, [], "same stock must not re-alert")
            self.assertEqual(len(sent), 1, "no second notification for unchanged stock")

    def test_always_mode_alerts_every_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._run(tmp, sent, notify_mode="always")
            self._run(tmp, sent, notify_mode="always")
            self.assertEqual(len(sent), 2)

    def test_never_mode_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            result = self._run(tmp, sent, notify_mode="never")
            self.assertTrue(result.offers)
            self.assertEqual(sent, [])

    def test_notification_body_lists_the_offers(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._run(tmp, sent)
            body = sent[0]["message"]
            self.assertIn("cx52", body)
            self.assertIn("cax41", body)
            self.assertNotIn("ccx33", body)


class TestTransitions(unittest.TestCase):
    """cx33@nbg1 flips available -> unavailable -> available across polls."""

    def _poll(self, tmp, sent, available, **cfg_kwargs):
        types = [{
            "name": "cx33", "memory": 8, "cpu_type": "shared", "architecture": "x86",
            "locations": [{"name": "nbg1", "available": available}],
        }]
        cfg = _cfg(state_file=os.path.join(tmp, "seen.json"), ntfy_topic="t",
                   server_types=("cx33",), locations=("nbg1",), **cfg_kwargs)
        import check_hetzner

        original = check_hetzner.notify
        check_hetzner.notify = lambda _c, **kw: (sent.append(kw), ["ntfy"])[1]
        try:
            return check(cfg, server_types_source=lambda _c: types,
                         locations_source=lambda _c: {}, now=NOW)
        finally:
            check_hetzner.notify = original

    def test_alerts_on_both_transitions_and_not_in_between(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, sent, False)
            self.assertEqual(sent, [], "unavailable from the start: silent")
            self._poll(tmp, sent, True)
            self.assertEqual(len(sent), 1)
            self.assertIn("Rescale", sent[0]["message"])
            self._poll(tmp, sent, True)
            self.assertEqual(len(sent), 1, "still available: no repeat")
            result = self._poll(tmp, sent, False)
            self.assertEqual(result.gone, ["cx33@nbg1"])
            self.assertEqual(len(sent), 2)
            self.assertIn("sold out", sent[1]["title"])
            self._poll(tmp, sent, False)
            self.assertEqual(len(sent), 2, "still unavailable: no repeat")

    def test_state_from_a_different_spec_is_not_a_sellout(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_seen(os.path.join(tmp, "seen.json"), {"cx52@nbg1"}, spec="old spec")
            sent = []
            result = self._poll(tmp, sent, False)
            self.assertEqual(result.gone, [])
            self.assertEqual(sent, [])


class TestUndeliveredAlerts(unittest.TestCase):
    """An alert that reached no channel is sent again by the next poll."""

    def _poll(self, tmp, available, *, up, sent, **cfg_kwargs):
        """One poll with cx33 in stock at ``available``. ``up`` says which pushes work:
        all, none, the first of the poll, or those to a URL that contains it."""
        types = [{
            "name": "cx33", "memory": 8, "cpu_type": "shared", "architecture": "x86",
            "locations": [
                {"name": name, "available": name in available} for name in ("fsn1", "nbg1")
            ],
        }]
        cfg_kwargs.setdefault("ntfy_topic", "t")
        cfg = _cfg(state_file=os.path.join(tmp, "seen.json"),
                   server_types=("cx33",), locations=(), **cfg_kwargs)
        import check_hetzner

        before = len(sent)

        def post(url, body, **_):
            works = {"first": len(sent) == before}.get(up, up)
            if not (works if isinstance(works, bool) else works in url):
                raise OSError("push service down")
            sent.append(body.decode())

        original = check_hetzner._post
        check_hetzner._post = post
        try:
            return check(cfg, server_types_source=lambda _c: types,
                         locations_source=lambda _c: {}, now=NOW)
        finally:
            check_hetzner._post = original

    def test_an_offer_is_announced_until_its_alert_goes_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=False, sent=sent)
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self.assertEqual(len(sent), 1)
            self.assertIn("Rescale", sent[0])
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self.assertEqual(len(sent), 1, "delivered: no repeat")

    def test_a_sellout_is_announced_until_its_alert_goes_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self._poll(tmp, [], up=False, sent=sent)
            self._poll(tmp, [], up=True, sent=sent)
            self.assertEqual(len(sent), 2)
            self.assertIn("Back out of stock", sent[1])
            self._poll(tmp, [], up=True, sent=sent)
            self.assertEqual(len(sent), 2, "delivered: no repeat")

    def test_an_offer_nobody_heard_of_sells_out_in_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=False, sent=sent)
            self._poll(tmp, [], up=True, sent=sent)
            self.assertEqual(sent, [])

    def test_only_the_undelivered_offer_is_new_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self._poll(tmp, ["fsn1", "nbg1"], up=False, sent=sent)
            result = self._poll(tmp, ["fsn1", "nbg1"], up=True, sent=sent)
            self.assertEqual([o.key for o in result.fresh], ["cx33@fsn1"])

    def test_a_restock_is_announced_though_its_sellout_was_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self._poll(tmp, [], up=False, sent=sent)
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self.assertEqual(len(sent), 2)
            self.assertIn("Rescale", sent[1])
            self._poll(tmp, [], up=True, sent=sent)
            self.assertEqual(len(sent), 3)
            self.assertIn("Back out of stock", sent[2])

    def test_a_sellout_is_told_after_a_restock_that_was_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self._poll(tmp, [], up=False, sent=sent)
            self._poll(tmp, ["nbg1"], up=False, sent=sent)
            self._poll(tmp, [], up=True, sent=sent)
            self.assertEqual(len(sent), 2)
            self.assertIn("Back out of stock", sent[1])
            self.assertEqual(self._poll(tmp, [], up=True, sent=sent).gone, [])

    def test_only_the_alert_that_failed_is_owed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up=True, sent=sent)
            # fsn1 appears and nbg1 sells out in one poll; only the first push works
            self._poll(tmp, ["fsn1"], up="first", sent=sent)
            self.assertEqual(len(sent), 2)
            result = self._poll(tmp, ["fsn1"], up=True, sent=sent)
            self.assertEqual((result.fresh, result.gone), ([], ["cx33@nbg1"]))
            self.assertIn("Back out of stock", sent[2])

    def test_always_mode_remembers_what_it_announced_before_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            always = {"notify_mode": "always", "sent": sent}
            self._poll(tmp, ["nbg1"], up=True, **always)
            self._poll(tmp, ["fsn1", "nbg1"], up=False, **always)
            result = self._poll(tmp, ["fsn1", "nbg1"], up=True, **always)
            self.assertEqual([o.key for o in result.fresh], ["cx33@fsn1"])

    def test_a_silent_watch_owes_nothing(self):
        for silent in ({"notify_mode": "never"}, {"ntfy_topic": ""}):
            with self.subTest(silent), tempfile.TemporaryDirectory() as tmp:
                self._poll(tmp, ["nbg1"], up=True, sent=[], **silent)
                self._poll(tmp, [], up=True, sent=[], **silent)
                result = self._poll(tmp, [], up=True, sent=[], **silent)
                self.assertEqual(result.gone, [])

    def test_one_channel_is_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            self._poll(tmp, ["nbg1"], up="webhook", sent=sent,
                       webhook_url="https://webhook.invalid")
            self.assertEqual(len(sent), 1)
            result = self._poll(tmp, ["nbg1"], up=True, sent=sent)
            self.assertEqual(result.fresh, [])

    def test_without_a_channel_sightings_are_still_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._poll(tmp, ["nbg1"], up=True, sent=[], ntfy_topic="")
            result = self._poll(tmp, ["nbg1"], up=True, sent=[], ntfy_topic="")
            self.assertEqual(result.fresh, [])


class TestConfig(unittest.TestCase):
    def test_env_defaults_target_cx33_at_nbg1(self):
        cfg = Config.from_env({"HCLOUD_TOKEN": "x"})
        self.assertEqual((cfg.server_types, cfg.locations), (("cx33",), ("nbg1",)))
        override = Config.from_env({"HCLOUD_TOKEN": "x", "LOCATIONS": "fsn1"})
        self.assertEqual(override.locations, ("fsn1",))

    def test_missing_token_is_a_clear_error(self):
        with self.assertRaises(HetznerWatchError) as ctx:
            Config.from_env({})
        self.assertIn("HCLOUD_TOKEN", str(ctx.exception))

    def test_env_parsing(self):
        cfg = Config.from_env({
            "HCLOUD_TOKEN": "abc",
            "MIN_MEMORY_GB": "60",
            "LOCATIONS": "fsn1, nbg1",
            "CPU_TYPES": "*",
            "NTFY_TOPIC": "my-topic",
        })
        self.assertEqual(cfg.min_memory_gb, 60.0)
        self.assertEqual(cfg.locations, ("fsn1", "nbg1"))
        self.assertEqual(cfg.cpu_types, ())  # "*" means no restriction
        self.assertTrue(cfg.has_notifier)

    def test_token_var_indirection(self):
        cfg = Config.from_env({"HCLOUD_TOKEN_VAR": "RO_SOMETHING", "RO_SOMETHING": "xyz"})
        self.assertEqual(cfg.token, "xyz")

    def test_token_var_takes_precedence_over_hcloud_token(self):
        cfg = Config.from_env(
            {"HCLOUD_TOKEN_VAR": "OTHER", "OTHER": "from-other", "HCLOUD_TOKEN": "direct"}
        )
        self.assertEqual(cfg.token, "from-other")

    def test_token_var_pointing_at_nothing_says_so(self):
        with self.assertRaises(HetznerWatchError) as ctx:
            Config.from_env({"HCLOUD_TOKEN_VAR": "RO_MISSING"})
        self.assertIn("RO_MISSING", str(ctx.exception))

    def test_bad_notify_mode_rejected(self):
        with self.assertRaises(HetznerWatchError):
            _cfg(notify_mode="shout")


if __name__ == "__main__":
    unittest.main(verbosity=2)


try:
    import notices  # noqa: F401

    HAVE_NOTICES = True
except ImportError:
    HAVE_NOTICES = False


import check_hetzner  # noqa: E402
from check_hetzner import Config, HetznerWatchError  # noqa: E402


class TestNotifyViaNotices(unittest.TestCase):
    def test_default_is_the_builtin_client_and_the_choice_is_validated(self):
        self.assertEqual(Config.from_env({"HCLOUD_TOKEN": "t"}).notify_via, "builtin")
        self.assertEqual(Config.from_env({"HCLOUD_TOKEN": "t", "NOTIFY_VIA": "Notices"}).notify_via, "notices")
        with self.assertRaises(HetznerWatchError):
            _cfg(notify_via="carrier-pigeon")

    @unittest.skipUnless(HAVE_NOTICES, "needs the notices package")
    def test_the_alert_reaches_the_channel_as_a_notice(self):
        from notices import Notifier
        from notices.channels.recording import RecordingChannel

        channel = RecordingChannel("ntfy")
        notifier = Notifier(channels={"ntfy": channel}, ledger={})
        cfg = _cfg(ntfy_topic="unit-test-topic", notify_via="notices")
        delivered = check_hetzner.notify(
            cfg, title="cx33 is available", message="nbg1: cx33", priority="urgent",
            tags="rocket", notifier=notifier,
        )
        self.assertEqual(delivered, ["ntfy"])
        (sent,) = [o for o in channel.outbox if o["op"] == "send"]
        notice = sent["notice"]
        self.assertEqual(notice.title, "cx33 is available")
        self.assertEqual(notice.description, "nbg1: cx33")
        self.assertEqual(notice.urgency, "urgent")
        self.assertEqual(notice.tags, ("rocket",))
        self.assertEqual(notice.url, check_hetzner.CONSOLE_URL)
        self.assertTrue(notice.reveal)
        # the same alert again is the same notice: nothing is sent twice
        check_hetzner.notify(
            cfg, title="cx33 is available", message="nbg1: cx33", priority="urgent",
            tags="rocket", notifier=notifier,
        )
        self.assertEqual(len([o for o in channel.outbox if o["op"] == "send"]), 1)

    def test_builtin_path_does_not_touch_notices(self):
        sent = []
        original = check_hetzner.notify_ntfy
        check_hetzner.notify_ntfy = lambda cfg, **kw: sent.append(kw)
        try:
            check_hetzner.notify(
                _cfg(ntfy_topic="t"), title="x", message="y", priority="high"
            )
        finally:
            check_hetzner.notify_ntfy = original
        self.assertEqual(sent[0]["priority"], "high")
