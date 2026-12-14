from collections.abc import Awaitable, Callable

import httpx

from db.models import Role
from tests.conftest import load_pdf
from tests.integration.conftest import JOB_BODY, Actor

PDF = "resumes/r01_ml_intern_strong_single.pdf"


async def _job(client: httpx.AsyncClient, actor: Actor) -> str:
    r = await client.post("/jobs", json=JOB_BODY, headers=actor.headers)
    assert r.status_code == 201
    return r.json()["id"]


async def _upload(client: httpx.AsyncClient, actor: Actor, job_id: str, name: str = PDF) -> httpx.Response:
    return await client.post(f"/jobs/{job_id}/resumes", headers=actor.headers,
                             files=[("files", ("cv.pdf", load_pdf(name), "application/pdf"))])


async def test_cross_org_access_is_404_everywhere(client: httpx.AsyncClient,
                                                  make_user: Callable[..., Awaitable[Actor]]) -> None:
    """IDOR: a recruiter in org B guessing org A's ids gets 404, never the data."""
    a = await make_user(Role.RECRUITER)
    b = await make_user(Role.RECRUITER)
    job_id = await _job(client, a)
    upload = (await _upload(client, a, job_id)).json()["results"][0]
    sid, cid = upload["screening_id"], upload["candidate_id"]

    for method, path in [("GET", f"/jobs/{job_id}"), ("GET", f"/jobs/{job_id}/candidates"),
                         ("GET", f"/screenings/{sid}"), ("GET", f"/screenings/{sid}/stream"),
                         ("POST", f"/screenings/{sid}/rescreen"), ("DELETE", f"/candidates/{cid}")]:
        r = await client.request(method, path, headers=b.headers)
        assert r.status_code == 404, (method, path, r.status_code)
    assert (await _upload(client, b, job_id)).status_code == 404
    assert (await client.get("/jobs", headers=b.headers)).json() == []
    assert (await client.get(f"/screenings/{sid}", headers=a.headers)).status_code == 200


async def test_hiring_manager_sees_only_assigned_jobs(client: httpx.AsyncClient,
                                                      make_user: Callable[..., Awaitable[Actor]]) -> None:
    rec = await make_user(Role.RECRUITER)
    hm = await make_user(Role.HIRING_MANAGER, org_id=rec.org_id)
    job_id = await _job(client, rec)
    sid = (await _upload(client, rec, job_id)).json()["results"][0]["screening_id"]

    assert (await client.get(f"/jobs/{job_id}", headers=hm.headers)).status_code == 404
    assert (await client.get(f"/screenings/{sid}", headers=hm.headers)).status_code == 404
    assert (await client.get("/jobs", headers=hm.headers)).json() == []

    r = await client.post(f"/jobs/{job_id}/assignments", json={"user_id": str(hm.user_id)}, headers=rec.headers)
    assert r.status_code == 204
    assert (await client.get(f"/jobs/{job_id}", headers=hm.headers)).status_code == 200
    assert (await client.get(f"/screenings/{sid}", headers=hm.headers)).status_code == 200
    assert len((await client.get("/jobs", headers=hm.headers)).json()) == 1


async def test_role_permissions(client: httpx.AsyncClient, make_user: Callable[..., Awaitable[Actor]]) -> None:
    rec = await make_user(Role.RECRUITER)
    hm = await make_user(Role.HIRING_MANAGER, org_id=rec.org_id)
    job_id = await _job(client, rec)
    await client.post(f"/jobs/{job_id}/assignments", json={"user_id": str(hm.user_id)}, headers=rec.headers)
    sid = (await _upload(client, rec, job_id)).json()["results"][0]["screening_id"]

    assert (await client.post("/jobs", json=JOB_BODY, headers=hm.headers)).status_code == 403
    assert (await _upload(client, hm, job_id)).status_code == 403
    assert (await client.post(f"/screenings/{sid}/rescreen", headers=hm.headers)).status_code == 403
    fb = {"agrees": True, "comment": "looks right"}
    assert (await client.post(f"/screenings/{sid}/feedback", json=fb, headers=rec.headers)).status_code == 403
    assert (await client.post(f"/screenings/{sid}/feedback", json=fb, headers=hm.headers)).status_code == 201


async def test_cannot_assign_user_from_other_org_or_non_manager(client: httpx.AsyncClient,
                                                                make_user: Callable[..., Awaitable[Actor]]) -> None:
    rec = await make_user(Role.RECRUITER)
    other_hm = await make_user(Role.HIRING_MANAGER)
    same_org_rec = await make_user(Role.RECRUITER, org_id=rec.org_id)
    job_id = await _job(client, rec)
    for uid in (other_hm.user_id, same_org_rec.user_id):
        r = await client.post(f"/jobs/{job_id}/assignments", json={"user_id": str(uid)}, headers=rec.headers)
        assert r.status_code == 404
