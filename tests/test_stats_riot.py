import http.client
import io
import unittest
import urllib.error
from email.message import Message

import numpy as np

from cbl import riot
from cbl.riot import RiotClient, RiotHTTPError, RiotKeyError, SlidingWindowLimiter, parse_limits
from cbl.stats import decision, eb_shrink, exclusive_pairs


class StatsTest(unittest.TestCase):
    def test_eb_shrink_pulls_small_samples(self):
        raw = np.array([0.10, 0.10, -0.02, 0.01, 0.0])
        var = np.array([0.25 / 20, 0.25 / 5000, 0.25 / 5000, 0.25 / 5000, 0.25 / 5000])
        out, tau2 = eb_shrink(raw, var, np.ones(5, bool))
        self.assertLess(abs(out[0]), abs(out[1]))   # same raw effect, 20 games vs 5000 games
        self.assertGreater(out[1], 0.05)
        self.assertTrue(tau2 > 0)

    def test_decision_finds_effect_and_interaction(self):
        rng = np.random.default_rng(0)
        n = 40000
        opt = rng.integers(0, 3, n)
        E = rng.integers(100, 140, (n, 5))
        p = 0.5 + 0.04 * (opt == 2)
        has_zed = (E == 107).any(axis=1)
        p = p + 0.15 * ((opt == 1) & has_zed)
        y = (rng.random(n) < p).astype(float)
        d = decision(opt.tolist(), y, E)
        by = {o["id"]: o for o in d["options"]}
        self.assertGreater(by[2]["base"], by[0]["base"])
        self.assertGreater(by[1]["dev"].get("107", 0), 0.05)
        others = [v for k, v in by[1]["dev"].items() if k != "107"]
        self.assertLess(max(abs(v) for v in others), 0.05)

    def test_decision_states(self):
        rng = np.random.default_rng(1)
        n = 60000
        opt = rng.integers(0, 2, n)
        E = rng.integers(100, 120, (n, 5))
        S = rng.integers(0, 3, (n, 5))
        fed_zed = ((E == 105) & (S == 2)).any(axis=1)
        y = (rng.random(n) < 0.5 + 0.2 * ((opt == 1) & fed_zed)).astype(float)
        d = decision(opt.tolist(), y, E, S)
        o1 = next(o for o in d["options"] if o["id"] == 1)
        behind, even, fed = o1["devs"]["105"]
        self.assertGreater(fed, 0.06)
        self.assertGreater(fed, even + 0.03)
        self.assertGreater(fed, behind + 0.03)

    def test_thin_data_still_offers_options(self):
        d = decision([1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 3], np.array([1, 0, 1, 1, 0, 1, 0, 0, 1, 0, 1.0]))
        self.assertTrue(d["thin"])
        self.assertEqual({o["id"] for o in d["options"]}, {1, 2})

    def test_exclusive_pairs(self):
        builds = [[1, 2], [1, 3], [2, 4], [3, 4]] * 10 + [[1, 4]] * 5
        pairs = exclusive_pairs(builds, [1, 2, 3, 4])
        self.assertIn([2, 3], pairs)
        self.assertNotIn([1, 2], pairs)


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class LimiterTest(unittest.TestCase):
    def test_respects_windows(self):
        clock = FakeClock()
        lim = SlidingWindowLimiter([(20, 1), (100, 120)], clock=clock, sleep=clock.sleep, margin=0.05)
        start = clock.t
        for _ in range(200):
            lim.acquire()
        times = list(lim.calls)
        # never more than 95 calls in any 120-second window, never more than 19 in 1 s
        for i, t in enumerate(times):
            self.assertLessEqual(sum(1 for u in times if t - 120 < u <= t), 95)
            self.assertLessEqual(sum(1 for u in times if t - 1 < u <= t), 19)
        self.assertGreater(clock.t - start, 120)

    def test_penalize(self):
        clock = FakeClock()
        lim = SlidingWindowLimiter([(20, 1)], clock=clock, sleep=clock.sleep)
        lim.penalize(7)
        start = clock.t
        lim.acquire()
        self.assertGreaterEqual(clock.t - start, 7)

    def test_parse_limits(self):
        self.assertEqual(parse_limits("20:1,100:120"), [(20, 1.0), (100, 120.0)])
        self.assertEqual(parse_limits(None), [])


