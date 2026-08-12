"""Gateway-specific, server-side principal resolution."""

from abc import ABC, abstractmethod

from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Principal,
    PrincipalSource,
    PrincipalType,
)


class PrincipalResolver(ABC):
    @abstractmethod
    def resolve(self) -> Principal:
        raise NotImplementedError


class ConfiguredWebPrincipalResolver(PrincipalResolver):
    def __init__(
        self, authorization: AuthorizationService, principal_id: str
    ) -> None:
        self.authorization = authorization
        self.principal_id = principal_id

    def resolve(self) -> Principal:
        # Deliberately has no request/form input: identity is selected server-side.
        return self.authorization.resolve_principal(self.principal_id)


class TelegramPrincipalResolver:
    def __init__(self, authorization: AuthorizationService) -> None:
        self.authorization = authorization

    def resolve(self, user_id: int) -> Principal:
        principal_id = f"telegram:{user_id}"
        try:
            return self.authorization.resolve_principal(principal_id)
        except AuthorizationDenied:
            # ALLOWED_USER_ID authenticates the sender. An absent policy grant
            # remains an authenticated-but-unauthorized identity so the actual
            # command capability can be denied and audited accurately.
            return Principal(
                principal_id,
                PrincipalType.OPERATOR,
                f"Telegram user {user_id}",
                PrincipalSource.TELEGRAM,
                True,
                {"telegram_user_id": user_id},
            )
