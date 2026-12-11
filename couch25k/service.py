import logging
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import httpx

from couch25k.audio import AudioError, render
from couch25k.navidrome import Navidrome, NavidromeConfig, NavidromeError
from couch25k.storage import Run, Store
from couch25k.workouts import Workout

LOGGER = logging.getLogger(__name__)


class Workouts:
    def __init__(self, app_dir: Path):
        self.data = Path(os.getenv("COUCH25K_DATA_DIR", str(app_dir / "data"))).resolve()
        self.media = Path(os.getenv("COUCH25K_MEDIA_DIR", str(app_dir / "static"))).resolve()
        self.scratch = self.data / "scratch"
        self.media.mkdir(parents=True, exist_ok=True)
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.data / "workouts.sqlite3")
        for run_id in self.store.interrupt():
            self.path(run_id).unlink(missing_ok=True)
            self.media.joinpath(f".{run_id}.tmp").unlink(missing_ok=True)
        for directory in self.scratch.glob("render-*"):
            if directory.is_dir():
                shutil.rmtree(directory)
        self.prune()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="workout")

    def path(self, run_id: str) -> Path:
        return self.media / f"{run_id}.m4a"

    @staticmethod
    def filename(run: Run) -> str:
        title = re.sub(r"[^\w -]+", "-", run.workout.title).strip(" -") or "Workout"
        return f"{title}.m4a"

    def url(self, run: Run) -> str:
        return f"/app/static/{run.id}/{quote(self.filename(run))}"

    def prune(self):
        for run_id in self.store.expire():
            try:
                self.path(run_id).unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("Could not remove expired workout %s", run_id)
            else:
                self.store.expire_done(run_id)

    def prepare(self, workout: Workout, running_id: str, walking_id: str) -> str:
        config = NavidromeConfig.from_env()
        run_id = self.store.create(workout, running_id, walking_id)
        try:
            self.worker.submit(self._render, run_id, config, workout, running_id, walking_id)
        except RuntimeError:
            self.store.update(run_id, "failed", "The server stopped accepting render jobs. Retry after it restarts.")
        return run_id

    def _render(self, run_id: str, config: NavidromeConfig, workout: Workout, running_id: str, walking_id: str):
        temporary = self.media / f".{run_id}.tmp"

        def report_encoding(message: str, percent: int):
            self.store.update(run_id, "preparing", message, encoding_progress=percent)

        try:
            with httpx.Client(timeout=httpx.Timeout(30, connect=10)) as http:
                render(Navidrome(config, http), workout, running_id, walking_id, temporary, LOGGER.debug,
                       scratch_dir=self.scratch, report_encoding=report_encoding)
            temporary.replace(self.path(run_id))
            self.store.update(run_id, "ready")
        except (AudioError, NavidromeError) as error:
            self.store.update(run_id, "failed", str(error))
        except Exception:
            LOGGER.exception("Workout preparation failed for %s", run_id)
            self.store.update(run_id, "failed", "The server could not prepare the workout. Check the server logs and retry.")
        finally:
            temporary.unlink(missing_ok=True)
            self.prune()
