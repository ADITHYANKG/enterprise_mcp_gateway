from typing import Annotated

from fastapi import APIRouter, Depends, Request, status

from app.api.deps import ContainerDep, CurrentUser, SessionDep, client_ip
from app.schemas.auth import LoginRequest, RefreshRequest, RegisterRequest, TokenResponse, UserOut
from app.services.auth_service import AuthService, TokenPair
from app.services.rate_limiter import enforce_rate_limit

router = APIRouter(prefix="/auth", tags=["auth"])


def get_auth_service(session: SessionDep, container: ContainerDep) -> AuthService:
    return AuthService(session, container.settings, container.audit)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


async def credential_rate_limit(request: Request, container: ContainerDep) -> None:
    """Per-client limit on unauthenticated credential endpoints. Fails closed."""
    await enforce_rate_limit(
        container.rate_limiter,
        f"auth:{client_ip(request)}",
        container.settings.rate_limit_login_per_minute,
        fail_open=False,
    )


def _tokens(pair: TokenPair) -> TokenResponse:
    return TokenResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        expires_in=pair.expires_in,
    )


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(credential_rate_limit)],
)
async def register(body: RegisterRequest, service: AuthServiceDep) -> UserOut:
    """Create a Viewer account. Higher roles are assigned by an administrator."""
    user = await service.register(body.email, body.password, body.full_name)
    return UserOut.from_user(user)


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(credential_rate_limit)])
async def login(body: LoginRequest, service: AuthServiceDep) -> TokenResponse:
    return _tokens(await service.login(body.email, body.password))


@router.post(
    "/refresh", response_model=TokenResponse, dependencies=[Depends(credential_rate_limit)]
)
async def refresh(body: RefreshRequest, service: AuthServiceDep) -> TokenResponse:
    """Exchange a refresh token for a new pair. The presented token is single-use."""
    return _tokens(await service.refresh(body.refresh_token))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest, service: AuthServiceDep) -> None:
    await service.logout(body.refresh_token)


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> UserOut:
    return UserOut.from_user(user)
