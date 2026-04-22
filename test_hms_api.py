"""Core API regression tests for hospital management critical workflows."""

import os
import uuid
from datetime import datetime

import pytest
import requests
from dotenv import dotenv_values


def _get_base_url() -> str:
    base_url = os.environ.get("REACT_APP_BACKEND_URL")
    if not base_url:
        env_values = dotenv_values("/app/frontend/.env")
        base_url = env_values.get("REACT_APP_BACKEND_URL")
    if not base_url:
        raise RuntimeError("REACT_APP_BACKEND_URL is required")
    return base_url.rstrip("/")


BASE_URL = _get_base_url()


@pytest.fixture(scope="session")
def api_client():
    """Shared HTTP client for API tests."""
    session = requests.Session()
    session.headers.update({"Content-Type": "application/json"})
    return session


@pytest.fixture(scope="session")
def created_entities(api_client):
    """Create seed patient, doctor and appointment for dependent tests."""
    run_id = f"TEST_{uuid.uuid4().hex[:8]}"

    patient_payload = {
        "full_name": f"{run_id}_Patient",
        "age": 31,
        "gender": "Male",
        "phone": f"90000{uuid.uuid4().hex[:5]}",
        "email": f"{run_id.lower()}@example.com",
        "blood_group": "O+",
        "address": "Test Street",
        "emergency_contact": "9988776655",
    }
    patient_res = api_client.post(f"{BASE_URL}/api/patients", json=patient_payload, timeout=20)
    assert patient_res.status_code == 200
    patient = patient_res.json()

    doctor_payload = {
        "full_name": f"{run_id}_Doctor",
        "specialty": "General Medicine",
        "phone": f"81111{uuid.uuid4().hex[:5]}",
        "email": f"{run_id.lower()}_doc@example.com",
        "available_days": ["Mon", "Tue"],
        "shift_start": "09:00",
        "shift_end": "17:00",
    }
    doctor_res = api_client.post(f"{BASE_URL}/api/doctors", json=doctor_payload, timeout=20)
    assert doctor_res.status_code == 200
    doctor = doctor_res.json()

    today = datetime.utcnow().date().isoformat()
    appointment_payload = {
        "patient_id": patient["id"],
        "doctor_id": doctor["id"],
        "appointment_date": today,
        "appointment_time": "10:30",
        "reason": "TEST follow-up",
        "priority": "normal",
    }
    appointment_res = api_client.post(
        f"{BASE_URL}/api/appointments", json=appointment_payload, timeout=20
    )
    assert appointment_res.status_code == 200
    appointment = appointment_res.json()

    return {
        "run_id": run_id,
        "patient": patient,
        "doctor": doctor,
        "appointment": appointment,
        "today": today,
    }


# Auth and demo credentials coverage
def test_demo_credentials_schema_and_roles(api_client):
    response = api_client.get(f"{BASE_URL}/api/auth/demo-credentials", timeout=20)
    assert response.status_code == 200
    data = response.json()
    roles = {item["role"] for item in data}
    assert roles == {"admin", "doctor", "receptionist", "patient"}
    assert all(item.get("email") and item.get("password") for item in data)


@pytest.mark.parametrize(
    "email,password,role",
    [
        ("admin@carebridge.com", "admin123", "admin"),
        ("doctor@carebridge.com", "doctor123", "doctor"),
        ("reception@carebridge.com", "reception123", "receptionist"),
        ("patient@carebridge.com", "patient123", "patient"),
    ],
)
def test_login_for_each_demo_role(api_client, email, password, role):
    response = api_client.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": email, "password": password},
        timeout=20,
    )
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload.get("token"), str) and len(payload["token"]) > 10
    assert payload["user"]["email"] == email
    assert payload["user"]["role"] == role


# Patient and doctor management coverage
def test_patient_create_get_search_and_no_object_id(api_client, created_entities):
    patient = created_entities["patient"]

    get_res = api_client.get(f"{BASE_URL}/api/patients/{patient['id']}", timeout=20)
    assert get_res.status_code == 200
    fetched = get_res.json()
    assert fetched["full_name"] == patient["full_name"]
    assert fetched["phone"] == patient["phone"]
    assert "_id" not in fetched

    search_res = api_client.get(
        f"{BASE_URL}/api/patients", params={"query": created_entities["run_id"]}, timeout=20
    )
    assert search_res.status_code == 200
    records = search_res.json()
    assert any(item["id"] == patient["id"] for item in records)
    assert all("_id" not in item for item in records)


def test_doctor_create_list_and_no_object_id(api_client, created_entities):
    doctor = created_entities["doctor"]

    get_res = api_client.get(f"{BASE_URL}/api/doctors/{doctor['id']}", timeout=20)
    assert get_res.status_code == 200
    fetched = get_res.json()
    assert fetched["email"] == doctor["email"]
    assert fetched["specialty"] == doctor["specialty"]
    assert "_id" not in fetched

    list_res = api_client.get(f"{BASE_URL}/api/doctors", timeout=20)
    assert list_res.status_code == 200
    records = list_res.json()
    assert any(item["id"] == doctor["id"] for item in records)
    assert all("_id" not in item for item in records)


# Appointment lifecycle and dashboard coverage
def test_appointment_create_list_and_status_updates(api_client, created_entities):
    appointment = created_entities["appointment"]

    list_res = api_client.get(
        f"{BASE_URL}/api/appointments",
        params={"appointment_date": created_entities["today"]},
        timeout=20,
    )
    assert list_res.status_code == 200
    rows = list_res.json()
    row = next((item for item in rows if item["id"] == appointment["id"]), None)
    assert row is not None
    assert row["patient_name"] == created_entities["patient"]["full_name"]
    assert row["doctor_name"] == created_entities["doctor"]["full_name"]
    assert "_id" not in row

    for status in ["checked-in", "completed", "cancelled"]:
        status_res = api_client.patch(
            f"{BASE_URL}/api/appointments/{appointment['id']}/status",
            json={"status": status},
            timeout=20,
        )
        assert status_res.status_code == 200
        updated = status_res.json()
        assert updated["status"] == status
        assert updated["id"] == appointment["id"]
        assert "_id" not in updated


def test_dashboard_summary_reflects_created_data(api_client, created_entities):
    response = api_client.get(f"{BASE_URL}/api/dashboard/summary", timeout=20)
    assert response.status_code == 200
    data = response.json()
    assert data["patient_count"] >= 1
    assert data["doctor_count"] >= 1
    assert data["appointment_count"] >= 1
    assert isinstance(data["today_queue"], list)
    assert all("_id" not in item for item in data["today_queue"])


# Portal search coverage
def test_portal_search_by_email_and_phone(api_client, created_entities):
    patient = created_entities["patient"]
    appointment = created_entities["appointment"]

    by_email = api_client.get(
        f"{BASE_URL}/api/portal/appointments", params={"email": patient["email"]}, timeout=20
    )
    assert by_email.status_code == 200
    email_records = by_email.json()
    assert any(item["id"] == appointment["id"] for item in email_records)
    assert all("_id" not in item for item in email_records)

    by_phone = api_client.get(
        f"{BASE_URL}/api/portal/appointments", params={"phone": patient["phone"]}, timeout=20
    )
    assert by_phone.status_code == 200
    phone_records = by_phone.json()
    assert any(item["id"] == appointment["id"] for item in phone_records)


def test_portal_search_requires_email_or_phone(api_client):
    response = api_client.get(f"{BASE_URL}/api/portal/appointments", timeout=20)
    assert response.status_code == 400
    assert "Provide patient email or phone" in response.json().get("detail", "")
