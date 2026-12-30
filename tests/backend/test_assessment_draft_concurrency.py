import hashlib
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, select, text
from sqlalchemy.engine import RowMapping, make_url
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.pool import NullPool
from test_assessment_admin import _client, _document
from wsi_viewer import database as database_module
from wsi_viewer.database import session_factory
from wsi_viewer.models import (
    AssessmentAttempt,
    AssessmentDraft,
    AssessmentGradebookRow,
    AssessmentMutationReceipt,
    AssessmentParticipant,
    AssessmentResponse,
    AssessmentScoreVersion,
    AssessmentSession,
    LearnerProfile,
)


@pytest.fixture(params=["sqlite", "postgres"])
def draft_client(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    if request.param == "sqlite":
        client, _ = _client(tmp_path)
        try:
            yield client
        finally:
            client.close()
        return
    database_url = os.getenv("PATHLAB_POSTGRES_TEST_URL")
    if not database_url:
        pytest.skip("isolated PostgreSQL is required for actual draft revision admission")
    url = make_url(database_url)
    assert url.get_backend_name() == "postgresql"
    schema = f"assessment_revision_{uuid.uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    isolated = url.update_query_dict({"options": f"-c search_path={schema}"})
    isolated_engines = []

    def isolated_create_engine(target, **kwargs):
        if make_url(target) != isolated:
            return create_engine(target, **kwargs)
        connect_args = dict(kwargs.pop("connect_args", {}))
        existing_options = connect_args.get("options", "")
        connect_args["options"] = f"{existing_options} -c search_path={schema}".strip()
        engine = create_engine(target, connect_args=connect_args, **kwargs)
        isolated_engines.append(engine)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT current_schema()")) == schema
        return engine

    monkeypatch.setattr(database_module, "create_engine", isolated_create_engine)
    client = None
    try:
        client, _ = _client(tmp_path, database_url=isolated.render_as_string(hide_password=False))
        yield client
    finally:
        if client is not None:
            client.close()
        for engine in isolated_engines:
            engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.mark.parametrize("methods", [("save", "save"), ("save", "import"), ("import", "import")])
def test_competing_draft_mutations_admit_only_one_revision(
    draft_client: TestClient, methods: tuple[str, str]
) -> None:
    client = draft_client
    payload = {"title": "Synthetic revision QA", "document": _document()}
    draft = client.post("/api/v2/admin/assessment/drafts", json=payload).json()
    source = client.post("/api/v2/admin/assessment/drafts", json=payload).json()
    path = f"/api/v2/admin/assessment/drafts/{draft['id']}"
    barrier = Barrier(2, timeout=10)

    def after_read(_database: OrmSession, target: object) -> None:
        if (
            isinstance(target, AssessmentDraft)
            and target.id == draft["id"]
            and target.revision == 1
        ):
            barrier.wait()

    def mutate(entry: tuple[int, str]) -> tuple[int, dict]:
        index, method = entry
        with TestClient(client.app) as other:
            other.cookies.update(client.cookies)
            other.headers.update(client.headers)
            if method == "save":
                response = other.patch(
                    path,
                    headers={"If-Match": "1"},
                    json={"document": {**_document(), "title": f"Synthetic writer {index}"}},
                )
            else:
                response = other.post(
                    f"{path}/import-questions",
                    json={
                        "sourceDraftId": source["id"],
                        "itemIds": ["item-1"],
                        "expectedRevision": 1,
                    },
                )
            return response.status_code, response.json()

    event.listen(OrmSession, "loaded_as_persistent", after_read)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(mutate, enumerate(methods)))
    finally:
        event.remove(OrmSession, "loaded_as_persistent", after_read)
    assert sorted(status for status, _ in results) == [200, 409]
    winner = next(body for status, body in results if status == 200)
    loser = next(body for status, body in results if status == 409)
    assert loser["detail"]["code"] == "ASSESSMENT_DRAFT_CONFLICT"
    assert loser["detail"]["revision"] == 2
    persisted = client.get(path).json()
    assert winner["revision"] == persisted["revision"] == 2
    assert persisted["document"] == winner["document"]


