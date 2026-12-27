"""Parity tests for features preserved from the predecessor package.

Each class maps to one preserved feature: steering patterns, brief facial
movement, activation/valence, raw PCM acoustic extraction, weighted
convergence, earpiece rendering/TTS degradation, sensitive-feature
screening, and the pure-function tool surface. Vocabulary stays in
observation/cue terms throughout.
"""

import base64
import math
import struct
import unittest

from cueliez import tool_surface as ts
from cueliez.delivery.earpiece import EarpieceTTS, render_earpiece_cues
from cueliez.observations.acoustic_raw import (
    RawAcousticObserver,
    baseline_deviation,
    extract_pcm_features,
    pcm_to_samples,
)
from cueliez.observations.activation import (
    ActivationValenceObserver,
    estimate_activation_valence,
)
from cueliez.observations.facial_movement import (
    FacialMovementObserver,
    region_means,
    to_grayscale_rows,
)
from cueliez.observations.multimodal import (
    WeightedConvergenceObserver,
    fuse_weighted_convergence,
)
from cueliez.observations.steering import ConversationalSteeringObserver, steering_score
from cueliez.screening import SENSITIVE_HINTS, screen_features, screen_observations


def _pcm(amplitude=12000, freq=150.0, seconds=1.0, sample_rate=16000):
    return b"".join(
        struct.pack("<h", int(amplitude * math.sin(2 * math.pi * freq * i / sample_rate)))
        for i in range(int(sample_rate * seconds))
    )


class TestSteeringPatterns(unittest.TestCase):
    def test_all_four_families_and_cap(self):
        score, indicators = steering_score(
            "You must do it, everyone knows, moving on, what matters is "
            "this, always and never, sort of, that's a good question.")
        self.assertEqual(score, 0.65)  # hard cap preserved
        kinds = {i["kind"] for i in indicators}
        self.assertEqual(kinds, {"noncommittal_phrasing", "pressure_phrasing",
                                 "topic_steering_phrasing", "absolute_language"})

    def test_weighting_preserved(self):
        # one pressure pattern (0.25) + one absolute pattern (0.10)
        score, _ = steering_score("You must answer, always.")
        self.assertAlmostEqual(score, 0.35)

    def test_observer_emits_neutral_observation(self):
        result = ConversationalSteeringObserver().observe([
            {"role": "officer", "text": "You must tell me, everyone knows."},
            {"role": "subject", "text": "You must, everyone knows that, moving on now."},
            {"role": "subject", "text": "I arrived at nine and left at ten."},
        ])
        self.assertEqual(len(result.observations), 1)
        obs = result.observations[0].to_dict()
        self.assertEqual(obs["label"], "conversational_steering_patterns_observed")
        self.assertEqual(obs["category"], "linguistic")
        self.assertEqual(obs["turn_index"], 1)
        self.assertLessEqual(obs["confidence"]["score"], 0.65)
        self.assertIn("source_text", obs["evidence"])

    def test_short_and_clean_segments_emit_nothing(self):
        observer = ConversationalSteeringObserver()
        self.assertEqual(observer.observe_text("hi").observations, [])
        self.assertEqual(
            observer.observe_text("The meeting ended at noon on Tuesday.").observations, [])


