"""Running fetched APIs / collections / workflows with k6: what is sent, what is refused, how the load settings map."""
from unittest import mock

from django.urls import reverse

from apitesting.models import (ApiCollection, ApiFolder, ApiTestCase, ApiWorkflow, CollectionRequest, WorkflowEdge, WorkflowNode)

from . import execution, runner
from .models import PerfRun, PerfSubject
from .tests import Base


class ExecutionBase(Base):
    def setUp(self):
        super().setUp()
        folder = ApiFolder.objects.create(project=self.project, environment=self.env, name='GHA')
        self.case = ApiTestCase.objects.create(project=self.project, environment=self.env, folder=folder, endpoint_key='GET /a', name='Get A',
                                               method='GET', path='/a', url='http://x.example/a', expected_status=200)
        self.col = ApiCollection.objects.create(name='Col')
        self.r1 = CollectionRequest.objects.create(collection=self.col, project=self.project, environment=self.env, name='One', method='GET',
                                                   url='http://x.example/one', position=1)
        self.r2 = CollectionRequest.objects.create(collection=self.col, project=self.project, environment=self.env, name='Two', method='POST',
                                                   url='http://x.example/two', body_mode='raw', body='{"a": 1}', position=2,
                                                   headers=[{'key': 'X-Test', 'value': 'yes', 'enabled': True}])

    def subject(self, kind, ref, load=None):
        data = {'threads': 3, 'duration_s': 10} if load is None else load
        return PerfSubject.objects.create(project=self.project, kind=kind, ref_id=ref, name='S', data={}, load=data)


class PlanCallsTests(ExecutionBase):
    def test_a_case_becomes_the_request_api_testing_would_send(self):
        calls, problems, notes = execution.plan_calls(self.project, 'case', self.case.pk)
        self.assertEqual(problems, [])
        self.assertEqual([(c['method'], c['url'], c['expected']) for c in calls], [('GET', 'http://x.example/a', 200)])

    def test_a_collection_sends_its_requests_in_order_with_headers_and_body(self):
        calls, problems, _ = execution.plan_calls(self.project, 'collection', self.col.pk)
        self.assertEqual(problems, [])
        self.assertEqual([c['name'] for c in calls], ['One', 'Two'])
        self.assertEqual(calls[1]['body'], '{"a": 1}')
        self.assertEqual(calls[1]['headers']['X-Test'], 'yes')
        self.assertIsNone(calls[0]['expected'])                       # no status saved: any 2xx

    def test_an_unresolved_variable_is_refused_with_its_name(self):
        self.r1.url = 'http://x.example/{{userId}}'
        self.r1.save()
        calls, problems, _ = execution.plan_calls(self.project, 'request', self.r1.pk)
        self.assertEqual(calls, [])
        self.assertIn('{{userId}}', ' '.join(problems))

    def test_environment_variables_are_filled_in(self):
        self.env.variables = [{'key': 'ver', 'value': 'v9', 'enabled': True}]
        self.env.save()
        self.r1.url = 'http://x.example/{{ver}}/one'
        self.r1.save()
        calls, problems, _ = execution.plan_calls(self.project, 'request', self.r1.pk)
        self.assertEqual((problems, calls[0]['url']), ([], 'http://x.example/v9/one'))

    def test_login_type_authentication_is_refused(self):
        self.r1.auth = {'type': 'oauth2'}
        self.r1.save()
        _, problems, _ = execution.plan_calls(self.project, 'request', self.r1.pk)
        self.assertIn('oauth2', ' '.join(problems))

    def test_a_pre_request_script_is_flagged_not_hidden(self):
        self.r1.pre_request_script = 'pm.environment.set("a", 1)'
        self.r1.save()
        calls, problems, notes = execution.plan_calls(self.project, 'request', self.r1.pk)
        self.assertEqual(problems, [])
        self.assertTrue(calls)
        self.assertIn('not run under load', notes[0])

    def test_a_workflow_that_passes_values_between_steps_is_refused(self):
        wf = ApiWorkflow.objects.create(name='Flow', environment=self.env)
        a = WorkflowNode.objects.create(workflow=wf, name='a', spec={'method': 'GET', 'url': 'http://x.example/a'})
        b = WorkflowNode.objects.create(workflow=wf, name='b', spec={'method': 'GET', 'url': 'http://x.example/b'})
        WorkflowEdge.objects.create(workflow=wf, source=a, target=b, mappings=[{'from_path': 'id', 'to_var': 'id'}])
        calls, problems, _ = execution.plan_calls(self.project, 'workflow', wf.pk)
        self.assertEqual(calls, [])
        self.assertIn('hands values', problems[0])

    def test_a_plain_workflow_runs_in_arrow_order(self):
        wf = ApiWorkflow.objects.create(name='Flow', environment=self.env)
        second = WorkflowNode.objects.create(workflow=wf, name='second', spec={'method': 'GET', 'url': 'http://x.example/2'})
        first = WorkflowNode.objects.create(workflow=wf, name='first', spec={'method': 'GET', 'url': 'http://x.example/1'})
        WorkflowEdge.objects.create(workflow=wf, source=first, target=second)
        calls, problems, _ = execution.plan_calls(self.project, 'workflow', wf.pk)
        self.assertEqual((problems, [c['name'] for c in calls]), ([], ['first', 'second']))

    def test_nothing_to_send_and_database_kind(self):
        self.assertTrue(execution.plan_calls(self.project, 'case', 999999)[1])
        self.assertTrue(execution.plan_calls(self.project, 'db', 1)[1])


