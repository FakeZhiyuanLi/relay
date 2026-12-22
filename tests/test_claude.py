"""Claude as the hub's model (provider = "anthropic"), with a stand-in client: no network, no key, no cost."""

import os
import tempfile
import threading
import types
import unittest

from helpers import config

from relay.claude import (FALLBACK_BETA, PRICES, UNKNOWN_PRICE, Claude, ClaudeError, Spend, billed, cost_usd,
                          from_response, to_request)
from relay.config import ConfigError, loads
from relay.hub import ModelQueue
from relay.llm import DirectModel, ModelError
from relay.store import Store

SYSTEM = "You are the relay agent for rack2."


def ns(**kw):
    return types.SimpleNamespace(**kw)


def response(text='{"action": "wait", "args": {"seconds": 60}}', stop="end_turn", model="claude-opus-5-5",
             usage=None, thinking=True, details=None, iterations=None):
    content = []
    if thinking:
        content.append(ns(type="thinking", thinking="", signature="sig"))
    if text is not None:
        content.append(ns(type="text", text=text))
    u = usage or {"input_tokens": 1000, "output_tokens": 500, "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 3000}
    return ns(content=content, stop_reason=stop, model=model, usage=ns(**u, iterations=iterations), stop_details=details)


class FakeClient:
    """Stands in for anthropic.Anthropic: records each request, answers from a list or raises."""

    def __init__(self, answers=None, error=None, gate=None):
        self.requests = []
        self.answers = list(answers or [])
        self.error = error
        self.gate = gate
        self.lock = threading.Lock()
        self.beta = ns(messages=ns(stream=self._stream))

    def _stream(self, **kw):
        client = self

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                return client._create(**kw)

        return Stream()

    def _create(self, **kw):
        with self.lock:
            self.requests.append(kw)
        if self.gate is not None:
            self.gate.wait(5)
        if self.error is not None:
            raise self.error
        return self.answers.pop(0) if self.answers else response()


class APIStatusError(Exception):
    """Shaped like the SDK's: a status code and a message that names no key."""

    def __init__(self, msg, status_code):
        super().__init__(msg)
        self.status_code = status_code


def msgs(*extra):
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "State: ..."}, *extra]


