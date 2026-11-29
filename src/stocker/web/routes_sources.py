"""The Data sources section of Settings: a source switched on or off, its key saved,
forgotten and tried.

A key is a secret. It is read from the form, sealed and stored, and let go of: it is
never logged, never sent back, and no answer holds more of it than the last four
characters ``masked_key`` shows. One given in the environment is neither shown nor
changed here.

Every change is followed by ``DataLayer.reload``, so the pages and the alert check go
by it at once. Trying a key sends real requests to the source, through the source
itself: each waits its turn at the rate limiter, and the whole try is given up after
``TRY_SECONDS``.
"""

import asyncio
import hmac
import logging
from collections.abc import Mapping
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from stocker import key_check
from stocker.domain.errors import ProviderError
from stocker.domain.types import Capability
from stocker.i18n import _
from stocker.providers.health import Health
from stocker.providers.registry import ProviderSpec, UnknownProvider
from stocker.services import provider_config
from stocker.web import routes_settings, settings_view
from stocker.web.pages import data_of, is_htmx, render, see_other, writing
from stocker.web.settings_view import SourceNote

logger = logging.getLogger(__name__)

router = APIRouter()

SOURCES_PATH = "/settings/sources"
ROW_TEMPLATE = "_source_row.html"
# Longer than any key a source hands out. Nothing longer is stored.
MAX_KEY = 512
# The longest a try of a key is waited for, all of its requests together.
TRY_SECONDS: float = 30

_Typed = Annotated[str, Form()]


def _spec(request: Request, provider_id: str) -> ProviderSpec:
    """The source with that id, or a 404 that repeats nothing of what was asked for."""
    try:
        return data_of(request).registry.get(provider_id)
    except UnknownProvider:
        raise HTTPException(status_code=404) from None


def _answer(
    request: Request,
    spec: ProviderSpec,
    health: Mapping[str, Health],
    note: SourceNote,
    status_code: int = 200,
) -> Response:
    """The source's row as it now is, with what there is to say: by itself for HTMX,
    in its page otherwise.

    It reads the database: for a worker thread. ``health`` was read on the event loop.
    """
    if not is_htmx(request):
        return routes_settings.settings_page(request, status_code, source_notes={spec.id: note})
    state = request.app.state
    with state.session_factory() as session:
        line = settings_view.source_line(session, state.data, spec, health, state.clock.now())
    return render(request, ROW_TEMPLATE, status_code, line=line, note=note)


async def _answered(
    request: Request, spec: ProviderSpec, note: SourceNote, status_code: int = 200
) -> Response:
    health = data_of(request).health.snapshot()
    return await asyncio.to_thread(_answer, request, spec, health, note, status_code)


def _set_elsewhere(spec: ProviderSpec) -> str:
    return _(
        "The key for {name} is set where stocker is started, by {variable}. Change it there."
    ).format(name=spec.display_name, variable=provider_config.api_key_variable(spec.id))


def _needs_none(spec: ProviderSpec) -> SourceNote:
    return SourceNote(
        said=(_("{name} needs no key.").format(name=spec.display_name),), refused=True
    )


# --- the key --------------------------------------------------------------------------------


def _store(request: Request, spec: ProviderSpec, typed: str) -> SourceNote | None:
    """Seal and store the key typed, or say why not. For a worker thread.

    A refusal never holds what was typed.
    """
    if not typed:
        return SourceNote(key_error=_("Enter the key."))
    if len(typed) > MAX_KEY:
        return SourceNote(
            key_error=_(
                "That is too long to be a key. A key has at most {most} characters."
            ).format(most=MAX_KEY)
        )
    if not typed.isprintable():
        return SourceNote(
            key_error=_("A key is one line of letters, digits and signs. Enter it again.")
        )
    state = request.app.state
    with writing(request) as session:
        if provider_config.key_origin(session, state.settings, spec.id) == "environment":
            return SourceNote(said=(_set_elsewhere(spec),), refused=True)
        provider_config.set_api_key(session, state.settings, spec.id, typed, state.clock.now())
    return None


def _forget(request: Request, spec: ProviderSpec) -> SourceNote | None:
    """Forget the saved key, or say why not. For a worker thread."""
    state = request.app.state
    with writing(request) as session:
        if provider_config.key_origin(session, state.settings, spec.id) == "environment":
            return SourceNote(said=(_set_elsewhere(spec),), refused=True)
        provider_config.clear_api_key(session, spec.id, state.clock.now())
    return None


def _key_now(request: Request, spec: ProviderSpec) -> str | None:
    """The key the source has now. For a worker thread. Never printed."""
    state = request.app.state
    with state.session_factory() as session:
        return provider_config.api_key(session, state.settings, spec.id)


def _remember(
    request: Request, spec: ProviderSpec, tried: str, able: frozenset[Capability]
) -> None:
    """Store what the key was found able to do, if it is still the key that was tried.

    For a worker thread. A key changed or forgotten while the try ran is another key:
    what was found says nothing about it.
    """
    state = request.app.state
    with writing(request) as session:
        now = provider_config.api_key(session, state.settings, spec.id)
        if now is None or not hmac.compare_digest(now.encode(), tried.encode()):
            return
        provider_config.set_probed(session, spec.id, able, state.clock.now())


def _words(capabilities: list[Capability]) -> tuple[str, ...]:
    return tuple(key_check.capability_words(capability) for capability in capabilities)


