# Product Requirements Document (PRD)

## Original Problem Statement
Build me a website for hospital management system.

## User Choices Captured
- Core modules: Patient registration + appointments + doctor management
- Roles: Admin + Doctor + Receptionist + Patient portal
- Design: Modern clinical with soft gradients and card-based UI
- Data setup: Empty initial data
- Launch priority: Fast patient check-in and appointment booking
- Latest naming update: Website name changed to "Hospital Management System"

## Architecture Decisions
- Frontend: React + React Router + Shadcn UI + Tailwind
- Backend: FastAPI with role-aware APIs
- Database: MongoDB via Motor
- API communication: Frontend uses `REACT_APP_BACKEND_URL`
- Auth approach: Demo credential login with bearer token session enforcement

## User Personas
1. Receptionist: Register patients quickly and book/check-in appointments.
2. Doctor: View schedules and manage patient appointment status.
3. Admin: Oversee doctors, patients, and system-wide dashboard metrics.
4. Patient: View own appointment history from portal.

## Core Requirements (Static)
- Role-based login and navigation
- Patient registration and searchable listing
- Doctor management with availability and shifts
- Appointment booking and status lifecycle
- Dashboard summary with today queue
- Patient portal lookup by identity
- Professional hospital-style responsive interface

## What’s Implemented
### 2026-03-14
- Built full HMS backend APIs: auth, dashboard summary, patients, doctors, appointments, portal.
- Implemented frontend modules: login, dashboard, patients, doctors, appointments, patient portal.
- Added fast check-in workflow support (quick-book from patient list + appointment status updates).
- Added role-based route access and backend authorization checks using bearer token session.
- Fixed doctor select rendering warning and validated major flows via API tests + UI screenshot tests.
- Updated website branding/name across UI and browser title to **Hospital Management System**.

## Prioritized Backlog
### P0 (Next Critical)
- Add persistent authentication store with expiry and logout-all support.
- Add edit/delete actions for patients, doctors, and appointments.
- Add pagination and server-side filtering for larger records.

### P1 (Important)
- Add appointment conflict detection (doctor slot collision prevention).
- Add printable appointment slips and patient summary cards.
- Add basic audit logs for status changes.

### P2 (Enhancement)
- Add analytics charts (daily footfall, no-show trends).
- Add SMS/Email reminders for upcoming appointments.
- Add multilingual interface support.

## Next Tasks List
1. Add full CRUD update/delete flows.
2. Add validations for overlapping appointment times.
3. Add receptionist optimized quick actions bar.
4. Add exports (CSV/PDF) for daily operations.
