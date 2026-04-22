import asyncio
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

import bcrypt
import jwt
try:
    import resend
    RESEND_AVAILABLE = True
except ImportError:
    RESEND_AVAILABLE = False
    class resend:
        api_key = None
        class Emails:
            @staticmethod
            def send(params):
                pass
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, EmailStr, Field, field_validator
from pymongo import ReturnDocument
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

if RESEND_AVAILABLE:
    resend.api_key = os.environ.get("RESEND_API_KEY", "")
SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "onboarding@resend.dev")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")

app = FastAPI(title="Hospital Management API")
api_router = APIRouter(prefix="/api")

RoleType = Literal["admin", "doctor", "receptionist", "patient"]
AppointmentStatus = Literal["scheduled", "checked-in", "completed", "cancelled"]

PHONE_REGEX = re.compile(r"^\d{10}$")
EMAIL_COM_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.com$", re.IGNORECASE)

JWT_ALGORITHM = "HS256"
JWT_SECRET = os.environ["JWT_SECRET"]

# ==================== UTILITY FUNCTIONS ====================

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_day(value: str) -> str:
    return value.strip()[:3].lower()


def parse_time_to_minutes(value: str) -> Optional[int]:
    if not value:
        return None
    raw = value.strip().upper()

    # 24-hour format HH:MM
    if "AM" not in raw and "PM" not in raw:
        try:
            hour, minute = raw.split(":")
            return int(hour) * 60 + int(minute)
        except Exception:
            return None

    # 12-hour format HH:MM AM/PM
    try:
        time_part, meridiem = raw.split()
        hour, minute = time_part.split(":")
        hour = int(hour)
        minute = int(minute)

        if meridiem == "PM" and hour != 12:
            hour += 12
        if meridiem == "AM" and hour == 12:
            hour = 0

        return hour * 60 + minute
    except Exception:
        return None


def doctor_available_for_slot(
    doctor: dict, appointment_date: str, appointment_time: str
) -> Tuple[bool, str]:
    try:
        booking_date = datetime.strptime(appointment_date, "%Y-%m-%d")
    except ValueError:
        return False, "Invalid appointment date format. Use YYYY-MM-DD"

    day_key = booking_date.strftime("%a").lower()[:3]
    working_days = [normalize_day(day) for day in doctor.get("available_days", [])]

    if day_key not in working_days:
        return False, f"Doctor is not available on {booking_date.strftime('%A')}"

    slot_minutes = parse_time_to_minutes(appointment_time)
    start_minutes = parse_time_to_minutes(doctor.get("shift_start", ""))
    end_minutes = parse_time_to_minutes(doctor.get("shift_end", ""))

    if slot_minutes is None:
        return False, "Invalid appointment time format"

    if start_minutes is not None and end_minutes is not None:
        if not (start_minutes <= slot_minutes <= end_minutes):
            return False, "Doctor is off shift at selected time"

    return True, ""

# ==================== USER ACTIVITY TRACKING ====================

async def log_user_activity(user_id: str, email: str, role: str, action: str, ip_address: str = None):
    """Log user login/logout activity"""
    activity_log = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "email": email,
        "role": role,
        "action": action,  # "login" or "logout"
        "timestamp": utc_now_iso(),
        "ip_address": ip_address,
    }
    await db.user_activity.insert_one(activity_log)


async def log_failed_login(email: str, ip_address: str = None):
    """Log failed login attempts"""
    failed_attempt = {
        "id": str(uuid.uuid4()),
        "email": email,
        "timestamp": utc_now_iso(),
        "ip_address": ip_address,
    }
    await db.failed_logins.insert_one(failed_attempt)

async def get_next_sequence(sequence_key: str, collection_name: str) -> int:
    existing_counter = await db.counters.find_one({"_id": sequence_key}, {"_id": 0})
    if existing_counter is None:
        existing_count = await db[collection_name].count_documents({})
        await db.counters.insert_one({"_id": sequence_key, "value": existing_count})

    updated_counter = await db.counters.find_one_and_update(
        {"_id": sequence_key},
        {"$inc": {"value": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(updated_counter["value"])


def format_serial_id(prefix: str, number: int) -> str:
    return f"{prefix}-{number:04d}"


def enrich_appointments(appointments: List[dict], patients: List[dict], doctors: List[dict]) -> List[dict]:
    patient_map = {item["id"]: item.get("full_name", "Unknown Patient") for item in patients}
    doctor_map = {item["id"]: item.get("full_name", "Unknown Doctor") for item in doctors}
    for item in appointments:
        item["patient_name"] = patient_map.get(item["patient_id"], "Unknown Patient")
        item["doctor_name"] = doctor_map.get(item["doctor_id"], "Unknown Doctor")
    return appointments


# ==================== PASSWORD & JWT UTILITIES ====================

def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def create_access_token(user_id: str, email: str, role: str) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=15),
        "type": "access",
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def create_refresh_token(user_id: str) -> str:
    payload = {
        "sub": user_id,
        "exp": datetime.now(timezone.utc) + timedelta(days=7),
        "type": "refresh",
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


# ==================== AUTH HELPER ====================

async def get_current_user_from_token(request: Request) -> dict:
    """Extract and verify JWT token, return user from DB"""
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "access":
            raise HTTPException(status_code=401, detail="Invalid token type")
        
        user_id = payload["sub"]
        role = payload.get("role", "")
        
        # Staff users (admin, receptionist) - check in-memory staff list
        if role in ["admin", "receptionist"]:
            staff_user = get_staff_user_by_id(user_id)
            if staff_user:
                return staff_user
        
        # Patient users - check patients collection
        if role == "patient":
            patient = await db.patients.find_one({"id": user_id}, {"_id": 0})
            if patient:
                return {
                    "id": patient["id"],
                    "email": patient["email"],
                    "name": patient["full_name"],
                    "role": "patient",
                    "patient_id": patient.get("patient_id", ""),
                }
        
        # Doctor users - check doctors collection
        if role == "doctor":
            doctor = await db.doctors.find_one({"id": user_id}, {"_id": 0})
            if doctor:
                return {
                    "id": doctor["id"],
                    "email": doctor["email"],
                    "name": doctor["full_name"],
                    "role": "doctor",
                    "doctor_id": doctor.get("doctor_id", ""),
                }
        
        raise HTTPException(status_code=401, detail="User not found")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


# ==================== STAFF USERS (ADMIN & RECEPTIONIST) ====================

STAFF_USERS = []  # Will be populated on startup

def get_staff_user_by_id(user_id: str) -> Optional[dict]:
    return next((u for u in STAFF_USERS if u["id"] == user_id), None)

def get_staff_user_by_email(email: str) -> Optional[dict]:
    return next((u for u in STAFF_USERS if u["email"].lower() == email.lower()), None)


# ==================== PYDANTIC MODELS ====================

class UserProfile(BaseModel):
    id: str
    name: str
    email: EmailStr
    role: RoleType


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

    @field_validator("email")
    @classmethod
    def validate_login_email(cls, value: EmailStr) -> str:
        email_str = str(value).strip().lower()
        if not EMAIL_COM_REGEX.fullmatch(email_str):
            raise ValueError("Email must contain @ and end with .com")
        return email_str


class LoginResponse(BaseModel):
    user: UserProfile


class PatientSignupRequest(BaseModel):
    full_name: str
    email: EmailStr
    password: str = Field(min_length=8)
    age: int = Field(ge=0, le=130)
    gender: str
    phone: str
    blood_group: Optional[str] = None
    address: Optional[str] = None
    emergency_contact: Optional[str] = None

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: EmailStr) -> str:
        email_str = str(value).strip().lower()
        if not EMAIL_COM_REGEX.fullmatch(email_str):
            raise ValueError("Email must contain @ and end with .com")
        return email_str

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Phone number must be exactly 10 digits")
        return cleaned


class DoctorSignupRequest(BaseModel):
    full_name: str
    email: EmailStr
    password: str = Field(min_length=8)
    specialty: str
    phone: str
    available_days: List[str]
    shift_start: str
    shift_end: str

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: EmailStr) -> str:
        email_str = str(value).strip().lower()
        if not EMAIL_COM_REGEX.fullmatch(email_str):
            raise ValueError("Email must contain @ and end with .com")
        return email_str

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Phone number must be exactly 10 digits")
        return cleaned


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8)


