from .conftest import advance


def body(**kw):
    return {"team": "vision", "gpus": 2, "estimated_minutes": 30, **kw}


def test_submit_and_get(client):
    r = client.post("/jobs", json=body())
    assert r.status_code == 201
    job = r.json()
    assert job["status"] == "queued" and job["created"] is True
    assert client.get(f"/jobs/{job['id']}").json()["team"] == "vision"


def test_same_client_key_does_not_create_two_jobs(client):
    first = client.post("/jobs", json=body(client_key="k1"))
    second = client.post("/jobs", json=body(client_key="k1"))
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"] and second.json()["created"] is False
    assert len(client.get("/queue").json()) == 1


def test_same_key_with_different_body_is_a_conflict(client):
    client.post("/jobs", json=body(client_key="k1"))
    assert client.post("/jobs", json=body(client_key="k1", gpus=8)).status_code == 409


def test_same_key_for_different_teams_is_fine(client):
    client.post("/jobs", json=body(client_key="k1"))
    assert client.post("/jobs", json=body(client_key="k1", team="nlp")).status_code == 201


def test_validation(client):
    assert client.post("/jobs", json=body(gpus=3)).status_code == 422
    assert client.post("/jobs", json=body(estimated_minutes=0)).status_code == 422
    assert client.post("/jobs", json=body(priority="urgent")).status_code == 422
    assert client.get("/jobs/999").status_code == 404


def test_full_flow_through_http(client):
    job = client.post("/jobs", json=body(sim_duration_minutes=20)).json()
    assert client.get("/nodes").json()[0]["state"] == "launching"
    assert [j["id"] for j in client.get("/queue").json()] == [job["id"]]
    advance(client, 10)
    assert client.get(f"/jobs/{job['id']}").json()["status"] == "running"
    assert client.get("/nodes").json()[0]["teams"] == ["vision"]
    assert client.get("/queue").json() == []
    advance(client, 30)
    assert client.get(f"/jobs/{job['id']}").json()["status"] == "succeeded"
    report = client.get("/costs").json()
    assert report["teams"]["vision"]["gpu_hours"] > 0 and report["total_cost"] > 0


def test_advance_clock_validation(client):
    assert client.post("/clock/advance", json={"minutes": 0}).status_code == 422
    assert client.post("/clock/advance", json={"minutes": 90}).json()["now"] == "2025-03-03T01:30:00Z"


def test_cancel(client):
    job = client.post("/jobs", json=body()).json()
    assert client.post(f"/jobs/{job['id']}/cancel").json()["status"] == "cancelled"
    assert client.post(f"/jobs/{job['id']}/cancel").status_code == 409  # already final
    assert client.post("/jobs/999/cancel").status_code == 404


def test_cancel_a_running_job(client):
    job = client.post("/jobs", json=body()).json()
    advance(client, 10)
    assert client.post(f"/jobs/{job['id']}/cancel").json()["status"] == "cancelled"


def test_cost_report_accepts_a_window(client):
    client.post("/jobs", json=body(sim_duration_minutes=20))
    advance(client, 60)
    whole = client.get("/costs").json()["total_cost"]
    early = client.get("/costs", params={"start": "2025-03-03T00:00:00Z", "end": "2025-03-03T00:10:00Z"}).json()
    assert 0 < early["total_cost"] < whole