class SubjectRunTests(ExecutionBase):
    def run_it(self, subject, **extra):
        data = {'permission': '1'}
        data.update(extra)
        with mock.patch('perftesting.runner.start', return_value=(True, '')) as start:
            r = self.client.post(reverse('perf_subject_run', args=[subject.pk]), data, follow=True)
        return r, start

    def test_run_creates_a_run_with_the_calls_and_the_load_and_starts_k6(self):
        s = self.subject('collection', self.col.pk, {'threads': 4, 'loop_count': 2, 'think_time_s': 1})
        r, start = self.run_it(s)
        run = PerfRun.objects.get()
        start.assert_called_once()
        self.assertEqual((run.kind, run.status, len(run.calls), run.load['threads']), ('api', 'queued', 2, 4))
        self.assertEqual(run.peak_users, 4)
        self.assertContains(r, 'Run #%d' % run.pk)
        self.assertNotContains(r, 'X-Test')                          # headers (tokens) are never shown on the result screen

    def test_needs_load_settings_permission_and_a_supported_kind(self):
        s = self.subject('case', self.case.pk, {})
        self.assertContains(self.run_it(s)[0], 'Set the Load settings first')
        s.load = {'threads': 1, 'duration_s': 5}
        s.save()
        r, start = self.run_it(s, permission='')
        self.assertContains(r, 'allowed to put load')
        start.assert_not_called()
        db = self.subject('db', 1)
        self.assertContains(self.run_it(db)[0], 'Database queries are not load tested yet')
        self.assertEqual(PerfRun.objects.count(), 0)

    def test_refusal_explains_why(self):
        self.r1.url = 'http://x.example/{{missing}}'
        self.r1.save()
        r, start = self.run_it(self.subject('request', self.r1.pk))
        self.assertContains(r, '{{missing}}')
        start.assert_not_called()
        self.assertEqual(PerfRun.objects.count(), 0)

    def test_only_one_active_run(self):
        PerfRun.objects.create(project=self.project, plan_name='x', kind='load', url='http://x', stages=[{'users': 1, 'seconds': 5}], status='queued')
        r, start = self.run_it(self.subject('case', self.case.pk))
        self.assertContains(r, 'still running')
        start.assert_not_called()


class ScriptTests(Base):
    CALLS = [{'name': 'A', 'method': 'GET', 'url': 'http://x/a', 'headers': {}, 'body': None, 'expected': None}]

    def scenario(self, load):
        return runner.subject_scenario(load, 1)

    def test_loops_without_a_limit_use_per_user_iterations(self):
        s, stagger = self.scenario({'threads': 5, 'loop_count': 3, 'ramp_up_s': 10})
        self.assertEqual((s['executor'], s['vus'], s['iterations']), ('per-vu-iterations', 5, 3))
        self.assertEqual(stagger, 2)                                   # a new user every 2 seconds

    def test_duration_uses_constant_users(self):
        s, _ = self.scenario({'threads': 5, 'duration_s': 30, 'start_delay_s': 4})
        self.assertEqual((s['executor'], s['vus'], s['duration'], s['startTime']), ('constant-vus', 5, '30s', '4s'))

    def test_max_users_at_a_time_shares_the_iterations(self):
        s, _ = self.scenario({'threads': 10, 'loop_count': 2, 'max_concurrent': 3})
        self.assertEqual((s['executor'], s['vus'], s['iterations']), ('shared-iterations', 3, 20))

    def test_script_has_the_calls_as_data_and_tags_them(self):
        script = runner.build_subject_script(self.CALLS, {'threads': 2, 'duration_s': 5, 'simultaneous': 2, 'think_time_s': 1})
        self.assertIn('"url": "http://x/a"', script)
        self.assertIn('"parallel": 2', script)
        self.assertIn("tags: { call: c.name }", script)

    def test_parse_gives_each_api_its_own_numbers(self):
        import json
        import tempfile
        from pathlib import Path
        lines = []
        for i, (call, ms) in enumerate([('A', 100), ('B', 300), ('A', 200)]):
            lines.append(json.dumps({'type': 'Point', 'metric': 'http_req_duration',
                                     'data': {'time': '2026-01-01T00:00:0%dZ' % i, 'value': ms, 'tags': {'status': '200', 'expected_response': 'true', 'call': call}}}))
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 's.json'
            p.write_text('\n'.join(lines), encoding='utf-8')
            r = runner.parse(p, [{'users': 1, 'seconds': 5}])
        by = {c['name']: c for c in r['calls']}
        self.assertEqual((by['A']['samples'], by['A']['avg_ms'], by['B']['samples']), (2, 150.0, 1))

    def test_a_guided_run_has_no_per_api_table(self):
        import json
        import tempfile
        from pathlib import Path
        row = {'type': 'Point', 'metric': 'http_req_duration', 'data': {'time': '2026-01-01T00:00:00Z', 'value': 5, 'tags': {'status': '200'}}}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 's.json'
            p.write_text(json.dumps(row), encoding='utf-8')
            self.assertNotIn('calls', runner.parse(p, [{'users': 1, 'seconds': 5}]))