class PatientCreate(BaseModel):
    full_name: str
    age: int = Field(ge=0, le=130)
    gender: str
    phone: str
    email: Optional[EmailStr] = None
    blood_group: Optional[str] = None
    address: Optional[str] = None
    emergency_contact: Optional[str] = None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Phone number must be exactly 10 digits")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: Optional[EmailStr]) -> Optional[str]:
        if value is None:
            return value
        email_str = str(value).strip().lower()
        if not EMAIL_COM_REGEX.fullmatch(email_str):
            raise ValueError("Email must contain @ and end with .com")
        return email_str

    @field_validator("emergency_contact")
    @classmethod
    def validate_emergency_contact(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value.strip() == "":
            return None
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Emergency contact must be exactly 10 digits")
        return cleaned


class PatientUpdate(BaseModel):
    full_name: Optional[str] = None
    age: Optional[int] = Field(default=None, ge=0, le=130)
    gender: Optional[str] = None
    phone: Optional[str] = None
    blood_group: Optional[str] = None
    address: Optional[str] = None
    emergency_contact: Optional[str] = None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Phone number must be exactly 10 digits")
        return cleaned

    @field_validator("emergency_contact")
    @classmethod
    def validate_emergency_contact(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value.strip() == "":
            return None
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Emergency contact must be exactly 10 digits")
        return cleaned


class Patient(BaseModel):
    id: str
    patient_id: Optional[str] = None
    full_name: str
    age: int
    gender: str
    phone: str
    email: Optional[EmailStr] = None
    blood_group: Optional[str] = None
    address: Optional[str] = None
    emergency_contact: Optional[str] = None
    created_at: str
    has_login: bool = False


class DoctorCreate(BaseModel):
    full_name: str
    specialty: str
    phone: str
    email: EmailStr
    available_days: List[str]
    shift_start: str
    shift_end: str

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Phone number must be exactly 10 digits")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: EmailStr) -> str:
        email_str = str(value).strip().lower()
        if not EMAIL_COM_REGEX.fullmatch(email_str):
            raise ValueError("Email must contain @ and end with .com")
        return email_str


class Doctor(BaseModel):
    id: str
    doctor_id: Optional[str] = None
    full_name: str
    specialty: str
    phone: str
    email: EmailStr
    available_days: List[str]
    shift_start: str
    shift_end: str
    created_at: str
    has_login: bool = False


class DoctorUpdate(BaseModel):
    full_name: Optional[str] = None
    specialty: Optional[str] = None
    phone: Optional[str] = None
    available_days: Optional[List[str]] = None
    shift_start: Optional[str] = None
    shift_end: Optional[str] = None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not PHONE_REGEX.fullmatch(cleaned):
            raise ValueError("Phone number must be exactly 10 digits")
        return cleaned


class AppointmentCreate(BaseModel):
    patient_id: str
    doctor_id: str
    appointment_date: str
    appointment_time: str
    reason: str
    priority: Literal["normal", "urgent"] = "normal"


class Appointment(BaseModel):
    id: str
    patient_id: str
    doctor_id: str
    appointment_date: str
    appointment_time: str
    reason: str
    priority: Literal["normal", "urgent"]
    status: AppointmentStatus
    created_at: str
    patient_name: Optional[str] = ""
    doctor_name: Optional[str] = ""


class AppointmentStatusUpdate(BaseModel):
    status: AppointmentStatus


class AppointmentPostpone(BaseModel):
    appointment_date: str
    appointment_time: str


class QueueItem(BaseModel):
    id: str
    patient_name: str
    doctor_name: str
    appointment_time: str
    status: AppointmentStatus


class DashboardSummary(BaseModel):
    patient_count: int
    doctor_count: int
    appointment_count: int
    today_appointments: int
    today_queue: List[QueueItem]


class DeleteResponse(BaseModel):
    message: str
    deleted_related_appointments: int = 0


# ==================== AUTH DEPENDENCY ====================

def require_roles(user: dict, allowed_roles: set[str]) -> None:
    if user["role"] not in allowed_roles:
        raise HTTPException(status_code=403, detail="You are not allowed to access this endpoint")


async def get_current_user(request: Request) -> dict:
    return await get_current_user_from_token(request)


# ==================== STARTUP: SEED STAFF & INDEXES ====================

@app.on_event("startup")
async def startup_event():
    global STAFF_USERS
    
    # Seed admin
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@hms.com").lower().strip()
    admin_password = os.environ.get("ADMIN_PASSWORD", "admin123")
    admin_id = str(uuid.uuid4())
    STAFF_USERS.append({
        "id": admin_id,
        "name": "System Admin",
        "email": admin_email,
        "password_hash": hash_password(admin_password),
        "role": "admin",
    })
    
    # Seed receptionist
    reception_email = os.environ.get("RECEPTIONIST_EMAIL", "reception@hms.com").lower().strip()
    reception_password = os.environ.get("RECEPTIONIST_PASSWORD", "reception123")
    reception_id = str(uuid.uuid4())
    STAFF_USERS.append({
        "id": reception_id,
        "name": "Reception Desk",
        "email": reception_email,
        "password_hash": hash_password(reception_password),
        "role": "receptionist",
    })
    
    # Create indexes
    await db.patients.create_index("email")
    await db.doctors.create_index("email")
    await db.password_reset_tokens.create_index("expires_at", expireAfterSeconds=0)
    
    # Write test credentials
    creds_path = Path("/app/memory/test_credentials.md")
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    creds_path.write_text(f"""# Test Credentials

## Staff Users
- **Admin**: {admin_email} / {admin_password}
- **Receptionist**: {reception_email} / {reception_password}

## Auth Endpoints
- POST /api/auth/login
- POST /api/auth/register/patient
- POST /api/auth/register/doctor
- POST /api/auth/forgot-password
- POST /api/auth/reset-password
- GET /api/auth/me
- POST /api/auth/logout

## Patient Self-Service
- GET /api/patients/me
- PATCH /api/patients/me
- POST /api/patients/me/appointments
""")
    
    logging.info("✅ Staff users seeded and indexes created")


# ==================== AUTH ENDPOINTS ====================

@api_router.get("/")
async def root():
    return {"message": "Hospital Management API is running"}


@api_router.post("/auth/register/patient", response_model=LoginResponse)
async def register_patient(payload: PatientSignupRequest, response: Response):
    """Patient self-registration"""
    email = payload.email.lower().strip()
    
    # Check if email exists in patients or doctors
    existing_patient = await db.patients.find_one({"email": email}, {"_id": 0})
    existing_doctor = await db.doctors.find_one({"email": email}, {"_id": 0})
    staff_user = get_staff_user_by_email(email)
    
    if existing_patient or existing_doctor or staff_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Create patient with login credentials
    next_num = await get_next_sequence("patient_seq", "patients")
    patient_id = str(uuid.uuid4())
    
    patient_doc = {
        "id": patient_id,
        "patient_id": format_serial_id("PAT", next_num),
        "full_name": payload.full_name.strip(),
        "email": email,
        "password_hash": hash_password(payload.password),
        "age": payload.age,
        "gender": payload.gender.strip(),
        "phone": payload.phone.strip(),
        "blood_group": payload.blood_group.strip() if payload.blood_group else None,
        "address": payload.address.strip() if payload.address else None,
        "emergency_contact": payload.emergency_contact.strip() if payload.emergency_contact else None,
        "created_at": utc_now_iso(),
        "has_login": True,
    }
    
    await db.patients.insert_one(patient_doc)
    
    # Create tokens
    access_token = create_access_token(patient_id, email, "patient")
    refresh_token = create_refresh_token(patient_id)
    
    # Set cookies
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=900,
        path="/",
    )
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=604800,
        path="/",
    )
    
    return LoginResponse(
        user=UserProfile(
            id=patient_id,
            name=payload.full_name,
            email=email,
            role="patient",
        )
    )