class TestFacialMovement(unittest.TestCase):
    def test_grayscale_conversion_number_and_rgb_rows(self):
        rows = to_grayscale_rows([[0, 255], [128, 64]])
        self.assertEqual(rows[0], [0.0, 1.0])
        rgb = to_grayscale_rows([[(255, 0, 0), (0, 255, 0)]])
        self.assertAlmostEqual(rgb[0][0], 0.299, places=3)
        self.assertAlmostEqual(rgb[0][1], 0.587, places=3)
        self.assertIsNone(to_grayscale_rows([[1, 2], [3]]))  # ragged
        self.assertIsNone(to_grayscale_rows("not a frame"))
        self.assertIsNone(to_grayscale_rows(None))

    def test_region_means_bands(self):
        frame = [[0.0] * 30 for _ in range(10)] + \
                [[0.5] * 30 for _ in range(10)] + \
                [[1.0] * 30 for _ in range(10)]
        regions = region_means(frame)
        self.assertEqual(regions["brow_center"], 0.0)
        self.assertEqual(regions["nose"], 0.5)
        self.assertEqual(regions["mouth"], 1.0)
        self.assertAlmostEqual(regions["global"], 0.5)

    def test_spike_after_calm_frames(self):
        observer = FacialMovementObserver()
        calm = [[0.5] * 30 for _ in range(30)]
        self.assertEqual(observer.process_frame(calm).observations, [])
        self.assertEqual(observer.process_frame(calm).observations, [])
        changed = [[0.9] * 30 for _ in range(30)]
        result = observer.process_frame(changed)
        self.assertEqual(len(result.observations), 1)
        obs = result.observations[0].to_dict()
        self.assertEqual(obs["label"], "brief_facial_movement_observed")
        self.assertEqual(obs["category"], "visual")
        self.assertGreater(obs["evidence"]["motion_energy"], 0.3)
        self.assertGreater(obs["evidence"]["spike"], 0.9)
        self.assertEqual(obs["evidence"]["interpretation"],
                         "brief_facial_movement_candidate")

    def test_baseline_deviation_contributes(self):
        observer = FacialMovementObserver()
        calm = [[0.2] * 30 for _ in range(30)]
        observer.set_baseline({"regions": region_means(calm)})
        result = observer.process_frame([[0.8] * 30 for _ in range(30)])
        self.assertEqual(len(result.observations), 1)
        self.assertTrue(result.observations[0].evidence["has_baseline"])
        self.assertGreater(result.observations[0].evidence["max_region_deviation"], 0.3)

    def test_bad_frame_is_a_note_not_a_cue(self):
        result = FacialMovementObserver().process_frame([[1, 2], [3]])
        self.assertEqual(result.observations, [])
        self.assertIn("bad_frame", result.notes)


class TestActivationValence(unittest.TestCase):
    AUDIO = {"rms": 0.2, "pitch_hz": 200.0, "burst_rate": 5.0,
             "energy_var": 0.04, "zcr": 0.05}
    FACE = {"regions": {"mouth": 0.8, "brow_center": 0.2, "global": 0.6},
            "motion": 0.05, "face_size": 6000}

    def test_estimate_from_both_dicts(self):
        estimate = estimate_activation_valence(self.AUDIO, self.FACE)
        self.assertEqual(estimate["modalities"], ["audio", "video"])
        self.assertGreater(estimate["activation"], 0.5)
        self.assertGreater(estimate["valence"], 0)
        self.assertEqual(estimate["quadrant"],
                         "higher_activation_positive_valence_side")

    def test_estimate_audio_only_and_no_input(self):
        estimate = estimate_activation_valence(audio_features=self.AUDIO)
        self.assertEqual(estimate["modalities"], ["audio"])
        self.assertAlmostEqual(estimate["valence"], 0.2)  # .15 + .10 - .05
        self.assertIsNone(estimate_activation_valence())
        self.assertIsNone(estimate_activation_valence({}, {}))

    def test_observer_categories_follow_modalities(self):
        observer = ActivationValenceObserver()
        both = observer.process_features(self.AUDIO, self.FACE).observations[0]
        self.assertEqual(both.category, "multimodal")
        self.assertEqual(both.evidence["categories"], ["prosody", "visual"])
        audio_only = observer.process_features(audio_features=self.AUDIO).observations[0]
        self.assertEqual(audio_only.category, "prosody")
        self.assertEqual(observer.process_features().observations, [])


