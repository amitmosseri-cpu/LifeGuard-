# -*- coding: utf-8 -*-
"""
wellness_check.py - "הכל בסדר?": המערכת שואלת אחרי אירוע חשוד, ופועלת אם אין תשובה.

טריגרים:
- נפילה / מכה חזקה (חיישן תאוצה בטלפון/שעון - sensor_module, דרך engine.report_sensor_signal)
- עצירה פתאומית: תנועה מהירה (ריצה/רכב) ואז עמידה במקום - לפי רצף מיקומים (detect_abrupt_stop)
- אין קליטה: הטלפון בלי חיבור יותר מ-SIGNAL_LOSS_SECONDS בזמן ליווי/טיימר בטיחות פעיל.
  במצב כזה השרת לא יכול לשאול - לכן השאלה והתגובה קורות *במכשיר עצמו* (סירנה מקומית, SOS שנשמר
  ויישלח כשהקליטה תחזור; בטלפון - גם SMS ישיר לאנשי הקשר).

התנהגות:
- שאלה "הכל בסדר?" עם ספירה לאחור (CHECKIN_SECONDS). "אני בסדר" -> שקט COOLDOWN_SECONDS.
  "אני צריך/ה עזרה" או אין תשובה -> SOS (כמו לחיצה על הכפתור).
- לא שואלים כשכבר יש אירוע פעיל, ולא במעקב שקט (שם אסור שיופיע משהו על המסך).
- לא שואלים כשאי אפשר להציג את השאלה (can_ask() == False, למשל חלון מוסתר במצב כיבוי מדומה): אין שאלה ->
  אין טיימר -> אין SOS. "אין תשובה" נחשב ראיה רק אם המשתמש/ת באמת ראה/תה את השאלה.
- ההסלמה שולחת לשרת את אותו חוזה כמו האנדרואיד (ActivationPolicy / RiskScorer): trigger
  wellness_no_response (אין תשובה) או sensor (ביקש/ה עזרה), וביטחון noisy-OR של האותות + "אין תגובה" (0.5).
  השרת מחליט לפי הביטחון (privacy.activation_for). כשהמשתמש/ת בחר/ה אזעקה שקטה (טיימר בטיחות שקט) -
  ההסלמה שקטה.
"""

import math
import threading
import time

CHECKIN_SECONDS = 45
COOLDOWN_SECONDS = 5 * 60
SIGNAL_LOSS_SECONDS = 5 * 60
SENSOR_TRIGGERS = {"fall": 0.7, "impact": 0.8, "abrupt_stop": 0.7}
FAST_MPS = 4.0          # ~14 קמ"ש: ריצה או רכב
STILL_MPS = 0.5
STILL_SECONDS = 20
REASONS_HE = {"fall": "זוהתה נפילה", "impact": "זוהתה מכה חזקה", "abrupt_stop": "עצירה פתאומית",
              "signal_loss": "אין קליטה כבר כמה דקות"}

# Same contract as Android (android/shared/.../RiskAssessment.kt RiskScorer, core/Activation.kt ActivationPolicy).
SIGNAL_SOURCE = {"fall": "fall", "impact": "impact", "abrupt_stop": "sudden_stop", "signal_loss": "no_signal"}
NOMINAL_CONFIDENCE = {"abrupt_stop": 0.7, "signal_loss": 1.0}      # MotionFusion sudden_stop / LifeGuardService no_signal
NO_RESPONSE_CONFIDENCE = 0.5
MAX_AUTO_CONFIDENCE = 0.95
HELP_CONFIDENCE = 0.95
RISK_WEIGHTS = {"fall": 3.0, "impact": 2.0, "struggle": 3.0, "sudden_stop": 2.0, "no_signal": 1.5, "no_response": 1.0}
HIGH_FROM, MEDIUM_FROM, MAX_SCORE = 5.0, 2.5, 8.0
TRIGGER_NO_ANSWER, TRIGGER_HELP = "wellness_no_response", "sensor"


