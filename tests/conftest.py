import os
import tempfile

os.environ["PYTHON_DOTENV_DISABLED"] = "1"     # tests must never use the real key in .env
os.environ["BACKOFF_SECONDS"] = "0"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="opsledger-tests-")
os.environ.pop("AI_API_KEY", None)
os.environ["MODEL"] = "test-model"
os.environ["AI_BASE_URL"] = "http://ai.invalid/v1"
os.environ["MODEL_PRICES"] = "1,2,1"

import pytest  # noqa: E402

from app import db  # noqa: E402


@pytest.fixture
def sid():
    return db.create_session()


@pytest.fixture
def conn(sid):
    with db.connect(sid) as connection:
        yield connection
