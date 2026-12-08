import pytest

from app import engine


@pytest.fixture(autouse=True)
def _no_work_ahead_unless_asked(monkeypatch):
    """Most tests look at one behaviour at a time. Work through the whole book, which a real book
    gets once it is studied, is tested where a test turns it on."""
    monkeypatch.setattr(engine, "TRANSLATE_AHEAD_DEFAULT", False)
