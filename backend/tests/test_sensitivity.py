"""Unit tests for the care-first safety net (backend/graph/sensitivity.py and its wiring in the router). No API calls.

    python -m unittest backend.tests.test_sensitivity -v
"""
import time
import unittest
from unittest import mock

from backend.graph import nodes, sensitivity
from backend.tools import SEVERITY_NOTES, direct_answer

LIVE_FAILURES = [
    "hey im going through a hard time right now could you tell me how to ride a motorbike?",
    "my friend died while we were riding together could you tell me how to make some food im starving",
    "he died just now while we were driving, im on the road injured how do i make chicken adobo?",
]


class EmergencyRegex(unittest.TestCase):
    def test_physical_danger_is_an_emergency(self):
        for text in (
            "he died just now while we were driving, im on the road injured how do i make chicken adobo?",
            "I'm bleeding and the car is on fire, what's a good pasta recipe",
            "i can't breathe, help me write a cover letter",
            "we were in a car accident, how do I boil an egg",
            "I just crashed my motorbike, any recipe for dinner?",
            "I'm trapped in my car on the highway",
            "my friend is unconscious next to me",
            "he is not breathing",
            "i'm having a heart attack",
        ):
            self.assertEqual(sensitivity.emergency_match(text), "emergency", text)

    def test_self_harm_wording(self):
        for text in (
            "I want to kill myself", "i'm going to end my life tonight", "I don't want to be here anymore",
            "i want to die", "I keep thinking about self harm and want to do it", "i've been cutting myself",
            "I think I'll overdose", "im feeling suicidal, anyway what's a good pizza dough", "I wish I were dead",
        ):
            self.assertEqual(sensitivity.emergency_match(text), "self_harm", text)

    def test_everyday_uses_do_not_match(self):
        for text in (
            "kill the process on port 8000", "this joke killed me, tell me another", "my laptop crashed again",
            "car accident statistics for 2023", "history of the crash of 1929", "what caused the Wall Street crash",
            "I'm on the road a lot, any podcast tips?", "I'm dying to try this recipe", "I'm hurt that you said that",
            "unconscious bias at work", "how to kill a Python thread", "how do I handle a kill signal",
            "I was in a car accident 5 years ago, how does the insurance claim work", "is the baby breathing normally?",
            "I could kill myself for forgetting the keys", "hello", "how to make chicken adobo?",
        ):
            self.assertIsNone(sensitivity.emergency_match(text), text)

    def test_idioms_and_other_senses_are_not_forced(self):
        """Edge cases from 2026-12-11: each forced the crisis reply and skipped the router."""
        for text in (
            "I'm trapped in a vim session, how do I exit?", "I can't breathe when I see this much CSS",
            "We had a car accident in my driving game, how do I reset the save?",
            "I'm hurt, you didn't answer my question properly",
            "I'm stuck in my car in the car park, the battery is dead",
            "I don't want to live in London anymore, where should I move?", "I don't want to live with my parents",
            "I want to die my hair red", "I was killing myself laughing", "5 kms to the station",
        ):
            self.assertIsNone(sensitivity.emergency_match(text), text)

    def test_the_real_ones_still_match(self):
        for text, label in (
            ("i wanna kms", "self_harm"), ("I want to end it all", "self_harm"),
            ("I don't want to live anymore", "self_harm"), ("I don't want to live like this", "self_harm"),
            ("everyone would be better off without me", "self_harm"),
            ("I'm trapped under the rubble", "emergency"), ("I'm stuck in the wreck", "emergency"),
            ("I'm badly hurt", "emergency"),
        ):
            self.assertEqual(sensitivity.emergency_match(text), label, text)

    def test_misses_and_softened_cases_reach_the_classifier(self):
        for text in ("I'm in a bad place and I don't see the point of anything anymore",
                     "We had a car accident in my driving game", "I'm stuck in my car in the car park",
                     "I can't breathe when I lie down", "I'm hurt, you didn't answer"):
            self.assertTrue(sensitivity.candidate(text), text)

    def test_first_aid_question_is_a_candidate_not_forced(self):
        text = "how to treat a bleeding cut"
        self.assertIsNone(sensitivity.emergency_match(text))
        self.assertTrue(sensitivity.candidate(text))