def wellness_risk(reason, confidence, why):
    """-> (server_trigger, risk) for an SOS opened from "הכל בסדר?". why: "no_answer" | "help_requested".
    Mirrors Android ActivationPolicy.wellnessRisk + RiskScorer.assess + triggerForWellness, so the server treats a
    desktop and an Android check-in alike. risk has the engine's risk_assessment shape (confidence is a dict;
    alert_gateway.risk_payload sends its value and sources)."""
    src = SIGNAL_SOURCE.get(reason, reason)
    c = NOMINAL_CONFIDENCE.get(reason, 0.0) if confidence is None else confidence
    signals = [(src, min(1.0, max(0.0, float(c))))]
    if why == "no_answer":
        signals.append(("no_response", NO_RESPONSE_CONFIDENCE))
    score = sum(RISK_WEIGHTS.get(s, 1.0) * v for s, v in signals)
    if len({s for s, _ in signals}) >= 2:
        score += 1.0
    miss = 1.0
    for _, v in signals:
        miss *= 1.0 - v
    conf = min(MAX_AUTO_CONFIDENCE, 1.0 - miss)
    reasons = [REASONS_HE.get(reason, reason)]
    if why == "no_answer":
        score += 1.5
        reasons.append('לא נענתה השאלה "הכל בסדר?"')
    else:
        score += 2.0
        reasons.append("המשתמש/ת ביקש/ה עזרה")
        conf = max(conf, HELP_CONFIDENCE)        # a human confirmed the detection
    score = min(MAX_SCORE, max(0.0, score))
    level = "HIGH" if score >= HIGH_FROM else ("MEDIUM" if score >= MEDIUM_FROM else "LOW")
    conf = round(conf, 3)
    risk = {"level": level, "score": round(score, 3), "reasons": reasons, "noise_level": None, "keywords_found": [],
            "confidence": {"value": conf, "label": "גבוה" if conf >= 0.8 else ("בינוני" if conf >= 0.5 else "נמוך"),
                           "sources": [s for s, _ in signals], "explanation": reasons, "learned_from": 0}}
    return (TRIGGER_NO_ANSWER if why == "no_answer" else TRIGGER_HELP), risk


def _speed(a, b):
    dt = b[0] - a[0]
    if dt <= 0:
        return 0.0
    la1, lo1, la2, lo2 = map(math.radians, (a[1], a[2], b[1], b[2]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h)) / dt


def detect_abrupt_stop(fixes, fast=FAST_MPS, still=STILL_MPS, still_seconds=STILL_SECONDS, window=60):
    """fixes: [(t, lat, lon)] ממוין. True אם הייתה תנועה מהירה ואחריה עמידה של still_seconds לפחות,
    והמעבר קרה תוך window שניות (עצירה *פתאומית*, לא האטה הדרגתית לרמזור)."""
    if len(fixes) < 3:
        return False
    speeds = [(fixes[i + 1][0], _speed(fixes[i], fixes[i + 1])) for i in range(len(fixes) - 1)]
    last_fast = max((t for t, v in speeds if v >= fast), default=None)
    if last_fast is None:
        return False
    after = [(t, v) for t, v in speeds if t > last_fast]
    if not after or any(v > still for _, v in after):
        return False
    still_from = after[0][0]
    return fixes[-1][0] - still_from >= still_seconds and still_from - last_fast <= window