@api_router.post("/auth/register/doctor", response_model=LoginResponse)
async def register_doctor(payload: DoctorSignupRequest, response: Response):
    """Doctor self-registration"""
    email = payload.email.lower().strip()
    
    # Check if email exists
    existing_patient = await db.patients.find_one({"email": email}, {"_id": 0})
    existing_doctor = await db.doctors.find_one({"email": email}, {"_id": 0})
    staff_user = get_staff_user_by_email(email)
    
    if existing_patient or existing_doctor or staff_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Create doctor with login credentials
    next_num = await get_next_sequence("doctor_seq", "doctors")
    doctor_id = str(uuid.uuid4())
    
    doctor_doc = {
        "id": doctor_id,
        "doctor_id": format_serial_id("DOC", next_num),
        "full_name": payload.full_name.strip(),
        "email": email,
        "password_hash": hash_password(payload.password),
        "specialty": payload.specialty.strip(),
        "phone": payload.phone.strip(),
        "available_days": [d.strip() for d in payload.available_days if d.strip()],
        "shift_start": payload.shift_start,
        "shift_end": payload.shift_end,
        "created_at": utc_now_iso(),
        "has_login": True,
    }
    
    await db.doctors.insert_one(doctor_doc)
    
    # Create tokens
    access_token = create_access_token(doctor_id, email, "doctor")
    refresh_token = create_refresh_token(doctor_id)
    
    # Set cookies
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=900,
        path="/",
    )
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=604800,
        path="/",
    )
    
    return LoginResponse(
        user=UserProfile(
            id=doctor_id,
            name=payload.full_name,
            email=email,
            role="doctor",
        )
    )