class RequestShape(unittest.TestCase):
    def test_system_goes_top_level_with_a_cache_breakpoint(self):
        req = to_request(msgs(), "claude-opus-5-5", 16000, "high")
        self.assertEqual(req["system"], [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(req["messages"], [{"role": "user", "content": "State: ..."}])
        self.assertEqual(req["thinking"], {"type": "adaptive"})
        self.assertEqual(req["output_config"], {"effort": "high"})
        self.assertEqual(req["max_tokens"], 16000)
        self.assertEqual(req["fallbacks"], "default")
        self.assertEqual(req["betas"], [FALLBACK_BETA])

    def test_no_sampling_or_openai_fields(self):
        req = to_request(msgs(), "claude-sonnet-5-5", 16000, "medium")
        for k in ("temperature", "top_p", "seed", "response_format", "chat_template_kwargs", "stream", "stop"):
            self.assertNotIn(k, req)

    def test_retry_turns_keep_their_order(self):
        req = to_request(msgs({"role": "assistant", "content": "not json"},
                              {"role": "user", "content": "Your last answer was not accepted"}),
                         "claude-opus-5-5", 16000, "high")
        self.assertEqual([m["role"] for m in req["messages"]], ["user", "assistant", "user"])

    def test_same_role_turns_merge_and_late_system_becomes_user_text(self):
        req = to_request(msgs({"role": "system", "content": "late"}, {"role": "user", "content": "again"}),
                         "claude-opus-5-5", 16000, "high")
        self.assertEqual(len(req["messages"]), 1)
        self.assertIn("[note] late", req["messages"][0]["content"])
        self.assertTrue(req["messages"][0]["content"].endswith("again"))

    def test_bad_conversations_are_refused_before_any_call(self):
        for bad in ([{"role": "system", "content": SYSTEM}],
                    msgs({"role": "assistant", "content": "prefill"}),
                    [{"role": "tool", "content": "x"}],
                    [{"role": "user", "content": ["parts"]}],
                    ["not a dict"]):
            with self.assertRaises(ClaudeError):
                to_request(bad, "claude-opus-5-5", 16000, "high")

    def test_no_system_message_means_no_system_field(self):
        req = to_request([{"role": "user", "content": "hi"}], "claude-opus-5-5", 16000, "high")
        self.assertNotIn("system", req)


class ResponseShape(unittest.TestCase):
    def test_text_blocks_only_and_usage_counts_cached_input(self):
        data, cost = from_response(response(text='{"action": "wait"}'), "claude-opus-5-5")
        self.assertAlmostEqual(cost, 0.0146)
        self.assertEqual(data["choices"][0]["message"]["content"], '{"action": "wait"}')
        self.assertEqual(data["usage"]["prompt_tokens"], 4000)
        self.assertEqual(data["usage"]["completion_tokens"], 500)
        self.assertEqual(data["usage"]["claude"]["cache_read_input_tokens"], 3000)

    def test_refusal_is_an_error_with_its_category(self):
        with self.assertRaisesRegex(ClaudeError, "declined.*cyber") as cm:
            from_response(response(stop="refusal", text=None, details=ns(category="cyber")), "claude-opus-5-5")
        self.assertAlmostEqual(cm.exception.cost_usd, 0.0146)  # billed, so counted

    def test_a_cut_off_answer_with_no_text_is_an_error_with_its_cost(self):
        with self.assertRaisesRegex(ClaudeError, "no answer text.*max_tokens") as cm:
            from_response(response(stop="max_tokens", text=None), "claude-opus-5-5")
        self.assertGreater(cm.exception.cost_usd, 0)

    def test_text_cut_off_by_max_tokens_is_still_passed_on(self):
        data, _ = from_response(response(stop="max_tokens", text='{"action": "wa'), "claude-opus-5-5")
        self.assertEqual(data["choices"][0]["finish_reason"], "max_tokens")

    def test_dict_responses_work_too(self):
        data, _ = from_response({"content": [{"type": "text", "text": "x"}], "stop_reason": "end_turn",
                                 "usage": {"input_tokens": 1, "output_tokens": 2}, "model": "m"}, "m")
        self.assertEqual(data["usage"]["prompt_tokens"], 1)


class Cost(unittest.TestCase):
    def test_list_prices(self):
        u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000,
             "cache_read_input_tokens": 1_000_000}
        self.assertAlmostEqual(cost_usd("claude-opus-5-5", u), 4 + 20 + 5 + 0.2)
        self.assertAlmostEqual(cost_usd("claude-sonnet-5-5", u), 2 + 10 + 2.5 + 0.1)
        self.assertAlmostEqual(cost_usd("claude-unknown", u), sum(UNKNOWN_PRICE))  # the highest prices
        self.assertEqual(UNKNOWN_PRICE, (10.0, 12.5, 1.0, 50.0))

    def test_every_attempt_behind_a_fallback_is_priced_at_its_own_model(self):
        its = [ns(type="message", model="claude-opus-5-5", input_tokens=10_000, output_tokens=5_000,
                  cache_read_input_tokens=0, cache_creation_input_tokens=0),
               ns(type="fallback_message", model="claude-opus-5", input_tokens=10_000, output_tokens=1_000,
                  cache_read_input_tokens=0, cache_creation_input_tokens=0),
               ns(type="compaction", model="x", input_tokens=99_999, output_tokens=0,
                  cache_read_input_tokens=0, cache_creation_input_tokens=0)]
        resp = response(model="claude-opus-5", iterations=its,
                        usage={"input_tokens": 10_000, "output_tokens": 1_000})
        cost, summary = billed(resp, "claude-opus-5-5")
        self.assertAlmostEqual(cost, (10_000 * 4 + 5_000 * 20) / 1e6 + (10_000 * 5 + 1_000 * 25) / 1e6)
        self.assertEqual((summary["model"], summary["attempts"], summary["unpriced"]), ("claude-opus-5", 2, []))

    def test_an_unknown_fallback_model_is_charged_high_and_marked(self):
        cost, summary = billed(response(model="claude-new-9", usage={"input_tokens": 1_000_000, "output_tokens": 0}),
                               "claude-opus-5-5")
        self.assertAlmostEqual(cost, UNKNOWN_PRICE[0])
        self.assertEqual(summary["unpriced"], ["claude-new-9"])
        s = Spend(100)
        s.add(cost, summary)
        self.assertEqual(s.unpriced_calls, 1)

    def test_spend_cap(self):
        s = Spend(1.0)
        s.add(0.6)
        self.assertFalse(s.exhausted())
        s.add(0.5)
        self.assertTrue(s.exhausted())
        self.assertFalse(Spend(0).exhausted())
        self.assertTrue(Spend(1.0, spent_usd=1.0).exhausted())

    def test_the_two_models_relay_runs_have_prices(self):
        self.assertIn("claude-opus-5-5", PRICES)
        self.assertIn("claude-sonnet-5-5", PRICES)
        self.assertEqual(PRICES["claude-sonnet-5-6"], (2.00, 2.50, 0.10, 10.00))
        self.assertEqual(PRICES["claude-opus-5-6"], (4.00, 5.00, 0.20, 20.00))
        self.assertNotIn("claude-haiku-5-5", PRICES)  # tiered by prompt length: not priced by this table


class ClaudeCaller(unittest.TestCase):
    def test_a_fallback_is_priced_at_the_model_that_ran(self):
        client = FakeClient([response(model="claude-sonnet-5-5",
                                      usage={"input_tokens": 1_000_000, "output_tokens": 0})])
        _, cost = Claude("claude-opus-5-5", client=client)(msgs(), 16000)
        self.assertAlmostEqual(cost, 2.0)

    def test_sdk_errors_become_claude_errors_with_the_status(self):
        c = Claude("claude-opus-5-5", client=FakeClient(error=APIStatusError("overloaded", 529)))
        with self.assertRaisesRegex(ClaudeError, r"APIStatusError \(HTTP 529\): overloaded"):
            c(msgs(), 16000)

    def test_bad_effort(self):
        with self.assertRaises(ValueError):
            Claude("claude-opus-5-5", effort="extreme", client=FakeClient())


def anthropic_cfg(**model):
    cfg = config()
    cfg.model.provider = "anthropic"
    cfg.model.name = "claude-opus-5-5"
    cfg.model.max_tokens = 16000
    cfg.model.concurrency = 2
    cfg.model.budget_usd = 100.0
    for k, v in model.items():
        setattr(cfg.model, k, v)
    return cfg


class HubQueue(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")

    def queue(self, client, **model):
        cfg = anthropic_cfg(**model)
        return ModelQueue(cfg.model, self.store, "run1", claude=Claude(cfg.model.name, cfg.model.effort,
                                                                         client=client))

    def test_hub_sets_model_effort_and_max_tokens_and_drops_agent_sampling(self):
        client = FakeClient()
        q = self.queue(client, effort="medium")
        status, out = q.call("rack2", 1, {"messages": msgs(), "max_tokens": 2048, "temperature": 0.2,
                                          "response_format": {"type": "json_object"}})
        self.assertEqual(status, 200)
        req = client.requests[0]
        self.assertEqual(req["model"], "claude-opus-5-5")
        self.assertEqual(req["max_tokens"], 16000)
        self.assertEqual(req["output_config"], {"effort": "medium"})
        self.assertNotIn("temperature", req)
        self.assertEqual(out["response"]["choices"][0]["message"]["content"], '{"action": "wait", "args": {"seconds": 60}}')
        calls = self.store.model_calls("run1") if hasattr(self.store, "model_calls") else None
        if calls is not None:
            self.assertEqual(calls[-1]["status"], "ok")

    def test_unsupported_fields_are_still_refused(self):
        status, out = self.queue(FakeClient()).call("rack2", 1, {"messages": msgs(), "tools": []})
        self.assertEqual(status, 400)

    def test_spend_and_budget(self):
        # Each call: 1000 in + 3000 cache read + 500 out on Opus 5.5 = 0.004 + 0.0006 + 0.01 = 0.0146 USD
        q = self.queue(FakeClient(), budget_usd=0.02)
        self.assertEqual(q.call("rack2", 1, {"messages": msgs()})[0], 200)
        self.assertAlmostEqual(q.spend.spent_usd, 0.0146)
        self.assertEqual(q.call("rack2", 1, {"messages": msgs()})[0], 200)
        status, out = q.call("rack2", 1, {"messages": msgs()})
        self.assertEqual(status, 503)
        self.assertIn("budget", out["error"])
        self.assertEqual(q.spend_view()["budget_usd"], 0.02)

    def test_refusals_count_against_the_budget(self):
        q = self.queue(FakeClient([response(stop="refusal", text=None, details=ns(category="reasoning_extraction"))
                                   for _ in range(5)]), budget_usd=0.03)
        statuses = [q.call("rack2", 1, {"messages": msgs()})[0] for _ in range(4)]
        self.assertEqual(statuses, [502, 502, 502, 503])
        self.assertAlmostEqual(q.spend.spent_usd, 3 * 0.0146)
        rows = self.store.model_calls("run1")
        self.assertAlmostEqual(sum(r["cost_usd"] or 0 for r in rows), 3 * 0.0146)

    def test_a_restarted_hub_keeps_what_the_run_spent(self):
        q = self.queue(FakeClient(), budget_usd=0.02)
        q.call("rack2", 1, {"messages": msgs()})
        q.call("vps1", 1, {"messages": msgs()})
        rows = self.store.model_calls("run1")
        self.assertEqual(rows[-1]["model"], "claude-opus-5-5")
        self.assertEqual(rows[-1]["cache_read_tokens"], 3000)
        again = self.queue(FakeClient(), budget_usd=0.02)  # same store and run, as after a restart
        self.assertAlmostEqual(again.spend.spent_usd, 2 * 0.0146)
        self.assertEqual(again.call("rack2", 1, {"messages": msgs()})[0], 503)

    def test_the_budget_is_checked_again_after_the_queue(self):
        gate = threading.Event()
        q = self.queue(FakeClient(gate=gate), budget_usd=0.01, concurrency=1)
        results = []
        first = threading.Thread(target=lambda: results.append(q.call("rack2", 1, {"messages": msgs()})[0]))
        first.start()
        for _ in range(100):
            if q._active:
                break
            threading.Event().wait(0.01)
        second = threading.Thread(target=lambda: results.append(q.call("vps1", 1, {"messages": msgs()})[0]))
        second.start()
        for _ in range(100):
            if q.waiting():
                break
            threading.Event().wait(0.01)
        gate.set()
        first.join(5)
        second.join(5)
        self.assertEqual(sorted(results), [200, 503])

    def test_a_refusal_or_api_error_is_a_502_and_frees_the_slot(self):
        q = self.queue(FakeClient(error=APIStatusError("rate limited", 429)))
        for _ in range(3):  # would hang on the second call if the slot leaked (concurrency 2)
            status, out = q.call("rack2", 1, {"messages": msgs()})
            self.assertEqual(status, 502)
            self.assertIn("HTTP 429", out["error"])
        self.assertEqual(q._active, 0)
        q2 = self.queue(FakeClient([response(stop="refusal", text=None)]))
        self.assertEqual(q2.call("rack2", 1, {"messages": msgs()})[0], 502)
        self.assertEqual(q2._active, 0)

    def test_an_unexpected_exception_is_a_502_too(self):
        q = self.queue(FakeClient(error=RuntimeError("boom")))
        status, out = q.call("rack2", 1, {"messages": msgs()})
        self.assertEqual(status, 502)
        self.assertEqual(q._active, 0)

    def test_one_call_per_agent_still_holds(self):
        gate = threading.Event()
        q = self.queue(FakeClient(gate=gate))
        results = []
        t = threading.Thread(target=lambda: results.append(q.call("rack2", 1, {"messages": msgs()})))
        t.start()
        for _ in range(100):
            if q._active:
                break
            threading.Event().wait(0.01)
        status, out = q.call("rack2", 1, {"messages": msgs()})
        self.assertEqual(status, 429)
        gate.set()
        t.join(5)
        self.assertEqual(results[0][0], 200)

    def test_openai_provider_does_not_build_a_claude_client(self):
        cfg = config()
        q = ModelQueue(cfg.model, self.store, "run1", transport=lambda *a: (200, b"{}"))
        self.assertIsNone(q.claude)
        self.assertIsNone(q.spend_view())


class Direct(unittest.TestCase):
    def test_simulation_model_uses_claude_and_shares_the_cap(self):
        store = Store(":memory:")
        spend = Spend(0.02)
        c = Claude("claude-opus-5-5", client=FakeClient())
        a = DirectModel("", "claude-opus-5-5", "rack2", store=store, run="sim1", max_tokens=16000, claude=c, spend=spend)
        b = DirectModel("", "claude-opus-5-5", "vps1", store=store, run="sim1", max_tokens=16000, claude=c, spend=spend)
        self.assertIn("wait", a(msgs(), {}))
        self.assertIn("wait", b(msgs(), {}))
        with self.assertRaisesRegex(ModelError, "budget"):
            a(msgs(), {})

    def test_errors_are_model_errors(self):
        c = Claude("claude-opus-5-5", client=FakeClient(error=APIStatusError("bad", 400)))
        m = DirectModel("", "claude-opus-5-5", "rack2", claude=c)
        with self.assertRaises(ModelError):
            m(msgs(), {})


class Config(unittest.TestCase):
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "relay.example.toml")) as f:
        BASE = f.read()

    def with_model(self, body):
        start = self.BASE.index("[model]")
        end = self.BASE.index("\n[", start + 1)
        return self.BASE[:start] + "[model]\n" + body + "\n" + self.BASE[end:]

    def test_a_valid_claude_section(self):
        cfg = loads(self.with_model('provider = "anthropic"\nname = "claude-sonnet-5-5"\nmax_tokens = 16000\n'
                                    'effort = "high"\nbudget_usd = 25.0'))
        self.assertEqual(cfg.model.provider, "anthropic")
        self.assertEqual(cfg.model.budget_usd, 25.0)

    def test_refusals(self):
        bad = [
            'provider = "gemini"\nname = "x"',
            'provider = "anthropic"\nmax_tokens = 16000',
            'provider = "anthropic"\nname = "claude-opus-5-5"\nmax_tokens = 2048\nbudget_usd = 5.0',
            'provider = "anthropic"\nname = "claude-opus-5-5"\nmax_tokens = 16000\neffort = "extreme"\nbudget_usd = 5.0',
            'provider = "anthropic"\nname = "claude-opus-5-5"\nmax_tokens = 16000\nbudget_usd = -1.0',
            'provider = "anthropic"\nname = "claude-opus-5-5"\nmax_tokens = 16000',  # no budget
            'provider = "anthropic"\nname = "claude-opus-5-5"\nmax_tokens = 16000\nbudget_usd = 0.0',
            'provider = "anthropic"\nname = "claude-new-9"\nmax_tokens = 16000\nbudget_usd = 5.0',
            'provider = "anthropic"\nname = "claude-haiku-5-5"\nmax_tokens = 16000\nbudget_usd = 5.0',
        ]
        for body in bad:
            with self.assertRaises(ConfigError, msg=body):
                loads(self.with_model(body))

    def test_the_example_runs_claude_opus(self):
        mc = loads(self.BASE).model
        self.assertEqual((mc.provider, mc.name, mc.effort), ("anthropic", "claude-opus-5-5", "high"))
        self.assertGreater(mc.budget_usd, 0)

    def test_the_code_default_stays_openai(self):
        self.assertEqual(loads(self.with_model('name = "local"')).model.provider, "openai")


class AgentPrompt(unittest.TestCase):
    def test_the_answer_format_asks_for_no_reasoning_field(self):
        # A "reasoning" field in JSON output is a listed trigger for Claude's billed reasoning_extraction
        # refusal, which has no fallback. "why" (one short sentence) stays.
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "relay", "agent.py")) as f:
            src = f.read()
        start = src.index("Answer with exactly one JSON object")
        block = src[start:start + 800]
        self.assertNotIn("reasoning", block)
        self.assertIn('"why"', block)


if __name__ == "__main__":
    unittest.main()