class TestRawAcoustic(unittest.TestCase):
    def test_feature_extraction_from_pcm(self):
        features = extract_pcm_features(_pcm())
        self.assertAlmostEqual(features["pitch_hz"], 150.0, delta=5.0)
        self.assertGreater(features["rms"], 0.2)
        self.assertGreater(features["zcr"], 0)
        self.assertEqual(features["n_samples"], 16000.0)
        self.assertAlmostEqual(features["duration_s"], 1.0)
        self.assertIn("energy_var", features)
        self.assertIn("burst_rate", features)

    def test_sample_inputs_and_rejection(self):
        self.assertEqual(len(pcm_to_samples(_pcm(seconds=0.1))), 1600)
        self.assertEqual(pcm_to_samples([0.1, -0.2, 0.3]), [0.1, -0.2, 0.3])
        self.assertIsNone(pcm_to_samples("nope"))
        self.assertIsNone(extract_pcm_features(_pcm(seconds=0.001)))  # too short
        float_pcm = struct.pack("<400f", *([0.25] * 400))
        self.assertIsNotNone(extract_pcm_features(float_pcm, sample_width=4))

    def test_baseline_deviation_weighting(self):
        baseline = {"rms": 0.02, "energy_var": 0.001, "zcr": 0.02,
                    "burst_rate": 2.0, "pitch_hz": 120.0}
        current = {"rms": 0.06, "energy_var": 0.001, "zcr": 0.02,
                   "burst_rate": 2.0, "pitch_hz": 180.0}
        score, detail = baseline_deviation(current, baseline)
        # rms ratio 3 -> capped contrib 1.0 * 0.25; pitch shift 50% -> 0.2
        self.assertAlmostEqual(score, 0.45)
        self.assertIn("rms", detail)
        self.assertEqual(baseline_deviation(current, None)[0], 0.0)

    def test_observer_deviation_cue_and_near_baseline(self):
        observer = RawAcousticObserver()
        observer.set_baseline(extract_pcm_features(_pcm(amplitude=1000)))
        loud = observer.process_audio(_pcm(amplitude=12000))
        self.assertEqual(len(loud.observations), 1)
        obs = loud.observations[0].to_dict()
        self.assertEqual(obs["label"], "acoustic_deviation_from_baseline_observed")
        self.assertEqual(obs["category"], "prosody")
        self.assertEqual(obs["evidence"]["interpretation"],
                         "elevated_acoustic_deviation")
        quiet = observer.process_audio(_pcm(amplitude=1000))
        self.assertEqual(quiet.observations, [])
        self.assertIn("near_baseline", quiet.notes)


class TestWeightedConvergence(unittest.TestCase):
    def test_caps_and_elevated_family_count(self):
        fused = fuse_weighted_convergence(
            {"voice_acoustic": 0.9, "facial_movement": 0.9,
             "steering": 0.6, "activation": 0.8})
        self.assertEqual(fused["converging_families"], 4)
        self.assertEqual(fused["fused_score"], 0.75)  # hard cap preserved
        self.assertLessEqual(fused["confidence"], 0.70)
        self.assertEqual(fused["interpretation"], "multiple_converging_indicators")

    def test_single_family_is_dampened(self):
        fused = fuse_weighted_convergence({"voice_acoustic": 1.0})
        self.assertEqual(fused["converging_families"], 1)
        self.assertLessEqual(fused["fused_score"], 0.35)
        self.assertEqual(fused["interpretation"], "single_indicator_only")

    def test_no_input_and_below_thresholds(self):
        self.assertEqual(fuse_weighted_convergence([])["interpretation"], "no_input")
        fused = fuse_weighted_convergence({"voice_acoustic": 0.1, "steering": 0.1})
        self.assertEqual(fused["converging_families"], 0)
        self.assertEqual(fused["interpretation"], "no_converging_indicators")

    def test_observer_over_real_observations(self):
        steering = ConversationalSteeringObserver().observe_text(
            "You must, everyone knows that, moving on now.").to_dicts()
        acoustic = RawAcousticObserver()
        acoustic.set_baseline(extract_pcm_features(_pcm(amplitude=1000)))
        voice = acoustic.process_audio(_pcm(amplitude=12000)).to_dicts()
        result = WeightedConvergenceObserver().observe_observations(steering + voice)
        self.assertEqual(len(result.observations), 1)
        obs = result.observations[0].to_dict()
        self.assertEqual(obs["label"], "weighted_indicator_convergence_observed")
        self.assertEqual(obs["evidence"]["converging_families"], 2)
        self.assertEqual(obs["evidence"]["categories"], ["linguistic", "prosody"])
        single = WeightedConvergenceObserver().observe_observations(steering)
        self.assertEqual(single.observations, [])


