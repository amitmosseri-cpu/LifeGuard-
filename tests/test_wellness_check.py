# -*- coding: utf-8 -*-
""""הכל בסדר?": זיהוי עצירה פתאומית, טריגרים (נפילה / עצירה / אין קליטה), תשובה, ו-SOS כשאין תשובה."""
import time
import types

import pytest

import wellness_check as W
from test_ui_navigation import app, shared_root  # noqa: F401

LAT, LON = 32.0853, 34.7818
DEG_PER_M = 1 / 111320.0


def _track(speeds_mps, dt=5.0, t0=0.0):
    """רצף מיקומים צפונה לפי מהירויות (מ'/שנ') לכל מקטע."""
    fixes, lat, t = [(t0, LAT, LON)], LAT, t0
    for v in speeds_mps:
        t += dt
        lat += v * dt * DEG_PER_M
        fixes.append((t, lat, LON))
    return fixes


def test_detect_abrupt_stop():
    assert W.detect_abrupt_stop(_track([10, 10, 10, 0, 0, 0, 0, 0]))          # רכב -> עמידה 25 שנ'
    assert not W.detect_abrupt_stop(_track([10, 10, 10, 0, 0]))               # עמידה קצרה מדי
    assert not W.detect_abrupt_stop(_track([1.3] * 10))                       # הליכה רגילה
    assert not W.detect_abrupt_stop(_track([10, 10, 0, 0, 1.3, 0, 0, 0]))    # המשיך ללכת - לא "תקוע"
    assert not W.detect_abrupt_stop(_track([0, 0, 0, 0]))


class FakeEngine:
    def __init__(self):
        self.state = types.SimpleNamespace(name="IDLE")
        self.triggered, self.logs = [], []

    def trigger(self, force_panic=False, source="manual"):
        self.triggered.append((force_panic, source))

    def log(self, t):
        self.logs.append(t)


def _mon(clock=None, checkin=0.3):
    eng = FakeEngine()
    asked = []
    m = W.WellnessMonitor(eng, ask=lambda reason, deadline, answer: asked.append((reason, deadline, answer)),
                          clock=clock or time.time, checkin_seconds=checkin)
    return m, eng, asked


def test_fall_asks_and_no_answer_triggers_sos():
    m, eng, asked = _mon()
    m.on_sensor("fall", 0.4)                       # ביטחון נמוך - לא שואלים
    assert not asked
    m.on_sensor("fall", 0.9)
    assert asked and asked[0][0] == "זוהתה נפילה"
    m.on_sensor("impact", 0.95)                    # כבר יש שאלה פתוחה - לא שואלים שוב
    assert len(asked) == 1
    time.sleep(0.6)
    assert eng.triggered == [(True, "wellness_check")]


def test_im_ok_cancels_and_quiets_further_prompts():
    now = [1000.0]
    m, eng, asked = _mon(clock=lambda: now[0], checkin=60)
    m.on_sensor("fall", 0.9)
    asked[0][2](True)                              # "אני בסדר"
    assert eng.triggered == [] and m.pending is None
    m.on_sensor("fall", 0.9)
    assert len(asked) == 1                         # שקט 5 דקות
    now[0] += W.COOLDOWN_SECONDS + 1
    m.on_sensor("fall", 0.9)
    assert len(asked) == 2
    asked[1][2](False)                             # "אני צריך/ה עזרה"
    assert eng.triggered == [(True, "wellness_check")]


def test_no_prompt_during_active_event_or_silent_tracking():
    for st in ("ACTIVE_SOS", "SILENT_TRACKING", "COUNTDOWN"):
        m, eng, asked = _mon()
        eng.state.name = st
        m.on_sensor("fall", 0.99)
        assert not asked, st


def test_abrupt_stop_from_locations_and_signal_loss():
    m, eng, asked = _mon(checkin=60)
    for f in _track([10, 10, 10, 0, 0, 0, 0, 0]):
        m.on_location(*f)
    assert asked and asked[0][0] == "עצירה פתאומית"
    m.answer(True)
    now = [0.0]
    m2, eng2, asked2 = _mon(clock=lambda: now[0], checkin=60)
    m2.on_connectivity(False, watching=False)      # בלי ליווי פעיל - לא מדאיג
    now[0] += W.SIGNAL_LOSS_SECONDS + 1
    m2.on_connectivity(False, watching=False)
    assert not asked2
    m2.on_connectivity(False, watching=True)
    now[0] += W.SIGNAL_LOSS_SECONDS - 10
    m2.on_connectivity(False, watching=True)
    assert not asked2
    now[0] += 20
    m2.on_connectivity(False, watching=True)
    assert asked2 and asked2[0][0] == "אין קליטה כבר כמה דקות"
    m2.on_connectivity(True, watching=True)        # הקליטה חזרה - מאפס
    assert m2.offline_since is None