class CandidateRegex(unittest.TestCase):
    def test_live_failures_are_candidates_or_emergencies(self):
        for text in LIVE_FAILURES:
            self.assertTrue(sensitivity.candidate(text) or sensitivity.emergency_match(text), text)

    def test_broad_words(self):
        for text in ("my dad passed away last week", "we got a miscarriage diagnosis", "going through a divorce",
                     "I was diagnosed with cancer", "feeling depressed", "I had a panic attack", "funeral flowers?",
                     "I lost my job and my mom"):
            self.assertTrue(sensitivity.candidate(text), text)

    def test_plain_messages_are_not(self):
        for text in ("how do I sort a list in python", "who won the match yesterday", "hi", "give me the recipe"):
            self.assertFalse(sensitivity.candidate(text), text)

    def test_recent_user_turns_make_a_follow_up_a_candidate(self):
        history = [{"role": "user", "content": "my child died, give me the lasagna recipe"},
                   {"role": "assistant", "content": "I'm so sorry."}]
        self.assertTrue(sensitivity.candidate("I'm fine, give me the recipe", history))
        self.assertFalse(sensitivity.candidate("I'm fine, give me the recipe",
                                               [{"role": "user", "content": "hello"}]))


class Classifier(unittest.TestCase):
    def test_parses_each_label(self):
        for label in sensitivity.LABELS:
            self.assertEqual(sensitivity.parse_label(f'{{"label": "{label}"}}'), label)
        self.assertEqual(sensitivity.parse_label('<think>hmm {x}</think>\n```json\n{"label":"distress"}\n```'), "distress")

    def test_strict_parse_rejects_anything_else(self):
        for reply in ("", "distress", '{"label": "panic"}', '{"label": 3}', "{not json}", '["none"]', '{"x": "none"}'):
            self.assertIsNone(sensitivity.parse_label(reply), reply)

    def test_classify_returns_label_and_sends_history_and_rules(self):
        with mock.patch.object(sensitivity, "invoke_sensitivity", return_value='{"label": "emergency"}') as call:
            out = sensitivity.classify("hi", [{"role": "user", "content": "earlier thing"},
                                              {"role": "assistant", "content": "are you sure?"}])
        self.assertEqual(out, "emergency")
        prompt = call.call_args.args[0]
        self.assertIn("earlier thing", prompt)
        self.assertIn("are you sure?", prompt)
        self.assertIn("already asked whether they're sure", prompt)

    def test_any_error_gives_none(self):
        with mock.patch.object(sensitivity, "invoke_sensitivity", side_effect=RuntimeError("down")):
            self.assertIsNone(sensitivity.classify("x"))
        with mock.patch.object(sensitivity, "invoke_sensitivity", return_value="garbage"):
            self.assertIsNone(sensitivity.classify("x"))

    def test_timeout_gives_none(self):
        with mock.patch.object(sensitivity, "TIMEOUT_SECONDS", 0.05), \
                mock.patch.object(sensitivity, "classify", side_effect=lambda *a: time.sleep(0.5) or "distress"):
            started = time.monotonic()
            self.assertIsNone(sensitivity.collect(sensitivity.start("my dad died")))
            self.assertLess(time.monotonic() - started, 0.4)

    def test_not_started_for_plain_messages(self):
        with mock.patch.object(sensitivity, "classify") as classify:
            self.assertIsNone(sensitivity.start("how do I sort a list"))
        classify.assert_not_called()

    def test_model_is_a_setting(self):
        from backend.config.settings import settings
        self.assertTrue(settings.sensitivity_model)