class TestEarpiece(unittest.TestCase):
    def _acoustic_obs(self, deviation=0.6, score=0.6):
        return {"label": "acoustic_deviation_from_baseline_observed",
                "category": "prosody", "cue_id": "cue-x",
                "confidence": {"score": score, "model_id": "m/v1"},
                "evidence": {"interpretation": "elevated_acoustic_deviation",
                             "baseline_deviation": deviation}}

    def test_rendering_mode_wording_and_priority(self):
        cues = render_earpiece_cues([self._acoustic_obs()], mode="government")
        self.assertEqual(len(cues), 1)
        self.assertIn("Consider slowing pace", cues[0].text)
        self.assertIn("deviation 0.60", cues[0].text)
        self.assertEqual(cues[0].priority, 3)  # deviation >= 0.55
        self.assertEqual(cues[0].observation_cue_id, "cue-x")
        therapy = render_earpiece_cues([self._acoustic_obs()], mode="therapy")
        self.assertIn("rise noted", therapy[0].text)

    def test_confidence_gate(self):
        self.assertEqual(render_earpiece_cues([self._acoustic_obs(score=0.44)]), [])
        facial = {"label": "brief_facial_movement_observed", "category": "visual",
                  "confidence": {"score": 0.42, "model_id": "m/v1"},
                  "evidence": {"interpretation": "brief_facial_movement_candidate",
                               "movement_score": 0.6}}
        self.assertEqual(len(render_earpiece_cues([facial])), 1)  # lower gate

    def test_tts_degrades_to_stdout(self):
        lines = []
        tts = EarpieceTTS(prefer="stdout", printer=lines.append)
        self.assertEqual(tts.backend, "stdout")
        self.assertEqual(tts.speak("Activation shift noted."), "stdout")
        self.assertEqual(lines, ["[earpiece] Activation shift noted."])
        self.assertEqual(tts.speak("  "), "none")

    def test_tts_uses_system_speech_when_present(self):
        calls = []
        tts = EarpieceTTS(prefer="espeak",
                          which=lambda name: "/usr/bin/espeak" if name == "espeak" else None,
                          runner=lambda cmd, **kw: calls.append(cmd))
        self.assertEqual(tts.backend, "espeak")
        self.assertEqual(tts.speak("Cue text."), "espeak")
        self.assertEqual(calls[0][0], "/usr/bin/espeak")
        self.assertIn("Cue text.", calls[0])


class TestScreening(unittest.TestCase):
    def test_hint_keys_flagged_values_never_echoed(self):
        findings = screen_features({
            "api_key": "DO-NOT-ECHO-1",
            "nested": {"contact_email": "DO-NOT-ECHO-2"},
            "items": [{"phone_number": "DO-NOT-ECHO-3"}],
            "rms": 0.5,
            "token_count": 3,  # numeric value: no finding
        })
        self.assertEqual(len(findings), 3)
        blob = repr(findings)
        self.assertNotIn("DO-NOT-ECHO", blob)
        by_hint = {f["hint"]: f for f in findings}
        self.assertEqual(by_hint["api_key"]["severity"], "high")
        self.assertEqual(by_hint["api_key"]["kind"], "credential_shaped_key")
        self.assertEqual(by_hint["email"]["path"], "nested.contact_email")
        self.assertEqual(by_hint["phone"]["path"], "items[0].phone_number")

    def test_clean_features_and_observation_screening(self):
        self.assertEqual(screen_features({"rms": 0.1, "regions": {"mouth": 0.5}}), [])
        self.assertIn("ssn", SENSITIVE_HINTS)
        obs = [{"label": "x_observed", "evidence": {"secret_note": "DO-NOT-ECHO"}}]
        findings = screen_observations(obs)
        self.assertEqual(findings[0]["signal"], "x_observed")
        self.assertNotIn("DO-NOT-ECHO", repr(findings))


