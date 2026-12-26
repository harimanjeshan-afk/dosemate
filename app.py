"""DoseMate, online version. Needs Streamlit secrets; data is stored in Supabase."""
import calendar, hmac, io, json, time, urllib.request, uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import streamlit as st
from google import genai
from google.genai import errors, types
from PIL import Image, ImageDraw, ImageOps

MODEL = "gemini-3.8-flash"
BACKUP_MODEL = "gemini-3.5-flash-lite"
FREQ = ["once", "twice", "thrice", "weekly", "monthly", "custom"]
FREQ_LABELS = {"once": "Once a day", "twice": "Twice a day", "thrice": "3 times a day",
               "weekly": "Once a week", "monthly": "Once a month", "custom": "Other daily times"}
DAYS = list(calendar.day_name)
STYLE = """<style>
html{font-size:17px}
.block-container{max-width:46rem;padding-top:2.5rem;padding-bottom:1rem}
[data-testid="stVerticalBlock"]{gap:.5rem}
h3{padding:.2rem 0}
.stButton button{min-height:2.8rem;font-weight:700;border-radius:12px}
button[data-testid="stBaseButton-primary"]{background:#0b6e75;border-color:#0b6e75;color:#fff}
.stTabs button p,.stRadio label p{font-weight:700}
[data-testid="stMetricValue"]{font-size:1.6rem}
</style>"""
MEALS = {"before_food": "Before food", "after_food": "After food",
         "with_food": "With food", "anytime": "Anytime"}

PROMPT = """Read this prescription. Reply with JSON only:
{"medicines":[{"name":"","dosage":"","frequency":"once|twice|thrice|weekly|monthly|custom",
"weekday":"","month_day":null,
"times":["08:00"],"meal_timing":"before_food|after_food|with_food|anytime",
"notes":"","needs_review":false,"review_reason":""}]}
Never guess an unreadable value: leave it empty and set needs_review.
If only a frequency is written, suggest usual 24-hour times, set needs_review
and say the times are suggested. For weekly medicines give weekday in English; for monthly give month_day
(1-31). Never guess the day. For as-needed or other schedules, leave
times empty and set needs_review. If this is not a prescription, return
{"medicines":[]}."""


VOICE_PROMPT = PROMPT.replace("Read this prescription.",
    "Listen to a caregiver dictating a prescription. Also return a top-level "
    "\"heard\" field with the exact words spoken.")


# ---------- Data ----------
def now_local():
    """Cloud servers run on UTC, so use the family's own time zone."""
    return datetime.now(ZoneInfo(st.secrets["TIMEZONE"])).replace(tzinfo=None)


def today_local():
    return now_local().date()


def database(query, body=None):
    headers = {"apikey": st.secrets["SUPABASE_SECRET_KEY"], "Content-Type": "application/json"}
    if body is not None:
        headers["Prefer"] = "resolution=merge-duplicates"
    request = urllib.request.Request(
        st.secrets["SUPABASE_URL"].rstrip("/") + "/rest/v1/app_data" + query,
        data=None if body is None else json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=15) as reply:
        return reply.read()


def load_data():
    data = {"patient_name": "Parent", "medicines": [], "dose_logs": []}
    try:
        rows = json.loads(database("?id=eq.1&select=data"))
    except Exception as err:
        # Stop rather than overwrite a schedule we could not read
        st.error(f"Could not reach the database ({type(err).__name__}). Use your paper list.")
        st.stop()
    if rows:
        data.update(rows[0]["data"])
    if not data.get("people"):
        first = {"id": uuid.uuid4().hex, "name": data["patient_name"]}
        data["people"] = [first]
        for m in data["medicines"]:
            m["person_id"] = first["id"]
        save_data(data)
    return data


def person_view(data, pid):
    return {**data, "medicines": [m for m in data["medicines"] if m.get("person_id") == pid]}


def person_name(data, pid):
    return next(p["name"] for p in data["people"] if p["id"] == pid)


def day_counts(data, pid):
    """(total, taken, overdue) doses today for one person."""
    now = now_local().strftime("%H:%M")
    doses = get_today_schedule(person_view(data, pid), today_local())
    open_doses = [d for d in doses if not (d["log"] and d["log"]["status"] == "taken")]
    return (len(doses), len(doses) - len(open_doses),
            sum(d["time"] < now for d in open_doses))


