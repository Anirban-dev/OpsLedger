import os
import tempfile

os.environ["BACKOFF_SECONDS"] = "0"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="opsledger-tests-")
os.environ.pop("ANTHROPIC_API_KEY", None)

import pytest  # noqa: E402

from app import db  # noqa: E402


@pytest.fixture
def sid():
    return db.create_session()


@pytest.fixture
def conn(sid):
    with db.connect(sid) as connection:
        yield connection
