"""Code used to retrieve cases for parsing and capture progress in the
ApplicationConfiguration table in the database.

"STATE", in the context of this file, refers to data persisted in the database
representing the state of processed cases.  The database record in the
ApplicationConfiguration table records progress, preventing reprocessing of
cases."""

import json
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tasks.specimen_level_parser.specimen_parser_runner import CandidateCase

STATE_RECORD_NAME = "PIRO_SPECIMEN_PARSER_STATE"

# query for the newest cases in PIRO
_RECENT_QUERY = text("""
    SELECT TOP (:page_size) events.ChangedAt, events.SourceKind,
           events.SourceId, events.CaseId
    FROM (
        SELECT COALESCE(c.UpdateDate, c.CreateDate) AS ChangedAt,
               1 AS SourceKind, c.CaseId AS SourceId, c.CaseId
          FROM [Case] c
        UNION ALL
        SELECT COALESCE(cc.UpdateDate, cc.CreateDate), 2,
               cc.CaseCommentId, cc.CaseId
          FROM CaseComment cc
          JOIN CommentType ct ON ct.CommentTypeId = cc.CommentTypeId
         WHERE ct.Code = 'FINAL'
        UNION ALL
        SELECT COALESCE(s.UpdateDate, s.CreateDate), 3,
               s.SpecimenId, s.CaseId
          FROM Specimen s
    ) events
    WHERE events.ChangedAt <= CAST(:upper_bound AS datetime)
      AND (
          events.ChangedAt > CAST(:changed_at AS datetime)
          OR (events.ChangedAt = CAST(:changed_at AS datetime)
              AND events.SourceKind > :source_kind)
          OR (events.ChangedAt = CAST(:changed_at AS datetime)
              AND events.SourceKind = :source_kind
              AND events.SourceId > :source_id)
      )
    ORDER BY events.ChangedAt, events.SourceKind, events.SourceId
""")

# query for historical cases by case ID range
_HISTORICAL_QUERY = text("""
    SELECT TOP (:page_size) CaseId
      FROM [Case]
     WHERE CaseId > :last_case_id AND CaseId <= :upper_case_id
     ORDER BY CaseId
""")