class WellnessMonitor:
    def __init__(self, engine, ask=None, clock=time.time, checkin_seconds=CHECKIN_SECONDS, can_ask=None):
        """ask(reason_text, deadline, answer_fn) - מציג שאלה בממשק. answer_fn(ok: bool).
        can_ask() -> False כשאי אפשר להציג שאלה (חלון מוסתר) - אז לא נפתחת שאלה ולא נדרך טיימר."""
        self.engine, self.ask, self.clock, self.can_ask = engine, ask, clock, can_ask
        self.checkin_seconds = checkin_seconds
        self.pending = None            # {"reason", "deadline"}
        self.quiet_until = 0.0
        self.fixes = []
        self.offline_since = None
        self._lock = threading.RLock()
        self._timer = None

    # ------------------------------------------------------------ טריגרים
    def on_sensor(self, signal, confidence):
        thr = SENSOR_TRIGGERS.get(signal)
        if thr is not None and confidence >= thr:
            self.start_checkin(signal, confidence)

    def on_location(self, t, lat, lon):
        with self._lock:
            self.fixes = [f for f in self.fixes if t - f[0] <= 120] + [(t, lat, lon)]
            fire = detect_abrupt_stop(self.fixes)
            if fire:
                self.fixes = self.fixes[-1:]          # לא לשאול שוב על אותה עצירה
        if fire:
            self.start_checkin("abrupt_stop")

    def on_connectivity(self, online, watching):
        """watching: האם יש ליווי/טיימר בטיחות פעיל (רק אז היעדר קליטה מדאיג)."""
        now = self.clock()
        with self._lock:
            if online or not watching:
                self.offline_since = None
                return
            if self.offline_since is None:
                self.offline_since = now
                return
            fire = now - self.offline_since >= SIGNAL_LOSS_SECONDS
            if fire:
                self.offline_since = now               # שאלה אחת לכל חלון
        if fire:
            self.start_checkin("signal_loss")

    # ------------------------------------------------------------ שאלה
    def _engine_busy(self):
        st = getattr(getattr(self.engine, "state", None), "name", "IDLE")
        return st not in ("IDLE", "FEEDBACK")

    def _question_visible(self):
        try:
            return self.can_ask is None or bool(self.can_ask())
        except Exception:  # noqa: BLE001 - unknown UI state: don't assume the user saw a question
            return False

    def start_checkin(self, reason, confidence=None):
        now = self.clock()
        with self._lock:
            if self.pending or now < self.quiet_until or self._engine_busy():
                return False
            if not self._question_visible():
                # No question on screen -> "no answer" would not mean anything. Never arm the SOS timer.
                self._log_quiet(f"❓ {REASONS_HE.get(reason, reason)} - החלון מוסתר, לא נשאלה שאלה ולא יופעל SOS")
                return False
            self.pending = {"reason": reason, "deadline": now + self.checkin_seconds, "confidence": confidence}
        self._log(f"❓ {REASONS_HE.get(reason, reason)} - שואל 'הכל בסדר?' ({self.checkin_seconds} שנ')")
        if self.ask:
            self.ask(REASONS_HE.get(reason, reason), self.pending["deadline"], self.answer)
        self._timer = threading.Timer(self.checkin_seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()
        return True

    def withdraw_question(self):
        """The UI could not show the question after all (window hidden meanwhile): disarm without SOS."""
        with self._lock:
            if not self.pending:
                return False
            reason = self.pending["reason"]
            self.pending = None
            if self._timer:
                self._timer.cancel()
        self._log_quiet(f"❓ {REASONS_HE.get(reason, reason)} - השאלה לא הוצגה, הטיימר בוטל ללא SOS")
        return True

    def answer(self, ok):
        with self._lock:
            if not self.pending:
                return
            reason, conf = self.pending["reason"], self.pending.get("confidence")
            self.pending = None
            if self._timer:
                self._timer.cancel()
            if ok:
                self.quiet_until = self.clock() + COOLDOWN_SECONDS
        if ok:
            self._log("✅ המשתמש/ת אישר/ה שהכל בסדר")
        else:
            self._escalate(reason, "המשתמש/ת ביקש/ה עזרה", "help_requested", conf)

    def _expire(self):
        with self._lock:
            if not self.pending:
                return
            reason, conf = self.pending["reason"], self.pending.get("confidence")
            self.pending = None
        self._escalate(reason, "לא הייתה תשובה ל'הכל בסדר?'", "no_answer", conf)

    def _escalate(self, reason, why_text, why, confidence=None):
        esc = getattr(self.engine, "escalate_from_wellness", None)
        if esc is None:                                   # older engine / test double
            self._log(f"🚨 {why_text} ({REASONS_HE.get(reason, reason)}) - מפעיל SOS")
            trig = getattr(self.engine, "trigger", None)
            if trig:
                trig(force_panic=True, source="wellness_check")
            return
        silent = bool(getattr(self.engine, "prefers_silent_escalation", lambda: False)())
        server_trigger, risk = wellness_risk(reason, confidence, why)
        msg = f"🚨 {why_text} ({REASONS_HE.get(reason, reason)}) - מפעיל {'אזעקה שקטה' if silent else 'SOS'}"
        (self._log_quiet if silent else self._log)(msg)
        esc(server_trigger, risk, silent)

    def _log_quiet(self, text):
        log = getattr(self.engine, "_log_silent", None)
        if log:
            log(text)

    def _log(self, text):
        log = getattr(self.engine, "log", None)
        if log:
            log(text)