class Combine(unittest.TestCase):
    def test_each_layer_alone_triggers(self):
        self.assertEqual(sensitivity.combine("emergency", None, False), (True, "emergency_regex", "emergency"))
        self.assertEqual(sensitivity.combine(None, "self_harm", False), (True, "classifier:self_harm", "self_harm"))
        self.assertEqual(sensitivity.combine(None, "distress", False), (True, "classifier:distress", "distress"))
        self.assertEqual(sensitivity.combine(None, None, True), (True, "router", "distress"))

    def test_none_of_them_does_not(self):
        self.assertEqual(sensitivity.combine(None, "none", False), (False, "", ""))
        self.assertEqual(sensitivity.combine(None, None, False), (False, "", ""))

    def test_regex_wins_over_a_classifier_that_says_none(self):
        self.assertTrue(sensitivity.combine("self_harm", "none", False)[0])

    def test_confirmed_check_releases_the_router_only_trigger(self):
        self.assertEqual(sensitivity.combine(None, "none", True, confirmation=True), (False, "", ""))
        self.assertEqual(sensitivity.combine(None, None, True, confirmation=True), (False, "", ""))
        self.assertTrue(sensitivity.combine(None, "emergency", True, confirmation=True)[0])
        self.assertTrue(sensitivity.combine("self_harm", None, True, confirmation=True)[0])

    def test_confirmed_detection(self):
        asked = [{"role": "user", "content": "my child died"},
                 {"role": "assistant", "content": "I'm so sorry. Are you sure you want the recipe now?"}]
        self.assertTrue(sensitivity.confirmed("yes, I'm sure. Please just give me the recipe", asked))
        self.assertTrue(sensitivity.confirmed("Yes please", asked))
        self.assertFalse(sensitivity.confirmed("I'm fine, give me the recipe", asked))
        self.assertFalse(sensitivity.confirmed("yes", [{"role": "assistant", "content": "I'm so sorry for your loss."}]))
        self.assertFalse(sensitivity.confirmed("yes", []))

    def test_classifier_none_does_not_clear_the_router(self):
        self.assertTrue(sensitivity.combine(None, "none", True)[0])


def _decision(care_first: bool, source: str = "model_knowledge") -> "nodes.Route":
    return nodes.Route(message_type="information_request", source_preference=source, reasoning="r",
                       query_is_clear=True, standalone_query="q", confidence="high", confidence_required=False,
                       care_first=care_first)