@api_router.post("/auth/login", response_model=LoginResponse)
async def login(payload: LoginRequest, response: Response, request: Request):
    """Login for all user types"""
    email = payload.email.lower().strip()
    ip_address = request.client.host if request.client else None
    
    # Check staff users
    staff_user = get_staff_user_by_email(email)
    if staff_user:
        if not verify_password(payload.password, staff_user["password_hash"]):
            await log_failed_login(email, ip_address)
            raise HTTPException(status_code=401, detail="Invalid credentials")
        
        access_token = create_access_token(staff_user["id"], email, staff_user["role"])
        refresh_token = create_refresh_token(staff_user["id"])
        
        response.set_cookie(
            key="access_token",
            value=access_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=900,
            path="/",
        )
        response.set_cookie(
            key="refresh_token",
            value=refresh_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=604800,
            path="/",
        )
        
        # Log successful login
        await log_user_activity(staff_user["id"], email, staff_user["role"], "login", ip_address)
        
        return LoginResponse(
            user=UserProfile(
                id=staff_user["id"],
                name=staff_user["name"],
                email=email,
                role=staff_user["role"],
            )
        )
    
    # Check patients
    patient = await db.patients.find_one({"email": email}, {"_id": 0})
    if patient and patient.get("password_hash"):
        if not verify_password(payload.password, patient["password_hash"]):
            await log_failed_login(email, ip_address)
            raise HTTPException(status_code=401, detail="Invalid credentials")
        
        access_token = create_access_token(patient["id"], email, "patient")
        refresh_token = create_refresh_token(patient["id"])
        
        response.set_cookie(
            key="access_token",
            value=access_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=900,
            path="/",
        )
        response.set_cookie(
            key="refresh_token",
            value=refresh_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=604800,
            path="/",
        )
        
        # Log successful login
        await log_user_activity(patient["id"], email, "patient", "login", ip_address)
        
        return LoginResponse(
            user=UserProfile(
                id=patient["id"],
                name=patient["full_name"],
                email=email,
                role="patient",
            )
        )
    
    # Check doctors
    doctor = await db.doctors.find_one({"email": email}, {"_id": 0})
    if doctor and doctor.get("password_hash"):
        if not verify_password(payload.password, doctor["password_hash"]):
            await log_failed_login(email, ip_address)
            raise HTTPException(status_code=401, detail="Invalid credentials")
        
        access_token = create_access_token(doctor["id"], email, "doctor")
        refresh_token = create_refresh_token(doctor["id"])
        
        response.set_cookie(
            key="access_token",
            value=access_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=900,
            path="/",
        )
        response.set_cookie(
            key="refresh_token",
            value=refresh_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=604800,
            path="/",
        )
        
        # Log successful login
        await log_user_activity(doctor["id"], email, "doctor", "login", ip_address)
        
        return LoginResponse(
            user=UserProfile(
                id=doctor["id"],
                name=doctor["full_name"],
                email=email,
                role="doctor",
            )
        )
    
    await log_failed_login(email, ip_address)
    raise HTTPException(status_code=401, detail="Invalid credentials")

@api_router.get("/auth/me", response_model=UserProfile)
async def get_me(current_user: dict = Depends(get_current_user)):
    """Get current user profile"""
    return UserProfile(
        id=current_user["id"],
        name=current_user["name"],
        email=current_user["email"],
        role=current_user["role"],
    )


@api_router.post("/auth/logout")
async def logout(response: Response, request: Request, current_user: dict = Depends(get_current_user)):
    """Logout user"""
    ip_address = request.client.host if request.client else None
    
    # Log logout activity
    await log_user_activity(
        current_user["id"],
        current_user["email"],
        current_user["role"],
        "logout",
        ip_address
    )
    
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("refresh_token", path="/")
    return {"message": "Logged out successfully"}


@api_router.post("/auth/forgot-password")
async def forgot_password(payload: ForgotPasswordRequest):
    """Send password reset email"""
    email = payload.email.lower().strip()
    
    # Check if user exists
    patient = await db.patients.find_one({"email": email}, {"_id": 0})
    doctor = await db.doctors.find_one({"email": email}, {"_id": 0})
    
    if not patient and not doctor:
        # Don't reveal if email exists
        return {"message": "If email exists, password reset link has been sent"}
    
    # Generate reset token
    reset_token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    
    await db.password_reset_tokens.insert_one({
        "token": reset_token,
        "email": email,
        "expires_at": expires_at,
        "used": False,
    })
    
    # Create reset link
    reset_link = f"{FRONTEND_URL}/reset-password?token={reset_token}"
    
    # Send email if API key is configured
    if RESEND_AVAILABLE and resend.api_key:
        try:
            html_content = f"""
            <html>
            <body style="font-family: Arial, sans-serif; padding: 20px;">
                <h2>Password Reset Request</h2>
                <p>You requested to reset your password for the Hospital Management System.</p>
                <p>Click the link below to reset your password:</p>
                <p><a href="{reset_link}" style="background: #4F46E5; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px;">Reset Password</a></p>
                <p>This link will expire in 1 hour.</p>
                <p>If you didn't request this, please ignore this email.</p>
            </body>
            </html>
            """
            
            params = {
                "from": SENDER_EMAIL,
                "to": [email],
                "subject": "Password Reset Request - Hospital Management System",
                "html": html_content,
            }
            
            await asyncio.to_thread(resend.Emails.send, params)
        except Exception as e:
            logging.error(f"Failed to send email: {e}")
    else:
        # Log reset link to console if no email service configured
        logging.info(f"Password reset link: {reset_link}")
    
    # DEMO MODE: Return token in response for local testing (remove in production)
    is_demo_mode = os.environ.get("DEMO_MODE", "true").lower() == "true"
    if is_demo_mode:
        return {
            "message": "If email exists, password reset link has been sent",
            "demo_token": reset_token,  # Only for demo purposes
            "demo_link": reset_link
        }
    
    return {"message": "If email exists, password reset link has been sent"}



