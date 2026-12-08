from typing import Any
from uuid import UUID

from ..core.auth import AuthenticatedUser
from ..db import Database, UserAuth
from ..repositories import RpcRepository
from ..schemas import ReservationResponseIn


class VenueService:
    """Café staff. Who may see/answer which reservation is decided in SQL (venue_staff)."""

    def __init__(self, sb: Database, user: AuthenticatedUser) -> None:
        self.user = user
        self._rpc = RpcRepository(sb, UserAuth(user.id))

    async def reservations(self) -> list[dict[str, Any]]:
        return await self._rpc.venue_reservations()

    async def respond(self, group_id: UUID, body: ReservationResponseIn) -> None:
        await self._rpc.venue_respond(group_id, body.accept, body.notes)