async def _trial(request: Request, spec: ProviderSpec, key: str, *, saved: bool) -> SourceNote:
    """Try the key the source now has, and say what it showed, as ``stocker providers
    key`` does, step for step. ``saved`` when the key was saved just now.

    What the try confirmed, and what it could not check, is stored as what the key can
    do, and put in force: only a refusal is held against a key.
    """
    data = data_of(request)
    name = spec.display_name
    said = [_("Saved the key for {name}.").format(name=name)] if saved else []
    provider = data.router.provider(spec.id)
    if provider is None:
        said.append(_("{name} is switched off. Switch it on to use the key.").format(name=name))
        return SourceNote(said=tuple(said))
    nothing = _("Nothing could be checked just now. Try it again later.")
    try:
        check = await asyncio.wait_for(key_check.try_key(provider, spec), TRY_SECONDS)
    except (ProviderError, TimeoutError) as error:
        # Only the class: a source's error may repeat the address it was asked at.
        logger.info("The key for %s could not be tried (%s)", spec.id, type(error).__name__)
        return SourceNote(said=(*said, nothing))
    if check is None:
        said.append(_("It was not tried: there is nothing to try it on."))
        return SourceNote(said=tuple(said))
    confirmed = key_check.with_outcome(check, "confirmed")
    unchecked = key_check.with_outcome(check, "unchecked")
    refused = key_check.with_outcome(check, "refused")
    if hasattr(provider, "check") and (check.key_refused or confirmed or refused):
        # What could not be checked is not held against the key: only a refusal is.
        # A try that learnt nothing at all stores nothing: what an earlier one found
        # of this key, a refusal included, stands.
        await asyncio.to_thread(_remember, request, spec, key, frozenset(confirmed + unchecked))
        await data.reload()
    if check.key_refused:
        said.append(
            _("{name} refused the key. Check the key, then save it again.").format(name=name)
        )
        return SourceNote(said=tuple(said), refused=True)
    if not confirmed and not refused:
        return SourceNote(said=(*said, nothing))
    found = [
        (_("It can do:"), _words(confirmed)),
        (_("Not allowed with this key:"), _words(refused)),
        (_("Could not be checked just now:"), _words(unchecked)),
    ]
    return SourceNote(said=tuple(said), found=tuple(one for one in found if one[1]))


@router.post(SOURCES_PATH + "/{provider_id}/key")
async def save_key(request: Request, provider_id: str, key: _Typed = "") -> Response:
    """Save the key typed for a source, put it to work, and try it.

    Nothing is asked of anyone before the key is stored. A key that is refused here is
    said beside the field, 422, and is not in the answer; nor is one that was saved.
    """
    spec = _spec(request, provider_id)
    if not spec.requires_api_key:
        return await _answered(request, spec, _needs_none(spec), 422)
    typed = key.strip()
    refusal = await asyncio.to_thread(_store, request, spec, typed)
    if refusal is not None:
        return await _answered(request, spec, refusal, 422)
    logger.info("A key for %s was saved", spec.id)
    await data_of(request).reload()
    return await _answered(request, spec, await _trial(request, spec, typed, saved=True))


@router.delete(SOURCES_PATH + "/{provider_id}/key")
async def forget_key(request: Request, provider_id: str) -> Response:
    """Forget the key saved for a source. The source is then used without one, which
    for one that needs a key is not at all, unless the environment gives one."""
    spec = _spec(request, provider_id)
    if not spec.requires_api_key:
        return await _answered(request, spec, _needs_none(spec), 422)
    refusal = await asyncio.to_thread(_forget, request, spec)
    if refusal is not None:
        return await _answered(request, spec, refusal, 422)
    logger.info("The key for %s was forgotten", spec.id)
    await data_of(request).reload()
    note = SourceNote(said=(_("Forgot the key for {name}.").format(name=spec.display_name),))
    return await _answered(request, spec, note)


@router.post(SOURCES_PATH + "/{provider_id}/try")
async def try_key(request: Request, provider_id: str) -> Response:
    """Try the key a source has, saved or from the environment, and say what it can do."""
    spec = _spec(request, provider_id)
    if not spec.requires_api_key:
        return await _answered(request, spec, _needs_none(spec), 422)
    key = await asyncio.to_thread(_key_now, request, spec)
    if key is None:
        note = SourceNote(
            said=(_("{name} has no key to try.").format(name=spec.display_name),), refused=True
        )
        return await _answered(request, spec, note, 422)
    return await _answered(request, spec, await _trial(request, spec, key, saved=False))


# --- the switch -----------------------------------------------------------------------------


def _switch(request: Request, spec: ProviderSpec, on: bool) -> None:
    """For a worker thread."""
    state = request.app.state
    with writing(request) as session:
        provider_config.set_enabled(session, state.data.registry, spec.id, on, state.clock.now())


@router.post(SOURCES_PATH + "/{provider_id}/enabled")
async def switch(request: Request, provider_id: str, on: _Typed = "") -> Response:
    """Switch a source on (``on`` is 1) or off (0). One that needs a key can be switched
    on without one: its row then says that it needs a key."""
    spec = _spec(request, provider_id)
    if on not in ("0", "1"):
        note = SourceNote(said=(_("Choose on or off."),), refused=True)
        return await _answered(request, spec, note, 422)
    await asyncio.to_thread(_switch, request, spec, on == "1")
    logger.info("%s was switched %s", spec.id, "on" if on == "1" else "off")
    await data_of(request).reload()
    if not is_htmx(request):
        return see_other(routes_settings.section_path("sources"))
    return await _answered(request, spec, SourceNote())