class CandidateCaseGetter:
    """Track recent changes and cyclic historical scans in PIRO."""

    def __init__(
        self,
        engine: Engine,
        page_size: int = 100,
        state_name: str = STATE_RECORD_NAME,
        overlap_minutes: int = 5,
    ) -> None:
        if not 1 <= page_size <= 1000:
            raise ValueError("Discovery page size must be between 1 and 1000.")
        if not state_name or len(state_name) > 100:
            raise ValueError(
                "Discovery state name must contain 1 to 100 characters."
            )
        if overlap_minutes < 0:
            raise ValueError("Discovery overlap cannot be negative.")
        self._engine = engine
        self._page_size = page_size
        self._state_name = state_name
        self._pending: list[CandidateCase] = []
        self._pending_phase: str | None = None

        with self._engine.begin() as connection:
            limits = connection.execute(
                text("SELECT GETDATE(), COALESCE(MAX(CaseId), 0) FROM [Case]")
            ).one()
            self._upper_time: datetime = limits[0]
            self._upper_case_id: int = limits[1]
            rows = (
                connection.execute(
                    text("""
                    SELECT ApplicationConfigurationId, ConfigValue, IsActive
                      FROM ApplicationConfiguration WITH (UPDLOCK, HOLDLOCK)
                     WHERE ConfigName = :name
                """),
                    {"name": state_name},
                )
                .mappings()
                .all()
            )
            if len(rows) > 1:
                raise RuntimeError(
                    "Duplicate specimen discovery state entries."
                )
            if rows:
                if not rows[0]["IsActive"]:
                    raise RuntimeError(
                        "The specimen discovery state is inactive."
                    )
                self._state_id = rows[0]["ApplicationConfigurationId"]
                self._raw_state = rows[0]["ConfigValue"]
                self._state = self._decode_state(self._raw_state)
            else:
                self._state = {
                    "version": 1,
                    "recent": [self._upper_time.isoformat(), 0, 0],
                    "recent_sweep_open": True,
                    "historical": 0,
                }
                self._raw_state = self._encode_state(self._state)
                self._state_id = connection.execute(
                    text("""
                        INSERT INTO ApplicationConfiguration
                            (ConfigName, ConfigValue, IsActive, CreateDate, CreateBy)
                        OUTPUT INSERTED.ApplicationConfigurationId
                        VALUES (:name, :value, 1, GETDATE(), 'piro-airflow')
                    """),  # noqa:E501
                    {"name": state_name, "value": self._raw_state},
                ).scalar_one()

        if datetime.fromisoformat(self._state["recent"][0]) > self._upper_time:
            raise RuntimeError("Specimen discovery clock moved backwards.")
        if not self._state["recent_sweep_open"]:
            state = self._state.copy()
            overlap_start = datetime.fromisoformat(
                state["recent"][0]
            ) - timedelta(minutes=overlap_minutes)
            state["recent"] = [overlap_start.isoformat(), 0, 0]
            state["recent_sweep_open"] = True
            self._save_state(state)

    @property
    def recent_cursor_lag_seconds(self) -> float:
        cursor_time = datetime.fromisoformat(self._state["recent"][0])
        return max(0.0, (self._upper_time - cursor_time).total_seconds())

    @staticmethod
    def _encode_state(state: dict) -> str:
        """Generate a JSON string from a dict representing the state."""

        return json.dumps(state, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _decode_state(raw: str) -> dict:
        """Parse JSON state values into a dict, and validate the values."""

        try:
            state = json.loads(raw)
            recent = state["recent"]
            historical = state["historical"]
            if (
                type(state["version"]) is not int
                or state["version"] != 1
                or not isinstance(recent, list)
                or len(recent) != 3
                or not isinstance(recent[0], str)
                or type(recent[1]) is not int
                or type(recent[2]) is not int
                or type(historical) is not int
                or type(state["recent_sweep_open"]) is not bool
                or recent[1] not in range(4)
                or recent[2] < 0
                or historical < 0
            ):
                raise ValueError("Invalid cursor values.")
            parsed = datetime.fromisoformat(recent[0])
            if parsed.tzinfo is not None:
                raise ValueError(
                    "Database timestamps must not contain a timezone."
                )
            return state
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("Invalid specimen discovery state.") from exc

    def _save_state(self, state: dict) -> None:
        """Save state values to the database, in the ApplicationConfiguration
        table."""

        new_value = self._encode_state(state)
        with self._engine.begin() as connection:
            rows = (
                connection.execute(
                    text("""
                    SELECT ApplicationConfigurationId, ConfigValue, IsActive
                      FROM ApplicationConfiguration WITH (UPDLOCK, HOLDLOCK)
                     WHERE ConfigName = :name
                """),
                    {"name": self._state_name},
                )
                .mappings()
                .all()
            )
            if (
                len(rows) != 1
                or rows[0]["ApplicationConfigurationId"] != self._state_id
                or not rows[0]["IsActive"]
                or rows[0]["ConfigValue"] != self._raw_state
            ):
                raise RuntimeError(
                    "Specimen discovery state changed concurrently."
                )
            result = connection.execute(
                text("""
                    UPDATE ApplicationConfiguration
                       SET ConfigValue = :value, UpdateDate = GETDATE(),
                           UpdateBy = 'piro-airflow'
                     WHERE ApplicationConfigurationId = :id
                """),
                {"value": new_value, "id": self._state_id},
            )
            if result.rowcount != 1:
                raise RuntimeError(
                    "Unable to persist specimen discovery state."
                )
        self._state = state
        self._raw_state = new_value

    def get_next_candidate_case(self, phase: str) -> CandidateCase | None:
        if phase not in ("recent", "historical"):
            raise ValueError(f"Unknown specimen discovery phase {phase!r}.")
        if self._pending:
            if phase != self._pending_phase:
                raise RuntimeError(
                    "Cannot change phase with pending candidates."
                )
            return self._pending[0]

        with self._engine.connect() as connection:
            if phase == "recent":
                changed_at, source_kind, source_id = self._state["recent"]
                rows = (
                    connection.execute(
                        _RECENT_QUERY,
                        {
                            "page_size": self._page_size,
                            "upper_bound": self._upper_time,
                            "changed_at": datetime.fromisoformat(changed_at),
                            "source_kind": source_kind,
                            "source_id": source_id,
                        },
                    )
                    .mappings()
                    .all()
                )
                self._pending = [
                    CandidateCase(
                        row["CaseId"],
                        self._encode_state(
                            {
                                "recent": [
                                    row["ChangedAt"].isoformat(),
                                    row["SourceKind"],
                                    row["SourceId"],
                                ]
                            }
                        ),
                    )
                    for row in rows
                ]
            else:
                rows = (
                    connection.execute(
                        _HISTORICAL_QUERY,
                        {
                            "page_size": self._page_size,
                            "last_case_id": self._state["historical"],
                            "upper_case_id": self._upper_case_id,
                        },
                    )
                    .scalars()
                    .all()
                )
                self._pending = [
                    CandidateCase(
                        case_id, self._encode_state({"historical": case_id})
                    )
                    for case_id in rows
                ]

        if self._pending:
            self._pending_phase = phase
            return self._pending[0]

        state = self._state.copy()
        if phase == "recent":
            if datetime.fromisoformat(state["recent"][0]) < self._upper_time:
                state["recent"] = [self._upper_time.isoformat(), 0, 0]
            state["recent_sweep_open"] = False
        else:
            state["historical"] = 0
        if state != self._state:
            self._save_state(state)
        return None

    def acknowledge(self, phase: str, candidate: CandidateCase) -> None:
        if (
            phase != self._pending_phase
            or not self._pending
            or candidate != self._pending[0]
        ):
            raise RuntimeError(
                "Cannot acknowledge an unexpected specimen candidate."
            )
        state = self._state.copy()
        state[phase] = json.loads(candidate.cursor)[phase]
        self._save_state(state)
        self._pending.pop(0)
