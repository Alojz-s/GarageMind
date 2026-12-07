import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from alembic import command
from app.core.config import ROOT_DIR, get_settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
TEST_DATABASE_NAME = "keygate_test"

ADMIN_PASSWORD = "haslo-startowe-admina-testy"
PASSWORD = "haslo-uzytkownikow-testowych"
NEW_PASSWORD = "zupelnie-nowe-haslo-po-zmianie"
LOGIN_FAILED = {"detail": "Incorrect username or password"}

AUDIT_TEST_KEY = "test-only-audit-hmac-key"
WEBHOOK_TEST_SECRET = "test-only-webhook-secret"
os.environ["AUDIT_HMAC_KEY"] = AUDIT_TEST_KEY

if not (ROOT_DIR / ".env").exists():
    os.environ.setdefault(
        "DATABASE_URL", "postgresql+psycopg://keygate:keygate@localhost:5432/keygate"
    )

# Musi się wykonać przed importem app.core.database: aplikacja, Alembic i fixture'y
# łączą się wyłącznie z bazą testową, nigdy z deweloperską.
TEST_DATABASE_URL = make_url(get_settings().database_url).set(database=TEST_DATABASE_NAME)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL.render_as_string(hide_password=False)
get_settings.cache_clear()


def _create_test_database_if_missing() -> None:
    server_engine = create_engine(
        TEST_DATABASE_URL.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": get_settings().database_connect_timeout},
    )
    try:
        with server_engine.connect() as connection:
            exists = connection.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": TEST_DATABASE_NAME},
            )
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{TEST_DATABASE_NAME}"'))
    finally:
        server_engine.dispose()


@pytest.fixture(autouse=True)
def audit_log_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Every test writes its audit log to a temp file with the fixed test key."""
    path = tmp_path / "audit_log.csv"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    monkeypatch.setenv("AUDIT_HMAC_KEY", AUDIT_TEST_KEY)
    monkeypatch.setenv("ALERTS_LOG_PATH", str(tmp_path / "alerts.log"))
    monkeypatch.setenv("CANARY_WEBHOOK_SECRET", WEBHOOK_TEST_SECRET)
    get_settings.cache_clear()
    from app.services.detection import reset_state

    reset_state()
    yield path
    get_settings.cache_clear()


@pytest.fixture(scope="session")
def db_engine() -> Engine:
    try:
        _create_test_database_if_missing()
    except OperationalError:
        pytest.skip("Baza PostgreSQL niedostępna (uruchom: docker compose up -d)")

    alembic_config = Config()
    alembic_config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(alembic_config, "head")

    from app.core.database import engine

    return engine


@pytest.fixture(autouse=True)
def _prepare_database_for_db_tests(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("db"):
        request.getfixturevalue("db_engine")


@pytest.fixture
def db_session(db_engine: Engine) -> Iterator[Session]:
    with db_engine.connect() as connection:
        transaction = connection.begin()
        # commit() w testowanym kodzie zamyka tylko savepoint; całość cofa rollback poniżej.
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    from app.core.database import get_db
    from app.main import app
    from scripts.seed import seed

    seed(db_session, ADMIN_PASSWORD, PASSWORD)
    app.dependency_overrides[get_db] = lambda: db_session
    # Niezależnie od .env: bez CAPTCHA i praktycznie bez limitu IP; testy tych funkcji to nadpisują.
    app.dependency_overrides[get_settings] = lambda: get_settings().model_copy(
        update={"captcha_enabled": False, "ip_login_max_failures": 1000}
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
