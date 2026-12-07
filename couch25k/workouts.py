from dataclasses import dataclass
from enum import StrEnum


class Activity(StrEnum):
    WARM_UP = "Warm-up walk"
    RUN = "Run"
    WALK = "Walk"
    COOL_DOWN = "Cool-down walk"


@dataclass(frozen=True)
class Section:
    activity: Activity
    seconds: int

    def __post_init__(self):
        if self.seconds <= 0:
            raise ValueError("Every section needs a duration above zero.")


@dataclass(frozen=True)
class Workout:
    title: str
    sections: tuple[Section, ...]
    key: str | None = None

    def __post_init__(self):
        if not self.sections:
            raise ValueError("Add at least one section.")

    @property
    def seconds(self):
        return sum(section.seconds for section in self.sections)


NHS_URL = "https://www.nhs.uk/better-health/get-active/get-running-with-couch-to-5k/couch-to-5k-running-plan/"

# The NHS sessions start with running after the warm-up and alternate thereafter.
NHS_INTERVALS = (
    ((60, 90) * 7 + (60,),),
    ((90, 120) * 5 + (90,),),
    ((90, 90, 180, 180, 90, 90, 180),),
    ((180, 90, 300, 150, 180, 90, 300),),
    ((300, 180, 300, 180, 300), (480, 300, 480), (1200,)),
    ((300, 180, 480, 180, 300), (600, 180, 600), (1500,)),
    ((1500,),),
    ((1680,),),
    ((1800,),),
)


def nhs_workout(week: int, workout_number: int, intervals: tuple[int, ...]) -> Workout:
    title = f"Week {week}"
    if week in (5, 6):
        title += f" · Run {workout_number}"
    sections = tuple(
        Section(Activity.RUN if index % 2 == 0 else Activity.WALK, seconds)
        for index, seconds in enumerate(intervals)
    )
    return Workout(
        title,
        (Section(Activity.WARM_UP, 300), *sections, Section(Activity.COOL_DOWN, 300)),
        f"nhs-{week}-{workout_number}",
    )


NHS_WEEKS = tuple(
    tuple(nhs_workout(week, number, intervals) for number, intervals in enumerate(sessions, 1))
    for week, sessions in enumerate(NHS_INTERVALS, 1)
)


def duration_label(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"