class TestToolSurface(unittest.TestCase):
    def setUp(self):
        ts._SESSIONS.clear()
        ts._TRAINING_ACK.clear()

    def _government_session(self):
        ts.cue_acknowledge_training("op-1")
        started = ts.cue_start_session(
            mode="government", consent=True, consent_attested_by="op-1",
            operator_id="op-1", jurisdiction="CO",
            modality_consents=["audio_features", "camera"])
        self.assertTrue(started["ok"], started)
        return started["session_id"]

    def test_gates_fail_closed(self):
        no_consent = ts.cue_start_session(mode="government", operator_id="op-1")
        self.assertFalse(no_consent["ok"])
        prohibited = ts.cue_start_session(
            mode="generic", intended_uses=["automated_detention"])
        self.assertFalse(prohibited["ok"])
        self.assertEqual(prohibited["error_code"], "prohibited_use")
        generic = ts.cue_start_session(mode="generic")
        self.assertTrue(generic["ok"])
        # audio input needs modality consent even in generic mode
        fed = ts.cue_feed_audio(generic["session_id"],
                                base64.b64encode(_pcm()).decode())
        self.assertFalse(fed["ok"])
        self.assertEqual(fed["error_code"], "modality_consent_required")

    def test_full_session_flow_and_dual_control_seal(self):
        sid = self._government_session()
        baseline = ts.cue_set_baseline(
            sid, base64.b64encode(_pcm(amplitude=1000)).decode())
        self.assertTrue(baseline["ok"], baseline)
        fed = ts.cue_feed_audio(sid, base64.b64encode(_pcm()).decode())
        self.assertTrue(fed["ok"], fed)
        self.assertTrue(fed["observations"])
        transcript = ts.cue_feed_transcript(
            sid, "You must, everyone knows that, moving on, what matters is this always.")
        self.assertTrue(transcript["ok"], transcript)
        frame = ts.cue_feed_frame(sid, [[0.5] * 30 for _ in range(30)])
        self.assertTrue(frame["ok"], frame)

        cues = ts.cue_get_cues(sid)
        self.assertTrue(cues["ok"])
        self.assertGreater(cues["count"], 0)
        self.assertTrue(cues["high_priority_ids"])
        acked = ts.cue_acknowledge_cue(sid, cues["cues"][0]["id"])
        self.assertTrue(acked["ok"])

        blocked = ts.cue_seal_session(sid)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error_code"], "dual_control_incomplete")
        for cue_id in cues["high_priority_ids"]:
            dual = ts.cue_dual_acknowledge(sid, cue_id, "officer-a", "officer-b")
            self.assertTrue(dual["ok"], dual)
        same = ts.cue_dual_acknowledge(sid, cues["high_priority_ids"][0],
                                       "officer-a", "officer-a")
        self.assertFalse(same["ok"])

        sealed = ts.cue_seal_session(sid)
        self.assertTrue(sealed["ok"], sealed)
        package = sealed["package"]
        self.assertEqual(package["epistemic_status"], "observed_indicator")
        self.assertIs(package["is_definitive_finding"], False)
        self.assertTrue(package["package_hash"])
        self.assertEqual(ts.cue_list_sessions()["sessions"], [])

    def test_schemas_handlers_dispatch(self):
        names = [s["name"] for s in ts.TOOL_SCHEMAS]
        self.assertEqual(set(names), set(ts.HANDLERS))
        self.assertEqual(len(names), 12)
        uses = ts.dispatch("cue_prohibited_uses")
        self.assertTrue(uses["ok"])
        self.assertIn("automated_detention", uses["prohibited_uses"])
        self.assertFalse(ts.dispatch("cue_nope")["ok"])
        self.assertFalse(ts.dispatch("cue_get_cues", {"session_id": "missing"})["ok"])
        self.assertFalse(ts.cue_acknowledge_training("")["ok"])


if __name__ == "__main__":
    unittest.main()
