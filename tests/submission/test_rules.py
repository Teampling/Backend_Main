from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

from app.modules.submission.rules import Evidence, Review, evidence_issue, fingerprint, zip_files
from app.modules.submission.schemas import Candidate, Plan
from app.modules.submission.service import Submission


def file(**changes):
    values = dict(id="file-event", kind="file", owner="owner", latest_id="file-event",
                  attachment_id="attachment", filename="팀.pdf", content_type="application/pdf",
                  size=20, latest_version=2, review=Review("request", "decision", 2, "attachment"))
    return Evidence(**(values | changes))


def test_approval_applies_to_exact_current_target():
    assert evidence_issue(file(), {"format": "pdf", "filename": "팀.pdf", "max_bytes": 20}) is None
    assert evidence_issue(file(review=Review("request", "decision", 1, "attachment")), {}) == "review"
    assert evidence_issue(file(review=Review("request", "decision", 2, "other")), {}) == "review"
    assert evidence_issue(file(latest_id="new-file"), {}) == "superseded"
    assert evidence_issue(file(size=None), {}) == "missing"
    assert evidence_issue(file(), {"max_bytes": 19}) == "size"
    assert evidence_issue(file(), {"format": "png"}) == "format"
    assert evidence_issue(file(), {"filename": "다른.pdf"}) == "filename"


def test_link_approval_is_version_and_url_specific():
    link = Evidence(id="result", kind="link", owner="owner", latest_id="result",
                    latest_version=1, url="https://example.test/doc",
                    review=Review("request", "decision", 1, url="https://example.test/other"))
    assert evidence_issue(link, {}) == "review"
    verified = Evidence(id="result", kind="link", owner="owner", latest_id="result",
                        latest_version=1, url="https://example.test/doc",
                        review=Review("request", "decision", 1))
    assert evidence_issue(verified, {}) is None
    assert fingerprint(link) != fingerprint(verified)


def test_zip_uses_flat_unique_names():
    archive = zip_files([("../팀.pdf", "pdf", b"a"), ("다른.pdf", "pdf", b"b")])
    with ZipFile(BytesIO(archive)) as zipped:
        assert zipped.namelist() == ["01-팀.pdf", "02-다른.pdf"]
        assert zipped.read("01-팀.pdf") == b"a"


def test_confirmation_stays_with_its_own_evidence_and_project_membership():
    leader, peer, owner, work_id, link_id, individual_id = [uuid4() for _ in range(6)]
    link = Evidence(str(link_id), "link", str(owner), str(link_id), 1, url="https://example.test/one",
                    review=Review("request", "approve", 1))
    plan = Plan(source="원문", source_verified=True, deadline="2026-12-21T12:00:00+09:00",
                submitter_id=leader, destination="LMS", conditions=[
                    dict(id=individual_id, label="내 확인", kind="individual"),
                    dict(id=link_id, label="공유 링크", kind="link", work_id=work_id, event_id=link_id),
                ])
    submission = Submission(None, uuid4(), peer)
    submission.leader = str(leader)
    submission.members = {str(leader): "leader", str(peer): "joined", str(owner): "joined"}
    candidate = Candidate(work_id=work_id, event_id=link_id, title="작업", kind="link",
                          filename=None, size=None, url=link.url, version=1, issue=None)
    submission.entries = {(str(work_id), "link"): (candidate, link)}
    submission.row = SimpleNamespace(plan=plan.model_dump(mode="json"), revision=1, confirmations={}, report=None)
    first, second = submission.evaluate().status.checks
    submission.confirm(individual_id, first.token, True)
    submission.confirm(link_id, second.token, True)
    confirmed = submission.evaluate().status
    assert [check.confirmed_by_me for check in confirmed.checks] == [True, True]
    assert not confirmed.ready

    submission.entries[(str(work_id), "link")] = (candidate, replace(link, review=None))
    assert [check.confirmed_by_me for check in submission.evaluate().status.checks] == [True, False]
    submission.members[str(peer)] = "rejoined"
    assert not submission.evaluate().status.checks[0].confirmed_by_me