class FakeResp(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, headers=None):
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError("https://x", code, "err", msg, io.BytesIO(b"{}"))


class ClientTest(unittest.TestCase):
    def make(self, responses):
        calls = []

        def opener(req, timeout=None):
            calls.append(req.full_url)
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        sleeps = []
        c = RiotClient("RGAPI-test", opener=opener, sleep=sleeps.append, log=lambda m: None)
        return c, calls, sleeps

    def test_retry_after_429(self):
        c, calls, sleeps = self.make([
            http_error(429, {"Retry-After": "3", "X-Rate-Limit-Type": "application"}),
            FakeResp(b'["EUW1_1"]', {"X-App-Rate-Limit": "20:1,100:120"}),
        ])
        self.assertEqual(c.match_ids("abc"), ["EUW1_1"])
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(sum(sleeps), 2.9)
        self.assertIn("queue=420", calls[0])
        self.assertIn("europe.api.riotgames.com", calls[0])

    def test_404_and_403(self):
        c, _, _ = self.make([http_error(404)])
        self.assertIsNone(c.match("EUW1_404"))
        c, _, _ = self.make([http_error(403)])
        with self.assertRaises(RiotKeyError):
            c.match("EUW1_1")

    def test_bad_key(self):
        with self.assertRaises(RiotKeyError):
            RiotClient("")

    # -- what would stop an overnight run --------------------------------------------------
    def test_cut_off_download_is_downloaded_again(self):
        # the crash seen on 1 Dec 2026: a timeline cut off in the middle (invalid JSON)
        c, calls, sleeps = self.make([FakeResp(b'{"info": {"frames": [1, 2', {}),
                                      FakeResp(b'{"info": {"frames": [1, 2]}}', {})])
        self.assertEqual(c.timeline("EUW1_1"), {"info": {"frames": [1, 2]}})
        self.assertEqual(len(calls), 2)

    def test_connection_broken_during_download_is_retried(self):
        class Broken(FakeResp):
            def read(self, *a):
                raise http.client.IncompleteRead(b'{"info"')
        c, calls, _ = self.make([Broken(b"", {}), FakeResp(b'{"ok": 1}', {})])
        self.assertEqual(c.match("EUW1_1"), {"ok": 1})

    def test_garbled_answers_skip_only_that_request(self):
        c, calls, _ = self.make([FakeResp(b'{"info": [', {}) for _ in range(riot.GARBLED_TRIES)])
        with self.assertRaises(RiotHTTPError) as ctx:
            c.timeline("EUW1_1")
        self.assertEqual(ctx.exception.status, 0)
        self.assertEqual(len(calls), riot.GARBLED_TRIES)

    def test_waits_for_the_connection_to_come_back(self):
        down = [urllib.error.URLError("no internet") for _ in range(30)]   # ~25 minutes offline
        c, calls, sleeps = self.make(down + [FakeResp(b'["EUW1_1"]', {})])
        self.assertEqual(c.match_ids("abc"), ["EUW1_1"])
        self.assertEqual(len(calls), 31)
        self.assertLessEqual(max(sleeps), riot.MAX_DELAY)
        self.assertGreater(sum(w for w in sleeps if w >= 2), 20 * 60)

    def test_a_request_that_never_gets_an_answer_is_given_up_after_an_hour(self):
        c, calls, sleeps = self.make([ConnectionResetError("dropped") for _ in range(riot.OFFLINE_TRIES)])
        with self.assertRaises(RiotHTTPError) as ctx:
            c.match("EUW1_1")
        self.assertEqual(ctx.exception.status, 0)
        waits = sum(w for w in sleeps if w >= 2)      # the retry waits (the rest: rate limiter)
        self.assertGreater(waits, 55 * 60)
        self.assertLess(waits, 65 * 60)

    def test_server_errors_give_up_after_a_while(self):
        c, calls, sleeps = self.make([http_error(503) for _ in range(riot.SERVER_ERROR_TRIES)])
        with self.assertRaises(RiotHTTPError) as ctx:
            c.match("EUW1_1")
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(len(calls), riot.SERVER_ERROR_TRIES)


if __name__ == "__main__":
    unittest.main()
