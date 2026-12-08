"""Café dashboard. Guests carry only email + accept time, by design (see 005_venue_dashboard)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from .common import StrictModel


class ReservationGuest(BaseModel):
    email: str
    acceptedAt: datetime | None


class ReservationOut(BaseModel):
    id: UUID
    venueId: UUID
    venueName: str
    eventAt: datetime
    status: Literal["pending", "confirmed", "cancelled"]
    notes: str | None
    people: int
    guests: list[ReservationGuest]


class ReservationResponseIn(StrictModel):
    accept: bool
    notes: str | None = Field(default=None, max_length=500)
