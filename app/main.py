import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from .api import api, open_api
from .auth import secret_key, user_from_request
from .db import get_db, init_db

HERE = Path(__file__).resolve().parent
log = logging.getLogger("larder")
init_db()

# set this if the app is reverse-proxied under a sub-path, e.g. /larder
BASE_PATH = os.environ.get("LARDER_BASE_PATH", "").rstrip("/")

app = FastAPI(title="Larder", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=secret_key(), session_cookie="larder_session",
                   max_age=60 * 60 * 24 * 90, same_site="lax")

HEADERS = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"SAMEORIGIN"),
           (b"referrer-policy", b"same-origin")]


class SameOriginWrites:
    """Writes ride on the login cookie, so they have to come from our own pages:
    those send X-Requested-With, which another site can't add without a CORS
    preflight we never answer."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["method"] in ("POST", "PUT", "PATCH", "DELETE"):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            origin = headers.get("origin")
            same = origin and urlsplit(origin).netloc.lower() in {headers.get("host", "").lower(),
                                                                   headers.get("x-forwarded-host", "").lower()} - {""}
            if not headers.get("x-requested-with") and not same:
                return await JSONResponse({"detail": "Request refused"}, status_code=403)(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + HEADERS
            await send(message)

        await self.app(scope, receive, with_headers)


app.add_middleware(SameOriginWrites)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["base_path"] = BASE_PATH
app.include_router(open_api)
app.include_router(api)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    msgs = []
    for e in exc.errors():
        field = ".".join(str(x) for x in e.get("loc", []) if x not in ("body", "query"))
        msgs.append(f"{field}: {e.get('msg')}" if field else e.get("msg", "invalid"))
    return JSONResponse({"detail": "; ".join(msgs)}, status_code=422)


@app.exception_handler(Exception)
async def anything_else(request: Request, exc: Exception):
    log.exception("unhandled error on %s", request.url.path)
    return JSONResponse({"detail": "Something went wrong on the server. It's been logged."}, status_code=500)


PAGES = {"/": ("pantry.html", "Pantry"), "/list": ("list.html", "List"), "/meals": ("meals.html", "Meals"),
         "/prices": ("prices.html", "Prices"), "/import": ("import.html", "Import receipt"),
         "/settings": ("settings.html", "Settings")}


def page(template, title):
    def view(request: Request, db=Depends(get_db)):
        user = user_from_request(request, db)
        if not user:
            return RedirectResponse(BASE_PATH + "/login")
        return templates.TemplateResponse(request, template, {"user": user, "title": title})
    return view


for path, (tpl, title) in PAGES.items():
    app.add_api_route(path, page(tpl, title), include_in_schema=False)


@app.get("/login", include_in_schema=False)
def login_page(request: Request, db=Depends(get_db)):
    first = not db.execute("SELECT 1 FROM users").fetchone()
    return templates.TemplateResponse(request, "login.html", {"user": None, "title": "Log in", "first": first})


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    data = json.loads((HERE / "static" / "manifest.webmanifest").read_text())
    data["start_url"] = data["scope"] = BASE_PATH + "/"
    for icon in data["icons"]:
        icon["src"] = BASE_PATH + icon["src"]
    return JSONResponse(data, media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript")