def save_data(data):
    try:
        database("", {"id": 1, "data": data})
    except Exception as err:
        st.error(f"NOT saved ({type(err).__name__}). Note it on paper and try again.")
        st.stop()


def is_due(med, day):
    if med["frequency"] == "weekly":
        return med.get("weekday") == DAYS[day.weekday()]
    if med["frequency"] == "monthly":
        last = calendar.monthrange(day.year, day.month)[1]  # e.g. 31st -> 30th
        return day.day == min(med.get("month_day") or 1, last)
    return True


def when_text(med):
    if med["frequency"] == "weekly":
        return f"Every {med.get('weekday')}"
    if med["frequency"] == "monthly":
        return f"Monthly on day {med.get('month_day')}"
    return "Daily"


def nice_time(t):
    return datetime.strptime(t, "%H:%M").strftime("%I:%M %p").lstrip("0")


def get_today_schedule(data, target_date):
    """All doses for active medicines on target_date, earliest first."""
    day = target_date.isoformat()
    logs = {(l["medicine_id"], l["scheduled_time"]): l
            for l in data["dose_logs"] if l["date"] == day}
    doses = [{"medicine": m, "time": t, "log": logs.get((m["id"], t))}
             for m in data["medicines"] if m["active"] and is_due(m, target_date) for t in m["times"]]
    return sorted(doses, key=lambda d: d["time"])


def parse_times(text):
    """'8:00, 20:00' -> ['08:00', '20:00']. Raises ValueError if invalid."""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    return sorted({datetime.strptime(p, "%H:%M").strftime("%H:%M") for p in parts})


def set_status(data, dose, taken):
    data = load_data()  # latest copy: another helper may have marked doses
    day, med_id, when = today_local().isoformat(), dose["medicine"]["id"], dose["time"]
    log = next((l for l in data["dose_logs"] if l["medicine_id"] == med_id
                and l["date"] == day and l["scheduled_time"] == when), None)
    if taken and log and log["status"] == "taken":
        return
    if log is None:
        log = {"id": uuid.uuid4().hex, "medicine_id": med_id, "date": day,
               "scheduled_time": when}
        data["dose_logs"].append(log)
    log["status"] = "taken" if taken else "pending"
    log["taken_at"] = now_local().isoformat(timespec="minutes") if taken else None
    save_data(data)


# ---------- AI and images ----------
def open_image(raw):
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    img.thumbnail((1600, 1600))
    return img


def ask_gemini(api_key, contents):
    """Try the main model, then a backup, when Google is busy."""
    client = genai.Client(api_key=api_key,
                          http_options=types.HttpOptions(timeout=45_000))  # milliseconds
    for model in (MODEL, BACKUP_MODEL):
        try:
            return client.models.generate_content(
                model=model, contents=contents,
                config=types.GenerateContentConfig(response_mime_type="application/json"))
        except errors.APIError as err:
            if err.code not in (503, 504) or model == BACKUP_MODEL:
                raise
        except Exception as err:  # time limit reached
            if "Timeout" not in type(err).__name__ or model == BACKUP_MODEL:
                raise


