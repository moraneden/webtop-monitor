"""Plain data structures shared across the app."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Account:
    """One school account the parent can act on (one per institution).

    Comes from user/GetMultipleUsersForUser.
    """

    student_id: str  # encrypted id passed to user/ChangeUser
    school_name: str
    login: str
    institution_code: int


@dataclass
class Child:
    """A kid under a given account. Comes from dashboard/InitDashboard.

    The ``id`` here is a different encrypted id than Account.student_id and is
    the one the dashboard endpoints (homework, discipline) expect.
    """

    id: str
    first_name: str
    last_name: str
    class_code: int
    class_num: int
    institution_code: int
    school_name: str

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


@dataclass
class Event:
    """A single thing worth notifying about.

    ``key`` must be stable and unique so we only notify once per real event.
    """

    key: str
    kind: str  # "discipline" | "homework" | "counters"
    child_name: str
    title: str
    details: str = ""
    when: str = ""
    extra: dict = field(default_factory=dict)

    def format(self) -> str:
        lines = [f"[{self.kind}] {self.child_name}: {self.title}"]
        if self.when:
            lines.append(f"  when: {self.when}")
        if self.details:
            lines.append(f"  {self.details}")
        return "\n".join(lines)
