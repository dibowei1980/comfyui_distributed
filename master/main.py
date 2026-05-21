import uvicorn

from shared.config import get_settings


def run() -> None:
    settings = get_settings()
    uvicorn.run("master.app.main:app",
                host=settings.http.HOST,
                port=settings.http.PORT, 
                workers=settings.http.WORKERS,
                # access_log=False,
                log_level="warning",)


if __name__ == "__main__":
    run()
