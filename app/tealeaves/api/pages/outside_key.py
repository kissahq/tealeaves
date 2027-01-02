"""The page for an admin's own key for an outside model (#8): add, replace and remove it. Whoever adds or replaces one proves who they
are, as for a privacy level. Nothing of the key is ever put back into the page but its last four characters."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import auth, config as cfg, db, outside_key
from .. import demo_off, settings_page, signin
from .privacy_level import _is_them
from .shared import render

router = APIRouter()
PAGE = "/settings/models/outside-key"
OTHER = "other"  # of a provider's radio buttons, the one for a model that isn't in its list


def _back(path: str, **said) -> RedirectResponse:
    page, _, part = path.partition("#")
    return RedirectResponse(page + (f"?{urlencode(said)}" if said else "") + (f"#{part}" if part else ""), status_code=303)


def _page(request: Request, error: str = "", typed: dict | None = None):
    """The page, as the key is kept, or with what was typed in a form that wasn't saved. That is never in a web address, as those are kept
    in logs and can be made by anyone."""
    me = request.state.account
    with db.tx() as conn:
        now, confirmed = outside_key.page(conn, cfg.Config.load(conn)), auth.confirmed(conn, me.get("session_id"))
    kept = now["kept"] or {"provider": "anthropic", "model": outside_key.PROVIDERS["anthropic"].models[0]}
    provider, model = kept["provider"], kept["model"]
    service = provider == outside_key.SERVICE
    listed = not service and model in outside_key.PROVIDERS[provider].models
    shown = {"choice": f"{provider}:{model if listed else OTHER}", "name": "" if service or listed else model,
             "address": now["address"], "theirs": model if service else ""} | (typed or {})
    offered = demo_off.reason("model") or now["env"] is False and now["routes"] and now["quiet"]
    got = render(request, "settings_outside_key.html", sec=settings_page.BY_ID["models"], now=now, offered=bool(offered), providers=outside_key.PROVIDERS,
                 shown=shown, OTHER=OTHER, error=error or request.query_params.get("error"), password=me["provider"] == "builtin",
                 confirmed=confirmed)
    got.status_code = 400 if typed is not None else 200
    got.headers["Cache-Control"] = "no-store"
    return got


@router.get(PAGE, response_class=HTMLResponse)
def see(request: Request):
    return _page(request)


@router.get(PAGE + "/sign-in")
def sign_in_again(request: Request):
    return signin.sign_in_again(request, PAGE)


@router.post(PAGE)
def save(request: Request, choice: str = Form(""), name: str = Form(""), key: str = Form(""), password: str = Form(""),
         address: str = Form(""), theirs: str = Form("")):
    provider, _, model = choice.partition(":")
    service, key = provider == outside_key.SERVICE, key.strip()
    # What looks like a key is in the wrong field, and isn't put back into the page
    typed = {"choice": choice, **{k: "" if any(map(outside_key.looks_like_a_key, v.split("/"))) or key and key in v else v.strip()
                                  for k, v in (("name", name), ("address", address), ("theirs", theirs))}}
    with db.tx() as conn:
        c = cfg.Config.load(conn)
        before, was = outside_key.kept(conn), outside_key.service(conn)
        wrong = ""
        if key and key in (choice, name.strip(), theirs.strip()) or len(key) >= 16 and key in address:
            wrong = "The key is in another field too. Enter it under Key only."
        elif model not in (OTHER, *getattr(outside_key.PROVIDERS.get(provider), "models", ())):
            wrong = "Choose a model first."
        elif not service and address.strip() and address.strip() != str(was or ""):
            wrong = "To use that address, choose Another service."
        if not (wrong := wrong or _is_them(request, conn, password)):
            try:
                outside_key.save(conn, c, provider, (theirs if service else name) if model == OTHER else model, key, address)
                outside_key.log.warning("the key for an outside model was %s by account %s", "changed" if before else "added", request.state.account["id"])
            except outside_key.Invalid as e:
                wrong = str(e)
        now_at = outside_key.service(conn)
    if wrong:
        return _page(request, wrong, typed)
    who = now_at.name if now_at else outside_key.named(provider)
    return _back("/settings/models#outside", msg=f"Saved. {who} is the outside model now, and every kind of request asks for your OK again."
                 if not before or before["provider"] != provider or was != now_at else f"Saved for {who}.")


@router.post(PAGE + "/remove")
def remove(request: Request):
    with db.tx() as conn:
        gone = outside_key.remove(conn, cfg.Config.load(conn))
        if gone:
            outside_key.log.warning("the key for an outside model was removed by account %s", request.state.account["id"])
    return _back("/settings/models#outside", msg="The key is removed. What hadn't been sent yet stays here." if gone else "There is no key to remove.")
