import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape
from litestar import Litestar, Request, Response, asgi, get, post
from litestar.concurrency import sync_to_thread
from litestar.exceptions import HTTPException, NotFoundException
from litestar.params import FromPath, FromQuery
from litestar.response import Redirect
from litestar.static_files import create_static_files_router
from litestar.types import Receive, Scope, Send
from starlette.responses import FileResponse

from couch25k.navidrome import Navidrome, NavidromeConfig, NavidromeError, Playlist
from couch25k.service import Workouts
from couch25k.storage import RenderInProgress, Run
from couch25k.workouts import Activity, NHS_URL, NHS_WEEKS, Section, Workout, duration_label

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "couch25k"
NHS_WORKOUTS = {workout.key: workout for week in NHS_WEEKS for workout in week}
TEMPLATES = Environment(loader=FileSystemLoader(WEB_DIR / "templates"), autoescape=select_autoescape(("html",)))
TEMPLATES.filters["duration"] = duration_label
TEMPLATES.filters["run_date"] = lambda timestamp: datetime.fromtimestamp(timestamp).strftime("%d %b %Y · %H:%M")


def html(template: str, **context) -> Response[str]:
    return Response(TEMPLATES.get_template(template).render(**context), media_type="text/html",
                    headers={"Cache-Control": "no-store"})


def home_redirect(view: str, message: str = "", from_run: str = "") -> Redirect:
    query = {"view": view}
    if message:
        query["message"] = message
    if from_run:
        query["from_run"] = from_run
    return Redirect(f"/?{urlencode(query)}", status_code=303)


def custom_workout(activities: list[str], durations: list[str]) -> Workout:
    if not activities or len(activities) != len(durations):
        raise ValueError("Add at least one section with a duration.")
    sections = []
    for activity, value in zip(activities, durations):
        match = re.fullmatch(r"([0-9]{1,5}):([0-5][0-9])", value.strip())
        if match is None:
            raise ValueError("Enter durations as minutes:seconds, for example 1:30.")
        minutes, seconds = map(int, match.groups())
        try:
            sections.append(Section(Activity(activity), 60 * minutes + seconds))
        except ValueError:
            raise ValueError("Choose an activity and a duration above zero for every section.") from None
    return Workout("Custom workout", tuple(sections))


