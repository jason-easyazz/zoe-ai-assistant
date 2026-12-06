from typing import Any
from pydantic import BaseModel, Field, field_validator
from typing import Optional, List
from datetime import datetime

from money import normalize_dollars


class EventAttendee(BaseModel):
    """One attendee (or the organizer, ``is_organizer``) - RFC 5545 ATTENDEE / ORGANIZER, lower-cased vocabulary
    (calendar_service.ATTENDEE_ROLES / PARTSTATS / ATTENDEE_KINDS). ``name`` is the desktop calendar's legacy key
    for ``display_name``. ``person_id`` links a contact in the people graph; its provenance is set server-side."""
    display_name: Optional[str] = Field(None, max_length=300)
    name: Optional[str] = Field(None, max_length=300)
    email: Optional[str] = Field(None, max_length=320)
    person_id: Optional[str] = None
    role: Optional[str] = None
    partstat: Optional[str] = None
    kind: Optional[str] = None
    is_organizer: bool = False
    rsvp: bool = False


class _EventModelFields(BaseModel):
    """The alembic-0052 fields shared by create and update. All optional: a payload without them (every client
    written before 0052) behaves exactly as before."""
    description: Optional[str] = Field(None, max_length=20000)
    timezone: Optional[str] = None
    end_timezone: Optional[str] = None
    status: Optional[str] = None
    transparency: Optional[str] = None
    url: Optional[str] = Field(None, max_length=2048)
    conference_url: Optional[str] = Field(None, max_length=2048)
    attendees: Optional[List[EventAttendee]] = Field(None, max_length=200)


class EventCreate(_EventModelFields):
    title: str
    start_date: str
    start_time: Optional[str] = None
    end_date: Optional[str] = None
    end_time: Optional[str] = None
    duration: Optional[int] = None
    category: str = "general"
    location: Optional[str] = None
    all_day: bool = False
    recurring: Optional[str] = None
    metadata: Optional[dict] = None
    visibility: str = "family"


class EventUpdate(_EventModelFields):
    title: Optional[str] = None
    start_date: Optional[str] = None
    start_time: Optional[str] = None
    end_date: Optional[str] = None
    end_time: Optional[str] = None
    duration: Optional[int] = None
    category: Optional[str] = None
    location: Optional[str] = None
    all_day: Optional[bool] = None
    recurring: Optional[str] = None
    metadata: Optional[dict] = None
    visibility: Optional[str] = None


class ListCreate(BaseModel):
    name: str
    list_type: str = "shopping"
    description: Optional[str] = None
    visibility: str = "family"


class ListUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    visibility: Optional[str] = None


class ListItemCreate(BaseModel):
    text: str
    priority: str = "normal"
    category: Optional[str] = None
    quantity: Optional[str] = None
    parent_id: Optional[str] = None
    assigned_to: Optional[str] = None


class ListItemUpdate(BaseModel):
    text: Optional[str] = None
    completed: Optional[bool] = None
    priority: Optional[str] = None
    category: Optional[str] = None
    quantity: Optional[str] = None
    sort_order: Optional[int] = None
    assigned_to: Optional[str] = None


class PersonCreate(BaseModel):
    name: str
    relationship: Optional[str] = None
    circle: str = "circle"
    context: str = "personal"
    email: Optional[str] = None
    phone: Optional[str] = None
    birthday: Optional[str] = None
    notes: Optional[str] = None
    preferences: Optional[dict] = None
    custom_fields: Optional[dict] = None
    visibility: str = "family"
    is_partial: bool = False
    how_we_met: Optional[str] = None
    first_met_date: Optional[str] = None
    introduced_by_person_id: Optional[str] = None


class PersonUpdate(BaseModel):
    name: Optional[str] = None
    relationship: Optional[str] = None
    circle: Optional[str] = None
    context: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    birthday: Optional[str] = None
    notes: Optional[str] = None
    preferences: Optional[dict] = None
    custom_fields: Optional[dict] = None
    visibility: Optional[str] = None
    how_we_met: Optional[str] = None
    first_met_date: Optional[str] = None
    introduced_by_person_id: Optional[str] = None


