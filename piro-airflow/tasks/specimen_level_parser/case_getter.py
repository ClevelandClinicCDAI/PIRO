"""Code used to retrieve cases for parsing and capture progress in the
ApplicationConfiguration table in the database."""

import json
from datetime import datetime, timedelta

from sqlalchemy import text, TextClause
from sqlalchemy.engine import Engine, Row
from typing import Sequence

from tasks.specimen_level_parser.specimen_parser_runner import CandidateCase

STATE_RECORD_NAME: str = "PIRO_SPECIMEN_PARSER_STATE"


"""
Query for New ("recent") PIRO cases.

Selects cases with a case record, Final case comment, or specimen that:
    - changed more recently than the 'changed_at' argument
    - OR have the same 'changed_at' value but a higher 'source_kind'
    - OR have the same 'change_at' and 'source_kind' but a higher 'source_id'.

    Source Kind 1: Case
    Source Kind 2: CaseComment
    Source Kind 3: Specimen
"""
_RECENT_QUERY: TextClause = text("""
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

# Query historical cases from the highest ID down.
_HISTORICAL_QUERY: TextClause = text("""
    SELECT TOP (:page_size) CaseId
      FROM [Case]
     WHERE CaseId > 0
       AND CaseId <= :max_case_id
       AND (:historical_cursor = 0 OR CaseId < :historical_cursor)
     ORDER BY CaseId DESC
""")


class CandidateCaseGetter:
    """Retrieve candidate cases and track progress in the PIRO database.

    This class implements the 'CandidateSource' protocol from the "runner"
    module."""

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

        self._engine: Engine = engine
        self._page_size: int = page_size
        self._state_name: str = state_name
        self._overlap_minutes: int = overlap_minutes
        self._raw_state: str
        self._state: dict
        self._pending: list[CandidateCase] = []
        self._pending_phase: str | None = None
        self._processing_start_time: datetime
        self._max_case_id: int

        self._initialize_state()

    def _initialize_state(self) -> None:
        """Query for the current 'state' as captured in the database, or create
        and set it up if missing.

        "STATE", in the context of this file, refers to data persisted in the
        database representing the progress of processed cases.  The database
        record in the 'ApplicationConfiguration' table records progress,
        preventing reprocessing of cases."""

        with self._engine.begin() as connection:
            limits: Row = connection.execute(
                text("SELECT GETDATE(), COALESCE(MAX(CaseId), 0) FROM [Case]")
            ).one()
            self._processing_start_time = limits[0]
            self._max_case_id = limits[1]

            config_record: Sequence = (
                connection.execute(
                    text("""
                        SELECT ApplicationConfigurationId, ConfigValue, IsActive
                        FROM ApplicationConfiguration WITH (UPDLOCK, HOLDLOCK)
                        WHERE ConfigName = :name
                        """),  # noqa:E501
                    {"name": self._state_name},
                )
                .mappings()
                .all()
            )
            if len(config_record) > 1:
                raise RuntimeError("Duplicate configuration rows found.")

            if config_record:
                # use the existing config record
                if not config_record[0]["IsActive"]:
                    raise RuntimeError("The Configuration row is inactive.")

                self._config_record_id: int = config_record[0][
                    "ApplicationConfigurationId"
                ]
                self._raw_state = config_record[0]["ConfigValue"]
                self._state = self._decode_state(raw_state=self._raw_state)
            else:
                # create a new config record if none exist
                self._state = {
                    "version": 1,
                    "recent_stage_values": [  # changed_at, source_kind, source_id  # noqa:E501
                        self._processing_start_time.isoformat(),
                        0,
                        0,
                    ],
                    "in_recent_stage": True,
                    "historical_cursor": 0,
                }
                self._raw_state = self._encode_state(self._state)
                self._config_record_id = connection.execute(
                    text("""
                        INSERT INTO ApplicationConfiguration
                            (ConfigName, ConfigValue, IsActive, CreateDate, CreateBy)
                        OUTPUT INSERTED.ApplicationConfigurationId
                        VALUES (:name, :value, 1, GETDATE(), 'piro-airflow')
                    """),  # noqa:E501
                    {"name": self._state_name, "value": self._raw_state},
                ).scalar_one()

        if (
            datetime.fromisoformat(self._state["recent_stage_values"][0])
            > self._processing_start_time
        ):
            raise RuntimeError("Specimen discovery clock moved backwards.")

        """Reset state values for the start of the run, if needed.  The
        "in_recent_stage" flag is reset to True, causing the job to begin
        by processing recent cases first.  And the 'changed_at' time is set
        back slightly, overlapping the previous run slightly, to ensure strict
        datetime comparisons don't omit recent cases.

        The 'in_recent_stage' flag in the configuration indicates whether
        or not new ("recent") case records (as opposed to historical) are being
        processed. When new case records are being processed, this is True.
        After new cases have been processed, the flag is set to False and
        processing of historical records begins."""
        if not self._state["in_recent_stage"]:
            state = self._state.copy()
            overlap_start = datetime.fromisoformat(
                state["recent_stage_values"][0]
            ) - timedelta(minutes=self._overlap_minutes)
            state["recent_stage_values"] = (
                [  # changed_at, source_kind, source_id
                    overlap_start.isoformat(),
                    0,
                    0,
                ]
            )
            state["in_recent_stage"] = True
            self._save_state(state)

    @property
    def recent_case_processing_lag_in_seconds(self) -> float:
        """Return a number, in seconds, denoting how far the "recent" phase
        processing progressed.

        A value of 0 means no lag (all recent cases were successfully
        processed).

        A value above 0 represents how much lag there is behind the current
        time.
        """
        cursor_time: datetime = datetime.fromisoformat(
            self._state["recent_stage_values"][0]  # changed_at
        )
        return max(
            0.0, (self._processing_start_time - cursor_time).total_seconds()
        )

    @staticmethod
    def _encode_state(state: dict) -> str:
        """Generate a JSON string from a dict representing the state."""

        return json.dumps(state, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _decode_state(raw_state: str) -> dict:
        """Parse JSON state values into a dict, and validate the values."""

        try:
            state = json.loads(raw_state)
            recent_stage_values: list = state["recent_stage_values"]
            historical_cursor: int = state["historical_cursor"]
            if (
                type(state["version"]) is not int
                or state["version"] != 1
                or not isinstance(recent_stage_values, list)
                or len(recent_stage_values) != 3
                or not isinstance(recent_stage_values[0], str)
                or type(recent_stage_values[1]) is not int
                or type(recent_stage_values[2]) is not int
                or type(historical_cursor) is not int
                or type(state["in_recent_stage"]) is not bool
                or recent_stage_values[1] not in range(4)
                or recent_stage_values[2] < 0
                or historical_cursor < 0
            ):
                raise ValueError("Invalid cursor values.")
            changed_at_datetime: datetime = datetime.fromisoformat(
                recent_stage_values[0]
            )
            if changed_at_datetime.tzinfo is not None:
                raise ValueError(
                    "Database timestamps must not contain a timezone."
                )
            return state
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("Invalid specimen discovery state.") from exc

    def _save_state(self, state: dict) -> None:
        """Save state values to the database, in the 'ApplicationConfiguration'
        table."""

        new_value: str = self._encode_state(state)
        with self._engine.begin() as connection:
            config_record = (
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
                len(config_record) != 1
                or config_record[0]["ApplicationConfigurationId"]
                != self._config_record_id
                or not config_record[0]["IsActive"]
                or config_record[0]["ConfigValue"] != self._raw_state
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
                {"value": new_value, "id": self._config_record_id},
            )
            if result.rowcount != 1:
                raise RuntimeError(
                    "Unable to persist specimen discovery state."
                )
        self._state = state
        self._raw_state = new_value

    def get_next_candidate_case(self, phase: str) -> CandidateCase | None:
        """Return the next case to be processed.

        Note that later checks may prevent the case from being processed; hence
        we refer to these as "Candidate" cases.

        This method's functionality is dependent on the current 'phase', with
        "recent" and "historical" handled differently.
        """

        if phase not in ("recent", "historical"):
            raise ValueError(f"Unknown specimen discovery phase {phase!r}.")

        # if the pending list is filled, return the first candidate
        if self._pending:
            if phase != self._pending_phase:
                raise RuntimeError(
                    "Cannot change phase with pending candidates."
                )
            return self._pending[0]

        # query to fill the pending list...
        with self._engine.connect() as connection:

            if phase == "recent":
                changed_at, source_kind, source_id = self._state[
                    "recent_stage_values"
                ]
                rows = (
                    connection.execute(
                        _RECENT_QUERY,
                        {
                            "page_size": self._page_size,
                            "upper_bound": self._processing_start_time,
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
                                "recent_stage_values": [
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
                            "historical_cursor": self._state[
                                "historical_cursor"
                            ],
                            "max_case_id": self._max_case_id,
                        },
                    )
                    .scalars()
                    .all()
                )
                self._pending = [
                    CandidateCase(
                        case_id,
                        self._encode_state({"historical_cursor": case_id}),
                    )
                    for case_id in rows
                ]

        # ...and return the first pending case
        if self._pending:
            self._pending_phase = phase
            return self._pending[0]

        """If no cases were found to add to the pending list, update the state
        as needed.

        If we ran out of cases during the 'recent' phase, update the timestamp
        and mark it closed so that 'historical' processing can begin.

        If we ran out of 'historical' cases to process, reset the database
        counter for historical cases to 0."""
        state: dict = self._state.copy()
        if phase == "recent":
            if (
                datetime.fromisoformat(state["recent_stage_values"][0])
                < self._processing_start_time
            ):
                state["recent_stage_values"] = (
                    [  # changed_at, source_kind, source_id
                        self._processing_start_time.isoformat(),
                        0,
                        0,
                    ]
                )
            state["in_recent_stage"] = False
        else:
            state["historical_cursor"] = 0

        if state != self._state:
            self._save_state(state)

        return None

    def acknowledge(self, phase: str, candidate: CandidateCase) -> None:
        """Remove a candidate case from the pending list, and update
        "state" as needed.

        Note that this method updates the datetime (for "recent" cases) or the
        cursor (for "historical") that is captured in the state, which forces
        subsequent queries to retrieve the next set of records."""

        if (
            phase != self._pending_phase
            or not self._pending
            or candidate != self._pending[0]
        ):
            raise RuntimeError(
                "Cannot acknowledge an unexpected specimen candidate."
            )

        state = self._state.copy()
        state_key = (
            "recent_stage_values" if phase == "recent" else "historical_cursor"
        )
        # advance the timestamp/cursor in the state
        state[state_key] = json.loads(candidate.cursor)[state_key]
        self._save_state(state)
        self._pending.pop(0)