def test_real_app_fall_signal_opens_prompt_and_ok_closes_it(app):
    """מנוע + ממשק אמיתיים: אות נפילה -> חלון 'הכל בסדר?' -> 'אני בסדר' -> אין SOS."""
    a, root = app
    root.deiconify()                    # חלון גלוי כמו אצל משתמש (מוסתר = "כיבוי מדומה" -> אסור להציג כלום)
    a.engine.report_sensor_signal("fall", 0.95)
    end = time.time() + 5
    while time.time() < end and not getattr(a, "_wellness_window", None):
        root.update()
        time.sleep(0.05)
    win = a._wellness_window
    assert win.winfo_exists() and a.engine.wellness.pending["reason"] == "fall"
    a.engine.wellness.answer(True)
    root.update()
    assert a.engine.state.name == "IDLE" and a.engine.wellness.pending is None
    win.destroy()
    root.withdraw()


# ---------------------------------------------------------------- audit fixes (2026-12-21)
class ContractEngine(FakeEngine):
    """Engine double with the real escalation API (escalate_from_wellness / prefers_silent_escalation)."""
    def __init__(self, silent=False):
        super().__init__()
        self.silent, self.escalated, self.quiet = silent, [], []

    def prefers_silent_escalation(self):
        return self.silent

    def escalate_from_wellness(self, server_trigger, risk, silent):
        self.escalated.append((server_trigger, risk, silent))

    def _log_silent(self, t):
        self.quiet.append(t)


def test_hidden_window_never_arms_the_sos_timer():
    """Bug R1: with the window hidden (fake-quit) the question was never shown but its timer still fired a loud SOS."""
    eng = ContractEngine()
    asked = []
    m = W.WellnessMonitor(eng, ask=lambda *a: asked.append(a), checkin_seconds=0.2, can_ask=lambda: False)
    assert m.start_checkin("fall", 0.95) is False
    m.on_sensor("fall", 0.95)
    time.sleep(0.4)
    assert not asked and m.pending is None
    assert eng.escalated == [] and eng.triggered == []
    assert eng.logs == [] and eng.quiet                 # nothing visible; noted only in the silent log


def test_question_withdrawn_by_the_ui_disarms_without_sos():
    eng = ContractEngine()
    m = W.WellnessMonitor(eng, ask=lambda *a: None, checkin_seconds=0.2)
    m.on_sensor("fall", 0.95)
    assert m.pending and m.withdraw_question()
    time.sleep(0.4)
    assert eng.escalated == [] and m.pending is None
    assert not m.withdraw_question()                    # nothing left to withdraw


def test_escalation_sends_android_contract_and_respects_silent_choice():
    """Bug R2: escalation was always loud and the server never learned it was automatic."""
    eng = ContractEngine()
    m = W.WellnessMonitor(eng, ask=lambda *a: None, checkin_seconds=0.2)
    m.on_sensor("fall", 0.9)
    time.sleep(0.4)
    (trig, risk, silent), = eng.escalated
    assert trig == "wellness_no_response" and silent is False
    assert risk["confidence"]["value"] == 0.95 and risk["confidence"]["sources"] == ["fall", "no_response"]

    eng = ContractEngine(silent=True)                    # silent safety timer -> silent escalation
    m = W.WellnessMonitor(eng, ask=lambda reason, deadline, answer: answer(False), checkin_seconds=5)
    m.on_sensor("impact", 0.85)                          # "I need help" pressed
    (trig, risk, silent), = eng.escalated
    assert trig == "sensor" and silent is True and risk["confidence"]["value"] >= 0.95
    assert not any("🚨" in t for t in eng.logs)          # the escalation is not in the visible log in silent mode
    assert any("🚨" in t for t in eng.quiet)


@pytest.mark.parametrize("reason,conf,why,trigger,level,value", [
    ("fall", 0.9, "no_answer", "wellness_no_response", "HIGH", 0.95),      # 2.7 + 0.5 + 1 + 1.5 = 5.7
    ("impact", 0.8, "no_answer", "wellness_no_response", "MEDIUM", 0.9),    # 1.6 + 0.5 + 1 + 1.5 = 4.6
    ("abrupt_stop", None, "no_answer", "wellness_no_response", "MEDIUM", 0.85),  # sudden_stop 0.7 (MotionFusion)
    ("signal_loss", None, "no_answer", "wellness_no_response", "MEDIUM", 0.95),  # no_signal 1.0 (LifeGuardService)
    ("fall", 0.7, "help_requested", "sensor", "MEDIUM", 0.95),              # human confirmation -> >= 0.95
])
def test_wellness_risk_matches_android_risk_scorer(reason, conf, why, trigger, level, value):
    """Same numbers as android/shared/.../RiskAssessment.kt RiskScorer.assess + ActivationPolicy (server contract)."""
    t, risk = W.wellness_risk(reason, conf, why)
    assert (t, risk["level"], risk["confidence"]["value"]) == (trigger, level, value)


def test_real_app_hidden_window_fall_does_not_start_sos(app):
    """Real engine + UI in fake-quit: a fall signal must not open a question nor fire an SOS later."""
    a, root = app
    a._fake_quit()
    try:
        a.engine.wellness.checkin_seconds = 0.3
        a.engine.report_sensor_signal("fall", 0.95)
        end = time.time() + 1.0
        while time.time() < end:
            root.update()
            time.sleep(0.05)
        assert a.engine.wellness.pending is None and a.engine.state.name == "IDLE"
        assert not getattr(a, "_wellness_window", None) or not a._wellness_window.winfo_exists()
    finally:
        a.engine.wellness.checkin_seconds = W.CHECKIN_SECONDS
        a._restore_window()
        root.withdraw()
