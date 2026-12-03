import os
import sys

from django.apps import AppConfig


class DbtestingConfig(AppConfig):
    name = 'dbtesting'

    def ready(self):
        # scheduled Data Quality rules run inside the web server process (like API collection schedules)
        if 'runserver' in sys.argv and (os.environ.get('RUN_MAIN') == 'true' or '--noreload' in sys.argv):
            from apitesting.collection_runner import worker_mode
            if not worker_mode():
                from .dq import start_scheduler
                start_scheduler()
