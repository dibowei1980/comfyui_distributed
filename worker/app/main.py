from worker.app.runtime.startup import boot_worker


def run() -> None:
    boot_worker()


if __name__ == "__main__":
    run()
