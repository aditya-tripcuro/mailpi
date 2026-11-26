from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from .. import accounts as accounts_mod
from .. import auth

router = APIRouter()

_PUBLIC_FIELDS = (
    "name",
    "email",
    "display_name",
    "imap_host",
    "imap_port",
    "smtp_host",
    "smtp_port",
    "alias_of",
    "is_default",
    "status",
    "last_synced_at",
)


def _public(row: dict) -> dict:
    return {k: row.get(k) for k in _PUBLIC_FIELDS}


class AccountCreate(BaseModel):
    name: str = Field(min_length=1)
    email: str = Field(min_length=1)
    display_name: str = ""
    imap_host: str | None = None
    imap_port: int | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    password: str | None = None
    is_default: bool = False
    alias_of: str | None = None


class AccountUpdate(BaseModel):
    email: str | None = None
    display_name: str | None = None
    imap_host: str | None = None
    imap_port: int | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    password: str | None = None
    is_default: bool | None = None


def _validation_422(exc: accounts_mod.AccountValidationError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={"error": "validation", "detail": str(exc)},
    )


def _missing(field: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={"error": "validation", "detail": f"{field} is required"},
    )


@router.get("/accounts")
def list_accounts(_token: dict = Depends(auth.bearer_required("read"))) -> list[dict]:
    return [_public(a) for a in accounts_mod.list_accounts()]


@router.post("/accounts", status_code=status.HTTP_201_CREATED)
async def create_account(
    body: AccountCreate,
    response: Response,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    if accounts_mod.get_account(body.name) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"account {body.name!r} already exists",
        )
    try:
        if body.alias_of:
            row = await accounts_mod.add_alias(
                name=body.name,
                parent_name=body.alias_of,
                alias_email=body.email,
                display_name=body.display_name,
                smtp_host=body.smtp_host,
                smtp_port=body.smtp_port,
                smtp_password=body.password,
            )
        else:
            if not body.imap_host:
                raise _missing("imap_host")
            if body.imap_port is None:
                raise _missing("imap_port")
            if not body.smtp_host:
                raise _missing("smtp_host")
            if body.smtp_port is None:
                raise _missing("smtp_port")
            if not body.password:
                raise _missing("password")
            row = await accounts_mod.add_account(
                name=body.name,
                email=body.email,
                display_name=body.display_name,
                imap_host=body.imap_host,
                imap_port=body.imap_port,
                smtp_host=body.smtp_host,
                smtp_port=body.smtp_port,
                password=body.password,
                is_default=body.is_default,
            )
    except accounts_mod.AccountValidationError as exc:
        raise _validation_422(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "validation", "detail": str(exc)},
        ) from exc
    response.status_code = status.HTTP_201_CREATED
    return _public(row)


@router.put("/accounts/{name}")
async def update_account(
    name: str,
    body: AccountUpdate,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    if accounts_mod.get_account(name) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown account: {name!r}",
        )
    fields = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    try:
        row = await accounts_mod.update_account(name, **fields)
    except accounts_mod.AccountValidationError as exc:
        raise _validation_422(exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "validation", "detail": str(exc)},
        ) from exc
    return _public(row)


@router.delete("/accounts/{name}")
async def delete_account(
    name: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    if accounts_mod.get_account(name) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown account: {name!r}",
        )
    try:
        await accounts_mod.delete_account(name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "validation", "detail": str(exc)},
        ) from exc
    return {"deleted": name}