@api_router.post("/auth/reset-password")
async def reset_password(payload: ResetPasswordRequest):
    """Reset password with token"""
    token_doc = await db.password_reset_tokens.find_one({"token": payload.token}, {"_id": 0})
    
    if not token_doc:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token")
    
    if token_doc["used"]:
        raise HTTPException(status_code=400, detail="Reset token already used")
    
    if token_doc["expires_at"] < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Reset token expired")
    
    email = token_doc["email"]
    new_hash = hash_password(payload.new_password)
    
    # Update password in patients or doctors collection
    patient_result = await db.patients.update_one(
        {"email": email},
        {"$set": {"password_hash": new_hash}}
    )
    
    if patient_result.matched_count == 0:
        doctor_result = await db.doctors.update_one(
            {"email": email},
            {"$set": {"password_hash": new_hash}}
        )
        
        if doctor_result.matched_count == 0:
            raise HTTPException(status_code=404, detail="User not found")
    
    # Mark token as used
    await db.password_reset_tokens.update_one(
        {"token": payload.token},
        {"$set": {"used": True}}
    )
    
    return {"message": "Password reset successful"}


# ==================== DASHBOARD ====================

@api_router.get("/dashboard/summary", response_model=DashboardSummary)
async def get_dashboard_summary(current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin", "doctor", "receptionist"})

    today_date = datetime.now(timezone.utc).date().isoformat()
    patient_count = await db.patients.count_documents({})
    doctor_count = await db.doctors.count_documents({})
    appointment_count = await db.appointments.count_documents({})
    today_appointments = await db.appointments.count_documents({"appointment_date": today_date})

    queue = await db.appointments.find({"appointment_date": today_date}, {"_id": 0}).sort("appointment_time", 1).to_list(100)
    patients = await db.patients.find({}, {"_id": 0, "id": 1, "full_name": 1}).to_list(1000)
    doctors = await db.doctors.find({}, {"_id": 0, "id": 1, "full_name": 1}).to_list(1000)
    queue = enrich_appointments(queue, patients, doctors)

    queue_items = [
        QueueItem(
            id=item["id"],
            patient_name=item["patient_name"],
            doctor_name=item["doctor_name"],
            appointment_time=item["appointment_time"],
            status=item["status"],
        )
        for item in queue
    ]

    return DashboardSummary(
        patient_count=patient_count,
        doctor_count=doctor_count,
        appointment_count=appointment_count,
        today_appointments=today_appointments,
        today_queue=queue_items,
    )


# ==================== PATIENTS ====================

@api_router.post("/patients", response_model=Patient)
async def create_patient(payload: PatientCreate, current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin", "receptionist"})

    next_num = await get_next_sequence("patient_seq", "patients")
    patient = Patient(
        id=str(uuid.uuid4()),
        patient_id=format_serial_id("PAT", next_num),
        full_name=payload.full_name.strip(),
        age=payload.age,
        gender=payload.gender.strip(),
        phone=payload.phone.strip(),
        email=str(payload.email).lower().strip() if payload.email else None,
        blood_group=payload.blood_group.strip() if payload.blood_group else None,
        address=payload.address.strip() if payload.address else None,
        emergency_contact=payload.emergency_contact.strip() if payload.emergency_contact else None,
        created_at=utc_now_iso(),
        has_login=False,
    )

    await db.patients.insert_one(patient.model_dump())
    return patient


@api_router.get("/patients", response_model=List[Patient])
async def get_patients(
    query: Optional[str] = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    require_roles(current_user, {"admin", "doctor", "receptionist"})

    mongo_query = {}
    if query:
        q = query.strip()
        mongo_query = {
            "$or": [
                {"full_name": {"$regex": q, "$options": "i"}},
                {"phone": {"$regex": q, "$options": "i"}},
                {"email": {"$regex": q, "$options": "i"}},
                {"patient_id": {"$regex": q, "$options": "i"}},
            ]
        }

    patients = await db.patients.find(mongo_query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    for p in patients:
        p["has_login"] = bool(p.get("password_hash"))
    return patients


@api_router.get("/patients/search-by-id/{patient_id_str}", response_model=Patient)
async def search_patient_by_patient_id(patient_id_str: str, current_user: dict = Depends(get_current_user)):
    """Search patient by patient_id (e.g., PAT-0001)"""
    require_roles(current_user, {"admin", "doctor", "receptionist"})
    
    patient = await db.patients.find_one({"patient_id": patient_id_str.upper()}, {"_id": 0})
    if patient is None:
        raise HTTPException(status_code=404, detail="Patient not found")
    
    patient["has_login"] = bool(patient.get("password_hash"))
    return patient


@api_router.get("/patients/me", response_model=Patient)
async def get_my_profile(current_user: dict = Depends(get_current_user)):
    """Patient gets their own profile"""
    require_roles(current_user, {"patient"})
    
    patient = await db.patients.find_one({"id": current_user["id"]}, {"_id": 0})
    if patient is None:
        raise HTTPException(status_code=404, detail="Patient not found")
    
    patient["has_login"] = bool(patient.get("password_hash"))
    return patient


@api_router.patch("/patients/me", response_model=Patient)
async def update_my_profile(payload: PatientUpdate, current_user: dict = Depends(get_current_user)):
    """Patient updates their own profile"""
    require_roles(current_user, {"patient"})
    
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided to update")
    
    await db.patients.update_one(
        {"id": current_user["id"]},
        {"$set": updates}
    )
    
    patient = await db.patients.find_one({"id": current_user["id"]}, {"_id": 0})
    patient["has_login"] = bool(patient.get("password_hash"))
    return patient


@api_router.get("/patients/{patient_id}", response_model=Patient)
async def get_patient(patient_id: str, current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin", "doctor", "receptionist"})
    patient = await db.patients.find_one({"id": patient_id}, {"_id": 0})
    if patient is None:
        raise HTTPException(status_code=404, detail="Patient not found")
    patient["has_login"] = bool(patient.get("password_hash"))
    return patient


@api_router.delete("/patients/{patient_id}", response_model=DeleteResponse)
async def delete_patient(patient_id: str, current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin"})

    patient = await db.patients.find_one({"id": patient_id}, {"_id": 0, "full_name": 1})
    if patient is None:
        raise HTTPException(status_code=404, detail="Patient not found")

    deleted_patient = await db.patients.delete_one({"id": patient_id})
    deleted_appts = await db.appointments.delete_many({"patient_id": patient_id})

    if deleted_patient.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Patient not found")

    return DeleteResponse(
        message=f"Patient '{patient['full_name']}' deleted",
        deleted_related_appointments=deleted_appts.deleted_count,
    )


# ==================== DOCTORS ====================

@api_router.post("/doctors", response_model=Doctor)
async def create_doctor(payload: DoctorCreate, current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin", "receptionist"})

    next_num = await get_next_sequence("doctor_seq", "doctors")
    doctor = Doctor(
        id=str(uuid.uuid4()),
        doctor_id=format_serial_id("DOC", next_num),
        full_name=payload.full_name.strip(),
        specialty=payload.specialty.strip(),
        phone=payload.phone.strip(),
        email=str(payload.email).lower().strip(),
        available_days=[d.strip() for d in payload.available_days if d.strip()],
        shift_start=payload.shift_start,
        shift_end=payload.shift_end,
        created_at=utc_now_iso(),
        has_login=False,
    )

    await db.doctors.insert_one(doctor.model_dump())
    return doctor


@api_router.get("/doctors", response_model=List[Doctor])
async def get_doctors(current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin", "doctor", "receptionist", "patient"})
    doctors = await db.doctors.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    for d in doctors:
        d["has_login"] = bool(d.get("password_hash"))
    return doctors


@api_router.get("/doctors/{doctor_id}", response_model=Doctor)
async def get_doctor(doctor_id: str, current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin", "doctor", "receptionist"})
    doctor = await db.doctors.find_one({"id": doctor_id}, {"_id": 0})
    if doctor is None:
        raise HTTPException(status_code=404, detail="Doctor not found")
    doctor["has_login"] = bool(doctor.get("password_hash"))
    return doctor


@api_router.patch("/doctors/{doctor_id}", response_model=Doctor)
async def update_doctor(
    doctor_id: str, 
    payload: DoctorUpdate, 
    current_user: dict = Depends(get_current_user)
):
    # Doctors can update their own profile, admins can update any doctor
    if current_user.get("role") == "doctor":
        # Find the doctor by email to get their ID
        doctor = await db.doctors.find_one({"email": current_user.get("email")}, {"_id": 0})
        if not doctor or doctor["id"] != doctor_id:
            raise HTTPException(status_code=403, detail="You can only update your own profile")
    else:
        require_roles(current_user, {"admin"})

    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Strip string fields
    if "full_name" in update_data:
        update_data["full_name"] = update_data["full_name"].strip()
    if "specialty" in update_data:
        update_data["specialty"] = update_data["specialty"].strip()
    if "phone" in update_data:
        update_data["phone"] = update_data["phone"].strip()
    if "available_days" in update_data:
        update_data["available_days"] = [d.strip() for d in update_data["available_days"] if d.strip()]

    result = await db.doctors.update_one({"id": doctor_id}, {"$set": update_data})
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Doctor not found")

    updated_doctor = await db.doctors.find_one({"id": doctor_id}, {"_id": 0})
    if updated_doctor is None:
        raise HTTPException(status_code=404, detail="Doctor not found")
    
    updated_doctor["has_login"] = bool(updated_doctor.get("password_hash"))
    return updated_doctor


@api_router.delete("/doctors/{doctor_id}", response_model=DeleteResponse)
async def delete_doctor(doctor_id: str, current_user: dict = Depends(get_current_user)):
    require_roles(current_user, {"admin"})

    doctor = await db.doctors.find_one({"id": doctor_id}, {"_id": 0, "full_name": 1})
    if doctor is None:
        raise HTTPException(status_code=404, detail="Doctor not found")

    deleted_doctor = await db.doctors.delete_one({"id": doctor_id})
    deleted_appts = await db.appointments.delete_many({"doctor_id": doctor_id})

    if deleted_doctor.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Doctor not found")

    return DeleteResponse(
        message=f"Doctor '{doctor['full_name']}' deleted",
        deleted_related_appointments=deleted_appts.deleted_count,
    )


# ==================== APPOINTMENTS ====================

@api_router.post("/appointments", response_model=Appointment)
async def create_appointment(
    payload: AppointmentCreate,
    current_user: dict = Depends(get_current_user),
):
    require_roles(current_user, {"admin", "doctor", "receptionist"})

    patient = await db.patients.find_one({"id": payload.patient_id}, {"_id": 0})
    if patient is None:
        raise HTTPException(status_code=404, detail="Patient not found")

    doctor = await db.doctors.find_one({"id": payload.doctor_id}, {"_id": 0})
    if doctor is None:
        raise HTTPException(status_code=404, detail="Doctor not found")

    is_available, reason = doctor_available_for_slot(doctor, payload.appointment_date, payload.appointment_time)
    if not is_available:
        raise HTTPException(status_code=400, detail=reason)

    appointment = Appointment(
        id=str(uuid.uuid4()),
        patient_id=payload.patient_id,
        doctor_id=payload.doctor_id,
        appointment_date=payload.appointment_date,
        appointment_time=payload.appointment_time,
        reason=payload.reason.strip(),
        priority=payload.priority,
        status="scheduled",
        created_at=utc_now_iso(),
        patient_name=patient.get("full_name", "Unknown Patient"),
        doctor_name=doctor.get("full_name", "Unknown Doctor"),
    )

    doc = appointment.model_dump()
    doc.pop("patient_name", None)
    doc.pop("doctor_name", None)

    await db.appointments.insert_one(doc)
    return appointment


@api_router.post("/patients/me/appointments", response_model=Appointment)
async def patient_book_appointment(
    payload: AppointmentCreate,
    current_user: dict = Depends(get_current_user),
):
    """Patient books their own appointment"""
    require_roles(current_user, {"patient"})
    
    # Override patient_id with current user's id
    payload.patient_id = current_user["id"]
    
    patient = await db.patients.find_one({"id": current_user["id"]}, {"_id": 0})
    if patient is None:
        raise HTTPException(status_code=404, detail="Patient not found")

    doctor = await db.doctors.find_one({"id": payload.doctor_id}, {"_id": 0})
    if doctor is None:
        raise HTTPException(status_code=404, detail="Doctor not found")

    is_available, reason = doctor_available_for_slot(doctor, payload.appointment_date, payload.appointment_time)
    if not is_available:
        raise HTTPException(status_code=400, detail=reason)

    appointment = Appointment(
        id=str(uuid.uuid4()),
        patient_id=current_user["id"],
        doctor_id=payload.doctor_id,
        appointment_date=payload.appointment_date,
        appointment_time=payload.appointment_time,
        reason=payload.reason.strip(),
        priority=payload.priority,
        status="scheduled",
        created_at=utc_now_iso(),
        patient_name=patient.get("full_name", "Unknown Patient"),
        doctor_name=doctor.get("full_name", "Unknown Doctor"),
    )

    doc = appointment.model_dump()
    doc.pop("patient_name", None)
    doc.pop("doctor_name", None)

    await db.appointments.insert_one(doc)
    return appointment


@api_router.get("/appointments", response_model=List[Appointment])
async def get_appointments(
    status: Optional[AppointmentStatus] = Query(default=None),
    appointment_date: Optional[str] = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    require_roles(current_user, {"admin", "doctor", "receptionist"})

    mongo_query = {}
    if status:
        mongo_query["status"] = status
    if appointment_date:
        mongo_query["appointment_date"] = appointment_date

    appointments = await db.appointments.find(mongo_query, {"_id": 0}).sort("appointment_date", -1).to_list(1000)
    patients = await db.patients.find({}, {"_id": 0, "id": 1, "full_name": 1}).to_list(1000)
    doctors = await db.doctors.find({}, {"_id": 0, "id": 1, "full_name": 1}).to_list(1000)

    return enrich_appointments(appointments, patients, doctors)


@api_router.patch("/appointments/{appointment_id}/status", response_model=Appointment)
async def update_appointment_status(
    appointment_id: str,
    payload: AppointmentStatusUpdate,
    current_user: dict = Depends(get_current_user),
):
    require_roles(current_user, {"admin", "doctor", "receptionist"})

    update_result = await db.appointments.update_one({"id": appointment_id}, {"$set": {"status": payload.status}})
    if update_result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Appointment not found")

    appointment = await db.appointments.find_one({"id": appointment_id}, {"_id": 0})
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")

    patient = await db.patients.find_one({"id": appointment["patient_id"]}, {"_id": 0, "full_name": 1})
    doctor = await db.doctors.find_one({"id": appointment["doctor_id"]}, {"_id": 0, "full_name": 1})
    appointment["patient_name"] = patient["full_name"] if patient else "Unknown Patient"
    appointment["doctor_name"] = doctor["full_name"] if doctor else "Unknown Doctor"
    return appointment


@api_router.patch("/appointments/{appointment_id}/postpone", response_model=Appointment)
async def postpone_appointment(
    appointment_id: str,
    payload: AppointmentPostpone,
    current_user: dict = Depends(get_current_user),
):
    require_roles(current_user, {"admin", "doctor", "receptionist"})

    # Get the appointment
    appointment = await db.appointments.find_one({"id": appointment_id}, {"_id": 0})
    if appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")

    # Validate the doctor is available for the new slot
    doctor = await db.doctors.find_one({"id": appointment["doctor_id"]}, {"_id": 0})
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor not found")

    is_available, error_message = doctor_available_for_slot(
        doctor, payload.appointment_date, payload.appointment_time
    )
    if not is_available:
        raise HTTPException(status_code=400, detail=error_message)

    # Check for conflicts
    existing = await db.appointments.find_one(
        {
            "doctor_id": appointment["doctor_id"],
            "appointment_date": payload.appointment_date,
            "appointment_time": payload.appointment_time,
            "id": {"$ne": appointment_id},
            "status": {"$nin": ["cancelled", "completed"]},
        },
        {"_id": 0},
    )
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"Doctor already has an appointment at {payload.appointment_time} on {payload.appointment_date}",
        )

    # Update the appointment
    update_result = await db.appointments.update_one(
        {"id": appointment_id},
        {"$set": {
            "appointment_date": payload.appointment_date,
            "appointment_time": payload.appointment_time,
        }}
    )
    
    if update_result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Appointment not found")

    # Fetch updated appointment with patient and doctor names
    updated_appointment = await db.appointments.find_one({"id": appointment_id}, {"_id": 0})
    if updated_appointment is None:
        raise HTTPException(status_code=404, detail="Appointment not found")

    patient = await db.patients.find_one({"id": updated_appointment["patient_id"]}, {"_id": 0, "full_name": 1})
    doctor = await db.doctors.find_one({"id": updated_appointment["doctor_id"]}, {"_id": 0, "full_name": 1})
    updated_appointment["patient_name"] = patient["full_name"] if patient else "Unknown Patient"
    updated_appointment["doctor_name"] = doctor["full_name"] if doctor else "Unknown Doctor"
    
    return updated_appointment


# ==================== PATIENT PORTAL ====================

@api_router.get("/portal/appointments", response_model=List[Appointment])
async def get_portal_appointments(
    patient_id_str: Optional[str] = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    """Get appointments by patient_id (PAT-0001 format)"""
    require_roles(current_user, {"admin", "doctor", "receptionist", "patient"})

    if current_user["role"] == "patient":
        # Patients can only view their own appointments
        patient = await db.patients.find_one({"id": current_user["id"]}, {"_id": 0})
        if not patient:
            return []
        patient_ids = [patient["id"]]
        patients = [patient]
    else:
        # Staff can search by patient_id
        if not patient_id_str:
            raise HTTPException(status_code=400, detail="Provide patient_id")
        
        patient = await db.patients.find_one({"patient_id": patient_id_str.upper()}, {"_id": 0})
        if not patient:
            return []
        patient_ids = [patient["id"]]
        patients = [patient]

    appointments = await db.appointments.find({"patient_id": {"$in": patient_ids}}, {"_id": 0}).sort("appointment_date", -1).to_list(1000)
    doctors = await db.doctors.find({}, {"_id": 0, "id": 1, "full_name": 1}).to_list(1000)

    return enrich_appointments(appointments, patients, doctors)

# ==================== USER MANAGEMENT (ADMIN ONLY) ====================

class UserActivityLog(BaseModel):
    id: str
    user_id: str
    email: str
    role: str
    action: str
    timestamp: str
    ip_address: Optional[str] = None


class FailedLoginAttempt(BaseModel):
    id: str
    email: str
    timestamp: str
    ip_address: Optional[str] = None


class UserStats(BaseModel):
    total_users: int
    total_patients: int
    total_doctors: int
    total_staff: int
    patients_with_login: int
    doctors_with_login: int


class ActiveSession(BaseModel):
    user_id: str
    name: str
    email: str
    role: str
    last_login: str
    ip_address: Optional[str] = None


@api_router.get("/admin/user-activity", response_model=List[UserActivityLog])
async def get_user_activity(
    limit: int = Query(default=50, le=200),
    current_user: dict = Depends(get_current_user)
):
    """Get recent user activity logs"""
    require_roles(current_user, {"admin"})
    
    activities = await db.user_activity.find({}, {"_id": 0}).sort("timestamp", -1).limit(limit).to_list(limit)
    return activities


@api_router.get("/admin/failed-logins", response_model=List[FailedLoginAttempt])
async def get_failed_logins(
    limit: int = Query(default=50, le=200),
    current_user: dict = Depends(get_current_user)
):
    """Get recent failed login attempts"""
    require_roles(current_user, {"admin"})
    
    failed = await db.failed_logins.find({}, {"_id": 0}).sort("timestamp", -1).limit(limit).to_list(limit)
    return failed


@api_router.get("/admin/user-stats", response_model=UserStats)
async def get_user_stats(current_user: dict = Depends(get_current_user)):
    """Get user statistics"""
    require_roles(current_user, {"admin"})
    
    total_patients = await db.patients.count_documents({})
    total_doctors = await db.doctors.count_documents({})
    patients_with_login = await db.patients.count_documents({"password_hash": {"$exists": True, "$ne": None}})
    doctors_with_login = await db.doctors.count_documents({"password_hash": {"$exists": True, "$ne": None}})
    
    return UserStats(
        total_users=total_patients + total_doctors + len(STAFF_USERS),
        total_patients=total_patients,
        total_doctors=total_doctors,
        total_staff=len(STAFF_USERS),
        patients_with_login=patients_with_login,
        doctors_with_login=doctors_with_login,
    )


@api_router.get("/admin/active-sessions", response_model=List[ActiveSession])
async def get_active_sessions(current_user: dict = Depends(get_current_user)):
    """Get currently active sessions (users who logged in within last 24 hours)"""
    require_roles(current_user, {"admin"})
    
    # Get logins from last 24 hours
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=24)
    cutoff_iso = cutoff_time.isoformat()
    
    # Get all login activities from last 24 hours
    recent_logins = await db.user_activity.find(
        {"action": "login", "timestamp": {"$gte": cutoff_iso}},
        {"_id": 0}
    ).sort("timestamp", -1).to_list(1000)
    
    # Get all logout activities from last 24 hours
    recent_logouts = await db.user_activity.find(
        {"action": "logout", "timestamp": {"$gte": cutoff_iso}},
        {"_id": 0}
    ).to_list(1000)
    
    # Create a map of user_id to logout timestamp
    logout_map = {}
    for logout in recent_logouts:
        user_id = logout["user_id"]
        logout_time = logout["timestamp"]
        if user_id not in logout_map or logout_time > logout_map[user_id]:
            logout_map[user_id] = logout_time
    
    # Filter to only users who logged in after their last logout (or never logged out)
    active_sessions = []
    seen_users = set()
    
    for login in recent_logins:
        user_id = login["user_id"]
        if user_id in seen_users:
            continue
        seen_users.add(user_id)
        
        login_time = login["timestamp"]
        logout_time = logout_map.get(user_id)
        
        # If no logout or login is after logout, user is active
        if not logout_time or login_time > logout_time:
            # Get user name
            name = login.get("email", "Unknown")
            if login["role"] == "patient":
                patient = await db.patients.find_one({"id": user_id}, {"_id": 0, "full_name": 1})
                if patient:
                    name = patient["full_name"]
            elif login["role"] == "doctor":
                doctor = await db.doctors.find_one({"id": user_id}, {"_id": 0, "full_name": 1})
                if doctor:
                    name = doctor["full_name"]
            elif login["role"] in ["admin", "receptionist"]:
                staff = get_staff_user_by_id(user_id)
                if staff:
                    name = staff["name"]
            
            active_sessions.append(ActiveSession(
                user_id=user_id,
                name=name,
                email=login["email"],
                role=login["role"],
                last_login=login["timestamp"],
                ip_address=login.get("ip_address"),
            ))
    
    return active_sessions


@api_router.post("/admin/reset-user-password/{user_id}")
async def admin_reset_user_password(
    user_id: str,
    new_password: str = Query(min_length=8),
    current_user: dict = Depends(get_current_user)
):
    """Admin resets a user's password"""
    require_roles(current_user, {"admin"})
    
    new_hash = hash_password(new_password)
    
    # Try updating in patients
    patient_result = await db.patients.update_one(
        {"id": user_id},
        {"$set": {"password_hash": new_hash}}
    )
    
    if patient_result.matched_count > 0:
        return {"message": "Patient password reset successfully"}
    
    # Try updating in doctors
    doctor_result = await db.doctors.update_one(
        {"id": user_id},
        {"$set": {"password_hash": new_hash}}
    )
    
    if doctor_result.matched_count > 0:
        return {"message": "Doctor password reset successfully"}
    
    raise HTTPException(status_code=404, detail="User not found")

# ==================== APP SETUP ====================

app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=[FRONTEND_URL, "*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()