def read_prescription(img, api_key):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    reply = ask_gemini(api_key, [types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg"), PROMPT])
    return json.loads(reply.text)["medicines"]


def read_voice(audio, api_key):
    reply = ask_gemini(api_key, [types.Part.from_bytes(data=audio, mime_type="audio/wav"), VOICE_PROMPT])
    result = json.loads(reply.text)
    return result.get("heard", ""), result["medicines"]


def sample_prescription():
    img = Image.new("RGB", (600, 320), "white")
    ImageDraw.Draw(img).multiline_text(
        (30, 30), "SAMPLE ONLY - NOT A REAL PRESCRIPTION\n\n"
        "Sample Medicine A  1 tablet  08:00, 20:00  after food\n\n"
        "Sample Medicine B  (dose unclear)  once daily", fill="black", spacing=12)
    meds = [
        {"name": "Sample Medicine A", "dosage": "1 tablet", "frequency": "twice",
         "times": ["08:00", "20:00"], "meal_timing": "after_food"},
        {"name": "Sample Medicine B", "dosage": "", "frequency": "once",
         "times": ["08:00"], "meal_timing": "anytime", "needs_review": True,
         "review_reason": "Check this: dosage unclear, time is suggested"}]
    return img, meds


def start_review(img, meds, heard=""):
    st.session_state.draft = {"key": uuid.uuid4().hex, "image": img, "meds": meds,
                              "heard": heard,
                              "person": st.session_state.person}


def new_medicine(name, dosage, frequency, times, meal, notes, weekday, month_day):
    return {"id": uuid.uuid4().hex, "name": name.strip(), "dosage": dosage.strip(),
            "frequency": frequency, "times": times, "meal_timing": meal,
            "weekday": weekday, "month_day": month_day,
            "notes": notes.strip(), "active": True,
            "created_at": now_local().isoformat(timespec="seconds")}


def medicine_fields(prefix, med):
    """Editable inputs for one medicine. Returns the raw values."""
    freq, meal = med.get("frequency"), med.get("meal_timing")
    name = st.text_input("Medicine name", med.get("name", ""), key=f"{prefix}n")
    dosage = st.text_input("How much (for example 1 tablet)", med.get("dosage", ""),
                           key=f"{prefix}d")
    freq = st.selectbox("How often", FREQ, FREQ.index(freq) if freq in FREQ else 5,
                        format_func=FREQ_LABELS.get, key=f"{prefix}f")
    weekday = month_day = None
    if freq == "weekly":
        found = str(med.get("weekday") or "").title()
        weekday = st.selectbox("Which day", DAYS, DAYS.index(found) if found in DAYS else None,
                               key=f"{prefix}w")
    if freq == "monthly":
        found = med.get("month_day")
        found = found if isinstance(found, int) and 1 <= found <= 31 else None
        month_day = st.number_input("Which date of the month", 1, 31, found, key=f"{prefix}md")
    times = st.text_input("Time (24-hour, like 08:00, 20:00)",
                          ", ".join(med.get("times") or []), key=f"{prefix}t")
    meal = st.selectbox("With food?", list(MEALS), list(MEALS).index(meal) if meal in MEALS else 3,
                        format_func=MEALS.get, key=f"{prefix}m")
    notes = st.text_input("Notes", med.get("notes", ""), key=f"{prefix}o")
    return name, dosage, freq, times, meal, notes, weekday, month_day


def validate(rows):
    """Turn raw rows into medicines, or raise ValueError with a clear message."""
    meds = []
    for name, dosage, freq, text, meal, notes, weekday, month_day in rows:
        label = name.strip() or "A medicine"
        if not name.strip() or not dosage.strip():
            raise ValueError(f"{label}: add the name and how much.")
        if freq == "weekly" and not weekday:
            raise ValueError(f"{label}: choose the day of the week.")
        if freq == "monthly" and not month_day:
            raise ValueError(f"{label}: choose the date of the month.")
        try:
            times = parse_times(text)
        except ValueError:
            times = []
        if not times:
            raise ValueError(f"{label}: enter a time like 08:00.")
        meds.append(new_medicine(name, dosage, freq, times, meal, notes, weekday, month_day))
    return meds


# ---------- Screens ----------
def today_tab(full, pid):
    data = person_view(full, pid)
    name = person_name(full, pid)
    today, now = today_local(), now_local().strftime("%H:%M")
    st.subheader(f"{today:%A, %b} {today.day}")
    doses = get_today_schedule(data, today)
    st.markdown(f"**{name}** · {today:%A, %b} {today.day}")
    if not doses:
        st.info("Nothing due today." if data["medicines"] else
                "No medicines yet. Use the Add or Medicines tab.")
        return
    done = [d for d in doses if d["log"] and d["log"]["status"] == "taken"]
    pending = [d for d in doses if d not in done]
    st.button("Check for new marks")  # any click reloads from the database
    st.progress(len(done) / len(doses), text=f"{len(done)} of {len(doses)} taken")
    for d in pending:
        med = d["medicine"]
        with st.container(border=True):
            info, action = st.columns([3, 1], vertical_alignment="center")
            late = " :orange-badge[Overdue, check first]" if d["time"] < now else ""
            info.markdown(f"**{nice_time(d['time'])} · {med['name']}**{late}")
            extra = [med["dosage"], MEALS[med["meal_timing"]], med["notes"]]
            info.caption(" · ".join(x for x in extra if x))
            action.button("Mark taken", key=f"t{med['id']}{d['time']}", type="primary",
                          width="stretch", on_click=set_status, args=(full, d, True))
    if not pending:
        st.success("All done for today.")
    if done:
        with st.expander(f"Taken today ({len(done)})"):
            for d in done:
                med = d["medicine"]
                info, action = st.columns([3, 1], vertical_alignment="center")
                info.write(f"{nice_time(d['time'])} · {med['name']}, "
                           f"marked at {d['log']['taken_at'][11:]}")
                action.button("Undo", key=f"u{med['id']}{d['time']}", width="stretch",
                              on_click=set_status, args=(full, d, False))


def snap_tab(data, api_key, pid):
    st.markdown(f"### Adding medicines for {person_name(data, pid)}")
    photo = None
    if st.session_state.get("camera_on"):
        photo = st.camera_input("Take a photo of the prescription", key=f"cam{pid}")
        st.button("Turn camera off", on_click=st.session_state.update, kwargs={"camera_on": False})
    else:
        st.button("Turn camera on", on_click=st.session_state.update, kwargs={"camera_on": True})
    upload = st.file_uploader("Or upload a prescription image", type=["jpg", "jpeg", "png", "webp"],
                              key=f"up{pid}")
    source = upload or photo
    if source and st.button("Read prescription", type="primary", width="stretch"):
        st.session_state.pop("draft", None)
        if not api_key:
            st.warning("Add an API key in the sidebar, or try the sample.")
        else:
            try:
                with st.spinner("Reading prescription..."):
                    img = open_image(source.getvalue())
                    meds = read_prescription(img, api_key)
                if meds:
                    start_review(img, meds)
                else:
                    st.warning("No medicines found. Try a flat, well-lit photo.")
            except errors.APIError as err:
                st.error(f"Gemini could not read it (error {err.code}). "
                         f"{err.message}")
            except Exception as err:
                st.error(f"Could not read the prescription ({type(err).__name__}: {err}). Try again.")
    st.markdown("#### Or say it")
    st.caption('For example: "Medicine name, 5 milligrams, one tablet, 8 in the '
               'morning and 8 at night, after food."')
    audio = st.audio_input("Record the prescription", key=f"mic{pid}")
    if audio and st.button("Read recording", type="primary", width="stretch"):
        st.session_state.pop("draft", None)
        if not api_key:
            st.warning("Add your Gemini API key in the sidebar.")
        else:
            try:
                with st.spinner("Listening..."):
                    heard, meds = read_voice(audio.getvalue(), api_key)
                if meds:
                    start_review(None, meds, heard)
                else:
                    st.warning(f"No medicines found. Heard: {heard or 'nothing'}. "
                               "Play your recording back, then try again.")
            except Exception as err:
                st.error(f"Could not read the recording ({type(err).__name__}: {err}).")
    if st.button("Try Sample Prescription"):
        start_review(*sample_prescription())

    draft = st.session_state.get("draft")
    if not draft or draft["person"] != pid:
        return
    st.markdown("### Review & Confirm Schedule")
    if draft["image"]:
        st.image(draft["image"], caption="Compare every line with this")
    else:
        st.text(f"Heard: {draft['heard']}")
        st.warning("Voice can mishear names and numbers. Check against the paper prescription.")
    rows = []
    for i, med in enumerate(draft["meds"]):
        with st.container(border=True):
            if med.get("needs_review"):
                st.warning(med.get("review_reason") or "Check this medicine carefully.")
            keep = st.checkbox("Include this medicine", True, key=f"{draft['key']}{i}k")
            values = medicine_fields(f"{draft['key']}{i}", med)
            if keep:
                rows.append(values)
    st.caption("Always verify every medicine, dose, and time against the original "
               "prescription before saving.")
    if st.button(f"Confirm & Save for {person_name(data, pid)}", type="primary", width="stretch", disabled=not rows):
        try:
            data["medicines"] += [{**m, "person_id": pid} for m in validate(rows)]
        except ValueError as err:
            st.error(str(err))
            return
        save_data(data)
        del st.session_state.draft
        st.session_state.flash = "Saved. See the Today tab."
        st.rerun()


def medicines_tab(data, pid):
    st.markdown(f"### {person_name(data, pid)}’s medicine list")
    for med in person_view(data, pid)["medicines"]:
        label = (f"{med['name']}, {med['dosage']}. {when_text(med)} at "
                 f"{', '.join(map(nice_time, med['times']))}")
        active = st.toggle(label, med["active"], key=f"a{med['id']}")
        if active != med["active"]:
            med["active"] = active
            stamp = now_local().isoformat(timespec="minutes")
            med["since" if active else "stopped_at"] = stamp
            save_data(data)
            st.rerun()
    st.caption("Turn a medicine off to stop it. To change one, turn it off and add it again.")
    with st.expander("Add one manually"):
        with st.container():
            values = medicine_fields(f"manual{pid}", {"frequency": "once", "times": ["08:00"]})
            if st.button("Add medicine", type="primary", width="stretch"):
                try:
                    data["medicines"] += [{**m, "person_id": pid} for m in validate([values])]
                except ValueError as err:
                    st.error(str(err))
                else:
                    save_data(data)
                    st.session_state.flash = "Medicine added."
                    st.rerun()


def signed_in():
    if st.session_state.get("ok"):
        return True
    with st.form("login"):
        password = st.text_input("Family password", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            if hmac.compare_digest(password.encode(), st.secrets["APP_PASSWORD"].encode()):
                st.session_state.ok = True
                st.rerun()
            time.sleep(3)  # slows down password guessing
            st.error("Wrong password.")
    return False


def history_rows(data, pid, start, end):
    """One row per dose between start and end, up to the current time."""
    meds = {m["id"]: m for m in person_view(data, pid)["medicines"]}
    logs = {(l["medicine_id"], l["date"], l["scheduled_time"]): l
            for l in data["dose_logs"] if l["medicine_id"] in meds}
    now = now_local().strftime("%Y-%m-%dT%H:%M")
    rows, day = [], start
    while day <= min(end, today_local()):
        iso = day.isoformat()
        expected = set()
        for m in meds.values():
            began = m.get("since") or m["created_at"]
            stopped = "9999" if m["active"] else m.get("stopped_at", "")
            if is_due(m, day):
                expected |= {(m["id"], iso, t) for t in m["times"]
                             if began[:16] <= f"{iso}T{t}" <= min(now, stopped)}
        done = {k for k, l in logs.items() if k[1] == iso and l["status"] == "taken"}
        for key in sorted(expected | done, key=lambda k: k[2]):
            med = meds[key[0]]
            rows.append({"Date": iso, "Time": nice_time(key[2]), "Medicine": med["name"],
                         "Status": "Taken" if key in done else "Not marked"})
        day += timedelta(days=1)
    return rows


def history_tab(data, pid):
    st.markdown(f"### {person_name(data, pid)}’s history")
    period = st.radio("Show by", ["Week", "Month", "Year"], horizontal=True)
    picked = st.date_input("Containing this date", today_local(), max_value=today_local())
    if period == "Week":
        start = picked - timedelta(days=picked.weekday())
        end = start + timedelta(days=6)
    elif period == "Month":
        start = picked.replace(day=1)
        end = picked.replace(day=calendar.monthrange(picked.year, picked.month)[1])
    else:
        start, end = date(picked.year, 1, 1), date(picked.year, 12, 31)
    st.caption(f"{start:%d %b %Y} to {end:%d %b %Y}")
    rows = history_rows(data, pid, start, end)
    if not rows:
        st.info("No doses recorded for this period.")
        return
    taken = sum(r["Status"] == "Taken" for r in rows)
    for col, label, value in zip(st.columns(3), ["Taken", "Not marked", "Marked taken"],
                                 [taken, len(rows) - taken, f"{taken * 100 // len(rows)}%"]):
        col.metric(label, value, border=True)
    totals = {}
    for r in rows:
        key = r["Date"][:7] if period == "Year" else r["Date"]
        totals.setdefault(key, {"When": key, "Taken": 0, "Not marked": 0})[r["Status"]] += 1
    st.bar_chart(list(totals.values()), x="When", y=["Taken", "Not marked"], height=220,
                 color=["#0b6e75", "#d98c00"])
    with st.expander("See each dose"):
        st.dataframe(rows[::-1], hide_index=True, width="stretch")
    st.caption("Not marked means nobody tapped the button. It may still have been given.")


def people_tab(data, pid):
    with st.form("add_person", clear_on_submit=True):
        new = st.text_input("Add a person (for example Amma, Dad)").strip()
        if st.form_submit_button("Add person") and new:
            if new.lower() in [p["name"].lower() for p in data["people"]]:
                st.error("That name is already used.")
            else:
                data["people"].append({"id": uuid.uuid4().hex, "name": new})
                save_data(data)
                st.rerun()
    name = person_name(data, pid)
    renamed = st.text_input(f"Rename {name}", name, key=f"ren{pid}").strip()
    others = [p["name"].lower() for p in data["people"] if p["id"] != pid]
    if st.button("Save new name") and renamed and renamed.lower() not in others:
        next(p for p in data["people"] if p["id"] == pid)["name"] = renamed
        save_data(data)
        st.rerun()
    if len(data["people"]) > 1:
        sure = st.checkbox(f"Yes, delete {name} and all their medicines and history",
                           key=f"sure{pid}")
        if st.button(f"Remove {name}", disabled=not sure):
            ids = {m["id"] for m in person_view(data, pid)["medicines"]}
            data["people"] = [p for p in data["people"] if p["id"] != pid]
            data["medicines"] = [m for m in data["medicines"] if m["id"] not in ids]
            data["dose_logs"] = [l for l in data["dose_logs"] if l["medicine_id"] not in ids]
            save_data(data)
            st.session_state.pop("person", None)
            st.rerun()


def overview(data):
    parts = []
    for p in data["people"]:
        total, taken, late = day_counts(data, p["id"])
        text = f"**{p['name']}** {taken}/{total}"
        parts.append(f"{text} :orange-badge[{late} overdue]" if late else text)
    st.markdown("Today: " + " · ".join(parts))


def main():
    st.set_page_config(page_title="DoseMate", layout="centered")
    st.markdown(STYLE, unsafe_allow_html=True)
    needed = ["APP_PASSWORD", "GEMINI_API_KEY", "SUPABASE_URL", "SUPABASE_SECRET_KEY",
              "TIMEZONE"]
    try:
        missing = [k for k in needed if not st.secrets.get(k)]
    except FileNotFoundError:
        missing = needed
    if missing:
        st.error("Setup is not finished. Missing in Secrets: " + ", ".join(missing))
        st.stop()
    if not signed_in():
        st.stop()
    data = load_data()
    api_key = st.secrets["GEMINI_API_KEY"]
    with st.sidebar:
        st.button("Sign out", on_click=st.session_state.clear)
        st.caption("Photos and recordings are sent to Google. On the free tier, Google may "
                   "use them to improve its products. DoseMate sends no reminders.")
    st.markdown("### DoseMate")
    if "flash" in st.session_state:
        st.success(st.session_state.pop("flash"))
    if len(data["people"]) > 1:
        overview(data)
    ids = [p["id"] for p in data["people"]]
    if st.session_state.get("person") not in ids:
        st.session_state.person = ids[0]
    pid = st.radio("Person", ids, key="person", horizontal=True, label_visibility="collapsed",
                   format_func=lambda i: person_name(data, i))
    today, history, snap, meds, people = st.tabs(
        ["Today", "History", "Add", "Medicines", "People"])
    with history:
        history_tab(data, pid)
    with today:
        today_tab(data, pid)
    with snap:
        snap_tab(data, api_key, pid)
    with meds:
        medicines_tab(data, pid)
    with people:
        people_tab(data, pid)


if __name__ == "__main__":
    main()
