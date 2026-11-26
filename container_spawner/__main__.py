import uvicorn

from .config import get_host, get_port


def main() -> None:
    uvicorn.run(
        "container_spawner.main:app",
        host=get_host(),
        port=get_port(),
        log_level="info",
    )


if __name__ == "__main__":
    main()