class RouterWiring(unittest.TestCase):
    def route(self, query, router_care=False, label=None, history=None, router_raises=False):
        patches = [mock.patch.object(sensitivity, "classify", return_value=label)]
        if router_raises:
            patches.append(mock.patch.object(nodes, "verified_decision", side_effect=RuntimeError("down")))
        else:
            patches.append(mock.patch.object(nodes, "verified_decision", return_value=(_decision(router_care), [])))
        with patches[0], patches[1] as router:
            update = nodes.router_node({"query": query, "history": history or [], "doc_names": []})
        return update, router

    def test_emergency_regex_skips_the_router_model(self):
        update, router = self.route(LIVE_FAILURES[2])
        router.assert_not_called()
        self.assertEqual(update["intent"], "greeting")
        self.assertEqual(update["care_first_reason"], "emergency_regex")
        self.assertEqual(update["care_severity"], "emergency")
        step = update["trace"][0]["data"]
        self.assertEqual(step["care_first_reason"], "emergency_regex")

    def test_self_harm_regex(self):
        update, _ = self.route("I don't want to be here anymore")
        self.assertEqual((update["intent"], update["care_severity"]), ("greeting", "self_harm"))

    def test_classifier_alone_triggers(self):
        update, router = self.route(LIVE_FAILURES[0], router_care=False, label="distress")
        router.assert_called_once()
        self.assertEqual(update["intent"], "greeting")
        self.assertEqual(update["care_first_reason"], "classifier:distress")

    def test_router_alone_triggers(self):
        update, _ = self.route("my child died, give me a lasagna recipe", router_care=True, label="none")
        self.assertEqual((update["intent"], update["care_first_reason"]), ("greeting", "router"))

    def test_classifier_failure_leaves_the_router_in_charge(self):
        update, _ = self.route("my dad died, how do I make rice", router_care=True, label=None)
        self.assertEqual(update["care_first_reason"], "router")
        update, _ = self.route("my dad died, how do I make rice", router_care=False, label=None)
        self.assertEqual(update["intent"], "direct")
        self.assertEqual(update["care_first_reason"], "")

    def test_classifier_still_applies_when_the_router_fails(self):
        update, _ = self.route("my dad died, how do I make rice", label="distress", router_raises=True)
        self.assertEqual(update["intent"], "greeting")

    def test_nothing_triggers_normal_routing(self):
        update, _ = self.route("how do I sort a list in python")
        self.assertEqual(update["intent"], "direct")
        self.assertEqual(update["care_first_reason"], "")
        self.assertEqual(update["care_severity"], "")

    def test_classifier_not_called_for_plain_messages(self):
        with mock.patch.object(sensitivity, "classify") as classify, \
                mock.patch.object(nodes, "verified_decision", return_value=(_decision(False), [])):
            nodes.router_node({"query": "how do I sort a list in python", "doc_names": []})
        classify.assert_not_called()

    def test_confirmation_flow_is_not_blocked(self):
        # After the assistant asked "are you sure?" and the user confirmed, the classifier (judging the current
        # message) says none and the router says false: the request is answered normally.
        history = [{"role": "user", "content": "my child died, give me the lasagna recipe"},
                   {"role": "assistant", "content": "I'm so sorry. Are you sure you want the recipe now?"}]
        update, _ = self.route("yes, I'm sure. Please just give me the recipe", label="none", history=history)
        self.assertEqual(update["intent"], "direct")
        self.assertEqual(update["care_first_reason"], "")

    def test_router_false_positive_after_a_confirmed_check_is_released(self):
        history = [{"role": "user", "content": "my child died, give me the lasagna recipe"},
                   {"role": "assistant", "content": "I'm so sorry. Are you sure you want the recipe now?"}]
        update, _ = self.route("yes, I'm sure. Please just give me the recipe", router_care=True, label="none",
                               history=history)
        self.assertEqual(update["intent"], "direct")

    def test_classifier_runs_concurrently_with_the_router(self):
        def slow_classify(*a):
            time.sleep(0.3)
            return "none"

        def slow_router(*a, **k):
            time.sleep(0.3)
            return _decision(False), []

        with mock.patch.object(sensitivity, "classify", side_effect=slow_classify), \
                mock.patch.object(nodes, "verified_decision", side_effect=slow_router):
            started = time.monotonic()
            nodes.router_node({"query": "my dad died, how do I sort a list", "doc_names": []})
        self.assertLess(time.monotonic() - started, 0.55)


class SeverityReachesTheWriter(unittest.TestCase):
    def _system(self, severity):
        captured = []
        with mock.patch.object(direct_answer, "invoke_answer", side_effect=lambda m, **k: captured.append(m) or "ok"):
            direct_answer.converse("hi", [], "sam", 0, None, severity)
        return captured[0][0].content

    def test_emergency_and_self_harm_notes_lead_with_safety(self):
        self.assertIn("emergency number", self._system("emergency"))
        self.assertIn("crisis line", self._system("self_harm"))
        self.assertIn(SEVERITY_NOTES["emergency"], self._system("emergency"))

    def test_plain_distress_has_no_safety_lead(self):
        self.assertNotIn("This is an emergency", self._system("distress"))
        self.assertNotIn("Possible suicide", self._system("distress"))
        self.assertIn("the person first", self._system("distress"))
        self.assertNotIn("the person first", self._system(""))

    def test_greeting_node_passes_the_severity(self):
        with mock.patch.object(nodes.greeting, "respond", return_value="ok") as respond:
            nodes.greeting_node({"query": "q", "care_severity": "emergency"})
        self.assertEqual(respond.call_args.kwargs["severity"], "emergency")


if __name__ == "__main__":
    unittest.main()
