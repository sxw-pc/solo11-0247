"""Formal acoustic operation permits aligned with cooling safety.

Replaces the provisional arithmetic-average gate (noise_note/night_operation):
decibel samples are combined by sound energy over their effective durations,
prominent pure tones get the site-permit correction, day and night protection
windows and different measurement points are never averaged together, and a
night permit additionally requires fan speed, rack temperature, customer load
and cooling-redundancy telemetry aligned over the same window.  Noise
compliance must never be bought by overheating production racks.

Every sample keeps its instrument calibration, sensor position, protection
period, duration, background level and fan operating condition.  Independent
retests and resident-complaint handling need sign-offs.  Issued compliance
declarations stay on record even when overturned; corrections go to the
licensor and the affected customers.
"""
import json
import math

from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS acoustic_permits(site TEXT PRIMARY KEY,day_limit REAL,night_limit REAL,tone_correction REAL,night_start INTEGER,night_end INTEGER,min_coverage REAL,rack_limit_c REAL,min_redundancy INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_instruments(id TEXT PRIMARY KEY,calibrated_until INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_points(id TEXT PRIMARY KEY,site TEXT,position TEXT,generation INTEGER,moved_at INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_fans(id TEXT PRIMARY KEY,site TEXT,curve TEXT,duct_state TEXT,updated_at INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_samples(id TEXT PRIMARY KEY,site TEXT,point TEXT,generation INTEGER,db_a REAL,background REAL,at INTEGER,duration REAL,period TEXT,tone TEXT,fan TEXT,rpm INTEGER,instrument TEXT,recorded_at INTEGER,backfilled INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS acoustic_telemetry(id TEXT PRIMARY KEY,fan TEXT,at INTEGER,rpm INTEGER,rack TEXT,temp_c REAL,customer_load REAL,redundancy INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_assessments(id TEXT PRIMARY KEY,site TEXT,point TEXT,period TEXT,window_start INTEGER,window_end INTEGER,leq REAL,samples INTEGER,decision TEXT,reason TEXT);
CREATE TABLE IF NOT EXISTS acoustic_declarations(id TEXT PRIMARY KEY,site TEXT,window_start INTEGER,window_end INTEGER,decision TEXT,basis TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS acoustic_corrections(id TEXT PRIMARY KEY,declaration TEXT,reason TEXT,corrected TEXT,notified TEXT,at INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_complaints(id TEXT PRIMARY KEY,site TEXT,point TEXT,at INTEGER,detail TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS acoustic_signoffs(id TEXT PRIMARY KEY,subject TEXT,party TEXT,role TEXT,at INTEGER);
CREATE TABLE IF NOT EXISTS acoustic_construction(id TEXT PRIMARY KEY,fan TEXT,kind TEXT,state TEXT,reported_at INTEGER,observed TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS acoustic_plans(id TEXT PRIMARY KEY,site TEXT,kind TEXT,status TEXT,cost_bearer TEXT,maintenance_risk TEXT);
CREATE TABLE IF NOT EXISTS acoustic_impacts(id TEXT PRIMARY KEY,plan TEXT,customer TEXT,batch TEXT,original_due INTEGER,actual_due INTEGER,credit REAL,response TEXT);
"""

TONES = ("none", "prominent", "unknown")
PERIODS = ("night", "day")
# A sample closer than this to its background level cannot evidence the source.
BACKGROUND_MASK_DB = 3
# Between mask and this gap the background energy is subtracted (ISO 1996 style).
BACKGROUND_CORRECT_DB = 10
# Samples written down later than this after the fact cannot support a permit.
BACKFILL_DELAY_H = 24


def _ensure(db):
    db.executescript(SCHEMA)


def _period(permit, at):
    hour = at % 24
    start, end = permit["night_start"], permit["night_end"]
    if start > end:
        night = hour >= start or hour < end
    else:
        night = start <= hour < end
    return "night" if night else "day"


def _leq(samples, tone_correction):
    energy = 0.0
    effective = 0.0
    for s in samples:
        level = s["db_a"]
        if level - s["background"] < BACKGROUND_CORRECT_DB:
            level = 10 * math.log10(10 ** (level / 10) - 10 ** (s["background"] / 10))
        if s["tone"] == "prominent":
            level += tone_correction
        energy += s["duration"] * 10 ** (level / 10)
        effective += s["duration"]
    return 10 * math.log10(energy / effective), effective


def register_permit(db, site, day_limit_db, night_limit_db, tone_correction_db,
                    night_start, night_end, min_coverage=0.5, rack_limit_c=45.0,
                    min_redundancy=1):
    _ensure(db)
    if (not (0 <= night_start < 24 and 0 <= night_end < 24) or night_start == night_end
            or day_limit_db <= 0 or night_limit_db <= 0 or tone_correction_db < 0
            or not 0 < min_coverage <= 1 or min_redundancy < 0):
        return {"decision": "invalid_permit"}
    if one(db, "SELECT site FROM acoustic_permits WHERE site=?", (site,)):
        return {"decision": "permit_conflict"}
    db.execute("INSERT INTO acoustic_permits VALUES(?,?,?,?,?,?,?,?,?)",
               (site, day_limit_db, night_limit_db, tone_correction_db,
                night_start, night_end, min_coverage, rack_limit_c, min_redundancy))
    return {"decision": "registered"}


def register_instrument(db, instrument, calibrated_until):
    _ensure(db)
    if one(db, "SELECT id FROM acoustic_instruments WHERE id=?", (instrument,)):
        return {"decision": "instrument_conflict"}
    db.execute("INSERT INTO acoustic_instruments VALUES(?,?)", (instrument, calibrated_until))
    return {"decision": "registered"}


def register_point(db, point, site, position):
    _ensure(db)
    if one(db, "SELECT id FROM acoustic_points WHERE id=?", (point,)):
        return {"decision": "point_conflict"}
    db.execute("INSERT INTO acoustic_points VALUES(?,?,?,?,?)", (point, site, position, 1, None))
    return {"decision": "registered"}


def move_point(db, point, position, at):
    _ensure(db)
    pt = one(db, "SELECT * FROM acoustic_points WHERE id=?", (point,))
    if not pt:
        return {"decision": "unknown_point"}
    db.execute("UPDATE acoustic_points SET position=?,generation=generation+1,moved_at=? WHERE id=?",
               (position, at, point))
    return {"decision": "moved", "generation": pt["generation"] + 1}


def register_fan(db, fan, site, curve):
    _ensure(db)
    if one(db, "SELECT id FROM acoustic_fans WHERE id=?", (fan,)):
        return {"decision": "fan_conflict"}
    db.execute("INSERT INTO acoustic_fans VALUES(?,?,?,?,?)", (fan, site, curve, "known", 0))
    return {"decision": "registered"}


def record_sample(db, sample, site, point, db_a, background_db, at, duration_h,
                  tone, fan, rpm, instrument, recorded_at=None):
    _ensure(db)
    permit = one(db, "SELECT * FROM acoustic_permits WHERE site=?", (site,))
    if not permit:
        return {"decision": "permit_missing"}
    pt = one(db, "SELECT * FROM acoustic_points WHERE id=?", (point,))
    if not pt or pt["site"] != site:
        return {"decision": "unknown_point"}
    if tone not in TONES:
        return {"decision": "invalid_tone"}
    if duration_h <= 0:
        return {"decision": "invalid_duration"}
    if one(db, "SELECT id FROM acoustic_samples WHERE id=?", (sample,)):
        return {"decision": "sample_conflict"}
    recorded = at if recorded_at is None else recorded_at
    period = _period(permit, at)
    backfilled = 1 if recorded - at > BACKFILL_DELAY_H else 0
    inst = one(db, "SELECT * FROM acoustic_instruments WHERE id=?", (instrument,))
    if not inst or inst["calibrated_until"] < at:
        status = "invalid_calibration"
        decision = "instrument_uncalibrated"
    else:
        status = "background_masked" if db_a - background_db < BACKGROUND_MASK_DB else "valid"
        decision = "recorded"
    db.execute("INSERT INTO acoustic_samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (sample, site, point, pt["generation"], db_a, background_db, at,
                duration_h, period, tone, fan, rpm, instrument, recorded, backfilled, status))
    result = {"decision": decision, "period": period, "status": status}
    if decision == "recorded":
        result["backfilled"] = bool(backfilled)
    return result


def reclassify_tone(db, sample, tone):
    _ensure(db)
    if tone not in TONES:
        return {"decision": "invalid_tone"}
    if not one(db, "SELECT id FROM acoustic_samples WHERE id=?", (sample,)):
        return {"decision": "unknown_sample"}
    db.execute("UPDATE acoustic_samples SET tone=? WHERE id=?", (tone, sample))
    return {"decision": "reclassified"}


def record_telemetry(db, telemetry, fan, at, rpm, rack, temp_c, customer_load, redundancy):
    _ensure(db)
    if not one(db, "SELECT id FROM acoustic_fans WHERE id=?", (fan,)):
        return {"decision": "unknown_fan"}
    if one(db, "SELECT id FROM acoustic_telemetry WHERE id=?", (telemetry,)):
        return {"decision": "telemetry_conflict"}
    db.execute("INSERT INTO acoustic_telemetry VALUES(?,?,?,?,?,?,?,?)",
               (telemetry, fan, at, rpm, rack, temp_c, customer_load, redundancy))
    return {"decision": "recorded"}


def assess(db, assessment, site, point, period, start, end):
    """Energy-equivalent level over one point generation and one protection period."""
    _ensure(db)
    if period not in PERIODS:
        return {"decision": "invalid_period"}
    permit = one(db, "SELECT * FROM acoustic_permits WHERE site=?", (site,))
    if not permit:
        return {"decision": "permit_missing"}
    if one(db, "SELECT id FROM acoustic_assessments WHERE id=?", (assessment,)):
        return {"decision": "assessment_conflict"}
    samples = rows(db, "SELECT * FROM acoustic_samples WHERE site=? AND point=? AND period=?"
                       " AND status='valid' AND backfilled=0 AND at>=? AND at<? ORDER BY at",
                   (site, point, period, start, end))
    leq, reason = None, ""
    generations = {s["generation"] for s in samples}
    if len(generations) > 1:
        decision, reason = "point_moved", "mixed_generations"
    elif any(s["tone"] == "unknown" for s in samples):
        decision = "tone_unclassified"
    else:
        effective = sum(s["duration"] for s in samples)
        if effective <= 0 or effective < permit["min_coverage"] * (end - start):
            decision = "insufficient_coverage"
        else:
            leq, _ = _leq(samples, permit["tone_correction"])
            limit = permit["night_limit"] if period == "night" else permit["day_limit"]
            decision = "compliant" if leq <= limit else "exceeded"
    db.execute("INSERT INTO acoustic_assessments VALUES(?,?,?,?,?,?,?,?,?,?)",
               (assessment, site, point, period, start, end, leq, len(samples), decision, reason))
    result = {"decision": decision, "samples": len(samples)}
    if leq is not None:
        result["leq"] = leq
    return result


def _cooling(db, fan, start, end):
    telemetry = rows(db, "SELECT * FROM acoustic_telemetry WHERE fan=? AND at>=? AND at<=?",
                     (fan, start, end))
    if not telemetry:
        return {"aligned": False, "reason": "telemetry_missing"}
    if min(t["at"] for t in telemetry) > start + 1 or max(t["at"] for t in telemetry) < end - 1:
        return {"aligned": False, "reason": "telemetry_gap"}
    return {"aligned": True,
            "max_temp_c": max(t["temp_c"] for t in telemetry),
            "min_redundancy": min(t["redundancy"] for t in telemetry),
            "max_load": max(t["customer_load"] for t in telemetry)}


def night_permit(db, site, point, fan, start, end, assessment):
    """Formal night-run permit: boundary Leq and cooling safety over one window."""
    _ensure(db)
    fan_row = one(db, "SELECT * FROM acoustic_fans WHERE id=?", (fan,))
    if not fan_row or fan_row["site"] != site:
        return {"decision": "unknown_fan"}
    if fan_row["duct_state"] != "known":
        return {"decision": "duct_state_unknown"}
    permit = one(db, "SELECT * FROM acoustic_permits WHERE site=?", (site,))
    if not permit:
        return {"decision": "permit_missing"}
    a = assess(db, assessment, site, point, "night", start, end)
    if a["decision"] != "compliant":
        result = {"decision": "denied",
                  "reason": "noise_exceeded" if a["decision"] == "exceeded" else a["decision"]}
        if "leq" in a:
            result["leq"] = a["leq"]
        return result
    cooling = _cooling(db, fan, start, end)
    if not cooling["aligned"]:
        return {"decision": "denied", "reason": cooling["reason"]}
    if cooling["max_temp_c"] > permit["rack_limit_c"]:
        return {"decision": "denied", "reason": "cooling_risk",
                "leq": a["leq"], "max_temp_c": cooling["max_temp_c"]}
    if cooling["min_redundancy"] < permit["min_redundancy"]:
        return {"decision": "denied", "reason": "redundancy_short",
                "leq": a["leq"], "min_redundancy": cooling["min_redundancy"]}
    return {"decision": "permitted", "leq": a["leq"],
            "max_temp_c": cooling["max_temp_c"], "min_redundancy": cooling["min_redundancy"]}


def declare(db, declaration, site, start, end, decision, basis):
    _ensure(db)
    if one(db, "SELECT id FROM acoustic_declarations WHERE id=?", (declaration,)):
        return {"decision": "declaration_conflict"}
    db.execute("INSERT INTO acoustic_declarations VALUES(?,?,?,?,?,?,?)",
               (declaration, site, start, end, decision, basis, "issued"))
    return {"decision": "issued"}


def correct_declaration(db, correction, declaration, reason, corrected, notified, at):
    """Overturn an issued declaration; the original row is kept on record."""
    _ensure(db)
    d = one(db, "SELECT * FROM acoustic_declarations WHERE id=?", (declaration,))
    if not d:
        return {"decision": "unknown_declaration"}
    if d["status"] != "issued":
        return {"decision": "already_overturned"}
    if one(db, "SELECT id FROM acoustic_corrections WHERE id=?", (correction,)):
        return {"decision": "correction_conflict"}
    if "licensor" not in notified or len(notified) < 2:
        return {"decision": "notification_incomplete"}
    db.execute("UPDATE acoustic_declarations SET status='overturned' WHERE id=?", (declaration,))
    db.execute("INSERT INTO acoustic_corrections VALUES(?,?,?,?,?,?)",
               (correction, declaration, reason, corrected, json.dumps(notified), at))
    return {"decision": "corrected"}


def file_complaint(db, complaint, site, point, at, detail):
    _ensure(db)
    if one(db, "SELECT id FROM acoustic_complaints WHERE id=?", (complaint,)):
        return {"decision": "complaint_conflict"}
    db.execute("INSERT INTO acoustic_complaints VALUES(?,?,?,?,?,?)",
               (complaint, site, point, at, detail, "open"))
    return {"decision": "filed"}


def signoff(db, signoff_id, subject, party, role, at):
    _ensure(db)
    if one(db, "SELECT id FROM acoustic_signoffs WHERE id=?", (signoff_id,)):
        return {"decision": "signoff_conflict"}
    db.execute("INSERT INTO acoustic_signoffs VALUES(?,?,?,?,?)",
               (signoff_id, subject, party, role, at))
    return {"decision": "signed"}


def close_complaint(db, complaint):
    _ensure(db)
    c = one(db, "SELECT * FROM acoustic_complaints WHERE id=?", (complaint,))
    if not c:
        return {"decision": "unknown_complaint"}
    if c["status"] != "open":
        return {"decision": "not_open"}
    if not one(db, "SELECT id FROM acoustic_signoffs WHERE subject=? AND role='resident'",
               (complaint,)):
        return {"decision": "signoff_missing"}
    db.execute("UPDATE acoustic_complaints SET status='closed' WHERE id=?", (complaint,))
    return {"decision": "closed"}


def report_construction(db, construction, fan, kind, state, at):
    """Construction reported (possibly during a control-network outage): the duct
    state becomes uncertain until independent evidence acknowledges it."""
    _ensure(db)
    if not one(db, "SELECT id FROM acoustic_fans WHERE id=?", (fan,)):
        return {"decision": "unknown_fan"}
    if one(db, "SELECT id FROM acoustic_construction WHERE id=?", (construction,)):
        return {"decision": "construction_conflict"}
    db.execute("INSERT INTO acoustic_construction VALUES(?,?,?,?,?,?,?)",
               (construction, fan, kind, state, at, None, "unverified"))
    db.execute("UPDATE acoustic_fans SET duct_state='uncertain' WHERE id=?", (fan,))
    return {"decision": "duct_uncertain"}


def restart_fan(db, fan):
    _ensure(db)
    f = one(db, "SELECT * FROM acoustic_fans WHERE id=?", (fan,))
    if not f:
        return {"decision": "unknown_fan"}
    if f["duct_state"] != "known":
        return {"decision": "duct_state_unknown"}
    return {"decision": "resumed", "curve": f["curve"]}


def acknowledge_construction(db, construction, curve, at, evidence_start):
    """Take back the construction state that actually happened, on independent
    on-site temperature and acoustic evidence, then pin the new fan curve."""
    _ensure(db)
    c = one(db, "SELECT * FROM acoustic_construction WHERE id=?", (construction,))
    if not c:
        return {"decision": "unknown_construction"}
    if c["status"] != "unverified":
        return {"decision": "already_acknowledged"}
    f = one(db, "SELECT * FROM acoustic_fans WHERE id=?", (c["fan"],))
    permit = one(db, "SELECT * FROM acoustic_permits WHERE site=?", (f["site"],))
    if not one(db, "SELECT id FROM acoustic_signoffs WHERE subject=? AND role='independent_temperature'",
               (construction,)):
        return {"decision": "temperature_evidence_missing"}
    if not one(db, "SELECT id FROM acoustic_signoffs WHERE subject=? AND role='independent_acoustic'",
               (construction,)):
        return {"decision": "acoustic_evidence_missing"}
    telemetry = rows(db, "SELECT * FROM acoustic_telemetry WHERE fan=? AND at>=?",
                     (c["fan"], evidence_start))
    if not telemetry:
        return {"decision": "thermal_evidence_missing"}
    if permit and max(t["temp_c"] for t in telemetry) > permit["rack_limit_c"]:
        return {"decision": "thermal_limit_exceeded"}
    db.execute("UPDATE acoustic_construction SET status='acknowledged',observed=? WHERE id=?",
               (c["state"], construction))
    db.execute("UPDATE acoustic_fans SET duct_state='known',curve=?,updated_at=? WHERE id=?",
               (curve, at, c["fan"]))
    return {"decision": "acknowledged", "observed": c["state"]}


def propose_plan(db, plan, site, kind):
    _ensure(db)
    if kind not in ("hood", "shift"):
        return {"decision": "invalid_plan"}
    if one(db, "SELECT id FROM acoustic_plans WHERE id=?", (plan,)):
        return {"decision": "plan_conflict"}
    db.execute("INSERT INTO acoustic_plans VALUES(?,?,?,?,?,?)", (plan, site, kind, "proposed", None, None))
    return {"decision": "proposed"}


def record_impact(db, impact, plan, customer, batch, original_due, actual_due, credit, response):
    _ensure(db)
    p = one(db, "SELECT * FROM acoustic_plans WHERE id=?", (plan,))
    if not p or p["kind"] != "shift":
        return {"decision": "not_shift_plan"}
    if response not in ("accepted", "refused"):
        return {"decision": "invalid_response"}
    if one(db, "SELECT id FROM acoustic_impacts WHERE id=?", (impact,)):
        return {"decision": "impact_conflict"}
    if response == "accepted":
        if actual_due < original_due:
            return {"decision": "invalid_delay"}
        if actual_due > original_due and credit <= 0:
            return {"decision": "credit_missing"}
    db.execute("INSERT INTO acoustic_impacts VALUES(?,?,?,?,?,?,?,?)",
               (impact, plan, customer, batch, original_due, actual_due, credit, response))
    return {"decision": "recorded"}


def close_plan(db, plan, cost_bearer=None, maintenance_risk=None):
    _ensure(db)
    p = one(db, "SELECT * FROM acoustic_plans WHERE id=?", (plan,))
    if not p or p["status"] != "proposed":
        return {"decision": "not_proposed"}
    if p["kind"] == "hood":
        built = one(db, "SELECT c.id FROM acoustic_construction c JOIN acoustic_fans f ON f.id=c.fan"
                        " WHERE f.site=? AND c.status='acknowledged'", (p["site"],))
        if not built:
            return {"decision": "construction_unverified"}
        retest = one(db, "SELECT a.id FROM acoustic_assessments a JOIN acoustic_signoffs s"
                         " ON s.subject=a.id AND s.role='independent_retest'"
                         " WHERE a.site=? AND a.period='night' AND a.decision='compliant'", (p["site"],))
        if not retest:
            return {"decision": "retest_signoff_missing"}
        if cost_bearer != "platform":
            return {"decision": "cost_bearer_invalid"}
        if not maintenance_risk:
            return {"decision": "maintenance_risk_missing"}
    else:
        accepted = one(db, "SELECT COUNT(*) n FROM acoustic_impacts WHERE plan=? AND response='accepted'",
                       (plan,))["n"]
        if not accepted:
            return {"decision": "customer_refused"}
    db.execute("UPDATE acoustic_plans SET status='closed',cost_bearer=?,maintenance_risk=? WHERE id=?",
               (cost_bearer, maintenance_risk, plan))
    return {"decision": "closed"}
