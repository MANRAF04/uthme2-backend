from fastapi import FastAPI, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# Import our custom modules
import exams
import models
import security
from database import SessionLocal, engine
from tasks import sync_user_grades, app as celery_app
from celery.result import AsyncResult

# Create database tables if they don't exist yet
models.Base.metadata.create_all(bind=engine)
models.ensure_schema_upgrades(engine)

app = FastAPI()

ATHENS_TZ = ZoneInfo("Europe/Athens")
UTC_TZ = ZoneInfo("UTC")

def serialize_grade(g):
    return {
        "id": g.id,
        "title": g.subject_name,
        "code": g.course_code,
        "semester": g.semester,
        "ects": g.ects,
        "grade": g.grade,
        "passed": g.passed,
        "type": g.type,
        "updated_at": g.updated_at.isoformat() if g.updated_at else None,
    }

def has_free_meals(user, today) -> bool:
    if not user.dining_card_active:
        return False
    if user.dining_card_valid_from and today < user.dining_card_valid_from:
        return False
    if user.dining_card_valid_to and today > user.dining_card_valid_to:
        return False
    return True

def serialize_profile(user):
    dining_card = None
    if user.dining_card_active is not None:
        dining_card = {
            "active": user.dining_card_active,
            "valid_from": user.dining_card_valid_from.isoformat() if user.dining_card_valid_from else None,
            "valid_to": user.dining_card_valid_to.isoformat() if user.dining_card_valid_to else None,
        }
    return {
        "student_no": user.student_no,
        "academic_no": user.academic_no,
        "department_code": user.department_code,
        "program_code": user.program_code,
        "dining_card": dining_card,
        "free_meals": has_free_meals(user, datetime.now(ATHENS_TZ).date()),
    }

# Dependency to get the DB session
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# Define what Flutter sends us
class LoginRequest(BaseModel):
    username: str
    password: str
    force_refresh: Optional[bool] = False  # Flutter can set this to True for "Pull to Refresh"

class PreferenceRequest(BaseModel):
    username: str
    password: str
    restaurant_id: str

class MenuNotificationsRequest(BaseModel):
    username: str
    password: str
    enabled: bool

class ExamsRequest(BaseModel):
    username: str
    password: str

class DeviceRequest(BaseModel):
    username: str
    password: str
    fcm_token: str = Field(min_length=10, max_length=4096)
    platform: Optional[str] = Field(default=None, max_length=16)
    locale: Optional[str] = Field(default=None, max_length=16)

@app.get("/api/restaurants")
def get_restaurants(db: Session = Depends(get_db)):
    """Returns the list of all available restaurants."""
    restaurants = db.query(models.Restaurant).all()
    return {"status": "success", "data": [{"id": r.id, "title": r.title, "city": r.city} for r in restaurants]}

