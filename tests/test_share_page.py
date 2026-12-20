"""The share page is rendered without the app shell, so a helper the Data page takes
from the shell is missing there unless the share page brings it along."""

import re

import pytest

from app.main import create_app
from tests.conftest import client_for, make_user, test_settings

TOKEN = "test-share-token-123456"
USED = re.compile(r"window\.(owlet\w+)\(")


def _missing(html):
    return {name for name in USED.findall(html) if f"window.{name} = " not in html}


@pytest.mark.asyncio
async def test_the_share_page_defines_every_shared_helper_it_calls(app_bundle):
    _app, store, auth_store = app_bundle
    _user, session = await make_user(auth_store, "parent@example.test")
    app = create_app(
        store=store, settings=test_settings(owlet_share_token=TOKEN), start_poller=False, auth_store=auth_store
    )
    shared = client_for(app).get(f"/share/{TOKEN}").text
    assert "owletO2" in USED.findall(shared)
    assert _missing(shared) == set()
    for path in ("/", "/data", "/night", "/rhythms"):
        assert _missing(client_for(app, session).get(path).text) == set()