class PeopleFieldDefinitionCreate(BaseModel):
    field_key: str
    label: str
    field_type: str = "text"
    required: bool = False
    options: Optional[List[str]] = None
    scope: str = "person"
    sort_order: int = 100
    visibility: str = "family"
    is_active: bool = True


class PeopleFieldDefinitionUpdate(BaseModel):
    label: Optional[str] = None
    field_type: Optional[str] = None
    required: Optional[bool] = None
    options: Optional[List[str]] = None
    scope: Optional[str] = None
    sort_order: Optional[int] = None
    visibility: Optional[str] = None
    is_active: Optional[bool] = None


class MemoryProposalCreate(BaseModel):
    content: str
    title: Optional[str] = None
    memory_type: str = "fact"
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    source_type: str = "manual"
    source_id: Optional[str] = None
    source_excerpt: Optional[str] = None
    visibility: str = "personal"
    provenance: Optional[dict] = None


class MemoryReviewBody(BaseModel):
    action: str
    note: Optional[str] = None
    content: Optional[str] = None


class ReminderCreate(BaseModel):
    title: str
    description: Optional[str] = None
    reminder_type: str = "one-time"
    category: str = "general"
    priority: str = "normal"
    due_date: Optional[str] = None
    due_time: Optional[str] = None
    recurring_pattern: Optional[str] = None
    visibility: str = "personal"
    # A retry token (issue #2819): the same (member, request_id) twice is ONE reminder. Honoured only with ZOE_REMINDER_REQUEST_ID on.
    request_id: Any = None        # not validated here: with the flag off it is ignored exactly as an unknown field was; reminder_service checks it when on


class ReminderUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    priority: Optional[str] = None
    due_date: Optional[str] = None
    due_time: Optional[str] = None
    is_active: Optional[bool] = None
    visibility: Optional[str] = None


class NoteCreate(BaseModel):
    title: Optional[str] = None
    content: str
    category: str = "general"
    tags: Optional[List[str]] = None
    visibility: str = "personal"


class NoteUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    category: Optional[str] = None
    tags: Optional[List[str]] = None
    visibility: Optional[str] = None


class JournalEntryCreate(BaseModel):
    title: Optional[str] = None
    content: str
    mood: Optional[str] = None
    mood_score: Optional[int] = None
    tags: Optional[List[str]] = None
    weather: Optional[str] = None
    location: Optional[str] = None
    photos: Optional[List[str]] = None
    privacy_level: str = "personal"


class JournalEntryUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    mood: Optional[str] = None
    mood_score: Optional[int] = None
    tags: Optional[List[str]] = None
    weather: Optional[str] = None
    location: Optional[str] = None


class TransactionCreate(BaseModel):
    description: str
    # Dollars at the API boundary; stored exactly as integer cents internally.
    amount: float
    type: str = "expense"
    transaction_date: str
    payment_method: Optional[str] = None
    status: str = "completed"
    person_id: Optional[str] = None
    calendar_event_id: Optional[str] = None
    metadata: Optional[dict] = None
    visibility: str = "family"

    @field_validator("amount")
    @classmethod
    def _exact_amount(cls, v: float) -> float:
        # Reject NaN/inf and snap to a canonical two-decimal dollar value so the
        # boundary amount maps to integer cents with no float drift downstream.
        return normalize_dollars(v)


class TransactionUpdate(BaseModel):
    description: Optional[str] = None
    amount: Optional[float] = None
    type: Optional[str] = None
    transaction_date: Optional[str] = None
    payment_method: Optional[str] = None
    status: Optional[str] = None
    metadata: Optional[dict] = None

    @field_validator("amount")
    @classmethod
    def _exact_amount(cls, v):
        if v is None:
            return v
        return normalize_dollars(v)


class WeatherPreferences(BaseModel):
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    city: Optional[str] = None
    country: Optional[str] = None
    temperature_unit: str = "celsius"
    use_current_location: bool = False


class SnoozeBody(BaseModel):
    snooze_minutes: int = 15
