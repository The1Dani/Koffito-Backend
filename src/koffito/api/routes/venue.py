"""`/venue/*`: the café dashboard for staff linked to a café (`cli add-venue-staff`)."""

from uuid import UUID

from fastapi import APIRouter, Depends, Response

from ...schemas import ReservationOut, ReservationResponseIn
from ...services import VenueService
from ..deps import READ, WRITE, get_current_user, get_venue_service

router = APIRouter(prefix="/venue", tags=["venue"], dependencies=[Depends(get_current_user)])


@router.get("/reservations", response_model=list[ReservationOut], dependencies=[Depends(READ)])
async def list_reservations(service: VenueService = Depends(get_venue_service)):
    """Upcoming reservations at the caller's cafés (empty for anyone who isn't staff)."""
    return await service.reservations()


@router.post(
    "/reservations/{group_id}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(WRITE)],
)
async def respond(
    group_id: UUID,
    body: ReservationResponseIn,
    service: VenueService = Depends(get_venue_service),
):
    """Accept or deny. 404 reservation_not_found (not your café); 409 reservation_closed."""
    await service.respond(group_id, body)
    return Response(status_code=204)
