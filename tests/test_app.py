def test_fastapi_application_imports():
    from app.main import app

    assert app.title == "MP3Check"
