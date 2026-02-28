# Dispatch Rules — VOBG Flight Training School

## Document ID: doc_dispatch
## Version: 3.0
## Effective: 2024-01-01

---

## Section 1: Duty Time Rules

### chunk1 — Maximum Duty Hours
- **Student maximum duty hours**: 8 hours per day (includes briefing + flight + debriefing)
- **Instructor maximum duty hours**: As specified per instructor in instructors.json
- **Rest requirement**: Minimum 12 hours between end of duty and start of next duty day
- **Weekly limit**: Maximum 5 flying days per week for students

### chunk2 — Flight Time Limits
- Maximum **2 sorties per student per day** (unless otherwise authorized)
- Maximum **4 sorties per instructor per day**
- Each sortie includes: 30 min pre-flight briefing + flight time + 30 min debrief
- SIM sessions: 1 hour each; up to 2 SIM sessions per student per day

---

## Section 2: Pairing Constraints

### chunk3 — Instructor Rating Requirements
An instructor may only conduct a sortie if they hold a **current rating** for that sortie type:
- CIRCUITS: Requires CIRCUITS rating
- NAV: Requires NAV rating
- SOLO: Requires SOLO rating (and student must be solo-eligible)
- CHK_PREP: Requires CHK_PREP rating
- SIM_PROCEDURES: Requires SIM_PROCEDURES rating AND sim_instructor flag = true

### chunk4 — Currency Requirements
Instructor currency must be marked TRUE in the roster system.
Expired currency = instructor cannot be assigned to that sortie type.
Recurrency training must be completed outside of student flight operations.

### chunk5 — Student-Instructor Pairing
- No hard assignment between student and instructor (flexible pairing)
- Prefer consistency where possible (same instructor for a student within a week) — this is a soft constraint
- A student may not fly with more than 2 different instructors on the same day

---

## Section 3: Aircraft Constraints

### chunk6 — Aircraft Type Constraints
- Stage 1 students: Fly C172 only
- Stage 2 students: Fly C172 or PA28
- Stage 3 students: Fly C172, PA28 (as assigned by CFI)
- Aircraft type must match simulator type for SIM conversions (e.g., C172 → C172_SIM)

### chunk7 — Maintenance Block Enforcement
Any aircraft with a maintenance block MUST NOT be scheduled during that block.
Maintenance blocks override all other scheduling decisions.
Status "UNSERVICEABLE" = aircraft unavailable for entire day.

### chunk8 — Aircraft Turnaround
Minimum 30 minutes between consecutive sorties on the same aircraft.
This is a hard constraint enforced by dispatch.

---

## Section 4: Solo Operations

### chunk9 — Solo Eligibility
A student may only fly solo if:
1. solo_eligible flag is TRUE in the roster system
2. Chief Flight Instructor (CFI) has approved the student for solo
3. Weather meets solo minima (see weather_minima.md chunk4)
4. Aircraft is confirmed airworthy with full fuel
5. Instructor must be present on aerodrome (not in the air) during student solo

### chunk10 — Solo Monitoring
During solo flights, an instructor must be available on ground.
The instructor assigned to a solo sortie monitors from ATC/ground.
This instructor is considered "on duty" but not airborne — they can simultaneously debrief others.

---

## Section 5: Scheduling Priority

### chunk11 — Priority Order
When allocating limited slots, the following priority order applies:
1. **CHK_PREP** (checkride preparation) — highest priority
2. **SOLO** sorties for solo-eligible students
3. **NAV** sorties
4. **CIRCUITS** sorties
5. **SIM_PROCEDURES** — can fill remaining slots

### chunk12 — Unassigned Handling
If a student cannot be assigned for a required sortie:
- Log in `unassigned` list with reason
- Attempt to reschedule within same week
- Flag for manual review if > 2 unassigned slots for a priority-1 student

---

## Section 6: SIM Conversion Rules

### chunk13 — When to Convert to SIM
SIM conversion from a flight sortie happens when:
1. Weather is below minima for the sortie type → convert to SIM_PROCEDURES
2. Aircraft goes unserviceable → convert to SIM if sim slot and sim instructor available
3. SIM conversion preserves the student's training slot value

### chunk14 — SIM Instructor Requirement
SIM sessions REQUIRE an instructor with sim_instructor = true.
Flight instructors who are not sim-qualified may NOT conduct SIM sessions.
SIM sessions use simulator resources, not aircraft.

---

## Section 7: Reallocation Rules

### chunk15 — Reallocation Minimization
When a disruption occurs, reallocation must:
- Change the minimum number of slots necessary
- Prefer same-day alternatives before moving to different days
- Maintain student priority ordering during reallocation

### chunk16 — Disruption Event Handling
- WEATHER_UPDATE: Re-evaluate all affected slots; convert to SIM where possible
- AIRCRAFT_UNSERVICEABLE: Reassign to another serviceable aircraft of same type; else SIM
- INSTRUCTOR_UNAVAILABLE: Find another qualified instructor; else mark NEEDS_REVIEW
- STUDENT_UNAVAILABLE: Mark slot as cancelled; attempt reschedule same week
