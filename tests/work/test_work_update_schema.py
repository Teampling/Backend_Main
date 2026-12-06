from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.modules.work.schemas import WorkUpdateIn
from app.shared.enums import WorkState


def test_status_patch_leaves_existing_dates_untouched():
    patch = WorkUpdateIn(state=WorkState.DONE)

    assert patch.model_dump(exclude_unset=True) == {"state": WorkState.DONE}


def test_only_supplied_date_is_normalized():
    patch = WorkUpdateIn(start_date=datetime(2026, 12, 7, 9))

    assert patch.model_dump(exclude_unset=True) == {
        "start_date": datetime(2026, 12, 7, 9, tzinfo=timezone.utc),
    }


def test_work_date_cannot_be_cleared():
    with pytest.raises(ValidationError):
        WorkUpdateIn(end_date=None)
