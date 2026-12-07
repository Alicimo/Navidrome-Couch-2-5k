import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
import streamlit as st

from couch25k.navidrome import Navidrome, NavidromeConfig, NavidromeError, Playlist
from couch25k.service import Workouts
from couch25k.storage import RenderInProgress, Run
from couch25k.workouts import Activity, NHS_URL, NHS_WEEKS, Section, Workout, duration_label

APP_DIR = Path(__file__).resolve().parent
TABS = ["NHS plan", "Custom workout", "History"]


@st.cache_resource
def service() -> Workouts:
    return Workouts(APP_DIR)


@st.cache_data(ttl=60, show_spinner=False)
def get_playlists() -> list[Playlist]:
    with httpx.Client(timeout=10) as http:
        return Navidrome(NavidromeConfig.from_env(), http).playlists()


def music_settings(workouts: Workouts) -> tuple[str | None, str | None]:
    running, walking = workouts.store.playlists()
    with st.expander("Music playlists", expanded=not (running and walking)):
        if st.button("Refresh playlists"):
            get_playlists.clear()
        try:
            playlists = get_playlists()
        except NavidromeError as error:
            st.warning(str(error))
            return running, walking
        if not playlists:
            st.info("Create a playlist in Navidrome, then refresh this list.")
            return None, None
        names = {playlist.id: playlist.name for playlist in playlists}
        ids = list(names)
        with st.form("playlists"):
            selected = [
                st.selectbox(label, ids, index=ids.index(saved) if saved in ids else None,
                             format_func=names.__getitem__, placeholder="Choose a playlist", key=label)
                for label, saved in [("Running playlist", running), ("Walking playlist", walking)]
            ]
            if st.form_submit_button("Save playlists"):
                if all(selected):
                    workouts.store.save_playlists(*selected)
                    st.rerun()
                st.warning("Choose both playlists before saving.")
    return running if running in ids else None, walking if walking in ids else None


def start(workouts: Workouts, workout: Workout, running: str, walking: str):
    try:
        st.session_state.run_id = workouts.prepare(workout, running, walking)
    except RenderInProgress:
        st.warning("A workout is already being prepared.")
    except NavidromeError as error:
        st.warning(str(error))
    else:
        st.rerun()


@st.fragment(run_every=1)
def render_status(run_id: str):
    run = service().store.get(run_id)
    if run is None or run.status != "preparing":
        st.rerun()
    st.info(run.message, icon="⏳")


def run_panel(workouts: Workouts, run: Run):
    with st.container(border=True):
        st.subheader(run.workout.title)
        if run.status == "preparing":
            render_status(run.id)
        elif run.status == "failed":
            st.error(run.message)
            if st.button("Retry preparation", key=f"retry-{run.id}"):
                start(workouts, run.workout, run.running_id, run.walking_id)
        elif workouts.path(run.id).is_file():
            st.audio(workouts.url(run.id), format="audio/mp4", autoplay=False, alt=f"Audio for {run.workout.title}")
        else:
            st.caption("The prepared audio has expired. Prepare the workout again for a new mix.")
        if run.status == "ready":
            if run.completed_at:
                st.success("Completed")
            elif st.button("Mark complete", key=f"complete-{run.id}"):
                workouts.store.complete(run)
                st.rerun()


def breakdown(workout: Workout):
    st.caption(" · ".join(f"{section.activity} {duration_label(section.seconds)}" for section in workout.sections))


def prepare_button(workouts: Workouts, workout: Workout, playlists: tuple[str | None, str | None]):
    running, walking = playlists
    key = f"prepare-{workout.key or 'custom'}"
    if st.button("Prepare workout", key=key, type="primary", disabled=not (running and walking)):
        start(workouts, workout, running, walking)


def nhs_picker(workouts: Workouts, playlists: tuple[str | None, str | None]):
    st.caption("Three sessions per week. Open a week to see its workout.")
    for week, choices in enumerate(NHS_WEEKS, 1):
        details = f"Repeat 3 times · {duration_label(choices[0].seconds)}" if len(choices) == 1 else "3 workouts"
        with st.expander(f"Week {week} · {details}", expanded=week == 1):
            for number, workout in enumerate(choices, 1):
                if len(choices) > 1:
                    st.markdown(f"**Run {number} · {duration_label(workout.seconds)}**")
                breakdown(workout)
                prepare_button(workouts, workout, playlists)
    st.link_button("NHS workout schedule", NHS_URL)