@app.get("/api/restaurants/{restaurant_id}/menu")
def get_restaurant_menu(
    restaurant_id: str, 
    start: Optional[str] = None, 
    end: Optional[str] = None, 
    db: Session = Depends(get_db)
):
    """Returns menu items for a specific week. Defaults to the current week."""
    
    today = datetime.now(ATHENS_TZ).date()
    
    # --- SMART PAGINATION LOGIC ---
    if not start or not end:
        # If no dates provided, snap to the current week (Monday to Sunday)
        # Python's weekday() is 0 for Monday, 6 for Sunday
        monday = today - timedelta(days=today.weekday())
        sunday = monday + timedelta(days=6)
    else:
        # If Flutter asks for a specific week, parse those dates safely
        try:
            monday = datetime.strptime(start, "%Y-%m-%d").date()
            sunday = datetime.strptime(end, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    # ------------------------------

    meal_types = (
        db.query(models.RestaurantMealType)
        .filter(models.RestaurantMealType.restaurant_id == restaurant_id)
        .order_by(
            models.RestaurantMealType.sort_order,
            models.RestaurantMealType.title,
        )
        .all()
    )

    meal_type_by_id = {m.meal_type_id: m for m in meal_types}

    menu_items = db.query(models.MenuItem)\
                   .filter(models.MenuItem.restaurant_id == restaurant_id)\
                   .filter(models.MenuItem.date >= monday)\
                   .filter(models.MenuItem.date <= sunday)\
                   .order_by(
                        models.MenuItem.date,
                        models.MenuItem.meal_type_sort_order,
                        models.MenuItem.item_sort_order,
                        models.MenuItem.course_sort_order,
                        models.MenuItem.meal_type,
                        models.MenuItem.food_name,
                    )\
                   .all()
                   
    data = [{
        "id": m.id,
        "date": m.date.isoformat(),
        "meal_type_id": m.meal_type_id,
        "meal_type": m.meal_type,
        "meal_type_sort_order": m.meal_type_sort_order if m.meal_type_sort_order is not None else (
            meal_type_by_id[m.meal_type_id].sort_order if m.meal_type_id in meal_type_by_id else None
        ),
        "meal_hour_from": m.meal_hour_from if m.meal_hour_from else (
            meal_type_by_id[m.meal_type_id].hour_from if m.meal_type_id in meal_type_by_id else None
        ),
        "meal_hour_to": m.meal_hour_to if m.meal_hour_to else (
            meal_type_by_id[m.meal_type_id].hour_to if m.meal_type_id in meal_type_by_id else None
        ),
        "course_type": m.course_type,
        "course_sort_order": m.course_sort_order,
        "item_sort_order": m.item_sort_order,
        "food_name": m.food_name
    } for m in menu_items]

    meal_type_data = [
        {
            "id": m.id,
            "meal_type_id": m.meal_type_id,
            "title": m.title,
            "sort_order": m.sort_order,
            "hour_from": m.hour_from,
            "hour_to": m.hour_to,
            "is_active": m.is_active,
        }
        for m in meal_types
    ]
    
    return {
        "status": "success", 
        # Send back the exact range so Flutter knows what week it is currently looking at!
        "range": {"start": monday.isoformat(), "end": sunday.isoformat()}, 
        "meal_types": meal_type_data,
        "data": data
    }

@app.post("/api/user/preference")
def set_user_preference(req: PreferenceRequest, db: Session = Depends(get_db)):
    """Allows the Flutter app to save the user's preferred restaurant."""
    user = db.query(models.User).filter(models.User.username == req.username).first()

    if not user or not security.verify_password(req.password, user.encrypted_password):
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Upgrade legacy/unsalted hashes now that we know the password is correct.
    if security.needs_rehash(user.encrypted_password):
        user.encrypted_password = security.hash_password(req.password)

    user.preferred_restaurant_id = req.restaurant_id
    db.commit()
    
    return {"status": "success", "message": "Preference saved"}

def authenticate(db: Session, username: str, password: str) -> models.User:
    """Same body-credential check the other write endpoints use."""
    user = db.query(models.User).filter(models.User.username == username).first()

    if not user or not security.verify_password(password, user.encrypted_password):
        raise HTTPException(status_code=401, detail="Unauthorized")

    if security.needs_rehash(user.encrypted_password):
        user.encrypted_password = security.hash_password(password)

    return user

@app.post("/api/devices/register")
def register_device(req: DeviceRequest, db: Session = Depends(get_db)):
    """Stores a Firebase Installation ID so this student can be told when a course is graded."""
    user = authenticate(db, req.username, req.password)

    device = (
        db.query(models.Device)
        .filter(models.Device.fcm_token == req.fcm_token)
        .first()
    )

    if device:
        # The token follows the handset, not the account. Reassigning it stops a
        # phone that switched accounts from receiving the previous student's push.
        device.user_id = user.id
        device.platform = req.platform
        device.locale = req.locale
        device.last_seen_at = datetime.now(UTC_TZ)
    else:
        db.add(
            models.Device(
                user_id=user.id,
                fcm_token=req.fcm_token,
                platform=req.platform,
                locale=req.locale,
            )
        )

    db.commit()
    return {
        "status": "success",
        "message": "Device registered",
        "menu_notifications_enabled": user.menu_notifications_enabled,
    }

@app.post("/api/user/menu-notifications")
def set_menu_notifications(req: MenuNotificationsRequest, db: Session = Depends(get_db)):
    """Turns the pre-meal push for the preferred restaurant on or off."""
    user = authenticate(db, req.username, req.password)
    user.menu_notifications_enabled = req.enabled
    db.commit()
    return {"status": "success", "menu_notifications_enabled": user.menu_notifications_enabled}

@app.post("/api/devices/unregister")
def unregister_device(req: DeviceRequest, db: Session = Depends(get_db)):
    """Drops an FCM token. Call this on logout, before clearing credentials."""
    user = authenticate(db, req.username, req.password)

    deleted = (
        db.query(models.Device)
        .filter(models.Device.fcm_token == req.fcm_token)
        .filter(models.Device.user_id == user.id)
        .delete(synchronize_session=False)
    )
    db.commit()

    return {"status": "success", "message": f"Removed {deleted} device(s)"}

@app.post("/api/get-grades")
def get_grades_endpoint(req: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.username == req.username).first()
    
    if not user:
        user = models.User(username=req.username)
        db.add(user)
        db.commit()
        db.refresh(user)

    # Check the incoming password against the salted hash on file.
    password_matches = security.verify_password(req.password, user.encrypted_password)

    # Upgrade legacy/unsalted hashes once we have confirmed the password.
    if password_matches and security.needs_rehash(user.encrypted_password):
        user.encrypted_password = security.hash_password(req.password)
        db.commit()

    # The hash is only stored after a successful scrape, so a match with no rows
    # means a student without grades yet, not a cache miss.
    if password_matches and not req.force_refresh:
        cached_grades = db.query(models.Grade).filter(models.Grade.user_id == user.id).all()
        data_list = [serialize_grade(g) for g in cached_grades]

        return {
            "status": "success",
            "source": "database",
            "data": data_list,
            "profile": serialize_profile(user),
        }
    else:
        # The plaintext password is encrypted before it touches the broker; the
        # worker decrypts it in memory and never persists it.
        task = sync_user_grades.delay(
            user.id, req.username, security.encrypt_secret(req.password)
        )
        return {
            "status": "processing",
            "source": "celery_queue",
            "task_id": task.id,
            "message": "Grades are being fetched from the university. Please poll the task status."
        }

@app.post("/api/exams")
def get_exams(req: ExamsRequest, db: Session = Depends(get_db)):
    """The upcoming exams of the courses this student has not passed yet."""
    user = authenticate(db, req.username, req.password)
    db.commit()

    timetable = db.get(models.ExamTimetable, user.department_code) if user.department_code else None
    if timetable is None:
        return {"status": "success", "timetable": None, "data": []}

    return {
        "status": "success",
        "timetable": {
            "title": timetable.title,
            "url": timetable.url,
            "checked_at": timetable.checked_at.astimezone(ATHENS_TZ).isoformat(),
            "read": timetable.read,
        },
        "data": exams.upcoming_exams(db, user) if timetable.read else [],
    }

@app.get("/api/task-status/{task_id}")
def get_task_status(task_id: str):
    task_result = AsyncResult(task_id, app=celery_app)
    
    if task_result.state == 'PENDING':
        return {"status": "processing", "message": "Waiting in queue..."}
    elif task_result.state == 'STARTED':
        return {"status": "processing", "message": "VPN connected, scraping in progress..."}
    elif task_result.state == 'SUCCESS':
        # --- THE FIX ---
        # Look inside the result. If our scraper explicitly returned an error, 
        # tell Flutter it failed so it stops polling!
        res = task_result.result
        if isinstance(res, dict) and res.get("status") == "error":
            return {"status": "failed", "message": res.get("message")}
            
        return {"status": "completed", "result": res}
        # ---------------
    elif task_result.state == 'FAILURE':
        return {"status": "failed", "message": str(task_result.info)}
    else:
        return {"status": task_result.state}