def test_archive_after_draft_read_prevents_late_document_save(draft_client: TestClient) -> None:
    client = draft_client
    draft = client.post(
        "/api/v2/admin/assessment/drafts",
        json={"title": "Synthetic archive QA", "document": _document()},
    ).json()
    path = f"/api/v2/admin/assessment/drafts/{draft['id']}"
    loaded, resume = Event(), Event()

    def after_read(_database: OrmSession, target: object) -> None:
        if isinstance(target, AssessmentDraft) and target.id == draft["id"] and not loaded.is_set():
            loaded.set()
            assert resume.wait(10)

    event.listen(OrmSession, "loaded_as_persistent", after_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            saving = pool.submit(
                client.patch,
                path,
                headers={"If-Match": "1"},
                json={"document": {**_document(), "title": "Late synthetic edit"}},
            )
            try:
                assert loaded.wait(10)
                assert client.post(f"{path}/archive").status_code == 200
            finally:
                resume.set()
            assert saving.result(timeout=10).status_code == 409
    finally:
        event.remove(OrmSession, "loaded_as_persistent", after_read)
    assert client.get(path).status_code == 409
    with session_factory(client.app.state.settings)() as database:
        persisted = database.get(AssessmentDraft, draft["id"])
        assert persisted is not None
        assert persisted.status == "archived"
        assert persisted.revision == 1
        assert persisted.document == _document()


def _open_roster_quiz(teacher: TestClient) -> tuple[str, str, str]:
    admin = "/api/v2/admin/assessment"
    cohort = teacher.post(f"{admin}/classes", json={"name": "Synthetic recovery"})
    assert cohort.status_code == 201
    cohort_id = cohort.json()["id"]
    roster = f"{admin}/classes/{cohort_id}/import"
    rows = "student_id,first_name\ns001,Synthetic"
    preview = teacher.post(f"{roster}/preview", json={"rows": rows})
    assert preview.status_code == 200
    imported = teacher.post(
        f"{roster}/commit", json={"rows": rows, "checksum": preview.json()["checksum"]}
    )
    assert imported.status_code == 201 and imported.json() == {"created": 1}
    draft = teacher.post(
        f"{admin}/drafts", json={"title": "Synthetic recovery", "document": _document()}
    )
    assert draft.status_code == 201
    published = teacher.post(
        f"{admin}/drafts/{draft.json()['id']}/publish",
        json={
            "mode": "quiz",
            "cohortId": cohort_id,
            "accessCode": "quiz-code",
            "durationSeconds": 3600,
            "maxAttempts": 1,
            "releasePolicy": {"timing": "manual"},
        },
    )
    assert published.status_code == 201
    administration_id = published.json()["administrationId"]
    opened = teacher.post(f"{admin}/administrations/{administration_id}/open")
    assert opened.status_code == 200 and opened.json()["status"] == "open"
    return cohort_id, administration_id, published.json()["publicId"]


def _committed_submission(
    reader: Engine, schema: str, administration_id: str, attempt_id: str, session_id: str
) -> tuple[RowMapping, ...]:
    # One physical connection per snapshot. Count whole tables in this single-learner schema
    # so a duplicate under a different ID cannot be hidden by filtering on the expected ID.
    with reader.connect() as connection, connection.begin():
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        assert connection.scalar(text("SELECT current_schema()")) == schema
        profile, participant, session, attempt, answer, score, grade = (
            connection.execute(select(model.__table__)).mappings().one()
            for model in (
                LearnerProfile,
                AssessmentParticipant,
                AssessmentSession,
                AssessmentAttempt,
                AssessmentResponse,
                AssessmentScoreVersion,
                AssessmentGradebookRow,
            )
        )
        receipts = connection.execute(
            select(AssessmentMutationReceipt.__table__).order_by(AssessmentMutationReceipt.id)
        ).mappings().all()

    assert profile["student_id"] == "s001" and participant["learner_id"] == profile["id"]
    assert participant["kind"] == "roster"
    assert session["id"] == session_id and session["revoked_at"] is None
    assert session["participant_id"] == participant["id"] == attempt["participant_id"]
    assert participant["administration_id"] == attempt["administration_id"] == administration_id
    assert attempt["id"] == attempt_id and attempt["ordinal"] == 1
    assert attempt["status"] == "submitted" and attempt["submitted_at"] is not None
    assert answer["attempt_id"] == score["attempt_id"] == attempt_id
    assert answer["item_id"] == "item-1" and answer["revision"] == 1
    assert answer["response"] == {"optionId": "option-a"}
    assert score["version"] == 1 and score["points"] == score["maximum_points"] == 1
    assert grade["administration_id"] == administration_id
    assert grade["participant_id"] == participant["id"]
    assert grade["status"] == "graded" and grade["score_version_id"] == score["id"]
    assert all(row["session_id"] == session_id for row in receipts)
    submit = f"attempt:{attempt_id}:submit"
    assert sorted(row["operation"] for row in receipts) == sorted(
        ["attempt:start", f"attempt:{attempt_id}:responses", submit]
    )
    receipt = next(row for row in receipts if row["operation"] == submit)
    assert receipt["key_hash"] == hashlib.sha256(f"final-submit:{attempt_id}".encode()).hexdigest()
    assert receipt["request_hash"] == hashlib.sha256(b"{}").hexdigest()
    assert receipt["status_code"] == 200
    _assert_submission(receipt["response"])
    return profile, participant, session, attempt, answer, score, grade, *receipts


def _assert_submission(body: dict[str, object]) -> None:
    # Same complete score-free contract for both HTTP responses and the committed receipt.
    assert set(body) == {"status", "anonymousAggregateOnly", "needsGrading", "requiredMissing"}
    assert body["status"] == "submitted"
    assert body["anonymousAggregateOnly"] is False
    assert body["needsGrading"] is False
    assert body["requiredMissing"] == []


@pytest.mark.parametrize("draft_client", ["postgres"], indirect=True)
def test_postgres_roster_recovers_discarded_submit(draft_client: TestClient) -> None:
    teacher = draft_client
    url = make_url(teacher.app.state.settings.database_url)
    assert url.get_backend_name() == "postgresql"
    options = url.query["options"]
    assert isinstance(options, str) and options.startswith("-c search_path=assessment_revision_")
    schema = options.removeprefix("-c search_path=")
    cohort_id, administration_id, public_id = _open_roster_quiz(teacher)
    api = "/api/v2/assessment"
    admin = "/api/v2/admin/assessment/administrations"
    results = f"{admin}/{administration_id}/results"
    with closing(TestClient(teacher.app)) as learner:
        access = learner.post(
            f"{api}/access",
            headers={"Idempotency-Key": "roster-access"},
            json={
                "kind": "roster",
                "publicId": public_id,
                "studentIdentifier": "s001",
                "accessCode": "quiz-code",
            },
        )
        assert access.status_code == 201
        session_id = hashlib.sha256(
            learner.cookies["pathlab_assessment_session"].encode()
        ).hexdigest()
        learner.headers.update({"X-CSRF-Token": access.json()["csrfToken"]})
        started = learner.post(f"{api}/attempts", headers={"Idempotency-Key": "roster-start"})
        assert started.status_code == 201
        attempt_id = started.json()["id"]
        attempt = f"{api}/attempts/{attempt_id}"
        answer = {"itemId": "item-1", "revision": 1, "response": {"optionId": "option-a"}}
        saved = learner.patch(
            f"{attempt}/responses",
            headers={"Idempotency-Key": "roster-save"},
            json={"responses": [answer]},
        )
        assert saved.status_code == 200 and saved.json() == {"saved": 1}

        def submit_and_discard() -> None:
            # Observe the real response at the test boundary only. No result feeds recovery.
            reply = learner.post(
                f"{attempt}/submit", headers={"Idempotency-Key": f"final-submit:{attempt_id}"}
            )
            assert reply.status_code == 200
            _assert_submission(reply.json())

        reader = create_engine(url, poolclass=NullPool, isolation_level="REPEATABLE READ")

        def snapshot() -> tuple[RowMapping, ...]:
            return _committed_submission(reader, schema, administration_id, attempt_id, session_id)

        try:
            submit_and_discard()
            committed = snapshot()
            restored = learner.get(f"{api}/session")
            assert restored.status_code == 200 and restored.json()["publicId"] == public_id
            recovered = restored.json()["attempt"]
            assert recovered["id"] == attempt_id and recovered["status"] == "submitted"
            assert recovered["ordinal"] == 1 and recovered["responses"] == [answer]
            assert "score" not in recovered
            assert snapshot() == committed

            replay = learner.post(
                f"{attempt}/submit", headers={"Idempotency-Key": f"final-submit:{recovered['id']}"}
            )
            assert replay.status_code == 200
            _assert_submission(replay.json())
            assert snapshot() == committed
            reloaded = learner.get(f"{api}/session")
            assert reloaded.status_code == 200 and reloaded.json()["attempt"] == recovered
            assert snapshot() == committed
            withheld = learner.get(f"{attempt}/result")
            assert withheld.status_code == 404
            assert withheld.json()["detail"]["code"] == "ASSESSMENT_RESULT_NOT_RELEASED"
            assert learner.get(results).status_code == 401

            listing = teacher.get(admin)
            assert listing.status_code == 200
            (listed,) = listing.json()["items"]
            assert listed["id"] == administration_id and listed["cohortId"] == cohort_id
            assert listed["responses"] == listed["completedParticipants"] == 1
            assert listed["expectedParticipants"] == 1
            report = teacher.get(results)
            assert report.status_code == 200
            assert report.json()["administration"]["id"] == administration_id
            individuals = report.json()["individuals"]
            assert individuals["total"] == 1
            (row,) = individuals["items"]
            assert row["studentId"] == "s001" and row["attemptId"] == attempt_id
            assert row["status"] == "graded" and row["scoreVersion"] == 1
            assert row["points"] == row["maximumPoints"] == "1.000"
            assert row["responses"] == {"item-1": answer["response"]}
            assert snapshot() == committed
        finally:
            reader.dispose()