def custom_row(activity: Activity = Activity.RUN, seconds: int = 300) -> str:
    row_id = uuid4().hex
    st.session_state.drafts[row_id] = (activity, duration_label(seconds))
    return row_id


def reopen_custom(workout: Workout):
    st.session_state.drafts = {}
    st.session_state.rows = [custom_row(section.activity, section.seconds) for section in workout.sections]
    st.session_state.tab = "Custom workout"


def edit_rows(action: str, index: int):
    rows = st.session_state.rows
    if action == "add":
        rows.append(custom_row())
    elif action == "remove":
        st.session_state.drafts.pop(rows.pop(index))
    else:
        target = index - 1 if action == "up" else index + 1
        rows[index], rows[target] = rows[target], rows[index]


def parse_duration(value: str) -> int:
    match = re.fullmatch(r"([0-9]+):([0-5][0-9])", value.strip())
    if match:
        minutes, seconds = map(int, match.groups())
        return 60 * minutes + seconds
    return 0


def custom_editor(workouts: Workouts, playlists: tuple[str | None, str | None]):
    if "rows" not in st.session_state:
        st.session_state.drafts = {}
        st.session_state.rows = [custom_row()]
    rows = st.session_state.rows
    sections = []
    for index, row_id in enumerate(rows):
        with st.container(border=True):
            st.markdown(f"**Section {index + 1}**")
            draft_activity, draft_duration = st.session_state.drafts[row_id]
            activity = st.selectbox("Activity", list(Activity), index=list(Activity).index(draft_activity),
                                    key=f"activity-{row_id}")
            value = st.text_input("Duration (minutes:seconds)", value=draft_duration, key=f"duration-{row_id}", max_chars=8)
            st.session_state.drafts[row_id] = (activity, value)
            if seconds := parse_duration(value):
                sections.append(Section(activity, seconds))
            else:
                st.caption("Enter a duration above zero, such as 1:30.")
            with st.container(horizontal=True):
                for label, action, disabled in [
                    ("Move up", "up", index == 0), ("Move down", "down", index == len(rows) - 1),
                    ("Remove", "remove", False),
                ]:
                    st.button(label, key=f"{action}-{row_id}", on_click=edit_rows, args=(action, index),
                              disabled=disabled)
    st.button("Add section", on_click=edit_rows, args=("add", len(rows)))
    if sections and len(sections) == len(rows):
        workout = Workout("Custom workout", tuple(sections))
        st.write(f"Total workout time · {duration_label(workout.seconds)}")
        prepare_button(workouts, workout, playlists)


def history_tab(history: list[Run]):
    if not history:
        st.info("Prepared workouts will appear here.")
        return
    for run in history:
        time = run.completed_at or run.created_at
        date = datetime.fromtimestamp(time).strftime("%d %b %Y %H:%M")
        status = "Completed" if run.completed_at else run.status.capitalize()
        with st.expander(f"{run.workout.title} · {date} · {status}"):
            breakdown(run.workout)
            if st.button("Open workout", key=f"history-{run.id}"):
                st.session_state.run_id = run.id
                st.rerun()
            if run.workout.key is None:
                st.button("Edit intervals", key=f"edit-{run.id}", on_click=reopen_custom, args=(run.workout,))


def main():
    st.set_page_config(page_title="Couch to 5K")
    st.title("Couch to 5K")
    workouts = service()
    workouts.prune()
    history = workouts.store.history()
    active = next((run for run in history if run.status == "preparing"), None)
    selected = st.session_state.get("run_id")
    run = active or next((run for run in history if run.id == selected), None)
    if run:
        st.session_state.run_id = run.id
        run_panel(workouts, run)
        if not active and st.button("Back to workouts"):
            st.session_state.run_id = None
            st.rerun()
        return
    if history and st.button("Open latest workout"):
        st.session_state.run_id = history[0].id
        st.rerun()
    playlists = music_settings(workouts)
    tab = st.segmented_control("Workout views", TABS, selection_mode="single", key="tab",
                               default=st.session_state.get("view", TABS[0]), required=True, label_visibility="collapsed")
    st.session_state.view = tab
    if tab == "NHS plan":
        nhs_picker(workouts, playlists)
    elif tab == "Custom workout":
        custom_editor(workouts, playlists)
    else:
        history_tab(history)


if __name__ == "__main__":
    main()
