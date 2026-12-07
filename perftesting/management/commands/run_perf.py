import subprocess

from django.core.management.base import BaseCommand
from django.utils import timezone

from perftesting import runner
from perftesting.models import PerfRun


class Command(BaseCommand):
    help = 'Run one performance test (PerfRun) with k6 and save its result. Started by the web app as a separate process.'

    def add_arguments(self, parser):
        parser.add_argument('run_id', type=int)

    def handle(self, *args, **opts):
        run = PerfRun.objects.get(pk=opts['run_id'])
        k6 = runner.find_k6()
        if not k6:
            return self._fail(run, runner.K6_NOT_FOUND)
        folder = runner.run_dir(run.pk)
        script, out_file = folder / 'script.js', folder / 'samples.json'
        if run.calls:
            script.write_text(runner.build_subject_script(run.calls, run.load), encoding='utf-8')
        else:
            script.write_text(runner.build_script(run.url, run.method, run.stages, run.think_seconds), encoding='utf-8')
        out_file.write_text('', encoding='utf-8')
        try:
            proc = subprocess.Popen([k6, 'run', '--quiet', '--no-color', '--out', f'json={out_file}', str(script)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors='replace')
        except OSError as exc:
            return self._fail(run, f'Could not start k6: {exc}')
        run.k6_pid, run.status, run.started_at, run.k6_version = proc.pid, 'running', timezone.now(), runner.k6_version(k6) or ''
        run.save(update_fields=['k6_pid', 'status', 'started_at', 'k6_version'])
        output = proc.communicate()[0] or ''
        run = PerfRun.objects.get(pk=run.pk)
        parsed = runner.parse(out_file, run.stages)
        if run.calls and parsed['overall']['samples']:
            # a loop-count run has no fixed length: show the real one, then measure again against it
            run.stages = [{'users': run.peak_users, 'seconds': max(1, int(parsed['seconds']) + 1)}]
            parsed = runner.parse(out_file, run.stages)
        run.results = {k: v for k, v in parsed.items() if k != 't0'}
        run.finished_at = timezone.now()
        if run.status == 'stopped':
            pass                                                      # the user stopped it: keep what was measured
        elif proc.returncode == 0 and parsed['overall']['samples']:
            run.status = 'finished'
        else:
            run.status = 'failed'
            run.error = (output.strip()[-1500:] or f'k6 ended with code {proc.returncode} and measured nothing.')
        run.save()

    def _fail(self, run, message):
        run.status, run.error, run.finished_at = 'failed', message, timezone.now()
        run.save(update_fields=['status', 'error', 'finished_at'])