def create_app() -> Litestar:
    workouts = Workouts(APP_DIR)

    @lru_cache(maxsize=1)
    def available_playlists(_minute: int) -> list[Playlist]:
        with httpx.Client(timeout=10) as http:
            return Navidrome(NavidromeConfig.from_env(), http).playlists()

    def get_run(run_id: str) -> Run:
        run = workouts.store.get(run_id)
        if run is None:
            raise NotFoundException("Workout not found.")
        return run

    def start(workout: Workout, running: str, walking: str) -> Redirect:
        run_id = workouts.prepare(workout, running, walking)
        return Redirect(f"/runs/{run_id}", status_code=303)

    @get("/", sync_to_thread=True)
    def home(view: FromQuery[str] = "nhs", from_run: FromQuery[str] = "", message: FromQuery[str] = "",
             refresh: FromQuery[bool] = False) -> Response[str]:
        if view not in {"nhs", "custom", "history"}:
            view = "nhs"
        if refresh:
            available_playlists.cache_clear()
        workouts.prune()
        history = workouts.store.history()
        running, walking = workouts.store.playlists()
        playlist_error = ""
        try:
            playlists = available_playlists(int(monotonic() // 60))
            available = {playlist.id for playlist in playlists}
            ready = running in available and walking in available
        except NavidromeError as error:
            playlists = []
            playlist_error = str(error)
            ready = bool(running and walking)
        sections = (Section(Activity.RUN, 300),)
        if view == "custom" and from_run:
            previous = get_run(from_run)
            if previous.workout.key is None:
                sections = previous.workout.sections
        active = next((run for run in history if run.status == "preparing"), None)
        return html("index.html", view=view, weeks=NHS_WEEKS, nhs_url=NHS_URL, sections=sections,
                    activities=list(Activity), ready=ready, playlists=playlists, playlist_error=playlist_error,
                    running=running, walking=walking, history=history, active=active, message=message,
                    from_run=from_run)

    @post("/playlists")
    async def save_playlists(request: Request) -> Redirect:
        form = await request.form()
        view = form.get("view", "nhs")
        from_run = form.get("from_run", "")
        running, walking = form.get("running"), form.get("walking")
        try:
            playlists = await sync_to_thread(available_playlists, int(monotonic() // 60))
            choices = {playlist.id for playlist in playlists}
            if running not in choices or walking not in choices:
                return home_redirect(view, "Choose both playlists before saving.", from_run)
            await sync_to_thread(workouts.store.save_playlists, running, walking)
        except NavidromeError as error:
            return home_redirect(view, str(error), from_run)
        return home_redirect(view, from_run=from_run)

    @post("/runs")
    async def prepare(request: Request) -> Redirect:
        form = await request.form()
        key = form.get("workout_key")
        view = "nhs" if key else "custom"
        from_run = form.get("from_run", "")
        try:
            if key:
                if key not in NHS_WORKOUTS:
                    raise ValueError("Choose an NHS workout.")
                workout = NHS_WORKOUTS[key]
            else:
                workout = custom_workout(form.getall("activity", []), form.getall("duration", []))
            running, walking = await sync_to_thread(workouts.store.playlists)
            if not (running and walking):
                raise ValueError("Save your running and walking playlists first.")
            return await sync_to_thread(start, workout, running, walking)
        except RenderInProgress:
            message = "A workout is already being prepared."
        except (ValueError, NavidromeError) as error:
            message = str(error)
        return home_redirect(view, message, from_run)

    @get("/runs/{run_id:str}", sync_to_thread=True)
    def run_page(request: Request, run_id: FromPath[str], message: FromQuery[str] = "") -> Response[str]:
        workouts.prune()
        run = get_run(run_id)
        audio_url = vlc_url = None
        if run.status == "ready" and workouts.path(run_id).is_file():
            audio_url = workouts.url(run)
            stream_url = str(request.base_url).rstrip("/") + audio_url
            vlc_url = "vlc-x-callback://x-callback-url/stream?" + urlencode({"url": stream_url})
        return html("run.html", run=run, audio_url=audio_url, vlc_url=vlc_url, message=message)

    @get("/runs/{run_id:str}/status", sync_to_thread=True)
    def run_status(run_id: FromPath[str]) -> Response[dict[str, str | int | None]]:
        run = get_run(run_id)
        return Response(
            {"status": run.status, "message": run.message, "encoding_progress": run.encoding_progress},
            headers={"Cache-Control": "no-store"},
        )

    @post("/runs/{run_id:str}/complete", sync_to_thread=True)
    def complete(run_id: FromPath[str]) -> Redirect:
        workouts.store.complete(get_run(run_id))
        return Redirect(f"/runs/{run_id}", status_code=303)

    @post("/runs/{run_id:str}/retry", sync_to_thread=True)
    def retry(run_id: FromPath[str]) -> Redirect:
        run = get_run(run_id)
        try:
            return start(run.workout, run.running_id, run.walking_id)
        except RenderInProgress:
            message = "A workout is already being prepared."
        except NavidromeError as error:
            message = str(error)
        return Redirect(f"/runs/{run_id}?{urlencode({'message': message})}", status_code=303)

    @asgi("/app/static", is_mount=True, copy_scope=False)
    async def media(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("method") not in {"GET", "HEAD"}:
            raise HTTPException(status_code=405)
        match = re.fullmatch(r"/([0-9a-f]{32})(?:\.m4a|/([^/]+\.m4a))/?", scope["path"])
        if not match:
            raise NotFoundException()
        run = await sync_to_thread(get_run, match[1])
        filename = workouts.filename(run)
        path = workouts.path(run.id)
        if (match[2] is not None and match[2] != filename) or run.status != "ready" or not path.is_file():
            raise NotFoundException("Workout audio is unavailable.")
        await FileResponse(path, media_type="audio/mp4", filename=filename,
                           content_disposition_type="inline")(scope, receive, send)

    @get("/healthz", sync_to_thread=False)
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def shutdown() -> None:
        workouts.worker.shutdown()

    return Litestar(
        route_handlers=[home, save_playlists, prepare, run_page, run_status, complete, retry, media, health,
                        create_static_files_router(path="/assets", directories=[WEB_DIR / "assets"])],
        on_shutdown=[shutdown],
        logging_config=None,
        openapi_config=None,
    )
