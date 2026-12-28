"""One school, independent bells. Copy into apps/api/src/tests/ on each revision.

Run from apps/api: uv sync --frozen && uv run --frozen pytest -v src/tests/test_tuesday_morning.py
Uses the public suite's in-memory database, instructor role and quiet fixtures.
No live school, browser, mail, media files or external services required.
"""

from unittest.mock import patch

import pytest
from sqlmodel import select

from src.db.courses.courses import CourseUpdate
from src.db.organization_config import OrganizationConfig
from src.db.resource_authors import ResourceAuthor
from src.db.usergroup_resources import UserGroupResource
from src.db.usergroups import UserGroup
from src.db.users import APITokenUser
from src.security.rbac.rbac import check_usergroup_access
from src.services.admin.admin import update_user_profile
from src.services.courses.courses import update_course
from src.services.courses.transfer.import_service import _import_activity
from src.services.usergroups.sync import sync_org
from src.tests.fixtures.invitations import _public, _user

pytestmark = pytest.mark.usefixtures("quiet")
MONDAY = "2026-12-21T09:00:00"


@pytest.fixture
async def ada(db, world):
    teacher = await _user(db, 41, "Ada@example.com", world.org, world.instructor.id)
    teacher.first_name = "Ada"
    teacher.last_name = "Green"
    teacher.email_verified_at = MONDAY
    db.add(ResourceAuthor(
        resource_uuid=world.course.course_uuid, user_id=teacher.id,
        authorship="CREATOR", authorship_status="ACTIVE",
    ))
    await db.commit()
    return teacher


async def test_0800_register_corrects_a_surname(db, world, ada):
    # The school's directory also lowercases email on every export.
    directory = APITokenUser(
        org_id=world.org.id, created_by_user_id=world.admin.id,
        rights={"users": {"action_update": True}},
    )
    with patch("src.security.auth.revoke_user_sessions_before", create=True) as sign_out:
        await update_user_profile(
            directory, ada.id, {"last_name": "Greene", "email": "ada@example.com"}, db,
        )
        await db.refresh(ada)
        assert ada.last_name == "Greene"
        assert ada.email.lower() == "ada@example.com"
        assert ada.email_verified and ada.email_verified_at == MONDAY
        sign_out.assert_not_called()


@pytest.mark.parametrize("negate", [False, True], ids=["North", "not-North"])
async def test_0815_retiring_a_question_keeps_the_class(db, world, negate):
    org, course = world.org, world.course
    course.public = False
    config = (await db.execute(select(OrganizationConfig).where(
        OrganizationConfig.org_id == org.id,
    ))).scalar_one()
    original = dict(config.config)
    config.config = {**original, "customization": {
        "signup_fields": {"fields": [{"key": "campus", "label": "Campus"}]},
    }}
    north = await _user(db, 51, "noor@example.com", org, world.user_role.id)
    south = await _user(db, 52, "sol@example.com", org, world.user_role.id)
    north.extra_metadata = {"signup_fields": {"campus": "North"}}
    south.extra_metadata = {"signup_fields": {"campus": "South"}}
    group = await db.get(UserGroup, 1)
    group.kind = "smart"
    group.rules = {"conditions": [
        {"type": "signup_field", "key": "campus", "value": "North", "negate": negate},
    ]}
    db.add(UserGroupResource(
        usergroup_id=group.id, resource_uuid=course.course_uuid, org_id=org.id,
    ))
    await db.commit()

    async def class_list():
        return [p.username for p in (north, south)
                if await check_usergroup_access(course.course_uuid, p.id, db)]

    await sync_org(db, org.id)
    expected = ["sol"] if negate else ["noor"]
    assert await class_list() == expected
    config.config = original
    await db.commit()
    for _ in range(2):  # The scheduled retry should leave them alone too.
        await sync_org(db, org.id)
        assert await class_list() == expected


@pytest.mark.parametrize("finished", [True, False], ids=["complete", "partial"])
async def test_0845_video_lesson_import(db, org, course, chapter, tmp_path, finished):
    english = {"code": "en", "status": "ready"}
    expected = {"captions": {"status": "ready", "languages": [english.copy()]}}
    if finished:
        expected["chapters"] = {"status": "ready", "items": []}
    data = {
        "name": "Where the shadows fall",
        "activity_type": "TYPE_VIDEO",
        "activity_sub_type": "SUBTYPE_VIDEO_HOSTED",
        "extra_metadata": {
            "captions": {
                "status": "ready" if finished else "partial",
                "languages": [english] if finished else [
                    english, {"code": "fr", "status": "failed"},
                ],
            },
            "chapters": {"status": "ready" if finished else "queued", "items": []},
        },
    }
    source = tmp_path / "lesson"
    source.mkdir()
    lesson = await _import_activity(
        str(source), data, course, chapter, str(tmp_path / "new"), org, db,
    )
    await db.commit()
    await db.refresh(lesson)
    assert lesson.extra_metadata == expected


async def test_0900_ada_can_still_edit_her_course(db, ada, course, mock_request):
    with patch("src.services.courses.courses.index_course"):
        await update_course(
            mock_request, CourseUpdate(name="Light and shadow"),
            course.course_uuid, _public(ada), db,
        )
    await db.refresh(course)
    assert course.name == "Light and shadow"
