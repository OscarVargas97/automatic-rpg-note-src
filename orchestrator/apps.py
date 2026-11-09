import os
import sys
import threading

from django.apps import AppConfig

_consumer_started = False


def running_as_the_dev_server_process(argv: list[str], env: dict) -> bool:
    """True if this process is the one that will actually serve `runserver` requests — not
    Django's autoreload watcher process, and not a management command (migrate/test/shell/
    makemigrations, all of which also trigger AppConfig.ready() but must never spawn a
    background worker)."""
    if "runserver" not in argv:
        return False
    if env.get("RUN_MAIN") == "true":
        return True
    return "--noreload" in argv


def start_huey_consumer() -> None:
    """Runs Huey's consumer on a background thread inside the same process `runserver`
    already started, so background jobs (audio transcription, session summaries) work
    without a separate `make huey` command to remember — decision log 2026-08-08 in
    docs/meta/contexto-para-ia.md: a click shouldn't require a second manually-started
    process, but the durable, separate-from-the-request-cycle queue that Huey gives is still
    worth keeping (persists a job's progress across a page reload or a request that never
    gets to finish waiting).

    Guarded so a second AppConfig.ready() call in the same process doesn't start a second
    consumer. Local-prototype scope: this starts one consumer per serving process — a
    multi-process deployment (gunicorn with several workers) would start one per worker, all
    pulling from the same queue; untested, not a concern for the single `runserver` process
    this app runs as today.
    """
    global _consumer_started
    if _consumer_started:
        return
    _consumer_started = True

    from huey.consumer import Consumer
    from huey.contrib.djhuey import HUEY

    class ThreadSafeConsumer(Consumer):
        """`Consumer._set_signal_handlers()` calls `signal.signal()`, which only works in the
        main thread of the main interpreter — but this consumer intentionally runs on a
        background thread (see `start_huey_consumer` docstring), so the default behavior
        would crash the thread before its run loop starts. Skip it: signal-based shutdown
        isn't meaningful here anyway, since Django's own process signal handling is separate.
        """

        def _set_signal_handlers(self):
            if threading.current_thread() is threading.main_thread():
                super()._set_signal_handlers()

    threading.Thread(
        target=lambda: ThreadSafeConsumer(HUEY, workers=1).run(),
        daemon=True,
        name="huey-consumer",
    ).start()


class OrchestratorConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'orchestrator'

    def ready(self):
        if running_as_the_dev_server_process(sys.argv, os.environ):
            start_huey_consumer()
